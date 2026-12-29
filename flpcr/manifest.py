"""The published form of a root and of the engine's state.

A root manifest is what the operator pins (IPFS or object storage) and names by
hash in the `post_root` spend. It holds every claim
with its proof, so a claim can be built from the manifest alone. Fractions are
written as [numerator, denominator] so a replay in another language is exact.

The manifest also commits the address link log the root used: `links.count`
entries (every entry with a height below `end`) whose canonical JSON hashes to
`links.sha256`. The log itself (`flpcr.links.log_to_json`) is published next
to the manifest, so a watcher can replay a root whose gates or boosts depend
on links, and can tell if a later log rewrites it.

A root over a campaign for an NFT collection by its `col1` id also commits which NFTs it counted, from
which height, and which had no file to read (`nft_files`, see flpcr.nft_files): what no one can tell from
the chain later. Any other root has no such key.

A claim row names a holder's address (`puzzle_hash`), or, in a campaign that pays each NFT, the NFT's
launcher id (`nft`): the two make different leaves (flpcr.merkle.row_leaf).
"""

from __future__ import annotations

import json
import pathlib
from fractions import Fraction
from hashlib import sha256
from typing import Dict, Optional

from .engine import EngineState, Root
from .links import EMPTY_LOG_HASH
from .nft_files import NftFiles, files_from_json, files_to_json


def root_to_json(root: Root) -> dict:
    return {
        "distributor_id": root.distributor_id.hex(),
        "root_id": root.root_id,
        "start": root.start,
        "end": root.end,
        "root": root.root.hex(),
        "claim_count": len(root.claims),
        "totals": {cid.hex(): amt for cid, amt in sorted(root.totals.items())},
        "links": {"count": root.link_count, "sha256": root.links_hash.hex()},
        "claims": [
            {
                "campaign_id": c.campaign_id.hex(),
                "nft" if c.nft else "puzzle_hash": c.puzzle_hash.hex(),
                "cumulative": c.cumulative,
                "proof": {"path": c.proof[0], "hashes": [h.hex() for h in c.proof[1]]},
            }
            for c in root.claims
        ],
        **({"nft_files": files_to_json(root.nft_files)} if root.nft_files else {}),
    }


def row_of(claim: dict) -> tuple:
    """(whom a manifest's claim row pays, whether that is an NFT)."""
    if ("nft" in claim) == ("puzzle_hash" in claim):
        raise ValueError("a claim row names an address or an NFT")
    return bytes.fromhex(claim["nft"] if "nft" in claim else claim["puzzle_hash"]), "nft" in claim


def manifest_hash(root: Root) -> bytes:
    """sha256 of the canonical JSON; the value `post_root` carries."""
    canonical = json.dumps(root_to_json(root), sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode()).digest()


def manifest_bytes(root: Root) -> bytes:
    """The canonical JSON `manifest_hash` hashes: what is published."""
    return json.dumps(root_to_json(root), sort_keys=True, separators=(",", ":")).encode()


def committed_files(manifest: Optional[dict], committed: str) -> Optional[Dict[bytes, NftFiles]]:
    """The NFT records of a published manifest, if it is the one whose hash the chain holds; else None."""
    if manifest is None or sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest() != committed:
        return None
    try:
        return files_from_json(manifest.get("nft_files"))
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def publish_manifest(folder: pathlib.Path, root: Root) -> pathlib.Path:
    """Write a root's manifest as `<folder>/<manifest hash>.json`, where a watcher's
    `manifest_lookup(folder)` (and the service's GET /api/v1/manifests/<hash>) finds it."""
    folder = pathlib.Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{manifest_hash(root).hex()}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(manifest_bytes(root))
    tmp.replace(path)
    return path


def state_to_json(state: EngineState) -> dict:
    return {
        "distributor_id": state.distributor_id.hex(),
        "root_id": state.root_id,
        "height": state.height,
        "accrued": {
            cid.hex(): {ph.hex(): [x.numerator, x.denominator] for ph, x in sorted(v.items())}
            for cid, v in sorted(state.accrued.items())
        },
        "link_count": state.link_count,
        "links_hash": state.links_hash.hex(),
        **({"owed": {
            cid.hex(): {ph.hex(): [x.numerator, x.denominator] for ph, x in sorted(v.items())}
            for cid, v in sorted(state.owed.items())
        }} if state.owed else {}),
        **({"nft_files": {k.hex(): [before, f.to_json()] for k, (before, f) in sorted(state.nft_files.items())}}
           if state.nft_files else {}),
    }


def state_from_json(data: dict) -> EngineState:
    h = bytes.fromhex
    return EngineState(
        distributor_id=h(data["distributor_id"]),
        root_id=data["root_id"],
        height=data["height"],
        accrued={
            h(cid): {h(ph): Fraction(n, d) for ph, (n, d) in v.items()}
            for cid, v in data["accrued"].items()
        },
        link_count=data.get("link_count", 0),
        links_hash=h(data.get("links_hash", EMPTY_LOG_HASH.hex())),
        owed={
            h(cid): {h(ph): Fraction(n, d) for ph, (n, d) in v.items()}
            for cid, v in data.get("owed", {}).items()
        },
        nft_files={h(k): (before, NftFiles.from_json(f)) for k, (before, f) in data.get("nft_files", {}).items()},
    )

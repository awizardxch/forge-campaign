"""Keep a copy of every posted root's manifest away from the service's server.

    python scripts/copy_manifests.py mainnet FOLDER [--cache DIR]

A manifest says which NFTs a root counted and from when (SPEC 6.5). When a metadata file came late,
nothing else says so once the server's disk is lost. The service serves the manifests publicly;
this reads each distributor's posted hashes from the chain, not from the service, and downloads
the manifests FOLDER does not have yet:

    FOLDER/<launcher id>/<manifest hash>.json    exactly the bytes the chain's hash is of
    FOLDER/<launcher id>/index.json              every posted root's hash, and which were not served

A file that does not match its hash is never written, and none is ever changed or deleted.
Needs no key. Exits 1 when a root's manifest could not be had for the first time, a distributor
could not be read, or a copy on disk is damaged. --cache keeps settled chain reads between runs.

To restore: copy the files into the service's <FLPCR_CACHE_DIR>/manifests, or serve FOLDER over https
and set FLPCR_ADOPT_MANIFESTS to .../{launcher}/{hash}.json. Either way the service checks each
manifest against the chain's hash again (docs/OPERATIONS.md).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import re
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Dict, List, Optional

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

SERVICES = {"mainnet": "https://api.forge.awizard.dev/flpcr", "testnet11": "https://testnet-api.forge.awizard.dev/flpcr"}
HEX = re.compile(r"[0-9a-f]{64}")
ZERO = "00" * 32
AT_ONCE = 4  # downloads: the service also answers holders


def canonical(manifest) -> bytes:
    """The bytes `post_root` committed the sha256 of (flpcr.manifest.manifest_bytes)."""
    return json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()


def write(path: pathlib.Path, data: bytes) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def damaged(folder: pathlib.Path) -> List[str]:
    return [p.name for p in sorted(folder.glob("*.json"))
            if HEX.fullmatch(p.stem) and hashlib.sha256(p.read_bytes()).hexdigest() != p.stem]


def copy(launcher: str, posted: Dict[int, str], fetch: Callable[[str, str], Optional[dict]], folder: pathlib.Path) -> dict:
    """Bring FOLDER/<launcher> up to date with the hashes the chain holds. What it did, by root id."""
    folder = folder / launcher
    folder.mkdir(parents=True, exist_ok=True)
    index = folder / "index.json"
    known = set(json.loads(index.read_text())["not_served"]) if index.is_file() else set()
    posted = {rid: h for rid, h in sorted(posted.items()) if h != ZERO}  # zero: a root that committed none
    want = [(rid, h) for rid, h in posted.items() if not (folder / f"{h}.json").is_file()]

    def one(item):
        rid, h = item
        try:
            got = fetch(launcher, h)
        except (OSError, ValueError) as e:  # one bad answer does not stop the others
            return rid, f"{type(e).__name__}: {e}"
        if got is None:
            return rid, "not served"
        data = canonical(got)
        if hashlib.sha256(data).hexdigest() != h:
            return rid, "does not match the chain's hash"
        write(folder / f"{h}.json", data)
        return rid, None

    with ThreadPoolExecutor(AT_ONCE) as pool:
        done = dict(pool.map(one, want))
    failed = {rid: why for rid, why in done.items() if why}
    body = json.dumps({"launcher_id": launcher, "roots": {str(r): h for r, h in posted.items()},
                       "not_served": sorted(failed)}, indent=1).encode() + b"\n"
    if not index.is_file() or index.read_bytes() != body:
        write(index, body)
    return {"posted": len(posted), "copied": len(done) - len(failed), "failed": failed,
            "new": sorted(set(failed) - known), "damaged": damaged(folder)}


def get(url: str) -> Optional[dict]:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "flpcr-manifest-copy/1.0"}), timeout=60) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="copy every posted root's manifest away from the server")
    p.add_argument("network", choices=sorted(SERVICES))
    p.add_argument("folder", type=pathlib.Path)
    p.add_argument("--cache", type=pathlib.Path, help="keep settled chain reads here between runs")
    a = p.parse_args(argv)

    from chia_wallet_sdk import Clvm

    from flpcr.chain.driver import Puzzles
    from flpcr.chain.resync import resync
    from flpcr.chain.settled import SettledStore
    from flpcr.nodes import NodeSet
    from flpcr.service.chain import NodeChain
    from flpcr.service.main import NODES

    service = SERVICES[a.network]
    listed = [d["launcher_id"] for d in get(service + "/api/v1/fleet")["distributors"]]
    kept = [d.name for d in a.folder.iterdir() if d.is_dir() and HEX.fullmatch(d.name)] if a.folder.is_dir() else []
    chain = NodeChain(NodeSet.from_env({}, NODES[a.network]), SettledStore(a.cache / f"settled-{a.network}.sqlite") if a.cache else None)
    bad = not listed
    for launcher in sorted(l for l in {*listed, *kept} if HEX.fullmatch(l)):
        try:
            roots = resync(chain.reader, Puzzles(Clvm()), bytes.fromhex(launcher)).roots
        except Exception as e:  # noqa: BLE001  one distributor's trouble does not stop the others' copies
            print(f"{launcher[:12]}: chain not read: {type(e).__name__}: {e}", flush=True)
            bad = True
            continue
        r = copy(launcher, {int(k): v["manifest_hash"] for k, v in roots.items()},
                 lambda lid, h: get(f"{service}/d/{lid}/api/v1/manifests/{h}"), a.folder)
        print(f"{launcher[:12]}: {r['posted']} posted, {r['copied']} copied now, {len(r['failed'])} not had", flush=True)
        for rid in r["new"]:
            print(f"  root {rid}: {r['failed'][rid]}")
        for name in r["damaged"]:
            print(f"  DAMAGED on disk: {name}")
        bad |= bool(r["new"] or r["damaged"])
    return int(bad)


if __name__ == "__main__":
    sys.exit(main())

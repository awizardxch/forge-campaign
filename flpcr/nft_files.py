"""Which NFTs of a `col1` collection a root counted, and since when: committed in the root's manifest.

An NFT's collection is named by its metadata file, which is on some web server or on IPFS, not on chain.
Whether anybody served the file when a root was made cannot be told later from the chain, so the root says it:

  * `counted`: every NFT of the collection the root counted, by launcher id, with the height it counts
    from: 0 for its mint, else the height its file was first verified at, when that came late;
  * `missing`: the DID's NFTs whose file nobody served yet. They earn nothing until they are counted.

An NFT of the DID in neither names another collection. With this a root is scored again to the mojo, also
after the files are gone. What a later root of the same distributor may change is narrow (`rules`): an NFT
once counted stays counted from the same height, and one that was missing counts from no earlier than the end
of the root it was missing from. So no root changes what an earlier one said.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, FrozenSet, Iterable, List, Optional, Tuple


class FilesDiffer(ValueError):
    """A root's record of the collection's NFTs is wrong: it breaks a rule, or a file says otherwise."""


@dataclass(frozen=True)
class NftFiles:
    counted: Dict[bytes, int] = field(default_factory=dict)
    missing: FrozenSet[bytes] = frozenset()

    def to_json(self) -> dict:
        return {"counted": {k.hex(): h for k, h in sorted(self.counted.items())},
                "missing": [k.hex() for k in sorted(self.missing)]}

    @classmethod
    def from_json(cls, data: dict) -> "NftFiles":
        counted = {bytes.fromhex(k): h for k, h in data["counted"].items()}
        if any(type(h) is not int or h < 0 for h in counted.values()):
            raise ValueError("a height an NFT counts from is not a height")
        if any(len(k) != 32 for k in (*counted, *map(bytes.fromhex, data["missing"]))):
            raise ValueError("an NFT is not named by its launcher id")
        return cls(counted, frozenset(map(bytes.fromhex, data["missing"])))


# The record of the last root that covered a collection, with the height it was made for.
Prior = Tuple[int, NftFiles]


def files_to_json(files: Dict[bytes, NftFiles]) -> dict:
    return {k.hex(): f.to_json() for k, f in sorted(files.items())}


def files_from_json(data: Optional[dict]) -> Dict[bytes, NftFiles]:
    return {bytes.fromhex(k): NftFiles.from_json(f) for k, f in (data or {}).items()}


def record(nfts: Iterable[Tuple[bytes, int, Optional[str], int]], named: str, before: int, prior: Optional[Prior]) -> NftFiles:
    """The record of a root whose holders are read below `before`. `nfts`: the DID's NFTs as (launcher id,
    height minted, collection its file names or None if nobody served it, height it was verified at if late)."""
    end, last = prior if prior is not None else (0, NftFiles())
    counted, missing = {}, set()
    for nft, minted, collection, verified in nfts:
        if minted >= before:
            continue
        if nft in last.counted:
            counted[nft] = last.counted[nft]  # settled, also if its file is gone since
        elif minted < end and nft not in last.missing:
            continue  # settled too: another collection's
        elif collection is None or verified >= before:
            missing.add(nft)
        elif collection == named:
            counted[nft] = max(verified, end) if minted < end else verified
    if any(k not in counted for k in last.counted):
        raise ValueError("an NFT the last root counted is not among the DID's: the collection was not read whole")
    found = NftFiles(counted, frozenset(missing))
    return last if prior is not None and found == last else found  # one object for many roots


def check(given: NftFiles, nfts: Iterable[Tuple[bytes, int, Optional[str], int]], named: str, before: int,
          prior: Optional[Prior]) -> Tuple[List[bytes], List[bytes]]:
    """Hold a root's record against the rules and against the files read here; FilesDiffer if it is wrong.
    Returns (NFTs it newly decided whose file cannot be read here, NFTs it calls missing whose file can)."""
    def refuse(nft: bytes, why: str):
        raise FilesDiffer(f"NFT {nft.hex()[:12]}… {why}")

    end, last = prior if prior is not None else (0, NftFiles())
    known = {nft: (minted, collection) for nft, minted, collection, _ in nfts if minted < before}
    for nft in (*given.counted, *given.missing):
        if nft not in known:
            refuse(nft, "is not one the DID had minted by then")
    for nft, since in last.counted.items():
        if given.counted.get(nft) != since:
            refuse(nft, "was counted by the root before, and not as it was")
    unread, served = [], []
    for nft, (minted, collection) in known.items():
        old = minted < end
        if nft in last.counted:
            if nft in given.missing:
                refuse(nft, "is both counted and missing")
            continue
        if old and nft not in last.missing:
            if nft in given.counted or nft in given.missing:
                refuse(nft, "was of another collection to the root before")
            continue
        since = given.counted.get(nft)
        if nft in given.missing:
            if since is not None:
                refuse(nft, "is both counted and missing")
            if collection is not None:
                served.append(nft)
            continue
        if collection is None:
            unread.append(nft)
        elif (collection == named) != (since is not None):
            refuse(nft, "is counted, and its file names another collection" if since is not None
                   else "is left out, and its file names the collection")
        if since is not None and (since >= before or (old and since < end)):
            refuse(nft, f"counts from block {since:,}, which is not a height this root may give it")
    return unread, served

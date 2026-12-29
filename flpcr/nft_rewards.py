"""Rewards that go with the NFT (PROTOTYPE).

A campaign with `Params.per_nft` pays each NFT, not each holder: a root names NFTs, by launcher id
(flpcr.merkle.nft_claim_leaf), and only the NFT's current holder can claim what it is owed
(contracts/puzzles/flpcr_v3/claim_nfts.rue). Rewards nobody claimed before a sale or a transfer are the new holder's."""

from __future__ import annotations

from typing import Iterable, List

from .sources import HolderEvent, NftSpan


def events(spans: Iterable[NftSpan], before: int, excluded=frozenset()) -> List[HolderEvent]:
    """Each NFT as a position of 1 under its own launcher id, for as long as an owner outside `excluded` holds it."""
    out: List[HolderEvent] = []
    for s in spans:
        if s.owner in excluded or s.start >= before:
            continue
        out.append(HolderEvent(s.start, s.launcher_id, +1))
        if s.end is not None and s.end < before:
            out.append(HolderEvent(s.end, s.launcher_id, -1))
    return sorted(out, key=lambda e: (e.height, e.puzzle_hash, e.delta))

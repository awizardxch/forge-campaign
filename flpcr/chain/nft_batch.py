"""Builds a batch claim for NFTs (revision 3; contracts/puzzles/flpcr_v3/claim_nfts.rue)."""

from __future__ import annotations

import hashlib
from bisect import bisect
from dataclasses import dataclass
from typing import Dict, List, Sequence, Tuple

from chia_wallet_sdk import Clvm, Program

from ..clvm import sha256tree
from ..merkle import NFT_CLAIM_TAG as TAG, nft_claim_leaf as nft_leaf  # noqa: F401
from .auth import MODE_PUZZLE_TO_ANY
from .driver import COMPILED, Action, Distributor, LeafCall
from .values import to_bytes, to_int, to_list

LEAF = "claim_nfts"
LINK, OWN = 0, 1  # kinds of run


def claim_id(d: Distributor, campaign_id: bytes, nfts: Sequence[bytes], to: bytes) -> bytes:
    """What a holder signs for: exactly these NFTs, paid together to `to`."""
    return sha256tree([TAG, d.launcher_id, campaign_id, to, sorted(nfts, key=lambda n: d.claim_key(campaign_id, n))])


def consent_conditions(d: Distributor, campaign_id: bytes, nfts: Sequence[bytes], to: bytes) -> List[list]:
    """What each NFT's own spend says, beside creating the NFT again: that it agrees, and that the reserve paid."""
    cid = claim_id(d, campaign_id, nfts, to)
    return [[66, MODE_PUZZLE_TO_ANY, b"n" + cid], [63, hashlib.sha256(d.reserve_full_ph + cid).digest()]]


@dataclass(frozen=True)
class Item:
    nft: bytes  # launcher id
    inner: bytes  # the NFT's inner puzzle hash
    cumulative: int
    proof: Tuple[int, list]

    def value(self, payee: int = 0):
        return (payee, (self.nft, (self.inner, (self.cumulative, (self.proof[0], list(self.proof[1]))))))


@dataclass(frozen=True)
class Payee:
    """One holder's claim, as signed: all of `items`, paid together to `to`."""

    to: bytes
    items: Sequence[Item]


@dataclass(frozen=True)
class NftClaimRequest(Payee):
    """A holder's signed claim as the sequencer takes it: `Distributor.sequence` puts it beside others'.
    Placed whole or not at all, since the signature covers which NFTs are claimed for together."""

    campaign_id: bytes = b""
    own_cost: int = 0  # what the spends that came with it cost the chain: the NFTs', and the fee's

    @property
    def key(self) -> tuple:
        """This request and no other: two may name the same NFTs, and one of them is not its holder's."""
        return ("nft", id(self))

    @property
    def cost(self) -> int:
        """What it adds to a bundle, a little over (measured 2026-12-28, 400 holders, a root of 100,000 NFTs)."""
        return CLAIM_COST + ITEM_COST * len(self.items) + self.own_cost


# An NFT's own spend is about 62M more, which `NftClaimRequest.own_cost` measures.
CLAIM_COST = 150_000_000
ITEM_COST = 25_000_000


@dataclass(frozen=True)
class Revealed:
    """What a confirmed `claim_nfts` says: who was paid for which NFTs, and the NFT slots it made."""

    campaign_id: bytes
    paid: List[Tuple[bytes, bytes, int, int]]  # (to, NFT, its cumulative now, mojos paid for it)
    writes: List[Tuple[bytes, Tuple[int, bytes]]]  # (key, (claimed, next)); a key can be written more than once


def revealed(solution: Program) -> Revealed:
    """Read back a solution the chain accepted, by the leaf's own rules: a run is RUN_OWN only for the atom 1."""
    _, campaign, payees, segs = to_list(solution)[:4]
    campaign_id, to = to_bytes(campaign), [to_bytes(p) for p in to_list(payees)]
    paid, writes = [], []

    def item(value: Program, claimed: int) -> Tuple[bytes, int]:
        place, rest = value.first(), value.rest()
        nft, cumulative = to_bytes(rest.first()), to_int(rest.rest().rest().first())
        paid.append((to[to_int(place)], nft, cumulative, cumulative - claimed))
        return sha256tree((campaign_id, nft)), cumulative

    for seg in to_list(segs):
        head, rest = seg.rest().first(), seg.rest().rest()
        claimed, nxt, items = to_int(rest.first()), to_bytes(rest.rest().first()), to_list(rest.rest().rest())
        first = item(head, claimed) if to_bytes(seg.first()) == bytes([OWN]) else (to_bytes(head), claimed)
        slots = [first, *(item(x, 0) for x in items)]
        for (key, amount), after in zip(slots, [*(k for k, _ in slots[1:]), nxt]):
            writes.append((key, (amount, after)))
    return Revealed(campaign_id, paid, writes)


def runs(d: Distributor, campaign_id: bytes, payees: Sequence[Payee]):
    """(the leaf's runs, the NFT slots as they will be)."""
    named = [(d.claim_key(campaign_id, i.nft), n, i) for n, p in enumerate(payees) for i in p.items]
    by_key = {k: (n, i) for k, n, i in named}
    if len(by_key) != len(named):
        raise ValueError("an NFT is named twice")
    keys = sorted(d.nft_claims)
    inserts: Dict[bytes, List[bytes]] = {}  # existing slot -> the first claims in its range
    for k in sorted(by_key):
        if k in d.nft_claims:
            inserts.setdefault(k, [])
        else:
            inserts.setdefault(keys[bisect(keys, k) - 1], []).append(k)
    out, updates = [], {}
    for k in sorted(inserts):
        rec, new = d.nft_claims[k], inserts[k]
        after = (rec.claimed, (rec.next, [by_key[x][1].value(by_key[x][0]) for x in new]))
        if k in by_key:
            n, item = by_key[k]
            out.append((OWN, (item.value(n), after)))
            claimed = item.cumulative
        else:
            out.append((LINK, (k, after)))
            claimed = rec.claimed
        links = [k, *new, rec.next]
        updates[k] = (claimed, links[1])
        updates.update({x: (by_key[x][1].cumulative, nxt) for x, nxt in zip(new, links[2:])})
    return out, updates


def claim_together(d: Distributor, h: int, campaign_id: bytes, payees: Sequence[Payee]) -> LeafCall:
    """Several holders' signed claims in one action. Nobody signs for the others being there."""
    segs, updates = runs(d, campaign_id, payees)
    return LeafCall(Action(LEAF, [h, campaign_id, [p.to for p in payees], segs]), nft_updates=updates)


def claim_nfts(d: Distributor, h: int, campaign_id: bytes, to: bytes, items: Sequence[Item]) -> LeafCall:
    return claim_together(d, h, campaign_id, [Payee(to, items)])

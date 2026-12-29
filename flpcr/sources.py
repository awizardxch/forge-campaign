"""What the engine reads from chain, behind one interface.

The live adapter (`live_source.LiveLpSource`) reads a full node or coinset.org:
  * holder events: every coin of a pool's LP CAT, walked from the V16 mint eve
    (`lp_crawl`), attributed to the inner puzzle hash its parent's spend names.
  * fee events: each spend of a Forge V16 pool (protocol 17; no older revision
    is served), read from its own puzzle reveal and solution (`v16_fees`). One
    event per `swap` action, weighted by the LP fee it paid valued in the pool's
    asset 0 (XCH when the pool holds it) at the pool's own pre-spend spot
    price, as an exact rational (SPEC section 6.1).
  * exclusions and forwarders: derived from the Forge registry, not configured
    by hand.
  * links: the operator's append-only address link log (SPEC section 6.8).

`FixtureSource` is the in-memory implementation the tests and the CLI use.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
from typing import Dict, List, Optional, Protocol, Set, Tuple

from .links import Link, link_from_json


@dataclass(frozen=True)
class NftSpan:
    """One NFT held by one owner over [start, end); `end` None: still, as far as was read."""

    launcher_id: bytes
    owner: bytes
    start: int
    end: Optional[int] = None


@dataclass(frozen=True)
class HolderEvent:
    height: int  # the balance change is in force from this height
    puzzle_hash: bytes
    delta: int  # mojos of the tracked asset; negative on spend


def fee_weight(value) -> Fraction:
    """A fee weight as an exact rational. An int or a Fraction is accepted;
    anything else, a float above all, is refused: a float's rounding differs
    between implementations, so two replays of one chain would disagree."""
    if isinstance(value, bool) or not isinstance(value, (int, Fraction)):
        raise TypeError(f"fee weight must be an int or a Fraction, not {type(value).__name__}")
    return Fraction(value)


def fee_weight_from_json(value) -> Fraction:
    """A JSON fee weight: an integer, or [numerator, denominator] for a rational."""
    if isinstance(value, list):
        if len(value) != 2 or not all(isinstance(x, int) and not isinstance(x, bool) for x in value):
            raise TypeError("a rational fee weight is [numerator, denominator], both integers")
        return Fraction(value[0], value[1])
    return fee_weight(value)


class Source(Protocol):
    def lp_asset(self, pool_launcher: bytes) -> bytes:
        """The LP CAT asset id of a Forge pool."""

    def holder_events(self, asset_id: bytes, before: int) -> List[HolderEvent]:
        """Every balance change of `asset_id` at heights < `before`, in height order."""

    def fee_events(self, pool_launcher: bytes, start: int, end: int) -> List[Tuple[int, Fraction]]:
        """(height, weight) for each fee-paying action of the pool in [start, end).
        Weights are exact (`fee_weight`); the engine refuses a float."""

    def nft_events(self, collection_id: bytes, before: int) -> List[HolderEvent]:
        """Every change in how many NFTs of a collection each owner holds, at
        heights < `before`: +1 when an NFT of the collection arrives at an owner
        puzzle hash (the NFT ownership layer's inner puzzle, as hinted), -1 when
        it leaves or ends. Collection = NFTs minted by the DID with this launcher id.
        A source with `nft_files(collection_id, before, prior, given)` also takes `counted`,
        the NFTs of a root's record (flpcr.nft_files), for collections that need one."""

    def nft_spans(self, collection_id: bytes, before: int) -> List[NftSpan]:
        """What `nft_events` counts, NFT by NFT: who held each one, from when to when. Only a
        campaign that pays per NFT reads it."""

    def links(self) -> List[Link]:
        """The operator's address link log, in log order (append-only,
        heights non-decreasing). Empty when nobody has linked."""

    def excluded(self, asset_id: bytes) -> Set[bytes]:
        """Puzzle hashes that hold `asset_id` but are never anyone's position:
        pool reserves, OFFER_MOD settlement coins, the zero-hash burn (the
        LOCKED_BURN floor), the dev fee address."""

    def forwarders(self, asset_id: bytes) -> Dict[bytes, bytes]:
        """Holders of `asset_id` that are wrappers, mapped to the asset that
        represents a share of the wrapper (a vault pool's LP CAT)."""


@dataclass
class FixtureSource:
    lp_assets: Dict[bytes, bytes] = field(default_factory=dict)
    events: Dict[bytes, List[HolderEvent]] = field(default_factory=dict)
    fees: Dict[bytes, List[Tuple[int, Fraction]]] = field(default_factory=dict)
    exclusions: Dict[bytes, Set[bytes]] = field(default_factory=dict)
    wrappers: Dict[bytes, Dict[bytes, bytes]] = field(default_factory=dict)
    nfts: Dict[bytes, List[HolderEvent]] = field(default_factory=dict)
    address_links: List[Link] = field(default_factory=list)
    spans: Dict[bytes, List[NftSpan]] = field(default_factory=dict)

    def nft_spans(self, collection_id: bytes, before: int) -> List[NftSpan]:
        return [s for s in self.spans.get(collection_id, []) if s.start < before]

    def links(self) -> List[Link]:
        return list(self.address_links)

    def lp_asset(self, pool_launcher: bytes) -> bytes:
        return self.lp_assets[pool_launcher]

    def holder_events(self, asset_id: bytes, before: int) -> List[HolderEvent]:
        return sorted(
            (e for e in self.events.get(asset_id, []) if e.height < before),
            key=lambda e: e.height,
        )

    def fee_events(self, pool_launcher: bytes, start: int, end: int) -> List[Tuple[int, Fraction]]:
        return sorted((h, fee_weight(w)) for h, w in self.fees.get(pool_launcher, []) if start <= h < end)

    def nft_events(self, collection_id: bytes, before: int) -> List[HolderEvent]:
        return sorted(
            (e for e in self.nfts.get(collection_id, []) if e.height < before),
            key=lambda e: e.height,
        )

    def excluded(self, asset_id: bytes) -> Set[bytes]:
        return set(self.exclusions.get(asset_id, set()))

    def forwarders(self, asset_id: bytes) -> Dict[bytes, bytes]:
        return dict(self.wrappers.get(asset_id, {}))

    @classmethod
    def from_json(cls, data: dict) -> "FixtureSource":
        h = bytes.fromhex
        return cls(
            lp_assets={h(k): h(v) for k, v in data.get("lp_assets", {}).items()},
            events={
                h(asset): [HolderEvent(e[0], h(e[1]), e[2]) for e in evs]
                for asset, evs in data.get("events", {}).items()
            },
            fees={
                h(k): [(height, fee_weight_from_json(w)) for height, w in v]
                for k, v in data.get("fees", {}).items()
            },
            exclusions={h(k): {h(x) for x in v} for k, v in data.get("exclusions", {}).items()},
            wrappers={
                h(k): {h(a): h(b) for a, b in v.items()} for k, v in data.get("wrappers", {}).items()
            },
            nfts={
                h(coll): [HolderEvent(e[0], h(e[1]), e[2]) for e in evs]
                for coll, evs in data.get("nfts", {}).items()
            },
            address_links=[link_from_json(x) for x in data.get("links", [])],
        )

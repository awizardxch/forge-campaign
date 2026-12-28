"""One NFT of a collection, found by its `col1` id through an explorer and proved on chain.

A quote for an NFT campaign has to know that the collection is there: that the DID named minted an NFT whose
metadata file names it, with the traits asked for. Reading everything the DID ever minted says so too, and
takes minutes to an hour, most of it over other collections: The Sketchies has 100 NFTs, its DID has 4,162
(2026-12-28). MintGarden lists a collection by its id, so one of its NFTs is looked at instead.

The explorer is never believed. It only names NFTs to look at: each is checked by the rules of
flpcr.chain.nfts, and its file against the hash it carries on chain. And nothing is paid from this. Roots are
scored from the whole of what the DID minted (flpcr.nft_crawl), so an NFT the explorer leaves out still earns.
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Callable, Iterator, Optional, Set

from chia_wallet_sdk import Address, Clvm

from .chain.nfts import _eve, _is_batch, _is_intermediate_launcher, _is_launcher, _is_placeholder
from .nft_crawl import CollectionCrawl, _file_of, read_file
from .nft_traits import Traits, matches, pairs_of

EXPLORERS = {"mainnet": "https://api.mintgarden.io", "testnet11": "https://api.testnet.mintgarden.io"}
PAGE = 50  # NFTs a request: with their metadata, well under fetch.MAX_BYTES
PAGES = 20  # looked through for the traits asked for
LOOK_AT = 3  # NFTs proved at most: one is enough, and another collection's never pass
SECONDS = 15.0  # nothing more is begun after: a quote holds the distributor meanwhile
FETCH_SECONDS = 6.0

Fetch = Callable[..., Optional[bytes]]


class Explorer:
    def __init__(self, base: str, fetch: Fetch, clock: Callable[[], float] = time.monotonic):
        self.base, self.fetch, self.clock = base.rstrip("/"), fetch, clock

    def _json(self, path: str) -> Optional[dict]:
        body = self.fetch(f"{self.base}{path}")
        try:
            doc = json.loads(body) if body else None
        except (ValueError, RecursionError):
            return None
        return doc if isinstance(doc, dict) else None

    def minted(self, did: bytes) -> Optional[int]:
        """How many NFTs the DID has minted, as the explorer counts; None when it does not say."""
        n = (self._json(f"/profile/{did.hex()}?include_counts=true") or {}).get("created_nfts_count")
        return n if type(n) is int and n >= 0 else None

    def listed(self, target: bytes, traits: Traits) -> Iterator[bytes]:
        """Launcher ids it lists under the collection id `target` and gives `traits`."""
        root = f"/collections/{Address(target, 'col').encode()}/nfts?include_metadata=true&size={PAGE}"
        cursor, seen = "", set()  # type: str, Set[str]
        for _ in range(PAGES):
            page = self._json(root + (f"&page={_quoted(cursor)}" if cursor else ""))
            items = page.get("items") if page else None
            if not isinstance(items, list) or not items:
                return
            for item in items:
                try:
                    launcher = bytes.fromhex(item["id"])
                    fits = len(launcher) == 32 and matches(traits, pairs_of(item.get("metadata")))
                except (TypeError, KeyError, ValueError, AttributeError):
                    continue
                if fits:
                    yield launcher
            cursor = page.get("next")
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                return
            seen.add(cursor)

    def shows(self, reader, target: bytes, did: bytes, named: str, traits: Traits, limit: int, most: int) -> bool:
        """Whether an NFT it lists is proved, from blocks up to `limit`, to be one a campaign for `target` with
        `traits` pays. False too when that cannot be told now, or the DID minted more than `most`."""
        until = self.clock() + SECONDS
        minted = self.minted(did)
        if minted is None or minted > most:
            return False
        looked = 0
        for launcher in self.listed(target, traits):
            if looked >= LOOK_AT or self.clock() > until:
                return False
            looked += 1
            if self._proved(reader, launcher, did, named, traits, limit, until):
                return True
        return False

    def _proved(self, reader, launcher_id: bytes, did: bytes, named: str, traits: Traits, limit: int, until: float) -> bool:
        clvm = Clvm()
        state = reader.coin_state(launcher_id)
        if not _spent(state, limit) or not _is_launcher(state.coin):
            return False
        found = _eve(reader, clvm, state.coin)
        if found is None or not _spent(found[0], limit):
            return False
        # Its first spend made the DID its owner, which the DID has to announce in the same block (the second
        # evidence of flpcr.chain.nfts), or a spend of the DID made it (the first).
        if found[1].info.current_owner != did and not _minted_by(reader, clvm, state, did, limit):
            return False
        file_hash, uris = _file_of(found[1])
        for uri in uris[:3] if file_hash else ():
            if self.clock() > until:
                break
            body = self.fetch(uri)
            if body is not None and hashlib.sha256(body).digest() == file_hash:
                collection, pairs = read_file(body)
                return collection == named and matches(traits, pairs)
        return False


def _quoted(text: str) -> str:
    from urllib.parse import quote
    return quote(text, safe="")


def _spent(state, limit: int) -> bool:
    return state is not None and state.spent_height is not None and state.spent_height <= limit


def _minted_by(reader, clvm: Clvm, launcher, did: bytes, limit: int) -> bool:
    """Whether a spend of the DID made the launcher, directly or through the coins flpcr.chain.nfts allows between
    them."""
    def up(state):
        parent = reader.coin_state(state.coin.parent_coin_info)
        return parent if _spent(parent, limit) else None

    def is_did(state) -> bool:
        return state.coin.amount % 2 == 1 and CollectionCrawl(did)._next_did(reader, state) is not None

    first = up(launcher)
    if first is None:
        return False
    if _is_intermediate_launcher(reader, clvm, first.coin):
        first = up(first)
    elif _is_placeholder(reader, clvm, first.coin):
        batch = up(first)
        if batch is None or not _is_batch(reader, clvm, batch.coin):
            return False
        first = up(batch)
    return first is not None and is_did(first)

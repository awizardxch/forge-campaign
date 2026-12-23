"""Every holder of a CAT that was issued once, read from the chain and proven complete.

A full node cannot list a CAT's holders, and a list from anyone else could leave some out. For a CAT
whose TAIL is `genesis_by_coin_id` neither is needed. Its asset id is that TAIL curried with the
issuing coin's id, so one hash proves which coin issued it, that nothing else ever can, and that none
of it can be melted. Every coin of it descends from that coin's spend, so walking forward from there
finds every holder, and the unspent amounts must add up to what was issued: `check` asserts it, and
no root is scored from a crawl where they do not.

Any other CAT (one that can be minted again) is refused (`NotSingleIssuance`): new coins could appear
anywhere, and nothing on chain says that all of them were found.

The issuance (eve) coins themselves are not anyone's position; holding starts with the coins they
create. A crawl reads only what is spent at or below a settled height, so a small reorg cannot leave
it holding something that did not happen.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Set, Tuple

from chia_wallet_sdk import Clvm, Coin, Constants, cat_puzzle_hash

from .lp_crawl import BURN_PUZZLE_HASH, OFFER_MOD_HASH, LpCoin, Rpc, _hex, cat_children
from .model import is_burned
from .sources import HolderEvent

CACHE_VERSION = 1
BATCH = 100
MAX_WALK = 5_000  # hops back to the issuance
NOT_HOLDERS = frozenset({OFFER_MOD_HASH})  # an offer mid-trade; and burned supply: model.is_burned
ADDRESSES_A_CALL = 20


class NotSingleIssuance(ValueError):
    """This CAT's holders cannot be proven from the chain."""


class TooMany(NotSingleIssuance):
    """More to read than a new campaign may ask for. Says nothing about a target already followed."""


class Incomplete(RuntimeError):
    """The coins found do not add up to what was issued."""


def issued_by(asset_id: bytes, coin_id: bytes, clvm: Optional[Clvm] = None) -> bool:
    """True if `coin_id` is the one coin that could ever issue `asset_id`."""
    clvm = clvm or Clvm()
    tail = clvm.deserialize(Constants.genesis_by_coin_id())
    return tail.curry([clvm.atom(coin_id)]).tree_hash() == asset_id


def _records(rpc: Rpc, endpoint: str, body: dict) -> List[dict]:
    out = rpc(endpoint, body)
    if out.get("success") is False:
        raise RuntimeError(f"{endpoint}: {out.get('error')}")
    return out.get("coin_records") or []


def _coin(rec: dict) -> Coin:
    c = rec["coin"]
    return Coin(_hex(c["parent_coin_info"]), _hex(c["puzzle_hash"]), int(c["amount"]))


def find_issuance(rpc: Rpc, asset_id: bytes, start: Optional[bytes] = None) -> bytes:
    """The coin that issued `asset_id`, by walking a coin's parents back until one proves itself.
    `start`: any coin of the CAT, or its issuing coin (a hint: whoever gave it is not trusted).
    Without one, the oldest coin at the burn address is walked."""
    clvm = Clvm()
    if start is None:
        burned = _records(rpc, "get_coin_records_by_puzzle_hash",
                          {"puzzle_hash": "0x" + cat_puzzle_hash(asset_id, BURN_PUZZLE_HASH).hex(), "include_spent_coins": False})
        if not burned:
            raise NotSingleIssuance("no coin of this CAT is known to start from")
        start = _coin(min(burned, key=lambda r: int(r["confirmed_block_index"]))).coin_id()
    coin_id = start
    for _ in range(MAX_WALK):
        if issued_by(asset_id, coin_id, clvm):
            return coin_id
        rec = next(iter(_records(rpc, "get_coin_records_by_names", {"names": ["0x" + coin_id.hex()], "include_spent_coins": True})), None)
        if rec is None or rec.get("coinbase"):  # by names: an unknown coin is an empty list, not an error
            break
        coin_id = _hex(rec["coin"]["parent_coin_info"])
    raise NotSingleIssuance("this CAT was not issued once by a single coin, so its holders cannot be proven complete")


@dataclass
class CatCrawl:
    asset_id: bytes
    genesis: bytes  # the issuing coin, proven by `issued_by`
    through: int = -1  # every spend at or below this height is read
    base: int = 0  # who held before this height is not known: the read began from a list (`from_list`)
    coins: Dict[bytes, LpCoin] = field(default_factory=dict)
    expanded: Set[bytes] = field(default_factory=set)
    eves: Set[bytes] = field(default_factory=set)
    # Children of the issuing coin not known to be coins of this CAT: change, or an eve nobody has
    # moved. Looked at again once spent.
    siblings: Dict[bytes, int] = field(default_factory=dict)  # coin id -> the height it was judged at, 0 if unspent

    def __post_init__(self) -> None:
        if not issued_by(self.asset_id, self.genesis):
            raise NotSingleIssuance("the issuing coin does not hash to this asset id")

    # --- a list of holders ------------------------------------------------------------------

    def to_list(self) -> dict:
        """The puzzle hashes of every coin of the CAT at `through` (the coins' own, so a revocable CAT's
        are right too): enough for `from_list` to start there."""
        held = {c.puzzle_hash.hex() for c in self.coins.values() if not c.spent}
        return {"asset_id": self.asset_id.hex(), "genesis": self.genesis.hex(), "height": self.through, "puzzle_hashes": sorted(held)}

    @classmethod
    def from_list(cls, rpc: Rpc, data: dict, workers: int = 4) -> "CatCrawl":
        """The CAT as it stood at the list's height, without its history before that.

        The list is not trusted. A coin counts only if the spend that made it was a spend of this CAT,
        so it is real; and real coins, all unspent at one height, that add up to everything ever issued
        are all of them. A list that misses a holder, or is made up, raises Incomplete."""
        height = int(data["height"])
        crawl = cls(bytes.fromhex(data["asset_id"]), bytes.fromhex(data["genesis"]), height, height)
        crawl._issuance(rpc, height)
        crawl.expanded |= crawl.eves
        phs = ["0x" + bytes.fromhex(a).hex() for a in data["puzzle_hashes"]]
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            asks = [{"puzzle_hashes": phs[i:i + ADDRESSES_A_CALL], "include_spent_coins": True, "end_height": height + 1}
                    for i in range(0, len(phs), ADDRESSES_A_CALL)]
            found = {}
            for recs in pool.map(lambda a: _records(rpc, "get_coin_records_by_puzzle_hashes", a), asks):
                for r in recs:
                    if int(r["confirmed_block_index"]) <= height and crawl._note(r, height) is None:
                        found[_coin(r).coin_id()] = r
            wanted = sorted({_coin(r).parent_coin_info for r in found.values()} - {crawl.genesis})
            parents = []
            for recs in pool.map(lambda p: _records(rpc, "get_coin_records_by_names",
                                                    {"names": ["0x" + k.hex() for k in p], "include_spent_coins": True}),
                                 [wanted[i:i + BATCH] for i in range(0, len(wanted), BATCH)]):
                for r in recs:
                    c = _coin(r)
                    parents.append(LpCoin(c.coin_id(), c.parent_coin_info, c.puzzle_hash, int(c.amount), None,
                                          int(r["confirmed_block_index"]), int(r["spent_block_index"])))
            for i in range(0, len(parents), BATCH):
                clvm = Clvm()
                for parent, spend in zip(parents[i:i + BATCH], list(pool.map(lambda c: crawl._spend(rpc, c), parents[i:i + BATCH]))):
                    for cat in crawl._children(clvm, parent, spend):
                        cid = cat.coin.coin_id()
                        if cid in found:
                            crawl.coins[cid] = LpCoin(cid, parent.coin_id, cat.coin.puzzle_hash, int(cat.coin.amount),
                                                      cat.info.p2_puzzle_hash, int(found[cid]["confirmed_block_index"]), 0)
        crawl.check()
        return crawl

    # --- reading ----------------------------------------------------------------------------

    def _spend(self, rpc: Rpc, coin: LpCoin) -> dict:
        out = rpc("get_puzzle_and_solution", {"coin_id": "0x" + coin.coin_id.hex(), "height": coin.spent})
        return out["coin_solution"]

    def _children(self, clvm: Clvm, coin: LpCoin, spend: dict) -> list:
        parent = Coin(coin.parent, coin.puzzle_hash, coin.amount)
        return [c for c in cat_children(clvm, parent, spend) if c.info.asset_id == self.asset_id]

    def _note(self, rec: dict, limit: int) -> Optional[int]:
        """The height the record says the coin was spent at, if at or below `limit`."""
        spent = int(rec.get("spent_block_index") or 0) if rec.get("spent") else 0
        return spent if 0 < spent <= limit else None

    def update(self, rpc: Rpc, limit: int, workers: int = 4, max_coins: Optional[int] = None,
               progress: Optional[Callable[["CatCrawl"], None]] = None) -> None:
        """Read every spend at or below `limit`. Interrupted, it carries on from where it was.
        `max_coins`: raise once the CAT has had more coins than this."""
        if limit <= self.through:
            return
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            self._issuance(rpc, limit)
            look = [k for k, c in self.coins.items() if not c.spent]
            while True:
                self._refresh(rpc, limit, pool, look)
                look = []  # then only the coins this pass finds
                todo = [c for k, c in self.coins.items() if c.spent and k not in self.expanded]
                if not todo:
                    break
                for i in range(0, len(todo), BATCH):
                    clvm = Clvm()  # one per batch: an allocator keeps everything it ever parsed
                    part = todo[i:i + BATCH]
                    # Only raw answers cross threads: the SDK's own objects stay on this one.
                    for coin, spend in zip(part, list(pool.map(lambda c: self._spend(rpc, c), part))):
                        for cat in self._children(clvm, coin, spend):
                            cid = cat.coin.coin_id()
                            if cid not in self.coins:
                                self.coins[cid] = LpCoin(cid, coin.coin_id, cat.coin.puzzle_hash, int(cat.coin.amount),
                                                         cat.info.p2_puzzle_hash, coin.spent, 0)
                                look.append(cid)
                        self.expanded.add(coin.coin_id)
                    if max_coins is not None and len(self.coins) > max_coins:
                        raise TooMany(f"this CAT has had more than {max_coins:,} coins, too many to follow")
                    if progress is not None:
                        progress(self)
        self.check()
        self.through = limit

    def _issuance(self, rpc: Rpc, limit: int) -> None:
        clvm = Clvm()
        for rec in _records(rpc, "get_coin_records_by_parent_ids",
                            {"parent_ids": ["0x" + self.genesis.hex()], "include_spent_coins": True}):
            coin = _coin(rec)
            cid, spent = coin.coin_id(), self._note(rec, limit)
            if cid in self.eves or self.siblings.get(cid):
                continue
            if spent is None:
                self.siblings[cid] = 0
                continue
            eve = LpCoin(cid, self.genesis, coin.puzzle_hash, int(coin.amount), None, int(rec["confirmed_block_index"]), spent)
            cat = clvm.deserialize(_hex(self._spend(rpc, eve)["puzzle_reveal"])).puzzle().parse_cat_info()
            if cat is not None and cat.info.asset_id == self.asset_id:
                self.siblings.pop(cid, None)
                self.eves.add(cid)
                self.coins[cid] = eve
            else:
                self.siblings[cid] = spent

    def _refresh(self, rpc: Rpc, limit: int, pool, live: List[bytes]) -> None:
        """What happened, by `limit`, to coins held as unspent."""
        parts = [live[i:i + BATCH] for i in range(0, len(live), BATCH)]
        for recs in pool.map(lambda p: _records(rpc, "get_coin_records_by_names",
                                                {"names": ["0x" + k.hex() for k in p], "include_spent_coins": True}), parts):
            for rec in recs:
                spent = self._note(rec, limit)
                if spent is not None:
                    self.coins[_coin(rec).coin_id()].spent = spent

    # --- what it says -----------------------------------------------------------------------

    @property
    def issued(self) -> int:
        return sum(self.coins[k].amount for k in self.eves)

    def check(self) -> None:
        held = sum(c.amount for c in self.coins.values() if not c.spent)
        if not self.eves or held != self.issued:
            raise Incomplete(f"CAT {self.asset_id.hex()[:12]}: {held:,} mojos found of {self.issued:,} issued")

    def events(self, before: Optional[int] = None) -> List[HolderEvent]:
        out = []
        for c in self.coins.values():
            if c.inner_ph is None or c.inner_ph in NOT_HOLDERS or is_burned(c.inner_ph) or (before is not None and c.created >= before):
                continue
            if c.spent == c.created:
                continue  # made and spent in one block: never held
            out.append(HolderEvent(c.created, c.inner_ph, c.amount))
            if c.spent and (before is None or c.spent < before):
                out.append(HolderEvent(c.spent, c.inner_ph, -c.amount))
        return sorted(out, key=lambda e: (e.height, e.puzzle_hash, e.delta))

    def balances(self) -> Dict[bytes, int]:
        bal: Dict[bytes, int] = {}
        for e in self.events():
            bal[e.puzzle_hash] = bal.get(e.puzzle_hash, 0) + e.delta
        return {k: v for k, v in bal.items() if v}

    def to_json(self) -> dict:
        return {"version": CACHE_VERSION, "asset_id": self.asset_id.hex(), "genesis": self.genesis.hex(), "through": self.through, "base": self.base,
                "coins": [c.to_json() for c in self.coins.values()], "expanded": sorted(k.hex() for k in self.expanded),
                "eves": sorted(k.hex() for k in self.eves), "siblings": {k.hex(): v for k, v in self.siblings.items()}}

    @classmethod
    def from_json(cls, data: dict) -> "CatCrawl":
        crawl = cls(bytes.fromhex(data["asset_id"]), bytes.fromhex(data["genesis"]), int(data["through"]), int(data.get("base", 0)))
        crawl.coins = {c.coin_id: c for c in map(LpCoin.from_json, data["coins"])}
        crawl.expanded = {bytes.fromhex(k) for k in data["expanded"]}
        crawl.eves = {bytes.fromhex(k) for k in data["eves"]}
        crawl.siblings = {bytes.fromhex(k): int(v) for k, v in data["siblings"].items()}
        return crawl

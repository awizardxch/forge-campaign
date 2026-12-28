"""`nfts.ChainReader` over a full node or coinset.org: the same three calls the
simulator answers, read from a live chain. With it, `ChainNftSource` reads a
real collection: every NFT its DID minted, and every owner each one has had.

Answers are cached: a spent coin never changes, and an unspent coin is
re-read only when asked again after `refresh`.

With a `settled` store (flpcr.chain.settled.SettledStore) and a `settled_height` (the highest
height no reorg can undo), what is spent at or below that height is also kept on disk and read
from there first, so a restart does not read a distributor's whole history from the node again.
A child list read from the store carries no spent heights (it may have been written while a child
was unspent): ask `coin_state` for a child's.
"""

from __future__ import annotations

from typing import Callable, Dict, List, Optional

from chia_wallet_sdk import Coin, CoinSpend, CoinState

from ..lp_crawl import Rpc, node_rpc
from .settled import SettledStore


def _hex(value: str) -> bytes:
    return bytes.fromhex(value.removeprefix("0x"))


def _state(rec: dict) -> CoinState:
    c = rec["coin"]
    coin = Coin(_hex(c["parent_coin_info"]), _hex(c["puzzle_hash"]), int(c["amount"]))
    spent = int(rec.get("spent_block_index") or 0) if rec.get("spent") else 0
    return CoinState(coin, spent or None, int(rec.get("confirmed_block_index") or 0))


class NodeTrails(RuntimeError):
    """The node has not reached a block the service already knows of: ask again shortly."""


class NodeReader:
    def __init__(self, rpc: Rpc, settled: Optional[SettledStore] = None,
                 settled_height: Optional[Callable[[], Optional[int]]] = None, two_sources: bool = False):
        """`two_sources`: `rpc` answers a coin's record from full-node peers but its children from the
        node (flpcr.service.chain), which may trail them. Then a spent coin with no children is a
        node that has not seen the spend yet (NodeTrails), and a child the node calls unspent is
        read again by name."""
        self.rpc = rpc
        self.two_sources = two_sources
        self.calls = 0
        self.settled = settled
        self.settled_height = settled_height
        self.from_store = 0  # answers the store gave instead of the node
        self._states: Dict[bytes, Optional[CoinState]] = {}
        self._children: Dict[bytes, List[CoinState]] = {}
        self._spends: Dict[bytes, Optional[CoinSpend]] = {}

    @classmethod
    def connect(cls, url: str) -> "NodeReader":
        return cls(node_rpc(url))

    def refresh(self) -> None:
        """Forget what may still change: unspent coins and their (empty) child lists, and an empty
        child list of a spent coin (a node that had not seen the spend yet)."""
        # A copy first: the fleet boots several distributors at once over one reader, and the HTTP
        # threads read through it too, so another thread may add an entry while this one looks.
        for k in [k for k, s in list(self._states.items()) if s is None or s.spent_height is None]:
            self._states.pop(k, None)
            self._children.pop(k, None)
        for k in [k for k, kids in list(self._children.items()) if not kids]:
            self._children.pop(k, None)

    def _call(self, endpoint: str, body: dict) -> dict:
        self.calls += 1
        return self.rpc(endpoint, body)

    def _is_settled(self, state: Optional[CoinState]) -> bool:
        """Spent at or below the settled height: nothing the node says about it can change."""
        if self.settled is None or self.settled_height is None or state is None or state.spent_height is None:
            return False
        try:
            below = self.settled_height()
        except Exception:  # noqa: BLE001 -- no height, no write; the read itself stands
            return False
        return below is not None and state.spent_height <= below

    def coin_state(self, coin_id: bytes) -> Optional[CoinState]:
        # The answer is held here, never read back from `_states`: another thread's `refresh` may have
        # dropped it meanwhile (the watcher checks while a root post waits, 2026-12-28).
        try:
            return self._states[coin_id]
        except KeyError:
            pass
        if self.settled is not None:
            kept = self.settled.state(coin_id)
            if kept is not None:
                self.from_store += 1
                self._states[coin_id] = kept
                return kept
        try:
            rec = self._call("get_coin_record_by_name", {"name": "0x" + coin_id.hex()}).get("coin_record")
        except RuntimeError:  # coinset answers "not found" as an error
            rec = None
        state = self._states[coin_id] = _state(rec) if rec else None
        if self._is_settled(state):
            self.settled.put_state(state)
        return state

    def coin_states(self, coin_ids: List[bytes], batch: int = 100) -> Dict[bytes, Optional[CoinState]]:
        """Many coins' records, a batch a read; None for one the node does not know."""
        wanted = list(dict.fromkeys(coin_ids))
        found: Dict[bytes, Optional[CoinState]] = {}  # held here, as in `coin_state`
        todo = []
        for k in wanted:
            try:
                found[k] = self._states[k]
            except KeyError:
                todo.append(k)
        for i in range(0, len(todo), batch):
            out = self._call("get_coin_records_by_names", {"names": ["0x" + k.hex() for k in todo[i:i + batch]],
                                                            "include_spent_coins": True})
            for state in (_state(r) for r in out.get("coin_records") or []):
                found[state.coin.coin_id()] = self._states[state.coin.coin_id()] = state
        return {k: found.get(k) for k in coin_ids}

    def children(self, coin_id: bytes) -> List[CoinState]:
        kids = self._children.get(coin_id)  # held here, as in `coin_state`
        if kids is None and self.settled is not None:
            kids = self.settled.children(coin_id)
            if kids is not None:
                self.from_store += 1
                self._children[coin_id] = kids
        if kids is None:
            # Read whether the parent is settled before its children: a child list is final only
            # once the parent's spend (which made every child) can no longer be undone.
            parent_settled = self.settled is not None and self._is_settled(self.coin_state(coin_id))
            out = self._call("get_coin_records_by_parent_ids",
                             {"parent_ids": ["0x" + coin_id.hex()], "include_spent_coins": True})
            kids = [_state(r) for r in out.get("coin_records") or []]
            if self.two_sources and not kids:
                state = self.coin_state(coin_id)
                if state is not None and state.spent_height is not None:
                    raise NodeTrails(f"coin {coin_id.hex()[:12]}… was spent at block {state.spent_height}, and the node "
                                     "does not show what it created yet; trying again shortly")
            for k in kids:
                if k.spent_height is not None or not self.two_sources:
                    self._states.setdefault(k.coin.coin_id(), k)
            self._children[coin_id] = kids
            if parent_settled:
                self.settled.put_children(coin_id, kids)
                for k in kids:  # a child list carries each child's record: keep the settled ones too
                    if self._is_settled(k):
                        self.settled.put_state(k)
        return kids

    def read_children(self, coin_ids: List[bytes], batch: int = 50, most: int = 2000) -> None:
        """Read many coins' child lists together, for `children` to answer from. Only what is sure to be
        whole is kept: an empty list, or an answer longer than `most`, is left for `children` to read alone."""
        if self.settled is not None:  # its rules for what to keep are `children`'s
            return
        todo = [k for k in dict.fromkeys(coin_ids) if k not in self._children]
        for i in range(0, len(todo), batch):
            asked = todo[i:i + batch]
            out = self._call("get_coin_records_by_parent_ids",
                             {"parent_ids": ["0x" + k.hex() for k in asked], "include_spent_coins": True})
            records = out.get("coin_records") or []
            if len(records) > most:
                continue
            found: Dict[bytes, List[CoinState]] = {}
            for kid in map(_state, records):
                found.setdefault(kid.coin.parent_coin_info, []).append(kid)
            for k in asked:
                if k not in found:
                    continue
                for kid in found[k]:
                    if kid.spent_height is not None or not self.two_sources:
                        self._states.setdefault(kid.coin.coin_id(), kid)
                self._children[k] = found[k]

    def coins_at(self, puzzle_hash: bytes) -> List[CoinState]:
        """Every coin ever made at one puzzle hash. Not kept: a list to look ahead by."""
        out = self._call("get_coin_records_by_puzzle_hash", {"puzzle_hash": "0x" + puzzle_hash.hex(), "include_spent_coins": True})
        return [_state(r) for r in out.get("coin_records") or []]

    def coin_spend(self, coin_id: bytes) -> Optional[CoinSpend]:
        if coin_id not in self._spends:
            state = self.coin_state(coin_id)
            if state is None or state.spent_height is None:
                return None
            if self.settled is not None:
                kept = self.settled.spend(coin_id, state.coin)
                if kept is not None:
                    self.from_store += 1
                    self._spends[coin_id] = kept
                    return kept
            sol = self._call("get_puzzle_and_solution",
                             {"coin_id": "0x" + coin_id.hex(), "height": state.spent_height})["coin_solution"]
            spend = self._spends[coin_id] = CoinSpend(state.coin, _hex(sol["puzzle_reveal"]), _hex(sol["solution"]))
            if self._is_settled(state):
                self.settled.put_spend(spend)
            return spend
        return self._spends[coin_id]

"""What the hosted service needs from a chain, behind one interface.

`NodeChain` talks to a full node or coinset.org. `SimChain` wraps the wallet
SDK's simulator, so the service's tests push exactly the bundles it would push
on testnet or mainnet: signed by its own keys, with the claimants' signatures
aggregated in.

`peak()` is the height a spend may name: the last *transaction* block, not the
peak (a spend naming a non-transaction height stays pending, see Forge's
"spend height is the last tx block").

`spent(coin_id)` is the service's cheap check that nobody else has moved the
singleton: one coin-record lookup, never cached for an unspent coin.
"""

from __future__ import annotations

import time
import urllib.error
from typing import List, Optional, Sequence, Tuple

from chia_wallet_sdk import Coin, CoinSpend, Signature, SpendBundle

from ..chain.node_reader import NodeReader
from ..chain.settled import SettledStore
from ..nodes import NO_ANSWER, as_nodes


def bundle_json(spends: Sequence[CoinSpend], signature: Signature) -> dict:
    return {
        "coin_spends": [{"coin": {"parent_coin_info": "0x" + s.coin.parent_coin_info.hex(),
                                  "puzzle_hash": "0x" + s.coin.puzzle_hash.hex(), "amount": s.coin.amount},
                         "puzzle_reveal": "0x" + s.puzzle_reveal.hex(), "solution": "0x" + s.solution.hex()}
                        for s in spends],
        "aggregated_signature": "0x" + signature.to_bytes().hex(),
    }


class PushRefused(RuntimeError):
    pass


class NodeBusy(PushRefused):
    """The node refused the bundle for its own state, not the bundle's: it is syncing, or its
    mempool is not up yet (owner, 2026-11-27: a claim was refused "NO_TRANSACTIONS_WHILE_SYNCING").
    Nothing about the spends is wrong, so nothing is marked suspect or refused: push again later."""


class NodeBehind(NodeBusy):
    """The node's newest block is too old to build a spend on: a spend asserts it lands before
    `h + HEIGHT_WINDOW`, so `h` read from a node that trails the chain by that much is refused
    on push (ASSERT_BEFORE_HEIGHT_ABSOLUTE_FAILED). Owner, 2026-12-18: coinset served the
    Hetzner service a node 40 blocks behind, and every claim pushed then was refused."""


# A spend's `h` is read from a node whose newest transaction block is at most this old. Ten
# minutes of chain is the whole window; four leave room for the push and a gap between blocks.
STALE_SECONDS = 240

# How many times more the usual node is asked after a stale answer: coinset may answer from another.
STALE_ASKS = 3


# What a full node answers when it takes no transactions at all for now.
NODE_BUSY_ERRORS = ("NO_TRANSACTIONS_WHILE_SYNCING", "MEMPOOL_NOT_INITIALIZED")

# A coin spent this many blocks below the node's peak is settled: kept on disk (flpcr.chain.settled).
# Chia's reorgs are a few blocks deep; 32 blocks is about 10 minutes of chain.
SETTLE_DEPTH = 32

# How long a peak read for the settled height is reused before it is read again.
SETTLE_PEAK_SECONDS = 60


def push_refusal(error: str) -> PushRefused:
    """The exception for a node's refusal: NodeBusy for the node's own state, else PushRefused."""
    return NodeBusy(error) if any(code in error for code in NODE_BUSY_ERRORS) else PushRefused(error)


class NodeChain:
    def __init__(self, node, settled: Optional[SettledStore] = None):
        """`node`: a node URL, or a flpcr.nodes.NodeSet (fallback nodes and coinset's key).
        `settled`: where reads that can no longer change are kept across restarts (main passes
        <FLPCR_CACHE_DIR>/settled-<network>.sqlite)."""
        self.nodes = as_nodes(node)
        self.url = self.nodes.primary
        self._peak_seen: Optional[int] = None
        self._peak_at = 0.0
        self.reader = NodeReader(self.rpc, settled, self.settled_height)

    def _saw_peak(self, h: int) -> None:
        self._peak_seen, self._peak_at = h, time.monotonic()

    def settled_height(self) -> Optional[int]:
        """The highest height no reorg can undo: the peak (read at most once a minute) less SETTLE_DEPTH."""
        if self._peak_seen is None or time.monotonic() - self._peak_at > SETTLE_PEAK_SECONDS:
            self.peak()
        return None if self._peak_seen is None else self._peak_seen - SETTLE_DEPTH

    def rpc(self, endpoint: str, body: dict, attempts: int = 3) -> dict:
        if endpoint == "push_tx":  # once, through every node (flpcr.nodes.NodeSet.push)
            return self.nodes.push(endpoint, body)
        return self.nodes.rpc(attempts)(endpoint, body)

    def peak(self) -> int:
        block = self.rpc("get_blockchain_state", {})["blockchain_state"]["peak"]
        if block.get("timestamp") is not None:  # a transaction block
            h = int(block["height"])
        else:
            h = int(block["prev_transaction_block_height"])
        self._saw_peak(h)
        return h

    def spend_height(self, max_age: float = STALE_SECONDS) -> int:
        """The peak to build a spend on: its transaction block, refused (NodeBehind) when that
        block is older than `max_age` seconds, which means the node trails the chain. A stale answer
        is one node's: every other route is asked, then the usual one again (coinset answers from
        several nodes), and the first fresh one is used and pushed through (NodeSet.prefer)."""
        h, stamp = self._tx_peak(self.rpc)
        age = time.time() - stamp
        self.nodes.prefer(None)
        if age > max_age:
            routes = self.nodes.routes()
            for route in [*routes[1:], *routes[:1] * STALE_ASKS]:
                try:
                    other, stamp = self._tx_peak(lambda endpoint, body: self.nodes.ask(route, endpoint, body))
                except (NO_ANSWER + (KeyError, TypeError, ValueError)):
                    continue  # this one cannot say
                if time.time() - stamp <= max_age:
                    self.nodes.prefer(route)
                    return other
                if other > h:
                    h, age = other, time.time() - stamp
            raise NodeBehind(f"the node's newest block ({h}) is {int(age)} s old: it trails the chain, and a "
                             "spend built on it would expire before it lands; trying again shortly")
        return h

    @staticmethod
    def _tx_peak(rpc) -> Tuple[int, int]:
        """A node's newest transaction block: (height, timestamp)."""
        block = rpc("get_blockchain_state", {})["blockchain_state"]["peak"]
        if block.get("timestamp") is not None:
            return int(block["height"]), int(block["timestamp"])
        h = int(block["prev_transaction_block_height"])
        return h, int(rpc("get_block_record_by_height", {"height": h})["block_record"]["timestamp"])

    def push(self, spends: Sequence[CoinSpend], signature: Signature) -> dict:
        try:
            verdict = self.rpc("push_tx", {"spend_bundle": bundle_json(spends, signature)})
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            # No answer (an HTTP 503 from a busy coinset): the node's state, not the bundle's.
            raise NodeBusy(f"the node did not answer the push ({e}); nothing is known to be spent, "
                           "try again shortly") from e
        if not verdict.get("success"):
            raise push_refusal(str(verdict.get("error") or verdict))
        return verdict

    def confirmed_at(self, coin_id: bytes) -> Optional[int]:
        state = self.reader.coin_state(coin_id)
        self.reader.refresh()
        return state.created_height if state is not None else None

    def in_mempool(self, bundle_id: bytes) -> Optional[bool]:
        """Whether the node's mempool holds the bundle `bundle_id` (its spend bundle hash): False
        only when the node says it does not ("Tx 0x... not in mempool"), None when it did not answer.
        A bundle the node took can leave its mempool unconfirmed (owner, 2026-12-18: an 11-claim
        joint claim at 5.5 mojos/cost was gone from a full mempool of zero-fee spam within minutes)."""
        try:
            self.rpc("get_mempool_item_by_tx_id", {"tx_id": "0x" + bundle_id.hex()}, attempts=1)
            return True
        except Exception as e:  # noqa: BLE001 -- a missing item and a failed read look alike here
            text = str(e).lower()
            return False if ("not in mempool" in text or "not in the mempool" in text) else None

    def spent(self, coin_id: bytes) -> bool:
        """True once the coin is spent on chain (a fresh lookup: the reader forgets unspent coins first)."""
        self.reader.refresh()
        state = self.reader.coin_state(coin_id)
        return state is not None and state.spent_height is not None

    def unspent_at(self, puzzle_hashes: Sequence[bytes]) -> List[Coin]:
        out = self.rpc("get_coin_records_by_puzzle_hashes",
                       {"puzzle_hashes": ["0x" + ph.hex() for ph in puzzle_hashes], "include_spent_coins": False})
        coins = []
        for r in out.get("coin_records") or []:
            c = r["coin"]
            coins.append(Coin(bytes.fromhex(c["parent_coin_info"][2:]), bytes.fromhex(c["puzzle_hash"][2:]), int(c["amount"])))
        return coins

    def hinted(self, hint: bytes) -> List[Coin]:
        """Every coin, spent or not, created with `hint` as its first memo (the fleet's discovery of
        launches made for this host, flpcr.build_pin.BuildPin.hint)."""
        out = self.rpc("get_coin_records_by_hint", {"hint": "0x" + hint.hex(), "include_spent_coins": True})
        coins = []
        for r in out.get("coin_records") or []:
            c = r["coin"]
            coins.append(Coin(bytes.fromhex(c["parent_coin_info"].removeprefix("0x")),
                              bytes.fromhex(c["puzzle_hash"].removeprefix("0x")), int(c["amount"])))
        return coins


class SimChain:
    """The simulator as a chain: every push is a block."""

    def __init__(self, sim):
        self.sim = sim
        self.reader = sim

    def peak(self) -> int:
        return self.sim.height()

    def spend_height(self, max_age: float = STALE_SECONDS) -> int:
        return self.peak()  # the simulator is the chain: never behind

    def push(self, spends: Sequence[CoinSpend], signature: Signature) -> dict:
        try:
            self.sim.new_transaction(SpendBundle(list(spends), signature))
        except ValueError as e:
            raise PushRefused(str(e)) from e
        return {"success": True}

    def confirmed_at(self, coin_id: bytes) -> Optional[int]:
        state = self.sim.coin_state(coin_id)
        return state.created_height if state is not None else None

    def in_mempool(self, bundle_id: bytes) -> Optional[bool]:
        return None  # every push is a block: nothing ever waits in a mempool here

    def spent(self, coin_id: bytes) -> bool:
        state = self.sim.coin_state(coin_id)
        return state is not None and state.spent_height is not None

    def unspent_at(self, puzzle_hashes: Sequence[bytes]) -> List[Coin]:
        return [coin for ph in puzzle_hashes for coin in self.sim.unspent_coins(ph, False)]

    def hinted(self, hint: bytes) -> List[Coin]:
        out = []
        for coin_id in self.sim.hinted_coins(hint):
            state = self.sim.coin_state(coin_id)
            if state is not None:
                out.append(state.coin)
        return out

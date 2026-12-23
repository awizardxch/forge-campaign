"""What the hosted service needs from a chain, behind one interface.

`NodeChain` talks to a full node or coinset.org. `SimChain` wraps the wallet
SDK's simulator, so the service's tests push exactly the bundles it would push
on testnet or mainnet: signed by its own keys, with the claimants' signatures
aggregated in.

`peak()` is the height a spend may name: the last *transaction* block, not the
peak (a spend naming a non-transaction height stays pending, see Forge's
"spend height is the last tx block").

`NodeChain` reads coins from the Forge router's full-node peers first when it is given them
(flpcr.peer_reads), and from its node whenever they do not answer. Every push goes to the node, so
the node has the last word on what a spend may build on:

  * an unspent coin the peers show is used only once the node is well past the block that made it
    (NODE_HAS_DEPTH); until then the node itself is asked. That a coin is spent is believed at once;
  * a bundle in a block by the peers' word (`landed`) is waited for, not acted on, until the node
    shows it too: the next spend builds on its coins;
  * `spend_height` is the node's own unless the node trails the chain.

`spent(coin_id)` is the service's cheap check that nobody else has moved the
singleton: one coin-record lookup, never cached for an unspent coin.
"""

from __future__ import annotations

import threading
import time
import urllib.error
from typing import List, Optional, Sequence, Tuple

from chia_wallet_sdk import Coin, CoinSpend, Signature, SpendBundle

from ..chain.node_reader import NodeReader, NodeTrails
from ..chain.settled import SettledStore
from ..nodes import BEHIND_REFUSALS, NO_ANSWER, as_nodes
from ..peer_reads import PeerReads, newest_unspent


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


class NodeBehind(NodeBusy, NodeTrails):
    """The node's newest block is too old to build a spend on: a spend asserts it lands before
    `h + HEIGHT_WINDOW`, so `h` read from a node that trails the chain by that much is refused
    on push (ASSERT_BEFORE_HEIGHT_ABSOLUTE_FAILED). Owner, 2026-12-18: coinset served the
    Hetzner service a node 40 blocks behind, and every claim pushed then was refused."""


# A spend's `h` is read from a node whose newest transaction block is at most this old. Ten
# minutes of chain is the whole window; four leave room for the push and a gap between blocks.
STALE_SECONDS = 240

# How many times more the usual node is asked after a stale answer: coinset may answer from another.
STALE_ASKS = 3


# A coin made this many blocks below the node's newest block is one the node has: coinset is several
# servers, not all at one height.
NODE_HAS_DEPTH = 4

# How far below the peers' newest block a claim's height is set when the node trails. A peer announces
# every block, and a spend may name only a height the last TRANSACTION block has reached. Over the
# 20,000 mainnet blocks to 9,751,439 that block was at most 8 behind the newest. 12 leaves room for
# the node taking the push to be a few blocks behind the peers, and 20 of the 32-block window to land in.
PEER_PEAK_MARGIN = 12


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
    def __init__(self, node, settled: Optional[SettledStore] = None, peers: Optional[PeerReads] = None):
        """`node`: a node URL, or a flpcr.nodes.NodeSet (fallback nodes and coinset's key).
        `settled`: where reads that can no longer change are kept across restarts (main passes
        <FLPCR_CACHE_DIR>/settled-<network>.sqlite).
        `peers`: the router's full-node peers, asked before the node for coin reads."""
        self.nodes = as_nodes(node)
        self.url = self.nodes.primary
        self._peak_seen: Optional[int] = None
        self._peak_at = 0.0
        self.peers = peers
        self._past_node = threading.local()  # .named: this thread's spend height is past the node's own
        self.reader = NodeReader(self.read, settled, self.settled_height, two_sources=peers is not None)

    def _saw_peak(self, h: int) -> None:
        self._peak_seen, self._peak_at = h, time.monotonic()

    def settled_height(self) -> Optional[int]:
        """The highest height no reorg can undo: the peak (read at most once a minute) less SETTLE_DEPTH."""
        if self._peak_seen is None or time.monotonic() - self._peak_at > SETTLE_PEAK_SECONDS:
            self.peak()
        return None if self._peak_seen is None else self._peak_seen - SETTLE_DEPTH

    def read(self, endpoint: str, body: dict) -> dict:
        """A coin read: the peers' answer where they give one the node is known to have caught up
        with, else the node's."""
        out = self.peers.read(endpoint, body) if self.peers is not None else None
        if out is not None:
            newest = newest_unspent(out)
            if newest == 0 or self._node_has(newest):
                return out
        return self.rpc(endpoint, body)

    def node_alone(self) -> NodeReader:
        """A reader that never asks the peers: the chain as the node has it, behind or not. A service
        with no state yet boots on it when the peers know of a spend the node lacks
        (CampaignService.boot); every spend is still built only after `spent` asks both."""
        return NodeReader(self.rpc, self.reader.settled, self.settled_height)

    def _node_has(self, height: int) -> bool:
        """Whether the node is far enough past `height` to have a coin made there (its height is read
        at most once a minute)."""
        if self._peak_seen is None or time.monotonic() - self._peak_at > SETTLE_PEAK_SECONDS:
            try:
                self.peak()
            except Exception:  # noqa: BLE001 -- no height: the read itself goes to the node
                return False
        return self._peak_seen is not None and height + NODE_HAS_DEPTH <= self._peak_seen

    def landed(self, coin_id: bytes) -> bool:
        """Whether two peers show the coin on chain, whatever the node says. Never a reason to build on it."""
        return self.peers is not None and self.peers.read("get_coin_record_by_name", {"name": "0x" + coin_id.hex()}) is not None

    def rpc(self, endpoint: str, body: dict, attempts: int = 3) -> dict:
        if endpoint == "push_tx":  # once, through every node (flpcr.nodes.NodeSet.push)
            return self.nodes.push(endpoint, body, every_route=getattr(self._past_node, "named", False))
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
        """The height a claim names. The node's own newest transaction block while the node keeps up:
        it is exact, and the node taking the push has reached it. When its block is old, the peers
        say which it is: a quiet chain (they are no more than PEER_PEAK_MARGIN further), and the
        node's height stands; or a node that trails, and the height is the peers' newest block less
        PEER_PEAK_MARGIN. `push` then tries every route to a node and takes "not that far yet" for the
        node's state. Without peers, or with peers behind the node: NodeBehind.

        Never for a root (`root_height`)."""
        self._past_node.named = False
        try:
            return self._node_spend_height(max_age)
        except NO_ANSWER + (NodeBehind,):
            top = self.peers.peak() if self.peers is not None else None
            seen = self._peak_seen or 0
            if top is None or top < seen:
                raise
            if top - PEER_PEAK_MARGIN <= seen:
                return seen
            self._past_node.named = True
            return top - PEER_PEAK_MARGIN

    def root_height(self, max_age: float = STALE_SECONDS) -> int:
        """The height a root post is built at: the usual node's own, refused (NodeBehind) when it is
        stale. A root pays for every block up to 32 below it (FLPCR_ROOT_MARGIN), from an LP crawl read through this same
        route; a height from anywhere fresher could close a root over blocks the crawl has not seen."""
        self._past_node.named = False
        h, stamp = self._tx_peak(self.rpc)
        self._saw_peak(h)
        if time.time() - stamp > max_age:
            raise NodeBehind(f"the node's newest block ({h}) is {int(time.time() - stamp)} s old: it trails the chain")
        return h

    def _node_spend_height(self, max_age: float) -> int:
        """The peak to build a spend on: its transaction block, refused (NodeBehind) when that
        block is older than `max_age` seconds, which means the node trails the chain. A stale answer
        is one node's: every other route is asked, then the usual one again (coinset answers from
        several nodes), and the first fresh one is used and pushed through (NodeSet.prefer)."""
        h, stamp = self._tx_peak(self.rpc)
        self._saw_peak(h)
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
            if getattr(self._past_node, "named", False) and any(code in str(verdict.get("error")) for code in BEHIND_REFUSALS):
                raise NodeBehind(f"every node this service pushes through trails the chain ({verdict.get('error')}); "
                                 "trying again shortly")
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
        out = self.read("get_coin_records_by_puzzle_hashes",
                        {"puzzle_hashes": ["0x" + ph.hex() for ph in puzzle_hashes], "include_spent_coins": False})
        coins = []
        for r in out.get("coin_records") or []:
            c = r["coin"]
            coins.append(Coin(bytes.fromhex(c["parent_coin_info"][2:]), bytes.fromhex(c["puzzle_hash"][2:]), int(c["amount"])))
        return coins

    def hinted(self, hint: bytes) -> List[Coin]:
        """Every coin, spent or not, created with `hint` as its first memo (the fleet's discovery of
        launches made for this host, flpcr.build_pin.BuildPin.hint)."""
        out = self.read("get_coin_records_by_hint", {"hint": "0x" + hint.hex(), "include_spent_coins": True})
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

    def root_height(self, max_age: float = STALE_SECONDS) -> int:
        return self.peak()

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

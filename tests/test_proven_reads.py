"""Coin records that trail the node's own height (flpcr.proven_reads).

`TrailingNode` is the simulator behind a full node's RPC names, its blocks at the tip and its coin
records as they were at `frozen`: what coinset answers when one of its servers, or its index of coins,
is behind. Before this, a root counted such records as if they were current."""

import threading
import pathlib
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
try:
    from chia_wallet_sdk import Coin, Simulator
    HAVE_CHAIN = True
except ImportError:
    HAVE_CHAIN = False
if HAVE_CHAIN:
    from sim_rpc import SimRpc, issue_cat, send_cat
    from test_holders import Base
    from flpcr.chain.node_reader import NodeReader, NodeTrails
    from flpcr.holders import HolderIndex
    from flpcr.proven_reads import RECENT_BLOCKS, TRIES, CurrentReads, find_proof

FARMER = b"\xfa" * 32


def hx(b):
    return "0x" + b.hex()


class TrailingNode(SimRpc if HAVE_CHAIN else object):
    """`tx_every`: only heights it divides are transaction blocks, each with one reward coin."""

    def __init__(self, sim, tx_every=1):
        super().__init__(sim)
        self.frozen, self.tx_every, self.asked, self.flips = None, tx_every, [], 0

    def reward(self, height):
        return Coin(b"\xcc" * 16 + height.to_bytes(16, "big"), FARMER, 875_000_000_000)

    def _reward_rec(self, height):
        c = self.reward(height)
        return {"coin": {"parent_coin_info": hx(c.parent_coin_info), "puzzle_hash": hx(c.puzzle_hash), "amount": int(c.amount)},
                "confirmed_block_index": height, "spent": True, "spent_block_index": height + 1}

    def _block(self, h):
        tx = h % self.tx_every == 0
        c = self.reward(h)
        return {"height": h, "prev_transaction_block_height": (h - 1) // self.tx_every * self.tx_every,
                "reward_claims_incorporated": [{"parent_coin_info": hx(c.parent_coin_info), "puzzle_hash": hx(c.puzzle_hash),
                                                "amount": int(c.amount)}] if tx else None}

    def __call__(self, endpoint, body):
        self.asked.append((endpoint, body))
        tip = self.sim.height() - 1
        if endpoint == "get_block_records":
            return {"success": True, "block_records": [self._block(h) for h in range(body["start"], min(body["end"], tip + 1))]}
        if endpoint == "get_block_record_by_height":
            return {"success": True, "block_record": self._block(body["height"])}
        out = super().__call__(endpoint, body)
        if "coin_records" not in out and "coin_record" not in out:
            return out
        at = tip if self.frozen is None else self.frozen
        if self.flips:  # the next answers come from a server at the tip
            self.flips -= 1
            if not self.flips:
                self.frozen = None
        records = out.get("coin_records", [out.get("coin_record")])
        heights = [h for h in range(tip + 1) if h % self.tx_every == 0]
        if endpoint == "get_coin_records_by_names":
            records += [self._reward_rec(h) for h in heights if hx(self.reward(h).coin_id()) in body["names"]]
        elif endpoint == "get_coin_records_by_parent_ids":
            records += [self._reward_rec(h) for h in heights if hx(self.reward(h).parent_coin_info) in body["parent_ids"]]
        elif endpoint == "get_coin_records_by_puzzle_hashes" and hx(FARMER) in body["puzzle_hashes"]:
            records += [self._reward_rec(h) for h in heights]
        seen = []
        for r in records:
            if not body.get("start_height", 0) <= r["confirmed_block_index"] <= at:
                continue
            seen.append({**r, "spent": False, "spent_block_index": 0} if r["spent_block_index"] > at else r)
        return {"success": True, "coin_records": seen}


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk missing")
class TestCurrentReads(Base if HAVE_CHAIN else unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.node = TrailingNode(self.sim)
        self.waits = []
        self.asset, self.genesis, self.cat = issue_cat(self.sim, self.clvm, 1000, self.alice.puzzle_hash, self.kit)
        self.blocks(10)

    def reads(self, margin=5, strict=True):
        return CurrentReads(self.node, margin, strict, self.waits.append)

    def by_name(self, reads, coin):
        return reads("get_coin_records_by_names", {"names": [hx(coin.coin_id())], "include_spent_coins": True})["coin_records"]

    def test_answers_are_what_the_node_says_without_the_proof(self):
        reads, coin = self.reads(), self.cat.coin
        same = {"names": [hx(coin.coin_id())], "include_spent_coins": True}
        self.assertEqual(reads("get_coin_records_by_names", same)["coin_records"], self.node("get_coin_records_by_names", same)["coin_records"])
        same = {"parent_ids": [hx(coin.parent_coin_info)], "include_spent_coins": True}
        self.assertEqual(reads("get_coin_records_by_parent_ids", same)["coin_records"],
                         self.node("get_coin_records_by_parent_ids", same)["coin_records"])
        same = {"puzzle_hash": hx(coin.puzzle_hash), "include_spent_coins": True}
        self.assertEqual(reads("get_coin_records_by_puzzle_hash", same)["coin_records"],
                         self.node("get_coin_records_by_puzzle_hash", same)["coin_records"])
        self.assertEqual(NodeReader(reads).coin_state(coin.coin_id()).coin.coin_id(), coin.coin_id())
        self.assertIsNone(NodeReader(reads).coin_state(b"\x01" * 32), "a coin nobody made")
        self.assertEqual(self.waits, [])

    def test_unspent_only_stays_unspent_only(self):
        reads = self.reads()
        send_cat(self.sim, self.clvm, self.cat, self.alice, [(self.bob.puzzle_hash, 1000)])
        self.blocks(6)
        body = {"names": [hx(self.cat.coin.coin_id())], "include_spent_coins": False}
        self.assertEqual(reads("get_coin_records_by_names", body)["coin_records"], [])

    def test_records_that_trail_are_refused(self):
        spent_at = self.sim.height()
        send_cat(self.sim, self.clvm, self.cat, self.alice, [(self.bob.puzzle_hash, 1000)])
        self.blocks(8)
        self.node.frozen = spent_at - 1  # the node's height covers the spend; its coin records do not
        self.assertFalse(self.node("get_coin_records_by_names", {"names": [hx(self.cat.coin.coin_id())], "include_spent_coins": True})
                         ["coin_records"][0]["spent"], "nothing in the answer shows it")
        for ask in (lambda r: self.by_name(r, self.cat.coin),
                    lambda r: r("get_coin_records_by_parent_ids", {"parent_ids": [hx(self.cat.coin.coin_id())], "include_spent_coins": True}),
                    lambda r: r("get_coin_records_by_puzzle_hash", {"puzzle_hash": hx(self.cat.coin.puzzle_hash), "include_spent_coins": True}),
                    lambda r: r("get_coin_record_by_name", {"name": hx(self.cat.coin.coin_id())})):
            self.waits.clear()
            with self.assertRaises(NodeTrails):
                ask(self.reads())
            self.assertEqual(len(self.waits), TRIES - 1)
        self.node.frozen = None
        self.assertTrue(self.by_name(self.reads(), self.cat.coin)[0]["spent"])

    def test_records_a_few_blocks_behind_that_still_cover_the_root_pass(self):
        reads = self.reads(margin=5)
        self.node.frozen = self.tip() - 5
        self.assertEqual(len(self.by_name(reads, self.cat.coin)), 1)
        self.assertEqual(reads.through, self.tip() - 5)
        self.node.frozen -= 1
        with self.assertRaises(NodeTrails):
            self.by_name(self.reads(margin=5), self.cat.coin)

    def test_another_server_may_answer_the_next_ask(self):
        self.node.frozen, self.node.flips = 1, 1
        self.assertEqual(len(self.by_name(self.reads(), self.cat.coin)), 1)
        self.assertEqual(len(self.waits), 1)

    def test_blocks_without_transactions_prove_nothing_by_themselves(self):
        self.blocks(30)
        self.node.tx_every = 7
        tip = self.tip()
        for margin in range(0, 15):
            low, proof = tip - margin, find_proof(self.node, tip, margin)
            self.assertEqual(proof.height % 7, 0)
            self.assertGreaterEqual(proof.through, low)
            self.assertFalse([h for h in range(proof.height + 1, low + 1) if h % 7 == 0], "a transaction block it says nothing of")

    def test_a_node_that_does_not_show_its_blocks_proves_nothing(self):
        self.node.tx_every = 1000
        for blocks in ([], [self.node._block(self.tip() - 5)]):
            node = lambda e, b, blocks=blocks: {"block_records": blocks} if e == "get_block_records" else self.node(e, b)  # noqa: E731
            with self.assertRaises(NodeTrails):
                find_proof(node, self.tip(), 5)

    def test_a_height_read_again_asks_more_of_the_answers(self):
        reads = self.reads()
        reads("get_blockchain_state", {})
        first = reads.through
        self.node.frozen = first
        self.blocks(3)
        self.by_name(reads, self.cat.coin)  # still covers what was asked of it
        reads("get_blockchain_state", {})
        self.assertEqual(reads.through, first + 3)
        with self.assertRaises(NodeTrails):
            self.by_name(reads, self.cat.coin)

    def test_a_puzzle_hash_is_read_whole_and_its_newest_blocks_with_the_proof(self):
        self.reads()("get_coin_records_by_puzzle_hash", {"puzzle_hash": hx(self.cat.coin.puzzle_hash), "include_spent_coins": True})
        whole, recent = [b for e, b in self.node.asked if "puzzle_hash" in e]
        self.assertNotIn("start_height", whole)
        self.assertEqual(recent["puzzle_hashes"], [hx(self.cat.coin.puzzle_hash), hx(FARMER)])
        self.assertEqual(recent["start_height"], max(0, self.tip() - 5 - RECENT_BLOCKS))

    def test_a_coin_only_the_newest_blocks_show_is_not_missed(self):
        """The whole history from a server that trails, the newest blocks from one that does not."""
        body = {"puzzle_hash": hx(self.cat.coin.puzzle_hash), "include_spent_coins": True}
        reads = self.reads()
        reads("get_blockchain_state", {})
        made = self.sim.coin_state(self.cat.coin.coin_id()).created_height
        self.node.frozen, self.node.flips = made - 1, 1  # the first answer only
        self.assertEqual(len(reads("get_coin_records_by_puzzle_hash", body)["coin_records"]), 1)
        self.assertEqual(self.waits, [])

    def test_not_strict_answers_all_the_same_and_says_so(self):
        reads = self.reads(strict=False)
        reads.begin()
        self.by_name(reads, self.cat.coin)
        self.assertEqual(reads.through, self.tip() - 5)
        now, self.node.frozen = self.node.frozen, self.tip() - 6
        self.assertEqual(len(self.by_name(reads, self.cat.coin)), 1)
        self.assertIsNone(reads.through)
        waited = len(self.waits)
        self.node.frozen = now
        self.by_name(reads, self.cat.coin)
        self.assertIsNone(reads.through, "one bad answer is one too many")
        self.assertEqual(len(self.waits), waited, "and nothing more is waited for")
        reads.begin()
        self.by_name(reads, self.cat.coin)
        self.assertEqual(reads.through, self.tip() - 5)

    def test_not_strict_survives_a_node_without_block_records(self):
        def old(endpoint, body):
            if endpoint == "get_block_records":
                raise RuntimeError("no such call")
            return self.node(endpoint, body)
        reads = CurrentReads(old, 5, False, self.waits.append)
        reads.begin()
        self.assertEqual(len(self.by_name(reads, self.cat.coin)), 1)
        self.assertIsNone(reads.through)
        with self.assertRaises(RuntimeError):
            self.by_name(CurrentReads(old, 5, True, self.waits.append), self.cat.coin)

    def test_a_cats_holders_are_not_read_from_records_that_trail(self):
        """The bug: the index took the node's height for how far its coin records go."""
        def index(rpc):
            return HolderIndex(rpc, pathlib.Path(tempfile.mkdtemp(dir=self.dir)), 5, lambda a: self.genesis, background=False)

        def held(ix, before):
            out = {}
            for e in ix.cat_events(self.asset, before):
                out[e.puzzle_hash] = out.get(e.puzzle_hash, 0) + e.delta
            return {k: v for k, v in out.items() if v}
        spent_at = self.sim.height()
        send_cat(self.sim, self.clvm, self.cat, self.alice, [(self.bob.puzzle_hash, 1000)])
        self.blocks(12)
        self.node.frozen = spent_at - 1
        before = spent_at + 3
        self.assertEqual(held(index(self.node), before), {self.alice.puzzle_hash: 1000}, "Alice sold, and was paid")
        ix = index(self.reads())
        with self.assertRaises(NodeTrails):
            held(ix, before)
        self.node.frozen = None
        self.assertEqual(held(ix, before), {self.bob.puzzle_hash: 1000}, "and the same index goes on once they catch up")


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk missing")
class TestLiveSourceProof(unittest.TestCase):
    """live_source_factory: what an LP crawl is known to hold, for the root that asks."""

    def setUp(self):
        import flpcr.service.main as main
        from flpcr.model import Kind, Params
        self.Kind, self.main = Kind, main
        self.sim = Simulator()
        for _ in range(60):
            self.sim.create_block()
        self.node = TrailingNode(self.sim)
        self.lp = types.SimpleNamespace(lp_asset=lambda pool: pool, rpc=None, lock=threading.RLock(), refresh=lambda assets: [
            self.lp.rpc("get_coin_records_by_names", {"names": [hx(a) for a in assets], "include_spent_coins": True})])
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with mock.patch.object(main.LiveLpSource, "connect", lambda *a, **k: self.lp), mock.patch.object(main, "node_rpc", lambda n: self.node), \
                mock.patch.object(main.HolderIndex, "start"):
            self.source_for = main.live_source_factory("testnet11", "node", "api", pathlib.Path(tmp.name))
        self.lp.rpc.sleep = lambda s: None
        self.camp = lambda pool, kind=Kind.LP_HOLD: types.SimpleNamespace(kind=kind, target=pool, params=Params(), start=1)

    def test_a_round_is_proved_with_the_crawls_held(self):
        """A fee walk on another thread reads through the same proof: it must wait for the round to end."""
        held, begin = [], self.lp.rpc.begin
        self.lp.rpc.begin = lambda: (held.append(self.lp.lock._is_owned()), begin())
        self.source_for.replay([self.camp(b"\x01" * 32)], time.time())
        self.assertEqual(held, [True])

    def test_proven_follows_the_refresh(self):
        a, b, tip = self.camp(b"\x01" * 32), self.camp(b"\x02" * 32), self.sim.height() - 1
        self.assertEqual(self.source_for.proven([a]), -1, "never read")
        self.source_for.replay([a], time.time())
        self.assertEqual(self.source_for.proven([a]), tip - 32)
        for _ in range(4):
            self.sim.create_block()
        self.source_for.replay([a], time.time() + 1)
        self.assertEqual(self.source_for.proven([a]), tip + 4 - 32, "each refresh is proved to the height of its own time")
        tip += 4
        self.node.frozen = tip - 33
        self.source_for.replay([b], time.time())
        self.assertEqual(self.source_for.proven([b]), -1)
        self.assertEqual(self.source_for.proven([a, b]), -1, "the least of them")
        self.assertEqual(self.source_for.proven([a]), tip - 32)
        self.assertIsNone(self.source_for.proven([self.camp(b"\x03" * 32, self.Kind.CAT_HOLD)]))


if __name__ == "__main__":
    unittest.main()

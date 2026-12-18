"""Fewer node reads at a restart (owner, 2026-12-18: "are we calling to many thins from coinset and
need to stagger api calls?"). A restart rebuilt each distributor from the node, ~3 reads per
generation, 8 distributors at once; coinset answered 503 and 7 of 8 stayed unlisted for ~10 minutes.

  * flpcr.chain.settled: what is spent below the settled height is kept on disk, so a second boot
    reads from the node only what may still change;
  * flpcr.nodes: reads are paced across threads, and a read asked again backs off with jitter.
"""

import os
import pathlib
import tempfile
import unittest
from unittest import mock

from flpcr.nodes import DEFAULT_RATE, NodeSet, backoff

try:
    from chia_wallet_sdk import Clvm, Coin, CoinSpend, CoinState

    from flpcr.chain.node_reader import NodeReader
    from flpcr.chain.settled import SettledStore

    HAVE_SDK = True
except (ImportError, FileNotFoundError):  # pragma: no cover
    HAVE_SDK = False

try:
    from flpcr.chain.driver import HEIGHT_WINDOW, Puzzles
    from flpcr.chain.resync import resync
    from flpcr.chain.sim import SimWorld

    HAVE_CHAIN = HAVE_SDK
except (ImportError, FileNotFoundError):  # pragma: no cover
    HAVE_CHAIN = False


def _rec(state):
    c = state.coin
    return {"coin": {"parent_coin_info": "0x" + c.parent_coin_info.hex(), "puzzle_hash": "0x" + c.puzzle_hash.hex(),
                     "amount": c.amount},
            "confirmed_block_index": state.created_height or 0, "spent": state.spent_height is not None,
            "spent_block_index": state.spent_height or 0}


class ReaderRpc:
    """A node RPC answered from any ChainReader (the simulator), counting each endpoint."""

    def __init__(self, reader):
        self.reader, self.calls, self.spent_at = reader, {}, []

    def __call__(self, endpoint, body):
        self.calls[endpoint] = self.calls.get(endpoint, 0) + 1
        if endpoint == "get_coin_record_by_name":
            state = self.reader.coin_state(bytes.fromhex(body["name"][2:]))
            if state is None:
                raise RuntimeError("coin not found")
            if state.spent_height is not None:
                self.spent_at.append(state.spent_height)
            return {"coin_record": _rec(state)}
        if endpoint == "get_coin_records_by_parent_ids":
            kids = self.reader.children(bytes.fromhex(body["parent_ids"][0][2:]))
            return {"coin_records": [_rec(k) for k in kids]}
        if endpoint == "get_puzzle_and_solution":
            cs = self.reader.coin_spend(bytes.fromhex(body["coin_id"][2:]))
            return {"coin_solution": {"puzzle_reveal": "0x" + cs.puzzle_reveal.hex(), "solution": "0x" + cs.solution.hex()}}
        raise AssertionError(endpoint)

    @property
    def total(self):
        return sum(self.calls.values())


class TempDir(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = pathlib.Path(self._tmp.name)

    def store(self, name="settled.sqlite"):
        s = SettledStore(self.dir / name)
        self.addCleanup(lambda: s.db is not None and s.db.close())
        return s


@unittest.skipUnless(HAVE_SDK, "chia-wallet-sdk missing")
class TestSettledStore(TempDir):
    """Only what can no longer change is written, and a second reader takes it from disk."""

    def chain(self):
        parent = Coin(b"\x01" * 32, b"\x02" * 32, 1)
        kid = Coin(parent.coin_id(), b"\x03" * 32, 1)
        fresh = Coin(b"\x04" * 32, b"\x05" * 32, 7)
        live = Coin(b"\x06" * 32, b"\x07" * 32, 9)
        states = {parent.coin_id(): CoinState(parent, 100, 90), kid.coin_id(): CoinState(kid, None, 100),
                  fresh.coin_id(): CoinState(fresh, 195, 180), live.coin_id(): CoinState(live, None, 150)}
        spends = {parent.coin_id(): CoinSpend(parent, b"\xff\x01", b"\x80"),
                  fresh.coin_id(): CoinSpend(fresh, b"\xff\x02", b"\x80")}

        class Sim:
            def coin_state(self, cid):
                return states.get(cid)

            def children(self, cid):
                return [s for s in states.values() if s.coin.parent_coin_info == cid]

            def coin_spend(self, cid):
                return spends.get(cid)
        return Sim(), parent, kid, fresh, live

    def read_all(self, reader, *coins):
        for c in coins:
            reader.coin_state(c.coin_id())
            reader.children(c.coin_id())
            reader.coin_spend(c.coin_id())

    def test_a_restart_reads_settled_coins_from_disk(self):
        sim, parent, kid, fresh, live = self.chain()
        store = self.store()
        first = ReaderRpc(sim)
        self.read_all(NodeReader(first, store, lambda: 168), parent, fresh, live)
        self.assertEqual(store.counts(), {"states": 1, "spends": 1, "children": 1})  # the parent only

        again = ReaderRpc(sim)
        reader = NodeReader(again, store, lambda: 168)
        self.read_all(reader, parent)
        self.assertEqual(again.total, 0)  # nothing about a settled coin goes to the node
        self.assertEqual(reader.coin_spend(parent.coin_id()).puzzle_reveal, b"\xff\x01")
        self.assertEqual([k.coin.coin_id() for k in reader.children(parent.coin_id())], [kid.coin_id()])
        self.assertEqual(reader.from_store, 3)

    def test_a_coin_spent_above_the_settled_height_is_read_from_the_node(self):
        sim, _, _, fresh, _ = self.chain()  # spent at 195, settled below 168: a reorg could undo it
        store = self.store()
        self.read_all(NodeReader(ReaderRpc(sim), store, lambda: 168), fresh)
        again = ReaderRpc(sim)
        self.read_all(NodeReader(again, store, lambda: 168), fresh)
        self.assertGreater(again.total, 0)
        self.assertEqual(store.counts()["states"], 0)

    def test_an_unspent_coin_is_never_kept(self):
        sim, _, kid, _, live = self.chain()
        store = self.store()
        self.read_all(NodeReader(ReaderRpc(sim), store, lambda: 10 ** 9), live, kid)
        self.assertEqual(store.counts(), {"states": 0, "spends": 0, "children": 0})

    def test_no_settled_height_writes_nothing(self):
        sim, parent, *_ = self.chain()
        store = self.store()
        self.read_all(NodeReader(ReaderRpc(sim), store, lambda: None), parent)

        def down():
            raise OSError("node down")
        self.read_all(NodeReader(ReaderRpc(sim), store, down), parent)  # the reads stand, nothing is written
        self.assertEqual(store.counts()["states"], 0)

    def test_a_kept_child_list_carries_no_spent_heights(self):
        sim, parent, kid, *_ = self.chain()
        store = self.store()
        self.read_all(NodeReader(ReaderRpc(sim), store, lambda: 168), parent)
        kids = NodeReader(ReaderRpc(sim), store, lambda: 168).children(parent.coin_id())
        self.assertEqual([(k.coin.coin_id(), k.created_height, k.spent_height) for k in kids], [(kid.coin_id(), 100, None)])

    def test_a_damaged_row_is_a_miss(self):
        sim, parent, *_ = self.chain()
        store = self.store()
        self.read_all(NodeReader(ReaderRpc(sim), store, lambda: 168), parent)
        store.db.execute("UPDATE states SET coin = ?", ('["' + "00" * 32 + '", "' + "00" * 32 + '", 1]',))
        store.db.commit()
        again = ReaderRpc(sim)
        state = NodeReader(again, store, lambda: 168).coin_state(parent.coin_id())
        self.assertEqual(state.coin.coin_id(), parent.coin_id())
        self.assertEqual(again.calls.get("get_coin_record_by_name"), 1)

    def test_a_store_that_cannot_open_is_off(self):
        blocker = self.dir / "file"
        blocker.write_text("x")
        with mock.patch("sys.stderr"):
            store = SettledStore(blocker / "settled.sqlite")  # its folder is a file
        self.assertIsNone(store.db)
        sim, parent, *_ = self.chain()
        rpc = ReaderRpc(sim)
        self.read_all(NodeReader(rpc, store, lambda: 168), parent)
        self.assertGreater(rpc.total, 0)
        self.assertEqual(store.counts(), {"states": 0, "spends": 0, "children": 0})


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestResyncFromTheStore(TempDir):
    """A real distributor's history, resynced twice over the node: the second boot reads only what
    may still change, and rebuilds the same driver."""

    def test_the_second_resync_reads_a_few_coins_not_the_history(self):
        from flpcr import EngineState, FixtureSource, HolderEvent, Kind, run_epoch
        pool, lp = b"\xb0" * 32, b"\x1b" * 32
        w = SimWorld(delegate_fee=0)
        w.advance_to(w.h + 3)
        src = FixtureSource(lp_assets={pool: lp}, events={lp: [HolderEvent(0, w.keys.ph("alice"), 2)]})
        start = w.h + HEIGHT_WINDOW + 2
        c = w.campaign("creator", 1_000_000, start, start + 60, Kind.LP_HOLD, pool, claim_window=160)
        w.create(c, "creator")
        engine = EngineState(w.launcher_id, height=start)
        for end in (start + 20, start + 40, start + 60):
            w.advance_to(end + 1)
            engine, r = run_epoch(engine, [c], src, end)
            w.post(r)
            w.advance_to(w.h + HEIGHT_WINDOW + w.cfg.dispute_blocks)
        settled = w.h - 2  # everything but the newest blocks

        store = self.store()
        cold = ReaderRpc(w.sim)
        first = resync(NodeReader(cold, store, lambda: settled), Puzzles(Clvm()), w.launcher_id)
        warm = ReaderRpc(w.sim)
        second = resync(NodeReader(warm, store, lambda: settled), Puzzles(Clvm()), w.launcher_id)

        self.assertEqual(second.distributor.snapshot(), first.distributor.snapshot())
        self.assertEqual(first.distributor.snapshot(), resync(w.sim, Puzzles(Clvm()), w.launcher_id).distributor.snapshot())
        # The second boot reads only what may still change: the unspent coins (the live singleton,
        # the reserve), the live singleton's (empty) child list, and a coin spent too recently to be
        # settled; never a settled coin, never a settled spend.
        self.assertGreaterEqual(cold.calls.get("get_puzzle_and_solution", 0), 5, cold.calls)
        # (Height 0: the simulator's funding coin, spent in its genesis block, which a node record
        # cannot tell from unspent; no mainnet coin is spent at height 0.)
        self.assertTrue(all(h > settled or h == 0 for h in warm.spent_at), (warm.spent_at, settled))
        self.assertLessEqual(warm.calls.get("get_coin_records_by_parent_ids", 0), 1, warm.calls)
        self.assertEqual(warm.calls.get("get_puzzle_and_solution", 0), 0, warm.calls)


class TestPacedReads(unittest.TestCase):
    def nodes(self, rate, answers=None):
        slept = []
        nodes = NodeSet("https://api.coinset.org", rate=rate, sleep=slept.append,
                        opener=lambda req, timeout: b'{"success": true}')
        return nodes, slept

    def test_reads_are_spaced_by_the_rate(self):
        nodes, slept = self.nodes(10)
        for _ in range(4):
            nodes.call("get_blockchain_state", {})
        self.assertEqual(len(slept), 3)  # the first read goes at once
        for i, s in enumerate(slept):
            self.assertAlmostEqual(s, 0.1 * (i + 1), delta=0.05)

    def test_threads_share_one_pace(self):
        import threading
        nodes, slept = self.nodes(20)
        threads = [threading.Thread(target=nodes.call, args=("get_blockchain_state", {})) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(slept), 4)
        self.assertAlmostEqual(max(slept), 0.2, delta=0.05)

    def test_unpaced(self):
        nodes, slept = self.nodes(0)
        for _ in range(5):
            nodes.call("get_blockchain_state", {})
        self.assertEqual(slept, [])

    def test_a_push_is_never_held(self):
        nodes, slept = self.nodes(10)
        nodes.call("get_blockchain_state", {})
        for _ in range(3):
            nodes.push("push_tx", {})
        self.assertEqual(slept, [])

    def test_from_env(self):
        self.assertEqual(NodeSet.from_env({}, "https://api.coinset.org").rate, DEFAULT_RATE)
        self.assertEqual(NodeSet.from_env({"FLPCR_NODE_RPS": "0"}, "https://api.coinset.org").rate, 0)
        self.assertEqual(NodeSet.from_env({"FLPCR_NODE_RPS": "4.5"}, "https://api.coinset.org").rate, 4.5)
        self.assertEqual(NodeSet.from_env({"FLPCR_NODE_RPS": "fast"}, "https://api.coinset.org").rate, DEFAULT_RATE)

    def test_a_retried_read_backs_off_with_jitter(self):
        with mock.patch("flpcr.nodes.random.uniform", return_value=1.0):
            self.assertEqual([backoff(5.0, a) for a in range(3)], [5.0, 10.0, 20.0])
        with mock.patch("flpcr.nodes.random.uniform", side_effect=lambda lo, hi: lo):
            self.assertEqual(backoff(5.0, 1), 5.0)
        with mock.patch("flpcr.nodes.random.uniform", side_effect=lambda lo, hi: hi):
            self.assertEqual(backoff(5.0, 1), 15.0)

    def test_a_503_round_waits_then_answers(self):
        import io
        import urllib.error
        tries = {"n": 0}

        def opener(req, timeout):
            tries["n"] += 1
            if tries["n"] == 1:
                raise urllib.error.HTTPError(req.full_url, 503, "busy", {}, io.BytesIO(b""))
            return b'{"success": true, "ok": 1}'
        slept = []
        nodes = NodeSet("https://api.coinset.org", rate=0, sleep=slept.append, opener=opener)
        with mock.patch("flpcr.nodes.random.uniform", return_value=1.0):
            self.assertEqual(nodes.rpc(3, 5.0)("get_blockchain_state", {})["ok"], 1)
        self.assertEqual(slept, [5.0])


if __name__ == "__main__":
    unittest.main()

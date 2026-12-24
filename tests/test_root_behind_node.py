"""Roots while the node trails: they pay for blocks the node has, and the peers take the spend.

Owner, 2026-12-24: coinset served the mainnet service nodes 19 to 41 blocks behind, and no root was
posted for hours. `test_peer_confirm`'s world: one simulator, all of it shown by the peers, and shown
by the node up to `frozen`.

Held here: a root ends where the node's own view allows, whatever the peers say; the holders are read
after the height is; roots wait when the peers cannot vouch for the height or do not take the spend; a
node at the tip posts as before."""

import unittest
from unittest import mock

import test_joint_roots
import test_sequencer
from test_peer_confirm import HAVE_CHAIN, behind_chain

if HAVE_CHAIN:
    from flpcr.chain.node_reader import NodeTrails
    from flpcr.service import chain as chain_module
    from flpcr.service.chain import PEER_PEAK_MARGIN, ROOT_TRAILS

MARGIN = 5
LAG = 40


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestRootBehindNode(unittest.TestCase):
    leaf, fee_bundle, key_request = (test_sequencer.TestSequencer.__dict__[n] for n in ("leaf", "fee_bundle", "key_request"))

    def setUp(self):
        test_sequencer.TestSequencer.setUp(self)
        w = self.w  # the fixture's campaign is over: one that runs on needs more roots
        w.d, start = self.svc.d, w.h + 40
        w.create(w.campaign("creator", 1_000_000, start, start + 600, test_sequencer.Kind.LP_HOLD, test_sequencer.POOL, claim_window=160), "creator")
        self.svc.boot()
        behind_chain(self, w.sim)
        self.svc.chain = self.chain
        self.svc.root_margin, self.svc.every = MARGIN, 10
        for _ in range(3):  # coins for more than one post
            self.w.sim.new_coin(self.svc.operator.puzzle_hash, 10**12)

    def trail(self, lag=LAG):
        """The chain moves on and the node stands `lag` blocks behind, its newest block 13 minutes old."""
        self.w.advance_to(self.w.h + 80 + lag)
        self.world.frozen, self.world.age = self.w.h - lag, 800

    def post(self):
        return self.svc.operator_step(wait=2, poll=0)

    def test_a_root_is_posted_and_ends_where_the_node_has_read(self):
        self.trail()
        last = self.svc.s.engine.height
        posted = self.post()
        self.assertEqual((posted["start"], posted["end"]), (last, self.world.frozen - MARGIN))
        self.assertEqual((len(self.world.node_pushes), len(self.world.peer_pushes)), (1, 1), "the node only holds it")
        self.assertTrue(self.svc.tip_ahead(), "confirmed by the peers' word")
        pending = self.svc.d.chain_state.pending
        self.assertGreater(pending.activates_at, self.w.h - PEER_PEAK_MARGIN, "its window runs from the peers' height")
        self.world.frozen, self.world.age = None, 20
        self.svc.boot()
        self.assertIsNone(self.svc.s.mismatch, "the root rebuilds from the chain as posted")
        self.assertEqual(self.svc.d.chain_state.pending, pending)

    def test_it_pays_what_a_node_at_the_tip_would_have_posted_for_the_same_blocks(self):
        self.trail()
        covers = self.world.frozen
        trailing = self.svc.plan_post()
        self.world.frozen, self.world.age = None, 20
        with mock.patch.object(self.chain, "root_heights", return_value=(covers, self.w.h, False)):
            fresh = self.svc.plan_post()
        self.assertEqual((trailing.root.end, trailing.root.root, trailing.root.totals, trailing.manifest_hash),
                         (fresh.root.end, fresh.root.root, fresh.root.totals, fresh.manifest_hash))
        self.assertEqual((trailing.peers, fresh.peers), (True, False))

    def test_a_claim_the_node_has_not_seen_does_not_hold_it_back(self):
        self.trail()
        got = self.seq.submit(self.key_request([self.holders[0]]))
        self.assertTrue(self.seq.run_batch(wait=2, poll=0)["pushed"])
        self.assertEqual(self.seq.status_of(got["request"])["status"], "confirmed")
        self.assertTrue(self.svc.tip_ahead())
        self.assertFalse(self.svc.root_waits(), "claims wait for no root that can go")
        self.assertIsNotNone(self.post())
        self.seq.submit(self.key_request([self.holders[1]]))
        self.assertTrue(self.seq.run_batch(wait=2, poll=0)["pushed"], "and claims go on after it")

    def test_the_next_post_does_not_pay_with_a_coin_the_node_still_lists(self):
        self.trail()
        plan = self.svc.plan_post()
        self.assertIsNotNone(self.post())
        spent = [s.coin.coin_id() for s in self.world.peer_pushes[0].coin_spends]
        listed = {c.coin_id() for c in self.chain.unspent_at([self.svc.operator.puzzle_hash])}
        self.assertTrue(listed & set(spent), "the node has not seen it spent")
        spends, _, _ = self.svc.fund_posts([plan])
        own = [s.coin.coin_id() for s in spends if s.coin.puzzle_hash == self.svc.operator.puzzle_hash]
        self.assertEqual(len(own), 1)
        self.assertNotIn(own[0], spent)

    def refused(self):
        tip = self.svc.d.coin.coin_id()
        self.assertIsNone(self.post())
        self.assertEqual((self.world.node_pushes, self.world.peer_pushes), ([], []), "nothing was sent")
        self.assertEqual(self.svc.d.coin.coin_id(), tip)

    def test_it_waits_without_the_peers(self):
        self.trail()
        self.world.peers_up = False
        self.refused()
        with mock.patch.object(self.chain, "peers", None):
            self.refused()

    def test_it_waits_when_the_node_is_too_far_behind(self):
        self.trail(ROOT_TRAILS)
        self.assertIsNotNone(self.svc.plan_post())
        self.world.frozen -= 1
        self.refused()

    def test_it_waits_when_the_peers_are_behind_the_node(self):
        self.trail(0)
        self.world.frozen = None
        with mock.patch.object(self.chain.peers, "peak", return_value=self.w.h - 1):
            self.refused()
        with mock.patch.object(self.chain.peers, "peak", return_value=self.w.h):
            self.assertEqual(self.chain.root_heights(), (self.w.h, self.w.h, True))

    def test_a_root_the_peers_do_not_take_changes_nothing(self):
        self.trail()
        self.world.peers_take = False
        tip, engine = self.svc.d.coin.coin_id(), self.svc.s.engine
        with self.assertRaisesRegex(RuntimeError, "not confirmed"):  # the node holds it for a block it has not seen
            self.svc.operator_step(wait=0.1, poll=0.02)
        self.assertEqual(self.svc.d.coin.coin_id(), tip)
        self.assertIs(self.svc.s.engine, engine)
        self.world.peers_take = True
        self.assertIsNotNone(self.post())

    def test_the_holders_are_read_after_the_height(self):
        """A node that catches up moves many blocks at once: a crawl from before it would stop short."""
        self.trail()
        order, read = [], self.svc.source_for
        heights = self.chain.root_heights
        source = mock.Mock(side_effect=lambda live: order.append("cached") or read(live))
        source.replay = lambda live, since: order.append(since) or read(live)
        source.proven = lambda live: None
        with mock.patch.object(self.svc, "source_for", source), \
                mock.patch.object(self.chain, "root_heights", side_effect=lambda: order.append(chain_module.time.time()) or heights()):
            self.assertIsNotNone(self.svc.plan_post())
        self.assertEqual(len(order), 2, order)
        height_read, since = order
        self.assertLessEqual(since, height_read)
        self.assertGreater(since, height_read - 5, "only a read begun with this post will do")

    def test_holders_not_known_to_reach_the_roots_end_stop_it(self):
        """The node's coin records trail its own height (flpcr.proven_reads)."""
        self.trail()
        end = self.world.frozen - MARGIN
        read = self.svc.source_for
        for through, posts in ((None, True), (end - 1, True), (end - 2, False), (-1, False)):
            source = mock.Mock(side_effect=read, spec=["proven"])
            source.proven = lambda live, through=through: through
            with mock.patch.object(self.svc, "source_for", source):
                if posts:
                    self.assertEqual(self.svc.plan_post().root.end, end)
                else:
                    with self.assertRaisesRegex(NodeTrails, "coin records"):
                        self.svc.plan_post()
                    self.refused()

    def test_a_node_that_goes_back_below_the_roots_end_stops_it(self):
        self.trail()
        with mock.patch.object(self.chain, "peak", return_value=self.world.frozen - MARGIN - 1), self.assertRaises(NodeTrails):
            self.svc.plan_post()

    def test_a_node_at_the_tip_posts_as_before(self):
        self.w.advance_to(self.w.h + 80)
        posted = self.post()
        self.assertEqual(posted["end"], self.world.sim.height() - 1 - MARGIN)
        self.assertEqual((len(self.world.node_pushes), self.world.peer_pushes), (1, []))
        self.assertFalse(self.svc.tip_ahead())


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestJointRootsBehindNode(unittest.TestCase):
    """Three distributors' roots in one bundle, the node standing still."""

    def setUp(self):
        test_joint_roots.TestJointRoots.setUp(self)
        self.push.stop()
        self.addCleanup(self.push.start)  # the fixture stops it again
        behind_chain(self, self.fx.w.sim)
        self.svcs = [self.fx.fleet.get(lid).service for lid in self.lids]
        for svc in self.svcs:
            svc.chain, svc.root_margin = self.chain, 0
        self.fx.w.advance_to(self.fx.w.h + LAG)
        self.world.frozen, self.world.age = self.fx.w.h - LAG, 800

    def test_all_go_through_the_peers_in_one_bundle(self):
        got = self.fx.fleet.joint_roots.post(self.svcs, wait=2, poll=0, log=print)
        self.assertEqual({k: v["root_id"] for k, v in got.items()}, {lid: 1 for lid in self.lids})
        self.assertEqual({v["end"] for v in got.values()}, {self.world.frozen})
        self.assertEqual(len(self.world.peer_pushes), 1)
        self.world.frozen, self.world.age = None, 20
        for svc in self.svcs:
            svc.boot()
            self.assertIsNone(svc.s.mismatch)


if __name__ == "__main__":
    unittest.main()

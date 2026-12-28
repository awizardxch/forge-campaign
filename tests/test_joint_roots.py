"""Roots due together go in one bundle, and never cost anyone a root when that bundle cannot land
(flpcr.service.joint_roots, Forge issue 741)."""

import contextlib
import threading
import time
import unittest
from dataclasses import replace
from unittest import mock

from test_fleet import ASSET_A, ASSET_B, HAVE_CHAIN, XCH, FleetWorld

if HAVE_CHAIN:
    from flpcr.chain.node_reader import NodeTrails
    from flpcr.service.chain import PushRefused
    from flpcr.service.core import FEE_PER_COST, MIN_FEE

ASSET_C = b"\xcc" * 32


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestJointRoots(unittest.TestCase):
    def setUp(self):
        fx = self.fx = FleetWorld()
        self.lids, start = [], 0
        listed = next(iter(fx.pools.values()))
        fx.pools[b"\xc0" * 32] = replace(listed, assets=listed.assets | {ASSET_C})  # a Forge pool lists the third asset
        for asset in (ASSET_A, ASSET_B, ASSET_C):
            q, _ = fx.launch(fx.creator(), asset)
            self.lids.append(bytes.fromhex(q["launch"]["launcher_id"]))
            start = max(start, q["fields"]["start"])
        fx.w.advance_to(start + 12)
        self.pushed = []
        push = fx.chain.push
        self.push = mock.patch.object(fx.chain, "push", lambda s, sig: self.pushed.append(len(s)) or push(s, sig))
        self.push.start()
        self.addCleanup(self.push.stop)

    def step(self):
        logs = []
        out = self.fx.fleet.step(discover=False, log=logs.append)
        return out, logs

    def assert_all_posted(self, out):
        for lid in self.lids:
            self.assertEqual(out[lid.hex()]["posted"]["root_id"], 1, out[lid.hex()])
            svc = self.fx.fleet.get(lid).service
            self.assertEqual(svc.d.chain_state.pending.root_id, 1)
            self.assertEqual(svc.s.engine.height, svc.d.chain_state.pending.end)
            self.assertIsNone(self.fx.chain.reader.coin_state(svc.d.coin.coin_id()).spent_height)

    def test_every_root_due_goes_in_one_bundle_with_one_fee(self):
        height = self.fx.h
        out, logs = self.step()
        self.assert_all_posted(out)
        self.assertEqual((len(self.pushed), self.fx.h), (1, height + 1))
        posted = [out[lid.hex()]["posted"] for lid in self.lids]
        self.assertEqual({p["joint"] for p in posted}, {3})
        self.assertLess(sum(p["fee"] for p in posted), 3 * MIN_FEE)
        self.assertEqual(sum("3 roots in one bundle" in line for line in logs), 3)
        # A restart reads the same roots back, and a second pass has nothing to post.
        again = self.fx.new_fleet()
        again.boot()
        for lid in self.lids:
            self.assertIsNone(again.get(lid).service.s.mismatch)
            self.assertIn(1, again.get(lid).service.s.roots)
        self.assertTrue(all(v["posted"] is None for v in self.step()[0].values()))

    def test_a_refused_bundle_is_posted_separately_in_the_same_pass(self):
        real = self.fx.chain.push

        def refuse_joint(spends, sig):
            if len(self.pushed) == 0:
                self.pushed.append(len(spends))
                raise PushRefused("DOUBLE_SPEND")
            return real(spends, sig)

        with mock.patch.object(self.fx.chain, "push", refuse_joint):
            out, logs = self.step()
        self.assert_all_posted(out)
        self.assertTrue(all("joint" not in out[lid.hex()]["posted"] for lid in self.lids))
        self.assertTrue(any("posting separately" in line for line in logs))
        self.assertEqual(len(self.pushed), 4)  # the joint one, then three alone

    def test_a_failure_turns_joint_posting_off_for_a_while(self):
        joint = self.fx.fleet.joint_roots
        with mock.patch.object(self.fx.chain, "push", side_effect=PushRefused("DOUBLE_SPEND")):
            self.assertEqual(joint.post([self.fx.fleet.get(x).service for x in self.lids], log=lambda m: None), {})
        self.assertEqual(joint.post([self.fx.fleet.get(x).service for x in self.lids], log=lambda m: None), {})
        self.assertEqual(self.pushed, [])
        joint.off_until = 0
        self.assertEqual(len(joint.post([self.fx.fleet.get(x).service for x in self.lids], wait=5, poll=0)), 3)

    def test_one_that_cannot_be_planned_or_is_busy_leaves_the_others_together(self):
        broken, busy = (self.fx.fleet.get(x).service for x in self.lids[:2])
        services = [self.fx.fleet.get(x).service for x in self.lids]
        with mock.patch.object(broken, "plan_post", side_effect=NodeTrails("behind")):
            got = self.fx.fleet.joint_roots.post(services, wait=5, poll=0, log=lambda m: None)
        self.assertEqual(set(got), {s.launcher_id for s in services} - {broken.launcher_id})
        self.assertTrue(broken.write_lock.acquire(blocking=False))  # every lock was given back
        broken.write_lock.release()
        self.assertIsNotNone(broken.operator_step(wait=5, poll=0))
        self.assertIsNone(busy.operator_step(wait=5, poll=0))

    def test_one_root_alone_pays_what_its_cost_needs(self):
        svc = self.fx.fleet.get(self.lids[0]).service
        posted = svc.operator_step(wait=5, poll=0)
        self.assertLess(posted["fee"], MIN_FEE)
        self.assertGreater(posted["fee"], FEE_PER_COST * 80_000_000)

    def lands_after_the_wait_gave_up(self, which):
        """The node takes the joint bundle and it lands, but the wait raises (a timeout, a trailing read)."""
        svcs = sorted((self.fx.fleet.get(x).service for x in self.lids), key=lambda s: s.launcher_id)
        target = svcs[which]
        name = "_wait_pushed" if which == 0 else "_wait"
        with mock.patch.object(target, name, side_effect=RuntimeError("not confirmed within 600 s")):
            out, logs = self.step()
        self.assertEqual(len(self.pushed), 1, "only the joint bundle was pushed")
        for lid in self.lids:
            svc = self.fx.fleet.get(lid).service
            self.assertEqual(svc.d.chain_state.pending.root_id, 1)
            self.assertIsNone(svc.s.mismatch)
            self.assertIn(1, svc.s.roots)
            self.assertEqual(svc.s.engine.height, svc.d.chain_state.pending.end)
            self.assertIsNone(self.fx.chain.reader.coin_state(svc.d.coin.coin_id()).spent_height)
        out2, _ = self.step()
        self.assertTrue(all(v.get("posted") is None for v in out2.values()), out2)
        self.assertEqual(len(self.pushed), 1)
        return out, logs

    def test_the_first_wait_raises(self):
        self.lands_after_the_wait_gave_up(0)

    def test_a_later_wait_raises(self):
        self.lands_after_the_wait_gave_up(2)

    def test_record_post_raises_midway(self):
        """The first is recorded, the second's record raises: the rest must still follow the chain."""
        svcs = sorted((self.fx.fleet.get(x).service for x in self.lids), key=lambda s: s.launcher_id)
        with mock.patch.object(svcs[1], "record_post", side_effect=RuntimeError("disk full")):
            out, logs = self.step()
        out2, _ = self.step()
        for lid in self.lids:
            svc = self.fx.fleet.get(lid).service
            self.assertEqual(svc.d.chain_state.pending.root_id, 1, lid.hex())
            self.assertIsNone(svc.s.mismatch)
            self.assertIn(1, svc.s.roots)
            self.assertEqual(svc.s.engine.height, svc.d.chain_state.pending.end)
        self.assertEqual(len(self.pushed), 1)

    def test_an_operator_coin_under_the_old_floor_is_enough(self):
        from chia_wallet_sdk import Clvm
        from flpcr.chain.values import to_program
        fx = self.fx
        op = fx.op
        sim = fx.w.sim
        coins = [c for c in sim.unspent_coins(op.puzzle_hash, False)]
        c = Clvm()
        first = True
        for coin in coins:  # leave the operator exactly one coin of 1.9e9 mojos
            conds = [[51, op.puzzle_hash, 1_900_000_000]] if first else []
            first = False
            c.spend_standard_coin(coin, op.public_key, c.delegated_spend([to_program(c, x) for x in conds]))
        sim.spend_coins(list(c.coin_spends()), [op.secret])
        self.assertEqual([x.amount for x in sim.unspent_coins(op.puzzle_hash, False)], [1_900_000_000])
        svc = fx.fleet.get(self.lids[0]).service
        posted = svc.operator_step(wait=5, poll=0)
        self.assertLess(posted["fee"], 1_900_000_000)


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestManyAtOnce(TestJointRoots):
    """Any wizard NFT holder may launch a campaign now: a pass must not take longer for every one more
    (owner, 2026-12-28: six roots posted one after another took 25 minutes)."""

    for _name in [n for n in vars(TestJointRoots) if n.startswith("test_")]:
        locals()[_name] = None  # run once, above
    del _name

    def campaigns(self):
        """The distributors with a root due, in the order the pass takes them."""
        return [h for h in self.fx.fleet.hosted.values() if h.launcher_id in self.lids]

    def test_roots_that_come_due_during_a_post_go_together(self):
        first, *others = [h.service for h in self.campaigns()]
        late = {"on": False}
        real_step = first.operator_step

        def step():  # the others come due while this one waits for its block
            got = real_step()
            late["on"] = True
            return got
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(first, "operator_step", step))
            for svc in others:
                due = svc.due
                stack.enter_context(mock.patch.object(svc, "due", lambda h, due=due: due(h) if late["on"] else None))
            out, logs = self.step()
        self.assert_all_posted(out)
        self.assertEqual(len(self.pushed), 2, logs)  # one alone, then the two together
        self.assertEqual(sorted(out[x.hex()]["posted"].get("joint", 1) for x in self.lids), [1, 2, 2])

    def test_more_than_a_bundle_holds_are_posted_in_the_same_pass(self):
        with mock.patch("flpcr.service.joint_roots.MAX_ROOTS", 2):
            out, _ = self.step()
        self.assert_all_posted(out)
        self.assertEqual(len(self.pushed), 2)

    def hold(self, svc):
        """Another thread spends `svc`'s distributor until the returned event is set."""
        held, release = threading.Event(), threading.Event()

        def run():
            with svc.write_lock:
                held.set()
                release.wait(30)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 30)
        self.addCleanup(release.set)
        self.assertTrue(held.wait(10))
        return release

    def test_a_distributor_busy_with_a_claim_does_not_hold_the_others(self):
        order = self.campaigns()
        busy = order[0].launcher_id  # its turn comes first
        release = self.hold(order[0].service)
        with mock.patch("flpcr.service.fleet.TURN_WAIT_SECONDS", 0.1):
            out, _ = self.step()
            self.assertTrue(out[busy.hex()]["busy"])
            self.assertEqual({x: out[x.hex()]["posted"]["root_id"] for x in self.lids if x != busy},
                             {x: 1 for x in self.lids if x != busy})
            self.step()
            self.assertEqual(self.fx.fleet.misses, {busy: 2})  # its root is owed: each pass waits longer
        release.set()
        out, _ = self.step()
        self.assertEqual((out[busy.hex()]["posted"]["root_id"], self.fx.fleet.misses), (1, {}))

    def test_a_root_waits_for_its_own_claim_to_land(self):
        order = self.campaigns()
        release = self.hold(order[0].service)
        threading.Timer(0.5, release.set).start()
        out, _ = self.step()  # TURN_WAIT_SECONDS is ample
        self.assert_all_posted(out)

    def test_a_claim_batch_waiting_for_its_block_does_not_hold_the_pass(self):
        landed, started = threading.Event(), threading.Event()
        self.addCleanup(landed.set)
        seq = self.campaigns()[0].sequencer
        with mock.patch.object(seq, "waiting", lambda: True), \
                mock.patch.object(seq, "run_batch", lambda **kw: (started.set(), landed.wait(30)) and None):
            began = time.time()
            out, _ = self.step()
            self.assertTrue(started.wait(10))
            self.assertLess(time.time() - began, 25)
        self.assert_all_posted(out)


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestALaterRevision(unittest.TestCase):
    """The host's rules hold for any number of revisions: with a third pinned, revisions 1 and 2 both
    stay managed and take no creates."""

    def test_two_older_revisions_stay_managed(self):
        fx = FleetWorld()
        fx.fleet = fx.new_fleet(reclaim_grace=200)
        fx.fleet.boot()
        old = fx.w.launcher_id
        q, _ = fx.launch(fx.creator(), XCH)
        second = bytes.fromhex(q["launch"]["launcher_id"])

        later = fx.new_fleet(reclaim_grace=200)
        set_pin = later._set_pin

        def with_a_third(pin):
            set_pin(pin)

            class Third(type(later.pin)):
                revision = 3

            later.pin = Third(**{f: getattr(later.pin, f) for f in later.pin.__dataclass_fields__})
            later.pin = replace(later.pin, pins="33" * 32)
            later.pins_by_revision[3] = later.pin

        with mock.patch.object(later, "_set_pin", with_a_third):
            later.boot()
        self.assertEqual(later.rejected, {})
        for lid in (old, second):
            h = later.get(lid)
            self.assertEqual((h.older, h.build_pinned), (True, False), h.why_not)
            self.assertIn("earlier puzzle revision", h.why_not)
        self.assertIsNone(later.canonical(XCH))
        self.assertEqual(later.for_asset(XCH).launcher_id, second)  # reads answer from the newest there is
        fx.w.advance_to(q["fields"]["start"] + 12)
        self.assertEqual(later.step(discover=False, log=lambda m: None)[second.hex()]["posted"]["root_id"], 1)


if __name__ == "__main__":
    unittest.main()

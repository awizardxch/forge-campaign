"""Revision 2's rule: holders get a full claim window from when the last root that owed them more
became claimable, whenever that root was posted (docs/PUZZLES.md, "Revision 2").

On revision 1 the claim window counts from the campaign's end alone, so a creator could reclaim in
the very spend that made a late final root active. Every class here pays in XCH and in a CAT; the
rest of the chain suite runs on both revisions in tests/test_chain.py.
"""

import unittest

import test_chain as tc
from test_chain import CAT_ASSET, CLVM_RAISE, HAVE_CHAIN, LEAD, POOL, WINDOW, refused

if HAVE_CHAIN:
    from chia_wallet_sdk import Clvm, Coin

    from flpcr.chain.driver import HEIGHT_WINDOW, Puzzles
    from flpcr.chain.resync import resync
    from flpcr.service.core import CampaignService, campaigns_from

from flpcr import EngineState, FixtureSource, HolderEvent, Kind, run_epoch
from flpcr.distributor import Config

GRACE = 200
ROOT = b"\x77" * 32  # a root no proof matches, where only the reclaim clock matters


class LateRoot(tc.ChainTest):
    GRACE = GRACE

    def setUp(self):
        super().setUp()
        self.created()
        self.window_end = self.camp.end + WINDOW

    def post_raw(self, end, totals, root=ROOT):
        """A root ending at `end` with these totals, posted at the current height; its id and
        start follow the active root."""
        w = self.w
        st, h = w.state(), w.h
        last = st.pending if st.pending is not None and h >= st.pending.activates_at else st.active
        start = last.end if last else self.camp.start
        w.push([w.d.post_root(h, last.root_id + 1 if last else 1, start, end, root, sorted(totals.items()))])
        return w.state().pending.activates_at

    def opens_exactly_at(self, height, campaign=None, amount=None):
        """Refused one block early; taken at `height`. `reclaim_opens` says the same."""
        w, c = self.w, campaign or self.camp
        self.assertEqual(self.opens(c), height)
        w.advance_to(height - 1)
        refused(self, w.reclaim, c.id, expect=CLVM_RAISE)
        w.advance_to(height)
        got = w.reclaim(c.id)
        if amount is not None:
            self.assertEqual(got, amount)


class TestTheAttack(LateRoot):
    def late_root(self):
        """The final root, posted so that it becomes claimable just after the old window ended."""
        w, c = self.w, self.camp
        _, r = self.root_at(self.engine(), c.end)
        w.advance_to(self.window_end - 5)
        w.post(r)
        w.advance_to(w.state().pending.activates_at)
        return r

    def test_revision_1_loses_the_race(self):
        """What revision 1 allows, kept as a test because launched distributors run it."""
        if self.GRACE is None:
            self.late_root()
            self.assertEqual(self.w.reclaim(self.camp.id), 970_000)

    def test_the_activating_spend_cannot_reclaim(self):
        if self.GRACE is None:
            return
        w, c = self.w, self.camp
        r = self.late_root()
        at = w.state().pending.activates_at
        refused(self, w.reclaim, c.id, expect=CLVM_RAISE)
        refused(self, w.reclaim, c.id, admin=True, expect=CLVM_RAISE)
        self.assertEqual(w.claim(r, c.id, "alice"), 727_500)
        self.opens_exactly_at(at + WINDOW, amount=242_500)


class TestTheAttackOnRevision1(TestTheAttack):
    GRACE = None


class TestTheClock(LateRoot):
    def test_no_root_at_all_waits_out_the_grace(self):
        self.opens_exactly_at(self.window_end + GRACE, amount=970_000)

    def test_a_root_that_does_not_reach_the_end_does_not_close_the_campaign(self):
        w, c = self.w, self.camp
        w.advance_to(c.end)
        at = self.post_raw(c.end - 1, {c.id: 1000})
        w.advance_to(max(at + WINDOW, self.window_end))
        refused(self, w.reclaim, c.id, expect=CLVM_RAISE)
        self.opens_exactly_at(self.window_end + GRACE, amount=970_000)

    def test_the_clock_starts_at_activation_not_at_the_spend_that_activates(self):
        w, c = self.w, self.camp
        w.advance_to(c.end)
        at = self.post_raw(c.end, {c.id: 1000})
        w.advance_to(at + 50)
        w.rotate("next engine")  # the first spend after the activation makes the root active
        self.assertEqual(w.state().active.root_id, 1)
        self.assertEqual(w.state().campaign(c.id).owed_since, at)
        self.opens_exactly_at(at + WINDOW, amount=970_000)

    def test_a_final_root_past_the_grace_still_gives_a_full_window(self):
        w, c = self.w, self.camp
        w.advance_to(self.window_end + GRACE - 10)
        at = self.post_raw(c.end, {c.id: 1000})
        self.assertGreater(at, self.window_end + GRACE)
        w.advance_to(self.window_end + GRACE)
        refused(self, w.reclaim, c.id, expect=CLVM_RAISE)
        w.advance_to(at)
        refused(self, w.reclaim, c.id, expect=CLVM_RAISE)
        self.opens_exactly_at(at + WINDOW, amount=970_000)

    def test_a_root_short_of_the_end_restarts_the_window_only_until_the_window_passes(self):
        """F-1 (review 2026-12-22): an operator that never reached the end could raise the total a
        mojo at a time and hold the leftovers for good. The last such root is posted one block
        before the claim window passes; the next must reach the end, and that total is final."""
        w, c = self.w, self.camp
        w.advance_to(self.window_end - 1)
        at = self.post_raw(c.end - 2, {c.id: 1})
        w.advance_to(at)
        self.assertGreater(at, self.window_end)
        refused(self, self.post_raw, c.end - 1, {c.id: 2}, expect=CLVM_RAISE)
        at = self.post_raw(c.end, {c.id: 2})
        w.advance_to(at)
        refused(self, self.post_raw, c.end + 1, {c.id: 3}, expect=CLVM_RAISE)
        self.opens_exactly_at(at + WINDOW, amount=970_000)

    def test_at_the_windows_end_a_root_must_reach_the_campaigns_end(self):
        w, c = self.w, self.camp
        w.advance_to(self.window_end)
        refused(self, self.post_raw, c.end - 1, {c.id: 1000}, expect=CLVM_RAISE)
        self.post_raw(c.end, {c.id: 1000})

    def test_covering_without_owing_more_starts_the_window_too(self):
        """The first root to reach the end is the final word even at the same total: it may move
        amounts between holders."""
        w, c = self.w, self.camp
        w.advance_to(c.end)
        self.settle_raw(self.post_raw(c.end - 1, {c.id: 1000}))
        w.advance_to(self.window_end + GRACE - 10)
        at = self.post_raw(c.end + 1, {c.id: 1000})
        w.advance_to(self.window_end + GRACE)
        refused(self, w.reclaim, c.id, expect=CLVM_RAISE)  # pending, and it covers the campaign first
        self.opens_exactly_at(at + WINDOW, amount=970_000)

    def test_a_root_that_owes_no_more_and_closes_nothing_moves_nothing(self):
        """Or an operator could hold a creator off for ever with roots that never reach the end."""
        w, c = self.w, self.camp
        w.advance_to(c.end)
        at = self.post_raw(c.end - 2, {c.id: 1000})
        self.settle_raw(at)
        w.advance_to(self.window_end - 1)
        self.post_raw(c.end - 1, {c.id: 1000})
        self.opens_exactly_at(self.window_end + GRACE, amount=970_000)

    def test_a_new_campaign_is_owed_nothing(self):
        self.assertEqual(self.w.state().campaign(self.camp.id).owed_since, 0)

    def settle_raw(self, at):
        self.w.advance_to(at)

    def test_later_roots_do_not_move_a_closed_campaign(self):
        w, c = self.w, self.camp
        w.advance_to(c.end)
        at = self.post_raw(c.end, {c.id: 1000})
        w.advance_to(at)
        self.settle_raw(self.post_raw(c.end + 5, {c.id: 1000}))
        self.settle_raw(self.post_raw(c.end + 9, {c.id: 1000}))
        self.post_raw(c.end + 12, {c.id: 1000})
        self.opens_exactly_at(at + WINDOW, amount=970_000)


class TestDisputesAndVetoes(LateRoot):
    def test_a_dispute_past_the_grace_blocks_and_its_rejection_restarts_the_clock(self):
        w, c = self.w, self.camp
        w.advance_to(self.window_end + GRACE - 20)
        self.post_raw(c.end, {c.id: 1000})
        w.dispute(1)
        self.assertIsNone(self.opens())
        w.advance_to(self.window_end + 2 * GRACE)
        refused(self, w.reclaim, c.id, expect=CLVM_RAISE)
        w.resolve(0)
        at = w.state().pending.activates_at
        self.assertGreater(at, w.h)
        self.opens_exactly_at(at + WINDOW, amount=970_000)

    def test_an_upheld_dispute_leaves_the_fallback(self):
        w, c = self.w, self.camp
        w.advance_to(c.end)
        self.post_raw(c.end, {c.id: 1000})
        w.dispute(1)
        w.resolve(1)
        self.opens_exactly_at(self.window_end + GRACE, amount=970_000)

    def test_a_vetoed_final_root_and_its_repost(self):
        w, c = self.w, self.camp
        w.advance_to(self.window_end - 5)
        self.post_raw(c.end, {c.id: 1000})
        w.veto(1)
        self.assertEqual(self.opens(), self.window_end + GRACE)
        w.advance_to(self.window_end)
        refused(self, w.reclaim, c.id, expect=CLVM_RAISE)
        at = self.post_raw(c.end, {c.id: 900})
        self.opens_exactly_at(at + WINDOW, amount=970_000)


class TestABondNamesItsRoot(LateRoot):
    def test_a_stranded_launcher_cannot_dispute_a_later_root_with_the_same_tree(self):
        """F-2 (review 2026-12-22): a root that only closes a campaign repeats the tree before it.
        A launcher funded against root 1 and never spent must not open a dispute on root 2."""
        w, c = self.w, self.camp
        bond = w.cfg.dispute_bond
        w.advance_to(c.end + 1)
        at = self.post_raw(c.end - 1, {c.id: 1000})
        ph = w.keys.ph("disputer")
        coin = w.sim.new_coin(ph, bond + 1)
        funded_for = w.d.pending_root()
        launcher = Coin(coin.coin_id(), w.d.bond_launcher_ph(ph, funded_for), bond)
        w.sim.spend_coins(w.create_from(coin, launcher.puzzle_hash, bond, w.launcher_id), [])
        w.advance_to(at)
        self.post_raw(c.end, {c.id: 1000})  # the same tree, root 2
        self.assertEqual(w.state().pending.root, w.state().active.root)

        def use(name):
            call = w.d.dispute(w.h, 2, ph, coin.coin_id())
            call.creations = []
            call.extra_spends = [w.d.bond_launcher_spend(launcher, ph, name)]
            return w.push([call])

        refused(self, use, funded_for, expect="MessageNotSentOrReceived")
        refused(self, use, w.d.pending_root(), expect="WrongPuzzleHash")
        w.dispute(2)  # control: a launcher funded for root 2
        self.assertEqual(w.state().dispute.root_id, 2)


class TestWhatAFinalRootMustSay(LateRoot):
    def test_a_covering_root_must_list_the_campaign(self):
        w, c = self.w, self.camp
        w.advance_to(c.end)
        refused(self, self.post_raw, c.end, {}, expect=CLVM_RAISE)
        self.post_raw(c.end - 1, {})  # one that does not reach the end need not
        self.settle()
        refused(self, self.post_raw, c.end, {}, expect=CLVM_RAISE)
        at = self.post_raw(c.end, {c.id: 0})
        self.opens_exactly_at(at + WINDOW, amount=970_000)

    def test_a_closed_total_is_final(self):
        w, c = self.w, self.camp
        w.advance_to(c.end + 40)
        self.post_raw(c.end, {c.id: 1000})
        self.settle()
        for total in (999, 1001, 970_000):
            refused(self, self.post_raw, c.end + 1, {c.id: total}, expect=CLVM_RAISE)
        refused(self, self.post_raw, c.end + 1, {}, expect=CLVM_RAISE)
        self.post_raw(c.end + 1, {c.id: 1000})

    def test_the_covering_root_itself_may_raise_the_total(self):
        w, c = self.w, self.camp
        w.advance_to(c.end)
        self.post_raw(c.end - 1, {c.id: 1000})
        self.settle()
        self.post_raw(c.end, {c.id: 970_000})
        self.assertEqual(w.state().pending.total_for(c.id), 970_000)

    def test_nobody_earned(self):
        """The engine closes a campaign no one qualified for, so its creator need not wait out the grace."""
        w, c = self.w, self.camp
        w.advance_to(c.end + 1)
        nobody = FixtureSource(lp_assets={POOL: tc.LP}, events={tc.LP: []})
        state, root = run_epoch(self.engine(), [c], nobody, c.end)
        self.assertEqual((root.root, root.totals, root.claims), (bytes(32), {c.id: 0}, []))
        w.post(root)
        at = w.state().pending.activates_at
        self.assertEqual(run_epoch(state, [c], nobody, c.end + 5), (state, None))  # and only once
        self.opens_exactly_at(at + WINDOW, amount=970_000)


class TestSeveralCampaigns(LateRoot):
    def test_each_campaign_keeps_its_own_clock(self):
        w, a = self.w, self.camp
        b = w.campaign("creator 2", 500_000, w.h + LEAD, a.end + 120, Kind.LP_HOLD, POOL, claim_window=WINDOW + 7, nonce=1)
        w.create(b, "creator 2")
        w.advance_to(a.end)
        at_a = self.post_raw(a.end, {a.id: 1000, b.id: 50})
        w.advance_to(at_a)
        at_2 = self.post_raw(a.end + 20, {a.id: 1000, b.id: 60})  # raises only b
        w.advance_to(at_2)
        w.rotate("next engine")
        st = w.state()
        self.assertEqual((st.campaign(a.id).owed_since, st.campaign(b.id).owed_since), (at_a, at_2))
        self.assertEqual(st.campaign(b.id).claimed, 0)
        w.advance_to(b.end)
        refused(self, self.post_raw, b.end, {a.id: 1000}, expect=CLVM_RAISE)  # drops b
        at_b = self.post_raw(b.end, {a.id: 1000, b.id: 60})
        self.opens_exactly_at(at_a + WINDOW, a, 970_000)
        self.opens_exactly_at(at_b + WINDOW + 7, b, 485_000)


class TestClaimsKeepTheClock(LateRoot):
    def test_a_claim_does_not_move_it(self):
        w, c = self.w, self.camp
        _, r = self.root_at(self.engine(), c.end)
        w.post(r)
        at = w.state().pending.activates_at
        w.advance_to(at + 30)
        w.claim(r, c.id, "alice")
        self.assertEqual(w.state().campaign(c.id).owed_since, at)
        w.claim(r, c.id, "bob")
        self.opens_exactly_at(at + WINDOW, amount=0)


class TestConfig(LateRoot):
    def test_init_refuses_a_short_grace(self):
        floor = 4 * (self.w.cfg.dispute_blocks + HEIGHT_WINDOW)
        refused(self, self.world, raw_config={"reclaim_grace": floor - 1}, expect=CLVM_RAISE)
        self.world(reclaim_grace=floor)

    def test_init_refuses_a_config_that_could_stop_every_root(self):
        """F-3 (review 2026-12-22): a campaign of no length divides by zero in every root that reaches it."""
        refused(self, self.world, raw_config={"min_campaign_length": 0}, expect=CLVM_RAISE)
        refused(self, self.world, raw_config={"dispute_blocks": 0}, expect=CLVM_RAISE)
        self.world(raw_config={"min_campaign_length": 1})

    def test_the_python_config_refuses_it_too(self):
        k = self.w.keys
        with self.assertRaises(ValueError):
            Config.testnet(bytes(32), bytes(32), k.ph("d"), k.ph("a"), k.ph("g"), k.ph("r"), reclaim_grace=WINDOW - 1)


class TestReadBack(LateRoot):
    """What a service rebuilds from the chain alone."""

    def test_the_replay_finds_the_revision_and_the_clock(self):
        w, c = self.w, self.camp
        _, r = self.root_at(self.engine(), c.end)
        self.active(r)
        w.claim(r, c.id, "alice")
        got = resync(w.sim, Puzzles(Clvm()), w.launcher_id)
        self.assertEqual((got.config, got.config.revision), (w.cfg, 2))
        self.assertEqual(got.distributor.snapshot(), w.d.snapshot())
        self.assertGreater(got.distributor.chain_state.campaign(c.id).owed_since, c.end)
        rebuilt = campaigns_from(got, Clvm())
        self.assertEqual(list(rebuilt), [c.id])

    def test_ids_name_the_revision(self):
        w, c = self.w, self.camp
        self.assertEqual(c.revision, 2)
        self.assertIsNotNone(w.state().campaign(c.id))  # the leaf derived the same id
        one = tc.SimWorld(reward_asset=self.ASSET).campaign("creator", c.amount, c.start, c.end, c.kind, c.target)
        self.assertEqual(one.revision, 1)

    def test_the_service_names_the_reason(self):
        w, c = self.w, self.camp
        ready = lambda: CampaignService.reclaim_ready(w.state(), w.h, c.id, GRACE)  # noqa: E731
        w.advance_to(self.window_end)
        with self.assertRaisesRegex(ValueError, "final root is not posted yet"):
            ready()
        at = self.post_raw(c.end, {c.id: 1000})
        with self.assertRaisesRegex(ValueError, "owes this campaign's holders more"):
            ready()
        w.advance_to(at)
        with self.assertRaisesRegex(ValueError, "full claim window from the last root"):
            ready()
        w.advance_to(at + WINDOW)
        self.assertEqual(ready().id, c.id)

    def test_the_early_refusal_names_the_height_a_late_root_moved_it_to(self):
        w, c = self.w, self.camp
        ready = lambda: CampaignService.reclaim_ready(w.state(), w.h, c.id, GRACE)  # noqa: E731
        with self.assertRaisesRegex(ValueError, f"claim window is open until at least height {self.window_end:,}$"):
            ready()  # no root covers the end yet, so a later one may still move it
        w.advance_to(c.end + 40)  # late, but inside the window counted from the end
        at = self.post_raw(c.end, {c.id: 1000})
        self.assertLess(w.h, self.window_end)
        self.assertGreater(at + WINDOW, self.window_end)
        with self.assertRaisesRegex(ValueError, f"claim window is open until height {at + WINDOW:,}$"):
            ready()


for _name, _cls in list(globals().items()):
    if isinstance(_cls, type) and issubclass(_cls, LateRoot) and _cls is not LateRoot:
        globals()[_name + "Cat"] = type(_name + "Cat", (_cls,), {"ASSET": CAT_ASSET, "__module__": __name__})
del _name, _cls


if __name__ == "__main__":
    unittest.main()

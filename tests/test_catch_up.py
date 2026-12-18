"""Catch-up after an adopted root (flpcr.engine.settle): what posted roots underpaid is paid from
the new credit of the holders they overpaid, and nothing else moves.

The case (mainnet 77a01b02, roots 112-172, 2026-12-18): roots posted from an LP crawl that had
lost four holders' coins were adopted as posted. The engine carries the difference as `owed`,
and the roots after them settle it, until every cumulative is the one the fixed crawl gives."""

import unittest
from fractions import Fraction

from flpcr import EngineState, FixtureSource, HolderEvent, Kind, run_epoch
from flpcr.engine import preview_accrued, settle
from flpcr.manifest import state_from_json, state_to_json
from flpcr.model import Campaign, Params

F = Fraction
A, B, C, D = (bytes([i]) * 32 for i in (0xA1, 0xB2, 0xC3, 0xD4))
DIST, POOL, LP = b"\x0d" * 32, b"\xb0" * 32, b"\x1b" * 32


class TestSettle(unittest.TestCase):
    def test_overpaid_credit_goes_to_the_underpaid(self):
        acc, owed = settle({A: F(10), B: F(0)}, {A: F(13), B: F(1)}, {A: F(-2), B: F(2)})
        self.assertEqual(acc, {A: F(11), B: F(3)})
        self.assertEqual(owed, {})

    def test_only_up_to_the_new_credit(self):
        acc, owed = settle({A: F(10), B: F(0)}, {A: F(11), B: F(1)}, {A: F(-5), B: F(5)})
        self.assertEqual(acc, {A: F(10), B: F(2)})  # A's cumulative does not fall
        self.assertEqual(owed, {A: F(-4), B: F(4)})

    def test_pro_rata_and_never_past_what_is_owed(self):
        acc, owed = settle({A: F(0), B: F(0), C: F(0)}, {A: F(9), B: F(0), C: F(0)}, {A: F(-3), B: F(2), C: F(1)})
        self.assertEqual(acc, {A: F(6), B: F(2), C: F(1)})
        self.assertEqual(owed, {})
        acc, owed = settle({A: F(0), B: F(0), C: F(0)}, {A: F(1), B: F(0), C: F(0)}, {A: F(-3), B: F(2), C: F(1)})
        self.assertEqual(acc, {A: F(0), B: F(2, 3), C: F(1, 3)})
        self.assertEqual(owed, {A: F(-2), B: F(4, 3), C: F(2, 3)})

    def test_several_overpaid_share_the_last_of_the_debt(self):
        acc, owed = settle({A: F(0), C: F(0)}, {A: F(4), C: F(4), B: F(0)}, {A: F(-2), C: F(-2), B: F(1)})
        self.assertEqual(acc, {A: F(7, 2), C: F(7, 2), B: F(1)})
        self.assertEqual(owed, {A: F(-3, 2), C: F(-3, 2)})

    def test_nothing_owed_changes_nothing(self):
        after = {A: F(3), B: F(1)}
        self.assertEqual(settle({}, after, {}), (after, {}))
        self.assertEqual(settle({}, after, {A: F(-1)}), (after, {A: F(-1)}))  # nobody to pay

    def test_invariants(self):
        before, after = {A: F(5), B: F(7), C: F(1)}, {A: F(8), B: F(7), C: F(9), D: F(2)}
        owed = {A: F(-4), B: F(3), C: F(-1), D: F(1, 2)}
        acc, left = settle(before, after, owed)
        self.assertEqual(sum(acc.values()), sum(after.values()))
        for ph in after:
            self.assertGreaterEqual(acc[ph], before.get(ph, 0))
            self.assertEqual(acc[ph] + left.get(ph, 0), after[ph] + owed.get(ph, 0))
            self.assertLessEqual(abs(left.get(ph, 0)), abs(owed.get(ph, 0)))


class TestCatchUpInTheEngine(unittest.TestCase):
    """An engine that ran on a lost crawl, then on the fixed one with the difference owed, ends at
    exactly the fixed crawl's accrual."""

    def setUp(self):
        self.c = Campaign(DIST, b"\xca" * 32, b"\xee" * 32, 1_000_000_000, 1000, 2000, Kind.LP_HOLD, POOL,
                          Params(time_bps=10_000, fees_bps=0))
        self.fixed = FixtureSource(lp_assets={POOL: LP}, events={LP: [HolderEvent(0, A, 3), HolderEvent(0, B, 1)]})
        self.lost = FixtureSource(lp_assets={POOL: LP}, events={LP: [HolderEvent(0, A, 3)]})

    def exact(self, end):
        return run_epoch(EngineState(DIST, height=1000), [self.c], self.fixed, end)[0]

    def adopted(self, upto):
        """The lost crawl's state through `upto`, with what the fixed crawl gives carried as owed."""
        lost = run_epoch(EngineState(DIST, height=1000), [self.c], self.lost, upto)[0]
        exact = self.exact(upto)
        owed = {self.c.id: {ph: exact.accrued[self.c.id].get(ph, F(0)) - lost.accrued[self.c.id].get(ph, F(0))
                            for ph in (A, B)}}
        return EngineState(DIST, lost.root_id, lost.height, lost.accrued, lost.link_count, lost.links_hash, owed)

    def test_settles_over_several_roots_then_matches_the_fixed_crawl(self):
        state, roots = self.adopted(1400), []
        for end in range(1450, 2001, 50):
            prior = state
            state, root = run_epoch(state, [self.c], self.fixed, end)
            roots.append(root)
            for ph in (A, B):  # no cumulative falls, and no total moves
                self.assertGreaterEqual(state.accrued[self.c.id].get(ph, 0), prior.accrued[self.c.id].get(ph, 0))
            self.assertEqual(sum(state.accrued[self.c.id].values()), sum(self.exact(end).accrued[self.c.id].values()))
        self.assertNotEqual(roots[0].claim_for(self.c.id, B).cumulative,
                            int(self.exact(1450).accrued[self.c.id][B]))  # still catching up at first
        self.assertEqual(state.owed, {})
        self.assertEqual(state.accrued, self.exact(2000).accrued)

    def test_preview_counts_the_catch_up(self):
        state = self.adopted(1400)
        shown = preview_accrued(state, [self.c], self.fixed, 1500)
        self.assertEqual(shown, run_epoch(state, [self.c], self.fixed, 1500)[0].accrued)

    def test_owed_survives_the_state_json(self):
        state = self.adopted(1400)
        self.assertEqual(state_from_json(state_to_json(state)), state)
        self.assertNotIn("owed", state_to_json(self.exact(1400)))  # old states read and write as before


if __name__ == "__main__":
    unittest.main()

"""Launchers anyone hints for this host cannot keep an honest launch from being found (review
2026-12-22, M-2): the hint is public, and each discovery pass reads at most MAX_NEW_PER_PASS."""

import unittest
from unittest import mock

import test_fleet
from test_fleet import HAVE_CHAIN, FleetWorld


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestDiscoveryCrowded(unittest.TestCase):
    def poison(self, fx, n, spend_eve=None):
        from chia_wallet_sdk import Clvm, Coin, CoinSpend, Constants
        from flpcr.chain.driver import Puzzles
        from flpcr.chain.values import to_program
        w, pin = fx.w, fx.fleet.pin
        k = w.keys
        c = Clvm()
        launcher = Puzzles(c).launcher
        made = []
        for i in range(n):
            fund = w.sim.new_coin(k.ph("mallory"), 1)
            lid = Coin(fund.coin_id(), Constants.singleton_launcher_hash(), 1).coin_id()
            eve_puzzle = spend_eve(c, i) if spend_eve else None
            eve_ph = eve_puzzle.tree_hash() if eve_puzzle else bytes([i]) * 32
            spends = [
                CoinSpend(fund, k.puzzle("mallory").serialize(),
                          to_program(w.clvm, [[51, Constants.singleton_launcher_hash(), 1, [pin.hint]]]).serialize()),
                CoinSpend(Coin(fund.coin_id(), Constants.singleton_launcher_hash(), 1), launcher.serialize(),
                          to_program(c, [eve_ph, 1, None]).serialize())]
            w.sim.spend_coins(spends, [])
            if eve_puzzle is not None:
                w.sim.spend_coins([CoinSpend(Coin(lid, eve_ph, 1), eve_puzzle.serialize(), to_program(c, []).serialize())], [])
            made.append(lid)
        return made

    def test_never_spent_eves_do_not_hide_a_later_launch(self):
        from flpcr.service.fleet import MAX_NEW_PER_PASS
        fx = FleetWorld()
        bad = self.poison(fx, MAX_NEW_PER_PASS)
        good = test_fleet.raw_launch(fx)            # an honest launch of the pinned build, hinted for this host
        for _ in range(2):
            with mock.patch("traceback.print_exc"):
                fx.fleet.step(discover=True, log=lambda m: None)
        self.assertTrue(all(b in fx.fleet.rejected for b in bad), "refused, so out of the way")
        self.assertIn(good, fx.fleet.hosted, "the honest launch is hosted")

    def test_the_control_without_poison(self):
        fx = FleetWorld()
        good = test_fleet.raw_launch(fx)
        fx.fleet.step(discover=True, log=lambda m: None)
        self.assertIn(good, fx.fleet.hosted)

    def test_eves_whose_spend_breaks_the_replay_do_not_either(self):
        """A spent eve whose puzzle is a two-argument curry holding a three-argument curry and whose
        solution is nil: resync raises IndexError (resync._decode, `to_list(solution)[2]`), which
        discover_new takes for a node error and retries for good."""
        from flpcr.service.fleet import MAX_NEW_PER_PASS

        def eve(c, i):
            inner = c.parse("(q)").curry([c.atom(b"a"), c.atom(b"b"), c.atom(bytes([i]))])
            return c.parse("(q)").curry([c.atom(b"x"), inner])

        fx = FleetWorld()
        bad = self.poison(fx, MAX_NEW_PER_PASS, spend_eve=eve)
        good = test_fleet.raw_launch(fx)
        for _ in range(2):
            with mock.patch("traceback.print_exc"):
                fx.fleet.step(discover=True, log=lambda m: None)
        self.assertTrue(all(b in fx.fleet.rejected for b in bad), "refused, so out of the way")
        self.assertIn(good, fx.fleet.hosted, "the honest launch is hosted")

    def test_sixteen_that_fail_for_any_other_reason_wait_behind_the_rest(self):
        """What the replay cannot name is retried as a node error, but no longer ahead of a launch not tried yet."""
        from flpcr.service.fleet import MAX_NEW_PER_PASS

        fx = FleetWorld()
        bad = set(self.poison(fx, MAX_NEW_PER_PASS))
        good = test_fleet.raw_launch(fx)
        adopt = fx.fleet.adopt

        def broken(lid, **kw):
            if lid in bad:
                raise KeyError("an answer nobody planned for")
            return adopt(lid, **kw)

        with mock.patch.object(fx.fleet, "adopt", broken), mock.patch("traceback.print_exc"):
            for _ in range(2):
                fx.fleet.step(discover=True, log=lambda m: None)
        self.assertIn(good, fx.fleet.hosted)
        self.assertFalse(bad & set(fx.fleet.rejected), "a node error is not a refusal")
        fx.fleet.step(discover=True, log=lambda m: None)
        self.assertEqual(fx.fleet.failed, {}, "read by a working node: nothing is left behind")



if __name__ == "__main__":
    unittest.main()

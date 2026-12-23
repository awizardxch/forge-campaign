"""Stuck payments through the rewards service: listed, refunded by the operator, swept by the guardian's
lock (Forge issue 740)."""

import functools
import unittest
from unittest import mock

import test_fleet
from test_chain import CAT_ASSET
from test_fleet import ASSET_A, HAVE_CHAIN, XCH, FleetWorld
from test_strays import FOREIGN_ASSET, coin_of, mistake

if HAVE_CHAIN:
    from chia_wallet_sdk import Signature, cat_puzzle_hash

    from test_guardian_gate import coin_spends


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestStrayService(unittest.TestCase):
    GRACE = 200
    DELEGATE_FEE = 50_000_000  # mainnet's
    ASSET = XCH

    def setUp(self):
        # Every live distributor reserves a delegate_fee; the other fixtures run with none, which hid a
        # refund that could never land (review 2026-12-22, M-1).
        with mock.patch.object(test_fleet, "SimWorld", functools.partial(test_fleet.SimWorld, delegate_fee=self.DELEGATE_FEE)):
            fx = self.fx = FleetWorld()
        fx.fleet = fx.new_fleet(reclaim_grace=self.GRACE)
        fx.fleet.boot()
        self.revision_1 = fx.fleet.get(fx.w.launcher_id).service
        q, _ = fx.launch(fx.creator(), self.ASSET)
        self.campaign = bytes.fromhex(q["campaign"])
        self.svc = fx.fleet.get(bytes.fromhex(q["launch"]["launcher_id"])).service
        self.sender = fx.w.bls()

    def pay(self, svc, asset, amount=5_000):
        world = type("W", (), {"d": svc.d, "sim": self.fx.w.sim, "clvm": svc.d.clvm})()
        _, stray = mistake(world, self.sender, amount, asset)
        self.fx.w.advance_to(self.fx.h + 2)
        return coin_of(stray)

    def held(self, ph, asset):
        ph = cat_puzzle_hash(asset, ph) if asset else ph
        return [c.amount for c in self.fx.w.sim.unspent_coins(ph, False)]

    def own(self):
        return None if self.ASSET == XCH else self.ASSET

    def test_listed_then_refunded_to_the_sender(self):
        for asset in (None, self.own() or CAT_ASSET, FOREIGN_ASSET):
            with self.subTest(asset=asset and asset[:2].hex()):
                coin = self.pay(self.svc, asset)
                row = next((r for r in self.svc.strays(fresh=True) if r["coin"] == coin.coin_id().hex()), None)
                if row is None:  # a foreign CAT with no hint: only its coin id finds it
                    self.assertNotIn(asset, (None, self.own()))
                else:
                    self.assertEqual((row["refund_to"], row["sweepable"]), (self.sender.puzzle_hash.hex(), False))
                out = self.svc.refund_stray(coin.coin_id(), wait=5, poll=0)
                self.assertEqual(out["refunded_to"], self.sender.puzzle_hash.hex())
                self.assertIn(5_000, self.held(self.sender.puzzle_hash, asset))
                self.assertFalse(self.svc.follow(), "the service applied its own spend")
                self.assertGreater(out["fee"], self.DELEGATE_FEE)
                with self.assertRaisesRegex(ValueError, "already spent"):
                    self.svc.refund_stray(coin.coin_id(), wait=5, poll=0)
        self.assertEqual(self.svc.strays(fresh=True), [])

    def test_one_listing_answers_for_a_while_and_reads_the_largest_only(self):
        from flpcr.chain.strays import find_strays

        self.assertEqual(self.svc.strays(), [])
        for amount in (10, 9_000, 300):
            self.pay(self.svc, None, amount)
        self.assertEqual(self.svc.strays(), [], "within the interval, the last answer")
        self.assertEqual(sorted(r["amount"] for r in self.svc.strays(fresh=True)), [10, 300, 9_000])
        self.assertEqual(sorted(x.coin.amount for x in find_strays(self.svc.chain, self.svc.d, limit=2)), [300, 9_000])

    def test_the_guardians_lock_sweeps_what_is_left(self):
        coin, guardian = self.pay(self.svc, self.own()), self.svc.d.cfg.guardian_ph
        args = {"coin": coin.coin_id()}
        with self.assertRaisesRegex(ValueError, "not the distributor's guardian"):
            self.svc.lock_action("sweep", self.svc.d.cfg.admin_ph, **args)
        with self.assertRaisesRegex(ValueError, "can be swept from height"):
            self.svc.lock_action("sweep", guardian, **args)
        self.fx.w.advance_to(self.fx.h + self.GRACE)
        to_creator = self.svc.lock_action("sweep", guardian, campaign_id=self.campaign, **args)
        self.assertEqual(to_creator["recipient"], self.svc.d.chain_state.campaign(self.campaign).creator.hex())
        half = self.svc.lock_action("sweep", guardian, hold=True, **args)
        self.assertEqual((half["condition"][:2], len(half["condition"]), half["recipient"]), ([66, 16], 3, guardian.hex()))
        spends, keys = coin_spends(half["spends"]), self.fx.w.keys
        with self.assertRaises(Exception):
            self.svc.chain.push(spends, Signature.infinity())
        lock = self.fx.w.sim.new_coin(guardian, 1)
        message = bytes.fromhex(half["condition"][2][2:])
        self.svc.chain.push(spends + [keys.spend(lock, keys.label_of(guardian), [[66, 16, message]])], Signature.infinity())
        self.assertIn(5_000, self.held(guardian, self.own()))
        self.assertTrue(self.svc.follow())

    def test_a_revision_1_distributor_says_it_cannot(self):
        coin = self.pay(self.revision_1, None)
        row = self.revision_1.strays(fresh=True)[0]
        self.assertEqual((row["coin"], row["refund_to"], row["sweep_from"]), (coin.coin_id().hex(), None, None))
        with self.assertRaisesRegex(ValueError, "cannot move"):
            self.revision_1.refund_stray(coin.coin_id())
        with self.assertRaisesRegex(ValueError, "cannot move"):
            self.revision_1.lock_action("sweep", self.revision_1.d.cfg.guardian_ph, coin=coin.coin_id())
        self.assertIn("lost for good", self.revision_1.status()["reserve_warning"])
        self.assertIn("guardian after 200 blocks", self.svc.status()["reserve_warning"])


class TestStrayServiceCat(TestStrayService):
    ASSET = ASSET_A


class TestStrayServiceWithoutADelegateFee(TestStrayService):
    DELEGATE_FEE = 0


if __name__ == "__main__":
    unittest.main()

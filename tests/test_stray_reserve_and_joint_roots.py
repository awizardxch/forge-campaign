"""Two properties of revision 1 distributors, on the simulator, for XCH and CAT rewards.

1. A payment sent straight to a distributor's reserve address is stuck: no spend of the
   distributor releases it, and it does not disturb the distributor (Forge issue 740). The
   finalizer messages one coin, the reserve whose parent it curries (audit CP-06).
   test_b2_fixes.py covers a decoy spent IN PLACE of the reserve; here it is an extra coin.
2. One operator coin can post the roots of several distributors in one bundle, which lands
   whole or not at all (Forge issue 741).
"""

import unittest
from unittest import mock

from test_chain import CAT_ASSET, HAVE_CHAIN, ChainTest, refused

if HAVE_CHAIN:
    from chia_wallet_sdk import Cat, CatInfo, Coin, LineageProof

    from flpcr.chain.sim import SimWorld, send_message_condition

from flpcr import EngineState, Kind, run_epoch

from test_chain import LEAD, POOL, WINDOW, lifecycle_src

NO_MESSAGE = "MessageNotSentOrReceived"


def pay_reserve_address(w, amount):
    """An ordinary payment to the reserve address, in the reward asset. Returns (coin, cat)."""
    if not w.d.is_cat:
        return w.sim.new_coin(w.d.reserve_ph, amount), None
    info = CatInfo(w.cfg.reward_asset, None, w.d.reserve_ph)
    grandparent = w.clvm.atom(b"stray" + amount.to_bytes(8, "big")).tree_hash()
    parent = Coin(grandparent, info.puzzle_hash(), amount)
    coin = Coin(parent.coin_id(), info.puzzle_hash(), amount)
    w.sim.insert_coin(coin)
    return coin, Cat(coin, LineageProof(grandparent, w.d.reserve_ph, amount), info)


class StrayCase(ChainTest):
    def setUp(self):
        super().setUp()
        self.created()

    def unspent(self, coin):
        return self.w.sim.coin_state(coin.coin_id()).spent_height is None

    def stray_spend(self, prepared, coin, cat):
        """The stray, given exactly the spend this generation authorizes for the real reserve."""
        d = self.w.d
        held = d.reserve_coin, d.reserve_cat
        d.reserve_coin, d.reserve_cat = coin, cat
        try:
            return d._reserve_spends(prepared.new_state, prepared.per_action, [])
        finally:
            d.reserve_coin, d.reserve_cat = held


class TestStrayPayment(StrayCase):
    def test_the_whole_life_of_a_campaign_leaves_it_untouched(self):
        w, c = self.w, self.camp
        stray, _ = pay_reserve_address(w, 5_000)
        self.assertEqual(stray.puzzle_hash, w.d.reserve_coin.puzzle_hash)
        self.assertEqual(w.state().reserve, 970_000)  # it funds nothing
        _, root = self.root_at(self.engine(), c.end)
        self.active(root)
        self.assertEqual(w.claim(root, c.id, "alice"), 727_500)
        w.advance_to(c.end + WINDOW)
        self.assertEqual(w.reclaim(c.id), 242_500)  # the creator does not receive it either
        self.assertEqual((w.state().reserve, w.reserve_on_chain()), (0, 0))
        self.assertTrue(self.unspent(stray))

    def test_the_spend_that_moves_the_reserve_does_not_release_it(self):
        w, c = self.w, self.camp
        # As large as the reserve, so the copied spend balances and only the message is missing.
        stray, cat = pay_reserve_address(w, w.state().reserve)
        _, root = self.root_at(self.engine(), c.end)
        call = w.d.post_root(w.h, root.root_id, root.start, root.end, root.root, sorted(root.totals.items()))
        extra = self.stray_spend(w.d.prepare([call]), stray, cat)
        refused(self, w.push, [call], [lambda: extra], expect=NO_MESSAGE)
        self.assertTrue(self.unspent(stray))
        w.push([call])  # the control: the same post without the stray lands
        self.assertEqual(w.state().pending.root_id, 1)

    def test_it_cannot_be_spent_alone(self):
        w, c = self.w, self.camp
        stray, cat = pay_reserve_address(w, w.state().reserve)
        _, root = self.root_at(self.engine(), c.end)
        call = w.d.post_root(w.h, root.root_id, root.start, root.end, root.root, sorted(root.totals.items()))
        alone = self.stray_spend(w.d.prepare([call]), stray, cat)
        refused(self, w.sim.spend_coins, alone, [], expect=NO_MESSAGE)


class TestJointRoots(ChainTest):
    COUNT = 3

    def setUp(self):
        self.first = SimWorld(reward_asset=self.ASSET)
        self.worlds = [self.first]
        # The others live on the same chain, each with its own launcher.
        with mock.patch("flpcr.chain.sim.Simulator", return_value=self.first.sim):
            self.worlds += [SimWorld(reward_asset=self.ASSET) for _ in range(self.COUNT - 1)]
        self.assertEqual(len({w.launcher_id for w in self.worlds}), self.COUNT)
        self.alice, self.bob = self.first.keys.ph("alice"), self.first.keys.ph("bob")
        src = lifecycle_src((self.alice, 3), (self.bob, 1))
        start = self.first.h + LEAD + 8
        self.camps = [w.campaign("creator", 1_000_000 * (i + 1), start, start + 40, Kind.LP_HOLD, POOL,
                                 claim_window=WINDOW) for i, w in enumerate(self.worlds)]
        for w, c in zip(self.worlds, self.camps):
            w.create(c, "creator")
        self.first.advance_to(start + 41)
        self.roots = [run_epoch(EngineState(w.launcher_id, height=start), [c], src, start + 40)[1]
                      for w, c in zip(self.worlds, self.camps)]

    def prepare(self):
        h = self.first.h
        return [w.d.prepare([w.d.post_root(h, r.root_id, r.start, r.end, r.root, sorted(r.totals.items()))])
                for w, r in zip(self.worlds, self.roots)]

    def operator_spend(self, prepared, skip=None):
        """ONE operator coin with every distributor's message (`skip` leaves one out)."""
        w = self.first
        conditions = []
        for i, (world, p) in enumerate(zip(self.worlds, prepared)):
            for m in p.messages:
                self.assertEqual(m.sender, w.engine_ph)
                if i != skip:
                    conditions.append(send_message_condition(m.message, world.d.coin.coin_id(), m.mode))
        coin = w.sim.new_coin(w.engine_ph, 1)
        return [w.keys.spend(coin, "engine", conditions + [[51, w.keys.ph("change"), 1]])]

    def bundle(self, prepared, **kw):
        return [s for p in prepared for s in p.spends] + self.operator_spend(prepared, **kw)

    def pending(self):
        return [w.sim.coin_state(w.d.coin.coin_id()).spent_height is not None for w in self.worlds]

    def test_one_operator_coin_posts_every_root(self):
        prepared = self.prepare()
        self.first.sim.spend_coins(self.bundle(prepared), [])
        for w, p in zip(self.worlds, prepared):
            w.d.apply(p)
            self.assertEqual(w.state().pending.root_id, 1)
        self.first.advance_to(max(w.state().pending.activates_at for w in self.worlds))
        for i, (w, c, r) in enumerate(zip(self.worlds, self.camps, self.roots)):
            self.assertEqual(w.claim(r, c.id, "alice"), 727_500 * (i + 1))

    def test_a_missing_message_refuses_them_all(self):
        refused(self, self.first.sim.spend_coins, self.bundle(self.prepare(), skip=1), [], expect=NO_MESSAGE)
        self.assertEqual(self.pending(), [False] * self.COUNT)

    def test_one_distributor_spent_first_refuses_them_all_and_separate_posts_still_land(self):
        prepared = self.prepare()
        moved = self.worlds[1]
        moved.set_delegate("carol", self.bob)  # anyone can spend the singleton between build and push
        refused(self, self.first.sim.spend_coins, self.bundle(prepared), [])
        self.assertEqual([w.state().pending for w in self.worlds], [None] * self.COUNT)
        for w, r in zip(self.worlds, self.roots):  # the fallback
            w.post(r)
            self.assertEqual(w.state().pending.root_id, 1)

    def test_cost_against_separate_posts(self):
        prepared = self.prepare()
        cost = self.first.d.spend_cost
        joint = cost(self.bundle(prepared))
        separate = 0
        for w, p in zip(self.worlds, prepared):
            m, = p.messages
            coin = self.first.sim.new_coin(self.first.engine_ph, 1)
            separate += cost(list(p.spends) + [self.first.keys.spend(coin, "engine", [
                send_message_condition(m.message, w.d.coin.coin_id(), m.mode), [51, self.first.keys.ph("change"), 1]])])
        print(f"\n{'CAT' if self.first.d.is_cat else 'XCH'}: {self.COUNT} roots, joint {joint:,}, separate {separate:,}, "
              f"saved {100 * (separate - joint) / separate:.1f}%")
        self.assertLess(joint, separate)


class TestStrayPaymentCat(TestStrayPayment):
    ASSET = CAT_ASSET


class TestJointRootsCat(TestJointRoots):
    ASSET = CAT_ASSET


del ChainTest, StrayCase  # the shared bases are not tests of this file

if __name__ == "__main__":
    unittest.main()

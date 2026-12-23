"""What the second review of revision 2 tried on the stray leaves (reviews/2026-12-22, third pass):
the eve reserve, chained generations, strays before `init`, and hostile solutions against resync."""
import unittest

from chia_wallet_sdk import Clvm, Coin, CoinSpend, Constants, Simulator

from flpcr.chain.driver import Distributor, Puzzles
from flpcr.chain.sim import Keys, SimWorld
from flpcr.chain.values import to_program
from flpcr.distributor import Config
from test_chain import refused
from test_strays import forced, mistake

GRACE = 200
UNRECEIVED = "MessageNotSentOrReceived"


def real_launch(init=False):
    """An XCH revision-2 distributor launched as the live service launches one: the funding coin is a
    STANDARD WALLET coin, so the eve reserve's parent passes refund_stray's parent rule and (not being at
    the reserve address) sweep_stray's. Only the finalizer's own message protects it."""
    w = SimWorld.__new__(SimWorld)
    w.clvm, w.sim = Clvm(), Simulator()
    w.puzzles, w.keys, w.wallets = Puzzles(w.clvm), Keys(w.clvm), {}
    k = w.keys
    funder = w.sim.bls(1)
    w.wallets[funder.puzzle_hash] = funder
    fund = w.sim.new_coin(funder.puzzle_hash, 1)
    w.launcher_id = Coin(fund.coin_id(), Constants.singleton_launcher_hash(), 1).coin_id()
    w.cfg = Config.testnet(w.launcher_id, bytes(32), k.ph("dev"), k.ph("admin"), k.ph("guardian"), k.ph("router"),
                           reclaim_grace=GRACE, delegate_fee=0)
    w.engine_ph = k.ph("engine")
    w.d = Distributor(w.puzzles, w.cfg, w.engine_ph)
    c = w.clvm
    pay = c.standard_spend(funder.pk, c.delegated_spend([to_program(c, x) for x in w.d.funding_conditions(fund)]))
    w.sim.spend_coins([CoinSpend(fund, pay.puzzle.serialize(), pay.solution.serialize()), w.d.launcher_spend(fund)],
                      [funder.sk])
    if init:
        w.push([w.d.init(w.h)])
    return w, funder, fund


class TestEveReserve(unittest.TestCase):
    """The first reserve of a distributor is the child of a standard wallet coin and holds 0."""

    def test_refund_naming_the_eve_reserve(self):
        w, funder, fund = real_launch()
        w.advance_to(w.h + 3)
        reserve = w.d.reserve_coin
        self.assertEqual(reserve.parent_coin_info, fund.coin_id())
        # (a) the leaf's id IS the reserve's: the action is accepted locally
        call = w.d.refund_stray(w.h, reserve, fund, funder.pk)
        prepared = w.d.prepare([call])
        self.assertEqual([s.coin.coin_id() for s in prepared.spends].count(reserve.coin_id()), 2)
        # reserve spent by the finalizer's puzzle only: the stray message is never received
        refused(self, w.push, [forced(call, "refund_stray", extra_spends=[])], expect=UNRECEIVED)
        # reserve spent by the release puzzle only: the finalizer's message is never received
        spends = [prepared.spends[0]] + list(prepared.spends[2:])
        with self.assertRaises(Exception) as e:
            w.sim.spend_coins(spends, [])
        self.assertIn(UNRECEIVED, str(e.exception))
        self.assertIsNone(w.sim.coin_state(reserve.coin_id()).spent_height)
        w.push([w.d.init(w.h)])  # the distributor is alive

    def test_sweep_naming_the_eve_reserve_after_the_grace(self):
        w, funder, fund = real_launch()
        w.advance_to(w.h + GRACE + 3)
        reserve = w.d.reserve_coin
        call = w.d.sweep_stray(w.h, reserve, fund)
        prepared = w.d.prepare([call])  # the leaf accepts: the parent is not at the reserve address
        refused(self, w.push, [forced(call, "sweep_stray", extra_spends=[])], expect=UNRECEIVED)
        msgs = w.send(w.cfg.guardian_ph, call.messages[0].message, 16)
        with self.assertRaises(Exception) as e:
            w.sim.spend_coins([prepared.spends[0]] + list(prepared.spends[2:]) + msgs, [])
        self.assertIn(UNRECEIVED, str(e.exception))
        self.assertIsNone(w.sim.coin_state(reserve.coin_id()).spent_height)

    def test_strays_work_before_init(self):
        """Neither leaf reads `initialized`: a stray is movable on a distributor that never ran init."""
        w, funder, fund = real_launch()
        sender = w.bls()
        parent, stray = mistake(w, sender, 4_000)
        w.advance_to(w.h + 2)
        w.push([w.d.refund_stray(w.h, stray, parent, sender.pk)])
        self.assertIn(4_000, [c.amount for c in w.sim.unspent_coins(sender.puzzle_hash, False)])


class TestChained(unittest.TestCase):
    """Two generations in one bundle: the second generation's stray action aimed at either reserve."""

    def world(self):
        w = SimWorld(reclaim_grace=GRACE)
        w.advance_to(w.h + 3)
        self.sender = w.bls()
        return w

    def test_second_generation_cannot_reach_the_first_or_second_reserve(self):
        w = self.world()
        p1, s1 = mistake(w, self.sender, 5_000)
        p2, s2 = mistake(w, self.sender, 6_000)
        w.advance_to(w.h + GRACE + 2)
        h = w.h
        r1 = w.d.reserve_coin
        r1_parent = w.sim.coin_state(r1.parent_coin_info).coin
        g1 = w.d.prepare([w.d.refund_stray(h, s1, p1, self.sender.pk)])
        mark = w.d._mark()
        w.d.apply(g1)
        r2 = w.d.reserve_coin
        # honest: generation 2 refunds the other stray in the same bundle
        g2 = w.d.prepare([w.d.refund_stray(h, s2, p2, self.sender.pk)])
        # hostile generation 2: sweep naming R1 (spent by generation 1) with R1 run on the release puzzle
        for target, parent in ((r1, r1_parent), (r2, r1)):
            for leaf in ("sweep", "refund"):
                if leaf == "sweep":
                    bad = w.d.sweep_stray(h, target, parent)
                    bad = forced(bad, "sweep_stray", {3: b"\x11" * 32})  # lie about the parent's puzzle hash: passes the leaf
                else:
                    bad = w.d.refund_stray(h, target, parent, self.sender.pk)
                try:
                    gb = w.d.prepare([bad])
                except Exception:
                    continue
                msgs = [x for m in gb.messages for x in w.send(m.sender, m.message, m.mode)]
                with self.assertRaises(Exception) as e:
                    w.sim.spend_coins(list(g1.spends) + [gb.spends[0], gb.spends[1]] + msgs, [self.sender.sk])
                self.assertIn(UNRECEIVED, str(e.exception), (leaf, target is r1))
        w.sim.spend_coins(list(g1.spends) + list(g2.spends), [])
        got = sorted(c.amount for c in w.sim.unspent_coins(self.sender.puzzle_hash, False) if c.amount > 1)
        self.assertEqual(got, [5_000, 6_000])


class TestResyncAfterAHostileStraySolution(unittest.TestCase):
    """refund_stray is permissionless: whoever pushes it writes its solution. The service replays every
    solution at boot (resync), so a solution the chain accepts must never stop the replay."""

    def run_with(self, edit):
        from flpcr.chain.resync import resync
        w = SimWorld(reclaim_grace=GRACE)
        w.advance_to(w.h + 3)
        sender = w.bls()
        parent, stray = mistake(w, sender, 5_000)
        w.advance_to(w.h + 2)
        call = w.d.refund_stray(w.h, stray, parent, sender.pk)
        call.action.solution = edit(w.clvm, call.action.solution)
        w.push([call])
        got = resync(w.sim, Puzzles(Clvm()), w.launcher_id)
        self.assertEqual(got.distributor.coin.coin_id(), w.d.coin.coin_id())

    def test_extra_trailing_arguments(self):
        self.run_with(lambda c, s: [*s, b"junk", [b"more"]])

    def test_an_improper_list(self):
        def improper(c, s):
            tail = c.atom(b"\x07")
            for item in reversed(s):
                tail = c.pair(to_program(c, item), tail)
            return tail
        self.run_with(improper)


if __name__ == "__main__":
    unittest.main()

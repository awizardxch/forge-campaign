"""Payments stuck at the reserve address (Forge issue 740): refund_stray and sweep_stray, on revision
2's real leaves on the simulator, for an XCH and a CAT distributor.

The reserve sits at the same address, so TestReserveIsSafe matters most: with stray.rue's guards
removed the guardian takes the whole reserve, and with either one left it cannot.
"""

import hashlib
import importlib.util
import pathlib
import shutil
import sys
import tempfile
import unittest
from dataclasses import replace
from functools import lru_cache
from types import SimpleNamespace
from unittest import mock

from test_chain import CAT_ASSET, CLVM_RAISE, HAVE_CHAIN, LEAD, POOL, WINDOW, lifecycle_src, refused

if HAVE_CHAIN:
    from chia_wallet_sdk import (
        Cat, CatInfo, CatSpend, Clvm, Coin, CoinSpend, Constants, LineageProof, Spend, cat_puzzle_hash,
    )

    from flpcr.chain.auth import MODE_PUZZLE_TO_ANY, Message
    from flpcr.chain.driver import Action, Distributor, LeafCall, Puzzles
    from flpcr.chain.resync import resync
    from flpcr.chain.sim import SimWorld
    from flpcr.chain.strays import NotAStray, read_stray
    from flpcr.chain.values import to_program
    from flpcr.clvm import sha256tree

from flpcr import EngineState, Kind, run_epoch

CONTRACTS = pathlib.Path(__file__).resolve().parents[1] / "contracts"
HAVE_RUE = shutil.which("rue") is not None
FOREIGN_ASSET = b"\x77" * 32
GRACE = 200
UNRECEIVED = "MessageNotSentOrReceived"
TOO_EARLY = "AssertHeightRelativeFailed"
AGE = "AssertHeightRelative { height: age },"
PARENT = "assert parent_full_ph != reserve_full_ph;"


@lru_cache(None)
def variant(name, drop):
    """One leaf's hex with the lines `drop` removed, wherever in revision 2's sources they are."""
    spec = importlib.util.spec_from_file_location("flpcr_contracts_build", CONTRACTS / "build.py")
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    with tempfile.TemporaryDirectory() as tmp:
        project = pathlib.Path(tmp) / "contracts"
        shutil.copytree(CONTRACTS / "puzzles", project / "puzzles")
        shutil.copy(CONTRACTS / "Rue.toml", project)
        found = 0
        for path in ((project / "puzzles" / "flpcr_v2" / f) for f in ("stray.rue", f"{name}.rue")):
            lines = path.read_text(encoding="utf-8").splitlines()
            kept = [line for line in lines if line.strip() not in drop]
            found += len(lines) - len(kept)
            path.write_text("\n".join(kept) + "\n", encoding="utf-8")
        if found != len(drop):
            raise ValueError(f"{drop} should each name one line, found {found}")
        return build.compile_hex(f"flpcr_v2/{name}.rue", project)


def world(asset, drop=(), leaf="sweep_stray", **kw):
    class Weakened(Puzzles):
        def __init__(self, clvm):
            super().__init__(clvm)
            if drop:
                self.mods["v2/" + leaf] = clvm.deserialize(bytes.fromhex(variant(leaf, tuple(drop))))

    with mock.patch("flpcr.chain.sim.Puzzles", Weakened):
        return SimWorld(reward_asset=asset, reclaim_grace=GRACE, **kw)


def cat_at(w, asset, ph, amount):
    info = CatInfo(asset, None, ph)
    grandparent = hashlib.sha256(ph + asset + amount.to_bytes(8, "big")).digest()
    parent = Coin(grandparent, info.puzzle_hash(), amount)
    coin = Coin(parent.coin_id(), info.puzzle_hash(), amount)
    w.sim.insert_coin(coin)
    return Cat(coin, LineageProof(grandparent, ph, amount), info)


def mistake(w, wallet, amount, asset=None):
    """`wallet` pays `amount` to the reserve address. Returns (parent coin, what to pass the driver)."""
    c = w.clvm
    pay = wallet_spend(w, wallet, [[51, w.d.reserve_ph, amount]])
    if asset is None:
        src = w.sim.new_coin(wallet.puzzle_hash, amount)
        spends = [CoinSpend(src, pay.puzzle.serialize(), pay.solution.serialize())]
        stray = Coin(src.coin_id(), w.d.reserve_ph, amount)
    else:
        cat = cat_at(w, asset, wallet.puzzle_hash, amount)
        c.spend_cats([CatSpend(cat, pay)])
        spends, src, stray = list(c.coin_spends()), cat.coin, cat.child(w.d.reserve_ph, amount)
    w.sim.spend_coins(spends, [wallet.sk])
    return src, stray


def wallet_spend(w, wallet, conditions):
    c = w.clvm
    return c.standard_spend(wallet.pk, c.delegated_spend([to_program(c, x) for x in conditions]))


def coin_of(stray):
    return stray if isinstance(stray, Coin) else stray.coin


def forced(call, leaf, solution_edit=None, **kw):
    """`call` with fields of its action's solution replaced: {index: value}."""
    solution = list(call.action.solution)
    for i, value in (solution_edit or {}).items():
        solution[i] = value
    return LeafCall(Action(leaf, solution), messages=kw.get("messages", call.messages), fee=kw.get("fee", call.fee),
                    extra_spends=kw.get("extra_spends", call.extra_spends))


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class StrayCase(unittest.TestCase):
    ASSET = bytes(32)

    def own(self):
        return None if self.ASSET == bytes(32) else self.ASSET

    def world(self, drop=(), leaf="sweep_stray", **kw):
        w = world(self.ASSET, drop, leaf, **kw)
        w.advance_to(w.h + 3)
        self.camp = w.campaign("creator", 1_000_000, w.h + LEAD + 2, w.h + LEAD + 42, Kind.LP_HOLD, POOL,
                               claim_window=WINDOW)
        w.create(self.camp, "creator")
        self.sender = w.bls()
        return w

    def stuck(self, amount=5_000, asset="own", wait=2, **kw):
        w = self.world(**kw)
        parent, stray = mistake(w, self.sender, amount, self.own() if asset == "own" else asset)
        w.advance_to(w.h + wait)
        return w, parent, stray

    def received(self, w, ph, asset):
        ph = cat_puzzle_hash(asset, ph) if asset else ph
        return [c.amount for c in w.sim.unspent_coins(ph, False) if c.amount != 1]  # not the wallets' own mojo

    def finish(self, w):
        """The campaign runs to its end as if nothing had happened."""
        camp = self.camp
        w.advance_to(max(w.h, camp.end + 1))
        root = run_epoch(EngineState(w.launcher_id, height=camp.start), [camp],
                         lifecycle_src((w.keys.ph("alice"), 3), (w.keys.ph("bob"), 1)), camp.end)[1]
        w.post(root)
        w.advance_to(w.state().pending.activates_at)
        self.assertEqual(w.claim(root, camp.id, "alice"), 727_500)
        w.advance_to(w.h + WINDOW + 1)
        self.assertEqual(w.reclaim(camp.id), 242_500)


class TestRefund(StrayCase):
    def test_any_asset_goes_back_to_its_sender_and_the_campaign_runs_on(self):
        for asset in (None, CAT_ASSET, FOREIGN_ASSET):
            with self.subTest(asset=asset and asset[:2].hex()):
                w, parent, stray = self.stuck(asset=asset)
                before = w.d.state.tree_hash()
                prepared = w.push([w.d.refund_stray(w.h, stray, parent, self.sender.pk)])
                self.assertEqual(self.received(w, self.sender.puzzle_hash, asset), [5_000])
                self.assertEqual((w.d.state.tree_hash(), w.reserve_on_chain()), (before, 970_000))
                self.assertEqual(w.sim.coin_state(w.d.coin.coin_id()).spent_height, None)
                self.finish(w)
        print(f"\nrefund: {w.d.spend_cost(prepared.spends):,} cost")

    def test_a_payment_as_large_as_the_reserve(self):
        w, parent, stray = self.stuck(970_000)
        w.push([w.d.refund_stray(w.h, stray, parent, self.sender.pk)])
        self.assertEqual(self.received(w, self.sender.puzzle_hash, self.own()), [970_000])
        self.assertEqual(w.reserve_on_chain(), 970_000)

    def test_two_in_one_spend_and_beside_another_action(self):
        w, parent, stray = self.stuck()
        parent2, stray2 = mistake(w, self.sender, 7_000)
        w.advance_to(w.h + 2)
        w.push([w.d.refund_stray(w.h, stray, parent, self.sender.pk), w.d.refund_stray(w.h, stray2, parent2, self.sender.pk),
                w.d.delegate(w.h, w.keys.ph("carol"), w.keys.ph("hot"), 1)])
        got = self.received(w, self.sender.puzzle_hash, None) + (self.received(w, self.sender.puzzle_hash, self.own())
                                                                 if self.own() else [])
        self.assertEqual(sorted(got), [5_000, 7_000])

    def test_the_network_fee_must_be_paid(self):
        w, parent, stray = self.stuck(delegate_fee=1_000)
        call = w.d.refund_stray(w.h, stray, parent, self.sender.pk)
        refused(self, w.push, [forced(call, "refund_stray", fee=0)], expect="ReserveFeeConditionFailed")
        w.push([w.d.refund_stray(w.h, stray, parent, self.sender.pk)])

    def test_the_successor_is_named_with_a_stray_of_the_same_asset_in_the_spend(self):
        """The services wait for `successor_coin`: a second coin at the reserve's own puzzle hash must
        not confuse it (it counted coins at that address before)."""
        w, parent, stray = self.stuck()
        prepared = w.d.prepare([w.d.refund_stray(w.h, stray, parent, self.sender.pk)])
        named = w.d.successor_coin(prepared)
        w.push([w.d.refund_stray(w.h, stray, parent, self.sender.pk)])
        self.assertEqual(named.coin_id(), w.d.coin.coin_id())
        self.assertIsNotNone(w.sim.coin_state(named.coin_id()))


class TestRefundRefusals(StrayCase):
    def test_nobody_else_can_be_named(self):
        w, parent, stray = self.stuck()
        thief = w.bls()
        refused(self, w.push, [w.d.refund_stray(w.h, stray, parent, thief.pk)], expect=UNRECEIVED)
        honest = w.d.refund_stray(w.h, stray, parent, self.sender.pk)
        theirs = w.d._stray_spend(stray, thief.puzzle_hash, 1)  # the right action, the coin's spend edited
        refused(self, w.push, [forced(honest, "refund_stray", extra_spends=theirs)], expect=UNRECEIVED)
        w.push([w.d.refund_stray(w.h, stray, parent, self.sender.pk)])

    def test_the_same_stray_twice_in_one_spend(self):
        w, parent, stray = self.stuck()
        first, second = (w.d.refund_stray(w.h, stray, parent, self.sender.pk) for _ in range(2))
        second.extra_spends = []
        refused(self, w.push, [first, second], expect=UNRECEIVED)

    def test_a_sender_that_is_not_a_standard_wallet_waits_for_the_sweep(self):
        """An offer's settlement puzzle (anyone could take the refund) and a singleton (nobody could)."""
        w = self.world()
        for ph in (Constants.settlement_payment_hash(), hashlib.sha256(b"a singleton's puzzle").digest()):
            parent = w.sim.new_coin(ph, 5_000)
            stray = Coin(parent.coin_id(), w.d.reserve_ph, 5_000)
            w.sim.insert_coin(stray)
            w.advance_to(w.h + 2)
            refused(self, w.push, [w.d.refund_stray(w.h, stray, parent, self.sender.pk)], expect=UNRECEIVED)
            w.advance_to(w.h + GRACE + 1)
            w.push([w.d.sweep_stray(w.h, stray, parent)])
        self.assertEqual(self.received(w, w.keys.ph("guardian"), None), [5_000, 5_000])


class TestSweep(StrayCase):
    def test_to_the_multisig_for_any_asset(self):
        for asset in (None, CAT_ASSET, FOREIGN_ASSET):
            with self.subTest(asset=asset and asset[:2].hex()):
                w, parent, stray = self.stuck(asset=asset, wait=GRACE + 1)
                before = w.d.state.tree_hash()
                prepared = w.push([w.d.sweep_stray(w.h, stray, parent)])
                self.assertEqual(self.received(w, w.keys.ph("guardian"), asset), [5_000])
                self.assertEqual((w.d.state.tree_hash(), w.reserve_on_chain()), (before, 970_000))
                self.finish(w)
        print(f"\nsweep: {w.d.spend_cost(prepared.spends):,} cost")

    def test_to_a_campaigns_creator(self):
        w, parent, stray = self.stuck(wait=GRACE + 1)
        before = self.received(w, w.keys.ph("creator"), self.own())
        w.push([w.d.sweep_stray(w.h, stray, parent, self.camp.id)])
        self.assertEqual(sorted(self.received(w, w.keys.ph("creator"), self.own())), sorted([*before, 5_000]))

    def test_a_mistaken_sale_reaches_the_multisig_which_can_repay_the_seller(self):
        """A seller's offer asks to be paid at the reserve address by mistake, and is taken. The
        buyer has the goods and funded the payment, so only a person can say whose it is."""
        w = self.world()
        asset, offer, buyer = self.own(), Constants.settlement_payment_hash(), w.bls()
        goods = cat_at(w, FOREIGN_ASSET, self.sender.puzzle_hash, 900)
        nonce = sha256tree([goods.coin.coin_id()])
        asked = to_program(w.clvm, (nonce, [[w.d.reserve_ph, 5_000, [w.d.reserve_ph]]])).tree_hash()
        settlement_ph = cat_puzzle_hash(asset, offer) if asset else offer
        c = w.clvm
        c.spend_cats([CatSpend(goods, wallet_spend(w, self.sender, [
            [51, offer, 900], [63, hashlib.sha256(settlement_ph + asked).digest()]]))])
        spends = list(c.coin_spends())

        def settle(coin, cat, nonce, ph, amount):
            puzzle, solution = c.settlement_payment(), to_program(c, [(nonce, [[ph, amount, [ph]]])])
            if cat is None:
                return [CoinSpend(coin, puzzle.serialize(), solution.serialize())]
            c.spend_cats([CatSpend(cat, Spend(puzzle, solution))])
            return list(c.coin_spends())

        pay = wallet_spend(w, buyer, [[51, offer, 5_000]])
        if asset is None:
            src = w.sim.new_coin(buyer.puzzle_hash, 5_000)
            spends.append(CoinSpend(src, pay.puzzle.serialize(), pay.solution.serialize()))
            settlement, cat = Coin(src.coin_id(), offer, 5_000), None
        else:
            paying = cat_at(w, asset, buyer.puzzle_hash, 5_000)
            c.spend_cats([CatSpend(paying, pay)])
            spends += list(c.coin_spends())
            src, cat = paying.coin, paying.child(offer, 5_000)
            settlement = cat.coin
        spends += settle(settlement, cat, nonce, w.d.reserve_ph, 5_000)
        held = goods.child(offer, 900)
        spends += settle(held.coin, held, sha256tree([src.coin_id()]), buyer.puzzle_hash, 900)
        w.sim.spend_coins(spends, [self.sender.sk, buyer.sk])
        stray = cat.child(w.d.reserve_ph, 5_000) if cat else Coin(settlement.coin_id(), w.d.reserve_ph, 5_000)
        w.advance_to(w.h + GRACE + 1)
        w.push([w.d.sweep_stray(w.h, stray, settlement)])
        self.assertEqual(self.received(w, w.keys.ph("guardian"), asset), [5_000])


class TestSweepRefusals(StrayCase):
    def test_not_before_the_grace_and_the_refund_comes_first(self):
        w, parent, stray = self.stuck()
        born = w.sim.coin_state(coin_of(stray).coin_id()).created_height
        w.advance_to(born + GRACE - 1)
        refused(self, w.push, [w.d.sweep_stray(w.h, stray, parent)], expect=TOO_EARLY)
        short = w.d._stray_spend(stray, w.keys.ph("guardian"), 1)
        refused(self, w.push, [forced(w.d.sweep_stray(w.h, stray, parent), "sweep_stray", extra_spends=short)],
                expect=UNRECEIVED)
        w.push([w.d.refund_stray(w.h, stray, parent, self.sender.pk)])
        self.assertEqual(self.received(w, self.sender.puzzle_hash, self.own()), [5_000])

    def test_only_the_multisig(self):
        w, parent, stray = self.stuck(wait=GRACE + 1)
        for who in ("admin", "engine", "creator", "router", "mallory"):
            refused(self, w.push, [w.d.sweep_stray(w.h, stray, parent)], senders={w.cfg.guardian_ph: w.keys.ph(who)},
                    expect=UNRECEIVED)
        refused(self, w.push, [forced(w.d.sweep_stray(w.h, stray, parent), "sweep_stray", messages=[])],
                expect=UNRECEIVED)

    def test_an_approval_names_its_recipient_and_only_two_are_possible(self):
        w, parent, stray = self.stuck(wait=GRACE + 1)
        to_creator = w.d.sweep_stray(w.h, stray, parent, self.camp.id)
        to_guardian = w.d.sweep_stray(w.h, stray, parent)
        refused(self, w.push, [forced(to_creator, "sweep_stray", messages=to_guardian.messages)], expect=UNRECEIVED)
        theirs = w.d._stray_spend(stray, w.keys.ph("mallory"), GRACE)
        message = sha256tree([b"flpcr-stray-sweep-v1", w.launcher_id, coin_of(stray).coin_id(), w.keys.ph("mallory")])
        named = [Message(w.cfg.guardian_ph, b"t" + message, MODE_PUZZLE_TO_ANY)]
        for call in (to_guardian, to_creator):
            refused(self, w.push, [forced(call, "sweep_stray", messages=named, extra_spends=theirs)], expect=UNRECEIVED)
        refused(self, w.push, [forced(to_creator, "sweep_stray", {6: b"\x09" * 32})], expect=CLVM_RAISE)


class TestReserveIsSafe(StrayCase):
    def next_reserve(self, w):
        """(parent, stray) naming the reserve this very spend creates: neither leaf changes the
        amount, so it is known in advance."""
        d = w.d
        amount = d.reserve_coin.amount
        return d.reserve_coin, (d.reserve_cat.child(d.reserve_ph, amount) if d.is_cat
                                else Coin(d.reserve_coin.coin_id(), d.reserve_ph, amount))

    def attack(self, w, aged=True):
        parent, stray = self.next_reserve(w)
        call = w.d.sweep_stray(w.h, stray, parent)
        if aged:
            return call
        return forced(call, "sweep_stray", extra_spends=self.ageless(w, stray, w.keys.ph("guardian")))

    def ageless(self, w, stray, ph):
        """The stray's spend for a build whose released puzzle asserts no age."""
        c = w.clvm
        delegated = to_program(c, (1, [[51, ph, coin_of(stray).amount, [ph]]]))
        solution = to_program(c, [w.d.inner_puzzle(w.d.state).tree_hash(), delegated])
        if isinstance(stray, Coin):
            return [CoinSpend(stray, w.d.reserve_puzzle.serialize(), solution.serialize())]
        c.spend_cats([CatSpend(stray, Spend(w.d.reserve_puzzle, solution))])
        return list(c.coin_spends())

    def current(self, w):
        """The reserve as it is now. Its one spend is the finalizer's, so none is added."""
        parent = w.sim.coin_state(w.d.reserve_coin.parent_coin_info).coin
        w.advance_to(w.h + GRACE + 1)
        call = w.d.sweep_stray(w.h, w.d.reserve_cat if w.d.is_cat else w.d.reserve_coin, parent)
        return forced(call, "sweep_stray", extra_spends=[])

    def test_a_sweep_cannot_name_the_reserve(self):
        w = self.world()
        w.advance_to(w.h + GRACE + 1)
        refused(self, w.push, [self.attack(w)], expect=CLVM_RAISE)
        refused(self, w.push, [self.current(w)], expect=CLVM_RAISE)
        self.assertEqual(w.reserve_on_chain(), 970_000)

    def test_a_refund_cannot_name_the_reserve(self):
        w = self.world()
        parent, stray = self.next_reserve(w)
        refused(self, w.push, [w.d.refund_stray(w.h, stray, parent, self.sender.pk)], expect="EphemeralRelativeCondition")
        parent = w.sim.coin_state(w.d.reserve_coin.parent_coin_info).coin
        call = w.d.refund_stray(w.h, w.d.reserve_cat if w.d.is_cat else w.d.reserve_coin, parent, self.sender.pk)
        refused(self, w.push, [forced(call, "refund_stray", extra_spends=[])], expect=UNRECEIVED)

    def test_the_leaf_derives_the_reserves_own_address(self):
        """Another distributor's strays are out of reach: the address comes from CONFIG.distributor_id."""
        w = self.world()
        theirs = Distributor(w.puzzles, replace(w.cfg, distributor_id=b"\x77" * 32), w.engine_ph)
        theirs.reserve_coin = w.d.reserve_coin  # never launched: its release spend only needs some parent
        self.assertNotEqual(theirs.reserve_ph, w.d.reserve_ph)
        # One real payment to each address.
        source, coin = mistake(SimpleNamespace(d=theirs, sim=w.sim, clvm=w.clvm), self.sender, 5_000)
        own_source, own = mistake(w, self.sender, 6_000)
        w.advance_to(w.h + GRACE + 1)
        ours = w.d.sweep_stray(w.h, Coin(source.coin_id(), w.d.reserve_ph, 5_000), source)
        release = theirs.sweep_stray(w.h, coin, source).extra_spends
        refused(self, w.push, [forced(ours, "sweep_stray", extra_spends=release)], expect=UNRECEIVED)
        self.assertIsNone(w.sim.coin_state(coin.coin_id()).spent_height)
        w.push([w.d.sweep_stray(w.h, own, own_source)])  # the same sweep of a payment to our own address lands
        self.assertIsNotNone(w.sim.coin_state(own.coin_id()).spent_height)

    @unittest.skipUnless(HAVE_RUE, "rue is not installed")
    def test_a_refunds_wallet_key_is_enough_without_the_age(self):
        w = self.world((AGE,), "refund_stray")
        parent, stray = self.next_reserve(w)
        call = w.d.refund_stray(w.h, stray, parent, self.sender.pk)
        refused(self, w.push, [forced(call, "refund_stray", extra_spends=self.ageless(w, stray, self.sender.puzzle_hash))],
                expect=UNRECEIVED)
        self.assertEqual(w.reserve_on_chain(), 970_000)

    @unittest.skipUnless(HAVE_RUE, "rue is not installed")
    def test_either_guard_is_enough_alone(self):
        w = self.world((PARENT,))
        refused(self, w.push, [self.attack(w)], expect="EphemeralRelativeCondition")
        w = self.world((AGE,))
        refused(self, w.push, [self.attack(w, aged=False)], expect=CLVM_RAISE)
        self.assertEqual(w.reserve_on_chain(), 970_000)

    @unittest.skipUnless(HAVE_RUE, "rue is not installed")
    def test_without_both_the_multisig_takes_the_next_reserve_but_never_the_current_one(self):
        w = self.world((PARENT, AGE))
        refused(self, w.push, [self.current(w)], expect=UNRECEIVED)
        w.push([self.attack(w, aged=False)])
        self.assertEqual(self.received(w, w.keys.ph("guardian"), self.own()), [970_000])


class TestFromChain(StrayCase):
    def reader(self, w):
        return w.sim

    def test_a_reader_finds_what_the_calls_need_and_a_replay_follows(self):
        for asset in (None, CAT_ASSET, FOREIGN_ASSET):
            with self.subTest(asset=asset and asset[:2].hex()):
                w, _, stray = self.stuck(asset=asset)
                found = read_stray(self.reader(w), w.d, coin_of(stray).coin_id())
                self.assertEqual((found.asset_id, found.sender_key.to_bytes()), (asset, self.sender.pk.to_bytes()))
                w.push([w.d.refund_stray(w.h, found.spendable, found.parent, found.sender_key)])
                _, second = mistake(w, self.sender, 6_000, asset)
                w.advance_to(w.h + GRACE + 1)
                found = read_stray(self.reader(w), w.d, coin_of(second).coin_id())
                w.push([w.d.sweep_stray(w.h, found.spendable, found.parent)])
                got = resync(self.reader(w), Puzzles(Clvm()), w.launcher_id)
                self.assertEqual(got.distributor.coin.coin_id(), w.d.coin.coin_id())
                self.assertEqual(got.distributor.reserve_coin.coin_id(), w.d.reserve_coin.coin_id())
                self.assertEqual([a.leaf for a in got.actions][-2:], ["refund_stray", "sweep_stray"])

    def test_what_is_not_a_stray(self):
        w, parent, stray = self.stuck()
        for coin_id in (w.d.reserve_coin.coin_id(), parent.coin_id(), bytes(32), w.d.coin.coin_id()):
            with self.assertRaises(NotAStray):
                read_stray(self.reader(w), w.d, coin_id)


for _cls in (TestRefund, TestRefundRefusals, TestSweep, TestSweepRefusals, TestReserveIsSafe, TestFromChain):
    globals()[_cls.__name__ + "Cat"] = type(_cls.__name__ + "Cat", (_cls,), {"ASSET": CAT_ASSET, "__module__": __name__})
del _cls

if __name__ == "__main__":
    unittest.main()

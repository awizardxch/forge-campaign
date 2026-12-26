"""Group launches on the simulator (issue 799): one campaign in several reward coins, one signature,
one operator fee, all or nothing. Launches and creates in one bundle, refusals before the push, and
what the largest group costs."""

import json
import os
import unittest
from pathlib import Path
from unittest import mock

from test_fleet import ASSET_A, ASSET_B, HAVE_CHAIN, LAUNCHER, POOL, FleetWorld

from flpcr.router import XCH, RouterRules, group_operator_fee, operator_fee

if HAVE_CHAIN:
    from chia_wallet_sdk import CatSpend, Clvm

    from flpcr.chain.values import to_program
    from flpcr.service import group as group_module
    from flpcr.service.chain import bundle_json
    from flpcr.service.group import MAX_GROUP, MAX_GROUP_COST
    from flpcr.service.intake import PoolInfo, Requote
    from flpcr.service.lease import LeaseBusy

VECTOR = Path(__file__).resolve().parent.parent / "fixtures" / "group_vector.json"
SITE_VECTOR = VECTOR.parent.parent.parent / "chia-cfmm" / "src" / "lib" / "campaigns" / "fixtures" / "flpcr-group.json"
MIN_OPERATOR = 10**12
AMOUNT = 1_000_000


class GroupWorld(FleetWorld):
    def __init__(self, extra=(), **kw):
        super().__init__(rules=RouterRules.permissive(post_fee=2_000_000_000, min_operator_fee=MIN_OPERATOR), **kw)
        self.pools[POOL] = PoolInfo(frozenset({XCH, ASSET_A, ASSET_B, *extra}), 21)

    def launch(self, creator, asset, **kw):
        """A distributor to build on, launched with no operator fee (the fleet world's launch funds none)."""
        rules, self.fleet.rules = self.fleet.rules, RouterRules.permissive()
        try:
            return super().launch(creator, asset, **kw)
        finally:
            self.fleet.rules = rules

    def group_quote(self, creator, assets, amounts=None, change=None, **kw):
        """Fund the creator and quote a group: (quote, funding coins by asset, CAT coins by asset, the consent coin)."""
        sim, fleet = self.w.sim, self.fleet
        funding, cats, rewards = {}, {}, []
        for i, asset in enumerate(assets):
            amount = (amounts or {}).get(asset, AMOUNT)
            row = {"reward_asset": asset.hex(), "amount": amount}
            if asset != XCH:
                cats[asset] = self.give_cat(creator, asset, amount + 500 + i)
            if fleet.canonical(asset) is None:
                funding[asset] = sim.new_coin(creator.puzzle_hash, 10 + i)
                row["funding_coin"] = funding[asset].coin_id().hex()
                if asset != XCH:
                    row["seed_coin"] = cats[asset].coin.coin_id().hex()
            rewards.append(row)
        body = self.request(creator, XCH, rewards=rewards, xch_coins=1 + len(funding), **kw)
        del body["amount"], body["reward_asset"]
        if change:
            change(body)
        q = fleet.groups.quote(body)
        consent = sim.new_coin(creator.puzzle_hash, 3 * 10**12)
        return q, funding, cats, consent

    def group_bundle(self, creator, made, pay=None, skip=None, repeat=None, short=None, fee=None, receiver=None):
        """The creator's spends, as the page builds them. `skip`: the index of a campaign whose consent is
        left out; `repeat`: one sent twice; `short`: an asset whose deposit is a mojo short."""
        q, funding, cats, consent = made
        clvm = Clvm()
        ph = creator.puzzle_hash
        pay = q["operator_fee"] if pay is None else pay
        fee = q["network_fee"] if fee is None else fee
        first, xch_out, xch_deposit = [], pay + fee, 0
        for i, c in enumerate(q["campaigns"]):
            msg = c["conditions"]["message"]
            if i != skip:
                first.append([66, 23, bytes.fromhex(msg["message"]), receiver or bytes.fromhex(msg["receiver"])])
            if i == repeat:
                first.append(first[-1])
            asset = bytes.fromhex(c["fields"]["reward_asset"])
            amount = c["fields"]["amount"] - (1 if asset == short else 0)
            launch = c.get("launch")
            reserve_ph = bytes.fromhex(launch["reserve_puzzle_hash"]) if launch else None
            if launch:
                coin = funding[asset]
                own = [[51, LAUNCHER, 1, [bytes.fromhex(launch["hint"])]], [61, bytes.fromhex(launch["launcher_announcement"])],
                       [51, ph, coin.amount - 1]]
                if asset == XCH:
                    own.append([51, reserve_ph, 0])
                clvm.spend_standard_coin(coin, creator.pk, clvm.delegated_spend([to_program(clvm, x) for x in own]))
            if asset == XCH:
                xch_deposit = amount
            else:
                cat = cats[asset]
                inner = [[51, ph, cat.coin.amount - amount, [ph]]]
                if launch:
                    inner.append([51, reserve_ph, 0, [reserve_ph]])
                clvm.spend_cats([CatSpend(cat, clvm.standard_spend(creator.pk, clvm.delegated_spend(
                    [to_program(clvm, x) for x in inner])))])
        if pay:
            first.append([51, bytes.fromhex(q["operator_payment"]["puzzle_hash"]), pay])
        first += [[51, ph, consent.amount - xch_out - xch_deposit], [52, fee]]
        clvm.spend_standard_coin(consent, creator.pk, clvm.delegated_spend([to_program(clvm, x) for x in first]))
        spends = list(clvm.coin_spends())
        return {"group": q["group"], "spend_bundle": bundle_json(spends, self.sign(creator, spends))}

    def campaigns(self):
        return {c.id for h in self.fleet.hosted.values() for c in h.service.d.chain_state.campaigns}


class TestGroupFee(unittest.TestCase):
    def test_every_campaigns_posts_and_the_minimum_once(self):
        rules = RouterRules.permissive(post_fee=2, min_operator_fee=100)
        self.assertEqual(group_operator_fee(rules, [(1000, 100)]), operator_fee(rules, 1000, 100))
        self.assertEqual(group_operator_fee(rules, [(1000, 100)] * 3), 100, "72 of posts is under the one minimum")
        self.assertEqual(group_operator_fee(rules, [(10_000, 100)] * 3), 3 * 2 * 102, "a long group pays for its posts")
        self.assertEqual(group_operator_fee(rules, []), 0)


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestGroup(unittest.TestCase):
    def setUp(self):
        self.fx = GroupWorld()
        self.maker = self.fx.creator()

    def refused(self, why, made, error=ValueError, **kw):
        before, height = self.fx.campaigns(), self.fx.h
        with self.assertRaisesRegex(error, why):
            self.fx.fleet.groups.create(self.fx.group_bundle(self.maker, made, **kw), wait=5, poll=0)
        self.assertEqual((self.fx.campaigns(), self.fx.h), (before, height), "nothing was pushed")
        self.assertFalse(self.fx.fleet.router_coins.busy, "the router coin is free again")
        self.assertFalse(self.fx.fleet.launches.pushing)

    def test_one_bundle_creates_on_a_hosted_distributor_and_launches_two(self):
        fx = self.fx
        made = fx.group_quote(self.maker, [XCH, ASSET_A, ASSET_B], amounts={ASSET_B: 77_000})
        q = made[0]
        self.assertEqual(q["operator_fee"], MIN_OPERATOR, "one minimum for the three")
        self.assertEqual([c["operator_fee"] for c in q["campaigns"]], [0, 0, 0])
        terms = {tuple(str(c["fields"][k]) for k in ("creator", "start", "end", "kind", "target", "params_hash", "claim_window"))
                 for c in q["campaigns"]}
        self.assertEqual(len(terms), 1, "the shared terms, which the site groups by")
        op = bytes.fromhex(q["operator_payment"]["puzzle_hash"])
        held = sum(c.amount for c in fx.chain.unspent_at([op]))
        height = fx.h
        out = fx.fleet.groups.create(fx.group_bundle(self.maker, made), wait=5, poll=0)
        self.assertEqual(out["status"], "created")
        self.assertEqual([c["launched"] for c in out["campaigns"]], [False, True, True])
        self.assertEqual(sum(c.amount for c in fx.chain.unspent_at([op])) - held, MIN_OPERATOR)
        self.assertGreaterEqual(out["height"], height)
        for asset, amount in ((XCH, AMOUNT), (ASSET_A, AMOUNT), (ASSET_B, 77_000)):
            h = fx.fleet.for_asset(asset)
            budget = next(c["budget"] for c in out["campaigns"] if c["reward_asset"] == asset.hex())
            self.assertEqual([c.budget for c in h.service.d.chain_state.campaigns], [budget])
            self.assertEqual(budget, amount - amount * h.service.d.cfg.fee_bps // 10_000)
            self.assertFalse(h.service.follow(), "the service already stands on the chain's coin")
            self.assertFalse(h.service.lease.busy())
        self.assertFalse(fx.fleet.router_coins.busy)
        with self.assertRaisesRegex(ValueError, "already created"):
            fx.fleet.groups.create({"group": q["group"]})
        # And again, now that all three are hosted: three creates, no launch.
        again = fx.group_quote(self.maker, [ASSET_B, XCH, ASSET_A])
        self.assertTrue(all("launch" not in c for c in again[0]["campaigns"]))
        fx.fleet.groups.create(fx.group_bundle(self.maker, again), wait=5, poll=0)
        self.assertEqual(len(fx.campaigns()), 6)

    def test_the_operator_fee_must_be_paid_and_a_part_cannot_be_created_alone(self):
        fx = self.fx
        fx.launch(self.maker, ASSET_A)
        made = fx.group_quote(self.maker, [XCH, ASSET_A])
        self.refused("pay the operator 0 mojos for these campaigns", made, pay=0)
        self.refused("pay the operator", made, pay=MIN_OPERATOR - 1)
        bundle = fx.group_bundle(self.maker, made)
        for asset in (XCH, ASSET_A):  # the group's id is no quote of either distributor
            with self.assertRaises(Requote):
                fx.fleet.for_asset(asset).intake.create({"quote": made[0]["group"], "spend_bundle": bundle["spend_bundle"]})
        with self.assertRaises(Requote):
            fx.fleet.launches.create({"quote": made[0]["group"], "spend_bundle": bundle["spend_bundle"]})
        out = fx.fleet.groups.create(bundle, wait=5, poll=0)  # refusals left the quote standing
        self.assertEqual(out["status"], "created")
        # The coins that paid are spent: a second group cannot be paid with them.
        q2 = fx.group_quote(self.maker, [XCH, ASSET_A])
        with self.assertRaisesRegex(ValueError, "not an unspent coin on chain"):
            fx.fleet.groups.create(fx.group_bundle(self.maker, (q2[0], q2[1], q2[2], made[3])), wait=5, poll=0)

    def test_a_bundle_that_is_not_the_whole_group_is_refused(self):
        made = self.fx.group_quote(self.maker, [XCH, ASSET_A, ASSET_B])
        self.refused("no spend at the creator's address sends", made, skip=1)
        self.refused("exactly one message for each campaign", made, repeat=2)
        self.refused("names another coin", made, receiver=b"\x77" * 32)
        self.refused("the CAT deposit leaves 999,999", made, short=ASSET_A)
        self.refused("network fee", made, fee=1)

    def test_the_chain_refuses_a_group_with_a_campaign_taken_out(self):
        """What the router signed is worth nothing in parts: its one coin's messages must all be received."""
        fx = self.fx
        fx.launch(self.maker, ASSET_A)
        made = fx.group_quote(self.maker, [XCH, ASSET_A])
        # XCH's: without it the deposit is only a larger network fee, so nothing but the messages objects.
        d = fx.fleet.for_asset(XCH).service.d
        gone = {d.coin.coin_id(), d.reserve_coin.coin_id()}
        real = fx.chain.push
        seen = {}

        def push(spends, signature, peers=False):
            kept = [s for s in spends if s.coin.coin_id() not in gone]
            seen["dropped"] = len(spends) - len(kept)
            return real(kept, signature)
        with mock.patch.object(fx.chain, "push", push):
            with self.assertRaisesRegex(ValueError, "the chain refused the group.*MessageNotSentOrReceived"):
                fx.fleet.groups.create(fx.group_bundle(self.maker, made), wait=0, poll=0)
        self.assertEqual(seen["dropped"], 2)
        self.assertEqual(len(fx.campaigns()), 1, "only the launch's own campaign")
        self.assertFalse(fx.fleet.for_asset(XCH).service.lease.busy())

    def test_refused_quotes(self):
        fx = self.fx

        def quote(why, assets=(XCH, ASSET_A), change=None, **kw):
            with self.assertRaisesRegex(ValueError, why):
                fx.group_quote(self.maker, list(assets), change=change, **kw)
            self.assertFalse(fx.fleet.for_asset(XCH).service.lease.busy(), "no lease is left behind")

        def no_funding(body):
            del body["rewards"][1]["funding_coin"]

        def one_funding(body):
            body["rewards"][2]["funding_coin"] = body["rewards"][1]["funding_coin"]
        quote("2 to", assets=[XCH])
        quote("2 to", change=lambda b: b.update(rewards=b["rewards"] * (MAX_GROUP + 1)))
        quote("appears twice", change=lambda b: b.update(rewards=b["rewards"][:1] * 2))
        quote("needs a funding_coin", change=no_funding)
        quote("a funding coin of its own", assets=(XCH, ASSET_A, ASSET_B), change=one_funding)
        quote("reward dddddddd.*not in any Forge registry", assets=(XCH, b"\xdd" * 32))
        quote("not a registered Forge pool", target=(b"\x01" * 32).hex())
        fx.fleet.create_gate = lambda creator, proof=None: (False, "not you")
        with self.assertRaisesRegex(ValueError, "not you"):
            fx.group_quote(self.maker, [ASSET_A, ASSET_B])

    def test_a_distributor_that_moved_or_was_launched_meanwhile_needs_a_requote(self):
        fx = self.fx
        made = fx.group_quote(self.maker, [XCH, ASSET_A])
        fx.launch(fx.creator(), ASSET_A)
        self.refused("launched meanwhile", made, error=Requote)
        made = fx.group_quote(self.maker, [XCH, ASSET_A])
        other = fx.group_quote(self.maker, [XCH, ASSET_A])
        fx.fleet.groups.create(fx.group_bundle(self.maker, other), wait=5, poll=0)
        self.refused("moved since the quote", made, error=Requote)

    def test_a_create_being_confirmed_keeps_a_group_waiting_and_its_quote(self):
        fx = self.fx
        made = fx.group_quote(self.maker, [XCH, ASSET_A])
        lease = fx.fleet.for_asset(XCH).service.lease
        lease.take("other", b"\x01" * 32)
        lease.pin("other")
        self.refused("another campaign create is being confirmed", made, error=LeaseBusy)
        lease.release("other")
        self.assertEqual(fx.fleet.groups.create(fx.group_bundle(self.maker, made), wait=5, poll=0)["status"], "created")

    def test_a_lapsed_quote_and_a_half_taken_hold_leave_no_distributor_held(self):
        fx = self.fx
        fx.launch(self.maker, ASSET_A)
        leases = [fx.fleet.for_asset(a).service.lease for a in (XCH, ASSET_A)]
        made = fx.group_quote(self.maker, [XCH, ASSET_A])
        for lease in leases:
            lease.release(made[0]["group"])
        self.refused("lease lapsed", made, error=Requote)
        last = max((XCH, ASSET_A), key=lambda a: fx.fleet.for_asset(a).launcher_id)
        made = fx.group_quote(self.maker, [XCH, ASSET_A])
        with mock.patch.object(fx.fleet.for_asset(last).service.lease, "pin", side_effect=ValueError("lapsed just now")):
            self.refused("lapsed just now", made)
        self.assertEqual([lease.pinned() or lease.busy() for lease in leases], [False, False])

    def test_the_largest_group_fits(self):
        """The bundle's cost with and without launches; MAX_GROUP is the most that fits with all of them new."""
        extra = tuple(bytes([0xd0 + i]) * 32 for i in range(MAX_GROUP))
        fx = GroupWorld(extra=extra)
        costs = {}
        for what in ("launch", "create"):
            made = fx.group_quote(self.maker_of(fx), list(extra))
            real, got = fx.chain.push, {}

            def push(spends, signature, peers=False):
                got["cost"] = fx.fleet.for_asset(XCH).service.d.spend_cost(spends)
                return real(spends, signature)
            with mock.patch.object(fx.chain, "push", push):
                fx.fleet.groups.create(fx.group_bundle(self.maker_of(fx), made), wait=5, poll=0)
            costs[what] = got["cost"]
        print(f"group of {MAX_GROUP}: {costs}")
        self.assertLess(max(costs.values()), MAX_GROUP_COST)
        self.assertEqual(len(fx.campaigns()), 2 * MAX_GROUP)
        made = fx.group_quote(self.maker_of(fx), list(extra))
        with mock.patch.object(group_module, "MAX_GROUP_COST", costs["create"] // 2):
            with self.assertRaisesRegex(ValueError, "more than one transaction may"):
                fx.fleet.groups.create(fx.group_bundle(self.maker_of(fx), made), wait=5, poll=0)

    def maker_of(self, fx):
        if getattr(fx, "maker", None) is None:
            fx.maker = fx.creator()
        return fx.maker


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestThePagesBundle(unittest.TestCase):
    """The bundle as the site lays it out (chia-cfmm src/lib/campaigns/multiReward.ts): the service takes it, and
    fixtures/group_vector.json holds it for the site's own check to rebuild byte for byte.
    FLPCR_WRITE_VECTORS=1 rewrites the file and the site's copy."""

    def test_the_service_takes_the_pages_bundle(self):
        fx = GroupWorld()
        maker, ph, sim = fx.creator(), None, fx.w.sim
        ph = maker.puzzle_hash
        coins = [sim.new_coin(ph, 3 * 10**12), sim.new_coin(ph, 700), sim.new_coin(ph, 41)]
        a, b, b2 = fx.give_cat(maker, ASSET_A, 5_500), fx.give_cat(maker, ASSET_B, 60_000), fx.give_cat(maker, ASSET_B, 20_000)
        body = fx.request(maker, XCH, xch_coins=3, rewards=[
            {"reward_asset": XCH.hex(), "amount": 2_000_000},
            {"reward_asset": ASSET_A.hex(), "amount": 5_500, "funding_coin": coins[0].coin_id().hex(), "seed_coin": a.coin.coin_id().hex()},
            {"reward_asset": ASSET_B.hex(), "amount": 77_000, "cat_coins": 2, "funding_coin": coins[1].coin_id().hex(),
             "seed_coin": b.coin.coin_id().hex()}])
        del body["amount"], body["reward_asset"]
        q = fx.fleet.groups.quote(body)
        fee, pay = q["network_fee"], q["operator_fee"]
        clvm = Clvm()

        def spend(coin, conds):
            clvm.spend_standard_coin(coin, maker.pk, clvm.delegated_spend([to_program(clvm, x) for x in conds]))

        def born(launch):
            return [[51, LAUNCHER, 1, [bytes.fromhex(launch["hint"])]], [61, bytes.fromhex(launch["launcher_announcement"])]]
        _, qa, qb = q["campaigns"]
        spend(coins[0], [*([66, 23, bytes.fromhex(c["conditions"]["message"]["message"]),
                            bytes.fromhex(c["conditions"]["message"]["receiver"])] for c in q["campaigns"]),
                         *born(qa["launch"]), [51, bytes.fromhex(q["operator_payment"]["puzzle_hash"]), pay],
                         [51, ph, sum(c.amount for c in coins) - 2_000_000 - fee - pay - 2], [52, fee]])
        spend(coins[1], born(qb["launch"]))
        spend(coins[2], [])
        for cats, amount, c in (([a], 5_500, qa), ([b, b2], 77_000, qb)):
            reserve = bytes.fromhex(c["launch"]["reserve_puzzle_hash"])
            change = sum(x.coin.amount for x in cats) - amount
            first = [[51, reserve, 0, [reserve]], *([[51, ph, change, [ph]]] if change else [])]
            clvm.spend_cats([CatSpend(x, clvm.standard_spend(maker.pk, clvm.delegated_spend(
                [to_program(clvm, y) for y in (first if i == 0 else [])]))) for i, x in enumerate(cats)])
        spends = list(clvm.coin_spends())
        bundle = bundle_json(spends, fx.sign(maker, spends))
        reveal = {s.coin.coin_id(): s.puzzle_reveal.hex() for s in spends}
        shown = json.loads(json.dumps(q))  # as the page reads it, without what differs from run to run
        shown["group"] = "G0"
        shown.pop("lease")
        for c in shown["campaigns"]:
            c["quote"] = "G0"
            c.pop("lease")

        def row(coin):
            return {"parent_coin_info": coin.parent_coin_info.hex(), "puzzle_hash": coin.puzzle_hash.hex(), "amount": coin.amount}
        vector = {
            "quote": shown, "operator_ph": q["operator_payment"]["puzzle_hash"], "height": fx.h,
            "xch_coins": [{"coin": row(c), "puzzle": reveal[c.coin_id()]} for c in coins],
            "cat_coins": {asset.hex(): [{"coin": row(x.coin), "puzzle": reveal[x.coin.coin_id()], "lineageProof": {
                "parentName": x.lineage_proof.parent_parent_coin_info.hex(), "innerPuzzleHash": x.lineage_proof.parent_inner_puzzle_hash.hex(),
                "amount": x.lineage_proof.parent_amount}} for x in cats] for asset, cats in ((ASSET_A, [a]), (ASSET_B, [b, b2]))},
            "coin_spends": bundle["coin_spends"],
        }
        out = fx.fleet.groups.create({"group": q["group"], "spend_bundle": bundle}, wait=5, poll=0)
        self.assertEqual([c["launched"] for c in out["campaigns"]], [False, True, True])
        text = json.dumps(vector, indent=1, sort_keys=True) + "\n"
        if os.environ.get("FLPCR_WRITE_VECTORS"):
            for path in (VECTOR, SITE_VECTOR):
                path.write_text(text, encoding="utf-8", newline="\n")
        self.assertEqual(json.loads(VECTOR.read_text(encoding="utf-8")), json.loads(text), "rewrite it: FLPCR_WRITE_VECTORS=1")
        if SITE_VECTOR.parent.is_dir():
            self.assertEqual(json.loads(SITE_VECTOR.read_text(encoding="utf-8")), json.loads(text), "the site's copy")


if __name__ == "__main__":
    unittest.main()

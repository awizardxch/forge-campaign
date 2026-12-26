"""The create intake on the simulator: a quote, the creator's signed spend, the router's
co-signature and one push; refusals at quote time and before push; the lease that keeps
the operator and the claim sequencer off the singleton while a create is quoted."""

import json
import threading
import types
import unittest
import urllib.error
import urllib.request

try:
    from chia_wallet_sdk import Address, Cat, CatInfo, CatSpend, Clvm, Coin, LineageProof, SecretKey, Signature, standard_puzzle_hash

    from flpcr.chain.nfts import collection_id
    from flpcr.chain.signer import KeySigner
    from flpcr.chain.sim import SimWorld
    from flpcr.chain.values import to_program
    from flpcr.service.chain import SimChain, bundle_json
    from flpcr.service.core import CampaignService, OperatorKey
    from flpcr.service.http import PostLimit, serve
    from flpcr.service.intake import CampaignIntake, PoolInfo, Requote
    from flpcr.service.lease import LeaseBusy, SingletonLease
    from flpcr.service.sequencer import ClaimSequencer, Pending

    from flpcr.service.core import MIN_FEE
    HAVE_CHAIN = True
except (ImportError, FileNotFoundError):  # pragma: no cover
    HAVE_CHAIN = False

from flpcr import FixtureSource, HolderEvent
from flpcr.router import XCH, CatPolicy, RouterRules

POOL, OLD_POOL, LP = b"\xb0" * 32, b"\xb1" * 32, b"\x1b" * 32
V1_POOL, V18_POOL = b"\xb2" * 32, b"\xb3" * 32
ASSET = b"\xca" * 32
EXTRA = bytes.fromhex("37a90eb5185a9c4439a91ddc98bbadce7b4feba060d50116a067de66bf236615")


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


class IntakeWorld:
    """A distributor whose router is a real key held by the intake, and a booted service."""

    def __init__(self, reward_asset=bytes(32), rules=RouterRules.permissive(), router=True):
        self.router_sk = SecretKey.from_seed(bytes([9]) * 32).derive_synthetic()
        router_ph = standard_puzzle_hash(self.router_sk.public_key())
        op_sk = SecretKey.from_seed(bytes([7]) * 32).derive_synthetic()
        self.op = OperatorKey(op_sk)
        w = self.w = SimWorld(engine_ph=self.op.puzzle_hash, reward_asset=reward_asset, raw_config={"router_ph": router_ph})
        w.wallets[self.op.puzzle_hash] = types.SimpleNamespace(sk=op_sk, pk=op_sk.public_key(), puzzle_hash=self.op.puzzle_hash)
        w.sim.new_coin(self.op.puzzle_hash, 10**13)
        w.sim.new_coin(router_ph, 10**12)  # the router's fee and message coin
        w.advance_to(w.h + 3)
        self.alice = w.keys.ph("alice")
        self.src = FixtureSource(lp_assets={POOL: LP}, events={LP: [HolderEvent(0, self.alice, 3)]})
        self.svc = CampaignService(SimChain(w.sim), w.launcher_id, "testnet11", lambda cs: self.src, operator=self.op, every=10)
        self.clock = Clock()
        self.svc.lease = SingletonLease(self.clock)
        self.svc.boot()
        # POOL is Forge V20 (21), the only revision a new campaign targets; V1_POOL is a v1 (V16) pool.
        pools = {POOL: PoolInfo(frozenset({XCH, ASSET}), 21), OLD_POOL: PoolInfo(frozenset({XCH}), 16),
                 V1_POOL: PoolInfo(frozenset({XCH, ASSET}), 17), V18_POOL: PoolInfo(frozenset({XCH, ASSET}), 19)}
        self.intake = CampaignIntake(self.svc, lambda: pools, rules, router_sk=self.router_sk if router else None)
        self.creator = w.sim.bls(0)

    def request(self, **kw):
        body = {"creator": self.creator.puzzle_hash.hex(), "amount": 1_000_000, "length": 40, "kind": "LP_HOLD",
                "target": POOL.hex(), "claim_window": 160, "excluded": [(b"\x99" * 32).hex()]}
        body.update(kw)
        return body

    def sign(self, spends, extra_sks=()):
        return KeySigner([self.creator.sk, *extra_sks], EXTRA).sign(spends)

    def xch_bundle(self, quote, leave=None, receiver=None, extra_sig=False, fee=None):
        """The creator's XCH coin: sends "k" + id to the quoted coin, leaves `leave` unspent for the
        deposit and reserves `fee` (the quote's network_fee) for the network."""
        w = self.w
        leave = quote["fields"]["amount"] if leave is None else leave
        fee = quote["network_fee"] if fee is None else fee
        coin = w.sim.new_coin(self.creator.puzzle_hash, leave + fee + 5_000_000)
        msg = bytes.fromhex(quote["conditions"]["message"]["message"])
        to = bytes.fromhex(receiver or quote["singleton"]["coin_id"])
        clvm = Clvm()
        conds = [[66, 23, msg, to], [51, self.creator.puzzle_hash, coin.amount - leave - fee], [52, fee]]
        clvm.spend_standard_coin(coin, self.creator.pk, clvm.delegated_spend([to_program(clvm, c) for c in conds]))
        spends = list(clvm.coin_spends())
        sig = self.sign(spends)
        if extra_sig:
            sig = Signature.aggregate([sig, self.creator.sk.sign(b"something else")])
        return bundle_json(spends, sig)

    def cat_bundle(self, quote, leave=None, pay=None):
        """The creator's consent from an XCH coin (paying the operator `pay` mojos for the roots,
        by default what the quote asks), and a CAT coin of the reward leaving `leave`."""
        w = self.w
        amount = quote["fields"]["amount"]
        leave = amount if leave is None else leave
        pay = quote.get("operator_fee", 0) if pay is None else pay
        msg = bytes.fromhex(quote["conditions"]["message"]["message"])
        clvm = Clvm()
        fee = quote["network_fee"]
        coin = w.sim.new_coin(self.creator.puzzle_hash, fee + 1 + pay)
        conds = [[66, 23, msg, bytes.fromhex(quote["singleton"]["coin_id"])],
                 [51, self.creator.puzzle_hash, 1], [52, fee]]
        if pay:
            conds.append([51, bytes.fromhex(quote["conditions"]["operator_payment"]["puzzle_hash"]), pay])
        clvm.spend_standard_coin(coin, self.creator.pk, clvm.delegated_spend([to_program(clvm, c) for c in conds]))
        info = CatInfo(ASSET, None, self.creator.puzzle_hash)
        held = amount + 500
        grand = clvm.atom(b"creator-cat").tree_hash()
        parent = Coin(grand, info.puzzle_hash(), held)
        cat_coin = Coin(parent.coin_id(), info.puzzle_hash(), held)
        w.sim.insert_coin(cat_coin)
        cat = Cat(cat_coin, LineageProof(grand, self.creator.puzzle_hash, held), info)
        inner = clvm.standard_spend(self.creator.pk, clvm.delegated_spend(
            [to_program(clvm, [51, self.creator.puzzle_hash, held - leave, [self.creator.puzzle_hash]])]))
        clvm.spend_cats([CatSpend(cat, inner)])  # a ring of one: the intake rebuilds the ring with the reserve
        spends = list(clvm.coin_spends())
        return bundle_json(spends, self.sign(spends))


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestXchCreate(unittest.TestCase):
    def setUp(self):
        self.x = IntakeWorld()

    def test_quote_sign_create(self):
        x = self.x
        q = x.intake.quote(x.request())
        self.assertEqual(q["fee"], 30_000)
        self.assertEqual(q["budget"], 970_000)
        self.assertEqual(q["daily_emission"], 970_000 * 4608 // 40)
        self.assertEqual(q["reclaim_from"], q["fields"]["end"] + 160)
        self.assertEqual(q["singleton"]["coin_id"], x.svc.d.coin.coin_id().hex())
        self.assertEqual(q["conditions"]["message"]["message"], "6b" + q["campaign"])
        self.assertTrue(x.svc.lease.busy())
        dev_before = x.w.xch_balance("dev")
        router_before = sum(k.amount for k in x.w.sim.unspent_coins(x.svc.d.cfg.router_ph, False))
        self.assertGreaterEqual(q["network_fee"], MIN_FEE)
        out = x.intake.create({"quote": q["quote"], "spend_bundle": x.xch_bundle(q)})
        self.assertEqual(out["status"], "created")
        # The creator paid the network fee; the router's coin came back whole.
        self.assertEqual(out["network_fee"], q["network_fee"])
        self.assertEqual(sum(k.amount for k in x.w.sim.unspent_coins(x.svc.d.cfg.router_ph, False)), router_before)
        self.assertFalse(x.svc.lease.busy())
        row = next(c for c in x.svc.status()["campaigns"] if c["id"] == q["campaign"])
        self.assertEqual(row["budget"], 970_000)
        self.assertEqual(row["excluded"], [(b"\x99" * 32).hex()])
        self.assertEqual(x.w.xch_balance("dev") - dev_before, 30_000)
        self.assertEqual(x.svc.d.reserve_coin.amount, 970_000)
        page = x.intake.campaign(q["campaign"])
        self.assertEqual((page["fee"], page["daily_emission"], page["reclaim_from"]),
                         (30_000, q["daily_emission"], q["reclaim_from"]))
        # A fresh service rebuilt from chain finds the same campaign.
        again = CampaignService(SimChain(x.w.sim), x.w.launcher_id, "testnet11", lambda cs: x.src)
        again.boot()
        self.assertIn(bytes.fromhex(q["campaign"]), again.s.campaigns)

    def test_refused_quotes(self):
        x = self.x
        with self.assertRaisesRegex(ValueError, "V15 pool"):
            x.intake.quote(x.request(target=OLD_POOL.hex()))
        # Owner, 2026-11-25: new campaigns target Forge V20 pools only.
        with self.assertRaisesRegex(ValueError, "V16 pool: campaigns target Forge V20"):
            x.intake.quote(x.request(target=V1_POOL.hex()))
        with self.assertRaisesRegex(ValueError, "V18 pool: campaigns target Forge V20"):
            x.intake.quote(x.request(target=V18_POOL.hex()))
        with self.assertRaisesRegex(ValueError, "not a registered Forge pool"):
            x.intake.quote(x.request(target=(b"\x42" * 32).hex()))
        with self.assertRaisesRegex(ValueError, "claim_window"):
            x.intake.quote(x.request(claim_window=10))
        with self.assertRaisesRegex(ValueError, "length"):
            x.intake.quote(x.request(length=5))
        with self.assertRaisesRegex(ValueError, "start must be at least"):
            x.intake.quote(x.request(start=x.w.h + 3))
        with self.assertRaisesRegex(ValueError, "at most 16"):
            x.intake.quote(x.request(excluded=[bytes([i]) * 32 for i in range(17)]))
        strict = IntakeWorld(rules=RouterRules.permissive(min_amount={XCH: 10**9}))
        with self.assertRaisesRegex(ValueError, "below the minimum"):
            strict.intake.quote(strict.request())
        self.assertFalse(x.svc.lease.busy())  # a refused quote takes no lease

    def test_a_cat_or_nft_campaign_waits_until_its_holders_can_be_read(self):
        from flpcr.holders import NotReady
        x = self.x
        ask = dict(kind="NFT_HOLD", target=(b"\xdd" * 32).hex())
        with self.assertRaisesRegex(ValueError, "cannot read the holders"):
            x.intake.quote(x.request(**ask))
        asked = []

        def check(campaign):
            asked.append(campaign.target)
            raise NotReady("still reading this collection")
        x.svc.source_for = lambda cs: None
        x.svc.source_for.check = check
        for body in (x.request(**ask), x.request(kind="CAT_HOLD", target=ASSET.hex())):
            with self.assertRaisesRegex(LeaseBusy, "still reading") as told:  # the page waits and asks again
                x.intake.quote(body)
            self.assertEqual(told.exception.retry_after, 20)
        self.assertEqual(asked, [b"\xdd" * 32, ASSET])
        self.assertFalse(x.svc.lease.busy())
        x.intake.quote(x.request())  # an LP campaign asks nothing of it
        self.assertEqual(len(asked), 2)

    def test_the_coins_the_creator_spends_size_the_network_fee(self):
        x = self.x

        def fee(**coins):
            x.clock.t += 121
            return x.intake.quote(x.request(**coins))["network_fee"]
        one = fee()
        self.assertEqual(fee(xch_coins=1, cat_coins=0), one)
        self.assertEqual(fee(xch_coins=2), one, "the stand-in holds two already")
        self.assertGreater(fee(xch_coins=60), one)
        for bad in ({"xch_coins": 201}, {"cat_coins": 11}, {"xch_coins": -1}, {"cat_coins": "5"}, {"xch_coins": True}):
            with self.assertRaisesRegex(ValueError, "is a whole number from 0 to"):
                fee(**bad)

    def test_nft_quotes(self):
        x = self.x
        x.svc.source_for = lambda cs: None
        x.svc.source_for.check = lambda campaign: None
        x.svc.source_for.undecided_files = lambda campaign: 4
        did = b"\xdd" * 32
        q = x.intake.quote(x.request(kind="NFT_HOLD", target=None, collection={"did": did.hex(), "id": "wizards"}))
        self.assertEqual(q["fields"]["target"], collection_id(did, "wizards").hex())
        self.assertEqual(q["fields"]["collection"], {"did": did.hex(), "id": "wizards"})
        self.assertEqual(q["undecided_files"], 4)
        self.assertIsNone(q["fields"]["traits"])
        x.clock.t += 121
        named = {"kind": "NFT_HOLD", "target": None, "collection": {"did": did.hex(), "id": "wizards"}}
        some = x.intake.quote(x.request(**named, traits={"Color": ["red", "blue"]}))
        self.assertEqual(some["fields"]["traits"], [["Color", ["blue", "red"]]])
        self.assertEqual(some["fields"]["target"], q["fields"]["target"])
        self.assertNotEqual(some["fields"]["params_hash"], q["fields"]["params_hash"])
        self.assertTrue(x.intake.terms()["nft_traits"])
        x.clock.t += 121
        for bad, why in (({"kind": "NFT_HOLD", "target": did.hex()}, "traits narrow"), ({}, "traits narrow"), (named, "names no value")):
            with self.assertRaisesRegex(ValueError, why):
                x.intake.quote(x.request(**bad, traits={"Color": [] if bad is named else ["red"]}))
        with self.assertRaisesRegex(ValueError, "col1 target needs collection"):
            x.intake.quote(x.request(kind="NFT_HOLD", target=Address(collection_id(did, "w"), "col").encode()))
        by_did = x.intake.quote(x.request(kind="NFT_HOLD", target=did.hex()))
        self.assertEqual(by_did["fields"]["target"], did.hex())
        self.assertEqual(x.intake.create({"quote": by_did["quote"], "spend_bundle": x.xch_bundle(by_did)})["status"], "created")

    def test_bad_bundles_are_refused_before_push(self):
        x = self.x
        q = x.intake.quote(x.request())
        coin = x.svc.d.coin
        for bundle, why in ((x.xch_bundle(q, leave=999_999), "needs 1,000,000"),
                            (x.xch_bundle(q, fee=1_000), "reserve 1,000 mojos for the network fee"),
                            (x.xch_bundle(q, receiver=(b"\x01" * 32).hex()), "quoted singleton coin"),
                            (x.xch_bundle(q, extra_sig=True), "does not verify")):
            with self.assertRaisesRegex(ValueError, why):
                x.intake.create({"quote": q["quote"], "spend_bundle": bundle})
        self.assertEqual(x.svc.d.coin, coin)  # nothing pushed
        self.assertTrue(x.svc.lease.busy())  # the quote still holds; a good bundle still lands
        self.assertEqual(x.intake.create({"quote": q["quote"], "spend_bundle": x.xch_bundle(q)})["status"], "created")

    def test_a_lapsed_lease_needs_a_requote(self):
        x = self.x
        q = x.intake.quote(x.request())
        x.clock.t += 121
        self.assertFalse(x.svc.lease.busy())
        with self.assertRaisesRegex(Requote, "lapsed"):
            x.intake.create({"quote": q["quote"], "spend_bundle": x.xch_bundle(q)})
        q2 = x.intake.quote(x.request())
        self.assertEqual(q2["campaign"], q["campaign"])
        self.assertEqual(x.intake.create({"quote": q2["quote"], "spend_bundle": x.xch_bundle(q2)})["status"], "created")

    def test_a_moved_singleton_needs_a_requote(self):
        x = self.x
        q = x.intake.quote(x.request())
        x.w.d = x.svc.d
        c = x.w.campaign("other", 1_000_000, x.w.h + 40, x.w.h + 80, 1, POOL, claim_window=160)
        call = x.svc.d.create(x.w.h, c.creator, c.amount, c.start, c.end, int(c.kind), c.target, c.params.as_clvm(),
                              c.nonce, c.claim_window, router=x.svc.d.cfg.router_ph)
        # Another builder (not this service) spends the singleton: the router's message comes from its key.
        prepared = x.svc.d.prepare([call])
        spends = list(prepared.spends)
        clvm = Clvm()
        rc = sorted(x.w.sim.unspent_coins(x.svc.d.cfg.router_ph, False), key=lambda k: k.amount)[0]
        clvm.spend_standard_coin(rc, x.router_sk.public_key(), clvm.delegated_spend([
            to_program(clvm, [66, 23, b"c" + c.id, x.svc.d.coin.coin_id()]), to_program(clvm, [51, rc.puzzle_hash, rc.amount])]))
        spends += list(clvm.coin_spends()) + x.w.send(c.creator, b"k" + c.id) + x.w.fee_spend(0) + \
            [x.w.keys.spend(x.w.sim.new_coin(x.w.keys.ph("depositor"), c.amount), "depositor", [])]
        x.w.sim.spend_coins(spends, [x.router_sk])
        x.svc.boot()
        with self.assertRaisesRegex(Requote, "moved"):
            x.intake.create({"quote": q["quote"], "spend_bundle": x.xch_bundle(q)})
        self.assertFalse(x.svc.lease.busy())
        q2 = x.intake.quote(x.request())
        self.assertNotEqual(q2["singleton"]["coin_id"], q["singleton"]["coin_id"])
        self.assertEqual(x.intake.create({"quote": q2["quote"], "spend_bundle": x.xch_bundle(q2)})["status"], "created")

    def test_no_router_key_quotes_but_does_not_create(self):
        x = IntakeWorld(router=False)
        q = x.intake.quote(x.request())
        with self.assertRaisesRegex(ValueError, "does not hold the router key"):
            x.intake.create({"quote": q["quote"], "spend_bundle": x.xch_bundle(q)})

    def test_a_root_is_posted_at_the_nodes_own_height(self):
        """Never spend_height, which may be the router's peers' (flpcr.peer_reads): the LP crawl behind
        a root is read from the node, and a fresher height would close it over blocks not read."""
        from unittest import mock

        from flpcr.chain.node_reader import NodeTrails
        from flpcr.service.chain import SimChain
        x = self.x
        q = x.intake.quote(x.request())
        x.intake.create({"quote": q["quote"], "spend_bundle": x.xch_bundle(q)})
        x.w.advance_to(q["fields"]["start"] + 12)
        with mock.patch.object(SimChain, "spend_height", side_effect=AssertionError("a claim's height")):
            with mock.patch.object(SimChain, "root_height", side_effect=NodeTrails("behind")):
                self.assertIsNone(x.svc.operator_step(wait=5, poll=0))
            self.assertEqual(x.svc.operator_step(wait=5, poll=0)["root_id"], 1)

    def test_the_lease_keeps_other_writers_off(self):
        x = self.x
        q = x.intake.quote(x.request())
        x.intake.create({"quote": q["quote"], "spend_bundle": x.xch_bundle(q)})
        x.w.advance_to(q["fields"]["start"] + 12)
        x.intake.quote(x.request(nonce=1))  # a second creator's quote holds the singleton
        coin = x.svc.d.coin
        self.assertIsNone(x.svc.operator_step(wait=5, poll=0))
        seq = ClaimSequencer(x.svc)
        seq.queue["p"] = Pending("p", [], Signature.infinity(), [], 0)
        self.assertIsNone(seq.run_batch(wait=5, poll=0))
        self.assertEqual(seq.queue["p"].status, "queued")
        self.assertEqual(x.svc.d.coin, coin)
        x.clock.t += 121  # the quote lapses unused: the operator posts again
        del seq.queue["p"]
        self.assertEqual(x.svc.operator_step(wait=5, poll=0)["root_id"], 1)


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestDefaultRouterRules(unittest.TestCase):
    """Audit 2026-11-10, CS-04 and CS-05. The hosted service ran `RouterRules()` as it came:
    no amount floor, every kind, the puzzle's ~90-minute claim window. 32 dust campaigns filled
    the table, and a creator could pick the shortest window and reclaim what holders earned."""

    def setUp(self):
        self.x = IntakeWorld(rules=RouterRules())
        self.ok = dict(amount=10**11, claim_window=7 * 4608)

    def refused(self, why, **kw):
        with self.assertRaisesRegex(ValueError, why):
            self.x.intake.quote(self.x.request(**{**self.ok, **kw}))

    def test_what_the_defaults_sign_for(self):
        x = self.x
        q = x.intake.quote(x.request(**self.ok))
        self.assertEqual(q["fields"]["claim_window"], 7 * 4608)
        body = x.request(amount=10**11)
        del body["claim_window"]  # what the site sends: the window is left to the service
        # 7 days (owner, 2026-12-22; 48 hours before), then the creator may reclaim; at most 30 days.
        self.assertEqual(x.intake.quote(body)["fields"]["claim_window"], 7 * 4608)
        self.refused("claim window is under", claim_window=2 * 4608)

    def test_a_short_campaigns_window_is_a_share_of_its_length_where_the_rules_say(self):
        """Owner, 2026-12-23: on testnet a 3 hour campaign is claimed back in about 30 minutes. The puzzle's
        floor (160 blocks here) holds, and so does the ordinary minimum from its own length up."""
        x = IntakeWorld(rules=RouterRules.permissive(min_claim_window=9_216, short_claim_divisor=6))
        for length, window in ((77, 160), (576, 160), (1_200, 200), (9_215, 1_535), (9_216, 9_216), (20_000, 9_216)):
            with self.subTest(length=length):
                body = x.request(length=length)
                del body["claim_window"]
                self.assertEqual(x.intake.quote(body)["fields"]["claim_window"], window)
        for length, window in ((1_200, 199), (9_216, 9_215)):
            with self.assertRaisesRegex(ValueError, "claim window is under the"):
                x.intake.quote(x.request(length=length, claim_window=window))
        self.assertEqual(x.intake.terms()["short_claim_divisor"], 6)
        x.intake.rules = RouterRules.permissive(min_claim_window=9_216)
        self.assertEqual(x.intake.quote(body | {"length": 576})["fields"]["claim_window"], 9_216, "off by default")
        from flpcr.service.main import rules_from_env
        self.assertEqual((rules_from_env("").short_claim_divisor, rules_from_env('{"short_claim_divisor": 6}').short_claim_divisor), (0, 6))
        with self.assertRaises(ValueError):
            rules_from_env('{"short_claim_divisor": -1}')
        self.assertEqual(x.intake.quote(x.request(**{**self.ok, "claim_window": 30 * 4608}))["fields"]["claim_window"], 30 * 4608)

    def test_what_the_defaults_refuse(self):
        self.refused("below the minimum", amount=10**11 - 1)
        self.refused("claim window is under", claim_window=160)
        self.refused("claim window is under", claim_window=2 * 4608 - 1)
        self.refused("claim_window must be", claim_window=30 * 4608 + 1)
        self.refused("does not sign for CAT_HOLD", kind="CAT_HOLD", target=ASSET.hex())
        self.refused("does not sign for NFT_HOLD", kind="NFT_HOLD", target=(b"\xdd" * 32).hex())
        self.refused("blocks ahead", start=self.x.w.h + 31 * 4608)

    def test_rules_from_env_keep_the_defaults_for_what_is_left_out(self):
        from flpcr.service.main import rules_from_env
        self.assertEqual(rules_from_env(""), RouterRules())
        r = rules_from_env('{"min_claim_window": 160, "kinds": ["LP_HOLD", "NFT_HOLD"]}')
        self.assertEqual((r.min_claim_window, len(r.kinds), r.min_amount), (160, 2, RouterRules().min_amount))


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestQuotesCannotHoldTheDistributor(unittest.TestCase):
    """Audit 2026-11-10, CS-01. A quote needs no key, coin or signature. Asking again every
    two minutes held the one lease forever: no root, no claim batch, no other creator."""

    def setUp(self):
        self.x = IntakeWorld()

    def test_quotes_do_not_block_each_other(self):
        x = self.x
        x.intake.quote(x.request(creator=(b"\xaa" * 32).hex(), nonce=5))  # anyone's, never signed
        q = x.intake.quote(x.request())
        self.assertEqual(x.intake.create({"quote": q["quote"], "spend_bundle": x.xch_bundle(q)})["status"], "created")

    def test_an_endless_stream_of_quotes_delays_the_operator_once(self):
        x = self.x
        q = x.intake.quote(x.request())
        x.intake.create({"quote": q["quote"], "spend_bundle": x.xch_bundle(q)})
        x.w.advance_to(q["fields"]["end"] + 1)
        self.assertIsNotNone(x.svc.due(x.svc.chain.peak()))
        posted = None
        for i in range(8):  # eight lease periods of someone's quotes, back to back
            x.intake.quote(x.request(creator=(b"\xaa" * 32).hex(), nonce=100 + i))
            posted = posted or x.svc.operator_step(wait=5, poll=0)
            x.clock.t += 100
        self.assertIsNotNone(posted)  # within MAX_DEFER, not never
        self.assertEqual(posted["root_id"], 1)

    def test_a_pinned_create_is_exclusive(self):
        lease = SingletonLease(Clock())
        lease.take("a", b"\x01" * 32)
        lease.take("b", b"\x01" * 32)
        lease.pin("a")
        self.assertTrue(lease.pinned())
        with self.assertRaises(LeaseBusy):
            lease.pin("b")
        with self.assertRaises(LeaseBusy):
            lease.take("c", b"\x01" * 32)
        lease.release("a")
        self.assertFalse(lease.pinned())
        lease.pin("b")


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestHttp(unittest.TestCase):
    def call(self, port, method, path, body=None):
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_quote_create_and_read_over_http(self):
        x = IntakeWorld()
        server = serve(x.svc, 0, None, x.intake)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.server_address[1]
        try:
            code, bad = self.call(port, "POST", "/api/v1/campaigns/quote", x.request(target=OLD_POOL.hex()))
            self.assertEqual((code, bad["success"]), (400, False))
            code, q = self.call(port, "POST", "/api/v1/campaigns/quote", x.request())
            self.assertEqual(code, 200)
            code, second = self.call(port, "POST", "/api/v1/campaigns/quote", x.request(nonce=1))
            self.assertEqual(code, 200)  # quotes share the singleton; none blocks another (CS-01)
            self.assertEqual(second["singleton"]["coin_id"], q["singleton"]["coin_id"])
            code, out = self.call(port, "POST", "/api/v1/campaigns/create", {"quote": q["quote"], "spend_bundle": x.xch_bundle(q)})
            self.assertEqual((code, out["status"]), (200, "created"))
            code, page = self.call(port, "GET", f"/api/v1/campaigns/{q['campaign']}")
            self.assertEqual((code, page["budget"], page["fee"]), (200, 970_000, 30_000))
            code, again = self.call(port, "POST", "/api/v1/campaigns/create", {"quote": "nope", "spend_bundle": None})
            self.assertEqual((code, again["requote"]), (409, True))
            code, _ = self.call(port, "GET", "/api/v1/campaigns/" + "00" * 32)
            self.assertEqual(code, 404)
            code, _ = self.call(port, "GET", "/api/v1/campaigns/zz")
            self.assertEqual(code, 400)
        finally:
            server.shutdown()
        # One client's POSTs are limited (CS-01, CS-09); reads are not.
        server = serve(x.svc, 0, None, x.intake, post_limit=PostLimit(per_minute=2))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.server_address[1]
        try:
            codes = [self.call(port, "POST", "/api/v1/campaigns/quote", x.request(nonce=10 + i))[0] for i in range(3)]
            self.assertEqual(codes, [200, 200, 429])
            self.assertEqual(self.call(port, "GET", f"/api/v1/campaigns/{q['campaign']}")[0], 200)
        finally:
            server.shutdown()
        # A wallet's claimable reads have their own allowance: they neither spend the POST budget
        # nor are refused because it is spent (2026-11-27), and they are limited on their own.
        server = serve(x.svc, 0, None, x.intake, post_limit=PostLimit(per_minute=1), read_limit=PostLimit(per_minute=2))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.server_address[1]
        try:
            self.assertEqual(self.call(port, "POST", "/api/v1/campaigns/quote", x.request(nonce=20))[0], 200)
            self.assertEqual(self.call(port, "POST", "/api/v1/campaigns/quote", x.request(nonce=21))[0], 429)
            reads = [self.call(port, "POST", "/api/v1/claimable", {"addresses": []})[0] for _ in range(3)]
            self.assertEqual(reads, [200, 200, 429])
        finally:
            server.shutdown()
        # The page is the service's: it is served with no intake (no router key on the host).
        server = serve(x.svc, 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = server.server_address[1]
        try:
            code, page = self.call(port, "GET", f"/api/v1/campaigns/{q['campaign']}")
            self.assertEqual((code, page["status"], page["budget"]), (200, "created", 970_000))
            code, reg = self.call(port, "GET", "/api/v1/distributors")
            self.assertEqual((code, reg["this"], reg["listed"]), (200, x.svc.launcher_id.hex(), None))
        finally:
            server.shutdown()


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestCatCreate(unittest.TestCase):
    def setUp(self):
        self.x = IntakeWorld(reward_asset=ASSET)

    def test_quote_sign_create(self):
        x = self.x
        q = x.intake.quote(x.request())
        self.assertEqual(q["conditions"]["deposit"]["asset"], ASSET.hex())
        dev_before = x.w.balance("dev")
        out = x.intake.create({"quote": q["quote"], "spend_bundle": x.cat_bundle(q)})
        self.assertEqual(out["status"], "created")
        self.assertEqual(x.w.balance("dev") - dev_before, 30_000)
        self.assertEqual(x.svc.d.reserve_coin.amount, 970_000)
        self.assertEqual(x.w.balance(x.creator.puzzle_hash), 500)  # the CAT change came back
        row = next(c for c in x.svc.status()["campaigns"] if c["id"] == q["campaign"])
        self.assertEqual(row["budget"], 970_000)

    def test_short_or_long_cat_deposits_are_refused(self):
        x = self.x
        q = x.intake.quote(x.request())
        with self.assertRaisesRegex(ValueError, "leaves 999,999"):
            x.intake.create({"quote": q["quote"], "spend_bundle": x.cat_bundle(q, leave=999_999)})
        with self.assertRaisesRegex(ValueError, "cannot burn"):
            x.intake.create({"quote": q["quote"], "spend_bundle": x.cat_bundle(q, leave=1_000_001)})
        self.assertTrue(x.svc.lease.busy())

    def test_a_ring_of_several_creator_cat_coins(self):
        """The site's layout (forge-ui catCreatorSpends, vectors cat_creates): several of the creator's
        CAT coins, the first returning the change, laid out as their own ring; the intake joins them
        to the reserve's ring."""
        x = self.x
        q = x.intake.quote(x.request())
        w, amount = x.w, q["fields"]["amount"]
        clvm = Clvm()
        msg = bytes.fromhex(q["conditions"]["message"]["message"])
        fee = q["network_fee"]
        coin = w.sim.new_coin(x.creator.puzzle_hash, fee + 1)
        clvm.spend_standard_coin(coin, x.creator.pk, clvm.delegated_spend(
            [to_program(clvm, [66, 23, msg, bytes.fromhex(q["singleton"]["coin_id"])]),
             to_program(clvm, [51, x.creator.puzzle_hash, 1]), to_program(clvm, [52, fee])]))
        info = CatInfo(ASSET, None, x.creator.puzzle_hash)
        ring, cats = (400_000, 700_000), []
        for i, held in enumerate(ring):
            grand = clvm.atom(b"creator-cat-ring" + bytes([i])).tree_hash()
            cat_coin = Coin(Coin(grand, info.puzzle_hash(), held).coin_id(), info.puzzle_hash(), held)
            w.sim.insert_coin(cat_coin)
            conds = [to_program(clvm, [51, x.creator.puzzle_hash, sum(ring) - amount, [x.creator.puzzle_hash]])] if i == 0 else []
            cats.append(CatSpend(Cat(cat_coin, LineageProof(grand, x.creator.puzzle_hash, held), info),
                                 clvm.standard_spend(x.creator.pk, clvm.delegated_spend(conds))))
        clvm.spend_cats(cats)
        spends = list(clvm.coin_spends())
        out = x.intake.create({"quote": q["quote"], "spend_bundle": bundle_json(spends, x.sign(spends))})
        self.assertEqual(out["status"], "created")
        self.assertEqual(x.svc.d.reserve_coin.amount, 970_000)
        self.assertEqual(x.w.balance(x.creator.puzzle_hash), sum(ring) - amount)

    def test_cat_floor_and_switch_at_quote(self):
        """The router's $1 floor and the operator's switch, enforced where the router co-signs."""
        x = IntakeWorld(reward_asset=ASSET, rules=RouterRules.permissive(cat_policy_required=True))
        policies = {}
        x.intake.cat_policies = lambda: policies
        with self.assertRaisesRegex(ValueError, "not routable: the Forge router's terms for this CAT could not be read"):
            x.intake.quote(x.request())
        policies[ASSET] = CatPolicy(price_usd=0.0005)  # $1 = 2,000 tokens = 2,000,000 mojos
        with self.assertRaisesRegex(ValueError, "not routable: amount is below this CAT's floor of 2,000,000 mojos"):
            x.intake.quote(x.request())
        self.assertEqual(x.intake.terms()["min_amount"], 2_000_000)
        self.assertEqual(x.intake.terms()["source"], "usd")
        policies[ASSET] = CatPolicy(price_usd=0.0005, enabled=False)
        with self.assertRaisesRegex(ValueError, "turned this CAT off"):
            x.intake.quote(x.request())
        self.assertFalse(x.intake.terms()["enabled"])
        policies[ASSET] = CatPolicy(price_usd=0.0005, min_amount=1_000_000)  # the operator's minimum
        q = x.intake.quote(x.request())
        self.assertEqual(x.intake.terms()["source"], "operator")
        out = x.intake.create({"quote": q["quote"], "spend_bundle": x.cat_bundle(q)})
        self.assertEqual(out["status"], "created")

    def test_an_unreadable_forge_router_refuses_a_cat(self):
        x = IntakeWorld(reward_asset=ASSET, rules=RouterRules.permissive(cat_policy_required=True))

        def down():
            raise OSError("forge router down")

        x.intake.cat_policies = down
        with self.assertRaisesRegex(ValueError, "could not be read"):
            x.intake.quote(x.request())
        self.assertIsNone(x.intake.terms()["min_amount"])
        self.assertFalse(x.intake.terms()["enabled"])

    def test_forge_router_rows_become_policies(self):
        """forge-ui GET /api/campaign-assets (api/_campaignAssets.js campaignAssetRows) as the service reads it."""
        import http.server

        from flpcr.service.intake import forge_cat_policies

        rows = {"assets": [
            {"asset_id": ASSET.hex(), "decimals": 3, "price_usd": 2.83, "enabled": True, "min_amount_override": None},
            {"asset_id": (b"\xcb" * 32).hex(), "decimals": 3, "price_usd": None, "enabled": False, "min_amount_override": "50000"},
            {"asset_id": XCH.hex(), "price_usd": 1.0, "enabled": True},  # XCH is never a CAT policy
            {"asset_id": "zz", "enabled": True},
        ]}

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                data = json.dumps(rows).encode()
                self.send_response(200 if self.path == "/api/campaign-assets" else 404)
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            got = forge_cat_policies(f"http://127.0.0.1:{server.server_address[1]}/")
        finally:
            server.shutdown()
        self.assertEqual(set(got), {ASSET, b"\xcb" * 32})
        self.assertEqual(got[ASSET].floor, 354)
        self.assertEqual((got[b"\xcb" * 32].enabled, got[b"\xcb" * 32].floor), (False, 50_000))

    def test_router_rules_are_served(self):
        x = IntakeWorld(reward_asset=ASSET, rules=RouterRules.permissive(cat_policy_required=True))
        x.intake.cat_policies = lambda: {ASSET: CatPolicy(price_usd=2.0)}
        server = serve(x.svc, 0, intake=x.intake)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}/api/v1/router-rules") as r:
                body = json.loads(r.read())
            self.assertEqual(body["reward_asset"], ASSET.hex())
            self.assertEqual(body["min_amount"], 500)  # $1 at $2 a token
            self.assertTrue(body["enabled"])
            self.assertEqual(body["floor_usd"], "1")
        finally:
            server.shutdown()

    def test_reward_cat_must_be_in_a_v16_pool(self):
        x = self.x
        x.intake.pools = lambda: {POOL: PoolInfo(frozenset({XCH}), 21), OLD_POOL: PoolInfo(frozenset({ASSET}), 16)}
        with self.assertRaisesRegex(ValueError, "reward asset is not in any Forge registry pool"):
            x.intake.quote(x.request())


if __name__ == "__main__":
    unittest.main()

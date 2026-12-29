"""Creating a campaign whose rewards go with the NFT, through the service's own create and launch paths, up to the
holder's claim. The distributor decides the rule: one with the NFT claim always pays NFTs, an earlier one never."""

import dataclasses
import pathlib
import tempfile
import types
import unittest

try:
    from chia_wallet_sdk import Clvm, SecretKey, cat_puzzle_hash, standard_puzzle_hash

    from flpcr.chain import nft_batch as nb
    from flpcr.chain.driver import Puzzles
    from flpcr.chain.nfts import ChainNftSource, Combined, collection_id
    from flpcr.chain.sim import NftKit, SimWorld
    from flpcr.service.chain import SimChain
    from flpcr.service.core import CampaignService, OperatorKey
    from flpcr.service.fleet import Fleet
    from flpcr.service.intake import CampaignIntake, PoolInfo
    from flpcr.service.sequencer import ClaimSequencer

    HAVE_CHAIN = True
except (ImportError, FileNotFoundError):  # pragma: no cover
    HAVE_CHAIN = False

from flpcr import FixtureSource, Kind, Params
from flpcr.router import RouterRules
import test_fleet as fl  # as test_group names it: one module, not a second copy
import test_group as gr
from tests import test_intake as ti
from tests import test_nft_service as ts

XCH = bytes(32)


class Holders:
    """What the service reads NFT holders from: the simulator's chain. `check` is the crawl's word on a target."""

    def __init__(self, w):
        self.src = Combined(FixtureSource(), ChainNftSource(w.sim, w.clvm))
        self.checked = []

    def __call__(self, campaigns):
        return self.src

    def check(self, campaign):
        self.checked.append(campaign)


def nfts_of(test, w):
    """Three NFTs of one DID: two of Alice's, one of Carol's. The names the claim tests' wallet uses."""
    kit = test.kit = NftKit(w.sim, w.clvm)
    minter, test.alice, test.bob, test.carol = (kit.wallet() for _ in range(4))
    did = kit.create_did(minter)
    test.did = did.info.launcher_id
    (nft, second), did = kit.mint(minter, did, 2, to_ph=test.alice.puzzle_hash)
    (third,), _ = kit.mint(minter, did, 1, to_ph=test.carol.puzzle_hash)
    test.t = types.SimpleNamespace(nft=nft, second=second, third=third)


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestCreate(ts.ServiceTest):
    """An ordinary create on a distributor that is there already."""
    LEAVES = True

    def setUp(self):
        self.router_sk = SecretKey.from_seed(bytes([9]) * 32).derive_synthetic()
        router_ph = standard_puzzle_hash(self.router_sk.public_key())
        op_sk = SecretKey.from_seed(bytes([7]) * 32).derive_synthetic()
        self.op = OperatorKey(op_sk)
        w = self.w = SimWorld(engine_ph=self.op.puzzle_hash, reward_asset=self.ASSET, raw_config={"router_ph": router_ph},
                              reclaim_grace=200, pays_nfts=self.LEAVES)
        w.wallets[self.op.puzzle_hash] = types.SimpleNamespace(sk=op_sk, pk=op_sk.public_key(), puzzle_hash=self.op.puzzle_hash)
        w.sim.new_coin(self.op.puzzle_hash, 10**13)
        w.sim.new_coin(router_ph, 10**12)
        nfts_of(self, w)
        w.advance_to(w.h + 3)
        self.holders = Holders(w)
        self.manifests = pathlib.Path(tempfile.mkdtemp())
        self.svc = self.service()
        self.seq = ClaimSequencer(self.svc)
        self.intake = CampaignIntake(self.svc, lambda: {ts.POOL: PoolInfo(frozenset({XCH, b"\xca" * 32}), 21)}, RouterRules.permissive(), router_sk=self.router_sk)
        self.creator = w.sim.bls(0)

    def service(self):
        svc = CampaignService(SimChain(self.w.sim), self.w.launcher_id, ts.NET, self.holders, operator=self.op, every=10,
                              puzzles_factory=lambda: Puzzles(Clvm()), manifests_dir=self.manifests)
        svc.boot()
        return svc

    sign, xch_bundle = ti.IntakeWorld.sign, ti.IntakeWorld.xch_bundle

    def ask(self, **kw):
        return {"creator": self.creator.puzzle_hash.hex(), "amount": 900_000, "length": 60, "kind": "NFT_HOLD",
                "target": self.did.hex(), "claim_window": 160, **kw}

    def create(self, **kw):
        q = self.intake.quote(self.ask(**kw))
        out = self.intake.create({"quote": q["quote"], "spend_bundle": self.xch_bundle(q)}, wait=5, poll=0)
        self.assertEqual(out["status"], "created")
        self.camp = self.svc.s.campaigns[bytes.fromhex(q["campaign"])]
        return q


class TestCreateNft(TestCreate):
    def test_from_the_create_to_the_new_holders_claim(self):
        q = self.create()
        self.assertTrue(q["fields"]["per_nft"])
        self.assertEqual(q["fields"]["params_hash"], Params(per_nft=True).hash().hex())
        self.assertEqual([c.params.per_nft for c in self.holders.checked], [True])
        self.assertTrue(self.svc.status()["campaigns"][0]["per_nft"])
        self.w.advance_to(self.camp.start + 30)  # Alice sends one on, unclaimed
        moved = self.kit.transfer(self.alice, self.t.nft, self.bob.puzzle_hash)
        self.post()
        self.assertTrue(self.svc.campaign(self.camp.id)["per_nft"])
        a, b, c = (self.seq.submit(self.request(who, [n])) for who, n in
                   ((self.alice, self.t.second), (self.bob, moved), (self.carol, self.t.third)))
        self.assertTrue(self.batch()["pushed"])
        self.assertEqual([self.state_of(x) for x in (a, b, c)], ["confirmed"] * 3)
        self.assertEqual([self.paid(x.puzzle_hash) for x in (self.alice, self.bob, self.carol)], [ts.THIRD] * 3)
        self.rebuilt()

    def test_a_restart_before_the_first_root(self):
        self.create()
        fresh = self.service()
        self.assertEqual(fresh.s.campaigns, self.svc.s.campaigns)
        self.assertEqual(fresh.d.snapshot(), self.svc.d.snapshot())

    def test_every_nft_campaign_here_goes_with_the_nft(self):
        self.assertTrue(self.intake.terms()["per_nft"])
        ids = {self.intake.quote(self.ask(**kw))["campaign"] for kw in ({}, {"per_nft": True})}
        self.assertEqual(len(ids), 1)
        with self.assertRaisesRegex(ValueError, "to whoever holds it"):
            self.intake.quote(self.ask(per_nft=False))
        for odd in (1, 0, "true", "", [], {}):
            with self.assertRaisesRegex(ValueError, "per_nft is true or false"):
                self.intake.quote(self.ask(per_nft=odd))

    def test_a_collection_its_traits_and_excluded_addresses(self):
        coll = {"did": self.did.hex(), "id": "rocks"}
        q = self.create(target=None, collection=coll, traits={"Hat": ["Red"]}, excluded=[(b"\x99" * 32).hex()])
        p = self.camp.params
        self.assertEqual((p.per_nft, p.collection, p.traits, p.blacklist),
                         (True, (self.did, "rocks"), (("Hat", ("Red",)),), frozenset({b"\x99" * 32})))
        self.assertEqual(self.camp.target, collection_id(self.did, "rocks"))
        self.assertEqual(q["fields"]["traits"], [["Hat", ["Red"]]])
        self.assertEqual(self.service().s.campaigns, self.svc.s.campaigns)

    def test_a_cat_campaign_pays_addresses_as_before(self):
        cat = dict(kind="CAT_HOLD", target=(b"\xca" * 32).hex())
        q = self.intake.quote(self.ask(**cat))
        self.assertNotIn("per_nft", q["fields"])
        self.assertEqual(q["fields"]["params_hash"], Params().hash().hex())
        self.intake.quote(self.ask(**cat, per_nft=False))
        with self.assertRaisesRegex(ValueError, "only an NFT_HOLD campaign"):
            self.intake.quote(self.ask(**cat, per_nft=True))


class TestCreateOnAnEarlierDistributor(TestCreate):
    """Every distributor launched so far: nothing about its NFT campaigns changes."""
    LEAVES = False

    def test_it_pays_the_address_that_held(self):
        self.assertNotIn("per_nft", self.intake.terms())
        with self.assertRaisesRegex(ValueError, "cannot go with the NFT"):
            self.intake.quote(self.ask(per_nft=True))
        self.intake.quote(self.ask(per_nft=False))
        q = self.create()
        self.assertNotIn("per_nft", q["fields"])
        self.assertEqual(self.camp.params, Params())
        self.assertNotIn("per_nft", self.svc.status()["campaigns"][0])
        self.assertNotIn("per_nft", self.svc.campaign(self.camp.id))


class LaunchWorld(gr.GroupWorld):
    """A fleet that launches distributors with the NFT claim: its primary has it too."""

    def __init__(self):
        real = fl.SimWorld
        fl.SimWorld = lambda **kw: real(reclaim_grace=200, pays_nfts=True, **kw)
        try:
            super().__init__()
        finally:
            fl.SimWorld = real

    def new_fleet(self, discover=True, **kw):
        self.src = Holders(self.w)
        return Fleet(self.chain, ts.NET, self.w.launcher_id, self.src, operator=self.op, router_sk=self.router_sk,
                     rules=self.rules, pools=lambda: self.pools, every=10, discover=discover,
                     puzzles_factory=lambda: Puzzles(Clvm()), manifests_dir=pathlib.Path(tempfile.mkdtemp()), **kw)


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestLaunch(unittest.TestCase):
    """The first campaign in a CAT launches its distributor in the same transaction."""
    request, payout_ph, paid = ts.ServiceTest.request, ts.ServiceTest.payout_ph, ts.ServiceTest.paid

    def test_a_token_launch_to_a_shared_claim(self):
        fx = LaunchWorld()
        w = self.w = fx.w
        self.ASSET = fl.ASSET_A
        nfts_of(self, w)
        w.advance_to(w.h + 3)
        self.assertTrue(fx.fleet.terms(fl.ASSET_A)["per_nft"])
        with self.assertRaisesRegex(ValueError, "to whoever holds it"):
            fx.launch_quote(fx.creator(), fl.ASSET_A, amount=900_000, kind="NFT_HOLD", target=self.did.hex(), per_nft=False)
        q, out = fx.launch(fx.creator(), fl.ASSET_A, amount=900_000, length=60, kind="NFT_HOLD", target=self.did.hex())
        self.assertTrue(q["fields"]["per_nft"])
        hosted = fx.fleet.get(bytes.fromhex(out["distributor"]))
        self.assertTrue(hosted.build_pinned, hosted.why_not)
        svc = self.svc = hosted.service
        self.camp = svc.s.campaigns[bytes.fromhex(q["campaign"])]
        self.assertTrue(self.camp.params.per_nft)
        w.advance_to(self.camp.end + 1)
        self.assertIsNotNone(svc.operator_step(wait=5, poll=0))
        w.advance_to(svc.status()["pending"]["activates_at"] + 1)
        hosted.sequencer.batch_on_submit = False
        mine = hosted.sequencer.submit(self.request(self.alice, [self.t.nft, self.t.second]))
        hers = hosted.sequencer.submit(self.request(self.carol, [self.t.third]))
        self.assertTrue(hosted.sequencer.run_batch(wait=5, poll=0)["pushed"])
        self.assertEqual([hosted.sequencer.status_of(x["request"])["status"] for x in (mine, hers)], ["confirmed"] * 2)
        self.assertEqual([self.paid(x.puzzle_hash) for x in (self.alice, self.carol)], [2 * ts.THIRD, ts.THIRD])


    def test_a_group_in_two_coins_claimed_one_after_the_other(self):
        """One launch, two reward coins. A claim spends the NFT, so each coin's claim is signed on the NFT as the
        one before left it; the second, signed too early, is dropped and can be signed again."""
        fx = LaunchWorld()
        w = self.w = fx.w
        nfts_of(self, w)
        w.advance_to(w.h + 3)
        maker = fx.creator()
        made = fx.group_quote(maker, [fl.ASSET_A, fl.ASSET_B], {fl.ASSET_A: 900_000, fl.ASSET_B: 900_000}, length=60,
                              kind="NFT_HOLD", target=self.did.hex())
        self.assertEqual([c["fields"].get("per_nft") for c in made[0]["campaigns"]], [True, True])
        out = fx.fleet.groups.create(fx.group_bundle(maker, made), wait=5, poll=0)
        self.assertEqual(out["status"], "created")
        nft = self.t.nft
        hosts = [fx.fleet.get(fx.fleet.canonical(a)) for a in (fl.ASSET_A, fl.ASSET_B)]
        end = max(c.end for x in hosts for c in x.service.s.campaigns.values())
        w.advance_to(end + 1)
        for x in hosts:
            x.sequencer.batch_on_submit = False
            self.assertIsNotNone(x.service.operator_step(wait=5, poll=0))
        w.advance_to(max(x.service.status()["pending"]["activates_at"] for x in hosts) + 1)

        def claim(host, asset, coin):
            self.svc, self.ASSET = host.service, asset
            (self.camp,) = host.service.s.campaigns.values()
            return host.sequencer.submit(self.request(self.alice, [coin]))

        def state(host, q):
            return host.sequencer.status_of(q["request"])["status"]

        early = claim(hosts[1], fl.ASSET_B, nft)
        first = claim(hosts[0], fl.ASSET_A, nft)
        moved = self.moved[0]
        self.assertTrue(hosts[0].sequencer.run_batch(wait=5, poll=0)["pushed"])
        self.assertEqual((state(hosts[0], first), self.paid(self.alice.puzzle_hash)), ("confirmed", ts.THIRD))
        hosts[1].sequencer.run_batch(wait=5, poll=0)
        self.assertNotIn(state(hosts[1], early), ("confirmed", "pushed"))
        again = claim(hosts[1], fl.ASSET_B, moved)
        self.assertTrue(hosts[1].sequencer.run_batch(wait=5, poll=0)["pushed"])
        self.assertEqual((state(hosts[1], again), self.paid(self.alice.puzzle_hash)), ("confirmed", ts.THIRD))


del TestCreate  # the setup the classes above share, with no tests of its own

if __name__ == "__main__":
    unittest.main()

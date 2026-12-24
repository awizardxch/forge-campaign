"""Campaigns for some of a collection's NFTs, by the traits in their metadata files (flpcr.nft_traits)."""

import hashlib
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).parent))

from flpcr import EngineState, Kind, Params, run_epoch
from flpcr.chain.nfts import collection_id
from flpcr.model import BLOCKS_PER_DAY, Campaign
from flpcr.nft_crawl import CollectionCrawl, NftTrack, read_file
from flpcr.nft_files import NftFiles
from flpcr.nft_traits import MAX_BYTES, MAX_TRAITS, MAX_VALUES, canonical, holders_key, matches, pairs_of, to_json

DID, UUID, OTHER = b"\xd1" * 32, "0b7d8f2e-6c4a-4c1d-9f53-1a2b3c4d5e6f", "7f1e2d3c-4b5a-4968-8776-655443322110"
COL = collection_id(DID, UUID)
A, B, C, D, E = (bytes([x]) * 32 for x in (0xA, 0xB, 0xC, 0xD, 0xE))
ALICE, BOB, CAROL = (bytes([x]) * 32 for x in (0xA1, 0xB1, 0xC1))
RED, BLUE = canonical({"Color": ["red"]}), canonical({"Color": ["blue"]})


def doc(*attributes, named=UUID):
    return {"format": "CHIP-0007", "name": "x", "collection": {"id": named, "attributes": [{"trait_type": "Color", "value": "red"}]},
            "attributes": [{"trait_type": k, "value": v} for k, v in attributes]}


class TestTraits(unittest.TestCase):
    def test_values_are_alternatives_and_traits_add_up(self):
        t = canonical({"Release": ["3", "4"], "Wizard": ["@x"]})
        for pairs, yes in (((("Release", "3"), ("Wizard", "@x")), True), ((("Release", "4"), ("Wizard", "@x"), ("More", "1")), True),
                           ((("Release", "5"), ("Wizard", "@x")), False), ((("Release", "3"),), False), ((), False),
                           ((("Release", "@x"), ("Wizard", "3")), False)):
            self.assertEqual(matches(t, pairs), yes, pairs)
        self.assertTrue(matches((), ()))
        # One NFT may have a trait more than once.
        self.assertTrue(matches(RED, (("Color", "blue"), ("Color", "red"))))

    def test_one_order_whatever_was_given(self):
        want = (("Mint", (" \U0001f381", "\U0001f331")), ("Release", ("3", "4")))
        self.assertEqual(canonical({"Release": ["4", "3", "4"], "Mint": ["\U0001f331", " \U0001f381"]}), want)
        self.assertEqual(canonical([["Mint", ["\U0001f331", " \U0001f381"]], ["Release", ["3", "4"]]]), want)
        self.assertEqual(canonical(to_json(want)), want)

    def test_what_a_campaign_cannot_name(self):
        for bad in ("Color", {"Color": "red"}, {"Color": []}, {"": ["red"]}, {"Color": [""]}, {"Color": [3]}, {"Color": [None]},
                    {"Color": ["x" * (MAX_BYTES + 1)]}, {"Color": ["\u00e9" * (MAX_BYTES // 2 + 1)]}, {"Color": ["\ud800"]},
                    {f"t{i}": ["x"] for i in range(MAX_TRAITS + 1)}, {"Color": [str(i) for i in range(MAX_VALUES + 1)]},
                    [["Color", ["red"]], ["Color", ["blue"]]], [["Color"]], [[["Color"], ["red"]]]):
            with self.subTest(str(bad)[:40]), self.assertRaises((ValueError, TypeError)):
                canonical(bad)

    def test_what_a_file_says(self):
        self.assertEqual(pairs_of(doc(("Color", "red"), ("Level", 3), ("Size", 4.0), ("Odd", 1.5), ("Yes", True), ("No", None),
                                      ("List", ["a"]), (5, "five"), ("Color", "red"))),
                         (("5", "five"), ("Color", "red"), ("Level", "3"), ("Size", "4")))
        for bad in (None, [], {}, {"attributes": {"Color": "red"}}, {"attributes": ["red", None, {"value": "red"}]}):
            self.assertEqual(pairs_of(bad), ())
        # The collection's own attributes are not its NFTs'.
        self.assertEqual(read_file(json.dumps(doc()).encode()), (UUID, ()))
        self.assertEqual(read_file(b"nonsense"), ("", ()))


class TestParams(unittest.TestCase):
    def test_a_campaign_without_traits_keeps_its_id(self):
        p = Params(collection=(DID, UUID))
        self.assertEqual(len(p.as_clvm()), 11)
        self.assertEqual(holders_key(COL, ()), COL)

    def test_traits_are_committed_and_come_back(self):
        t = canonical({"Color": ["red", "blue"], "Release": ["3"]})
        p = Params(collection=(DID, UUID), traits=t)
        self.assertNotEqual(p.hash(), Params(collection=(DID, UUID)).hash())
        self.assertEqual(Params.from_clvm(p.as_clvm()), p)
        self.assertEqual(Params.from_clvm(Params(collection=(DID, UUID)).as_clvm()), Params(collection=(DID, UUID)))
        from chia_wallet_sdk import Clvm

        from flpcr.service.core import params_from_program
        from flpcr.clvm import sha256tree
        clvm = Clvm()

        def program(v):
            if isinstance(v, list):
                return clvm.list([program(x) for x in v])
            return clvm.int(v) if isinstance(v, int) else clvm.atom(v)
        for params in (p, Params(collection=(DID, UUID)), Params()):
            prog = program(params.as_clvm())
            self.assertEqual(prog.tree_hash(), sha256tree(params.as_clvm()))
            self.assertEqual(params_from_program(clvm, prog.serialize().hex()), params)

    def test_traits_narrow_a_collection_in_one_order(self):
        with self.assertRaisesRegex(ValueError, "need a collection"):
            Params(traits=RED)
        with self.assertRaisesRegex(ValueError, "one order"):
            Params(collection=(DID, UUID), traits=(("Color", ("red", "blue")),))


def crawl_of(*nfts):
    """(launcher id, owner, collection, color)"""
    c = CollectionCrawl(DID, through=10**6, files_wanted=True, files_ready=True)
    for nft, owner, named, color in nfts:
        c.nfts[nft] = NftTrack(nft, [(1, owner)], b"\x01" * 32, [], named, 0, new=False, traits=(("Color", color),) if color else ())
    return c


class TestRoots(unittest.TestCase):
    """Through the service's own source: a red and a green NFT, a blue one, one unread, one of another collection."""

    def setUp(self):
        from flpcr.service import main
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        lp = mock.Mock()
        lp.links.return_value, lp.excluded.return_value = [], set()
        with mock.patch.object(main.HolderIndex, "start"), mock.patch.object(main.LiveLpSource, "connect", return_value=lp):
            self.source_for = main.live_source_factory("testnet11", "http://127.0.0.1:1", "http://127.0.0.1:1", pathlib.Path(tmp.name))
        self.crawl = crawl_of((A, ALICE, UUID, "red"), (B, BOB, UUID, "blue"), (C, CAROL, UUID, "green"), (D, BOB, None, None),
                              (E, CAROL, OTHER, "red"))
        self.source_for.index._crawls[("nft", DID)] = self.crawl

    def campaign(self, traits=(), nonce=0):
        return Campaign(b"\x01" * 32, b"\x02" * 32, bytes(32), 1000, 10, 21, Kind.NFT_HOLD, COL,
                        Params(collection=(DID, UUID), traits=traits), fee_bps=0, claim_window=BLOCKS_PER_DAY, nonce=nonce)

    def root(self, *campaigns, end=21, state=None):
        return run_epoch(state or EngineState(b"\x01" * 32, height=10), campaigns, self.source_for(campaigns), end)

    def paid(self, root, c):
        return {x.puzzle_hash: x.cumulative for x in root.claims if x.campaign_id == c.id}

    def test_only_nfts_with_the_traits_earn_and_campaigns_do_not_mix(self):
        """Three campaigns on one collection in one root: red, red or blue, and all of it."""
        red, two, every = self.campaign(RED), self.campaign(canonical({"Color": ["red", "blue"]}), 1), self.campaign((), 2)
        _, root = self.root(red, two, every)
        self.assertEqual(self.paid(root, red), {ALICE: 1000})
        self.assertEqual(self.paid(root, two), {ALICE: 500, BOB: 500})
        self.assertEqual(self.paid(root, every), {ALICE: 333, BOB: 333, CAROL: 333})
        missing = frozenset({D})
        self.assertEqual(root.nft_files, {red.holders_key: NftFiles({A: 0}, missing), two.holders_key: NftFiles({A: 0, B: 0}, missing),
                                          COL: NftFiles({A: 0, B: 0, C: 0}, missing)})

    def test_a_file_read_late_counts_from_then_if_it_has_the_traits(self):
        red, blue = self.campaign(RED), self.campaign(BLUE, 1)
        state, one = self.root(red, blue, end=15)
        t = self.crawl.nfts[D]
        t.collection, t.traits, t.counts_from = UUID, (("Color", "red"),), 18
        _, two = self.root(red, blue, state=state)
        self.assertEqual(two.nft_files, {red.holders_key: NftFiles({A: 0, D: 18}), blue.holders_key: NftFiles({B: 0})})
        self.assertGreater(self.paid(two, red)[BOB], 0)
        self.assertEqual(self.paid(two, blue), {BOB: 1000})

    def test_a_collection_with_no_such_nft_is_refused(self):
        index = self.source_for.index
        with mock.patch.object(index, "_for_quote", return_value=self.crawl):
            index.check(self.campaign(RED))
            with self.assertRaisesRegex(ValueError, "no NFT of this collection has these traits"):
                index.check(self.campaign(canonical({"Color": ["pink"]})))

    def test_the_crawl_keeps_traits_and_an_older_one_is_read_again(self):
        data = json.loads(json.dumps(self.crawl.to_json()))
        self.assertEqual(CollectionCrawl.from_json(data).nfts, self.crawl.nfts)
        data["version"] = 1
        with self.assertRaises(ValueError):
            CollectionCrawl.from_json(data)
        index = self.source_for.index
        index._crawls.clear()
        index._path(("nft", DID)).write_text(json.dumps(data))
        self.assertIsNone(index._load(("nft", DID)))

    def test_traits_are_read_with_the_collection(self):
        body = json.dumps(doc(("Color", "red"))).encode()
        self.crawl.nfts[D].file_hash, self.crawl.nfts[D].uris = hashlib.sha256(body).digest(), ["https://x.invalid/d"]
        self.crawl.read_files(lambda uri: body)
        self.assertEqual((self.crawl.nfts[D].collection, self.crawl.nfts[D].traits), (UUID, (("Color", "red"),)))


try:
    from test_nft_files import HAVE_CHAIN
except ImportError:  # pragma: no cover
    HAVE_CHAIN = False


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestOnChain(unittest.TestCase):
    """A campaign naming traits, created on the simulator: its roots, a restart from the chain, a watcher, a claim."""

    def test_the_whole_life(self):
        import types

        from chia_wallet_sdk import SecretKey

        from flpcr import FixtureSource
        from flpcr.chain.driver import HEIGHT_WINDOW
        from flpcr.chain.nfts import Combined
        from flpcr.chain.sim import SimWorld
        from flpcr.nft_files import check, record
        from flpcr.service.chain import SimChain
        from flpcr.service.core import CampaignService, OperatorKey
        from flpcr.service.watcher import MATCH, MISMATCH, Watcher, manifest_lookup
        op = OperatorKey(SecretKey.from_seed(bytes([7]) * 32).derive_synthetic())
        w = SimWorld(engine_ph=op.puzzle_hash)
        w.sim.new_coin(op.puzzle_hash, 10**13)
        w.advance_to(w.h + 3)
        alice, bob = w.keys.ph("alice"), w.keys.ph("bob")
        s = w.h + HEIGHT_WINDOW + 2
        made = w.campaign("creator", 1_000_000, s, s + 400, Kind.NFT_HOLD, COL, claim_window=160,
                          params=Params(collection=(DID, UUID), traits=RED))
        w.create(made, "creator")
        crawl = crawl_of((A, alice, UUID, "red"), (B, bob, UUID, "blue"))

        def source_for(campaigns, traits=None):  # from the campaigns the service rebuilt, as the live source is
            self.assertEqual([c.params.traits for c in campaigns], [RED])
            t = campaigns[0].params.traits if traits is None else traits
            key = campaigns[0].holders_key

            def files(k, before, prior, given):
                self.assertEqual(k, key)
                if given is None:
                    return record(crawl.files(t), UUID, before, prior), [], []
                return (given, *check(given, crawl.files(t), UUID, before, prior))
            return Combined(FixtureSource(), types.SimpleNamespace(
                nft_events=lambda k, before, counted=None: crawl.events(UUID, before, counted=counted, traits=t), nft_files=files))

        with tempfile.TemporaryDirectory() as tmp:
            def service():
                svc = CampaignService(SimChain(w.sim), w.launcher_id, "testnet11", source_for, operator=op, every=10,
                                      manifests_dir=pathlib.Path(tmp))
                svc.boot()
                w.d = svc.d
                return svc
            svc = service()
            w.advance_to(s + 12)
            self.assertEqual(svc.operator_step(wait=5, poll=0)["root_id"], 1)
            self.assertEqual({c.puzzle_hash for c in svc.s.roots[1].claims}, {alice})
            again = service()
            self.assertIsNone(again.s.mismatch)
            self.assertEqual(list(again.s.campaigns), [made.id])
            row = next(c for c in again.status()["campaigns"] if c["id"] == made.id.hex())
            self.assertEqual(row["traits"], [["Color", ["red"]]])
            watch = lambda src: Watcher(SimChain(w.sim), w.launcher_id, src, manifests=manifest_lookup(tmp)).check().status  # noqa: E731
            self.assertEqual(watch(source_for), MATCH)
            self.assertEqual(watch(lambda cs: source_for(cs, ())), MISMATCH)  # a root that ignored the traits would be told
            w.advance_to(again.d.chain_state.pending.activates_at + 1)
            paid = again.s.roots[1].claims[0].cumulative
            w.claim(again.s.roots[1], made.id, "alice")
            self.assertEqual(next(c for c in w.d.chain_state.campaigns if c.id == made.id).claimed, paid)


if __name__ == "__main__":
    unittest.main()

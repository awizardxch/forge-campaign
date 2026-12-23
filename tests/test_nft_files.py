"""Which NFTs a root counted, committed in its manifest (flpcr.nft_files): a file served late or gone since
changes no posted root, a service that lost its files carries on from the manifests, and a watcher holds a
root to the record it committed."""

import copy
import json
import pathlib
import tempfile
import types
import unittest

try:
    from chia_wallet_sdk import SecretKey

    from flpcr.chain.driver import HEIGHT_WINDOW
    from flpcr.chain.sim import SimWorld
    from flpcr.service.chain import SimChain
    from flpcr.service.core import CampaignService, OperatorKey
    from flpcr.service.watcher import MATCH, MISMATCH, UNVERIFIABLE, Watcher, manifest_lookup

    HAVE_CHAIN = True
except (ImportError, FileNotFoundError):  # pragma: no cover
    HAVE_CHAIN = False

from flpcr import EngineState, FixtureSource, Kind, Params, run_epoch
from flpcr.chain.nfts import Combined, collection_id
from flpcr.engine import preview_accrued
from flpcr.manifest import committed_files, manifest_hash, publish_manifest, root_to_json, state_from_json, state_to_json
from flpcr.nft_crawl import CollectionCrawl, NftTrack
from flpcr.nft_files import FilesDiffer, NftFiles, check, record
from flpcr.service.adopt import adopt, root_from_manifest

DID, UUID, OTHER = b"\xd1" * 32, "0b7d8f2e-6c4a-4c1d-9f53-1a2b3c4d5e6f", "7f1e2d3c-4b5a-4968-8776-655443322110"
COL = collection_id(DID, UUID)
A, B, C, D = (bytes([x]) * 32 for x in (0xA, 0xB, 0xC, 0xD))


class TestRecord(unittest.TestCase):
    def test_what_a_first_root_says(self):
        nfts = [(A, 1, UUID, 0), (B, 1, None, 0), (C, 1, OTHER, 0), (D, 1, UUID, 7)]
        self.assertEqual(record(nfts, UUID, 10, None), NftFiles({A: 0, D: 7}, frozenset({B})))
        # Verified at 10 or minted at 10 is after this root.
        self.assertEqual(record([(A, 1, UUID, 10), (B, 10, UUID, 0)], UUID, 10, None), NftFiles({}, frozenset({A})))

    def test_a_later_answer_is_the_same_when_the_heights_were_kept(self):
        """An NFT found later to be of another collection was missing all the same."""
        then = record([(A, 1, None, 0), (B, 1, None, 0)], UUID, 10, None)
        self.assertEqual(record([(A, 1, UUID, 12), (B, 1, OTHER, 12)], UUID, 10, None), then)

    def test_what_the_last_root_said_stands(self):
        prior = (10, NftFiles({A: 0, D: 7}, frozenset({B})))
        # Everything read again from nothing: the heights are gone, A's file too, and C's.
        nfts = [(A, 1, None, 0), (B, 1, UUID, 0), (C, 1, None, 0), (D, 1, UUID, 0)]
        self.assertEqual(record(nfts, UUID, 20, prior), NftFiles({A: 0, B: 10, D: 7}))
        with self.assertRaises(ValueError):
            record(nfts[1:], UUID, 20, prior)

    def test_an_unchanged_record_is_the_same_object(self):
        prior = (10, NftFiles({A: 0}, frozenset()))
        self.assertIs(record([(A, 1, UUID, 0)], UUID, 20, prior), prior[1])

    def test_an_honest_record_passes(self):
        first = [(A, 1, UUID, 0), (B, 1, None, 0), (C, 1, OTHER, 0)]
        one = record(first, UUID, 10, None)
        self.assertEqual(check(one, first, UUID, 10, None), ([], []))
        later = [(A, 1, UUID, 0), (B, 1, UUID, 14), (C, 1, OTHER, 0), (D, 12, UUID, 0)]
        two = record(later, UUID, 20, (10, one))
        self.assertEqual(two, NftFiles({A: 0, B: 14, D: 0}))
        self.assertEqual(check(two, later, UUID, 20, (10, one)), ([], []))

    def test_what_cannot_be_checked_is_said_once(self):
        gone = [(A, 1, None, 0), (B, 1, UUID, 0), (C, 1, None, 0)]
        one = NftFiles({A: 0}, frozenset({B}))
        self.assertEqual(check(one, gone, UUID, 10, None), ([A, C], [B]))
        self.assertEqual(check(one, gone, UUID, 20, (10, one)), ([], [B]))

    def test_what_a_record_may_not_say(self):
        nfts = [(A, 1, UUID, 0), (B, 1, UUID, 0), (C, 1, OTHER, 0), (D, 30, UUID, 0)]
        prior = (10, NftFiles({A: 0}, frozenset({B})))
        good = NftFiles({A: 0, B: 10})
        self.assertEqual(check(good, nfts, UUID, 20, prior), ([], []))
        for name, bad, before in (
            ("a counted NFT dropped", NftFiles({B: 10}), prior),
            ("a counted NFT's height moved", NftFiles({A: 3, B: 10}), prior),
            ("a counted NFT missing again", NftFiles({A: 0, B: 10}, frozenset({A})), prior),
            ("counted inside the last root", NftFiles({A: 0, B: 9}), prior),
            ("counted from after this root", NftFiles({A: 0, B: 20}), prior),
            ("one of another collection", NftFiles({A: 0, B: 10, C: 0}), prior),
            ("one of another collection, first root", NftFiles({A: 0, B: 0, C: 0}), None),
            ("one of another collection missing", NftFiles({A: 0, B: 10}, frozenset({C})), prior),
            ("one of the collection left out", NftFiles({A: 0}), prior),
            ("one of the collection left out, first root", NftFiles({A: 0}), None),
            ("both counted and missing", NftFiles({A: 0, B: 10}, frozenset({B})), prior),
            ("one not minted yet", NftFiles({A: 0, B: 10, D: 0}), prior),
            ("one nobody minted", NftFiles({A: 0, B: 10}, frozenset({b"\xee" * 32})), prior),
        ):
            with self.subTest(name), self.assertRaises(FilesDiffer):
                check(bad, nfts, UUID, 20, before)

    def test_json(self):
        f = NftFiles({B: 4, A: 0}, frozenset({D, C}))
        self.assertEqual(NftFiles.from_json(json.loads(json.dumps(f.to_json()))), f)
        for bad in ({"counted": {A.hex(): -1}, "missing": []}, {"counted": {A.hex(): True}, "missing": []},
                    {"counted": {"aa": 1}, "missing": []}, {"counted": {}, "missing": ["aa"]}):
            with self.assertRaises(ValueError):
                NftFiles.from_json(bad)


def crawl_of(*nfts, through):
    """A crawl that has read (launcher id, minted, owner, collection, verified late at)."""
    c = CollectionCrawl(DID, through=through, files_wanted=True, files_ready=True)
    for nft, minted, owner, named, late in nfts:
        c.nfts[nft] = NftTrack(nft, [(minted, owner)], b"\x01" * 32, [], named, late, new=False)
    return c


def source_of(crawl):
    def nft_files(target, before, prior, given):
        if given is None:
            return record(crawl.files(), UUID, before, prior), [], []
        return (given, *check(given, crawl.files(), UUID, before, prior))
    return Combined(FixtureSource(), types.SimpleNamespace(
        nft_events=lambda target, before, counted=None: crawl.events(UUID, before, counted=counted), nft_files=nft_files))


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestRoots(unittest.TestCase):
    """Alice's NFT is counted from the start. Bob's file is first served after root 1."""

    def setUp(self):
        sk = SecretKey.from_seed(bytes([7]) * 32).derive_synthetic()
        self.op = OperatorKey(sk)
        w = self.w = SimWorld(engine_ph=self.op.puzzle_hash)
        w.sim.new_coin(self.op.puzzle_hash, 10**13)
        w.advance_to(w.h + 3)
        self.alice, self.bob = w.keys.ph("alice"), w.keys.ph("bob")
        s = self.start = w.h + HEIGHT_WINDOW + 2
        self.c = w.campaign("creator", 1_000_000, s, s + 400, Kind.NFT_HOLD, COL, claim_window=160,
                            params=Params(collection=(DID, UUID)))
        w.create(self.c, "creator")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        self.crawl = crawl_of((A, 1, self.alice, UUID, 0), (B, 1, self.bob, None, 0), (C, 1, self.bob, OTHER, 0), through=10**6)

    def service(self, crawl=None, manifests=None):
        svc = CampaignService(SimChain(self.w.sim), self.w.launcher_id, "testnet11",
                              lambda cs: source_of(crawl or self.crawl), operator=self.op, every=10,
                              manifests_dir=manifests or self.dir)
        svc.boot()
        self.w.d = svc.d
        return svc

    def two_roots(self):
        svc = self.service()
        self.w.advance_to(self.start + 12)
        self.assertEqual(svc.operator_step(wait=5, poll=0)["root_id"], 1)
        self.late = svc.s.roots[1].end + 3
        self.crawl.nfts[B].collection, self.crawl.nfts[B].counts_from = UUID, self.late
        self.w.advance_to(svc.d.chain_state.pending.activates_at + 1)
        self.assertEqual(svc.operator_step(wait=5, poll=0)["root_id"], 2)
        return svc

    def test_each_root_says_what_it_counted(self):
        svc = self.two_roots()
        one, two = svc.s.roots[1], svc.s.roots[2]
        self.assertEqual(one.nft_files, {COL: NftFiles({A: 0}, frozenset({B}))})
        self.assertEqual(two.nft_files, {COL: NftFiles({A: 0, B: self.late})})
        self.assertEqual({c.puzzle_hash for c in one.claims}, {self.alice})
        end = min(two.end, self.c.end)
        alone, both = self.late - self.start, end - self.late
        rate = self.c.emittable(end) / (end - self.start)
        paid = {c.puzzle_hash: c.cumulative for c in two.claims}
        self.assertAlmostEqual(paid[self.alice], rate * (alone + both / 2), delta=2)
        self.assertAlmostEqual(paid[self.bob], rate * both / 2, delta=2)
        published = json.loads((self.dir / f"{manifest_hash(two).hex()}.json").read_text())
        self.assertEqual(published["nft_files"], {COL.hex(): {"counted": {A.hex(): 0, B.hex(): self.late}, "missing": []}})
        self.assertEqual(manifest_hash(root_from_manifest(published)), manifest_hash(two))

    def test_a_service_that_lost_its_files_carries_on_from_the_manifests(self):
        svc = self.two_roots()
        # Read again from nothing: Bob's file counts from its mint, and Alice's is gone for good.
        lost = crawl_of((A, 1, self.alice, None, 0), (B, 1, self.bob, UUID, 0), (C, 1, self.bob, None, 0), through=10**6)
        again = self.service(lost)
        self.assertIsNone(again.s.mismatch)
        self.assertEqual({k: manifest_hash(r) for k, r in again.s.roots.items()},
                         {k: manifest_hash(r) for k, r in svc.s.roots.items()})
        # And the next root and the live view go on from there: as if nothing had been lost.
        end = again.s.roots[2].end + 2
        self.assertLess(end, self.c.end)
        src, was = source_of(lost), source_of(self.crawl)
        self.assertEqual(preview_accrued(again.s.engine, [self.c], src, end), preview_accrued(svc.s.engine, [self.c], was, end))
        self.assertEqual(run_epoch(again.s.engine, [self.c], src, end)[1], run_epoch(svc.s.engine, [self.c], was, end)[1])

    def test_without_the_manifests_the_lost_files_are_noticed(self):
        self.two_roots()
        lost = crawl_of((A, 1, self.alice, UUID, 0), (B, 1, self.bob, UUID, 0), (C, 1, self.bob, OTHER, 0), through=10**6)
        with tempfile.TemporaryDirectory() as empty:
            self.assertIn("root 1", self.service(lost, pathlib.Path(empty)).s.mismatch)

    def test_a_manifest_that_is_not_the_one_on_chain_is_not_used(self):
        svc = self.two_roots()
        mh = manifest_hash(svc.s.roots[2]).hex()
        data = json.loads((self.dir / f"{mh}.json").read_text())
        self.assertEqual(committed_files(data, mh), svc.s.roots[2].nft_files)
        data["nft_files"][COL.hex()]["counted"][B.hex()] -= 1
        self.assertIsNone(committed_files(data, mh))
        self.assertIsNone(committed_files(None, mh))

    def test_a_root_from_before_the_record_still_matches(self):
        """Roots posted before manifests carried it: rebuilt without one, their hash is what it was."""
        src = source_of(self.crawl)
        self.w.advance_to(self.start + 12)
        engine, root = run_epoch(EngineState(self.w.launcher_id, height=self.start), [self.c], src, self.start + 10, {})
        self.assertNotIn("nft_files", root_to_json(root))
        self.post(root)
        svc = self.service()
        self.assertIsNone(svc.s.mismatch)
        self.assertEqual(svc.s.roots[1].nft_files, {})
        self.assertEqual(svc.s.engine.nft_files, engine.nft_files)  # the next one carries on, and says it
        self.assertEqual(run_epoch(svc.s.engine, [self.c], src, self.start + 20)[1].nft_files, {COL: engine.nft_files[COL][1]})
        self.assertEqual(self.watch().status, UNVERIFIABLE)

    def test_the_state_and_an_adopted_root_keep_the_record(self):
        svc = self.two_roots()
        engine = svc.s.engine
        self.assertEqual(state_from_json(json.loads(json.dumps(state_to_json(engine)))), engine)
        posted = svc.s.resynced.roots.get("2") or self.service().s.resynced.roots["2"]
        adopted, _ = adopt(svc.s.engines[1], "2", posted, root_to_json(svc.s.roots[2]), [self.c])
        self.assertEqual(adopted.nft_files, engine.nft_files)

    # --- the watcher ------------------------------------------------------------------------

    def post(self, root, publish=True):
        if publish:
            publish_manifest(self.dir, root)
        w = self.w
        op = types.SimpleNamespace(sk=self.op.secret, pk=self.op.public_key, puzzle_hash=self.op.puzzle_hash)
        w.wallets[self.op.puzzle_hash] = op
        w.push([w.d.post_root(w.h, root.root_id, root.start, root.end, root.root, sorted(root.totals.items()),
                              manifest_hash=manifest_hash(root))])

    def watch(self, crawl=None):
        return Watcher(SimChain(self.w.sim), self.w.launcher_id, lambda cs: source_of(crawl or self.crawl),
                       manifests=manifest_lookup(str(self.dir))).check()

    def test_a_watcher_that_never_saw_the_file_late_agrees(self):
        self.two_roots()
        fresh = crawl_of((A, 1, self.alice, UUID, 0), (B, 1, self.bob, UUID, 0), (C, 1, self.bob, OTHER, 0), through=10**6)
        report = self.watch(fresh)
        self.assertEqual((report.status, report.diff, report.earlier), (MATCH, [], []))
        self.assertTrue(any("left out 1 NFTs" in n for n in report.notes), report.notes)  # root 1, and Bob's file is there now

    def first_root(self, change):
        """Root 1 with its record changed before it is scored, posted and published."""
        crawl = copy.deepcopy(self.crawl)
        change(crawl)
        self.w.advance_to(self.start + 12)
        _, root = run_epoch(EngineState(self.w.launcher_id, height=self.start), [self.c], source_of(crawl), self.start + 10)
        self.post(root)

    def test_an_nft_of_another_collection_counted_is_a_mismatch(self):
        self.first_root(lambda c: setattr(c.nfts[C], "collection", UUID))
        report = self.watch()
        self.assertEqual(report.status, MISMATCH)
        self.assertIn("manifest.nft_files", [d["field"] for d in report.diff])
        self.assertEqual([(h["puzzle_hash"], h["expected"]) for h in report.holders if h["puzzle_hash"] == self.bob.hex()],
                         [(self.bob.hex(), None)])

    def test_an_nft_left_out_in_silence_is_a_mismatch(self):
        self.crawl.nfts[B].collection = UUID
        self.first_root(lambda c: setattr(c.nfts[B], "collection", OTHER))
        self.assertEqual(self.watch().status, MISMATCH)

    def test_a_file_the_watcher_cannot_read_is_no_match(self):
        self.first_root(lambda c: None)
        self.assertEqual(self.watch().status, MATCH)
        self.crawl.nfts[A].collection = None
        report = self.watch()
        self.assertEqual((report.status, report.diff), (UNVERIFIABLE, []))
        self.assertIn(A.hex(), report.reasons[0])

    def test_an_earlier_root_without_its_manifest_is_not_called_wrong(self):
        svc = self.two_roots()
        (self.dir / f"{manifest_hash(svc.s.roots[1]).hex()}.json").unlink()
        fresh = crawl_of((A, 1, self.alice, UUID, 0), (B, 1, self.bob, UUID, 0), (C, 1, self.bob, OTHER, 0), through=10**6)
        report = self.watch(fresh)
        self.assertEqual((report.status, report.earlier, report.diff), (UNVERIFIABLE, [], []))
        self.assertIn("root 1 covers an NFT collection", report.reasons[0])

    def test_without_the_manifest_there_is_no_verdict(self):
        self.first_root(lambda c: None)
        for path in self.dir.iterdir():
            path.unlink()
        self.assertEqual(self.watch().status, UNVERIFIABLE)


class TestLiveSource(unittest.TestCase):
    def test_the_services_source_records_a_collection_and_not_a_whole_did(self):
        from unittest import mock

        from flpcr.model import BLOCKS_PER_DAY, Campaign
        from flpcr.service import main
        lp = mock.Mock()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(main.HolderIndex, "start"), \
                mock.patch.object(main.LiveLpSource, "connect", return_value=lp):
            source_for = main.live_source_factory("testnet11", "http://127.0.0.1:1", "http://127.0.0.1:1", pathlib.Path(tmp))
            crawl = crawl_of((A, 1, b"\xa1" * 32, UUID, 0), (B, 1, b"\xb1" * 32, None, 0), (C, 1, b"\xb1" * 32, OTHER, 0), through=10**6)
            source_for.index._crawls[("nft", DID)] = crawl
            lp.links.return_value, lp.excluded.return_value = [], set()

            def root(target, **params):
                c = Campaign(b"\x01" * 32, b"\x02" * 32, bytes(32), 1000, 10, 21, Kind.NFT_HOLD, target, Params(**params), fee_bps=0,
                             claim_window=BLOCKS_PER_DAY)
                return run_epoch(EngineState(c.distributor_id, height=10), [c], source_for([c]), 21)[1]
            self.assertEqual(root(COL, collection=(DID, UUID)).nft_files, {COL: NftFiles({A: 0}, frozenset({B}))})
            self.assertEqual(root(DID).nft_files, {})


if __name__ == "__main__":
    unittest.main()

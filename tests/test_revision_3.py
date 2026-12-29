"""Revision 3 (rewards that go with the NFT) beside revisions 1 and 2 on one host: each distributor is read as what it
is, keeps its own rules, and only the newest takes new campaigns. What merely looks like revision 3 is refused."""

import pathlib
import tempfile
import types
import unittest

import test_fleet as fl
from flpcr.model import campaign_tag

if fl.HAVE_CHAIN:
    from chia_wallet_sdk import Clvm

    from flpcr.build_pin import BuildPin, NotPinned
    from flpcr.chain.driver import Distributor, Puzzles
    from flpcr.chain.resync import ResyncError, resync
    from flpcr.registry import pins_fingerprint
    from flpcr.service.fleet import Fleet
    from flpcr.service.intake import Moved
    from flpcr.service.watcher import Watcher
    from tests import test_nft_create as nc
    from tests import test_nft_service as ts

GRACE = 200
A, B = fl.ASSET_A, fl.ASSET_B


class ThreeWorld(fl.FleetWorld):
    """A host that has run each revision in turn, with NFT holders to pay."""

    def new_fleet(self, discover=True, **kw):
        if not hasattr(self, "holders"):
            self.holders = nc.Holders(self.w)
            nc.nfts_of(self, self.w)
        kw.setdefault("manifests_dir", pathlib.Path(tempfile.mkdtemp()))
        return Fleet(self.chain, ts.NET, self.w.launcher_id, self.holders, operator=self.op, router_sk=self.router_sk,
                     rules=self.rules, pools=lambda: self.pools, every=10, discover=discover, **kw)

    def restart(self, **kw):
        self.fleet = self.new_fleet(**kw)
        self.fleet.boot()


@unittest.skipUnless(fl.HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestThreeRevisions(unittest.TestCase):
    request, payout_ph, paid = ts.ServiceTest.request, ts.ServiceTest.payout_ph, ts.ServiceTest.paid

    def setUp(self):
        fx = self.fx = ThreeWorld()  # an XCH primary of revision 1
        self.w = fx.w
        self.t, self.alice, self.carol, self.did = fx.t, fx.alice, fx.carol, fx.did
        self.nft = dict(amount=900_000, length=60, kind="NFT_HOLD", target=self.did.hex())
        self.one = fx.w.launcher_id
        fx.restart(reclaim_grace=GRACE)
        self.two = self.launched(A)
        fx.restart(reclaim_grace=GRACE, nft_claims=True)

    def launched(self, asset):
        self.q, out = self.fx.launch(self.fx.creator(), asset, **self.nft)
        return bytes.fromhex(out["distributor"])

    def rows(self):
        return {r["launcher_id"]: (r["revision"], r["build_pinned"], r["creates"]) for r in self.fx.fleet.describe()["distributors"]}

    def test_each_keeps_its_rules_and_the_newest_takes_new_campaigns(self):
        fx = self.fx
        self.assertEqual(self.rows(), {self.one.hex(): (1, False, False), self.two.hex(): (2, False, False)})
        self.assertTrue(fx.fleet.terms(A)["per_nft"])
        with self.assertRaisesRegex(Moved, "quote a launch"):
            fx.fleet.get(self.two).intake.quote(fx.request(fx.creator(), A, **self.nft))
        three = self.launched(A)
        self.assertEqual(self.rows()[three.hex()], (3, True, True))
        self.assertEqual((fx.fleet.canonical(A), fx.fleet.gate(self.two)), (three, three))
        self.assertEqual(fx.fleet.rejected, {})
        old, new = fx.fleet.get(self.two).service, fx.fleet.get(three).service
        self.assertEqual([[c.params.per_nft for c in s.s.campaigns.values()] for s in (old, new)], [[False], [True]])

        # One loop posts both; the earlier pays the address that held, the newer whoever holds.
        self.w.advance_to(self.q["fields"]["end"] + 1)
        out = fx.fleet.step(discover=False, log=lambda m: None)
        for lid in (self.two, three):
            self.assertTrue(out[lid.hex()]["posted"], out[lid.hex()])
        self.w.advance_to(max(s.status()["pending"]["activates_at"] for s in (old, new)) + 1)
        third = self.t.third.info.launcher_id
        self.assertEqual(old.claimable(third, nft=True)["claims"], [])
        self.assertGreater(old.claimable(self.carol.puzzle_hash)["claims"][0]["claimable"], 0)
        self.assertEqual(new.claimable(self.carol.puzzle_hash)["claims"], [])
        self.assertEqual(new.claimable(third, nft=True)["claims"][0]["claimable"], ts.THIRD)
        self.assertNotIn("nft", fx.fleet.get(self.two).sequencer.terms())

        self.svc, self.ASSET, (self.camp,) = new, A, new.s.campaigns.values()
        seq = fx.fleet.get(three).sequencer
        seq.batch_on_submit = False
        mine = seq.submit(self.request(self.carol, [self.t.third]))
        with self.assertRaisesRegex(ValueError, "pays addresses, not NFTs"):
            fx.fleet.get(self.two).sequencer.submit(self.request(self.alice, [self.t.nft]))
        self.assertTrue(seq.run_batch(wait=5, poll=0)["pushed"])
        self.assertEqual((seq.status_of(mine["request"])["status"], self.paid(self.carol.puzzle_hash)), ("confirmed", ts.THIRD))

        # A host started now finds all three from the chain, and the watcher agrees with every root.
        again = fx.new_fleet(reclaim_grace=GRACE, nft_claims=True, manifests_dir=fx.fleet.manifests_dir)
        again.boot()
        self.assertEqual({k: h.service.d.cfg.revision for k, h in again.hosted.items()}, {self.one: 1, self.two: 2, three: 3})
        for lid, s in ((self.two, old), (three, new)):
            self.assertIsNone(again.get(lid).service.s.mismatch)
            self.assertEqual(again.get(lid).service.d.snapshot(), s.d.snapshot())
            report = Watcher(fx.chain, lid, fx.holders, network=ts.NET, manifests=lambda rid, mh, s=s: s.manifest(mh)).check()
            self.assertEqual((report.reasons, report.diff), ([], []), vars(report))

    def test_the_rules_of_revision_2_hold_in_revision_3(self):
        """The final root opens the claim window, and a payment stuck at the reserve can be refunded."""
        fx = self.fx
        svc = fx.fleet.get(self.launched(B)).service
        cid, end = bytes.fromhex(self.q["campaign"]), self.q["fields"]["end"]
        row = lambda: svc.status()["campaigns"][0]  # noqa: E731
        self.assertEqual((row()["reclaim_from"], row()["final_root"]), (end + 160, False))
        self.w.advance_to(end + 150)
        self.assertEqual(svc.operator_step(wait=5, poll=0)["end"], end)
        at = svc.d.chain_state.pending.activates_at
        self.assertEqual((row()["reclaim_from"], row()["final_root"]), (at + 160, True))
        self.w.advance_to(at + 1)
        with self.assertRaisesRegex(ValueError, "full claim window"):
            svc.reclaim_ready(svc.d.chain_state, fx.h, cid, GRACE)
        self.w.advance_to(at + 160)
        self.assertEqual(svc.reclaim_ready(svc.d.chain_state, fx.h, cid, GRACE).id, cid)
        self.assertLessEqual({"refund_stray", "sweep_stray"}, set(svc.d.leaves))

    def test_without_the_setting_it_is_not_hosted_and_the_others_are(self):
        fx = self.fx
        three = self.launched(B)
        fx.restart(reclaim_grace=GRACE)
        self.assertEqual(set(fx.fleet.hosted), {self.one, self.two})
        self.assertIn("wrong", fx.fleet.rejected[three])
        self.assertEqual(fx.fleet.canonical(A), self.two)
        self.assertNotIn("per_nft", fx.fleet.terms(A))

    def test_the_setting_needs_revision_2s(self):
        with self.assertRaisesRegex(ValueError, "need reclaim_grace"):
            self.fx.new_fleet(nft_claims=True).boot()


@unittest.skipUnless(fl.HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestTellingThemApart(unittest.TestCase):
    def world(self, **kw):
        return fl.SimWorld(reclaim_grace=GRACE, **kw)

    def test_read_from_the_chain_alone(self):
        for kw, revision in (({}, 2), ({"pays_nfts": True}, 3)):
            w = self.world(**kw)
            got = resync(w.sim, Puzzles(Clvm()), w.launcher_id)
            self.assertEqual((got.config.revision, got.distributor.has_nft_list), (revision, revision == 3))
            self.assertEqual(got.distributor.snapshot(), w.d.snapshot())

    def test_a_set_of_leaves_that_is_neither(self):
        """Revision 2 or 3 with one leaf left out, or an extra one: the settings alone would pass for it."""
        real = Distributor.__init__

        def changed(self, puzzles, cfg, *a, **kw):
            real(self, puzzles, cfg, *a, **kw)
            self.leaves = dict(self.leaves)
            change(self)
            from flpcr.merkle import build_tree
            self.leaf_hashes = {n: p.tree_hash() for n, p in self.leaves.items()}
            self.merkle_root, self.leaf_proofs = build_tree(list(self.leaf_hashes.values()))

        for change in (lambda d: d.leaves.pop("veto"), lambda d: d.leaves.update(back_door=d.clvm.atom(b"\x01"))):
            for pays_nfts in (False, True):
                Distributor.__init__ = changed
                try:
                    w = self.world(pays_nfts=pays_nfts)
                finally:
                    Distributor.__init__ = real
                with self.subTest(pays_nfts=pays_nfts), self.assertRaisesRegex(ResyncError, "another build of the leaves"):
                    resync(w.sim, Puzzles(Clvm()), w.launcher_id)

    def test_the_pin_tells_2_from_3(self):
        two, three = self.world(), self.world(pays_nfts=True)
        got = {n: resync(w.sim, Puzzles(Clvm()), w.launcher_id) for n, w in ((2, two), (3, three))}
        pins = {n: BuildPin.from_config(ts.NET, g.config, g.distributor.chain_state.engine_ph, pins_fingerprint(revision=n))
                for n, g in got.items()}
        self.assertEqual([p.revision for p in pins.values()], [2, 3])
        for n in (2, 3):
            pins[n].check(got[n], pins=pins_fingerprint(revision=n))
            with self.assertRaisesRegex(NotPinned, "pays_nfts"):
                pins[5 - n].check(types.SimpleNamespace(**{**vars(got[n]), "config": got[n].config}))
        self.assertNotIn("pays_nfts", pins[2].to_json())
        self.assertTrue(pins[3].to_json()["pays_nfts"])

    def test_earlier_builds_keep_their_names(self):
        """What launched distributors, the site and the registry call revisions 1 and 2 (from main, 2026-12-28)."""
        self.assertEqual(pins_fingerprint(), MAIN[1])
        self.assertEqual(pins_fingerprint(revision=2), MAIN[2])
        self.assertEqual(len({pins_fingerprint(revision=n) for n in (1, 2, 3)}), 3)
        self.assertEqual([campaign_tag(n) for n in (1, 2, 3)], ["flpcr-campaign-v1", "flpcr-campaign-v2", "flpcr-campaign-v2"])

    def test_nfts_need_the_grace(self):
        with self.assertRaisesRegex(ValueError, "reclaim_grace"):
            fl.SimWorld(pays_nfts=True)


MAIN = {1: "402549b1de911eb472b597483e622e1f2315f1164a15918d8eed79972f5af2bc", 2: "d1fefbdec42c2a00a3165ee3818101a6a4d7cdd76bb308ceb4f4773ca8058241"}

if __name__ == "__main__":
    unittest.main()

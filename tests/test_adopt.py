"""Adopting posted roots that cannot be rebuilt (flpcr.service.adopt), on the simulator.

The case it is for (mainnet 77a01b02, roots 112 on): roots posted honestly from an LP crawl that
had lost one holder's coins. Once the crawl is fixed, the engine cannot rebuild them, and proofs
would stop there for good. Named for adoption, each is taken from its published manifest, every
check the chain allows still made, and the roots after it are rebuilt in full again."""

import json
import pathlib
import tempfile
import types
import unittest
from dataclasses import replace
from fractions import Fraction

try:
    from chia_wallet_sdk import SecretKey

    from flpcr.chain.driver import HEIGHT_WINDOW
    from flpcr.chain.sim import SimWorld
    from flpcr.manifest import manifest_hash, publish_manifest, root_to_json
    from flpcr.service.adopt import AdoptionRefused, Adoptions, adopt
    from flpcr.service.chain import SimChain
    from flpcr.service.core import CampaignService, OperatorKey
    from flpcr.service.watcher import MATCH, MISMATCH, Watcher, manifest_lookup

    HAVE_CHAIN = True
except (ImportError, FileNotFoundError):  # pragma: no cover
    HAVE_CHAIN = False

from flpcr import EngineState, FixtureSource, HolderEvent, Kind, run_epoch

POOL, LP = b"\xb0" * 32, b"\x1b" * 32
WINDOW = 160


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestAdopt(unittest.TestCase):
    def setUp(self):
        sk = SecretKey.from_seed(bytes([7]) * 32).derive_synthetic()
        self.op = OperatorKey(sk)
        w = self.w = SimWorld(engine_ph=self.op.puzzle_hash)
        w.wallets[self.op.puzzle_hash] = types.SimpleNamespace(sk=sk, pk=sk.public_key(), puzzle_hash=self.op.puzzle_hash)
        w.sim.new_coin(self.op.puzzle_hash, 10**13)
        w.advance_to(w.h + 3)
        self.alice, self.bob = w.keys.ph("alice"), w.keys.ph("bob")
        # The chain's truth: Alice 3, Bob 1. The lost crawl never saw Bob's coin.
        self.fixed = FixtureSource(lp_assets={POOL: LP}, events={LP: [HolderEvent(0, self.alice, 3), HolderEvent(0, self.bob, 1)]})
        self.lost = FixtureSource(lp_assets={POOL: LP}, events={LP: [HolderEvent(0, self.alice, 3)]})
        start = w.h + HEIGHT_WINDOW + 2
        self.c = w.campaign("creator", 1_000_000, start, start + 60, Kind.LP_HOLD, POOL, claim_window=WINDOW)
        w.create(self.c, "creator")
        self.manifests = pathlib.Path(tempfile.mkdtemp())
        self.engine = EngineState(w.launcher_id, height=self.c.start)

    def post(self, src, end, activate=True):
        """The old operator posts [engine height, end) from `src`, committing its manifest."""
        w = self.w
        w.advance_to(max(w.h, end + 1))
        self.engine, root = run_epoch(self.engine, [self.c], src, end)
        publish_manifest(self.manifests, root)
        w.push([w.d.post_root(w.h, root.root_id, root.start, root.end, root.root, sorted(root.totals.items()),
                              manifest_hash=manifest_hash(root))])
        if activate:
            w.advance_to(w.state().pending.activates_at + 1)
        return root

    def service(self, adopt="", src=None, **kw):
        adoptions = Adoptions.parse(adopt.format(lid=self.w.launcher_id.hex()), kw.pop("lookups", ()))
        svc = CampaignService(SimChain(self.w.sim), self.w.launcher_id, "testnet11", lambda cs: src or self.fixed,
                              operator=self.op, every=10, manifests_dir=self.manifests, adoptions=adoptions, **kw)
        svc.boot()
        return svc

    def test_without_adoption_proofs_stop_at_the_lost_root(self):
        self.post(self.lost, self.c.start + 10)
        svc = self.service()
        self.assertIn("root 1", svc.s.mismatch)
        self.assertEqual(svc.s.roots, {})
        self.assertEqual(svc.s.adopted, {})

    def test_named_roots_are_adopted_and_the_next_root_is_rebuilt(self):
        r1 = self.post(self.lost, self.c.start + 10)
        r2 = self.post(self.lost, self.c.start + 20)
        svc = self.service("{lid}:1-2")
        self.assertIsNone(svc.s.mismatch)
        self.assertEqual(sorted(svc.s.adopted), [1, 2])
        self.assertIn("manifest_hash", svc.s.adopted[1])  # why the rebuild disagreed, kept
        self.assertEqual([svc.s.roots[1].root, svc.s.roots[2].root], [r1.root, r2.root])
        self.assertEqual(svc.status()["adopted_roots"].keys(), {"1", "2"})
        # The adopted roots pay what they paid: Bob nothing.
        self.assertIsNone(svc.s.roots[2].claim_for(self.c.id, self.bob))
        self.assertEqual(svc.s.engine.accrued[self.c.id][self.alice], r2.claim_for(self.c.id, self.alice).cumulative)

        # What root 2 paid Alice past her share, Bob is owed: the engine carries both.
        owed = svc.status()["catch_up"][self.c.id.hex()]
        self.assertGreater(owed[self.bob.hex()], 0)
        self.assertAlmostEqual(owed[self.alice.hex()], -owed[self.bob.hex()], delta=1)

        # The operator's next root comes from the fixed crawl, and settles that from Alice's new
        # credit: root 3's window outweighs the debt, so root 3 pays both exactly the fixed crawl's.
        self.w.d = svc.d
        self.w.advance_to(self.c.start + 32)
        self.assertEqual(svc.operator_step(wait=5, poll=0)["root_id"], 3)
        r3 = svc.s.roots[3]
        exact, _ = run_epoch(EngineState(self.w.launcher_id, height=self.c.start), [self.c], self.fixed, r3.end)
        for ph in (self.alice, self.bob):
            self.assertEqual(r3.claim_for(self.c.id, ph).cumulative, int(exact.accrued[self.c.id][ph]))
        self.assertEqual(svc.s.engine.owed, {})
        self.assertGreaterEqual(r3.claim_for(self.c.id, self.alice).cumulative, r2.claim_for(self.c.id, self.alice).cumulative)

        # The watcher, given the same names, replays pending root 3 over the adopted ones: MATCH. One
        # without them lists roots 1 and 2 as earlier mismatches; root 3, settled to the fixed
        # crawl's exact cumulatives, it replays as the chain has it.
        named = Watcher(SimChain(self.w.sim), self.w.launcher_id, lambda cs: self.fixed,
                        manifests=manifest_lookup(str(self.manifests)), puzzles_factory=lambda: self.w.puzzles,
                        adoptions=Adoptions.parse(f"{self.w.launcher_id.hex()}:1-2"))
        report = named.check()
        self.assertEqual((report.root_id, report.status), (3, MATCH), report.reasons)
        self.assertEqual(report.earlier, [])
        unnamed = Watcher(SimChain(self.w.sim), self.w.launcher_id, lambda cs: self.fixed,
                          manifests=manifest_lookup(str(self.manifests)), puzzles_factory=lambda: self.w.puzzles)
        report = unnamed.check()
        self.assertEqual(report.status, MATCH)
        self.assertEqual([e["root_id"] for e in report.earlier], [1, 2])

        # A fresh host with the same names rebuilds root 3 in full; one without them stops at root 1.
        self.w.advance_to(self.w.state().pending.activates_at + 1)
        again = self.service("{lid}:1-2")
        self.assertIsNone(again.s.mismatch)
        self.assertEqual(sorted(again.s.roots), [1, 2, 3])
        self.assertEqual(sorted(again.s.adopted), [1, 2])
        self.assertEqual(again.s.roots[3].root, r3.root)
        self.assertIn("root 1", self.service().s.mismatch)

    def test_only_the_named_roots(self):
        self.post(self.lost, self.c.start + 10)
        self.post(self.lost, self.c.start + 20)
        svc = self.service("{lid}:1")
        self.assertEqual(sorted(svc.s.adopted), [1])
        self.assertIn("root 2", svc.s.mismatch)
        self.assertEqual(sorted(svc.s.roots), [1])

    def test_a_named_root_that_rebuilds_is_rebuilt(self):
        self.post(self.fixed, self.c.start + 10)
        svc = self.service("{lid}:1-5")
        self.assertIsNone(svc.s.mismatch)
        self.assertEqual(svc.s.adopted, {})
        self.assertEqual(sorted(svc.s.roots), [1])

    def test_a_pending_root_is_vetoed_never_adopted(self):
        self.post(self.lost, self.c.start + 10, activate=False)
        svc = self.service("{lid}:1")
        self.assertIn("still pending", svc.s.mismatch)
        self.assertEqual(svc.s.roots, {})

    def test_the_watcher_never_adopts_the_root_it_checks(self):
        self.post(self.lost, self.c.start + 10, activate=False)
        watcher = Watcher(SimChain(self.w.sim), self.w.launcher_id, lambda cs: self.fixed,
                          manifests=manifest_lookup(str(self.manifests)), puzzles_factory=lambda: self.w.puzzles,
                          adoptions=Adoptions.parse(f"{self.w.launcher_id.hex()}:1"))
        self.assertEqual(watcher.check().status, MISMATCH)

    def test_a_manifest_that_is_not_the_committed_one_is_refused(self):
        root = self.post(self.lost, self.c.start + 10)
        forged = root_to_json(root)
        forged["claims"][0]["cumulative"] -= 1
        forged["totals"][self.c.id.hex()] -= 1
        svc = self.service("{lid}:1", lookups=[lambda lid: (lambda rid, h: forged)])
        self.assertIn("cannot be adopted", svc.s.mismatch)
        self.assertEqual(svc.s.roots, {})

    def test_no_manifest_no_adoption(self):
        root = self.post(self.lost, self.c.start + 10)
        (self.manifests / f"{manifest_hash(root).hex()}.json").unlink()
        svc = self.service("{lid}:1")
        self.assertIn("no manifest", svc.s.mismatch)

    def test_a_lookup_that_fails_falls_through_to_the_next(self):
        root = self.post(self.lost, self.c.start + 10)
        path = self.manifests / f"{manifest_hash(root).hex()}.json"
        data = json.loads(path.read_text())
        path.unlink()

        def down(rid, h):
            raise OSError("unreachable")

        svc = self.service("{lid}:1", lookups=[lambda lid: down, lambda lid: (lambda rid, h: data)])
        self.assertIsNone(svc.s.mismatch)
        self.assertEqual(sorted(svc.s.adopted), [1])
        self.assertTrue(path.is_file())  # and the service publishes it again


class TestAdoptChecks(unittest.TestCase):
    """`adopt` itself, on engine roots: each check refuses on its own."""

    def setUp(self):
        from flpcr.model import Campaign
        self.dist = b"\xd1" * 32
        self.alice, self.bob = b"\xa1" * 32, b"\xb2" * 32
        self.c = Campaign(self.dist, b"\xc0" * 32, bytes(32), 1_030_928, 100, 200, Kind.LP_HOLD, POOL)
        self.src = FixtureSource(lp_assets={POOL: LP}, events={LP: [HolderEvent(0, self.alice, 3), HolderEvent(0, self.bob, 1)]})
        self.state, self.root = run_epoch(EngineState(self.dist, height=100), [self.c], self.src, 150)

    def posted(self, root):
        return {"root": root.root.hex(), "start": root.start, "end": root.end,
                "totals": {k.hex(): v for k, v in sorted(root.totals.items())}, "manifest_hash": manifest_hash(root).hex()}

    def test_the_engines_own_root_is_adopted_as_rebuilt(self):
        engine, root = adopt(EngineState(self.dist, height=100), "1", self.posted(self.root), root_to_json(self.root), [self.c])
        self.assertEqual(root.root, self.root.root)
        self.assertEqual(root.claims, self.root.claims)
        self.assertEqual({ph: int(x) for ph, x in engine.accrued[self.c.id].items()},
                         {ph: int(x) for ph, x in self.state.accrued[self.c.id].items()})
        self.assertEqual((engine.root_id, engine.height), (1, 150))

    def test_an_omitted_holder_restarts_from_zero_in_revision_2(self):
        """Alice was owed half a mojo and the root leaves her out: revision 2 moves the half to
        `owed`, so accruals sum to the root's total; revision 1 keeps it (its adopted roots stand)."""
        half = Fraction(1, 2)
        for revision in (1, 2):
            with self.subTest(revision):
                c = replace(self.c, revision=revision)
                src = FixtureSource(lp_assets={POOL: LP}, events={LP: [HolderEvent(0, self.bob, 1)]})
                before = EngineState(self.dist, height=100, accrued={c.id: {self.alice: half}})
                _, wrong = run_epoch(EngineState(self.dist, height=100), [c], src, 150)
                rebuilt = EngineState(self.dist, root_id=1, height=150,
                                      accrued={c.id: {self.alice: half, self.bob: Fraction(wrong.totals[c.id])}})
                engine, _ = adopt(before, "1", self.posted(wrong), root_to_json(wrong), [c], rebuilt)
                got, owed = engine.accrued[c.id], engine.owed.get(c.id, {})
                self.assertEqual(got.get(self.alice, 0) + owed.get(self.alice, 0), half)
                self.assertEqual(sum(got.values()), wrong.totals[c.id] + (half if revision == 1 else 0))
                self.assertEqual(owed, {} if revision == 1 else {self.alice: half})

    def test_kept_fractions_would_pass_the_schedule(self):
        """Owner, 2026-12-23: amounts always round down, and what is left over goes back to the creator. Alice and
        Carol are owed half a mojo each when a wrong root leaves them out, then share an odd emission: had both
        kept their half (as revision 1 does), the next total would be a mojo over what the campaign has emitted."""
        carol, half = b"\xc7" * 32, Fraction(1, 2)
        for revision in (1, 2):
            with self.subTest(revision):
                c = replace(self.c, revision=revision, amount=1_030_999)
                end = next(h for h in range(151, c.end) if (c.emittable(h) - c.emittable(150)) % 2)
                bob = FixtureSource(lp_assets={POOL: LP}, events={LP: [HolderEvent(0, self.bob, 1)]})
                _, wrong = run_epoch(EngineState(self.dist, height=100), [c], bob, 150)
                owed = {self.alice: half, carol: half}
                before = EngineState(self.dist, height=100, accrued={c.id: dict(owed)})
                rebuilt = EngineState(self.dist, root_id=1, height=150,
                                      accrued={c.id: {**owed, self.bob: Fraction(wrong.totals[c.id])}})
                engine, _ = adopt(before, "1", self.posted(wrong), root_to_json(wrong), [c], rebuilt)
                both = FixtureSource(lp_assets={POOL: LP}, events={LP: [HolderEvent(0, self.alice, 1), HolderEvent(0, carol, 1)]})
                if revision == 1:
                    with self.assertRaisesRegex(AssertionError, "over the schedule"):
                        run_epoch(engine, [c], both, end)
                    continue
                _, after = run_epoch(engine, [c], both, end)
                emitted = c.emittable(end)
                self.assertLessEqual(after.totals[c.id], emitted)
                self.assertLess(emitted - after.totals[c.id], 3, "under a mojo a holder is left over")
                paid = {x.puzzle_hash: x.cumulative for x in after.claims}
                self.assertEqual(paid[self.alice], (emitted - c.emittable(150)) // 2, "rounded down")

    def test_refusals(self):
        fresh = EngineState(self.dist, height=100)
        manifest, posted = root_to_json(self.root), self.posted(self.root)
        cases = {
            "the chain committed no manifest": (fresh, dict(posted, manifest_hash=bytes(32).hex()), manifest, [self.c]),
            "not the one the chain committed": (fresh, dict(posted, manifest_hash="ab" * 32), manifest, [self.c]),
            "do not make the root on chain": (fresh, dict(posted, root="cd" * 32), manifest, [self.c]),
            "window": (EngineState(self.dist, height=99), posted, manifest, [self.c]),
            "not the chain's": (fresh, dict(posted, totals={self.c.id.hex(): 1}), manifest, [self.c]),
            "does not cover": (fresh, posted, manifest, []),
            "the engine is at root 1": (EngineState(self.dist, root_id=1, height=100), posted, manifest, [self.c]),
            "another distributor's": (EngineState(b"\xd2" * 32, height=100), posted, manifest, [self.c]),
            "paid less than the root before": (EngineState(self.dist, height=100, accrued={self.c.id: {self.bob: Fraction(10**9)}}),
                                               posted, manifest, [self.c]),
            "does not parse": (fresh, posted, {"claims": [{}]}, [self.c]),
            # Past what the chain's post_root leaf lets through: checked here all the same.
            "over its schedule": (fresh, posted, manifest, [types.SimpleNamespace(id=self.c.id, end=self.c.end, revision=1, params=self.c.params, emittable=lambda h: 0)]),
            "link log rewrites": (EngineState(self.dist, height=100, link_count=1), posted, manifest, [self.c]),
            "not the engine's rows": (fresh, posted, dict(manifest, claims=manifest["claims"][::-1]), [self.c]),
            "a holder twice": (fresh, posted, dict(manifest, claims=manifest["claims"][:1] * 2), [self.c]),
        }
        for why, (state, p, m, covered) in cases.items():
            with self.subTest(why):
                with self.assertRaises(AdoptionRefused) as e:
                    adopt(state, "1", p, m, covered)
                self.assertIn(why, str(e.exception))

    def test_a_tampered_proof_is_refused(self):
        m = root_to_json(self.root)
        m["claims"][0]["proof"]["path"] ^= 1
        with self.assertRaises(AdoptionRefused) as e:
            adopt(EngineState(self.dist, height=100), "1", self.posted(self.root), m, [self.c])
        self.assertIn("proofs", str(e.exception))

    def test_names(self):
        a = Adoptions.parse("aa" * 32 + ":112-171, " + "bb" * 32 + ":3")
        self.assertTrue(a.names(b"\xaa" * 32, 112) and a.names(b"\xaa" * 32, 171) and a.names(b"\xbb" * 32, 3))
        self.assertFalse(a.names(b"\xaa" * 32, 111) or a.names(b"\xaa" * 32, 172) or a.names(b"\xbb" * 32, 4))
        self.assertFalse(Adoptions.parse("").names(b"\xaa" * 32, 1))
        for bad in ("aa" * 32, "aa:1", "aa" * 32 + ":5-3", "aa" * 32 + ":0", "aa" * 32 + ":x"):
            with self.subTest(bad), self.assertRaises(ValueError):
                Adoptions.parse(bad)


if __name__ == "__main__":
    unittest.main()

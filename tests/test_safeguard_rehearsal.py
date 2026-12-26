"""The safeguards end to end, as the testnet run drives them: a wrong root is caught by the
watcher, vetoed by the guardian lock, disputed and settled by both locks, and what holders leave is
reclaimed by the admin lock. The service holds no key; the locks' halves come from `lock_action`;
the deploy script's record is brought in line with the chain after each spend it did not make."""

import json
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))

try:
    from chia_wallet_sdk import Signature

    import deploy_testnet as dep
    from flpcr.chain.driver import HEIGHT_WINDOW
    from flpcr.chain.resync import resync
    from flpcr.chain.sim import SimWorld
    from flpcr.service.chain import SimChain
    from flpcr.service.core import CampaignService
    from flpcr.service.watcher import MATCH, MISMATCH, Watcher, manifest_lookup
    from test_guardian_gate import coin_spends

    HAVE = True
except (ImportError, FileNotFoundError, SystemExit):  # pragma: no cover - needs sage_rpc and the SDK
    HAVE = False

from flpcr import EngineState, FixtureSource, HolderEvent, Kind, run_epoch
from flpcr.manifest import manifest_hash, publish_manifest, state_from_json, state_to_json

POOL, LP = b"\xb0" * 32, b"\x1b" * 32
DISPUTE, WINDOW = 64, 384  # the run's own clocks


@unittest.skipUnless(HAVE, "deploy_testnet or the SDK missing")
class TestSafeguardRehearsal(unittest.TestCase):
    def setUp(self):
        w = self.w = SimWorld(dispute_blocks=DISPUTE, rotate_delay=DISPUTE + 16, reclaim_grace=WINDOW)
        w.advance_to(w.h + 3)
        self.alice, self.bob, self.mallory = (w.keys.ph(x) for x in ("alice", "bob", "mallory"))
        held = [HolderEvent(0, self.alice, 3), HolderEvent(0, self.bob, 1)]
        self.real = FixtureSource(lp_assets={POOL: LP}, events={LP: held})
        self.made_up = FixtureSource(lp_assets={POOL: LP}, events={LP: [HolderEvent(0, self.mallory, 5), held[1]]})
        start = w.h + HEIGHT_WINDOW + 8
        self.c = w.campaign("creator", 1_000_000_000, start, start + 64, Kind.LP_HOLD, POOL, claim_window=WINDOW)
        w.create(self.c, "creator")
        self.manifests = pathlib.Path(tempfile.mkdtemp())
        self.svc = CampaignService(SimChain(w.sim), w.launcher_id, "testnet11", lambda cs: self.real,
                                   manifests_dir=self.manifests)
        self.svc.boot()
        self.record = {"roots": {}}

    # --- what the script does ---------------------------------------------------------------------

    def post(self, source, end):
        """`cmd_post`: the next root from `source`, from the record's own engine."""
        w = self.w
        w.advance_to(end + 1)
        r = self.record
        before = r.get("engine")
        engine = state_from_json(before) if before else EngineState(w.launcher_id, height=self.c.start)
        engine, root = run_epoch(engine, [self.c], source, end)
        publish_manifest(self.manifests, root)
        h = w.h
        w.push([w.d.post_root(h, root.root_id, root.start, root.end, root.root, sorted(root.totals.items()),
                              manifest_hash=manifest_hash(root))])
        r["engine"] = json.loads(json.dumps(state_to_json(engine)))
        r["roots"][str(root.root_id)] = {
            "root": root.root.hex(), "start": root.start, "end": root.end, "engine_before": before,
            "totals": {k.hex(): v for k, v in root.totals.items()},
            "claims": [{"campaign": x.campaign_id.hex(), "puzzle_hash": x.puzzle_hash.hex(), "cumulative": x.cumulative}
                       for x in root.claims],
            "activates_at": h + HEIGHT_WINDOW + DISPUTE}
        return root

    def resync(self):
        """`cmd_resync --write`, from the chain alone."""
        got = resync(self.w.sim, self.w.puzzles, self.w.launcher_id)
        self.w.d = got.distributor
        return dep.reconcile_roots(self.record, got.distributor, got.roots)

    # --- the watcher and the locks ----------------------------------------------------------------

    def verdict(self, **kw):
        return Watcher(SimChain(self.w.sim), self.w.launcher_id, lambda cs: self.real, puzzles_factory=lambda: self.w.puzzles,
                       manifests=manifest_lookup(str(self.manifests)), **kw).check()

    def lock(self, action, who, **kw):
        """A lock's action: the keyless service builds its half, which lands beside the lock's message."""
        w = self.w
        half = self.svc.lock_action(action, w.keys.ph(who), hold=True, **kw)
        op, mode, message, coin = half["condition"]
        lock = w.sim.new_coin(w.keys.ph(who), 1)
        spend = w.keys.spend(lock, who, [[op, mode, bytes.fromhex(message[2:]), bytes.fromhex(coin[2:])]])
        self.svc.chain.push(coin_spends(half["spends"]) + [spend], Signature.infinity())
        self.assertTrue(self.svc.follow())
        return self.resync()

    def activate(self):
        self.w.advance_to(self.w.d.chain_state.pending.activates_at)

    def test_the_whole_run(self):
        w, c = self.w, self.c
        self.assertIsNone(self.svc.operator)

        # Test 1: made-up holders. The chain takes the root; the watcher names who differs.
        wrong = self.post(self.made_up, c.start + 16)
        r = self.verdict()
        self.assertEqual(r.status, MISMATCH, r.to_json())
        self.assertTrue(r.should_alert)
        self.assertIn(self.mallory.hex(), json.dumps(r.to_json()))
        self.assertGreater(r.blocks_remaining, 0)
        self.svc.follow()  # the service answers although it cannot rebuild the pending root
        self.assertEqual(self.svc.status()["pending"]["root_id"], 1)

        # Test 2: the guardian lock vetoes it; nothing can be claimed from it, ever.
        self.assertEqual(self.lock("veto", "guardian", root_id=1), ["root 1 was dropped on chain"])
        self.assertIsNone(w.d.chain_state.pending)
        self.assertNotIn("1", self.record["roots"])
        self.assertNotIn("engine", self.record)
        w.advance_to(w.h + HEIGHT_WINDOW + DISPUTE + 1)
        with self.assertRaises(Exception):
            w.claim(wrong, c.id, "mallory")
        self.post(self.real, c.start + 16)
        self.assertEqual(self.verdict().status, MATCH)
        self.assertEqual(self.resync(), [])
        self.activate()

        # Test 3a: a wrong root 2, disputed with the watcher's own spend; the guardian upholds.
        self.post(self.made_up, c.start + 32)
        w.sim.new_coin(w.keys.ph("disputer"), w.cfg.dispute_bond + 1)
        r = self.verdict(role="disputer", disputer_ph=w.keys.ph("disputer"))
        self.assertEqual(r.status, MISMATCH)
        self.assertIsNotNone(r.remedy)
        spends = list(r.remedy.prepared.spends)  # what the watcher prepared, not this test's own builder
        for m in r.remedy.prepared.messages:
            spends.extend(w.send(m.sender, m.message, m.mode))
        for ph, amount, memo in r.remedy.prepared.creations:
            spends.extend(w.create_from(r.remedy.disputer_coin, ph, amount, memo, r.remedy.prepared.concurrent))
        w.sim.spend_coins(spends, [])
        self.svc.follow()
        before = w.xch_balance("disputer")
        self.assertEqual(self.lock("resolve", "guardian", root_id=2, upheld=1), ["root 2 was dropped on chain"])
        self.assertEqual(w.xch_balance("disputer") - before, w.cfg.dispute_bond)

        # Test 3b: a correct root 2, disputed all the same; the admin rejects, the wait restarts.
        good = self.post(self.real, c.end)
        self.assertEqual((good.root_id, self.verdict().status), (2, MATCH))
        first = w.d.chain_state.pending.activates_at
        w.advance_to(w.h + 5)
        w.dispute(2)
        self.svc.follow()
        before = w.xch_balance("dev")
        changed = self.lock("resolve", "admin", root_id=2, upheld=0)
        self.assertEqual(w.xch_balance("dev") - before, w.cfg.dispute_bond)
        self.assertGreater(w.d.chain_state.pending.activates_at, first)
        self.assertEqual(changed, [f"root 2 activates at {w.d.chain_state.pending.activates_at:,}"])
        self.assertEqual(self.record["roots"]["2"]["activates_at"], w.d.chain_state.pending.activates_at)

        # Test 4: one holder claims; the admin lock returns the rest to the creator, once it may.
        self.activate()
        w.claim(good, c.id, "alice")
        self.svc.follow()
        with self.assertRaises(ValueError):
            self.svc.lock_action("reclaim", w.keys.ph("admin"), campaign_id=c.id)
        w.advance_to(w.d.chain_state.reclaim_opens(c.id, w.cfg.reclaim_grace))
        creator, admin = w.xch_balance("creator"), w.xch_balance("admin")
        self.lock("reclaim", "admin", campaign_id=c.id)
        back = w.xch_balance("creator") - creator
        self.assertEqual(back + good.claim_for(c.id, self.alice).cumulative, c.budget)
        self.assertEqual(w.xch_balance("admin"), admin)
        self.assertEqual(w.d.chain_state.reserve, 0)

    def test_a_record_another_writer_overtook_is_refused(self):
        self.post(self.real, self.c.start + 16)
        self.record["roots"]["1"]["root"] = "ab" * 32
        with self.assertRaisesRegex(SystemExit, "another writer"):
            self.resync()


if __name__ == "__main__":
    unittest.main()

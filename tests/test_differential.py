"""Random scenarios through the reference model and the puzzles side by side.

Each step picks an operation (post a root, claim for some holder, reclaim as
the creator or as the admin; the dev fee is checked at creation) and applies it
to both `flpcr.distributor.Distributor` and the simulator, which share one
Config. Both must pay the same amount or both must refuse.
"""

import copy
import random
import unittest

try:
    from flpcr.chain.sim import SimWorld

    HAVE_CHAIN = True
except (ImportError, FileNotFoundError):  # pragma: no cover
    HAVE_CHAIN = False

from flpcr import Distributor, EngineState, FixtureSource, HolderEvent, Kind, Refused, run_epoch
from flpcr.distributor import HEIGHT_WINDOW

POOL, LP, CAT = b"\xb0" * 32, b"\x1b" * 32, b"\x5c" * 32
HOLDERS = ["h1", "h2", "h3", "h4", "h5"]


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestModelAndChainAgree(unittest.TestCase):
    def run_scenario(self, seed: int, grace=None):
        """`grace`: run revision 2 with this reclaim_grace, with vetoes and disputes mixed in."""
        rng = random.Random(seed)
        # Odd seeds pay rewards in a CAT, even seeds in XCH.
        w = SimWorld(reward_asset=b"\xa5" * 32 if seed % 2 else bytes(32), reclaim_grace=grace)
        k = w.keys
        model = Distributor(w.cfg, w.engine_ph)  # the one Config, as the puzzles are curried with it
        w.advance_to(w.h + 2)
        start = w.h + HEIGHT_WINDOW + 2
        floor = w.cfg.min_claim_window
        campaigns = [
            w.campaign("c1", rng.randint(10**5, 10**7), start, start + rng.randint(30, 60), Kind.LP_HOLD, POOL,
                       claim_window=rng.randint(floor, floor + 24)),
            w.campaign("c2", rng.randint(10**5, 10**7), start + 5, start + rng.randint(40, 70), Kind.CAT_HOLD, CAT,
                       claim_window=rng.randint(floor, floor + 24)),
        ]
        for c, creator in zip(campaigns, ("c1", "c2")):
            model.create(w.h, w.cfg.router_ph, c, c.amount, c.creator)
            w.create(c, creator)
        self.assertEqual(w.balance("dev"), model.dev_fee_paid)  # paid at creation, nothing to collect

        events = {LP: [], CAT: []}
        for asset in (LP, CAT):
            bal = {hd: 0 for hd in HOLDERS}
            for height in sorted(rng.sample(range(0, start + 70), 25)):
                hd = rng.choice(HOLDERS)
                delta = rng.randint(-bal[hd], 500)
                if delta:
                    bal[hd] += delta
                    events[asset].append(HolderEvent(height, k.ph(hd), delta))
        src = FixtureSource(lp_assets={POOL: LP}, events=events)

        engine = EngineState(w.launcher_id, height=start)
        roots = []
        self.stats = {"paid": 0, "refused": 0, "reclaimed": 0, "admin": 0,
                      **({"vetoed": 0, "disputed": 0, "too_early": 0, "late_final": 0, "short": 0, "late_short": 0} if grace else {})}
        last_post = 0
        end_of_all = max(c.end + c.claim_window for c in campaigns) + 20 + (grace + floor if grace else 0)
        # Some scenarios post no root for a while after the campaigns end: a late final root.
        silence = (campaigns[0].end - 5, campaigns[0].end + rng.choice([0, floor, floor + (grace or 0) - 20])) if grace else (0, 0)
        while w.h < end_of_all:
            w.advance_to(w.h + rng.randint(1, 6))
            h = w.h
            live = [c for c in campaigns if c.id in model.campaigns]
            op = rng.random()
            if grace and model.pending is not None and h < model.pending.activates_at and rng.random() < 0.12:
                rid = model.pending.root_id
                engine, back = undo  # the root is revoked: the engine posts the same id again
                if rng.random() < 0.5:
                    model.veto(h, w.cfg.guardian_ph, rid)
                    w.veto(rid)
                    self.stats["vetoed"] += 1
                else:
                    w.dispute(rid)
                    model.dispute_root(h, rid, k.ph("disputer"), w.cfg.dispute_bond, bytes(32))
                    self.stats["disputed"] += 1
                    w.advance_to(w.h + rng.randint(1, 60))
                    upheld = rng.random() < 0.5
                    c = rng.choice(campaigns)
                    if w.state().campaign(c.id):
                        with self.assertRaises(ValueError):
                            w.reclaim(c.id)
                        with self.assertRaises(Refused):
                            model.reclaim(w.h, c.id, c.creator)
                    model.resolve(w.h, w.cfg.guardian_ph, upheld)
                    w.resolve(int(upheld))
                    if not upheld:
                        engine, last_post = back, w.h
                        continue
                roots.pop()
                continue
            if grace and model.pending is None and live and engine.height + 1 < h and rng.random() < 0.3:
                # A root that may stop short of campaigns that ended, tried on both without posting it.
                last, end = model.active, rng.randint(engine.height + 1, h - 1)
                prev = last.totals if last else {}
                totals = {c.id: prev.get(c.id, 0) for c in live if c.id in prev or c.end <= end}
                rid, first = (last.root_id + 1, last.end) if last else (1, engine.height)
                try:
                    copy.deepcopy(model).post_root(h, w.engine_ph, rid, first, end, bytes(32), totals)
                    takes = True
                except Refused:
                    takes = False
                try:
                    w.d.simulate([w.d.post_root(h, rid, first, end, bytes(32), sorted(totals.items())).action])
                    took = True
                except ValueError:
                    took = False
                self.assertEqual(took, takes, f"seed {seed} root to {end} at {h}")
                self.stats["short" if took else "late_short"] += 1
            if silence[0] <= h < silence[1] and op < 0.35:
                continue
            if op < 0.35 and live and h > engine.height and h - last_post >= HEIGHT_WINDOW + w.cfg.dispute_blocks:
                new_engine, root = run_epoch(engine, live, src, h)
                if root is None or root.root is None:  # nothing accrued in this window
                    continue
                model.post_root(h, w.engine_ph, root.root_id, root.start, root.end, root.root, root.totals)
                w.post(root)
                undo, engine, last_post = (engine, new_engine), new_engine, h
                if grace:
                    self.stats["late_final"] += any(root.start < c.end <= root.end and h > c.end + c.claim_window - 40 for c in live)
                roots.append(root)
            elif op < 0.8 and roots:
                c = rng.choice(campaigns)
                hd = rng.choice(HOLDERS)
                root = model.active and next((r for r in roots if r.root_id == model.active.root_id), None)
                if root is None or root.claim_for(c.id, k.ph(hd)) is None:
                    continue
                cl = root.claim_for(c.id, k.ph(hd))
                try:
                    expected = model.claim(h, c.id, k.ph(hd), cl.cumulative, cl.proof, k.ph(hd))[1]
                except Refused:
                    expected = None
                try:
                    got = w.claim(root, c.id, hd)
                except ValueError:  # a refusal; any other error is a bug
                    got = None
                self.assertEqual(got, expected, f"seed {seed} claim {hd} at {h}")
                self.stats["paid" if got else "refused"] += 1
            else:
                c = rng.choice(campaigns)
                admin = rng.random() < 0.3
                opens = w.state().reclaim_opens(c.id, grace) if w.state().campaign(c.id) else None
                try:
                    if admin:
                        expected = model.reclaim(h, c.id, w.cfg.admin_ph, as_admin=True)[1]
                    else:
                        expected = model.reclaim(h, c.id, c.creator)[1]
                except Refused:
                    expected = None
                try:
                    got = w.reclaim(c.id, admin=admin) if w.state().campaign(c.id) else None
                except ValueError:  # a refusal; any other error is a bug
                    got = None
                self.assertEqual(got, expected, f"seed {seed} reclaim (admin={admin}) at {h}")
                if grace and got is None and opens is not None:
                    self.stats["too_early"] += 1
                if opens is not None:  # what the service tells a creator is what the leaf does
                    self.assertEqual(h >= opens, got is not None, f"seed {seed}: reclaim_opens says {opens}, at {h}")
                self.stats["reclaimed"] += got is not None
                self.stats["admin"] += admin and got is not None
            st = w.state()
            self.assertEqual(st.reserve, model.reserve)
            self.assertEqual(w.reserve_on_chain(), model.reserve)
            model.check_invariant()
        return len(roots)

    def test_random_scenarios(self):
        totals = {"roots": 0, "paid": 0, "refused": 0, "reclaimed": 0, "admin": 0}
        for seed in range(12):
            totals["roots"] += self.run_scenario(seed)
            for key, n in self.stats.items():
                totals[key] += n
        # The scenarios must actually exercise every path, both ways.
        for key, n in totals.items():
            self.assertGreater(n, 0, f"no {key} in any scenario: {totals}")
        print(totals)

    def test_random_scenarios_V2(self):
        totals: dict = {"roots": 0}
        for seed in range(24):
            totals["roots"] += self.run_scenario(seed, grace=180)
            for key, n in self.stats.items():
                totals[key] = totals.get(key, 0) + n
        for key, n in totals.items():
            self.assertGreater(n, 0, f"no {key} in any scenario: {totals}")
        print(totals)


if __name__ == "__main__":
    unittest.main()

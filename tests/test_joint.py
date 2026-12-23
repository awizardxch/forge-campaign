"""Joint claims on the simulator (owner, 2026-11-29: "the top claim button should claim both rewards
in 1 transaction"): one holder's rewards from two distributors, paid in one bundle, and every
refusal a claim request gets on its own still applies."""

import unittest

from test_fleet import ASSET_A, ASSET_B, EXTRA, HAVE_CHAIN, FleetWorld

if HAVE_CHAIN:
    from chia_wallet_sdk import Clvm, Signature, cat_puzzle_hash

    from flpcr.chain.signer import KeySigner
    from flpcr.chain.values import to_program
    from flpcr.service.chain import PushRefused, bundle_json
    from flpcr.service.sequencer import FEE_PER_CLAIM


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestJointClaims(unittest.TestCase):
    def setUp(self):
        fx = self.fx = FleetWorld()
        qa, _ = fx.launch(fx.creator(), ASSET_A)
        qb, _ = fx.launch(fx.creator(), ASSET_B)
        self.la, self.lb = fx.fleet.canonical(ASSET_A), fx.fleet.canonical(ASSET_B)
        self.qa, self.qb = qa, qb
        fx.w.advance_to(max(qa["fields"]["end"], qb["fields"]["end"]) + 1)
        fx.fleet.step(discover=False, log=lambda m: None)  # each distributor posts its root
        last = max(fx.fleet.get(lid).service.status()["pending"]["activates_at"] for lid in (self.la, self.lb))
        fx.w.advance_to(last + 1)

    def leaf(self, lid, q):
        return next(x for x in self.fx.fleet.get(lid).service.claimable(self.fx.alice.puzzle_hash)["claims"]
                    if x["campaign"] == q["campaign"])

    def fee_spend(self, fee):
        fx = self.fx
        funder = fx.w.sim.bls(0)
        coin = fx.w.sim.new_coin(funder.puzzle_hash, 10**11)
        clvm = Clvm()
        clvm.spend_standard_coin(coin, funder.pk, clvm.delegated_spend([to_program(clvm, [51, funder.puzzle_hash, coin.amount - fee])]))
        spends = list(clvm.coin_spends())
        return spends, KeySigner([funder.sk], EXTRA).sign(spends)

    def body(self, fee=2 * FEE_PER_CLAIM, sign=("a", "b"), parts=None):
        fx = self.fx
        la_leaf, lb_leaf = self.leaf(self.la, self.qa), self.leaf(self.lb, self.qb)
        spends, fee_sig = self.fee_spend(fee)
        sigs = [fee_sig]
        self.fee_sig, self.leaf_a = fee_sig, la_leaf
        if "a" in sign:
            sigs.append(fx.alice.sk.sign(bytes.fromhex(la_leaf["leaf"])))
        if "b" in sign:
            sigs.append(fx.alice.sk.sign(bytes.fromhex(lb_leaf["leaf"])))
        claim = lambda q: {"campaign": q["campaign"], "puzzle_hash": fx.alice.puzzle_hash.hex(),  # noqa: E731
                           "public_key": fx.alice.pk.to_bytes().hex()}
        body = bundle_json(spends, Signature.infinity())
        return {"parts": parts if parts is not None else [{"distributor": self.la.hex(), "claims": [claim(self.qa)]},
                                                          {"distributor": self.lb.hex(), "claims": [claim(self.qb)]}],
                "signature": Signature.aggregate(sigs).to_bytes().hex(),
                "spend_bundle": {"coin_spends": body["coin_spends"], "aggregated_signature": ""}}

    def paid(self, asset):
        fx = self.fx
        return sum(c.amount for c in fx.w.sim.unspent_coins(cat_puzzle_hash(asset, fx.alice.puzzle_hash), False))

    def test_both_rewards_in_one_bundle(self):
        fx = self.fx
        owed_a, owed_b = self.leaf(self.la, self.qa)["claimable"], self.leaf(self.lb, self.qb)["claimable"]
        self.assertGreater(owed_a, 0)
        self.assertGreater(owed_b, 0)
        height = fx.w.sim.height()
        out = fx.fleet.joint.submit(self.body(), run=False)
        self.assertEqual((out["claims"], out["parts"]), (2, 2))
        p = fx.fleet.joint.queue[out["request"]]
        done = fx.fleet.joint.run(p)
        self.assertTrue(done["pushed"], done)
        self.assertEqual(fx.fleet.joint.status_of(p.id)["status"], "confirmed")
        self.assertEqual((self.paid(ASSET_A), self.paid(ASSET_B)), (owed_a, owed_b), "both rewards paid")
        self.assertEqual(fx.w.sim.height(), height + 1, "in ONE block: one bundle")
        for lid, q in ((self.la, self.qa), (self.lb, self.qb)):
            self.assertEqual(self.leaf(lid, q)["claimable"], 0, "each distributor took in its own batch")

    def test_as_many_distributors_as_claims(self):
        """Owner, 2026-12-22: Claim all over nine distributors was refused at a limit of 8. Only the
        claims bound a joint claim now, and the terms say how many distributors it takes."""
        from flpcr.service.joint import MAX_PARTS
        from flpcr.service.sequencer import CLAIM_COST, MAX_REQUEST_CLAIMS
        fx = self.fx
        self.assertEqual(fx.fleet.get(self.la).sequencer.terms()["max_joint_parts"], MAX_PARTS)
        self.assertLessEqual(max(MAX_PARTS, MAX_REQUEST_CLAIMS) * CLAIM_COST, 5_500_000_000, "one mempool transaction")
        part = lambda i: {"distributor": i.to_bytes(32, "big").hex(), "claims": [{}]}  # noqa: E731
        with self.assertRaisesRegex(ValueError, "hosts no distributor"):  # past the count, refused for what it names
            fx.fleet.joint.submit(self.body(parts=[part(i) for i in range(MAX_PARTS)]), run=False)
        with self.assertRaisesRegex(ValueError, f"1 to {MAX_PARTS} parts"):
            fx.fleet.joint.submit(self.body(parts=[part(i) for i in range(MAX_PARTS + 1)]), run=False)

    def test_a_claim_waiting_for_a_distributor_says_so(self):
        """Owner, 2026-12-18: a claim showed only "waiting for a block" for 15 minutes. One queued
        behind another transaction on its distributor now says it is waiting its turn, then lands."""
        import threading
        fx = self.fx
        out = fx.fleet.joint.submit(self.body(), run=False)
        p = fx.fleet.joint.queue[out["request"]]
        held = fx.fleet.get(self.lb).service.write_lock
        taken, release = threading.Event(), threading.Event()

        def hold():  # another builder's confirmation wait, on a thread of its own (the lock is re-entrant)
            with held:
                taken.set()
                release.wait(10)
        other = threading.Thread(target=hold)
        other.start()
        self.assertTrue(taken.wait(10))
        done = {}
        runner = threading.Thread(target=lambda: done.update(fx.fleet.joint.run(p)))
        runner.start()
        for _ in range(200):
            if p.detail:
                break
            runner.join(0.01)
        self.assertIn("waiting its turn", fx.fleet.joint.status_of(p.id)["detail"] or "")
        self.assertEqual(fx.fleet.joint.status_of(p.id)["status"], "queued")
        release.set()
        other.join(10)
        runner.join(10)
        self.assertTrue(done.get("pushed"), done)
        self.assertEqual(fx.fleet.joint.status_of(p.id)["status"], "confirmed")

    def test_every_leaf_must_be_signed(self):
        with self.assertRaisesRegex(ValueError, "does not verify over every part"):
            self.fx.fleet.joint.submit(self.body(sign=("a",)), run=False)

    def test_the_fee_covers_every_claim(self):
        with self.assertRaisesRegex(ValueError, "2 claim\\(s\\) need"):
            self.fx.fleet.joint.submit(self.body(fee=FEE_PER_CLAIM), run=False)

    def test_a_fee_under_the_floor_for_the_bundles_real_cost_is_refused_unpushed(self):
        """Whatever the mempool's fill: the distributors would wait on a bundle no block takes."""
        fx = self.fx
        for lid in (self.la, self.lb):
            fx.fleet.get(lid).sequencer.fee_per_claim = 1
        p = fx.fleet.joint.queue[fx.fleet.joint.submit(self.body(fee=100_000_000), run=False)["request"]]
        pushed, chain = [], fx.fleet.get(self.la).service.chain
        real = chain.push

        def watch(*a):
            pushed.append(a)
            raise PushRefused("pushed under the floor")

        chain.push = watch
        try:
            self.assertFalse(fx.fleet.joint.run(p)["pushed"])
        finally:
            chain.push = real
        self.assertEqual((pushed, p.status), ([], "refused"))
        self.assertIn("under the network's floor", p.detail)

    def test_a_distributor_appears_once(self):
        fx = self.fx
        part = {"distributor": self.la.hex(), "claims": [{"campaign": self.qa["campaign"], "puzzle_hash": fx.alice.puzzle_hash.hex(),
                                                          "public_key": fx.alice.pk.to_bytes().hex()}]}
        with self.assertRaisesRegex(ValueError, "appears twice"):
            fx.fleet.joint.submit(self.body(parts=[part, part]), run=False)

    def test_its_coin_pays_for_nothing_else_until_it_settles(self):
        fx = self.fx
        body = self.body()
        fx.fleet.joint.submit(body, run=False)
        sig = Signature.aggregate([self.fee_sig, fx.alice.sk.sign(bytes.fromhex(self.leaf_a["leaf"]))])
        single = {"claims": [body["parts"][0]["claims"][0]], "signature": sig.to_bytes().hex(),
                  "spend_bundle": body["spend_bundle"]}
        with self.assertRaisesRegex(ValueError, "already pays for another queued request"):
            fx.fleet.get(self.la).sequencer.submit(single)

    def test_each_part_pays_its_root_fee_to_its_operator(self):
        fx = self.fx
        seqs = [fx.fleet.get(lid).sequencer for lid in (self.la, self.lb)]
        to = {s.root_fee_to() for s in seqs}
        self.assertEqual(len(to), 1, "one host operator posts both distributors' roots")
        for s in seqs:
            s.root_fee = 1000
        with self.assertRaisesRegex(ValueError, "root fee of 2,000 mojos"):
            fx.fleet.joint.submit(self.body(), run=False)

    def test_a_claim_already_paid_is_refused(self):
        fx = self.fx
        out = fx.fleet.joint.submit(self.body(), run=False)
        fx.fleet.joint.run(fx.fleet.joint.queue[out["request"]])
        with self.assertRaisesRegex(ValueError, "nothing to claim"):
            fx.fleet.joint.submit(self.body(), run=False)

    def test_http_route(self):
        import json
        import threading
        import urllib.error
        import urllib.request

        from flpcr.service.http import PostLimit, serve
        fx = self.fx
        server = serve(None, 0, fleet=fx.fleet, post_limit=PostLimit(1000))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def call(path, body=None):
            req = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"}, method="GET" if body is None else "POST")
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())
        try:
            code, out = call("/api/v1/claims/joint", self.body(sign=("a",)))
            self.assertEqual(code, 400)
            self.assertIn("does not verify", out["error"])
            self.assertEqual(call("/api/v1/claims/joint/nope")[0], 404)
            code, out = call("/api/v1/claims/joint", self.body())
            self.assertEqual((code, out["claims"]), (202, 2))
        finally:
            server.shutdown()


if __name__ == "__main__":
    unittest.main()

"""One claim for several reward coins: an NFT that earned on several distributors is spent and signed for once, and
every coin is paid in that one transaction or none is (flpcr.service.joint)."""

import json
import threading
import types
import unittest
import urllib.error
import urllib.request
from unittest import mock

import test_fleet as fl
import test_nft_create as nc
from tests import test_nft_service as ts

if fl.HAVE_CHAIN:
    from chia_wallet_sdk import Clvm, Signature, cat_puzzle_hash

    from flpcr.chain import nft_batch as nb
    from flpcr.chain.driver import Puzzles
    from flpcr.chain.resync import resync
    from flpcr.chain.signer import ADDITIONAL_DATA, KeySigner
    from flpcr.chain.values import to_program
    from flpcr.router import XCH
    from flpcr.service import sequencer as sq
    from flpcr.service.chain import PushRefused, bundle_json
    from flpcr.service.http import PostLimit, serve

A, B = fl.ASSET_A, fl.ASSET_B
THIRD = ts.THIRD


@unittest.skipUnless(fl.HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class JointNftTest(unittest.TestCase):
    ASSETS = (A, B)

    def setUp(self):
        fx = self.fx = nc.LaunchWorld()
        w = self.w = fx.w
        nc.nfts_of(self, w)
        self.more()
        w.advance_to(w.h + 3)
        maker = fx.creator()
        made = fx.group_quote(maker, list(self.ASSETS), {a: 900_000 for a in self.ASSETS}, length=60, kind="NFT_HOLD",
                              target=self.did.hex())
        self.assertEqual(fx.fleet.groups.create(fx.group_bundle(maker, made), wait=5, poll=0)["status"], "created")
        self.hosts = [fx.fleet.get(fx.fleet.canonical(a)) for a in self.ASSETS]
        self.camps = [next(iter(h.service.s.campaigns.values())) for h in self.hosts]
        self.joint = fx.fleet.joint
        self.joint.wait, self.joint.poll, self.joint.retry_seconds = 5, 0, 0
        for h in self.hosts:
            h.sequencer.batch_on_submit = False

    def more(self):
        pass

    def roots(self, at=None):
        """Every distributor's root through `at` (default: the end), claimable."""
        self.w.advance_to((at or max(c.end for c in self.camps)) + 1)
        for h in self.hosts:
            self.assertIsNotNone(h.service.operator_step(wait=5, poll=0))
        self.w.advance_to(max(h.service.status()["pending"]["activates_at"] for h in self.hosts) + 1)

    def body(self, owner, nfts, to=None, hosts=None, says=None, fee=None, extra=(), parts=None):
        """What a wallet sends: one spend of each NFT that agrees to its claim on every distributor, and one fee."""
        hosts, to, ids = hosts or self.hosts, to or owner.puzzle_hash, [n.info.launcher_id for n in nfts]
        camp = {h.launcher_id: c for h, c in zip(self.hosts, self.camps)}
        c = self.w.clvm
        terms = [nb.consent_conditions(h.service.d, camp[h.launcher_id].id, ids, to) for h in hosts]
        flat = [x for pair in terms for x in pair] if says is None else says(terms)
        self.moved = []
        for i, nft in enumerate(nfts):
            conds = [c.create_coin(owner.puzzle_hash, 1, c.list([c.atom(owner.puzzle_hash)])),
                     *(to_program(c, x) for x in [*flat, *(extra if i == 0 else ())])]
            self.moved.append(c.spend_nft(nft, c.standard_spend(owner.pk, c.delegated_spend(conds))))
        coin = self.w.sim.new_coin(owner.puzzle_hash, 10**12)
        if fee is None:
            fee = 5 * (len(hosts) * (nb.CLAIM_COST + len(ids) * nb.ITEM_COST) + 66_000_000 * len(nfts) + 30_000_000)
        c.spend_standard_coin(coin, owner.pk, c.delegated_spend([c.create_coin(owner.puzzle_hash, coin.amount - fee, None)]))
        self.spends = list(c.coin_spends())
        self.sig = KeySigner([owner.sk], ADDITIONAL_DATA[ts.NET]).sign(self.spends)
        raw = bundle_json(self.spends, Signature.infinity())
        made = [{"distributor": h.launcher_id.hex(),
                 "claims": [{"campaign": camp[h.launcher_id].id.hex(), "to": to.hex(), "nfts": [n.hex() for n in ids]}]}
                for h in hosts]
        return {"parts": parts(made) if parts else made, "signature": self.sig.to_bytes().hex(),
                "spend_bundle": {"coin_spends": raw["coin_spends"], "aggregated_signature": ""}}

    def claim(self, body):
        """(what came of it, the claim's status)"""
        q = self.joint.submit(body, run=False)
        out = self.joint.run(self.joint.queue[q["request"]])
        return out, self.joint.status_of(q["request"])

    def paid(self, ph):
        return [sum(c.amount for c in self.w.sim.unspent_coins(cat_puzzle_hash(a, ph) if a != XCH else ph, False)
                    if 1000 < c.amount < 10**6) for a in self.ASSETS]

    def refused(self, why, body):
        before = {h.launcher_id: h.service.d.coin.coin_id() for h in self.hosts}
        with self.assertRaisesRegex(ValueError, why):
            self.joint.submit(body, run=False)
        self.assertEqual({h.launcher_id: h.service.d.coin.coin_id() for h in self.hosts}, before)
        self.assertEqual(self.joint.taken(), set())


class TestClaimTogether(JointNftTest):
    def test_one_spend_of_each_nft_pays_every_coin(self):
        self.roots()
        nft = self.hosts[0].sequencer.terms()["nft"]
        body = self.body(self.alice, [self.t.nft, self.t.second])
        self.assertEqual(len(body["spend_bundle"]["coin_spends"]), 3, "two NFTs and a fee, however many coins")
        out, status = self.claim(body)
        self.assertEqual((out["pushed"], out["parts"], status["status"]), (True, 2, "confirmed"), out)
        # A page works out the size of a claim from the terms, and the claim is no larger than that.
        size = 2 * nft["cost_per_claim"] + 2 * nft["cost_per_nft_spend"] + 4 * (nft["cost_per_nft"] - nft["cost_per_nft_spend"])
        self.assertLess(self.hosts[0].service.d.spend_cost(self.spends) + 2 * nft["cost_per_claim"], size + 30_000_000)
        self.assertGreater(nft["max_request_cost"], size)
        self.assertEqual(self.paid(self.alice.puzzle_hash), [2 * THIRD] * 2)
        self.assertEqual([p["claims"][0]["to"] for p in status["parts"]], [self.alice.puzzle_hash.hex()] * 2)
        spent = {self.w.sim.coin_state(s.coin.coin_id()).spent_height for s in self.spends}
        self.assertEqual(spent, {status["height"]}, "one block")
        # What the service holds is what the chain says, and nothing is left to claim twice.
        for h in self.hosts:
            self.assertEqual(resync(self.w.sim, Puzzles(Clvm()), h.launcher_id).distributor.snapshot(), h.service.d.snapshot())
            self.assertEqual(h.service.claimable(self.t.nft.info.launcher_id, nft=True)["claims"][0]["claimable"], 0)
        self.refused("nothing to claim", self.body(self.alice, self.moved))
        # The NFTs moved on like any claimed NFT: the others' claims are as they were.
        out, _ = self.claim(self.body(self.carol, [self.t.third]))
        self.assertTrue(out["pushed"], out)
        self.assertEqual(self.paid(self.carol.puzzle_hash), [THIRD] * 2)

    def test_the_buyer_claims_what_the_seller_left_in_every_coin(self):
        self.w.advance_to(self.camps[0].start + 30)
        c = self.w.clvm
        nft = c.spend_nft(self.t.nft, c.standard_spend(self.alice.pk, c.delegated_spend(
            [c.create_coin(self.bob.puzzle_hash, 1, c.list([c.atom(self.bob.puzzle_hash)]))])))
        self.w.sim.spend_coins(list(c.coin_spends()), [self.alice.sk])
        self.roots()
        out, _ = self.claim(self.body(self.bob, [nft]))
        self.assertTrue(out["pushed"], out)
        self.assertEqual((self.paid(self.bob.puzzle_hash), self.paid(self.alice.puzzle_hash)), ([THIRD] * 2, [0, 0]))

    def test_a_new_root_landing_first_pays_what_it_owes(self):
        self.roots(at=self.camps[0].start + 30)
        q = self.joint.submit(self.body(self.alice, [self.t.nft]), run=False)
        self.roots()
        self.assertTrue(self.joint.run(self.joint.queue[q["request"]])["pushed"])
        self.assertEqual(self.paid(self.alice.puzzle_hash), [THIRD] * 2)

    def test_beside_what_others_queued(self):
        """A coin of a joint claim is held against every queue, and the other way around; the rest go on."""
        self.roots()
        seq = self.hosts[0].sequencer
        ask = types.SimpleNamespace(svc=self.hosts[0].service, camp=self.camps[0], w=self.w)
        hers = seq.submit(ts.ServiceTest.request(ask, self.carol, [self.t.third]))
        self.refused("already pays for another", self.body(self.carol, [self.t.third]))
        q = self.joint.submit(self.body(self.alice, [self.t.nft]), run=False)
        with self.assertRaisesRegex(ValueError, "already pays for another"):
            seq.submit(ts.ServiceTest.request(ask, self.alice, [self.t.nft]))
        self.assertTrue(seq.run_batch(wait=5, poll=0)["pushed"])
        self.assertEqual(seq.status_of(hers["request"])["status"], "confirmed")
        self.assertTrue(self.joint.run(self.joint.queue[q["request"]])["pushed"])
        self.assertEqual((self.paid(self.alice.puzzle_hash), self.paid(self.carol.puzzle_hash)), ([THIRD] * 2, [THIRD, 0]))

    def test_over_http(self):
        self.roots()
        server = serve(None, 0, fleet=self.fx.fleet, post_limit=PostLimit(1000))
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def call(path, body=None):
            req = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}{path}",
                                         data=None if body is None else json.dumps(body).encode())
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())
        try:
            code, out = call("/api/v1/claims/joint", self.body(self.alice, [self.t.nft], fee=1000))
            self.assertEqual(code, 400)
            self.assertIn("pays a fee of 1,000", out["error"])
            code, out = call("/api/v1/claims/joint", self.body(self.alice, [self.t.nft]))
            self.assertEqual((code, out["claims"], out["parts"]), (202, 2, 2), out)
            code, seen = call(f"/api/v1/claims/joint/{out['request']}")
            self.assertEqual((code, seen["parts"][1]["claims"][0]["nfts"]), (200, [self.t.nft.info.launcher_id.hex()]))
        finally:
            server.shutdown()


class TestWithXch(JointNftTest):
    ASSETS = (XCH, A, B)

    def test_xch_and_two_tokens(self):
        self.roots()
        out, _ = self.claim(self.body(self.alice, [self.t.nft]))
        self.assertTrue(out["pushed"], out)
        self.assertEqual(self.paid(self.alice.puzzle_hash), [THIRD] * 3)


class TestRefused(JointNftTest):
    def setUp(self):
        super().setUp()
        self.roots()

    def test_every_part_is_agreed_to_and_paid(self):
        nft = [self.t.nft]
        self.refused("does not agree", self.body(self.alice, nft, says=lambda t: t[0]))
        self.refused("does not agree", self.body(self.alice, nft, says=lambda t: [*t[0], t[1][1]]))
        self.refused("does not assert that the reserve pays", self.body(self.alice, nft, says=lambda t: [*t[0], t[1][0]]))

    def test_no_part_can_be_left_out(self):
        """Neither from the request nor on the chain: the NFT's spend is good only with every claim it agreed to."""
        self.refused("a message this claim does not use", self.body(self.alice, [self.t.nft], parts=lambda p: p[:1]))
        self.body(self.alice, [self.t.nft])
        h, camp = self.hosts[0], self.camps[0]
        d, at = h.service.d, h.service.chain.spend_height()
        items = h.sequencer._items(camp.id, [self.t.nft.info.launcher_id], {self.t.nft.info.launcher_id: self.t.nft.info.p2_puzzle_hash}, at)
        inner = Clvm().deserialize(self.spends[0].puzzle_reveal).uncurry().args[1].tree_hash()
        items = tuple(nb.Item(i.nft, bytes(inner), i.cumulative, i.proof) for i in items)
        batch = d.sequence(at, [nb.NftClaimRequest(self.alice.puzzle_hash, items, camp.id)])
        self.assertEqual(len(batch.placed), 1)
        with self.assertRaises(PushRefused):
            h.service.chain.push(list(batch.spends) + self.spends, self.sig)
        self.assertEqual(self.paid(self.alice.puzzle_hash), [0, 0])

    def test_somebody_elses_nft(self):
        """Bob names Alice's NFT beside spends of his own; and Alice's claim cannot be paid to him."""
        steal = lambda p: [{**x, "claims": [{**c, "nfts": [self.t.third.info.launcher_id.hex()]} for c in x["claims"]]} for x in p]  # noqa: E731
        self.refused("no spend of NFT", self.body(self.alice, [self.t.nft], parts=steal))
        turn = lambda p: [p[0], {**p[1], "claims": [{**c, "to": self.bob.puzzle_hash.hex()} for c in p[1]["claims"]]}]  # noqa: E731
        self.refused("does not agree", self.body(self.alice, [self.t.nft], parts=turn))

    def test_the_request_as_a_whole(self):
        nft = [self.t.nft]
        self.refused("appears twice", self.body(self.alice, nft, parts=lambda p: [p[0], p[0]]))
        address = {"campaign": self.camps[1].id.hex(), "puzzle_hash": self.alice.puzzle_hash.hex()}
        self.refused("separate requests", self.body(self.alice, nft, parts=lambda p: [p[0], {**p[1], "claims": [address]}]))
        self.refused("separate requests", self.body(self.alice, nft, parts=lambda p: [p[0], {**p[1], "claims": p[1]["claims"] + [address]}]))
        self.refused("signature does not verify", {**self.body(self.alice, nft), "signature": self.alice.sk.sign(b"x").to_bytes().hex()})
        self.refused("need", self.body(self.alice, nft, fee=5 * (nb.CLAIM_COST + nb.ITEM_COST)))
        # The claims alone are paid for, the NFT's own spend is not.
        self.refused("need", self.body(self.alice, nft, fee=2 * 5 * (nb.CLAIM_COST + nb.ITEM_COST)))
        self.refused("does not come with the claim", self.body(self.alice, nft, extra=[[64, b"\x07" * 32]]))
        with mock.patch.object(sq, "MAX_REQUEST_COST", 300_000_000):
            self.refused("more than one transaction holds", self.body(self.alice, nft))
        with mock.patch("flpcr.service.joint.MAX_REQUEST_NFTS", 1):
            self.refused("at most 1 NFTs", self.body(self.alice, [self.t.nft, self.t.second]))

    def test_a_height_limit_is_kept(self):
        q = self.joint.submit(self.body(self.alice, [self.t.nft], extra=[[87, self.w.h + 6]]), run=False)
        self.w.advance_to(self.w.h + 10)
        out = self.joint.run(self.joint.queue[q["request"]])
        self.assertFalse(out["pushed"])
        self.assertIn("expired", self.joint.status_of(q["request"])["detail"])
        self.assertEqual(self.joint.taken(), set(), "its coins are free again")

    def test_all_or_nothing(self):
        """The chain refuses one coin's payment: the other is not paid either, and the NFT has not moved."""
        body = self.body(self.alice, [self.t.nft])
        q = self.joint.submit(body, run=False)
        d = self.hosts[1].service.d
        real = d.sequence

        def broken(h, reqs, **kw):
            batch = real(h, reqs, **kw)
            batch.generations[0].spends.pop()
            return batch
        with mock.patch.object(d, "sequence", broken):
            out = self.joint.run(self.joint.queue[q["request"]])
        self.assertFalse(out["pushed"])
        self.assertEqual(self.joint.status_of(q["request"])["status"], "refused")
        self.assertEqual(self.paid(self.alice.puzzle_hash), [0, 0])
        self.assertIsNone(self.w.sim.coin_state(self.t.nft.coin.coin_id()).spent_height)
        out, _ = self.claim(body)  # the same signed request is still good
        self.assertTrue(out["pushed"], out)
        self.assertEqual(self.paid(self.alice.puzzle_hash), [THIRD] * 2)

    def test_no_proofs_yet_waits(self):
        q = self.joint.submit(self.body(self.alice, [self.t.nft]), run=False)
        p, seq = self.joint.queue[q["request"]], self.hosts[1].sequencer
        with mock.patch.object(seq, "_items", return_value=None):
            out = self.joint._attempt(p)
        self.assertEqual((out["pushed"], out.get("retry"), p.status), (False, True, "queued"))
        self.assertTrue(self.joint.run(p)["pushed"])


@unittest.skipUnless(fl.HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestAnEarlierDistributor(unittest.TestCase):
    def test_it_pays_addresses(self):
        fx = fl.FleetWorld()
        h = fx.fleet.home()
        with self.assertRaisesRegex(ValueError, "pays addresses, not NFTs"):
            h.sequencer.parse_nft_claims([], [], {}, 1)


del JointNftTest  # the setup the classes above share

if __name__ == "__main__":
    unittest.main()

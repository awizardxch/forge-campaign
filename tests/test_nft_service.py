"""Rewards that go with the NFT, through the whole rewards service on the simulator: it posts roots that name NFTs,
takes holders' signed claims, pays several in one action, keeps bad ones from holding up the rest, reads it
all back from chain after a restart, and the watcher checks the same roots."""

import dataclasses
import json
import pathlib
import tempfile
import threading
import types
import unittest
import urllib.request

try:
    from chia_wallet_sdk import Clvm, SecretKey, Signature

    from flpcr.chain import nft_batch as nb
    from flpcr.chain.driver import Puzzles
    from flpcr.chain.resync import resync
    from flpcr.chain.signer import ADDITIONAL_DATA, KeySigner
    from flpcr.chain.values import to_program
    from flpcr.service.chain import SimChain, bundle_json
    from flpcr.service.core import CampaignService, OperatorKey
    from flpcr.service.http import serve
    from flpcr.service.sequencer import MAX_REQUEST_NFTS, MIN_FEE_PER_COST, ClaimSequencer
    from flpcr.service.watcher import MATCH, MISMATCH, Watcher, manifest_lookup

    HAVE_CHAIN = True
except (ImportError, FileNotFoundError):  # pragma: no cover
    HAVE_CHAIN = False

from flpcr import HolderEvent, Kind, run_epoch
from flpcr.manifest import manifest_hash, publish_manifest, root_to_json, state_from_json, state_to_json
from flpcr.service.adopt import AdoptionRefused, adopt
from tests import test_nft_rewards as base

NET = "testnet11"
POOL, LP = b"\xb0" * 32, b"\x1b" * 32
THIRD = 291_000  # one NFT of three, of the 873,000 budget


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class ServiceTest(unittest.TestCase):
    ASSET = bytes(32)

    def setUp(self):
        self.op = OperatorKey(SecretKey.from_seed(bytes([7]) * 32).derive_synthetic())
        self.t = t = base.World()
        t.ASSET = self.ASSET
        world = base.SimWorld
        base.SimWorld = lambda **kw: world(pays_nfts=True, engine_ph=self.op.puzzle_hash, **kw)
        try:
            t.setUp()
        finally:
            base.SimWorld = world
        w = self.w = t.w
        w.wallets[self.op.puzzle_hash] = types.SimpleNamespace(sk=self.op.secret, pk=self.op.public_key, puzzle_hash=self.op.puzzle_hash)
        w.sim.new_coin(self.op.puzzle_hash, 10**13)
        self.manifests = pathlib.Path(tempfile.mkdtemp())
        self.camp, self.alice, self.bob, self.carol = t.camp, t.alice, t.bob, t.carol
        self.svc = self.service()
        self.seq = ClaimSequencer(self.svc)

    def service(self):
        svc = CampaignService(SimChain(self.w.sim), self.w.launcher_id, NET, lambda cs: self.t.src, operator=self.op,
                              every=10, puzzles_factory=lambda: Puzzles(Clvm()), manifests_dir=self.manifests)
        svc.boot()
        return svc

    def post(self, at=None, activate=True):
        """The operator's root through `at` (default: the campaign's end), activated."""
        self.w.advance_to(max(self.w.h, (at or self.camp.end) + 1))
        self.assertIsNotNone(self.svc.operator_step(wait=5, poll=0))
        if activate:
            self.w.advance_to(self.svc.status()["pending"]["activates_at"] + 1)

    # --- a holder's wallet ---------------------------------------------------------------------

    def request(self, owner, nfts, to=None, camps=None, fee=None, says=None, extra=(), named=None, own=None):
        """What a wallet sends: every NFT's own spend, saying the terms the service gave, and a fee."""
        d, camps, to = self.svc.d, camps or [self.camp], to or owner.puzzle_hash
        ids = named or [n.info.launcher_id for n in nfts]
        c = self.w.clvm  # the NFTs were made in it
        terms = [x for camp in camps for x in nb.consent_conditions(d, camp.id, ids, to)] if says is None else says
        moved = []
        for i, nft in enumerate(nfts):
            conds = [c.create_coin(owner.puzzle_hash, 1, c.list([c.atom(owner.puzzle_hash)])),
                     *(to_program(c, x) for x in [*terms, *(extra if i == 0 else ())])]
            moved.append(c.spend_nft(nft, c.standard_spend(owner.pk, c.delegated_spend(conds))))
        coin = self.w.sim.new_coin(owner.puzzle_hash, 10**12)
        if fee is None:
            fee = 5 * (len(camps) * nb.CLAIM_COST + len(ids) * len(camps) * nb.ITEM_COST + 62_000_000 * len(nfts) + 30_000_000)
        c.spend_standard_coin(coin, owner.pk, c.delegated_spend([c.create_coin(owner.puzzle_hash, coin.amount - fee, None)]))
        spends = list(c.coin_spends())
        self.moved, self.spends = moved, spends
        return {"claims": [{"campaign": x.id.hex(), "to": to.hex(), "nfts": [n.hex() for n in ids]} for x in camps],
                "spend_bundle": bundle_json(spends, KeySigner([owner.sk], ADDITIONAL_DATA[NET]).sign(spends))}

    def paid(self, ph):
        """The rewards an address holds. A wallet's other coins are 1,000 mojos or its large fee change."""
        return sum(c.amount for c in self.w.sim.unspent_coins(self.payout_ph(ph), False) if 1000 < c.amount < 10**6)

    def payout_ph(self, ph):
        from chia_wallet_sdk import cat_puzzle_hash
        return cat_puzzle_hash(self.ASSET, ph) if self.svc.d.is_cat else ph

    def batch(self):
        return self.seq.run_batch(wait=5, poll=0)

    def state_of(self, queued):
        return self.seq.status_of(queued["request"])["status"]

    def rebuilt(self):
        """A service started now, from the chain alone, holds what this one does."""
        fresh = self.service()
        self.assertIsNone(fresh.s.mismatch)
        self.assertEqual(fresh.d.snapshot(), self.svc.d.snapshot())
        self.assertEqual(fresh.s.claimed_to, self.svc.s.claimed_to)
        self.assertEqual({k: sorted(v) for k, v in fresh.s.claims_by_holder.items()},
                         {k: sorted(v) for k, v in self.svc.s.claims_by_holder.items()})
        return fresh


class TestClaims(ServiceTest):
    def test_sold_mid_campaign_the_new_holder_claims_it_all(self):
        t = self.t
        self.w.advance_to(self.camp.start + 30)
        sold = t.take(t.offer(self.alice, t.nft), self.alice, self.bob)
        self.post()
        row = self.svc.claimable(t.nft.info.launcher_id, nft=True)["claims"]
        self.assertEqual([(x["claimable"], x["claimed"]) for x in row], [(THIRD, 0)])
        self.assertEqual(self.svc.claimable(self.alice.puzzle_hash)["claims"], [])  # no address is owed anything
        self.assertEqual(self.svc.claimable(t.nft.info.launcher_id)["claims"], [])  # nor one spelled like the NFT
        with self.assertRaisesRegex(ValueError, "not an unspent coin"):  # the seller, with the NFT coin that was theirs
            self.seq.submit(self.request(self.alice, [t.nft]))
        q = self.seq.submit(self.request(self.bob, [sold]))
        self.assertTrue(self.batch()["pushed"])
        self.assertEqual(self.state_of(q), "confirmed")
        self.assertEqual((self.paid(self.bob.puzzle_hash), self.paid(self.alice.puzzle_hash)), (THIRD, 0))
        row = self.svc.claimable(t.nft.info.launcher_id, nft=True)["claims"]
        self.assertEqual([(x["claimable"], x["claimed"]) for x in row], [(0, THIRD)])
        with self.assertRaisesRegex(ValueError, "nothing to claim"):
            self.seq.submit(self.request(self.bob, self.moved))
        self.rebuilt()

    def test_two_holders_share_one_action(self):
        t = self.t
        self.post()
        a = self.seq.submit(self.request(self.alice, [t.nft, t.second]))
        b = self.seq.submit(self.request(self.carol, [t.third], to=self.bob.puzzle_hash))
        out = self.batch()
        self.assertEqual((out["pushed"], out["generations"], out["claims"]), (True, 1, 2), out)
        self.assertEqual({self.state_of(a), self.state_of(b)}, {"confirmed"})
        self.assertEqual((self.paid(self.alice.puzzle_hash), self.paid(self.bob.puzzle_hash)), (2 * THIRD, THIRD))
        ran = [x.leaf for x in self.rebuilt().s.resynced.actions]
        self.assertEqual(ran.count("claim_nfts"), 1)
        history = self.svc.claimed_many([self.alice.puzzle_hash, self.bob.puzzle_hash, self.carol.puzzle_hash])["holders"]
        self.assertEqual([(x["puzzle_hash"], [c["amount"] for c in x["claims"]]) for x in history],
                         [(self.alice.puzzle_hash.hex(), [2 * THIRD]), (self.bob.puzzle_hash.hex(), [THIRD])])

    def test_a_claim_copying_anothers_address_and_amount_holds_nobody_up(self):
        """One payment per amount and address fits a spend: the second goes in the next one, same transaction."""
        t = self.t
        self.post()
        mine = self.seq.submit(self.request(self.alice, [t.nft], to=self.alice.puzzle_hash))
        copy = self.seq.submit(self.request(self.carol, [t.third], to=self.alice.puzzle_hash))
        out = self.batch()
        self.assertEqual((out["pushed"], out["generations"]), (True, 2), out)
        self.assertEqual({self.state_of(mine), self.state_of(copy)}, {"confirmed"})
        self.assertEqual(self.paid(self.alice.puzzle_hash), 2 * THIRD)
        self.rebuilt()

    def test_a_claim_the_chain_refuses_is_dropped_and_the_others_paid(self):
        t = self.t
        self.post()
        good = self.seq.submit(self.request(self.alice, [t.nft]))
        bad = self.seq.submit(self.request(self.carol, [t.third], extra=[[76]]))  # its coin says it was made in this same transaction
        self.assertFalse(self.batch()["pushed"])
        for _ in range(6):
            self.batch()
        self.assertEqual((self.state_of(good), self.state_of(bad)), ("confirmed", "refused"))
        self.assertEqual((self.paid(self.alice.puzzle_hash), self.paid(self.carol.puzzle_hash)), (THIRD, 0))
        self.assertTrue(self.svc.chain.unspent(t.third.coin.coin_id()))  # its NFT was never touched
        self.rebuilt()

    def test_a_claim_that_expired_is_dropped_before_it_is_sent_with_others(self):
        t = self.t
        self.post()
        old = self.seq.submit(self.request(self.alice, [t.nft], extra=[[87, self.w.h + 10]]))
        self.w.advance_to(self.w.h + 12)
        good = self.seq.submit(self.request(self.carol, [t.third], extra=[[87, self.w.h + 10]]))
        self.assertTrue(self.batch()["pushed"])  # the first try
        self.assertEqual((self.state_of(old), self.state_of(good)), ("refused", "confirmed"))

    def test_an_nft_sold_after_its_claim_was_queued(self):
        t = self.t
        self.post()
        late = self.seq.submit(self.request(self.alice, [t.nft]))
        good = self.seq.submit(self.request(self.carol, [t.third]))
        moved = t.move(self.alice, t.nft, self.bob)
        self.assertTrue(self.batch()["pushed"])
        self.assertEqual((self.state_of(late), self.state_of(good)), ("refused", "confirmed"))
        self.seq.submit(self.request(self.bob, [moved]))
        self.assertTrue(self.batch()["pushed"])
        self.assertEqual((self.paid(self.alice.puzzle_hash), self.paid(self.bob.puzzle_hash)), (0, THIRD))

    def test_a_root_that_lands_first_only_pays_more(self):
        t = self.t
        self.post(self.camp.start + 20)
        first = self.request(self.alice, [t.nft])
        early = self.seq.submit(first)
        self.post()  # the campaign's last root, before the claim is sent
        self.assertTrue(self.batch()["pushed"])
        self.assertEqual(self.state_of(early), "confirmed")
        self.assertEqual(self.paid(self.alice.puzzle_hash), THIRD)

    def test_claimed_sold_and_claimed_again(self):
        t = self.t
        self.post(self.camp.start + 20)
        first = self.svc.claimable(t.nft.info.launcher_id, nft=True)["claims"][0]["claimable"]
        self.seq.submit(self.request(self.alice, [t.nft]))
        self.assertTrue(self.batch()["pushed"])
        moved = t.move(self.alice, self.moved[0], self.bob)
        self.post()
        self.seq.submit(self.request(self.bob, [moved]))
        self.assertTrue(self.batch()["pushed"])
        got = {ph: sum(p for _, _, p in self.rebuilt().s.claims_by_holder.get(ph, [])) for ph in (self.alice.puzzle_hash, self.bob.puzzle_hash)}
        self.assertEqual(got, {self.alice.puzzle_hash: first, self.bob.puzzle_hash: THIRD - first})

    def test_two_campaigns_on_one_signature(self):
        t = self.t
        other = t.launch(amount=450_000, nonce=1)
        self.svc.follow()
        self.post(other.end)
        q = self.seq.submit(self.request(self.alice, [t.nft, t.second], camps=[self.camp, other]))
        out = self.batch()
        self.assertEqual((out["pushed"], self.state_of(q)), (True, "confirmed"), out)
        paid = {cid: p for _, cid, p in self.svc.s.claims_by_holder[self.alice.puzzle_hash]}
        self.assertEqual(paid, {self.camp.id: 2 * THIRD, other.id: 291_000})
        self.rebuilt()

    def test_a_claim_somebody_else_sent_is_followed(self):
        """Another host, or the holder's own tools: the service reads the NFT list back from the spend."""
        t = self.t
        self.post()
        for owner, nfts in ((self.alice, [t.nft]), (self.alice, [t.second]), (self.carol, [t.third])):
            other = self.service()
            seq = ClaimSequencer(other)
            seq.submit(self.request(owner, nfts))
            self.assertTrue(seq.run_batch(wait=5, poll=0)["pushed"])
        self.assertTrue(self.svc.follow())
        self.assertEqual([self.svc.claimable(n.info.launcher_id, nft=True)["claims"][0]["claimable"]
                          for n in (t.nft, t.second, t.third)], [0, 0, 0])
        self.rebuilt()
        self.assertEqual(self.svc.d.chain_state.reserve, 0)  # three thirds of the budget, and nothing over

    def test_a_snapshot_carries_the_nft_list(self):
        self.post()
        self.seq.submit(self.request(self.alice, [self.t.nft]))
        self.batch()
        d = self.svc.d
        self.assertEqual(len(d.nft_claims), 2)
        self.assertEqual(d.reloaded().snapshot() if not d.is_cat else d.snapshot(), d.snapshot())
        plain = type(d)(Puzzles(Clvm()), dataclasses.replace(d.cfg, pays_nfts=False), self.op.puzzle_hash)
        with self.assertRaisesRegex(ValueError, "other leaves"):
            plain.restore(d.snapshot())

    def test_the_live_view_counts_each_nft(self):
        self.w.advance_to(self.camp.start + 31)
        self.svc.refresh_preview(force=True)
        seen = self.svc.claimable_many([self.alice.puzzle_hash], [self.t.nft.info.launcher_id])
        self.assertEqual(seen["holders"], [])
        self.assertEqual({x["nft"] for x in seen["nfts"]}, {n.info.launcher_id.hex() for n in (self.t.nft, self.t.second)})
        for x in seen["nfts"]:
            self.assertGreater(x["accrued"][0]["unclaimed"], 100_000)

    def test_an_address_is_told_of_the_nfts_it_holds_now(self):
        """A page asks by address and never lists a wallet's NFTs; what a buyer sees is the seller's leavings."""
        t, w = self.t, self.w
        row = lambda who: [(x["nft"], x["holder"]) for x in self.svc.claimable_many([who.puzzle_hash])["nfts"]]  # noqa: E731
        w.advance_to(self.camp.start + 31)
        self.svc.refresh_preview(force=True)
        self.assertIn((t.nft.info.launcher_id.hex(), self.alice.puzzle_hash.hex()), row(self.alice))
        self.assertEqual(row(self.bob), [])
        # Sold after the campaign ended: earning is over, and the owner still changes.
        self.post()
        c = w.clvm
        c.spend_nft(t.nft, c.standard_spend(self.alice.pk, c.delegated_spend(
            [c.create_coin(self.bob.puzzle_hash, 1, c.list([c.atom(self.bob.puzzle_hash)]))])))
        w.sim.spend_coins(list(c.coin_spends()), [self.alice.sk])
        w.advance_to(w.h + 2 * self.svc.root_margin + 5)
        self.svc.refresh_preview(force=True)
        self.assertEqual(row(self.bob), [(t.nft.info.launcher_id.hex(), self.bob.puzzle_hash.hex())])
        self.assertNotIn(t.nft.info.launcher_id.hex(), [x for x, _ in row(self.alice)])
        both = self.svc.claimable_many([self.bob.puzzle_hash], [t.nft.info.launcher_id])["nfts"]
        self.assertEqual(len(both), 1, "named and held is one row")
        self.assertGreater(both[0]["claims"][0]["claimable"], 0)


class TestClaimsCat(TestClaims):
    ASSET = b"\xa5" * 32


class TestIntake(ServiceTest):
    def refused(self, why, request):
        with self.assertRaisesRegex(ValueError, why):
            self.seq.submit(request)
        self.assertFalse(self.seq.waiting())

    def test_what_is_refused_before_it_is_queued(self):
        t = self.t
        self.post()
        n = t.nft.info.launcher_id
        send, check = nb.consent_conditions(self.svc.d, self.camp.id, [n], self.alice.puzzle_hash)
        self.refused("does not assert that the reserve pays", self.request(self.alice, [t.nft], says=[send]))
        self.refused("does not agree", self.request(self.alice, [t.nft], says=[check]))
        self.refused("only its holder", self.request(self.carol, [t.third], named=[n]))
        self.refused("only its holder", self.request(self.alice, [t.nft], named=[n, t.third.info.launcher_id]))
        self.refused("need", self.request(self.alice, [t.nft], fee=1_000_000))
        self.refused("message this claim does not use", self.request(self.alice, [t.nft], extra=[[66, 16, b"hello"]]))
        self.refused("waits for a message", self.request(self.alice, [t.nft], extra=[[67, 16, b"hi", bytes(32)]]))
        self.refused("announcement that does not come", self.request(self.alice, [t.nft], extra=[[63, bytes(32)]]))
        self.refused("announcement that does not come", self.request(self.alice, [t.nft], extra=[[61, bytes(32)]]))
        self.refused("has expired", self.request(self.alice, [t.nft], extra=[[87, self.w.h]]))
        self.refused("not good yet", self.request(self.alice, [t.nft], extra=[[83, self.w.h + 50]]))
        self.refused("is a block height", self.request(self.alice, [t.nft], extra=[[85, 10**10]]))
        self.refused("another spend that does not come", self.request(self.alice, [t.nft], extra=[[64, bytes(32)]]))
        self.refused("another spend that does not come", self.request(self.alice, [t.nft], extra=[[65, bytes(32)]]))
        self.refused("kind of signature", self.request(self.alice, [t.nft], extra=[[43, self.alice.pk.to_bytes(), b"x"]]))
        body = self.request(self.alice, [t.nft])
        body["claims"][0]["to"] = self.carol.puzzle_hash.hex()  # signed for one address, sent with another
        self.refused("does not agree", body)
        body = self.request(self.alice, [t.nft])
        body["claims"] = [*body["claims"], body["claims"][0]]
        self.refused("claimed for twice", body)
        body = self.request(self.alice, [t.nft])
        body["claims"] = [*body["claims"], {"campaign": self.camp.id.hex(), "puzzle_hash": self.alice.puzzle_hash.hex()}]
        self.refused("separate requests", body)
        body = self.request(self.alice, [t.nft])
        body["spend_bundle"]["aggregated_signature"] = Signature.infinity().to_bytes().hex()
        self.refused("signature does not verify", body)
        with self.assertRaisesRegex(ValueError, "separate requests"):  # what a joint claim's parts are checked by
            self.seq.parse_claims(self.request(self.alice, [t.nft])["claims"], [])
        body = self.request(self.alice, [t.nft])  # a fee spend that reveals another puzzle, one that asks for no key
        c = Clvm()
        coin = self.spends[-1].coin
        free = c.list([to_program(c, [51, bytes(32), coin.amount - 10**10])])
        body["spend_bundle"]["coin_spends"][-1].update(puzzle_reveal="0x01", solution="0x" + free.serialize().hex())
        sig = KeySigner([self.alice.sk], ADDITIONAL_DATA[NET]).sign(self.spends[:-1])
        body["spend_bundle"]["aggregated_signature"] = "0x" + sig.to_bytes().hex()
        self.refused("not its coin's", body)
        q = self.seq.submit(self.request(self.alice, [t.nft]))
        with self.assertRaisesRegex(ValueError, "already pays for another"):
            self.seq.submit(self.request(self.alice, [t.nft]))
        self.assertTrue(self.batch()["pushed"])
        self.assertEqual(self.state_of(q), "confirmed")

    def test_an_address_claim_beside_nft_claims(self):
        """An ordinary campaign on the same distributor, in the same transaction."""
        t, w = self.t, self.w
        holder = w.sim.bls(0)
        t.src.base.lp_assets[POOL] = LP
        t.src.base.events[LP] = [HolderEvent(0, holder.puzzle_hash, 1)]
        start = max(w.h + base.LEAD + 2, self.camp.start)
        lp = w.campaign("creator", 500_000, start, start + 60, Kind.LP_HOLD, POOL, claim_window=base.WINDOW)
        w.create(lp, "creator")
        self.svc.follow()
        self.post(lp.end)
        leaf = self.svc.claimable(holder.puzzle_hash)["claims"][0]
        payer = w.sim.bls(10**12)
        c = Clvm()
        c.spend_standard_coin(payer.coin, payer.pk, c.delegated_spend([c.create_coin(payer.puzzle_hash, 10**12 - 800_000_000, None)]))
        spends = list(c.coin_spends())
        key = self.seq.submit({"claims": [{"campaign": lp.id.hex(), "puzzle_hash": holder.puzzle_hash.hex(), "public_key": holder.pk.to_bytes().hex()}],
                               "signature": holder.sk.sign(bytes.fromhex(leaf["leaf"])).to_bytes().hex(),
                               "spend_bundle": bundle_json(spends, KeySigner([payer.sk], ADDITIONAL_DATA[NET]).sign(spends))})
        nft = self.seq.submit(self.request(self.alice, [t.nft, t.second]))
        out = self.batch()
        self.assertEqual((out["pushed"], out["generations"], out["claims"]), (True, 1, 2), out)
        self.assertEqual({self.state_of(key), self.state_of(nft)}, {"confirmed"})
        self.assertEqual((w.balance(holder.puzzle_hash), self.paid(self.alice.puzzle_hash)), (485_000, 2 * THIRD))
        self.rebuilt()
        # A manifest says which rows are NFTs, and an address row is written as it always was.
        rows = root_to_json(self.svc.s.roots[max(self.svc.s.roots)])["claims"]
        self.assertEqual(sorted(("nft" in r, "puzzle_hash" in r, r["campaign_id"] == lp.id.hex()) for r in rows),
                         [(False, True, True)] + [(True, False, False)] * 3)

    def test_over_http(self):
        self.post()
        server = serve(self.svc, 0, self.seq)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def ask(path, body):
            req = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/api/v1/{path}", json.dumps(body).encode(),
                                         {"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read())

        nft = self.t.nft
        ids = [nft.info.launcher_id.hex()]
        seen = ask("claimable", {"addresses": [self.alice.puzzle_hash.hex()], "nfts": ids})
        self.assertEqual([(x["nft"], x["claims"][0]["claimable"]) for x in seen["nfts"]], [(ids[0], THIRD)])
        terms = ask("claims/nfts/terms", {"campaign": self.camp.id.hex(), "nfts": ids, "to": self.alice.puzzle_hash.hex()})
        self.assertEqual(terms["amount"], THIRD)
        says = [[bytes.fromhex(x) if isinstance(x, str) else x for x in cond] for cond in terms["conditions"]]
        queued = ask("claims", self.request(self.alice, [nft], says=says))
        self.assertTrue(self.batch()["pushed"])
        self.assertEqual(self.state_of(queued), "confirmed")
        self.assertEqual(self.paid(self.alice.puzzle_hash), THIRD)
        self.assertEqual(self.seq.terms()["nft"]["max_request_nfts"], MAX_REQUEST_NFTS)


class TestBesideTheRest(ServiceTest):
    def items(self, nfts, h=None):
        rows = self.svc.nft_rows(self.camp.id, [n.info.launcher_id for n in nfts], h or self.w.h)
        return tuple(nb.Item(n.info.launcher_id, n.info.inner_puzzle_hash(), r.cumulative, r.proof) for n, r in zip(nfts, rows))

    def owed(self, nft):
        return self.svc.claimable(nft.info.launcher_id, nft=True)["claims"][0]["claimable"]

    def together(self, owner, nfts, *calls):
        """An NFT claim in one spend with other actions."""
        w = self.w
        d = w.d
        claim = nb.NftClaimRequest(owner.puzzle_hash, self.items(nfts), self.camp.id)
        prepared = d.prepare([*calls, nb.claim_together(d, w.h, self.camp.id, [claim])])
        spends = list(prepared.spends)
        for m in prepared.messages:
            spends += w.send(m.sender, m.message, m.mode)
        body = self.request(owner, nfts)["spend_bundle"]
        from flpcr.service.sequencer import _bundle
        own, _ = _bundle(Clvm(), body)
        w.sim.spend_coins([*spends, *own], [owner.sk, self.op.secret])
        self.svc.follow()
        self.rebuilt_state()

    def rebuilt_state(self):
        fresh = resync(self.w.sim, Puzzles(Clvm()), self.w.launcher_id)
        self.assertEqual(fresh.distributor.snapshot(), self.svc.d.snapshot())

    def test_a_claim_in_the_spend_that_posts_the_next_root(self):
        w, svc = self.w, self.svc
        self.post(self.camp.start + 20)
        w.advance_to(self.camp.end + 1)
        _, root = run_epoch(svc.s.engine, [self.camp], self.t.src, self.camp.end)
        publish_manifest(self.manifests, root)
        w.d.restore(svc.d.snapshot())
        owed = self.owed(self.t.nft)
        call = w.d.post_root(w.h, root.root_id, root.start, root.end, root.root, sorted(root.totals.items()),
                               manifest_hash=manifest_hash(root))
        self.together(self.alice, [self.t.nft], call)
        self.assertEqual(svc.d.chain_state.pending.root_id, 2)
        self.assertEqual(self.paid(self.alice.puzzle_hash), owed)  # the root before it: the new one is not claimable yet
        self.assertLess(owed, THIRD)

    def test_a_claim_in_the_spend_that_rotates_the_operator(self):
        self.post()
        d = self.w.d
        d.restore(self.svc.d.snapshot())
        self.together(self.alice, [self.t.nft], d.rotate(self.w.h, b"\x77" * 32, d.cfg.guardian_ph))
        self.assertEqual(self.paid(self.alice.puzzle_hash), THIRD)

    def test_a_disputed_root_does_not_stop_claims_under_the_one_before(self):
        self.post(self.camp.start + 20)
        owed = self.owed(self.t.nft)
        self.post(activate=False)
        w = self.w
        w.d.restore(self.svc.d.snapshot())
        w.dispute(2)
        self.svc.follow()
        self.assertIsNotNone(self.svc.d.chain_state.dispute)
        w.advance_to(w.h + base.LEAD)
        q = self.seq.submit(self.request(self.alice, [self.t.nft]))
        self.assertTrue(self.batch()["pushed"])
        self.assertEqual((self.state_of(q), self.paid(self.alice.puzzle_hash)), ("confirmed", owed))

    def test_after_the_reclaim_nothing_is_left_to_claim(self):
        self.post()
        late = self.seq.submit(self.request(self.alice, [self.t.nft]))
        w = self.w
        w.advance_to(w.h + base.WINDOW + base.GRACE + 100)
        w.d.restore(self.svc.d.snapshot())
        w.reclaim(self.camp.id)
        self.assertIsNone(self.batch())
        self.assertEqual(self.state_of(late), "refused")
        self.assertTrue(self.svc.chain.unspent(self.t.nft.coin.coin_id()))
        with self.assertRaisesRegex(ValueError, "nothing to claim"):
            self.seq.submit(self.request(self.carol, [self.t.third]))

    def test_a_claim_the_contract_refuses_does_not_stop_the_ones_beside_it(self):
        self.post()
        d, t = self.svc.d, self.t
        good, bad, other = (nb.NftClaimRequest(ph, self.items([n]), self.camp.id)
                            for ph, n in ((b"\x01" * 32, t.nft), (b"\x02" * 32, t.second), (b"\x03" * 32, t.third)))
        bad = dataclasses.replace(bad, items=(dataclasses.replace(bad.items[0], cumulative=THIRD + 1),))
        batch = d.sequence(self.w.h, [bad, good, other])
        self.assertEqual((batch.placed, [r for r, _ in batch.rejected], batch.deferred), ([good, other], [bad], []))
        self.assertEqual(len(batch.generations), 1)
        alone = d.sequence(self.w.h, [bad])
        self.assertEqual((alone.placed, [r for r, _ in alone.rejected]), ([], [bad]))


class TestWatching(ServiceTest):
    def check(self):
        return Watcher(SimChain(self.w.sim), self.w.launcher_id, lambda cs: self.t.src, network=NET, require_manifest=True,
                       manifests=manifest_lookup(str(self.manifests)),
                       puzzles_factory=lambda: Puzzles(Clvm())).check()

    def test_the_watcher_scores_the_same_root(self):
        self.w.advance_to(self.camp.start + 10)
        self.t.move(self.alice, self.t.nft, self.bob)
        self.post(activate=False)
        report = self.check()
        self.assertEqual((report.status, report.diff), (MATCH, []), report.reasons)

    def test_and_after_claims(self):
        self.post(self.camp.start + 20)
        self.seq.submit(self.request(self.alice, [self.t.nft, self.t.second]))
        self.batch()
        self.post(activate=False)
        self.assertEqual(self.check().status, MATCH)

    def forged(self, change):
        w, svc = self.w, self.svc
        w.advance_to(self.camp.end + 1)
        _, honest = run_epoch(svc.s.engine, [self.camp], self.t.src, self.camp.end)
        root = change(honest)
        publish_manifest(self.manifests, root)
        w.push([w.d.post_root(w.h, root.root_id, root.start, root.end, root.root, sorted(root.totals.items()),
                              manifest_hash=manifest_hash(root))])
        return honest, root

    def rows(self, honest, rows):
        """A root of these (who, amount, whether an NFT) rows, well built."""
        from flpcr.engine import Claim
        from flpcr.merkle import build_tree, row_leaf
        leaves = [row_leaf(honest.distributor_id, self.camp.id, who, x, nft) for who, x, nft in rows]
        tree, proofs = build_tree(leaves)
        return dataclasses.replace(honest, root=tree, claims=[Claim(self.camp.id, who, x, leaf, proofs[leaf], nft)
                                                              for (who, x, nft), leaf in zip(rows, leaves)])

    def test_a_root_that_moves_one_nfts_rewards_to_another_is_named(self):
        def change(honest):
            a, b, c = honest.claims
            return self.rows(honest, [(a.puzzle_hash, a.cumulative + 1000, True), (b.puzzle_hash, b.cumulative - 1000, True),
                                      (c.puzzle_hash, c.cumulative, True)])
        honest, _ = self.forged(change)
        report = self.check()
        self.assertEqual(report.status, MISMATCH)
        self.assertEqual([x["puzzle_hash"] for x in report.holders], [c.puzzle_hash.hex() for c in honest.claims[:2]])

    def test_a_root_that_pays_an_address_named_as_the_nft_is_caught(self):
        """The same names and amounts, in the leaf an address claims with: nobody holds that address."""
        self.forged(lambda honest: self.rows(honest, [(c.puzzle_hash, c.cumulative, False) for c in honest.claims]))
        self.assertEqual(self.check().status, MISMATCH)

    def test_adopting_a_posted_root_from_its_manifest(self):
        before = self.svc.s.engine
        self.post(activate=False)
        root = self.svc.s.roots[1]
        got = resync(self.w.sim, Puzzles(Clvm()), self.w.launcher_id)
        manifest = json.loads(json.dumps(root_to_json(root)))
        engine, adopted = adopt(before, "1", got.roots["1"], manifest, [self.camp], self.svc.s.engine)
        self.assertEqual((adopted.root, [c.nft for c in adopted.claims]), (root.root, [True] * 3))
        self.assertEqual(state_from_json(state_to_json(engine)).accrued, engine.accrued)
        for c in manifest["claims"]:
            c["puzzle_hash"] = c.pop("nft")
        with self.assertRaisesRegex(AdoptionRefused, "pays addresses in a campaign that pays NFTs"):
            adopt(before, "1", got.roots["1"], manifest, [self.camp], self.svc.s.engine)


class TestOtherDistributors(unittest.TestCase):
    def test_a_distributor_without_the_nft_list_takes_no_nft_claims(self):
        w = base.SimWorld(reclaim_grace=base.GRACE)
        svc = CampaignService(SimChain(w.sim), w.launcher_id, NET, lambda cs: base.FixtureSource())
        svc.boot()
        seq = ClaimSequencer(svc)
        self.assertNotIn("nft", seq.terms())
        with self.assertRaisesRegex(ValueError, "pays addresses, not NFTs"):
            seq.submit({"claims": [{"campaign": "11" * 32, "to": "22" * 32, "nfts": ["33" * 32]}]})


class TestMany(ServiceTest):
    """More NFTs than one transaction holds."""

    def test_most_nfts_in_one_request(self):
        t = self.t
        nfts, _ = t.kit.mint(t.minter, t.next_did, MAX_REQUEST_NFTS + 1, to_ph=self.alice.puzzle_hash)
        self.post()
        with self.assertRaisesRegex(ValueError, "1 to 40 NFTs"):
            self.seq.submit(self.request(self.alice, nfts))
        half = self.request(self.alice, nfts[:21])
        body = self.request(self.alice, nfts[21:], extra=[[66, 16, b""]])  # refused on the count before the rest is read
        body["claims"] += half["claims"]
        body["spend_bundle"]["coin_spends"] += half["spend_bundle"]["coin_spends"]
        with self.assertRaisesRegex(ValueError, "at most 40 NFTs"):
            self.seq.submit(body)

    def test_a_long_queue_goes_in_turns_and_every_nft_is_paid_once(self):
        t, w = self.t, self.w
        holders = [t.kit.wallet() for _ in range(5)]
        minted, did = {}, t.next_did
        for x in holders:
            nfts, did = t.kit.mint(t.minter, did, 20, to_ph=x.puzzle_hash)
            minted[x.puzzle_hash] = nfts
        self.post()
        rest = {x.puzzle_hash: self.svc.claimable(minted[x.puzzle_hash][0].info.launcher_id, nft=True) for x in holders}
        self.assertTrue(all(r["claims"][0]["claimable"] > 0 for r in rest.values()))
        queued = [self.seq.submit(self.request(x, minted[x.puzzle_hash])) for x in holders]
        order, sent, push = [], [], self.svc.chain.push
        self.svc.chain.push = lambda spends, *a, **k: (sent.append(self.svc.d.spend_cost(spends)), push(spends, *a, **k))[1]
        for _ in range(4):
            out = self.batch()
            if out is None:
                break
            self.assertTrue(out["pushed"], out)
            order.append(sum(self.state_of(q) == "confirmed" for q in queued))
        self.assertEqual(order[-1], 5)
        self.assertGreater(len(order), 1)  # it did not fit one transaction
        self.assertLess(max(sent), 5_500_000_000)  # the most a mempool takes in one
        self.assertEqual([p.fee >= MIN_FEE_PER_COST * c.cost for p in self.seq.queue.values() for c in p.claims], [True] * 5)
        ids = [n.info.launcher_id for x in holders for n in minted[x.puzzle_hash]]
        self.assertTrue(all(self.svc.claimable(i, nft=True)["claims"][0]["claimable"] == 0 for i in ids))
        self.assertEqual(len(self.svc.d.nft_claims), 101)
        self.rebuilt()


if __name__ == "__main__":
    unittest.main()

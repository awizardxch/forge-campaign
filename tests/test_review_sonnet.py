"""What an independent review found (Sonnet, 2026-12-28), as tests that it stays fixed. tests/test_resync_order.py has
its first finding on the ordinary leaves."""

import pathlib
import tempfile
import types
import unittest
from unittest import mock

from chia_wallet_sdk import Clvm, CoinSpend, Constants, SecretKey

from flpcr.chain import nft_batch as nb
from flpcr.chain.driver import LeafCall, Puzzles
from flpcr.chain.signer import ADDITIONAL_DATA, KeySigner
from flpcr.service.chain import SimChain, bundle_json
from flpcr.service.core import CampaignService, OperatorKey
from tests import test_nft_rewards as base
from flpcr.chain.values import to_program
from tests import test_nft_service as ts



def reversed_spend(d, build_first, build_second):
    """One singleton spend whose FIRST action spends slots that its SECOND action creates.

    `build_second` is built against today's slots; `build_first` against the slots as they will be after it.
    Returns (spends, prepared); the chain matches messages, not action order."""
    mark = d._mark()
    second = build_second()
    d.apply(d.prepare([second]))
    after = dict(d.claims), dict(d.nft_claims), dict(d.delegations)  # records whose creator is the current singleton coin
    first = build_first()
    d._rewind(mark)
    return order_spends(d, [first, second], after), None


def order_spends(d, calls, after):
    """Spends of `calls` in the order given, the first one's slots taken from `after` (ephemeral coins)."""
    check, d._check_collisions = d._check_collisions, lambda *a: None
    try:
        combined = d.prepare(calls)
    finally:
        d._check_collisions = check
    now = d.claims, d.nft_claims, d.delegations
    d.claims, d.nft_claims, d.delegations = after
    first, missing = d._slot_spends([combined.per_action[0]])
    d.claims, d.nft_claims, d.delegations = now
    rest, missing2 = d._slot_spends(combined.per_action[1:])
    assert not missing and not missing2
    combined.spends = combined.spends[:2] + first + rest  # [:2]: the singleton and the reserve
    return combined


class TestEphemeralOrderNft(ts.ServiceTest):
    """A spend whose NFT claims are listed before the ones whose slots they spend is read back as it is on chain."""

    def read_back(self):
        self.rebuilt()
        self.assertEqual([self.svc.claimable(n.info.launcher_id, nft=True)["claims"][0]["claimable"] for n in (self.t.nft, self.t.third)], [0, 0])

    def test_two_actions_in_reverse_order(self):
        t = self.t
        self.post()
        d = self.svc.d
        h = self.w.h
        c = self.w.clvm

        def signed(owner, nft):
            says = nb.consent_conditions(d, self.camp.id, [nft.info.launcher_id], owner.puzzle_hash)
            c.spend_nft(nft, c.standard_spend(owner.pk, c.delegated_spend(
                [c.create_coin(owner.puzzle_hash, 1, c.list([c.atom(owner.puzzle_hash)])),
                 *(to_program(c, x) for x in says)])))
            return list(c.coin_spends())

        nft_spends = signed(self.alice, t.nft) + signed(self.carol, t.third)

        def claim_of(owner, nft):
            row = self.svc.nft_rows(self.camp.id, [nft.info.launcher_id], h)[0]
            item = nb.Item(nft.info.launcher_id, nft.info.inner_puzzle_hash(), row.cumulative, row.proof)
            return lambda: nb.claim_nfts(d, h, self.camp.id, owner.puzzle_hash, [item])

        prepared, _ = reversed_spend(d, claim_of(self.alice, t.nft), claim_of(self.carol, t.third))
        self.w.sim.spend_coins([*prepared.spends, *nft_spends], [self.alice.sk, self.carol.sk])  # accepted
        self.assertTrue(self.svc.follow())
        self.read_back()

    def test_one_action_with_runs_listed_backwards(self):
        """A single claim_nfts action: its first run spends the slot its second run creates."""
        t = self.t
        self.post()
        d = self.svc.d
        h = self.w.h
        c = self.w.clvm
        owners = [(self.alice, t.nft), (self.carol, t.third)]
        nft_spends = []
        for owner, nft in owners:
            says = nb.consent_conditions(d, self.camp.id, [nft.info.launcher_id], owner.puzzle_hash)
            c.spend_nft(nft, c.standard_spend(owner.pk, c.delegated_spend(
                [c.create_coin(owner.puzzle_hash, 1, c.list([c.atom(owner.puzzle_hash)])),
                 *(to_program(c, x) for x in says)])))
            nft_spends += list(c.coin_spends())

        def payee(owner, nft):
            row = self.svc.nft_rows(self.camp.id, [nft.info.launcher_id], h)[0]
            return nb.Payee(owner.puzzle_hash, [nb.Item(nft.info.launcher_id, nft.info.inner_puzzle_hash(),
                                                        row.cumulative, row.proof)])

        a, b = payee(*owners[0]), payee(*owners[1])
        mark = d._mark()
        second = nb.claim_together(d, h, self.camp.id, [b])
        d.apply(d.prepare([second]))
        after = dict(d.claims), dict(d.nft_claims)
        first = nb.claim_together(d, h, self.camp.id, [a])
        d._rewind(mark)
        runs_first, runs_second = first.action.solution[3], second.action.solution[3]

        def repay(runs, place):  # payee place inside each item
            out = []
            for kind, body in runs:
                if kind == nb.OWN:
                    raise AssertionError("first claims only")
                key, (claimed, (nxt, items)) = body
                out.append((kind, (key, (claimed, (nxt, [(place, i[1]) for i in items])))))
            return out

        action = nb.Action(nb.LEAF, [h, self.camp.id, [a.to, b.to], repay(runs_first, 0) + repay(runs_second, 1)])
        combined = d.prepare([LeafCall(action)])
        # One action, so its slot spends come from both sets of records.
        messages = combined.per_action[0]
        now = d.claims, d.nft_claims
        d.claims, d.nft_claims = after
        eph, _ = d._slot_spends([messages])
        d.claims, d.nft_claims = now
        real, _ = d._slot_spends([messages])
        want = {}
        for s in [*real, *eph]:
            want.setdefault(s.coin.puzzle_hash, s)  # one coin per slot puzzle: the confirmed one if there is one
        spends = combined.spends[:2] + list(want.values())
        self.w.sim.spend_coins([*spends, *nft_spends], [self.alice.sk, self.carol.sk])
        self.assertTrue(self.svc.follow())
        self.read_back()


class TestForgedNftSpend(ts.ServiceTest):
    """A coin that only looks like somebody's NFT is refused at intake, and does not touch their claim."""

    def forged(self, attacker, victim_nft, ids):
        """A claim for the victim's NFT from somebody who never held it. The coin is a fresh 1 mojo coin
        at singleton(victim launcher, attacker's own inner puzzle): it can never be spent."""
        c, d = self.w.clvm, self.svc.d
        launcher = victim_nft.info.launcher_id
        says = nb.consent_conditions(d, self.camp.id, ids, attacker.puzzle_hash)
        inner = c.standard_spend(attacker.pk, c.delegated_spend(
            [c.create_coin(attacker.puzzle_hash, 1, None), *(to_program(c, x) for x in says)]))
        struct = to_program(c, (Constants.singleton_top_layer_v1_1_hash(), (launcher, Constants.singleton_launcher_hash())))
        full = c.singleton_top_layer_v1_1().curry([struct, inner.puzzle])
        coin = self.w.sim.new_coin(full.tree_hash(), 1)
        solution = to_program(c, [[b"\x11" * 32, b"\x22" * 32, 1], 1, inner.solution])
        fake = CoinSpend(coin, full.serialize(), solution.serialize())
        payer = self.w.sim.new_coin(attacker.puzzle_hash, 10**12)
        c.spend_standard_coin(payer, attacker.pk, c.delegated_spend(
            [c.create_coin(attacker.puzzle_hash, payer.amount - 5 * 400_000_000, None)]))
        spends = [fake, *c.coin_spends()]
        return {"claims": [{"campaign": self.camp.id.hex(), "to": attacker.puzzle_hash.hex(), "nfts": [n.hex() for n in ids]}],
                "spend_bundle": bundle_json(spends, KeySigner([attacker.sk], ADDITIONAL_DATA[ts.NET]).sign(spends))}

    def test_the_forgery_is_refused_and_the_holder_paid(self):
        t = self.t
        self.post()
        bad = self.forged(self.bob, t.nft, [t.nft.info.launcher_id])
        q = self.seq.submit(self.request(self.alice, [t.nft]))
        with self.assertRaisesRegex(ValueError, "not good for the coin it names"):
            self.seq.submit(bad)
        self.assertTrue(self.batch()["pushed"])
        self.assertEqual((self.state_of(q), self.paid(self.alice.puzzle_hash)), ("confirmed", ts.THIRD))

    def test_two_requests_for_one_nft_are_told_apart(self):
        item = nb.Item(b"\x01" * 32, b"\x02" * 32, 5, (0, []))
        one, other = (nb.NftClaimRequest(b"\x03" * 32, (item,), b"\x04" * 32) for _ in range(2))
        self.assertNotEqual(one.key, other.key)

    def test_a_spend_that_names_another_amount(self):
        self.post()
        with self.assertRaisesRegex(ValueError, "not good for the coin it names"):
            self.seq.submit(self.request(self.alice, [self.t.nft], extra=[[73, 3]]))

    def test_a_claim_to_the_reserves_own_address(self):
        """Fable's second finding (tests/test_review_fable.py): it could stop everybody's batch for a round."""
        self.post()
        with self.assertRaisesRegex(ValueError, "the distributor's own reserve"):
            self.seq.submit(self.request(self.alice, [self.t.nft], to=self.svc.d.reserve_ph))

    def test_a_request_too_big_for_any_batch(self):
        self.post()
        with mock.patch("flpcr.service.sequencer.MAX_REQUEST_COST", 200_000_000):
            with self.assertRaisesRegex(ValueError, "more than one transaction holds"):
                self.seq.submit(self.request(self.alice, [self.t.nft]))


class TestPerNftOnAnOrdinaryDistributor(unittest.TestCase):
    """A campaign that pays NFTs on a distributor with no action to pay them is not scored."""

    def test_it_is_refused(self):
        op = OperatorKey(SecretKey.from_seed(bytes([7]) * 32).derive_synthetic())
        t = base.World()
        world = base.SimWorld
        base.SimWorld = lambda **kw: world(engine_ph=op.puzzle_hash, **kw)  # NO extra leaves
        try:
            t.setUp()
        finally:
            base.SimWorld = world
        w = t.w
        w.wallets[op.puzzle_hash] = types.SimpleNamespace(sk=op.secret, pk=op.public_key, puzzle_hash=op.puzzle_hash)
        w.sim.new_coin(op.puzzle_hash, 10**13)
        svc = CampaignService(SimChain(w.sim), w.launcher_id, ts.NET, lambda cs: t.src, operator=op, every=10,
                              puzzles_factory=lambda: Puzzles(Clvm()), manifests_dir=pathlib.Path(tempfile.mkdtemp()))
        with self.assertRaisesRegex(ValueError, "has no action for"):
            svc.boot()


if __name__ == "__main__":
    unittest.main()

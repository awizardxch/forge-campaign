"""claim_nfts.rue on the simulator: many NFTs, one payment, only to whoever holds them."""

import dataclasses
import random
import unittest

try:
    from chia_wallet_sdk import Coin, CoinSpend

    from flpcr.chain import nft_batch as nb
    from flpcr.chain.driver import Action, LeafCall

    HAVE_CHAIN = True
except (ImportError, FileNotFoundError):  # pragma: no cover
    HAVE_CHAIN = False

from flpcr.merkle import build_tree
from tests import test_nft_rewards as base


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestBatch(unittest.TestCase):
    ASSET = bytes(32)
    PAD = 0  # leaves of other NFTs in the root

    def setUp(self):
        self.t = t = base.World()
        t.ASSET = self.ASSET
        world = base.SimWorld
        base.SimWorld = lambda **kw: world(pays_nfts=True, **kw)
        try:
            t.setUp()
        finally:
            base.SimWorld = world
        self.w, self.c = t.w, t.w.clvm

    def root(self, end, campaigns=None):
        """The engine's root for the campaigns, among other NFTs' leaves."""
        t, w = self.t, self.w
        w.advance_to(end + 1)
        t.state, root = base.run_epoch(t.state, campaigns or [t.camp], t.src, end)
        self.owed = {}
        for cl in root.claims:
            self.owed[cl.campaign_id, cl.puzzle_hash] = cl.cumulative
        if getattr(self, "zero", None):
            self.owed = {k: 0 if k[1] == self.zero else v for k, v in self.owed.items()}
        leaves = {k: nb.nft_leaf(w.launcher_id, *k, cum) for k, cum in self.owed.items()}
        rng = random.Random(7)
        tree, proofs = build_tree(sorted([*leaves.values(), *(rng.randbytes(32) for _ in range(self.PAD))]))
        self.proofs = {k: proofs[x] for k, x in leaves.items()}
        root = dataclasses.replace(root, root=tree)
        w.post(root, totals={k: self.cap for k in root.totals} if getattr(self, "cap", None) else None)
        w.advance_to(w.h + base.LEAD + w.cfg.dispute_blocks)

    def item(self, nft, camp=None):
        k = ((camp or self.t.camp).id, nft.info.launcher_id)
        return nb.Item(k[1], nft.info.inner_puzzle_hash(), self.owed[k], self.proofs[k])

    def sign_all(self, owner, nfts, to, **kw):
        return [self.sign(owner, n, to, beside=nfts, **kw)[0] for n in nfts]

    def sign(self, owner, nft, to, camps=None, beside=None, trusting=False):
        c = self.c
        ids = [n.info.launcher_id for n in beside or [nft]]
        says = [s for x in camps or [self.t.camp] for s in nb.consent_conditions(self.w.d, x.id, ids, to)[:1 if trusting else 2]]
        moved = c.spend_nft(nft, c.standard_spend(owner.pk, c.delegated_spend(
            [c.create_coin(owner.puzzle_hash, 1, c.list([c.atom(owner.puzzle_hash)])), *(base.to_program(c, x) for x in says)])))
        return list(c.coin_spends()), moved

    def call(self, nfts, to, camp=None):
        camp = camp or self.t.camp
        return nb.claim_nfts(self.w.d, self.w.h, camp.id, to, [self.item(n, camp) for n in nfts])

    def push(self, calls, spends, *owners):
        prepared = self.w.d.prepare(calls)
        self.assertEqual(prepared.unresolved, [])
        self.w.sim.spend_coins([*prepared.spends, *spends], [o.sk for o in owners])
        self.w.d.apply(prepared)
        return prepared

    def claim(self, owner, nfts, to=None):
        to = to or owner.puzzle_hash
        spends, moved = [], []
        for n in nfts:
            s, m = self.sign(owner, n, to, beside=nfts)
            spends += s
            moved.append(m)
        before = self.w.balance(to)
        self.push([self.call(nfts, to)], spends, owner)
        return self.w.balance(to) - before, moved

    def chain_is_whole(self):
        """The driver's slots, which are the chain's, are one sorted list of each kind."""
        links = [(k, r.next) for k, r in sorted(self.w.d.nft_claims.items())]
        self.assertEqual([n for _, n in links], [k for k, _ in links[1:]] + [b"\xff" * 32])
        keys = sorted(self.w.d.claims)
        for a, b in zip(keys, keys[1:]):
            self.assertEqual((self.w.d.claims[a].right, self.w.d.claims[b].left), (b, a))

    def refused(self, why, fn, *args):
        reserve = self.w.reserve_on_chain()
        with self.assertRaises(ValueError) as ctx:
            fn(*args)
        self.assertIn(why, str(ctx.exception))
        self.assertEqual(self.w.reserve_on_chain(), reserve)

    # --- honest ---

    def test_two_nfts_one_payment_then_again_and_a_neighbour(self):
        t = self.t
        self.root(t.camp.start + 20)
        paid, (a, b) = self.claim(t.alice, [t.nft, t.second])
        self.assertEqual(paid, 2 * 97_000)
        self.chain_is_whole()
        self.root(t.camp.end)
        self.assertEqual(self.claim(t.alice, [a, b])[0], 2 * 194_000)
        self.assertEqual(self.claim(t.carol, [t.third], to=base.C)[0], 291_000)
        self.chain_is_whole()
        self.assertEqual(self.w.state().campaign(t.camp.id).claimed, 873_000)

    def test_insert_beside_slots_that_claim_again(self):
        """One run mixing all three kinds of node."""
        t = self.t
        self.root(t.camp.start + 20)
        for first, second in ((t.nft, t.second),):
            _, (a,) = self.claim(t.alice, [first])
        self.root(t.camp.end)
        self.assertEqual(self.claim(t.alice, [a, second])[0], 194_000 + 291_000)
        self.chain_is_whole()

    def test_the_new_holder_gets_it_all(self):
        t = self.t
        self.root(t.camp.end)
        moved = t.move(t.alice, t.nft, t.bob)
        self.assertEqual(self.claim(t.bob, [moved])[0], 291_000)

    def test_two_campaigns_on_one_signature_and_equal_payments_refused_together(self):
        t = self.t
        other = t.launch(amount=1_800_000, nonce=1)
        camps = [t.camp, other]
        self.root(max(x.end for x in camps), camps)
        spends, _ = self.sign(t.alice, t.nft, t.alice.puzzle_hash, camps)
        before = self.w.balance(t.alice.puzzle_hash)
        # Both insert next to the same slots, so each has its own generation, in one bundle.
        d, mark = self.w.d, None
        first = d.prepare([self.call([t.nft], t.alice.puzzle_hash, t.camp)])
        mark = d._mark()
        d.apply(first)
        second = d.prepare([self.call([t.nft], t.alice.puzzle_hash, other)])
        self.w.sim.spend_coins([*first.spends, *second.spends, *spends], [t.alice.sk])
        d.apply(second)
        self.assertEqual(self.w.balance(t.alice.puzzle_hash) - before, 291_000 + 582_000)

    def test_a_signed_claim_survives_another_claim_and_a_new_root(self):
        t = self.t
        self.root(t.camp.start + 20)
        spends, _ = self.sign(t.alice, t.nft, t.alice.puzzle_hash)
        self.claim(t.carol, [t.third])
        self.root(t.camp.end)
        before = self.w.balance(t.alice.puzzle_hash)
        self.push([self.call([t.nft], t.alice.puzzle_hash)], spends, t.alice)
        self.assertEqual(self.w.balance(t.alice.puzzle_hash) - before, 291_000)

    # --- theft ---

    def test_past_holder_other_nft_and_no_nft_refused(self):
        t = self.t
        self.root(t.camp.end)
        old, _ = self.sign(t.alice, t.nft, t.alice.puzzle_hash)
        t.move(t.alice, t.nft, t.bob)
        call = self.call([t.nft], t.alice.puzzle_hash)
        self.refused("Simulator error", self.push, [call], old, t.alice)
        self.refused("MessageNotSentOrReceived", self.push, [call], [])
        # Carol's own NFT says it, about this one
        c = self.c
        says = nb.consent_conditions(self.w.d, t.camp.id, [t.nft.info.launcher_id], t.carol.puzzle_hash)[0]
        c.spend_nft(t.third, c.standard_spend(t.carol.pk, c.delegated_spend([c.create_coin(
            t.carol.puzzle_hash, 1, c.list([c.atom(t.carol.puzzle_hash)])), base.to_program(c, says)])))
        spends = list(c.coin_spends())
        for inner in (t.nft, t.third):
            it = dataclasses.replace(self.item(t.nft), inner=inner.info.inner_puzzle_hash())
            call = nb.claim_nfts(self.w.d, self.w.h, t.camp.id, t.carol.puzzle_hash, [it])
            self.refused("MessageNotSentOrReceived", self.push, [call], spends, t.carol)

    def test_no_redirect_no_dropped_nft_no_second_payment(self):
        t = self.t
        self.root(t.camp.end)
        to = t.alice.puzzle_hash
        both = [t.nft, t.second]
        s1, m1 = self.sign(t.alice, t.nft, to, beside=both)
        s2, m2 = self.sign(t.alice, t.second, to, beside=both)
        self.refused("AssertPuzzleAnnouncementFailed", self.push, [self.call([t.nft, t.second], t.carol.puzzle_hash)], s1 + s2, t.alice)
        self.refused("AssertPuzzleAnnouncementFailed", self.push, [self.call([t.nft], to)], s1 + s2, t.alice)
        self.push([self.call([t.nft, t.second], to)], s1 + s2, t.alice)
        self.refused("clvm raise", self.claim, t.alice, [m1, m2])

    def test_a_relayer_cannot_leave_an_nft_out(self):
        """A mode 16 message can be received by any coin. The relayer pays one NFT and takes the other's
        message with a coin of their own, so that NFT would be spent and not paid."""
        t = self.t
        self.root(t.camp.end)
        to = t.alice.puzzle_hash
        both = [t.nft, t.second]
        ids = [n.info.launcher_id for n in both]
        says = nb.consent_conditions(self.w.d, t.camp.id, ids, to)[0]
        take = lambda *nfts: self.w.keys.spend(self.w.sim.new_coin(self.w.keys.ph("sink"), 1), "sink",  # noqa: E731
                                               [[67, 16, says[2], n.coin.puzzle_hash] for n in nfts])
        s1, s2 = self.sign_all(t.alice, both, to)
        self.refused("AssertPuzzleAnnouncementFailed", self.push, [self.call([t.nft], to)], [*s1, *s2, take(t.second)], t.alice)
        # Without the assertion the messages alone still hold: each names both NFTs.
        s1, s2 = self.sign_all(t.alice, both, to, trusting=True)
        self.refused("MessageNotSentOrReceived", self.push, [self.call([t.nft], to)], [*s1, *s2, take(t.second)], t.alice)
        # The assertion is for this: every message taken, nothing paid.
        s1, s2 = self.sign_all(t.alice, both, to)
        self.refused("AssertPuzzleAnnouncementFailed", self.w.sim.spend_coins, [*s1, *s2, take(*both)], [t.alice.sk])

    def test_a_wrong_amount_or_campaign_is_not_in_the_root(self):
        t = self.t
        self.root(t.camp.end)
        it = dataclasses.replace(self.item(t.nft), cumulative=291_001)
        self.refused("clvm raise", self.w.d.prepare, [nb.claim_nfts(self.w.d, self.w.h, t.camp.id, base.C, [it])])

    # --- several holders in one action ---

    def together(self, *claims, camp=None):
        """claims: (to, [nfts]) each."""
        return nb.claim_together(self.w.d, self.w.h, (camp or self.t.camp).id,
                                 [nb.Payee(to, [self.item(n, camp) for n in nfts]) for to, nfts in claims])

    def test_holders_share_an_action_and_each_signs_only_their_own(self):
        """Alice's two NFTs, Bob's and Carol's all fall in one gap, in whatever order their keys have."""
        t, w = self.t, self.w
        self.root(t.camp.start + 20)
        bobs = t.move(t.alice, t.second, t.bob)
        claims = [(t.carol.puzzle_hash, t.carol, [t.third]), (t.alice.puzzle_hash, t.alice, [t.nft]), (base.C, t.bob, [bobs])]
        self.share(claims, [97_000, 97_000, 97_000])
        self.root(t.camp.end)
        a, b, c = (self.moved[n.info.launcher_id] for n in (t.nft, bobs, t.third))
        b = t.move(t.bob, b, t.alice)
        self.share([(t.alice.puzzle_hash, t.alice, [a, b]), (base.C, t.carol, [c])], [388_000, 194_000])
        self.assertEqual(w.state().campaign(t.camp.id).claimed, 873_000)
        self.assertEqual(w.reserve_on_chain(), w.state().reserve)

    def share(self, claims, want):
        signed, self.moved = [], {}
        for to, owner, nfts in claims:
            for n in nfts:
                s, m = self.sign(owner, n, to, beside=nfts)
                signed += s
                self.moved[n.info.launcher_id] = m
        before = [self.w.balance(to) for to, _, _ in claims]
        self.push([self.together(*((to, nfts) for to, _, nfts in claims))], signed, *(o for _, o, _ in claims))
        self.assertEqual([self.w.balance(to) - x for (to, _, _), x in zip(claims, before)], want)
        self.chain_is_whole()

    def test_nobody_is_paid_for_another_holders_nft(self):
        """Whoever builds the action chooses the places. Any other sharing is another claim id."""
        t = self.t
        self.root(t.camp.end)
        a, c = t.alice.puzzle_hash, t.carol.puzzle_hash
        signed = [*(s for x in self.sign_all(t.alice, [t.nft, t.second], a) for s in x), *self.sign(t.carol, t.third, c)[0]]
        for name, claims in {
            "one of Alice's to Carol": [(a, [t.nft]), (c, [t.second, t.third])],
            "all to Carol": [(c, [t.nft, t.second, t.third])],
            "Alice's paid in two": [(a, [t.nft]), (a, [t.second, t.third])],
            "swapped": [(c, [t.nft, t.second]), (a, [t.third])],
            "Alice left out": [(c, [t.third])],
            "one of hers left out": [(a, [t.nft]), (c, [t.third])],
        }.items():
            with self.subTest(name):
                self.refused("AssertPuzzleAnnouncementFailed", self.push, [self.together(*claims)], signed, t.alice, t.carol)
        # One holder who did not sign holds up only this action.
        self.refused("MessageNotSentOrReceived", self.push, [self.together((a, [t.nft, t.second]), (c, [t.third]))],
                     [s for x in self.sign_all(t.alice, [t.nft, t.second], a) for s in x], t.alice)
        self.push([self.together((a, [t.nft, t.second]), (c, [t.third]))], signed, t.alice, t.carol)

    def test_places(self):
        """Every item is for a payee in the list, and every payee has an item."""
        t, d = self.t, self.w.d
        self.root(t.camp.end)
        lo, hi = bytes(32), b"\xff" * 32
        val = lambda place: self.item(t.nft).value(place)  # noqa: E731
        run = lambda place: [(nb.LINK, (lo, (0, (hi, [val(place)]))))]  # noqa: E731
        self.raw(run(0))
        for name, place, payees in (("past the end", 1, [base.C]), ("before the start", -1, [base.C]), ("spelled 0x00", b"\x00", [base.C]),
                                    ("nobody to pay", 0, []), ("a payee with nothing", 0, [base.C, t.bob.puzzle_hash]),
                                    ("a payee with nothing, first", 1, [base.C, t.bob.puzzle_hash])):
            with self.subTest(name):
                self.refused("clvm raise", self.raw, run(place), payees)

    def test_no_nft_is_marked_paid_without_a_payment(self):
        """Anyone can build an action. An item that is for no payee would have its slot say it was paid, and its
        holder, who signed nothing, would lose it."""
        t = self.t
        self.root(t.camp.end)
        lo, hi = bytes(32), b"\xff" * 32
        mine, theirs = t.nft, t.third
        key = lambda n: self.w.d.claim_key(t.camp.id, n.info.launcher_id)  # noqa: E731
        for place in (1, -1, 7):
            items = [self.item(n).value(0 if n is mine else place) for n in sorted((mine, theirs), key=key)]
            with self.subTest(place=place):
                self.refused("clvm raise", self.raw, [(nb.LINK, (lo, (0, (hi, items))))])
        self.refused("clvm raise", self.raw, [], [])  # nor is there an action that does nothing

    def test_a_claimed_nft_cannot_say_it_was_paid_less(self):
        t, d = self.t, self.w.d
        self.root(t.camp.start + 20)
        _, (nft,) = self.claim(t.alice, [t.nft])
        self.root(t.camp.end)
        rec = d.nft_claims[d.claim_key(t.camp.id, nft.info.launcher_id)]
        spends, _ = self.sign(t.alice, nft, base.C)
        for claimed in (0, 1, 96_999):
            made_up = self.raw([(nb.OWN, (self.item(nft).value(), (claimed, (rec.next, []))))])
            self.assertTrue(made_up.unresolved)
            self.refused("Simulator error", self.w.sim.spend_coins, [*made_up.spends, *spends], [t.alice.sk])
        self.assertEqual(self.claim(t.alice, [nft])[0], 194_000)

    def test_first_claims_after_a_slot_that_claims_again(self):
        """The lowest key claims, then again together with one that comes after it, then all three. Each claim
        spends the slots the one before made, so the links on chain are the driver's."""
        t = self.t
        t.third = t.move(t.carol, t.third, t.alice)
        low, mid, high = sorted((t.nft, t.second, t.third), key=lambda n: self.w.d.claim_key(t.camp.id, n.info.launcher_id))
        total = 0
        nfts = []
        for end, more in ((t.camp.start + 20, [low]), (t.camp.start + 40, [high]), (t.camp.end, [mid])):
            self.root(end)
            paid, nfts = self.claim(t.alice, nfts + more)
            total += paid
            self.chain_is_whole()
        self.assertEqual(total, sum(self.owed.values()))

    def test_one_address_twice(self):
        """Two claims for one address: fine for different amounts; equal ones would be one coin."""
        t = self.t
        self.root(t.camp.end)
        x = base.C
        call = self.together((x, [t.nft]), (x, [t.third]))
        self.refused("one coin id", self.w.d.prepare, [call])
        signed = [*(s for y in self.sign_all(t.alice, [t.nft, t.second], x) for s in y), *self.sign(t.carol, t.third, x)[0]]
        before = self.w.balance(x)
        self.push([self.together((x, [t.nft, t.second]), (x, [t.third]))], signed, t.alice, t.carol)
        self.assertEqual(self.w.balance(x) - before, 873_000)

    # --- lists somebody made up ---

    def raw(self, segs, payees=(base.C,)):
        return self.w.d.prepare([LeafCall(Action(nb.LEAF, [self.w.h, self.t.camp.id, list(payees), segs]))])

    def test_made_up_order_and_amounts(self):
        """Runs only the leaf's own rules can refuse: each names slots that are not on chain, which consensus
        would also refuse, so the leaf is run alone."""
        t, d = self.t, self.w.d
        self.root(t.camp.end)
        key = lambda n: d.claim_key(t.camp.id, n.info.launcher_id)  # noqa: E731
        low, mid, high = sorted((t.nft, t.second, t.third), key=key)
        lo, hi = bytes(32), b"\xff" * 32
        val = lambda n: self.item(n).value()  # noqa: E731
        own = lambda n, claimed, nxt, *new: (nb.OWN, (val(n), (claimed, (nxt, [val(x) for x in new]))))  # noqa: E731
        link = lambda k, nxt, *new: (nb.LINK, (k, (0, (nxt, [val(x) for x in new]))))  # noqa: E731
        self.raw([link(lo, key(high), low, mid), own(high, 5, hi)])  # in order: the leaf alone allows it
        for name, segs in {
            "past the next slot": [link(lo, key(mid), high)],
            "before the slot": [link(key(mid), hi, low)],
            "at the slot": [link(key(mid), hi, mid)],
            "at the next slot": [link(lo, key(mid), mid)],
            "out of order": [link(lo, hi, high, low)],
            "twice": [link(lo, hi, mid, mid)],
            "before its own slot": [own(mid, 5, hi, low)],
            "past the slot after its own": [own(low, 5, key(mid), high)],
            "its own again": [own(mid, 5, hi, mid)],
            "claimed more than is owed": [own(high, 291_001, hi)],
            "claimed all that is owed": [own(high, 291_000, hi)],
            "a slot written back as it was": [link(lo, hi)],
            "that, beside a claim": [link(lo, key(mid)), own(mid, 5, hi)],
            "an unknown kind": [(2, link(lo, hi, mid)[1])],
            "nothing": [],
        }.items():
            with self.subTest(name):
                self.refused("clvm raise", self.raw, segs)
        self.raw([link(lo, hi, mid)])
        self.refused("clvm raise", self.raw, [link(lo, hi, mid)], [base.C[:31]])

    def test_an_ordinary_claim_slot_is_not_one_of_these(self):
        """The ordinary list's first slot is a coin of the same puzzle on chain: (0x00.., 0, left . right).
        Named as an NFT slot whose `next` is that pair, it would be a second start for this list."""
        t, d = self.t, self.w.d
        self.root(t.camp.end)
        rec = d.claims[bytes(32)]
        pair = (rec.left, rec.right)
        fake = nb.sha256tree((bytes(32), (0, pair)))
        self.assertEqual(d.slot_1st.curry([self.c.atom(fake)]).tree_hash(), d.claim_slot_puzzle(bytes(32), rec).tree_hash())
        for name, run in {"first claim": (nb.LINK, (bytes(32), (0, (pair, [self.item(t.nft).value()])))),
                          "again": (nb.OWN, (self.item(t.nft).value(), (0, (pair, []))))}.items():
            with self.subTest(name):
                self.refused("strlen requires an atom", self.raw, [run])

    def test_a_root_that_owes_nothing_or_too_much(self):
        t = self.t
        self.zero, self.cap = t.nft.info.launcher_id, 500_000
        self.root(t.camp.end)
        self.refused("clvm raise", self.w.d.prepare, [self.call([t.nft, t.second], base.C)])  # one owes 0
        self.claim(t.alice, [t.second])
        # The leaves add up to more than the total the root names: refused past it.
        self.refused("clvm raise", self.w.d.prepare, [self.call([t.third], base.C)])

    def test_made_up_runs(self):
        t, d = self.t, self.w.d
        self.root(t.camp.start + 20)
        self.claim(t.alice, [t.nft])
        self.claim(t.carol, [t.third])
        self.root(t.camp.end)
        # An NFT that has claimed, claimed as if for the first time from a slot that skips it: no such coin.
        made_up = self.raw([(nb.LINK, (bytes(32), (0, (b"\xff" * 32, [self.item(t.nft).value()]))))])
        self.assertTrue(made_up.unresolved)
        self.assertIn(d.claim_key(t.camp.id, t.nft.info.launcher_id), d.nft_claims)
        spends, _ = self.sign(t.alice, t.nft, base.C)
        self.refused("Simulator error", self.w.sim.spend_coins, [*made_up.spends, *spends], [t.alice.sk])


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestBatchCat(TestBatch):
    ASSET = base.CAT_ASSET


if __name__ == "__main__":
    unittest.main()

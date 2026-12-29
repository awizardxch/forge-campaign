"""Second round against claim_nfts.rue: only what the one-way NFT list, several payees and the new init added.
Every test is an attack that must be refused, or a control showing the path it uses is open."""

import dataclasses
import random
import unittest

try:
    from flpcr.chain import nft_batch as nb
    from flpcr.chain.auth import ByMessage
    from flpcr.chain.driver import Action
    from flpcr.merkle import build_tree, claim_leaf

    HAVE_CHAIN = True
except (ImportError, FileNotFoundError):  # pragma: no cover
    HAVE_CHAIN = False

from tests import test_nft_attacks_fable as A
from tests import test_nft_rewards as base

LO, HI, OWED = A.LO, A.HI, A.OWED


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class Attack2(unittest.TestCase):
    ASSET = bytes(32)

    def setUp(self):
        self.a = a = A.Attack("test_spellings")
        a.ASSET = self.ASSET
        a.setUp()
        self.b, self.t, self.w, self.d = a.b, a.t, a.w, a.d
        self.alice, self.bob, self.carol = a.alice, a.bob, a.carol

    def root_with_an_address(self, address, cumulative):
        """The batch test's root, with one ordinary leaf beside the NFT leaves."""
        b, t, w = self.b, self.t, self.w
        end = t.camp.end
        w.advance_to(end + 1)
        t.state, root = base.run_epoch(t.state, [t.camp], t.src, end)
        b.owed = {(cl.campaign_id, cl.puzzle_hash): cl.cumulative for cl in root.claims}
        leaves = {k: nb.nft_leaf(w.launcher_id, *k, cum) for k, cum in b.owed.items()}
        plain = claim_leaf(w.launcher_id, t.camp.id, address, cumulative)
        tree, proofs = build_tree(sorted([*leaves.values(), plain]))
        b.proofs = {k: proofs[x] for k, x in leaves.items()}
        w.post(dataclasses.replace(root, root=tree))
        w.advance_to(w.h + base.LEAD + w.cfg.dispute_blocks)
        return proofs[plain]

    def messages(self, call):
        return [s for m in call.messages for s in self.w.send(m.sender, m.message, m.mode)]

    # --- one list used as the other ---

    def test_nft_leaf_given_slots_of_the_other_lists(self):
        t, a = self.t, self.a
        self.b.root(t.camp.end)
        rec = self.d.claims[LO]
        for name, run in {
            "the ordinary first slot, first claim": a.link(LO, 0, (rec.left, rec.right), t.nft),
            "the ordinary last slot": a.link(HI, 0, (rec.left, rec.right), t.nft),
            "the ordinary first slot, claiming again": a.own(t.nft, 0, (LO, HI)),
            "a delegation slot's shape": a.link(LO, 0, (0, (LO, HI)), t.nft),
            "an empty next": a.link(LO, 0, b"", t.nft),
        }.items():
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    self.d.simulate([a.action([run], base.C)])
        # An amount that is a pair is copied by the leaf; no such coin exists in either list.
        says, _ = a.nft_spend(self.alice, t.nft, [a.says(t.nft, base.C)])
        spends, _ = a.build([a.action([a.link(LO, (0, LO), HI, t.nft)], base.C)], slots=[a.real(LO, claimed=(0, LO))])
        a.chain_refuses("UnknownUnspent", [*spends, *says], self.alice)

    def test_ordinary_leaf_given_the_nft_lists_first_slot(self):
        """claim.rue inserts an address between LOW and HIGH. Its left neighbor is written (key, claimed, left . right);
        the NFT list's first slot is (key, claimed . next). Whatever is given for `left`, they are different coins."""
        t, a, w, d = self.t, self.a, self.w, self.d
        holder = w.keys.ph("holder")
        proof = self.root_with_an_address(holder, 1_000)
        honest = d.claim(w.h, t.camp.id, holder, 1_000, proof, ByMessage())
        sol = list(honest.action.solution)
        ordinary_high = d._slot_spends(d.simulate([honest.action])[1], None)[0][1]
        for left_left in (LO, b"", HI):
            lie = list(sol)
            lie[6] = [LO, 0, left_left, HI, 0, HI]  # Neighbours
            spends, _ = a.build([Action("claim", lie)], slots=[a.real(LO), ordinary_high])
            a.chain_refuses("MessageNotSentOrReceived", [*spends, *self.messages(honest)])
        # Control: the honest ordinary claim and an NFT claim in one spend; the two lists stay apart and whole,
        # and both count toward the one campaign total.
        signed, _ = self.b.sign(self.alice, t.nft, self.alice.puzzle_hash)
        before = w.balance(holder), w.balance(self.alice.puzzle_hash)
        w.push([self.b.call([t.nft], self.alice.puzzle_hash), d.claim(w.h, t.camp.id, holder, 1_000, proof, ByMessage())],
               extra_builders=[lambda: signed], secret_keys=[self.alice.sk])
        self.assertEqual((w.balance(holder) - before[0], w.balance(self.alice.puzzle_hash) - before[1]), (1_000, OWED))
        self.b.chain_is_whole()
        self.assertEqual(self.b.claim(self.alice, [t.second])[0], OWED)
        self.assertEqual(w.reserve_on_chain(), w.state().reserve)
        with self.assertRaises(ValueError) as ctx:  # 1,000 + three NFTs is past the total the root names
            d.prepare([self.b.call([t.third], base.C)])
        self.assertIn("clvm raise", str(ctx.exception))

    # --- overlapping branches, circles ---

    def test_a_made_up_slot_over_a_claimed_nft(self):
        """An NFT that has its slot is claimed for the first time again, after a slot somebody made up whose
        range holds it. The slot written back is a smaller range, so the made-up one is never created."""
        t, a = self.t, self.a
        self.b.root(t.camp.end)
        _, (nft,) = self.b.claim(self.alice, [t.nft])
        k, to = a.key(nft), base.C
        says, _ = a.nft_spend(self.alice, nft, [a.says(nft, to)])
        for name, key in (("a key just below it", k[:31] + bytes([k[31] - 1]) if k[31] else k[:31]), ("a one-byte key", k[:1]), ("the first slot as it was", LO)):
            with self.subTest(name):
                act = a.action([a.link(key, 0, HI, nft)], to)
                self.d.simulate([act])  # the leaf alone allows it
                for slots in ([a.slot(key, 0, HI)], [a.slot(key, 0, k)], []):  # the slot named; the one it would make; none
                    spends, _ = a.build([act], slots=slots)
                    a.chain_refuses("Simulator error", [*spends, *says], self.alice)

    def test_a_circle_of_two_slots(self):
        """Two runs for one NFT, each spending what the other writes: its slot at the old amount and at the new."""
        t, a = self.t, self.a
        self.b.root(t.camp.start + 20)
        _, (nft,) = self.b.claim(self.alice, [t.nft])
        self.b.root(t.camp.end)
        up = a.own(nft, 97_000, HI)
        a.leaf_refuses([a.action([up, a.own(nft, OWED, HI)], base.C)])  # back down: nothing more is owed
        a.leaf_refuses([a.action([up, a.link(a.key(nft), OWED, HI)], base.C)])  # written back as it is
        a.leaf_refuses([a.action([up], base.C), a.action([a.own(nft, OWED, HI)], base.C)])

    def test_two_generations_two_branches(self):
        """The second generation inserts a different NFT after the first slot as it was before the first one."""
        t, a = self.t, self.a
        self.b.root(t.camp.end)
        to = self.alice.puzzle_hash
        was = self.d.nft_claims[LO]
        nfts = [s for x in (self.b.sign(self.alice, t.nft, to)[0], self.b.sign(self.alice, t.second, base.C)[0]) for s in x]
        stale = lambda: [a.slot(LO, 0, HI, (was.creator_parent, was.creator_inner_ph))]  # noqa: E731
        spends = a.two_generations([a.action([a.link(LO, 0, HI, t.second)], base.C)], stale, nfts)
        a.chain_refuses("DoubleSpend", spends, self.alice)

    # --- several payees ---

    def test_three_payees_books(self):
        t, w, b = self.t, self.w, self.b
        b.root(t.camp.end)
        bobs = t.move(self.alice, t.second, self.bob)
        claims = [(self.alice.puzzle_hash, self.alice, [t.nft]), (self.bob.puzzle_hash, self.bob, [bobs]), (base.C, self.carol, [t.third])]
        signed = [s for to, o, ns in claims for n in ns for s in b.sign(o, n, to, beside=ns)[0]]
        before = [w.balance(to) for to, _, _ in claims]
        b.push([b.together(*((to, ns) for to, _, ns in claims))], signed, self.alice, self.bob, self.carol)
        self.assertEqual(w.state().campaign(t.camp.id).claimed, 3 * OWED)
        self.assertEqual(w.reserve_on_chain(), w.state().reserve)
        self.assertEqual([w.balance(to) - x for (to, _, _), x in zip(claims, before)], [OWED] * 3)
        b.chain_is_whole()

    def test_a_cap_is_for_the_whole_action(self):
        t, b = self.t, self.b
        b.cap = 2 * OWED + 1
        b.root(t.camp.end)
        with self.assertRaises(ValueError) as ctx:
            self.d.prepare([b.together((self.alice.puzzle_hash, [t.nft, t.second]), (base.C, [t.third]))])
        self.assertIn("clvm raise", str(ctx.exception))
        self.d.prepare([b.together((self.alice.puzzle_hash, [t.nft]), (base.C, [t.third]))])

    def test_a_holder_who_copies_anothers_address_and_amount(self):
        """Carol signs for payment to Alice's address. Equal payments are one coin, so the shared action is refused:
        Carol can hold up the action she is in. Alice's own signed claim still lands without her."""
        t, b = self.t, self.b
        b.root(t.camp.end)
        to = self.alice.puzzle_hash
        mine, hers = b.sign(self.alice, t.nft, to)[0], b.sign(self.carol, t.third, to)[0]
        spends, _ = self.a.build([b.together((to, [t.nft]), (to, [t.third])).action])
        self.a.chain_refuses("DuplicateOutput", [*spends, *mine, *hers], self.alice, self.carol)
        before = self.w.balance(to)
        b.push([b.call([t.nft], to)], mine, self.alice)
        self.assertEqual(self.w.balance(to) - before, OWED)

    def test_one_nft_for_two_payees(self):
        """Its holder signs both claims. The second run would need the slot at the old amount again."""
        t, a = self.t, self.a
        self.b.root(t.camp.end)
        x, y = self.alice.puzzle_hash, base.C
        says, _ = a.nft_spend(self.alice, t.nft, [a.says(t.nft, x), a.says(t.nft, y)])
        k = a.key(t.nft)
        item = self.b.item(t.nft)
        runs = [(nb.LINK, (LO, (0, (HI, [item.value(0)])))), (nb.LINK, (LO, (0, (k, [item.value(1)]))))]
        a.leaf_refuses([Action(nb.LEAF, [self.w.h, t.camp.id, [x, y], runs])])
        runs[1] = (nb.OWN, (item.value(1), (0, (HI, []))))
        act = Action(nb.LEAF, [self.w.h, t.camp.id, [x, y], runs])
        for slots in ([a.real(LO), a.slot(k, OWED, HI)], [a.real(LO), a.slot(k, 0, HI)]):
            spends, _ = a.build([act], slots=slots)
            a.chain_refuses("Simulator error", [*spends, *says], self.alice)

    # --- init ---

    def test_init_runs_once_and_starts_one_list(self):
        d, w = self.d, self.w
        self.assertEqual(sorted(d.leaves).count("init"), 1)
        self.assertEqual(d.leaf_hashes["init"], w.puzzles.leaf("init", 3).curry([A.to_program(w.clvm, d.config_value())]).tree_hash())
        self.assertEqual({k: (r.claimed, r.next) for k, r in d.nft_claims.items()}, {LO: (0, HI)})
        with self.assertRaises(ValueError) as ctx:
            d.simulate([Action("init", [w.h])])
        self.assertIn("clvm raise", str(ctx.exception))
        # the first slot never returns to (LOW, 0 . HIGH): once something is in the list, an action naming it finds no coin
        self.b.root(self.t.camp.end)
        self.b.claim(self.alice, [self.t.nft])
        was = d.nft_claims[LO]
        says, _ = self.a.nft_spend(self.alice, self.t.second, [self.a.says(self.t.second, base.C)])
        spends, _ = self.a.build([self.a.first_run(self.t.second, base.C)], slots=[self.a.slot(LO, 0, HI, (was.creator_parent, was.creator_inner_ph))])
        self.a.chain_refuses("UnknownUnspent", [*spends, *says], self.alice)


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class Attack2Cat(Attack2):
    ASSET = base.CAT_ASSET


if __name__ == "__main__":
    unittest.main()

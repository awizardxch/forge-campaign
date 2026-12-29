"""Attempts to break claim_nfts.rue (ATTACK.md). A test named `test_holds_*` shows an attack refused;
`test_finding_*` shows something that gets through."""

import dataclasses
import os
import random
import unittest

from chia_wallet_sdk import Coin, CoinSpend, Constants, Nft, Proof

from flpcr.chain import nft_batch as nb
from flpcr.chain.driver import Action, claim_leaf
from flpcr.merkle import build_tree
from tests import nft_batch_compat  # noqa: F401
from tests import test_nft_batch as T
from tests import test_nft_rewards as base

B = T.TestBatch


class Attack(B):
    def refused(self, why, fn, *args):
        reserve = self.w.reserve_on_chain()
        with self.assertRaises(ValueError) as ctx:
            fn(*args)
        if os.environ.get("WHY"):
            print(self.id().split(".")[-1], "->", str(ctx.exception)[:110])
        self.assertIn(why, str(ctx.exception))
        self.assertEqual(self.w.reserve_on_chain(), reserve)

    # --- an NFT the claimant does not hold ---------------------------------------------

    def forge(self, launcher_id, parent_of_fake):
        """A second 'singleton' of this NFT with the attacker's own inner puzzle `1`."""
        c = self.c
        inner = c.parse("1")
        struct = base.to_program(c, (Constants.singleton_top_layer_v1_1_hash(),
                                     (launcher_id, Constants.singleton_launcher_hash())))
        full = c.singleton_top_layer_v1_1().curry([struct, inner])
        return inner, full

    def steal_with(self, spends, inner, nft_launcher, conditions=()):
        t, w, c = self.t, self.w, self.c
        it = dataclasses.replace(self.item(t.nft), inner=inner.tree_hash())
        call = nb.claim_nfts(w.d, w.h, t.camp.id, t.carol.puzzle_hash, [it])
        prepared = w.d.prepare([call])
        w.sim.spend_coins([*prepared.spends, *spends], [])

    def test_control_the_forging_method_works_for_a_real_launcher(self):
        """The construction below, with the launcher id of the coin actually launched, is accepted: what
        refuses the forgeries is the singleton, not a mistake in how they are built."""
        w, c = self.w, self.c
        launcher = w.sim.new_coin(Constants.singleton_launcher_hash(), 1)
        inner, full = self.forge(launcher.coin_id(), None)
        eve = Coin(launcher.coin_id(), full.tree_hash(), 1)
        launch = CoinSpend(launcher, c.singleton_launcher().serialize(), base.to_program(c, [full.tree_hash(), 1, []]).serialize())
        fake = CoinSpend(eve, full.serialize(), base.to_program(
            c, [[launcher.parent_coin_info, 1], 1, [[51, inner.tree_hash(), 1]]]).serialize())
        w.sim.spend_coins([launch, fake], [])

    def test_holds_forged_eve_singleton_from_another_launcher(self):
        """A fresh coin of the launcher puzzle creates a coin that looks like the NFT's singleton; it is
        then spent with an eve lineage proof and sends the consent."""
        t, w, c = self.t, self.w, self.c
        self.root(t.camp.end)
        L = t.nft.info.launcher_id
        inner, full = self.forge(L, None)
        launcher_ph = Constants.singleton_launcher_hash()
        launcher = w.sim.new_coin(launcher_ph, 1)
        eve = Coin(launcher.coin_id(), full.tree_hash(), 1)
        message = nb.consent_condition(w.launcher_id, t.camp.id, L, t.carol.puzzle_hash)
        says = [message, [51, inner.tree_hash(), 1]]
        launch = CoinSpend(launcher, c.singleton_launcher().serialize(),
                           base.to_program(c, [full.tree_hash(), 1, []]).serialize())
        solution = base.to_program(c, [[launcher.parent_coin_info, 1], 1, says])
        fake = CoinSpend(eve, full.serialize(), solution.serialize())
        self.refused("Simulator error", self.steal_with, [launch, fake], inner, L)

    def test_holds_coin_sent_to_the_nfts_address(self):
        """Any coin can be created at a singleton's puzzle hash; spending it needs a lineage."""
        t, w, c = self.t, self.w, self.c
        self.root(t.camp.end)
        L = t.nft.info.launcher_id
        inner, full = self.forge(L, None)
        for amount, proof in ((1, None), (2, None)):
            coin = w.sim.new_coin(full.tree_hash(), amount)
            says = [nb.consent_condition(w.launcher_id, t.camp.id, L, t.carol.puzzle_hash),
                    [51, inner.tree_hash(), 1]]  # a singleton must recreate itself
            for lineage in ([coin.parent_coin_info, amount], [coin.parent_coin_info, inner.tree_hash(), amount]):
                fake = CoinSpend(coin, full.serialize(), base.to_program(c, [lineage, amount, says]).serialize())
                self.refused("Simulator error", self.steal_with, [fake], inner, L)

    # --- paid twice through the slot list ----------------------------------------------

    def prepare_unchecked(self, calls):
        d = self.w.d
        keep = d._check_collisions
        d._check_collisions = lambda *a: None
        try:
            return d.prepare(calls)
        finally:
            d._check_collisions = keep

    def bundle(self, calls, spends=(), owners=()):
        """What `prepare` builds, without its collision check: every slot spend is resolved from a slot
        on chain or from a coin this very spend creates, as consensus allows."""
        w = self.w
        prepared = self.prepare_unchecked(calls)
        w.sim.spend_coins([*prepared.spends, *spends], [o.sk for o in owners])
        return prepared

    def test_holds_the_same_nft_in_two_actions_of_one_spend(self):
        t = self.t
        self.root(t.camp.end)
        to = t.alice.puzzle_hash
        s1, _ = self.sign(t.alice, t.nft, to)
        calls = [self.call([t.nft], to), self.call([t.nft], t.carol.puzzle_hash)]
        self.refused("Simulator error", self.bundle, calls, s1, [t.alice])

    def test_holds_insert_twice_in_chained_generations(self):
        """Generation 2 built as if generation 1 had not happened."""
        t, w = self.t, self.w
        self.root(t.camp.end)
        to = t.alice.puzzle_hash
        s1, m = self.sign(t.alice, t.nft, to)
        first = w.d.prepare([self.call([t.nft], to)])
        claims = dict(w.d.nft_claims)
        mark = w.d._mark()
        w.d.apply(first)
        after = dict(w.d.nft_claims)
        w.d.nft_claims = claims  # lie: the list as it was, over the new singleton coin
        second = w.d.prepare([self.call([t.nft], to)])
        w.d._rewind(mark)
        s2, _ = self.sign(t.alice, m, to)
        self.refused("Simulator error", w.sim.spend_coins,
                     [*first.spends, *second.spends, *s1, *s2], [t.alice.sk])
        self.assertTrue(after)

    def test_holds_mixed_actions_in_one_spend(self):
        """claim_nfts beside an ordinary claim, a delegation and another claim_nfts: all land, the list
        stays one list and the reserve matches."""
        t, w = self.t, self.w
        self.root(t.camp.end)
        d, to = w.d, t.alice.puzzle_hash
        s1, _ = self.sign(t.alice, t.nft, to)
        s2, _ = self.sign(t.carol, t.third, t.carol.puzzle_hash)
        a = d.prepare([self.call([t.nft], to)])
        mark = d._mark()
        d.apply(a)
        b = d.prepare([self.call([t.third], t.carol.puzzle_hash),
                       d.delegate(w.h, w.keys.ph("owner"), w.keys.ph("hot"), 1)])
        d._rewind(mark)
        d.apply(a)
        senders = [x for m in b.messages for x in w.send(m.sender, m.message, m.mode)]  # to b's singleton coin
        w.sim.spend_coins([*a.spends, *b.spends, *s1, *s2, *senders], [t.alice.sk, t.carol.sk])
        d.apply(b)
        self.chain_is_whole()
        self.assertEqual(w.reserve_on_chain(), w.state().reserve)
        self.assertEqual(w.state().campaign(t.camp.id).claimed, 2 * 291_000)

    # --- a seller who kept a coin of his own at the NFT's address ----------------------

    def nft_spend(self, nft, owner, conditions):
        c = self.c
        c.spend_nft(nft, c.standard_spend(owner.pk, c.delegated_spend(conditions)))
        return list(c.coin_spends())

    def twin(self, amount):
        """Alice sells her NFT to Bob and, in the same spend, leaves a second coin at the NFT's puzzle
        hash (her version of it). Its parent is the genuine NFT, so its lineage proof is genuine too."""
        t, w, c = self.t, self.w, self.c
        self.root(t.camp.end)
        old = t.nft
        ph = t.bob.puzzle_hash
        one = c.parse("1")
        funding = w.sim.new_coin(one.tree_hash(), amount)
        spends = self.nft_spend(old, t.alice, [c.create_coin(ph, 1, c.list([c.atom(ph)])),
                                               c.create_coin(old.coin.puzzle_hash, amount, None)])
        extra = CoinSpend(funding, one.serialize(), c.nil().serialize())
        w.sim.spend_coins([*spends, extra], [t.alice.sk])
        coin = Coin(old.coin.coin_id(), old.coin.puzzle_hash, amount)
        twin = Nft(coin, Proof(old.coin.parent_coin_info, old.info.inner_puzzle_hash(), 1), old.info)
        self.assertIsNotNone(w.sim.coin_state(coin.coin_id()))
        return twin

    def test_holds_even_twin_coin_of_the_nft_cannot_speak_for_it(self):
        t, w, c = self.t, self.w, self.c
        for amount in (2, 4):
            if amount == 4:
                self.setUp()
                t, w, c = self.t, self.w, self.c
            twin = self.twin(amount)
            message = nb.consent_condition(w.launcher_id, t.camp.id, twin.info.launcher_id, t.alice.puzzle_hash)
            conditions = [base.to_program(c, message), c.create_coin(t.alice.puzzle_hash, 1, None)]
            fake = self.nft_spend(twin, t.alice, conditions)
            item = dataclasses.replace(self.item(t.nft), inner=twin.info.inner_puzzle_hash())
            call = nb.claim_nfts(w.d, w.h, t.camp.id, t.alice.puzzle_hash, [item])
            self.refused("Simulator error", self.push, [call], fake, t.alice)
            # control: the same coin spend, told its amount is 1, runs; it is the even amount that stops it
            puzzle = c.deserialize(fake[0].puzzle_reveal)
            lineage, _, inner = c.deserialize(fake[0].solution).to_list()
            puzzle.run(c.list([lineage, c.int(1), inner]), 10**10, False)
            with self.assertRaises(ValueError):
                puzzle.run(c.list([lineage, c.int(amount), inner]), 10**10, False)

    # --- a seller's offer, and a holder who signs without the assertion ------------------

    def test_holds_an_offer_carrying_the_sellers_claim_cannot_be_taken_without_paying_it(self):
        """A consent hidden in the maker's NFT spend: a taker who does not add the distributor spend gets
        an invalid bundle, not an NFT stripped of its rewards."""
        t, w, c = self.t, self.w, self.c
        self.root(t.camp.end)
        ph = t.bob.puzzle_hash
        message = nb.consent_condition(w.launcher_id, t.camp.id, t.nft.info.launcher_id, t.alice.puzzle_hash)
        spends = self.nft_spend(t.nft, t.alice, [base.to_program(c, message), c.create_coin(ph, 1, c.list([c.atom(ph)]))])
        self.refused("Message", w.sim.spend_coins, spends, [t.alice.sk])

    def test_two_claims_signed_apart_can_land_apart(self):
        """Found when a message named one NFT only: a relayer could split a claim signed for two. A message now names
        the whole claim (test_nft_batch, a relayer cannot leave an NFT out), so this shows only two claims
        signed one by one, without the reserve's assertion."""
        t, w, c = self.t, self.w, self.c
        self.root(t.camp.end)
        to = t.alice.puzzle_hash
        spends = []
        for n in (t.nft, t.second):
            message = nb.consent_condition(w.launcher_id, t.camp.id, n.info.launcher_id, to)
            spends += self.nft_spend(n, t.alice, [base.to_program(c, message), c.create_coin(to, 1, c.list([c.atom(to)]))])
        # the relayer's own coin takes the second NFT's message
        sink = w.sim.new_coin(c.parse("1").tree_hash(), 0)
        message = nb.consent_condition(w.launcher_id, t.camp.id, t.second.info.launcher_id, to)
        receive = [67, 16, message[2], t.second.coin.puzzle_hash]
        spends.append(CoinSpend(sink, c.parse("1").serialize(), base.to_program(c, [receive]).serialize()))
        before = w.balance(to)
        self.push([self.call([t.nft], to)], spends, t.alice)
        self.assertEqual(w.balance(to) - before, 291_000)  # half of what was signed for

    # --- other actions in the same spend, and other spellings -------------------------

    def test_holds_claim_then_reclaim_in_one_spend(self):
        """Claim then reclaim in one spend: the creator gets only the rest and the books match."""
        t, w = self.t, self.w
        self.root(t.camp.end)
        d, to = w.d, t.alice.puzzle_hash
        w.advance_to(t.camp.end + base.WINDOW + base.GRACE + 2)
        spends, _ = self.sign(t.alice, t.nft, to)
        p = d.prepare([self.call([t.nft], to), d.reclaim(w.h, t.camp.id)])
        senders = [x for m in p.messages for x in w.send(m.sender, m.message, m.mode)]
        keys = [x.sk for x in w.wallets.values()]
        before = w.balance(to)
        w.sim.spend_coins([*p.spends, *spends, *senders], [t.alice.sk, *keys])
        d.apply(p)
        self.assertEqual(w.balance(to) - before, 291_000)
        self.assertEqual(w.reserve_on_chain(), w.state().reserve)
        self.chain_is_whole()

    def test_holds_claim_after_reclaim_in_one_spend(self):
        """The same two the other way round: the leaf finds no campaign."""
        t, w = self.t, self.w
        self.root(t.camp.end)
        d, to = w.d, t.alice.puzzle_hash
        w.advance_to(t.camp.end + base.WINDOW + base.GRACE + 2)
        claim = self.call([t.nft], to)
        d.prepare([d.reclaim(w.h, t.camp.id)])  # control: the reclaim alone is allowed here
        with self.assertRaises(ValueError):
            d.prepare([d.reclaim(w.h, t.camp.id), claim])

    def test_holds_other_spellings_of_the_same_number(self):
        """A second spelling of an amount is a different leaf and a different slot."""
        t, w = self.t, self.w
        self.root(t.camp.end)
        to = t.alice.puzzle_hash
        self.claim(t.alice, [t.second])
        segs, _ = nb.runs(w.d, t.camp.id, [nb.Payee(to, [self.item(t.nft)])])
        spends, _ = self.sign(t.alice, t.nft, to)
        for where in ("link", "cumulative"):
            bad = []
            for kind, (key, (claimed, (nxt, items))) in segs:
                self.assertEqual(kind, nb.LINK)
                if where == "link":
                    claimed = b"\x00" + claimed.to_bytes(4, "big")
                else:
                    items = [(p, (n, (inner, (b"\x00" + cum.to_bytes(4, "big"), proof)))) for p, (n, (inner, (cum, proof))) in items]
                bad.append((kind, (key, (claimed, (nxt, items)))))
            self.assertNotEqual(bad, segs)
            with self.assertRaises(ValueError):
                self.push_raw(bad, to, spends)

    def push_raw(self, segs, to, spends):
        w = self.w
        p = w.d.prepare([nb.LeafCall(Action("claim_nfts", [w.h, self.t.camp.id, [to], segs]), nft_updates={})])
        w.sim.spend_coins([*p.spends, *spends], [self.t.alice.sk])

    def test_holds_claim_and_post_root_in_the_same_spend(self):
        """An ordinary claim and claim_nfts in one spend, each inserting at the start of its own list, with
        the next root posted beside them. Both orders."""
        for first in ("claim", "claim_nfts"):
            self.setUp()
            t, w = self.t, self.w
            d, to, bob = w.d, t.alice.puzzle_hash, w.keys.ph("owner")  # "bob": a plain address
            w.advance_to(t.camp.end + 1)
            _, root = base.run_epoch(t.state, [t.camp], t.src, t.camp.end)
            L = t.nft.info.launcher_id
            leaves = [nb.nft_leaf(w.launcher_id, t.camp.id, L, 100_000), claim_leaf(w.launcher_id, t.camp.id, bob, 50_000)]
            tree, proofs = build_tree(leaves)
            nft_proof, bob_proof = (proofs[x] for x in leaves)
            w.post(dataclasses.replace(root, root=tree), totals={t.camp.id: 150_000})
            w.advance_to(w.h + base.LEAD + w.cfg.dispute_blocks)
            item = nb.Item(L, t.nft.info.inner_puzzle_hash(), 100_000, nft_proof)
            spends, _ = self.sign(t.alice, t.nft, to)

            def build(which):
                if which == "claim":
                    return d.claim(w.h, t.camp.id, bob, 50_000, bob_proof)
                return nb.claim_nfts(d, w.h, t.camp.id, to, [item])

            one, two = build(first), build("claim_nfts" if first == "claim" else "claim")
            post = w.d.post_root(w.h, root.root_id + 1, root.end, root.end + 10, tree, [(t.camp.id, 150_000)],
                                 sender=None)
            before = (w.balance(to), w.balance(bob))
            self.assertEqual(d.prepare([one, two, post]).unresolved, [])
            w.push([one, two, post], extra_builders=[lambda: spends], secret_keys=[t.alice.sk])
            self.assertEqual((w.balance(to) - before[0], w.balance(bob) - before[1]), (100_000, 50_000))
            self.assertEqual(w.reserve_on_chain(), w.state().reserve)
            self.assertEqual(w.state().campaign(t.camp.id).claimed, 150_000)
            self.chain_is_whole()

    # --- relayer -----------------------------------------------------------------------

    def test_holds_drop_one_of_two_campaigns(self):
        t = self.t
        other = t.launch(amount=1_800_000, nonce=1)
        self.root(max(x.end for x in (t.camp, other)), [t.camp, other])
        spends, _ = self.sign(t.alice, t.nft, t.alice.puzzle_hash, [t.camp, other])
        self.refused("AssertPuzzleAnnouncementFailed", self.push, [self.call([t.nft], t.alice.puzzle_hash)], spends, t.alice)

    def test_holds_two_holders_merged_into_one_payment(self):
        """Two holders who sign the same payout address: the relayer cannot fold them into one action."""
        t = self.t
        self.root(t.camp.end)
        x = base.C
        s1, _ = self.sign(t.alice, t.nft, x)
        s2, _ = self.sign(t.carol, t.third, x)
        self.refused("AssertPuzzleAnnouncementFailed", self.push,
                     [self.call([t.nft, t.third], x)], s1 + s2, t.alice, t.carol)

    def test_finding_a_relayer_can_pay_under_the_previous_root(self):
        """For up to 32 blocks after a new root takes over, an older `h` keeps the old root in force.
        The holder's signature names no amount, so it pays the old, smaller figure. Nothing is lost:
        the rest stays with the NFT."""
        t, w = self.t, self.w
        self.root(t.camp.start + 20)
        old = self.item(t.nft)
        self.root(t.camp.end)
        h = w.state().pending.activates_at - 1
        self.assertGreater(h + 32, w.h + 1)
        to = t.alice.puzzle_hash
        spends, m = self.sign(t.alice, t.nft, to)
        before = w.balance(to)
        self.push([nb.claim_nfts(w.d, h, t.camp.id, to, [old])], spends, t.alice)
        self.assertEqual(w.balance(to) - before, 97_000)
        self.assertEqual(self.claim(t.alice, [m])[0], 194_000)

    def test_finding_a_signed_claim_never_expires(self):
        """A claim the holder signed and believes dead still lands much later, and spends the NFT
        (killing any offer made for it since)."""
        t, w = self.t, self.w
        self.root(t.camp.end)
        to = t.alice.puzzle_hash
        spends, _ = self.sign(t.alice, t.nft, to)
        ph = Constants.settlement_payment_hash()
        c = self.c
        c.spend_nft(t.nft, c.standard_spend(t.alice.pk, c.delegated_spend([c.create_coin(ph, 1, c.list([c.atom(ph)]))])))
        offer = list(c.coin_spends())  # signed later, not broadcast
        w.advance_to(w.h + 150)
        self.push([self.call([t.nft], to)], spends, t.alice)
        with self.assertRaises(ValueError):
            w.sim.spend_coins(offer, [t.alice.sk])

    def test_finding_an_excluded_address_can_still_be_paid(self):
        """claim.rue refuses the campaign's excluded addresses on chain; claim_nfts does not look. An
        excluded holder who buys an NFT collects what earlier holders' time earned it."""
        t, w = self.t, self.w
        banned = t.bob.puzzle_hash
        start = max(w.h + 34, t.camp.start)
        camp = w.campaign("creator", 900_000, start, start + 60, base.Kind.NFT_HOLD, t.did,
                          params=base.Params(per_nft=True, blacklist=frozenset({banned})), claim_window=base.WINDOW, nonce=5)
        w.create(camp, "creator")
        first, t.camp = t.camp, camp
        self.root(camp.end, [first, camp])
        moved = t.move(t.alice, t.nft, t.bob)
        self.assertGreater(self.claim(t.bob, [moved])[0], 0)




def load_tests(loader, tests, pattern):
    names = [n for n in vars(Attack) if n.startswith("test_")]
    return unittest.TestSuite(Attack(n) for n in names)


if __name__ == "__main__":
    unittest.main()

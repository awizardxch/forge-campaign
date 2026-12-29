"""Attempts to break claim_nfts.rue on the simulator. Every test is an attack that must be refused, or a
control showing that the path the attack uses is open (so the refusal is a rule, not a missing coin)."""

import random
import unittest

try:
    from chia_wallet_sdk import Coin, CoinSpend

    from flpcr.chain import nft_batch as nb
    from flpcr.chain.auth import ByMessage
    from flpcr.chain.driver import Action, LeafCall, NftRecord
    from flpcr.chain.values import to_program

    HAVE_CHAIN = True
except (ImportError, FileNotFoundError):  # pragma: no cover
    HAVE_CHAIN = False

from tests import nft_batch_compat  # noqa: F401
from tests import test_nft_batch as B
from tests import test_nft_rewards as base

LO, HI = bytes(32), b"\xff" * 32
OWED = 291_000  # each NFT, at the campaign's end


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class Attack(unittest.TestCase):
    ASSET = bytes(32)

    def setUp(self):
        self.b = b = B.TestBatch("test_the_new_holder_gets_it_all")
        b.ASSET = self.ASSET
        b.setUp()
        self.t, self.w, self.c, self.d = b.t, b.w, b.c, b.w.d
        self.alice, self.bob, self.carol = b.t.alice, b.t.bob, b.t.carol

    # --- pieces ---

    def key(self, nft, camp=None):
        return self.d.claim_key((camp or self.t.camp).id, nft.info.launcher_id)

    def says(self, nft, to, camp=None):
        return nb.consent_condition(self.w.launcher_id, (camp or self.t.camp).id, nft.info.launcher_id, to)

    def paid(self, nfts, to, camp=None):
        return nb.paid_condition(self.d, (camp or self.t.camp).id, [n.info.launcher_id for n in nfts], to)

    def nft_spend(self, owner, nft, conditions, to_ph=None):
        """The NFT's own spend with whatever conditions its holder likes. (spends, the NFT after)."""
        c = self.c
        to_ph = to_ph or owner.puzzle_hash
        after = c.spend_nft(nft, c.standard_spend(owner.pk, c.delegated_spend(
            [c.create_coin(to_ph, 1, c.list([c.atom(to_ph)])), *(to_program(c, x) for x in conditions)])))
        return list(c.coin_spends()), after

    def inner_ph(self):
        return self.d.inner_puzzle(self.d.state).tree_hash()

    def slot(self, key, claimed, nxt, made_by=None, spender=None):
        """An NFT slot's spend. `made_by`: (parent id, inner puzzle hash) of the distributor coin that
        created it; default the coin about to be spent, i.e. a slot created in this very spend."""
        d = self.d
        parent, inner = made_by or (d.coin.parent_coin_info, self.inner_ph())
        puzzle = d.nft_slot_puzzle(key, NftRecord(claimed, nxt, parent, inner))
        creator = Coin(parent, d.full_puzzle_hash_for_inner(inner), 1)
        solution = to_program(self.c, ((parent, (inner, 1)), spender or self.inner_ph()))
        return CoinSpend(Coin(creator.coin_id(), puzzle.tree_hash(), 0), puzzle.serialize(), solution.serialize())

    def real(self, key, spender=None, **lie):
        """The spend of a slot that is on chain, or of that coin with a value somebody made up."""
        rec = self.d.nft_claims[key]
        v = {"claimed": rec.claimed, "next": rec.next, **lie}
        return self.slot(key, v["claimed"], v["next"], (rec.creator_parent, rec.creator_inner_ph), spender)

    def val(self, nft, camp=None):
        return self.b.item(nft, camp).value()

    def own(self, nft, claimed, nxt, *new):
        return (nb.OWN, (self.val(nft), (claimed, (nxt, [self.val(x) for x in new]))))

    def link(self, key, claimed, nxt, *new):
        return (nb.LINK, (key, (claimed, (nxt, [self.val(x) for x in new]))))

    def action(self, segs, to, camp=None):
        return Action(nb.LEAF, [self.w.h, (camp or self.t.camp).id, [to], segs])

    def build(self, actions, slots=None):
        """The distributor's spend for `actions`, without the driver's own refusals. `slots`: the slot
        spends to use; default whichever the driver knows."""
        d = self.d
        new_state, per_action = d.simulate(actions)
        found, _ = d._slot_spends(per_action, None)
        spends = [d._action_layer_spend(actions), *d._reserve_spends(new_state, per_action, ())]
        return spends + (found if slots is None else list(slots)), new_state

    def leaf_refuses(self, actions):
        with self.assertRaises(ValueError) as ctx:
            self.d.simulate(actions)
        self.assertIn("clvm raise", str(ctx.exception))

    def chain_refuses(self, why, spends, *owners):
        balances = [self.w.balance(x.puzzle_hash) for x in (self.alice, self.bob, self.carol)]
        coin = self.d.coin.coin_id()
        with self.assertRaises(ValueError) as ctx:
            self.w.sim.spend_coins(spends, [o.sk for o in owners])
        self.assertIn(why, str(ctx.exception))
        self.assertEqual(balances, [self.w.balance(x.puzzle_hash) for x in (self.alice, self.bob, self.carol)])
        return str(ctx.exception)

    def first_run(self, nft, to):
        """The honest first claim of `nft` into an empty list."""
        return self.action([self.link(LO, 0, HI, nft)], to)

    # --- paid twice: one spend ---

    def test_one_nft_twice_in_one_action(self):
        """Two runs each insert the same NFT after the same slot; its holder sends the message twice."""
        t, to = self.t, self.alice.puzzle_hash
        self.b.root(t.camp.end)
        run = self.link(LO, 0, HI, t.nft)
        nft, _ = self.nft_spend(self.alice, t.nft, [self.says(t.nft, to), self.says(t.nft, to)])
        spends, _ = self.build([self.action([run, run], to)])
        self.chain_refuses("Simulator error", [*spends, *nft], self.alice)
        # ... and with each slot's spend given twice
        spends, _ = self.build([self.action([run, run], to)], slots=[self.real(LO)] * 2)
        self.chain_refuses("Simulator error", [*spends, *nft], self.alice)

    def test_one_slot_in_two_runs(self):
        """Two different NFTs, each inserted after the same slot. Nothing is made twice, so only the slot being
        spent once stops a list with two overlapping branches, in which each could be inserted again."""
        t, to = self.t, self.alice.puzzle_hash
        self.b.root(t.camp.end)
        low, high = sorted((t.nft, t.second), key=self.key)
        nfts = [s for x in self.b.sign_all(self.alice, [low, high], to) for s in x]
        act = [self.action([self.link(LO, 0, HI, low), self.link(LO, 0, HI, high)], to)]
        for slots in ([self.real(LO)], [self.real(LO)] * 2):
            spends, _ = self.build(act, slots=slots)
            self.chain_refuses("Simulator error", [*spends, *nfts], self.alice)
        spends, _ = self.build([act[0]], slots=[self.real(LO)])
        self.chain_refuses("MessageNotSentOrReceived", [*spends, *nfts], self.alice)

    def test_one_nft_two_actions_two_addresses(self):
        """What broke the coin-named design without its guards: two actions in one spend, two addresses."""
        t = self.t
        self.b.root(t.camp.end)
        a, b = self.alice.puzzle_hash, base.C
        nft, _ = self.nft_spend(self.alice, t.nft, [self.says(t.nft, a), self.says(t.nft, b)])
        spends, _ = self.build([self.first_run(t.nft, a), self.first_run(t.nft, b)])
        self.chain_refuses("Simulator error", [*spends, *nft], self.alice)

    def test_second_action_through_the_slot_the_first_made(self):
        """The second action names the slots the first one creates in the same spend."""
        t = self.t
        self.b.root(t.camp.end)
        a, b = self.alice.puzzle_hash, base.C
        k = self.key(t.nft)
        first = self.first_run(t.nft, a)
        # claims again from its own new slot: nothing more is owed
        self.leaf_refuses([first, self.action([self.own(t.nft, OWED, HI)], b)])
        # inserts itself again beside its own new slot: not in order
        self.leaf_refuses([first, self.action([self.link(LO, 0, k, t.nft)], b)])
        self.leaf_refuses([first, self.action([self.link(k, OWED, HI, t.nft)], b)])
        # says its new slot holds 0: the leaf alone allows it. Written back as it is, it is the same coin
        # the first action made; written back with another link, it names a slot nobody made.
        nft, _ = self.nft_spend(self.alice, t.nft, [self.says(t.nft, a), self.says(t.nft, b)])
        made = self.slot(k, OWED, HI)
        spends, _ = self.build([first, self.action([self.own(t.nft, 0, HI)], b)], slots=[self.real(LO), made])
        self.chain_refuses("DuplicateOutput", [*spends, *nft], self.alice)
        other = b"\xff" * 31 + b"\xfe"
        lie = self.action([self.own(t.nft, 0, other)], b)
        spends, _ = self.build([first, lie], slots=[self.real(LO), made])
        self.chain_refuses("MessageNotSentOrReceived", [*spends, *nft], self.alice)
        spends, _ = self.build([first, lie], slots=[self.real(LO), self.slot(k, 0, other)])
        self.chain_refuses("Simulator error", [*spends, *nft], self.alice)

    def test_control_slots_made_and_spent_in_one_spend_pay_once(self):
        """The path those attacks use is open: one action inserts an NFT, and a second run in it spends the
        slots just made to insert another. It pays each once, and the list on chain is the right one."""
        t, to = self.t, self.alice.puzzle_hash
        self.b.root(t.camp.end)
        low, high = sorted((t.nft, t.second), key=self.key)
        kl, kh = self.key(low), self.key(high)
        segs = [
            self.link(LO, 0, HI, low),
            self.link(kl, OWED, HI, high),
        ]
        slots = [self.real(LO), self.slot(kl, OWED, HI)]
        nfts = self.b.sign_all(self.alice, [low, high], to)
        updates = {LO: (0, kl), kl: (OWED, kh), kh: (OWED, HI)}
        prepared = self.d.prepare([LeafCall(self.action(segs, to), nft_updates=updates)])
        spends, _ = self.build([self.action(segs, to)], slots=slots)
        before = self.w.balance(to)
        self.w.sim.spend_coins([*spends, *(s for x in nfts for s in x)], [self.alice.sk])
        self.d.apply(prepared)
        self.assertEqual(self.w.balance(to) - before, 2 * OWED)
        self.assertEqual(self.b.claim(self.carol, [t.third], to=base.C)[0], OWED)  # the driver's list is the chain's
        self.b.chain_is_whole()
        self.assertEqual(self.w.state().campaign(t.camp.id).claimed, 3 * OWED)

    def test_lookalike_slot_coins(self):
        """An NFT that has claimed is inserted again after the slot as it was before it, on a coin the
        attacker made at that slot's address."""
        t = self.t
        self.b.root(t.camp.end)
        was = self.d.nft_claims[LO]
        _, (nft,) = self.b.claim(self.alice, [t.nft])
        d, sim = self.d, self.w.sim
        slots = []
        for key, rec in ((LO, was),):
            puzzle = d.nft_slot_puzzle(key, rec)
            coin = sim.new_coin(puzzle.tree_hash(), 0)
            solution = to_program(self.c, ((rec.creator_parent, (rec.creator_inner_ph, 1)), self.inner_ph()))
            slots.append(CoinSpend(coin, puzzle.serialize(), solution.serialize()))
        to = base.C
        spends, _ = self.build([self.first_run(nft, to)], slots=slots)
        says, _ = self.nft_spend(self.alice, nft, [self.says(nft, to)])
        self.chain_refuses("AssertMyParentIdFailed", [*spends, *says], self.alice)

    # --- paid twice: two generations in one block ---

    def two_generations(self, second_actions, slots, nft_spends, *owners):
        d = self.d
        mark = d._mark()
        first = d.prepare([self.b.call([self.t.nft], self.alice.puzzle_hash)])
        d.apply(first)
        try:
            spends, _ = self.build(second_actions, slots=slots() if callable(slots) else slots)
        finally:
            d._rewind(mark)
        return [*first.spends, *spends, *nft_spends]

    def test_two_generations_one_block_same_nft(self):
        t = self.t
        self.b.root(t.camp.end)
        a, b = self.alice.puzzle_hash, base.C
        nft, _ = self.nft_spend(self.alice, t.nft, [self.says(t.nft, a), self.says(t.nft, b)])
        was = {k: (r.creator_parent, r.creator_inner_ph) for k, r in self.d.nft_claims.items()}
        # the second generation inserts it again after the slot the first one spent
        stale = lambda: [self.slot(LO, 0, HI, was[LO])]  # noqa: E731
        spends = self.two_generations([self.first_run(t.nft, b)], stale, nft)
        self.chain_refuses("Simulator error", spends, self.alice)
        # ... or claims from its new slot as if it held less
        k = self.key(t.nft)
        lie = [self.action([self.own(t.nft, 0, HI)], b)]
        for claimed in (0, OWED):
            made = lambda: [self.slot(k, claimed, HI, (self.d.lineage[0], self.d.lineage[1]))]  # noqa: E731,B023
            spends = self.two_generations(lie, made, nft)
            self.chain_refuses("Simulator error", spends, self.alice)
        # ... and honestly there is nothing more for it
        d, mark = self.d, self.d._mark()
        d.apply(d.prepare([self.b.call([t.nft], a)]))
        with self.assertRaises(ValueError) as ctx:
            d.prepare([self.b.call([t.nft], b)])
        d._rewind(mark)
        self.assertIn("clvm raise", str(ctx.exception))

    def test_seller_and_buyer_in_one_block(self):
        """The seller's coin claims and moves the NFT; the buyer's coin, made in the same block, claims too."""
        t = self.t
        self.b.root(t.camp.end)
        a, b = self.alice.puzzle_hash, self.bob.puzzle_hash
        sold, moved = self.nft_spend(self.alice, t.nft, [self.says(t.nft, a), self.paid([t.nft], a)], to_ph=b)
        bought, _ = self.nft_spend(self.bob, moved, [self.says(moved, b)])
        k = self.key(t.nft)
        d, mark = self.d, self.d._mark()
        first = d.prepare([self.b.call([t.nft], a)])
        d.apply(first)
        with self.assertRaises(ValueError) as ctx:
            d.prepare([self.b.call([moved], b)])
        self.assertIn("clvm raise", str(ctx.exception))
        made = (d.lineage[0], d.lineage[1])
        lie, _ = self.build([self.action([self.own(moved, 0, HI)], b)], slots=[self.slot(k, OWED, HI, made)])
        d._rewind(mark)
        self.chain_refuses("MessageNotSentOrReceived", [*first.spends, *lie, *sold, *bought], self.alice, self.bob)

    def test_control_bought_and_claimed_in_one_block(self):
        """What the design is for: the buyer's coin, made in this block, claims everything in this block."""
        t = self.t
        self.b.root(t.camp.end)
        b = self.bob.puzzle_hash
        sold, moved = self.nft_spend(self.alice, t.nft, [], to_ph=b)
        bought, _ = self.b.sign(self.bob, moved, b)
        before = self.w.balance(b)
        self.b.push([self.b.call([moved], b)], [*sold, *bought], self.alice, self.bob)
        self.assertEqual(self.w.balance(b) - before, OWED)

    # --- spellings, sentinels, kinds of slot ---

    def test_spellings(self):
        t = self.t
        self.b.root(t.camp.start + 20)
        _, (nft,) = self.b.claim(self.alice, [t.nft])
        self.b.root(t.camp.end)
        d, to, k = self.d, base.C, self.key(t.nft)
        run = lambda *nodes: [self.action(list(nodes), to)]  # noqa: E731
        honest = self.own(nft, 97_000, HI)
        d.simulate(run(honest))
        place, (launcher, (inner, (cumulative, proof))) = self.val(nft)
        spelled = lambda cum: (nb.OWN, ((place, (launcher, (inner, (cum, proof)))), (97_000, (HI, []))))  # noqa: E731
        for name, actions in {
            "kind 1 spelled 0x0001": run((b"\x00\x01", honest[1])),
            "kind 0 spelled 0x00": run((b"\x00", self.link(LO, 0, HI, t.second)[1])),
            "the amount with a leading zero": run(spelled(b"\x00" + OWED.to_bytes(3, "big"))),
            "a negative amount owed": run(spelled(-OWED)),
            "an address of 33 bytes": [self.action([honest], to + b"\x00")],
            "an address of 0 bytes": [self.action([honest], b"")],
            "an empty link": run(self.own(nft, 97_000, b"")),
            "a link of 33 bytes": run(self.own(nft, 97_000, HI + b"\xff")),
        }.items():
            with self.subTest(name):
                self.leaf_refuses(actions)
        says, _ = self.nft_spend(self.alice, nft, [self.says(nft, to)])
        also, _ = self.nft_spend(self.alice, t.second, [self.says(t.second, to)])
        k2 = self.key(t.second)
        a = max(x for x in d.nft_claims if x < k2)  # the slot the second NFT goes after
        rec = d.nft_claims[a]
        zero = b"\x00" + (rec.claimed.to_bytes(3, "big") if rec.claimed else b"")
        after = lambda claimed: [self.link(a, claimed, rec.next, t.second)]  # noqa: E731
        d.simulate([self.action(after(rec.claimed), to)])
        # What the leaf alone allows, and no slot on chain answers to: a slot said to hold less (or less
        # than nothing), a number spelled with a leading zero.
        for name, segs, slots, nfts in (
            ("held less", [self.own(nft, 1, HI)], lambda: [self.real(k, claimed=1)], says),
            ("held less than nothing", [self.own(nft, -100_000, HI)], lambda: [self.real(k, claimed=-100_000)], says),
            ("a leading zero", after(zero), lambda: [self.real(a, claimed=zero)], also),
        ):
            with self.subTest(name):
                spends, _ = self.build([self.action(segs, to)], slots=slots())
                self.chain_refuses("Simulator error", [*spends, *nfts], self.alice)

    def test_an_ordinary_claim_cannot_use_an_nft_leaf_or_slot(self):
        """claim.rue, given the NFT's launcher id as the address: its leaf has another tag."""
        t = self.t
        self.b.root(t.camp.end)
        it = self.b.item(t.nft)
        call = self.d.claim(self.w.h, t.camp.id, it.nft, it.cumulative, it.proof, ByMessage())
        with self.assertRaises(ValueError) as ctx:
            self.d.prepare([call])
        self.assertIn("clvm raise", str(ctx.exception))

    def test_nobody_rewrites_slots_without_a_claim(self):
        t = self.t
        self.b.root(t.camp.start + 20)
        self.b.claim(self.alice, [t.nft])
        k = self.key(t.nft)
        for name, nodes in {
            "one slot": [self.link(k, 97_000, HI)],
            "the whole list": [self.link(LO, 0, k), self.link(k, 97_000, HI)],
            "an NFT owed nothing new": [self.own(t.nft, 97_000, HI)],
        }.items():
            with self.subTest(name):
                self.leaf_refuses([self.action(nodes, base.C)])

    # --- what a relayer can do with a signed claim ---

    def test_relayer_lands_one_campaign_of_two(self):
        t = self.t
        other = t.launch(amount=1_800_000, nonce=1)
        camps = [t.camp, other]
        self.b.root(max(x.end for x in camps), camps)
        to = self.alice.puzzle_hash
        signed, _ = self.b.sign(self.alice, t.nft, to, camps)
        says = self.says(t.nft, to, other)
        sink = self.w.sim.new_coin(self.w.keys.ph("sink"), 1)
        taker = self.w.keys.spend(sink, "sink", [[67, 16, says[2], t.nft.coin.puzzle_hash]])
        spends, _ = self.build([self.b.call([t.nft], to, t.camp).action])
        self.chain_refuses("AssertPuzzleAnnouncementFailed", [*spends, *signed, taker], self.alice)

    def test_relayer_splits_a_claim_over_two_generations(self):
        """Each NFT is paid, in two payments: not what was signed, and refused."""
        t = self.t
        self.b.root(t.camp.end)
        to = self.alice.puzzle_hash
        signed = [s for x in self.b.sign_all(self.alice, [t.nft, t.second], to) for s in x]
        d, mark = self.d, self.d._mark()
        first = d.prepare([self.b.call([t.nft], to)])
        d.apply(first)
        second = d.prepare([self.b.call([t.second], to)])
        d._rewind(mark)
        self.chain_refuses("AssertPuzzleAnnouncementFailed", [*first.spends, *second.spends, *signed], self.alice)

    def test_relayer_reorders_or_pads_the_claim(self):
        """The same two NFTs in the other order, or with a third beside them."""
        t = self.t
        self.b.root(t.camp.end)
        to = self.alice.puzzle_hash
        signed = [s for x in self.b.sign_all(self.alice, [t.nft, t.second], to) for s in x]
        low, high = sorted((t.nft, t.second), key=self.key)
        kl, kh = self.key(low), self.key(high)
        swapped = [
            self.link(kl, OWED, HI, high),
            self.link(LO, 0, HI, low),
        ]
        slots = [self.real(LO), self.slot(kl, OWED, HI)]
        spends, _ = self.build([self.action(swapped, to)], slots=slots)
        self.chain_refuses("AssertPuzzleAnnouncementFailed", [*spends, *signed], self.alice)
        third, _ = self.b.sign(self.carol, t.third, to)
        spends, _ = self.build([self.b.call([t.nft, t.second, t.third], to).action])
        self.chain_refuses("AssertPuzzleAnnouncementFailed", [*spends, *signed, *third], self.alice, self.carol)

    # --- the campaign's books ---

    def test_claim_and_reclaim_in_one_spend(self):
        t, w = self.t, self.w
        self.b.root(t.camp.end)
        self.b.claim(self.carol, [t.third], to=base.C)
        camp = w.state().campaign(t.camp.id)
        w.advance_to(max(camp.end, camp.owed_since) + camp.claim_window + 1)
        to = self.alice.puzzle_hash
        claim = lambda nft: self.b.call([nft], to)  # noqa: E731
        with self.assertRaises(ValueError) as ctx:  # reclaimed first: the campaign is gone
            self.d.prepare([self.d.reclaim(w.h, t.camp.id, ByMessage()), claim(t.nft)])
        self.assertIn("clvm raise", str(ctx.exception))
        signed, _ = self.b.sign(self.alice, t.nft, to)
        before, creator = w.balance(to), w.balance(camp.creator)
        w.push([claim(t.nft), self.d.reclaim(w.h, t.camp.id, ByMessage())], extra_builders=[lambda: signed],
               secret_keys=[self.alice.sk])
        self.assertEqual(w.balance(to) - before, OWED)
        self.assertEqual(w.balance(camp.creator) - creator, camp.budget - 2 * OWED)
        self.assertIsNone(w.state().campaign(t.camp.id))
        self.assertEqual(w.reserve_on_chain(), w.state().reserve)
        with self.assertRaises(ValueError) as ctx:  # the NFT that did not claim in time
            self.d.prepare([claim(t.second)])
        self.assertIn("clvm raise", str(ctx.exception))

    # --- the list, under honest use in any order ---

    def test_random_batches_keep_one_list_and_pay_each_nft_once(self):
        for seed in range(3):
            with self.subTest(seed=seed):
                if seed:
                    self.setUp()
                self.random_batches(random.Random(seed))

    def random_batches(self, rng):
        b, k, w = self.b, self.t, self.w
        minter = k.kit.wallet()
        did = k.kit.create_did(minter)
        k.did = did.info.launcher_id
        owners = [self.alice, self.bob, self.carol]
        held = {}
        for o in owners:
            nfts, did = k.kit.mint(minter, did, 8, to_ph=o.puzzle_hash)
            held.update({n.info.launcher_id: (o, n) for n in nfts})
        first = k.camp
        del k.camp
        k.camp = k.launch(amount=9_000_000)
        paid = dict.fromkeys(held, 0)
        self.shared = 0
        for end in (k.camp.start + 20, k.camp.start + 40, k.camp.end):
            b.root(end, [first, k.camp])
            for _ in range(5):
                if rng.random() < 0.4:  # several holders at once
                    self.shared_batch(rng, owners, held, paid)
                    continue
                o = rng.choice(owners)
                mine = [x for x, (who, _) in held.items() if who is o and b.owed[k.camp.id, x] > paid[x]]
                if not mine:
                    continue
                batch = rng.sample(mine, rng.randint(1, len(mine)))
                want = sum(b.owed[k.camp.id, x] - paid[x] for x in batch)
                got, moved = b.claim(o, [held[x][1] for x in batch])
                self.assertEqual(got, want)
                for x, n in zip(batch, moved):
                    held[x], paid[x] = (o, n), b.owed[k.camp.id, x]
                b.chain_is_whole()
                if rng.random() < 0.3:  # one changes hands
                    x = rng.choice(list(held))
                    o2 = rng.choice(owners)
                    held[x] = (o2, k.move(held[x][0], held[x][1], o2))
        self.assertGreater(self.shared, 1)
        self.assertEqual(w.state().campaign(k.camp.id).claimed, sum(paid.values()))
        self.assertEqual(w.reserve_on_chain(), w.state().reserve)

    def shared_batch(self, rng, owners, held, paid):
        b, camp = self.b, self.t.camp
        claims, want = [], []
        for o in rng.sample(owners, len(owners)):
            mine = [x for x, (who, _) in held.items() if who is o and b.owed[camp.id, x] > paid[x]]
            if mine:
                batch = rng.sample(mine, rng.randint(1, len(mine)))
                claims.append((o.puzzle_hash, o, [held[x][1] for x in batch]))
                want.append(sum(b.owed[camp.id, x] - paid[x] for x in batch))
        if len(claims) < 2:
            return
        b.share(claims, want)
        self.shared += 1
        for _, o, nfts in claims:
            for n in nfts:
                x = n.info.launcher_id
                held[x], paid[x] = (o, b.moved[x]), b.owed[camp.id, x]


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class AttackCat(Attack):
    ASSET = base.CAT_ASSET


if __name__ == "__main__":
    unittest.main()

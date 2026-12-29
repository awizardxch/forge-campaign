"""Independent review of contracts/puzzles/flpcr_v3 (claim_nfts.rue, nft_slot.rue, init.rue), 2026-12-28. REVIEW.md
has the report. Every test runs the compiled leaf, on the simulator unless it says the leaf is run alone.

`test_finding_*` shows something that gets through. `test_holds_*` shows an attack refused, or a control."""

import dataclasses
import unittest

from flpcr.chain import nft_batch as nb
from flpcr.chain.driver import Action, LeafCall
from tests import test_nft_batch as T
from tests import test_nft_rewards as base

B = T.TestBatch
LO, HI = bytes(32), b"\xff" * 32
OWED = 291_000  # each NFT, at the campaign's end
EARLY = 97_000  # each NFT, 20 blocks in


class Review(B):
    def refused(self, why, fn, *args, **kw):
        reserve = self.w.reserve_on_chain()
        with self.assertRaises(ValueError) as ctx:
            fn(*args, **kw)
        self.assertIn(why, str(ctx.exception))
        self.assertEqual(self.w.reserve_on_chain(), reserve)
        return str(ctx.exception)

    def nft_spend(self, owner, nft, conditions, to_ph=None):
        """The NFT's own spend, sending it to `to_ph` (default back to its owner). (spends, the NFT after)."""
        c = self.c
        to_ph = to_ph or owner.puzzle_hash
        after = c.spend_nft(nft, c.standard_spend(owner.pk, c.delegated_spend(
            [c.create_coin(to_ph, 1, c.list([c.atom(to_ph)])), *(base.to_program(c, x) for x in conditions)])))
        return list(c.coin_spends()), after

    def says(self, nfts, to, camp=None):
        return nb.consent_conditions(self.w.d, (camp or self.t.camp).id, [n.info.launcher_id for n in nfts], to)

    def key(self, nft):
        return self.w.d.claim_key(self.t.camp.id, nft.info.launcher_id)

    def leaf(self, segs, payees=(base.C,), h=None, camp=None, more=()):
        """The compiled leaf run alone on the state on chain: the truth after it and its conditions."""
        d = self.w.d
        solution = [self.w.h if h is None else h, (camp or self.t.camp).id, list(payees), segs, *more]
        return d.run_leaf(nb.LEAF, self.c.pair(self.c.nil(), d.state), solution)

    def leaf_refuses(self, *args, **kw):
        with self.assertRaises(ValueError):
            self.leaf(*args, **kw)

    def val(self, nft, place=0):
        return self.item(nft).value(place)

    def link(self, key, claimed, nxt, *items):
        return (nb.LINK, (key, (claimed, (nxt, list(items)))))

    def own(self, item, claimed, nxt, *items):
        return (nb.OWN, (item, (claimed, (nxt, list(items)))))

    # --- F-1: a sale under the root before ---------------------------------------------------

    def sale_under(self, stale: bool):
        """Alice sells her NFT to Bob with her own claim in the sale's spend (both conditions of
        `consent_conditions`). Bob relays it. (what Alice was paid, what Bob then claims for the NFT he bought)."""
        t, w = self.t, self.w
        self.root(t.camp.start + 20)
        old = self.item(t.nft)
        self.root(t.camp.end)  # posted, and past its dispute window: claimable by anyone at this height
        activates = w.state().pending.activates_at
        self.assertGreaterEqual(w.h, activates)
        to = t.alice.puzzle_hash
        spends, bobs = self.nft_spend(t.alice, t.nft, self.says([t.nft], to), to_ph=t.bob.puzzle_hash)
        before = w.balance(to)
        if stale:
            self.assertGreater(activates - 1 + 32, w.h + 1)  # the height the relayer names is still accepted
            self.push([nb.claim_nfts(w.d, activates - 1, t.camp.id, to, [old])], spends, t.alice)
        else:
            self.push([self.call([t.nft], to)], spends, t.alice)
        alice = w.balance(to) - before
        try:
            bob = self.claim(t.bob, [bobs])[0]
        except ValueError:
            bob = 0
        return alice, bob

    def test_finding_a_buyer_relays_the_sellers_claim_under_the_root_before(self):
        """The root that owes the NFT 291,000 is already claimable. Bob names a height one block before it
        became so (accepted for 32 blocks), so the leaf pays Alice by the root before: 97,000. The NFT is Bob's in
        the same spend, and the 194,000 it earned while Alice held it is now his to claim."""
        self.assertEqual(self.sale_under(stale=True), (EARLY, OWED - EARLY))

    def test_holds_control_the_same_sale_at_the_real_height_pays_the_seller_everything(self):
        self.assertEqual(self.sale_under(stale=False), (OWED, 0))

    # --- F-2: a payment that is the reserve's own next coin ----------------------------------

    def test_finding_a_payment_to_the_reserve_address_can_be_the_reserves_next_coin(self):
        """Paid to the reserve's own address, a claim of exactly what the reserve will hold afterwards is the
        same coin as the recreated reserve. The driver's collision check does not look at that coin, so it
        builds the spend, and the chain refuses it: everyone in the action waits."""
        t, w, d = self.t, self.w, self.w.d
        self.root(t.camp.end)
        self.assertEqual(w.state().reserve, 3 * OWED)
        mallory, carol = d.reserve_ph, t.carol.puzzle_hash
        signed = [*self.nft_spend(t.alice, t.nft, self.says([t.nft], mallory))[0],
                  *self.nft_spend(t.carol, t.third, self.says([t.third], carol))[0]]
        call = self.together((mallory, [t.nft]), (carol, [t.third]))
        prepared = d.prepare([call])  # no BundleCollision
        self.assertEqual(prepared.unresolved, [])
        why = self.refused("Simulator error", w.sim.spend_coins, [*prepared.spends, *signed], [t.alice.sk, t.carol.sk])
        self.assertIn("DuplicateOutput", why)
        # Carol alone is paid.
        s, _ = self.nft_spend(t.carol, t.third, self.says([t.third], carol))
        before = w.balance(carol)
        self.push([self.call([t.third], carol)], s, t.carol)
        self.assertEqual(w.balance(carol) - before, OWED)

    def test_holds_a_payment_to_the_reserve_address_does_not_become_the_reserve(self):
        """Any other amount paid there is a coin beside the reserve, of the same parent. The next spend still
        names the real reserve (by its amount, from the state), and the books match the chain."""
        t, w, d = self.t, self.w, self.w.d
        self.root(t.camp.end)
        s, _ = self.nft_spend(t.alice, t.nft, self.says([t.nft, t.second], d.reserve_ph))
        s2, _ = self.nft_spend(t.alice, t.second, self.says([t.nft, t.second], d.reserve_ph))
        self.push([self.call([t.nft, t.second], d.reserve_ph)], s + s2, t.alice)  # pays 582,000, leaves 291,000
        self.assertEqual(w.reserve_on_chain(), w.state().reserve)
        self.assertEqual(w.state().reserve, OWED)
        self.assertEqual(self.claim(t.carol, [t.third])[0], OWED)
        self.assertEqual(w.reserve_on_chain(), 0)
        self.chain_is_whole()

    # --- the governance leaves beside a claim, in one spend -----------------------------------

    def post_only(self, end):
        """The next root, posted and still inside its dispute window. The items of the root before are kept."""
        t, w = self.t, self.w
        before = {n: self.item(n) for n in (t.nft, t.second, t.third)}
        w.advance_to(end + 1)
        t.state, root = base.run_epoch(t.state, [t.camp], t.src, end)
        owed = {(cl.campaign_id, cl.puzzle_hash): cl.cumulative for cl in root.claims}
        leaves = {k: nb.nft_leaf(w.launcher_id, *k, cum) for k, cum in owed.items()}
        tree, _ = T.build_tree(sorted(leaves.values()))
        w.post(dataclasses.replace(root, root=tree))
        return before, root

    def test_holds_veto_rotate_and_dispute_beside_a_claim(self):
        """Each of them in one spend with a claim, before and after it. The claim is paid by the active root, the
        pending one is vetoed or disputed as if alone, and the books match the chain."""
        for other in ("veto", "rotate", "dispute"):
            for claim_first in (True, False):
                with self.subTest(other=other, claim_first=claim_first):
                    self.setUp()
                    t, w, d = self.t, self.w, self.w.d
                    self.root(t.camp.start + 20)
                    before, root = self.post_only(t.camp.end)
                    self.assertLess(w.h, w.state().pending.activates_at)
                    to = t.alice.puzzle_hash
                    spends, _ = self.nft_spend(t.alice, t.nft, self.says([t.nft], to))
                    claim = nb.claim_nfts(d, w.h, t.camp.id, to, [before[t.nft]])
                    if other == "veto":
                        call = d.veto(w.h, root.root_id)
                    elif other == "rotate":
                        call = d.rotate(w.h, w.keys.ph("engine2"))
                    else:
                        ph = w.keys.ph("disputer")
                        w.creator_coin = w.sim.new_coin(ph, w.cfg.dispute_bond + 1)
                        call = d.dispute(w.h, root.root_id, ph, w.creator_coin.coin_id())
                    paid = w.balance(to)
                    w.push([claim, call] if claim_first else [call, claim], extra_builders=[lambda: spends], secret_keys=[t.alice.sk])
                    self.assertEqual(w.balance(to) - paid, EARLY)
                    st = w.state()
                    self.assertEqual(w.reserve_on_chain(), st.reserve)
                    self.assertEqual(st.campaign(t.camp.id).claimed, EARLY)
                    self.assertEqual(st.active.root_id, root.root_id - 1)
                    self.assertEqual(st.pending is None, other == "veto")
                    self.assertEqual(st.dispute is None, other != "dispute")
                    self.chain_is_whole()

    def test_holds_a_vetoed_root_pays_nothing_and_a_disputed_one_waits(self):
        """A claim by the pending root's leaf, in the spend that vetoes it or while it is disputed past its
        window: the leaf has only the active root."""
        t, w, d = self.t, self.w, self.w.d
        self.root(t.camp.start + 20)
        before, root = self.post_only(t.camp.end)
        w.dispute(root.root_id)
        w.advance_to(w.state().pending.activates_at + 5)
        newer = dataclasses.replace(before[t.nft], cumulative=OWED)
        self.refused("clvm raise", d.prepare, [nb.claim_nfts(d, w.h, t.camp.id, base.C, [newer])])
        self.assertEqual(self.claim(t.alice, [t.nft])[0], EARLY)  # self.item still gives the active root's
        self.assertEqual(w.state().active.root_id, root.root_id - 1)

    # --- what the leaf takes for an atom, a list, a height ------------------------------------

    def test_holds_pairs_and_odd_lengths_where_atoms_are_expected(self):
        """The leaf run alone. Each value in turn is made a pair, or an atom of another length."""
        t = self.t
        self.root(t.camp.end)
        place, (launcher, (inner, (cum, (path, hashes)))) = self.val(t.nft)
        self.assertTrue(hashes)
        item = lambda **kw: (lambda v: (v["place"], (v["launcher"], (v["inner"], (v["cum"], (v["path"], v["hashes"]))))))(  # noqa: E731
            {"place": place, "launcher": launcher, "inner": inner, "cum": cum, "path": path, "hashes": hashes, **kw})
        good = item()
        self.leaf([self.link(LO, 0, HI, good)])
        pair = (LO, LO)
        refused = {
            "the slot's key a pair": [self.link(pair, 0, HI, good)],
            "the slot's link a pair": [self.link(LO, 0, pair, good)],
            "the slot's link 31 bytes": [self.link(LO, 0, HI[:31], good)],
            "the launcher id a pair": [self.link(LO, 0, HI, item(launcher=(launcher, launcher)))],
            "the launcher id 31 bytes": [self.link(LO, 0, HI, item(launcher=launcher[:31]))],
            "the launcher id 33 bytes": [self.link(LO, 0, HI, item(launcher=launcher + b"\x00"))],
            "the NFT's inner hash a pair": [self.link(LO, 0, HI, item(inner=(inner, inner)))],
            "the amount a pair": [self.link(LO, 0, HI, item(cum=(cum, 0)))],
            "the place a pair": [self.link(LO, 0, HI, item(place=(0, 0)))],
            "the proof's path a pair": [self.link(LO, 0, HI, item(path=(path, 0)))],
            "a proof hash a pair": [self.link(LO, 0, HI, item(hashes=[(hashes[0], hashes[0]), *hashes[1:]]))],
            "the proof's hashes ending in an atom": [self.link(LO, 0, HI, item(hashes=(hashes[0], b"\x05")))],
            "the items ending in an atom": [(nb.LINK, (LO, (0, (HI, (good, b"\x05")))))],
            "the items an atom": [(nb.LINK, (LO, (0, (HI, b"\x05"))))],
            "the runs ending in an atom": (self.link(LO, 0, HI, good), b"\x05"),
            "the runs an atom": b"\x05",
            "the kind a pair": [((0, 0), self.link(LO, 0, HI, good)[1])],
        }
        for name, segs in refused.items():
            with self.subTest(name):
                self.leaf_refuses(segs)
        for name, payees in {"the payees ending in an atom": (base.C, b"\x05"), "the payees an atom": b"\x05",
                             "a payee a pair": [(base.C, base.C)], "a payee of 31 bytes": [base.C[:31]]}.items():
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    self.w.d.run_leaf(nb.LEAF, self.c.pair(self.c.nil(), self.w.d.state),
                                      [self.w.h, t.camp.id, payees, [self.link(LO, 0, HI, good)]])
        for name, h in {"zero": 0, "negative": -5, "a pair": (self.w.h, 0)}.items():
            with self.subTest("the height " + name):
                self.leaf_refuses([self.link(LO, 0, HI, good)], h=h)
        with self.subTest("the campaign a pair"):
            with self.assertRaises(ValueError):
                self.w.d.run_leaf(nb.LEAF, self.c.pair(self.c.nil(), self.w.d.state),
                                  [self.w.h, (t.camp.id, t.camp.id), [base.C], [self.link(LO, 0, HI, good)]])

    def test_holds_what_the_leaf_alone_lets_through_names_no_coin(self):
        """Three values the leaf does not check by itself: the key and the amount of a slot it only links from,
        and the NFT's inner puzzle hash. Each is hashed into a coin or a sender that must exist."""
        t, w = self.t, self.w
        self.root(t.camp.end)
        to = t.alice.puzzle_hash
        place, (launcher, (inner, rest)) = self.val(t.nft)
        good = self.val(t.nft)
        for name, segs in {
            "a slot key of 31 bytes": [self.link(LO[:31], 0, HI, good)],
            "a slot key of no bytes": [self.link(b"", 0, HI, good)],
            "a slot amount that is a pair": [self.link(LO, (0, 0), HI, good)],
            "a slot amount spelled 0x00": [self.link(LO, b"\x00", HI, good)],
        }.items():
            with self.subTest(name):
                spends, _ = self.nft_spend(t.alice, t.nft, self.says([t.nft], to))
                made_up = w.d.prepare([LeafCall(Action(nb.LEAF, [w.h, t.camp.id, [to], segs]))])
                self.assertTrue(made_up.unresolved)
                self.refused("Simulator error", w.sim.spend_coins, [*made_up.spends, *spends], [t.alice.sk])
        for name, lie in {"31 bytes": inner[:31], "33 bytes": inner + b"\x00", "none": b"", "64 bytes": inner + inner}.items():
            with self.subTest("an inner puzzle hash of " + name):
                spends, _ = self.nft_spend(t.alice, t.nft, self.says([t.nft], to))
                call = nb.claim_nfts(w.d, w.h, t.camp.id, to, [dataclasses.replace(self.item(t.nft), inner=lie)])
                prepared = w.d.prepare([call])
                self.assertEqual(prepared.unresolved, [])
                self.refused("MessageNotSentOrReceived", w.sim.spend_coins, [*prepared.spends, *spends], [t.alice.sk])
        self.assertEqual(self.claim(t.alice, [t.nft])[0], OWED)

    def test_holds_other_spellings_of_a_proof_and_a_longer_solution_change_nothing(self):
        """What the leaf does accept in more than one spelling: the unused high bits of a proof's path, and
        anything after its last argument. The truth and the conditions are the same."""
        t = self.t
        self.root(t.camp.end)
        place, (launcher, (inner, (cum, (path, hashes)))) = self.val(t.nft)
        honest = self.leaf([self.link(LO, 0, HI, self.val(t.nft))])
        show = lambda out: (out[0].tree_hash(), [x.tree_hash() for x in out[1]])  # noqa: E731
        other = (place, (launcher, (inner, (cum, (path + (1 << (len(hashes) + 3)), hashes)))))
        self.assertEqual(show(self.leaf([self.link(LO, 0, HI, other)])), show(honest))
        self.assertEqual(show(self.leaf([self.link(LO, 0, HI, self.val(t.nft))], more=[b"more", [1, 2]])), show(honest))

    def test_holds_one_height_for_every_action_of_a_spend(self):
        t, w, d = self.t, self.w, self.w.d
        self.root(t.camp.end)
        first = Action(nb.LEAF, [w.h, t.camp.id, [base.C], [self.link(LO, 0, HI, self.val(t.nft))]])
        k = self.key(t.nft)
        for h, ok in ((w.h, True), (w.h - 1, False), (w.h + 1, False)):
            again = Action(nb.LEAF, [h, t.camp.id, [t.carol.puzzle_hash], [self.link(k, OWED, HI, self.val(t.third))] if self.key(t.third) > k
                                     else [self.link(LO, 0, k, self.val(t.third))]])
            with self.subTest(h=h - w.h):
                if ok:
                    d.simulate([first, again])
                else:
                    with self.assertRaises(ValueError):
                        d.simulate([first, again])

    # --- the lists as the chain has them, not as the driver remembers them --------------------

    def slots_on_chain(self):
        """Every unspent coin of no amount that any generation of the distributor created, by puzzle hash:
        read from the simulator's coins, from the launcher down."""
        from collections import Counter
        w, sim = self.w, self.w.sim
        found, cur = Counter(), w.launcher_id
        while True:
            kids = sim.children(cur)
            nxt = None
            for k in kids:
                coin = k.coin if hasattr(k, "coin") else k
                state = sim.coin_state(coin.coin_id())
                if coin.amount == 0:
                    if state.spent_height is None:
                        found[coin.puzzle_hash] += 1
                elif coin.amount == 1 and (coin.coin_id() == w.d.coin.coin_id() or state.spent_height is not None):
                    nxt = coin.coin_id()
            if nxt is None:
                return found
            cur = nxt

    def slots_the_driver_has(self):
        from collections import Counter
        d = self.w.d
        return Counter([*(d.claim_slot_puzzle(k, r).tree_hash() for k, r in d.claims.items()),
                        *(d.delegation_slot_puzzle(k, r).tree_hash() for k, r in d.delegations.items()),
                        *(d.nft_slot_puzzle(k, r).tree_hash() for k, r in d.nft_claims.items())])

    def test_holds_random_claims_leave_exactly_one_list_on_chain(self):
        """The earlier random test (tests/test_nft_attacks_fable.py) checks the driver's own records. This one
        runs it and then reads the coins: the unspent slots are those records, one coin each, nothing beside
        them; and no NFT's slot says more than the last root owes it."""
        from tests import test_nft_attacks_fable as F
        import random
        a = F.Attack("test_spellings")
        a.ASSET = self.ASSET
        a.setUp()
        a.random_batches(random.Random(11))
        self.t, self.w, self.c = a.t, a.w, a.c
        d = self.w.d
        self.assertGreater(len(d.nft_claims), 10)
        self.assertEqual(self.slots_on_chain(), self.slots_the_driver_has())
        self.assertEqual(set(self.slots_on_chain().values()), {1})
        owed = {d.claim_key(c, n): cum for (c, n), cum in a.b.owed.items()}
        for key, rec in d.nft_claims.items():
            if key != LO:
                self.assertLessEqual(rec.claimed, owed[key])
        keys = sorted(d.nft_claims)
        self.assertEqual([d.nft_claims[k].next for k in keys], [*keys[1:], HI])

    # --- rules the earlier suites do not reach (see REVIEW.md, mutation run) -------------------

    def test_holds_the_root_total_to_the_mojo(self):
        """The earlier suites stop a claim far past the root's total and allow one a mojo under it; with
        `<= 1 + total` in the leaf they all still pass. Here: one mojo short is refused, exact is paid."""
        t = self.t
        self.cap = 2 * OWED - 1
        self.root(t.camp.end)
        self.refused("clvm raise", self.w.d.prepare, [self.call([t.nft, t.second], base.C)])
        self.assertEqual(self.claim(t.carol, [t.third])[0], OWED)
        self.refused("clvm raise", self.w.d.prepare, [self.call([t.nft], base.C)])  # 1 short, after a claim
        self.setUp()
        t = self.t
        self.cap = 2 * OWED
        self.root(t.camp.end)
        self.assertEqual(self.claim(t.alice, [t.nft, t.second])[0], 2 * OWED)
        self.assertEqual(self.w.state().campaign(t.camp.id).claimed, 2 * OWED)
        self.refused("clvm raise", self.w.d.prepare, [self.call([t.third], base.C)])

    def test_holds_the_new_init_checks_the_config_as_revision_2s_does(self):
        """nft/init.rue repeats every Config rule of flpcr_v2/init.rue; the earlier suites launch it only with
        a good Config, so none of those rules was reached in this copy of them. Each is, here: a distributor
        with the NFT leaves and one bad field cannot be initialized, by the leaf run alone and on chain."""
        from flpcr.chain.sim import SimWorld
        good = SimWorld(reward_asset=self.ASSET, reclaim_grace=base.GRACE, pays_nfts=True, init=False)
        good.d.simulate([Action("init", [good.h])])
        cycle = good.cfg.dispute_blocks + 32
        bad = {"min_campaign_length": 0, "dispute_blocks": 0, "rotate_delay": good.cfg.dispute_blocks, "delegate_fee": -1,
               "dispute_bond": 0, "reclaim_grace": 4 * cycle - 1, "admin_ph": b"\x01" * 31, "dev_fee_ph": b"\x01" * 33}
        for field, value in bad.items():
            with self.subTest(field):
                w = SimWorld(reward_asset=self.ASSET, reclaim_grace=base.GRACE, pays_nfts=True, init=False,
                             raw_config={field: value})
                self.assertTrue(w.d.has_nft_list)
                with self.assertRaises(ValueError) as ctx:
                    w.d.simulate([Action("init", [w.h])])
                self.assertIn("clvm raise", str(ctx.exception))
                with self.assertRaises(ValueError):
                    w.push([w.d.init(w.h)])
        for name in ("bond_ph", "bond_launcher_hash"):
            with self.subTest(name):
                w = SimWorld(reward_asset=self.ASSET, reclaim_grace=base.GRACE, pays_nfts=True, init=False)
                setattr(w.d, name, b"\x02" * 31)
                leaf = w.puzzles.leaf("init", 3).curry([base.to_program(w.clvm, w.d.config_value())])
                with self.assertRaises(ValueError) as ctx:
                    leaf.run(w.clvm.pair(w.clvm.pair(w.clvm.nil(), w.d.state), base.to_program(w.clvm, [w.h])), 11_000_000_000, False)
                self.assertIn("clvm raise", str(ctx.exception))

    def test_holds_an_uninitialized_distributor_has_no_campaign_to_claim_from(self):
        """The new init skipped: nothing can be created, so there is nothing for claim_nfts to pay, and it can
        still be run later by anyone, once."""
        from flpcr.chain.sim import SimWorld
        w = SimWorld(reward_asset=self.ASSET, reclaim_grace=base.GRACE, pays_nfts=True, init=False)
        self.assertEqual(w.state().initialized, 0)
        c = w.campaign("creator", 900_000, w.h + 40, w.h + 100, base.Kind.NFT_HOLD, b"\xdd" * 32, params=base.PER_NFT, claim_window=base.WINDOW)
        with self.assertRaises(ValueError):
            w.create(c, "creator")
        with self.assertRaises(ValueError):
            w.d.run_leaf(nb.LEAF, w.clvm.pair(w.clvm.nil(), w.d.state), [w.h, c.id, [base.C], [(nb.LINK, (LO, (0, (HI, []))))]])
        w.push([w.d.init(w.h)])
        self.assertEqual({k: (r.claimed, r.next) for k, r in w.d.nft_claims.items()}, {LO: (0, HI)})
        with self.assertRaises(ValueError):
            w.d.simulate([w.d.init(w.h).action, w.d.init(w.h).action])
        with self.assertRaises(ValueError):
            w.d.simulate([w.d.init(w.h).action])


def load_tests(loader, tests, pattern):
    suite = unittest.TestSuite()
    for cls in (Review, ReviewCat):
        suite.addTests(cls(n) for n in vars(Review) if n.startswith("test_"))
    return suite


class ReviewCat(Review):
    ASSET = base.CAT_ASSET


if __name__ == "__main__":
    unittest.main()

"""Mainnet testing rules (owner, 2026-11-25), on the simulator:

* the guardian veto a 🔐 lock proposes: the service builds the distributor's keyless half, holds its
  own writers off the coin the lock's message names while the owners sign, and the veto lands
  beside the guardian's message alone;
* the creation gate: only the wallets the Forge router approves for deployment (or, when it is
  NFT-gated, the holders of its collections) may create, read from the router's own gate;
  and (owner, 2026-12-15) any 🪄⚡️ Spellpower NFT holder, whose wallet proof the router checks
  against the chain at quote and again at create;
* every create prepays its campaign's root posts to the operator, as a pool's creator pays for
  its whole creation.
"""

import unittest

from test_intake import ASSET, HAVE_CHAIN, IntakeWorld

from flpcr import Kind
from flpcr.router import DEFAULT_MIN_OPERATOR_FEE, EXTRA_POSTS, RouterRules, operator_fee

if HAVE_CHAIN:
    from chia_wallet_sdk import Clvm, Signature

    from flpcr.chain.values import to_program
    from flpcr.service.chain import bundle_json
    from flpcr.service.intake import gate_proof_of, router_create_gate
    from flpcr.service.lease import LeaseBusy
    from flpcr.service.main import rules_from_env
    from flpcr.service.sequencer import ClaimSequencer, Pending


def coin_spends(raw):
    """CoinSpends from the JSON the service answers with."""
    from chia_wallet_sdk import Coin, CoinSpend
    h = lambda x: bytes.fromhex(str(x).removeprefix("0x"))  # noqa: E731
    return [CoinSpend(Coin(h(s["coin"]["parent_coin_info"]), h(s["coin"]["puzzle_hash"]), int(s["coin"]["amount"])),
                      h(s["puzzle_reveal"]), h(s["solution"])) for s in raw]


class TestOperatorFee(unittest.TestCase):
    def test_one_post_per_every_blocks_plus_the_final_and_a_repost(self):
        r = RouterRules(post_fee=2_000_000_000, min_operator_fee=0)
        self.assertEqual(operator_fee(r, 180, 180), 2_000_000_000 * (1 + EXTRA_POSTS))
        self.assertEqual(operator_fee(r, 181, 180), 2_000_000_000 * (2 + EXTRA_POSTS))
        self.assertEqual(operator_fee(r, 7 * 4608, 180), 2_000_000_000 * (180 + EXTRA_POSTS))  # 7 days: 0.364 XCH
        self.assertEqual(operator_fee(RouterRules(post_fee=0, min_operator_fee=0), 4608, 180), 0)
        self.assertEqual(RouterRules.permissive().post_fee, 0)

    def test_every_create_pays_the_operator_at_least_the_minimum(self):
        """Owner, 2026-11-28: at least 1 XCH to the operator, so campaigns are not spammed."""
        self.assertEqual(DEFAULT_MIN_OPERATOR_FEE, 10**12)
        r = RouterRules(post_fee=2_000_000_000)
        self.assertEqual(operator_fee(r, 40, 180), 10**12, "a short campaign pays the floor")
        self.assertEqual(operator_fee(RouterRules(post_fee=0), 40, 180), 10**12, "even with no post fee")
        big = RouterRules(post_fee=2_000_000_000, min_operator_fee=10**9)
        self.assertEqual(operator_fee(big, 7 * 4608, 180), 2_000_000_000 * (180 + EXTRA_POSTS), "posts above the floor")
        self.assertEqual(operator_fee(r, 0, 180), 0, "no length, nothing to prepay")
        self.assertEqual(RouterRules.permissive().min_operator_fee, 0)


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestOperatorPrepay(unittest.TestCase):
    def setUp(self):
        self.x = IntakeWorld(rules=RouterRules.permissive(post_fee=1_000_000))

    def bundle(self, q, pay):
        """The creator's XCH coin as IntakeWorld builds it, paying the operator `pay` mojos."""
        x = self.x
        w = x.w
        amount, fee = q["fields"]["amount"], q["network_fee"]
        op = bytes.fromhex(q["conditions"]["operator_payment"]["puzzle_hash"])
        coin = w.sim.new_coin(x.creator.puzzle_hash, amount + fee + pay + 5_000_000)
        msg = bytes.fromhex(q["conditions"]["message"]["message"])
        clvm = Clvm()
        conds = [[66, 23, msg, bytes.fromhex(q["singleton"]["coin_id"])],
                 [51, x.creator.puzzle_hash, coin.amount - amount - fee - pay], [52, fee]]
        if pay:
            conds.append([51, op, pay])
        clvm.spend_standard_coin(coin, x.creator.pk, clvm.delegated_spend([to_program(clvm, c) for c in conds]))
        spends = list(clvm.coin_spends())
        return bundle_json(spends, x.sign(spends))

    def test_a_create_pays_the_operator_for_its_roots(self):
        x = self.x
        q = x.intake.quote(x.request())  # 40 blocks, every 10: 4 posts + 2
        want = 1_000_000 * (4 + EXTRA_POSTS)
        self.assertEqual(q["operator_fee"], want)
        pay = q["conditions"]["operator_payment"]
        self.assertEqual((pay["puzzle_hash"], pay["amount"]), (x.op.puzzle_hash.hex(), want))
        with self.assertRaisesRegex(ValueError, "pay the operator 0 mojos"):
            x.intake.create({"quote": q["quote"], "spend_bundle": self.bundle(q, 0)})
        with self.assertRaisesRegex(ValueError, f"pay the operator {want - 1:,} mojos"):
            x.intake.create({"quote": q["quote"], "spend_bundle": self.bundle(q, want - 1)})
        before = x.w.xch_balance(x.op.puzzle_hash) if hasattr(x.w, "xch_balance") else None
        out = x.intake.create({"quote": q["quote"], "spend_bundle": self.bundle(q, want)})
        self.assertEqual(out["status"], "created")
        got = sum(c.amount for c in x.w.sim.unspent_coins(x.op.puzzle_hash, False) if c.amount == want)
        self.assertEqual(got, want, "the operator's address received the prepaid posts")
        self.assertEqual(x.svc.d.reserve_coin.amount, 970_000, "the deposit is the campaign's, not the posts'")
        del before

    def test_the_minimum_is_quoted_named_in_the_terms_and_enforced(self):
        x = self.x
        x.intake.rules = RouterRules.permissive(post_fee=1_000_000, min_operator_fee=50_000_000)
        q = x.intake.quote(x.request())  # 40 blocks: 6 posts = 6,000,000, under the floor
        self.assertEqual(q["operator_fee"], 50_000_000)
        self.assertEqual(q["conditions"]["operator_payment"]["amount"], 50_000_000)
        self.assertEqual(x.intake.terms()["min_operator_fee"], 50_000_000)
        with self.assertRaisesRegex(ValueError, "pay the operator 6,000,000 mojos"):
            x.intake.create({"quote": q["quote"], "spend_bundle": self.bundle(q, 6_000_000)})
        out = x.intake.create({"quote": q["quote"], "spend_bundle": self.bundle(q, 50_000_000)})
        self.assertEqual(out["status"], "created")

    def test_a_create_prepays_at_its_own_interval_when_roots_post_more_often(self):
        """Owner, 2026-11-28: roots go hourly while creators prepay the slower cadence; claims pay
        a root fee toward the rest. The quote and the router terms both use the prepay interval."""
        x = self.x
        x.intake.prepay_every = 20  # roots every 10 (IntakeWorld), prepaid every 20
        q = x.intake.quote(x.request())  # 40 blocks: 2 prepaid posts + 2
        self.assertEqual(q["operator_fee"], 1_000_000 * (2 + EXTRA_POSTS))
        terms = x.intake.terms()
        self.assertEqual((terms["every"], terms["root_every"]), (20, 10))


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestCreationGate(unittest.TestCase):
    def probe(self, allowed=None, mode="list", collections=(), fail=False):
        calls = []

        def fetch(url):
            calls.append(url)
            if fail:
                raise OSError("down")
            return {"success": True, "gated": True, "mode": mode, "collections": list(collections),
                    "allowed": allowed(url) if callable(allowed) else bool(allowed)}
        return fetch, calls

    def test_the_routers_gate_admits_and_refuses_and_fails_closed(self):
        ok, calls = self.probe(allowed=True)
        gate = router_create_gate("https://router.test", "mainnet", fetch=ok)
        self.assertEqual(gate(b"\x11" * 32), (True, gate(b"\x11" * 32)[1]))
        self.assertEqual(len(calls), 1, "kept for the ttl")
        self.assertIn("/api/forge-create?probe=gate&address=xch1", calls[0])
        no, _ = self.probe(allowed=False)
        allowed, why = router_create_gate("https://router.test", "mainnet", fetch=no, spellpower=False)(b"\x11" * 32)
        self.assertFalse(allowed)
        self.assertIn("wallets the Forge approved", why)
        nft, _ = self.probe(allowed=False, collections=[{"id": "col1abc", "label": "aWizard"}])
        self.assertIn("an NFT from aWizard", router_create_gate("https://r", "mainnet", fetch=nft, spellpower=False)(b"\x11" * 32)[1])
        self.assertIn("Spellpower wizard NFT", router_create_gate("https://r", "mainnet", fetch=nft)(b"\x11" * 32)[1],
                      "a non-holder is told plainly what opens creation")
        down, calls = self.probe(fail=True)
        gate = router_create_gate("https://r", "mainnet", fetch=down)
        self.assertFalse(gate(b"\x11" * 32)[0])
        self.assertFalse(gate(b"\x11" * 32)[0])
        self.assertEqual(len(calls), 2, "a failed read is not remembered")

    def test_quote_and_create_follow_the_gate(self):
        x = IntakeWorld()
        approved = {x.creator.puzzle_hash}
        x.intake.create_gate = lambda ph: (ph in approved, "campaign creation is limited to wallets the Forge approved")
        q = x.intake.quote(x.request())
        approved.clear()  # the operator takes the wallet off the list before it signs
        with self.assertRaisesRegex(ValueError, "limited to wallets the Forge approved"):
            x.intake.create({"quote": q["quote"], "spend_bundle": x.xch_bundle(q)})
        with self.assertRaisesRegex(ValueError, "not routable: campaign creation is limited"):
            x.intake.quote(x.request())
        approved.add(x.creator.puzzle_hash)
        q = x.intake.quote(x.request())
        self.assertEqual(x.intake.create({"quote": q["quote"], "spend_bundle": x.xch_bundle(q)})["status"], "created")
        self.assertTrue(x.intake.terms()["create_gate"]["gated"])


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestRestrictedKinds(unittest.TestCase):
    """Owner, 2026-12-23: NFT and CAT campaigns on mainnet are for the Forge's admin and dev wallets for now."""

    def world(self, role="admin", kinds=(Kind.NFT_HOLD, Kind.CAT_HOLD), ttl=0.0, **answer):
        x = IntakeWorld(rules=RouterRules.permissive(restricted_kinds=frozenset(kinds)))
        x.svc.source_for.check = lambda campaign: None  # every holder is read
        self.says = {"success": True, "gated": True, "mode": "list", "allowed": True, "role": role, **answer}
        self.asked = []

        def fetch(url):
            self.asked.append(url)
            if self.says is None:
                raise OSError("down")
            return self.says
        x.intake.create_gate = router_create_gate(
            "https://r", "testnet11", ttl=ttl, fetch=fetch, post=lambda url, body: (200, {"success": True, "allowed": True}))
        return x

    NFT = dict(kind="NFT_HOLD", target=(b"\xdd" * 32).hex())
    CAT = dict(kind="CAT_HOLD", target=ASSET.hex())

    def test_the_forges_admin_and_dev_wallets_create_them(self):
        for role in ("admin", "dev"):
            for ask in (self.NFT, self.CAT):
                with self.subTest(role=role, kind=ask["kind"]):
                    x = self.world(role, allowed=role == "admin")  # a dev wallet need not be on the creation list
                    q = x.intake.quote(x.request(**ask))
                    self.assertEqual(x.intake.create({"quote": q["quote"], "spend_bundle": x.xch_bundle(q)})["status"], "created")

    def test_nobody_else_does_not_even_an_admitted_creator_or_a_spellpower_holder(self):
        for role in (None, "", "operator", True):
            for ask in (self.NFT, self.CAT):
                with self.subTest(role=role, kind=ask["kind"]):
                    x = self.world(role)
                    for extra in ({}, {"spellpower_proof": PROOF}):
                        with self.assertRaisesRegex(ValueError, "limited to the Forge's admin and dev wallets"):
                            x.intake.quote(x.request(**ask, **extra))
        self.world(None)
        x = self.world(None)
        self.assertTrue(x.intake.quote(x.request())["quote"], "an LP campaign follows the ordinary gate")

    def test_it_fails_closed(self):
        x = self.world()
        del self.says["role"]  # a router from before roles
        with self.assertRaisesRegex(ValueError, "limited to the Forge's admin"):
            x.intake.quote(x.request(**self.NFT))
        self.says = None  # a router that does not answer
        with self.assertRaisesRegex(ValueError, "could not be read"):
            x.intake.quote(x.request(**self.NFT))
        for gate in (None, lambda ph: (True, "")):  # creation open to all, or a gate that knows no roles
            x.intake.create_gate = gate
            with self.assertRaisesRegex(ValueError, "cannot tell them"):
                x.intake.quote(x.request(**self.NFT))
            self.assertTrue(x.intake.quote(x.request())["quote"])

    def test_an_old_answer_does_not_stand_in_for_a_router_that_is_down(self):
        x = self.world("admin")
        self.assertTrue(x.intake.quote(x.request(**self.NFT))["quote"])
        self.says = None
        with self.assertRaisesRegex(ValueError, "could not be read"):
            x.intake.quote(x.request(**self.NFT))

    def test_the_forges_wallets_have_their_own_limit(self):
        """Owner, 2026-12-23: "on testnet we should allow as many as without limit as admin or dev", and mainnet's
        is adjustable. Everyone else keeps max_live_per_creator, as does a role nobody can read."""
        def second(role, **rules):
            x = self.world(role)
            x.intake.rules = RouterRules.permissive(max_live_per_creator=1, **rules)
            q = x.intake.quote(x.request())
            x.intake.create({"quote": q["quote"], "spend_bundle": x.xch_bundle(q)})
            try:
                x.intake.quote(x.request(length=50))
                return x, True
            except ValueError as e:
                self.assertIn("most live campaigns", str(e))
                return x, False
        for role, limit, ok in (("admin", 0, True), ("dev", 0, True), (None, 0, False), ("operator", 0, False),
                                ("admin", 2, True), ("admin", 1, False), ("admin", None, False)):
            with self.subTest(role=role, limit=limit):
                self.assertEqual(second(role, max_live_for_forge=limit)[1], ok)
        x, _ = second("admin", max_live_for_forge=0)
        self.assertEqual(x.intake.terms()["max_live_for_forge"], 0)
        self.says = None
        self.assertFalse(x.intake.is_forge_wallet(x.creator.puzzle_hash), "a router that does not answer")
        x.intake.create_gate = None
        self.assertFalse(x.intake.is_forge_wallet(x.creator.puzzle_hash), "no router to name them")

    def test_the_limit_is_read_from_the_rules(self):
        from flpcr.service.main import rules_from_env
        self.assertIsNone(rules_from_env("").max_live_for_forge)
        self.assertIsNone(rules_from_env('{"max_live_for_forge": null}').max_live_for_forge)
        self.assertEqual(rules_from_env('{"max_live_for_forge": 0}').max_live_for_forge, 0)
        self.assertEqual(rules_from_env('{"max_live_for_forge": 12}').max_live_for_forge, 12)
        with self.assertRaises(ValueError):
            rules_from_env('{"max_live_for_forge": -1}')

    def test_roles_only_an_lp_campaign_takes_a_wizard_nft_an_admin_or_a_dev(self):
        """Owner, 2026-12-23. The pool creation list (lock signers, collection holders, open mode) opens nothing."""
        def gate(spellpower=True, nft=False, **answer):
            says = {"success": True, "mode": "list", "allowed": False, "role": None, **answer}
            return router_create_gate("https://r", "mainnet", fetch=lambda url: says, spellpower=spellpower, roles_only=True,
                                      post=lambda url, body: (200, {"success": True, "allowed": True}) if nft else (403, {"error": "no NFT."}))
        who = b"\x11" * 32
        for role in ("admin", "dev"):
            self.assertTrue(gate(role=role)(who)[0], role)
        self.assertTrue(gate(nft=True)(who, PROOF)[0], "a wizard NFT holder")
        for answer in ({"allowed": True, "via": "lock:L"}, {"allowed": True, "via": "col1bears"}, {"allowed": True, "mode": "open"}):
            allowed, why = gate(**answer)(who)
            self.assertFalse(allowed, answer)
            self.assertIn("Spellpower wizard NFT, or one of the Forge's admin and dev wallets", why)
            self.assertFalse(gate(**answer)(who, PROOF)[0], "a proof with no NFT")
        allowed, why = gate(spellpower=False, nft=True, allowed=True)(who, PROOF)
        self.assertEqual((allowed, "limited to the Forge's admin and dev wallets" in why), (False, True))

        def down(url):
            raise OSError("down")
        self.assertFalse(router_create_gate("https://r", "mainnet", fetch=down, roles_only=True)(who)[0])

    def test_roles_only_holds_at_quote_and_create(self):
        x = self.world("dev", allowed=False)
        fetch = lambda url: self.says  # noqa: E731
        x.intake.create_gate = router_create_gate("https://r", "testnet11", ttl=0.0, fetch=fetch, roles_only=True)
        self.assertTrue(x.intake.terms()["create_gate"]["roles_only"])
        q = x.intake.quote(x.request())
        self.says = {**self.says, "role": None, "allowed": True}
        with self.assertRaisesRegex(ValueError, "admin and dev wallets"):
            x.intake.create({"quote": q["quote"], "spend_bundle": x.xch_bundle(q)})
        with self.assertRaisesRegex(ValueError, "admin and dev wallets"):
            x.intake.quote(x.request())
        x.intake.create_gate = router_create_gate("https://r", "testnet11", fetch=fetch)
        self.assertFalse(x.intake.terms()["create_gate"]["roles_only"])
        self.assertTrue(x.intake.quote(x.request())["quote"], "without it, the router's list decides as before")

    def test_a_role_taken_away_after_the_quote_refuses_the_create(self):
        x = self.world("dev")
        q = x.intake.quote(x.request(**self.CAT))
        self.says = {**self.says, "role": None}
        with self.assertRaisesRegex(ValueError, "limited to the Forge's admin"):
            x.intake.create({"quote": q["quote"], "spend_bundle": x.xch_bundle(q)})

    def test_terms_and_rules(self):
        t = self.world().intake.terms()
        self.assertNotIn("NFT_HOLD", t["kinds"], "an older page offers `kinds` to everyone")
        self.assertIn("LP_HOLD", t["kinds"])
        self.assertEqual(t["restricted_kinds"], ["CAT_HOLD", "NFT_HOLD"])
        r = rules_from_env('{"kinds": ["LP_HOLD", "NFT_HOLD", "CAT_HOLD"], "restricted_kinds": ["NFT_HOLD", "CAT_HOLD"]}')
        self.assertEqual(r.restricted_kinds, {Kind.NFT_HOLD, Kind.CAT_HOLD})
        self.assertEqual(rules_from_env("").restricted_kinds, frozenset())
        with self.assertRaisesRegex(ValueError, "restricted_kinds"):
            rules_from_env('{"restricted_kinds": ["NFT_HOLD"]}')


PROOF = {"message": "Forge fee proof ...", "keys": ["aa" * 48], "payers": [], "signature": "bb" * 96}


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestSpellpowerCreateGate(unittest.TestCase):
    """A creator the router's list does not admit, carrying the wallet's connect-time proof: the
    router (api/spellpower.js campaign-gate) says whether a proven address holds a 🌱🧙‍♂️ NFT now."""

    def router(self, holds):
        """The router's two answers: the list refuses everyone; the Spellpower check follows `holds`
        (a set of creator addresses, or an exception to raise). Records every POST."""
        posts = []

        def fetch(url):
            return {"success": True, "gated": True, "mode": "list", "collections": [], "allowed": False}

        def post(url, body):
            posts.append((url, body))
            if isinstance(holds, Exception):
                raise holds
            if body["creator"] in holds:
                return 200, {"success": True, "allowed": True, "holder": {}}
            return 403, {"success": False, "allowed": False,
                         "error": "Creating LP reward campaigns needs a 🌱🧙‍♂️ Spellpower wizard NFT. The indexer lists "
                                  "this wallet as a 🌱🧙‍♂️ holder, but the chain shows that NFT owned elsewhere."}
        return fetch, post, posts

    def test_the_gate_asks_the_router_and_never_keeps_its_answer(self):
        from chia_wallet_sdk import Address
        creator = b"\x11" * 32
        address = Address(creator, "xch").encode()
        fetch, post, posts = self.router({address})
        gate = router_create_gate("https://router.test", "mainnet", fetch=fetch, post=post)
        self.assertEqual(gate(creator, PROOF), (True, ""))
        self.assertEqual(gate(creator, PROOF), (True, ""))
        self.assertEqual(len(posts), 2, "the holder check is asked every time: an NFT can move")
        self.assertEqual(posts[0][0], "https://router.test/api/spellpower")
        self.assertEqual(posts[0][1], {"action": "campaign-gate", "proof": PROOF, "creator": address})
        allowed, why = gate(creator)
        self.assertFalse(allowed, "no proof, no holder check")
        self.assertIn("Spellpower wizard NFT", why)
        self.assertEqual(len(posts), 2)
        allowed, why = router_create_gate("https://r", "mainnet", fetch=fetch, post=post)(b"\x22" * 32, PROOF)
        self.assertFalse(allowed, "a non-holder is refused")
        self.assertIn("Spellpower wizard NFT", why)
        down = router_create_gate("https://r", "mainnet", fetch=fetch, post=self.router(OSError("down"))[1])
        self.assertFalse(down(creator, PROOF)[0], "an unreadable router admits nobody")
        off = router_create_gate("https://r", "mainnet", fetch=fetch, post=post, spellpower=False)
        self.assertFalse(off(creator, PROOF)[0], "FLPCR_CREATE_SPELLPOWER=0: the list alone")
        self.assertFalse(off.spellpower)

    def test_an_approved_wallet_needs_no_proof_and_no_holder_check(self):
        posts = []
        gate = router_create_gate("https://r", "mainnet", fetch=lambda url: {"success": True, "allowed": True},
                                  post=lambda url, body: posts.append(body) or (500, {}))
        self.assertEqual(gate(b"\x11" * 32, PROOF), (True, gate(b"\x11" * 32)[1]))
        self.assertEqual(posts, [])

    def test_a_proof_is_shape_checked_and_optional(self):
        self.assertIsNone(gate_proof_of({}))
        self.assertIs(gate_proof_of({"spellpower_proof": PROOF}), PROOF)
        for bad in ("x", {"keys": []}, {"message": "m", "keys": []}, {"message": "m", "keys": ["k"] * 601}):
            with self.assertRaisesRegex(ValueError, "spellpower_proof"):
                gate_proof_of({"spellpower_proof": bad})

    def test_holder_creates_non_holder_is_refused_and_a_moved_nft_fails_at_create(self):
        from chia_wallet_sdk import Address
        x = IntakeWorld()
        address = Address(x.creator.puzzle_hash, "txch").encode()
        holds = {address}
        fetch, post, posts = self.router(holds)
        x.intake.create_gate = router_create_gate("https://r", "testnet11", fetch=fetch, post=post)
        self.assertTrue(x.intake.terms()["create_gate"]["spellpower"])
        # A non-holder: no proof, or a proof the router refuses.
        with self.assertRaisesRegex(ValueError, "not routable: creating LP reward campaigns needs a 🪄⚡️ Spellpower"):
            x.intake.quote(x.request())
        holds.clear()
        with self.assertRaisesRegex(ValueError, "not routable: .*owned elsewhere"):
            x.intake.quote(x.request(spellpower_proof=PROOF))
        # A holder: the quote and the create each ask the router.
        holds.add(address)
        q = x.intake.quote(x.request(spellpower_proof=PROOF))
        self.assertEqual(len([p for p in posts if p[1]["proof"] is PROOF]), 2)
        # The NFT moves after the quote, before the signed create arrives.
        holds.clear()
        with self.assertRaisesRegex(ValueError, "owned elsewhere"):
            x.intake.create({"quote": q["quote"], "spend_bundle": x.xch_bundle(q)})
        holds.add(address)
        q = x.intake.quote(x.request(spellpower_proof=PROOF))
        self.assertEqual(x.intake.create({"quote": q["quote"], "spend_bundle": x.xch_bundle(q)})["status"], "created")


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestGuardianVeto(unittest.TestCase):
    def setUp(self):
        x = self.x = IntakeWorld()
        q = x.intake.quote(x.request())
        x.intake.create({"quote": q["quote"], "spend_bundle": x.xch_bundle(q)})
        x.w.advance_to(q["fields"]["start"] + 12)
        self.posted = x.svc.operator_step(wait=5, poll=0)
        self.guardian = x.svc.d.cfg.guardian_ph

    def guardian_spend(self, half):
        """The guardian's coin carrying the one condition the half names (a 🔐 lock's spend does the
        same from its vault)."""
        w = self.x.w
        cond = half["condition"]
        coin = w.sim.new_coin(self.guardian, 1)
        return w.keys.spend(coin, w.keys.label_of(self.guardian),
                            [[cond[0], cond[1], bytes.fromhex(cond[2][2:]), bytes.fromhex(cond[3][2:])]])

    def test_the_veto_lands_beside_the_guardians_message_alone(self):
        x = self.x
        rid = self.posted["root_id"]
        self.assertEqual(x.svc.d.chain_state.pending.root_id, rid)
        half = x.svc.guardian_veto(rid, self.guardian, hold=True)
        self.assertEqual(half["coin_id"], x.svc.d.coin.coin_id().hex())
        self.assertEqual(half["condition"][:2], [66, 23])
        spends = coin_spends(half["spends"])
        with self.assertRaises(Exception):  # the distributor's half alone: no message, refused
            x.svc.chain.push(spends, Signature.infinity())
        x.svc.chain.push(spends + [self.guardian_spend(half)], Signature.infinity())
        x.svc.follow()
        self.assertIsNone(x.svc.d.chain_state.pending, "the pending root is cleared")
        self.assertIsNone(x.svc.lease.guardian(), "the hold ends once the coin it named is spent")

    def test_the_hold_keeps_the_services_writers_off_the_coin(self):
        x = self.x
        rid = self.posted["root_id"]
        coin = x.svc.d.coin
        half = x.svc.guardian_veto(rid, self.guardian, hold=True)
        self.assertTrue(x.svc.lease.busy())
        x.w.advance_to(x.w.h + 11)  # a root is due
        self.assertIsNone(x.svc.operator_step(wait=5, poll=0))
        seq = ClaimSequencer(x.svc)
        seq.queue["p"] = Pending("p", [], Signature.infinity(), [], 0)
        self.assertIsNone(seq.run_batch(wait=5, poll=0))
        with self.assertRaisesRegex(LeaseBusy, "guardian is signing a veto"):
            x.intake.quote(x.request(nonce=3))
        self.assertEqual(x.svc.d.coin, coin, "the coin the lock signed for is still the singleton's")
        x.svc.release_guardian()
        self.assertFalse(x.svc.lease.busy())
        self.assertIsNone(x.svc.lease.guardian())
        del half

    def test_the_hold_lapses_with_the_dispute_window(self):
        x = self.x
        half = x.svc.guardian_veto(self.posted["root_id"], self.guardian, hold=True)
        x.clock.t += half["blocks_left"] * 18.75 + 61
        self.assertIsNone(x.svc.lease.guardian())

    def test_refusals(self):
        x = self.x
        rid = self.posted["root_id"]
        with self.assertRaisesRegex(ValueError, "not the distributor's guardian"):
            x.svc.guardian_veto(rid, b"\x42" * 32)
        with self.assertRaisesRegex(ValueError, "not this distributor's pending root"):
            x.svc.guardian_veto(rid + 1, self.guardian)
        pending = x.svc.d.chain_state.pending
        x.w.advance_to(pending.activates_at + 1)
        with self.assertRaisesRegex(ValueError, "(left its dispute window|not this distributor's pending root)"):
            x.svc.guardian_veto(rid, self.guardian)
        self.assertIsNone(x.svc.lease.guardian(), "a refused veto holds nothing")


if __name__ == "__main__":
    unittest.main()

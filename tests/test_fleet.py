"""One service hosting a distributor per reward asset (flpcr.service.fleet), on the simulator:

* the build pin (flpcr.build_pin): a distributor is accepted when the chain shows this build with
  this host's router and operator and the asked-for asset; wrong build, router, operator, config
  or asset is refused, by the check and by discovery;
* first-use launch (flpcr.service.launch): a CAT with no distributor gets one in its first
  campaign's own bundle, paid by the creator;
* the race rule: the first launch to confirm is the asset's distributor; a later launch quote is
  sent there as an ordinary create, with its coins untouched; a second distributor that confirms
  anyway is hosted and paid out but takes no creates;
* several campaigns on one pool: two creators back to back on one CAT, and two CATs in one block;
* the fleet's loop: roots for every distributor with the one operator key, claims, and a cold
  restart that finds every launched distributor from the chain alone.
"""

import dataclasses
import json
import threading
import time
import types
import unittest
import urllib.request
from unittest import mock

try:
    from chia_wallet_sdk import (Cat, CatInfo, CatSpend, Clvm, Coin, CoinSpend, CoinState, Constants, LineageProof, SecretKey, Signature,
                                 Spend, SpendBundle, cat_puzzle_hash, standard_puzzle_hash)

    from flpcr.build_pin import BuildPin, NotPinned, canonical_order
    from flpcr.chain.driver import FINALIZER_UPSTREAM, HEIGHT_WINDOW, Distributor, Puzzles
    from flpcr.chain.node_reader import NodeTrails
    from flpcr.chain.resync import ReadsDisagree, resync
    from flpcr.chain.signer import KeySigner
    from flpcr.chain.sim import SimWorld
    from flpcr.chain.values import to_program
    from flpcr.chain.state import ChainState
    from flpcr.clvm import sha256tree
    from flpcr.registry import pins_fingerprint
    from flpcr.service.chain import SimChain, bundle_json
    from flpcr.service.core import CampaignService, OperatorKey
    from flpcr.service.fleet import QUICK_TRIES, RETRY_FIRST, RETRY_MAX, Fleet
    from flpcr.service.http import PostLimit, serve
    from flpcr.service.intake import Moved, PoolInfo, Requote
    from flpcr.service.lease import LeaseBusy
    from flpcr.service.sequencer import FEE_PER_CLAIM

    HAVE_CHAIN = True
except (ImportError, FileNotFoundError):  # pragma: no cover
    HAVE_CHAIN = False

from flpcr import FixtureSource, HolderEvent
from flpcr.router import XCH, RouterRules

POOL, LP = b"\xb0" * 32, b"\x1b" * 32
ASSET_A, ASSET_B = b"\xca" * 32, b"\xcb" * 32
EXTRA = bytes.fromhex("37a90eb5185a9c4439a91ddc98bbadce7b4feba060d50116a067de66bf236615")
LAUNCHER = None if not HAVE_CHAIN else Constants.singleton_launcher_hash()


class HeldChain(SimChain):
    """A simulator chain whose pushes wait for `flush`, so several bundles land in one block."""

    def __init__(self, sim):
        super().__init__(sim)
        self.hold = False
        self.held = []

    def push(self, spends, signature, peers=False):
        if not self.hold:
            return super().push(spends, signature)
        self.held.append((list(spends), signature))
        return {"success": True}

    def flush(self):
        spends = [s for x in self.held for s in x[0]]
        sig = Signature.aggregate([x[1] for x in self.held])
        self.held = []
        self.sim.new_transaction(SpendBundle(spends, sig))


class TrailingChain(SimChain):
    """Peers at the tip beside a node that has not seen the spend of coin `last` (None: caught up)."""

    def __init__(self, sim, last):
        super().__init__(sim)
        self.last = last
        self.reader = self._reader(peers=True)

    def _reader(self, peers):
        chain = self

        class Reader:
            def coin_state(self, cid):
                s = chain.sim.coin_state(cid)
                if peers or s is None or chain.last is None:
                    return s
                if cid == chain.last or (s.spent_height and s.spent_height >= chain.gap):
                    return CoinState(s.coin, None, s.created_height)
                return None if s.created_height >= chain.gap else s

            def coin_spend(self, cid):
                s = self.coin_state(cid)
                return chain.sim.coin_spend(cid) if s is not None and s.spent_height is not None else None

            def children(self, cid):
                if cid == chain.last:
                    if peers:
                        raise NodeTrails("the node does not show what it created yet")
                    return []
                return chain.sim.children(cid)

        return Reader()

    @property
    def gap(self):
        return self.sim.coin_state(self.last).spent_height

    def spent(self, coin_id):
        s = self.sim.coin_state(coin_id)
        return s is not None and s.spent_height is not None

    def node_alone(self):
        return self._reader(peers=False)


class Refreshing:
    """A reader that notes each `refresh`, as NodeReader has and the simulator does not."""

    def __init__(self, reader, seen):
        self._reader, self._seen = reader, seen

    def __getattr__(self, name):
        return getattr(self._reader, name)

    def refresh(self):
        self._seen.append(1)


class FleetWorld:
    """An XCH primary distributor with the host's router and operator, a booted fleet over it, and
    creators holding XCH and two CATs."""

    def __init__(self, chain_cls=None, discover=True, rules=None):
        self.rules = rules or RouterRules.permissive()
        self.router_sk = SecretKey.from_seed(bytes([9]) * 32).derive_synthetic()
        self.router_ph = standard_puzzle_hash(self.router_sk.public_key())
        op_sk = SecretKey.from_seed(bytes([7]) * 32).derive_synthetic()
        self.op = OperatorKey(op_sk)
        w = self.w = SimWorld(engine_ph=self.op.puzzle_hash, raw_config={"router_ph": self.router_ph})
        w.wallets[self.op.puzzle_hash] = types.SimpleNamespace(sk=op_sk, pk=op_sk.public_key(), puzzle_hash=self.op.puzzle_hash)
        w.sim.new_coin(self.op.puzzle_hash, 10**13)  # the operator's fee wallet
        w.sim.new_coin(self.router_ph, 10**12)  # the router's message coins: one per create in a block
        w.sim.new_coin(self.router_ph, 10**12 + 1)
        w.advance_to(w.h + 3)
        self.alice = w.sim.bls(0)
        self.src = FixtureSource(lp_assets={POOL: LP}, events={LP: [HolderEvent(0, self.alice.puzzle_hash, 3)]})
        self.pools = {POOL: PoolInfo(frozenset({XCH, ASSET_A, ASSET_B}), 21)}
        self.chain = (chain_cls or SimChain)(w.sim)
        self.fleet = self.new_fleet(discover=discover)
        self.fleet.boot()

    def new_fleet(self, discover=True, **kw):
        return Fleet(self.chain, "testnet11", self.w.launcher_id, lambda cs: self.src, operator=self.op,
                     router_sk=self.router_sk, rules=self.rules, pools=lambda: self.pools, every=10,
                     discover=discover, **kw)

    @property
    def h(self):
        return self.w.sim.height()

    def creator(self):
        return self.w.sim.bls(0)

    def give_cat(self, who, asset, amount) -> "Cat":
        """A coin of `asset` at `who`, created by a real spend (its parent's spend is on chain, as
        the launch quote reads it)."""
        w = self.w
        clvm = w.clvm  # the Keys puzzles live in the SimWorld's allocator
        info = CatInfo(asset, None, w.keys.ph("minter"))
        grand = clvm.atom(b"mint" + asset + amount.to_bytes(8, "big") + who.puzzle_hash).tree_hash()
        parent = Coin(grand, info.puzzle_hash(), amount)
        coin = Coin(parent.coin_id(), info.puzzle_hash(), amount)
        w.sim.insert_coin(coin)
        minted = Cat(coin, LineageProof(grand, w.keys.ph("minter"), amount), info)
        clvm.spend_cats([CatSpend(minted, Spend(w.keys.puzzle("minter"),
                                                 to_program(clvm, [[51, who.puzzle_hash, amount, [who.puzzle_hash]]])))])
        w.sim.spend_coins(list(clvm.coin_spends()), [])
        return minted.child(who.puzzle_hash, amount)

    def request(self, creator, asset, **kw):
        body = {"creator": creator.puzzle_hash.hex(), "amount": 1_000_000, "length": 40, "kind": "LP_HOLD",
                "target": POOL.hex(), "claim_window": 160, "reward_asset": asset.hex()}
        body.update(kw)
        return body

    def sign(self, creator, spends):
        return KeySigner([creator.sk], EXTRA).sign(spends)

    # --- the creator's side of a launch, as the page builds it -----------------------------

    def launch_quote(self, creator, asset, amount=1_000_000, fleet=None, **kw):
        """Fund the creator, quote a launch: (quote, funding coin, seed Cat or None)."""
        w = self.w
        funding = w.sim.new_coin(creator.puzzle_hash, amount + 10**10)
        seed = None
        body = self.request(creator, asset, amount=amount, funding_coin=funding.coin_id().hex(), **kw)
        if asset != XCH:
            seed = self.give_cat(creator, asset, amount + 500)
            body["seed_coin"] = seed.coin.coin_id().hex()
        q = (fleet or self.fleet).launches.quote(body)
        return q, funding, seed

    def launch_bundle(self, creator, q, funding, seed, leave=None, drop=None, pay=None, more=()):
        """The creator's spends for a launch quote. `drop` names a launch condition to leave out
        (refusal tests): "hint", "announcement", "reserve". `pay`: mojos to the operator for the
        roots (default: what the quote asks). `more`: further coins of the CAT, each joining whole."""
        pay = q.get("operator_fee", 0) if pay is None else pay
        clvm = Clvm()
        launch = q["launch"]
        amount = q["fields"]["amount"]
        fee = q["network_fee"]
        is_cat = seed is not None
        deposit = 0 if is_cat else amount
        msg = bytes.fromhex(q["conditions"]["message"]["message"])
        eve = bytes.fromhex(launch["eve_coin"])
        reserve_ph = bytes.fromhex(launch["reserve_puzzle_hash"])
        hint = bytes.fromhex(launch["hint"]) if drop != "hint" else b"\x00" * 32
        conds = [[66, 23, msg, eve], [51, LAUNCHER, 1, [hint]]]
        if not is_cat and drop != "reserve":
            conds.append([51, reserve_ph, 0])
        if drop != "announcement":
            conds.append([61, bytes.fromhex(launch["launcher_announcement"])])
        if pay:
            conds.append([51, bytes.fromhex(q["conditions"]["operator_payment"]["puzzle_hash"]), pay])
        conds += [[51, creator.puzzle_hash, funding.amount - 1 - deposit - fee - pay], [52, fee]]
        clvm.spend_standard_coin(funding, creator.pk, clvm.delegated_spend([to_program(clvm, c) for c in conds]))
        if is_cat:
            leave = amount - sum(c.coin.amount for c in more) if leave is None else leave
            inner = [[51, creator.puzzle_hash, seed.coin.amount - leave, [creator.puzzle_hash]]]
            if drop != "reserve":
                inner.insert(0, [51, reserve_ph, 0, [reserve_ph]])
            clvm.spend_cats([CatSpend(seed, clvm.standard_spend(creator.pk, clvm.delegated_spend(
                [to_program(clvm, c) for c in inner]))),
                *(CatSpend(c, clvm.standard_spend(creator.pk, clvm.delegated_spend([]))) for c in more)])
        spends = list(clvm.coin_spends())
        return {"quote": q["quote"], "spend_bundle": bundle_json(spends, self.sign(creator, spends))}

    def launch(self, creator, asset, fleet=None, **kw):
        q, funding, seed = self.launch_quote(creator, asset, fleet=fleet, **kw)
        out = (fleet or self.fleet).launches.create(self.launch_bundle(creator, q, funding, seed), wait=5, poll=0)
        return q, out

    # --- an ordinary CAT create on a hosted distributor -------------------------------------

    def cat_create_bundle(self, creator, q, asset, cat=None, pay=None):
        clvm = Clvm()
        amount, fee = q["fields"]["amount"], q["network_fee"]
        pay = q.get("operator_fee", 0) if pay is None else pay
        msg = bytes.fromhex(q["conditions"]["message"]["message"])
        coin = self.w.sim.new_coin(creator.puzzle_hash, fee + 1 + pay)
        conds = [[66, 23, msg, bytes.fromhex(q["singleton"]["coin_id"])], [51, creator.puzzle_hash, 1], [52, fee]]
        if pay:
            conds.append([51, bytes.fromhex(q["conditions"]["operator_payment"]["puzzle_hash"]), pay])
        clvm.spend_standard_coin(coin, creator.pk, clvm.delegated_spend([to_program(clvm, c) for c in conds]))
        cat = cat or self.give_cat(creator, asset, amount + 7)
        clvm.spend_cats([CatSpend(cat, clvm.standard_spend(creator.pk, clvm.delegated_spend(
            [to_program(clvm, [51, creator.puzzle_hash, 7, [creator.puzzle_hash]])])))])
        spends = list(clvm.coin_spends())
        return {"quote": q["quote"], "spend_bundle": bundle_json(spends, self.sign(creator, spends))}

    def unspent(self, coin_id):
        s = self.w.sim.coin_state(coin_id)
        return s is not None and s.spent_height is None


def raw_launch(fx, router_ph=None, engine_ph=None, asset=XCH, finalizer=None, config=None, hint=True, state=None):
    """A distributor launched outside the fleet, hinted for this host: what anyone can put on
    chain. Its Config is the pin's template with `router_ph` / `config` overrides; `state`, when
    given, maps the genesis State's value to the one the eve is launched with instead."""
    w, pin = fx.w, fx.fleet.pin
    k = w.keys
    fund = w.sim.new_coin(k.ph("deployer"), 1)
    lid = Coin(fund.coin_id(), LAUNCHER, 1).coin_id()
    cfg = pin.config_for(lid, asset)
    for name, value in dict(config or {}, **({"router_ph": router_ph} if router_ph else {})).items():
        object.__setattr__(cfg, name, value)
    d = Distributor(Puzzles(Clvm()), cfg, engine_ph or pin.operator_ph, finalizer=finalizer)
    if state is not None:
        d.state = to_program(d.clvm, state(ChainState.genesis(engine_ph or pin.operator_ph).to_value()))
    conditions = d.funding_conditions(fund)
    if hint:
        conditions[0].append([pin.hint])
    seed_spends = []
    if asset != XCH:  # a CAT reserve is born from a seed coin of the CAT (an anyone-can-spend owner here)
        seed = fx.give_cat(types.SimpleNamespace(puzzle_hash=k.ph("deployer")), asset, 1)
        d.seed_reserve(seed)
        dc = d.clvm
        dc.spend_cats([CatSpend(seed, Spend(dc.deserialize(k.puzzle("deployer").serialize()), to_program(
            dc, [[51, d.reserve_ph, 0, [d.reserve_ph]], [51, k.ph("deployer"), 1]])))])
        seed_spends = list(dc.coin_spends())
    spends = [CoinSpend(fund, k.puzzle("deployer").serialize(), to_program(d.clvm, conditions).serialize()),
              d.launcher_spend(fund), *seed_spends]
    w.sim.spend_coins(spends, [])
    prepared = d.prepare([d.init(w.h)])
    w.sim.spend_coins(prepared.spends, [])
    d.apply(prepared)
    return lid


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestBuildPin(unittest.TestCase):
    """The pin check itself, on resynced distributors."""

    def setUp(self):
        self.fx = FleetWorld()
        self.pin = self.fx.fleet.pin
        self.got = resync(self.fx.w.sim, Puzzles(Clvm()), self.fx.w.launcher_id)

    def test_the_primary_is_the_pin(self):
        self.pin.check(self.got, reward_asset=XCH, pins=pins_fingerprint())
        self.assertEqual(self.pin.router_ph, self.fx.router_ph)
        self.assertEqual(self.pin.operator_ph, self.fx.op.puzzle_hash)

    def refused(self, why, pin=None, got=None, **kw):
        with self.assertRaises(NotPinned) as e:
            (pin or self.pin).check(got or self.got, **kw)
        self.assertIn(why, str(e.exception))

    def test_wrong_router_operator_asset_config_and_build_are_refused(self):
        self.refused("wrong router", dataclasses.replace(self.pin, router_ph=b"\x01" * 32))
        self.refused("wrong operator", dataclasses.replace(self.pin, operator_ph=b"\x02" * 32))
        self.refused("wrong asset", reward_asset=ASSET_A)
        self.refused("wrong config: guardian_ph", dataclasses.replace(self.pin, guardian_ph=b"\x03" * 32))
        self.refused("wrong config: dev_fee_ph", dataclasses.replace(self.pin, dev_fee_ph=b"\x04" * 32))
        self.refused("wrong config: fee_bps", dataclasses.replace(self.pin, fee_bps=301))
        self.refused("wrong config: dispute_bond", dataclasses.replace(self.pin, dispute_bond=1))
        self.refused("wrong build", pins="0" * 64)
        upstream = raw_launch(self.fx, finalizer=FINALIZER_UPSTREAM)
        self.refused("wrong build", got=resync(self.fx.w.sim, Puzzles(Clvm()), upstream))

    def test_a_pending_rotation_away_is_refused(self):
        got = self.got
        state = got.distributor.chain_state
        rotated = dataclasses.replace(state, rotation=types.SimpleNamespace(engine_ph=b"" * 32, effective_at=0))
        fake = types.SimpleNamespace(distributor=types.SimpleNamespace(finalizer_kind=got.distributor.finalizer_kind,
                                                                         chain_state=rotated), config=got.config)
        self.refused("rotation", got=fake)

    def test_an_older_operator_the_host_still_holds_is_accepted(self):
        """After a rotation the host launches under a new operator; a distributor born under, or
        still run by, an older key it holds is still its own (flpcr.service.keys)."""
        old, new = self.fx.op.puzzle_hash, b"\x05" * 32
        rotated = dataclasses.replace(self.pin, operator_ph=new, operators=(old,))
        rotated.check(self.got, reward_asset=XCH, pins=pins_fingerprint())
        self.assertIn(self.pin.hint, rotated.hints, "discovery still finds what the old key launched")
        self.assertEqual(rotated.hints[0], rotated.hint, "the launching operator's hint first")
        self.refused("wrong operator", dataclasses.replace(self.pin, operator_ph=new))

    def test_a_pending_rotation_to_a_held_key_is_accepted(self):
        got, new = self.got, b"\x05" * 32
        state = got.distributor.chain_state
        rotated = dataclasses.replace(state, rotation=types.SimpleNamespace(engine_ph=new, effective_at=0))
        fake = types.SimpleNamespace(distributor=types.SimpleNamespace(finalizer_kind=got.distributor.finalizer_kind,
                                                                         chain_state=rotated), config=got.config,
                                     initial_state_hash=got.initial_state_hash)
        dataclasses.replace(self.pin, operators=(new,)).check(fake)
        self.refused("rotation", got=fake)

    def test_the_canonical_order(self):
        a, b, c = b"\x0a" * 32, b"\x0b" * 32, b"\x0c" * 32
        self.assertEqual(canonical_order([(b, 7), (c, 5), (a, 7)]), [c, a, b])


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestDiscovery(unittest.TestCase):
    def setUp(self):
        self.fx = FleetWorld()

    def test_discovery_hosts_only_the_pinned_build(self):
        fx = self.fx
        good = raw_launch(fx)
        wrong_router = raw_launch(fx, router_ph=fx.w.keys.ph("router"))
        wrong_operator = raw_launch(fx, engine_ph=fx.w.keys.ph("engine"))
        wrong_build = raw_launch(fx, finalizer=FINALIZER_UPSTREAM)
        wrong_guardian = raw_launch(fx, config={"guardian_ph": fx.w.keys.ph("someone")})
        unhinted = raw_launch(fx, hint=False)
        added = fx.fleet.discover_new()
        self.assertEqual(added, [good])
        refused = fx.fleet.rejected
        self.assertIn("wrong router", refused[wrong_router])
        self.assertIn("wrong operator", refused[wrong_operator])
        self.assertIn("wrong build", refused[wrong_build])
        self.assertIn("wrong config: guardian_ph", refused[wrong_guardian])
        self.assertNotIn(unhinted, fx.fleet.hosted)
        self.assertNotIn(unhinted, refused)
        # The primary launched first, so it stays XCH's distributor; the newer one takes no creates.
        self.assertEqual(fx.fleet.canonical(XCH), fx.w.launcher_id)
        self.assertEqual(fx.fleet.gate(good), fx.w.launcher_id)


    def test_discovered_distributors_boot_at_once(self):
        """A restart boots the distributors it discovers `boot_workers` at a time, not one after
        another: three boots that each wait for the other two all finish, and are all hosted."""
        fx = self.fx
        lids = [raw_launch(fx) for _ in range(3)]
        meet = threading.Barrier(3, timeout=20)  # broken, and every boot fails, unless all three run at once
        boot = CampaignService.boot

        def boot_together(svc):
            if svc.launcher_id in lids:
                meet.wait()
            return boot(svc)

        fx.fleet.boot_workers = 3
        with mock.patch.object(CampaignService, "boot", boot_together):
            added = fx.fleet.discover_new()
        self.assertEqual(sorted(added), sorted(lids))
        self.assertTrue(all(fx.fleet.get(lid).build_pinned for lid in lids))
        self.assertEqual(fx.fleet.rejected, {})

    def test_one_worker_boots_one_after_another(self):
        fx = self.fx
        fx.fleet.boot_workers = 1
        good, bad, good2 = raw_launch(fx), raw_launch(fx, router_ph=fx.w.keys.ph("router")), raw_launch(fx)
        self.assertEqual(sorted(fx.fleet.discover_new()), sorted([good, good2]))
        self.assertIn("wrong router", fx.fleet.rejected[bad])

    def test_discovery_still_finds_what_an_older_operator_launched(self):
        """After `keys new-operator` the host launches under the new key, and still finds and hosts
        the distributors its older keys launched (their hint names the older key)."""
        fx = self.fx
        old_launch = raw_launch(fx)
        fx.fleet.pin = dataclasses.replace(fx.fleet.pin, operator_ph=b"" * 32, operators=(fx.op.puzzle_hash,))
        self.assertEqual(fx.fleet.discover_new(), [old_launch])

    # --- refusals read again (2026-12-23) ---

    def disagreeing(self, lid):
        """Every resync of `lid` finds the reserve already spent while `self.bad` holds; the fleet's
        clock is `self.now`. Returns the boots tried, by launcher."""
        fx, boots, boot = self.fx, [], CampaignService.boot
        self.bad, self.now = True, 1_000.0

        def flaky(svc):
            boots.append(svc.launcher_id)
            if svc.launcher_id == lid and self.bad:
                raise ReadsDisagree("the replayed reserve coin is not the unspent reserve on chain")
            return boot(svc)

        for p in (mock.patch.object(CampaignService, "boot", flaky),
                  mock.patch("flpcr.service.fleet.time.time", lambda: self.now)):
            p.start()
            self.addCleanup(p.stop)
        return boots

    def test_a_read_that_disagreed_is_tried_again_and_hosted(self):
        fx = self.fx
        lid = raw_launch(fx)
        self.disagreeing(lid)
        self.assertEqual(fx.fleet.discover_new(), [])
        self.assertIn("unspent reserve on chain; it will be read again", fx.fleet.describe()["refused"][lid.hex()])
        self.assertNotIn(lid, fx.fleet.hosted, "nothing is hosted on reads that disagree")
        self.bad = False
        fx.fleet.step(discover=False, log=lambda m: None)
        self.assertNotIn(lid, fx.fleet.hosted, "not due yet")
        self.now += RETRY_FIRST
        refreshed = []
        fx.fleet.chain.reader = Refreshing(fx.fleet.chain.reader, refreshed)
        said = []
        fx.fleet.step(discover=False, log=said.append)
        self.assertTrue(refreshed, "the answers that disagreed are forgotten first")
        self.assertTrue(fx.fleet.get(lid).build_pinned)
        self.assertEqual((fx.fleet.rejected, fx.fleet.retry_at), ({}, {}))
        self.assertTrue(any("read again" in m and lid.hex()[:12] in m for m in said))

    def test_retries_wait_longer_each_time_up_to_the_cap(self):
        fx = self.fx
        lid = raw_launch(fx)
        boots = self.disagreeing(lid)
        fx.fleet.discover_new()
        waits = []
        for _ in range(9):
            due, wait = fx.fleet.retry_at[lid]
            waits.append(wait)
            self.now = due - 1
            tried = len(boots)
            self.assertEqual(fx.fleet.retry_refused(), [])
            self.assertEqual(fx.fleet.discover_new(), [])
            self.assertEqual(len(boots), tried, "not read before it is due, by discovery either")
            self.now = due
            fx.fleet.retry_refused()
            self.assertEqual(len(boots), tried + 1)
        self.assertEqual(waits[:3], [RETRY_FIRST, 2 * RETRY_FIRST, 4 * RETRY_FIRST])
        self.assertEqual(waits[-1], RETRY_MAX)

    def test_what_the_chain_revealed_stays_refused(self):
        """Another build or another router is no node's mistake: never tried again, also when the
        retry of a disagreeing read is what found it."""
        fx = self.fx
        wrong_build = raw_launch(fx, finalizer=FINALIZER_UPSTREAM)
        wrong_router = raw_launch(fx, router_ph=fx.w.keys.ph("router"))
        boots = self.disagreeing(wrong_router)
        fx.fleet.discover_new()
        self.assertEqual(list(fx.fleet.retry_at), [wrong_router])
        self.bad = False
        self.now += RETRY_FIRST
        self.assertEqual(fx.fleet.retry_refused(), [])
        self.assertEqual(fx.fleet.retry_at, {})
        self.assertIn("wrong router", fx.fleet.rejected[wrong_router])
        self.assertNotIn("read again", fx.fleet.rejected[wrong_router])
        tried = len(boots)
        self.now += 10 * RETRY_MAX
        fx.fleet.retry_refused()
        self.assertEqual(len(boots), tried)
        self.assertNotIn(wrong_build, fx.fleet.hosted)

    def test_a_configured_distributor_is_tried_again_too(self):
        """One named in FLPCR_LAUNCHERS is hosted off the pin, on the retry as at boot."""
        fx = self.fx
        off = raw_launch(fx, router_ph=fx.w.keys.ph("router"), asset=ASSET_A)
        self.disagreeing(off)
        fleet = fx.new_fleet(discover=False)
        fleet.configured = [off]
        fleet.boot()
        self.assertIn("ReadsDisagree", fleet.rejected[off])
        self.bad = False
        self.now += RETRY_FIRST
        self.assertEqual(fleet.retry_refused(), [off])
        self.assertFalse(fleet.get(off).build_pinned)

    # --- a restart while the node trails the peers (2026-12-23) ---

    def two_spends(self):
        """ASSET_A's distributor, launched with a campaign and spent again by a second create."""
        fx = self.fx
        maker = fx.creator()
        fx.launch(maker, ASSET_A)
        h = fx.fleet.for_asset(ASSET_A)
        q = h.intake.quote(fx.request(maker, ASSET_A))
        h.intake.create(fx.cat_create_bundle(maker, q, ASSET_A), wait=5, poll=0)
        return h.launcher_id

    def trailing(self, lid):
        """A new fleet over a node that lacks the last spend of `lid`'s singleton, which the peers
        have: (fleet, chain, the singleton coin that spend made)."""
        fx = self.fx
        fx.fleet.discover_new()
        tip = fx.fleet.get(lid).service.d.coin.coin_id()
        chain = TrailingChain(fx.w.sim, fx.w.sim.coin_state(tip).coin.parent_coin_info)
        fleet = Fleet(chain, "testnet11", None, lambda cs: fx.src, operator=fx.op, router_sk=fx.router_sk,
                      rules=fx.rules, pools=lambda: fx.pools, every=10, template=fx.fleet.pin)
        return fleet, chain, tip

    def test_a_restart_on_a_trailing_node_hosts_on_its_view_and_builds_nothing(self):
        fx = self.fx
        lid = self.two_spends()
        fleet, chain, tip = self.trailing(lid)
        fleet.boot()
        svc = fleet.get(lid).service
        self.assertEqual(svc.d.coin.coin_id(), chain.last, "the older view, whole")
        before, said = fx.h, []
        fleet.step(log=said.append)
        self.assertEqual((fx.h, svc.d.coin.coin_id()), (before, chain.last), "nothing pushed, the state kept")
        self.assertTrue(any("waiting for the node" in m or "not posted" in m for m in said), said)
        with self.assertRaises(NodeTrails):
            fleet.get(lid).intake.quote(fx.request(fx.creator(), ASSET_A))
        chain.last = None  # the node catches up
        self.assertTrue(svc.follow())
        self.assertEqual(svc.d.coin.coin_id(), tip)

    def test_a_service_that_has_a_state_keeps_it(self):
        """The older view is for a service with none: a running one never steps back to it."""
        fx = self.fx
        svc = fx.fleet.get(self.two_spends()).service
        held = svc.d.coin.coin_id()
        svc.chain = TrailingChain(fx.w.sim, fx.w.sim.coin_state(held).coin.parent_coin_info)
        with self.assertRaises(NodeTrails):
            svc.boot()
        self.assertEqual(svc.d.coin.coin_id(), held)

    def test_a_failed_read_is_looked_for_again_on_the_next_pass(self):
        fx = self.fx
        lid = raw_launch(fx)
        hinted, boot, quiet = fx.chain.hinted, CampaignService.boot, lambda m: None
        with mock.patch.object(fx.chain, "hinted", side_effect=RuntimeError("HTTP 503")):
            with self.assertRaises(RuntimeError):
                fx.fleet.discover_new()
        with mock.patch.object(CampaignService, "boot", side_effect=RuntimeError("HTTP 503")):
            fx.fleet.step(discover=False, log=quiet)  # the hint read works, the boot does not
        self.assertNotIn(lid, fx.fleet.hosted)
        fx.fleet.step(discover=False, log=quiet)
        self.assertIn(lid, fx.fleet.hosted)
        calls = []
        fx.chain.hinted = lambda hint: calls.append(hint) or hinted(hint)
        fx.fleet.step(discover=False, log=quiet)
        self.assertEqual(calls, [], "a whole pass goes back to the clock")

    def test_looking_again_is_bounded(self):
        fx = self.fx
        raw_launch(fx)
        tried = []

        def broken(svc):
            tried.append(svc.launcher_id)
            raise RuntimeError("breaks every time")

        with mock.patch.object(CampaignService, "boot", broken), mock.patch("traceback.print_exc"):
            fx.fleet.discover_new()
            for _ in range(QUICK_TRIES + 5):
                fx.fleet.hosted.clear()  # only discovery is counted
                fx.fleet.step(discover=False, log=lambda m: None)
        self.assertLessEqual(len(set(tried)), 2)
        self.assertEqual(fx.fleet.unread, QUICK_TRIES + 1)

    def test_a_distributor_not_born_empty_is_refused_and_never_canonical(self):
        """F-B1 (2026-11-14 conformance review, part B): the launch chooses the eve's State, so a
        launch of the exact pinned build could start with a campaign row naming the launcher as
        creator and reclaim from honest creators' deposits. Only the empty genesis is hosted, byte
        for byte, and a refused launch never becomes an asset's distributor."""
        fx = self.fx
        good = raw_launch(fx)
        row = [b"\xfa" * 32, fx.w.keys.ph("thief"), 500_000, 1, 2, 1, 0, sha256tree([])]
        # The first (and only) launch for ASSET_A carries a row nobody created.
        seeded = raw_launch(fx, asset=ASSET_A, state=lambda v: v[:3] + [[row]] + v[4:])
        ninth = raw_launch(fx, state=lambda v: v + [b"\x01"])  # parses as genesis; bytes differ
        fx.fleet.discover_new()
        self.assertIn(good, fx.fleet.hosted)
        self.assertTrue(fx.fleet.get(good).build_pinned, fx.fleet.get(good).why_not)
        for bad in (seeded, ninth):
            self.assertNotIn(bad, fx.fleet.hosted)
            self.assertIn("not born empty", fx.fleet.rejected.get(bad, ""))
        self.assertIsNone(fx.fleet.canonical(ASSET_A), "a refused first launch must not become the asset's distributor")

    def test_a_configured_distributor_off_the_pin_is_hosted_but_never_canonical(self):
        """FLPCR_LAUNCHERS hosts any launcher it names, for reads and claims; only the build pin
        makes one an asset's distributor. A CAT whose only distributor is off the pin still launches."""
        fx = self.fx
        off = raw_launch(fx, router_ph=fx.w.keys.ph("router"), asset=ASSET_A)
        fleet = fx.new_fleet(discover=False)
        fleet.configured = [off]
        fleet.boot()
        self.assertIn(off, fleet.hosted)
        self.assertFalse(fleet.get(off).build_pinned)
        self.assertIn("wrong router", fleet.get(off).why_not)
        self.assertIsNone(fleet.canonical(ASSET_A))
        self.assertEqual(fleet.gate(off), off, "it takes no creates")
        q, _, _ = fx.launch_quote(fx.creator(), ASSET_A, fleet=fleet)  # not moved onto it
        self.assertNotEqual(q["launch"]["launcher_id"], off.hex())


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestFirstUseLaunch(unittest.TestCase):
    def setUp(self):
        self.fx = FleetWorld()

    def test_a_cat_launch_and_its_first_campaign_in_one_bundle(self):
        fx = self.fx
        creator = fx.creator()
        dev_before = sum(c.amount for c in fx.w.sim.unspent_coins(cat_puzzle_hash(ASSET_A, fx.fleet.pin.dev_fee_ph), False))
        router_before = sum(c.amount for c in fx.w.sim.unspent_coins(fx.router_ph, False))
        q, funding, seed = fx.launch_quote(creator, ASSET_A)
        launch = q["launch"]
        lid = bytes.fromhex(launch["launcher_id"])
        self.assertEqual(lid, Coin(funding.coin_id(), LAUNCHER, 1).coin_id())
        self.assertEqual(launch["reserve_parent"], seed.coin.coin_id().hex())
        self.assertEqual(q["singleton"]["coin_id"], launch["eve_coin"])
        self.assertEqual(q["fields"]["distributor"], launch["launcher_id"])
        out = fx.fleet.launches.create(fx.launch_bundle(creator, q, funding, seed), wait=5, poll=0)
        self.assertEqual(out["distributor"], lid.hex())
        hosted = fx.fleet.get(lid)
        self.assertTrue(hosted.build_pinned, hosted.why_not)
        self.assertEqual(fx.fleet.canonical(ASSET_A), lid)
        st = hosted.service.status()
        self.assertEqual([c["id"] for c in st["campaigns"]], [q["campaign"]])
        self.assertEqual(st["reserve"], q["budget"])
        self.assertEqual(st["reward_asset"], ASSET_A.hex())
        dev_after = sum(c.amount for c in fx.w.sim.unspent_coins(cat_puzzle_hash(ASSET_A, fx.fleet.pin.dev_fee_ph), False))
        self.assertEqual(dev_after - dev_before, q["fee"])
        self.assertEqual(sum(c.amount for c in fx.w.sim.unspent_coins(fx.router_ph, False)), router_before,
                         "the router pays nothing")
        # The creator's change: the seed's 500 back, and the XCH less the launcher's mojo and the fee.
        self.assertEqual(sum(c.amount for c in fx.w.sim.unspent_coins(cat_puzzle_hash(ASSET_A, creator.puzzle_hash), False)), 500)
        self.assertEqual(sum(c.amount for c in fx.w.sim.unspent_coins(creator.puzzle_hash, False)),
                         funding.amount - 1 - q["network_fee"])
        # A second campaign for the asset is an ordinary create there.
        with self.assertRaises(Moved) as e:
            fx.launch_quote(fx.creator(), ASSET_A)
        self.assertEqual(e.exception.distributor, lid)

    # Owner, 2026-12-26 (flpcr-mainnet): a launch was quoted while coinset's node trailed the chain, and
    # could no longer land minutes after it was signed.
    def _pushed_but_held(self, fx, run):
        """`run` pushes into a mempool that never lands it; each look at the peak is ten blocks on."""
        chain = fx.chain
        real, peaks, held = chain.peak, [], []

        def peak():
            if held:
                peaks.append(1)
            return real() + 10 * len(peaks)
        with mock.patch.object(chain, "peak", peak), \
                mock.patch.object(chain, "push", lambda *a, **kw: held.append(a) or {"success": True}):
            with self.assertRaisesRegex(ValueError, "expired and nothing was spent"):
                run()
        self.assertEqual(len(held), 1)
        self.assertLess(len(peaks), 12, "it does not wait out its half hour")

    def test_a_launch_that_can_no_longer_land_is_given_up_and_may_be_made_again(self):
        fx = self.fx
        creator = fx.creator()
        q, f, s = fx.launch_quote(creator, ASSET_A)
        bundle = fx.launch_bundle(creator, q, f, s)
        self._pushed_but_held(fx, lambda: fx.fleet.launches.create(bundle, wait=60, poll=0))
        self.assertTrue(fx.unspent(f.coin_id()))
        self.assertEqual(fx.fleet.launches.pushing, {})
        _, out = fx.launch(creator, ASSET_A, amount=1_000_001)
        self.assertEqual(out["status"], "created", out)

    def test_a_create_that_can_no_longer_land_is_given_up_and_may_be_made_again(self):
        fx = self.fx
        fx.launch(fx.creator(), ASSET_A)
        svc = fx.fleet.hosted[fx.fleet.canonical(ASSET_A)]
        creator = fx.creator()

        def bundle(amount):
            q = svc.intake.quote(fx.request(creator, ASSET_A, amount=amount))
            return fx.cat_create_bundle(creator, q, ASSET_A)
        held = bundle(1_000_000)
        self._pushed_but_held(fx, lambda: svc.intake.create(held, wait=60, poll=0))
        self.assertEqual(svc.intake.create(bundle(1_000_001), wait=5, poll=0)["status"], "created")

    def test_a_launch_is_quoted_and_sent_past_a_node_that_trails(self):
        fx = self.fx
        for _ in range(60):
            fx.w.sim.create_block()
        real, sent = type(fx.chain).push, []

        def push(chain, spends, signature, peers=False):
            sent.append(peers)
            return real(chain, spends, signature)
        tip = fx.w.sim.height()
        with mock.patch.object(type(fx.chain), "peak", lambda chain: chain.sim.height() - 40), \
                mock.patch.object(type(fx.chain), "spend_height", lambda chain: chain.sim.height()), \
                mock.patch.object(type(fx.chain), "newest_height", lambda chain: chain.sim.height()), \
                mock.patch.object(type(fx.chain), "push", push):
            q, out = fx.launch(fx.creator(), ASSET_A)
        self.assertEqual(out["status"], "created", out)
        self.assertGreaterEqual(q["fields"]["start"], tip + HEIGHT_WINDOW)
        self.assertEqual(sent, [True], "given to the peers too")

    def test_a_launch_from_many_reward_coins_is_quoted_what_it_needs(self):
        # Owner, 2026-12-26: a mainnet launch from five reward coins was quoted 0.002755 XCH and needed 0.003395.
        fx = self.fx
        creator = fx.creator()
        more = [fx.give_cat(creator, ASSET_A, 1_000 + i) for i in range(9)]
        q, funding, seed = fx.launch_quote(creator, ASSET_A)
        with self.assertRaisesRegex(ValueError, "this launch needs"):
            fx.fleet.launches.create(fx.launch_bundle(creator, q, funding, seed, more=more), wait=5, poll=0)
        short = q["network_fee"]
        q, funding, seed = fx.launch_quote(creator, ASSET_A, amount=1_000_001, xch_coins=1, cat_coins=10)
        self.assertGreater(q["network_fee"], short)
        self.assertLess(q["network_fee"], 10**10, "what the page believes a quote up to (createFee.ts)")
        out = fx.fleet.launches.create(fx.launch_bundle(creator, q, funding, seed, more=more), wait=5, poll=0)
        self.assertEqual(out["status"], "created", out)

    def test_an_xch_launch_is_moved_to_the_primary(self):
        with self.assertRaises(Moved) as e:
            self.fx.launch_quote(self.fx.creator(), XCH)
        self.assertEqual(e.exception.distributor, self.fx.w.launcher_id)

    def test_launch_bundles_missing_a_part_are_refused_before_push(self):
        fx = self.fx
        for drop, why in (("hint", "hint"), ("announcement", "announcement"), ("reserve", "empty reserve")):
            creator = fx.creator()
            q, funding, seed = fx.launch_quote(creator, ASSET_A)
            with self.assertRaises(ValueError) as e:
                fx.fleet.launches.create(fx.launch_bundle(creator, q, funding, seed, drop=drop), wait=5, poll=0)
            self.assertIn(why, str(e.exception))
            self.assertTrue(fx.unspent(funding.coin_id()) and fx.unspent(seed.coin.coin_id()))
        creator = fx.creator()
        q, funding, seed = fx.launch_quote(creator, ASSET_A)
        with self.assertRaises(ValueError) as e:
            fx.fleet.launches.create(fx.launch_bundle(creator, q, funding, seed, leave=999_999), wait=5, poll=0)
        self.assertIn("leaves 999,999", str(e.exception))
        self.assertIsNone(fx.fleet.canonical(ASSET_A))

    def test_the_funding_coin_must_be_the_creators_and_the_seed_the_reward_cat(self):
        fx = self.fx
        creator, other = fx.creator(), fx.creator()
        theirs = fx.w.sim.new_coin(other.puzzle_hash, 10**10)
        with self.assertRaises(ValueError) as e:
            fx.fleet.launches.quote(fx.request(creator, ASSET_A, funding_coin=theirs.coin_id().hex()))
        self.assertIn("creator's address", str(e.exception))
        mine = fx.w.sim.new_coin(creator.puzzle_hash, 10**10)
        wrong_asset = fx.give_cat(creator, ASSET_B, 10**6)
        with self.assertRaises(ValueError) as e:
            fx.fleet.launches.quote(fx.request(creator, ASSET_A, funding_coin=mine.coin_id().hex(),
                                               seed_coin=wrong_asset.coin.coin_id().hex()))
        self.assertIn("not a coin of the reward CAT", str(e.exception))
        # The seed at another address of the wallet (owner, 2026-11-28: Sage holds its CAT and its
        # XCH at different derivations) is quoted: its own signature spends it.
        elsewhere = fx.give_cat(other, ASSET_A, 10**6)
        q = fx.fleet.launches.quote(fx.request(creator, ASSET_A, funding_coin=mine.coin_id().hex(),
                                               seed_coin=elsewhere.coin.coin_id().hex()))
        self.assertEqual(q["launch"]["seed_coin"], elsewhere.coin.coin_id().hex())


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestLaunchRace(unittest.TestCase):
    def setUp(self):
        self.fx = FleetWorld()

    def test_the_second_launch_is_moved_onto_the_first_with_its_coins_untouched(self):
        fx = self.fx
        a, b = fx.creator(), fx.creator()
        qa, fa, sa = fx.launch_quote(a, ASSET_A)
        qb, fb, sb = fx.launch_quote(b, ASSET_A)  # both quoted while no distributor exists
        fx.fleet.launches.create(fx.launch_bundle(a, qa, fa, sa), wait=5, poll=0)
        winner = bytes.fromhex(qa["launch"]["launcher_id"])
        with self.assertRaises(Moved) as e:
            fx.fleet.launches.create(fx.launch_bundle(b, qb, fb, sb), wait=5, poll=0)
        self.assertEqual(e.exception.distributor, winner)
        self.assertTrue(fx.unspent(fb.coin_id()) and fx.unspent(sb.coin.coin_id()), "the loser's coins are untouched")
        self.assertNotIn(bytes.fromhex(qb["launch"]["launcher_id"]), fx.fleet.hosted)
        # Retried onto the winner as an ordinary create: both campaigns live on one distributor.
        intake = fx.fleet.for_asset(ASSET_A).intake
        q = intake.quote(fx.request(b, ASSET_A))
        self.assertEqual(q["fields"]["distributor"], winner.hex())
        intake.create(fx.cat_create_bundle(b, q, ASSET_A), wait=5, poll=0)
        ids = {c["id"] for c in fx.fleet.get(winner).service.status()["campaigns"]}
        self.assertEqual(ids, {qa["campaign"], q["campaign"]})

    def test_a_launch_waits_while_another_for_its_asset_is_confirming(self):
        fx = self.fx
        a = fx.creator()
        q, f, s = fx.launch_quote(a, ASSET_A)
        fx.fleet.launches.pushing[ASSET_A] = "someone else"
        with self.assertRaises(LeaseBusy):
            fx.fleet.launches.create(fx.launch_bundle(a, q, f, s), wait=5, poll=0)
        self.assertTrue(fx.unspent(f.coin_id()))
        del fx.fleet.launches.pushing[ASSET_A]
        fx.fleet.launches.create(fx.launch_bundle(a, q, f, s), wait=5, poll=0)
        self.assertIsNotNone(fx.fleet.canonical(ASSET_A))

    def test_two_hosts_launching_at_once_both_serve_and_the_first_is_canonical(self):
        """Out of band (a second host with the same keys, no discovery): both launches confirm.
        Both distributors are hosted and posted for; only the first takes creates."""
        fx = self.fx
        other = fx.new_fleet(discover=False)
        other.boot()
        qa, _ = fx.launch(fx.creator(), ASSET_A)
        qb, _ = fx.launch(fx.creator(), ASSET_A, fleet=other)
        first, second = bytes.fromhex(qa["launch"]["launcher_id"]), bytes.fromhex(qb["launch"]["launcher_id"])
        self.assertEqual(fx.fleet.discover_new(), [second])
        self.assertTrue(fx.fleet.get(second).build_pinned)
        self.assertEqual(fx.fleet.canonical(ASSET_A), first)
        self.assertEqual(fx.fleet.gate(second), first)
        with self.assertRaises(Moved) as e:
            fx.fleet.get(second).intake.quote(fx.request(fx.creator(), ASSET_A))
        self.assertEqual(e.exception.distributor, first)
        # The late one's campaign is still scored and paid: the fleet posts its roots.
        fx.w.advance_to(qb["fields"]["start"] + 12)
        out = fx.fleet.step(discover=False, log=lambda m: None)
        self.assertEqual(out[second.hex()]["posted"]["root_id"], 1)
        self.assertEqual(out[first.hex()]["posted"]["root_id"], 1)


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestTwoRevisions(unittest.TestCase):
    """Owner (2026-12-22): running campaigns stay on the distributors they were launched on, as they
    are, until they end; new campaigns go to distributors with revision 2's puzzles."""

    GRACE = 200

    def setUp(self):
        self.fx = FleetWorld()  # an XCH primary of revision 1
        self.old_cat = bytes.fromhex(self.fx.launch(self.fx.creator(), ASSET_A)[0]["launch"]["launcher_id"])
        self.fx.fleet = self.fx.new_fleet(reclaim_grace=self.GRACE)  # restarted with the setting
        self.fx.fleet.boot()
        self.old_xch = self.fx.w.launcher_id

    def test_the_old_ones_stay_hosted_and_take_no_creates(self):
        fx = self.fx
        rows = {r["launcher_id"]: r for r in fx.fleet.describe()["distributors"]}
        self.assertEqual(set(rows), {self.old_xch.hex(), self.old_cat.hex()})
        self.assertEqual(fx.fleet.rejected, {})
        for lid, asset in ((self.old_xch, XCH), (self.old_cat, ASSET_A)):
            row = rows[lid.hex()]
            self.assertEqual((row["revision"], row["build_pinned"], row["canonical"], row["creates"]), (1, False, False, False))
            self.assertIsNone(fx.fleet.canonical(asset))
            self.assertEqual(fx.fleet.for_asset(asset).launcher_id, lid)  # its reads still answer
            with self.assertRaises(Moved) as e:
                fx.fleet.get(lid).intake.quote(fx.request(fx.creator(), asset))
            self.assertIn("quote a launch", str(e.exception))
        self.assertEqual(fx.fleet.home().launcher_id, self.old_xch)

    def test_new_campaigns_launch_revision_2_beside_them(self):
        fx = self.fx
        creators = {XCH: fx.creator(), ASSET_A: fx.creator()}
        lids = {}
        for asset, old in ((XCH, self.old_xch), (ASSET_A, self.old_cat)):
            q, _ = fx.launch(creators[asset], asset)
            lid = lids[asset] = bytes.fromhex(q["launch"]["launcher_id"])
            self.assertEqual(q["launch"]["config"]["reclaim_grace"], self.GRACE)
            hosted = fx.fleet.get(lid)
            self.assertTrue(hosted.build_pinned, hosted.why_not)
            self.assertEqual(hosted.service.s.resynced.config.revision, 2)
            self.assertEqual(fx.fleet.canonical(asset), lid)
            self.assertEqual(fx.fleet.gate(old), lid)
            with self.assertRaises(Moved) as e:
                fx.fleet.get(old).intake.quote(fx.request(fx.creator(), asset))
            self.assertEqual(e.exception.distributor, lid)
        # The second campaign for the asset is an ordinary create, on revision 2.
        b = fx.creator()
        q = fx.fleet.for_asset(ASSET_A).intake.quote(fx.request(b, ASSET_A))
        fx.fleet.for_asset(ASSET_A).intake.create(fx.cat_create_bundle(b, q, ASSET_A), wait=5, poll=0)
        self.assertEqual(q["fields"]["distributor"], lids[ASSET_A].hex())
        # Both revisions get their roots from the one loop, and a restart finds all of them.
        fx.w.advance_to(q["fields"]["start"] + 12)
        out = fx.fleet.step(discover=False, log=lambda m: None)
        for lid in (self.old_cat, *lids.values()):
            self.assertEqual(out[lid.hex()]["posted"]["root_id"], 1, out[lid.hex()])
        again = fx.new_fleet(reclaim_grace=self.GRACE)
        again.boot()
        self.assertEqual(set(again.hosted), {self.old_xch, self.old_cat, *lids.values()})
        self.assertEqual([again.canonical(a) for a in (XCH, ASSET_A)], [lids[XCH], lids[ASSET_A]])

    def test_a_revision_2_campaign_runs_to_its_reclaim(self):
        """The service alone: roots, the final root, the claim window from it, the reclaim check."""
        fx = self.fx
        q, _ = fx.launch(fx.creator(), XCH)
        svc = fx.fleet.get(bytes.fromhex(q["launch"]["launcher_id"])).service
        cid, end = bytes.fromhex(q["campaign"]), q["fields"]["end"]
        row = lambda: svc.status()["campaigns"][0]  # noqa: E731
        self.assertEqual((row()["reclaim_from"], row()["final_root"]), (end + 160, False))
        fx.w.advance_to(end + 150)  # the operator was away
        posted = svc.operator_step(wait=5, poll=0)
        self.assertEqual(posted["end"], end)
        at = svc.d.chain_state.pending.activates_at
        self.assertGreater(at, end + 160)
        self.assertEqual((row()["reclaim_from"], row()["final_root"]), (at + 160, True))
        fx.w.advance_to(at)
        self.assertEqual(row()["phase"], "claim window")
        with self.assertRaisesRegex(ValueError, "full claim window"):
            svc.reclaim_ready(svc.d.chain_state, fx.h, cid, self.GRACE)
        fx.w.advance_to(at + 160)
        self.assertEqual(row()["phase"], "reclaimable")
        self.assertEqual(svc.reclaim_ready(svc.d.chain_state, fx.h, cid, self.GRACE).id, cid)

    def test_a_campaign_nobody_earned_gets_its_final_root(self):
        fx = self.fx
        q, _ = fx.launch(fx.creator(), XCH, kind="LP_HOLD", excluded=[fx.alice.puzzle_hash.hex()])
        lid = bytes.fromhex(q["launch"]["launcher_id"])
        svc = fx.fleet.get(lid).service
        fx.w.advance_to(q["fields"]["end"] + 1)
        svc.operator_step(wait=5, poll=0)
        root = svc.d.chain_state.pending
        self.assertEqual((root.root, root.totals), (bytes(32), ((bytes.fromhex(q["campaign"]), 0),)))
        fx.w.advance_to(root.activates_at)
        self.assertIsNone(svc.operator_step(wait=5, poll=0))  # nothing more to say
        again = fx.new_fleet(reclaim_grace=self.GRACE)
        again.boot()
        self.assertIsNone(again.get(lid).service.s.mismatch)  # the engine rebuilds that root
        from flpcr.service.watcher import Watcher
        report = Watcher(fx.chain, lid, lambda cs: fx.src, network="testnet11",
                         manifests=lambda rid, mh: svc.manifest(mh)).check()
        self.assertEqual((report.reasons, report.diff), ([], []), vars(report))

    def test_without_the_setting_a_revision_2_distributor_is_not_this_build(self):
        fx = self.fx
        q, _ = fx.launch(fx.creator(), XCH)
        plain = fx.new_fleet()
        plain.boot()
        lid = bytes.fromhex(q["launch"]["launcher_id"])
        self.assertNotIn(lid, plain.hosted)
        self.assertIn("wrong", plain.rejected[lid])
        self.assertEqual(plain.canonical(XCH), self.old_xch)

    def test_a_grace_under_the_floor_does_not_boot(self):
        with self.assertRaises(ValueError):
            self.fx.new_fleet(reclaim_grace=159).boot()


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestSamePool(unittest.TestCase):
    """Owner (2026-11-14): several campaigns on one pool at once, by different creators, unless
    they land in the same block on the same distributor. No per-pool uniqueness."""

    def test_two_creators_one_pool_one_cat_back_to_back(self):
        fx = FleetWorld()
        fx.launch(fx.creator(), ASSET_A)
        intake = fx.fleet.for_asset(ASSET_A).intake
        a, b = fx.creator(), fx.creator()
        cat_a, cat_b = fx.give_cat(a, ASSET_A, 1_000_007), fx.give_cat(b, ASSET_A, 1_000_007)  # minted ahead
        qa = intake.quote(fx.request(a, ASSET_A))
        qb = intake.quote(fx.request(b, ASSET_A))
        self.assertEqual(qa["singleton"]["coin_id"], qb["singleton"]["coin_id"])
        at_a = intake.create(fx.cat_create_bundle(a, qa, ASSET_A, cat_a), wait=5, poll=0)["height"]
        with self.assertRaises(Requote):  # same coin: the second lands next block, re-quoted
            intake.create(fx.cat_create_bundle(b, qb, ASSET_A, cat_b), wait=5, poll=0)
        qb = intake.quote(fx.request(b, ASSET_A))
        at_b = intake.create(fx.cat_create_bundle(b, qb, ASSET_A, cat_b), wait=5, poll=0)["height"]
        self.assertEqual(at_b, at_a + 1)
        rows = fx.fleet.for_asset(ASSET_A).service.status()["campaigns"]
        live = [r for r in rows if r["target"] == POOL.hex() and r["creator"] in (a.puzzle_hash.hex(), b.puzzle_hash.hex())]
        self.assertEqual(len(live), 2)

    def test_two_cats_one_pool_one_block(self):
        fx = FleetWorld(chain_cls=HeldChain)
        a, b = fx.creator(), fx.creator()
        qa, fa, sa = fx.launch_quote(a, ASSET_A)
        qb, fb, sb = fx.launch_quote(b, ASSET_B)
        bundles = [fx.launch_bundle(a, qa, fa, sa), fx.launch_bundle(b, qb, fb, sb)]
        fx.chain.hold = True
        results, errors = [], []

        def run(body):
            try:
                results.append(fx.fleet.launches.create(body, wait=20, poll=0.05))
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=run, args=(x,)) for x in bundles]
        for t in threads:
            t.start()
        deadline = time.time() + 20
        while len(fx.chain.held) < 2 and time.time() < deadline and not errors:
            time.sleep(0.02)
        fx.chain.hold = False
        fx.chain.flush()
        for t in threads:
            t.join(30)
        self.assertEqual(errors, [])
        heights = {r["height"] for r in results}
        self.assertEqual(len(heights), 1, "both launches landed in one block")
        la, lb = fx.fleet.canonical(ASSET_A), fx.fleet.canonical(ASSET_B)
        self.assertNotEqual(la, lb)
        for lid, q in ((la, qa), (lb, qb)):
            rows = fx.fleet.get(lid).service.status()["campaigns"]
            self.assertEqual([(r["id"], r["target"]) for r in rows], [(q["campaign"], POOL.hex())])


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestFleetLoop(unittest.TestCase):
    def test_roots_claims_and_a_cold_restart_for_every_distributor(self):
        fx = FleetWorld()
        qa, _ = fx.launch(fx.creator(), ASSET_A)
        qb, _ = fx.launch(fx.creator(), ASSET_B)
        la, lb = fx.fleet.canonical(ASSET_A), fx.fleet.canonical(ASSET_B)
        fx.w.advance_to(max(qa["fields"]["end"], qb["fields"]["end"]) + 1)
        out = fx.fleet.step(discover=False, log=lambda m: None)
        for lid in (la, lb):
            self.assertEqual(out[lid.hex()]["posted"]["root_id"], 1)
        hosted = fx.fleet.get(la)
        fx.w.advance_to(hosted.service.status()["pending"]["activates_at"] + 1)
        leaf = next(x for x in hosted.service.claimable(fx.alice.puzzle_hash)["claims"] if x["campaign"] == qa["campaign"])
        self.assertGreater(leaf["claimable"], 0)
        funder = fx.w.sim.bls(0)
        coin = fx.w.sim.new_coin(funder.puzzle_hash, 10**11)
        clvm = Clvm()
        clvm.spend_standard_coin(coin, funder.pk, clvm.delegated_spend(
            [to_program(clvm, [51, funder.puzzle_hash, coin.amount - FEE_PER_CLAIM])]))
        spends = list(clvm.coin_spends())
        body = {"claims": [{"campaign": qa["campaign"], "puzzle_hash": fx.alice.puzzle_hash.hex(),
                            "public_key": fx.alice.pk.to_bytes().hex()}],
                "signature": fx.alice.sk.sign(bytes.fromhex(leaf["leaf"])).to_bytes().hex(),
                "spend_bundle": bundle_json(spends, KeySigner([funder.sk], EXTRA).sign(spends))}
        hosted.sequencer.submit(body)
        fx.fleet.step(discover=False, log=lambda m: None)
        deadline = time.time() + 20  # the pass starts the batch on a thread of its own
        while hosted.sequencer._kicking and time.time() < deadline:
            time.sleep(0.05)
        paid = sum(c.amount for c in fx.w.sim.unspent_coins(cat_puzzle_hash(ASSET_A, fx.alice.puzzle_hash), False))
        self.assertEqual(paid, leaf["claimable"])
        # The status names where the reserve sits: the CAT reserve coin is at CAT(asset, that hash).
        st = hosted.service.status()
        reserve_ph = bytes.fromhex(st["reserve_puzzle_hash"])
        held = [c for c in fx.w.sim.unspent_coins(cat_puzzle_hash(ASSET_A, reserve_ph), False)]
        self.assertEqual(sum(c.amount for c in held), st["reserve"])
        # A fresh service, from the chain alone, hosts all three with the same canonical choices.
        cold = fx.new_fleet()
        cold.boot()
        self.assertEqual(set(cold.hosted), {fx.w.launcher_id, la, lb})
        self.assertEqual((cold.canonical(ASSET_A), cold.canonical(ASSET_B)), (la, lb))
        self.assertTrue(all(h.build_pinned for h in cold.hosted.values()))

    def test_a_primary_and_the_others_each_serve_their_watcher(self):
        """The guardian lock's tab reads /d/<launcher>/api/v1/watch, the primary's included."""
        from flpcr.service.main import watcher_factory

        def make(lid):
            report = types.SimpleNamespace(alert=lambda: {"launcher_id": lid.hex(), "status": "MATCH"})
            return types.SimpleNamespace(launcher_id=lid, last=report)

        fx = FleetWorld()
        fx.launch(fx.creator(), ASSET_A)
        la, home = fx.fleet.canonical(ASSET_A), fx.w.launcher_id
        primary = make(home)
        fleet = fx.new_fleet()
        fleet.watcher_factory = watcher_factory(primary, make)
        fleet.boot()
        server = serve(None, 0, None, None, primary, fleet=fleet)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            for path, lid in ((f"/d/{home.hex()}", home), (f"/d/{la.hex()}", la), ("", home)):
                with urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}{path}/api/v1/watch") as r:
                    self.assertEqual(json.loads(r.read())["launcher_id"], lid.hex(), path)
        finally:
            server.shutdown()

    def test_http_routes(self):
        fx = FleetWorld()
        qa, _ = fx.launch(fx.creator(), ASSET_A)
        la = fx.fleet.canonical(ASSET_A)
        server = serve(None, 0, fleet=fx.fleet, post_limit=PostLimit(1000))
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def get(path):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}") as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())

        def post(path, body):
            req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())

        try:
            code, fleet = get("/api/v1/fleet")
            self.assertEqual(code, 200)
            rows = {r["launcher_id"]: r for r in fleet["distributors"]}
            self.assertTrue(rows[la.hex()]["canonical"] and rows[la.hex()]["creates"])
            self.assertEqual(fleet["build"]["router_ph"], fx.router_ph.hex())
            self.assertEqual(get("/api/v1/status")[1]["launcher_id"], fx.w.launcher_id.hex())
            self.assertEqual(get(f"/d/{la.hex()}/api/v1/status")[1]["launcher_id"], la.hex())
            self.assertEqual(get(f"/a/{ASSET_A.hex()}/api/v1/status")[1]["launcher_id"], la.hex())
            self.assertEqual(get(f"/a/{ASSET_B.hex()}/api/v1/status")[0], 404)
            terms = get(f"/api/v1/launch/terms/{ASSET_B.hex()}")[1]
            self.assertEqual((terms["reward_asset"], terms["distributor"]), (ASSET_B.hex(), None))
            self.assertEqual(get(f"/api/v1/launch/terms/{ASSET_A.hex()}")[1]["distributor"], la.hex())
            code, body = post("/api/v1/launch/quote", fx.request(fx.creator(), ASSET_A,
                                                                funding_coin=fx.w.sim.new_coin(b"\x00" * 32, 1).coin_id().hex()))
            self.assertEqual((code, body["requote"], body["distributor"]), (409, True, la.hex()))
        finally:
            server.shutdown()



@unittest.skipUnless(HAVE_CHAIN, "needs chia_wallet_sdk and the compiled build")
class TestTemplateMode(unittest.TestCase):
    """Mainnet hosting (owner, 2026-11-25: "anyone should be able to launch a campaign"): no primary
    distributor and no operator-paid launch. The build pin comes from the host's settings
    (guardian, admin, dev fee, its two keys, production Config defaults) and the first creator's
    campaign launches the first distributor, which the host then finds by its hint and serves."""

    GUARDIAN, ADMIN, DEV = b"\x6a" * 32, b"\x6b" * 32, b"\x6c" * 32

    def template(self, fx, **kw):
        from flpcr.build_pin import BuildPin
        roles = dict(operator_ph=fx.op.puzzle_hash, router_ph=fx.router_ph, guardian_ph=self.GUARDIAN,
                     admin_ph=self.ADMIN, dev_fee_ph=self.DEV, pins=fx.fleet.pins)
        roles.update(kw)
        return BuildPin.template("testnet11", **roles)

    def fleet(self, fx, template=None, discover=True):
        return Fleet(fx.chain, "testnet11", None, lambda cs: fx.src, operator=fx.op, router_sk=fx.router_sk,
                     rules=RouterRules.permissive(), pools=lambda: fx.pools, every=10, discover=discover,
                     template=template or self.template(fx))

    def test_the_template_is_the_production_config(self):
        from flpcr.distributor import Config, DEFAULT_DISPUTE_BOND
        fx = FleetWorld(discover=False)
        pin = self.template(fx)
        d = Config(bytes(32), bytes(32), self.DEV, self.ADMIN, self.GUARDIAN, fx.router_ph)
        self.assertEqual((pin.dispute_blocks, pin.rotate_delay, pin.dispute_bond, pin.fee_bps, pin.max_campaigns),
                         (d.dispute_blocks, d.rotate_delay, DEFAULT_DISPUTE_BOND, d.fee_bps, d.max_campaigns))
        self.assertEqual((pin.guardian_ph, pin.admin_ph, pin.dev_fee_ph), (self.GUARDIAN, self.ADMIN, self.DEV))
        with self.assertRaisesRegex(ValueError, "not template fields"):
            self.template(fx, reward_asset=bytes(32))
        with self.assertRaisesRegex(ValueError, "rotate_delay must exceed"):
            self.template(fx, rotate_delay=1)

    def test_boot_empty_then_the_first_creator_launches_xch(self):
        fx = FleetWorld(discover=False)
        fleet = self.fleet(fx)
        fleet.boot()
        self.assertTrue(fleet.booted)
        self.assertEqual(fleet.hosted, {}, "the primary-mode world's distributor does not pass this pin")
        self.assertIsNone(fleet.home())
        self.assertTrue(fleet.describe()["template"])
        self.assertEqual(fleet.describe()["following"], [])
        rows = [{"did": "ab" * 32, "through": 7, "nfts": 3}]
        plain, fleet.source_for = fleet.source_for, lambda campaigns: None
        fleet.source_for.index = types.SimpleNamespace(following=lambda: rows)
        self.assertEqual(fleet.describe()["following"], rows)
        fleet.source_for = plain
        self.assertEqual(fleet.terms(XCH)["reward_asset"], XCH.hex())
        q, out = fx.launch(fx.creator(), XCH, fleet=fleet, length=80, claim_window=300)
        lid = bytes.fromhex(out["distributor"])
        self.assertEqual(fleet.canonical(XCH), lid)
        self.assertIs(fleet.home(), fleet.get(lid))
        h = fleet.get(lid)
        self.assertTrue(h.build_pinned, h.why_not)
        cfg = h.service.d.cfg
        self.assertEqual((cfg.guardian_ph, cfg.admin_ph, cfg.dev_fee_ph, cfg.router_ph),
                         (self.GUARDIAN, self.ADMIN, self.DEV, fx.router_ph))
        self.assertEqual(len(h.service.s.campaigns), 1)
        self.assertEqual(fx.w.sim.coin_state(bytes.fromhex(q["launch"]["funding_coin"])).spent_height is not None, True)
        fleet.step()  # the operator loop runs on the launched distributor
        # A cold restart finds it from chain alone, by its hint.
        again = self.fleet(fx)
        again.boot()
        self.assertEqual(again.canonical(XCH), lid)
        self.assertTrue(again.get(lid).build_pinned)

    def test_a_template_must_name_this_hosts_keys(self):
        fx = FleetWorld(discover=False)
        with self.assertRaisesRegex(ValueError, "router is not this host's"):
            self.fleet(fx, self.template(fx, router_ph=b"\x01" * 32)).boot()
        with self.assertRaisesRegex(ValueError, "operator is not this host's"):
            self.fleet(fx, self.template(fx, operator_ph=b"\x02" * 32)).boot()
        with self.assertRaisesRegex(ValueError, "another compiled build"):
            self.fleet(fx, self.template(fx, pins="0" * 64)).boot()
        with self.assertRaisesRegex(ValueError, "no primary distributor and no template"):
            Fleet(fx.chain, "testnet11", None, lambda cs: fx.src).boot()

    def test_a_distributor_under_another_guardian_is_refused(self):
        """Discovery only hosts what the template pins: a launch hinted for this host under any other
        guardian (or admin) never takes creates."""
        fx = FleetWorld(discover=False)
        other = self.fleet(fx, self.template(fx, guardian_ph=b"\x99" * 32))
        other.boot()
        _, out = fx.launch(fx.creator(), XCH, fleet=other, length=80, claim_window=300)
        stray = bytes.fromhex(out["distributor"])
        fleet = self.fleet(fx)
        fleet.boot()
        self.assertNotIn(stray, fleet.hosted)
        self.assertIn("guardian_ph", fleet.rejected.get(stray, ""))
        self.assertIsNone(fleet.canonical(XCH))

    def test_template_from_the_hosts_env(self):
        """main.template_from_env: the guardian from FLPCR_GUARDIAN_ADDRESS, the admin and dev fee
        from flpcr.networks (mainnet: the dev fee address only from its env), both keys required."""
        from chia_wallet_sdk import Address
        from flpcr.service.main import template_from_env
        fx = FleetWorld(discover=False)
        xch = lambda b: Address(b, "xch").encode()  # noqa: E731 -- made-up addresses, never the real ones
        env = {"FLPCR_GUARDIAN_ADDRESS": xch(self.GUARDIAN), "VITE_CFMM_POOL_DEV_FEE_ADDRESS_MAINNET": xch(self.DEV)}
        pin = template_from_env("mainnet", env, fx.op, fx.router_sk)
        self.assertEqual((pin.network, pin.guardian_ph, pin.admin_ph, pin.dev_fee_ph, pin.router_ph, pin.operator_ph),
                         ("mainnet", self.GUARDIAN, self.DEV, self.DEV, fx.router_ph, fx.op.puzzle_hash))
        pin = template_from_env("mainnet", {**env, "FLPCR_ADMIN_ADDRESS": xch(self.ADMIN)}, fx.op, fx.router_sk)
        self.assertEqual(pin.admin_ph, self.ADMIN)
        # Mainnet's settings (owner, 2026-11-28): a 1-hour dispute window, a bond of about $100.
        self.assertEqual((pin.dispute_blocks, pin.dispute_bond), (192, 110_000_000_000_000))
        self.assertGreater(pin.rotate_delay, pin.dispute_blocks)
        test = template_from_env("testnet11", {"FLPCR_GUARDIAN_ADDRESS": Address(self.GUARDIAN, "txch").encode()}, fx.op, fx.router_sk)
        self.assertEqual(test.dispute_blocks, 38, "testnet keeps its 12-minute window")
        with self.assertRaisesRegex(ValueError, "FLPCR_GUARDIAN_ADDRESS"):
            template_from_env("mainnet", {k: v for k, v in env.items() if k != "FLPCR_GUARDIAN_ADDRESS"}, fx.op, fx.router_sk)
        with self.assertRaisesRegex(ValueError, "needs FLPCR_OPERATOR_SK and FLPCR_ROUTER_SK"):
            template_from_env("mainnet", env, None, fx.router_sk)
        with self.assertRaises(ValueError):  # the dev fee address is required on mainnet
            template_from_env("mainnet", {"FLPCR_GUARDIAN_ADDRESS": xch(self.GUARDIAN)}, fx.op, fx.router_sk)
        with self.assertRaises(ValueError):  # a testnet address on mainnet
            template_from_env("mainnet", {**env, "FLPCR_GUARDIAN_ADDRESS": Address(self.GUARDIAN, "txch").encode()},
                              fx.op, fx.router_sk)

    def test_http_before_and_after_the_first_launch(self):
        fx = FleetWorld(discover=False)
        fleet = self.fleet(fx)
        fleet.boot()
        server = serve(None, 0, fleet=fleet, post_limit=PostLimit(1000))
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def get(path):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}") as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())

        try:
            code, health = get("/health")
            self.assertEqual((code, health["distributors"]), (200, 0))
            self.assertEqual(get("/api/v1/status")[0], 404)
            code, terms = get(f"/api/v1/launch/terms/{XCH.hex()}")
            self.assertEqual((code, terms["distributor"]), (200, None))
            code, desc = get("/api/v1/fleet")
            self.assertEqual((code, desc["primary"], desc["template"]), (200, None, True))
            self.assertEqual(desc["build"]["guardian_ph"], self.GUARDIAN.hex())
            _, out = fx.launch(fx.creator(), XCH, fleet=fleet, length=80, claim_window=300)
            code, status = get("/api/v1/status")
            self.assertEqual((code, status["launcher_id"]), (200, out["distributor"]))
            self.assertEqual(get(f"/api/v1/launch/terms/{XCH.hex()}")[1]["distributor"], out["distributor"])
        finally:
            server.shutdown()


if __name__ == "__main__":
    unittest.main()

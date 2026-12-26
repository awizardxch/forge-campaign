"""Group launches: one campaign paid in several reward coins, created by ONE bundle (issue 799).

A distributor holds one reward asset, so a campaign that pays XCH, LOVE and CASTER to one collection
is three campaigns on three distributors. Each used to be its own launch, with its own signature and
its own operator fee (at least 1 XCH on mainnet). A group is one request across the fleet:

    POST /api/v1/group/quote   {<the shared terms, as POST /api/v1/campaigns/quote>,
                                "rewards": [{"reward_asset": hex, "amount": mojos,
                                             "funding_coin": id, "seed_coin": id}, ...]}
    POST /api/v1/group/create  {"group": id, "spend_bundle": {...}}

A reward whose distributor is hosted is an ordinary create; one with none yet launches it in the same
bundle (flpcr.service.launch), which needs a `funding_coin` of its own (two launchers of one parent
would be one coin) and, for a CAT, a `seed_coin`.

* Every rule of a single create holds for every campaign of the group: the parts are quoted by the same
  code (CampaignIntake.draft, LaunchIntake.draft) and the signed spends pass the same check
  (intake.check_creator_spends).
* All or nothing, by the chain: one creator coin sends every consent and one router coin sends every
  consent, and a block is refused when a message in it is received by nobody. A bundle with a campaign
  taken out does not land.
* One operator fee (router.group_operator_fee): every campaign's root posts, never under the minimum.
  The parts are kept here and never handed to the single creates, so no part can be created alone,
  without the fee.
* Nothing about the group is stored. Its campaigns share their creator, target, terms and dates, all of
  them on chain, and that is what the site groups by; each stays its own campaign, with its own id,
  Forge fee, claims and reclaim.
"""

from __future__ import annotations

import secrets
import threading
import time
from contextlib import ExitStack
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from chia_wallet_sdk import Clvm, Signature

from ..chain.driver import HEIGHT_WINDOW
from ..router import XCH, group_operator_fee
from .chain import PushRefused
from .core import FEE_PER_COST, MIN_FEE
from .http import puzzle_hash_of
from .intake import H_MARGIN, Moved, Quote, Requote, _hex, check_creator_spends, coin_counts
from .lease import LeaseBusy
from .sequencer import _bundle

# Rewards in one group. Measured on the simulator (tests/test_group.py test_the_largest_group_fits):
# a group of this many, every one launching its distributor, stays under MAX_GROUP_COST.
MAX_GROUP = 6
# A mempool takes at most half a block's 11B cost in one transaction; leave room beside it.
MAX_GROUP_COST = 5_000_000_000


@dataclass
class Part:
    quote: Quote
    intake: object  # the CampaignIntake that quoted it
    hosted: object = None  # the distributor it is created on, or
    launch: object = None  # the LaunchQuote that launches it

    @property
    def d(self):
        return self.launch.d if self.launch is not None else self.hosted.service.d


@dataclass
class Group:
    id: str
    parts: List[Part]
    operator_ph: bytes
    operator_fee: int
    network_fee: int
    expires_at: float
    status: str = "quoted"  # quoted | pushed | created | failed
    at: float = field(default_factory=time.time)


class GroupIntake:
    def __init__(self, fleet):
        self.fleet = fleet
        self.groups: Dict[str, Group] = {}
        self.lock = threading.Lock()

    # --- quote ----------------------------------------------------------------------------

    def quote(self, body: dict) -> dict:
        fleet = self.fleet
        if not fleet.booted:
            raise ValueError("booting: the build pin is not read yet")
        if fleet.router_sk is None:
            raise ValueError("this host does not hold the router key: it cannot create campaigns")
        rewards = body.get("rewards")
        if not isinstance(rewards, list) or not 2 <= len(rewards) <= MAX_GROUP or not all(isinstance(r, dict) for r in rewards):
            raise ValueError(f"rewards is a list of 2 to {MAX_GROUP} {{reward_asset, amount}}")
        assets = [_hex(r.get("reward_asset") or "") for r in rewards]
        if any(len(a) != 32 for a in assets):
            raise ValueError("reward_asset is a 32-byte asset id (00…00 for XCH)")
        if len(set(assets)) != len(assets):
            raise ValueError("a reward asset appears twice in one group; give it one amount")
        funding = [_hex(r["funding_coin"]) for r in rewards if r.get("funding_coin")]
        if len(set(funding)) != len(funding):
            raise ValueError("each distributor a group launches needs a funding coin of its own")
        puzzle_hash_of(str(body.get("creator") or ""))  # refused before anything is leased
        xch_coins = coin_counts(body)[0]
        shared = {k: v for k, v in body.items() if k not in ("rewards", "funding_coin", "seed_coin", "cat_coins")}
        h = fleet.chain.spend_height()  # one height: every campaign of the group starts and ends together
        gid = "G" + secrets.token_hex(8)
        parts: List[Part] = []
        try:
            for i, (asset, r) in enumerate(zip(assets, rewards)):
                one = {**shared, **{k: r[k] for k in ("amount", "funding_coin", "seed_coin", "cat_coins") if k in r},
                       "reward_asset": asset.hex()}
                # The creator's XCH coins are counted once, on the first campaign.
                coins = (xch_coins if i == 0 else 1, coin_counts(one)[1])
                lid = fleet.canonical(asset)
                try:
                    if lid is None:
                        if not one.get("funding_coin"):
                            raise ValueError("no distributor pays it yet: launching one needs a funding_coin")
                        lq = fleet.launches.draft(one, coins, h=h, any_funding=True)
                        parts.append(Part(lq.quote, lq.intake, launch=lq))
                    else:
                        hosted = fleet.get(lid)
                        parts.append(Part(hosted.intake.draft(one, gid, coins, h=h), hosted.intake, hosted=hosted))
                except (LeaseBusy, Requote):
                    raise
                except ValueError as e:
                    raise ValueError(f"reward {'XCH' if asset == XCH else asset.hex()[:12] + '…'}: {e}") from e
        except BaseException:
            self._release(parts, gid)
            raise
        fee = group_operator_fee(fleet.rules, [(p.quote.campaign.length, p.intake.prepay_interval()) for p in parts])
        g = Group(gid, parts, fleet.pin.operator_ph, fee, sum(p.quote.network_fee for p in parts),
                  min(p.quote.expires_at for p in parts))
        for p in parts:  # what a part's own quote says it costs the operator: nothing, the group pays once
            p.quote.operator_ph, p.quote.operator_fee = g.operator_ph, 0
        with self.lock:
            self._prune()
            self.groups[gid] = g
        return self.describe(g)

    def describe(self, g: Group) -> dict:
        campaigns = []
        for p in g.parts:
            one = self.fleet.launches.describe(p.launch) if p.launch is not None else p.intake.describe(p.quote)
            one["quote"] = g.id  # a part is no quote of its own
            campaigns.append(one)
        return {"group": g.id, "status": g.status, "campaigns": campaigns, "network_fee": g.network_fee,
                "operator_fee": g.operator_fee,
                "operator_payment": {"puzzle_hash": g.operator_ph.hex(), "amount": g.operator_fee,
                                     "condition": [51, "0x" + g.operator_ph.hex(), g.operator_fee]},
                "lease": {"expires_at": int(g.expires_at), "seconds": int(self.fleet.lease_seconds)},
                "router_ready": self.fleet.router_sk is not None}

    def _release(self, parts: List[Part], gid: str) -> None:
        for p in parts:
            if p.hosted is not None:
                p.intake.lease.release(gid)

    def _prune(self) -> None:
        cutoff = self.fleet.launches.clock() - 3600
        for k in [k for k, g in self.groups.items() if g.expires_at < cutoff and g.status in ("quoted", "failed")]:
            del self.groups[k]

    # --- create ---------------------------------------------------------------------------

    def create(self, body: dict, wait: float = 1800, poll: float = 15) -> dict:
        fleet = self.fleet
        with self.lock:
            g = self.groups.get(str(body.get("group") or ""))
            if g is None:
                raise Requote("unknown or expired group quote; re-quote")
            if g.status != "quoted":
                raise ValueError(f"this group is already {g.status}")
            g.status = "pushing"  # one create of a group at a time
        launching = [p for p in g.parts if p.launch is not None]
        claimed: List[bytes] = []  # the assets whose launch this group holds
        router_coin, pinning = None, False
        try:
            for p in g.parts:
                self._still_good(p, g)
            launches = fleet.launches
            with launches.lock:
                if any(p.d.cfg.reward_asset in launches.pushing for p in launching):
                    raise LeaseBusy("another launch for one of these reward assets is being confirmed; retry shortly", 30)
                for p in launching:
                    launches.pushing[p.d.cfg.reward_asset] = g.id
                    claimed.append(p.d.cfg.reward_asset)
            spends, sig = _bundle(Clvm(), body.get("spend_bundle"))
            hosted = sorted((p for p in g.parts if p.hosted is not None), key=lambda p: p.hosted.launcher_id)
            with ExitStack() as stack:
                for p in hosted:  # always the same order, as a joint claim takes them
                    if not p.hosted.service.write_lock.acquire(timeout=10):
                        raise LeaseBusy("a distributor is being spent; retry shortly", 20)
                    stack.callback(p.hosted.service.write_lock.release)
                for p in hosted:
                    svc = p.hosted.service
                    if p.intake.lease.pinned():  # under the lock: a create pins its lease while it holds it
                        raise LeaseBusy("another campaign create is being confirmed; retry shortly", 30)
                    if p.intake.lease.held_by(g.id) is None:
                        raise Requote("the group quote's lease lapsed; re-quote and sign again")
                    if svc.d.coin.coin_id() != p.quote.coin_id or svc.chain.spent(p.quote.coin_id):
                        svc.follow()
                        raise Requote("a distributor moved since the quote; re-quote and sign again")
                    if p.quote.campaign.id in {x.id for x in svc.d.chain_state.campaigns}:
                        raise ValueError("a campaign of this group already exists")
                h = g.parts[0].quote.h
                if fleet.chain.newest_height() >= h + HEIGHT_WINDOW - H_MARGIN:
                    raise Requote("the quote's height is too old for the create spends; re-quote")
                xch, cats, _, reserved = check_creator_spends(
                    g.parts[0].intake, [(p.quote, p.d.clvm) for p in g.parts], g.operator_ph, g.operator_fee, spends, sig)
                fundings = {p.launch.funding.coin_id() for p in launching}
                for p in launching:
                    launches.check_launch(p.launch, spends, fundings)
                prepared = [self._prepare(p, ring) for p, ring in zip(g.parts, cats)]
                mine = {s.coin.coin_id() for s in spends}
                coins = sorted((x for x in fleet.chain.unspent_at([fleet.router_ph]) if x.coin_id() not in mine),
                               key=lambda x: x.amount)
                if not coins:
                    raise ValueError("the router address holds no coin; the host must send it one")
                router_coin = fleet.router_coins.take(coins)
                router = g.parts[0].intake._router_spend(
                    router_coin, *((p.quote.coin_id, p.quote.campaign.id) for p in g.parts))
                all_spends = [s for born, prep in prepared for s in (*born, *prep.spends)] + xch + router
                cost = g.parts[0].d.spend_cost(all_spends)
                if cost > MAX_GROUP_COST:
                    raise ValueError(f"this group costs {cost:,}, more than one transaction may ({MAX_GROUP_COST:,}); "
                                     "take a reward out, or combine some coins first")
                need = max(MIN_FEE, FEE_PER_COST * cost)
                if reserved < need:
                    raise ValueError(f"the creator's spends reserve {reserved:,} mojos for the network fee; this group "
                                     f"needs {need:,} (the quote's network_fee is {g.network_fee:,})")
                signature = Signature.aggregate([sig, fleet.sign_router(router)])
                successors = [p.d.successor_coin(prep) for p, (_, prep) in zip(g.parts, prepared)]
                pinning = True
                for p in hosted:
                    p.intake.lease.pin(g.id)
                try:
                    fleet.chain.push(all_spends, signature, peers=True)
                except PushRefused as e:
                    g.status = "failed"
                    raise ValueError(f"the chain refused the group: {e}") from e
                g.status = "pushed"
            return self._settle(g, prepared, successors, reserved, h, wait, poll)
        except Requote:
            g.status = "failed"
            raise
        finally:
            if g.status == "pushing":  # refused before the push: the quote stands, as a single create's does
                g.status = "failed" if pinning else "quoted"  # a pin half taken is let go, and the quote with it
            elif g.status == "pushed":
                g.status = "failed"
            fleet.router_coins.release(router_coin)
            if g.status != "quoted":
                self._release(g.parts, g.id)
            with fleet.launches.lock:
                for asset in claimed:
                    fleet.launches.pushing.pop(asset, None)

    def _still_good(self, p: Part, g: Group) -> None:
        """The part still belongs where it was quoted: this distributor, or its asset's free place."""
        if p.launch is not None:
            if self.fleet.launches.clock() >= g.expires_at:
                raise Requote("the group quote lapsed; re-quote and sign again")
            now = self.fleet.canonical(p.d.cfg.reward_asset)
            if now is not None:
                # Not `Moved`: the page re-quotes the whole group, and this reward becomes a create there.
                raise Requote("a reward asset's distributor was launched meanwhile; re-quote and sign again")
            return
        try:
            p.intake.check_gate()
        except Moved as e:
            raise Requote(f"{e}; re-quote and sign again") from e

    def _prepare(self, p: Part, ring):
        """(the spends that bring a new distributor into being, its prepared spend) for one campaign."""
        q, d, c = p.quote, p.d, p.quote.campaign
        born = []
        calls = []
        if p.launch is not None:
            if d.is_cat:  # the reserve's lineage from the seed exactly as the bundle spends it
                seed = [x.cat for x in ring if x.cat.coin.coin_id() == p.launch.seed.coin.coin_id()]
                if not seed:
                    raise ValueError("a quoted seed coin is not in the bundle's CAT spends")
                d.seed_reserve(seed[0])
            born = [d.launcher_spend(p.launch.funding)]
            calls.append(d.init(q.h))
        calls.append(d.create(q.h, c.creator, c.amount, c.start, c.end, int(c.kind), c.target, c.params.as_clvm(),
                              c.nonce, c.claim_window, router=self.fleet.router_ph))
        return born, d.prepare(calls, ring)

    def _settle(self, g: Group, prepared, successors, reserved: int, h: int, wait: float, poll: float) -> dict:
        """Wait for the one bundle, then move every distributor with it. A distributor whose own
        bookkeeping fails is left to its next follow, which reads the chain; the others still move."""
        fleet = self.fleet
        try:
            at = fleet.wait_for(successors[0].coin_id(), wait, poll, expires=h + HEIGHT_WINDOW)
        except RuntimeError as e:
            g.status = "failed"
            self._release(g.parts, g.id)
            for p in g.parts:
                if p.hosted is not None:
                    p.hosted.service.boot()  # it may still land; rebuild from chain either way
            raise ValueError(f"the group was pushed but not confirmed: {e}") from e
        g.status = "created"  # one bundle: the rest are in the same block
        campaigns = []
        for i, (p, (_, prep)) in enumerate(zip(g.parts, prepared)):
            c = p.quote.campaign
            try:
                if p.launch is not None:
                    fleet.adopt(p.d.launcher_id)
                else:
                    p.intake.record(p.quote, prep, at, reserved if i == 0 else 0)
            except Exception as e:  # noqa: BLE001 -- it is on chain; follow and discovery pick it up
                print(f"group {g.id}: campaign {c.id.hex()[:12]}… is created; recording it failed: {e}", flush=True)
            p.quote.status, p.quote.height = "created", at
            campaigns.append({"campaign": c.id.hex(), "distributor": c.distributor_id.hex(),
                              "reward_asset": c.reward_asset.hex(), "budget": c.budget, "fee": c.fee,
                              "launched": p.launch is not None})
        return {"group": g.id, "status": g.status, "height": at, "network_fee": reserved,
                "operator_fee": g.operator_fee, "campaigns": campaigns}

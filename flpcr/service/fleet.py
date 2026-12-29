"""One service hosting every distributor of this build and this host's keys (owner, 2026-11-11).

A distributor pays one reward asset, so the service hosts one per asset: XCH and every CAT a
creator has launched one for (flpcr.service.launch). Each hosted distributor keeps the
service's existing machinery unchanged (a `CampaignService`, its create intake, its claim
sequencer, its own singleton lease); the fleet finds them, checks them, decides which takes
creates, and runs every operator loop with the one operator key and the one router key.

Which distributors it hosts:

* the primary (FLPCR_LAUNCHER), a launcher pin; its Config and operator are the build pin's
  template (`BuildPin.from_config`), which must name this host's router and operator keys. With
  no primary (template mode: `primary=None`, `pin` given, `BuildPin.template`), the fleet starts
  empty and the first creator's launch of a reward asset is its first distributor;
* any other launcher configured by id (FLPCR_LAUNCHERS): hosted whatever it is, and takes
  creates only if it also passes the build pin;
* every launcher hinted with `BuildPin.hint` on chain (discovery), hosted only if it passes
  the build pin: resynced with this build's leaves, the pinned finalizer, the template's Config
  with this host's router, and this host's operator. Anything else is refused and remembered,
  except a replay the node's own answers contradicted (ReadsDisagree): that one is read again
  after RETRY_FIRST seconds, then at doubling waits up to RETRY_MAX, and hosted once it passes.

Puzzle revisions (owner, 2026-12-22: "a campaign once launched should just stay as set", and new
launches use the latest). `pins_by_revision` holds a build pin for each revision this host runs; the
highest one is `pin`, which launches new distributors and takes every new campaign. The distributors
of the others stay hosted until their campaigns end (roots, claims, reclaims) and take no creates: a
launched distributor's puzzles cannot change. `reclaim_grace` (FLPCR_RECLAIM_GRACE) adds revision 2;
unset, everything is revision 1. `nft_claims` (FLPCR_NFT_CLAIMS) adds revision 3 to those two.

Which takes creates (the race rule, flpcr.build_pin.canonical_order): per reward asset, the
build-pinned distributor whose launcher confirmed first. Every hosted distributor gets roots,
claims and reclaims; a create quoted on any but the canonical one is answered 409 with the
canonical launcher id.

HTTP (flpcr.service.http): `/api/v1/...` is the primary, as before (template mode: XCH's
canonical distributor, once one is launched); `/d/<launcher>/api/v1/...`
one hosted distributor; `/a/<asset>/api/v1/...` an asset's canonical one; `/api/v1/fleet` the
list; `/api/v1/launch/quote`, `/api/v1/launch/create` and `/api/v1/launch/terms/<asset>` the
first-use launch.
"""

from __future__ import annotations

import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Callable, Dict, List, Optional, Tuple

from chia_wallet_sdk import Clvm, Constants, SecretKey, standard_puzzle_hash

from ..build_pin import BuildPin, NotPinned, canonical_order
from ..chain.driver import Puzzles
from ..chain.node_reader import NodeTrails
from ..chain.resync import ReadsDisagree, ResyncError
from ..chain.signer import KeySigner
from ..registry import pins_fingerprint
from ..router import RouterRules
from .chain import Expiry
from .core import CampaignService, OperatorKey
from .intake import CampaignIntake, RouterCoins
from .group import MAX_GROUP, GroupIntake
from .launch import LaunchIntake
from .lease import LEASE_SECONDS
from .joint import JointClaims
from .joint_roots import JointRoots
from .sequencer import ClaimSequencer

MAX_NEW_PER_PASS = 16  # discovered launchers tried per pass: hinting coins is free, booting is not
RETRY_FIRST, RETRY_MAX = 60.0, 3600.0  # seconds until a ReadsDisagree refusal is read again: doubling, capped
QUICK_TRIES = 10  # passes in a row that look for launches again because a read failed, not on the clock
TURN_WAIT_SECONDS = 30  # how long a due root waits for its distributor's own claim or create, a pass: more each time
MAX_TURN_WAIT = 600  # and at most this: a claim's own wait for its block (sequencer.CLAIM_WAIT_SECONDS)
BOOT_WORKERS = 4  # distributors booted at once (main: FLPCR_BOOT_WORKERS); each is a stream of node reads


@dataclass
class Hosted:
    launcher_id: bytes
    service: CampaignService
    intake: CampaignIntake
    sequencer: ClaimSequencer
    asset: bytes = bytes(32)
    launched_at: int = 0  # the launcher coin's confirmed height
    build_pinned: bool = False
    older: bool = False  # this host's build of a revision before the pin's: hosted, takes no creates
    why_not: Optional[str] = None  # why it takes no creates by the build pin, if it does not
    watcher: object = None


@dataclass
class Fleet:
    chain: object
    network: str
    primary: Optional[bytes]  # None: template mode, with `template` the build pin
    source_for: Callable
    operator: Optional[OperatorKey] = None  # the newest: new distributors launch under it
    router_sk: Optional[SecretKey] = None
    operators: List[OperatorKey] = field(default_factory=list)  # every operator key held (flpcr.service.keys)
    rules: RouterRules = field(default_factory=RouterRules)
    pools: Callable = lambda: {}
    cat_policies: Optional[Callable] = None
    every: int = 180
    manifests_dir: object = None
    registry: object = None
    configured: List[bytes] = field(default_factory=list)
    discover: bool = True
    lease_seconds: float = LEASE_SECONDS
    puzzles_factory: Callable = lambda: Puzzles(Clvm())
    service_factory: Optional[Callable] = None  # (launcher_id) -> CampaignService, for tests
    pins: Optional[str] = None  # the compiled build's fingerprint (default: pins_fingerprint())
    template: Optional[BuildPin] = None  # the build pin when there is no primary
    create_gate: Optional[Callable] = None  # creator ph -> (allowed, why not); None: anyone (intake.router_create_gate)
    watcher_factory: Optional[Callable] = None  # (launcher_id) -> a Watcher for each hosted one
    mempool_fill: Optional[Callable] = None  # () -> the mempool's fill 0..1 (intake.forge_mempool_fill), or None
    on_demand: bool = False  # roots when a holder asks and when a campaign ends, not on a clock
    root_margin: int = 0  # a root ends this many blocks behind the tip (main: FLPCR_ROOT_MARGIN, 32)
    prepay_every: Optional[int] = None  # blocks per root a create prepays (main: FLPCR_PREPAY_EVERY); None: `every`
    claim_root_fee: int = 0  # mojos each claim request pays the operator toward roots (FLPCR_CLAIM_ROOT_FEE)
    boot_workers: int = BOOT_WORKERS  # distributors adopted at once (FLPCR_BOOT_WORKERS); 1: one after another
    reclaim_grace: Optional[int] = None  # launch revision 2 distributors with this grace (FLPCR_RECLAIM_GRACE)
    nft_claims: bool = False  # launch revision 3 distributors, whose NFT rewards go with the NFT (FLPCR_NFT_CLAIMS)
    adoptions: object = None  # posted roots the owner named for adoption (flpcr.service.adopt; FLPCR_ADOPT_ROOTS)

    def __post_init__(self) -> None:
        self.hosted: Dict[bytes, Hosted] = {}
        self.rejected: Dict[bytes, str] = {}
        self.failed: Dict[bytes, int] = {}  # hinted, and not read for an error of the node's or the coin's: how often
        self.retry_at: Dict[bytes, Tuple[float, float]] = {}  # refused, to be read again: (when, the wait before it)
        self.unread = 0  # discovery passes in a row that a read failed in; 0 once one is whole
        self.pin: Optional[BuildPin] = None
        self.pins_by_revision: Dict[int, BuildPin] = {}  # `pin` is the highest one
        self.misses: Dict[bytes, int] = {}  # passes in a row a due root was held by its distributor's own claims or creates
        self.joint_roots = JointRoots()  # the roots due together, in one bundle
        self.lock = threading.RLock()
        self.launches = LaunchIntake(self, self.lease_seconds)
        self.groups = GroupIntake(self)  # one campaign in several reward coins, in one bundle
        self.joint = JointClaims(self)  # one holder's rewards from several distributors in one bundle
        self.router_coins = RouterCoins()  # one router address, many coins: one per create in a block
        self.pins = self.pins or pins_fingerprint()

    # --- keys -----------------------------------------------------------------------------

    @property
    def router_ph(self) -> Optional[bytes]:
        return standard_puzzle_hash(self.router_sk.public_key()) if self.router_sk else None

    def sign_router(self, spends):
        return KeySigner.for_network([self.router_sk], self.network).sign(spends)

    def wait_for(self, coin_id: bytes, wait: float, poll: float, expires: Optional[int] = None) -> int:
        # A node that fails a read (coinset answered HTTP 503 while the mempool was full, owner,
        # 2026-11-29) is asked again at the next poll: the bundle is already pushed, and the wait
        # ends only at its deadline, as a RuntimeError the caller cleans up after.
        deadline = time.time() + wait
        last_error = None
        expiry = Expiry(self.chain, expires)  # `expires`: the block it had to land before
        while True:
            peak, failed = expiry.peak(), False
            try:
                at = self.chain.confirmed_at(coin_id)
            except Exception as e:  # noqa: BLE001 -- a read error is not the bundle's
                at, last_error, failed = None, e, True
            if at:
                return at
            expiry.check(peak, failed)
            if time.time() > deadline:
                more = f" (the node's last answer: {last_error})" if last_error is not None else ""
                raise RuntimeError(f"not confirmed within {wait:.0f} s{more}")
            time.sleep(poll)

    @property
    def booted(self) -> bool:
        """The build pin is read (and, with a primary, the primary is hosted)."""
        return self.pin is not None and (self.primary is None or self.primary in self.hosted)

    def home(self) -> Optional[Hosted]:
        """What the bare `/api/v1/...` paths answer for: the primary, or (template mode) XCH's
        canonical distributor; None before there is one."""
        if self.primary is not None:
            return self.hosted.get(self.primary)
        return self.for_asset(bytes(32))

    def terms(self, asset: bytes) -> dict:
        """What this router signs for in `asset`, with or without a distributor for it yet."""
        intake = CampaignIntake(None, self.pools, self.rules, router_sk=self.router_sk,
                                lease_seconds=self.lease_seconds, cat_policies=self.cat_policies,
                                create_gate=self.create_gate)
        intake.every_default = self.every
        intake.nft_default = self.pin is not None and self.pin.pays_nfts
        intake.prepay_every = self.prepay_every
        return intake.terms(asset)

    # --- hosting --------------------------------------------------------------------------

    def _service(self, launcher_id: bytes) -> CampaignService:
        if self.service_factory is not None:
            return self.service_factory(launcher_id)
        return CampaignService(self.chain, launcher_id, self.network, self.source_for, operator=self.operator,
                               operators=self.operators, every=self.every, manifests_dir=self.manifests_dir, registry=self.registry,
                               puzzles_factory=self.puzzles_factory, on_demand=self.on_demand,
                               root_margin=self.root_margin, adoptions=self.adoptions)

    def _host(self, launcher_id: bytes, service: CampaignService) -> Hosted:
        d = service.d
        state = self.chain.reader.coin_state(launcher_id)
        h = Hosted(launcher_id, service, None, ClaimSequencer(service, batch_on_submit=True, mempool_fill=self.mempool_fill, root_fee=self.claim_root_fee), asset=d.cfg.reward_asset,
                   launched_at=state.created_height if state is not None else 0)
        h.sequencer.extra_taken = self.joint.taken  # a joint claim's coin pays for nothing else
        try:
            if self.pin is None:
                raise NotPinned("no build pin")
            pin = self.pins_by_revision.get(d.cfg.revision, self.pin)
            older = pin.revision < self.pin.revision
            pin.check(service.s.resynced, pins=self._pins_of(d.cfg.revision))
            h.build_pinned, h.older = not older, older
            if older:
                h.why_not = "an earlier puzzle revision: it takes no new campaigns"
        except NotPinned as e:
            h.why_not = str(e)
        h.intake = CampaignIntake(service, self.pools, self.rules, router_sk=self.router_sk,
                                  lease_seconds=self.lease_seconds, cat_policies=self.cat_policies,
                                  gate=lambda lid=launcher_id: self.gate(lid), router_coins=self.router_coins,
                                  create_gate=self.create_gate)
        h.intake.prepay_every = self.prepay_every
        if self.watcher_factory is not None:
            h.watcher = self.watcher_factory(launcher_id)
        return h

    def _pins_of(self, revision: int) -> str:
        return self.pins if revision == 1 else pins_fingerprint(revision=revision)

    def _set_pin(self, pin: BuildPin) -> None:
        """The build pins from the template or the primary: its own revision's, and one for each other
        revision this host is set to run. A later revision adds its entry here; the rest stay as they are."""
        pins = {pin.revision: pin}
        if self.reclaim_grace is not None:
            pins[1] = replace(pin, reclaim_grace=None, pays_nfts=False, pins=self._pins_of(1))
            pins[2] = replace(pin, reclaim_grace=self.reclaim_grace, pays_nfts=False, pins=self._pins_of(2))
        if self.nft_claims:
            if self.reclaim_grace is None:
                raise ValueError("NFT claims (revision 3) need reclaim_grace: without it revision 2's distributors are not this host's")
            pins[3] = replace(pin, reclaim_grace=self.reclaim_grace, pays_nfts=True, pins=self._pins_of(3))
        for p in pins.values():
            p.config_for(bytes(32), bytes(32))  # Config refuses a grace under its floor
        with self.lock:
            self.pins_by_revision, self.pin = pins, pins[max(pins)]

    def _check_keys(self, pin: BuildPin, what: str) -> None:
        if self.router_sk is not None and pin.router_ph != self.router_ph:
            raise ValueError(f"{what}'s router is not this host's router key")
        held = {k.puzzle_hash for k in [self.operator, *self.operators] if k is not None}
        if held and pin.operator_ph not in held:
            raise ValueError(f"{what}'s operator is not this host's operator key")

    def boot(self) -> None:
        """The primary first (its Config is the build pin), then every configured launcher, then
        discovery. A configured launcher that cannot be resynced is reported and skipped. With no
        primary the build pin is `template`, which must name this host's two keys."""
        if self.primary is None:
            if self.template is None:
                raise ValueError("no primary distributor and no template build pin")
            if self.template.network != self.network:
                raise ValueError("the template build pin is another network's")
            if self.template.pins != self.pins:
                raise ValueError("the template build pin names another compiled build")
            self._check_keys(self.template, "the template build pin")
            self._set_pin(self.template)
        else:
            svc = self._service(self.primary)
            svc.boot()
            got = svc.s.resynced
            pin = BuildPin.from_config(self.network, got.config, got.distributor.chain_state.engine_ph,
                                       self._pins_of(got.config.revision))
            self._check_keys(pin, "the primary distributor")
            self._set_pin(pin)
            with self.lock:
                self.hosted[self.primary] = self._host(self.primary, svc)
        configured = [lid for lid in dict.fromkeys(self.configured) if lid not in self.hosted]
        for lid, error in self._adopt_all(configured, configured=True):
            if error is not None:
                self._refuse(lid, error, f"{type(error).__name__}: {error}")
        if self.discover:
            self.discover_new()

    def adopt(self, launcher_id: bytes, configured: bool = False) -> Hosted:
        """Host a distributor: resync it from chain and check it against the build pin. A
        discovered one (not configured by id) that fails the pin is refused, not hosted."""
        with self.lock:
            if launcher_id in self.hosted:
                return self.hosted[launcher_id]
        svc = self._service(launcher_id)
        svc.boot()
        h = self._host(launcher_id, svc)
        if not h.build_pinned and not h.older and not configured:
            raise NotPinned(h.why_not or "not the pinned build")
        with self.lock:
            self.hosted.setdefault(launcher_id, h)
            self.rejected.pop(launcher_id, None)
            self.retry_at.pop(launcher_id, None)
            return self.hosted[launcher_id]

    def _refuse(self, launcher_id: bytes, error: BaseException, why: str) -> None:
        """Remember why `launcher_id` is not hosted. What the node's answers alone contradicted is
        due to be read again; what the chain revealed (another build, Config or router) is final."""
        with self.lock:
            again = (not isinstance(error, (ResyncError, NotPinned)) or isinstance(error, ReadsDisagree)
                     or "never spent" in str(error))  # an unspent eve may still be initialized
            if again:
                _, waited = self.retry_at.get(launcher_id, (0.0, 0.0))
                wait = min(waited * 2, RETRY_MAX) if waited else RETRY_FIRST
                self.retry_at[launcher_id] = (time.time() + wait, wait)
            else:
                self.retry_at.pop(launcher_id, None)
            self.rejected[launcher_id] = why + ("; it will be read again" if again else "")

    def retry_refused(self) -> List[bytes]:
        """Read again the refused launchers that are due (`_refuse`); returns those now hosted. The
        same checks as the first time: a retry only gives the node another chance to agree."""
        now = time.time()
        with self.lock:
            due = [lid for lid, (at, _) in self.retry_at.items() if at <= now][:MAX_NEW_PER_PASS]
        if not due:
            return []
        refresh = getattr(self.chain.reader, "refresh", None)  # the simulator's reader keeps nothing
        if refresh is not None:
            refresh()  # or the answers that disagreed would be given again from memory
        added = []
        for configured in (True, False):
            for lid, error in self._adopt_all([x for x in due if (x in self.configured) == configured], configured):
                if error is None:
                    added.append(lid)
                else:
                    kind = type(error).__name__ if configured or not isinstance(error, ResyncError) else "resync"
                    self._refuse(lid, error, f"{kind}: {error}")
        return added

    def discover_new(self) -> List[bytes]:
        """Launchers hinted for this host that are not hosted or refused yet."""
        if self.pin is None or not hasattr(self.chain, "hinted"):
            return []
        launcher_hash = Constants.singleton_launcher_hash()
        self.unread += 1  # until this pass is whole, also when the next line raises
        hinted = [c for hint in self.pin.hints for c in self.chain.hinted(hint)]
        # Anyone can hint a launcher for this host, so those that failed before wait behind the rest:
        # a few that never read must not take every place in the pass.
        known: List[bytes] = []
        for coin in hinted:
            if coin.puzzle_hash != launcher_hash or coin.amount != 1:
                continue
            lid = coin.coin_id()
            if lid in self.hosted or lid in self.rejected or lid in known:
                continue
            known.append(lid)
        self.failed = {lid: self.failed[lid] for lid in known if lid in self.failed}
        todo = sorted(known, key=lambda lid: self.failed.get(lid, 0))[:MAX_NEW_PER_PASS]
        added, whole = [], True
        for lid, error in self._adopt_all(todo):
            if error is None:
                added.append(lid)
            elif isinstance(error, ResyncError):
                self._refuse(lid, error, f"resync: {error}")  # an unspent eve is read again, ever less often
            elif isinstance(error, NotPinned):
                self._refuse(lid, error, str(error))
            else:  # a node error: tried again next pass (its traceback is printed by _adopt_all)
                self.failed[lid] = self.failed.get(lid, 0) + 1
                whole = False
                continue
            self.failed.pop(lid, None)
        if whole:
            self.unread = 0
        return added

    def _adopt_all(self, launcher_ids: List[bytes], configured: bool = False) -> List[Tuple[bytes, Optional[BaseException]]]:
        """`adopt` each launcher, `boot_workers` at a time; (launcher id, the error or None) for each,
        in the order given. A restart used to boot a mainnet fleet's distributors one after another,
        each resyncing hundreds of generations over the node (2026-12-18: 8 distributors took 14
        minutes to list after a restart); the resyncs wait on the node, not on each other,
        and each distributor is listed the moment its own boot is done."""
        def one(lid: bytes) -> Tuple[bytes, Optional[BaseException]]:
            try:
                self.adopt(lid, configured=configured)
                return lid, None
            except Exception as e:  # noqa: BLE001 -- the caller sorts refusals from node errors
                if not isinstance(e, (ResyncError, NotPinned)):
                    traceback.print_exc()
                return lid, e

        workers = max(1, min(int(self.boot_workers), len(launcher_ids)))
        if workers <= 1:
            return [one(lid) for lid in launcher_ids]
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="flpcr-adopt") as pool:
            return list(pool.map(one, launcher_ids))

    # --- which distributor takes creates ----------------------------------------------------

    def canonical(self, asset: bytes) -> Optional[bytes]:
        with self.lock:
            pinned = [(h.launcher_id, h.launched_at) for h in self.hosted.values() if h.build_pinned and h.asset == asset]
        order = canonical_order(pinned)
        return order[0] if order else None

    def gate(self, launcher_id: bytes) -> Optional[bytes]:
        """None if `launcher_id` takes new campaigns, else the launcher id that does (or itself,
        when nothing does: a distributor that is not the pinned build never takes creates)."""
        h = self.hosted.get(launcher_id)
        if h is None:
            return launcher_id
        best = self.canonical(h.asset)
        if best == launcher_id:
            return None
        return best or launcher_id

    def get(self, launcher_id: bytes) -> Optional[Hosted]:
        return self.hosted.get(launcher_id)

    def for_asset(self, asset: bytes) -> Optional[Hosted]:
        """The asset's canonical distributor; before the pinned revision has one, the newest older
        revision's, whose reads, claims and reclaims go on (its creates are refused, `gate`)."""
        best = self.canonical(asset)
        if best is None:
            with self.lock:
                older = [h for h in self.hosted.values() if h.older and h.asset == asset]
            newest = max((h.service.d.cfg.revision for h in older), default=0)
            best = next(iter(canonical_order((h.launcher_id, h.launched_at) for h in older
                                             if h.service.d.cfg.revision == newest)), None)
        return self.hosted.get(best) if best else None

    # --- reads ----------------------------------------------------------------------------

    def describe(self) -> dict:
        with self.lock:
            hosted = list(self.hosted.values())
        rows = []
        for h in sorted(hosted, key=lambda x: (x.asset != bytes(32), x.asset, x.launched_at, x.launcher_id)):
            st = h.service.s
            rows.append({
                "launcher_id": h.launcher_id.hex(), "reward_asset": h.asset.hex(), "launched_at": h.launched_at,
                "build_pinned": h.build_pinned, "why_not": h.why_not,
                "revision": st.resynced.config.revision if st else None,
                "canonical": self.canonical(h.asset) == h.launcher_id,
                "creates": self.gate(h.launcher_id) is None and self.router_sk is not None,
                "api": f"/d/{h.launcher_id.hex()}", "booted": st is not None,
                "campaigns": len(st.resynced.distributor.chain_state.campaigns) if st else None,
                "coin": st.resynced.distributor.coin.coin_id().hex() if st else None,
            })
        try:
            peak = self.chain.peak()
        except Exception:  # noqa: BLE001 -- a node hiccup: the list still answers
            peak = None
        return {"network": self.network, "primary": self.primary.hex() if self.primary else None, "peak": peak,
                "template": self.primary is None, "build": self.pin.to_json() if self.pin else None,
                "max_group_rewards": MAX_GROUP,  # POST /api/v1/group/quote; the site offers "Add reward" by it
                "router_ready": self.router_sk is not None, "operator_ready": self.operator is not None,
                "operators": [k.puzzle_hash.hex() for k in self.operators],
                # DIDs read from their first mint on (FLPCR_FOLLOW_DIDS), and how far.
                "following": index.following() if (index := getattr(self.source_for, "index", None)) is not None else [],
                "distributors": rows, "refused": {k.hex(): v for k, v in self.rejected.items()}}

    # --- the loop -------------------------------------------------------------------------

    def step(self, discover: bool = True, log=print) -> Dict[str, object]:
        """One pass: refusals due to be read again, discovery, then each hosted distributor's follow,
        root and claim batch. A fault in one distributor never stops the others."""
        out: Dict[str, object] = {}
        try:
            for lid in self.retry_refused():
                log(f"fleet: hosting {lid.hex()[:12]}… (refused before, read again)")
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        # A read that failed is not left to the clock: the next pass looks again, QUICK_TRIES in a row
        # at most, so a hinted launch that breaks every time cannot hold the loop.
        if self.discover and (discover or 0 < self.unread <= QUICK_TRIES):
            try:
                for lid in self.discover_new():
                    log(f"fleet: hosting {lid.hex()[:12]}…")
            except Exception:  # noqa: BLE001
                traceback.print_exc()
        with self.lock:
            hosted = list(self.hosted.values())
        services = [h.service for h in hosted]
        posted: Dict[bytes, dict] = {}  # every root posted this pass, whoever's turn it was

        def post_together() -> None:
            try:
                got = self.joint_roots.post([s for s in services if s.launcher_id not in posted], log=log)
            except Exception:  # noqa: BLE001 -- each posts alone, at its turn
                traceback.print_exc()
                return
            posted.update(got)
            for lid, entry in got.items():
                self._say_posted(lid, entry, log)

        post_together()
        held = [h for h in hosted if not self._turn(h, services, posted, post_together, out, log)]
        for h in held:  # its own claim or create was landing: the others went first
            wait = 0
            if self._root_due(h.service):
                self.misses[h.launcher_id] = self.misses.get(h.launcher_id, 0) + 1
                wait = min(MAX_TURN_WAIT, TURN_WAIT_SECONDS * self.misses[h.launcher_id])
            if not self._turn(h, services, posted, post_together, out, log, wait):
                out[h.launcher_id.hex()] = {"posted": None, "claims": None, "busy": True}
        for lid, entry in posted.items():  # posted with others after its own turn
            out.setdefault(lid.hex(), {"claims": None})["posted"] = entry
        return out

    @staticmethod
    def _say_posted(lid: bytes, entry: dict, log) -> None:
        log(f"{lid.hex()[:12]}…: posted root {entry['root_id']} [{entry['start']}, {entry['end']}) fee {entry['fee']:,}"
            + (f" ({entry['joint']} roots in one bundle)" if entry.get("joint") else ""))

    @staticmethod
    def _root_due(svc) -> bool:
        try:
            return bool(svc.operators) and svc.post_height() is not None
        except Exception:  # noqa: BLE001 -- its own turn says what is wrong
            return False

    def _turn(self, h: Hosted, services, posted: Dict[bytes, dict], post_together: Callable[[], None], out: Dict[str, object],
              log, wait: float = 0) -> bool:
        """One distributor's follow, root and claims. False when another of its spends holds it for longer than
        `wait` seconds: a claim lands in minutes, and every other distributor's root would wait with it.

        A post waits for its block, and more roots come due meanwhile. Each used to be posted alone, one block
        after another: six took 25 minutes on a full mempool (owner, 2026-12-28), and with more campaigns the
        last would come later still. So whenever one is due and it is not the only one, all of them go together."""
        lid, svc = h.launcher_id, h.service
        key = lid.hex()
        if not svc.write_lock.acquire(timeout=wait):
            return False
        self.misses.pop(lid, None)
        try:
            try:
                if svc.follow():
                    log(f"{key[:12]}…: resynced after another builder's spend")
                elif svc.s.mismatch and int(time.time()) % 10 == 0:
                    svc.boot()
                if lid not in posted and self._root_due(svc):
                    if any(s is not svc and s.launcher_id not in posted and self._root_due(s) for s in services):
                        post_together()
                    if lid not in posted:
                        entry = svc.operator_step()
                        if entry:
                            posted[lid] = entry
                            self._say_posted(lid, entry, log)
            finally:
                svc.write_lock.release()
            try:  # the live view between roots; a failure here never stops roots or claims
                svc.refresh_preview()
            except NodeTrails:  # not read that far yet: the last view stands
                pass
            except Exception:  # noqa: BLE001
                traceback.print_exc()
            # What waited for the root: on a thread of its own, since it holds only this distributor.
            out[key] = {"posted": posted.get(lid), "claims": h.sequencer.kick() if h.sequencer.waiting() else None}
        except NodeTrails as e:  # the state held stands; the next pass reads the node again
            log(f"{key[:12]}…: waiting for the node: {e}")
            out[key] = {"error": f"{type(e).__name__}: {e}"}
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            out[key] = {"error": f"{type(e).__name__}: {e}"}
            try:
                svc.boot()
            except Exception:  # noqa: BLE001
                traceback.print_exc()
        return True

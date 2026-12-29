"""The hosted campaign service: one distributor, rebuilt from chain, kept current.

Boot needs no state file:

1. `resync` rebuilds the driver (coin, state, reserve, every slot) from the
   launcher id.
2. The engine reruns every posted root from the same sources the operator used,
   over every campaign live when that root was posted (its posted totals, plus
   every campaign created by then and not yet reclaimed: `root_campaigns`), so a
   root that silently dropped a campaign does not rebuild. Each rebuilt root must
   match the chain (id, window, root, totals, and the manifest hash if one was
   committed), or the service refuses to serve proofs from that root on: a holder
   is never handed a proof the chain would refuse, and the operator posts nothing
   on top of it. A later boot reuses the rebuilt roots (and the engine after each)
   while the chain still names them, and reruns the engine from the first that
   changed. The one exception is a root the owner has named for adoption
   (`flpcr.service.adopt`, FLPCR_ADOPT_ROOTS): one posted from data later found
   incomplete, whose published manifest passes every check the chain allows; the
   engine carries on from it, and the rebuild's disagreement is kept in `adopted`.

Then:

* `status()` and `claimable(puzzle_hash)` answer the public API: campaigns,
  roots, and each holder's leaves with the exact message to sign.
* `follow()` notices someone else's spend of the singleton (a dispute, veto,
  rotation, resolve, or a create or post by `scripts/deploy_testnet.py`): one
  coin-state lookup (`chain.spent`) on the coin the driver holds, and a `boot()`
  if it was spent. Every writer (`operator_step`, the sequencer's `run_batch`,
  the intake's `quote`) calls it first, under the service lock and outside a
  lease, so none of them acts on a stale ChainState; the main loop calls it
  each pass so /status follows the chain.
* `operator_step()` posts a root when one is due, signed with the operator key
  the service holds (with the intake's router key, its only keys: the guardian
  and admin stay multisigs). Each root commits `manifest_hash(root)`
  (`flpcr.manifest`), and its manifest is written to `manifests_dir/<hash>.json`
  before the push; `manifest(hash)` serves it (GET /api/v1/manifests/<hash>), so a
  watcher can check every holder's leaf, not only the root and totals.
* the sequencer (`flpcr.service.sequencer`) batches claimants' signed claims.
* the create intake (`flpcr.service.intake`) quotes and co-signs creators' campaigns
  with the router key (a second key, FLPCR_ROUTER_SK). While a quote's lease
  (`flpcr.service.lease`) is live, `operator_step` and the sequencer leave the
  singleton alone.
"""

from __future__ import annotations

import json
import pathlib
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from chia_wallet_sdk import Clvm, Coin, SecretKey, Signature, SpendBundle, standard_puzzle_hash

from ..chain.driver import HEIGHT_WINDOW, Distributor, Puzzles
from ..chain.nft_batch import LEAF as NFT_LEAF, NftClaimRequest, consent_conditions, revealed as nft_revealed
from ..chain.resync import Resynced, resync
from ..chain.signer import KeySigner
from ..chain.values import to_bytes, to_int, to_list
from ..engine import EngineState, Root, needs_files, preview_accrued, run_epoch
from ..manifest import committed_files, manifest_hash, publish_manifest, root_to_json
from ..merkle import row_leaf
from ..model import BLOCKS_PER_DAY, Campaign, Kind, Params
from ..nft_traits import canonical, to_json as traits_json
from .adopt import AdoptionRefused, Adoptions, adopt
from ..chain.node_reader import NodeTrails
from .chain import Expiry, NodeBusy, PushRefused
from .lease import SingletonLease

# A pushed bundle the node no longer holds is pushed again (FlpcrService._wait_pushed): once this many
# seconds have passed since its last push, at most MAX_REPUSH times; a coin spent elsewhere is believed
# after SPENT_POLLS polls.
REPUSH_SECONDS = 60
MAX_REPUSH = 5
SPENT_POLLS = 3
# A re-push the node refuses as DOUBLE_SPEND names a coin of the bundle already spent: most often by
# the bundle itself, in a block the reads have not indexed yet. The wait gives the successor this long
# to appear before it calls the spend another transaction's (sooner when the reads show the coin spent
# and still no successor).
DOUBLE_SPEND_SETTLE_SECONDS = 180
# How long a root post may wait for its block holding `write_lock`. The fleet loop runs every
# distributor's post and claim batch in turn, so a post that waited 30 minutes held up every claim on
# every distributor (owner, 2026-12-18). It is posted again on the loop's next pass.
POST_WAIT_SECONDS = 600

MIN_FEE = 2_000_000_000  # 0.002 XCH: the floor the deploy scripts use
FEE_PER_COST = 10  # mojos per unit of cost; under 5 the mempool refuses a nonzero fee
ZERO_HASH = bytes(32).hex()
HASH_HEX = re.compile(r"^[0-9a-f]{64}$")


def params_from_program(clvm: Clvm, hex_value: str) -> Params:
    """A campaign's Params from the program its create spend revealed."""
    prog = clvm.deserialize(bytes.fromhex(hex_value))
    v = to_list(prog)
    ints = lambda x: to_int(x)  # noqa: E731
    blist = lambda x: [to_bytes(i) for i in to_list(x)] if x.is_pair() else []  # noqa: E731
    if len(v) < 10:  # a short params list (a probe): the split only
        return Params(time_bps=ints(v[0]), fees_bps=ints(v[1]))
    if v[6].is_pair() or v[7].is_pair():
        raise ValueError("gates and boosts are not rebuilt from chain yet")
    collection = None
    if len(v) > 10 and v[10].is_pair():
        pair = to_list(v[10])
        collection = (to_bytes(pair[0]), to_bytes(pair[1]).decode())
    traits = ()
    if len(v) > 11 and v[11].is_pair():
        named = [to_list(x) for x in to_list(v[11])]
        traits = canonical([(to_bytes(x[0]).decode(), [to_bytes(y).decode() for y in to_list(x[1])]) for x in named])
    return Params(time_bps=ints(v[0]), fees_bps=ints(v[1]), min_balance=ints(v[2]),
                  blacklist=frozenset(blist(v[3])), whitelist=frozenset(blist(v[4])), forward=bool(ints(v[5])),
                  boost_cap_bps=ints(v[8]), fee_window=ints(v[9]), collection=collection, traits=traits,
                  per_nft=len(v) > 12 and bool(ints(v[12])))


def campaigns_from(got: Resynced, clvm: Clvm) -> Dict[bytes, Campaign]:
    """Every campaign the chain created, rebuilt from its create solution; each must hash to its id."""
    d = got.distributor
    campaigns: Dict[bytes, Campaign] = {}
    for cid, rec in got.campaigns.items():
        c = Campaign(d.launcher_id, bytes.fromhex(rec["creator"]), d.cfg.reward_asset, rec["amount"], rec["start"],
                     rec["end"], Kind(rec["kind"]), bytes.fromhex(rec["target"]),
                     params=params_from_program(clvm, rec["params"]), nonce=rec["nonce"],
                     fee_bps=d.cfg.fee_bps, claim_window=rec["claim_window"], revision=d.cfg.revision)
        if c.params.per_nft and not d.has_nft_list:
            raise ValueError(f"campaign {cid[:12]} pays NFTs, which this distributor has no action for")
        if c.id.hex() != cid:
            raise ValueError(f"campaign {cid[:12]} does not rebuild to its id from the chain's fields")
        campaigns[c.id] = c
    return campaigns


def chain_root_ids(got: Resynced) -> List[str]:
    """The posted roots the chain still stands on, in order: through the pending root, or the
    active one. A root vetoed (or revoked by an upheld dispute) and not yet reposted is left
    out, since the next post reuses its id and starts where the active root ended."""
    st = got.distributor.chain_state
    current = max(st.pending.root_id if st.pending else 0, st.active.root_id if st.active else 0)
    return [rid for rid in sorted(got.roots, key=int) if int(rid) <= current]


def reclaim_heights(got: Resynced) -> Dict[bytes, int]:
    """Each reclaimed campaign's id -> the height its reclaim confirmed."""
    out: Dict[bytes, int] = {}
    for a in got.actions:
        if a.leaf == "reclaim":
            out.setdefault(to_bytes(to_list(a.solution)[1]), a.height)
    return out


def claim_history(got: Resynced) -> Tuple[Dict[bytes, List[Tuple[int, bytes, int]]], Dict[Tuple[bytes, bytes], int]]:
    """Every claim the chain replayed: holder -> [(height, campaign id, amount paid)], oldest first,
    and the cumulative each (campaign, holder) has claimed through. A claim leaf's solution is
    (h campaign_id puzzle_hash cumulative ...) and pays cumulative less what the slot held."""
    by_holder: Dict[bytes, List[Tuple[int, bytes, int]]] = {}
    claimed_to: Dict[Tuple[bytes, bytes], int] = {}
    for a in got.actions:
        if a.leaf == NFT_LEAF:
            out = nft_revealed(a.solution)
            by_payee: Dict[bytes, int] = {}
            for to, nft, cumulative, paid in out.paid:
                by_payee[to] = by_payee.get(to, 0) + paid
                claimed_to[(out.campaign_id, nft)] = max(cumulative, claimed_to.get((out.campaign_id, nft), 0))
            for to, paid in by_payee.items():
                by_holder.setdefault(to, []).append((a.height, out.campaign_id, paid))
        if a.leaf != "claim":
            continue
        sol = to_list(a.solution)
        cid, ph, cumulative = to_bytes(sol[1]), to_bytes(sol[2]), to_int(sol[3])
        paid = cumulative - claimed_to.get((cid, ph), 0)
        if paid > 0:
            by_holder.setdefault(ph, []).append((a.height, cid, paid))
            claimed_to[(cid, ph)] = cumulative
    return by_holder, claimed_to


def root_campaigns(got: Resynced, rid: str, campaigns: Dict[bytes, Campaign],
                   reclaimed: Optional[Dict[bytes, int]] = None) -> List[Campaign]:
    """The campaigns the operator should have passed to the engine for root `rid`: every
    campaign in its posted totals, and every campaign live when it was posted (created by
    then, not reclaimed before it). A campaign live then but missing from the totals still
    accrues in the rebuild, so a root that silently dropped one does not match."""
    posted = got.roots[rid]
    at = posted["posted_at"]
    reclaimed = reclaim_heights(got) if reclaimed is None else reclaimed
    ids = {bytes.fromhex(k) for k in posted["totals"]}
    for cid_hex, rec in got.campaigns.items():
        cid = bytes.fromhex(cid_hex)
        if rec["created_at"] <= at and reclaimed.get(cid, at + 1) > at:
            ids.add(cid)
    return [campaigns[c] for c in sorted(ids) if c in campaigns]


def root_disagrees(root: Optional[Root], rid: str, posted: dict) -> Optional[str]:
    """Why a rebuilt root is not the one posted on chain (the fields that differ), or None."""
    if root is None or root.root is None:
        return "the engine finds nothing claimable in its window"
    mine = {"root_id": root.root_id, "start": root.start, "end": root.end, "root": root.root.hex(),
            "totals": {cid.hex(): amt for cid, amt in sorted(root.totals.items())}}
    theirs = {"root_id": int(rid), "start": posted["start"], "end": posted["end"], "root": posted["root"],
              "totals": posted["totals"]}
    bad = [k for k in mine if mine[k] != theirs[k]]
    mh = posted.get("manifest_hash", ZERO_HASH)
    if mh != ZERO_HASH and mh != manifest_hash(root).hex():
        bad.append("manifest_hash")
    return ", ".join(bad) or None


@dataclass
class OperatorKey:
    secret: SecretKey  # the synthetic key whose standard puzzle hash is the engine

    @property
    def public_key(self):
        return self.secret.public_key()

    @property
    def puzzle_hash(self) -> bytes:
        return standard_puzzle_hash(self.public_key)


@dataclass(frozen=True)
class RootPlan:
    """A root that is due, and the singleton spend that posts it (CampaignService.plan_post)."""

    engine: EngineState  # after the root
    root: Root
    manifest_hash: bytes
    prepared: object  # driver.Prepared
    coin_id: bytes  # the singleton coin it spends
    op: OperatorKey
    peers: bool = False  # the node trails: the spend goes through the peers too (NodeChain.root_heights)


@dataclass
class ServiceState:
    resynced: Resynced
    campaigns: Dict[bytes, Campaign]
    engine: EngineState
    roots: Dict[int, Root] = field(default_factory=dict)
    mismatch: Optional[str] = None  # why proofs stop at some root, if they do
    log: List[dict] = field(default_factory=list)
    engines: Dict[int, EngineState] = field(default_factory=dict)  # the engine after each rebuilt root
    posted: Dict[int, Tuple[str, str]] = field(default_factory=dict)  # root id -> (root, manifest hash) as posted
    published: Dict[str, int] = field(default_factory=dict)  # manifest hash -> rebuilt root id
    adopted: Dict[int, str] = field(default_factory=dict)  # root id -> why its rebuild disagreed (flpcr.service.adopt)
    # Each holder's landed claims, oldest first: puzzle hash -> [(height, campaign id, amount)], for
    # the 🪎 tab's "claimed" card (POST /api/v1/claimed). Rebuilt from the chain's claim actions on
    # every boot (`claim_history`); the service's own confirmed batches are added as they land
    # (`record_claims`), since those advance the driver without a resync.
    claims_by_holder: Dict[bytes, List[Tuple[int, bytes, int]]] = field(default_factory=dict)
    claimed_to: Dict[Tuple[bytes, bytes], int] = field(default_factory=dict)  # (campaign, holder) -> cumulative logged


class CampaignService:
    def __init__(self, chain, launcher_id: bytes, network: str, source_for: Callable[[Sequence[Campaign]], object],
                 operator: Optional[OperatorKey] = None, every: int = 180, puzzles_factory=None,
                 manifests_dir: Optional[pathlib.Path] = None, registry=None, on_demand: bool = False,
                 root_margin: int = 0, operators: Sequence[OperatorKey] = (),
                 adoptions: Optional[Adoptions] = None):
        self.chain = chain
        self.launcher_id = launcher_id
        self.network = network
        self.source_for = source_for
        # Every operator key this host holds (flpcr.service.keys: the newest and each one rotated
        # from). A root is signed with the key the distributor's engine names at that height, so a
        # guardian rotation to another held key carries on without a restart.
        held = [k for k in [*operators, operator] if k is not None]
        self.operators: Dict[bytes, OperatorKey] = {k.puzzle_hash: k for k in held}
        self.operator = operator or (held[0] if held else None)
        self.every = every
        # Roots on demand (owner, 2026-11-28: "build roots on demand as a user who clicks claim is
        # actually claiming old confirmed rewards after the dispute window"; and holders
        # deposit nothing). A root goes up when someone asks for one
        # (request_root: a holder's Claim), at most one per `every` blocks, and when a campaign
        # ends (its final root), not on a clock. One root may span any stretch (post_root asks
        # only that it start where the last ended and end by now), so nothing is lost by waiting.
        self.on_demand = on_demand
        self.root_requested = False
        # A root ends this many blocks behind the tip (owner, 2026-11-28: "add the 32 block
        # margin"). Its freshest blocks are the ones a node or an indexer may not have settled yet
        # (a transfer coinset has not indexed, a block reorganized away); left out, they go into
        # the next root, and a campaign's final root goes up `root_margin` blocks after it ends.
        self.root_margin = max(0, int(root_margin))
        self.puzzles_factory = puzzles_factory or (lambda: Puzzles(Clvm()))
        # Two locks (2026-11-10: reads stalled for minutes while a batch waited to confirm):
        # `write_lock` lets one builder at a time (operator, sequencer, create intake, follow,
        # boot) prepare, push and wait on the singleton; `lock` guards only the moments the
        # state is read or swapped. A push's confirmation wait holds `write_lock` alone, so
        # status, claimable and campaign reads answer from the last confirmed state meanwhile.
        self.write_lock = threading.RLock()
        self.lock = threading.RLock()
        self.s: Optional[ServiceState] = None
        self.signer = KeySigner.for_network([k.secret for k in self.operators.values()], network)
        self._strays: tuple = (0.0, None)
        self._strays_lock = threading.Lock()
        self.lease = SingletonLease()  # held by a create the intake has quoted (flpcr.service.lease)
        self._reclaims = None  # the creator's reclaim desk (flpcr.service.reclaim), made on first use
        self.manifests_dir = pathlib.Path(manifests_dir) if manifests_dir else None  # <hash>.json per posted root
        self.registry = registry  # flpcr.registry.Registry for this network, or None
        self.adoptions = adoptions or Adoptions()  # posted roots the owner named for adoption, if any
        self._holder_index: Dict[int, tuple] = {}  # id(root) -> (root, holder -> its leaves)
        self._first_earned: Optional[tuple] = None  # ((state id, root ids), holder -> height), `_earned_since`
        # The live view between roots (refresh_preview): every holder's accrual through a recent
        # settled height, never posted. {"through", "base", "by": {(campaign, holder): mojos}}.
        self._preview: Optional[dict] = None
        self._preview_lock = threading.Lock()  # one computation at a time

    @property
    def reclaims(self):
        """The creator's reclaim lane (owner, 2026-11-27): quote, sign, push."""
        if self._reclaims is None:
            from .reclaim import ReclaimDesk
            self._reclaims = ReclaimDesk(self)
        return self._reclaims

    @staticmethod
    def reclaim_ready(st, h: int, campaign_id: bytes, reclaim_grace: Optional[int] = None):
        """The campaign, if the reclaim leaf would take it at height `h`; else ValueError naming why.
        `reclaim_grace` is the distributor's (None: revision 1)."""
        camp = st.campaign(campaign_id)
        if camp is None:
            raise ValueError("no such campaign on this distributor (reclaimed already?)")
        opens = camp.end + camp.claim_window
        if h < opens:
            # A final root that came late moves the opening on (revision 2), and is known already:
            # name that height, not the earlier one. Before a root covers the end it can still move.
            covered = any(r is not None and r.end >= camp.end for r in (st.active, st.pending))
            until = max(opens, st.reclaim_opens(campaign_id, reclaim_grace) or 0) if covered else opens
            settled = reclaim_grace is None or (covered and st.dispute is None)
            raise ValueError(f"the campaign's claim window is open until {'' if settled else 'at least '}height {until:,}")
        if st.dispute is not None:
            raise ValueError("a dispute is open: a reclaim waits until it is resolved")
        # As the leaf's prologue sees it: a pending root past its activation is the active one.
        active, pending = st.active, st.pending
        if pending is not None and h >= pending.activates_at:
            active, pending = pending, None
        if pending is not None:
            before = dict(active.totals).get(campaign_id, 0) if active is not None else 0
            if dict(pending.totals).get(campaign_id, 0) > before:
                raise ValueError("the pending root owes this campaign's holders more; "
                                 f"reclaim once it activates at height {pending.activates_at:,}")
        opens = st.reclaim_opens(campaign_id, reclaim_grace)
        if h < opens:  # revision 2 only: the checks above are all of revision 1's
            if any(r is not None and r.end >= camp.end for r in (st.active, st.pending)):
                raise ValueError("holders have a full claim window from the last root that paid them more: "
                                 f"open until height {opens:,}")
            raise ValueError(f"the campaign's final root is not posted yet; without one, reclaim from height {opens:,}")
        return camp

    # --- boot -------------------------------------------------------------------------

    def boot(self) -> ServiceState:
        # The resync and the engine reruns are slow (chain reads): built under `write_lock`,
        # swapped in under `lock`, so reads see the old state until the new one is whole.
        with self.write_lock:
            prior = self.s
            if prior is not None and self.tip_ahead():  # the node's view is older than the state held
                raise NodeTrails("the node does not show the last claim's block yet")
            puzzles = self.puzzles_factory()
            try:
                got = resync(self.chain.reader, puzzles, self.launcher_id)
            except NodeTrails:
                # 2026-12-23: a restart 11 blocks behind a joint claim left all 9 mainnet distributors
                # unlisted until the node passed it. With no state to keep, start on the node's own,
                # older view: `follow`, asked before anything is built, sees the spend and waits.
                if prior is not None or not hasattr(self.chain, "node_alone"):
                    raise
                got = resync(self.chain.node_alone(), puzzles, self.launcher_id)
                print(f"{self.launcher_id.hex()[:12]}…: the node trails the peers; hosted on the node's view, "
                      "nothing is built until it catches up", flush=True)
            # Every root rerun below was posted by now, so a source refreshed from here on covers it:
            # a source that can tell (`source_for.replay`, flpcr.service.main) refreshes once, not per root.
            replay = getattr(self.source_for, "replay", None)
            fresh_from = time.time()
            source_for = (lambda cs: replay(cs, fresh_from)) if replay is not None else self.source_for
            d = got.distributor
            campaigns = campaigns_from(got, puzzles.clvm)
            # No campaign yet: the engine has no start (None, not 0); run_epoch starts it at the
            # earliest campaign's start once there is one.
            start = min((c.start for c in campaigns.values()), default=None)
            state = ServiceState(got, campaigns, EngineState(d.launcher_id, height=start),
                                 log=prior.log if prior else [])
            state.claims_by_holder, state.claimed_to = claim_history(got)
            reclaimed = reclaim_heights(got)
            reuse = prior is not None and prior.resynced.distributor.launcher_id == d.launcher_id
            for rid in chain_root_ids(got):
                posted = got.roots[rid]
                committed = posted.get("manifest_hash", ZERO_HASH)
                state.posted[int(rid)] = (posted["root"], committed)
                old = prior.roots.get(int(rid)) if reuse else None
                if (old is not None and int(rid) in prior.engines and old.root.hex() == posted["root"]
                        and (old.start, old.end) == (posted["start"], posted["end"])):
                    engine, root = prior.engines[int(rid)], old  # unchanged on chain: no rerun
                    if int(rid) in prior.adopted:
                        state.adopted[int(rid)] = prior.adopted[int(rid)]
                else:
                    reuse = False  # from here on, rerun the engine
                    covered = root_campaigns(got, rid, campaigns, reclaimed)
                    try:
                        engine, root = run_epoch(state.engine, covered, source_for(covered), posted["end"],
                                                 self._committed_files(rid, posted, covered))
                    except NodeTrails:  # the holders cannot be read yet: boot again, the root is not at fault
                        raise
                    except Exception as e:  # noqa: BLE001
                        engine, root = None, None
                        why = f"the engine could not rebuild it ({type(e).__name__}: {e})"
                        mismatch = f"root {rid}: {why}"
                    else:
                        why = root_disagrees(root, rid, posted)
                        mismatch = (f"root {rid}: the engine's rebuild does not match the root posted on chain "
                                    f"({why}); proofs stop at the root before it")
                    if why:
                        adopted = self._adopt(state, rid, posted, covered, why, engine)
                        if adopted is None:
                            state.mismatch = mismatch if not state.mismatch else f"{mismatch}; {state.mismatch}"
                            break
                        engine, root = adopted
                why = root_disagrees(root, rid, posted)
                if why:  # never true of an adopted root (adopt checks it), nor of one reused unchanged
                    state.mismatch = (f"root {rid}: the engine's rebuild does not match the root posted on chain "
                                      f"({why}); proofs stop at the root before it")
                    break
                state.engine = engine
                state.roots[root.root_id] = root
                state.engines[root.root_id] = engine
                self._publish(state, root, committed)
            with self.lock:
                self.s = state
            return state

    def reread(self) -> None:
        """`boot` after a push that did not go as planned. A node that has not caught up leaves the state
        held as it is: `follow` asks again before anything is built on it."""
        try:
            self.boot()
        except NodeTrails as e:
            print(f"{self.launcher_id.hex()[:12]}…: not read again yet: {e}", flush=True)

    def tip_ahead(self) -> bool:
        """Whether the distributor's own coin is known from the peers alone (NodeChain.ahead)."""
        ahead = getattr(self.chain, "ahead", None)
        return ahead is not None and ahead(self.d.coin.coin_id())

    def root_waits(self) -> bool:
        """Whether a root is due and waits only for the node to show the last claim. Claims then wait too:
        one after another, each confirmed before the node shows it, they would hold the root off for good.
        A node too old to say what is due holds nothing: a root then goes through the peers and waits for
        no claim (`plan_post`)."""
        if not self.operators or not self.tip_ahead():
            return False
        try:
            return self.due(self.chain.root_height()) is not None
        except NodeTrails:
            return False

    def _committed_files(self, rid: str, posted: dict, covered):
        """The NFT records posted root `rid` committed (flpcr.nft_files), from its manifest: what files were
        served then is known from nowhere else once this host's own holder files are lost. None: it needs none,
        or its manifest is not found, and the files are taken as read here."""
        committed = posted.get("manifest_hash", ZERO_HASH)
        if not needs_files(covered, posted["start"], posted["end"]) or committed == ZERO_HASH or not HASH_HEX.match(committed):
            return None
        path = self.manifests_dir / f"{committed}.json" if self.manifests_dir is not None else None
        try:
            found = json.loads(path.read_text()) if path is not None and path.is_file() else None
        except ValueError:
            found = None
        files = committed_files(found, committed)
        return files if files is not None else committed_files(self.adoptions.manifest(self.launcher_id, int(rid), committed), committed)

    def _adopt(self, state: ServiceState, rid: str, posted: dict, covered, why: str, rebuilt=None):
        """(engine, root) from the published manifest of a posted root the owner named for adoption,
        or None: not named, no manifest found, or a check failed (said in `state.mismatch`)."""
        if not self.adoptions.names(self.launcher_id, int(rid)):
            return None
        # A pending root past its activation is the active one (as the leaf's prologue sees it).
        pending = state.resynced.distributor.chain_state.pending
        if pending is not None and pending.root_id == int(rid) and self.chain.peak() < pending.activates_at:
            state.mismatch = (f"root {rid} is named for adoption, but it is still pending: a root in its dispute "
                              "window is vetoed, never adopted")
            return None
        committed = posted.get("manifest_hash", ZERO_HASH)
        found = self.adoptions.manifest(self.launcher_id, int(rid), committed)
        if found is None and self.manifests_dir is not None and HASH_HEX.match(committed):
            path = self.manifests_dir / f"{committed}.json"
            found = json.loads(path.read_text()) if path.is_file() else None
        if found is None:
            state.mismatch = f"root {rid} is named for adoption, but no manifest {committed[:12]}… was found"
            return None
        try:
            engine, root = adopt(state.engine, rid, posted, found, covered, rebuilt)
        except AdoptionRefused as e:
            state.mismatch = str(e)
            return None
        state.adopted[int(rid)] = why
        state.log.append({"step": "adopted", "root_id": int(rid), "rebuild": why, "time": int(time.time())})
        return engine, root

    def _publish(self, state: ServiceState, root: Root, committed: str = ZERO_HASH) -> str:
        """Index a rebuilt root's manifest; write its file if the chain committed it and it is not on disk."""
        mh = manifest_hash(root).hex()
        state.published[mh] = root.root_id
        if self.manifests_dir is not None and committed == mh and not (self.manifests_dir / f"{mh}.json").is_file():
            publish_manifest(self.manifests_dir, root)
        return mh

    def follow(self) -> bool:
        """Resync if someone else spent the singleton the driver holds. True if it booted.

        The service's own spends advance the driver as they confirm, so a spent coin here is
        a foreign spend (a dispute, veto, resolve, rotation, a create or post by another
        builder). Skipped while a create is pinned (pushed, waiting to confirm): that is the
        intake's own spend, and the intake applies it (or boots) when it settles. An open quote
        does not stop it: quotes are free, and the state must follow the chain (CS-01)."""
        with self.write_lock:
            if self.s is None:
                self.boot()
                return True
            if self.lease.pinned() or not self.chain.spent(self.d.coin.coin_id()):
                return False
            before = self.d.coin.coin_id()
            held = self.lease.guardian()
            if held is not None and held.coin_id == before:  # the coin a veto named is gone: no hold left
                self.lease.release_guardian()
            self.boot()
            self.s.log.append({"step": "resync", "reason": "the singleton was spent by another builder",
                               "from_coin": before.hex(), "coin": self.d.coin.coin_id().hex(),
                               "time": int(time.time())})
            return True

    # --- the guardian ---------------------------------------------------------------------

    LOCK_ACTIONS = ("veto", "resolve", "rotate", "cancel-rotation", "reclaim", "sweep")
    # How long a hold lasts for an action with no deadline of its own (resolve, rotate, cancel,
    # reclaim): long enough for a 2-of-4 lock's owners to sign, short enough that claims are not
    # kept waiting for long if they never do.
    LOCK_HOLD_SECONDS = 1800

    def guardian_veto(self, root_id: int, sender_ph: bytes, hold: bool = False) -> dict:
        """The distributor's half of a guardian veto (owner, 2026-11-25); see `lock_action`."""
        return self.lock_action("veto", sender_ph, hold=hold, root_id=root_id)

    def lock_action(self, action: str, sender_ph: bytes, hold: bool = False, *, root_id: Optional[int] = None,
                    upheld: Optional[int] = None, engine_ph: Optional[bytes] = None,
                    campaign_id: Optional[bytes] = None, coin: Optional[bytes] = None) -> dict:
        """The distributor's half of an action a 🔐 lock takes as its guardian or admin (owner,
        2026-11-25 veto; 2026-11-26 "build the resolve, rotate and reclaim lock proposals"): the
        keyless singleton spend that runs the leaf, built at the chain's height now on the
        singleton's current coin, and the one condition the lock's coin must carry,
        [66, 23, message, coin id]. Nothing is applied here: the spend lands only beside the lock's
        message, and `follow` picks it up after.

          veto             guardian  "v" + tree_hash(root_id)               the pending root, in its window
          resolve          guardian  "s" + tree_hash([root_id, upheld])     the open dispute; the bond coin
                           or admin                                         is spent beside it
          rotate           guardian  "r" + engine_ph                        a new operator key, after the delay
          cancel-rotation  admin     "x" + engine_ph                        the rotation still waiting
          reclaim          admin     "k" + tree_hash(["flpcr-reclaim-v1",   a campaign past its claim
                                             launcher, campaign_id])        window; paid to its creator
          sweep            guardian  "t" + tree_hash(["flpcr-stray-sweep-v1",  revision 2: `coin`, a payment
                                             launcher, coin, recipient])    stuck at the reserve address, to the
                                     (mode 16: it names no coin id)         guardian or `campaign_id`'s creator

        The leaf refuses any other sender; these checks only say why before anyone signs.

        `hold`: also hold the service's own writers (roots, claim batches, creates) off this coin
        while the lock's owners sign (a veto: until the root's dispute window closes; the others:
        LOCK_HOLD_SECONDS), so the signed condition does not go stale."""
        from ..clvm import sha256tree
        from .chain import bundle_json

        if action not in self.LOCK_ACTIONS:
            raise ValueError(f"the lock actions are {', '.join(self.LOCK_ACTIONS)}")
        with self.write_lock:
            self.follow()
            d = self.d
            st = d.chain_state
            guardian, admin = d.cfg.guardian_ph, d.cfg.admin_ph
            h = self.chain.peak()
            if self.lease.pinned():
                raise ValueError("a campaign create is confirming on this coin; retry in a minute")
            out: dict = {}
            seconds = self.LOCK_HOLD_SECONDS
            if action == "veto":
                if sender_ph != guardian:
                    raise ValueError("this address is not the distributor's guardian")
                pending = st.pending
                if pending is None or pending.root_id != root_id:
                    raise ValueError(f"root {root_id} is not this distributor's pending root")
                if h >= pending.activates_at:
                    raise ValueError(f"root {root_id} left its dispute window at height {pending.activates_at:,}; "
                                     "it is active and can no longer be vetoed")
                if st.dispute is not None:
                    raise ValueError(f"root {root_id} is disputed: the guardian settles it with resolve, not veto")
                message = b"v" + sha256tree(root_id)
                call = d.veto(h, root_id, sender_ph)
                seconds = (pending.activates_at - h) * 18.75 + 60
                why = "the guardian is signing a veto of this distributor's pending root"
                out = {"root_id": root_id, "activates_at": pending.activates_at, "blocks_left": pending.activates_at - h}
            elif action == "resolve":
                if sender_ph not in (guardian, admin):
                    raise ValueError("this address is neither the distributor's guardian nor its admin")
                if upheld not in (0, 1) or isinstance(upheld, bool):
                    raise ValueError("upheld is 1 (the disputer was right) or 0 (the root stands)")
                if st.dispute is None:
                    raise ValueError("no dispute is open on this distributor")
                if st.dispute.root_id != root_id:
                    raise ValueError(f"the open dispute is of root {st.dispute.root_id}, not root {root_id}")
                message = b"s" + sha256tree([root_id, upheld])
                call = d.resolve(h, upheld, sender_ph)
                why = "a 🔐 lock is signing the resolution of this distributor's dispute"
                out = {"root_id": root_id, "upheld": upheld, "disputer_ph": st.dispute.disputer_ph.hex(),
                       "bond": d.cfg.dispute_bond,
                       "bond_to": (st.dispute.disputer_ph if upheld else d.cfg.dev_fee_ph).hex()}
            elif action in ("rotate", "cancel-rotation"):
                if not isinstance(engine_ph, (bytes, bytearray)) or len(engine_ph) != 32:
                    raise ValueError("engine_ph is a 32-byte puzzle hash")
                engine_ph = bytes(engine_ph)
                rotation = st.rotation if st.rotation is not None and h < st.rotation.effective_at else None
                if action == "rotate":
                    if sender_ph != guardian:
                        raise ValueError("this address is not the distributor's guardian")
                    if engine_ph == d.engine_at(h):
                        raise ValueError("that key is already the distributor's operator")
                    message = b"r" + engine_ph
                    call = d.rotate(h, engine_ph, sender_ph)
                    why = "the guardian is signing a rotation of this distributor's operator"
                    out = {"engine_ph": engine_ph.hex(), "current_engine_ph": d.engine_at(h).hex(),
                           "rotate_delay": d.cfg.rotate_delay,
                           "replaces": rotation.engine_ph.hex() if rotation else None}
                else:
                    if sender_ph != admin:
                        raise ValueError("this address is not the distributor's admin")
                    if rotation is None:
                        raise ValueError("no rotation is waiting on this distributor")
                    if rotation.engine_ph != engine_ph:
                        raise ValueError(f"the waiting rotation is to {rotation.engine_ph.hex()}, not {engine_ph.hex()}")
                    message = b"x" + engine_ph
                    call = d.cancel_rotation(h, engine_ph, sender_ph)
                    why = "the admin is signing the cancel of this distributor's operator rotation"
                    out = {"engine_ph": engine_ph.hex(), "effective_at": rotation.effective_at,
                           "blocks_left": rotation.effective_at - h}
            elif action == "sweep":
                if sender_ph != guardian:
                    raise ValueError("this address is not the distributor's guardian")
                if d.cfg.revision < 2:
                    raise ValueError("this distributor's puzzles cannot move a payment stuck at its reserve address")
                if not isinstance(coin, (bytes, bytearray)) or len(coin) != 32:
                    raise ValueError("coin is the stuck payment's 32-byte coin id")
                from ..chain.strays import read_stray
                stray = read_stray(self.chain.reader, d, bytes(coin))
                ready = stray.created_height + d.cfg.reclaim_grace
                if h < ready:
                    raise ValueError(f"the payment can be swept from height {ready:,}; until then its sender's "
                                     "wallet can be refunded")
                call = d.sweep_stray(h, stray.spendable, stray.parent, bytes(campaign_id) if campaign_id else None)
                message = call.messages[0].message
                why = "the guardian is signing a sweep of a payment stuck at this distributor's reserve address"
                out = {"coin": stray.coin.coin_id().hex(), "amount": stray.coin.amount,
                       "asset": stray.asset_id.hex() if stray.asset_id else None,
                       "paid_by": stray.parent.puzzle_hash.hex(), "refundable": stray.sender_key is not None,
                       "recipient": (st.campaign(bytes(campaign_id)).creator if campaign_id else guardian).hex()}
            else:  # reclaim
                if sender_ph != admin:
                    raise ValueError("this address is not the distributor's admin")
                if not isinstance(campaign_id, (bytes, bytearray)) or len(campaign_id) != 32:
                    raise ValueError("campaign_id is 32 bytes")
                campaign_id = bytes(campaign_id)
                camp = self.reclaim_ready(st, h, campaign_id, self.d.cfg.reclaim_grace)
                message = b"k" + sha256tree(["flpcr-reclaim-v1", d.launcher_id, campaign_id])
                from ..chain.auth import ByAdmin
                call = d.reclaim(h, campaign_id, ByAdmin())
                why = "the admin is signing a reclaim on this distributor"
                out = {"campaign_id": campaign_id.hex(), "creator": camp.creator.hex(),
                       "amount": camp.budget - camp.claimed}
            coin_id = d.coin.coin_id()
            mark = d._mark()
            try:
                prepared = d.prepare([call])
                spends = list(prepared.spends)
                cost = d.spend_cost(spends)
            finally:
                d._rewind(mark)
            if hold:
                self.lease.hold_for_guardian(coin_id, seconds, why)
            from chia_wallet_sdk import Signature
            return {
                "action": action, "launcher_id": d.launcher_id.hex(), "coin_id": coin_id.hex(), "height": h,
                **out,
                "sender_ph": sender_ph.hex(), "guardian_ph": sender_ph.hex(), "message": message.hex(),
                "condition": ([66, 16, "0x" + message.hex()] if action == "sweep"
                              else [66, 23, "0x" + message.hex(), "0x" + coin_id.hex()]),
                "spends": bundle_json(spends, Signature.infinity())["coin_spends"], "cost": cost,
                "held": hold,
            }

    STRAYS_SECONDS = 120  # how long one listing answers for: it is a public read of many coins

    def strays(self, fresh: bool = False) -> List[dict]:
        """The payments stuck at this distributor's reserve address, and what can move each."""
        with self._strays_lock:  # one listing at a time, whoever asks
            at, rows = self._strays
            if fresh or rows is None or time.monotonic() - at > self.STRAYS_SECONDS:
                rows = self._read_strays()
                self._strays = (time.monotonic(), rows)
            return rows

    def _read_strays(self) -> List[dict]:
        from ..chain.strays import find_strays

        d, h = self.d, self.chain.peak()
        out = []
        for s in find_strays(self.chain, d):
            can = d.cfg.revision >= 2
            out.append({"coin": s.coin.coin_id().hex(), "amount": s.coin.amount, "height": s.created_height,
                        "asset": s.asset_id.hex() if s.asset_id else None,
                        "refund_to": standard_puzzle_hash(s.sender_key).hex() if can and s.sender_key else None,
                        "sweep_from": s.created_height + d.cfg.reclaim_grace if can else None,
                        "sweepable": can and h >= s.created_height + d.cfg.reclaim_grace})
        return out

    def refund_stray(self, coin: bytes, wait: float = POST_WAIT_SECONDS, poll: float = 15) -> dict:
        """Send a stuck payment back to the standard wallet that paid it, the network fee paid by the
        operator. Asked for one coin at a time by whoever runs the host: an exchange's payout wallet
        rarely credits a deposit to the customer it came from, so nothing here is automatic."""
        from ..chain.strays import read_stray

        if self.operator is None:
            raise ValueError("this host holds no operator key to pay the network fee")
        with self.write_lock:
            if self.lease.busy():
                raise ValueError("a campaign create or a lock holds this distributor; retry shortly")
            self.follow()
            d = self.d
            if d.cfg.revision < 2:
                raise ValueError("this distributor's puzzles cannot move a payment stuck at its reserve address")
            stray = read_stray(self.chain.reader, d, coin)
            if stray.sender_key is None:
                raise ValueError("a standard wallet did not pay it, so it cannot be refunded; the guardian can sweep it "
                                 f"from height {stray.created_height + d.cfg.reclaim_grace:,}")
            prepared = d.prepare([d.refund_stray(self.chain.spend_height(), stray.spendable, stray.parent, stray.sender_key)])
            own, fee = self._sized_spends([(prepared, d.coin.coin_id())])
            spends, signature = list(prepared.spends) + own, self.signer.sign(own)
            successor = d.successor_coin(prepared).coin_id()
            self.chain.push(spends, signature)
            at = self._wait_pushed(spends, signature, successor, wait, poll)
            to = standard_puzzle_hash(stray.sender_key).hex()
            with self.lock:
                d.apply(prepared)
                self.s.log.append({"step": "refund_stray", "coin": coin.hex(), "amount": stray.coin.amount, "to": to,
                                   "fee": fee, "time": int(time.time())})
            return {"coin": coin.hex(), "amount": stray.coin.amount, "refunded_to": to, "fee": fee, "height": at}

    def release_guardian(self) -> None:
        self.lease.release_guardian()

    def manifest(self, hash_hex: str) -> Optional[dict]:
        """A posted root's manifest by its hash: the published file if there is one (served as
        written: a watcher checks it against the chain), else the rebuilt root's."""
        hash_hex = hash_hex.strip().lower().removeprefix("0x").removesuffix(".json")
        if not HASH_HEX.match(hash_hex):
            raise ValueError("a manifest hash is 64 hex characters")
        if self.manifests_dir is not None:
            path = self.manifests_dir / f"{hash_hex}.json"
            if path.is_file():
                return json.loads(path.read_text())
        with self.lock:
            rid = self.s.published.get(hash_hex) if self.s else None
            root = self.s.roots.get(rid) if rid is not None else None
            return root_to_json(root) if root is not None else None

    @property
    def d(self) -> Distributor:
        return self.s.resynced.distributor

    # --- reads --------------------------------------------------------------------------

    def status(self) -> dict:
        h = self.chain.peak()  # a node call: never under `lock` (audit 2026-11-10, CS-03)
        with self.lock:
            d = self.d
            st = d.chain_state
            camps = []
            for c in st.campaigns:
                full = self.s.campaigns.get(c.id)
                opens = shown = c.end + c.claim_window
                if d.cfg.revision >= 2:  # later roots move it; None while a dispute is open
                    opens = st.reclaim_opens(c.id, d.cfg.reclaim_grace)
                    final = any(r is not None and r.end >= c.end for r in (st.active, st.pending))
                    # Before the final root is posted, the date is the earliest it can be; once that
                    # has passed without one, it is when the fallback opens.
                    shown = opens if final or h >= shown else shown
                camps.append({
                    "id": c.id.hex(), "creator": c.creator.hex(), "budget": c.budget, "claimed": c.claimed,
                    "start": c.start, "end": c.end, "claim_window": c.claim_window,
                    "kind": full.kind.name if full else None, "target": full.target.hex() if full else None,
                    "excluded": [x.hex() for x in d.excluded.get(c.id, [])],
                    **({"collection": {"did": full.params.collection[0].hex(), "id": full.params.collection[1]}}
                       if full and full.params.collection else {}),
                    **({"traits": traits_json(full.params.traits)} if full and full.params.traits else {}),
                    **({"per_nft": True} if full and full.params.per_nft else {}),  # whoever holds the NFT claims
                    "phase": ("scheduled" if h < c.start else "running" if h < c.end
                              else "claim window" if opens is None or h < opens else "reclaimable"),
                    **({"reclaim_from": shown, "final_root": final} if d.cfg.revision >= 2 else {}),
                })
            def root(r):
                if r is None:
                    return None
                committed = self.s.posted.get(r.root_id)
                mh = committed[1] if committed and committed[0] == r.root.hex() and committed[1] != ZERO_HASH else None
                return {"root_id": r.root_id, "start": r.start, "end": r.end, "root": r.root.hex(),
                        "activates_at": r.activates_at, "manifest_hash": mh}
            return {
                "network": self.network, "launcher_id": self.launcher_id.hex(), "peak": h,
                "coin": d.coin.coin_id().hex(), "reserve": d.reserve_coin.amount,
                "reserve_warning": "Not a payment address: money sent to reserve_puzzle_hash funds no campaign. " + (
                    "It can be refunded to a standard wallet, or moved by the guardian after "
                    f"{d.cfg.reclaim_grace:,} blocks." if d.cfg.revision >= 2 else "It is lost for good."),
                # Where the reserve sits (its inner puzzle hash: the address a holder list shows), so
                # the Forge's top-holder lists can name it (owner, 2026-11-29).
                "reserve_puzzle_hash": d.reserve_ph.hex(),
                "reward_asset": d.cfg.reward_asset.hex(), "campaigns": camps,
                "active": root(st.active), "pending": root(st.pending),
                "dispute": st.dispute and {"root_id": st.dispute.root_id, "disputer": st.dispute.disputer_ph.hex()},
                "rotation": st.rotation and {"engine_ph": st.rotation.engine_ph.hex(), "effective_at": st.rotation.effective_at},
                "proofs_through_root": max(self.s.roots, default=0), "proof_gap": self.s.mismatch,
                # Roots taken from their manifests, not rebuilt (flpcr.service.adopt): id -> why not.
                "adopted_roots": {str(k): v for k, v in sorted(self.s.adopted.items())},
                # What adopted roots underpaid (owed > 0) or overpaid (< 0), per campaign and holder, in
                # mojos: later roots settle it from new emission (engine.settle).
                "catch_up": {cid.hex(): {ph.hex(): int(x) for ph, x in sorted(v.items()) if int(x)}
                             for cid, v in sorted(self.s.engine.owed.items())},
                "operator": (self.operators.get(d.engine_at(h)) or self.operator).puzzle_hash.hex() if self.operator else None,
                "roots": "on-demand" if self.on_demand else "scheduled", "root_requested": self.root_requested,
                "schedule": self._schedule(h),
                "accrued_through": self._preview["through"] if self._preview else None,
            }

    def _schedule(self, h: int) -> Optional[dict]:
        """When the next root goes up and when what it posts becomes claimable (owner, 2026-11-28:
        "add the next root time to the page"), by the same rule as `due`. Heights; a page turns
        them into times. None with nothing to post. Call under `lock`."""
        st = self.d.chain_state
        live = [c for c in st.campaigns if c.id in self.s.campaigns]
        if not live:
            return None
        last_end = self.s.engine.height if self.s.engine.height is not None else min(c.start for c in live)
        final = max(c.end for c in live)
        if last_end >= final:
            return None  # every campaign's final root is up
        # A root covering through `end` is due once `end` has settled (root_margin behind the tip).
        if self.on_demand and not self.root_requested:
            end = final  # only the final root is certain; a holder's request brings one sooner
        else:
            end = min(last_end + self.every, final)
        posts_at = max(end + self.root_margin, min(c.start for c in live) + self.root_margin + 1)
        if st.pending is not None and st.dispute is None:
            posts_at = max(posts_at, st.pending.activates_at)  # a root in its window holds the next
        posts_at = max(posts_at, h)  # overdue: the operator's next pass (about a minute)
        return {"every": self.every, "root_margin": self.root_margin, "last_end": last_end,
                "next_root_at": posts_at, "next_end": end,
                # The leaf's activation counts from its own height, which may trail by HEIGHT_WINDOW.
                "claimable_from": posts_at + HEIGHT_WINDOW + self.d.cfg.dispute_blocks,
                "dispute_blocks": self.d.cfg.dispute_blocks, "on_demand": self.on_demand}

    PREVIEW_EVERY = 10  # blocks (~3 min) between live previews

    def refresh_preview(self, h: Optional[int] = None, force: bool = False) -> bool:
        """Recompute the live view if it is `PREVIEW_EVERY` blocks old or a root has gone up since.
        Run by the fleet's loop, never by a read: accrual reads the chain's LP history, which can
        take a while, and a read answers from the last preview meanwhile. Returns whether it ran."""
        if h is None:
            h = self.chain.peak()
        with self.lock:
            if self.s is None or self.s.mismatch:
                return False
            engine = self.s.engine
            live = [self.s.campaigns[c.id] for c in self.d.chain_state.campaigns if c.id in self.s.campaigns]
        settled = h - self.root_margin
        prev = self._preview
        if not force and prev is not None and prev["base"] == engine.height and settled - prev["through"] < self.PREVIEW_EVERY:
            return False
        if not self._preview_lock.acquire(blocking=False):
            return False
        try:
            if not live:
                self._preview = None
                return True
            end = min(settled, max(c.end for c in live))
            source = self.source_for(live)
            accrued = preview_accrued(engine, live, source, end)
            held: Dict[bytes, Dict[bytes, None]] = {}  # owner -> the NFTs it holds now that a campaign pays
            for target in dict.fromkeys(c.holders_key for c in live if c.params.per_nft):
                for span in source.nft_spans(target, settled):  # now, not at a campaign's end: an NFT sold since is the buyer's
                    if span.end is None:
                        held.setdefault(span.owner, {})[span.launcher_id] = None
            by: Dict[bytes, List[Tuple[bytes, int]]] = {}  # holder -> [(campaign, mojos)]: one lookup a read
            for cid, holders in accrued.items():
                for ph, x in holders.items():
                    if int(x) > 0:  # int() floors, as a root's leaf does
                        by.setdefault(ph, []).append((cid, int(x)))
            self._preview = {"through": max(end, engine.height or 0), "base": engine.height, "by": by, "held": held}
            return True
        finally:
            self._preview_lock.release()

    def _pays_nfts(self, campaign_id: bytes) -> bool:
        """Whether the campaign's rewards are owed to each NFT (Params.per_nft), not to addresses."""
        c = self.s.campaigns.get(campaign_id)
        return c is not None and c.params.per_nft

    def _claimed(self, campaign_id: bytes, who: bytes, nft: bool) -> int:
        d = self.d
        slot = (d.nft_claims if nft else d.claims).get(d.claim_key(campaign_id, who))
        return slot.claimed if slot else 0

    def _accrued_for(self, puzzle_hash: bytes, nft: bool = False) -> list:
        """The holder's accrual through the live preview, per campaign: everything earned so far
        (`accrued`, the cumulative a root through that height would hold) and what of it is not
        claimed yet (`unclaimed`). An estimate until a root posts it. Call under `lock`."""
        prev = self._preview
        if prev is None:
            return []
        out = []
        for cid, amount in prev["by"].get(puzzle_hash, []):
            if self._pays_nfts(cid) != nft:
                continue
            claimed = self._claimed(cid, puzzle_hash, nft)
            left = amount - claimed if self.d.chain_state.campaign(cid) is not None else 0  # reclaimed since the preview
            out.append({"campaign": cid.hex(), "accrued": amount, "unclaimed": max(left, 0),
                        "through": prev["through"]})
        return out

    def distributors(self) -> dict:
        """The registry as loaded at start, and whether this distributor is in it. An index:
        a caller that must trust an entry verifies it against the chain (flpcr.registry.verify)."""
        from ..registry import pins_fingerprint

        reg = self.registry
        mine = reg.get(self.launcher_id.hex()) if reg else None
        return {"network": self.network, "this": self.launcher_id.hex(), "pins": pins_fingerprint(),
                "listed": mine.status if mine else None,
                "distributors": reg.to_json()["distributors"] if reg else []}

    def nft_rows(self, campaign_id: bytes, nfts: Sequence[bytes], h: int) -> Optional[list]:
        """The claimable root's row for each NFT (None where it owes the NFT nothing more), or None if this
        host has no proofs for that root."""
        with self.lock:
            st = self.d.chain_state
            active = st.pending if st.pending and h >= st.pending.activates_at and st.dispute is None else st.active
            root = self.s.roots.get(active.root_id) if active is not None else None
            if active is not None and root is None:
                return None
            if root is None or st.campaign(campaign_id) is None:
                return [None] * len(nfts)
            found = [next((x for x in self._leaves_of(root, n, True) if x.campaign_id == campaign_id), None) for n in nfts]
            return [x if x is not None and x.cumulative > self._claimed(campaign_id, x.puzzle_hash, True) else None
                    for x in found]

    def nft_claim_terms(self, campaign_id: bytes, nfts: Sequence[bytes], to: bytes) -> dict:
        """What the NFTs are owed now, and the two conditions each one's own spend carries to claim it together,
        paid to `to`. A wallet can work both out itself; neither names an amount, so a claim signed now pays
        whatever is owed when it lands."""
        h = self.chain.peak()
        rows = self.nft_rows(campaign_id, nfts, h)
        if rows is None:
            raise ValueError(self.s.mismatch or "no proofs for this root")
        for n, row in zip(nfts, rows):
            if row is None:
                raise ValueError(f"nothing to claim for NFT {n.hex()[:12]}… in campaign {campaign_id.hex()[:12]}…")
        with self.lock:
            amount = sum(x.cumulative - self._claimed(campaign_id, x.puzzle_hash, True) for x in rows)
            send, check = consent_conditions(self.d, campaign_id, nfts, to)
        return {"campaign": campaign_id.hex(), "nfts": [n.hex() for n in nfts], "to": to.hex(), "amount": amount,
                "conditions": [[send[0], send[1], send[2].hex()], [check[0], check[1].hex()]]}

    def claimable(self, puzzle_hash: bytes, h: Optional[int] = None, nft: bool = False) -> dict:
        """The holder's leaves in the claimable root: what each pays now, and the message a
        key signature (AGG_SIG_UNSAFE) or a coin's mode-16 message ("k" + it) must carry.

        `h` is the chain's peak; read here, before the lock, when the caller has not read it.
        The node call is never made under `lock`: one slow answer would stall every read and
        every state swap behind it (audit 2026-11-10, CS-03).

        `nft`: `puzzle_hash` is an NFT's launcher id, and the rows are those of the campaigns that pay each
        NFT. Its holder claims with the NFT itself (`nft_claim_terms`), not by signing the leaf."""
        if h is None:
            h = self.chain.peak()
        with self.lock:
            d = self.d
            st = d.chain_state
            active = st.pending if st.pending and h >= st.pending.activates_at and st.dispute is None else st.active
            accrued = self._accrued_for(puzzle_hash, nft)
            if active is None:
                return {"root_id": None, "claims": [], "pending": self._pending_for(puzzle_hash, None, None, nft),
                        "accrued": accrued}
            root = self.s.roots.get(active.root_id)
            if root is None:
                return {"root_id": active.root_id, "claims": [], "pending": [], "accrued": accrued,
                        "note": self.s.mismatch or "no proofs for this root"}
            out = []
            for cl in self._leaves_of(root, puzzle_hash, nft):
                claimed = self._claimed(cl.campaign_id, puzzle_hash, nft)
                # A reclaimed campaign's leaves stay in the root until a later one posts, and its claim leaf
                # refuses them: what was left went back to the creator, so nothing is owed.
                owed = cl.cumulative - claimed if st.campaign(cl.campaign_id) is not None else 0
                out.append({"campaign": cl.campaign_id.hex(), "cumulative": cl.cumulative, "claimable": max(owed, 0),
                            "claimed": claimed,
                            "leaf": row_leaf(d.launcher_id, cl.campaign_id, puzzle_hash, cl.cumulative, nft).hex(),
                            "proof": [cl.proof[0], [x.hex() for x in cl.proof[1]]],
                            "excluded": [x.hex() for x in d.excluded.get(cl.campaign_id, [])]})
            return {"root_id": active.root_id, "claims": out, "pending": self._pending_for(puzzle_hash, active, root, nft),
                    "accrued": accrued}

    MAX_CLAIMABLE_BATCH = 6000  # a wallet scan's addresses (forge-ui's MAX_PAYER_KEYS)

    def claimable_many(self, puzzle_hashes: List[bytes], nfts: Sequence[bytes] = ()) -> dict:
        """`claimable` for a whole wallet in one request (the 🪎 tab asks for every address the
        wallet scan holds): only the addresses with something claimable, pending or accruing, or
        already claimed (owner, 2026-12-18: a holder who had claimed everything dropped out, and
        the page showed "Your claimed 0" right after their claim landed). On a distributor whose NFT
        campaigns pay each NFT the answer has `nfts` as well: a row for each NFT these addresses hold, as
        the last live view read the chain (`holder`), and for each of `nfts`, launcher ids asked for by name."""
        if len(puzzle_hashes) + len(nfts) > self.MAX_CLAIMABLE_BATCH:
            raise ValueError(f"at most {self.MAX_CLAIMABLE_BATCH} addresses per request")
        holders, held, root_id = [], [], None
        h = self.chain.peak()  # once for the whole request, and outside the lock (CS-03)
        with self.lock:
            owners = (self._preview or {}).get("held", {})
            holder = {n: ph for ph in puzzle_hashes for n in owners.get(ph, ())}
            for ph, nft in [*((x, False) for x in dict.fromkeys(puzzle_hashes)), *((x, True) for x in dict.fromkeys([*holder, *nfts]))]:
                one = self.claimable(ph, h, nft)  # once each, in order
                root_id = one.get("root_id", root_id)
                # Or anything earned since the last root (the live view): a holder sees it grow.
                if (any(c["claimable"] > 0 or c["claimed"] > 0 for c in one["claims"]) or one.get("pending")
                        or any(a["unclaimed"] > 0 for a in one.get("accrued", []))):
                    (held if nft else holders).append({"nft" if nft else "puzzle_hash": ph.hex(),
                                                       **({"holder": holder[ph].hex()} if nft and ph in holder else {}),
                                                       **{k: v for k, v in one.items() if k != "root_id"}})
            through = self._preview["through"] if self._preview else None
        return {"root_id": root_id, "holders": holders, "accrued_through": through, **({"nfts": held} if nfts or self.d.has_nft_list else {})}

    def record_claims(self, placed, height: int) -> None:
        """Log a confirmed batch's claims (`ClaimBatch.placed`) at the height it landed. Call under
        `lock`, beside `apply_batch`. A claim a boot already read from the chain adds nothing:
        `claimed_to` is at its cumulative already."""
        s = self.s
        if s is None:
            return
        for r in placed:
            if isinstance(r, NftClaimRequest):
                paid = 0
                for i in r.items:
                    paid += max(i.cumulative - s.claimed_to.get((r.campaign_id, i.nft), 0), 0)
                    s.claimed_to[(r.campaign_id, i.nft)] = max(i.cumulative, s.claimed_to.get((r.campaign_id, i.nft), 0))
                if paid > 0:
                    s.claims_by_holder.setdefault(r.to, []).append((height, r.campaign_id, paid))
                continue
            key = (r.campaign_id, r.puzzle_hash)
            paid = r.cumulative - s.claimed_to.get(key, 0)
            if paid > 0:
                s.claims_by_holder.setdefault(r.puzzle_hash, []).append((height, r.campaign_id, paid))
                s.claimed_to[key] = r.cumulative

    def _earned_since(self) -> Dict[bytes, int]:
        """Holder -> the start height of the first rebuilt root that pays them anything: when they
        began earning here. Built once per set of roots (a post or a boot), under `lock`."""
        s = self.s
        key = (id(s), tuple(s.roots))
        if self._first_earned is None or self._first_earned[0] != key:
            first: Dict[bytes, int] = {}
            for rid in sorted(s.roots):
                root = s.roots[rid]
                for cl in root.claims:
                    if cl.cumulative > 0 and not cl.nft and cl.puzzle_hash not in first:
                        first[cl.puzzle_hash] = root.start
            self._first_earned = (key, first)
        return self._first_earned[1]

    def claimed_many(self, puzzle_hashes: List[bytes]) -> dict:
        """A wallet's claim history on this distributor (the 🪎 tab's "claimed" card): per address
        with a landed claim or a root paying it, every claim as (height, campaign, amount), and
        `earning_since`, the start height of the first root that paid it (null if none has)."""
        if len(puzzle_hashes) > self.MAX_CLAIMABLE_BATCH:
            raise ValueError(f"at most {self.MAX_CLAIMABLE_BATCH} addresses per request")
        h = self.chain.peak()  # outside the lock (CS-03)
        holders = []
        with self.lock:
            s = self.s
            since = self._earned_since()
            for ph in dict.fromkeys(puzzle_hashes):
                claims = s.claims_by_holder.get(ph, [])
                if not claims and ph not in since:
                    continue
                holders.append({"puzzle_hash": ph.hex(), "earning_since": since.get(ph),
                                "claims": [{"height": at, "campaign": cid.hex(), "amount": paid} for at, cid, paid in claims]})
        return {"peak": h, "holders": holders}

    def _leaves_of(self, root: Root, puzzle_hash: bytes, nft: bool = False) -> list:
        """A root's leaves for one holder (or one NFT), from an index built once per root: a whole-wallet
        lookup is then one dictionary read per address, not a scan of every leaf (CS-03)."""
        index = self._holder_index.get(id(root))
        if index is None or index[0] is not root:
            by_holder: Dict[tuple, list] = {}
            for cl in root.claims:
                by_holder.setdefault((cl.puzzle_hash, cl.nft), []).append(cl)
            if len(self._holder_index) > 8:  # only the claimable and pending roots are ever read
                self._holder_index.clear()
            index = self._holder_index[id(root)] = (root, by_holder)
        return index[1].get((puzzle_hash, nft), [])

    def _pending_for(self, puzzle_hash: bytes, effective, effective_root: Optional[Root], nft: bool = False) -> list:
        """What the holder has in a posted root that is not claimable yet (in its dispute
        window, or disputed): the amount it adds over the claimable root, never a proof."""
        st = self.d.chain_state
        if st.pending is None or st.pending is effective:
            return []
        root = self.s.roots.get(st.pending.root_id)
        if root is None:
            return []
        out = []
        for cl in self._leaves_of(root, puzzle_hash, nft):
            was = self._leaves_of(effective_root, puzzle_hash, nft) if effective_root else []
            before = next((x for x in was if x.campaign_id == cl.campaign_id), None)
            base = max(before.cumulative if before else 0, self._claimed(cl.campaign_id, puzzle_hash, nft))
            if cl.cumulative > base:
                out.append({"campaign": cl.campaign_id.hex(), "root_id": root.root_id, "cumulative": cl.cumulative,
                            "amount": cl.cumulative - base, "activates_at": st.pending.activates_at,
                            "disputed": st.dispute is not None})
        return out

    def campaign(self, campaign_id: bytes) -> Optional[dict]:
        """One campaign's page: its status row, its terms, what the schedule has released, and
        its total in every root the service rebuilt. None if the chain does not list it."""
        st = self.status()  # reads the node's peak: before the lock (CS-03)
        with self.lock:
            row = next((x for x in st["campaigns"] if x["id"] == campaign_id.hex()), None)
            if row is None:
                return None
            full = self.s.campaigns.get(campaign_id)
            length = row["end"] - row["start"]
            h = st["peak"]
            out = {**row, "length": length, "daily_emission": row["budget"] * BLOCKS_PER_DAY // length,
                   "reclaim_from": row.get("reclaim_from", row["end"] + row["claim_window"]),
                   "emittable": row["budget"] * (min(max(h, row["start"]), row["end"]) - row["start"]) // length}
            if full is not None:
                out.update({"amount": full.amount, "fee": full.fee, "nonce": full.nonce,
                            "collection": full.params.collection and {"did": full.params.collection[0].hex(),
                                                                      "id": full.params.collection[1]}})
            cs = self.d.chain_state
            active_id = cs.active.root_id if cs.active else None
            pending_id = cs.pending.root_id if cs.pending else None
            roots = []
            for rid, r in sorted(self.s.roots.items()):
                if campaign_id not in r.totals:
                    continue
                state = ("disputed" if rid == pending_id and cs.dispute is not None else "pending" if rid == pending_id
                         else "active" if rid == active_id else "superseded")
                roots.append({"root_id": rid, "start": r.start, "end": r.end, "total": r.totals[campaign_id],
                              "holders": sum(1 for c in r.claims if c.campaign_id == campaign_id and c.cumulative > 0),
                              "state": state})
            out["roots"] = roots
            out["allocated"] = roots[-1]["total"] if roots else 0  # through the last root the service rebuilt
            out["holders"] = roots[-1]["holders"] if roots else 0
            return out

    # --- the operator -------------------------------------------------------------------

    def due(self, h: int) -> Optional[int]:
        """The end height of the root to post now, or None."""
        d = self.d
        st = d.chain_state
        # A pending root past its activation is promoted by the next spend's prologue, so it does
        # not block posting; one still inside its dispute window (or disputed) does.
        if st.dispute is not None or (st.pending is not None and h < st.pending.activates_at):
            return None
        live = [c for c in st.campaigns if c.id in self.s.campaigns]
        if not live:
            return None
        if self.s.mismatch:
            return None  # never post on top of a root the engine cannot rebuild
        last_end = self.s.engine.height if self.s.engine.height is not None else min(c.start for c in live)
        settled = h - self.root_margin  # the newest block a root may cover
        end = min(settled, max(c.end for c in live))
        if end <= last_end or settled <= min(c.start for c in live):
            return None
        if self.on_demand:
            # A campaign that ended since the last root gets its final root; a request waits until
            # the stretch is `every` blocks long, so asking again and again posts no more often.
            if any(last_end < c.end <= settled for c in live):
                return end
            if self.root_requested and end - last_end >= self.every:
                return end
            return None
        if end - last_end >= self.every or end >= max(c.end for c in live):
            return end
        return None

    def request_root(self) -> dict:
        """A holder asks for the rewards since the last root to be posted (on-demand roots). What
        is confirmed already is claimable now; what this root posts is claimable once its dispute
        window closes."""
        h = self.chain.peak()
        with self.lock:
            st = self.d.chain_state
            last_end = self.s.engine.height
            live = [c for c in st.campaigns if c.id in self.s.campaigns]
        if not self.on_demand:
            return {"on_demand": False, "requested": False, "why": "this service posts roots on a schedule"}
        if not live or all(h <= c.start for c in live):
            return {"on_demand": True, "requested": False, "why": "no campaign has accrued anything to post yet"}
        self.root_requested = True
        start = last_end if last_end is not None else min(c.start for c in live)
        posts_at = max(h, start + self.every + self.root_margin)
        return {"on_demand": True, "requested": True, "posts_at": posts_at,
                "claimable_from": posts_at + self.d.cfg.dispute_blocks,
                "dispute_blocks": self.d.cfg.dispute_blocks, "every": self.every}

    def operator_step(self, wait: float = POST_WAIT_SECONDS, poll: float = 15) -> Optional[dict]:
        """Post a root if one is due. Returns what was posted, or None."""
        if not self.operators:
            return None
        with self.write_lock:
            try:
                plan = self.plan_post()
            except NodeTrails as e:  # a root built on it would expire before it lands: next pass
                print(f"{self.launcher_id.hex()[:12]}…: root not posted: {e}", flush=True)
                return None
            if plan is None:
                return None
            spends, signature, fee = self.fund_posts([plan])
            through = {"peers": True} if plan.peers else {}
            self.chain.push(spends, signature, **through)
            # `write_lock` only: reads go on meanwhile. Kept in the mempool, and given up early when
            # it cannot land, so a stuck post does not hold the claims back for the whole wait.
            self._wait_pushed(spends, signature, self.d.successor_coin(plan.prepared).coin_id(), wait, poll, **through)
            return self.record_post(plan, fee)

    def post_height(self) -> Optional[int]:
        """The end height of the root due now, by the state held (no follow); None if none is, or the
        node cannot say."""
        try:
            return self.due(self.chain.root_heights()[0])
        except NodeTrails:
            return None

    def plan_post(self) -> Optional["RootPlan"]:
        """The root due now and the spend that posts it, or None. Call it with `write_lock` held;
        nothing changes until `record_post`. What the root pays is the node's own view. A node that
        trails does not hold it back while the peers can take the spend (NodeChain.root_heights);
        NodeTrails when they cannot."""
        if self.lease.busy():  # a quoted create holds the singleton's next generation
            return None
        self.follow()  # someone else may have spent it: a dispute, a veto, a rotation
        began = time.time()  # the holders are read again after this, so that they hold what `covers` covers
        covers, h, peers = self.chain.root_heights()
        if not peers and self.tip_ahead():  # this push is the node's to take
            raise NodeTrails("the node does not show the last claim's block yet")
        end = self.due(covers)
        if end is None:
            return None
        d = self.d
        op = self.operators.get(d.engine_at(h))
        if op is None:
            raise RuntimeError("the service's operator key is not this distributor's engine")
        live = [self.s.campaigns[c.id] for c in d.chain_state.campaigns if c.id in self.s.campaigns]
        # A node that catches up moves many blocks at once: holders read a minute ago may stop short of `end`.
        fresh = getattr(self.source_for, "replay", None)
        source = fresh(live, began) if fresh is not None else self.source_for(live)
        proven = getattr(self.source_for, "proven", None)
        through = proven(live) if proven is not None else None
        if through is not None and through < end - 1:  # its records trail its own height (flpcr.proven_reads)
            raise NodeTrails(f"the node's coin records are not known to hold every block up to {end - 1}, where this root ends")
        engine, root = run_epoch(self.s.engine, live, source, end)
        if root is None or root.root is None:
            return None
        if self.chain.peak() < end:  # coinset is several servers: one that has not reached `end` may have answered
            raise NodeTrails(f"the node now answers from below block {end}, where this root ends")
        if self.manifests_dir is not None:  # published before the push: the root names it
            publish_manifest(self.manifests_dir, root)
        mh = manifest_hash(root)
        prepared = d.prepare([d.post_root(h, root.root_id, root.start, root.end, root.root, sorted(root.totals.items()),
                                          manifest_hash=mh)])
        return RootPlan(engine, root, mh, prepared, d.coin.coin_id(), op, peers)

    def fund_posts(self, plans: Sequence["RootPlan"]) -> Tuple[list, Signature, int]:
        """(spends, signature, fee) of one bundle posting `plans`, which share an operator key. One
        operator coin sends every message and pays FEE_PER_COST for what the bundle costs. No floor
        applies: a post is about 0.001 XCH at that rate, twice what a full mempool asks."""
        op = plans[0].op
        prepared = [s for p in plans for s in p.prepared.spends]
        own, fee = self._sized_spends([(p.prepared, p.coin_id) for p in plans], op)
        return prepared + own, self.signer.sign(own), fee

    def record_post(self, plan: "RootPlan", fee: int, joint: int = 1) -> dict:
        """The planned root confirmed: advance the driver and the engine, and log it."""
        root, mh = plan.root, plan.manifest_hash.hex()
        self.root_requested = False  # this root answers every request made before it
        entry = {"step": "post_root", "root_id": root.root_id, "start": root.start, "end": root.end,
                 "time": int(time.time()), "fee": fee, "manifest_hash": mh, **({"joint": joint} if joint > 1 else {})}
        with self.lock:
            self.d.apply(plan.prepared)
            self.s.engine = plan.engine
            self.s.roots[root.root_id] = root
            self.s.engines[root.root_id] = plan.engine
            self.s.posted[root.root_id] = (root.root.hex(), mh)
            self.s.published[mh] = root.root_id
            self.s.log.append(entry)
        return entry

    def _sized_spends(self, parts: Sequence[tuple], op: Optional[OperatorKey] = None) -> Tuple[list, int]:
        """(`_operator_spends`, the fee): FEE_PER_COST for all the bundle costs, the operator's own spend
        included, and never less than the leaves reserve. Its coin is chosen by the fee and the fee
        by its spend, so both are settled together; any coin that covers the real fee will do."""
        leaves = [s for prepared, _ in parts for s in prepared.spends]
        fee = max(1, sum(prepared.fee for prepared, _ in parts))
        for _ in range(4):
            own = self._operator_spends(parts, fee, op)
            need = FEE_PER_COST * self.d.spend_cost(leaves + own)
            if need <= fee:
                break
            fee = need
        else:
            own = self._operator_spends(parts, fee, op)
        return own, fee

    def _operator_spends(self, parts: Sequence[tuple], fee: int, op: Optional[OperatorKey] = None) -> list:
        """The operator's coin spend carrying every message the leaves need from it, and the fee.
        `parts`: (prepared, the singleton coin it spends), one for each distributor in the bundle.
        `fee` is the whole bundle's. A leaf that reserves some of it (delegate_fee) asserts that part
        itself, and consensus adds every RESERVE_FEE up, so the coin leaves all of it but asserts the rest.

        After a rotation the new engine's address starts empty while creators' prepaid post fees
        sit at the old one. With no coin of its own, a coin of another held operator key moves
        whole to the engine's address in this same bundle, and that new coin carries the messages."""
        from ..chain.values import to_program

        clvm = Clvm()
        key = op or self.operator
        op = key.puzzle_hash
        # A node that trails still lists a coin the last root spent: `spent` asks the peers too.
        usable = lambda found: next((c for c in sorted(found, key=lambda c: c.amount)  # noqa: E731
                                     if c.amount >= fee + 1 and not self.chain.spent(c.coin_id())), None)
        coin = usable(self.chain.unspent_at([op]))
        if coin is None:
            others = [k for ph, k in self.operators.items() if ph != op]
            by_ph = {k.puzzle_hash: k for k in others}
            src = usable(self.chain.unspent_at(list(by_ph)) if by_ph else [])
            if src is None:
                raise RuntimeError(f"the operator address holds no coin of at least {fee + 1:,} mojos; fund it")
            clvm.spend_standard_coin(src, by_ph[src.puzzle_hash].public_key,
                                     clvm.delegated_spend([to_program(clvm, [51, op, src.amount, [op]])]))
            coin = Coin(src.coin_id(), op, src.amount)
        conds = []
        for prepared, coin_id in parts:
            for m in prepared.messages:
                if m.sender != op:
                    raise RuntimeError("a leaf asks for a message the operator cannot send")
                conds.append([66, m.mode, m.message] + ([] if m.mode == 16 else [coin_id]))
        conds.append([51, op, coin.amount - fee, [op]])
        reserved = fee - sum(prepared.fee for prepared, _ in parts)
        if reserved > 0:
            conds.append([52, reserved])
        clvm.spend_standard_coin(coin, key.public_key, clvm.delegated_spend([to_program(clvm, c) for c in conds]))
        return list(clvm.coin_spends())

    def _wait_pushed(self, spends, signature, coin_id: bytes, wait: float, poll: float,
                     note: Optional[Callable[[str], None]] = None, repush_every: float = REPUSH_SECONDS,
                     max_repush: int = MAX_REPUSH, settle: float = DOUBLE_SPEND_SETTLE_SECONDS, peers: bool = False) -> int:
        """Wait for a pushed bundle's `coin_id` (the singleton's successor), keeping it in the mempool.

        Owner, 2026-12-18: an 11-claim joint claim waited 15 minutes and more for a block while it
        was in no mempool at all: the node took the push, then the bundle left a mempool full of
        zero-fee spam, and the service waited out 30 minutes holding every distributor it spends.
        Now, once `repush_every` seconds have passed since the last push, a bundle the node says is
        not in its mempool is pushed again, the same signed bundle (nothing to re-sign), at most
        `max_repush` times. The wait ends early, as a RuntimeError the caller cleans up after, when
        the bundle is out of the mempool and a coin it spends was spent by something else, when the
        node refuses it on a re-push (DOUBLE_SPEND aside, below), or when it has dropped out more than `max_repush` times.
        `note` hears each re-push, for the request's status detail.

        Owner, 2026-12-18 (flpcr-mainnet): a bundle leaves the mempool when it lands in a block, and
        the reads can trail that block, so a confirmed bundle was pushed again and the node refused it
        as DOUBLE_SPEND (its own coins, spent by itself). The wait raised, so a root post or claim
        batch that landed was logged as a failure and the next pass resynced as if another builder
        had spent the singleton. A DOUBLE_SPEND on a re-push is no longer an error by itself: the
        wait stops pushing and watches for the successor, which only this bundle's spend creates
        (it is the confirmation, logged as posted or paid as usual). It is another transaction's
        spend when the reads show a coin of the bundle spent and still no successor for
        SPENT_POLLS polls, or when no successor appears within `settle` seconds.

        `peers`: a claim, or a root while the node trails. It is pushed again as it was pushed (NodeChain.push), and two peers showing its
        successor confirm it (NodeChain.landed_at)."""
        bundle_id = SpendBundle(list(spends), signature).hash()
        inputs = [s.coin.coin_id() for s in spends]
        deadline = time.time() + wait
        last_push = time.time()
        repushes = 0
        spent_seen = 0
        last_error = None
        double_spend: Optional[PushRefused] = None  # the re-push's DOUBLE_SPEND refusal, once seen
        double_spend_at = 0.0
        in_mempool = getattr(self.chain, "in_mempool", None)
        landed = getattr(self.chain, "landed", None)
        landed_at = getattr(self.chain, "landed_at", None) if peers else None

        def inputs_spent() -> bool:
            try:
                return any(self.chain.spent(c) for c in inputs)
            except Exception:  # noqa: BLE001
                return False

        while True:
            try:
                at = self.chain.confirmed_at(coin_id)
            except Exception as e:  # noqa: BLE001 -- a read error is not the bundle's
                at, last_error = None, e
            if not at and landed_at is not None:
                at = landed_at(coin_id)
            if at:
                return at  # after a DOUBLE_SPEND too: the successor is this bundle's own
            if time.time() > deadline:
                more = f" (the node's last answer: {last_error})" if last_error is not None else ""
                raise RuntimeError(f"not confirmed within {wait:.0f} s{more}")
            if landed is not None and landed(coin_id):
                # In a block, by two peers' word: nothing to push again and nobody else's spend. The
                # node taking the next push must show it before anything is built on it.
                if note is not None:
                    note("in a block; waiting for the node to show it")
                time.sleep(poll)
                continue
            if double_spend is not None:
                # Nothing more to push: the node holds a coin of it spent. Its own block, or another's.
                if inputs_spent():
                    spent_seen += 1
                    if spent_seen >= SPENT_POLLS:
                        raise RuntimeError("the node refused it when pushed again and a coin it spends was spent "
                                           f"by another transaction: {double_spend}") from double_spend
                elif time.time() - double_spend_at >= settle:
                    raise RuntimeError("it dropped out of the mempool and the node refused it when pushed again, "
                                       f"with no successor within {settle:.0f} s: {double_spend}") from double_spend
            elif in_mempool is not None and time.time() - last_push >= repush_every and in_mempool(bundle_id) is False:
                gone = inputs_spent()
                if gone:
                    # Spent with no successor yet: our own block an indexer has not caught up with,
                    # or another transaction. A few polls tell them apart.
                    spent_seen += 1
                    if spent_seen >= SPENT_POLLS:
                        raise RuntimeError("it left the mempool and a coin it spends was spent by another transaction")
                elif repushes >= max_repush:
                    raise RuntimeError(f"it dropped out of the mempool {repushes + 1} times")
                else:
                    try:
                        self.chain.push(spends, signature, **({"peers": True} if peers else {}))
                    except NodeBusy as e:
                        last_error = e
                    except PushRefused as e:
                        if "DOUBLE_SPEND" not in str(e):
                            raise RuntimeError(f"it dropped out of the mempool and the node refused it when pushed again: {e}") from e
                        double_spend, double_spend_at, last_error, spent_seen = e, time.time(), e, 0
                        if note is not None:
                            note("the node says its coins are spent (DOUBLE_SPEND); waiting to see whether it "
                                 "was its own block")
                    else:
                        repushes += 1
                        if note is not None:
                            note(f"pushed again after it dropped out of the mempool ({repushes}); waiting for a block")
                    last_push = time.time()
            time.sleep(poll)

    def _wait(self, coin_id: bytes, wait: float, poll: float, peers: bool = False, expires: Optional[int] = None) -> int:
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
            if not at and peers and hasattr(self.chain, "landed_at"):  # a claim's coin, as in `_wait_pushed`
                at = self.chain.landed_at(coin_id)
            if at:
                return at
            expiry.check(peak, failed)
            if time.time() > deadline:
                more = f" (the node's last answer: {last_error})" if last_error is not None else ""
                raise RuntimeError(f"not confirmed within {wait:.0f} s{more}")
            time.sleep(poll)

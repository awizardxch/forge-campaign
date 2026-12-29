"""Run the campaign service: python -m flpcr.service.main

Environment (the host's service variables):

    FLPCR_NETWORK        testnet11 | mainnet                          (required)
    FLPCR_LAUNCHER       the primary distributor's launcher id, hex. Its Config and operator are
                         the build pin (flpcr.build_pin) every other distributor this service
                         hosts must match; it must name this host's keys. Unset: template mode.
    Template mode (no FLPCR_LAUNCHER; mainnet, 2026-11-25): the build pin comes from these and
    the production Config defaults, and the first creator's campaign launches the first
    distributor (flpcr.service.launch), found on chain by its hint and hosted. Needs both keys.
    FLPCR_GUARDIAN_ADDRESS the guardian: a multisig whose coin sends veto / rotate / resolve
                         messages (required in template mode)
    FLPCR_ADMIN_ADDRESS  the admin (default: the dev fee address, flpcr.networks)
    VITE_CFMM_POOL_DEV_FEE_ADDRESS_MAINNET  the mainnet dev fee address (flpcr.networks)
    FLPCR_LAUNCHERS      more launcher ids to host, comma-separated (optional): each takes
                         creates only if it passes the build pin, else reads and claims only
    FLPCR_DISCOVER       1 (default): also host every distributor launched for this host (hinted
                         with the build pin's hint on chain) that passes the build pin; 0: off
    FLPCR_RECLAIM_GRACE  blocks (138240 on mainnet: flpcr.build_pin.RECLAIM_GRACE): launch revision 2
                         distributors, with this grace, for every new campaign; revision 1 ones stay
                         hosted and take no new campaigns. Unset: revision 1 (flpcr.service.fleet)
    FLPCR_NFT_CLAIMS     1: launch revision 3 distributors, whose NFT rewards go with the NFT. Needs
                         FLPCR_RECLAIM_GRACE. Never unset it once one is launched: it would not be hosted
    FLPCR_DISCOVER_EVERY loop passes between discovery passes (default 5)
    FLPCR_BOOT_WORKERS   distributors booted at once at a restart and by discovery (default 4; 1:
                         one after another). Each boot is a stream of node reads
    FLPCR_NODE_URL       full node or coinset RPC (default: coinset for the network)
    FLPCR_NODE_RPS       node reads a second, across every distributor and the LP crawl (default 15;
                         0: unpaced). Owner, 2026-12-18: a restart's burst of boots drew HTTP 503s
                         from coinset, and 7 of 8 distributors stayed unlisted for ~10 minutes
    FLPCR_NODE_FAILOVER_URLS  more nodes of the same network, comma-separated https URLs, asked
                         in order when the node does not answer, and sent every push it takes
                         (flpcr.nodes; owner, 2026-11-29: coinset answered 503 for 15 minutes)
    COINSET_API_KEY      coinset's key (Authorization: Bearer cs_<key_id>_<secret>), sent to
                         coinset hosts only; dropped, said once, if coinset refuses it
    FLPCR_PEER_READS_URL, FLPCR_PEER_READS_TOKEN_FILE  the Forge router's full-node peers, asked
                         before the node for coin reads, on a private compose network, and the file
                         the router writes its token to (flpcr.peer_reads). Unset: the node alone.
                         Never used for what a root pays
    FLPCR_PEER_READS     off: the node alone, whatever the two lines above say
    FLPCR_FORGE_API      Forge router for pool -> LP asset ids, and for each CAT reward's terms
                         (/api/campaign-assets: the operator's switch and minimum, the Forge price
                         the $1 floor is set from) (default: the network's router)
    FLPCR_KEY_FILE       the host's own keys (flpcr.service.keys): made on the first start and
                         kept there (mainnet: /app/data/keys/mainnet.json, in the service's
                         volume). Holds the router key and every operator key, so the guardian can
                         rotate the operator. Not with FLPCR_OPERATOR_SK / FLPCR_ROUTER_SK.
    FLPCR_OPERATOR_SK    the operator's synthetic secret key, hex. Unset: the service serves
                         reads and claims but posts no roots.
    FLPCR_ROUTER_SK      the router's synthetic secret key, hex: a second key, separate from the
                         operator's, used only by the create intake to send "c" + id. Unset: the
                         intake quotes but refuses to create.
    FLPCR_ROUTER_RULES   JSON RouterRules (the owner's values): {"min_amount": {asset hex: mojos},
                         "min_per_day": {asset hex: mojos}, "max_live_per_creator": n,
                         "max_live_for_forge": n for the router's admin and dev wallets instead (0: no
                         limit; needs FLPCR_CREATE_GATE=router),
                         "nft_collections": [DID hex, ...], "kinds": ["LP_HOLD", ...],
                         "restricted_kinds": [of those, the ones only the Forge router's admin and
                         dev wallets may create; needs FLPCR_CREATE_GATE=router],
                         "min_claim_window": blocks, "max_start_lead": blocks,
                         "short_claim_divisor": n (a campaign shorter than min_claim_window gets its length
                         over n, but never under the puzzle's floor; 0 or left out: min_claim_window),
                         "post_fee": mojos per root the creator prepays the operator}. A key left out
                         keeps its RouterRules() default: LP_HOLD only, 0.1 XCH or more, a claim
                         window of 7 days or more, a start within 30 days.
    FLPCR_POST_FEE       mojos per root post a create prepays the operator, over FLPCR_ROUTER_RULES'
                         post_fee (default 0.002 XCH). Testnet sets a token amount so test
                         campaigns stay cheap (owner, 2026-11-26); its operator pays the posts.
    FLPCR_MIN_OPERATOR_FEE  the least mojos any create prepays the operator, however short
                         (default 1 XCH, owner 2026-11-28, against spam campaigns).
    FLPCR_LEASE_SECONDS  how long a create quote holds the singleton (default 120)
    FLPCR_CREATE_GATE    router: a creator must pass the Forge router's creation gate (the approved
                         wallets and NFT collections its Operator tab sets for pool deployment);
                         unset or off: anyone may create (owner, 2026-11-25: router while mainnet
                         is tested)
    FLPCR_CREATE_SPELLPOWER  with FLPCR_CREATE_GATE=router, a 🪄⚡️ Spellpower NFT holder may create
                         too, checked on chain by the router at quote and at create (default 1,
                         owner 2026-12-15); 0: the router's list alone
    FLPCR_CREATE_ROLES_ONLY  1, with FLPCR_CREATE_GATE=router: the Forge's admin and dev wallets stand in
                         for that list, so with a Spellpower NFT they are all who may create (owner,
                         2026-12-23). Default: the list
    FLPCR_EVERY          blocks between roots while campaigns run (default 180, ~1 h); with
                         on-demand roots, the shortest stretch a requested root covers
    FLPCR_PREPAY_EVERY   blocks per root a create prepays the operator for (default FLPCR_EVERY).
                         Mainnet posts hourly and prepays at the 8-hour cadence (owner, 2026-11-28)
    FLPCR_CLAIM_ROOT_FEE mojos each claim request pays the operator beside the network fee, toward
                         the roots (default 0)
    FLPCR_ROOT_MARGIN    blocks a root ends behind the tip (default 32, ~10 min): its freshest
                         blocks wait for the next root, past an indexer's lag or a reorg
    FLPCR_ROOTS          "scheduled" (default): one every FLPCR_EVERY blocks, and
                         each campaign's final root; "on-demand": a root when a holder asks
                         (Claim) and when a campaign ends
    FLPCR_LOOP_SECONDS   seconds between operator checks (default 60)
    FLPCR_CACHE_DIR      where the LP crawl cache, the published root manifests and the settled
                         chain reads live (a mounted volume; default ./data). Manifests:
                         <dir>/manifests/<hash>.json, served at GET /api/v1/manifests/<hash>;
                         settled reads: <dir>/settled-<network>.sqlite (flpcr.chain.settled; safe
                         to delete, it refills from the node)
    FLPCR_WATCH          1: also run the watcher (flpcr.service.watcher) as an observer, on its own thread,
                         alerting on a pending root that does not replay, and when no check has
                         finished for 15 minutes (default 0: off)
    FLPCR_WATCH_WEBHOOK  POST each watcher alert here (with FLPCR_WATCH=1); a Discord webhook gets a message
    FLPCR_MANIFESTS      where the watcher reads root manifests: a folder or a URL template, e.g.
                         https://<host>/api/v1/manifests/{hash} (default: this service's own
                         <FLPCR_CACHE_DIR>/manifests)
    FLPCR_ADOPT_ROOTS    posted roots to adopt from their manifests when they do not rebuild
                         (flpcr.service.adopt): `<launcher hex>:<first>-<last>`, comma-separated.
                         Only for roots the owner has found were posted from incomplete data; each
                         manifest must still pass every check the chain allows (default: none)
    FLPCR_ADOPT_MANIFESTS  where an adopted root's manifest is read when it is not in
                         <FLPCR_CACHE_DIR>/manifests: a URL template with {launcher} and {hash}, e.g.
                         https://<host>/flpcr/d/{launcher}/api/v1/manifests/{hash}
    FLPCR_FOLLOW_DIDS    minting DIDs (did:chia:1... or hex, comma-separated) whose NFTs are read from the first
                         mint on, with or without a campaign, and however many there are (flpcr.holders):
                         for a collection too large to be read when its campaign is asked for (default:
                         none). An entry that is no DID is left out, and logged; GET /api/v1/fleet lists
                         the others as `following`
    FLPCR_REGISTRY_DIR   folder holding <network>.json, the distributor registry served at
                         GET /api/v1/distributors (default: the repo's registry/)
    PORT                 HTTP port (default 8080)

Boot resyncs from chain; nothing else is needed on disk (a root's manifest is rebuilt
and written again if its file is missing). Each loop first calls `service.follow()`: a
spend of the singleton by anyone else (dispute, veto, rotation, a deploy script) is
picked up before the operator or the sequencer acts. The guardian and the admin
are multisigs and never live here. The host holds at most two keys: operator and router.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import threading
import time
import traceback
import types
import urllib.request
from typing import Callable

from chia_wallet_sdk import Address, SecretKey, standard_puzzle_hash

from ..build_pin import BuildPin
from ..networks import addresses, decode
from ..registry import pins_fingerprint

from ..chain.nfts import Combined
from ..chain.node_reader import NodeTrails
from ..holders import HolderIndex
from ..listed import EXPLORERS
from ..live_source import LiveLpSource
from ..lp_crawl import node_rpc
from ..model import Kind
from ..proven_reads import CurrentReads
from .chain import NodeChain
from .core import OperatorKey
from .fleet import Fleet
from .keys import from_env as keys_from_env
from .http import serve
from ..nodes import NodeSet
from ..peer_reads import PeerReads
from .intake import forge_mempool_fill, cached, forge_cat_policies, forge_pool_infos, router_create_gate
from ..registry import Registry
from ..chain.settled import SettledStore
from ..router import RouterRules
from .watcher import AlertSink, Watcher, manifest_lookup
from .adopt import Adoptions

NODES = {"mainnet": "https://api.coinset.org", "testnet11": "https://testnet11.api.coinset.org"}
ROUTERS = {"mainnet": "https://api.forge.awizard.dev", "testnet11": "https://testnet-api.forge.awizard.dev"}


# A crawl refresh begun this recently already holds every block a root or a preview may cover (both
# end root_margin blocks, minutes, behind the tip), so a plain call within it reads nothing again.
# Owner, 2026-12-18: every distributor refreshed the same LP asset in turn on each pass of the fleet
# loop, a burst of the same heavy reads coinset answered with HTTP 503.
CRAWL_FRESH_SECONDS = 60.0


def cat_issuance_hints(api: str):
    """asset id -> the coin the Forge router says issued it (/api/pool-activity's supply), or None.
    Only where to start looking: flpcr.cat_crawl proves the issuance itself."""
    def hint(asset: bytes):
        try:
            req = urllib.request.Request(f"{api.rstrip('/')}/api/pool-activity", headers={"User-Agent": "flpcr-service/1.0"})
            with urllib.request.urlopen(req, timeout=60) as r:
                row = (json.loads(r.read()).get("supply") or {}).get(asset.hex()) or {}
            coin = bytes.fromhex(str(row.get("issuance_coin") or "").removeprefix("0x"))
            return coin if len(coin) == 32 else None
        except Exception:  # noqa: BLE001 -- no hint: the crawl looks for itself
            return None
    return hint


def follow_from_env(text: str) -> list:
    """FLPCR_FOLLOW_DIDS. A wrong entry is said and left out: it must not keep the service, and every payout, down."""
    dids = []
    for entry in filter(None, (x.strip() for x in text.split(","))):
        try:
            if entry.startswith("did:chia:"):
                did = bytes(Address.decode(entry).puzzle_hash)
            else:
                did = bytes.fromhex(entry.removeprefix("0x"))
            if len(did) != 32:
                raise ValueError("not 32 bytes")
        except Exception as e:  # noqa: BLE001 -- the SDK raises its own error types
            print(f"flpcr-service: FLPCR_FOLLOW_DIDS: {entry!r} is not a DID and is not followed ({e})", file=sys.stderr, flush=True)
            continue
        dids.append(did)
    return list(dict.fromkeys(dids))


def live_source_factory(network: str, node: str, api: str, cache_dir: pathlib.Path,
                        fresh_seconds: float = CRAWL_FRESH_SECONDS, root_margin: int = 32, follow=()):
    """source_for(campaigns): every LP holder of the LP campaigns' pools, crawled from chain,
    and every holder of the CAT and NFT campaigns' targets (flpcr.holders; a col1 collection's DID
    and metadata id come from the campaign's own params, committed on chain).
    `source_for.check(campaign)` raises until a new campaign's holders can all be read, or one NFT of the
    collection it names is proved (flpcr.listed).

    Every coin record is proved to be as new as the node's height (flpcr.proven_reads). A CAT's or
    collection's holders are not read at all from records that trail. An LP crawl goes on, for the live
    view and a boot, and `source_for.proven(campaigns)` is the block it is known to hold everything up to:
    a root that ends later is not posted (CampaignService.plan_post)."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    index = HolderIndex(CurrentReads(node_rpc(node), root_margin), cache_dir / f"holders-{network}", root_margin, cat_issuance_hints(api),
                        explorer=EXPLORERS.get(network), follow=follow)
    index.start()
    lp = LiveLpSource.connect(api, node, cache_dir / f"lp-crawl-{network}.json")
    lp.rpc = lp_reads = CurrentReads(node_rpc(node), root_margin, strict=False)
    lock = threading.Lock()
    refreshed: dict = {}  # LP asset -> when its last crawl refresh began (time.time())
    proved: dict = {}  # LP asset -> the block that refresh is known to hold everything up to, or None

    def source(campaigns, since=None):
        with lock:
            pools = [c.target for c in campaigns if c.kind == Kind.LP_HOLD]
            if pools:
                assets = list(dict.fromkeys(lp.lp_asset(t) for t in pools))
                if since is None:  # a plain call: a refresh begun in the last `fresh_seconds` will do
                    since = time.time() - fresh_seconds
                stale = [a for a in assets if refreshed.get(a, 0.0) < since]
                if stale:
                    with lp.lock:  # `lp_reads` proves one round at a time: a fee walk reads through it too
                        began = time.time()  # before the reads: the crawl holds at least what the chain held then
                        lp_reads.begin()
                        lp.refresh(stale)
                        for a in stale:
                            refreshed[a], proved[a] = began, lp_reads.through
            collections = {c.holders_key: (c.params.collection, c.params.traits) for c in campaigns
                           if c.kind == Kind.NFT_HOLD and c.params.collection}
            def named(key, before, counted):
                collection, traits = collections.get(key, (None, ()))
                return collection, before, counted, traits
            cats = [c.target for c in campaigns if c.kind == Kind.CAT_HOLD]
            nfts = types.SimpleNamespace(
                nft_events=lambda target, before, counted=None: index.nft_events(target, *named(target, before, counted)),
                nft_spans=lambda target, before, counted=None: index.nft_spans(target, *named(target, before, counted)),
                nft_files=lambda target, before, prior, given: (index.nft_files(collections[target][0], before, prior, given, collections[target][1])
                                                               if target in collections else None))
            starts = {a: min(c.start for c in campaigns if c.kind == Kind.CAT_HOLD and c.target == a) for a in cats}
            return Combined(lp, nfts, cats, lambda asset, before: index.cat_events(asset, before, starts[asset]))

    def source_for(campaigns):
        return source(campaigns)

    def proven(campaigns):
        """The block every LP crawl of `campaigns` is known to hold everything up to; -1 when one is not
        known to, None when no LP is rewarded."""
        with lock:
            through = [proved.get(lp.lp_asset(c.target)) for c in campaigns if c.kind == Kind.LP_HOLD]
        return min((-1 if t is None else t for t in through), default=None)

    source_for.proven = proven

    # A boot reruns every posted root (CampaignService.boot): one crawl refresh begun after its resync
    # covers every one of them, so the reruns skip a refresh begun since then. Before this, each of a
    # mainnet distributor's hundreds of hourly roots refreshed the crawl and rewrote the cache file
    # first: about 0.6 s a root, most of a boot (2026-12-18).
    source_for.replay = lambda campaigns, since: source(campaigns, since)
    source_for.check = index.check
    source_for.undecided_files = index.undecided_files
    source_for.index = index
    return source_for


def adoptions_from_env(env, manifests_dir: pathlib.Path) -> Adoptions:
    """FLPCR_ADOPT_ROOTS, with its manifests read from the service's own folder, then from
    FLPCR_ADOPT_MANIFESTS ({launcher} and {hash} filled in) if set."""
    lookups = [lambda lid: manifest_lookup(str(manifests_dir))]
    remote = env.get("FLPCR_ADOPT_MANIFESTS", "").strip()
    if remote:
        if not remote.startswith("https://") or "{hash}" not in remote:
            raise ValueError("FLPCR_ADOPT_MANIFESTS is an https URL template with {hash} (and {launcher})")
        lookups.append(lambda lid: manifest_lookup(remote.replace("{launcher}", lid.hex())))
    return Adoptions.parse(env.get("FLPCR_ADOPT_ROOTS", ""), lookups)


def rules_from_env(text: str, post_fee: str = "", min_operator_fee: str = "") -> RouterRules:
    raw = json.loads(text) if text.strip() else {}
    if post_fee.strip():  # FLPCR_POST_FEE and FLPCR_MIN_OPERATOR_FEE: rules an env line sets on its own
        raw["post_fee"] = int(post_fee)
    if min_operator_fee.strip():
        raw["min_operator_fee"] = int(min_operator_fee)
    per_asset = lambda m: {bytes.fromhex(k.removeprefix("0x")): int(v) for k, v in (m or {}).items()}  # noqa: E731
    given = {}  # only what the owner set; everything else keeps its default
    if "min_amount" in raw:
        given["min_amount"] = per_asset(raw["min_amount"])
    if "min_per_day" in raw:
        given["min_per_day"] = per_asset(raw["min_per_day"])
    if "max_live_per_creator" in raw:
        given["max_live_per_creator"] = int(raw["max_live_per_creator"])
    if raw.get("max_live_for_forge") is not None:  # the Forge's admin and dev wallets; 0: no limit
        given["max_live_for_forge"] = int(raw["max_live_for_forge"])
    if "nft_collections" in raw:
        given["nft_collections"] = frozenset(bytes.fromhex(x.removeprefix("0x")) for x in raw["nft_collections"] or [])
    if "kinds" in raw:
        given["kinds"] = frozenset(Kind[str(k).upper()] for k in raw["kinds"])
    if "restricted_kinds" in raw:  # only the Forge's admin and dev wallets create these
        given["restricted_kinds"] = frozenset(Kind[str(k).upper()] for k in raw["restricted_kinds"])
    if "min_claim_window" in raw:
        given["min_claim_window"] = int(raw["min_claim_window"])
    if "short_claim_divisor" in raw:
        given["short_claim_divisor"] = int(raw["short_claim_divisor"])
    if "max_start_lead" in raw:
        given["max_start_lead"] = int(raw["max_start_lead"])
    if "post_fee" in raw:
        given["post_fee"] = int(raw["post_fee"])
        if given["post_fee"] < 0:
            raise ValueError("post_fee cannot be negative")
    if "min_operator_fee" in raw:
        given["min_operator_fee"] = int(raw["min_operator_fee"])
        if given["min_operator_fee"] < 0:
            raise ValueError("min_operator_fee cannot be negative")
    return RouterRules(**given)


def template_from_env(network: str, env, operator, router_sk, operators=()) -> BuildPin:
    """Template mode's build pin: the guardian (FLPCR_GUARDIAN_ADDRESS), the admin and dev fee
    address (flpcr.networks), this host's operator and router keys, production Config defaults."""
    if operator is None or router_sk is None:
        raise ValueError("needs FLPCR_OPERATOR_SK and FLPCR_ROUTER_SK: the build pin names both keys")
    guardian = env.get("FLPCR_GUARDIAN_ADDRESS", "").strip()
    if not guardian:
        raise ValueError("needs FLPCR_GUARDIAN_ADDRESS (a multisig)")
    roles = addresses(network, env)
    from ..build_pin import MAINNET_TEMPLATE  # a 1-hour dispute window on mainnet
    return BuildPin.template(network, operator_ph=operator.puzzle_hash,
                             router_ph=standard_puzzle_hash(router_sk.public_key()),
                             guardian_ph=decode(guardian, network), admin_ph=roles.admin_ph,
                             dev_fee_ph=roles.dev_fee_ph, pins=pins_fingerprint(),
                             operators=[k.puzzle_hash for k in operators],
                             **(MAINNET_TEMPLATE if network == "mainnet" else {}))


def watcher_factory(primary, make):
    """fleet.watcher_factory: a watcher for every hosted distributor, in both modes. A named primary
    keeps the one it has (`primary`), so no distributor is checked, or alerted on, twice."""
    return lambda lid: primary if primary is not None and lid == primary.launcher_id else make(lid)


def every_watcher(primary, hosted) -> list:
    """The primary's watcher, there before the primary is hosted, and each hosted distributor's, once each."""
    found = [w for w in [primary, *(h.watcher for h in hosted)] if w is not None]
    return list({id(w): w for w in found}.values())


def watch_all(watchers, sink) -> None:
    """One watcher pass over every distributor. One that cannot be checked never keeps the others
    from it: a wrong root on them would go unseen."""
    for w in watchers:
        try:
            sink(w.check())
        except NodeTrails as e:  # its holders are not read yet
            print(f"flpcr-service: {w.launcher_id.hex()[:12]}… not checked this pass: {e}", flush=True)
        except Exception:  # noqa: BLE001
            print(f"flpcr-service: the watcher failed on {w.launcher_id.hex()[:12]}…", flush=True)
            traceback.print_exc()


def alert_overdue(watchers, sink) -> None:
    """Alerts on each distributor no check has finished on for too long (`Watcher.overdue`)."""
    found = []
    for w in watchers:
        try:
            w.start()
            late = w.overdue()
            if late is not None:
                found.append(late)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
    if len(found) > 1 and hasattr(sink, "together"):  # one cause, most likely: one message
        sink.together(found)
        return
    for late in found:
        sink(late)


def keep_doing(name: str, what: Callable[[], None], every: float) -> threading.Thread:
    """`what` on a thread of its own, `every` seconds apart. Nothing it raises ends it, a panic in the
    chain library included (a BaseException): a watcher that stopped quietly would look like a healthy one."""
    def loop():
        while True:
            try:
                what()
            except BaseException:  # noqa: BLE001
                traceback.print_exc()
            time.sleep(every)

    thread = threading.Thread(target=loop, name=name, daemon=True)
    thread.start()
    return thread


def start_watching(watchers: Callable[[], list], sink, every: float) -> None:
    """The checks, and the alert for when they stop, each on its own thread. Checks used to follow the
    fleet's pass, which waits for each root it posts: six roots due close together on a full mempool
    held them past UNCHECKED_AFTER, and every distributor raised an alert (owner, 2026-12-28)."""
    keep_doing("watch", lambda: watch_all(watchers(), sink), every)
    keep_doing("watch-overdue", lambda: alert_overdue(watchers(), sink), 60)


def main() -> int:
    env = os.environ
    network = env.get("FLPCR_NETWORK", "").strip()
    launcher = env.get("FLPCR_LAUNCHER", "").strip().removeprefix("0x")
    if network not in NODES or len(launcher) not in (0, 64):
        print("set FLPCR_NETWORK (testnet11|mainnet), and FLPCR_LAUNCHER (64 hex) or the template "
              "mode's FLPCR_GUARDIAN_ADDRESS", file=sys.stderr)
        return 2
    node = NodeSet.from_env(env, env.get("FLPCR_NODE_URL", "").strip() or NODES[network])
    api = env.get("FLPCR_FORGE_API", "").strip() or ROUTERS[network]
    try:
        ring = keys_from_env(env, network)
    except (ValueError, OSError) as e:
        print(f"keys: {e}", file=sys.stderr)
        return 2
    sk_hex = env.get("FLPCR_OPERATOR_SK", "").strip().removeprefix("0x")
    operator = ring.operator if ring else (OperatorKey(SecretKey.from_bytes(bytes.fromhex(sk_hex))) if sk_hex else None)
    operators = ring.all_operators if ring else []
    every = int(env.get("FLPCR_EVERY", "180"))
    loop_seconds = int(env.get("FLPCR_LOOP_SECONDS", "60"))
    cache = pathlib.Path(env.get("FLPCR_CACHE_DIR", "data"))
    port = int(env.get("PORT", "8080"))

    # Settled chain reads kept across restarts (flpcr.chain.settled; owner, 2026-12-18).
    settled = SettledStore(cache / f"settled-{network}.sqlite")
    peers = PeerReads.from_env(env)
    chain = NodeChain(node, settled, peers)
    print(f"flpcr-service: node reads {f'paced at {node.rate:g}/s' if node.rate else 'unpaced'}; "
          f"settled reads on disk: {settled.counts()['states']} coins; "
          f"the router's peers {'are asked first for coin reads' if peers else 'are not asked'}", flush=True)
    source_for = live_source_factory(network, node, api, cache, root_margin=int(env.get("FLPCR_ROOT_MARGIN", "32")),
                                     follow=follow_from_env(env.get("FLPCR_FOLLOW_DIDS", "")))
    manifests_dir = cache / "manifests"
    router_hex = env.get("FLPCR_ROUTER_SK", "").strip().removeprefix("0x")
    router_sk = ring.router if ring else (SecretKey.from_bytes(bytes.fromhex(router_hex)) if router_hex else None)
    more = [bytes.fromhex(x.strip().removeprefix("0x")) for x in env.get("FLPCR_LAUNCHERS", "").split(",")
            if len(x.strip().removeprefix("0x")) == 64]
    template = None
    if not launcher:
        try:
            template = template_from_env(network, env, operator, router_sk, operators)
        except ValueError as e:
            print(f"template mode: {e}", file=sys.stderr)
            return 2
    try:
        adoptions = adoptions_from_env(env, manifests_dir)
    except ValueError as e:
        print(f"adoptions: {e}", file=sys.stderr)
        return 2
    fleet = Fleet(chain, network, bytes.fromhex(launcher) if launcher else None, source_for, operator=operator,
                  operators=operators, router_sk=router_sk, template=template,
                  rules=rules_from_env(env.get("FLPCR_ROUTER_RULES", ""), env.get("FLPCR_POST_FEE", ""),
                                       env.get("FLPCR_MIN_OPERATOR_FEE", "")), pools=cached(lambda: forge_pool_infos(api)),
                  cat_policies=cached(lambda: forge_cat_policies(api), 120), every=every, manifests_dir=manifests_dir,
                  mempool_fill=cached(lambda: forge_mempool_fill(api), 20),
                  on_demand=env.get("FLPCR_ROOTS", "scheduled").strip() == "on-demand",
                  root_margin=int(env.get("FLPCR_ROOT_MARGIN", "32")),
                  prepay_every=int(env["FLPCR_PREPAY_EVERY"]) if env.get("FLPCR_PREPAY_EVERY", "").strip() else None,
                  claim_root_fee=int(env.get("FLPCR_CLAIM_ROOT_FEE", "0") or 0),
                  registry=Registry.load(network, env.get("FLPCR_REGISTRY_DIR", "").strip() or None),
                  configured=more, discover=env.get("FLPCR_DISCOVER", "1").strip() != "0",
                  create_gate=router_create_gate(api, network, spellpower=env.get("FLPCR_CREATE_SPELLPOWER", "1").strip() != "0",
                                                 roles_only=env.get("FLPCR_CREATE_ROLES_ONLY", "").strip() == "1") if env.get("FLPCR_CREATE_GATE", "").strip() == "router" else None,
                  lease_seconds=float(env.get("FLPCR_LEASE_SECONDS", "120")),
                  boot_workers=max(1, int(env.get("FLPCR_BOOT_WORKERS", "4") or 4)), adoptions=adoptions,
                  nft_claims=env.get("FLPCR_NFT_CLAIMS", "").strip() == "1",
                  reclaim_grace=int(env["FLPCR_RECLAIM_GRACE"]) if env.get("FLPCR_RECLAIM_GRACE", "").strip() else None)
    discover_every = max(1, int(env.get("FLPCR_DISCOVER_EVERY", "5")))
    watcher = sink = None
    if env.get("FLPCR_WATCH", "0").strip() == "1":  # an observer: the service holds no guardian key or bond
        manifests = manifest_lookup(env.get("FLPCR_MANIFESTS", "").strip() or str(manifests_dir))
        sink = AlertSink(env.get("FLPCR_WATCH_WEBHOOK", "").strip() or None)
        make = lambda lid: Watcher(chain, lid, source_for, network=network, manifests=manifests, adoptions=adoptions)  # noqa: E731
        if launcher:  # made before the boot, so a boot that never finishes is overdue too
            watcher = make(bytes.fromhex(launcher))
        fleet.watcher_factory = watcher_factory(watcher, make)
    server = serve(None, port, None, None, watcher, fleet=fleet)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    where = f"primary distributor {launcher[:12]}…" if launcher else f"template mode (hint {template.hint.hex()[:12]}…)"
    print(f"flpcr-service: {network} {where}, node {node.describe()}, port {port}, "
          f"operator {'set (' + operator.puzzle_hash.hex()[:12] + '…)' if operator else 'not set: reads and claims only'}, "
          f"router key {'set' if router_sk else 'not set: quotes only'}, discovery {'on' if fleet.discover else 'off'}",
          flush=True)

    while not fleet.booted:  # boot: retried until the chain answers
        try:
            fleet.boot()
            for h in fleet.hosted.values():
                st = h.service.s
                print(f"hosting {h.launcher_id.hex()[:12]}… ({'XCH' if h.asset == bytes(32) else h.asset.hex()[:12] + '…'}): "
                      f"{st.resynced.generations} generations, {len(st.campaigns)} campaigns"
                      + ("" if h.build_pinned else f"; no creates ({h.why_not})"), flush=True)
            for lid, why in fleet.rejected.items():
                print(f"refused {lid.hex()[:12]}…: {why}", flush=True)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            time.sleep(30)

    def watchers():
        return every_watcher(watcher, list(fleet.hosted.values()))

    if sink is not None:
        start_watching(watchers, sink, loop_seconds)
    passes = 0
    while True:
        passes += 1
        try:
            fleet.step(discover=passes % discover_every == 0, log=lambda m: print(m, flush=True))
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        time.sleep(loop_seconds)


if __name__ == "__main__":
    raise SystemExit(main())

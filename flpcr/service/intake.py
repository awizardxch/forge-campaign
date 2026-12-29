"""The create intake: a creator's campaign, quoted, checked and co-signed by our router.

A create needs two parties on chain (CLAUDE.md, FLPCR-07): our router's coin sends
"c" + id and the creator's own coin sends "k" + id, both mode 23 to the singleton's
*current* coin. The creator's spend therefore names one generation, and the intake
asks the service's other writers to wait for it, for a bounded time
(`flpcr.service.lease`). No puzzle change.

    quote(body)   -> the campaign id, fee, budget, daily emission, reclaim height, the
                     singleton coin to message, the exact conditions the creator's spend
                     must carry, and a lease on the singleton (LEASE_SECONDS).
    create(body)  -> checks the creator's signed bundle (message, deposit, network fee,
                     signature, unspent coins), adds the router's spend and the
                     singleton's, pushes, waits, applies.

The creator pays the network fee: their XCH spends RESERVE_FEE at least the quote's
`network_fee` (owner, 2026-11-10: "the person creating the campaign should be paying
the coin per create"). The router's coin only carries "c" + id and recreates itself at
the same amount, so one small coin at the router address serves every create.

Quote request (JSON):

    {"creator": "txch1..." | hex puzzle hash,
     "amount": mojos of the reward asset, the 3% fee included,
     "days": whole days | "length": blocks | "end": height,   (one of them)
     "start": height (optional; default the earliest, quote height + 32),
     "kind": "LP_HOLD" | "NFT_HOLD" | "CAT_HOLD",
     "target": pool launcher id | DID ("did:chia:1..." or hex) | "col1..." | CAT asset id,
     "collection": {"did": "did:chia:1..." | hex, "id": metadata collection id}, (NFT_HOLD by col1)
     "traits": {trait: [value, ...]}, (with a collection: only its NFTs with them; flpcr.nft_traits)
     "per_nft": true | false (optional; NFT_HOLD: rewards go with the NFT, claimed by whoever holds it. The
                distributor decides: one that can pay NFTs always does, an earlier one never. Naming
                the other is refused, so a page can insist on what it told the creator),
     "claim_window": blocks (optional; default the router's RouterRules.min_claim_window, 48 h;
                     at most RouterRules.max_claim_window, 30 days),
     "excluded": [address, ...] (at most 16),
     "reward_asset": hex (optional; must be the distributor's),
     "nonce": int (optional)}

Create request: {"quote": quote id, "spend_bundle": {"coin_spends": [...], "aggregated_signature": hex}}.

`quote` calls `CampaignService.follow()` first, so it names the singleton coin the chain
holds; `create` checks that coin is still unspent (someone else's spend makes the creator's
message stale: 409, re-quote) before the router co-signs.

The router key (FLPCR_ROUTER_SK) is a second key, separate from the operator's. Without
it the intake still quotes, and refuses to create.
"""

from __future__ import annotations

import json
import secrets
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable, Dict, FrozenSet, List, Optional, Tuple

from chia_wallet_sdk import (
    Address, Cat, CatInfo, CatSpend, Clvm, Coin, CoinSpend, LineageProof, PublicKey, SecretKey, Signature, Spend, standard_puzzle_hash,
)

from ..chain.driver import HEIGHT_WINDOW
from ..chain.nfts import collection_id
from ..nft_traits import canonical, to_json as traits_json
from ..chain.node_reader import NodeTrails
from ..chain.signer import ADDITIONAL_DATA, AGG_SIG_ME, AGG_SIG_UNSAFE, MAX_COST, KeySigner
from ..chain.values import to_bytes, to_int, to_list, to_program
from ..engine import EngineState
from ..model import BLOCKS_PER_DAY, MAX_EXCLUDED, Campaign, Kind, Params
from ..router import CAT_FLOOR_USD, XCH, CatPolicy, ForgeRegistry, NotRoutable, RouterRules, check_campaign, operator_fee
from .chain import PushRefused
from .core import FEE_PER_COST, MIN_FEE
from .http import puzzle_hash_of
from .lease import LEASE_SECONDS, LeaseBusy, SingletonLease
from .sequencer import _bundle

MIN_PROTOCOL = 17  # Forge V16: the oldest pool the registry prices reward CATs from (2026-11-09)
# The only revision a new LP campaign may target (owner, 2026-11-25: "we only need v20 pools for
# campaigns"). Campaigns created earlier on V16-V18 pools still score: the fee reader keeps them.
CAMPAIGN_PROTOCOL = 21  # Forge V20
MODE_CREATE = 23
# The create spend names the quote's height `h`; the leaf accepts it while the block
# that includes it is fewer than HEIGHT_WINDOW blocks later. Leave a margin.
H_MARGIN = 6


class Requote(ValueError):
    """The quote can no longer be honoured: its lease lapsed or the singleton moved."""


class Moved(Requote):
    """This distributor takes no new campaigns: `distributor` is the reward asset's canonical one
    (flpcr.build_pin: the first launch to confirm). Quote there instead."""

    def __init__(self, message: str, distributor: bytes):
        super().__init__(message)
        self.distributor = distributor


@dataclass(frozen=True)
class PoolInfo:
    assets: FrozenSet[bytes]  # bytes(32) for XCH
    protocol: int  # Forge's poolVersion: 17 = V16, 18 = V17, 19 = V18, 20 = V19, 21 = V20


def forge_pool_infos(api: str) -> Dict[bytes, PoolInfo]:
    """pool launcher id -> PoolInfo, from a Forge responder's /api/pools."""
    req = urllib.request.Request(f"{api.rstrip('/')}/api/pools", headers={"User-Agent": "flpcr-intake/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.loads(r.read())
    out = {}
    for entry in data.get("pools", []):
        pool = entry.get("pool") or {}
        if not pool.get("launcherCoinId"):
            continue
        assets = frozenset(bytes.fromhex(str(a).removeprefix("0x")) for a in pool.get("assetIds") or [])
        out[bytes.fromhex(pool["launcherCoinId"].removeprefix("0x"))] = PoolInfo(assets, int(pool.get("poolVersion") or 0))
    return out


def forge_cat_policies(api: str) -> Dict[bytes, CatPolicy]:
    """CAT asset id -> CatPolicy, from a Forge responder's /api/campaign-assets: the operator's
    switch and minimum per CAT, and its Forge price in USD (the Markets page's chained price)."""
    req = urllib.request.Request(f"{api.rstrip('/')}/api/campaign-assets", headers={"User-Agent": "flpcr-intake/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.loads(r.read())
    out = {}
    for row in data.get("assets") or []:
        try:
            asset = bytes.fromhex(str(row.get("asset_id") or "").removeprefix("0x"))
        except ValueError:
            continue
        if len(asset) != 32 or asset == XCH:
            continue
        override = row.get("min_amount_override")
        out[asset] = CatPolicy(enabled=row.get("enabled") is not False,
                               min_amount=int(override) if override is not None and str(override).isdigit() else None,
                               price_usd=row.get("price_usd"), decimals=int(row.get("decimals") or 3))
    return out


def forge_mempool_fill(api: str) -> Optional[float]:
    """The mempool's fill, 0..1, from a Forge responder's /api/mempool (None: no reading)."""
    req = urllib.request.Request(f"{api.rstrip('/')}/api/mempool", headers={"User-Agent": "flpcr-intake/1.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        fill = json.loads(r.read()).get("fill")
    return float(fill) if isinstance(fill, (int, float)) else None


def cached(fetch: Callable[[], Dict], seconds: float = 300) -> Callable[[], Dict]:
    memo = {"at": 0.0, "value": None}

    def get():
        if memo["value"] is None or time.time() - memo["at"] > seconds:
            memo["value"], memo["at"] = fetch(), time.time()
        return memo["value"]

    return get


@dataclass
class Quote:
    id: str
    campaign: Campaign
    h: int  # the height the create spend names
    coin_id: bytes  # the singleton coin the creator's message names
    expires_at: float
    status: str = "quoted"  # quoted | pushed | created | failed
    detail: Optional[str] = None
    height: Optional[int] = None
    network_fee: int = 0  # what the creator's spends must RESERVE_FEE, estimated at quote time
    operator_ph: bytes = b""  # where the creator prepays the operator's root posts
    operator_fee: int = 0  # how much (flpcr.router.operator_fee); 0: nothing to prepay
    # The wallet's connect-time proof the quote came with (gate_proof_of): the creation gate asks
    # the router with it again when the signed create arrives, so an NFT sold meanwhile is refused.
    gate_proof: Optional[dict] = None


class RouterCoins:
    """Which router coins carry a pushed create that has not confirmed yet. One router coin serves
    every create, but a coin can sit in only one bundle per block: two creates in one block (two
    distributors, or a launch beside a create) each need their own coin. Shared by every intake
    of a fleet; the host keeps as many router coins as creates it wants in one block."""

    def __init__(self):
        self.busy: set = set()
        self.lock = threading.Lock()

    def take(self, coins: List[Coin]) -> Coin:
        with self.lock:
            for coin in coins:
                if coin.coin_id() not in self.busy:
                    self.busy.add(coin.coin_id())
                    return coin
        raise LeaseBusy("every router coin is carrying a create waiting to confirm; retry shortly", 20)

    def release(self, coin: Optional[Coin]) -> None:
        if coin is not None:
            with self.lock:
                self.busy.discard(coin.coin_id())


def _hex(v) -> bytes:
    return bytes.fromhex(str(v).strip().removeprefix("0x"))


def _id_of(text: str) -> bytes:
    """A 32-byte id: hex, or a bech32m address (did:chia:1..., col1..., xch1...)."""
    text = str(text).strip()
    if text.startswith(("did:chia:", "col1", "xch1", "txch1", "nft1")):
        return Address.decode(text).puzzle_hash
    raw = _hex(text)
    if len(raw) != 32:
        raise ValueError(f"{text[:20]}… is not a 32-byte id")
    return raw


def _int(body: dict, key: str, default=None) -> Optional[int]:
    v = body.get(key, default)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, str)) or not str(v).isdigit():
        raise ValueError(f"{key} must be a non-negative whole number")
    return int(v)


FORGE_ROLES = ("admin", "dev")  # the router's roles (api/_adminSession.js rolesFor)


MAX_XCH_COINS = 200  # the most XCH coins, and coins of the reward CAT, the create page spends
MAX_CAT_COINS = 10


def coin_counts(body: dict) -> Tuple[int, int]:
    """How many XCH coins, and coins of the reward CAT, the creator says its spends hold
    (`xch_coins`, `cat_coins`; one each when it does not say). They only size the network fee, and
    the create measures the bundle itself, so a wrong count costs the creator a refusal at most."""
    out = []
    for name, most in (("xch_coins", MAX_XCH_COINS), ("cat_coins", MAX_CAT_COINS)):
        n = body.get(name)
        if n is None:
            n = 1
        if isinstance(n, bool) or not isinstance(n, int) or not 0 <= n <= most:
            raise ValueError(f"{name} is a whole number from 0 to {most}")
        out.append(max(1, n))
    return out[0], out[1]


def extra_coins_cost(d, xch: int, cats: int) -> int:
    """What `xch` more XCH coins and `cats` more coins of the reward CAT add to a bundle, each a
    standard spend with no conditions (it joins whole, as the create page spends it)."""
    pk = CampaignIntake._STAND_IN.public_key()
    ph = standard_puzzle_hash(pk)
    amount = 2**62  # as long as an amount gets, so the count never comes out short
    clvm = Clvm()
    cost = 0
    if xch > 0:
        clvm.spend_standard_coin(Coin(bytes([1]) * 32, ph, amount), pk, clvm.delegated_spend([]))
        cost += xch * d.spend_cost(list(clvm.coin_spends()))
    if cats > 0 and d.is_cat:
        info = CatInfo(d.cfg.reward_asset, None, ph)
        parent = Coin(bytes([1]) * 32, info.puzzle_hash(), amount)
        cat = Cat(Coin(parent.coin_id(), info.puzzle_hash(), amount), LineageProof(parent.parent_coin_info, ph, amount), info)
        clvm = Clvm()
        clvm.spend_cats([CatSpend(cat, clvm.standard_spend(pk, clvm.delegated_spend([])))])
        cost += cats * d.spend_cost(list(clvm.coin_spends()))
    return cost


def _run(puzzle, solution) -> List[list]:
    out = []
    for cond in to_list(puzzle.run(solution, MAX_COST, False).value):
        items = to_list(cond) if cond.is_pair() else []
        if items and items[0].is_atom():
            out.append(items)
    return out


def check_creator_spends(intake: "CampaignIntake", parts: List[Tuple["Quote", Clvm]], operator_ph: bytes, operator_fee: int,
                         spends: List[CoinSpend], sig: Signature
                         ) -> Tuple[List[CoinSpend], List[List[CatSpend]], List[int], int]:
    """The creator's signed spends against the campaigns they pay for: one for a create, several for
    a group (flpcr.service.group), each paying another reward asset, all by one creator. `parts`:
    each campaign's quote, and the allocator its distributor's CAT ring is built in. The spends must
    send exactly one consent per campaign, deposit exactly what each asks, and pay the operator
    `operator_fee` once. `intake` reads the chain and the creation gate.

    Returns (the XCH spends, each part's CAT spends, mojos left for each part, mojos they
    RESERVE_FEE); raises on any fault."""
    svc = intake.service
    clvm = Clvm()
    if not spends:
        raise ValueError("the spend bundle has no coin spends")
    creator = parts[0][0].campaign.creator
    by_asset = {q.campaign.reward_asset: i for i, (q, _) in enumerate(parts)}
    if len(by_asset) != len(parts) or any(q.campaign.creator != creator for q, _ in parts):
        raise ValueError("one bundle creates campaigns of one creator, each paying another reward asset")
    has_cat = any(asset != XCH for asset in by_asset)
    try:  # the gate may have changed since the quote, and the NFT that opened it may have moved
        for kind in {q.campaign.kind for q, _ in parts}:
            intake.check_creator(creator, parts[0][0].gate_proof, kind)
    except NotRoutable as e:
        raise ValueError(f"not routable: {e}") from e
    xch: List[CoinSpend] = []
    cats: List[List[CatSpend]] = [[] for _ in parts]
    cat_in, cat_out = [0] * len(parts), [0] * len(parts)
    messages, agg = [], []
    inputs = outputs = reserved = paid = 0
    for s in spends:
        puzzle, solution = clvm.deserialize(s.puzzle_reveal), clvm.deserialize(s.solution)
        if puzzle.tree_hash() != s.coin.puzzle_hash:
            raise ValueError(f"coin {s.coin.coin_id().hex()[:12]}…: the puzzle reveal is not its puzzle")
        parsed = puzzle.puzzle().parse_cat(s.coin, solution)
        if parsed is not None:
            if not has_cat:
                raise ValueError("this distributor pays XCH: the deposit is XCH, not a CAT spend")
            i = by_asset.get(parsed.cat.info.asset_id)
            if i is None:
                raise ValueError("a CAT spend of another asset than the reward")
            conds = _run(parsed.p2_puzzle.program, parsed.p2_solution)
            dc = parts[i][1]  # the driver's allocator: the ring is built there
            cats[i].append(CatSpend(parsed.cat, Spend(dc.deserialize(parsed.p2_puzzle.program.serialize()),
                                                      dc.deserialize(parsed.p2_solution.serialize()))))
            cat_in[i] += s.coin.amount
            for it in conds:
                if to_int(it[0]) == 51:
                    amt = to_int(it[2])
                    if amt < 0:
                        raise ValueError("a CAT spend may not melt")
                    cat_out[i] += amt
                elif to_int(it[0]) == 52:
                    raise ValueError("a CAT spend cannot reserve a fee; pay it from XCH")
        else:
            conds = _run(puzzle, solution)
            xch.append(s)
            inputs += s.coin.amount
            for it in conds:
                op = to_int(it[0])
                if op == 51:
                    outputs += to_int(it[2])
                    if operator_fee and to_bytes(it[1]) == operator_ph:
                        paid += to_int(it[2])
                elif op == 52:
                    reserved += to_int(it[1])
        for it in conds:
            op = to_int(it[0])
            if op == 66:
                messages.append((to_int(it[1]), to_bytes(it[2]), to_bytes(it[3]) if len(it) > 3 else None,
                                 s.coin.puzzle_hash if parsed is None else None))
            elif op in (AGG_SIG_ME, AGG_SIG_UNSAFE):
                msg = to_bytes(it[2])
                agg.append((to_bytes(it[1]), msg + s.coin.coin_id() + ADDITIONAL_DATA[svc.network] if op == AGG_SIG_ME else msg))
    for q, _ in parts:
        consent = b"k" + q.campaign.id
        if (MODE_CREATE, consent, q.coin_id, creator) not in messages:
            if any(m[1] == consent for m in messages):
                raise ValueError("the creator's message names another coin than the quoted singleton coin")
            raise ValueError("no spend at the creator's address sends \"k\" + campaign id (mode 23) to the quoted singleton coin")
    if len(messages) != len(parts):
        raise ValueError('the creator\'s spends must send exactly one message: "k" + campaign id' if len(parts) == 1 else
                         'the creator\'s spends must send exactly one message for each campaign: "k" + campaign id')
    if agg:
        if not PublicKey.aggregate_verify([PublicKey.from_bytes(pk) for pk, _ in agg], [m for _, m in agg], sig):
            raise ValueError("the spend bundle's signature does not verify over exactly the signatures its spends need")
    elif not sig.is_infinity():
        raise ValueError("the spend bundle carries a signature its spends do not ask for")
    if paid < operator_fee:
        raise ValueError(f"the creator's XCH spends pay the operator {paid:,} mojos for "
                         f"{'this campaign' if len(parts) == 1 else 'these campaigns'}'s roots; "
                         f"the quote asks {operator_fee:,} at {operator_ph.hex()[:12]}…")
    ids = [s.coin.coin_id() for s in spends]
    if len(set(ids)) != len(ids):
        raise ValueError("a coin is spent twice")
    for cid in ids:
        state = svc.chain.reader.coin_state(cid)
        if state is None or state.spent_height is not None:
            raise ValueError(f"coin {cid.hex()[:12]}… is not an unspent coin on chain")
    left = [0] * len(parts)
    for i, (q, _) in enumerate(parts):
        c = q.campaign
        if c.reward_asset == XCH:
            continue
        left[i] = cat_in[i] - cat_out[i]
        if left[i] < c.amount:
            raise ValueError(f"the CAT deposit leaves {left[i]:,}; the campaign needs {c.amount:,}")
        if left[i] > c.amount:
            raise ValueError(f"the CAT deposit leaves {left[i]:,}, more than {c.amount:,}: a CAT ring cannot burn the rest; "
                             "send it back as change")
    over = inputs - outputs - reserved
    if over < 0 and XCH not in by_asset:
        raise ValueError("the creator's XCH spends create more than they spend")
    if XCH in by_asset:
        i = by_asset[XCH]
        left[i], need = over, parts[i][0].campaign.amount
        if over < need:
            raise ValueError(f"the creator's spends leave {over:,} mojos for the deposit; the campaign needs {need:,}")
    return xch, cats, left, reserved


class CampaignIntake:
    def __init__(self, service, pools: Callable[[], Dict[bytes, PoolInfo]], rules: RouterRules = RouterRules(),
                 router_sk: Optional[SecretKey] = None, lease_seconds: float = LEASE_SECONDS,
                 cat_policies: Optional[Callable[[], Dict[bytes, CatPolicy]]] = None,
                 gate: Optional[Callable[[], Optional[bytes]]] = None, router_coins: Optional[RouterCoins] = None,
                 create_gate: Optional[Callable[[bytes], Tuple[bool, str]]] = None):
        self.service = service
        # Who may create (owner, 2026-11-25: while mainnet is tested, only the wallets the
        # operator approved for deployment; an NFT gate follows the same rules): creator puzzle hash
        # -> (allowed, why not). None: anyone. router_create_gate reads the Forge router's own
        # creation gate, the one its Operator tab edits for pool deployment.
        self.create_gate = create_gate
        self.nft_default = False  # whether a distributor not launched yet will pay NFTs (the fleet sets it)
        self.every_default = 180  # posting interval when there is no service yet (the fleet sets its own)
        # The interval a create prepays roots at, when it is not the one roots post at (owner,
        # 2026-11-28: roots go hourly on mainnet while creators keep prepaying the 8-hour cadence;
        # claims pay a root fee toward the rest). None: the posting interval.
        self.prepay_every: Optional[int] = None
        self.router_coins = router_coins or RouterCoins()
        # The fleet's word on whether this distributor takes new campaigns: None when it does, else
        # the launcher id of the reward asset's canonical distributor (flpcr.service.fleet).
        self.gate = gate
        self.pools = pools
        self.rules = rules
        # The Forge router's word on each CAT reward (forge_cat_policies, cached by the caller).
        self.cat_policies = cat_policies
        self.router_sk = router_sk
        self.router_ph = standard_puzzle_hash(router_sk.public_key()) if router_sk else None
        self.lease_seconds = lease_seconds
        self.quotes: Dict[str, Quote] = {}

    @property
    def lease(self) -> SingletonLease:
        return self.service.lease

    def check_gate(self) -> None:
        other = self.gate() if self.gate is not None else None
        if other is not None and self.service is not None and other == self.service.launcher_id:
            raise Moved("this distributor takes no new campaigns, and its reward asset has no current one yet: "
                        "quote a launch", other)
        if other is not None:
            raise Moved(f"this distributor takes no new campaigns; its reward asset's distributor is {other.hex()}", other)

    # --- quote ----------------------------------------------------------------------------

    @property
    def pays_nfts(self) -> bool:
        """Whether an NFT campaign's rewards go with the NFT here (owner, 2026-12-28). A property of the
        distributor's puzzles, never a creator's choice: the two rules side by side would leave a buyer
        guessing which campaigns an NFT still brings rewards from."""
        return self.service.d.has_nft_list if self.service is not None else self.nft_default

    def per_nft(self, body: dict, kind: Kind) -> bool:
        asked = body.get("per_nft")
        if asked is not None and not isinstance(asked, bool):
            raise ValueError("per_nft is true or false")
        pays = kind == Kind.NFT_HOLD and self.pays_nfts
        if asked and kind != Kind.NFT_HOLD:
            raise ValueError("only an NFT_HOLD campaign's rewards go with the NFT")
        if asked is not None and asked != pays:
            raise ValueError("this distributor's NFT rewards go with the NFT, to whoever holds it" if pays else
                             "this distributor pays the address that held the NFT: its rewards cannot go with the NFT")
        return pays

    def campaign_from(self, body: dict, h: int) -> Campaign:
        """The Campaign a quote request describes, checked against the distributor's bounds."""
        d = self.service.d
        cfg = d.cfg
        creator = puzzle_hash_of(str(body.get("creator") or ""))
        if body.get("reward_asset") not in (None, "") and _id_of(body["reward_asset"]) != cfg.reward_asset:
            raise ValueError(f"this distributor pays {'XCH' if cfg.reward_asset == XCH else cfg.reward_asset.hex()}; "
                             "the reward asset is the distributor's")
        amount = _int(body, "amount")
        if not amount:
            raise ValueError("amount (mojos of the reward asset, fee included) is required")
        kind_name = str(body.get("kind") or "").upper()
        if kind_name not in ("LP_HOLD", "NFT_HOLD", "CAT_HOLD"):
            raise ValueError("kind is LP_HOLD, NFT_HOLD or CAT_HOLD")
        kind = Kind[kind_name]
        start = _int(body, "start")
        start = h + cfg.min_start_lead if start is None else start
        if start < h + cfg.min_start_lead:
            raise ValueError(f"start must be at least {h + cfg.min_start_lead} (now {h} + {cfg.min_start_lead})")
        if start > h + cfg.max_campaign_length:
            raise ValueError(f"start must be at most {h + cfg.max_campaign_length}")
        given = [k for k in ("days", "length", "end") if body.get(k) not in (None, "")]
        if len(given) != 1:
            raise ValueError("give exactly one of days, length (blocks) or end (height)")
        if given[0] == "days":
            length = _int(body, "days") * BLOCKS_PER_DAY
        elif given[0] == "length":
            length = _int(body, "length")
        else:
            length = _int(body, "end") - start
        if not cfg.min_campaign_length <= length <= cfg.max_campaign_length:
            raise ValueError(f"length must be {cfg.min_campaign_length} to {cfg.max_campaign_length} blocks")
        window = _int(body, "claim_window")
        window = max(cfg.min_claim_window, self.rules.claim_window_for(length)) if window is None else window
        top = min(cfg.max_campaign_length, self.rules.max_claim_window)
        if not cfg.min_claim_window <= window <= top:
            raise ValueError(f"claim_window must be {cfg.min_claim_window} to {top} blocks")
        excluded = body.get("excluded") or []
        if not isinstance(excluded, list) or len(excluded) > MAX_EXCLUDED:
            raise ValueError(f"excluded is a list of at most {MAX_EXCLUDED} addresses")
        blacklist = frozenset(puzzle_hash_of(str(x)) for x in excluded)
        collection = None
        coll = body.get("collection")
        if coll:
            if kind != Kind.NFT_HOLD:
                raise ValueError("only an NFT_HOLD campaign names a collection")
            did, uuid = _id_of(coll.get("did") or ""), str(coll.get("id") or "")
            if not uuid:
                raise ValueError("collection is {did, id}: the minting DID and the metadata's collection id")
            collection = (did, uuid)
            target = collection_id(did, uuid)
            if body.get("target") and _id_of(body["target"]) != target:
                raise ValueError("target is not the col1 id of the collection given")
        else:
            if not body.get("target"):
                raise ValueError("target is required")
            if str(body["target"]).startswith("col1"):
                raise ValueError("a col1 target needs collection {did, id}, so anyone can check membership")
            target = _id_of(body["target"])
        traits = canonical(body["traits"]) if body.get("traits") else ()
        if traits and collection is None:
            raise ValueError("traits narrow a collection given as collection {did, id}")
        per_nft = self.per_nft(body, kind)
        nonce = _int(body, "nonce", 0)
        campaign = None
        for n in range(nonce, nonce + 64):  # the next nonce whose id is free
            campaign = Campaign(d.launcher_id, creator, cfg.reward_asset, amount, start, start + length, kind, target,
                                params=Params(blacklist=blacklist, collection=collection, traits=traits, per_nft=per_nft), nonce=n,
                                fee_bps=cfg.fee_bps, claim_window=window, revision=cfg.revision)
            if campaign.id not in {x.id for x in d.chain_state.campaigns}:
                break
        return campaign

    def check_creator(self, creator: bytes, proof: Optional[dict] = None, kind: Optional[Kind] = None) -> None:
        """The creation gate, if there is one: refuses a creator it does not admit. `proof` is the
        wallet's connect-time proof (gate_proof_of), which lets a 🪄⚡️ Spellpower NFT holder in.
        A restricted kind (RouterRules.restricted_kinds) takes the Forge's admin or dev wallets
        alone: no NFT opens it, and with no role to read, nobody creates it."""
        if kind is not None and kind in self.rules.restricted_kinds:
            role = getattr(self.create_gate, "role", None)
            if role is None:
                raise NotRoutable(f"{kind.name} campaigns are limited to the Forge's own wallets, and this service cannot tell them")
            held, why = role(creator)
            if held not in FORGE_ROLES:
                raise NotRoutable(why or f"{kind.name} campaigns are limited to the Forge's admin and dev wallets for now, "
                                         "and this creator address is not one")
            return
        if self.create_gate is None:
            return
        allowed, why = self.create_gate(creator, proof) if proof is not None else self.create_gate(creator)
        if not allowed:
            raise NotRoutable(why)

    def price(self, q: Quote, h: int) -> None:
        """What the creator prepays the operator for this campaign's roots (flpcr.router.operator_fee),
        to the operator key the distributor answers to at `h`."""
        svc = self.service
        q.operator_ph = svc.d.engine_at(h)
        q.operator_fee = operator_fee(self.rules, q.campaign.length, self.prepay_interval())

    def prepay_interval(self) -> int:
        """Blocks per root a create prepays for: `prepay_every`, else the posting interval."""
        if self.prepay_every:
            return int(self.prepay_every)
        return int(getattr(self.service, "every", None) or self.every_default or 180)

    def check_route(self, campaign: Campaign, height: Optional[int] = None, proof: Optional[dict] = None) -> None:
        self.check_creator(campaign.creator, proof, campaign.kind)
        pools = self.pools()
        if campaign.kind == Kind.LP_HOLD:
            info = pools.get(campaign.target)
            # An unlisted target is refused by check_campaign ("not a registered Forge pool").
            if info is not None and info.protocol != CAMPAIGN_PROTOCOL:
                raise NotRoutable(f"Forge V{info.protocol - 1} pool: campaigns target Forge V20 (v2) pools only")
        registry = ForgeRegistry.from_pools({k: v.assets for k, v in pools.items() if v.protocol >= MIN_PROTOCOL})
        st = self.service.d.chain_state
        live = sum(1 for c in st.campaigns if c.creator == campaign.creator)
        check_campaign(campaign, registry, self.rules, live, height, cat_policy=self.cat_policy(campaign.reward_asset),
                       forge_wallet=self.is_forge_wallet(campaign.creator))
        self.check_holders(campaign)
        if len(st.campaigns) >= self.service.d.cfg.max_campaigns:
            raise NotRoutable("the distributor is full; try again after a campaign is reclaimed")

    def is_forge_wallet(self, creator: bytes) -> bool:
        """Whether the router names this creator admin or dev. Asked only where the rules give those wallets
        a limit of their own; a role that cannot be read is none, so the ordinary limit holds."""
        role = getattr(self.create_gate, "role", None)
        return self.rules.max_live_for_forge is not None and role is not None and role(creator)[0] in FORGE_ROLES

    def check_holders(self, campaign: Campaign) -> None:
        """A CAT or NFT campaign is signed for only once every holder of its target can be read
        (flpcr.holders.HolderIndex.check, behind `source_for.check`)."""
        if campaign.kind == Kind.LP_HOLD:
            return
        check = getattr(getattr(self.service, "source_for", None), "check", None)
        if check is None:
            raise NotRoutable(f"this service cannot read the holders of {campaign.kind.name} campaigns")
        try:
            check(campaign)
        except NodeTrails as e:  # the target is fine, its holders are still being read: ask again
            raise LeaseBusy(str(e), 20) from e
        except ValueError as e:
            raise NotRoutable(str(e)) from e

    def cat_policy(self, asset: bytes) -> Optional[CatPolicy]:
        """The Forge router's word on a CAT reward; None for XCH, or when it cannot be read (check_campaign
        then refuses a CAT under the default rules)."""
        if asset == XCH or self.cat_policies is None:
            return None
        try:
            return self.cat_policies().get(asset)
        except Exception:  # noqa: BLE001 -- an unreadable router is a refusal, never a free pass
            return None

    def terms(self, asset: Optional[bytes] = None) -> dict:
        """What this router signs for in the distributor's reward asset (GET /api/v1/router-rules),
        or in `asset` for a distributor not launched yet (GET /api/v1/launch/terms/<asset>): the
        create dialog shows the same floor the quote enforces."""
        if asset is None:
            asset = self.service.d.cfg.reward_asset
        out = {"reward_asset": asset.hex(),
               # `kinds` is what any admitted creator may create; `restricted_kinds` needs a Forge role.
               "kinds": sorted(k.name for k in self.rules.kinds - self.rules.restricted_kinds),
               "restricted_kinds": sorted(k.name for k in self.rules.restricted_kinds),
               "nft_traits": True,  # a create may name traits (flpcr.nft_traits)
               **({"per_nft": True} if self.pays_nfts else {}),  # an NFT campaign's rewards go with the NFT
               "min_claim_window": self.rules.min_claim_window, "max_claim_window": self.rules.max_claim_window,
               "short_claim_divisor": self.rules.short_claim_divisor,  # 0: min_claim_window for every length
               "max_start_lead": self.rules.max_start_lead,
               "max_live_per_creator": self.rules.max_live_per_creator,
               "max_live_for_forge": self.rules.max_live_for_forge,  # admin and dev wallets; 0: no limit, null: as above
               "router_ready": self.router_sk is not None, "post_fee": self.rules.post_fee,
               "min_operator_fee": self.rules.min_operator_fee,
               # `every`: the interval a create prepays roots at (the page's operatorFeeFor);
               # `root_every`: how often roots actually post.
               "every": self.prepay_interval(),
               "root_every": int(getattr(self.service, "every", None) or self.every_default),
               "create_gate": {"gated": self.create_gate is not None,
                               # a 🪄⚡️ Spellpower NFT holder may create (router_create_gate)
                               "spellpower": self.create_gate is not None and bool(getattr(self.create_gate, "spellpower", False)),
                               # beside such an NFT, only the Forge's admin and dev wallets may create
                               "roles_only": self.create_gate is not None and bool(getattr(self.create_gate, "roles_only", False))}}
        static = self.rules.min_amount.get(asset, 0)
        if asset == XCH:
            return {**out, "enabled": True, "min_amount": static, "source": "rules"}
        policy = self.cat_policy(asset)
        if policy is None:
            needed = self.rules.cat_policy_required
            return {**out, "enabled": not needed, "min_amount": None if needed else static, "source": "unavailable",
                    "floor_usd": str(CAT_FLOOR_USD), "price_usd": None}
        floor = policy.floor
        return {**out, "enabled": policy.enabled and floor is not None,
                "min_amount": None if floor is None else max(floor, static),
                "source": policy.source, "floor_usd": str(CAT_FLOOR_USD), "price_usd": policy.price_usd}

    def quote(self, body: dict) -> dict:
        coins = coin_counts(body)
        q = self.draft(body, secrets.token_hex(8), coins)
        self._prune()
        self.quotes[q.id] = q
        return self.describe(q)

    def draft(self, body: dict, qid: str, coins: Tuple[int, int] = (1, 1), h: Optional[int] = None) -> Quote:
        """The checked quote `quote` answers, under a lease held as `qid`, but not yet one `create`
        takes: a group (flpcr.service.group) keeps its parts to itself, so none is created without
        the group's operator fee. `h`: the height to quote at, when the caller has read it."""
        svc = self.service
        if svc.s is None:
            raise ValueError("booting: resyncing from chain")
        self.check_gate()
        if not svc.write_lock.acquire(timeout=10):
            raise LeaseBusy("the distributor is being spent; retry shortly", 20)
        try:
            svc.follow()  # quote on the singleton as it is on chain, not as this service last moved it
            h = svc.chain.spend_height() if h is None else h  # as a claim: the peers say it while the node trails
            campaign = self.campaign_from(body, h)
            proof = gate_proof_of(body)
            try:
                self.check_route(campaign, h, proof)
            except NotRoutable as e:
                raise ValueError(f"not routable: {e}") from e
            coin_id = svc.d.coin.coin_id()
            lease = self.lease.take(qid, coin_id, self.lease_seconds)
            q = Quote(qid, campaign, h, coin_id, lease.expires_at, gate_proof=proof)
            self.price(q, h)
            q.network_fee = self.estimate_network_fee(q, *coins)
        finally:
            svc.write_lock.release()
        return q

    # A stand-in key for the fee estimate: the creator's and router's spends are sized by their
    # shape (a standard puzzle, these conditions), never by whose key it is.
    _STAND_IN = SecretKey.from_seed(bytes([0x5e]) * 32).derive_synthetic()

    def estimate_network_fee(self, q: Quote, xch_coins: int = 1, cat_coins: int = 1) -> int:
        """The network fee for this create, from a stand-in of the bundle the create will push: the
        singleton's spend, the router's, and two creator coins (a CAT deposit adds a ring spend). A
        quarter over, rounded up to a millionth of an XCH, so a wallet that picks one more coin still
        clears the node's floor. `xch_coins` and `cat_coins` are what the creator says it spends
        (`coin_counts`): each one past those the stand-in holds adds its own cost."""
        svc, c = self.service, q.campaign
        d = svc.d
        router_ph = self.router_ph or d.cfg.router_ph
        pk = self._STAND_IN.public_key()
        ph = standard_puzzle_hash(pk)
        clvm = Clvm()
        msg = to_program(clvm, [66, MODE_CREATE, b"c" + c.id, q.coin_id])
        clvm.spend_standard_coin(Coin(bytes(32), router_ph, 1), pk,
                                 clvm.delegated_spend([msg, to_program(clvm, [51, router_ph, 1, [router_ph]])]))
        for i in range(2):
            coin = Coin(bytes([i + 1]) * 32, ph, c.amount + 10**12)
            clvm.spend_standard_coin(coin, pk, clvm.delegated_spend([
                to_program(clvm, [66, MODE_CREATE, b"k" + c.id, q.coin_id]),
                to_program(clvm, [51, ph, 10**12]), to_program(clvm, [52, MIN_FEE])]))
        stand_in = list(clvm.coin_spends())
        try:
            call = d.create(q.h, c.creator, c.amount, c.start, c.end, int(c.kind), c.target, c.params.as_clvm(),
                            c.nonce, c.claim_window, router=router_ph)
            singleton = list(d.prepare([call], []).spends)
            cost = d.spend_cost(singleton + stand_in)
        except Exception:  # a CAT create cannot be prepared without its ring: size it from the stand-in alone
            cost = d.spend_cost(stand_in) * 4
        if c.reward_asset != XCH:
            cost += d.spend_cost(stand_in[1:2])
        cost += extra_coins_cost(d, xch_coins - 2, cat_coins - 1)
        fee = max(MIN_FEE, FEE_PER_COST * cost) * 5 // 4
        return -(-fee // 1_000_000) * 1_000_000

    def describe(self, q: Quote) -> dict:
        c, d = q.campaign, self.service.d
        message = b"k" + c.id
        asset = "XCH" if c.reward_asset == XCH else c.reward_asset.hex()
        deposit = ({"asset": asset, "amount": c.amount,
                    "how": "the creator's XCH spends leave `amount` mojos unspent beyond their outputs and their "
                           "RESERVE_FEE, which must be at least `network_fee`"}
                   if c.reward_asset == XCH else
                   {"asset": asset, "amount": c.amount,
                    "how": "one or more spends of the creator's coins of this CAT whose CREATE_COINs leave exactly "
                           "`amount` behind; the service joins them to the reserve's CAT ring. The message comes "
                           "from an XCH coin at the creator's address, whose spends RESERVE_FEE at least `network_fee`"})
        undecided = getattr(getattr(self.service, "source_for", None), "undecided_files", None)
        return {
            "quote": q.id, "campaign": c.id.hex(), "status": q.status,
            # NFTs of the DID whose metadata file nobody serves: not counted until one does.
            "undecided_files": undecided(c) if undecided is not None else 0,
            "fields": {"distributor": c.distributor_id.hex(), "creator": c.creator.hex(), "reward_asset": c.reward_asset.hex(),
                       "amount": c.amount, "start": c.start, "end": c.end, "kind": c.kind.name, "target": c.target.hex(),
                       "params_hash": c.params.hash().hex(), "excluded": sorted(x.hex() for x in c.params.blacklist),
                       "collection": c.params.collection and {"did": c.params.collection[0].hex(), "id": c.params.collection[1]},
                       "traits": traits_json(c.params.traits) if c.params.traits else None,
                       # the page rebuilds the id from these fields, so the rule is named with them
                       **({"per_nft": True} if c.params.per_nft else {}),
                       "nonce": c.nonce, "fee_bps": c.fee_bps, "claim_window": c.claim_window},
            "fee": c.fee, "network_fee": q.network_fee, "operator_fee": q.operator_fee, "budget": c.budget,
            "length": c.length,
            "days": c.length / BLOCKS_PER_DAY,
            "daily_emission": c.budget * BLOCKS_PER_DAY // c.length, "reclaim_from": c.reclaim_from,
            "height": q.h, "singleton": {"launcher_id": d.launcher_id.hex(), "coin_id": q.coin_id.hex()},
            "conditions": {
                "message": {"opcode": 66, "mode": MODE_CREATE, "message": message.hex(), "receiver": q.coin_id.hex(),
                            "sender": c.creator.hex(),
                            "condition": [66, MODE_CREATE, "0x" + message.hex(), "0x" + q.coin_id.hex()]},
                "deposit": deposit,
                # The creator's XCH spends pay the operator's root posts for this campaign: CREATE_COINs
                # at `puzzle_hash` adding up to at least `amount` (none when the amount is 0).
                "operator_payment": {"puzzle_hash": q.operator_ph.hex(), "amount": q.operator_fee,
                                     "condition": [51, "0x" + q.operator_ph.hex(), q.operator_fee]},
            },
            "lease": {"expires_at": int(q.expires_at), "seconds": int(self.lease_seconds)},
            "router_ready": self.router_sk is not None,
        }

    def _prune(self) -> None:
        cutoff = self.lease.clock() - 3600
        for k in [k for k, q in self.quotes.items() if q.expires_at < cutoff and q.status in ("quoted", "failed")]:
            del self.quotes[k]

    # --- create ---------------------------------------------------------------------------

    def check_bundle(self, q: Quote, spends: List[CoinSpend], sig: Signature) -> Tuple[List[CoinSpend], List[CatSpend], int, int]:
        """(the creator's XCH spends, their CAT deposit spends, mojos the deposit leaves, mojos they RESERVE_FEE);
        raises on any fault."""
        svc = self.service
        xch, cats, left, reserved = check_creator_spends(self, [(q, svc.d.clvm)], q.operator_ph, q.operator_fee, spends, sig)
        return xch, cats[0], left[0], reserved

    def _router_spend(self, coin: Coin, *consents: Tuple[bytes, bytes]) -> List[CoinSpend]:
        """The router's consent: "c" + id to each (singleton coin id, campaign id), and the coin back at
        its own address, whole. It pays nothing. Several consents stand or fall together: the chain
        refuses a message nobody receives."""
        clvm = Clvm()
        ph = self.router_ph
        conds = [*([66, MODE_CREATE, b"c" + cid, coin_id] for coin_id, cid in consents), [51, ph, coin.amount, [ph]]]
        clvm.spend_standard_coin(coin, self.router_public_key(),
                                 clvm.delegated_spend([to_program(clvm, x) for x in conds]))
        return list(clvm.coin_spends())

    def router_public_key(self) -> PublicKey:
        return self.router_sk.public_key()

    def sign_router(self, router_spends: List[CoinSpend]) -> Signature:
        """The router's signature over its own consent spend, and nothing else."""
        return KeySigner.for_network([self.router_sk], self.service.network).sign(router_spends)

    def create(self, body: dict, wait: float = 1800, poll: float = 15) -> dict:
        svc = self.service
        if self.router_sk is None:
            raise ValueError("this host does not hold the router key: it quotes, but cannot create")
        if svc.d.cfg.router_ph != self.router_ph:
            raise ValueError("the router key on this host is not this distributor's router")
        self.check_gate()
        q = self.quotes.get(str(body.get("quote") or ""))
        if q is None:
            raise Requote("unknown or expired quote; re-quote")
        if q.status != "quoted":
            raise ValueError(f"this quote is already {q.status}")
        if self.lease.held_by(q.id) is None:
            raise Requote("the quote's lease lapsed; re-quote and sign again")
        if self.lease.pinned():  # another create is waiting to confirm on this coin
            raise LeaseBusy("another campaign create is being confirmed; retry shortly", 30)
        spends, sig = _bundle(Clvm(), body.get("spend_bundle"))
        if not svc.write_lock.acquire(timeout=10):
            raise LeaseBusy("the distributor is being spent; retry shortly", 20)
        try:
            d = svc.d
            if d.coin.coin_id() != q.coin_id or svc.chain.spent(q.coin_id):
                self.lease.release(q.id)
                svc.follow()  # another builder may have spent it: resync before the next quote
                raise Requote("the singleton moved since the quote; re-quote and sign again")
            h = svc.chain.newest_height()
            if h >= q.h + HEIGHT_WINDOW - H_MARGIN:
                self.lease.release(q.id)
                raise Requote("the quote's height is too old for the create spend; re-quote")
            if q.campaign.id in {x.id for x in d.chain_state.campaigns}:
                raise ValueError("this campaign already exists")
            xch, cats, _, reserved = self.check_bundle(q, spends, sig)
            c = q.campaign
            call = d.create(q.h, c.creator, c.amount, c.start, c.end, int(c.kind), c.target, c.params.as_clvm(),
                            c.nonce, c.claim_window, router=self.router_ph)
            prepared = d.prepare([call], cats)
            mine = {s.coin.coin_id() for s in spends}
            coins = sorted((x for x in svc.chain.unspent_at([self.router_ph]) if x.coin_id() not in mine),
                           key=lambda x: x.amount)
            if not coins:
                raise ValueError("the router address holds no coin; the host must send it one (any amount: it is recreated whole)")
            router_coin = self.router_coins.take(coins)
            router = self._router_spend(router_coin, (q.coin_id, c.id))
            all_spends = list(prepared.spends) + xch + router
            need = max(MIN_FEE, FEE_PER_COST * d.spend_cost(all_spends))
            fee = reserved
            try:
                if reserved < need:
                    raise ValueError(f"the creator's spends reserve {reserved:,} mojos for the network fee; this create needs "
                                     f"{need:,} (the quote's network_fee is {q.network_fee:,})")
                signature = Signature.aggregate([sig, self.sign_router(router)])
                successor = d.successor_coin(prepared)
                self.lease.pin(q.id)
                try:
                    svc.chain.push(all_spends, signature, peers=True)
                except PushRefused as e:
                    self.lease.release(q.id)
                    q.status, q.detail = "failed", str(e)
                    raise ValueError(f"the chain refused the create: {e}") from e
            except BaseException:
                self.router_coins.release(router_coin)
                raise
            q.status = "pushed"
        finally:
            svc.write_lock.release()
        try:
            at = svc._wait(successor.coin_id(), wait, poll, expires=q.h + HEIGHT_WINDOW)
        except RuntimeError as e:
            self.router_coins.release(router_coin)
            q.status, q.detail = "failed", f"not confirmed: {e}"
            self.lease.release(q.id)
            svc.boot()  # it may still land; rebuild from chain either way (boot takes its own locks)
            raise ValueError(f"the create was pushed but not confirmed: {e}") from e
        self.router_coins.release(router_coin)
        self.record(q, prepared, at, fee)
        return {"quote": q.id, "campaign": c.id.hex(), "status": q.status, "height": at, "network_fee": fee,
                "budget": c.budget, "fee": c.fee}

    def record(self, q: Quote, prepared, at: int, fee: int) -> None:
        """A create that confirmed at `at`: the service's state moves with it, and the lease ends."""
        svc, c = self.service, q.campaign
        with svc.lock:
            svc.d.apply(prepared)
            svc.s.campaigns[c.id] = c
            if svc.s.engine.root_id == 0:  # no root yet: accrual starts where boot would start it
                svc.s.engine = EngineState(svc.d.launcher_id, height=min(x.start for x in svc.s.campaigns.values()))
            svc.s.log.append({"step": "create", "campaign": c.id.hex(), "time": int(time.time()), "fee": fee, "height": at})
            self.lease.release(q.id)
        q.status, q.height = "created", at

    # --- reads ----------------------------------------------------------------------------

    def campaign(self, campaign_id: str) -> Optional[dict]:
        """The service's campaign page (CampaignService.campaign), or a create still in flight."""
        cid = _hex(campaign_id)
        page = self.service.campaign(cid)
        if page is None:
            q = next((q for q in self.quotes.values() if q.campaign.id == cid and q.status == "pushed"), None)
            return q and {"id": cid.hex(), "status": "pushed", "quote": q.id}
        return {**page, "status": "created"}


MAX_GATE_PROOF_KEYS = 600  # the router's own bound on a proof's keys (forge_fee_identity.MAX_KEYS)


def gate_proof_of(body: dict) -> Optional[dict]:
    """The wallet's connect-time proof a quote may carry as `spellpower_proof` (the page's fee proof:
    its keys signed a message naming them and the wallet's payer addresses). Only its shape is
    checked here; the router verifies it. None when absent."""
    raw = body.get("spellpower_proof")
    if raw in (None, ""):
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("message"), str) or not isinstance(raw.get("keys"), list):
        raise ValueError("spellpower_proof is the wallet's connect-time proof: {message, keys, payers, signature(s)}")
    if not raw["keys"] or len(raw["keys"]) > MAX_GATE_PROOF_KEYS:
        raise ValueError(f"spellpower_proof names 1 to {MAX_GATE_PROOF_KEYS} keys")
    return raw


def router_create_gate(api: str, network: str, ttl: float = 60.0, fetch=None, post=None,
                       spellpower: bool = True, roles_only: bool = False) -> Callable[..., Tuple[bool, str]]:
    """The Forge router's creation gate as a campaign gate (owner, 2026-11-25): the creator passes
    when the router's GET /api/forge-create?probe=gate&address=<creator> answers `allowed`, the
    same list and NFT collections its Operator tab sets for pool deployment ("open", "list" or
    "admin-only"). Answers are kept `ttl` seconds per creator. A router that cannot be read admits
    nobody: the gate fails closed.

    With `spellpower` (owner, 2026-12-15: "open up the lp reward deployments to anyone that has the
    wizard spellpower nfts"), a creator the list does not admit passes when the quote carried the
    wallet's connect-time proof and the router's POST /api/spellpower {action: "campaign-gate"}
    answers `allowed`: the proof verifies, the creator address is one it signs for, and a proven
    address holds a 🌱🧙‍♂️ NFT on chain at that moment. That answer is never kept: the quote and
    the create each ask, so an NFT moved away in between is refused at create.

    With `roles_only` (owner, 2026-12-23: LP reward campaigns on mainnet are for "wizard nft, admin and
    dev"), the list's place is taken by the Forge role the same answer names: an admin or a dev wallet
    passes, and what else opens pool deployment (a lock's signers, a collection's holders, an open
    mode) does not. Without `spellpower` too, only those wallets create."""
    import time as _time
    import urllib.parse

    from chia_wallet_sdk import Address

    prefix = {"mainnet": "xch", "testnet11": "txch"}[network]
    seen: Dict[bytes, Tuple[float, Tuple[bool, str], Optional[str]]] = {}
    lock = threading.Lock()

    def read(url: str) -> dict:
        if fetch is not None:
            return fetch(url)
        req = urllib.request.Request(url, headers={"User-Agent": "flpcr-intake/1.0"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())

    def send(url: str, body: dict) -> Tuple[int, dict]:
        if post is not None:
            return post(url, body)
        req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                     headers={"User-Agent": "flpcr-intake/1.0", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:  # the router walks the NFT on chain
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:  # a refusal answers 401/403 with its reason
            try:
                return e.code, json.loads(e.read())
            except Exception:  # noqa: BLE001
                return e.code, {}

    def why_not(probe: dict) -> str:
        if roles_only:
            own = "the Forge's admin and dev wallets"
            return (f"creating LP reward campaigns needs a 🪄⚡️ Spellpower wizard NFT, or one of {own}; connect "
                    "the wallet that holds the NFT and sign its connect proof") if spellpower else \
                f"creating reward campaigns is limited to {own}, and this creator address is not one"
        if spellpower:
            return ("creating LP reward campaigns needs a 🪄⚡️ Spellpower wizard NFT (or one of the wallets "
                    "the Forge approved); connect the wallet that holds the NFT and sign its connect proof")
        names = [c.get("label") or c.get("id") for c in probe.get("collections") or [] if c.get("id")]
        if probe.get("mode") == "list" and names:
            return ("campaign creation needs a wallet the Forge approved, or an NFT from "
                    f"{', '.join(names)}; this creator address has neither")
        return "campaign creation is limited to wallets the Forge approved, and this creator address is not one"

    def holder(creator: bytes, address: str, proof: dict) -> Tuple[bool, str]:
        try:
            status, answer = send(f"{api.rstrip('/')}/api/spellpower",
                                  {"action": "campaign-gate", "proof": proof, "creator": address})
        except Exception:  # noqa: BLE001 -- fail closed
            return False, "the Forge's Spellpower check could not be read; try again shortly"
        if status == 200 and answer.get("success") is True and answer.get("allowed") is True:
            return True, ""
        reason = answer.get("error") if isinstance(answer.get("error"), str) else None
        if status in (400, 401, 403) and reason:
            return False, reason.rstrip(".")
        return False, "the Forge's Spellpower check could not be read; try again shortly"

    def gate(creator: bytes, proof: Optional[dict] = None) -> Tuple[bool, str]:
        verdict = listed(creator)
        if verdict[0] or not spellpower or proof is None:
            return verdict
        return holder(creator, Address(creator, prefix).encode(), proof)

    def answer(creator: bytes) -> Tuple[Tuple[bool, str], Optional[str]]:
        """The router's word on this address: its gate's verdict, and the Forge role it holds."""
        now = _time.time()
        with lock:
            hit = seen.get(creator)
            if hit is not None and now - hit[0] < ttl:
                return hit[1], hit[2]
        address = Address(creator, prefix).encode()
        try:
            probe = read(f"{api.rstrip('/')}/api/forge-create?probe=gate&address={urllib.parse.quote(address)}")
        except Exception:  # noqa: BLE001 -- fail closed, and do not remember it
            return (False, "the Forge's creation gate could not be read; try again shortly"), None
        held = probe.get("role") if probe.get("success") and probe.get("role") in FORGE_ROLES else None
        admitted = held is not None if roles_only else bool(probe.get("allowed"))
        verdict = (admitted, why_not(probe)) if probe.get("success") else \
            (False, "the Forge's creation gate could not be read; try again shortly")
        with lock:
            seen[creator] = (now, verdict, held)
        return verdict, held

    def listed(creator: bytes) -> Tuple[bool, str]:
        return answer(creator)[0]

    def role(creator: bytes) -> Tuple[Optional[str], str]:
        """The Forge role this address holds ("admin", "dev" or None), and why there is none when the
        router could not be read (a refusal by the gate says nothing about the role)."""
        (_, why), held = answer(creator)
        return held, why if "could not be read" in why else ""

    gate.role = role  # type: ignore[attr-defined] -- check_creator asks it for a restricted kind
    gate.spellpower = spellpower  # type: ignore[attr-defined] -- terms() says so to the page
    gate.roles_only = roles_only  # type: ignore[attr-defined] -- as spellpower
    return gate

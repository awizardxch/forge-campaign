"""The claim sequencer: holders submit signed claims; each batch pays many of them in one bundle.

A request is everything one claimant brings:

    {"claims": [{"campaign": hex, "address": xch1.. | "puzzle_hash": hex,
                 "public_key": hex}],            # key claims: the address's synthetic key
     "signature": hex,                            # key claims: aggregate AGG_SIG_UNSAFE over the leaves
     "spend_bundle": {"coin_spends": [...], "aggregated_signature": hex}}

* Key claims (wallets): `signature` signs every claim leaf (the one-approval stand-in spend
  Forge's front end already uses), and `spend_bundle` is a small XCH spend of any of the
  claimant's coins that pays the fee: the claimant pays the transaction. A wallet that signs
  the stand-in and the fee spend in ONE chip0002_signCoinSpends request returns one aggregate
  it cannot split: send it as `signature` and leave `spend_bundle.aggregated_signature`
  empty, and it is checked against every leaf and every signature the fee spend needs.
* Message claims (locks, multisigs, vaults): no `public_key`; `spend_bundle`'s spends send
  "k" + leaf in mode 16 from the claimed address and pay the fee. A lock's executed proposal
  is exactly such a bundle.
* NFT claims (PROTOTYPE: campaigns that pay each NFT, Params.per_nft): {"campaign", "to", "nfts": [launcher
  ids]}, and `spend_bundle` spends each of those NFTs itself, sending "n" + claim id in mode 16 and asserting
  the reserve's payment (`nft_claim_terms`, flpcr.chain.nft_batch). They are paid together or not at all.
  What is owed is read when the batch is built, so a new root or another claim landing first costs nothing.

Everything the service can check is checked before a request is queued: the key hashes to
the address, the signatures verify, the messages are there, the coins are unspent and not
already paying for another queued request, and the fee covers the request's share of the
bundle's cost.

That is not everything the chain checks. A request's own spends may be any puzzle (a lock's
proposal is), so they can still carry a condition the chain refuses, or their coin can be
spent elsewhere after intake. Such a request must not sink the batch it rides in (audit
2026-11-10, CS-02: it did, on every retry, until a restart):

* before a batch is built, a request whose coin has since been spent is refused;
* when the chain refuses a batch of several requests, each of them becomes a *suspect* and
  is next pushed alone, one per batch; requests that arrive later are batched together as
  before;
* a suspect the chain refuses alone `SOLO_TRIES` times is refused for good, with the
  chain's reason.

`run_batch` leaves the singleton alone while the create intake's lease is held, and calls
`CampaignService.follow()` before it builds, so a batch is never built on a generation someone
else has already spent.
"""

from __future__ import annotations

import hashlib
import secrets
import threading
import traceback
import time
from dataclasses import dataclass, field, replace
from typing import Callable, Dict, List, Optional, Tuple

from chia_wallet_sdk import Clvm, Coin, CoinSpend, Constants, PublicKey, Signature, standard_puzzle_hash

from ..chain.auth import BySignature, ByMessage
from ..chain.driver import ClaimRequest
from ..chain.nft_batch import CLAIM_COST as NFT_CLAIM_COST, ITEM_COST as NFT_ITEM_COST, Item, NftClaimRequest, consent_conditions
from ..chain.signer import ADDITIONAL_DATA, AGG_SIG_ME, AGG_SIG_UNSAFE, MAX_COST
from ..chain.values import to_bytes, to_int, to_list
from ..chain.node_reader import NodeTrails
from .chain import NodeBusy, PushRefused
from .http import nft_id_of, puzzle_hash_of

# What a claim costs the chain, with its fee spend (measured 2026-11-28 on the simulator, the SDK's
# consensus cost: 137.6M for a key claim alone, 137.6M more for each one beside it; bytes at 12,000
# each are most of it), with a margin. The claimant picks the fee rate like a swap's (owner,
# 2026-11-28: "show the transaction fee options on the claim. same as we do on a swap"), never under
# 5 mojos per cost. A node refuses a nonzero fee under that only when its mempool is full, but the
# block builders of Chia 3.0 skip one under about 4 even when blocks are nearly empty, and a claim
# parked in a mempool holds the singleton for everyone. Testnet11, 2026-12-23: a claim at 2.26 mojos
# per cost waited 80 blocks; claims at 5.69 confirmed in three. So the floor holds at any fill.
CLAIM_COST = 160_000_000
MIN_FEE_PER_COST = 5
# How long a pushed claim bundle may wait for its block, holding the distributor, before the
# service gives it up and rebuilds from the chain (owner, 2026-12-18: "30 min timer seems way to
# long. why not drop after 10-15 max"). A bundle that drops out of the mempool meanwhile is pushed
# again (FlpcrService._wait_pushed), so a claim that can land does so well inside this.
CLAIM_WAIT_SECONDS = 600
BUSY_FILL = 0.7  # `terms` says busy from here (the router's api/_feeFloor.js)
FEE_PER_CLAIM = MIN_FEE_PER_COST * CLAIM_COST  # the least a claim may pay: 0.0008 XCH
MAX_REQUEST_CLAIMS = 32
# NFTs one request claims for, over all its claims: 40 with their own spends are about 3.6B cost, and the batch
# they ride in stops at 5B.
MAX_REQUEST_NFTS = 40
MAX_REQUEST_COST = 4_800_000_000  # by its own estimate; one over a batch's 5B would wait for good
NFT_SPEND_COST = 62_000_000  # an NFT's own spend, for a page to size the fee (measured: 61.8M)
SINGLETON_MOD = Constants.singleton_top_layer_v1_1_hash()
NO_PROOFS = "waiting: this service has no proofs for the root that is claimable now"
SOLO_TRIES = 2  # a suspect refused alone this many times is refused for good


@dataclass
class Pending:
    id: str
    claims: list  # ClaimRequest or NftClaimRequest
    signature: Signature  # key claims' leaf signatures, aggregated with the bundle's
    spends: List[CoinSpend]
    fee: int
    status: str = "queued"
    detail: Optional[str] = None
    height: Optional[int] = None
    at: float = field(default_factory=time.time)
    suspect: bool = False  # it rode in a batch the chain refused: pushed alone from now on
    solo_refusals: int = 0
    expires: Optional[int] = None  # an NFT claim's own limit: the chain refuses it from this height

    @property
    def weight(self) -> int:
        """Its share of a batch's cost, against the others'."""
        return sum(c.cost if isinstance(c, NftClaimRequest) else CLAIM_COST for c in self.claims)


def _bundle(clvm: Clvm, body: Optional[dict]):
    if not body:
        return [], Signature.infinity()
    spends = []
    for s in body.get("coin_spends") or []:
        c = s["coin"]
        hx = lambda v: bytes.fromhex(str(v).removeprefix("0x"))  # noqa: E731
        coin = Coin(hx(c["parent_coin_info"]), hx(c["puzzle_hash"]), int(c["amount"]))
        spends.append(CoinSpend(coin, hx(s["puzzle_reveal"]), hx(s["solution"])))
    raw = str(body.get("aggregated_signature") or "").strip().removeprefix("0x")
    if not raw:
        return spends, None  # one combined signature in the request's `signature` (see the docstring)
    return spends, Signature.from_bytes(bytes.fromhex(raw))


class ClaimSequencer:
    def __init__(self, service, fee_per_claim: int = FEE_PER_CLAIM, batch_on_submit: bool = False,
                 mempool_fill: Optional[Callable[[], Optional[float]]] = None, root_fee: int = 0):
        self.service = service
        # Each claim request's contribution toward the roots, paid to the operator beside the
        # network fee (owner, 2026-11-28: "we can also have claims deposit a small root fee on top
        # of the network fee as a contribution towards more often roots"). 0: none asked.
        self.root_fee = max(0, int(root_fee))
        # The mempool's fill, 0..1 (the Forge router's /api/mempool), or None when unknown: unknown
        # is read as quiet, as the router does, and the node itself is the last word.
        self.mempool_fill = mempool_fill
        self.fee_per_claim = fee_per_claim
        self.queue: Dict[str, Pending] = {}
        self.lock = threading.Lock()
        # The claimant pays the batch's fee, so a request need not wait for the service's loop
        # (owner, 2026-11-27: "the next batch should be triggered because of use"): the HTTP
        # route kicks a batch the moment a request is queued.
        self.batch_on_submit = batch_on_submit
        # Coins held by requests outside this queue (flpcr.service.joint: the fleet's joint claims),
        # so a coin never pays for two requests that could land in one bundle.
        self.extra_taken: Optional[Callable[[], set]] = None
        self._kicking = False
        self._again = False

    def kick(self, wait: float = CLAIM_WAIT_SECONDS, poll: float = 15) -> bool:
        """Run a batch now, on a thread of its own. One kick runs at a time per distributor; a
        request queued while it runs gets one more batch after it. Returns whether a thread was
        started. The loop's own batches still run: both take the service's write lock."""
        with self.lock:
            if self._kicking:
                self._again = True
                return False
            self._kicking = True

        def run():
            while True:
                try:
                    out = self.run_batch(wait=wait, poll=poll)
                    if out:
                        print(f"{self.service.launcher_id.hex()[:12]}…: claims on request {out}", flush=True)
                except Exception:  # noqa: BLE001
                    traceback.print_exc()
                with self.lock:
                    if not self._again:
                        self._kicking = False
                        return
                    self._again = False

        threading.Thread(target=run, daemon=True, name="flpcr-claim-kick").start()
        return True

    def waiting(self) -> bool:
        """Whether a request is queued: a root was due, or a create was quoted, when it came."""
        with self.lock:
            return any(p.status == "queued" for p in self.queue.values())

    # --- intake ---------------------------------------------------------------------------

    def _busy(self) -> bool:
        try:
            fill = self.mempool_fill() if self.mempool_fill is not None else None
        except Exception:  # noqa: BLE001 - no reading is a quiet reading, as the router's
            fill = None
        return fill is not None and fill >= BUSY_FILL

    def terms(self) -> dict:
        """What the page sizes a claim's fee from: the cost of one claim, the least a claim may pay,
        and the floor rate the sequencer holds a request to (`busy_fee_per_cost`: at any fill, not
        only a busy one; the name is kept for the pages that read it)."""
        to = self.root_fee_to()
        return {"cost_per_claim": CLAIM_COST, "min_fee_per_claim": self.fee_per_claim,
                "busy_fee_per_cost": MIN_FEE_PER_COST, "busy_fill": BUSY_FILL, "busy": self._busy(),
                "max_request_claims": MAX_REQUEST_CLAIMS,
                # Distributors one joint claim takes (flpcr.service.joint MAX_PARTS): the page splits past it.
                "max_joint_parts": MAX_REQUEST_CLAIMS,
                **({"nft": {"cost_per_claim": NFT_CLAIM_COST, "cost_per_nft": NFT_ITEM_COST + NFT_SPEND_COST,
                            "cost_per_nft_spend": NFT_SPEND_COST,  # of that, once however many coins it claims
                            "max_request_nfts": MAX_REQUEST_NFTS,
                            # Over one request, joint or not: claims * cost_per_claim, and each NFT's one
                            # spend and cost_per_nft less that for every claim it is in.
                            "max_request_cost": MAX_REQUEST_COST}} if self.service.s and self.service.d.has_nft_list else {}),
                # Per request (not per claim): a CREATE_COIN of at least this to `root_fee_ph`.
                "root_fee": self.root_fee if to is not None else 0,
                "root_fee_ph": to.hex() if to is not None and self.root_fee else None}

    def root_fee_to(self) -> Optional[bytes]:
        """The address a claim's root fee goes to: the operator that posts the distributor's roots
        now. None with no operator key on this host (it posts no roots, so it asks for no fee)."""
        svc = self.service
        if svc.s is None or not getattr(svc, "operators", None):
            return None
        engine = svc.d.engine_at(svc.chain.peak())
        return engine if engine in svc.operators else None

    def taken(self) -> set:
        """Every coin a queued request already pays with: this queue's and the fleet's joint claims'."""
        with self.lock:
            out = {s.coin.coin_id() for p in self.queue.values() if p.status == "queued" for s in p.spends}
        if self.extra_taken is not None:
            out |= set(self.extra_taken())
        return out

    def parse_claims(self, claims: list, conds: List[tuple]):
        """Each claim of a request checked against this distributor's claimable root: (requests,
        key claims' public keys, the leaves they sign). Shared by `submit` and the fleet's joint
        claims (flpcr.service.joint), so both hold a claim to exactly the same checks."""
        svc = self.service
        pks, msgs = [], []
        requests: List[ClaimRequest] = []
        seen = set()
        for item in claims:
            if "nfts" in item:
                raise ValueError("claims for NFTs and claims for addresses are separate requests")
            ph = puzzle_hash_of(item.get("address") or item.get("puzzle_hash") or "")
            cid = bytes.fromhex(str(item.get("campaign", "")).removeprefix("0x"))
            if (cid, ph) in seen:
                raise ValueError("a claim appears twice in one request")
            seen.add((cid, ph))
            leaf = next((x for x in svc.claimable(ph)["claims"] if x["campaign"] == cid.hex()), None)
            if leaf is None or leaf["claimable"] <= 0:
                raise ValueError(f"nothing to claim for {ph.hex()[:12]}… in campaign {cid.hex()[:12]}…")
            proof = (leaf["proof"][0], [bytes.fromhex(x) for x in leaf["proof"][1]])
            message = bytes.fromhex(leaf["leaf"])
            if item.get("public_key"):
                pk = PublicKey.from_bytes(bytes.fromhex(str(item["public_key"]).removeprefix("0x")))
                if standard_puzzle_hash(pk) != ph:
                    raise ValueError(f"public key does not own {ph.hex()[:12]}…")
                pks.append(pk)
                msgs.append(message)
                auth = BySignature(pk.to_bytes())
            else:
                want = b"k" + message
                if not any(c[0] == 66 and c[1] == 16 and c[2] == want and c[3] == ph for c in conds):
                    raise ValueError(f"no spend sends the claim message from {ph.hex()[:12]}… (mode 16)")
                auth = ByMessage()
            requests.append(ClaimRequest(cid, ph, leaf["cumulative"], proof, auth))
        return requests, pks, msgs

    # --- claims for NFTs (PROTOTYPE) ------------------------------------------------------------

    @staticmethod
    def _nft_claim(item: dict) -> tuple:
        """(campaign id, launcher ids, the address to pay) as a request names them."""
        cid = bytes.fromhex(str(item.get("campaign", "")).removeprefix("0x"))
        raw = item.get("nfts")
        if len(cid) != 32 or not isinstance(raw, list) or not raw or len(raw) > MAX_REQUEST_NFTS:
            raise ValueError(f"a claim for NFTs names a campaign and 1 to {MAX_REQUEST_NFTS} NFTs")
        nfts = [nft_id_of(str(x)) for x in raw]
        if len(set(nfts)) != len(nfts):
            raise ValueError("an NFT is named twice in one claim")
        return cid, nfts, puzzle_hash_of(str(item.get("to") or ""))

    def nft_terms(self, body: dict) -> dict:
        return self.service.nft_claim_terms(*self._nft_claim(body))

    def _items(self, cid: bytes, nfts: List[bytes], inner: Dict[bytes, bytes], h: int) -> Optional[tuple]:
        """What the claimable root owes each NFT now; None if this host has no proofs for that root."""
        rows = self.service.nft_rows(cid, nfts, h)
        if rows is None:
            return None
        for n, row in zip(nfts, rows):
            if row is None:
                raise ValueError(f"nothing to claim for NFT {n.hex()[:12]}… in campaign {cid.hex()[:12]}…")
        return tuple(Item(n, inner[n], row.cumulative, row.proof) for n, row in zip(nfts, rows))

    @staticmethod
    def nfts_spent(conds: List[tuple], spends: List[CoinSpend], clvm: Clvm) -> Dict[bytes, Tuple[bytes, bytes]]:
        """The NFTs a request spends: launcher id -> (coin id, inner puzzle hash)."""
        singles: Dict[bytes, Tuple[bytes, bytes]] = {}
        for s in spends:
            puzzle = clvm.deserialize(s.puzzle_reveal)
            if bytes(puzzle.tree_hash()) != s.coin.puzzle_hash:
                raise ValueError("a spend reveals a puzzle that is not its coin's")
            # A coin anybody makes at an NFT's puzzle hash is not that NFT: the singleton proves its parent was
            # one, and says which parent (71). That has to be this coin's.
            mine = {70: s.coin.coin_id(), 71: s.coin.parent_coin_info, 72: s.coin.puzzle_hash}
            for c in conds:
                if c[4] == s.coin.coin_id() and ((c[0] in mine and c[1] != mine[c[0]]) or (c[0] == 73 and c[2] != s.coin.amount)):
                    raise ValueError("a spend is not good for the coin it names")
            top = puzzle.uncurry()
            if top is not None and bytes(top.program.tree_hash()) == SINGLETON_MOD and len(top.args) == 2:
                singles[to_bytes(top.args[0].rest().first())] = (s.coin.coin_id(), bytes(top.args[1].tree_hash()))
        return singles

    def parse_nft_claims(self, claims: list, conds: List[tuple], singles: Dict[bytes, Tuple[bytes, bytes]], h: int) -> tuple:
        """A request's claims for NFTs on this distributor, each checked: the NFTs' own coins are spent with it
        (`nfts_spent`), and each consents to exactly this claim and asserts that the reserve pays it. Returns
        (the claims, the messages they use, the announcements they wait for); `settle_nft_claims` then checks
        the request as a whole, over every distributor it claims on."""
        svc = self.service
        d = svc.d
        if not d.has_nft_list:
            raise ValueError("this distributor pays addresses, not NFTs")
        out, says, checks, named = [], set(), set(), set()
        for item in claims:
            cid, nfts, to = self._nft_claim(item)
            if to == d.reserve_ph:  # lost there, and with the right amount it is the reserve's own next coin
                raise ValueError("a claim cannot pay the distributor's own reserve")
            send, check = consent_conditions(d, cid, nfts, to)
            for n in nfts:
                if (cid, n) in named:
                    raise ValueError("an NFT is claimed for twice in one request")
                named.add((cid, n))
                if n not in singles:
                    raise ValueError(f"no spend of NFT {n.hex()[:12]}… comes with the claim: only its holder can claim")
                coin_id = singles[n][0]
                if not any(c[0] == 66 and c[1] == 16 and c[2] == send[2] and c[4] == coin_id for c in conds):
                    raise ValueError(f"NFT {n.hex()[:12]}…'s spend does not agree to this claim")
                if not any(c[0] == 63 and c[1] == check[1] and c[4] == coin_id for c in conds):
                    # Without it the message could be used up by somebody else's coin, and the claim not paid.
                    raise ValueError(f"NFT {n.hex()[:12]}…'s spend does not assert that the reserve pays the claim")
                says.add((coin_id, send[2]))
            checks.add(check[1])
            items = self._items(cid, nfts, {n: singles[n][1] for n in nfts}, h)
            if items is None:
                raise ValueError(svc.s.mismatch or "no proofs for this root")
            out.append(NftClaimRequest(to, items, cid))
        if len(named) > MAX_REQUEST_NFTS:
            raise ValueError(f"a request claims for at most {MAX_REQUEST_NFTS} NFTs")
        return out, says, checks

    def settle_nft_claims(self, parts: List[tuple], conds: List[tuple], spends: List[CoinSpend], h: int) -> tuple:
        """(each part's claims, the height the request expires at or None). `parts` is what `parse_nft_claims`
        returned on each distributor. An NFT is spent once however many claims it agrees to, so what the spends
        cost counts once, on the first claim."""
        says, checks = {x for _, s, _ in parts for x in s}, {x for _, _, c in parts for x in c}
        expires = self._stands_alone(conds, says, checks, h)
        claims = [list(c) for c, _, _ in parts]
        claims[0][0] = replace(claims[0][0], own_cost=self.service.d.spend_cost(spends))
        if sum(c.cost for part in claims for c in part) > MAX_REQUEST_COST:
            raise ValueError("the request is more than one transaction holds: claim for fewer campaigns or NFTs at once")
        return claims, expires

    @staticmethod
    def _stands_alone(conds: List[tuple], says: set, checks: set, h: int) -> Optional[int]:
        """What the request's own spends ask of the bundle is in the bundle: a claim that waits for something
        else would be refused by the chain, and hold up everyone it was sent with. Returns the height it
        expires at, if it names one: `run_batch` drops it then, before it is sent with others."""
        coins, puzzles = {c[4] for c in conds}, {c[3] for c in conds if c[0] not in (51, AGG_SIG_ME, AGG_SIG_UNSAFE)}
        expires = None
        made = {hashlib.sha256(c[3] + c[1]).digest() for c in conds if c[0] == 62}
        made_by_coin = {hashlib.sha256(c[4] + c[1]).digest() for c in conds if c[0] == 60}
        for c in conds:
            if c[0] == 66 and (c[1] != 16 or (c[4], c[2]) not in says):
                raise ValueError("a spend sends a message this claim does not use")
            if c[0] == 67:
                raise ValueError("a spend waits for a message that does not come with the claim")
            if (c[0] == 63 and c[1] not in made | checks) or (c[0] == 61 and c[1] not in made_by_coin):
                raise ValueError("a spend asserts an announcement that does not come with the claim")
            if (c[0] == 64 and c[1] not in coins) or (c[0] == 65 and c[1] not in puzzles):
                raise ValueError("a spend needs another spend that does not come with the claim")
            if 43 <= c[0] <= 48:
                raise ValueError("a spend asks for a kind of signature this service does not check")
            if 80 <= c[0] <= 82 or 84 <= c[0] <= 86:
                raise ValueError("a claim's time limit is a block height (ASSERT_BEFORE_HEIGHT_ABSOLUTE)")
            if c[0] == 83 and int.from_bytes(c[1], "big", signed=True) >= h:
                raise ValueError("the claim is not good yet")
            if c[0] == 87:
                limit = int.from_bytes(c[1], "big", signed=True)
                expires = limit if expires is None else min(expires, limit)
        if expires is not None and expires <= h + 1:
            raise ValueError("the claim has expired; claim again")
        return expires

    def _refresh(self, p: Pending, h: int) -> bool:
        """An NFT claim names no root or amount: give it the claimable root's now. False: not in this batch."""
        try:
            fresh = self.refreshed(p.claims, h)
        except ValueError as e:
            p.status, p.detail = "refused", str(e)
            return False
        if fresh is None:
            p.detail = NO_PROOFS
            return False
        p.claims = fresh
        return True

    def refreshed(self, claims: list, h: int) -> Optional[list]:
        """The claims with what the root claimable at `h` owes; None if this host has no proofs for it."""
        fresh = []
        for c in claims:
            if isinstance(c, NftClaimRequest):
                items = self._items(c.campaign_id, [i.nft for i in c.items], {i.nft: i.inner for i in c.items}, h)
                if items is None:
                    return None
                c = replace(c, items=items)
            fresh.append(c)
        return fresh

    def least_fee(self, claims: list) -> int:
        return sum(MIN_FEE_PER_COST * c.cost if isinstance(c, NftClaimRequest) else self.fee_per_claim for c in claims)

    @staticmethod
    def claim_row(c) -> dict:
        """A claim as a request's status shows it."""
        if isinstance(c, NftClaimRequest):
            return {"campaign": c.campaign_id.hex(), "to": c.to.hex(), "nfts": [i.nft.hex() for i in c.items]}
        return {"campaign": c.campaign_id.hex(), "puzzle_hash": c.puzzle_hash.hex(), "cumulative": c.cumulative}

    @staticmethod
    def bundle_signers(conds: List[tuple], network: str):
        """The bundle's own signatures: every AGG_SIG its spends require, and nothing else."""
        req_pks, req_msgs = [], []
        extra = ADDITIONAL_DATA[network]
        for coin_id, op, pk, msg in [(c[4], c[0], c[1], c[2]) for c in conds if c[0] in (AGG_SIG_ME, AGG_SIG_UNSAFE)]:
            req_pks.append(PublicKey.from_bytes(pk))
            req_msgs.append(msg + coin_id + extra if op == AGG_SIG_ME else msg)
        return req_pks, req_msgs

    def submit(self, body: dict) -> dict:
        clvm = Clvm()
        svc = self.service
        claims = body.get("claims") or []
        if not claims or len(claims) > MAX_REQUEST_CLAIMS:
            raise ValueError(f"a request carries 1 to {MAX_REQUEST_CLAIMS} claims")
        spends, bundle_sig = _bundle(clvm, body.get("spend_bundle"))
        combined = bundle_sig is None  # the leaves' and the fee spend's signatures in one aggregate
        conds = self._conditions(clvm, spends)
        expires = None
        if any("nfts" in c for c in claims):
            if not all("nfts" in c for c in claims):
                raise ValueError("claims for NFTs and claims for addresses are separate requests")
            h, pks, msgs = svc.chain.peak(), [], []
            part = self.parse_nft_claims(claims, conds, self.nfts_spent(conds, spends, clvm), h)
            (requests,), expires = self.settle_nft_claims([part], conds, spends, h)
        else:
            requests, pks, msgs = self.parse_claims(claims, conds)
        req_pks, req_msgs = self.bundle_signers(conds, svc.network)
        claim_sig = Signature.infinity()
        if combined:
            claim_sig = Signature.from_bytes(bytes.fromhex(str(body.get("signature", "")).removeprefix("0x")))
            if not PublicKey.aggregate_verify(pks + req_pks, msgs + req_msgs, claim_sig):
                raise ValueError("the combined signature does not verify over the claim leaves and the fee spend")
            bundle_sig = Signature.infinity()
        else:
            if pks:
                claim_sig = Signature.from_bytes(bytes.fromhex(str(body.get("signature", "")).removeprefix("0x")))
                if not PublicKey.aggregate_verify(pks, msgs, claim_sig):
                    raise ValueError("the claim signature does not verify")
            if req_pks and not PublicKey.aggregate_verify(req_pks, req_msgs, bundle_sig):
                raise ValueError("the spend bundle's signature does not verify")
            if not req_pks and spends and not bundle_sig.is_infinity():
                raise ValueError("the spend bundle carries a signature its spends do not ask for")
        ids = [s.coin.coin_id() for s in spends]
        if len(set(ids)) != len(ids):
            raise ValueError("a coin is spent twice in one request")
        taken = self.taken()
        for cid in ids:
            if cid in taken:  # one coin, one request: two would be a double spend in their batch
                raise ValueError(f"coin {cid.hex()[:12]}… already pays for another queued request")
            if not svc.chain.unspent(cid):
                raise ValueError(f"coin {cid.hex()[:12]}… is not an unspent coin on chain")
        if any(c[0] == 51 and c[2] < 0 for c in conds):
            raise ValueError("a spend creates a coin with a negative amount")
        fee = sum(s.coin.amount for s in spends) - sum(c[2] for c in conds if c[0] == 51)
        need = self.least_fee(requests)
        if fee < need:
            raise ValueError(f"the bundle pays a fee of {fee:,} mojos; {len(requests)} claim(s) need {need:,}")
        to = self.root_fee_to() if self.root_fee else None
        if to is not None:
            paid = sum(c[2] for c in conds if c[0] == 51 and c[1] == to)
            if paid < self.root_fee:
                raise ValueError(f"a claim pays a root fee of {self.root_fee:,} mojos to the operator "
                                 f"({to.hex()[:12]}…) beside the network fee; this one pays {paid:,}")
        pending = Pending(secrets.token_hex(8), requests, Signature.aggregate([claim_sig, bundle_sig]), spends, fee, expires=expires)
        with self.lock:
            taken = {s.coin.coin_id() for p in self.queue.values() if p.status == "queued" for s in p.spends}
            taken |= set(self.extra_taken()) if self.extra_taken is not None else set()
            if taken & set(ids):  # checked again under the lock: two submits may race
                raise ValueError("a coin of this request already pays for another queued request")
            self.queue[pending.id] = pending
        return {"request": pending.id, "status": pending.status, "claims": len(requests), "fee": fee}

    @staticmethod
    def _conditions(clvm: Clvm, spends: List[CoinSpend]) -> List[tuple]:
        """(op, a, b, c, coin id) per condition: SEND_MESSAGE as (66, mode, message, sender ph),
        CREATE_COIN as (51, ph, amount), AGG_SIG as (op, pk, message)."""
        out = []
        for s in spends:
            ran = clvm.deserialize(s.puzzle_reveal).run(clvm.deserialize(s.solution), MAX_COST, False)
            for cond in to_list(ran.value):
                items = to_list(cond) if cond.is_pair() else []
                if not items or not items[0].is_atom():
                    continue
                op = to_int(items[0])
                if op == 66 and len(items) >= 3:
                    out.append((66, to_int(items[1]), to_bytes(items[2]), s.coin.puzzle_hash, s.coin.coin_id()))
                elif op == 51 and len(items) >= 3:
                    out.append((51, to_bytes(items[1]), to_int(items[2]), None, s.coin.coin_id()))
                elif op in (60, 61, 62, 63) and len(items) >= 2:  # announcements: (op, message or id, None, ph, coin id)
                    out.append((op, to_bytes(items[1]), None, s.coin.puzzle_hash, s.coin.coin_id()))
                elif op == 73 and len(items) >= 2:
                    out.append((op, None, to_int(items[1]), s.coin.puzzle_hash, s.coin.coin_id()))
                elif op in (64, 65, 70, 71, 72, 83, 87) and len(items) >= 2:  # a spend beside it, its own coin, or a height
                    out.append((op, to_bytes(items[1]), None, s.coin.puzzle_hash, s.coin.coin_id()))
                elif op == 67 or 43 <= op <= 48 or 80 <= op <= 86:
                    out.append((op, None, None, s.coin.puzzle_hash, s.coin.coin_id()))
                elif op in (AGG_SIG_ME, AGG_SIG_UNSAFE) and len(items) >= 3:
                    out.append((op, to_bytes(items[1]), to_bytes(items[2]), None, s.coin.coin_id()))
        return out

    def status_of(self, request_id: str) -> Optional[dict]:
        p = self.queue.get(request_id)
        if p is None:
            return None
        return {"request": p.id, "status": p.status, "detail": p.detail, "height": p.height,
                "claims": [self.claim_row(c) for c in p.claims]}

    # --- batching -----------------------------------------------------------------------

    def run_batch(self, wait: float = CLAIM_WAIT_SECONDS, poll: float = 15) -> Optional[dict]:
        """Pay every queued request that fits one bundle. Returns what was pushed, or None."""
        svc = self.service
        with self.lock:
            queued = [p for p in self.queue.values() if p.status == "queued"]
        if not queued:
            return None
        with svc.write_lock:  # one builder at a time; reads take only `svc.lock`, never this
            # Taken again under the lock: another batch (the loop's, or a kick's) may have paid
            # some of these while this one waited, and their fee coins are spent now. Checked
            # below against the chain, a paid request would read as refused.
            with self.lock:
                queued = [p for p in self.queue.values() if p.status == "queued"]
            if not queued:
                return None
            if svc.lease.busy():  # a quoted create holds the singleton; the queue waits
                return None
            try:
                svc.follow()  # another builder may have moved the singleton: build on the chain's state
                if svc.root_waits():
                    print("claims: a root is due; waiting for the node to show the last claim", flush=True)
                    return None
                d = svc.d
                h = svc.chain.spend_height()
            except NodeTrails as e:  # the requests stay queued; the next pass reads the node again
                print(f"claims: {e}", flush=True)
                return None
            for p in queued:  # a coin spent since intake would fail the whole bundle
                gone = next((s.coin.coin_id() for s in p.spends if svc.chain.spent(s.coin.coin_id())), None)
                if gone is not None:
                    p.status, p.detail = "refused", f"coin {gone.hex()[:12]}… was spent after the request was queued"
                elif p.expires is not None and h >= p.expires:
                    p.status, p.detail = "refused", f"the claim expired at height {p.expires:,}; claim again"
            queued = [p for p in queued if p.status == "queued" and self._refresh(p, h)]
            fresh = [p for p in queued if not p.suspect]
            # Suspects go alone, oldest first, so the chain's verdict names one request.
            take = fresh if fresh else sorted((p for p in queued if p.suspect), key=lambda p: p.at)[:1]
            while take:
                batch = d.sequence(h, [c for p in take for c in p.claims])
                placed = {c.key for c in batch.placed}
                bad = {r.key for r, _ in batch.rejected}
                for p in take:
                    if any(c.key in bad for c in p.claims):
                        p.status, p.detail = "refused", "the claim leaf refused it (already claimed, or the root moved on)"
                partial = [p for p in take if p.status == "queued" and not all(c.key in placed for c in p.claims)]
                if not partial and not bad:
                    break
                take = [p for p in take if p.status == "queued" and p not in partial]  # the rest wait for the next batch
            if not take:
                return None
            spends = list(batch.spends) + [s for p in take for s in p.spends]
            # Block builders skip a bundle whose fee is under the floor for its whole cost, and the
            # singleton waits on it meanwhile: a request that pays less than its share (rounded up,
            # so that if every one pays its share the bundle does) is refused here. The least per
            # claim covers a wallet's; a request with costlier spends (a lock's) meets it here.
            cost = d.spend_cost(spends)
            if sum(p.fee for p in take) < MIN_FEE_PER_COST * cost:
                count = sum(p.weight for p in take)
                for p in take:
                    share = -(-cost * p.weight // count)
                    if p.fee < MIN_FEE_PER_COST * share:
                        p.status, p.detail = "refused", (
                            f"its fee of {p.fee:,} mojos is under the network's floor of {MIN_FEE_PER_COST} mojos "
                            f"per cost for its {share:,} cost; claim again with a higher fee")
                return {"pushed": False, "error": "a request's fee is under the network's floor", "retry": True}
            signature = Signature.aggregate([p.signature for p in take])
            last = batch.generations[-1]
            successor = d.successor_coin(last)
            try:
                svc.chain.push(spends, signature, peers=True)
            except NodeBusy as e:  # the node's state, not the requests': they stay queued as they are
                for p in take:
                    p.detail = f"the node is not taking transactions yet; it is pushed again shortly ({e})"
                return {"pushed": False, "error": str(e), "retry": True}
            except PushRefused as e:
                if len(take) == 1 and take[0].suspect:
                    p = take[0]
                    p.solo_refusals += 1
                    if p.solo_refusals >= SOLO_TRIES:
                        p.status, p.detail = "refused", f"the chain refuses this request on its own: {e}"
                    else:
                        p.detail = f"refused alone, one more try: {e}"
                else:
                    for p in take:  # one of them may be the cause: each goes alone from here
                        p.suspect, p.detail = True, f"its batch was refused; it will be pushed alone: {e}"
                svc.reread()  # the distributor may have moved under us; rebuild from chain
                return {"pushed": False, "error": str(e)}
            try:
                def note(text: str) -> None:
                    for p in take:
                        p.detail = text
                at = svc._wait_pushed(spends, signature, successor.coin_id(), wait, poll, note=note, peers=True)
            except RuntimeError as e:
                for p in take:
                    p.detail = f"pushed but not confirmed, will retry: {e}"
                svc.reread()
                return {"pushed": False, "error": str(e)}
            with svc.lock:
                d.apply_batch(batch)
                svc.record_claims(batch.placed, at)
            for p in take:
                p.status, p.height, p.detail = "confirmed", at, None
            return {"pushed": True, "requests": len(take), "claims": len(batch.placed),
                    "generations": len(batch.generations), "height": at}

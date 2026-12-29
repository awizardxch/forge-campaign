"""Joint claims: one holder's rewards from several distributors, paid in ONE bundle.

Owner, 2026-11-29: "the top claim button should claim both rewards in 1 transaction". Each reward
is paid by its own distributor (one singleton per reward asset), and each distributor's sequencer
builds, pushes and confirms its own batch (flpcr.service.sequencer). A pair paying two rewards
therefore took two wallet approvals and two transactions. A joint claim is one request across the
fleet's distributors:

    {"parts": [{"distributor": hex, "claims": [<as POST /api/v1/claims>]}, ...],
     "signature": hex,                       # ONE aggregate: every leaf of every part, and the fee spend
     "spend_bundle": {"coin_spends": [...]}} # one fee spend: the network fee, and each part's root fee

Every claim is checked exactly as an ordinary request's is (ClaimSequencer.parse_claims), the one
signature against every leaf and every signature the fee spend needs, the fee against every part's
claims, and the root fee against every part's operator. Then the joint claim takes each
distributor's write lock (in launcher-id order, so it never deadlocks against another joint claim),
builds each distributor's batch on its own current chain state, and pushes every batch's spends
with the one fee spend as one bundle: the chain takes all of it or none of it. Once it confirms,
each distributor applies its own batch.

Claims for NFTs (flpcr.service.sequencer) join the same way, in a joint claim of their own: one spend of the
NFT agrees to its claim on each distributor and asserts that each reserve pays, so an NFT that earned several
reward coins is spent and signed for once. The amounts are read again when the bundle is built, so a new root
landing first only pays more. The leaf needs nothing for this: it asks for its own message, whatever else the
NFT's spend says.

A joint claim rides alone: it is never mixed with a distributor's queued requests, so a refusal
names it. A coin it pays with is held against every queue (ClaimSequencer.extra_taken).
"""

from __future__ import annotations

import secrets
import threading
import time
import traceback
from contextlib import ExitStack
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from chia_wallet_sdk import Clvm, CoinSpend, PublicKey, Signature

from ..chain.node_reader import NodeTrails
from .chain import NodeBusy, PushRefused
from .sequencer import CLAIM_WAIT_SECONDS, MAX_REQUEST_CLAIMS, MAX_REQUEST_NFTS, MIN_FEE_PER_COST, NO_PROOFS, ClaimSequencer, _bundle

# Distributors in one joint claim. Claim all gathers every pair's rewards, one distributor per reward
# asset (owner, 2026-12-22: nine were refused at the old 8), so only the claims bound it: each part
# carries at least one, and MAX_REQUEST_CLAIMS at CLAIM_COST each is 5.12B cost, under the 5.5B a
# mempool takes in one transaction.
MAX_PARTS = MAX_REQUEST_CLAIMS
BUSY_RETRIES = 20  # a node not taking transactions, or a create holding a singleton: tries before refusing
RETRY_SECONDS = 15


@dataclass
class JointPending:
    id: str
    parts: List[tuple]  # (launcher id, [ClaimRequest or NftClaimRequest])
    signature: Signature
    spends: List[CoinSpend]
    fee: int
    status: str = "queued"
    detail: Optional[str] = None
    height: Optional[int] = None
    expires: Optional[int] = None  # claims for NFTs: the chain refuses their spends from this height
    at: float = field(default_factory=time.time)


class JointClaims:
    def __init__(self, fleet, wait: float = CLAIM_WAIT_SECONDS, poll: float = 15, retry_seconds: float = RETRY_SECONDS):
        self.fleet = fleet
        self.wait, self.poll, self.retry_seconds = wait, poll, retry_seconds
        self.queue: Dict[str, JointPending] = {}
        self.lock = threading.Lock()

    def taken(self) -> set:
        """Coins a joint claim not yet settled pays with (every sequencer refuses them)."""
        with self.lock:
            return {s.coin.coin_id() for p in self.queue.values() if p.status == "queued" for s in p.spends}

    # --- intake ---------------------------------------------------------------------------

    def submit(self, body: dict, run: bool = True) -> dict:
        fleet = self.fleet
        raw_parts = body.get("parts")
        if not isinstance(raw_parts, list) or not raw_parts or len(raw_parts) > MAX_PARTS:
            raise ValueError(f"a joint claim carries 1 to {MAX_PARTS} parts, one per distributor")
        clvm = Clvm()
        spends, bundle_sig = _bundle(clvm, body.get("spend_bundle"))
        if bundle_sig is not None and not bundle_sig.is_infinity():
            raise ValueError("a joint claim carries ONE signature, in `signature`: the leaves' and the fee spend's together")
        if not spends:
            raise ValueError("a joint claim pays its fee with a spend of the claimant's own coin")
        conds = ClaimSequencer._conditions(clvm, spends)
        parts, hosted, pks, msgs = [], [], [], []
        total, expires = 0, None
        kinds = {isinstance(c, dict) and "nfts" in c for part in raw_parts for c in part.get("claims") or []}
        if len(kinds) > 1:
            raise ValueError("claims for NFTs and claims for addresses are separate requests")
        for_nfts = True in kinds
        if for_nfts:
            peak, singles, checked = fleet.chain.peak(), ClaimSequencer.nfts_spent(conds, spends, clvm), []
        for part in raw_parts:
            lid = bytes.fromhex(str(part.get("distributor", "")).removeprefix("0x"))
            h = fleet.get(lid) if len(lid) == 32 else None
            if h is None or h.service.s is None:
                raise ValueError(f"this service hosts no distributor {lid.hex()[:12]}…")
            if any(x.launcher_id == lid for x in hosted):
                raise ValueError("a distributor appears twice in one joint claim")
            claims = part.get("claims") or []
            if not claims:
                raise ValueError("a part of a joint claim carries at least one claim")
            if for_nfts:
                checked.append(h.sequencer.parse_nft_claims(claims, conds, singles, peak))
                requests, p, m = checked[-1][0], [], []
            else:
                requests, p, m = h.sequencer.parse_claims(claims, conds)
            total += len(requests)
            hosted.append(h)
            parts.append((lid, requests))
            pks += p
            msgs += m
        if total > MAX_REQUEST_CLAIMS:
            raise ValueError(f"a joint claim carries at most {MAX_REQUEST_CLAIMS} claims")
        if for_nfts:
            if len({i.nft for _, reqs in parts for c in reqs for i in c.items}) > MAX_REQUEST_NFTS:
                raise ValueError(f"a request claims for at most {MAX_REQUEST_NFTS} NFTs")
            settled, expires = hosted[0].sequencer.settle_nft_claims(checked, conds, spends, peak)
            parts = [(lid, reqs) for (lid, _), reqs in zip(parts, settled)]
        req_pks, req_msgs = ClaimSequencer.bundle_signers(conds, fleet.network)
        try:
            sig = Signature.from_bytes(bytes.fromhex(str(body.get("signature", "")).removeprefix("0x")))
        except Exception as e:  # noqa: BLE001
            raise ValueError("signature is 96 bytes of hex") from e
        if not PublicKey.aggregate_verify(pks + req_pks, msgs + req_msgs, sig):
            raise ValueError("the signature does not verify over every part's claim leaves and the fee spend")
        ids = [s.coin.coin_id() for s in spends]
        if len(set(ids)) != len(ids):
            raise ValueError("a coin is spent twice in one request")
        taken = set(self.taken())
        for h in hosted:
            taken |= h.sequencer.taken()
        for cid in ids:
            if cid in taken:
                raise ValueError(f"coin {cid.hex()[:12]}… already pays for another queued request")
            if not fleet.chain.unspent(cid):
                raise ValueError(f"coin {cid.hex()[:12]}… is not an unspent coin on chain")
        if any(c[0] == 51 and c[2] < 0 for c in conds):
            raise ValueError("a spend creates a coin with a negative amount")
        fee = sum(s.coin.amount for s in spends) - sum(c[2] for c in conds if c[0] == 51)
        need = sum(h.sequencer.least_fee(reqs) for h, (_, reqs) in zip(hosted, parts))
        if fee < need:
            raise ValueError(f"the bundle pays a fee of {fee:,} mojos; {total} claim(s) need {need:,}")
        # Each part's root fee, to its own operator; parts with one operator pay it the sum.
        owed: Dict[bytes, int] = {}
        for h in hosted:
            to = h.sequencer.root_fee_to() if h.sequencer.root_fee else None
            if to is not None:
                owed[to] = owed.get(to, 0) + h.sequencer.root_fee
        for to, amount in owed.items():
            paid = sum(c[2] for c in conds if c[0] == 51 and c[1] == to)
            if paid < amount:
                raise ValueError(f"these claims pay a root fee of {amount:,} mojos to the operator "
                                 f"({to.hex()[:12]}…) beside the network fee; this one pays {paid:,}")
        pending = JointPending(secrets.token_hex(8), parts, sig, spends, fee, expires=expires)
        with self.lock:
            if {s.coin.coin_id() for p in self.queue.values() if p.status == "queued" for s in p.spends} & set(ids):
                raise ValueError("a coin of this request already pays for another queued request")
            self.queue[pending.id] = pending
        if run:
            threading.Thread(target=self._run_logged, args=(pending,), daemon=True, name="flpcr-joint-claim").start()
        return {"request": pending.id, "status": pending.status, "claims": total, "parts": len(parts), "fee": fee}

    def status_of(self, request_id: str) -> Optional[dict]:
        p = self.queue.get(request_id)
        if p is None:
            return None
        return {"request": p.id, "status": p.status, "detail": p.detail, "height": p.height,
                "parts": [{"distributor": lid.hex(),
                           "claims": [ClaimSequencer.claim_row(c) for c in reqs]} for lid, reqs in p.parts]}

    # --- settling -------------------------------------------------------------------------

    def _run_logged(self, p: JointPending) -> None:
        try:
            out = self.run(p)
            print(f"joint claim {p.id}: {out}", flush=True)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            p.status, p.detail = "refused", f"{type(e).__name__}: {e}"

    def run(self, p: JointPending) -> dict:
        """Push the joint claim, retrying while a node is busy or a create holds a singleton; then
        wait for it and apply each distributor's batch. Returns what happened."""
        for attempt in range(BUSY_RETRIES):
            out = self._attempt(p)
            if not out.get("retry"):
                return out
            p.detail = out.get("error")
            time.sleep(self.retry_seconds)
        p.status = "refused"
        p.detail = f"not pushed after {BUSY_RETRIES} tries: {p.detail}; claim again"
        return {"pushed": False, "error": p.detail}

    def _attempt(self, p: JointPending) -> dict:
        fleet = self.fleet
        hosted = []
        for lid, _ in p.parts:
            h = fleet.get(lid)
            if h is None:
                p.status, p.detail = "refused", f"distributor {lid.hex()[:12]}… is no longer hosted here"
                return {"pushed": False, "error": p.detail}
            hosted.append(h)
        order = sorted(range(len(hosted)), key=lambda i: hosted[i].launcher_id)
        with ExitStack() as stack:
            for i in order:  # always the same order: two joint claims never wait on each other's lock
                lock = hosted[i].service.write_lock
                if not lock.acquire(blocking=False):
                    # Another transaction on this distributor (a root post, a claim batch) is waiting
                    # for its block. Said, so the claimant's page shows why nothing has been pushed
                    # (owner, 2026-12-18: a claim showed only "waiting for a block" for 15 minutes).
                    p.detail = ("waiting its turn: another transaction on a distributor it claims from is "
                                "waiting for a block; nothing of yours is pushed yet")
                    lock.acquire()
                stack.callback(lock.release)
            if any(h.service.lease.busy() for h in hosted):
                return {"pushed": False, "retry": True, "error": "a campaign create holds a distributor; waiting"}
            batches = []
            try:
                for h in hosted:
                    h.service.follow()
                if any(h.service.root_waits() for h in hosted):
                    return {"pushed": False, "retry": True, "error": "a root is due; waiting for the node to show the last claim"}
                height = hosted[0].service.chain.spend_height()
            except NodeTrails as e:
                return {"pushed": False, "retry": True, "error": str(e)}
            if p.expires is not None and height >= p.expires:
                p.status, p.detail = "refused", f"the claim expired at height {p.expires:,}; claim again"
                return {"pushed": False, "error": p.detail}
            try:
                fresh = [h.sequencer.refreshed(reqs, height) for h, (_, reqs) in zip(hosted, p.parts)]
            except ValueError as e:
                p.status, p.detail = "refused", f"{e}; nothing was spent"
                return {"pushed": False, "error": p.detail}
            if any(reqs is None for reqs in fresh):
                return {"pushed": False, "retry": True, "error": NO_PROOFS}
            p.parts = [(lid, reqs) for (lid, _), reqs in zip(p.parts, fresh)]
            for h, (_, reqs) in zip(hosted, p.parts):
                svc = h.service
                gone = next((s.coin.coin_id() for s in p.spends if svc.chain.spent(s.coin.coin_id())), None)
                if gone is not None:
                    p.status, p.detail = "refused", f"coin {gone.hex()[:12]}… was spent after the request was queued"
                    return {"pushed": False, "error": p.detail}
                batch = svc.d.sequence(height, list(reqs))
                if batch.rejected or len(batch.placed) != len(reqs):
                    p.status, p.detail = "refused", ("a claim leaf refused it (already claimed, or the root moved on); "
                                                     "nothing was spent, claim again")
                    return {"pushed": False, "error": p.detail}
                batches.append(batch)
            spends = [s for b in batches for s in b.spends] + list(p.spends)
            first = hosted[0].service
            cost = first.d.spend_cost(spends)
            if p.fee < MIN_FEE_PER_COST * cost:
                p.status, p.detail = "refused", (
                    f"its fee of {p.fee:,} mojos is under the network's floor of {MIN_FEE_PER_COST} mojos per cost "
                    f"for its {cost:,} cost; claim again with a higher fee")
                return {"pushed": False, "error": p.detail}
            successors = [h.service.d.successor_coin(b.generations[-1]) for h, b in zip(hosted, batches)]
            try:
                first.chain.push(spends, p.signature, peers=True)
            except NodeBusy as e:
                return {"pushed": False, "retry": True, "error": f"the node is not taking transactions yet: {e}"}
            except PushRefused as e:
                p.status, p.detail = "refused", f"the chain refused the joint claim: {e}"
                for h in hosted:
                    h.service.reread()
                return {"pushed": False, "error": p.detail}
            p.detail = "pushed; waiting for a block"
            heights = []
            pushed_spends, signature = spends, p.signature

            def note(text: str) -> None:
                p.detail = text
            try:
                # One bundle: the first successor is waited on (and the bundle kept in the mempool,
                # FlpcrService._wait_pushed); the others land in the same block.
                for i, (h, successor) in enumerate(zip(hosted, successors)):
                    if i == 0:
                        heights.append(h.service._wait_pushed(pushed_spends, signature, successor.coin_id(),
                                                              self.wait, self.poll, note=note, peers=True))
                    else:
                        heights.append(h.service._wait(successor.coin_id(), max(self.poll * 4, 60), self.poll,
                                                       peers=True))
            except RuntimeError as e:
                p.status, p.detail = "refused", f"pushed but not confirmed: {e}; check your wallet, then claim again"
                for h in hosted:
                    h.service.reread()
                return {"pushed": False, "error": p.detail}
            for h, b, at in zip(hosted, batches, heights):
                with h.service.lock:
                    h.service.d.apply_batch(b)
                    h.service.record_claims(b.placed, at)
        p.status, p.height, p.detail = "confirmed", max(heights), None
        return {"pushed": True, "parts": len(hosted), "claims": sum(len(r) for _, r in p.parts), "height": p.height}


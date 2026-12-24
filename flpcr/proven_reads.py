"""Coin records proved to be as new as the height the node gave.

A root pays for every block up to the node's own height less FLPCR_ROOT_MARGIN, from coin records that
node answers. The two can disagree: coinset is several servers, not all at one height, and an index of
coins may trail the blocks beside it. A record that trails says "unspent" of a coin that has moved, with
nothing to show it, and the root would pay whoever held it before.

So each request for coin records also asks for one coin that must be in an up-to-date answer: the reward
coin of a transaction block at or past the height the answer has to cover. Its name follows from the
block. An answer that has the coin has every block up to it; one that lacks it trails, and is asked for
again, then refused. The coin goes in the same request because the next one may reach another server.

`CurrentReads` is an `Rpc`, so the crawls use it unchanged. What the answers of get_puzzle_and_solution
say never changes, and those are passed through.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable, List, Optional

from chia_wallet_sdk import Coin

from .chain.node_reader import NodeTrails
from .lp_crawl import Rpc

TRIES = 3  # coinset may answer the next ask from another server
PAUSE = 2.0  # seconds between them

# A puzzle hash's whole history cannot be asked for beside a farmer's, which may hold millions of coins.
# It is read alone, and its newest blocks again beside the proof: this many (about 5 hours).
RECENT_BLOCKS = 1000


def _hex(value: str) -> bytes:
    return bytes.fromhex(value.removeprefix("0x"))


def _coin(c: dict) -> Coin:
    return Coin(_hex(c["parent_coin_info"]), _hex(c["puzzle_hash"]), int(c["amount"]))


def _name(rec: dict) -> bytes:
    return _coin(rec["coin"]).coin_id()


@dataclass(frozen=True)
class Proof:
    through: int  # an answer that has `coin` has every block up to here
    height: int  # the block that made it
    coin: Coin

    def shown_by(self, records: List[dict]) -> bool:
        name = self.coin.coin_id()  # a reward coin's parent spells out its block's height: no other block makes it
        return any(_name(r) == name for r in records)


def find_proof(rpc: Rpc, peak: int, margin: int) -> Proof:
    """The proof for every block up to `peak - margin`: the first transaction block from there on, so that
    servers a few blocks apart all pass. Blocks between two transaction blocks make and spend no coins, so
    with none up to `peak`, the last one before proves them all."""
    low = max(0, peak - margin)
    blocks = rpc("get_block_records", {"start": low, "end": peak + 1}).get("block_records") or []
    for b in sorted(blocks, key=lambda b: int(b["height"])):
        if low <= int(b["height"]) <= peak and b.get("reward_claims_incorporated"):
            return Proof(int(b["height"]), int(b["height"]), _coin(b["reward_claims_incorporated"][0]))
    if {int(b["height"]) for b in blocks} >= set(range(low, peak + 1)):  # all of them seen, and none made a coin
        first = next(b for b in blocks if int(b["height"]) == low)
        b = rpc("get_block_record_by_height", {"height": int(first["prev_transaction_block_height"])})["block_record"]
        if b.get("reward_claims_incorporated"):
            return Proof(peak, int(b["height"]), _coin(b["reward_claims_incorporated"][0]))
    raise NodeTrails(f"the node gives height {peak} and does not show the blocks up to it")


class CurrentReads:
    """`rpc`, its coin records proved. Reading the node's height through it (get_blockchain_state) sets
    what later answers must show: every block up to that height less `margin`.

    `strict`: an answer that trails raises NodeTrails. Else it is returned, and `through` says None until
    the next `begin`: for a view that may be old, as long as nothing is paid by it."""

    def __init__(self, rpc: Rpc, margin: int, strict: bool = True, sleep: Callable[[float], None] = time.sleep):
        self.rpc, self.margin, self.strict, self.sleep = rpc, max(0, margin), strict, sleep
        self._proof: Optional[Proof] = None
        self._lost = False
        self._lock = threading.Lock()

    @property
    def through(self) -> Optional[int]:
        """Every coin record answered since `begin` holds all blocks up to here; None when one did not."""
        return None if self._lost or self._proof is None else self._proof.through

    def begin(self) -> None:
        """Start a new round of reads, proved to the node's height now."""
        with self._lock:
            self._proof, self._lost = None, False
        try:
            self("get_blockchain_state", {})
        except Exception:  # noqa: BLE001 -- no proof to be had: the reads say themselves whether the node is there
            if self.strict:
                raise
            self._lost = True

    def _raise_to(self, peak: int) -> None:
        with self._lock:
            if self._proof is None or self._proof.through < peak - self.margin:
                self._proof = find_proof(self.rpc, peak, self.margin)

    def __call__(self, endpoint: str, body: dict) -> dict:
        if endpoint == "get_blockchain_state":
            out = self.rpc(endpoint, body)
            self._raise_to(int(out["blockchain_state"]["peak"]["height"]))
            return out
        if endpoint == "get_coin_record_by_name":
            out = self._proved("get_coin_records_by_names", {"names": [body["name"]], "include_spent_coins": True})
            if not out["coin_records"]:
                raise RuntimeError(f"{endpoint}: coin {body['name']} not found")
            return {"success": True, "coin_record": out["coin_records"][0]}
        if endpoint in ("get_coin_records_by_names", "get_coin_records_by_parent_ids"):
            return self._proved(endpoint, body)
        if endpoint == "get_coin_records_by_puzzle_hash" and body.get("include_spent_coins"):
            return self._by_puzzle_hash(body)
        return self.rpc(endpoint, body)

    def _by_puzzle_hash(self, body: dict) -> dict:
        records = {_name(r): r for r in self.rpc("get_coin_records_by_puzzle_hash", body).get("coin_records") or []}
        recent = self._proved("get_coin_records_by_puzzle_hashes", {"puzzle_hashes": [body["puzzle_hash"]], "include_spent_coins": True})
        records.update((_name(r), r) for r in recent["coin_records"])
        return {"success": True, "coin_records": list(records.values())}

    def _proved(self, endpoint: str, body: dict) -> dict:
        if self._proof is None and not self._lost:
            self("get_blockchain_state", {})
        if self._lost:  # this round proves nothing any more: just read
            out = self.rpc(endpoint, body)
            return {**out, "coin_records": out.get("coin_records") or []}
        proof = self._proof
        c = proof.coin
        extra, asked = {
            "get_coin_records_by_names": (c.coin_id(), "names"),
            "get_coin_records_by_parent_ids": (c.parent_coin_info, "parent_ids"),
            "get_coin_records_by_puzzle_hashes": (c.puzzle_hash, "puzzle_hashes"),
        }[endpoint]
        wanted = [_hex(x) for x in body[asked]]
        ask = {**body, "include_spent_coins": True}
        if extra not in wanted:
            ask[asked] = [*body[asked], "0x" + extra.hex()]
        if asked == "puzzle_hashes":
            ask["start_height"] = max(0, proof.height - RECENT_BLOCKS)
        field = {"parent_ids": "parent_coin_info", "puzzle_hashes": "puzzle_hash"}.get(asked)
        for attempt in range(TRIES):
            out = self.rpc(endpoint, ask)
            records = out.get("coin_records") or []
            if proof.shown_by(records):
                break
            if attempt + 1 < TRIES:
                self.sleep(PAUSE)
        else:
            if self.strict:
                raise NodeTrails(f"the node's coin records do not show block {proof.height} yet, which its own height is past; "
                                 "trying again shortly")
            self._lost = True
        if extra not in wanted:
            records = [r for r in records if (_name(r) if field is None else _hex(r["coin"][field])) != extra]
        if not body.get("include_spent_coins"):
            records = [r for r in records if not r.get("spent")]
        return {**out, "coin_records": records}

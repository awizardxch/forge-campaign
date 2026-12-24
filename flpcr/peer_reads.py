"""Coin reads from the Forge router's full-node peers, asked before the service's own node.

Owner, 2026-12-22: 14 claims were refused after 20 tries because coinset, the service's only chain
source, answered it from a node 28 blocks behind. The router keeps connections to full-node peers and
answers a coin read only when two of them say the same (chia-cfmm api/_peerReads.js). It serves those
answers to this container alone (api/_peerReadService.js); this is the client.

`PeerReads` answers or says None, and None always means "ask the node, as before": no agreement, no
answer in time, a refusal, an answer that does not check out. It never raises.

What is checked here, so that the router need not be believed for it: a coin is the one asked for
(its id is a hash of its parent, puzzle and amount), a coin at an address is at an address asked for,
and a revealed puzzle hashes to its coin's puzzle hash. What is taken on the two peers' word: the
heights a coin was created and spent at, that a list is whole, and a spend's solution.

Owner, 2026-12-24: coinset answered the mainnet service from a node 36 blocks behind while the peers were
at the tip, and a claim could be sent through coinset alone. `send` gives a signed bundle to several
peers and says how many took it. A peer's word is all that is, so the caller asks for more than one.

Who uses it: flpcr.service.chain.NodeChain, for its coin reads, for sending a claim and, when the node trails, for the
height a claim or a root's spend names and for sending that root. Never the LP crawl, the NFT holders or
the block a root ends at: what a root pays is computed from the service's own node only.

Environment: FLPCR_PEER_READS_URL (the router's address on the private compose network) and
FLPCR_PEER_READS_TOKEN_FILE (the token the router writes at each start; read again on every request,
so a router restart needs nothing here). Either unset, or FLPCR_PEER_READS=off: no peer reads.
"""

from __future__ import annotations

import json
import pathlib
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Optional

from chia_wallet_sdk import Clvm, Coin, SpendBundle

ROUTES = frozenset({"get_coin_record_by_name", "get_coin_records_by_puzzle_hashes", "get_coin_records_by_hint",
                    "get_puzzle_and_solution"})
PEAK_ROUTE = "get_peer_peak"
SEND_ROUTE = "send_to_peers"

# The router gives its peers 2.5 s a read.
TIMEOUT_SECONDS = 4.0
# And 10 s to take a bundle, which each validates before it answers.
SEND_TIMEOUT_SECONDS = 12.0
# Reads a second, across threads: a full node limits how fast one client may ask, and these
# connections serve the site too.
RATE = 10.0
# After this many slow or failed requests in a row the peers are left alone for a while, so that a
# resync of hundreds of reads does not wait out each one.
SLOW_SECONDS = 1.0
SLOW_READS = 3
REST_SECONDS = 60.0
MAX_ANSWER = 32 * 1024 * 1024
LOG_EVERY = 1000


def _hex(value) -> bytes:
    return bytes.fromhex(str(value).removeprefix("0x"))


def _coin(c: dict) -> Coin:
    return Coin(_hex(c["parent_coin_info"]), _hex(c["puzzle_hash"]), int(c["amount"]))


def _height(value) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("not a height")
    return value


def _check_record(rec: dict) -> Coin:
    created, spent_at = _height(rec["confirmed_block_index"]), _height(rec["spent_block_index"])
    if created == 0 or type(rec["spent"]) is not bool or rec["spent"] != (spent_at > 0) or (spent_at and spent_at < created):
        raise ValueError("the heights do not fit together")
    return _coin(rec["coin"])


def check_answer(route: str, body: dict, out: dict) -> None:
    """Raise unless `out` answers `body`, as far as hashes can tell."""
    if route == "get_coin_record_by_name":
        if _check_record(out["coin_record"]).coin_id() != _hex(body["name"]):
            raise ValueError("another coin")
        return
    if route == "get_puzzle_and_solution":
        sol = out["coin_solution"]
        coin = _coin(sol["coin"])
        _hex(sol["solution"])
        if coin.coin_id() != _hex(body["coin_id"]):
            raise ValueError("another coin")
        if Clvm().deserialize(_hex(sol["puzzle_reveal"])).tree_hash() != coin.puzzle_hash:
            raise ValueError("the puzzle is not the coin's")
        return
    asked = {_hex(ph) for ph in body.get("puzzle_hashes") or []}
    for rec in out["coin_records"]:
        coin = _check_record(rec)
        if rec["spent"] and not body.get("include_spent_coins"):
            raise ValueError("a spent coin among the unspent")
        if route == "get_coin_records_by_puzzle_hashes" and coin.puzzle_hash not in asked:
            raise ValueError("a coin at another address")


def newest_unspent(out: dict) -> int:
    """The height of the newest unspent coin in an answer; 0 when it holds none."""
    records = out.get("coin_records") or ([out["coin_record"]] if out.get("coin_record") else [])
    return max((int(r["confirmed_block_index"]) for r in records if not r["spent"]), default=0)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):  # the token goes to the address it was made for
        return None


def _open(req, timeout: float) -> bytes:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    with opener.open(req, timeout=timeout) as resp:
        return resp.read(MAX_ANSWER + 1)


@dataclass
class PeerReads:
    url: str
    token_file: pathlib.Path
    rate: float = RATE
    opener: Callable = field(default=_open, repr=False)  # tests: (Request, timeout) -> bytes
    clock: Callable[[], float] = field(default=time.monotonic, repr=False)
    sleep: Callable[[float], None] = field(default=time.sleep, repr=False)
    answered: int = 0
    unanswered: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)
    _next: float = field(default=0.0, repr=False)
    _slow: int = field(default=0, repr=False)
    _rest_until: float = field(default=0.0, repr=False)

    @classmethod
    def from_env(cls, env) -> Optional["PeerReads"]:
        if str(env.get("FLPCR_PEER_READS", "") or "").strip().lower() in ("off", "0", "false", "no"):
            return None
        url = str(env.get("FLPCR_PEER_READS_URL", "") or "").strip().rstrip("/")
        token_file = str(env.get("FLPCR_PEER_READS_TOKEN_FILE", "") or "").strip()
        if not url or not token_file:
            return None
        p = urllib.parse.urlparse(url)
        if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password or p.query or p.fragment:
            print("flpcr: FLPCR_PEER_READS_URL is not a plain URL; the peers are not asked", file=sys.stderr, flush=True)
            return None
        return cls(url, pathlib.Path(token_file))

    def read(self, route: str, body: dict) -> Optional[dict]:
        """The peers' answer to a coin read, in the node's own JSON shape (without `timestamp` and
        `coinbase`), or None: ask the node."""
        return self._ask(route, body, lambda out: check_answer(route, body, out)) if route in ROUTES else None

    def peak(self) -> Optional[int]:
        """The newest block two live peers have reached, or None. Not always a transaction block."""
        out = self._ask(PEAK_ROUTE, {}, lambda out: _height(out["height"]))
        return out["height"] if out and out["height"] > 0 else None

    def send(self, bundle: SpendBundle) -> Optional[dict]:
        """Give several peers a signed bundle: {asked, accepted, reasons}, `accepted` being how many
        say it is in their mempool; None when it reached no peer. Never raises. A bundle one peer has
        already is accepted again, so sending twice is harmless. Neither paced nor rested as reads are."""
        try:
            got = self._post(SEND_ROUTE, {"spend_bundle": "0x" + bundle.to_bytes().hex()}, SEND_TIMEOUT_SECONDS)
            if _hex(got["txid"]) != bundle.hash():
                raise ValueError("another bundle")
            asked, accepted = _height(got["asked"]), _height(got["accepted"])
            if accepted > asked:
                raise ValueError("more peers than were asked")
            return {"asked": asked, "accepted": accepted, "reasons": [str(r)[:120] for r in (got.get("reasons") or [])[:4]]}
        except Exception:  # noqa: BLE001 -- not sent, as far as anyone can say
            return None

    def _post(self, route: str, body: dict, timeout: float) -> dict:
        token = self.token_file.read_text().strip()
        req = urllib.request.Request(f"{self.url}/{route}", data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
        raw = self.opener(req, timeout)
        if len(raw) > MAX_ANSWER:
            raise ValueError("the answer is too large")
        got = json.loads(raw)
        if got.get("success") is not True:
            raise ValueError("no answer")
        return got

    def _ask(self, route: str, body: dict, check: Callable[[dict], object]) -> Optional[dict]:
        with self._lock:
            now = self.clock()
            if now < self._rest_until:
                return None
            at = max(now, self._next)
            self._next = at + (1.0 / self.rate if self.rate > 0 else 0.0)
        if at > now:
            self.sleep(at - now)
        began, out, failed = self.clock(), None, False
        try:
            got = self._post(route, body, TIMEOUT_SECONDS)
            check(got)
            out = got
        except urllib.error.HTTPError as e:
            failed = e.code != 503  # 503: no two peers agree, said at once
        except Exception:  # noqa: BLE001 -- whatever went wrong, the node is asked
            failed = True
        self._note(out is not None, failed or (out is None and self.clock() - began >= SLOW_SECONDS))
        return out

    def _note(self, ok: bool, bad: bool) -> None:
        said = None
        with self._lock:
            self.answered += ok
            self.unanswered += not ok
            self._slow = self._slow + 1 if bad else 0
            if self._slow >= SLOW_READS:
                self._slow, self._rest_until = 0, self.clock() + REST_SECONDS
                said = f"the router's peers do not answer; reading the node alone for {REST_SECONDS:.0f} s"
            elif ok and self.answered == 1:
                said = "the router's peers answer coin reads"
            elif (self.answered + self.unanswered) % LOG_EVERY == 0:
                said = f"{self.answered} reads answered by the router's peers, {self.unanswered} left to the node"
        if said:
            print(f"flpcr: {said}", flush=True)

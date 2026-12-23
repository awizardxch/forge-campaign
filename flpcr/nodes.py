"""The full nodes a service reads and pushes through: one primary (coinset by default) and the
operator's fallbacks, with coinset's API key where it applies.

Owner, 2026-11-29: coinset answered the mainnet service with HTTP 503 while the mempool was full,
and the service, which knew no other node, could neither confirm a launch nor rediscover its
distributors for 15 minutes. So:

  * a read goes to the primary first and, when it does not answer (no connection, a timeout, an
    HTTP error such as 503 or 429), to each fallback in turn. A node that answers, even with
    `success: false`, has answered: its answer stands;
  * a push goes to the first node that answers, and once one has taken it, to every other node
    too, so a bundle reaches the network even when one provider drops it;
  * `COINSET_API_KEY` (an `Authorization: Bearer cs_<key_id>_<secret>` key, coinset's documented
    form) is sent to coinset hosts only, never to a fallback, and never logged.

Owner, 2026-12-18: after a deploy, coinset answered the restarted mainnet service with HTTP 503 and
7 of its 8 distributors stayed unlisted for ~10 minutes; each boot is hundreds of reads, 4 boots
at once ("are we calling to many thins from coinset and need to stagger api calls?"). So:

  * reads are paced: at most `rate` a second across every thread sharing this NodeSet
    (FLPCR_NODE_RPS, default 15; 0 = unpaced). Pushes are never held back;
  * a read asked again waits longer each round, with jitter, so threads that failed together do
    not all come back in the same second.

Owner, 2026-12-22: coinset answers from several nodes at different heights. The service was served
one 28 blocks behind for minutes while the same RPC without the key answered from a fresher one, and
every claim was refused as "not pushed after 20 tries". So a caller that needs a fresh node asks each
way there is to one (`routes`), and names the one that was (`prefer`): a push goes there first.

Nodes come from the environment only (FLPCR_NODE_URL, FLPCR_NODE_FAILOVER_URLS), never from a
request. A fallback that is not a plain https URL is ignored: no credentials, no query string.
"""

from __future__ import annotations

import json
import random
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple

Rpc = Callable[[str, dict], dict]

# Reads a second a NodeSet from the environment allows, when FLPCR_NODE_RPS is not set.
DEFAULT_RATE = 15.0

# How long a route found fresh is pushed through first.
PREFER_SECONDS = 60.0

# A push refused so may only mean the node trails the chain: it has not seen the coin's block yet, or
# the height the spend names. Another node may take it.
BEHIND_REFUSALS = ("UNKNOWN_UNSPENT", "ASSERT_HEIGHT_ABSOLUTE_FAILED")

# One way to a node: its URL, and whether coinset's key goes along.
Route = Tuple[str, bool]

# What "did not answer" means: the request never got an answer worth reading.
NO_ANSWER = (urllib.error.URLError, TimeoutError, ConnectionError, OSError)


def is_coinset(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return host == "coinset.org" or host.endswith(".coinset.org")


def parse_failovers(raw: str, primary: str = "") -> List[str]:
    """FLPCR_NODE_FAILOVER_URLS: comma-separated https URLs, in order; anything else is ignored
    (and named by host only, since a URL can carry a key)."""
    out: List[str] = []
    for i, entry in enumerate(x.strip() for x in str(raw or "").split(",")):
        if not entry:
            continue
        p = urllib.parse.urlparse(entry)
        why = ("not https" if p.scheme != "https" or not p.hostname else
               "carries credentials" if p.username or p.password else
               "carries a query or fragment" if p.query or p.fragment else "")
        if why:
            print(f"flpcr: FLPCR_NODE_FAILOVER_URLS entry {i + 1} ignored ({why})"
                  + (f": {p.hostname}" if p.hostname else ""), file=sys.stderr, flush=True)
            continue
        url = f"{p.scheme}://{p.netloc}{p.path}".rstrip("/")
        if url != primary.rstrip("/") and url not in out:
            out.append(url)
    return out


@dataclass
class NodeSet:
    primary: str
    failovers: Tuple[str, ...] = ()
    coinset_key: Optional[str] = field(default=None, repr=False)
    user_agent: str = "flpcr-service/1.0"
    timeout: float = 120
    opener: Optional[Callable] = field(default=None, repr=False)  # tests: (Request, timeout) -> bytes
    key_refused: bool = field(default=False, repr=False)  # coinset answered the key with 401/403
    rate: float = 0.0  # reads a second, across threads; 0 = unpaced (main sets FLPCR_NODE_RPS, default 15)
    sleep: Callable[[float], None] = field(default=time.sleep, repr=False)  # tests: record, don't wait
    _pace_lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)
    _next_read: float = field(default=0.0, repr=False, compare=False)
    _preferred: Optional[Tuple[Route, float]] = field(default=None, repr=False, compare=False)

    @classmethod
    def from_env(cls, env, primary: str, **kw) -> "NodeSet":
        key = str(env.get("COINSET_API_KEY", "") or env.get("FLPCR_COINSET_API_KEY", "")).strip() or None
        raw = str(env.get("FLPCR_NODE_RPS", "") or "").strip()
        try:
            rate = max(0.0, float(raw)) if raw else DEFAULT_RATE
        except ValueError:
            rate = DEFAULT_RATE
        kw.setdefault("rate", rate)
        return cls(primary.rstrip("/"), tuple(parse_failovers(env.get("FLPCR_NODE_FAILOVER_URLS", ""), primary)),
                   key, **kw)

    def _pace(self) -> None:
        """Hold a read until its turn: reads are spaced 1/rate seconds apart, whichever thread asks."""
        if self.rate <= 0:
            return
        with self._pace_lock:
            now = time.monotonic()
            at = max(now, self._next_read)
            self._next_read = at + 1.0 / self.rate
        if at > now:
            self.sleep(at - now)

    @property
    def urls(self) -> List[str]:
        return [self.primary.rstrip("/"), *self.failovers]

    def describe(self) -> str:
        """For the boot line: hosts only, and whether a key is set (never the key)."""
        hosts = [urllib.parse.urlparse(u).hostname or u for u in self.urls]
        return (f"{hosts[0]}" + (f" (+ fallback {', '.join(hosts[1:])})" if hosts[1:] else "")
                + (", coinset key set" if self.coinset_key else ""))

    def _keyed(self, url: str) -> bool:
        return bool(self.coinset_key and is_coinset(url) and not self.key_refused)

    def routes(self) -> List[Route]:
        """Every way to a node, the usual one first: each URL, and coinset also without the key, which
        reaches other nodes than the key does."""
        out: List[Route] = []
        for url in self.urls:
            out.append((url, self._keyed(url)))
            if self._keyed(url):
                out.append((url, False))
        return out

    def ask(self, route: Route, endpoint: str, body: dict) -> dict:
        """One read by one route, no fallback."""
        self._pace()
        url, keyed = route
        return self._send(url, endpoint, body) if keyed else self._send_once(url, endpoint, body, False)

    def prefer(self, route: Optional[Route]) -> None:
        """The route a caller just found fresh: pushes go there first for the next minute."""
        self._preferred = None if route is None else (route, time.monotonic())

    def _send(self, url: str, endpoint: str, body: dict) -> dict:
        keyed = self._keyed(url)
        try:
            return self._send_once(url, endpoint, body, keyed)
        except urllib.error.HTTPError as e:
            # Coinset documents its key for coinset.org; should the node RPC refuse it, the service
            # goes on without it (said once, never with the key) rather than losing its node.
            if not keyed or e.code not in (401, 403):
                raise
            self.key_refused = True
            print(f"flpcr: {urllib.parse.urlparse(url).hostname} refused the coinset API key "
                  f"(HTTP {e.code}); reading without it", file=sys.stderr, flush=True)
            return self._send_once(url, endpoint, body, False)

    def _send_once(self, url: str, endpoint: str, body: dict, keyed: bool) -> dict:
        headers = {"Content-Type": "application/json", "User-Agent": self.user_agent}
        if keyed:
            headers["Authorization"] = f"Bearer {self.coinset_key}"
        req = urllib.request.Request(f"{url}/{endpoint}", data=json.dumps(body).encode(), headers=headers, method="POST")
        if self.opener is not None:
            raw = self.opener(req, self.timeout)
        else:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        return json.loads(raw.decode() if isinstance(raw, bytes) else raw)

    def call(self, endpoint: str, body: dict) -> dict:
        """The first answer of the nodes, in order; the last node's error when none answers."""
        last: Optional[BaseException] = None
        for url in self.urls:
            self._pace()
            try:
                return self._send(url, endpoint, body)
            except NO_ANSWER as e:
                last = e
        assert last is not None
        raise last

    def push(self, endpoint: str, body: dict, every_route: bool = False) -> dict:
        """A push: the first node that answers gives the verdict; once one has taken the bundle, the
        other nodes are sent it too (their answers, or silence, change nothing).

        `every_route`: the spend names a height the usual node is known not to have reached, so every
        way to a node is tried (`routes`), and one that only holds the bundle for later (PENDING) does
        not end the search for one that takes it now."""
        last: Optional[BaseException] = None
        refused: Optional[dict] = None
        held: Optional[dict] = None
        routes: List[Route] = self.routes() if every_route else [(url, self._keyed(url)) for url in self.urls]
        preferred = self._preferred
        if preferred is not None and time.monotonic() - preferred[1] <= PREFER_SECONDS:
            routes = [preferred[0], *(r for r in routes if r != preferred[0])]

        def send(route: Route) -> dict:
            return self._send(route[0], endpoint, body) if route[1] else self._send_once(route[0], endpoint, body, False)

        for i, route in enumerate(routes):
            try:
                verdict = send(route)
            except NO_ANSWER as e:
                last = e
                continue
            if every_route and verdict.get("success") and str(verdict.get("status")).upper() == "PENDING":
                held = held or verdict
                continue
            if verdict.get("success"):
                for other in routes[i + 1:]:
                    try:
                        send(other)
                    except Exception:  # noqa: BLE001 -- a spare copy; the verdict is already in
                        pass
                return verdict
            if not any(code in str(verdict.get("error")) for code in BEHIND_REFUSALS):
                return verdict
            refused = refused or verdict
        if held is not None:
            return held
        if refused is not None:
            return refused
        assert last is not None
        raise last

    def rpc(self, attempts: int = 1, pause: float = 5.0) -> Rpc:
        """A read function over these nodes, for NodeReader and the LP crawl: `attempts` rounds of
        every node, the wait before round n+1 about `pause` x 2^(n-1) seconds (jittered by up to half
        either way); a node's `success: false` is an error."""
        def call(endpoint: str, body: dict) -> dict:
            for attempt in range(attempts):
                try:
                    out = self.call(endpoint, body)
                except NO_ANSWER:
                    if attempt + 1 >= attempts:
                        raise
                    self.sleep(backoff(pause, attempt))
                    continue
                if not out.get("success", True):
                    raise RuntimeError(f"{endpoint}: {out.get('error')}")
                return out
            raise RuntimeError("unreachable")
        return call


def backoff(pause: float, attempt: int) -> float:
    """The wait after failed round `attempt` (0-based): pause x 2^attempt, times 0.5-1.5."""
    return pause * (2 ** attempt) * random.uniform(0.5, 1.5)


def as_nodes(node) -> NodeSet:
    """A NodeSet from what callers pass: a NodeSet, or a bare URL (no fallbacks, no key)."""
    return node if isinstance(node, NodeSet) else NodeSet(str(node).rstrip("/"))

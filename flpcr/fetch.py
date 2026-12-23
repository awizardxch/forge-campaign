"""Downloads of NFT metadata files, from addresses the NFT's minter chose.

The bytes are only ever used when their sha256 equals the hash on chain, so what a server answers
cannot change a score. What it could do is use this service to reach something else, or hold it up:

  * a name is resolved here, every address it has must be a public one, and the connection goes to
    the address that was checked (a second lookup could answer differently). A redirect opens a new
    connection, which is checked the same way. Only ports 80 and 443;
  * no proxy from the environment, no cookies, no credentials in the URL;
  * a file is at most MAX_BYTES, and the whole download at most `seconds`, redirects included, however
    slowly it drips: when the time is up the connections are cut (`_Deadline`). Only the name lookup is
    left to the resolver's own limit.
"""

from __future__ import annotations

import http.client
import ipaddress
import socket
import threading
import time
import urllib.parse
import urllib.request
from typing import Optional

MAX_BYTES = 2_000_000
FETCH_SECONDS = 15.0

# Public gateways for ipfs:// URIs. Any will do: only the bytes with the hash on chain are used.
IPFS_GATEWAYS = ("https://ipfs.io/ipfs/", "https://dweb.link/ipfs/")


class Refused(OSError):
    """An address this service does not open."""


def public_address(host: str, port: int) -> str:
    """One address of `host`, after checking that every address it resolves to is public."""
    if port not in (80, 443):
        raise Refused(f"port {port}")
    found = [info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
    if not found:
        raise Refused("no address")
    for text in found:
        ip = ipaddress.ip_address(text.split("%")[0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if not ip.is_global or ip.is_multicast:
            raise Refused("not a public address")
    return found[0]


class _Deadline:
    """Cuts every connection of one request when its time is up. A socket's own timeout starts again
    with each byte, so a server that drips its headers or its handshake would outlast it."""

    def __init__(self, seconds: float):
        self.until = time.monotonic() + seconds
        self.passed = False
        self._socks: list = []
        self._lock = threading.Lock()
        self._timer = threading.Timer(max(0.0, seconds), self._cut)
        self._timer.daemon = True

    def __enter__(self) -> "_Deadline":
        self._timer.start()
        return self

    def __exit__(self, *exc) -> None:
        self._timer.cancel()
        with self._lock:
            for s in self._socks:
                s.close()
            self._socks.clear()

    def _cut(self) -> None:
        with self._lock:
            self.passed = True
            for s in self._socks:
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass  # already gone

    def connect(self, address, timeout=None, source_address=None):
        host, port = address
        ip = public_address(host, port)
        left = self.until - time.monotonic()
        if left <= 0:
            raise TimeoutError("out of time")
        limit = left if not isinstance(timeout, (int, float)) else min(left, timeout)
        sock = socket.create_connection((ip, port), limit, source_address)
        with self._lock:
            if self.passed:
                sock.close()
                raise TimeoutError("out of time")
            self._socks.append(sock.dup())  # TLS takes the socket over; a duplicate still reaches the connection
        return sock


def _opener(deadline: _Deadline) -> urllib.request.OpenerDirector:
    class Http(http.client.HTTPConnection):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self._create_connection = deadline.connect

    class Https(http.client.HTTPSConnection):  # the certificate is still checked against the name
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self._create_connection = deadline.connect

    class HttpHandler(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(Http, req)

    class HttpsHandler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(Https, req)

    o = urllib.request.OpenerDirector()
    for h in (HttpHandler(), HttpsHandler(), urllib.request.HTTPRedirectHandler(),
              urllib.request.HTTPErrorProcessor(), urllib.request.HTTPDefaultErrorHandler()):
        o.add_handler(h)
    return o


def fetch_public(uri: str, seconds: float = FETCH_SECONDS, opener=None) -> Optional[bytes]:
    """The file at `uri` (http, https or ipfs), or None when it cannot be had."""
    if uri.startswith("ipfs://"):
        for gateway in IPFS_GATEWAYS:
            body = fetch_public(gateway + uri[len("ipfs://"):], seconds, opener)
            if body is not None:
                return body
        return None
    try:
        parts = urllib.parse.urlsplit(uri)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
            return None
        req = urllib.request.Request(urllib.parse.quote(uri, safe="%/:=&?~#+!$,;'@()*[]"), headers={"User-Agent": "flpcr-engine/1.0"})
        with _Deadline(seconds) as deadline, (opener or _opener(deadline)).open(req, timeout=min(seconds, 10.0)) as r:
            body = b""
            while True:
                chunk = r.read1(65536)
                if deadline.passed or time.monotonic() > deadline.until:
                    return None  # also when the cut connection looks like the end of the file
                if not chunk:
                    return body
                body += chunk
                if len(body) > MAX_BYTES:
                    return None
    except Exception:  # noqa: BLE001 -- a file that cannot be had, whatever the reason
        return None

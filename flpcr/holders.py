"""Who holds what a CAT_HOLD or NFT_HOLD campaign rewards: the two crawls (flpcr.cat_crawl,
flpcr.nft_crawl), kept on disk, brought up to date when an answer needs it, and read by one thread of
their own when that takes long: a collection or a CAT with years of history takes minutes to hours.

  * `check(campaign)` is asked at quote time. It starts the first read and refuses the campaign, saying
    how far it is, until every holder is known. So no campaign is created that cannot be scored. One for a
    collection by its `col1` id need not wait: one of its NFTs is proved (flpcr.listed), and the read goes
    on, for the first root;
  * `events` is asked for a campaign that exists. It answers only up to the height read. An answer that
    would need more than the node can show, or a long read, raises `NotReady` at once, and the caller
    tries again on its next pass: a root is late, never wrong, and nobody else's waits for it.

A quote is only somebody asking. The limits on size and on how many may wait are for quotes, and a
refused quote drops nothing but its own unfinished read: what a campaign is scored from is never
limited, refused or deleted, also when its files were lost and it is read again.

A DID the owner names (`follow`, FLPCR_FOLLOW_DIDS) is read from its first mint on, before any campaign
asks for it, and the limit on size is not for it: a collection of 100,000 minted over months is never
read all at once. Its reads come last in the queue, and they give way to a campaign's and a quote's.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple

from .cat_crawl import CatCrawl, Incomplete, NotSingleIssuance, TooMany, find_issuance
from .chain.nfts import _is_launcher
from .chain.node_reader import NodeReader, NodeTrails
from .fetch import fetch_public
from .listed import FETCH_SECONDS, Explorer
from .lp_crawl import Rpc
from .model import Campaign, Kind
from .nft_files import NftFiles, Prior, check, record
from .nft_traits import Traits
from .nft_crawl import CollectionCrawl, _Whole
from .sources import HolderEvent, NftSpan

# One file a CAT, <asset id>.json: `CatCrawl.to_list`, written by scripts/holder_list.py. A first read
# starts from it, which takes a minute instead of the CAT's whole history. Checked, never trusted.
LISTS = pathlib.Path(__file__).resolve().parents[1] / "registry" / "holder_lists"
MAX_NFTS = 10_000  # a new campaign's DID may have minted
MAX_CAT_COINS = 100_000  # a new campaign's CAT may ever have had
MAX_WAITING = 8  # targets of quotes being read or waiting for it
INLINE_BLOCKS = 384  # about two hours: the most the caller's own thread catches up on
LOCK_SECONDS = 5.0  # how long an answer waits for a read of its target under way
SAVE_EVERY = 30.0
KEEP_REFUSAL = 600.0
KEEP_LISTED = 3600.0  # an NFT proved to be of a collection stays one
KEEP_UNLISTED = 300.0  # a page that waits asks again every 20 s, and each look holds the distributor
SWEEP_EVERY = 60.0  # looks for files due to be asked for again
FOLLOW_EVERY = 300.0  # the least time between two passes over a followed DID,
FOLLOW_MAX = 3600.0  # and the most: with it a quote or a root is never INLINE_BLOCKS behind
FOLLOW_SHARE = 20.0  # a pass asks for every NFT's coin (100,000 NFTs: 1,000 reads): it rests this many times as long
FOLLOW_SAVE = 600.0  # its file is written whole (100,000 NFTs: 61 MB): what a restart loses is read again
KEEP_ASKING = 45 * 86400.0  # after the last quote or campaign that needed them (a campaign starts at most 30 days ahead)


class NotReady(NodeTrails):
    """The holders are not known up to the height asked for yet: ask again."""


class _GiveWay(Exception):
    """A quote's read stops where it is: a campaign's is waiting."""


@dataclass
class _Job:
    files: bool
    live: bool  # a campaign needs it, not only a quote
    order: int
    due: float = 0.0  # not before this (time.monotonic)
    failures: int = 0
    follow: bool = False  # nobody asked: a followed DID is due


class HolderIndex:
    def __init__(self, rpc: Rpc, cache_dir: pathlib.Path, margin: int = 32, hints: Optional[Callable[[bytes], Optional[bytes]]] = None,
                 fetch=fetch_public, background: bool = True, workers: int = 4, lists: pathlib.Path = LISTS,
                 explorer: Optional[str] = None, follow: Iterable[bytes] = ()):
        """`margin`: blocks behind the node's tip that are read (roots end at least as far back).
        `hints`: asset id -> a coin to look for its issuance from; it need not be right.
        `background`: False reads everything on the caller's thread, however long it takes.
        `explorer`: MintGarden's address, for a quote that need not wait (flpcr.listed). None: every one waits.
        `follow`: DIDs whose NFTs are read as they are minted, whether or not a campaign needs them."""
        self.rpc, self.dir, self.margin, self.hints = rpc, pathlib.Path(cache_dir), max(0, margin), hints
        self.fetch, self.background, self.workers = fetch, background, workers
        self.clock, self.sleep = time.time, time.sleep
        self.lists, self._whole = pathlib.Path(lists), set()  # `_whole`: CATs whose whole history is wanted
        self.dir.mkdir(parents=True, exist_ok=True)
        self.explorer = Explorer(explorer, lambda uri: self.fetch(uri, FETCH_SECONDS)) if explorer else None
        self._listed: Dict[bytes, Tuple[bool, float]] = {}  # holders key -> whether one was proved, and when
        self._crawls: Dict[Tuple[str, bytes], object] = {}
        # A target's lock is held while its crawl is read or changed. `_guard` is for the maps here, is
        # held briefly, and is only ever taken after a target's lock, never before one.
        self._locks: Dict[Tuple[str, bytes], threading.RLock] = {}
        self._guard = threading.RLock()
        self._wake = threading.Condition(self._guard)
        self._live: Set[Tuple[str, bytes]] = set()  # targets a campaign has asked for
        self._jobs: Dict[Tuple[str, bytes], _Job] = {}
        self._orders = 0
        self._started = False
        self._refused: Dict[Tuple[str, bytes], Tuple[str, float]] = {}
        self._saved: Dict[Tuple[str, bytes], float] = {}
        self._follow: Dict[Tuple[str, bytes], float] = {("nft", did): 0.0 for did in follow}  # -> its next pass (time.monotonic)

    # --- the files --------------------------------------------------------------------------

    def _path(self, key) -> pathlib.Path:
        return self.dir / f"{key[0]}-{key[1].hex()}.json"

    def _lock(self, key) -> threading.RLock:
        with self._guard:
            return self._locks.setdefault(key, threading.RLock())

    @contextmanager
    def _held(self, key):
        """The target's lock, for an answer: not waited for long, since a read may hold it."""
        lock = self._lock(key)
        if not lock.acquire(timeout=LOCK_SECONDS):
            raise NotReady(self._progress(key))
        try:
            yield
        finally:
            lock.release()

    def _load(self, key):
        with self._guard:
            if key not in self._crawls and self._path(key).exists():
                try:
                    data = json.loads(self._path(key).read_text())
                    self._crawls[key] = (CatCrawl if key[0] == "cat" else CollectionCrawl).from_json(data)
                except (ValueError, KeyError, TypeError, IndexError) as e:
                    print(f"flpcr: {self._path(key).name} cannot be read ({type(e).__name__}); reading the chain again",
                          file=sys.stderr, flush=True)
                    self._path(key).unlink(missing_ok=True)
            return self._crawls.get(key)

    def _save(self, key, every: float = 0.0) -> None:
        if every and time.monotonic() - self._saved.get(key, 0.0) < every:
            return
        tmp = self._path(key).with_suffix(".tmp")
        tmp.write_text(json.dumps(self._crawls[key].to_json()))
        os.replace(tmp, self._path(key))
        self._saved[key] = time.monotonic()

    def _drop(self, key) -> None:
        """Forget a target's crawl and its file. The caller holds its lock."""
        with self._guard:
            self._crawls.pop(key, None)
            self._path(key).unlink(missing_ok=True)

    # --- reading ----------------------------------------------------------------------------

    def settled(self) -> int:
        return int(self.rpc("get_blockchain_state", {})["blockchain_state"]["peak"]["height"]) - self.margin

    def _read(self, key, limit: int, files: bool, limited: bool, seconds: float) -> None:
        """Every spend up to `limit`, and the files due, for about `seconds`. The caller holds its lock."""
        kind, target = key
        crawl = self._load(key)
        first = crawl is None or crawl.through < 0

        def progress(_c) -> None:
            self._save(key, SAVE_EVERY)
            if self._must_give_way(key):
                raise _GiveWay()

        if kind == "cat":
            if crawl is None:
                crawl = self._from_list(key, limit)
            if crawl is None:
                hint = self.hints(target) if self.hints else None
                crawl = self._crawls[key] = CatCrawl(target, find_issuance(self.rpc, target, hint))
            crawl.update(self.rpc, limit, self.workers, MAX_CAT_COINS if limited else None, progress)
        else:
            if crawl is None:
                crawl = self._crawls[key] = CollectionCrawl(target)
            crawl.asked_at = self.clock()
            crawl.update(NodeReader(self.rpc), limit, MAX_NFTS if limited else None, progress, self.workers)
            if files or crawl.files_wanted:
                crawl.read_files(self.fetch, seconds, now=self.clock)
        # A verified file is worth its write; a followed DID's coins are only read again.
        self._save(key, FOLLOW_SAVE if key in self._follow and not first and not crawl.files_wanted else 0.0)

    def _from_list(self, key, limit: int) -> Optional[CatCrawl]:
        """The CAT from its shipped list, or None to read its history. A node that fails raises: ask again."""
        path = self.lists / f"{key[1].hex()}.json"
        if key in self._whole or not path.exists():
            return None
        try:
            data = json.loads(path.read_text())
            if data["asset_id"] != key[1].hex() or int(data["height"]) > limit:
                return None
            crawl = CatCrawl.from_list(self.rpc, data, self.workers)
        except (Incomplete, ValueError, KeyError, TypeError) as e:
            print(f"flpcr: the holder list {path.name} does not check out ({e}); reading the CAT's history",
                  file=sys.stderr, flush=True)
            return None
        self._crawls[key] = crawl
        return crawl

    @staticmethod
    def _ready(crawl, files: bool) -> bool:
        return crawl is not None and crawl.through >= 0 and (not files or crawl.files_ready)

    # --- long reads, one at a time: the node serves claims too -----------------------------------

    def start(self) -> None:
        """The threads: long reads, files to ask for again, and followed DIDs. Started by the first long read, or
        by the service, so files are asked for after a restart too, before the campaign's first root."""
        with self._guard:
            if self._started or not self.background:
                return
            self._started = True
        for loop in (self._work, self._sweep, *((self._follow_on,) if self._follow else ())):
            threading.Thread(target=loop, name=f"holders{loop.__name__}", daemon=True).start()

    def _ask(self, key, files: bool, live: bool) -> None:
        """Have the target read up to now: queued, or here and now without `background`."""
        if not self.background:
            self._read_here(key, files, live)
            return
        with self._guard:
            job = self._jobs.get(key)
            if job is None:
                if not live and sum(not j.live and not j.follow for j in self._jobs.values()) >= MAX_WAITING:
                    raise NotReady("too many collections and CATs are being read for the first time; try again in a while")
                self._orders += 1
                job = self._jobs[key] = _Job(files, live, self._orders)
            job.files, job.live, job.follow = job.files or files, job.live or live, False
            self._wake.notify_all()
        self.start()

    def _pass(self, key, files: bool) -> Optional[float]:
        """One pass over a target. None when all of it is read, else the seconds to wait before the next."""
        with self._lock(key):
            crawl = self._load(key)
            limited = key not in self._live and key not in self._follow and (crawl is None or crawl.through < 0)
            self._read(key, self.settled(), files, limited, 60.0)
            crawl = self._crawls[key]
            return None if self._ready(crawl, files) else crawl.file_wait(self.clock())

    def _refuse(self, key, why: str) -> None:
        """A quote's target cannot be used. Only a first read that never finished goes."""
        with self._lock(key):
            crawl = self._load(key)
            if crawl is None or crawl.through < 0:
                self._drop(key)
        with self._guard:
            now = time.monotonic()
            self._refused = {k: v for k, v in self._refused.items() if now - v[1] < KEEP_REFUSAL}
            self._refused[key] = (why, now)

    def _read_here(self, key, files: bool, live: bool) -> None:
        while True:
            try:
                wait = self._pass(key, files)
            except NotSingleIssuance as e:
                if live:
                    raise NotReady(f"this CAT's holders cannot be read now: {e}") from e
                self._refuse(key, str(e))
                raise
            if wait is None:
                return
            self.sleep(wait)

    def _next(self) -> Optional[Tuple[str, bytes]]:
        now = time.monotonic()
        due = [(self._rank(k, j), j.order, k) for k, j in self._jobs.items() if j.due <= now]
        return min(due)[2] if due else None

    def _rank(self, key, job: Optional[_Job]) -> int:
        """Whose read goes first: a campaign's, a quote's, a followed DID's."""
        return 0 if key in self._live or (job and job.live) else 2 if job and job.follow else 1

    def _must_give_way(self, key) -> bool:
        with self._guard:
            now, mine = time.monotonic(), self._rank(key, self._jobs.get(key))
            return any(self._rank(k, j) < mine and j.due <= now for k, j in self._jobs.items())

    def _work(self) -> None:
        while True:
            with self._guard:
                key = self._next()
                if key is None:
                    now = time.monotonic()
                    self._wake.wait(min((max(0.05, j.due - now) for j in self._jobs.values()), default=None))
                    continue
            self._turn(key)

    def _turn(self, key) -> None:
        """One pass of a queued read, and what becomes of it."""
        job = self._jobs[key]
        wait: Optional[float] = 0.0
        began = time.monotonic()
        try:
            wait = self._pass(key, job.files)
            job.failures = 0
            if wait is None and not self._ready(self._crawls.get(key), job.files):
                wait = 0.0  # its files were asked for meanwhile
        except _GiveWay:
            pass
        except Exception as e:  # noqa: BLE001 -- the node, mostly; what was read is kept
            with self._guard:
                live = key in self._live
            if isinstance(e, NotSingleIssuance) and not live:  # asking again changes nothing
                self._refuse(key, str(e))
                wait = None
            elif not isinstance(e, TooMany):  # a limit met just as a campaign asked: read on without it
                job.failures += 1
                print(f"flpcr: holders of {key[0]} {key[1].hex()[:12]}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
                wait = min(60.0, 5.0 * job.failures) if live or job.failures < 10 else None  # a quote's next ask starts it again
        with self._guard:
            if wait is None:
                self._jobs.pop(key, None)
                if key in self._follow:
                    now = time.monotonic()
                    self._follow[key] = now + min(FOLLOW_MAX, max(FOLLOW_EVERY, FOLLOW_SHARE * (now - began)))
            else:
                job.due = time.monotonic() + wait

    def follow_due(self) -> None:
        """Queue a pass over each followed DID that is due."""
        with self._guard:
            now = time.monotonic()
            for key, at in self._follow.items():
                if at <= now and key not in self._jobs:
                    self._orders += 1
                    self._jobs[key] = _Job(False, False, self._orders, follow=True)
                    self._wake.notify_all()

    def _follow_on(self) -> None:
        while True:
            self.follow_due()
            time.sleep(5.0)

    def following(self) -> List[dict]:
        """Each followed DID, the block it is read up to (-1: its first read is under way) and its NFTs."""
        with self._guard:
            found = [(k[1], self._crawls.get(k)) for k in self._follow]
        return [{"did": did.hex(), "through": c.through if c else -1, "nfts": len(c.nfts) if c else 0} for did, c in found]

    def _sweep(self) -> None:
        for path in self.dir.glob("nft-*.json"):
            try:
                self._load(("nft", bytes.fromhex(path.stem[4:])))
            except (ValueError, OSError):
                continue
        while True:
            try:
                self.retry_files()
            except Exception as e:  # noqa: BLE001 -- the next sweep tries again
                print(f"flpcr: metadata files: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            time.sleep(SWEEP_EVERY)

    def retry_files(self) -> None:
        """Ask again for the files nobody served yet, also while no root needs the collection. One found
        before a campaign starts costs its holder nothing. Answers are not held up meanwhile."""
        with self._guard:
            crawls = [(k, c) for k, c in self._crawls.items() if k[0] == "nft"]
        for key, crawl in crawls:
            now = self.clock()
            lock = self._lock(key)
            if not lock.acquire(timeout=LOCK_SECONDS):
                continue  # being read: the files are asked for there
            try:
                due = crawl.files_wanted and crawl.files_ready and now - crawl.asked_at < KEEP_ASKING and crawl.file_wait(now) <= 0
            finally:
                lock.release()
            if due:
                crawl.read_files(self.fetch, 30.0, now=self.clock, lock=lock)
                with lock:
                    if self._crawls.get(key) is crawl:
                        self._save(key)

    def _progress(self, key) -> str:
        crawl = self._crawls.get(key)
        if key[0] == "cat":
            n = len(crawl.coins) if crawl else 0
            return f"still finding every holder of this CAT ({n:,} coins read so far); try again in a few minutes"
        n, left = (len(crawl.nfts), crawl.undecided) if crawl else (0, 0)
        return (f"still reading this collection ({n:,} NFTs found so far"
                + (f", {left:,} metadata files to check" if left and crawl.files_wanted else "") + "); try again in a few minutes")

    # --- what campaigns ask -------------------------------------------------------------------

    def _at(self, key, files: bool, before: int):
        """A campaign's crawl with every spend below `before` read. Raises NotReady, never waits long."""
        with self._guard:
            self._live.add(key)
            crawl = self._load(key)
        if not self._ready(crawl, files):
            self._ask(key, files, True)
            crawl = self._crawls.get(key)
            if not self._ready(crawl, files) or self.background:
                raise NotReady(self._progress(key))
        if crawl.through < before - 1:
            limit = self.settled()
            if limit < before - 1:
                raise NotReady(f"the node shows blocks up to {limit + self.margin}, and the holders are needed up to {before - 1}")
            if self.background and limit - crawl.through > INLINE_BLOCKS:
                self._ask(key, files, True)
                raise NotReady(f"the holders are read up to block {crawl.through:,} and needed up to {before - 1:,}; catching up")
            with self._held(key):
                if crawl.through < before - 1:
                    self._read(key, limit, files, False, 15.0)
        return crawl

    def cat_events(self, asset_id: bytes, before: int, since: int = 0) -> List[HolderEvent]:
        """`since`: the first block the answer is for. A crawl that began from a list later than it is
        dropped for one of the CAT's whole history."""
        key = ("cat", asset_id)
        crawl = self._load(key)
        if self._ready(crawl, False) and crawl.base > since:
            with self._held(key):
                if self._crawls.get(key) is crawl:
                    self._whole.add(key)
                    self._drop(key)
        crawl = self._at(key, False, before)
        with self._held(key):
            return crawl.events(before)

    def nft_events(self, target: bytes, collection: Optional[Tuple[bytes, str]], before: int,
                   counted: Optional[Dict[bytes, int]] = None, traits: Traits = ()) -> List[HolderEvent]:
        did, named = collection if collection else (target, None)
        key = ("nft", did)
        crawl = self._at(key, named is not None, before)
        with self._held(key):
            return crawl.events(named, before, counted=counted, traits=traits)

    def nft_spans(self, target: bytes, collection: Optional[Tuple[bytes, str]], before: int,
                  counted: Optional[Dict[bytes, int]] = None, traits: Traits = ()) -> List[NftSpan]:
        """`nft_events` NFT by NFT: who held each one, and when (campaigns that pay each NFT)."""
        did, named = collection if collection else (target, None)
        key = ("nft", did)
        crawl = self._at(key, named is not None, before)
        with self._held(key):
            return crawl.spans(named, before, counted=counted, traits=traits)

    def nft_files(self, collection: Tuple[bytes, str], before: int, prior: Optional[Prior] = None,
                  given: Optional[NftFiles] = None, traits: Traits = ()) -> Tuple[NftFiles, List[bytes], List[bytes]]:
        """The record of a root (flpcr.nft_files): from what is read here, or `given`, checked against it.
        With it `nft_files.check`'s two lists, empty for a record made here."""
        did, named = collection
        key = ("nft", did)
        crawl = self._at(key, True, before)
        with self._held(key):
            nfts = crawl.files(traits)
        if given is None:
            return record(nfts, named, before, prior), [], []
        return (given, *check(given, nfts, named, before, prior))

    # --- what quotes ask ------------------------------------------------------------------------

    def _for_quote(self, key, files: bool):
        """The target's crawl, read close to the tip. Raises until then, or a ValueError if it cannot be used."""
        crawl = self._load(key)
        if not self._ready(crawl, files):
            why, at = self._refused.get(key, ("", 0.0))
            if why and time.monotonic() - at < KEEP_REFUSAL:
                raise ValueError(why)
            if key[0] == "nft":
                if crawl is None:
                    self._must_be_did(key[1])
                elif crawl.through >= 0 and len(crawl.nfts) > MAX_NFTS:
                    raise TooMany(f"this DID has minted more than {MAX_NFTS:,} NFTs, too many to check the files of")
            self._ask(key, files, False)
            crawl = self._crawls.get(key)
            if not self._ready(crawl, files) or self.background:
                raise NotReady(self._progress(key))
        if self.settled() - crawl.through > INLINE_BLOCKS:
            self._ask(key, files, False)
            if self.background:
                raise NotReady(f"the holders were last read at block {crawl.through:,}; catching up, try again in a few minutes")
        return crawl

    def _must_be_did(self, did: bytes) -> None:
        """Refuse what is not a DID before it takes a place in the queue: a few reads."""
        reader = _Whole(NodeReader(self.rpc))
        state = reader.coin_states([did])[did]
        if state is None or not _is_launcher(state.coin) or state.spent_height is None:
            raise ValueError("no DID with this id is on chain: check the minting DID")
        eve = next((c for c in reader.children(did) if c.coin.amount % 2 == 1), None)
        if eve is None:
            raise NotReady("the node does not show this DID's first coin yet; try again shortly")
        if eve.spent_height is None or CollectionCrawl(did)._next_did(reader, eve) is None:
            raise ValueError("this id is not a DID that has minted an NFT: check the minting DID")

    def check(self, campaign: Campaign) -> None:
        """Raises unless every holder of the campaign's target can be read, and there is one."""
        if campaign.kind == Kind.LP_HOLD:
            return
        try:
            if campaign.kind == Kind.CAT_HOLD:
                key = ("cat", campaign.target)
                crawl = self._for_quote(key, False)
                with self._held(key):
                    held = crawl.balances()
                if not held:
                    raise ValueError("nobody holds this CAT")
            else:
                did, named = campaign.params.collection or (campaign.target, None)
                key = ("nft", did)
                try:
                    crawl = self._for_quote(key, named is not None)
                except NotReady:  # the read has begun, or is queued: it is for the first root
                    if named is not None and self._is_listed(campaign, did, named):
                        return
                    raise
                with self._held(key):
                    crawl.asked_at = self.clock()
                    found, whole = crawl.members(named, campaign.params.traits), crawl.members(named)
                if whole and not found:
                    raise ValueError("no NFT of this collection has these traits")
                if not found:
                    raise ValueError("no NFT of this collection was found: check the minting DID and the collection id")
        except (NodeTrails, ValueError):
            raise
        except Exception as e:  # noqa: BLE001 -- the node: nothing is wrong with the campaign
            if not self.background:
                raise
            raise NotReady(f"the node did not answer ({type(e).__name__}); try again shortly") from e

    def _is_listed(self, campaign: Campaign, did: bytes, named: str) -> bool:
        """Whether an NFT this campaign would pay was found by its collection id and proved on chain."""
        if self.explorer is None:
            return False
        now, key = time.monotonic(), campaign.holders_key
        found, at = self._listed.get(key, (False, -KEEP_LISTED))
        if now - at < (KEEP_LISTED if found else KEEP_UNLISTED):
            return found
        try:
            found = self.explorer.shows(_Whole(NodeReader(self.rpc)), campaign.target, did, named, campaign.params.traits,
                                        self.settled(), MAX_NFTS)
        except Exception as e:  # noqa: BLE001 -- the node or the explorer: the quote waits for the read, as without it
            print(f"flpcr: collection {campaign.target.hex()[:12]} by its id: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            found = False
        self._listed = {k: v for k, v in self._listed.items() if now - v[1] < KEEP_LISTED}
        self._listed[key] = (found, time.monotonic())
        return found

    def undecided_files(self, campaign: Campaign) -> int:
        """How many of the DID's NFTs have a metadata file nobody serves: whether they are of the campaign's
        collection is not known, and they earn nothing until it is."""
        if campaign.kind != Kind.NFT_HOLD or not campaign.params.collection:
            return 0
        crawl = self._crawls.get(("nft", campaign.params.collection[0]))
        return crawl.undecided if crawl is not None and crawl.files_ready else 0  # until then most are only not asked for yet


__all__ = ["HolderIndex", "NotReady", "NotSingleIssuance"]

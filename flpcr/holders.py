"""Who holds what a CAT_HOLD or NFT_HOLD campaign rewards: the two crawls (flpcr.cat_crawl,
flpcr.nft_crawl), kept on disk, brought up to date when an answer needs it, and first read in the
background, since a collection or a CAT with years of history takes minutes to hours.

  * `check(campaign)` is asked at quote time. It starts the first read and refuses the campaign, saying
    how far it is, until every holder is known. So no campaign is created that cannot be scored;
  * `events` answers only up to the height read. An answer that would need more than the node can show
    raises `NotReady`, and the caller tries again on its next pass: a root is late, never wrong.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

from .cat_crawl import CatCrawl, Incomplete, NotSingleIssuance, find_issuance
from .chain.node_reader import NodeReader, NodeTrails
from .fetch import fetch_public
from .lp_crawl import Rpc
from .model import Campaign, Kind
from .nft_crawl import CollectionCrawl
from .sources import HolderEvent

# One file a CAT, <asset id>.json: `CatCrawl.to_list`, written by scripts/holder_list.py. A first read
# starts from it, which takes a minute instead of the CAT's whole history. Checked, never trusted.
LISTS = pathlib.Path(__file__).resolve().parents[1] / "registry" / "holder_lists"
MAX_NFTS = 10_000  # a new campaign's DID may have minted
MAX_CAT_COINS = 100_000  # a new campaign's CAT may ever have had
SAVE_EVERY = 30.0
KEEP_REFUSAL = 600.0


class NotReady(NodeTrails):
    """The holders are not known up to the height asked for yet: ask again."""


class HolderIndex:
    def __init__(self, rpc: Rpc, cache_dir: pathlib.Path, margin: int = 32, hints: Optional[Callable[[bytes], Optional[bytes]]] = None,
                 fetch=fetch_public, background: bool = True, workers: int = 4, lists: pathlib.Path = LISTS):
        """`margin`: blocks behind the node's tip that are read (roots end at least as far back).
        `hints`: asset id -> a coin to look for its issuance from; it need not be right."""
        self.rpc, self.dir, self.margin, self.hints = rpc, pathlib.Path(cache_dir), max(0, margin), hints
        self.fetch, self.background, self.workers = fetch, background, workers
        self.lists, self._whole = pathlib.Path(lists), set()  # `_whole`: CATs whose whole history is wanted
        self.dir.mkdir(parents=True, exist_ok=True)
        self._crawls: Dict[Tuple[str, bytes], object] = {}
        self._locks: Dict[Tuple[str, bytes], threading.RLock] = {}
        self._guard = threading.Lock()
        self._first_reads = threading.Semaphore(1)  # one long read at a time: the node serves claims too
        self._running: Dict[Tuple[str, bytes], bool] = {}
        self._refused: Dict[Tuple[str, bytes], Tuple[str, float]] = {}
        self._saved: Dict[Tuple[str, bytes], float] = {}

    # --- the files --------------------------------------------------------------------------

    def _path(self, key) -> pathlib.Path:
        return self.dir / f"{key[0]}-{key[1].hex()}.json"

    def _lock(self, key) -> threading.RLock:
        with self._guard:
            return self._locks.setdefault(key, threading.RLock())

    def _load(self, key):
        if key not in self._crawls and self._path(key).exists():
            try:
                data = json.loads(self._path(key).read_text())
                self._crawls[key] = (CatCrawl if key[0] == "cat" else CollectionCrawl).from_json(data)
            except (ValueError, KeyError, TypeError, IndexError) as e:
                print(f"flpcr: {self._path(key).name} cannot be read ({type(e).__name__}); reading the chain again",
                      file=sys.stderr, flush=True)
        return self._crawls.get(key)

    def _save(self, key, every: float = 0.0) -> None:
        if every and time.monotonic() - self._saved.get(key, 0.0) < every:
            return
        tmp = self._path(key).with_suffix(".tmp")
        tmp.write_text(json.dumps(self._crawls[key].to_json()))
        os.replace(tmp, self._path(key))
        self._saved[key] = time.monotonic()

    # --- reading ----------------------------------------------------------------------------

    def settled(self) -> int:
        return int(self.rpc("get_blockchain_state", {})["blockchain_state"]["peak"]["height"]) - self.margin

    def _read(self, key, limit: int, files: bool, first: bool) -> None:
        kind, target = key
        crawl = self._load(key)
        progress = lambda _c: self._save(key, SAVE_EVERY)  # noqa: E731
        if kind == "cat":
            if crawl is None:
                crawl = self._from_list(key, limit)
            if crawl is None:
                hint = self.hints(target) if self.hints else None
                crawl = self._crawls[key] = CatCrawl(target, find_issuance(self.rpc, target, hint))
            crawl.update(self.rpc, limit, self.workers, MAX_CAT_COINS if first else None, progress)
        else:
            if crawl is None:
                crawl = self._crawls[key] = CollectionCrawl(target)
            crawl.update(NodeReader(self.rpc), limit, MAX_NFTS if first else None, progress, self.workers)
            if files or crawl.files_wanted:
                crawl.read_files(self.fetch, seconds=60.0 if first else 15.0)
        self._save(key)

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

    def _first_read(self, key, files: bool) -> None:
        """The first read of a target, however long it takes, in passes that can be cut short."""
        try:
            with self._first_reads:
                failures = 0
                while not self._ready(self._crawls.get(key), files):
                    try:
                        with self._lock(key):
                            self._read(key, self.settled(), files, first=True)
                        failures = 0
                    except ValueError as e:  # NotSingleIssuance, too many: asking again changes nothing
                        self._refused[key] = (str(e), time.monotonic())
                        self._crawls.pop(key, None)
                        self._path(key).unlink(missing_ok=True)
                        return
                    except Exception as e:  # noqa: BLE001 -- the node; what was read is kept
                        if not self.background:
                            raise
                        failures += 1
                        print(f"flpcr: holders of {key[0]} {key[1].hex()[:12]}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
                        if failures >= 10:
                            return  # the next ask starts it again
                        time.sleep(min(60, 5 * failures))
        finally:
            self._running.pop(key, None)

    def _want(self, key, files: bool):
        """The crawl, once its first read is done. Raises until then."""
        with self._guard:
            crawl = self._load(key)
            if self._ready(crawl, files):
                return crawl
            why, at = self._refused.get(key, ("", 0.0))
            if why:
                if time.monotonic() - at < KEEP_REFUSAL:
                    raise ValueError(why)
                self._refused.pop(key, None)
            start = key not in self._running
            if start:
                self._running[key] = True
        if start:
            if self.background:
                threading.Thread(target=self._first_read, args=(key, files), daemon=True).start()
            else:
                self._first_read(key, files)
                if self._ready(self._crawls.get(key), files):
                    return self._crawls[key]
                if key in self._refused:
                    raise ValueError(self._refused[key][0])
        raise NotReady(self._progress(key))

    def _progress(self, key) -> str:
        crawl = self._crawls.get(key)
        if key[0] == "cat":
            n = len(crawl.coins) if crawl else 0
            return f"still finding every holder of this CAT ({n:,} coins read so far); try again in a few minutes"
        n, left = (len(crawl.nfts), crawl.undecided) if crawl else (0, 0)
        return (f"still reading this collection ({n:,} NFTs found so far"
                + (f", {left:,} metadata files to check" if left and crawl.files_wanted else "") + "); try again in a few minutes")

    def _at(self, key, files: bool, before: int):
        """The crawl with every spend below `before` read."""
        crawl = self._want(key, files)
        if crawl.through < before - 1:
            with self._lock(key):
                if crawl.through < before - 1:
                    limit = self.settled()
                    if limit < before - 1:
                        raise NotReady(f"the node shows blocks up to {limit + self.margin}, and the holders are needed up to {before - 1}")
                    self._read(key, limit, files, first=False)
        return crawl

    # --- what campaigns ask -------------------------------------------------------------------

    def cat_events(self, asset_id: bytes, before: int, since: int = 0) -> List[HolderEvent]:
        """`since`: the first block the answer is for. A crawl that began from a list later than it is
        dropped for one of the CAT's whole history."""
        key = ("cat", asset_id)
        with self._lock(key):
            crawl = self._load(key)
            if crawl is not None and crawl.base > since:
                self._whole.add(key)
                self._crawls.pop(key)
                self._path(key).unlink(missing_ok=True)
        crawl = self._at(key, False, before)
        with self._lock(key):
            return crawl.events(before)

    def nft_events(self, target: bytes, collection: Optional[Tuple[bytes, str]], before: int) -> List[HolderEvent]:
        did, named = collection if collection else (target, None)
        key = ("nft", did)
        crawl = self._at(key, named is not None, before)
        with self._lock(key):
            return crawl.events(named, before)

    def check(self, campaign: Campaign) -> None:
        """Raises unless every holder of the campaign's target can be read, and there is one."""
        if campaign.kind == Kind.CAT_HOLD:
            crawl = self._want(("cat", campaign.target), False)
            with self._lock(("cat", campaign.target)):
                held = crawl.balances()
            if not held:
                raise ValueError("nobody holds this CAT")
        elif campaign.kind == Kind.NFT_HOLD:
            did, named = campaign.params.collection or (campaign.target, None)
            crawl = self._want(("nft", did), named is not None)
            with self._lock(("nft", did)):
                found = crawl.members(named)
            if not found:
                raise ValueError("no NFT of this collection was found: check the minting DID and the collection id")


__all__ = ["HolderIndex", "NotReady", "NotSingleIssuance"]

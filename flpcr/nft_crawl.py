"""An NFT collection's members and owners, read from chain once and then only what changed.

The rules are flpcr.chain.nfts': an NFT belongs to a DID only on evidence from the DID's own spends,
and to a `col1` collection only when its metadata file, checked against the hash on chain, names it.
`collection` and `owner_history` there read everything afresh; this keeps what it read, asks for all
current coins a hundred at a time, and is saved between runs. The tests hold the two to the same answer.

Two things differ, both on purpose:

  * **settled blocks only.** Nothing spent above the height given is looked at, so a small reorg
    cannot leave a transfer here that did not happen;
  * **a file that cannot be downloaded is not a file that says no.** The old reader took a gateway's
    outage for "not in the collection", and that NFT's holder silently earned nothing. Here a verified
    NFT stays verified (the hash fixes the content for good), and one whose file nobody serves yet is
    `undecided`: asked for again, and counted from the block it is first verified at. It never holds
    up a root, or anyone who can mint could stop everyone's rewards by hosting a file badly.
"""

from __future__ import annotations

import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple

from chia_wallet_sdk import Clvm, CoinState, Constants

from .cat_crawl import TooMany
from .chain.nfts import (MAX_COST, _announced_at_mint, _child_nft, _eve, _is_batch, _is_intermediate_launcher, _is_launcher,
                         _is_placeholder, _parse, _puzzle_announcements)
from .chain.node_reader import NodeTrails
from .fetch import fetch_public
from .model import is_burned
from .nft_traits import Pairs, Traits, matches, pairs_of
from .sources import HolderEvent, NftSpan

# 2: each NFT's traits. 3: mints on demand. An older crawl is read again: it lacks them, and is past their DID spends
CACHE_VERSION = 3
MAX_URIS = 8  # per NFT: a minter can list any number
STATES = 100  # coins a read asks for (NodeReader.coin_states)
DID_BATCH = 32  # DID spends whose mints are read together
READY_TRIES = 3  # how often each file is asked for before a collection counts as looked through
TRY_PAUSE = 60.0  # between those tries: asked back to back, all three would fall in one short outage
RETRY_SECONDS = 600.0  # between tries of an undecided file once the collection is ready, doubling with each
RETRY_MAX = 3600.0  # up to this
NOT_HOLDERS = frozenset({Constants.settlement_payment_hash()})  # and the burned: model.is_burned

Fetch = Callable[[str], Optional[bytes]]


def read_file(body: bytes) -> Tuple[str, Pairs]:
    """What a metadata file says: the collection id it names, "" when it names none, and its NFT's traits."""
    try:
        doc = json.loads(body)
    except (ValueError, RecursionError):
        return "", ()
    if not isinstance(doc, dict):
        return "", ()
    coll = doc.get("collection")
    cid = (coll.get("id") if isinstance(coll, dict) else None) or doc.get("collection_id")
    return (cid, pairs_of(doc)) if isinstance(cid, str) else ("", ())


@dataclass
class NftTrack:
    tip: Optional[bytes]  # the NFT's current coin; None once it has ended
    history: List[Tuple[int, Optional[bytes]]]  # (height, owner), owner None at its end
    file_hash: Optional[bytes]
    uris: List[str]
    collection: Optional[str] = None  # what its file names: "" none, None undecided
    counts_from: int = 0  # the height its file was first verified at, when that came late
    tries: int = 0
    tried_at: float = 0.0
    new: bool = True  # found in the current update: no root has been scored without it
    traits: Pairs = ()  # what its file says, once `collection` is decided

    def to_json(self) -> list:
        return [self.tip and self.tip.hex(), [[h, o and o.hex()] for h, o in self.history],
                self.file_hash and self.file_hash.hex(), self.uris, self.collection, self.counts_from, self.tries, self.new,
                [list(p) for p in self.traits]]

    @classmethod
    def from_json(cls, x: list) -> "NftTrack":
        un = lambda v: bytes.fromhex(v) if v else None  # noqa: E731
        return cls(un(x[0]), [(int(h), un(o)) for h, o in x[1]], un(x[2]), list(x[3]), x[4], int(x[5]), int(x[6]), new=bool(x[7]),
                   traits=tuple((str(a), str(b)) for a, b in x[8]))


@dataclass
class CollectionCrawl:
    did: bytes
    through: int = -1
    did_tip: Optional[bytes] = None  # the DID's current coin, once found
    did_ended: bool = False
    nfts: Dict[bytes, NftTrack] = field(default_factory=dict)  # by launcher id
    # DID coins that made something not spent yet: it may still turn out to be a mint.
    watching: Dict[bytes, List[bytes]] = field(default_factory=dict)
    files_wanted: bool = False  # a campaign names one of the DID's collections
    files_ready: bool = False
    asked_at: float = 0.0  # when a campaign or a quote last needed it: files are asked for again only for a while

    # --- reading ----------------------------------------------------------------------------

    def update(self, reader, limit: int, max_nfts: Optional[int] = None,
               progress: Optional[Callable[["CollectionCrawl"], None]] = None, workers: int = 8) -> None:
        """Read every spend at or below `limit`. Interrupted, it carries on from where it was.
        `workers`: how many reads run at once over a NodeReader; what they answer is walked in
        order on this thread, so the result does not depend on it."""
        if limit <= self.through:
            return
        for t in self.nfts.values():
            t.new = t.history[0][0] > self.through  # also one found by an update that was cut short
        reader = _Whole(reader)
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            ahead = _Ahead(reader, pool if hasattr(reader, "coin_states") else None)
            self._update(reader, limit, max_nfts, progress, ahead)
        self.through = limit

    def _update(self, reader, limit: int, max_nfts, progress, ahead: "_Ahead") -> None:
        clvm = Clvm()
        spent = lambda s: s is not None and s.spent_height is not None and s.spent_height <= limit  # noqa: E731
        states = _states(reader, [x for ids in self.watching.values() for x in ids])
        for did_coin, ids in list(self.watching.items()):
            if any(spent(states[x]) for x in ids):
                self._mints(reader, clvm, did_coin, limit)
        self._follow_did(reader, limit, max_nfts, progress, ahead)
        # Every NFT one coin further at a time, until none has moved again.
        tips = {t.tip: k for k, t in self.nfts.items() if t.tip is not None}
        while tips:
            moved = [k for k, state in ahead.states(list(tips)).items() if spent(state)]
            ahead.spends(moved)
            clvm, left = Clvm(), {}
            for coin_id in moved:
                self._step(reader, clvm, tips[coin_id])
                if self.nfts[tips[coin_id]].tip is not None:
                    left[self.nfts[tips[coin_id]].tip] = tips[coin_id]
            tips = left
            if progress is not None and tips:
                progress(self)

    def _follow_did(self, reader, limit: int, max_nfts, progress, ahead: "_Ahead") -> None:
        if self.did_tip is None:
            eve = [c for c in reader.children(self.did) if c.coin.amount % 2 == 1 and c.created_height <= limit]
            if not eve:
                return
            self.did_tip = eve[0].coin.coin_id()
        long = self.through < 0  # much to read: worth listing the DID's coins for
        while not self.did_ended:
            if long:
                ahead.line(self.did_tip, DID_BATCH)
            # The DID one spend after another, then what those spends minted, many reads at once.
            # The place in the DID's history moves only once their mints are in.
            spends, tip, ended = [], self.did_tip, False
            while len(spends) < DID_BATCH and not ended:
                state = reader.coin_state(tip)
                if state is None or state.spent_height is None or state.spent_height > limit:
                    break
                nxt = self._next_did(reader, state)
                spends.append((tip, nxt))
                ended, tip = nxt is None, nxt or tip
            if not spends:
                return
            self._read_ahead(reader, spends, limit, ahead)
            for did_coin, nxt in spends:
                self._mints(reader, Clvm(), did_coin, limit, nxt)  # an allocator keeps everything it ever parsed
            self.did_tip, self.did_ended = tip, ended
            long = long or len(spends) == DID_BATCH
            if max_nfts is not None and len(self.nfts) > max_nfts:
                raise TooMany(f"this DID has minted more than {max_nfts:,} NFTs, too many to follow")
            if progress is not None:
                progress(self)

    def _next_did(self, reader, state: CoinState) -> Optional[bytes]:
        """The DID coin a DID spend made; None when the DID ended there."""
        clvm, coin_id = Clvm(), state.coin.coin_id()
        puzzle, solution = _parse(clvm, reader.coin_spend(coin_id))
        for child in reader.children(coin_id):
            if child.coin.amount % 2 == 1:
                did = puzzle.parse_child_did(state.coin, solution, child.coin)
                if did is not None and did.info.launcher_id == self.did:
                    return child.coin.coin_id()
        return None

    def _read_ahead(self, reader, spends, limit: int, ahead: "_Ahead") -> None:
        """What `_mints` will ask for over these DID spends. It decides nothing: `_mints` does."""
        if ahead.pool is None:
            return
        clvm = Clvm()
        successors = {nxt for _, nxt in spends}
        made = [c.coin for d, _ in spends for c in reader.children(d)
                if c.coin.coin_id() not in successors and c.spent_height is not None and c.spent_height <= limit]
        launchers = [c.coin_id() for c in made if _is_launcher(c)]
        others = [c for c in made if not _is_launcher(c)]
        ahead.spends([c.coin_id() for c in others])
        between = [c.coin_id() for c in others if _is_intermediate_launcher(reader, clvm, c)]
        ahead.children(between)
        launchers += [g.coin.coin_id() for c in between for g in reader.children(c) if _is_launcher(g.coin)]
        batches = [c.coin_id() for c in others if _is_batch(reader, clvm, c)]
        ahead.children(batches)
        held = [g.coin for c in batches for g in reader.children(c) if g.spent_height is not None and g.spent_height <= limit]
        ahead.spends([c.coin_id() for c in held])
        held = [c.coin_id() for c in held if _is_placeholder(reader, clvm, c)]
        ahead.children(held)
        launchers += [g.coin.coin_id() for c in held for g in reader.children(c) if _is_launcher(g.coin)]
        messages = [m for d, _ in spends for m in _puzzle_announcements(clvm, reader.coin_spend(d)) if len(m) == 32]
        known = _states(reader, messages)
        launchers += [m for m in messages if known[m] is not None and _is_launcher(known[m].coin)]
        launchers = [x for x in launchers if x not in self.nfts]
        ahead.children(launchers)
        eves = [e.coin.coin_id() for x in launchers for e in reader.children(x) if e.coin.amount % 2 == 1 and e.spent_height is not None]
        ahead.children(eves)  # each NFT's first coin: its record says when it was made
        ahead.spends(eves)

    def _mints(self, reader, clvm: Clvm, did_coin: bytes, limit: int, successor: Optional[bytes] = None) -> None:
        """The NFTs one DID spend minted (the two kinds of evidence in flpcr.chain.nfts), and what it
        made that is still unspent, to look at again."""
        undone: Set[bytes] = set()

        def settled(state: Optional[CoinState]) -> bool:
            return state is not None and state.spent_height is not None and state.spent_height <= limit

        def launcher(state: CoinState) -> None:
            lid = state.coin.coin_id()
            if lid in self.nfts:
                return
            if not settled(state):
                undone.add(lid)
                return
            for eve in reader.children(lid):
                if eve.coin.amount % 2 == 1 and not settled(eve):
                    undone.add(eve.coin.coin_id())
                    return
            found = _eve(reader, clvm, state.coin)
            if found is not None:
                self._add(reader, lid, found[1])

        for child in reader.children(did_coin):
            cid = child.coin.coin_id()
            if cid == successor:
                continue
            if _is_launcher(child.coin):
                launcher(child)
            elif not settled(child):
                undone.add(cid)
            elif _is_intermediate_launcher(reader, clvm, child.coin):
                for grandchild in reader.children(cid):
                    if _is_launcher(grandchild.coin):
                        launcher(grandchild)
            elif _is_batch(reader, clvm, child.coin):
                for held in reader.children(cid):
                    if not settled(held):  # perhaps an NFT nobody has claimed yet
                        undone.add(held.coin.coin_id())
                    elif _is_placeholder(reader, clvm, held.coin):
                        for made in reader.children(held.coin.coin_id()):
                            if _is_launcher(made.coin):
                                launcher(made)
        spent_at = reader.coin_state(did_coin).spent_height
        for message in _puzzle_announcements(clvm, reader.coin_spend(did_coin)):
            if len(message) == 32 and message not in self.nfts and _announced_at_mint(reader, clvm, message, self.did, spent_at):
                found = _eve(reader, clvm, reader.coin_state(message).coin)
                self._add(reader, message, found[1])
        undone.discard(self.did_tip)
        if undone:
            self.watching[did_coin] = sorted(undone)
        else:
            self.watching.pop(did_coin, None)

    def _add(self, reader, launcher_id: bytes, nft) -> None:
        coin_id = nft.coin.coin_id()
        file_hash, uris = _file_of(nft)
        track = NftTrack(coin_id, [(reader.coin_state(coin_id).created_height, nft.info.p2_puzzle_hash)], file_hash, uris)
        if file_hash is None:
            track.collection = ""  # no file on chain: it can never name one
        self.nfts[launcher_id] = track

    def _step(self, reader, clvm: Clvm, launcher_id: bytes) -> None:
        """One NFT past its current coin, which is spent."""
        t = self.nfts[launcher_id]
        state = reader.coin_state(t.tip)
        nft = _child_nft(clvm, reader.coin_spend(t.tip), state.coin)
        if nft is None or nft.info.launcher_id != launcher_id:  # melted, or nothing that parses
            t.history.append((state.spent_height, None))
            t.tip = None
            return
        t.history.append((state.spent_height, nft.info.p2_puzzle_hash))
        t.tip = nft.coin.coin_id()
        if t.collection is None:  # its owner can add an address for the same file, never another hash
            t.uris = list(dict.fromkeys([*_file_of(nft)[1], *t.uris]))[:MAX_URIS]

    # --- metadata files -----------------------------------------------------------------------

    def read_files(self, fetch: Fetch = fetch_public, seconds: float = 20.0, workers: int = 8,
                   now: Callable[[], float] = time.time, lock=None) -> None:
        """Ask for the files still undecided that are due, for at most about `seconds`. `lock`: held only
        while the crawl is touched, for a caller that lets others read it while the files are awaited."""
        lock = lock if lock is not None else nullcontext()
        with lock:
            self.files_wanted = True
            due = [t for t in self.nfts.values() if self._file_wait(t, now()) <= 0]
        due.sort(key=lambda t: t.tries)
        until = time.monotonic() + seconds

        def look(t: NftTrack) -> Optional[Tuple[str, Pairs]]:
            for uri in t.uris:
                if time.monotonic() > until:
                    return None
                body = fetch(uri)
                if body is not None and hashlib.sha256(body).digest() == t.file_hash:
                    return read_file(body)
            return None

        pool = ThreadPoolExecutor(max_workers=max(1, workers))
        try:
            for i in range(0, len(due), workers * 4):
                left = until - time.monotonic()
                if left <= 0:
                    break
                jobs = {pool.submit(look, t): t for t in due[i:i + workers * 4]}
                done, late = wait(jobs, timeout=left)
                with lock:
                    for job in late:  # a server that never finishes answering is a try too
                        if job.running():
                            jobs[job].tries, jobs[job].tried_at = jobs[job].tries + 1, now()
                    for job in done:
                        t, got = jobs[job], job.result()
                        t.tries, t.tried_at = t.tries + 1, now()
                        if got is not None:
                            t.collection, t.traits = got
                            # Roots up to `through` were scored without it: count it from there, so none of
                            # them changes. Before the first root there is nothing to keep.
                            t.counts_from = self.through + 1 if self.files_ready and not t.new else 0
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        with lock:
            for t in self.nfts.values():
                t.new = False  # from here on an answer may have been given without the ones still undecided
            if not self.files_ready and all(t.collection is not None or t.tries >= READY_TRIES for t in self.nfts.values()):
                self.files_ready = True

    def _file_wait(self, t: NftTrack, now: float) -> float:
        """Seconds until the NFT's file may be asked for (again); infinite when it is decided."""
        if t.collection is not None:
            return float("inf")
        if t.tries == 0:
            return 0.0
        pause = TRY_PAUSE if not self.files_ready else min(RETRY_MAX, RETRY_SECONDS * 2 ** min(10, max(0, t.tries - READY_TRIES)))
        return max(0.0, t.tried_at + pause - now)

    def file_wait(self, now: float) -> float:
        """Seconds until some file may be asked for; infinite when none is undecided."""
        return min((self._file_wait(t, now) for t in self.nfts.values()), default=float("inf"))

    @property
    def undecided(self) -> int:
        return sum(t.collection is None for t in self.nfts.values())

    # --- what it says -------------------------------------------------------------------------

    def members(self, named: Optional[str] = None, traits: Traits = ()) -> List[NftTrack]:
        """The DID's NFTs, or those whose file names the collection `named` and gives them `traits`."""
        return [t for t in self.nfts.values() if named is None or (t.collection == named and matches(traits, t.traits))]

    def files(self, traits: Traits = ()) -> List[Tuple[bytes, int, Optional[str], int]]:
        """What flpcr.nft_files decides from: (launcher id, height minted, collection, height verified if late).
        An NFT whose file is read and lacks `traits` is of no collection here."""
        return [(k, t.history[0][0], t.collection if not t.collection or matches(traits, t.traits) else "", t.counts_from)
                for k, t in self.nfts.items()]

    def spans(self, named: Optional[str], before: int, excluded: Iterable[bytes] = (),
              counted: Optional[Dict[bytes, int]] = None, traits: Traits = ()) -> List[NftSpan]:
        """`counted`: the NFTs of a root's record and the heights they count from (flpcr.nft_files), in place
        of what the files say here."""
        out: List[NftSpan] = []
        skip = NOT_HOLDERS | set(excluded)
        if counted is not None:
            tracks = [(k, self.nfts[k], since) for k, since in counted.items()]
        else:
            wanted = {id(t) for t in self.members(named, traits)}
            tracks = [(k, t, t.counts_from if named is not None else 0) for k, t in self.nfts.items() if id(t) in wanted]
        for k, t, since in tracks:
            for i, (height, owner) in enumerate(t.history):
                start = max(height, since)
                end = t.history[i + 1][0] if i + 1 < len(t.history) else None
                if owner is None or owner in skip or is_burned(owner) or start >= before or (end is not None and end <= start):
                    continue
                out.append(NftSpan(k, owner, start, end))
        return out

    def events(self, named: Optional[str], before: int, excluded: Iterable[bytes] = (),
               counted: Optional[Dict[bytes, int]] = None, traits: Traits = ()) -> List[HolderEvent]:
        """How many each owner holds: `spans`, counted."""
        out: List[HolderEvent] = []
        for s in self.spans(named, before, excluded, counted, traits):
            out.append(HolderEvent(s.start, s.owner, +1))
            if s.end is not None and s.end < before:
                out.append(HolderEvent(s.end, s.owner, -1))
        return sorted(out, key=lambda e: (e.height, e.puzzle_hash, e.delta))

    def to_json(self) -> dict:
        return {"version": CACHE_VERSION, "did": self.did.hex(), "through": self.through,
                "did_tip": self.did_tip and self.did_tip.hex(), "did_ended": self.did_ended,
                "nfts": {k.hex(): t.to_json() for k, t in self.nfts.items()},
                "watching": {k.hex(): [x.hex() for x in v] for k, v in self.watching.items()},
                "files_wanted": self.files_wanted, "files_ready": self.files_ready, "asked_at": self.asked_at}

    @classmethod
    def from_json(cls, data: dict) -> "CollectionCrawl":
        if data["version"] != CACHE_VERSION:
            raise ValueError("written by another version")
        return cls(bytes.fromhex(data["did"]), int(data["through"]),
                   bytes.fromhex(data["did_tip"]) if data["did_tip"] else None, bool(data["did_ended"]),
                   {bytes.fromhex(k): NftTrack.from_json(v) for k, v in data["nfts"].items()},
                   {bytes.fromhex(k): [bytes.fromhex(x) for x in v] for k, v in data["watching"].items()},
                   bool(data["files_wanted"]), bool(data["files_ready"]), float(data.get("asked_at") or 0.0))


def _file_of(nft) -> Tuple[Optional[bytes], List[str]]:
    try:
        meta = nft.info.metadata.parse_nft_metadata()
    except Exception:  # noqa: BLE001 -- metadata of another shape
        return None, []
    if meta is None or not meta.metadata_hash:
        return None, []
    return bytes(meta.metadata_hash), [str(u) for u in meta.metadata_uris][:MAX_URIS]


class _Whole:
    """A reader whose child lists are checked. A node that has not seen a spend yet answers that it made
    nothing, and a DID or a mint would be taken to have ended there for good. And a list kept on disk
    (flpcr.chain.settled) says of no child that it is spent: taken at its word, no mint would ever be found."""

    def __init__(self, reader):
        self._reader = reader

    def __getattr__(self, name):
        return getattr(self._reader, name)

    def children(self, coin_id: bytes) -> List[CoinState]:
        kids = self._reader.children(coin_id)
        if not kids:
            spend = self._reader.coin_spend(coin_id)
            if spend is not None and _creates(spend):
                raise NodeTrails(f"coin {coin_id.hex()[:12]}… is spent, and the node does not show what it created yet; "
                                 "trying again shortly")
        now = _states(self._reader, [k.coin.coin_id() for k in kids if k.spent_height is None])
        return [now.get(k.coin.coin_id()) or k for k in kids]


def _creates(spend) -> bool:
    """Whether a spend creates any coin (a melted singleton's may not)."""
    clvm = Clvm()
    out = clvm.deserialize(spend.puzzle_reveal).run(clvm.deserialize(spend.solution), MAX_COST, False)
    return any(c.parse_create_coin() is not None for c in out.value.to_list())


class _Ahead:
    """Reads a NodeReader will be asked for next, several at once: it keeps each answer."""

    def __init__(self, reader, pool: Optional[ThreadPoolExecutor]):
        self.reader, self.pool = reader, pool
        self._next: Dict[bytes, bytes] = {}  # coin -> the coin it made at a puzzle hash looked at
        self._looked: Set[bytes] = set()

    def line(self, tip: bytes, count: int) -> None:
        """The next `count` generations of a singleton, read together. Each names only the one before it, so
        finding them one by one takes a read after another: 1,150 for a DID that minted as often (2026-12-28).
        While its puzzle stays the same they all have one puzzle hash, and the node lists those at once. The
        list decides nothing: the walk still checks each generation, and reads what this did not."""
        if self.pool is None:
            return
        try:
            state = self.reader.coin_state(tip)
            if state is None or state.spent_height is None:
                return
            if state.coin.puzzle_hash not in self._looked:
                self._looked.add(state.coin.puzzle_hash)
                self._next.update((s.coin.parent_coin_info, s.coin.coin_id()) for s in self.reader.coins_at(state.coin.puzzle_hash)
                                  if s.coin.amount % 2 == 1)
        except RuntimeError:  # the walk reads for itself, and says what is wrong
            return
        ids = [tip]
        while len(ids) < count and ids[-1] in self._next:
            ids.append(self._next[ids[-1]])
        self.children(ids)  # and with them the records of all but the first
        self.spends(ids)

    def _all(self, read, coin_ids: List[bytes]) -> None:
        if self.pool is not None:
            for _ in self.pool.map(read, dict.fromkeys(coin_ids)):
                pass

    def states(self, coin_ids: List[bytes]) -> Dict[bytes, Optional[CoinState]]:
        """As `_states`, the batches side by side: 100,000 NFTs are a thousand of them."""
        if self.pool is None or len(coin_ids) <= STATES:
            return _states(self.reader, coin_ids)
        out: Dict[bytes, Optional[CoinState]] = {}
        for part in self.pool.map(self.reader.coin_states, [coin_ids[i:i + STATES] for i in range(0, len(coin_ids), STATES)]):
            out.update(part)
        return out

    def children(self, coin_ids: List[bytes]) -> None:
        if self.pool is not None:
            self.reader.read_children(coin_ids)
            self._all(self.reader.children, coin_ids)

    def spends(self, coin_ids: List[bytes]) -> None:
        self._all(self.reader.coin_spend, coin_ids)


def _states(reader, coin_ids: List[bytes]) -> Dict[bytes, Optional[CoinState]]:
    """Many coins' states: in batches where the reader can (NodeReader.coin_states)."""
    many = getattr(reader, "coin_states", None)
    return many(coin_ids) if many is not None else {k: reader.coin_state(k) for k in coin_ids}

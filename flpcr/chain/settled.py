"""Chain reads that can no longer change, kept on disk across restarts.

Owner, 2026-12-18: a restart rebuilt every distributor from the node, about 3 reads per
generation (a 198-generation distributor is ~600 reads), 8 distributors at once; coinset answered
the burst with HTTP 503 and 7 of 8 stayed unlisted for ~10 minutes ("are we calling to many thins
from coinset and need to stagger api calls?"). A coin that is spent, deep enough that no reorg
can undo it, never changes again: its record, its spend, and the coins its spend created. Those
are kept here, so a restart reads from the node only what happened since the last run.

What is kept, and only once `NodeReader` has seen it settled (spent at or below the settled
height, see flpcr.service.chain.NodeChain.settled_height):

  * `states`:   a spent coin's record (coin, created height, spent height);
  * `spends`:   that coin's puzzle reveal and solution;
  * `children`: the coins its spend created, with their created heights. A child's own spent
                height is not kept here: it may have changed since, so it is read as any coin is.

An unspent coin, a coin the node did not find, and anything spent above the settled height are
never written. One SQLite file per network; a file that cannot be opened or read turns the store
off (said once) and every read goes to the node, as before.
"""

from __future__ import annotations

import json
import pathlib
import sqlite3
import sys
import threading
from typing import List, Optional, Tuple

from chia_wallet_sdk import Coin, CoinSpend, CoinState


def _coin_row(coin: Coin) -> list:
    return [coin.parent_coin_info.hex(), coin.puzzle_hash.hex(), int(coin.amount)]


def _coin(row) -> Coin:
    return Coin(bytes.fromhex(row[0]), bytes.fromhex(row[1]), int(row[2]))


class SettledStore:
    def __init__(self, path):
        self.path = pathlib.Path(path)
        self.lock = threading.Lock()
        self.db: Optional[sqlite3.Connection] = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE IF NOT EXISTS states (coin_id BLOB PRIMARY KEY, coin TEXT NOT NULL, "
                       "created INTEGER NOT NULL, spent INTEGER NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS spends (coin_id BLOB PRIMARY KEY, puzzle BLOB NOT NULL, "
                       "solution BLOB NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS children (parent_id BLOB PRIMARY KEY, kids TEXT NOT NULL)")
            db.commit()
            self.db = db
        except (sqlite3.Error, OSError) as e:
            self._off(e)

    def _off(self, error: BaseException) -> None:
        if self.db is not None:
            try:
                self.db.close()
            except sqlite3.Error:
                pass
        self.db = None
        print(f"flpcr: settled-read store {self.path.name} is off ({type(error).__name__}: {error}); "
              "reading everything from the node", file=sys.stderr, flush=True)

    def _read(self, sql: str, args: tuple):
        with self.lock:
            if self.db is None:
                return None
            try:
                return self.db.execute(sql, args).fetchone()
            except sqlite3.Error as e:
                self._off(e)
                return None

    def _write(self, sql: str, args: tuple) -> None:
        with self.lock:
            if self.db is None:
                return
            try:
                self.db.execute(sql, args)
                self.db.commit()
            except sqlite3.Error as e:
                self._off(e)

    # --- reads -----------------------------------------------------------------------------

    def state(self, coin_id: bytes) -> Optional[CoinState]:
        row = self._read("SELECT coin, created, spent FROM states WHERE coin_id = ?", (coin_id,))
        if row is None:
            return None
        coin = _coin(json.loads(row[0]))
        if coin.coin_id() != coin_id:  # a damaged row is a miss, never an answer
            return None
        return CoinState(coin, int(row[2]), int(row[1]))

    def spend(self, coin_id: bytes, coin: Coin) -> Optional[CoinSpend]:
        row = self._read("SELECT puzzle, solution FROM spends WHERE coin_id = ?", (coin_id,))
        return None if row is None else CoinSpend(coin, bytes(row[0]), bytes(row[1]))

    def children(self, parent_id: bytes) -> Optional[List[CoinState]]:
        row = self._read("SELECT kids FROM children WHERE parent_id = ?", (parent_id,))
        if row is None:
            return None
        kids = []
        for coin_row, created in json.loads(row[0]):
            coin = _coin(coin_row)
            if coin.parent_coin_info != parent_id:
                return None
            kids.append(CoinState(coin, None, int(created)))
        return kids

    # --- writes (settled answers only: NodeReader decides) ------------------------------------

    def put_state(self, state: CoinState) -> None:
        if state.spent_height is None:
            return
        self._write("INSERT OR IGNORE INTO states (coin_id, coin, created, spent) VALUES (?, ?, ?, ?)",
                    (state.coin.coin_id(), json.dumps(_coin_row(state.coin)), int(state.created_height or 0),
                     int(state.spent_height)))

    def put_spend(self, spend: CoinSpend) -> None:
        self._write("INSERT OR IGNORE INTO spends (coin_id, puzzle, solution) VALUES (?, ?, ?)",
                    (spend.coin.coin_id(), bytes(spend.puzzle_reveal), bytes(spend.solution)))

    def put_children(self, parent_id: bytes, kids: List[CoinState]) -> None:
        rows: List[Tuple[list, int]] = [(_coin_row(k.coin), int(k.created_height or 0)) for k in kids]
        self._write("INSERT OR IGNORE INTO children (parent_id, kids) VALUES (?, ?)", (parent_id, json.dumps(rows)))

    def counts(self) -> dict:
        out = {}
        for table in ("states", "spends", "children"):
            row = self._read(f"SELECT COUNT(*) FROM {table}", ())
            out[table] = int(row[0]) if row else 0
        return out

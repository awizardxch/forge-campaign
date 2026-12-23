"""Payments stuck at a distributor's reserve address (Forge issue 740), read from chain.

A stray is a coin someone paid straight to the reserve address, in XCH or any CAT. Revision 2's
`refund_stray` returns one to the standard wallet that paid it; `sweep_stray` lets the guardian
place any other. This module finds what those two calls need: the parent coin, the CAT lineage,
and the sender's key, all of which the parent's own spend reveals.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Union

from chia_wallet_sdk import Cat, Clvm, Coin, PublicKey, standard_puzzle_hash



class NotAStray(ValueError):
    """The coin is not an unspent payment this distributor's leaves could move."""


@dataclass
class Stray:
    coin: Coin
    parent: Coin
    created_height: int
    cat: Optional[Cat]  # None: XCH
    sender_key: Optional[PublicKey]  # the standard wallet that paid it; None: only a sweep can move it

    @property
    def asset_id(self) -> Optional[bytes]:
        return self.cat.info.asset_id if self.cat else None

    @property
    def spendable(self) -> Union[Coin, Cat]:
        """What `Distributor.refund_stray` and `sweep_stray` take."""
        return self.cat or self.coin


def _wallet_key(inner) -> Optional[PublicKey]:
    """The key of an inner puzzle that is exactly the standard wallet puzzle, else None."""
    uncurried = inner.uncurry()
    if uncurried is None or len(uncurried.args) != 1:
        return None
    raw = uncurried.args[0].to_atom()
    try:
        key = PublicKey.from_bytes(raw) if raw is not None and len(raw) == 48 else None
    except Exception:  # not a curve point
        return None
    return key if key is not None and standard_puzzle_hash(key) == inner.tree_hash() else None


def read_stray(reader, d, coin_id: bytes) -> Stray:
    """The stray `coin_id` of distributor `d`, or NotAStray."""
    state = reader.coin_state(coin_id)
    if state is None:
        raise NotAStray("the coin is not on chain")
    if state.spent_height is not None:
        raise NotAStray("the coin is already spent")
    coin = state.coin
    if d.reserve_coin is not None and coin.coin_id() == d.reserve_coin.coin_id():
        raise NotAStray("the coin is the distributor's own reserve")
    parent_state, spend = reader.coin_state(coin.parent_coin_info), reader.coin_spend(coin.parent_coin_info)
    if parent_state is None or spend is None:
        raise NotAStray("the node does not show the coin's parent")
    if parent_state.coin.puzzle_hash == d.reserve_full_ph:  # also when `d` is a generation behind
        raise NotAStray("the coin is the distributor's own reserve")
    clvm = Clvm()
    puzzle, solution = clvm.deserialize(spend.puzzle_reveal), clvm.deserialize(spend.solution)
    if coin.puzzle_hash == d.reserve_ph:
        return Stray(coin, parent_state.coin, state.created_height, None, _wallet_key(puzzle))
    children = puzzle.puzzle().parse_child_cats(parent_state.coin, solution) or []
    cat = next((c for c in children if c.coin.coin_id() == coin_id), None)
    if cat is None or cat.info.hidden_puzzle_hash is not None or cat.info.p2_puzzle_hash != d.reserve_ph:
        raise NotAStray("the coin is not at this distributor's reserve address")
    info = puzzle.puzzle().parse_cat_info()
    inner = info.p2_puzzle.program if info is not None else None
    return Stray(coin, parent_state.coin, state.created_height, cat, _wallet_key(inner) if inner else None)


def find_strays(chain, d, limit: int = 50) -> list:
    """Every unspent stray a node shows: XCH and the reward CAT by puzzle hash, any other CAT by the
    hint wallets put on a payment. A foreign CAT sent without a hint is found only by its coin id.
    At most `limit` are read, the largest amounts first: anyone can send dust here, and each costs reads."""
    own = {d.reserve_ph, d.reserve_full_ph}
    found = {c.coin_id(): c.amount for c in chain.unspent_at(sorted(own))
             if d.reserve_coin is None or c.coin_id() != d.reserve_coin.coin_id()}
    # Every past reserve carries the same hint: only other puzzle hashes are worth a read here.
    found.update({c.coin_id(): c.amount for c in chain.hinted(d.reserve_ph) if c.puzzle_hash not in own})
    out = []
    for coin_id in sorted(found, key=lambda x: (-found[x], x))[:limit]:
        try:
            out.append(read_stray(chain.reader, d, coin_id))
        except NotAStray:  # the reserve itself, or a coin of its own past
            continue
    return sorted(out, key=lambda s: (s.created_height, s.coin.coin_id()))

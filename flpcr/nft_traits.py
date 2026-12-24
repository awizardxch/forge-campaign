"""Which NFTs of a collection a campaign pays, by the traits in their metadata files.

An NFT_HOLD campaign for a `col1` collection may name traits: `((trait, (value, ...)), ...)`. An NFT earns
only if, for every trait named, its file gives that trait one of the values named. So values of one trait
are alternatives and traits add up: Release 3 or 4, and Wizard @x. No traits: the whole collection.

The traits are the `attributes` of the CHIP-0007 file whose hash the NFT carries on chain, which is also the
file that names its collection, so nobody can change them after the mint. They are compared exactly, as
text. A whole number counts as its digits, since some tools write 3 and others "3".
"""

from __future__ import annotations

import hashlib
from typing import Iterable, List, Mapping, Optional, Tuple

from .clvm import sha256tree

Traits = Tuple[Tuple[str, Tuple[str, ...]], ...]  # what a campaign names, in its one order (`canonical`)
Pairs = Tuple[Tuple[str, str], ...]  # what one NFT's file says

MAX_TRAITS = 8  # a campaign may name
MAX_VALUES = 64  # over all its traits: they are revealed in the create spend
MAX_BYTES = 100  # of a trait's name or a value; a longer one in a file is not read
MAX_PAIRS = 100  # read of one file
KEY_TAG = b"flpcr-nft-traits-v1"


def text_of(value) -> Optional[str]:
    """A trait's name or value as text; None when it is of no kind a campaign can name."""
    if isinstance(value, bool):
        return None
    if isinstance(value, float):  # 3.0 is 3 to a page's JSON reader, so it is here
        if not value.is_integer():
            return None
        value = int(value)
    if isinstance(value, int):
        return str(value) if abs(value) < 2**53 else None
    if not isinstance(value, str) or not value:
        return None
    try:
        return value if len(value.encode()) <= MAX_BYTES else None
    except UnicodeEncodeError:  # half a character
        return None


def pairs_of(doc) -> Pairs:
    """The traits a parsed metadata file gives its NFT."""
    listed = doc.get("attributes") if isinstance(doc, dict) else None
    out = []
    for a in listed[:MAX_PAIRS] if isinstance(listed, list) else ():
        if isinstance(a, dict):
            name, value = text_of(a.get("trait_type")), text_of(a.get("value"))
            if name is not None and value is not None:
                out.append((name, value))
    return tuple(sorted(set(out)))


def canonical(given) -> Traits:
    """Traits as a campaign commits to them: no name or value twice, in the order of their bytes. `given`
    is {trait: [value, ...]} or [[trait, [value, ...]], ...]. ValueError if a campaign cannot name them."""
    items = list(given.items()) if isinstance(given, Mapping) else given
    if not isinstance(items, (list, tuple)):
        raise ValueError("traits is {trait: [value, ...]}")
    out = {}
    for item in items:
        if not isinstance(item, (list, tuple)) or len(item) != 2 or not isinstance(item[1], (list, tuple)):
            raise ValueError("traits is {trait: [value, ...]}")
        name, values = item
        if name in out:
            raise ValueError(f"trait {name!r} is named twice")
        if not values:
            raise ValueError(f"trait {name!r} names no value")
        for x in (name, *values):
            if not isinstance(x, str) or text_of(x) is None:
                raise ValueError(f"a trait's name and its values are text of 1 to {MAX_BYTES} bytes")
        out[name] = tuple(sorted(set(values), key=str.encode))
    if len(out) > MAX_TRAITS or sum(map(len, out.values())) > MAX_VALUES:
        raise ValueError(f"at most {MAX_TRAITS} traits and {MAX_VALUES} values")
    return tuple((k, out[k]) for k in sorted(out, key=str.encode))


def as_clvm(traits: Traits) -> List[list]:
    return [[name.encode(), [v.encode() for v in values]] for name, values in traits]


def matches(traits: Traits, pairs: Iterable[Tuple[str, str]]) -> bool:
    has = set(pairs)
    return all(any((name, v) in has for v in values) for name, values in traits)


def holders_key(target: bytes, traits: Traits) -> bytes:
    """What the holders of `target` with these traits are kept under: `target` itself without any. Two
    campaigns for different traits of one collection count different NFTs, so their records are apart."""
    return hashlib.sha256(KEY_TAG + target + sha256tree(as_clvm(traits))).digest() if traits else target


def to_json(traits: Traits) -> List[list]:
    return [[name, list(values)] for name, values in traits]

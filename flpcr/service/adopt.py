"""Adopting a posted root the engine cannot rebuild: the recovery path when the root on chain is wrong.

A root is checked against its rebuild at every boot (`core.CampaignService.boot`) and every watch
(`watcher.Watcher`), and a root that does not rebuild stops proofs there. That is right when the
root is a lie. It also strands a distributor when the root was posted honestly from data that
turned out to be incomplete, after its dispute window has closed (a guardian veto reaches only the
pending root): mainnet distributor 77a01b02, roots 112 on, posted from an LP crawl that had lost
the children of one LP spend (`flpcr.lp_crawl`, 2026-12-14). Once the crawl is fixed, those roots
can never be rebuilt, and every root since is cumulative over them.

A root still in its dispute window is never adopted: the guardian vetoes it. So the owner may name
posted roots to adopt (FLPCR_ADOPT_ROOTS, `Adoptions.parse`): for a named
root, and only when its rebuild disagrees with the chain, the service takes the root from its
published manifest instead of from the engine. Nothing the rebuild checks is skipped for it: the
manifest must be the one the chain committed (its hash), make the root the chain holds, span the
chain's window, and carry the chain's totals, within each campaign's schedule, with no holder's
cumulative below the root before. The engine then carries on from what that manifest pays, so
every later root is rebuilt again in full, from the fixed sources; an unnamed root that does not
rebuild still stops proofs, and a named one that does rebuild is simply rebuilt.

An adopted root pays what it paid: a holder it underpaid is not made whole by adoption. What a
fixed rebuild would have paid instead is the boot log's `adopted` entry to compare against.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from ..engine import Claim, EngineState, Root, files_heights
from ..links import EMPTY_LOG_HASH
from ..manifest import manifest_hash, row_of
from ..merkle import build_tree, row_leaf
from ..nft_files import files_from_json

ManifestLookup = Callable[[int, str], Optional[dict]]  # (root id, manifest hash hex) -> manifest JSON


class AdoptionRefused(ValueError):
    """A named root's manifest fails a check: the root is not adopted, and proofs stop there."""


@dataclass(frozen=True)
class Adoptions:
    """The posted roots the owner has named for adoption: launcher id -> (first, last) root ids,
    inclusive; and where their manifests are read. A launcher may be named more than once."""

    spans: Dict[bytes, Tuple[Tuple[int, int], ...]] = field(default_factory=dict)
    lookups: Tuple[Callable[[bytes], Optional[ManifestLookup]], ...] = ()

    @classmethod
    def parse(cls, text: str, lookups: Iterable[Callable[[bytes], Optional[ManifestLookup]]] = ()) -> "Adoptions":
        """`<launcher hex>:<first>-<last>` or `<launcher hex>:<root>`, comma-separated."""
        spans: Dict[bytes, List[Tuple[int, int]]] = {}
        for entry in (x.strip() for x in str(text or "").split(",")):
            if not entry:
                continue
            launcher, sep, ids = entry.partition(":")
            launcher = launcher.strip().removeprefix("0x")
            if not sep or len(launcher) != 64:
                raise ValueError(f"FLPCR_ADOPT_ROOTS entry {entry!r} is not <launcher hex>:<first>-<last>")
            first, _, last = ids.partition("-")
            lo, hi = int(first), int(last or first)
            if lo < 1 or hi < lo:
                raise ValueError(f"FLPCR_ADOPT_ROOTS entry {entry!r}: root ids run from 1, first to last")
            spans.setdefault(bytes.fromhex(launcher), []).append((lo, hi))
        return cls({k: tuple(v) for k, v in spans.items()}, tuple(lookups))

    def names(self, launcher_id: bytes, root_id: int) -> bool:
        return any(lo <= root_id <= hi for lo, hi in self.spans.get(launcher_id, ()))

    def manifest(self, launcher_id: bytes, root_id: int, hash_hex: str) -> Optional[dict]:
        """The first manifest a lookup finds under that hash (each is checked again by `adopt`)."""
        for make in self.lookups:
            lookup = make(launcher_id)
            if lookup is None:
                continue
            try:
                found = lookup(root_id, hash_hex)
            except Exception:  # noqa: BLE001 -- one lookup down is not the root's fault: try the next
                found = None
            if found is not None:
                return found
        return None


def root_from_manifest(data: dict) -> Root:
    h = bytes.fromhex
    claims = [Claim(h(c["campaign_id"]), row_of(c)[0], int(c["cumulative"]), b"",
                    (int(c["proof"]["path"]), [h(x) for x in c["proof"]["hashes"]]), row_of(c)[1])
              for c in data["claims"]]
    links = data.get("links") or {}
    return Root(h(data["distributor_id"]), int(data["root_id"]), int(data["start"]), int(data["end"]),
                h(data["root"]), {h(k): int(v) for k, v in data["totals"].items()}, claims,
                int(links.get("count", 0)), h(links.get("sha256", EMPTY_LOG_HASH.hex())), files_from_json(data.get("nft_files")))


def adopt(state: EngineState, rid: str, posted: dict, manifest: dict, campaigns: Iterable,
          rebuilt: Optional[EngineState] = None) -> Tuple[EngineState, Root]:
    """The engine state after posted root `rid`, taken from its manifest; AdoptionRefused naming
    the first check the manifest fails. `state` is the engine after the root before; `campaigns`
    the ones the rebuild covered (`core.root_campaigns`); `rebuilt` the engine's own state for the
    same window (None if the rebuild raised). `state` is not modified.

    What the manifest pays differs from what the engine computes; the difference is carried in
    `owed` (`rebuilt.accrued + rebuilt.owed - adopted accrual`) and later roots settle it from new
    emission (`engine.settle`), so holders the posted roots underpaid are made whole."""
    def refuse(why: str):
        raise AdoptionRefused(f"root {rid} cannot be adopted: {why}")

    try:
        root = root_from_manifest(manifest)
    except (KeyError, TypeError, ValueError) as e:
        refuse(f"its manifest does not parse ({type(e).__name__}: {e})")
    # The leaves and proofs are the engine's, rebuilt from the manifest's rows: what is hashed is
    # what the puzzle would check.
    rows = [(c.campaign_id, c.puzzle_hash, c.cumulative) for c in root.claims]
    if rows != sorted(rows) or any(amount <= 0 for _, _, amount in rows):
        refuse("its claims are not the engine's rows (sorted, each paying something)")
    if len({(cid, ph) for cid, ph, _ in rows}) != len(rows):
        refuse("its claims name a holder twice in one campaign")
    campaigns = list(campaigns)
    per_nft = {c.id for c in campaigns if c.params.per_nft}
    if any(c.nft != (c.campaign_id in per_nft) for c in root.claims):
        refuse("it pays addresses in a campaign that pays NFTs, or NFTs in one that does not")
    leaves = [row_leaf(root.distributor_id, cid, ph, amount, cid in per_nft) for cid, ph, amount in rows]
    try:  # a revision 2 root that closes campaigns nobody earned from pays no one (engine.run_epoch)
        tree, proofs = build_tree(leaves) if leaves or any(root.totals.values()) else (bytes(32), {})
    except ValueError as e:
        refuse(str(e))
    claims = [Claim(cid, ph, amount, leaf, proofs[leaf], cid in per_nft) for (cid, ph, amount), leaf in zip(rows, leaves)]
    if [c.proof for c in claims] != [c.proof for c in root.claims]:
        refuse("its proofs are not the tree its claims make")
    root = Root(root.distributor_id, root.root_id, root.start, root.end, tree, root.totals, claims,
                root.link_count, root.links_hash, root.nft_files)

    committed = posted.get("manifest_hash")
    if not committed or committed == bytes(32).hex():
        refuse("the chain committed no manifest for it")
    if manifest_hash(root).hex() != committed:
        refuse("its manifest is not the one the chain committed (manifest_hash)")
    if root.distributor_id != state.distributor_id:
        refuse("its manifest is another distributor's")
    if root.root_id != int(rid) or root.root_id != state.root_id + 1:
        refuse(f"its manifest is root {root.root_id}, the engine is at root {state.root_id}")
    if root.root.hex() != posted["root"]:
        refuse("its claims do not make the root on chain")
    if (root.start, root.end) != (posted["start"], posted["end"]) or (state.height is not None and root.start != state.height):
        refuse(f"its window [{root.start}, {root.end}) is not the chain's [{posted['start']}, {posted['end']}) "
               f"after the engine's {state.height}")
    totals: Dict[bytes, int] = {}
    for cid, _, amount in rows:
        totals[cid] = totals.get(cid, 0) + amount
    for c in campaigns:
        if c.revision >= 2 and c.end <= root.end:
            totals.setdefault(c.id, 0)
    if totals != root.totals or {k.hex(): v for k, v in sorted(totals.items())} != posted["totals"]:
        refuse("its totals are not its claims', or not the chain's")
    by_id = {c.id: c for c in campaigns}
    for cid, total in totals.items():
        camp = by_id.get(cid)
        if camp is None:
            refuse(f"it pays campaign {cid.hex()[:12]}, which the root does not cover")
        if total > camp.emittable(root.end):
            refuse(f"campaign {cid.hex()[:12]} is over its schedule")
    if root.link_count < state.link_count or (root.link_count == state.link_count and root.links_hash != state.links_hash):
        refuse("its link log rewrites the one the root before committed")

    # Cumulative: no holder of a campaign it covers may be paid less than the root before paid.
    accrued = {cid: dict(v) for cid, v in state.accrued.items()}
    paid = {(cid, ph): amount for cid, ph, amount in rows}
    for cid, camp in by_id.items():
        before = accrued.get(cid, {})
        for ph, x in before.items():
            if int(x) > paid.get((cid, ph), 0):
                refuse(f"holder {ph.hex()[:12]} of campaign {cid.hex()[:12]} is paid less than the root before paid")
        # A holder it pays is at exactly what it pays. One it leaves out, who was owed under a mojo,
        # restarts from 0, and `owed` below keeps the difference: accruals then sum to the total the
        # chain accepted, and no later total can pass the schedule. Revision 1 kept that part of a
        # mojo, and its adopted roots must go on rebuilding as they did.
        merged = {ph: x for ph, x in before.items() if (cid, ph) not in paid} if camp.revision == 1 else {}
        merged.update({ph: Fraction(amount) for (c, ph), amount in paid.items() if c == cid})
        accrued[cid] = merged
    owed = {cid: dict(v) for cid, v in (rebuilt.owed if rebuilt is not None else state.owed).items()}
    if rebuilt is not None:
        for cid in by_id:
            exact, got = rebuilt.accrued.get(cid, {}), accrued.get(cid, {})
            o = owed.setdefault(cid, {})
            for ph in set(exact) | set(got):
                o[ph] = o.get(ph, Fraction(0)) + exact.get(ph, Fraction(0)) - got.get(ph, Fraction(0))
    owed = {cid: {ph: x for ph, x in v.items() if x} for cid, v in owed.items()}
    owed = {cid: v for cid, v in owed.items() if v}
    heights = files_heights(campaigns, root.start, root.end)
    if not set(root.nft_files) <= set(heights):
        refuse("it records the NFTs of a collection it does not cover")
    files = {**state.nft_files, **(rebuilt.nft_files if rebuilt is not None else {}),
             **{k: (heights[k], f) for k, f in root.nft_files.items()}}
    engine = EngineState(state.distributor_id, root.root_id, root.end, accrued, root.link_count, root.links_hash, owed, files)
    return engine, root

"""The one list of distributor puzzles.

The order of LEAVES fixes the merkle tree, so it fixes every distributor's
puzzle hash: `contracts/build.py`, `scripts/mutate.py` and the driver all read
it from here. Plain data, no imports, so build tooling can load it without the
rest of the package.
"""

# Our leaves, in merkle order: contracts/puzzles/flpcr/<name>.rue.
LEAVES = ["init", "create", "post_root", "veto", "claim", "reclaim", "rotate", "delegate", "dispute", "resolve"]

# Our puzzles that are not leaves: compiled and pinned beside them.
# pinned_reserve_finalizer: upstream's reserve finalizer with the reserve's parent curried
# instead of read from the solution (audit 2026-11-11, B2 CP-06). Distributors launched
# before it run upstream's `reserve_finalizer`, which stays compiled and pinned beside it.
EXTRA = ["bond_launcher", "pinned_reserve_finalizer"]

# Revision 2: the same ten leaves in the same order, then the two that move a payment stuck at the
# reserve address (Forge issue 740). contracts/puzzles/flpcr_v2/<name>.rue,
# compiled to contracts/compiled_v2/ (docs/PUZZLES.md, "Revision 2", approved 2026-12-22). A
# launched distributor's puzzles never change, so revision 1 stays beside it, built and pinned as it
# was. EXTRA and UPSTREAM serve both.
LEAVES_V2 = [*LEAVES, "refund_stray", "sweep_stray"]
V2 = "v2/"  # the prefix of a revision 2 leaf's name in `sources()` and in the driver's mods

# Revision 3: revision 2's leaves with an init that also starts the list of paid NFTs, then the claim for
# whoever holds an NFT (flpcr.nft_rewards). The other eleven are revision 2's own files: only what is new is in
# contracts/puzzles/flpcr_v3/ and compiled_v3/. NOT LAUNCHED anywhere yet (simulator only, 2026-12-28).
LEAVES_V3 = [*LEAVES_V2, "claim_nfts"]
V3 = "v3/"
V3_PUZZLES = ["init", "claim_nfts"]

# Yakuhito's slot-machine at 2d37ba1, vendored verbatim under contracts/puzzles/.
UPSTREAM = {
    "action": "upstream/singleton/action.rue",
    "finalizer": "upstream/singleton/finalizer.rue",
    "reserve_finalizer": "upstream/singleton/reserve_finalizer.rue",
    "slot": "upstream/singleton/slot.rue",
    "p2_delegated_by_singleton": "upstream/singleton/p2_delegated_by_singleton.rue",
}


# Every puzzle revision this build can read and run, by number. A host launches with one of them and keeps
# managing the distributors of every other (flpcr.service.fleet).
REVISIONS = {1: LEAVES, 2: LEAVES_V2, 3: LEAVES_V3}


def leaves_of(revision: int) -> list:
    """The leaf names of a puzzle revision, in merkle order."""
    return REVISIONS[revision]


def leaf_source(name: str, revision: int) -> str:
    """What a revision's leaf is called in `sources()`: its own, or the earlier revision's it keeps."""
    if revision >= 3 and name in V3_PUZZLES:
        return V3 + name
    return V2 + name if revision >= 2 else name


def sources() -> dict:
    """name -> path under contracts/puzzles/, for every puzzle we compile."""
    out = dict(UPSTREAM)
    out.update({name: f"flpcr/{name}.rue" for name in LEAVES + EXTRA})
    out.update({f"{V2}{name}": f"flpcr_v2/{name}.rue" for name in LEAVES_V2})
    out.update({f"{V3}{name}": f"flpcr_v3/{name}.rue" for name in V3_PUZZLES})
    return out

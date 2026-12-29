"""Delete each assertion and each emitted guard in our leaves, one at a time,
and see if a test notices.

    python scripts/mutate.py            # every mutable line in contracts/puzzles/flpcr/ and flpcr_v2/
    python scripts/mutate.py claim      # only revision 1's claim.rue
    python scripts/mutate.py v2/claim   # only revision 2's; "v2" alone: all of revision 2
    python scripts/mutate.py --jobs 6   # that many mutants at a time

Two kinds of line are mutated:
  * `assert ...;` lines;
  * lines that emit a condition the leaf's safety rests on, one list element
    per line (see GUARDS): the height pin, authorizations, the delegation fee
    and slot spends. An `assert` is not the only way a leaf refuses; a deleted
    AssertHeightAbsolute let `h` be overstated with every suite still green
    (review 2026-10-19, FLPCR-05).

For each mutant the whole rue project is copied to a scratch directory, the
one line is removed, every puzzle is rebuilt with contracts/build.py into a
scratch compiled/ and the chain suites run against it (FLPCR_COMPILED). A
mutant whose tests still pass is a SURVIVOR: a line no test pins. Each
survivor needs a test that kills it or a written argument in
scripts/mutation-arguments.json. A mutant that does not compile is reported
and skipped.

The method is Forge's mutation rule, unchanged through V16 (first written up in
forgePuzzleV14.md section 4): "survived" is never read as "redundant" without
asking what else refused first.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

ROOT = pathlib.Path(__file__).resolve().parents[1]
CONTRACTS = ROOT / "contracts"
ARGUMENTS = ROOT / "scripts" / "mutation-arguments.json"
SUITES = ["tests/test_chain.py", "tests/test_differential.py", "tests/test_b2_fixes.py", "tests/test_late_final_root.py",
          "tests/test_strays.py"]  # b2: CP-08/CE-02 canonical atoms
# Which tests run a revision's leaves: revision 2's twins are named V2, and test_late_final_root is
# all revision 2 but for the class that shows the attack on revision 1. test_strays is all revision 2;
# its "without" and "alone" tests compile weakened builds of their own, so a mutant cannot change them.
SELECT = {"flpcr": "not V2 and not test_strays and (not test_late_final_root or Revision1)", "flpcr_v2": "V2 or test_late_final_root or (test_strays and not without and not alone)"}

sys.path.insert(0, str(CONTRACTS))
import build  # noqa: E402  (contracts/build.py: one compile path for the build and the mutants)

SHARED = ("shared.rue", "stray.rue")  # not puzzles: a line of one can change every leaf that imports it

# A line starting with one of these, ending in ",", is one element of a
# condition list and can be deleted on its own.
GUARDS = (
    "AssertHeightAbsolute",
    "AssertBeforeHeightAbsolute",
    "AggSigMe",
    "ReserveFee",
    "receive_from(",
    "authorize(",
    "authorize_by_spend(",
    "authorize_claim(",
    "spend_claim_slot(",
    "spend_delegation_slot(",
    "AssertHeightRelative",  # a stray's age (stray.rue)
    "release_stray(",
    "SendMessage {",     # a one-line message: dispute's bond message (2026-11-09)
    "ReceiveMessage {",  # ... and the bond launcher's receipt of it
)


def mutable(line: str) -> bool:
    s = line.strip()
    if s.startswith("assert "):
        return True
    return s.startswith(GUARDS) and s.endswith(",")


def compiles(project: pathlib.Path, out: pathlib.Path, names=None) -> bool:
    """Compile `names` (default every puzzle) of `project` into `out` and `out`_v2."""
    try:
        for name, rel in build.sources().items():
            if names is None or name in names:
                build.write_hex(name, out, build.compile_hex(rel, project))
    except build.CompileError:
        return False
    return True


def tests_pass(compiled: pathlib.Path, folder=None) -> bool:
    env = dict(os.environ, FLPCR_COMPILED=str(compiled))
    select = ["-k", SELECT[folder]] if folder else []
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", *select, *SUITES], cwd=ROOT, env=env,
                       capture_output=True, text=True)
    return r.returncode == 0


def run_mutant(baseline: pathlib.Path, folder: str, name: str, index: int) -> str:
    """"killed", "SURVIVED" or "NO BUILD" for the revision `folder` with one line of `name` deleted."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = pathlib.Path(tmp)
        shutil.copytree(CONTRACTS, tmp / "contracts", ignore=shutil.ignore_patterns("compiled", "compiled_v2", "compiled_v3"))
        target = tmp / "contracts" / "puzzles" / folder / name
        lines = target.read_text(encoding="utf-8").splitlines(keepends=True)
        target.write_text("".join(lines[:index] + lines[index + 1:]), encoding="utf-8")
        # Only what the line can change is compiled again: its own puzzle, or every puzzle of the
        # revision for a SHARED file. The rest is the baseline's.
        for out in ("compiled", "compiled_v2", "compiled_v3"):
            shutil.copytree(baseline / out, tmp / out)
        names = {n for n, rel in build.sources().items() if rel.startswith(folder + "/")
                 and (name in SHARED or name == rel.split("/")[-1])}
        if not compiles(tmp / "contracts", tmp / "compiled", names):
            return "NO BUILD"
        return "SURVIVED" if tests_pass(tmp / "compiled", folder) else "killed"


def main(argv) -> int:
    jobs = 1
    if "--jobs" in argv:
        i = argv.index("--jobs")
        jobs, argv = int(argv[i + 1]), argv[:i] + argv[i + 2:]
    only = set(argv)
    arguments = json.loads(ARGUMENTS.read_text()) if ARGUMENTS.exists() else {}
    with tempfile.TemporaryDirectory() as tmp:
        baseline = pathlib.Path(tmp)
        # A failing baseline would make every mutant look killed.
        if not compiles(CONTRACTS, baseline / "compiled") or not tests_pass(baseline / "compiled"):
            print("baseline does not pass; fix that first", file=sys.stderr)
            return 2
        todo = []
        for folder, prefix in (("flpcr", ""), ("flpcr_v2", "v2/")):
            for rue in sorted((CONTRACTS / "puzzles" / folder).glob("*.rue")):
                stem = prefix + rue.stem
                if only and stem not in only and not (prefix and "v2" in only):
                    continue
                todo += [(folder, rue.name, i, stem, line.strip())
                         for i, line in enumerate(rue.read_text(encoding="utf-8").splitlines()) if mutable(line)]
        survivors, killed, broken = [], 0, 0
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            for (_, _, i, stem, line), result in zip(todo, pool.map(lambda t: run_mutant(baseline, *t[:3]), todo)):
                label = f"{stem}:{i + 1}: {line}"
                note = arguments.get(f"{stem}: {line}") if result == "SURVIVED" else None
                print(f"{result:<9} {label}" + (f"  [argued: {note}]" if note else ""), flush=True)
                killed += result == "killed"
                broken += result == "NO BUILD"
                if result == "SURVIVED" and not note:
                    survivors.append(label)
    print(f"\n{killed} killed, {len(survivors)} unargued survivors, {broken} did not build")
    return 1 if survivors else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

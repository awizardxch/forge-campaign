"""No statement follows a return, raise, continue or break in the same block.

2026-12-18: a merge left `fleet = Fleet(...)` indented under the `return 2` of an `except`, so
`main()` reached `fleet.watcher_factory` with no fleet and flpcr-mainnet crash-looped on boot.
"""
import ast
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1] / "flpcr"
ENDS = (ast.Return, ast.Raise, ast.Continue, ast.Break)


def unreachable(tree: ast.AST):
    for node in ast.walk(tree):
        for field in ("body", "orelse", "finalbody", "handlers"):
            block = getattr(node, field, None)
            if not isinstance(block, list):
                continue
            for a, b in zip(block, block[1:]):
                if isinstance(a, ENDS):
                    yield b.lineno


class TestUnreachable(unittest.TestCase):
    def test_no_code_after_a_block_ends(self):
        found = [f"{p.relative_to(ROOT.parent)}:{line}"
                 for p in sorted(ROOT.rglob("*.py"))
                 for line in unreachable(ast.parse(p.read_text(encoding="utf-8")))]
        self.assertEqual(found, [], "unreachable statements")

    def test_the_guard_sees_the_2026_12_18_merge(self):
        src = "def main():\n    try:\n        x = 1\n    except ValueError:\n        return 2\n        fleet = 3\n    return fleet\n"
        self.assertEqual(list(unreachable(ast.parse(src))), [6])


if __name__ == "__main__":
    unittest.main()

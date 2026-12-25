"""The off-server copy of root manifests (scripts/copy_manifests.py)."""

import contextlib
import hashlib
import io
import json
import pathlib
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import copy_manifests as M

from flpcr import Root
from flpcr.manifest import committed_files, manifest_bytes, manifest_hash
from flpcr.nft_files import NftFiles
from flpcr.service.watcher import manifest_lookup

L = "ab" * 32


def manifest(n):
    data = M.canonical({"root_id": n, "claims": []})
    return hashlib.sha256(data).hexdigest(), json.loads(data)


class TestCopy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = pathlib.Path(tmp.name)
        self.served = dict(manifest(n) for n in (1, 2, 3))
        self.posted = {n: manifest(n)[0] for n in (1, 2, 3)}
        self.asked = []

    def fetch(self, launcher, h):
        self.assertEqual(launcher, L)
        self.asked.append(h)
        return self.served.get(h)

    def run_copy(self):
        self.asked.clear()
        return M.copy(L, self.posted, self.fetch, self.out)

    def test_all_are_copied_once_as_the_bytes_the_hash_is_of(self):
        r = self.run_copy()
        self.assertEqual((r["posted"], r["copied"], r["failed"], r["damaged"]), (3, 3, {}, []))
        for h in self.posted.values():
            self.assertEqual(hashlib.sha256((self.out / L / f"{h}.json").read_bytes()).hexdigest(), h)
        self.assertEqual(self.run_copy()["copied"], 0)
        self.assertEqual(self.asked, [])

    def test_a_file_the_chain_does_not_name_is_never_written(self):
        bad = self.posted[2]
        self.served[bad] = {"root_id": 2, "claims": ["another"]}
        r = self.run_copy()
        self.assertEqual((r["copied"], r["new"]), (2, [2]))
        self.assertIn("does not match", r["failed"][2])
        self.assertFalse((self.out / L / f"{bad}.json").exists())

    def test_one_not_served_is_told_once_and_asked_for_again(self):
        gone = self.served.pop(self.posted[1])
        self.assertEqual(self.run_copy()["new"], [1])
        again = self.run_copy()
        self.assertEqual((again["new"], again["failed"]), ([], {1: "not served"}))
        self.served[self.posted[1]] = gone
        self.assertEqual(self.run_copy()["copied"], 1)
        self.assertEqual(json.loads((self.out / L / "index.json").read_text())["not_served"], [])

    def test_one_that_fails_does_not_stop_the_others(self):
        def fetch(launcher, h):
            if h == self.posted[1]:
                raise OSError("reset")
            return self.served[h]
        r = M.copy(L, self.posted, fetch, self.out)
        self.assertEqual((r["copied"], list(r["failed"])), (2, [1]))

    def test_a_root_without_a_manifest_is_not_missing(self):
        self.posted[4] = M.ZERO
        self.assertEqual((self.run_copy()["posted"], self.run_copy()["failed"]), (3, {}))

    def test_a_damaged_copy_is_told_and_left(self):
        self.run_copy()
        path = self.out / L / f"{self.posted[3]}.json"
        path.write_bytes(b"{}")
        self.assertEqual(self.run_copy()["damaged"], [path.name])
        self.assertEqual(path.read_bytes(), b"{}")

    def test_the_service_restores_late_files_from_a_copy(self):
        """What the copy is for: the service's own reader takes the NFT records from it."""
        files = {b"\x05" * 32: NftFiles({b"\x01" * 32: 0, b"\x02" * 32: 777}, frozenset({b"\x03" * 32}))}
        root = Root(b"\xab" * 32, 1, 10, 20, b"\x09" * 32, {}, [], nft_files=files)
        h = manifest_hash(root).hex()
        M.copy(L, {1: h}, lambda *_: json.loads(json.dumps(json.loads(manifest_bytes(root)))), self.out)
        self.assertEqual((self.out / L / f"{h}.json").read_bytes(), manifest_bytes(root))
        self.assertEqual(committed_files(manifest_lookup(str(self.out / L))(1, h), h), files)


class TestMain(unittest.TestCase):
    def run_main(self, out, fleet, roots):
        def resync(reader, puzzles, launcher):
            if launcher.hex() not in roots:
                raise ValueError("no such singleton")
            return types.SimpleNamespace(roots={str(n): {"manifest_hash": manifest(n)[0]} for n in roots[launcher.hex()]})

        def get(url):
            if url.endswith("/fleet"):
                return {"distributors": [{"launcher_id": x} for x in fleet]}
            return next(manifest(n)[1] for n in range(9) if url.endswith(manifest(n)[0]))
        text = io.StringIO()
        with mock.patch.object(M, "get", get), mock.patch("flpcr.chain.resync.resync", resync), contextlib.redirect_stdout(text):
            return M.main(["testnet11", str(out)]), text.getvalue()

    def test_a_distributor_the_service_stopped_listing_is_still_copied(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = pathlib.Path(tmp)
            other = "cd" * 32
            self.assertEqual(self.run_main(out, [L, other], {L: [1], other: [2]})[0], 0)
            self.assertEqual(self.run_main(out, [L], {L: [1], other: [2, 3]})[0], 0)
            self.assertTrue((out / other / f"{manifest(3)[0]}.json").is_file())

    def test_one_unread_distributor_fails_the_run_but_not_the_others(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = pathlib.Path(tmp)
            code, text = self.run_main(out, ["01" * 32, L], {L: [1]})
            self.assertEqual(code, 1)
            self.assertIn("chain not read", text)
            self.assertTrue((out / L / f"{manifest(1)[0]}.json").is_file())

    def test_an_empty_fleet_is_a_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.run_main(pathlib.Path(tmp), [], {})[0], 1)


if __name__ == "__main__":
    unittest.main()

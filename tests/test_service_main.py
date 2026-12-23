"""`flpcr.service.main.main()` gets as far as serving, with and without root adoptions.

Forge PR 677 shipped with the Fleet construction indented under the adoptions parser's `except`, so
`fleet` was unbound and both FLPCR services crash-looped at start (2026-12-18). Nothing ran main()."""

import unittest
from unittest import mock

try:
    import flpcr.service.main as service_main

    HAVE = True
except (ImportError, FileNotFoundError):  # pragma: no cover
    HAVE = False

LAUNCHER = "77a01b02d2379f1a94187fdcb6f440b41cf7b644e74a12979211356d23c8bde2"


class Served(Exception):
    pass


@unittest.skipUnless(HAVE, "chia-wallet-sdk missing")
class TestMainStarts(unittest.TestCase):
    def start(self, **env):
        import tempfile
        base = {"FLPCR_NETWORK": "mainnet", "FLPCR_LAUNCHER": LAUNCHER, "FLPCR_CACHE_DIR": tempfile.mkdtemp(),
                "FLPCR_WATCH": "1", "PORT": "0"}
        seen = {}

        def serve(*args, fleet=None, **kw):
            seen["fleet"] = fleet
            raise Served()

        with mock.patch.dict("os.environ", {**base, **env}, clear=True), \
                mock.patch.object(service_main, "live_source_factory", lambda *a, **k: (lambda cs: None)), \
                mock.patch.object(service_main, "serve", serve):
            try:
                code = service_main.main()
            except Served:
                return seen["fleet"]
            return code

    def test_it_reaches_serve(self):
        fleet = self.start()
        self.assertIsNotNone(fleet)
        self.assertFalse(fleet.adoptions.names(bytes.fromhex(LAUNCHER), 112))

    def test_it_reaches_serve_with_adoptions(self):
        fleet = self.start(FLPCR_ADOPT_ROOTS=f"{LAUNCHER}:112-200")
        self.assertTrue(fleet.adoptions.names(bytes.fromhex(LAUNCHER), 112))

    def test_a_bad_adoption_list_stops_it(self):
        self.assertEqual(self.start(FLPCR_ADOPT_ROOTS="nonsense"), 2)


if __name__ == "__main__":
    unittest.main()

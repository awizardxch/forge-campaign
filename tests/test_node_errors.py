"""A node that fails a read or a push (owner, 2026-11-29: coinset answered HTTP 503 while the mempool
was full, and a 🪙 launch's wait for its block ended in an error nobody caught, leaving the launch
marked as pushing). Waits ask again until their deadline; a push with no answer is NodeBusy."""

import io
import types
import unittest
import urllib.error

try:
    from flpcr.service.chain import NodeBusy, NodeChain
    from flpcr.service.core import CampaignService
    from flpcr.service.fleet import Fleet
    HAVE_CHAIN = True
except ImportError:  # pragma: no cover
    HAVE_CHAIN = False


def http_503():
    return urllib.error.HTTPError("https://api.coinset.org/x", 503, "Service Unavailable", {}, io.BytesIO(b""))


class FlakyChain:
    """confirmed_at fails `fails` times with HTTP 503, then answers `height`."""

    def __init__(self, fails, height=None):
        self.fails, self.height, self.calls = fails, height, 0

    def confirmed_at(self, coin_id):
        self.calls += 1
        if self.calls <= self.fails:
            raise http_503()
        return self.height


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk missing")
class TestWaitsSurviveReadErrors(unittest.TestCase):
    def waiters(self, chain):
        return [lambda c, w, p: Fleet.wait_for(types.SimpleNamespace(chain=chain), c, w, p),
                lambda c, w, p: CampaignService._wait(types.SimpleNamespace(chain=chain), c, w, p)]

    def test_a_503_is_asked_again_and_the_block_is_found(self):
        for i in range(2):
            chain = FlakyChain(fails=3, height=9_641_100)
            self.assertEqual(self.waiters(chain)[i](b"\x01" * 32, 5, 0), 9_641_100)
            self.assertEqual(chain.calls, 4)

    def test_the_deadline_is_a_runtime_error_naming_the_last_answer(self):
        for i in range(2):
            chain = FlakyChain(fails=10**9)
            with self.assertRaises(RuntimeError) as e:
                self.waiters(chain)[i](b"\x01" * 32, 0, 0)
            self.assertIn("not confirmed within", str(e.exception))
            self.assertIn("503", str(e.exception))


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk missing")
class TestPushWithNoAnswer(unittest.TestCase):
    def test_a_503_on_push_is_node_busy(self):
        chain = NodeChain("https://node.test")

        def rpc(endpoint, body, attempts=3):
            raise http_503()
        chain.rpc = rpc
        from chia_wallet_sdk import Signature
        with self.assertRaises(NodeBusy) as e:
            chain.push([], Signature.infinity())
        self.assertIn("did not answer the push", str(e.exception))


if __name__ == "__main__":
    unittest.main()

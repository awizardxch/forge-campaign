"""A spend is never built on a node that trails the chain (flpcr.service.chain.NodeChain.spend_height).

Owner, 2026-12-18: coinset served the Hetzner service a node about 40 blocks behind the chain. A
claim's spend asserts it lands before `h + 32`, so every claim built on that peak was refused on
push with ASSERT_BEFORE_HEIGHT_ABSOLUTE_FAILED. Now the claim waits until the node catches up."""

import json
import time
import unittest
from unittest import mock

from flpcr.nodes import NodeSet

try:
    from flpcr.service.chain import NodeBehind, NodeChain, SimChain

    HAVE = True
except (ImportError, FileNotFoundError):  # pragma: no cover
    HAVE = False

import test_joint
from test_joint import HAVE_CHAIN


class Node:
    def __init__(self, peak, records=None):
        self.peak, self.records, self.calls = peak, records or {}, []

    def __call__(self, req, timeout):
        endpoint = req.full_url.rsplit("/", 1)[1]
        self.calls.append(endpoint)
        if endpoint == "get_blockchain_state":
            return json.dumps({"success": True, "blockchain_state": {"peak": self.peak}}).encode()
        h = json.loads(req.data)["height"]
        return json.dumps({"success": True, "block_record": self.records[h]}).encode()


@unittest.skipUnless(HAVE, "chia-wallet-sdk missing")
class TestSpendHeight(unittest.TestCase):
    def chain(self, node):
        return NodeChain(NodeSet("https://api.coinset.org", opener=node))

    def test_a_fresh_transaction_block(self):
        self.assertEqual(self.chain(Node({"height": 100, "timestamp": int(time.time()) - 30})).spend_height(), 100)

    def test_a_stale_transaction_block_is_refused(self):
        with self.assertRaises(NodeBehind) as e:
            self.chain(Node({"height": 100, "timestamp": int(time.time()) - 900})).spend_height()
        self.assertIn("trails the chain", str(e.exception))

    def test_a_non_transaction_peak_is_dated_by_its_transaction_block(self):
        node = Node({"height": 101, "prev_transaction_block_height": 99},
                    {99: {"timestamp": int(time.time()) - 900}})
        with self.assertRaises(NodeBehind):
            self.chain(node).spend_height()
        node.records[99]["timestamp"] = int(time.time()) - 60
        self.assertEqual(self.chain(node).spend_height(), 99)

    def test_peak_alone_is_not_checked(self):  # status and health still read a behind node
        self.assertEqual(self.chain(Node({"height": 100, "timestamp": 1})).peak(), 100)


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestAJointClaimWaitsForTheNode(test_joint.TestJointClaims):
    def test_it_waits_while_the_node_is_behind_then_pays(self):
        fx = self.fx
        out = fx.fleet.joint.submit(self.body(), run=False)
        p = fx.fleet.joint.queue[out["request"]]
        fx.fleet.joint.retry_seconds = 0
        real, calls = SimChain.spend_height, []

        def behind_twice(chain, *a, **kw):
            calls.append(1)
            if len(calls) <= 2:
                raise NodeBehind("the node's newest block is 900 s old")
            return real(chain, *a, **kw)

        height = fx.w.sim.height()
        with mock.patch.object(SimChain, "spend_height", behind_twice):
            done = fx.fleet.joint.run(p)
        self.assertTrue(done["pushed"], done)
        self.assertEqual(len(calls), 3)
        self.assertEqual(fx.w.sim.height(), height + 1, "pushed once, after the node caught up")

    def test_a_node_that_stays_behind_pushes_nothing(self):
        fx = self.fx
        out = fx.fleet.joint.submit(self.body(), run=False)
        p = fx.fleet.joint.queue[out["request"]]
        fx.fleet.joint.retry_seconds = 0
        height = fx.w.sim.height()
        with mock.patch.object(SimChain, "spend_height", side_effect=NodeBehind("behind"), autospec=True):
            done = fx.fleet.joint.run(p)
        self.assertFalse(done["pushed"])
        self.assertIn("behind", p.detail)
        self.assertEqual(fx.w.sim.height(), height, "nothing pushed")


for name in [n for n in dir(TestAJointClaimWaitsForTheNode) if n.startswith("test_") and
             n not in ("test_it_waits_while_the_node_is_behind_then_pays", "test_a_node_that_stays_behind_pushes_nothing")]:
    setattr(TestAJointClaimWaitsForTheNode, name, None)  # the inherited joint tests run in test_joint

if __name__ == "__main__":
    unittest.main()

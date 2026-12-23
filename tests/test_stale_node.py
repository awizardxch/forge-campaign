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
    from flpcr.chain.node_reader import NodeTrails
    from flpcr.service.chain import NodeBehind, NodeChain, SimChain
    from flpcr.service.core import CampaignService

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

    def test_a_stale_answer_is_asked_again_by_every_route(self):
        """Owner, 2026-12-22: with its key coinset answered from a node 28 blocks behind, without it
        from a fresh one, and 14 claims were refused after 20 tries."""
        now, asked = int(time.time()), []

        def coinset(req, timeout):
            keyed, endpoint = req.has_header("Authorization"), req.full_url.rsplit("/", 1)[1]
            asked.append((keyed, endpoint))
            if endpoint == "push_tx":
                return json.dumps({"success": True, "status": "SUCCESS"}).encode()
            peak = {"height": 72, "timestamp": now - 600} if keyed else {"height": 100, "timestamp": now - 20}
            return json.dumps({"success": True, "blockchain_state": {"peak": peak}}).encode()

        nodes = NodeSet("https://api.coinset.org", coinset_key="cs_x", opener=coinset)
        self.assertEqual(NodeChain(nodes).spend_height(), 100)
        asked.clear()
        self.assertTrue(nodes.push("push_tx", {})["success"])
        self.assertEqual([k for k, _ in asked], [False, True], "the fresh route first, then the usual one too")

    def test_the_same_url_may_answer_from_a_fresher_node(self):
        now = int(time.time())
        peaks = [{"height": 72, "timestamp": now - 600}] * 2 + [{"height": 100, "timestamp": now - 20}]
        self.assertEqual(self.chain(lambda req, t: json.dumps(
            {"success": True, "blockchain_state": {"peak": peaks.pop(0)}}).encode()).spend_height(), 100)

    def test_every_route_behind_names_the_newest(self):
        now = int(time.time())
        nodes = NodeSet("https://api.coinset.org", coinset_key="cs_x", opener=lambda req, t: json.dumps(
            {"success": True, "blockchain_state": {"peak": {"height": 72, "timestamp": now - 900} if req.has_header("Authorization")
                                                   else {"height": 90, "timestamp": now - 500}}}).encode())
        with self.assertRaisesRegex(NodeBehind, r"\(90\) is 50\d s old"):
            NodeChain(nodes).spend_height()

    def test_a_push_a_trailing_node_refuses_is_offered_to_the_next(self):
        def node(errors):
            sent = []
            def answer(req, timeout):
                host = req.full_url.split("/")[2]
                sent.append(host)
                return json.dumps({"success": False, "error": errors[host]} if errors.get(host) else {"success": True}).encode()
            return NodeSet("https://a.test", ("https://b.test",), opener=answer), sent
        nodes, sent = node({"a.test": "Failed: UNKNOWN_UNSPENT"})
        self.assertTrue(nodes.push("push_tx", {})["success"])
        nodes, sent = node({"a.test": "Failed: UNKNOWN_UNSPENT", "b.test": "Failed: UNKNOWN_UNSPENT"})
        self.assertFalse(nodes.push("push_tx", {})["success"])
        nodes, sent = node({"a.test": "Failed: DOUBLE_SPEND"})
        self.assertIn("DOUBLE_SPEND", nodes.push("push_tx", {})["error"])
        self.assertEqual(sent, ["a.test"], "a refusal of the bundle itself stands")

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

    def test_it_waits_for_a_node_that_lacks_a_spend_the_peers_show(self):
        fx = self.fx
        p = fx.fleet.joint.queue[fx.fleet.joint.submit(self.body(), run=False)["request"]]
        fx.fleet.joint.retry_seconds = 0
        real, calls = CampaignService.follow, []

        def trails_once(svc):
            calls.append(1)
            if len(calls) == 1:
                raise NodeTrails("the node does not show what it created yet")
            return real(svc)
        with mock.patch.object(CampaignService, "follow", trails_once):
            self.assertTrue(fx.fleet.joint.run(p)["pushed"])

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
             n not in ("test_it_waits_for_a_node_that_lacks_a_spend_the_peers_show",
                       "test_it_waits_while_the_node_is_behind_then_pays", "test_a_node_that_stays_behind_pushes_nothing")]:
    setattr(TestAJointClaimWaitsForTheNode, name, None)  # the inherited joint tests run in test_joint

class TestRefreshForgetsEmptyChildLists(unittest.TestCase):
    def test_a_spent_coin_with_no_children_is_asked_again(self):
        """A node that had not seen a spend answers no children; kept, that would fail every replay."""
        from flpcr.chain.node_reader import NodeReader

        kid = {"coin": {"parent_coin_info": "0x" + "aa" * 32, "puzzle_hash": "0x" + "bb" * 32, "amount": 1},
               "confirmed_block_index": 5, "spent": True, "spent_block_index": 6}
        answers, asked = [[], [kid]], []

        def rpc(endpoint, body):
            asked.append(endpoint)
            return {"coin_records": answers.pop(0)}

        reader = NodeReader(rpc)
        self.assertEqual(reader.children(b"\xaa" * 32), [])
        reader.refresh()
        self.assertEqual(len(reader.children(b"\xaa" * 32)), 1)
        reader.refresh()
        self.assertEqual(len(reader.children(b"\xaa" * 32)), 1)
        self.assertEqual(len(asked), 2, "a list that is not empty is kept")


if __name__ == "__main__":
    unittest.main()

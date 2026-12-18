"""Fallback nodes beside coinset, and coinset's API key (owner, 2026-11-29). flpcr/nodes.py."""

import io
import json
import unittest
import urllib.error

from flpcr.nodes import NodeSet, is_coinset, parse_failovers

KEY = "cs_test_secret"
COINSET = "https://api.coinset.org"
BACKUP = "https://node.backup.example"


def http_503(url):
    return urllib.error.HTTPError(url, 503, "Service Unavailable", {}, io.BytesIO(b""))


class Net:
    """A fake network: `down` hosts answer 503; every request is recorded with its headers."""

    def __init__(self, down=(), answers=None):
        self.down, self.answers, self.seen = set(down), answers or {}, []

    def __call__(self, req, timeout):
        host = req.full_url.split("/")[2]
        self.seen.append((req.full_url, dict(req.header_items())))
        if host in self.down:
            raise http_503(req.full_url)
        return json.dumps(self.answers.get(host, {"success": True, "from": host})).encode()


class TestCrawlReads(unittest.TestCase):
    """Owner, 2026-12-18 (flpcr-mainnet): the LP crawl read each call once, so one HTTP 503 from a
    busy coinset ended the crawl refresh, and with it the live preview of the distributor it ran
    for (two distributors showed no "Yours per day" for hours)."""

    def setUp(self):
        from unittest import mock

        import flpcr.lp_crawl as lp_crawl
        self.lp_crawl = lp_crawl
        patch = mock.patch.object(lp_crawl, "CRAWL_PAUSE", 0)
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_crawl_read_is_asked_again_after_a_503(self):
        net = Net(down={"api.coinset.org"})
        calls = {"n": 0}
        real = net.__call__

        def flaky(req, timeout):
            calls["n"] += 1
            if calls["n"] == 2:
                net.down.clear()  # coinset answers the second round
            return real(req, timeout)
        rpc = self.lp_crawl.node_rpc(NodeSet(COINSET, (), KEY, opener=flaky))
        self.assertEqual(rpc("get_coin_records_by_puzzle_hash", {})["from"], "api.coinset.org")
        self.assertEqual(calls["n"], 2)  # the 503, then the answer

    def test_a_crawl_read_gives_up_after_its_rounds(self):
        net = Net(down={"api.coinset.org"})
        rpc = self.lp_crawl.node_rpc(NodeSet(COINSET, (), KEY, opener=net))
        with self.assertRaises(urllib.error.HTTPError):
            rpc("get_coin_records_by_puzzle_hash", {})
        self.assertEqual(len(net.seen), self.lp_crawl.CRAWL_ATTEMPTS)


class TestNodeSet(unittest.TestCase):
    def nodes(self, net, key=KEY):
        return NodeSet(COINSET, (BACKUP,), key, opener=net)

    def test_a_read_falls_back_when_coinset_does_not_answer(self):
        net = Net(down={"api.coinset.org"})
        self.assertEqual(self.nodes(net).call("get_blockchain_state", {})["from"], "node.backup.example")
        self.assertEqual([u.split("/")[2] for u, _ in net.seen], ["api.coinset.org", "node.backup.example"])

    def test_an_answer_stands_even_a_refusal(self):
        net = Net(answers={"api.coinset.org": {"success": False, "error": "coin not found"}})
        with self.assertRaisesRegex(RuntimeError, "coin not found"):
            self.nodes(net).rpc()("get_coin_record_by_name", {})
        self.assertEqual(len(net.seen), 1, "a node that answered is not asked past")

    def test_no_node_answers_raises_the_last_error(self):
        net = Net(down={"api.coinset.org", "node.backup.example"})
        with self.assertRaises(urllib.error.HTTPError):
            self.nodes(net).call("get_blockchain_state", {})

    def test_the_key_goes_to_coinset_only(self):
        net = Net(down={"api.coinset.org"})
        self.nodes(net).call("get_blockchain_state", {})
        (_, coinset_headers), (_, backup_headers) = net.seen
        self.assertEqual(coinset_headers.get("Authorization"), f"Bearer {KEY}")
        self.assertNotIn("Authorization", backup_headers)
        net = Net()
        self.nodes(net, key=None).call("get_blockchain_state", {})
        self.assertNotIn("Authorization", net.seen[0][1], "no key set: no header")

    def test_a_refused_key_is_dropped_not_the_node(self):
        seen = []

        def net(req, timeout):
            headers = dict(req.header_items())
            seen.append("Authorization" in headers)
            if "Authorization" in headers:
                raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b""))
            return b'{"success": true}'
        ns = NodeSet(COINSET, (), KEY, opener=net)
        self.assertTrue(ns.call("get_blockchain_state", {})["success"])
        self.assertTrue(ns.call("get_blockchain_state", {})["success"])
        self.assertEqual(seen, [True, False, False], "asked once with the key, then without it")

    def test_a_push_taken_by_one_node_is_sent_to_the_others(self):
        net = Net()
        verdict = self.nodes(net).push("push_tx", {"spend_bundle": {}})
        self.assertEqual(verdict["from"], "api.coinset.org")
        self.assertEqual(len(net.seen), 2, "the backup gets a copy")

    def test_a_push_coinset_drops_goes_to_the_backup(self):
        net = Net(down={"api.coinset.org"})
        self.assertEqual(self.nodes(net).push("push_tx", {})["from"], "node.backup.example")

    def test_a_refused_push_is_not_copied(self):
        net = Net(answers={"api.coinset.org": {"success": False, "error": "DOUBLE_SPEND"}})
        self.assertFalse(self.nodes(net).push("push_tx", {})["success"])
        self.assertEqual(len(net.seen), 1)

    def test_describe_names_hosts_never_the_key(self):
        text = self.nodes(Net()).describe()
        self.assertIn("node.backup.example", text)
        self.assertIn("coinset key set", text)
        self.assertNotIn(KEY, text)
        self.assertNotIn(KEY, repr(self.nodes(Net())))


class TestEnv(unittest.TestCase):
    def test_failovers_are_plain_https_urls_in_order(self):
        got = parse_failovers(" https://a.example/rpc/ , http://b.example, https://u:p@c.example, "
                              "https://d.example?key=1, https://a.example/rpc, ,https://e.example", COINSET)
        self.assertEqual(got, ["https://a.example/rpc", "https://e.example"])
        self.assertEqual(parse_failovers(f"{COINSET}/", COINSET), [], "the primary is not its own fallback")

    def test_from_env(self):
        ns = NodeSet.from_env({"COINSET_API_KEY": f" {KEY} ", "FLPCR_NODE_FAILOVER_URLS": BACKUP}, COINSET + "/")
        self.assertEqual((ns.primary, ns.failovers, ns.coinset_key), (COINSET, (BACKUP,), KEY))
        self.assertIsNone(NodeSet.from_env({}, COINSET).coinset_key)

    def test_coinset_hosts(self):
        self.assertTrue(is_coinset("https://api.coinset.org") and is_coinset("https://testnet11.api.coinset.org"))
        self.assertFalse(is_coinset("https://coinset.org.evil.example") or is_coinset("https://notcoinset.org"))


if __name__ == "__main__":
    unittest.main()

"""The Forge router's full-node peers in front of the service's node (flpcr.peer_reads, NodeChain).

Owner, 2026-12-22: coinset, the only chain source, was 28 blocks behind and 14 claims were refused.
Held here: what peers may answer and what is checked, that anything short of an answer is the node's
as before, that no spend builds on a coin the node lacks, and that a root is the node's alone."""

import io
import json
import pathlib
import tempfile
import time
import types
import unittest
import unittest.mock
import urllib.error
import urllib.request

try:
    from chia_wallet_sdk import Clvm, Coin, CoinSpend, Signature, SpendBundle

    from flpcr.chain.node_reader import NodeTrails
    from flpcr.nodes import NodeSet
    from flpcr.peer_reads import REST_SECONDS, PeerReads
    from flpcr.service import chain as chain_module
    from flpcr.service.chain import NodeBehind, NodeBusy, NodeChain, PushRefused
    from flpcr.service.core import CampaignService
    HAVE = True
except (ImportError, FileNotFoundError):  # pragma: no cover
    HAVE = False

BY_NAME, BY_PH, BY_HINT = "get_coin_record_by_name", "get_coin_records_by_puzzle_hashes", "get_coin_records_by_hint"
SPEND, KIDS = "get_puzzle_and_solution", "get_coin_records_by_parent_ids"


def x(b):
    return "0x" + b.hex()


def coin_json(c):
    return {"parent_coin_info": x(c.parent_coin_info), "puzzle_hash": x(c.puzzle_hash), "amount": c.amount}


def rec(c, created, spent=0):
    return {"coin": coin_json(c), "confirmed_block_index": created, "spent": spent > 0, "spent_block_index": spent}


def peers_at(height, **more):
    return Source(get_peer_peak={"height": height}, **more)


def http_error(code):
    return urllib.error.HTTPError("http://peers", code, "", {}, io.BytesIO(b""))


class Source:
    """A node or the peers: `answers` by route (a dict, an exception, or a function of the body)."""

    def __init__(self, **answers):
        self.answers, self.calls, self.auth = answers, [], []

    def __call__(self, req, timeout):
        route = req.full_url.rsplit("/", 1)[1]
        self.calls.append(route)
        self.auth.append(req.get_header("Authorization"))
        out = self.answers.get(route, http_error(503))
        out = out(json.loads(req.data)) if callable(out) else out
        if isinstance(out, Exception):
            raise out
        return json.dumps({"success": True, **out}).encode()


def node_at(height, age=20, **more):
    return Source(get_blockchain_state={"blockchain_state": {"peak": {"height": height, "timestamp": int(time.time()) - age}}}, **more)


@unittest.skipUnless(HAVE, "chia-wallet-sdk missing")
class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.token = pathlib.Path(tmp.name) / "token"
        self.token.write_text("one\n")
        self.now = 0.0
        self.puzzle = Clvm().alloc([1, 2, 3])
        self.coin = Coin(b"\x01" * 32, bytes(self.puzzle.tree_hash()), 7)
        self.other = Coin(b"\x02" * 32, b"\x03" * 32, 9)

    def peers(self, source):
        return PeerReads("http://router-peers:4185", self.token, rate=0, opener=source, clock=lambda: self.now)

    def chain(self, node, peers=None):
        return NodeChain(NodeSet("https://api.coinset.org", opener=node), peers=self.peers(peers) if peers else None)


class TestClient(Base):
    def name(self, record, coin=None):
        source = Source(**{BY_NAME: {"coin_record": record}})
        return self.peers(source).read(BY_NAME, {"name": x((coin or self.coin).coin_id())})

    def test_an_answer_carries_the_token_read_again_each_time(self):
        source = Source(**{BY_NAME: {"coin_record": rec(self.coin, 5, 9)}})
        peers = self.peers(source)
        self.assertEqual(peers.read(BY_NAME, {"name": x(self.coin.coin_id())})["coin_record"]["spent_block_index"], 9)
        self.token.write_text("two")  # the router restarted
        peers.read(BY_NAME, {"name": x(self.coin.coin_id())})
        self.assertEqual(source.auth, ["Bearer one", "Bearer two"])

    def test_an_answer_that_does_not_check_out_is_none(self):
        self.assertIsNone(self.name(rec(self.other, 5)), "another coin")
        self.assertIsNone(self.name({**rec(self.coin, 5), "spent": True}), "spent at no height")
        self.assertIsNone(self.name({**rec(self.coin, 5), "spent_block_index": 9}), "unspent at a height")
        self.assertIsNone(self.name(rec(self.coin, 9, 5)), "spent before it was made")
        self.assertIsNone(self.name(rec(self.coin, 0)), "made at no height")
        ph = x(self.coin.puzzle_hash)
        for bad in (rec(self.other, 5), rec(self.coin, 5, 9)):
            got = self.peers(Source(**{BY_PH: {"coin_records": [bad]}})).read(BY_PH, {"puzzle_hashes": [ph], "include_spent_coins": False})
            self.assertIsNone(got)
        good = {"coin": coin_json(self.coin), "puzzle_reveal": x(self.puzzle.serialize()), "solution": "0x80"}
        for change, answered in (({}, True), ({"puzzle_reveal": "0x80"}, False), ({"coin": coin_json(self.other)}, False)):
            got = self.peers(Source(**{SPEND: {"coin_solution": {**good, **change}}})).read(SPEND, {"coin_id": x(self.coin.coin_id()), "height": 9})
            self.assertEqual(got is not None, answered, change)

    def test_a_route_peers_cannot_answer_is_not_asked(self):
        source = Source()
        for route in (KIDS, "get_blockchain_state", "push_tx", "get_mempool_item_by_tx_id"):
            self.assertIsNone(self.peers(source).read(route, {}))
        self.assertEqual(source.calls, [])

    def test_peers_that_do_not_answer_rest_and_a_quick_no_does_not(self):
        source = Source(**{BY_NAME: http_error(503)})
        peers = self.peers(source)
        for _ in range(9):
            self.assertIsNone(peers.read(BY_NAME, {"name": x(self.coin.coin_id())}))
        self.assertEqual(len(source.calls), 9, "no agreement is said at once: asked every time")
        source.answers[BY_NAME] = TimeoutError()
        for _ in range(9):
            self.assertIsNone(peers.read(BY_NAME, {"name": x(self.coin.coin_id())}))
        self.assertEqual(len(source.calls), 12, "three failures, then left alone")
        self.now += REST_SECONDS + 1
        source.answers[BY_NAME] = {"coin_record": rec(self.coin, 5)}
        self.assertIsNotNone(peers.read(BY_NAME, {"name": x(self.coin.coin_id())}))

    def test_no_token_file_is_no_answer(self):
        self.token.unlink()
        source = Source(**{BY_NAME: {"coin_record": rec(self.coin, 5)}})
        self.assertIsNone(self.peers(source).read(BY_NAME, {"name": x(self.coin.coin_id())}))
        self.assertEqual(source.calls, [])

    def test_the_off_switch_and_the_environment(self):
        env = {"FLPCR_PEER_READS_URL": "http://router-peers:4185/", "FLPCR_PEER_READS_TOKEN_FILE": str(self.token)}
        self.assertEqual(PeerReads.from_env(env).url, "http://router-peers:4185")
        self.assertIsNotNone(PeerReads.from_env({**env, "FLPCR_PEER_READS": "on"}))
        for off in ("off", "OFF", "0", "false"):
            self.assertIsNone(PeerReads.from_env({**env, "FLPCR_PEER_READS": off}))
        for missing in env:
            self.assertIsNone(PeerReads.from_env({**env, missing: ""}))
        for bad in ("file:///etc/passwd", "http://u:p@h", "http://h?x=1"):
            self.assertIsNone(PeerReads.from_env({**env, "FLPCR_PEER_READS_URL": bad}))


class TestReads(Base):
    def test_peers_answer_first_and_the_node_is_not_asked_for_the_coin(self):
        node = node_at(1000)
        chain = self.chain(node, peers_at(1001, **{BY_NAME: {"coin_record": rec(self.coin, 900)}, BY_PH: {"coin_records": [rec(self.coin, 900)]},
                                           BY_HINT: {"coin_records": [rec(self.coin, 900, 950)]}}))
        self.assertFalse(chain.spent(self.coin.coin_id()))
        self.assertEqual([c.coin_id() for c in chain.unspent_at([self.coin.puzzle_hash])], [self.coin.coin_id()])
        self.assertEqual([c.coin_id() for c in chain.hinted(b"\x05" * 32)], [self.coin.coin_id()])
        self.assertEqual(set(node.calls), {"get_blockchain_state"}, "only its height, to judge what it has")

    def test_no_answer_is_the_nodes(self):
        for peers in (Source(), Source(**{BY_NAME: TimeoutError()}), Source(**{BY_NAME: {"coin_record": rec(self.other, 5)}})):
            node = node_at(1000, **{BY_NAME: {"coin_record": rec(self.coin, 900, 950)}})
            self.assertTrue(self.chain(node, peers).spent(self.coin.coin_id()))
            self.assertIn(BY_NAME, node.calls)

    def test_without_peers_every_read_is_the_nodes(self):
        node = node_at(1000, **{BY_NAME: {"coin_record": rec(self.coin, 999)}})
        self.assertFalse(self.chain(node).spent(self.coin.coin_id()))
        self.assertEqual(node.calls, [BY_NAME])

    def test_an_unspent_coin_the_node_may_lack_is_the_nodes_to_show(self):
        """Peers run blocks ahead: a spend of a coin only they have would be refused."""
        for created, from_peers in ((996, True), (997, False), (1020, False)):
            node = node_at(1000, **{BY_PH: {"coin_records": []}})
            chain = self.chain(node, peers_at(1020, **{BY_PH: {"coin_records": [rec(self.coin, created)]}}))
            self.assertEqual(len(chain.unspent_at([self.coin.puzzle_hash])), int(from_peers), created)
            self.assertEqual(BY_PH in node.calls, not from_peers)

    def test_a_node_that_does_not_say_its_height_shows_the_coin_itself(self):
        node = Source(**{BY_PH: {"coin_records": []}})
        chain = NodeChain(NodeSet("https://api.coinset.org", opener=node, sleep=lambda s: None),
                          peers=self.peers(peers_at(1000, **{BY_PH: {"coin_records": [rec(self.coin, 5)]}})))
        self.assertEqual(chain.unspent_at([self.coin.puzzle_hash]), [])

    def test_a_spend_the_node_has_not_seen_is_waited_for_never_an_empty_list(self):
        node = node_at(1000, **{KIDS: {"coin_records": []}})
        chain = self.chain(node, peers_at(1010, **{BY_NAME: {"coin_record": rec(self.coin, 900, 1010)}}))
        with self.assertRaises(NodeTrails):
            chain.reader.children(self.coin.coin_id())
        kid = Coin(self.coin.coin_id(), b"\x04" * 32, 1)
        node.answers[KIDS] = {"coin_records": [rec(kid, 1010)]}
        self.assertEqual([k.coin.coin_id() for k in chain.reader.children(self.coin.coin_id())], [kid.coin_id()])
        self.assertNotIn(kid.coin_id(), chain.reader._states, "whether it is spent is read by name")
        self.assertEqual(self.chain(node_at(1000, **{KIDS: {"coin_records": []}})).reader.children(self.coin.coin_id()), [],
                         "one source: as before")


class TestPeersThatTrail(Base):
    """Testnet11, 2026-12-23: the peers agreed with each other 48,000 blocks behind. Launchers are spent, so
    nothing in their answer looked new, and a distributor launched since was never found."""

    def world(self, peers_height, node_height=1000):
        old, new = rec(self.coin, 100, 100), rec(self.other, 990, 990)
        node = node_at(node_height, **{BY_HINT: {"coin_records": [old, new]}, BY_PH: {"coin_records": [rec(self.coin, 995)]},
                                       BY_NAME: {"coin_record": rec(self.coin, 100, 990)}})
        height = {} if peers_height is None else {"get_peer_peak": {"height": peers_height}}
        peers = Source(**height, **{BY_HINT: {"coin_records": [old]}, BY_PH: {"coin_records": []}, BY_NAME: {"coin_record": rec(self.coin, 100)}})
        return node, peers, self.chain(node, peers)

    def test_what_they_have_not_seen_is_the_nodes_to_show(self):
        for height in (500, 987, None):  # far behind, one block past the limit, not saying
            node, peers, chain = self.world(height)
            self.assertEqual(len(chain.hinted(b"\x05" * 32)), 2, height)
            self.assertEqual(len(chain.unspent_at([self.coin.puzzle_hash])), 1, "no coins, said the peers")
            self.assertTrue(chain.spent(self.coin.coin_id()), "unspent, said the peers")
            self.assertEqual(set(peers.calls), {"get_peer_peak"}, "asked nothing else")

    def test_a_few_blocks_are_the_time_between_two_reads(self):
        node, peers, chain = self.world(988)
        self.assertEqual(len(chain.hinted(b"\x05" * 32)), 1)
        self.assertNotIn(BY_HINT, node.calls)

    def test_their_height_is_asked_for_once_a_minute(self):
        node, peers, chain = self.world(1000)
        with unittest.mock.patch.object(chain_module.time, "monotonic", side_effect=lambda: self.now):
            for self.now in (1000.0, 1030.0, 1059.0):
                chain.hinted(b"\x05" * 32)
            self.assertEqual(peers.calls.count("get_peer_peak"), 1)
            peers.answers["get_peer_peak"], self.now = {"height": 500}, 1061.0
            self.assertEqual(len(chain.hinted(b"\x05" * 32)), 2, "they fell behind since")

    def test_a_node_that_does_not_answer_leaves_the_peers(self):
        peers = peers_at(500, **{BY_HINT: {"coin_records": [rec(self.coin, 100, 100)]}})
        chain = NodeChain(NodeSet("https://api.coinset.org", opener=Source(), sleep=lambda s: None), peers=self.peers(peers))
        self.assertEqual(len(chain.hinted(b"\x05" * 32)), 1)


class TestNodeAlone(Base):
    def test_it_never_asks_the_peers_and_shows_the_nodes_own_view(self):
        """What a service with no state boots on while the node trails (CampaignService.boot)."""
        node = node_at(1000, **{BY_NAME: {"coin_record": rec(self.coin, 900)}, KIDS: {"coin_records": []}})
        peers = peers_at(1010, **{BY_NAME: {"coin_record": rec(self.coin, 900, 1010)}})
        chain = self.chain(node, peers)
        self.assertTrue(chain.spent(self.coin.coin_id()), "the peers know of the spend")
        asked = len(peers.calls)
        alone = chain.node_alone()
        self.assertIsNone(alone.coin_state(self.coin.coin_id()).spent_height)
        self.assertEqual(alone.children(self.coin.coin_id()), [])
        self.assertEqual(len(peers.calls), asked)
        self.assertTrue(chain.spent(self.coin.coin_id()), "and what the service builds on still asks both")


class TestHeights(Base):
    def peak(self, height):
        return Source(get_peer_peak={"height": height})

    def test_the_nodes_own_height_while_it_keeps_up(self):
        peers = self.peak(1008)
        self.assertEqual(self.chain(node_at(1000), peers).spend_height(), 1000)
        self.assertEqual(peers.calls, [])

    def test_a_trailing_node_gives_way_to_the_peers(self):
        self.assertEqual(self.chain(node_at(1000, age=600), self.peak(1028)).spend_height(), 1016)

    def test_the_newest_height_never_understates_a_trailing_node(self):
        self.assertEqual(self.chain(node_at(1000, age=600), self.peak(1028)).newest_height(), 1028)
        self.assertEqual(self.chain(node_at(1000), self.peak(1008)).newest_height(), 1000)

    def test_a_node_that_does_not_answer_gives_way_too(self):
        chain = NodeChain(NodeSet("https://api.coinset.org", opener=Source(), sleep=lambda s: None), peers=self.peers(self.peak(1028)))
        self.assertEqual(chain.spend_height(), 1016)

    def test_a_quiet_chain_is_not_a_trailing_node(self):
        self.assertEqual(self.chain(node_at(1000, age=600), self.peak(1005)).spend_height(), 1000)

    def test_peers_behind_the_node_or_silent_prove_nothing(self):
        for peers in (self.peak(990), Source(), None):
            with self.assertRaises(NodeBehind):
                self.chain(node_at(1000, age=600), peers).spend_height()

    def test_a_root_is_never_built_on_the_peers_height(self):
        """Its LP crawl is read from the node: a fresher height would close it over blocks not read."""
        peers = self.peak(1040)
        with self.assertRaises(NodeBehind):
            self.chain(node_at(1000, age=600), peers).root_height()
        self.assertEqual(self.chain(node_at(1000), peers).root_height(), 1000)
        self.assertEqual(peers.calls, [])

    def test_a_root_does_not_take_another_routes_height(self):
        now = int(time.time())
        nodes = NodeSet("https://api.coinset.org", coinset_key="cs_x", opener=lambda req, t: json.dumps(
            {"success": True, "blockchain_state": {"peak": {"height": 960, "timestamp": now - 600} if req.has_header("Authorization")
                                                   else {"height": 1000, "timestamp": now}}}).encode())
        self.assertEqual(NodeChain(nodes).spend_height(), 1000)
        with self.assertRaises(NodeBehind):
            NodeChain(nodes).root_height()

    def test_the_lp_crawl_and_nft_holders_read_the_node_alone(self):
        source = (pathlib.Path(__file__).parents[1] / "flpcr" / "service" / "main.py").read_text(encoding="utf-8")
        self.assertIn("source_for = live_source_factory(network, node, api, cache, ", source)
        self.assertIn("HolderIndex(CurrentReads(node_rpc(node), root_margin), ", source)
        self.assertIn("CurrentReads(node_rpc(node), root_margin, strict=False)", source)


class TestPush(Base):
    def push(self, answers, age=600):
        sent = []

        def node(req, timeout):
            if req.full_url.endswith("get_blockchain_state"):
                return node_at(1000, age=age)(req, timeout)
            keyed = req.has_header("Authorization")
            sent.append(keyed)
            return json.dumps(answers[keyed]).encode()
        chain = NodeChain(NodeSet("https://api.coinset.org", coinset_key="cs_x", opener=node),
                          peers=self.peers(Source(get_peer_peak={"height": 1028})))
        chain.spend_height()
        return sent, lambda: chain.push([CoinSpend(self.coin, b"\x80", b"\x80")], Signature.infinity())

    ok, held = {"success": True, "status": "SUCCESS"}, {"success": True, "status": "PENDING"}
    behind = {"success": False, "error": "Failed to include transaction: ASSERT_HEIGHT_ABSOLUTE_FAILED"}

    def test_past_the_node_every_route_is_tried_for_one_that_takes_it_now(self):
        for first in (self.held, self.behind):
            sent, push = self.push({True: first, False: self.ok})
            self.assertEqual(push()["status"], "SUCCESS")
            self.assertEqual(sent, [True, False])

    def test_held_everywhere_is_pushed(self):
        sent, push = self.push({True: self.held, False: self.held})
        self.assertEqual(push()["status"], "PENDING")

    def test_every_route_behind_is_the_nodes_state_not_the_claims(self):
        sent, push = self.push({True: self.behind, False: self.behind})
        with self.assertRaises(NodeBehind):
            push()

    def test_a_refusal_of_the_bundle_itself_stands(self):
        sent, push = self.push({True: {"success": False, "error": "DOUBLE_SPEND"}, False: self.ok})
        with self.assertRaises(PushRefused) as e:
            push()
        self.assertNotIsInstance(e.exception, NodeBehind)

    def test_at_the_nodes_own_height_a_push_is_as_before(self):
        sent, push = self.push({True: self.held, False: self.ok}, age=20)
        self.assertEqual(push()["status"], "PENDING")
        self.assertEqual(sent, [True])
        sent, push = self.push({True: self.behind, False: self.behind}, age=20)
        with self.assertRaises(PushRefused) as e:
            push()
        self.assertNotIsInstance(e.exception, NodeBehind)


class TestClaimsThroughPeers(Base):
    """A claim the node cannot take, because of where the node is, goes through the router's peers."""
    ok, held = {"success": True, "status": "SUCCESS"}, {"success": True, "status": "PENDING"}
    unseen = {"success": False, "error": "Failed to include transaction: UNKNOWN_UNSPENT"}

    def setUp(self):
        super().setUp()
        self.spends = [CoinSpend(self.coin, b"\x80", b"\x80")]
        self.bundle = SpendBundle(self.spends, Signature.infinity())
        self.sent = []

    def world(self, verdict, accepted=2, asked=4, txid=None):
        def node(req, timeout):
            if req.full_url.endswith("get_mempool_item_by_tx_id"):
                return json.dumps({"success": False, "error": "Tx 0x00 not in mempool"}).encode()
            if isinstance(verdict, Exception):
                raise verdict
            return json.dumps(verdict).encode()

        def take(body):
            self.sent.append(body)
            n = accepted[min(len(self.sent), len(accepted)) - 1] if isinstance(accepted, list) else accepted
            if n is None:
                raise http_error(503)
            return {"txid": (txid or self.bundle.hash()).hex(), "asked": asked, "accepted": n, "reasons": ["NO"]}
        return self.chain(node, Source(send_to_peers=take))

    def push(self, chain, peers=True):
        return chain.push(self.spends, Signature.infinity(), peers=peers)

    def test_the_peers_take_what_a_node_behind_or_silent_cannot(self):
        for verdict in (self.unseen, {"success": False, "error": "ASSERT_HEIGHT_ABSOLUTE_FAILED"}, self.held,
                        {"success": False, "error": "NO_TRANSACTIONS_WHILE_SYNCING"}, http_error(503)):
            with self.subTest(verdict=verdict), unittest.mock.patch("flpcr.nodes.time.sleep"):
                self.sent.clear()
                self.assertTrue(self.push(self.world(verdict))["peers"])
                self.assertEqual(self.sent, [{"spend_bundle": "0x" + self.bundle.to_bytes().hex()}])

    def test_one_peers_word_or_none_is_not_enough(self):
        for accepted in (1, 0, None):
            with self.subTest(accepted=accepted):
                with self.assertRaises(PushRefused):
                    self.push(self.world(self.unseen, accepted))
                self.assertEqual(self.push(self.world(self.held, accepted))["status"], "PENDING", "the node holds it still")
                with self.assertRaises(NodeBusy):
                    self.push(self.world(http_error(503), accepted))

    def test_what_the_node_says_of_the_claim_itself_stands(self):
        for error in ("DOUBLE_SPEND", "INVALID_FEE_LOW_FEE", "ASSERT_BEFORE_HEIGHT_ABSOLUTE_FAILED"):
            with self.assertRaises(PushRefused):
                self.push(self.world({"success": False, "error": error}, 4))
        self.assertEqual(self.sent, [])

    def test_only_a_claim_goes_to_the_peers(self):
        with self.assertRaises(PushRefused):
            self.push(self.world(self.unseen, 4), peers=False)
        self.push(self.world(self.ok, 4), peers=False)
        time.sleep(0.05)
        self.assertEqual(self.sent, [])
        root = pathlib.Path(chain_module.__file__).parent
        for name, claims in (("core.py", False), ("joint_roots.py", False), ("intake.py", False), ("launch.py", False),
                             ("reclaim.py", False), ("sequencer.py", True), ("joint.py", True)):
            text = (root / name).read_text(encoding="utf-8")
            self.assertEqual("chain.push(spends, signature, peers=True)" in text or "chain.push(spends, p.signature, peers=True)" in text,
                             claims, name)
            self.assertEqual("note=note, peers=True)" in text, claims, f"{name}: pushed again as it was pushed")

    def test_a_claim_the_node_takes_is_copied_to_the_peers(self):
        self.assertEqual(self.push(self.world(self.ok, 0)), self.ok)
        for _ in range(100):
            if self.sent:
                break
            time.sleep(0.01)
        self.assertEqual(len(self.sent), 1)

    def test_an_answer_about_another_bundle_or_that_does_not_add_up_is_no_answer(self):
        for more in ({"txid": b"\x09" * 32}, {"asked": 1}):
            with self.assertRaises(PushRefused):
                self.push(self.world(self.unseen, 2, **more))

    def test_a_bundle_only_the_peers_hold_is_offered_again_not_called_dropped(self):
        chain = self.world(self.unseen, [2, 2, 1])
        self.push(chain)
        bid = self.bundle.hash()
        self.assertTrue(chain.in_mempool(bid))
        self.assertEqual(len(self.sent), 1, "not asked again at every poll")
        for want in (True, False):  # the second time only one still takes it
            with unittest.mock.patch.object(chain_module, "PEERS_HOLD_SECONDS", 0):
                self.assertIs(chain.in_mempool(bid), want)
        self.assertEqual(len(self.sent), 3)
        self.assertIs(chain.in_mempool(bid), False, "and the node is asked from then on")
        self.assertEqual(len(self.sent), 3)

    def test_the_wait_pushes_a_claim_again_the_way_it_was_pushed(self):
        pushed = []

        class Chain:
            def confirmed_at(self, cid):
                return 1010 if pushed else None

            def in_mempool(self, bid):
                return False

            def spent(self, cid):
                return False

            def push(self, spends, signature, **kw):
                pushed.append(kw)
        for kw, want in (({"peers": True}, {"peers": True}), ({}, {})):
            pushed.clear()
            CampaignService._wait_pushed(types.SimpleNamespace(chain=Chain()), self.spends, Signature.infinity(), b"\x03" * 32,
                                         60, 0, repush_every=0, **kw)
            self.assertEqual(pushed, [want])

    def test_two_peers_confirm_a_claim_and_nothing_else(self):
        class Chain:
            def confirmed_at(self, cid):
                return None

            def landed_at(self, cid):
                return 1010

            def landed(self, cid):
                return True
        svc = types.SimpleNamespace(chain=Chain())
        waits = (lambda **kw: CampaignService._wait_pushed(svc, self.spends, Signature.infinity(), b"\x03" * 32, 0.01, 0, **kw),
                 lambda **kw: CampaignService._wait(svc, b"\x03" * 32, 0.01, 0, **kw))
        for wait in waits:
            self.assertEqual(wait(peers=True), 1010)
            with self.assertRaisesRegex(RuntimeError, "not confirmed"):
                wait()


class TestLanded(Base):
    def test_our_own_block_seen_by_peers_first_is_waited_for(self):
        """The coins read spent and the node shows no successor: not another transaction's spend."""
        notes, polls = [], []

        class Chain:
            def confirmed_at(self, cid):
                polls.append(1)
                return 1010 if len(polls) > 8 else None

            def landed(self, cid):
                return True

            def in_mempool(self, bid):
                return False

            def spent(self, cid):
                return True

            def push(self, *a):
                raise AssertionError("pushed again")
        svc = types.SimpleNamespace(chain=Chain())
        at = CampaignService._wait_pushed(svc, [CoinSpend(self.coin, b"\x80", b"\x80")], Signature.infinity(), b"\x03" * 32,
                                          60, 0, note=notes.append, repush_every=0)
        self.assertEqual(at, 1010, "confirmed only once the node shows it")
        self.assertIn("in a block", notes[-1])

    def test_landed_is_the_peers_word_alone(self):
        cid = self.coin.coin_id()
        self.assertTrue(self.chain(node_at(1000), Source(**{BY_NAME: {"coin_record": rec(self.coin, 1020)}})).landed(cid))
        self.assertFalse(self.chain(node_at(1000), Source()).landed(cid))
        self.assertFalse(self.chain(node_at(1000)).landed(cid))


if __name__ == "__main__":
    unittest.main()

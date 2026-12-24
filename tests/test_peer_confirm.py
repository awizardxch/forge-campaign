"""Claims while the node trails: two peers confirm one, and the next is built on it.

Owner, 2026-12-24: "we should be able to leverage the peers and consensus just like we do with the
forge". One simulator is the chain. The router's peers show all of it; the node shows it up to
`frozen`, as coinset did when it served this service a node 36 blocks behind. The real NodeChain,
PeerReads and claim sequencer run over both.

Held here: claims go on without the node; what the node alone takes waits for it; the state held is
never replaced by the node's older view; and a due root is not held off by claims."""

import io
import json
import pathlib
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.error

import test_joint
import test_sequencer
from test_sequencer import HAVE_CHAIN

if HAVE_CHAIN:
    from chia_wallet_sdk import Clvm, Coin, CoinSpend, Signature, SpendBundle

    from flpcr.chain.node_reader import NodeTrails
    from flpcr.nodes import NodeSet
    from flpcr.peer_reads import PeerReads
    from flpcr.service import chain as chain_module
    from flpcr.service.chain import NodeBehind, NodeChain, PushRefused


def b(value):
    return bytes.fromhex(value.removeprefix("0x"))


def named_height(spend):
    """The highest ASSERT_HEIGHT_ABSOLUTE (83) of a coin spend; 0 when it names none."""
    clvm = Clvm()
    out = clvm.deserialize(spend.puzzle_reveal).run(clvm.deserialize(spend.solution), 11_000_000_000, False).value
    return max((c[1].to_int() for c in (x.to_list() for x in out.to_list()) if c[0].to_int() == 83), default=0)


class World:
    """The simulator over HTTP, as the node (`frozen` or at the tip) and as the router's peers."""

    def __init__(self, sim):
        self.sim, self.lock = sim, threading.Lock()
        self.frozen = None    # the last block the node has; None: all of them
        self.age = 20         # how old the node says its newest block is
        self.peers_up = True
        self.peers_take = True
        self.node_pushes, self.peer_pushes = [], []

    def rec(self, state, upto):
        if state is None or (upto is not None and (state.created_height or 0) > upto):
            return None
        spent = state.spent_height
        if spent is not None and upto is not None and spent > upto:
            spent = None
        c = state.coin
        return {"coin": {"parent_coin_info": "0x" + c.parent_coin_info.hex(), "puzzle_hash": "0x" + c.puzzle_hash.hex(),
                         "amount": c.amount},
                "confirmed_block_index": state.created_height or 0, "spent": spent is not None, "spent_block_index": spent or 0}

    def answer(self, route, body, upto):
        sim = self.sim
        if route == "get_coin_record_by_name":
            rec = self.rec(sim.coin_state(b(body["name"])), upto)
            return {"coin_record": rec} if rec else None
        if route == "get_coin_records_by_parent_ids":
            kids = [self.rec(k, upto) for p in body["parent_ids"] for k in sim.children(b(p))]
            return {"coin_records": [k for k in kids if k]}
        if route == "get_coin_records_by_puzzle_hashes":
            ids = [x.coin.coin_id() for x in sim.lookup_puzzle_hashes([b(ph) for ph in body["puzzle_hashes"]], False)]
            recs = [self.rec(sim.coin_state(i), upto) for i in ids]
            return {"coin_records": [r for r in recs if r and (body.get("include_spent_coins") or not r["spent"])]}
        if route == "get_puzzle_and_solution":
            state, spend = sim.coin_state(b(body["coin_id"])), sim.coin_spend(b(body["coin_id"]))
            if spend is None or (upto is not None and state.spent_height > upto):
                return None
            c = spend.coin
            return {"coin_solution": {"coin": {"parent_coin_info": "0x" + c.parent_coin_info.hex(), "puzzle_hash": "0x" + c.puzzle_hash.hex(),
                                               "amount": c.amount},
                                      "puzzle_reveal": "0x" + spend.puzzle_reveal.hex(), "solution": "0x" + spend.solution.hex()}}
        return None

    def node(self, req, timeout):
        route, body = req.full_url.rsplit("/", 1)[1], json.loads(req.data or b"{}")
        with self.lock:
            if route == "get_blockchain_state":
                h = self.sim.height() if self.frozen is None else self.frozen
                out = {"blockchain_state": {"peak": {"height": h, "timestamp": int(time.time()) - self.age}}}
            elif route == "push_tx":
                out = self.take(body["spend_bundle"])
            elif route == "get_mempool_item_by_tx_id":
                return json.dumps({"success": False, "error": "Tx not in mempool"}).encode()
            else:
                out = self.answer(route, body, self.frozen)
        return json.dumps({"success": True, **out} if out is not None else {"success": False, "error": "not found"}).encode()

    def take(self, bundle):
        spends = [CoinSpend(Coin(b(s["coin"]["parent_coin_info"]), b(s["coin"]["puzzle_hash"]), int(s["coin"]["amount"])),
                            b(s["puzzle_reveal"]), b(s["solution"])) for s in bundle["coin_spends"]]
        self.node_pushes.append(spends)
        if self.frozen is not None:
            made = {s.coin.coin_id() for s in spends}
            for s in spends:
                rec = self.rec(self.sim.coin_state(s.coin.coin_id()), self.frozen)
                if rec is None and s.coin.parent_coin_info not in made:
                    return {"success": False, "error": "Failed to include transaction: UNKNOWN_UNSPENT"}
            if max(map(named_height, spends)) > self.frozen:  # held for a block it has not seen, as a full node does
                return {"status": "PENDING"}
        try:
            self.sim.new_transaction(SpendBundle(spends, Signature.from_bytes(b(bundle["aggregated_signature"]))))
        except ValueError as e:
            return {"success": False, "error": str(e)}
        return {"status": "SUCCESS"}

    def peers(self, req, timeout):
        route, body = req.full_url.rsplit("/", 1)[1], json.loads(req.data)
        with self.lock:
            if not self.peers_up:
                out = None
            elif route == "get_peer_peak":
                out = {"height": self.sim.height()}
            elif route == "send_to_peers":
                bundle = SpendBundle.from_bytes(b(body["spend_bundle"]))
                self.peer_pushes.append(bundle)
                took = self.peers_take
                try:
                    if took:
                        self.sim.new_transaction(bundle)
                except ValueError:
                    took = False
                out = {"txid": bundle.hash().hex(), "asked": 4, "accepted": 4 if took else 0, "reasons": []}
            else:
                out = self.answer(route, body, None)
        if out is None:
            raise urllib.error.HTTPError(req.full_url, 503, "", {}, io.BytesIO(b""))
        return json.dumps({"success": True, **out}).encode()


def behind_chain(case, sim):
    """`case.world` over `sim`, `case.chain` the real NodeChain on it, with no waiting for the node."""
    tmp = tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    token = pathlib.Path(tmp.name) / "token"
    token.write_text("t")
    case.world = World(sim)
    case.chain = NodeChain(NodeSet("https://api.coinset.org", opener=case.world.node),
                           peers=PeerReads("http://peers:1", token, rate=0, opener=case.world.peers))
    for name in ("NODE_WAIT_SECONDS", "NODE_WAIT_POLL"):
        patch = unittest.mock.patch.object(chain_module, name, 0)
        patch.start()
        case.addCleanup(patch.stop)


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestPeerConfirm(unittest.TestCase):
    """`test_sequencer`'s world: one root active, three wallets with claims."""
    leaf, fee_bundle, key_request = (test_sequencer.TestSequencer.__dict__[n] for n in ("leaf", "fee_bundle", "key_request"))

    def setUp(self):
        test_sequencer.TestSequencer.setUp(self)
        behind_chain(self, self.w.sim)
        self.svc.chain = self.chain

    def claim(self, i):
        got = self.seq.submit(self.key_request([self.holders[i]]))
        return self.seq.run_batch(wait=2, poll=0), self.seq.status_of(got["request"])

    def freeze(self):
        """The node stops here. The next block's coins (every claim's, and what pays for it) it never sees."""
        self.w.advance_to(self.w.h + 1)
        self.world.frozen = self.w.h - 1

    def test_claims_go_on_one_after_another_while_the_node_stands_still(self):
        self.freeze()
        tips = [self.svc.d.coin.coin_id()]
        for i in range(3):
            out, status = self.claim(i)
            self.assertTrue(out and out["pushed"], (out, status))
            self.assertEqual(status["status"], "confirmed")
            self.assertGreater(status["height"], self.world.frozen)
            tips.append(self.svc.d.coin.coin_id())
            self.assertTrue(self.svc.tip_ahead())
        self.assertEqual(len(set(tips)), 4)
        self.assertEqual(len(self.world.peer_pushes), 3)
        held = self.svc.d.chain_state
        self.world.frozen = None  # the node catches up: the state held is the chain's
        self.assertFalse(self.svc.tip_ahead())
        self.svc.boot()
        self.assertEqual(self.svc.d.coin.coin_id(), tips[-1])
        self.assertEqual(self.svc.d.chain_state, held)

    def test_a_fee_coin_the_node_has_not_seen_pays_when_the_peers_show_it_unspent(self):
        self.freeze()
        coin = self.w.sim.new_coin(self.funder.puzzle_hash, 5)
        self.assertIsNone(self.chain.reader.coin_state(coin.coin_id()))
        self.assertTrue(self.chain.unspent(coin.coin_id()))
        self.assertFalse(self.chain.unspent(b"\x07" * 32))
        self.world.peers_up = False
        self.assertFalse(self.chain.unspent(coin.coin_id()))
        self.world.peers_up = True
        self.claim(0)
        spent = self.world.peer_pushes[-1].coin_spends[-1].coin.coin_id()
        self.assertFalse(self.chain.unspent(spent), "spent, though the node never saw it")
        with unittest.mock.patch.object(self.chain.reader, "coin_state", return_value=None):
            self.assertFalse(self.chain.unspent(spent), "spent between the two reads")

    def test_a_coin_nobody_shows_unspent_pays_for_nothing(self):
        with unittest.mock.patch.object(self.chain, "unspent", return_value=False), self.assertRaisesRegex(ValueError, "not an unspent coin"):
            self.seq.submit(self.key_request([self.holders[0]]))
        self.assertEqual(self.seq.queue, {})

    def test_without_the_peers_word_nothing_is_confirmed(self):
        self.freeze()
        self.world.peers_take = False
        out, status = self.claim(0)
        self.assertFalse(out["pushed"])
        self.assertEqual(status["status"], "queued")
        self.assertFalse(self.svc.tip_ahead())

    def test_a_claim_on_a_coin_only_peers_have_stays_queued_when_they_do_not_take_it(self):
        self.freeze()
        self.claim(0)
        tip = self.svc.d.coin.coin_id()
        self.world.peers_take = False
        out, status = self.claim(1)
        self.assertTrue(out["retry"], out)
        self.assertEqual(status["status"], "queued")
        self.assertFalse(self.seq.queue[status["request"]].suspect, "the node's state, not the claim's")
        self.world.peers_take = True
        self.assertTrue(self.seq.run_batch(wait=2, poll=0)["pushed"])
        self.assertNotEqual(self.svc.d.coin.coin_id(), tip)

    def test_the_state_held_is_never_replaced_by_the_nodes_older_view(self):
        self.freeze()
        self.claim(0)
        tip, state = self.svc.d.coin.coin_id(), self.svc.s
        self.world.peers_up = False  # with the peers silent the node's view would read as whole
        with self.assertRaises(NodeTrails):
            self.svc.boot()
        self.svc.reread()
        self.assertIs(self.svc.s, state)
        self.assertEqual(self.svc.d.coin.coin_id(), tip)
        self.assertEqual(self.leaf(self.holders[0].puzzle_hash)["claimable"], 0, "paid once")

    def test_a_push_through_the_node_alone_waits_for_it(self):
        self.freeze()
        self.claim(0)
        pushed = len(self.world.node_pushes)
        spend = CoinSpend(self.svc.d.coin, b"\x80", b"\x80")  # not its puzzle: refused by whoever looks at it
        with self.assertRaises(NodeBehind):
            self.chain.push([spend], Signature.infinity())
        self.assertEqual(len(self.world.node_pushes), pushed, "never sent")
        self.world.frozen = None
        with self.assertRaises(PushRefused) as e:  # the node is asked now, and refuses this empty spend itself
            self.chain.push([spend], Signature.infinity())
        self.assertNotIsInstance(e.exception, NodeBehind)
        self.assertEqual(len(self.world.node_pushes), pushed + 1)

    def test_a_root_waits_for_the_node_and_claims_wait_for_a_due_root(self):
        self.freeze()
        self.claim(0)
        with self.assertRaises(NodeTrails):
            self.svc.plan_post()
        self.assertFalse(self.svc.root_waits(), "none is due")
        with unittest.mock.patch.object(self.svc, "due", lambda h: h):
            self.assertTrue(self.svc.root_waits())
            out, status = self.claim(1)
            self.assertIsNone(out)
            self.assertEqual(status["status"], "queued")
            self.world.age = 3600  # a node too old to post a root on: claims do not wait for it
            self.assertFalse(self.svc.root_waits())
            self.assertTrue(self.seq.run_batch(wait=2, poll=0)["pushed"])
            self.world.age, self.world.frozen = 20, None
            self.assertFalse(self.svc.root_waits(), "the node has the tip: the root goes first by itself")

    def test_a_coin_the_node_never_shows_stops_holding_anything_back(self):
        self.freeze()
        self.claim(0)
        self.assertTrue(self.svc.tip_ahead())
        with unittest.mock.patch.object(chain_module, "AHEAD_SECONDS", -1):
            self.assertFalse(self.svc.tip_ahead())
        self.assertFalse(self.svc.tip_ahead())

    def test_a_node_at_the_tip_is_used_as_before(self):
        out, status = self.claim(0)
        self.assertTrue(out["pushed"], out)
        self.assertEqual(len(self.world.node_pushes), 1)
        self.assertFalse(self.svc.tip_ahead())


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestJointBehindNode(unittest.TestCase):
    """A holder's rewards from two distributors in one bundle, the node standing still."""
    leaf, fee_spend, body, paid = (test_joint.TestJointClaims.__dict__[n] for n in ("leaf", "fee_spend", "body", "paid"))

    def setUp(self):
        test_joint.TestJointClaims.setUp(self)
        behind_chain(self, self.fx.w.sim)
        fleet = self.fx.fleet
        fleet.chain = self.chain
        self.both = [fleet.get(lid).service for lid in (self.la, self.lb)]
        for svc in self.both:
            svc.chain = self.chain
        joint = fleet.joint
        joint.wait, joint.poll, joint.retry_seconds = 2, 0, 0
        self.fx.w.advance_to(self.fx.w.h + 1)
        self.world.frozen = self.fx.w.h - 1

    def submit(self):
        joint = self.fx.fleet.joint
        return joint, joint.queue[joint.submit(self.body(), run=False)["request"]]

    def test_both_are_paid_and_confirmed_by_the_peers(self):
        joint, p = self.submit()
        done = joint.run(p)
        self.assertTrue(done["pushed"], done)
        self.assertEqual(joint.status_of(p.id)["status"], "confirmed")
        self.assertTrue(all(svc.tip_ahead() for svc in self.both))
        self.assertEqual((self.leaf(self.la, self.qa)["claimable"], self.leaf(self.lb, self.qb)["claimable"]), (0, 0))

    def test_a_due_root_goes_first(self):
        joint, p = self.submit()
        with unittest.mock.patch.object(self.both[1], "root_waits", return_value=True):
            out = joint._attempt(p)
        self.assertTrue(out["retry"], out)
        self.assertIn("a root is due", out["error"])
        self.assertEqual((self.world.node_pushes, self.world.peer_pushes), ([], []))
        self.assertTrue(joint.run(p)["pushed"])

    def test_a_coin_nobody_shows_unspent_pays_for_nothing(self):
        with unittest.mock.patch.object(self.chain, "unspent", return_value=False), self.assertRaisesRegex(ValueError, "not an unspent coin"):
            self.submit()


if __name__ == "__main__":
    unittest.main()

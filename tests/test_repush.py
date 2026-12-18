"""A pushed claim bundle that leaves the mempool is pushed again (owner, 2026-12-18: an 11-claim joint
claim at 5.5 mojos/cost was in no mempool and no block after 15 minutes, in a mempool full of zero-fee
spam, while the service waited out 30 minutes holding every distributor it spends). CampaignService.
_wait_pushed keeps the bundle in the mempool, and gives it up early when it cannot land; claims wait at
most CLAIM_WAIT_SECONDS (owner: "30 min timer seems way to long. why not drop after 10-15 max")."""

import types
import unittest

try:
    from chia_wallet_sdk import Coin, CoinSpend, Signature
    from flpcr.service.chain import NodeBusy, NodeChain, PushRefused
    from flpcr.service.core import CampaignService
    from flpcr.service.joint import JointClaims
    from flpcr.service.sequencer import CLAIM_WAIT_SECONDS, ClaimSequencer
    HAVE_CHAIN = True
except ImportError:  # pragma: no cover
    HAVE_CHAIN = False


class Node:
    """A node for one pushed bundle: `held` says, per mempool check, whether it holds the bundle, and
    `then` what it says once `held` runs out; the successor confirms at `confirm_on` (that many
    confirmed_at calls), or never. `spent` is a bool, or a callable of the node for a coin record
    that changes over the wait."""

    def __init__(self, held, confirm_on=None, refuse_repush=None, busy_repush=0, spent=False, then=False):
        self.held, self.confirm_on, self.then = list(held), confirm_on, then
        self.refuse_repush, self.busy_repush, self.is_spent = refuse_repush, busy_repush, spent
        self.reads = self.pushes = self.checks = 0

    def confirmed_at(self, coin_id):
        self.reads += 1
        return 9_728_400 if self.confirm_on is not None and self.reads >= self.confirm_on else None

    def in_mempool(self, bundle_id):
        self.checks += 1
        return self.held.pop(0) if self.held else self.then

    def spent(self, coin_id):
        return self.is_spent(self) if callable(self.is_spent) else self.is_spent

    def push(self, spends, signature):
        self.pushes += 1
        if self.busy_repush:
            self.busy_repush -= 1
            raise NodeBusy("NO_TRANSACTIONS_WHILE_SYNCING")
        if self.refuse_repush:
            raise PushRefused(self.refuse_repush)
        return {"success": True}


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk missing")
class TestRepush(unittest.TestCase):
    spends = None

    def setUp(self):
        coin = Coin(b"\x01" * 32, b"\x02" * 32, 1)
        self.spends = [CoinSpend(coin, b"\x80", b"\x80")]
        self.notes = []

    def wait(self, node, wait=60, **kw):
        svc = types.SimpleNamespace(chain=node)
        return CampaignService._wait_pushed(svc, self.spends, Signature.infinity(), b"\x03" * 32, wait, 0,
                                            note=self.notes.append, repush_every=0, **kw)

    def test_a_bundle_still_in_the_mempool_is_left_alone(self):
        node = Node(held=[True] * 5, confirm_on=5)
        self.assertEqual(self.wait(node), 9_728_400)
        self.assertEqual(node.pushes, 0)
        self.assertEqual(self.notes, [])

    def test_a_dropped_bundle_is_pushed_again_and_lands(self):
        node = Node(held=[True, False, True, False] + [True] * 10, confirm_on=6)
        self.assertEqual(self.wait(node), 9_728_400)
        self.assertEqual(node.pushes, 2)
        self.assertEqual(len(self.notes), 2)
        self.assertIn("dropped out of the mempool (2)", self.notes[-1])

    def test_a_refusal_on_the_repush_ends_the_wait_at_once(self):
        node = Node(held=[False], refuse_repush="ASSERT_BEFORE_HEIGHT_ABSOLUTE_FAILED")
        with self.assertRaises(RuntimeError) as e:
            self.wait(node, wait=10**6)
        self.assertIn("refused it when pushed again: ASSERT_BEFORE_HEIGHT_ABSOLUTE_FAILED", str(e.exception))
        self.assertEqual(node.pushes, 1)

    # Owner, 2026-12-18 (flpcr-mainnet): root posts and claim batches confirmed, but the mempool
    # check said "not in mempool" (it was in a block) before the reads had indexed that block, so
    # the bundle was pushed again, the node answered DOUBLE_SPEND (its own coins, spent by itself),
    # and the wait raised: no "posted root" or "claims" line, and the next pass resynced as if
    # another builder had spent the singleton.

    def test_double_spend_on_the_repush_from_its_own_block_is_confirmed(self):
        # Reads lag: no coin of it reads spent, no successor yet; then the block is indexed.
        node = Node(held=[False], confirm_on=6, refuse_repush="Failed to include transaction 56f8, error DOUBLE_SPEND")
        self.assertEqual(self.wait(node, wait=10**6), 9_728_400)
        self.assertEqual(node.pushes, 1)  # never pushed again after the node said its coins are spent
        self.assertIn("its coins are spent", self.notes[-1])

    def test_double_spend_with_its_coins_read_spent_and_the_successor_seen_late(self):
        # The input reads spent a poll before the successor does: still its own block.
        node = Node(held=[False], confirm_on=5, refuse_repush="error DOUBLE_SPEND",
                    spent=lambda n: n.reads >= 3)
        self.assertEqual(self.wait(node, wait=10**6), 9_728_400)
        self.assertEqual(node.pushes, 1)

    def test_double_spend_by_another_transaction_stays_an_error(self):
        # The node says spent, the reads agree, and the successor never appears: someone else's spend.
        node = Node(held=[False], refuse_repush="error DOUBLE_SPEND", spent=lambda n: n.pushes >= 1)
        with self.assertRaises(RuntimeError) as e:
            self.wait(node, wait=10**6)
        self.assertIn("spent by another transaction", str(e.exception))
        self.assertIn("DOUBLE_SPEND", str(e.exception))
        self.assertEqual(node.pushes, 1)

    def test_double_spend_with_nothing_indexed_gives_up_after_the_settle_window(self):
        node = Node(held=[False], refuse_repush="error DOUBLE_SPEND")
        with self.assertRaises(RuntimeError) as e:
            self.wait(node, wait=10**6, settle=0.05)
        self.assertIn("refused it when pushed again", str(e.exception))
        self.assertIn("DOUBLE_SPEND", str(e.exception))
        self.assertEqual(node.pushes, 1)

    def test_a_busy_node_on_the_repush_is_asked_again(self):
        node = Node(held=[False, False] + [True] * 10, confirm_on=5, busy_repush=1)
        self.assertEqual(self.wait(node), 9_728_400)
        self.assertEqual(node.pushes, 2)  # the busy answer, then the push it took

    def test_a_bundle_that_keeps_dropping_out_is_given_up_early(self):
        node = Node(held=[])  # never in the mempool, never confirmed
        with self.assertRaises(RuntimeError) as e:
            self.wait(node, wait=10**6, max_repush=3)
        self.assertIn("dropped out of the mempool 4 times", str(e.exception))
        self.assertEqual(node.pushes, 3)

    def test_a_coin_spent_elsewhere_ends_the_wait_after_a_few_polls(self):
        node = Node(held=[], spent=True)
        with self.assertRaises(RuntimeError) as e:
            self.wait(node, wait=10**6)
        self.assertIn("spent by another transaction", str(e.exception))
        self.assertEqual(node.pushes, 0)

    def test_our_own_block_seen_late_is_not_called_spent_elsewhere(self):
        # The coins read spent before the successor is indexed: the next polls find the block.
        node = Node(held=[], confirm_on=3, spent=True)
        self.assertEqual(self.wait(node, wait=10**6), 9_728_400)

    def test_the_deadline_still_ends_a_wait_in_the_mempool(self):
        # Held for good: a fast machine once ran through a finite list inside the deadline, and the
        # wait ended as "dropped out" instead.
        node = Node(held=[], then=True)
        with self.assertRaises(RuntimeError) as e:
            self.wait(node, wait=0.05)
        self.assertIn("not confirmed within", str(e.exception))
        self.assertEqual(node.pushes, 0)

    def test_no_check_before_repush_every_has_passed(self):
        node = Node(held=[False] * 10, confirm_on=4)
        svc = types.SimpleNamespace(chain=node)
        CampaignService._wait_pushed(svc, self.spends, Signature.infinity(), b"\x03" * 32, 60, 0, repush_every=3600)
        self.assertEqual((node.checks, node.pushes), (0, 0))

    def test_a_chain_with_no_mempool_check_waits_as_before(self):
        node = types.SimpleNamespace(confirmed_at=lambda c: 7, push=None)
        self.assertEqual(CampaignService._wait_pushed(types.SimpleNamespace(chain=node), self.spends,
                                                      Signature.infinity(), b"\x03" * 32, 5, 0), 7)


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk missing")
class TestMempoolRead(unittest.TestCase):
    def chain(self, answer):
        c = NodeChain.__new__(NodeChain)

        def rpc(endpoint, body, attempts=3):
            assert endpoint == "get_mempool_item_by_tx_id" and body["tx_id"].startswith("0x")
            if isinstance(answer, Exception):
                raise answer
            return answer
        c.rpc = rpc
        return c

    def test_coinset_answers(self):
        self.assertIs(self.chain({"mempool_item": {}, "success": True}).in_mempool(b"\x01" * 32), True)
        # nodes.NodeSet.rpc raises a node's `success: false` as "<endpoint>: <error>"
        missing = RuntimeError("get_mempool_item_by_tx_id: Tx 0x01 not in mempool")
        self.assertIs(self.chain(missing).in_mempool(b"\x01" * 32), False)
        self.assertIs(self.chain(RuntimeError("Tx id 0x01 not in the mempool")).in_mempool(b"\x01" * 32), False)
        self.assertIsNone(self.chain(OSError("HTTP 503")).in_mempool(b"\x01" * 32))


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk missing")
class TestClaimWait(unittest.TestCase):
    def test_claims_wait_ten_minutes_not_thirty(self):
        self.assertEqual(CLAIM_WAIT_SECONDS, 600)
        self.assertEqual(JointClaims(fleet=None).wait, 600)
        self.assertEqual(ClaimSequencer.run_batch.__defaults__[0], 600)
        self.assertEqual(ClaimSequencer.kick.__defaults__[0], 600)


if __name__ == "__main__":
    unittest.main()

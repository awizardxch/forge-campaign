"""The LP crawl's bookkeeping: coins become balance events for their inner
puzzle hash, custody is not a position, and a crawl survives its cache.
(The chain walk itself is exercised against testnet11: every V16 pool's
crawled holdings plus its burned floor equal the pool's total_lp.)"""

import unittest

from flpcr import EngineState, Kind, run_epoch
from flpcr.lp_crawl import BURN_PUZZLE_HASH, LP_MINT_INNER_HASH, OFFER_MOD_HASH, LpCoin, LpCrawl
from flpcr.model import Campaign

ASSET = b"\xe2" * 32
POOL = b"\xb0" * 32
ALICE, BOB = b"\xa1" * 32, b"\xb2" * 32


def coin(n, inner, amount, created, spent=0, parent=b"\x00" * 32):
    return LpCoin(bytes([n]) * 32, parent, b"\xcc" * 32, amount, inner, created, spent)


def crawl(*coins):
    c = LpCrawl(ASSET)
    for x in coins:
        c.coins[x.coin_id] = x
    return c


class TestEvents(unittest.TestCase):
    def setUp(self):
        self.c = crawl(
            coin(1, LP_MINT_INNER_HASH, 1, 100, 101),  # the mint eve: custody
            coin(2, ALICE, 900, 101, 150),               # Alice's mint, later split
            coin(3, BURN_PUZZLE_HASH, 1, 101),           # the locked floor
            coin(4, ALICE, 600, 150),                    # Alice keeps 600
            coin(5, OFFER_MOD_HASH, 300, 150, 150),      # through a settlement...
            coin(6, BOB, 300, 150),                      # ...to Bob
        )

    def test_balances_follow_the_coins(self):
        self.assertEqual(self.c.balances(), {ALICE: 600, BOB: 300})
        self.assertEqual(self.c.balances(at=120), {ALICE: 900})

    def test_custody_is_not_a_position(self):
        holders = {e.puzzle_hash for e in self.c.events()}
        self.assertEqual(holders, {ALICE, BOB})

    def test_events_before_a_height(self):
        self.assertEqual([(e.height, e.delta) for e in self.c.events(before=150)], [(101, 900)])

    def test_the_cache_round_trips(self):
        self.c.expanded = {bytes([2]) * 32}
        again = LpCrawl.from_json(self.c.to_json())
        self.assertEqual(again.balances(), self.c.balances())
        self.assertEqual(again.expanded, self.c.expanded)

    def test_every_holder_is_in_the_root(self):
        """The engine pays by time-weighted share of the LP held: Alice 900
        alone, then Alice 600 and Bob 300; a holder who never claims is still
        in the root (their share returns to the creator at reclaim)."""
        class Src:
            def lp_asset(_, pool):
                return ASSET

            def holder_events(_, asset, before):
                return self.c.events(before)

            def fee_events(_, *a):
                return []

            def nft_events(_, *a):
                return []

            def links(_):
                return []

            def excluded(_, asset):
                return set()

            def forwarders(_, asset):
                return {}

        camp = Campaign(b"\xd1" * 32, b"\xc0" * 32, bytes(32), 1_030_928, 120, 180, Kind.LP_HOLD, POOL)
        _, root = run_epoch(EngineState(b"\xd1" * 32, height=camp.start), [camp], Src(), camp.end)
        got = {cl.puzzle_hash: cl.cumulative for cl in root.claims}
        self.assertEqual(set(got), {ALICE, BOB})
        # 30 blocks Alice alone, 30 blocks 2:1 -> Alice 30 + 20 = 50 of 60 parts, Bob 10.
        self.assertAlmostEqual(got[ALICE] / (got[ALICE] + got[BOB]), 50 / 60, places=3)


class LaggingNode:
    """A node over real CAT spends that can report a coin spent before it has indexed the coins
    that spend created (coinset, mainnet 2026-12-14: LP coin 4894a07cef... at 9710275)."""

    def __init__(self, clvm, records, spends):
        self.clvm, self.records, self.spends = clvm, records, spends  # coin id -> record; coin id -> CoinSpend
        self.unindexed = set()  # coin ids the node does not know yet

    def _known(self):
        return [r for k, r in self.records.items() if k not in self.unindexed]

    def __call__(self, endpoint, body):
        from chia_wallet_sdk import Coin
        cid = lambda r: Coin(bytes.fromhex(r["coin"]["parent_coin_info"][2:]), bytes.fromhex(r["coin"]["puzzle_hash"][2:]),  # noqa: E731
                             int(r["coin"]["amount"])).coin_id()
        if endpoint == "get_coin_records_by_puzzle_hash":
            want = body["puzzle_hash"]
            return {"coin_records": [r for r in self._known() if r["coin"]["puzzle_hash"] == want]}
        if endpoint == "get_coin_records_by_names":
            names = set(body["names"])
            return {"coin_records": [r for r in self._known() if "0x" + cid(r).hex() in names]}
        if endpoint == "get_coin_records_by_parent_ids":
            parents = set(body["parent_ids"])
            return {"coin_records": [r for r in self._known() if r["coin"]["parent_coin_info"] in parents]}
        if endpoint == "get_puzzle_and_solution":
            cs = self.spends[bytes.fromhex(body["coin_id"][2:])]
            return {"coin_solution": {"puzzle_reveal": "0x" + cs.puzzle_reveal.hex(), "solution": "0x" + cs.solution.hex()}}
        raise AssertionError(endpoint)


def record(coin, created, spent=0):
    return {"coin": {"parent_coin_info": "0x" + coin.parent_coin_info.hex(), "puzzle_hash": "0x" + coin.puzzle_hash.hex(),
                     "amount": coin.amount},
            "confirmed_block_index": created, "spent": bool(spent), "spent_block_index": spent}


class TestChildrenComeFromTheSpend(unittest.TestCase):
    """A spend the node reports before it has indexed its children loses nothing: the children
    come from the spend itself (77a01b02 root 112 was posted from a crawl that lost them)."""

    def setUp(self):
        from chia_wallet_sdk import Cat, CatInfo, CatSpend, Clvm, Coin, Spend, cat_puzzle_hash

        clvm = self.clvm = Clvm()
        self.asset = ASSET
        # Inner puzzles that return their solution as conditions, with distinct hashes.
        self.alice_puz, self.bob_puz = clvm.parse("1"), clvm.parse("(a (q . 1) 1)")
        self.alice, self.bob = self.alice_puz.tree_hash(), self.bob_puz.tree_hash()
        eve_ph = cat_puzzle_hash(ASSET, LP_MINT_INNER_HASH)
        # The eve: an LP coin at the eve puzzle hash, here spent by Alice's inner puzzle for brevity
        # (its children are what is under test; how the eve is spent is the pool's business).
        self.eve = Coin(b"\x00" * 32, eve_ph, 1000)

        def spend(coin, puz, inner_ph, outputs):
            before = len(clvm.coin_spends())
            conds = clvm.list([clvm.create_coin(ph, amt, clvm.list([clvm.atom(ph)])) for ph, amt in outputs])
            clvm.spend_cats([CatSpend(Cat(coin, None, CatInfo(ASSET, None, inner_ph)), Spend(puz, conds))])
            cs = clvm.coin_spends()[before]
            kids = [Coin(coin.coin_id(), cat_puzzle_hash(ASSET, ph), amt) for ph, amt in outputs]
            return cs, kids

        # Height 150: the eve makes Alice 600 and Bob 400. Height 170: Alice sends 200 to Bob.
        eve_spend, (self.a1, self.b1) = spend(self.eve, self.alice_puz, LP_MINT_INNER_HASH,
                                              [(self.alice, 600), (self.bob, 400)])
        a1_spend, (self.a2, self.b2) = spend(self.a1, self.alice_puz, self.alice, [(self.alice, 400), (self.bob, 200)])
        self.node = LaggingNode(clvm, {
            self.eve.coin_id(): record(self.eve, 140, 150),
            self.a1.coin_id(): record(self.a1, 150, 170),
            self.b1.coin_id(): record(self.b1, 150),
            self.a2.coin_id(): record(self.a2, 170),
            self.b2.coin_id(): record(self.b2, 170),
        }, {self.eve.coin_id(): eve_spend, self.a1.coin_id(): a1_spend})

    def test_a_child_the_node_has_not_indexed_is_kept(self):
        self.node.unindexed = {self.a1.coin_id(), self.b1.coin_id(), self.a2.coin_id(), self.b2.coin_id()}
        c = LpCrawl(self.asset)
        c.update(self.node, self.clvm)
        # Both children of the eve's spend, from the spend: created at 150, unspent as far as is known.
        self.assertEqual(c.balances(), {self.alice: 600, self.bob: 400})
        self.assertEqual(c.coins[self.a1.coin_id()].created, 150)
        self.assertIn(self.eve.coin_id(), c.expanded)
        # The node catches up: the next update reads Alice's coin by name, finds it spent, walks on.
        self.node.unindexed = set()
        c.update(self.node, self.clvm)
        self.assertEqual(c.balances(), {self.alice: 400, self.bob: 600})
        self.assertEqual(c.balances(at=160), {self.alice: 600, self.bob: 400})

    def test_the_spend_alone_is_not_the_old_crawl(self):
        """What the old crawl did with the same answers: the eve marked read, its children lost for
        good. Kept as the record of the bug the fix is for."""
        self.node.unindexed = {self.a1.coin_id(), self.b1.coin_id()}
        c = LpCrawl(self.asset)
        c.update(self.node, self.clvm)
        lost = LpCrawl(self.asset)
        lost.coins = {k: v for k, v in c.coins.items() if k == self.eve.coin_id()}
        lost.expanded = set(c.expanded)
        self.node.unindexed = set()
        lost.update(self.node, self.clvm)  # a version-2 crawl trusts what it has read
        self.assertEqual(lost.balances(), {})

    def test_an_old_cache_is_read_again_and_heals(self):
        """A cache written before the fix (no version) may have lost children: every spend is read
        again once, and the lost children come back."""
        self.node.unindexed = {self.a1.coin_id(), self.b1.coin_id()}
        c = LpCrawl(self.asset)
        c.update(self.node, self.clvm)
        lost = LpCrawl(self.asset)
        lost.coins = {k: v for k, v in c.coins.items() if k == self.eve.coin_id()}
        lost.expanded = set(c.expanded)
        data = lost.to_json()
        self.assertEqual(data["version"], 2)
        del data["version"]  # as the crawl before the fix wrote it
        healed = LpCrawl.from_json(data)
        self.assertEqual(healed.expanded, set())
        self.node.unindexed = set()
        healed.update(self.node, self.clvm)
        self.assertEqual(healed.balances(), {self.alice: 400, self.bob: 600})
        again = LpCrawl.from_json(healed.to_json())  # a version-2 cache keeps what it has read
        self.assertEqual(again.expanded, healed.expanded)


if __name__ == "__main__":
    unittest.main()

"""Mints on demand (flpcr.chain.nfts): NFTs claimed one by one from placeholders a DID spend fixed."""

import hashlib
import json
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).parent))

from chia_wallet_sdk import Clvm, CoinSpend, Constants, Simulator

from flpcr.chain.nfts import PLACEHOLDER_HASH, ChainNftSource, collection, collection_id, owner_history
from flpcr.chain.node_reader import NodeReader
from flpcr.chain.settled import SettledStore
from flpcr.chain.sim import NftKit
from flpcr.nft_crawl import CollectionCrawl
from premint import LAUNCHER, PLACEHOLDER, Premint, batch, quoted
from sim_rpc import SimRpc
from test_nfts import chip7

WIZARDS = "0b7d8f2e-6c4a-4c1d-9f53-1a2b3c4d5e6f"
FAMILIARS = "7f1e2d3c-4b5a-4968-8776-655443322110"


class TestPremint(unittest.TestCase):
    def setUp(self):
        self.clvm, self.sim = Clvm(), Simulator()
        self.sim.create_block()  # a real chain has no spend at height 0
        self.kit = NftKit(self.sim, self.clvm)
        self.minter, self.mallory, self.alice, self.bob = (self.kit.wallet() for _ in range(4))
        self.did = self.kit.create_did(self.minter)
        self.did_id = self.did.info.launcher_id
        self.files = {}

    # --- making them ------------------------------------------------------------------------

    def premint(self, to, name=WIZARDS, **kw):
        body = chip7(name, nonce=len(self.files))
        uri = f"https://meta.invalid/{len(self.files)}.json"
        self.files[uri] = body
        return Premint(self.clvm, to.puzzle_hash, hashlib.sha256(body).digest(), [uri], **kw)

    def send(self, *signers):
        self.sim.spend_coins(self.clvm.coin_spends(), [w.sk for w in signers])

    def did_makes(self, puzzle_hash, amount=0):
        """One DID spend that also creates a coin at `puzzle_hash`: that coin. Not in a block yet."""
        c = self.clvm
        parent = self.did.coin.coin_id()
        recreate = c.create_coin(self.did.info.inner_puzzle_hash(), 1, c.list([c.atom(self.minter.puzzle_hash)]))
        self.did = c.spend_did(self.did, c.standard_spend(self.minter.pk, c.delegated_spend(
            [recreate, c.create_coin(puzzle_hash, amount, None)])))
        if amount:
            c.spend_standard_coin(self.sim.new_coin(self.minter.puzzle_hash, amount), self.minter.pk, c.delegated_spend([]))
        self.send(self.minter)
        return next(s.coin for s in self.sim.children(parent) if s.coin.puzzle_hash == puzzle_hash)

    def open(self, coin, puzzle, worth):
        """Spend a coin whose puzzle reads no solution; `worth`: what it makes beyond its own amount."""
        c = self.clvm
        c.add_coin_spend(CoinSpend(coin, puzzle.serialize(), c.nil().serialize()))
        if worth:
            c.spend_standard_coin(self.sim.new_coin(self.minter.puzzle_hash, worth), self.minter.pk, c.delegated_spend([]))
        self.send(self.minter)
        return [s.coin for s in self.sim.children(coin.coin_id())]

    def placeholders(self, *premints, amount=0):
        puzzle = batch(self.clvm, premints)
        made = self.open(self.did_makes(puzzle.tree_hash(), amount), puzzle, max(0, len(premints) - amount))
        return [next(c for c in made if c.puzzle_hash == p.puzzle.tree_hash()) for p in premints]

    def claim(self, premint, coin, instead=None):
        launcher_id = premint.mint(coin, instead)
        self.send()
        return launcher_id

    # --- reading them -----------------------------------------------------------------------

    def tip(self):
        return self.sim.height() - 1

    def crawled(self, reader=None):
        crawl = CollectionCrawl(self.did_id)
        crawl.update(reader or self.sim, self.tip())
        return crawl

    def assert_counted(self, *launcher_ids):
        """By the reference reader, by the crawl, and by the crawl reading ahead over a node."""
        self.assertEqual(sorted(collection(self.sim, self.clvm, self.did_id)), sorted(launcher_ids))
        plain = self.crawled()
        self.assertEqual(sorted(plain.nfts), sorted(launcher_ids))
        for workers in (1, 6):
            crawl = CollectionCrawl(self.did_id)
            crawl.update(NodeReader(SimRpc(self.sim)), self.tip(), workers=workers)
            self.assertEqual(crawl.to_json(), plain.to_json())

    # --- counted ----------------------------------------------------------------------------

    def test_the_placeholder_is_the_one_on_mainnet(self):
        self.assertEqual(self.clvm.deserialize(PLACEHOLDER).tree_hash(), PLACEHOLDER_HASH)

    def test_each_counts_from_the_block_it_is_claimed_in(self):
        one, two, three = self.premint(self.alice), self.premint(self.bob), self.premint(self.bob, FAMILIARS)
        coins = self.placeholders(one, two, three)
        self.assert_counted()
        crawl = self.crawled()
        a = self.claim(one, coins[0])
        first = self.tip()
        self.assert_counted(a)
        for _ in range(3):
            self.sim.create_block()
        b, other = self.claim(two, coins[1]), self.claim(three, coins[2])
        self.assert_counted(a, b, other)
        self.assertEqual([o for _, o in owner_history(self.sim, self.clvm, a)], [self.alice.puzzle_hash])

        # The crawl from before any claim, saved and read back, finds them all.
        crawl = CollectionCrawl.from_json(json.loads(json.dumps(crawl.to_json())))
        crawl.update(self.sim, self.tip())
        self.assertEqual({k: t.history for k, t in crawl.nfts.items()}, {k: t.history for k, t in self.crawled().nfts.items()})
        self.assertFalse(crawl.watching)
        crawl.read_files(self.files.get)
        events = crawl.events(WIZARDS, self.tip() + 1)
        self.assertEqual([(e.height, e.puzzle_hash, e.delta) for e in events],
                         [(first, self.alice.puzzle_hash, 1), (crawl.nfts[b].history[0][0], self.bob.puzzle_hash, 1)])
        target = collection_id(self.did_id, WIZARDS)
        reference = ChainNftSource(self.sim, self.clvm, fetch=self.files.get, collections={target: (self.did_id, WIZARDS)})
        self.assertEqual(sorted((e.height, e.puzzle_hash, e.delta) for e in reference.nft_events(target, self.tip() + 1)),
                         sorted((e.height, e.puzzle_hash, e.delta) for e in events))

    def test_a_claim_above_the_settled_height_waits(self):
        one = self.premint(self.alice)
        coin, = self.placeholders(one)
        before = self.tip()
        launcher_id = self.claim(one, coin)
        for reader in (self.sim, NodeReader(SimRpc(self.sim))):
            crawl = CollectionCrawl(self.did_id)
            crawl.update(reader, before)
            self.assertEqual((list(crawl.nfts), [x for v in crawl.watching.values() for x in v]), ([], [coin.coin_id()]))
            crawl.update(reader, self.tip())
            self.assertEqual((list(crawl.nfts), crawl.watching), ([launcher_id], {}))

    def test_a_direct_mint_beside_them_still_counts(self):
        nfts, self.did = self.kit.mint(self.minter, self.did, 1, to_ph=self.alice.puzzle_hash)
        one = self.premint(self.bob)
        coin, = self.placeholders(one)
        self.assert_counted(nfts[0].info.launcher_id, self.claim(one, coin))

    def test_a_second_read_from_the_disk_cache_finds_the_same(self):
        """As after a restart, or a crawl written by another version: child lists kept on disk say of no
        child that it is spent."""
        nfts, self.did = self.kit.mint(self.minter, self.did, 2, to_ph=self.alice.puzzle_hash)
        one, two = self.premint(self.bob), self.premint(self.bob)
        coins = self.placeholders(one, two)
        made = [n.info.launcher_id for n in nfts] + [self.claim(one, coins[0])]
        with tempfile.TemporaryDirectory() as tmp:
            store = SettledStore(pathlib.Path(tmp) / "settled.sqlite")
            for _ in range(2):
                reader = NodeReader(SimRpc(self.sim), store, self.tip)
                self.assertEqual(sorted(self.crawled(reader).nfts), sorted(made))
            self.assertTrue(reader.from_store)
            made.append(self.claim(two, coins[1]))
            self.assertEqual(sorted(self.crawled(NodeReader(SimRpc(self.sim), store, self.tip)).nfts), sorted(made))
            store.db.close()

    def test_a_placeholder_that_leaves_part_open_is_not_counted(self):
        """The real puzzle with only its first arguments fixed: whoever spends it chooses the NFT."""
        c, forged = self.clvm, self.premint(self.mallory)
        args = forged.puzzle.uncurry().args
        forged.puzzle = c.deserialize(PLACEHOLDER).curry(args[:3])
        coin, = self.placeholders(forged)
        solution = c.list([*args[3:], c.int(1), c.atom(coin.coin_id())]).serialize()
        forged.mint(coin)
        spends = [CoinSpend(s.coin, s.puzzle_reveal, solution) if s.coin.coin_id() == coin.coin_id() else s
                  for s in c.coin_spends()]
        self.sim.spend_coins(spends, [])
        self.assert_counted()

    # --- not counted ------------------------------------------------------------------------

    def test_a_placeholder_launches_nothing_but_its_own_nft(self):
        """What the evidence rests on: the chain itself refuses any other NFT from a placeholder."""
        one, forged = self.premint(self.alice), self.premint(self.mallory)
        coin, = self.placeholders(one)
        with self.assertRaisesRegex(ValueError, "Announce"):
            self.claim(one, coin, instead=forged)
        self.clvm.coin_spends()  # drop what was refused
        self.assert_counted(self.claim(one, coin))

    def test_a_placeholder_somebody_else_made_is_not_counted(self):
        forged = self.premint(self.mallory)
        self.clvm.spend_standard_coin(self.mallory.coin, self.mallory.pk, self.clvm.delegated_spend(
            [self.clvm.create_coin(forged.puzzle.tree_hash(), 1, None)]))
        self.send(self.mallory)
        coin = next(s.coin for s in self.sim.children(self.mallory.coin.coin_id()))
        self.claim(forged, coin)
        self.assert_counted()

    def test_a_payment_to_an_address_that_is_a_batch_is_not_counted(self):
        """Mallory asks to be paid at an "address" that is the hash of her own batch."""
        forged = self.premint(self.mallory)
        coin, = self.placeholders(forged, amount=2)  # a DID can make no other odd coin
        self.claim(forged, coin)
        self.assert_counted()

    def test_a_coin_that_reads_its_solution_fixes_nothing(self):
        """Worth 0 like a batch, but Mallory's to spend: what it makes was her choice, not the DID's."""
        c, forged = self.clvm, self.premint(self.mallory)
        gift = self.did_makes(self.mallory.puzzle_hash)
        c.spend_standard_coin(gift, self.mallory.pk, c.delegated_spend([c.create_coin(forged.puzzle.tree_hash(), 1, None)]))
        c.spend_standard_coin(self.sim.new_coin(self.mallory.puzzle_hash, 1), self.mallory.pk, c.delegated_spend([]))
        self.send(self.mallory)
        self.claim(forged, self.sim.children(gift.coin_id())[0].coin)
        self.assert_counted()

    def test_a_puzzle_that_only_looks_like_a_placeholder_is_not_counted(self):
        """The same arguments under another puzzle, which asserts nothing of what is launched."""
        c = self.clvm
        q = lambda x: c.pair(c.int(1), c.int(x))  # noqa: E731
        launch = c.list([c.int(4), q(51), c.list([c.int(4), c.int(5), c.list([c.int(4), q(1), c.nil()])])])
        loose = c.list([c.int(4), launch, c.nil()])  # ((CREATE_COIN launcher 1)), the launcher its second argument
        one, forged = self.premint(self.alice, mod=loose.serialize()), self.premint(self.mallory)
        coin, = self.placeholders(one)
        self.claim(one, coin, instead=forged)
        self.assert_counted()

    def test_a_launcher_straight_from_a_batch_is_not_counted(self):
        """Anyone can spend a bare launcher, and launch what they like from it."""
        c, forged = self.clvm, self.premint(self.mallory)
        puzzle = quoted(c, [c.create_coin(LAUNCHER, 1, None)])
        launcher, = self.open(self.did_makes(puzzle.tree_hash()), puzzle, 1)
        eve = forged.eve_puzzle(launcher.coin_id())
        c.add_coin_spend(CoinSpend(launcher, Constants.singleton_launcher(),
                                   c.list([c.atom(eve.tree_hash()), c.int(1), c.nil()]).serialize()))
        self.send()
        eve_coin = self.sim.children(launcher.coin_id())[0].coin
        c.add_coin_spend(CoinSpend(eve_coin, eve.serialize(), c.list(
            [c.list([c.atom(launcher.parent_coin_info), c.int(1)]), c.int(1), c.list([c.list([c.nil()])])]).serialize()))
        self.send()
        self.assertTrue(owner_history(self.sim, c, launcher.coin_id()))  # an NFT, and Mallory's
        self.assert_counted()


if __name__ == "__main__":
    unittest.main()

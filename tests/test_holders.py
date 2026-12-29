"""The holders of CAT and NFT campaigns (flpcr.cat_crawl, flpcr.nft_crawl, flpcr.holders, flpcr.fetch)."""
import hashlib
import json
import pathlib
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).parent))

from chia_wallet_sdk import Clvm, Coin, CoinSpend, Constants, Simulator, cat_puzzle_hash  # noqa: E402

from flpcr import Campaign, Kind, Params, accrue  # noqa: E402
from flpcr import fetch, holders, nft_crawl  # noqa: E402
from flpcr.cat_crawl import CatCrawl, Incomplete, NotSingleIssuance, find_issuance, issued_by  # noqa: E402
from flpcr.chain.nfts import ChainNftSource, Combined, collection, collection_id, did_coins, owner_history  # noqa: E402
from flpcr.chain.sim import NftKit  # noqa: E402
from flpcr.holders import HolderIndex, NotReady  # noqa: E402
from flpcr.lp_crawl import BURN_PUZZLE_HASH  # noqa: E402
from flpcr.model import BLOCKS_PER_DAY  # noqa: E402
from flpcr.chain.node_reader import NodeReader, NodeTrails  # noqa: E402
from flpcr.lp_crawl import LpCrawl
from flpcr.service import main  # noqa: E402
from flpcr.nft_crawl import READY_TRIES, TRY_PAUSE, CollectionCrawl, _Whole  # noqa: E402
from flpcr.sources import FixtureSource  # noqa: E402
from sim_rpc import SimRpc, issue_cat, send_cat  # noqa: E402
from test_nfts import chip7  # noqa: E402

WIZARDS = "0b7d8f2e-6c4a-4c1d-9f53-1a2b3c4d5e6f"
FAMILIARS = "7f1e2d3c-4b5a-4968-8776-655443322110"


def balances(events):
    out = {}
    for e in events:
        out[e.puzzle_hash] = out.get(e.puzzle_hash, 0) + e.delta
    return {k: v for k, v in out.items() if v}


class Base(unittest.TestCase):
    def setUp(self):
        self.clvm, self.sim = Clvm(), Simulator()
        self.sim.create_block()  # a real chain has no spend at height 0
        self.kit = NftKit(self.sim, self.clvm)
        self.alice, self.bob, self.carol = (self.kit.wallet() for _ in range(3))
        self.rpc = SimRpc(self.sim)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)

    def tip(self):
        return self.sim.height() - 1  # the simulator puts a spend in the block at `height`

    def blocks(self, n):
        for _ in range(n):
            self.sim.create_block()


class TestCatCrawl(Base):
    def setUp(self):
        super().setUp()
        self.asset, self.genesis, self.cat = issue_cat(self.sim, self.clvm, 1000, self.alice.puzzle_hash, self.kit)

    def crawl(self):
        c = CatCrawl(self.asset, self.genesis)
        c.update(self.rpc, self.tip())
        return c

    def test_every_holder_and_when(self):
        self.blocks(3)
        a, b = send_cat(self.sim, self.clvm, self.cat, self.alice, [(self.alice.puzzle_hash, 700), (self.bob.puzzle_hash, 300)])
        moved = self.sim.coin_state(b.coin.coin_id()).created_height
        send_cat(self.sim, self.clvm, a, self.alice, [(self.carol.puzzle_hash, 700)])
        c = self.crawl()
        self.assertEqual(c.balances(), {self.bob.puzzle_hash: 300, self.carol.puzzle_hash: 700})
        self.assertEqual(balances(c.events(moved)), {self.alice.puzzle_hash: 1000})
        self.assertEqual(c.issued, 1000)

    def test_the_issuance_is_proven_not_believed(self):
        self.assertTrue(issued_by(self.asset, self.genesis))
        with self.assertRaises(NotSingleIssuance):
            CatCrawl(self.asset, self.cat.coin.coin_id())
        # Any coin of the CAT leads there; a coin of something else does not.
        self.assertEqual(find_issuance(self.rpc, self.asset, self.cat.coin.coin_id()), self.genesis)
        with self.assertRaises(NotSingleIssuance):
            find_issuance(self.rpc, self.asset, self.bob.coin.coin_id())

    def test_the_issuance_is_found_from_a_burned_coin(self):
        with self.assertRaises(NotSingleIssuance):
            find_issuance(self.rpc, self.asset)
        send_cat(self.sim, self.clvm, self.cat, self.alice, [(self.alice.puzzle_hash, 990), (BURN_PUZZLE_HASH, 10)])
        self.assertEqual(find_issuance(self.rpc, self.asset), self.genesis)
        self.assertEqual(self.crawl().balances(), {self.alice.puzzle_hash: 990})  # burned supply earns nothing

    def test_a_cat_that_can_be_minted_again_is_refused(self):
        w = self.kit.wallet(50)
        tail = self.clvm.everything_with_signature().curry([self.clvm.atom(bytes(w.pk.to_bytes()))])
        with self.assertRaises(NotSingleIssuance):
            find_issuance(self.rpc, tail.tree_hash(), w.coin.coin_id())

    def test_supply_that_does_not_add_up_is_refused(self):
        c = self.crawl()
        c.coins[self.cat.coin.coin_id()].amount -= 1
        with self.assertRaises(Incomplete):
            c.check()
        # Spends whose coins the SDK cannot read leave the total short, and nothing is scored.
        send_cat(self.sim, self.clvm, self.cat, self.alice, [(self.bob.puzzle_hash, 1000)])
        c = CatCrawl(self.asset, self.genesis)
        with mock.patch.object(CatCrawl, "_children", lambda *a: []), self.assertRaises(Incomplete):
            c.update(self.rpc, self.tip())
        self.assertEqual(c.through, -1)

    def test_later_updates_and_the_saved_file_agree_with_a_fresh_read(self):
        c = self.crawl()
        a, b = send_cat(self.sim, self.clvm, self.cat, self.alice, [(self.alice.puzzle_hash, 600), (self.bob.puzzle_hash, 400)])
        c = CatCrawl.from_json(json.loads(json.dumps(c.to_json())))
        c.update(self.rpc, self.tip())
        send_cat(self.sim, self.clvm, b, self.bob, [(self.bob.puzzle_hash, 399), (self.carol.puzzle_hash, 1)])
        c.update(self.rpc, self.tip())
        self.assertEqual(c.events(), self.crawl().events())
        self.rpc.calls.clear()
        self.sim.create_block()
        c.update(self.rpc, self.tip())
        self.assertNotIn("get_puzzle_and_solution", self.rpc.calls)  # nothing moved: no spend is read again

    def test_a_spend_above_the_settled_height_waits(self):
        self.blocks(2)
        before = self.tip()
        send_cat(self.sim, self.clvm, self.cat, self.alice, [(self.bob.puzzle_hash, 1000)])
        c = CatCrawl(self.asset, self.genesis)
        c.update(self.rpc, before)
        self.assertEqual(c.balances(), {self.alice.puzzle_hash: 1000})
        c.update(self.rpc, self.tip())
        self.assertEqual(c.balances(), {self.bob.puzzle_hash: 1000})

    def test_too_many_coins(self):
        send_cat(self.sim, self.clvm, self.cat, self.alice, [(self.bob.puzzle_hash, n) for n in range(1, 11)]
                 + [(self.alice.puzzle_hash, 945)])
        with self.assertRaises(NotSingleIssuance):
            CatCrawl(self.asset, self.genesis).update(self.rpc, self.tip(), max_coins=5)


class TestHolderList(Base):
    def setUp(self):
        super().setUp()
        self.asset, self.genesis, self.cat = issue_cat(self.sim, self.clvm, 1000, self.alice.puzzle_hash, self.kit)
        a, _, _ = send_cat(self.sim, self.clvm, self.cat, self.alice,
                           [(self.alice.puzzle_hash, 600), (self.bob.puzzle_hash, 300), (BURN_PUZZLE_HASH, 100)])
        self.crawl = CatCrawl(self.asset, self.genesis)
        self.crawl.update(self.rpc, self.tip())
        self.list = json.loads(json.dumps(self.crawl.to_list()))
        send_cat(self.sim, self.clvm, a, self.alice, [(self.carol.puzzle_hash, 400), (self.bob.puzzle_hash, 200)])  # after the list

    def test_a_list_gives_the_same_holders_as_the_history(self):
        c = CatCrawl.from_list(self.rpc, self.list)
        self.assertEqual(c.balances(), {self.alice.puzzle_hash: 600, self.bob.puzzle_hash: 300})  # as of its height
        c = CatCrawl.from_json(json.loads(json.dumps(c.to_json())))
        c.update(self.rpc, self.tip())
        self.crawl.update(self.rpc, self.tip())
        self.assertEqual(c.balances(), self.crawl.balances())
        self.assertEqual(c.balances(), {self.carol.puzzle_hash: 400, self.bob.puzzle_hash: 500})
        self.assertNotIn(self.cat.coin.coin_id(), c.coins)  # what came before the list was not read
        since = lambda x: [(e.puzzle_hash, e.delta) for e in x.events() if e.height > c.base]  # noqa: E731
        self.assertEqual(since(c), since(self.crawl))

    def test_a_list_that_misses_a_holder_is_refused(self):
        for gone in (self.bob.puzzle_hash, BURN_PUZZLE_HASH):
            with self.assertRaises(Incomplete):
                CatCrawl.from_list(self.rpc, dict(self.list, puzzle_hashes=[a for a in self.list["puzzle_hashes"] if a != cat_puzzle_hash(self.asset, gone).hex()]))

    def test_a_coin_that_only_looks_like_the_cat_makes_up_for_nobody(self):
        # XCH sent to the CAT address of someone the list names, as much as the missing holder has.
        payer = self.kit.wallet(300)
        fake = cat_puzzle_hash(self.asset, self.carol.puzzle_hash)  # carol holds the CAT, so the list names it
        self.clvm.spend_standard_coin(payer.coin, payer.pk, self.clvm.delegated_spend([self.clvm.create_coin(fake, 300, None)]))
        self.sim.spend_coins(self.clvm.coin_spends(), [payer.sk])
        crawl = CatCrawl(self.asset, self.genesis)
        crawl.update(self.rpc, self.tip())
        true = crawl.to_list()
        self.assertEqual(CatCrawl.from_list(self.rpc, true).balances(), crawl.balances())
        with self.assertRaises(Incomplete):
            CatCrawl.from_list(self.rpc, dict(true, puzzle_hashes=[a for a in true["puzzle_hashes"] if a != cat_puzzle_hash(self.asset, self.bob.puzzle_hash).hex()]))

    def index(self, data):
        lists = pathlib.Path(tempfile.mkdtemp())
        (lists / f"{self.asset.hex()}.json").write_text(json.dumps(data))
        return HolderIndex(self.rpc, pathlib.Path(tempfile.mkdtemp()), 0, lambda a: self.genesis, background=False, lists=lists)

    def test_the_index_starts_from_a_list_unless_the_answer_is_older(self):
        base = self.list["height"]
        ix = self.index(self.list)
        now = balances(ix.cat_events(self.asset, self.tip() + 1, base))
        self.assertEqual(now, {self.carol.puzzle_hash: 400, self.bob.puzzle_hash: 500})
        self.assertEqual(ix._crawls[("cat", self.asset)].base, base)
        self.assertEqual(balances(ix.cat_events(self.asset, base, base - 1)), {self.alice.puzzle_hash: 1000})
        self.assertEqual(ix._crawls[("cat", self.asset)].base, 0)

    def test_a_bad_list_costs_time_not_holders(self):
        ix = self.index(dict(self.list, puzzle_hashes=self.list["puzzle_hashes"][:1]))
        self.assertEqual(balances(ix.cat_events(self.asset, self.tip() + 1, self.tip())),
                         {self.carol.puzzle_hash: 400, self.bob.puzzle_hash: 500})


class TestBurned(Base):
    def test_no_burn_address_earns(self):
        burns = [BURN_PUZZLE_HASH, bytes(32), bytes(31) + b"\x01", b"\xff" * 32]
        asset, genesis, cat = issue_cat(self.sim, self.clvm, 1000, self.alice.puzzle_hash, self.kit)
        send_cat(self.sim, self.clvm, cat, self.alice, [(self.bob.puzzle_hash, 600)] + [(b, 100) for b in burns])
        c = CatCrawl(asset, genesis)
        c.update(self.rpc, self.tip())
        self.assertEqual(c.balances(), {self.bob.puzzle_hash: 600})
        minter = self.kit.wallet()
        did = self.kit.create_did(minter)
        for ph in burns + [self.bob.puzzle_hash]:
            _, did = self.kit.mint(minter, did, 1, to_ph=ph)
        crawl = CollectionCrawl(did.info.launcher_id)
        crawl.update(self.sim, self.tip())
        ref = ChainNftSource(self.sim, self.clvm)
        for events in (crawl.events(None, self.tip() + 1), ref.nft_events(did.info.launcher_id, self.tip() + 1)):
            self.assertEqual(balances(events), {self.bob.puzzle_hash: 1})


class TestRunTail(Base):
    def test_the_instruction_to_run_the_tail_is_not_a_coin(self):
        for real, held in ((False, 1000), (True, 1000)):  # and a real coin of 143 mojos still is one
            asset, genesis, _ = issue_cat(self.sim, self.clvm, 1000, self.alice.puzzle_hash, self.kit, real_143=real)
            c = CatCrawl(asset, genesis)
            c.update(self.rpc, self.tip())
            self.assertEqual(c.balances(), {self.alice.puzzle_hash: held})
            self.assertEqual(sorted(x.amount for x in c.coins.values() if not x.spent), [143, 857] if real else [1000])
            lp = LpCrawl(asset)  # the LP reader takes a spend's children the same way
            eve = next(x for k, x in c.coins.items() if k in c.eves)
            lp._expand(self.rpc, self.clvm, eve)
            self.assertEqual(sorted(x.amount for x in lp.coins.values()), [143, 857] if real else [1000])


class TestCollectionCrawl(Base):
    def setUp(self):
        super().setUp()
        self.minter = self.kit.wallet()
        self.did = self.kit.create_did(self.minter)
        self.did_id = self.did.info.launcher_id
        self.files = {}

    def mint(self, name, to, count=1, uri=None):
        body = chip7(name, nonce=len(self.files))
        uri = uri or f"https://meta.invalid/{len(self.files)}.json"
        self.files[uri] = body
        nfts, self.did = self.kit.mint(self.minter, self.did, count, to_ph=to.puzzle_hash, metadata_uris=[uri],
                                       metadata_hash=hashlib.sha256(body).digest())
        return nfts, uri

    def fresh(self):
        c = CollectionCrawl(self.did_id)
        c.update(self.sim, self.tip())
        return c

    def test_it_agrees_with_the_reference_reader(self):
        c = CollectionCrawl(self.did_id)
        one, _ = self.mint(WIZARDS, self.alice, 3)
        c.update(self.sim, self.tip())
        self.mint(FAMILIARS, self.bob, 2)
        self.kit.transfer(self.alice, one[0], self.carol.puzzle_hash)
        c = CollectionCrawl.from_json(json.loads(json.dumps(c.to_json())))
        c.update(self.sim, self.tip())
        self.assertEqual(set(c.nfts), set(collection(self.sim, self.clvm, self.did_id)))
        for lid, t in c.nfts.items():
            self.assertEqual(t.history, owner_history(self.sim, self.clvm, lid))
        c.read_files(self.files.get)
        for named, target in ((None, self.did_id), (WIZARDS, collection_id(self.did_id, WIZARDS)),
                              (FAMILIARS, collection_id(self.did_id, FAMILIARS))):
            ref = ChainNftSource(self.sim, self.clvm, fetch=self.files.get,
                                 collections={target: (self.did_id, named)} if named else {})
            for h in range(self.tip() + 2):
                self.assertEqual(balances(c.events(named, h)), balances(ref.nft_events(target, h)), (named, h))

    def test_reading_ahead_over_a_node_changes_nothing(self):
        for i in range(5):  # one mint a DID spend, then several in one
            nfts, _ = self.mint(WIZARDS if i % 2 else FAMILIARS, self.alice, 3 if i == 4 else 1)
            self.kit.transfer(self.alice, nfts[0], self.bob.puzzle_hash)
        plain = self.fresh()
        for workers in (1, 6):
            reader = NodeReader(SimRpc(self.sim))
            c = CollectionCrawl(self.did_id)
            c.update(reader, self.tip(), workers=workers)
            self.assertEqual(c.to_json(), plain.to_json())

    def test_a_dids_history_is_read_together_and_the_list_decides_nothing(self):
        for i in range(12):
            nfts, _ = self.mint(WIZARDS, self.alice)
            if i % 3 == 0:
                self.kit.transfer(self.alice, nfts[0], self.bob.puzzle_hash)
        plain = self.fresh().to_json()

        def read(lists):
            """The crawl, and how often one coin's children were asked for alone."""
            rpc, alone = SimRpc(self.sim), [0]

            def node(endpoint, body):
                if endpoint == "get_coin_records_by_puzzle_hash":
                    out = rpc(endpoint, body)
                    return {**out, "coin_records": lists(out["coin_records"])}
                alone[0] += endpoint == "get_coin_records_by_parent_ids" and len(body["parent_ids"]) == 1
                return rpc(endpoint, body)

            c = CollectionCrawl(self.did_id)
            c.update(NodeReader(node), self.tip(), workers=4)
            return c.to_json(), alone[0]

        def broken(_records):
            raise RuntimeError("the node does not list them")

        whole, together = read(lambda records: records)
        none, alone = read(lambda records: [])
        self.assertEqual((whole, none), (plain, plain))
        self.assertLess(together, alone / 2)
        for lists in (lambda r: r[::2], lambda r: r[:3], broken):  # a list with holes, cut short, or refused
            self.assertEqual(read(lists)[0], plain)

    def test_many_coins_are_asked_for_in_batches_side_by_side(self):
        from concurrent.futures import ThreadPoolExecutor
        ids = [n.to_bytes(32, "big") for n in range(1, 8)]
        asked = []

        class Reader:
            def coin_states(self, part):
                asked.append(len(part))
                return {k: k[-1] for k in part}

        with ThreadPoolExecutor(2) as pool, mock.patch.object(nft_crawl, "STATES", 3):
            got = nft_crawl._Ahead(Reader(), pool).states(ids)
        self.assertEqual((got, sorted(asked)), ({k: k[-1] for k in ids}, [1, 3, 3]))

    def test_children_read_together_are_kept_only_when_whole(self):
        nfts, _ = self.mint(WIZARDS, self.alice, 3)
        parents = [self.did_id, nfts[0].info.launcher_id]
        for most, calls in ((2000, 1), (1, 3)):  # past `most` the answer may be cut short: each is read alone
            rpc = SimRpc(self.sim)
            reader = NodeReader(rpc)
            reader.read_children(parents, most=most)
            got = [[k.coin.coin_id() for k in reader.children(p)] for p in parents]
            self.assertEqual(got, [[k.coin.coin_id() for k in self.sim.children(p)] for p in parents])
            self.assertEqual(rpc.calls.count("get_coin_records_by_parent_ids"), calls)
        rpc = SimRpc(self.sim)
        reader = NodeReader(rpc)
        reader.read_children([bytes(32)])
        self.assertEqual(reader._children, {})  # "made nothing" may be a node that trails

    def test_a_node_failing_part_way_loses_no_mint(self):
        for _ in range(3):
            self.mint(WIZARDS, self.alice)
        plain = self.fresh()
        rpc, left = SimRpc(self.sim), [0]

        def flaky(endpoint, body):
            if left[0] <= 0:
                raise RuntimeError("the node went away")
            left[0] -= 1
            return rpc(endpoint, body)

        for calls in range(1, 60):  # cut short after every possible number of reads, then carried on
            c, left[0] = CollectionCrawl(self.did_id), calls
            try:
                c.update(NodeReader(flaky), self.tip(), workers=1)
            except (RuntimeError, AttributeError, TypeError):
                left[0] = 10**6
                c = CollectionCrawl.from_json(json.loads(json.dumps(c.to_json())))
                c.update(NodeReader(flaky), self.tip(), workers=1)
            self.assertEqual({k: t.history for k, t in c.nfts.items()}, {k: t.history for k, t in plain.nfts.items()}, calls)

    def test_a_mint_above_the_settled_height_waits(self):
        self.mint(WIZARDS, self.alice)
        before = self.tip()
        self.mint(WIZARDS, self.bob)
        for reader in (self.sim, NodeReader(SimRpc(self.sim))):
            c = CollectionCrawl(self.did_id)
            c.update(reader, before)
            self.assertEqual((len(c.nfts), c.watching), (1, {}))
            c.update(reader, self.tip())
            self.assertEqual({k: t.history for k, t in c.nfts.items()}, {k: t.history for k, t in self.fresh().nfts.items()})

    def test_a_mint_found_by_an_update_cut_short_still_counts_from_its_mint(self):
        c = self.fresh()
        c.read_files(self.files.get)
        self.mint(WIZARDS, self.bob)
        minted = self.tip()

        def stop(_):
            raise RuntimeError("cut short")

        with self.assertRaises(RuntimeError):
            c.update(self.sim, self.tip(), progress=stop)
        self.assertEqual(len(c.nfts), 1)
        c = CollectionCrawl.from_json(json.loads(json.dumps(c.to_json())))
        c.update(self.sim, self.tip())
        c.read_files(self.files.get)
        self.assertEqual([e.height for e in c.events(WIZARDS, self.tip() + 1)], [minted])

    def test_a_transfer_above_the_settled_height_waits(self):
        nfts, _ = self.mint(WIZARDS, self.alice)
        before = self.tip()
        self.kit.transfer(self.alice, nfts[0], self.bob.puzzle_hash)
        c = CollectionCrawl(self.did_id)
        c.update(self.sim, before)
        self.assertEqual(balances(c.events(None, before + 1)), {self.alice.puzzle_hash: 1})
        c.update(self.sim, self.tip())
        self.assertEqual(balances(c.events(None, self.tip() + 1)), {self.bob.puzzle_hash: 1})

    def test_a_verified_nft_stays_verified_when_its_server_goes_away(self):
        self.mint(WIZARDS, self.alice)
        c = self.fresh()
        c.read_files(self.files.get)
        self.assertTrue(c.files_ready)
        asked = []
        self.sim.create_block()
        c.update(self.sim, self.tip())
        c.read_files(lambda uri: asked.append(uri))
        self.assertEqual(asked, [])
        self.assertEqual(balances(c.events(WIZARDS, self.tip() + 1)), {self.alice.puzzle_hash: 1})

    def test_a_file_served_late_counts_from_then_and_changes_no_earlier_answer(self):
        self.mint(WIZARDS, self.alice)
        c = self.fresh()
        c.read_files(self.files.get)
        self.mint(WIZARDS, self.bob, uri="https://late.invalid/x.json")
        c.update(self.sim, self.tip())
        c.read_files(lambda uri: None)
        scored = self.tip()
        then = c.events(WIZARDS, scored + 1)
        self.assertEqual(balances(then), {self.alice.puzzle_hash: 1})
        self.assertEqual(c.undecided, 1)
        self.blocks(3)
        c.update(self.sim, self.tip())
        c.read_files(self.files.get, now=lambda: 1.0)  # too soon since the last try: not asked again
        self.assertEqual(c.undecided, 1)
        c.read_files(self.files.get, now=lambda: 1e12)
        self.blocks(2)
        c.update(self.sim, self.tip())
        self.assertEqual(c.events(WIZARDS, scored + 1), then)
        self.assertEqual(balances(c.events(WIZARDS, self.tip() + 1)), {self.alice.puzzle_hash: 1, self.bob.puzzle_hash: 1})

    def test_a_new_mint_verified_at_once_counts_from_its_mint(self):
        c = self.fresh()
        c.read_files(self.files.get)
        self.mint(WIZARDS, self.bob)
        minted = self.tip()
        self.blocks(2)
        c.update(self.sim, self.tip())
        c.read_files(self.files.get)
        self.assertEqual([e.height for e in c.events(WIZARDS, self.tip() + 1)], [minted])

    def test_ready_only_after_every_file_was_asked_for_enough(self):
        self.mint(WIZARDS, self.alice)
        c = self.fresh()
        for i in range(READY_TRIES):
            self.assertFalse(c.files_ready)
            for _ in range(5):  # asked again at once, it is not a new try
                c.read_files(lambda uri: None, now=lambda: 1000 + i * TRY_PAUSE)
        self.assertTrue(c.files_ready)
        self.assertEqual(c.members(WIZARDS), [])

    def test_a_node_that_has_not_seen_a_spend_ends_nothing(self):
        for i in range(3):
            self.mint(WIZARDS, self.alice, 2)
        rpc, plain = SimRpc(self.sim), self.fresh()
        spent = [c.coin_id() for c in did_coins(self.sim, self.clvm, self.did_id)][:-1]
        launchers = list(plain.nfts)
        for hidden in [self.did_id, *spent, *launchers]:
            def trailing(endpoint, body, hidden=hidden):
                out = rpc(endpoint, body)
                if endpoint == "get_coin_records_by_parent_ids":  # alone or among others
                    out["coin_records"] = [r for r in out["coin_records"] if r["coin"]["parent_coin_info"] != "0x" + hidden.hex()]
                return out

            c = CollectionCrawl(self.did_id)
            with self.assertRaises(NodeTrails):
                c.update(NodeReader(trailing), self.tip())
            self.assertEqual((c.did_ended, c.through), (False, -1))
            c.update(NodeReader(rpc), self.tip())
            self.assertEqual({k: t.history for k, t in c.nfts.items()}, {k: t.history for k, t in plain.nfts.items()})

    def test_a_spend_that_made_nothing_is_believed(self):
        coin = Coin(bytes(32), bytes([1]) * 32, 1)
        for puzzle, solution, made in ((b"\x01", b"\x80", False), (b"\x01", self.clvm.list([self.clvm.create_coin(bytes(32), 1, None)]).serialize(), True)):
            reader = _Whole(mock.Mock(children=lambda _: [], coin_spend=lambda _: CoinSpend(coin, puzzle, solution)))
            if made:
                with self.assertRaises(NodeTrails):
                    reader.children(coin.coin_id())
            else:
                self.assertEqual(reader.children(coin.coin_id()), [])

    def test_a_file_found_after_an_answer_without_it_changes_no_earlier_answer(self):
        """Also when no block was read in between: the file is asked for again on its own."""
        self.mint(WIZARDS, self.alice)
        c = self.fresh()
        c.read_files(self.files.get)
        self.mint(WIZARDS, self.bob, uri="https://late.invalid/x.json")
        c.update(self.sim, self.tip())
        c.read_files(lambda uri: None)
        then = c.events(WIZARDS, self.tip() + 1)
        c.read_files(self.files.get, now=lambda: 1e12, lock=threading.RLock())
        self.assertEqual(c.undecided, 0)
        self.assertEqual(c.events(WIZARDS, self.tip() + 1), then)

    def test_a_file_that_does_not_match_its_hash_is_not_used(self):
        _, uri = self.mint(FAMILIARS, self.alice)
        self.files[uri] = chip7(WIZARDS, nonce=0)
        c = self.fresh()
        c.read_files(self.files.get)
        self.assertEqual((c.undecided, c.members(WIZARDS)), (1, []))

    def test_a_hostile_file_does_not_stop_the_reader(self):
        for i, body in enumerate((b"[" * 200_000, b"\xff\xfe", b"[1]", b'{"collection": 5}', b'{"collection": {"id": 5}}')):
            uri = f"https://bad.invalid/{i}"
            self.files[uri] = body
            _, self.did = self.kit.mint(self.minter, self.did, 1, to_ph=self.alice.puzzle_hash, metadata_uris=[uri],
                                        metadata_hash=hashlib.sha256(body).digest())
        c = self.fresh()
        c.read_files(self.files.get)
        self.assertEqual({t.collection for t in c.nfts.values()}, {""})

    def test_too_many_nfts(self):
        self.mint(WIZARDS, self.alice, 3)
        with self.assertRaises(ValueError):
            CollectionCrawl(self.did_id).update(self.sim, self.tip(), max_nfts=2)


class TestHolderIndex(Base):
    def index(self, **kw):
        return HolderIndex(self.rpc, self.dir, margin=kw.pop("margin", 0), fetch=self.fetch, background=False, **kw)

    def setUp(self):
        super().setUp()
        self.files = {}
        self.fetch = self.files.get
        self.asset, self.genesis, self.cat = issue_cat(self.sim, self.clvm, 1000, self.alice.puzzle_hash, self.kit)
        self.minter = self.kit.wallet()
        self.did = self.kit.create_did(self.minter)
        body = chip7(WIZARDS)
        self.files["https://meta.invalid/w"] = body
        self.minted, self.did = self.kit.mint(self.minter, self.did, 2, to_ph=self.bob.puzzle_hash,
                                              metadata_uris=["https://meta.invalid/w"], metadata_hash=hashlib.sha256(body).digest())
        self.did_id = self.did.info.launcher_id

    def campaign(self, kind, target, **params):
        return Campaign(b"\x01" * 32, b"\x02" * 32, bytes(32), 1000, 1, 11, kind, target, Params(**params), fee_bps=0,
                        claim_window=BLOCKS_PER_DAY)

    def test_both_kinds_are_scored_from_the_chain(self):
        ix = self.index(hints=lambda a: self.cat.coin.coin_id())
        named = (self.did_id, WIZARDS)
        col = collection_id(*named)
        cat, nft = self.campaign(Kind.CAT_HOLD, self.asset), self.campaign(Kind.NFT_HOLD, col, collection=named)
        ix.check(cat)
        ix.check(nft)
        self.blocks(12)
        nfts = mock.Mock(nft_events=lambda t, before: ix.nft_events(t, named if t == col else None, before))
        src = Combined(FixtureSource(), nfts, [self.asset], ix.cat_events)
        self.assertEqual(set(accrue(cat, src, 1, 11)), {self.alice.puzzle_hash})
        self.assertEqual(set(accrue(nft, src, 1, 11)), {self.bob.puzzle_hash})

    def test_a_campaign_that_pays_each_nft_through_the_hosts_own_source(self):
        """The reader the hosted service makes (flpcr.service.main), not a test's: it once could not say who held
        which NFT, and a root of such a campaign would have failed there alone."""
        named = (self.did_id, WIZARDS)
        ix = self.index()
        nft = self.campaign(Kind.NFT_HOLD, collection_id(*named), collection=named, per_nft=True)
        whole = self.campaign(Kind.NFT_HOLD, self.did_id, per_nft=True)
        ix.check(nft)
        self.blocks(12)
        with mock.patch.object(main, "HolderIndex", return_value=ix), mock.patch.object(ix, "start"), \
                mock.patch.object(main, "LiveLpSource"):
            source_for = main.live_source_factory("testnet11", "http://127.0.0.1:1", "http://127.0.0.1:1", self.dir)
        ids = {n.info.launcher_id for n in self.minted}
        for c in (nft, whole):
            src = source_for([c])
            self.assertEqual(set(accrue(c, src, 1, 11)), ids)
            self.assertEqual({(s.launcher_id, s.owner) for s in src.nft_spans(c.holders_key, 11)}, {(x, self.bob.puzzle_hash) for x in ids})
        counted, *_ = ix.nft_files(named, 11)
        self.assertEqual({s.launcher_id for s in source_for([nft]).nft_spans(nft.holders_key, 11, counted.counted)}, ids)

    def test_a_root_says_which_nfts_it_counted_and_is_scored_again_from_that(self):
        named = (self.did_id, WIZARDS)
        late = chip7(WIZARDS, nonce=9)
        minted, self.did = self.kit.mint(self.minter, self.did, 1, to_ph=self.carol.puzzle_hash,
                                         metadata_uris=["https://late.invalid/x"], metadata_hash=hashlib.sha256(late).digest())
        nft = minted[0].info.launcher_id
        now = [0.0]
        ix = self.index()
        ix.clock, ix.sleep = (lambda: now[0]), lambda s: now.__setitem__(0, now[0] + s)
        one_end = self.tip() + 1
        one, *_ = ix.nft_files(named, one_end)
        self.assertEqual((sorted(one.counted.values()), one.missing), ([0, 0], frozenset({nft})))
        self.files["https://late.invalid/x"] = late
        now[0] += 1e6
        ix.retry_files()
        self.blocks(5)
        two_end = self.tip() + 1
        two, *_ = ix.nft_files(named, two_end, (one_end, one))
        self.assertEqual(two.counted[nft], one_end)
        col = collection_id(*named)
        paid = ix.nft_events(col, named, two_end, two.counted)
        # Another party reads everything for the first time, when every file is there.
        with tempfile.TemporaryDirectory() as other:
            fresh = HolderIndex(self.rpc, pathlib.Path(other), margin=0, fetch=self.fetch, background=False)
            self.assertNotEqual(fresh.nft_events(col, named, two_end), paid)
            self.assertEqual(fresh.nft_files(named, one_end, None, one), (one, [], [nft]))
            self.assertEqual(fresh.nft_files(named, two_end, (one_end, one), two), (two, [], []))
            self.assertEqual(fresh.nft_events(col, named, two_end, two.counted), paid)

    def test_an_answer_past_what_the_node_shows_is_refused(self):
        ix = self.index(margin=2, hints=lambda a: self.genesis)
        self.blocks(5)
        tip = self.tip()
        ix.cat_events(self.asset, tip - 1)
        for ask in (lambda b: ix.cat_events(self.asset, b), lambda b: ix.nft_events(self.did_id, None, b)):
            ask(tip - 1)
            with self.assertRaises(NotReady):
                ask(tip)
        self.sim.create_block()
        ix.cat_events(self.asset, tip)

    def test_a_restart_carries_on_from_the_file_and_a_broken_file_is_read_again(self):
        self.index(hints=lambda a: self.genesis).cat_events(self.asset, self.tip())
        self.rpc.calls.clear()
        self.assertEqual(balances(self.index().cat_events(self.asset, self.tip())), {self.alice.puzzle_hash: 1000})
        self.assertEqual(self.rpc.calls, [])
        next(self.dir.glob("cat-*.json")).write_text('{"version": 1}')
        self.assertEqual(balances(self.index(hints=lambda a: self.genesis).cat_events(self.asset, self.tip())), {self.alice.puzzle_hash: 1000})

    def test_refusals_say_why(self):
        ix = self.index()
        with self.assertRaisesRegex(ValueError, "no coin of this CAT"):
            ix.check(self.campaign(Kind.CAT_HOLD, b"\x33" * 32))
        with self.assertRaisesRegex(ValueError, "no NFT of this collection"):
            ix.check(self.campaign(Kind.NFT_HOLD, collection_id(self.did_id, "nope"), collection=(self.did_id, "nope")))

    def queued(self, **kw):
        """An index with its queue, but no threads: the simulator is this thread's own. `ix._turn` is one turn."""
        ix = HolderIndex(self.rpc, self.dir, 0, kw.pop("hints", lambda a: self.genesis), self.fetch, **kw)
        ix.started = 0
        ix.start = lambda: setattr(ix, "started", ix.started + 1)
        return ix

    def drain(self, ix):
        while (key := ix._next()) is not None:
            ix._turn(key)

    def test_the_first_read_runs_in_the_background_and_says_how_far_it_is(self):
        ix = self.queued()
        for _ in range(2):
            with self.assertRaisesRegex(NotReady, "try again in a few minutes"):
                ix.check(self.campaign(Kind.CAT_HOLD, self.asset))
        self.assertEqual(list(ix._jobs), [("cat", self.asset)])  # one read, however often it is asked
        self.drain(ix)
        ix.check(self.campaign(Kind.CAT_HOLD, self.asset))
        self.assertEqual(ix._jobs, {})

    def test_a_refused_quote_leaves_a_live_campaigns_holders_alone(self):
        ix, named = self.index(), (self.did_id, WIZARDS)
        self.blocks(6)
        ix.check(self.campaign(Kind.NFT_HOLD, self.did_id))
        ix.nft_events(self.did_id, None, self.tip())
        path = next(self.dir.glob("nft-*.json"))
        with mock.patch.object(holders, "MAX_NFTS", 3):  # passed after its campaign began
            _, self.did = self.kit.mint(self.minter, self.did, 3, to_ph=self.bob.puzzle_hash)
            self.blocks(2)
            quote = self.campaign(Kind.NFT_HOLD, collection_id(*named), collection=named)
            self.assertEqual(balances(ix.nft_events(self.did_id, None, self.tip())), {self.bob.puzzle_hash: 5})
            with self.assertRaisesRegex(ValueError, "more than 3 NFTs"):
                ix.check(quote)
            self.assertTrue(path.exists())
            self.blocks(2)
            self.assertEqual(balances(ix.nft_events(self.did_id, None, self.tip())), {self.bob.puzzle_hash: 5})
            self.assertFalse(ix._crawls[("nft", self.did_id)].files_wanted)

    def test_a_refusal_drops_an_unfinished_read_and_nothing_else(self):
        ix, key = self.index(), ("nft", self.did_id)
        self.blocks(1)
        ix.nft_events(self.did_id, None, self.tip())
        ix._refuse(key, "no")
        self.assertTrue(ix._path(key).exists())
        ix._crawls[key].through = -1
        ix._refuse(key, "no")
        self.assertFalse(ix._path(key).exists() or key in ix._crawls)

    def follower(self, **kw):
        return self.queued(follow=[self.did_id], **kw)

    def test_a_followed_did_is_read_before_anyone_asks_and_whatever_its_size(self):
        self.blocks(1)
        nfts, quote = ("nft", self.did_id), self.campaign(Kind.NFT_HOLD, self.did_id)
        with mock.patch.object(holders, "MAX_NFTS", 1):
            ix = self.follower()
            self.assertEqual(ix.following(), [{"did": self.did_id.hex(), "through": -1, "nfts": 0}])
            ix.follow_due()
            ix.follow_due()  # one place in the queue, however often it is looked at
            self.assertEqual([(k, j.follow) for k, j in ix._jobs.items()], [(nfts, True)])
            self.drain(ix)
            ix.check(quote)  # accepted at once
            self.assertEqual(ix.following(), [{"did": self.did_id.hex(), "through": self.tip(), "nfts": 2}])
            _, self.did = self.kit.mint(self.minter, self.did, 3, to_ph=self.carol.puzzle_hash)
            self.blocks(1)
            ix.follow_due()
            self.assertEqual(ix._jobs, {})  # not due yet
            ix._follow[nfts] = 0.0
            ix.follow_due()
            self.drain(ix)
            self.assertEqual(ix.following()[0]["nfts"], 5)
            ix.check(quote)
            self.assertEqual(balances(ix.nft_events(self.did_id, None, self.tip())), {self.bob.puzzle_hash: 2, self.carol.puzzle_hash: 3})

    def test_a_did_is_followed_from_before_its_first_mint(self):
        minter = self.kit.wallet()
        did = self.kit.create_did(minter)
        did_id = did.info.launcher_id
        self.blocks(1)
        ix = self.queued(follow=[did_id, b"\x33" * 32])  # and one that is not on chain (yet)
        ix.follow_due()
        self.drain(ix)
        self.assertEqual([f["nfts"] for f in ix.following()], [0, 0])
        with self.assertRaisesRegex(ValueError, "no NFT"):  # nobody to pay yet
            ix.check(self.campaign(Kind.NFT_HOLD, did_id))
        self.kit.mint(minter, did, 1, to_ph=self.bob.puzzle_hash)
        self.blocks(1)
        ix._follow[("nft", did_id)] = 0.0
        ix.follow_due()
        self.drain(ix)
        ix.check(self.campaign(Kind.NFT_HOLD, did_id))

    def test_a_followed_did_waits_for_everyone_who_asked(self):
        self.blocks(1)
        nfts, cat = ("nft", self.did_id), ("cat", self.asset)
        with mock.patch.object(holders, "MAX_WAITING", 1):  # it takes no quote's place
            ix = self.follower()
            ix.follow_due()
            self.assertFalse(ix._must_give_way(nfts))
            with self.assertRaisesRegex(NotReady, "still finding"):
                ix.check(self.campaign(Kind.CAT_HOLD, self.asset))
        self.assertEqual(ix._next(), cat)
        self.assertEqual((ix._must_give_way(nfts), ix._must_give_way(cat)), (True, False))
        ix._turn(nfts)  # stops, keeps its place, and carries on afterwards
        self.assertEqual((ix.following()[0]["through"], len(ix._jobs)), (-1, 2))
        with self.assertRaises(NotReady):  # somebody asks for the followed one: it is a quote's read now
            ix.check(self.campaign(Kind.NFT_HOLD, self.did_id))
        ix.follow_due()  # and stays one, though the DID is due
        self.assertEqual((ix._next(), ix._must_give_way(nfts)), (nfts, False))
        self.drain(ix)
        self.assertEqual(ix._jobs, {})
        ix.check(self.campaign(Kind.NFT_HOLD, self.did_id))

    def test_the_setting_and_what_the_fleet_says(self):
        from chia_wallet_sdk import Address
        from flpcr.service import main
        with mock.patch("sys.stderr"):  # a wrong entry is left out, and never stops the service
            got = main.follow_from_env(f" {Address(self.did_id, 'did:chia:').encode()},0x{self.did_id.hex()}, nonsense,{'ab' * 31},,{'11' * 32}")
        self.assertEqual((got, main.follow_from_env("")), ([self.did_id, b"\x11" * 32], []))
        with mock.patch.object(HolderIndex, "start"), mock.patch.object(main.LiveLpSource, "connect"):
            source_for = main.live_source_factory("testnet11", "http://127.0.0.1:1", "http://127.0.0.1:1", self.dir, follow=got)
        self.assertEqual([f["did"] for f in source_for.index.following()], [d.hex() for d in got])

    def test_the_threads_follow(self):
        self.blocks(1)
        ix = HolderIndex(self.rpc, self.dir, 0, None, self.fetch, follow=[self.did_id])
        done = threading.Event()

        def work():  # the simulator is one thread's: only the queueing runs on the follower's own
            done.set()
        with mock.patch.object(ix, "_work", work), mock.patch.object(ix, "_sweep", lambda: None):
            ix.start()
            until = time.monotonic() + 5
            while not ix._jobs and time.monotonic() < until:
                time.sleep(0.01)
        self.assertTrue(ix._jobs[("nft", self.did_id)].follow)

    def test_a_long_pass_over_a_followed_did_is_followed_by_a_long_rest(self):
        self.blocks(1)
        nfts, clock = ("nft", self.did_id), [1000.0]
        for took, rest in ((1.0, holders.FOLLOW_EVERY), (60.0, 1200.0), (900.0, holders.FOLLOW_MAX)):
            ix = self.follower()
            read = ix._pass

            def slow(*a):
                clock[0] += took
                return read(*a)

            with mock.patch.object(holders.time, "monotonic", lambda: clock[0]), mock.patch.object(ix, "_pass", slow):
                ix.follow_due()
                ix._turn(nfts)
            self.assertEqual(ix._follow[nfts] - clock[0], rest)
        self.assertLess(holders.FOLLOW_MAX / 18.75 * 2, holders.INLINE_BLOCKS + 1)  # a block is 18.75 s

    def test_a_followed_dids_file_is_not_written_at_every_pass(self):
        self.blocks(1)
        nfts = ("nft", self.did_id)
        path = self.dir / f"nft-{self.did_id.hex()}.json"
        saved = lambda: json.loads(path.read_text())["through"]  # noqa: E731

        def again(ix):
            self.blocks(1)
            ix._follow[nfts] = 0.0
            ix.follow_due()
            self.drain(ix)

        ix = self.follower()
        with mock.patch.object(holders.time, "monotonic", lambda: 5.0):  # a host just started: the first read is kept even so
            ix.follow_due()
            self.drain(ix)
        first = saved()
        ix._saved[nfts] = time.monotonic()
        _, self.did = self.kit.mint(self.minter, self.did, 1, to_ph=self.carol.puzzle_hash)
        again(ix)
        self.assertEqual((saved(), ix.following()[0]["nfts"]), (first, 3))
        ix._saved[nfts] -= holders.FOLLOW_SAVE
        again(ix)
        self.assertGreater(saved(), first)
        first = saved()
        self.kit.mint(self.minter, self.did, 1, to_ph=self.carol.puzzle_hash)
        again(ix)
        self.assertEqual(saved(), first)
        late = self.follower()  # a restart reads what the file lacks, and says the same
        again(late)
        self.assertEqual(late.nft_events(self.did_id, None, self.tip()), self.index().nft_events(self.did_id, None, self.tip()))
        late._crawls[nfts].files_wanted = True  # which files were verified, and when, cannot be read again
        again(late)
        self.assertEqual(saved(), late.following()[0]["through"])

    def test_the_limits_are_for_quotes_only_also_when_the_files_are_lost(self):
        cat = self.cat
        for _ in range(4):
            cat, = send_cat(self.sim, self.clvm, cat, self.alice, [(self.alice.puzzle_hash, 1000)])
        self.blocks(1)
        with mock.patch.object(holders, "MAX_CAT_COINS", 3), mock.patch.object(holders, "MAX_NFTS", 1):
            ix = self.index(hints=lambda a: self.genesis)
            for c in (self.campaign(Kind.CAT_HOLD, self.asset), self.campaign(Kind.NFT_HOLD, self.did_id)):
                with self.assertRaisesRegex(ValueError, "more than"):
                    ix.check(c)
            self.assertEqual(list(self.dir.iterdir()), [])
            self.assertEqual(balances(ix.cat_events(self.asset, self.tip())), {self.alice.puzzle_hash: 1000})
            self.assertEqual(balances(ix.nft_events(self.did_id, None, self.tip())), {self.bob.puzzle_hash: 2})

    def test_a_campaign_that_joins_a_quotes_read_lifts_its_limit(self):
        for _ in range(4):
            self.cat, = send_cat(self.sim, self.clvm, self.cat, self.alice, [(self.alice.puzzle_hash, 1000)])
        self.blocks(1)
        with mock.patch.object(holders, "MAX_CAT_COINS", 3):
            ix = self.queued()
            with self.assertRaises(NotReady):
                ix.check(self.campaign(Kind.CAT_HOLD, self.asset))
            with self.assertRaises(NotReady):
                ix.cat_events(self.asset, self.tip())
            self.drain(ix)
            self.assertEqual(balances(ix.cat_events(self.asset, self.tip())), {self.alice.puzzle_hash: 1000})

    def test_a_campaigns_target_that_cannot_be_read_now_is_not_called_impossible(self):
        for ix in (self.index(), self.queued(hints=None)):  # the router gives no hint where to start
            with self.assertRaises(NotReady):
                ix.cat_events(self.asset, self.tip())
        ix._turn(("cat", self.asset))
        self.assertEqual((ix._refused, ix._jobs[("cat", self.asset)].live), ({}, True))

    def test_an_ask_does_not_wait_for_a_long_read(self):
        ix = HolderIndex(self.rpc, self.dir, 0, lambda a: self.genesis, self.fetch)
        ix.start = lambda: None
        stop, held = threading.Event(), threading.Event()

        def reader():
            with ix._lock(("cat", self.asset)), ix._lock(("nft", self.did_id)):
                held.set()
                stop.wait(30)

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        self.addCleanup(t.join)
        self.addCleanup(stop.set)
        held.wait(5)
        began = time.monotonic()
        for ask in (lambda: ix.cat_events(self.asset, 2), lambda: ix.nft_events(self.did_id, None, 2),
                    lambda: ix.check(self.campaign(Kind.CAT_HOLD, self.asset)), lambda: ix.check(self.campaign(Kind.NFT_HOLD, self.did_id))):
            with self.assertRaises(NotReady):
                ask()
        self.assertLess(time.monotonic() - began, 2)
        # Read before, and being read again now: an answer waits a moment, then says so.
        crawl = CollectionCrawl(self.did_id, through=self.tip())
        ix._crawls[("nft", self.did_id)] = crawl
        began = time.monotonic()
        with mock.patch.object(holders, "LOCK_SECONDS", 0.2), self.assertRaises(NotReady):
            ix.nft_events(self.did_id, None, 2)
        self.assertLess(time.monotonic() - began, 2)

    def test_a_crawl_far_behind_catches_up_in_the_background(self):
        with mock.patch.object(holders, "INLINE_BLOCKS", 5):
            ix = self.queued()
            for c, ask in ((self.campaign(Kind.CAT_HOLD, self.asset), lambda: ix.cat_events(self.asset, self.tip())),
                           (self.campaign(Kind.NFT_HOLD, self.did_id), lambda: ix.nft_events(self.did_id, None, self.tip()))):
                with self.assertRaises(NotReady):
                    ix.check(c)
                self.drain(ix)
                ix.check(c)
                self.blocks(6)
                for far in (lambda: ix.check(c), ask):
                    with self.assertRaisesRegex(NotReady, "catching up"):
                        far()
                self.drain(ix)
                ix.check(c)
                self.blocks(3)
                self.assertTrue(ask())  # a little behind: read here and now
                self.assertEqual(ix._jobs, {})

    def test_the_queue_is_short_for_quotes_and_campaigns_go_first(self):
        ix = self.queued()
        with mock.patch.object(holders, "MAX_WAITING", 2):
            for i in range(2):
                with self.assertRaisesRegex(NotReady, "still finding"):
                    ix.check(self.campaign(Kind.CAT_HOLD, bytes([i + 1]) * 32))
            with self.assertRaisesRegex(NotReady, "too many"):
                ix.check(self.campaign(Kind.CAT_HOLD, b"\x09" * 32))
            self.assertFalse(ix._must_give_way(("cat", b"\x01" * 32)))
            with self.assertRaisesRegex(NotReady, "still finding"):
                ix.cat_events(self.asset, self.tip())
        self.assertEqual(ix._next(), ("cat", self.asset))
        self.assertTrue(ix._must_give_way(("cat", b"\x01" * 32)))
        self.assertFalse(ix._must_give_way(("cat", self.asset)))

    def test_a_quotes_read_stopped_for_a_campaign_carries_on_after_it(self):
        self.blocks(1)
        ix = self.queued()
        with self.assertRaises(NotReady):
            ix.check(self.campaign(Kind.NFT_HOLD, self.did_id))
        with self.assertRaises(NotReady):
            ix.cat_events(self.asset, self.tip())
        ix._turn(("nft", self.did_id))
        self.assertEqual((ix._crawls[("nft", self.did_id)].through, len(ix._jobs)), (-1, 2))
        self.drain(ix)
        self.assertEqual(ix._jobs, {})
        self.assertEqual(balances(ix.nft_events(self.did_id, None, self.tip())), {self.bob.puzzle_hash: 2})

    def test_what_is_not_a_did_is_refused_before_it_is_queued(self):
        ix = self.queued()
        nft = next(iter(collection(self.sim, self.clvm, self.did_id)))
        for not_a_did in (b"\x33" * 32, self.genesis, nft):
            with self.assertRaisesRegex(ValueError, "check the minting DID"):
                ix.check(self.campaign(Kind.NFT_HOLD, not_a_did))
        self.assertEqual((ix._jobs, ix.started), ({}, 0))

    def test_files_are_asked_for_again_after_a_pause_and_before_the_campaign_starts(self):
        body = chip7(WIZARDS, nonce=9)
        uri, asks, down = "https://meta.invalid/late", [], [3]
        _, self.did = self.kit.mint(self.minter, self.did, 1, to_ph=self.carol.puzzle_hash, metadata_uris=[uri],
                                    metadata_hash=hashlib.sha256(body).digest())
        clock = [1000.0]

        def serve(u):
            if u != uri:
                return self.files.get(u)
            asks.append(clock[0])
            return body if len(asks) > down[0] else None

        self.fetch, named = serve, (self.did_id, WIZARDS)
        quote = self.campaign(Kind.NFT_HOLD, collection_id(*named), collection=named)
        self.blocks(3)
        ix = self.index()
        ix.clock, ix.sleep = lambda: clock[0], lambda s: clock.__setitem__(0, clock[0] + s)
        ix.check(quote)
        self.assertEqual([b - a for a, b in zip(asks, asks[1:])], [TRY_PAUSE] * 2)
        self.assertEqual(ix.undecided_files(quote), 1)  # and the quote says so
        ix.retry_files()
        self.assertEqual(len(asks), 3)  # too soon
        clock[0] += 3600
        ix.retry_files()
        self.assertEqual((len(asks), ix.undecided_files(quote)), (4, 0))
        start = self.tip() + 2  # the campaign begins after that, and its holder loses nothing
        self.blocks(12)
        for index in (ix, self.index()):  # kept over a restart
            held = balances([e for e in index.nft_events(quote.target, named, self.tip()) if e.height <= start])
            self.assertEqual(held, {self.bob.puzzle_hash: 2, self.carol.puzzle_hash: 1})

    def test_files_nobody_needs_any_more_are_left_alone(self):
        _, self.did = self.kit.mint(self.minter, self.did, 1, to_ph=self.carol.puzzle_hash, metadata_uris=["https://gone.invalid/x"],
                                    metadata_hash=bytes(32))
        self.blocks(2)
        ix, clock, asks, named = self.index(), [1000.0], [], (self.did_id, WIZARDS)
        ix.fetch = lambda u: asks.append(u) or self.files.get(u)
        ix.clock, ix.sleep = lambda: clock[0], lambda s: clock.__setitem__(0, clock[0] + s)
        ix.check(self.campaign(Kind.NFT_HOLD, collection_id(*named), collection=named))
        asks.clear()
        clock[0] += holders.KEEP_ASKING + 1
        ix.retry_files()
        self.assertEqual(asks, [])

    def test_the_threads_read_and_answer(self):
        """The real loops, over a node that answers from any thread."""
        calls = []

        def rpc(endpoint, body):
            calls.append(endpoint)
            if endpoint == "get_blockchain_state":
                return {"blockchain_state": {"peak": {"height": 100}}}
            return {"success": True, "coin_records": []}

        ix = HolderIndex(rpc, self.dir, 0, lambda a: None)
        for _ in range(200):
            try:
                ix.check(self.campaign(Kind.CAT_HOLD, b"\x07" * 32))
            except NotReady:
                time.sleep(0.02)
            except ValueError as e:
                self.assertIn("no coin of this CAT", str(e))
                break
        else:
            self.fail("never read")


class TestFetch(unittest.TestCase):
    def test_only_public_addresses(self):
        def answers(*ips):
            return mock.patch.object(socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", (ip, 443)) for ip in ips])

        for bad in ("127.0.0.1", "10.0.0.5", "169.254.169.254", "192.168.1.1", "100.64.0.1", "::1", "fd00::1",
                    "::ffff:127.0.0.1", "0.0.0.0", "224.0.0.1"):
            with answers(bad), self.assertRaises(fetch.Refused, msg=bad):
                fetch.public_address("x.invalid", 443)
            with answers("1.1.1.1", bad), self.assertRaises(fetch.Refused, msg=bad):
                fetch.public_address("x.invalid", 443)
        with answers("1.1.1.1"):
            self.assertEqual(fetch.public_address("x.invalid", 443), "1.1.1.1")
            with self.assertRaises(fetch.Refused):
                fetch.public_address("x.invalid", 8080)

    def test_the_connection_goes_to_the_address_that_was_checked(self):
        with mock.patch.object(socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("1.1.1.1", 443))]), \
                mock.patch.object(socket, "create_connection", side_effect=OSError) as made:
            self.assertIsNone(fetch.fetch_public("https://x.invalid/a"))
        self.assertEqual(made.call_args[0][0], ("1.1.1.1", 443))

    def test_a_local_server_is_never_reached(self):
        import http.server
        import threading
        hits = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                self.send_response(200)
                self.end_headers()

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.assertIsNone(fetch.fetch_public(f"http://127.0.0.1:{srv.server_port}/secret"))
        self.assertEqual(hits, [])

    def drip(self, first, then):
        """fetch_public with a 1 s limit on a server that sends `first`, then `then` byte by byte for 12 s."""
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen()
        self.addCleanup(s.close)

        def serve():
            c, _ = s.accept()
            with c:
                c.recv(4096)
                try:
                    c.sendall(first)
                    for _ in range(60):
                        c.sendall(then)
                        time.sleep(0.2)
                except OSError:
                    pass

        threading.Thread(target=serve, daemon=True).start()
        return s.getsockname()[1]

    def test_a_server_that_drips_does_not_outlast_the_limit(self):
        cases = (("http", b"HTTP/1.1 200 OK\r\nX: ", b"a"), ("http", b"HTTP/1.1 200 OK\r\n\r\n", b"a"),
                 ("https", b"\x16\x03\x03\x40\x00", b"\x02"))  # headers, body, TLS handshake
        with mock.patch.object(fetch, "public_address", lambda h, p: "127.0.0.1"):
            for scheme, first, then in cases:
                port, began = self.drip(first, then), time.monotonic()
                self.assertIsNone(fetch.fetch_public(f"{scheme}://x.invalid:{port}/", seconds=1), (scheme, first))
                self.assertLess(time.monotonic() - began, 3, (scheme, first))

    def test_the_cut_reaches_a_connection_tls_took_over(self):
        s = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(s.close)
        with mock.patch.object(fetch, "public_address", lambda h, p: "127.0.0.1"), fetch._Deadline(0.3) as deadline:
            fd = deadline.connect(("x.invalid", s.getsockname()[1])).detach()  # as ssl's wrap_socket does
            taken = socket.socket(fileno=fd)
            self.addCleanup(taken.close)
            peer, _ = s.accept()
            self.addCleanup(peer.close)
            peer.settimeout(5)
            self.assertEqual(peer.recv(1), b"")

    def test_redirects_share_one_limit(self):
        import http.server

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                time.sleep(0.4)
                self.send_response(302)
                self.send_header("Location", self.path + "x")
                self.end_headers()

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        with mock.patch.object(fetch, "public_address", lambda h, p: "127.0.0.1"):
            began = time.monotonic()
            self.assertIsNone(fetch.fetch_public(f"http://x.invalid:{srv.server_port}/", seconds=1))
            self.assertLess(time.monotonic() - began, 2)

    def test_schemes_credentials_size_and_time(self):
        class Resp:
            def __init__(self, n):
                self.left = n

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read1(self, n):
                n = min(n, self.left)
                self.left -= n
                return b"x" * n

        opener = lambda n: mock.Mock(open=lambda *a, **k: Resp(n))  # noqa: E731
        self.assertEqual(len(fetch.fetch_public("https://x.invalid/a b", opener=opener(100_000))), 100_000)
        self.assertIsNone(fetch.fetch_public("https://x.invalid/a", opener=opener(fetch.MAX_BYTES + 1)))
        self.assertIsNone(fetch.fetch_public("https://x.invalid/a", seconds=-1, opener=opener(10)))
        for bad in ("file:///etc/passwd", "ftp://x.invalid/a", "https://u:p@x.invalid/a", "data:,x", "https://"):
            self.assertIsNone(fetch.fetch_public(bad, opener=opener(10)), bad)
        seen = []
        fetch.fetch_public("ipfs://bafy/m.json", opener=mock.Mock(open=lambda req, **k: seen.append(req.full_url) or Resp(5)))
        self.assertEqual(seen, ["https://ipfs.io/ipfs/bafy/m.json"])


if __name__ == "__main__":
    unittest.main()

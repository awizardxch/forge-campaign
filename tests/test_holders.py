"""The holders of CAT and NFT campaigns (flpcr.cat_crawl, flpcr.nft_crawl, flpcr.holders, flpcr.fetch)."""
import hashlib
import json
import pathlib
import socket
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).parent))

from chia_wallet_sdk import Clvm, Constants, Simulator, cat_puzzle_hash  # noqa: E402

from flpcr import Campaign, Kind, Params, accrue  # noqa: E402
from flpcr import fetch  # noqa: E402
from flpcr.cat_crawl import CatCrawl, Incomplete, NotSingleIssuance, find_issuance, issued_by  # noqa: E402
from flpcr.chain.nfts import ChainNftSource, Combined, collection, collection_id, owner_history  # noqa: E402
from flpcr.chain.sim import NftKit  # noqa: E402
from flpcr.holders import HolderIndex, NotReady  # noqa: E402
from flpcr.lp_crawl import BURN_PUZZLE_HASH  # noqa: E402
from flpcr.model import BLOCKS_PER_DAY  # noqa: E402
from flpcr.chain.node_reader import NodeReader  # noqa: E402
from flpcr.lp_crawl import LpCrawl
from flpcr.nft_crawl import READY_TRIES, CollectionCrawl  # noqa: E402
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
            c.read_files(lambda uri: None)
        self.assertTrue(c.files_ready)
        self.assertEqual(c.members(WIZARDS), [])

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
        _, self.did = self.kit.mint(self.minter, self.did, 2, to_ph=self.bob.puzzle_hash,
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

    def test_the_first_read_runs_in_the_background_and_says_how_far_it_is(self):
        ix = HolderIndex(self.rpc, self.dir, 0, lambda a: self.genesis, self.fetch)
        # The simulator is this thread's own, so the reader's thread is only checked to have started.
        with mock.patch.object(HolderIndex, "_first_read") as read:
            for _ in range(2):
                with self.assertRaisesRegex(NotReady, "try again in a few minutes"):
                    ix.check(self.campaign(Kind.CAT_HOLD, self.asset))
            self.assertEqual(read.call_count, 1)  # one reader, however often it is asked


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

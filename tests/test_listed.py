"""A quote for a collection by its id: one NFT an explorer lists is proved on chain, and the explorer is never believed."""

import hashlib
import json
import pathlib
import sys
import unittest

sys.path[:0] = [str(pathlib.Path(__file__).resolve().parent), str(pathlib.Path(__file__).resolve().parents[1])]

from chia_wallet_sdk import Address, Constants, NftMetadata, NftMint, TransferNft  # noqa: E402
from flpcr.chain.nfts import collection_id  # noqa: E402
from flpcr.holders import MAX_NFTS, HolderIndex, NotReady  # noqa: E402
from flpcr.model import Kind  # noqa: E402
from flpcr.nft_crawl import CollectionCrawl  # noqa: E402
import test_holders as holders  # noqa: E402 -- the module: its cases are not run again here
from test_holders import FAMILIARS, WIZARDS  # noqa: E402

BASE = "https://explorer.invalid"
RED = (("Hat", ("Red",)),)


class TestListed(holders.Base):
    campaign = holders.TestHolderIndex.campaign

    def setUp(self):
        super().setUp()
        self.files, self.count, self.asked = {}, 2, []
        self.minter = self.kit.wallet()
        self.did = self.kit.create_did(self.minter)
        self.did_id = self.did.info.launcher_id
        body = self.files["https://meta.invalid/w"] = holders.chip7(WIZARDS)
        _, self.did = self.kit.mint(self.minter, self.did, 2, to_ph=self.bob.puzzle_hash, metadata_uris=["https://meta.invalid/w"],
                                    metadata_hash=hashlib.sha256(body).digest())
        self.wizards = self.ids(self.did_id)
        self.pages = [[(x, []) for x in self.wizards]]

    def ids(self, did):
        c = CollectionCrawl(did)
        c.update(self.sim, self.tip())
        return list(c.nfts)

    def mint(self, did, body, to=None):
        uri = f"https://meta.invalid/{len(self.files)}"
        self.files[uri] = body
        nfts, did = self.kit.mint(self.minter, did, 1, to_ph=(to or self.bob).puzzle_hash, metadata_uris=[uri],
                                  metadata_hash=hashlib.sha256(body).digest())
        return nfts[0].info.launcher_id, did

    def index(self, **kw):
        def fetch(uri, *_):
            self.asked.append(uri)
            if not uri.startswith(BASE):
                return self.files.get(uri)
            if "/profile/" in uri:
                return json.dumps({"created_nfts_count": self.count}).encode()
            self.assertIn(f"/collections/{Address(self.target, 'col').encode()}/nfts?", uri)
            n = int(uri.split("&page=")[1]) if "&page=" in uri else 0
            items = [{"id": x.hex(), "metadata": {"attributes": a}} for x, a in self.pages[n]]
            return json.dumps({"items": items, "next": str(n + 1) if n + 1 < len(self.pages) else None}).encode()

        ix = HolderIndex(self.rpc, self.dir, 0, None, fetch, explorer=kw.pop("explorer", BASE))
        ix.start = lambda: None  # the queue, and no threads: the simulator is this thread's own
        return ix

    def of(self, named=WIZARDS, did=None, **params):
        pair = (did or self.did_id, named)
        self.target = collection_id(*pair)
        return self.campaign(Kind.NFT_HOLD, self.target, collection=pair, **params)

    def refused(self, campaign, ix=None):
        with self.assertRaises(NotReady):
            (ix or self.index()).check(campaign)

    def test_a_quote_does_not_wait_and_the_read_goes_on(self):
        ix, c = self.index(), self.of()
        ix.check(c)
        self.assertEqual(list(ix._jobs), [("nft", self.did_id)])
        part = ix._crawls[("nft", self.did_id)] = CollectionCrawl(self.did_id)
        part.update(self.sim, self.tip())
        self.assertEqual((part.undecided, ix.undecided_files(c)), (2, 0))  # not asked for yet is not "nobody serves it"
        ix._crawls.clear()
        n = len(self.asked)
        ix.check(c)
        self.assertEqual(len(self.asked), n)  # asked once
        self.blocks(12)
        with self.assertRaises(NotReady):  # and nothing is scored from it
            ix.nft_events(self.target, (self.did_id, WIZARDS), 11)
        while (key := ix._next()) is not None:
            ix._turn(key)
        self.assertEqual({e.puzzle_hash for e in ix.nft_events(self.target, (self.did_id, WIZARDS), 11)}, {self.bob.puzzle_hash})

    def test_without_an_explorer_or_its_answer_a_quote_waits(self):
        c = self.of()
        self.refused(c, self.index(explorer=None))
        self.pages = [[]]
        self.refused(c)

    def test_an_nft_of_another_collection_is_not_taken(self):
        other, self.did = self.mint(self.did, json.dumps({"collection": {"id": FAMILIARS}}).encode())
        self.pages = [[(other, [])]]
        self.refused(self.of())
        self.pages = [[(self.wizards[0], [])]]
        self.refused(self.of(FAMILIARS))

    def test_an_nft_another_did_minted_is_not_taken(self):
        self.minter = self.kit.wallet()
        copy, _ = self.mint(self.kit.create_did(self.minter), json.dumps({"collection": {"id": WIZARDS}}).encode())
        self.pages = [[(copy, [])]]
        self.refused(self.of())

    def announced(self, announce=True):
        """The reference wallet's mint: the launcher comes from an ordinary coin, and its first spend names the DID owner."""
        body, uri = holders.chip7(WIZARDS, nonce=9), "https://meta.invalid/announced"
        self.files[uri] = body
        meta = self.clvm.nft_metadata(NftMetadata(1, 1, [], None, [uri], hashlib.sha256(body).digest(), [], None))
        c, me = self.clvm, self.minter
        fund = self.sim.new_coin(me.puzzle_hash, 1)
        m = c.mint_nfts(fund.coin_id(), [NftMint(meta, Constants.nft_metadata_updater_default_hash(), self.bob.puzzle_hash,
                                                 me.puzzle_hash, 300, TransferNft(self.did_id, [], self.did.info.inner_puzzle_hash()))])
        c.spend_standard_coin(fund, me.pk, c.delegated_spend(m.parent_conditions))
        launcher = m.nfts[0].info.launcher_id
        says = [c.create_puzzle_announcement(launcher)] if announce else []
        c.spend_did(self.did, c.standard_spend(me.pk, c.delegated_spend([
            c.create_coin(self.did.info.inner_puzzle_hash(), 1, c.alloc([me.puzzle_hash])), *says])))
        self.sim.spend_coins(c.coin_spends(), [me.sk])
        return launcher

    def test_a_mint_the_did_only_announced_is_taken(self):
        launcher = self.announced()
        self.assertIn(launcher, self.ids(self.did_id))  # as the full read has it
        self.pages = [[(launcher, [])]]
        self.index().check(self.of())

    def test_a_mint_by_the_did_that_names_no_owner_is_taken(self):
        body, uri, c, me = holders.chip7(WIZARDS, nonce=8), "https://meta.invalid/ownerless", self.clvm, self.minter
        self.files[uri] = body
        meta = c.nft_metadata(NftMetadata(1, 1, [], None, [uri], hashlib.sha256(body).digest(), [], None))
        m = c.mint_nfts(self.did.coin.coin_id(), [NftMint(meta, Constants.nft_metadata_updater_default_hash(), self.bob.puzzle_hash,
                                                          me.puzzle_hash, 300, None)])
        c.spend_did(self.did, c.standard_spend(me.pk, c.delegated_spend([
            c.create_coin(self.did.info.inner_puzzle_hash(), 1, c.alloc([me.puzzle_hash])), *m.parent_conditions])))
        c.spend_standard_coin(self.sim.new_coin(me.puzzle_hash, 3), me.pk, c.delegated_spend([]))
        self.sim.spend_coins(c.coin_spends(), [me.sk])
        self.assertIsNone(m.nfts[0].info.current_owner)
        self.pages = [[(m.nfts[0].info.launcher_id, [])]]
        self.index().check(self.of())

    def test_nobody_names_a_did_as_the_owner_without_its_announcement(self):
        with self.assertRaises(Exception):  # the chain refuses the mint
            self.announced(announce=False)

    def test_a_file_that_is_not_the_one_on_chain_is_not_taken(self):
        self.files["https://meta.invalid/w"] += b" "
        self.refused(self.of())

    def test_what_is_no_nft_is_not_taken(self):
        self.pages = [[(self.did_id, []), (bytes(32), []), (self.bob.puzzle_hash, [])]]
        self.refused(self.of())

    def test_traits_are_read_from_the_file_not_the_explorer(self):
        self.pages = [[(self.wizards[0], [{"trait_type": "Hat", "value": "Red"}])]]  # its file says nothing of a hat
        self.refused(self.of(traits=RED))
        red, self.did = self.mint(self.did, json.dumps(
            {"collection": {"id": WIZARDS}, "attributes": [{"trait_type": "Hat", "value": "Red"}]}).encode())
        self.pages = [[(x, []) for x in self.wizards], [(red, [{"trait_type": "Hat", "value": "Red"}])]]  # on the second page
        self.index().check(self.of(traits=RED))

    def test_a_did_with_too_many_nfts_still_waits_to_be_refused(self):
        for self.count in (MAX_NFTS + 1, None):
            self.refused(self.of())
        self.count = MAX_NFTS
        self.index().check(self.of())

    def test_a_spend_above_the_settled_height_waits(self):
        ix = self.index()
        ix.margin = self.sim.height()
        self.refused(self.of(), ix)

    def test_an_explorer_that_answers_nonsense_only_makes_the_quote_wait(self):
        c = self.of()
        for body in (b"", b"[]", b"{", b'{"items": [1, {"id": 5}, {"id": "zz"}], "created_nfts_count": 2, "next": 7}'):
            ix = self.index()
            plain = ix.fetch
            ix.fetch = lambda uri, *a, body=body: body if uri.startswith(BASE) else plain(uri, *a)
            self.refused(c, ix)

    def test_it_stops_after_a_few_that_do_not_prove(self):
        self.files["https://meta.invalid/w"] = b"{}"
        self.pages = [[(x, []) for x in self.wizards * 20]]
        self.refused(self.of())
        self.assertLessEqual(sum("meta.invalid" in u for u in self.asked), 6)


if __name__ == "__main__":
    unittest.main()

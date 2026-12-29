"""Rewards that go with the NFT (flpcr.nft_rewards): scored to the NFT itself. `World` is the simulator setup the
claim tests share (tests/test_nft_batch.py, tests/test_nft_service.py): NFTs minted by a DID, scored from chain."""

import unittest

from flpcr import Campaign, EngineState, FixtureSource, Kind, Params, accrue, run_epoch
from flpcr.sources import NftSpan

try:
    from chia_wallet_sdk import Constants, NotarizedPayment, Payment

    from flpcr.chain.nfts import ChainNftSource, Combined
    from flpcr.chain.sim import NftKit, SimWorld
    from flpcr.chain.values import to_program  # noqa: F401 (the claim tests use it from here)

    HAVE_CHAIN = True
except (ImportError, FileNotFoundError):  # pragma: no cover
    HAVE_CHAIN = False

XCH, CAT_ASSET = bytes(32), b"\xa5" * 32
WINDOW, GRACE, LEAD = 160, 200, 32
BURN = bytes(30) + b"\xde\xad"
A, B, C = b"\x0a" * 32, b"\x0b" * 32, b"\x0c" * 32
NFT1, NFT2, DID = b"\x01" * 32, b"\x02" * 32, b"\xdd" * 32
PER_NFT = Params(per_nft=True)


def nft_campaign(params=PER_NFT, **kw):
    return Campaign(**{**dict(distributor_id=b"\xd1" * 32, creator=b"\xcc" * 32, reward_asset=XCH, amount=1000, start=100,
                              end=200, kind=Kind.NFT_HOLD, target=DID, params=params, fee_bps=0), **kw})


class TestScoring(unittest.TestCase):
    def score(self, spans, params=PER_NFT):
        return accrue(nft_campaign(params), FixtureSource(spans={DID: spans}), 100, 200)

    def test_a_sale_does_not_split_what_the_nft_earns(self):
        got = self.score([NftSpan(NFT1, A, 0, 150), NftSpan(NFT1, B, 150), NftSpan(NFT2, C, 0)])
        self.assertEqual(got, {NFT1: 500, NFT2: 500})

    def test_a_holder_of_two_has_two_positions(self):
        got = self.score([NftSpan(NFT1, A, 0), NftSpan(NFT2, A, 0)])
        self.assertEqual(got, {NFT1: 500, NFT2: 500})

    def test_time_with_an_excluded_owner_earns_nothing(self):
        spans = [NftSpan(NFT1, A, 0, 150), NftSpan(NFT1, B, 150), NftSpan(NFT2, C, 0)]
        got = self.score(spans, Params(per_nft=True, blacklist=frozenset({B})))
        self.assertEqual(got, {NFT1: 250, NFT2: 750})

    def test_a_melted_nft_stops_earning(self):
        got = self.score([NftSpan(NFT1, A, 0, 150), NftSpan(NFT2, C, 0)])
        self.assertEqual(got, {NFT1: 250, NFT2: 750})

    @unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk missing")
    def test_the_live_crawl_and_a_roots_record_agree(self):
        """The spans the service's crawl gives: owners in turn, a melt, a burn, and only the NFTs a root's
        record counts, from the height it counts them."""
        from flpcr.engine import _Recorded
        from flpcr.nft_crawl import CollectionCrawl, NftTrack
        from flpcr.nft_files import NftFiles

        track = lambda *history: NftTrack(None, list(history), None, [])  # noqa: E731
        crawl = CollectionCrawl(DID, nfts={NFT1: track((10, A), (150, B), (180, None)), NFT2: track((10, C), (120, BURN))})
        self.assertEqual(crawl.spans(None, 200), [NftSpan(NFT1, A, 10, 150), NftSpan(NFT1, B, 150, 180), NftSpan(NFT2, C, 10, 120)])

        class Live(FixtureSource):
            def nft_spans(self, target, before, counted=None):
                return crawl.spans(None, before, counted=counted)

        whole = accrue(nft_campaign(), Live(), 100, 200)
        # Two share blocks 100-120, then NFT1 has the rest of its life to itself; after 180 nobody earns.
        self.assertEqual(whole, {NFT1: 700, NFT2: 100})
        record = NftFiles({NFT1: 140})
        self.assertEqual(accrue(nft_campaign(), _Recorded(Live(), {DID: record}), 100, 200), {NFT1: 400})

    def test_the_rule_is_in_the_campaign_id_and_off_changes_nothing(self):
        # Computed on main before `per_nft` existed.
        self.assertEqual(Params().hash().hex(), "1c7d09098297dcdec3da634307a34ab4a34ace2de08563d3677545baf59d8148")
        self.assertNotEqual(nft_campaign(Params()).id, nft_campaign().id)
        for p in (Params(), PER_NFT, Params(per_nft=True, blacklist=frozenset({A})),
                  Params(per_nft=True, collection=(DID, "abc"), traits=(("Hat", ("Red",)),)), Params(collection=(DID, "abc"))):
            self.assertEqual(Params.from_clvm(p.as_clvm()), p)

    def test_refused_where_it_means_nothing(self):
        with self.assertRaises(ValueError):
            nft_campaign(kind=Kind.CAT_HOLD)
        for kw in ({"min_balance": 2}, {"whitelist": frozenset({A})}):
            with self.assertRaises(ValueError):
                Params(per_nft=True, **kw)


class World(unittest.TestCase):
    ASSET = XCH

    def setUp(self):
        w = self.w = SimWorld(reward_asset=self.ASSET, reclaim_grace=GRACE)
        self.kit = NftKit(w.sim, w.clvm)
        self.minter, self.alice, self.bob, self.carol = (self.kit.wallet() for _ in range(4))
        did = self.kit.create_did(self.minter)
        self.did = did.info.launcher_id
        (self.nft, self.second), did = self.kit.mint(self.minter, did, 2, to_ph=self.alice.puzzle_hash)
        (self.third,), self.next_did = self.kit.mint(self.minter, did, 1, to_ph=self.carol.puzzle_hash)
        self.src = Combined(FixtureSource(), ChainNftSource(w.sim, w.clvm))
        w.advance_to(w.h + 3)
        self.camp = self.launch()
        self.state = EngineState(w.launcher_id, height=self.camp.start)

    def launch(self, amount=900_000, **kw):
        w = self.w
        start = max(w.h + LEAD + 2, getattr(self, "camp", None).start if hasattr(self, "camp") else 0)
        c = w.campaign("creator", amount, start, start + 60, Kind.NFT_HOLD, self.did, params=PER_NFT, claim_window=WINDOW, **kw)
        w.create(c, "creator")
        return c

    def root(self, end, campaigns=None):
        w = self.w
        w.advance_to(end + 1)
        self.state, root = run_epoch(self.state, campaigns or [self.camp], self.src, end)
        w.post(root)
        w.advance_to(w.h + LEAD + w.cfg.dispute_blocks)
        return root

    def move(self, owner, nft, to):
        return self.kit.transfer(owner, nft, to.puzzle_hash)

    # --- sold by an offer -------------------------------------------------------------------

    def offer(self, owner, nft):
        """The seller's signed half of an offer: the NFT to the settlement puzzle."""
        c = self.w.clvm
        ph = Constants.settlement_payment_hash()
        locked = c.spend_nft(nft, c.standard_spend(owner.pk, c.delegated_spend([c.create_coin(ph, 1, c.list([c.atom(ph)]))])))
        return list(c.coin_spends()), locked

    def take(self, offer, seller, buyer):
        c, (spends, locked) = self.w.clvm, offer
        bought = c.spend_nft(locked, c.settlement_spend([NotarizedPayment(b"\x11" * 32, [
            Payment(buyer.puzzle_hash, 1, c.list([c.atom(buyer.puzzle_hash)]))])]))
        self.w.sim.spend_coins([*spends, *c.coin_spends()], [seller.sk])
        return bought


if __name__ == "__main__":
    unittest.main()

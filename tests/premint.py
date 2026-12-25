"""A mint on demand as MintGarden makes it, for the simulator: a DID spend makes a batch coin, that makes
placeholders, and each placeholder is spent later to mint its one NFT."""

import textwrap

from chia_wallet_sdk import CoinSpend, Coin, Constants, NftMetadata

# The placeholder's puzzle, read from mainnet: coin 3430055e5c0002dd72eba8405a1452dbeb51ee988d34da8df343b0f4fdb5f2eb.
PLACEHOLDER = bytes.fromhex("""
ff02ffff01ff02ffff03ff822fffffff01ff04ffff04ff38ffff04ff825fffff808080ffff04ffff04ff34ffff04ff0bffff01ff01808080ffff
04ffff04ff28ffff04ffff0bffff02ff36ffff04ff02ffff04ff825fffffff04ff0bffff01ff018080808080ffff02ff3effff04ff02ffff04ff
ff04ffff02ff2effff04ff02ffff04ff05ffff04ffff02ff2effff04ff02ffff04ff17ffff04ffff02ff2effff04ff02ffff04ff81bfffff04ff
820bffffff04ffff02ff2effff04ff02ffff04ff82017fffff04ffff0bff3cff8205ff80ffff04ffff0bff3cff8202ff80ffff04ffff02ff3eff
ff04ff02ffff04ffff04ff05ffff04ffff02ff36ffff04ff02ffff04ff825fffffff04ff0bffff01ff018080808080ff0b8080ff80808080ff80
808080808080ffff04ffff0bff3cff8080ffff04ffff0bff3cff81bf80ff8080808080808080ffff04ffff0bff3cff5f80ffff04ff2fffff04ff
ff0bff3cff1780ff8080808080808080ffff04ffff02ff3effff04ff02ffff04ffff04ff05ffff04ffff02ff36ffff04ff02ffff04ff825fffff
ff04ff0bffff01ff018080808080ff0b8080ff80808080ff808080808080ffff01ff01ff808080ff8080808080ff808080ff80808080ffff01ff
04ffff04ff10ffff04ff8217ffffff01ff01808080ff808080ff0180ffff04ffff01ffffff32ff3d46ffff0233ff0401ffff01ff0220ffffff02
ffff03ff05ffff01ff02ff26ffff04ff02ffff04ff0dffff04ffff0bff2affff0bff3cff2c80ffff0bff2affff0bff2affff0bff3cff1280ff09
80ffff0bff2aff0bffff0bff3cff8080808080ff8080808080ffff010b80ff0180ff02ffff03ffff22ffff09ffff0dff0580ff3a80ffff09ffff
0dff0b80ff3a80ffff15ff17ffff0181ff8080ffff01ff0bff05ff0bff1780ffff01ff088080ff0180ffff0bff2affff0bff3cff2480ffff0bff
2affff0bff2affff0bff3cff1280ff0580ffff0bff2affff02ff26ffff04ff02ffff04ff07ffff04ffff0bff3cff3c80ff8080808080ffff0bff
3cff8080808080ff02ffff03ffff07ff0580ffff01ff0bffff0102ffff02ff3effff04ff02ffff04ff09ff80808080ffff02ff3effff04ff02ff
ff04ff0dff8080808080ffff01ff0bffff0101ff058080ff0180ff018080
""")
LAUNCHER = Constants.singleton_launcher_hash()


def quoted(clvm, conditions):
    """The puzzle `(q . conditions)`."""
    return clvm.pair(clvm.int(1), clvm.list(conditions))


class Premint:
    """One NFT's placeholder. Its first owner puzzle hands the NFT straight to `to`."""

    def __init__(self, clvm, to, file_hash, uris, mod=PLACEHOLDER, launcher=LAUNCHER):
        self.clvm, self.to = clvm, to
        self.metadata = clvm.nft_metadata(NftMetadata(1, 1, uris, file_hash, uris, file_hash, [], None))
        self.owner = quoted(clvm, [clvm.create_coin(to, 1, clvm.list([clvm.atom(to)]))])
        self.puzzle = clvm.deserialize(mod).curry([
            clvm.atom(Constants.singleton_top_layer_v1_1_hash()), clvm.atom(launcher), clvm.atom(Constants.nft_state_layer_hash()),
            clvm.atom(self.metadata.tree_hash()), clvm.atom(Constants.nft_metadata_updater_default_hash()),
            clvm.atom(Constants.nft_ownership_layer_hash()),
            clvm.atom(Constants.nft_ownership_transfer_program_one_way_claim_with_royalties_hash()),
            clvm.atom(to), clvm.int(300), clvm.atom(self.owner.tree_hash()), clvm.nil()])

    def eve_puzzle(self, launcher_id):
        c = self.clvm
        struct = c.pair(c.atom(Constants.singleton_top_layer_v1_1_hash()), c.pair(c.atom(launcher_id), c.atom(LAUNCHER)))
        royalty = c.deserialize(Constants.nft_ownership_transfer_program_one_way_claim_with_royalties()).curry(
            [struct, c.atom(self.to), c.int(300)])
        owned = c.deserialize(Constants.nft_ownership_layer()).curry(
            [c.atom(Constants.nft_ownership_layer_hash()), c.nil(), royalty, self.owner])
        state = c.deserialize(Constants.nft_state_layer()).curry(
            [c.atom(Constants.nft_state_layer_hash()), self.metadata, c.atom(Constants.nft_metadata_updater_default_hash()), owned])
        return c.deserialize(Constants.singleton_top_layer_v1_1()).curry([struct, state])

    def mint(self, coin, instead=None):
        """Spend the placeholder `coin`: the NFT's launcher id. `instead`: launch another Premint's NFT from it."""
        c = self.clvm
        launcher = Coin(coin.coin_id(), LAUNCHER, 1)
        eve = (instead or self).eve_puzzle(launcher.coin_id())
        eve_coin = Coin(launcher.coin_id(), eve.tree_hash(), 1)
        for spent, puzzle, solution in (
                (coin, self.puzzle, c.list([c.int(1), c.atom(coin.coin_id())])),
                (launcher, c.deserialize(Constants.singleton_launcher()), c.list([c.atom(eve.tree_hash()), c.int(1), c.nil()])),
                (eve_coin, eve, c.list([c.list([c.atom(coin.coin_id()), c.int(1)]), c.int(1), c.list([c.list([c.nil()])])]))):
            c.add_coin_spend(CoinSpend(spent, puzzle.serialize(), solution.serialize()))
        return launcher.coin_id()


def batch(clvm, premints):
    """The puzzle that makes those placeholders and nothing else."""
    return quoted(clvm, [clvm.create_coin(p.puzzle.tree_hash(), 1, None) for p in premints])

"""The simulator behind a full node's RPC names, for code that reads a node: `SimRpc(sim)` answers
the coin reads as coinset does. `hide_spends_above` answers as a node that far along would."""
from chia_wallet_sdk import Cat, CatInfo, CatSpend, Coin, cat_puzzle_hash


def issue_cat(sim, clvm, amount, to_ph, kit, real_143=False):
    """A CAT issued once (genesis_by_coin_id), its whole supply sent to `to_ph`: (asset id, genesis coin id)."""
    owner = kit.wallet(amount)
    tail = clvm.genesis_by_coin_id().curry([clvm.atom(owner.coin.coin_id())])
    asset = tail.tree_hash()
    # Written as wallets write it, (51 <32 bytes> -113 tail solution), which the SDK reads as a child of 143 mojos.
    run_tail = clvm.list([clvm.int(51), clvm.atom(bytes(32)), clvm.int(-113), tail, clvm.nil()])
    parts = [143, amount - 143] if real_143 else [amount]
    inner = clvm.delegated_spend([run_tail, *(clvm.create_coin(to_ph, n, clvm.list([clvm.atom(to_ph)])) for n in parts)])
    eve_ph = inner.puzzle.tree_hash()
    clvm.spend_standard_coin(owner.coin, owner.pk, clvm.delegated_spend([clvm.create_coin(cat_puzzle_hash(asset, eve_ph), amount, None)]))
    eve = Cat(Coin(owner.coin.coin_id(), cat_puzzle_hash(asset, eve_ph), amount), None, CatInfo(asset, None, eve_ph))
    clvm.spend_cats([CatSpend(eve, inner)])
    sim.spend_coins(clvm.coin_spends(), [owner.sk])
    return asset, owner.coin.coin_id(), eve.child(to_ph, amount)


def send_cat(sim, clvm, cat, owner, outputs):
    """Spend `cat` to [(puzzle hash, amount)]; returns the new Cats."""
    conds = [clvm.create_coin(ph, n, clvm.list([clvm.atom(ph)])) for ph, n in outputs]
    clvm.spend_cats([CatSpend(cat, clvm.standard_spend(owner.pk, clvm.delegated_spend(conds)))])
    sim.spend_coins(clvm.coin_spends(), [owner.sk])
    return [cat.child(ph, n) for ph, n in outputs]


class SimRpc:
    def __init__(self, sim):
        self.sim, self.calls, self.lose = sim, [], set()  # `lose`: coins the node denies knowing

    def _rec(self, s):
        c = s.coin
        return {"coin": {"parent_coin_info": "0x" + c.parent_coin_info.hex(), "puzzle_hash": "0x" + c.puzzle_hash.hex(), "amount": int(c.amount)},
                "confirmed_block_index": s.created_height or 0, "spent": s.spent_height is not None, "spent_block_index": s.spent_height or 0}

    def __call__(self, endpoint, body):
        self.calls.append(endpoint)
        un = lambda x: bytes.fromhex(x.removeprefix("0x"))  # noqa: E731
        if endpoint == "get_blockchain_state":
            return {"blockchain_state": {"peak": {"height": self.sim.height() - 1}}}
        if endpoint == "get_coin_record_by_name":
            s = self.sim.coin_state(un(body["name"]))
            if s is None:
                raise RuntimeError("not found")
            return {"coin_record": self._rec(s)}
        if endpoint == "get_coin_records_by_names":
            found = [self.sim.coin_state(un(n)) for n in body["names"] if un(n) not in self.lose]
            return {"success": True, "coin_records": [self._rec(s) for s in found if s is not None]}
        if endpoint == "get_coin_records_by_parent_ids":
            return {"success": True, "coin_records": [self._rec(s) for p in body["parent_ids"] for s in self.sim.children(un(p))]}
        if endpoint == "get_coin_records_by_puzzle_hash":
            ids = self.sim.lookup_puzzle_hashes([un(body["puzzle_hash"])], False)
            states = [x if hasattr(x, "coin") else self.sim.coin_state(x) for x in ids]
            return {"success": True, "coin_records": [self._rec(s) for s in states if body["include_spent_coins"] or s.spent_height is None]}
        if endpoint == "get_coin_records_by_puzzle_hashes":
            ids = self.sim.lookup_puzzle_hashes([un(p) for p in body["puzzle_hashes"]], False)
            states = [x if hasattr(x, "coin") else self.sim.coin_state(x) for x in ids]
            return {"success": True, "coin_records": [self._rec(s) for s in states if body["include_spent_coins"] or s.spent_height is None]}
        if endpoint == "get_puzzle_and_solution":
            sp = self.sim.coin_spend(un(body["coin_id"]))
            return {"coin_solution": {"puzzle_reveal": sp.puzzle_reveal.hex(), "solution": sp.solution.hex()}}
        raise AssertionError(endpoint)

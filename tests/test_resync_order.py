"""One spend may list an action before the one whose slots it spends: the chain matches slot spends by message, not
by order. Reading it back must leave the slots that are really there, or the service never starts again."""

import unittest

try:
    from chia_wallet_sdk import Clvm

    from flpcr.chain.driver import HEIGHT_WINDOW, Puzzles
    from flpcr.chain.resync import resync
    from flpcr.chain.sim import SimWorld

    HAVE_CHAIN = True
except (ImportError, FileNotFoundError):  # pragma: no cover
    HAVE_CHAIN = False

from flpcr import EngineState, FixtureSource, HolderEvent, Kind, run_epoch

POOL, LP = b"\xb0" * 32, b"\x1b" * 32


def push_listed_backwards(w, builders, signers=()):
    """Builds each call on the slots the one before leaves, then puts them all in one spend, last first."""
    d, mark = w.d, w.d._mark()
    calls, seen = [], [(dict(d.claims), dict(d.delegations))]
    for build in builders:
        call = build()
        calls.append(call)
        prepared = d.prepare([call])
        parent, inner = d.coin.parent_coin_info, d.inner_puzzle(d.state).tree_hash()
        d.apply(prepared)
        for records in (d.claims, d.delegations):  # each slot will be made by today's coin, all in one spend
            for rec in records.values():
                if (rec.creator_parent, rec.creator_inner_ph) == (parent, inner):
                    rec.creator_parent, rec.creator_inner_ph = mark[1].parent_coin_info, inner_at(d, mark)
        seen.append((dict(d.claims), dict(d.delegations)))
    d._rewind(mark)
    check, d._check_collisions = d._check_collisions, lambda *a: None
    try:
        both = d.prepare(calls[::-1])
    finally:
        d._check_collisions = check
    slots = []
    for conditions, (claims, delegations) in zip(both.per_action, seen[:-1][::-1]):
        d.claims, d.delegations = claims, delegations
        spends, missing = d._slot_spends([conditions])
        assert not missing
        slots += spends
    d.claims, d.delegations = seen[0]
    spends = both.spends[:2] + slots  # the singleton, the reserve
    for m in both.messages:
        spends += w.send(m.sender, m.message, m.mode)
    if both.fee:
        spends += w.fee_spend(both.fee)
    w.sim.spend_coins(spends, [x.sk for x in signers])
    return seen[-1]


def inner_at(d, mark):
    return d.inner_puzzle(mark[0], mark[3].parent_coin_info).tree_hash()


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestListedBackwards(unittest.TestCase):
    GRACE = None

    def setUp(self):
        w = self.w = SimWorld(reclaim_grace=self.GRACE)
        w.advance_to(w.h + 3)
        self.people = [w.bls() for _ in range(3)]

    def reads_back(self, claims, delegations):
        got = resync(self.w.sim, Puzzles(Clvm()), self.w.launcher_id).distributor
        plain = lambda records: {k: r.value(k) for k, r in records.items()}  # noqa: E731
        self.assertEqual((plain(got.claims), plain(got.delegations)), (plain(claims), plain(delegations)))
        w = self.w
        w.d = got  # and it can be built on
        w.clvm = got.clvm

    def test_first_claims(self):
        w = self.w
        src = FixtureSource(lp_assets={POOL: LP}, events={LP: [HolderEvent(0, x.puzzle_hash, 1 + i) for i, x in enumerate(self.people)]})
        start = w.h + HEIGHT_WINDOW + 2
        camp = w.campaign("creator", 1_000_000, start, start + 40, Kind.LP_HOLD, POOL, claim_window=160)
        w.create(camp, "creator")
        w.advance_to(camp.end + 1)
        _, root = run_epoch(EngineState(w.launcher_id, height=start), [camp], src, camp.end)
        w.post(root)
        w.advance_to(w.h + HEIGHT_WINDOW + w.cfg.dispute_blocks)
        rows = [root.claim_for(camp.id, x.puzzle_hash) for x in self.people]
        h = w.h
        left = push_listed_backwards(w, [lambda c=c: w.d.claim(h, camp.id, c.puzzle_hash, c.cumulative, c.proof) for c in rows],
                                     self.people)
        self.assertEqual([w.balance(c.puzzle_hash) for c in rows], [c.cumulative + 1 for c in rows])  # each wallet had 1 mojo
        self.reads_back(*left)

    def test_grants(self):
        w = self.w
        h = w.h
        left = push_listed_backwards(w, [lambda x=x: w.d.delegate(h, x.puzzle_hash, b"\x42" * 32, 1) for x in self.people],
                                     self.people)
        self.reads_back(*left)

    def test_one_grant_changed_twice(self):
        w, (who, *_) = self.w, self.people
        h = w.h
        grant = lambda on: lambda: w.d.delegate(h, who.puzzle_hash, b"\x42" * 32, on)  # noqa: E731
        try:
            left = push_listed_backwards(w, [grant(1), grant(0), grant(1)], [who])
        except ValueError as e:  # the chain itself refuses it: nothing to read back
            self.skipTest(str(e))
        self.reads_back(*left)

    def test_a_standing_grant_taken_back_and_given_again(self):
        """On again, but a grant counts its uses, so it is never the record the spend began with."""
        w, (who, *_) = self.w, self.people
        h = w.h
        grant = lambda on: lambda: w.d.delegate(h, who.puzzle_hash, b"\x42" * 32, on)  # noqa: E731
        push_listed_backwards(w, [grant(1)], [who])
        w.d = resync(w.sim, Puzzles(Clvm()), w.launcher_id).distributor
        w.clvm = w.d.clvm
        self.reads_back(*push_listed_backwards(w, [grant(0), grant(1)], [who]))


class TestListedBackwardsV2(TestListedBackwards):
    GRACE = 200


if __name__ == "__main__":
    unittest.main()

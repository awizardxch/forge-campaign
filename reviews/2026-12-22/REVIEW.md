# Puzzle revision 2: independent review, 2026-12-22

Reviewer: Claude Fable 5.2, a model pass and not an external audit. It read the puzzles without the author's
conclusions and ran the compiled puzzles on the simulator. Each finding was reproduced before it was fixed.

**Result:** no way was found for any party to take funds, or to shorten the holders' claim window, beyond the collusion
the trust model already accepts. Three low findings, all fixed in `contracts/puzzles/flpcr_v2/`.

| Id | Severity | Finding | Fix | Test (`tests/test_late_final_root.py`) |
|:--|:--|:--|:--|:--|
| F-1 | Low | An operator could post roots that never reach a campaign's end, each raising its total by a mojo, and hold the creator's leftovers for good | `post_root`: from `end + claim_window` on, a root must reach the campaign's end | `test_a_root_short_of_the_end_restarts_the_window_only_until_the_window_passes`, `test_at_the_windows_end_a_root_must_reach_the_campaigns_end` |
| F-2 | Low | A root that only closes a campaign repeats the tree before it, so a bond launcher that was funded and never spent could dispute the later root and lose its bond | `dispute`: the launcher names the root by id and value | `test_a_stranded_launcher_cannot_dispute_a_later_root_with_the_same_tree` |
| F-3 | Low | `init` accepted a zero minimum campaign length; a campaign of no length would stop every root that reached its end | `init`: `min_campaign_length > 0` and `dispute_blocks > 0` | `test_init_refuses_a_config_that_could_stop_every_root` |

Two notes need no puzzle change. Past the grace, the guardian and the creator together can veto a late final root and
reclaim; the design accepts that. `reclaim_from` is null while a dispute is open, which the site must accept.

**Found sound:** the late-final-root attack; the reclaim rule under 400 random hostile schedules, checked against an
oracle written from the goal; posting with ended, new, empty and reclaimed campaigns, vetoes, disputes and rotations;
understated heights; malformed totals and atoms; mixing the two revisions; cost with 32 campaigns.

**After the fixes** the same random schedules, with F-1's rule added to the oracle, agreed again over another 400 seeds.

## Second pass: the fixes

The same reviewer then read the three fixes and `service/adopt.py`. Verdict: the fixes hold, nothing they break was
found, ready for testnet. Its probes include another 400 random schedules, the service's own choice of root end when it
runs late, and 3,000 random adopted roots. Four notes, none needing a puzzle change:

- **R-1:** a bond launcher that was funded and never spent still fits a root posted again after a veto under the same id
  with the same tree. The driver ties the funding to the dispute, so it cannot be left behind.
- **R-2:** F-1's deadline has the usual 31 blocks of slack, because the height a spend names may trail the tip.
- **R-3:** an operator whose `root_margin` is longer than a campaign's claim window is refused until the margin passes
  the campaign's end. The router's 7-day minimum window rules this out for any sensible margin.
- **R-4:** a holder left out of an adopted root may never be paid the fraction of a mojo they were owed. The CHIP says so.

**Not covered:** the site, the live service end to end, reorgs, mempool replacement and fees, and CAT rewards in the
reviewer's own probes (this repository's tests run both).

## Third pass: the combined build

Reviewer: Claude Fable 5.2 again, a model pass and not an external audit. It read what was added to revision 2 the same
day: `refund_stray` and `sweep_stray`, the helpers made `inline`, and the service's joint roots, cost-based post fees,
refunds and revision list.

**Result for the puzzles:** nothing found, no change made. No way was found to take, freeze or fork the reserve, a bond
coin, slots or another distributor's coins. The leaves' hashes in `contracts/pins.json` (`leaves_v2`) are the ones reviewed.

- **Stray leaves:** 300,000 hostile inputs against an independent model of the two leaves, about 17,400 of them
  accepted and every one agreeing; the current, next and first reserve as targets; two generations in one bundle.
- **Inlining:** a rebuild without it reproduced the ten earlier hashes byte for byte. 1,761,994 runs of recorded and
  mutated spends on both builds, 307,293 accepted, with no difference in output or refusal.

**The service:** five findings, none of which puts funds at risk.

| Id | Severity | Finding | Outcome | Test |
|:--|:--|:--|:--|:--|
| M-1 | Medium | A refund through the service could never land on a live distributor: the leaf and the operator's coin each reserved `delegate_fee` | Fixed: the operator's coin asserts only what the leaves do not | `test_stray_service.py`, now run with mainnet's fee |
| M-2 | Medium | Sixteen junk launchers hinted for the host could fill every discovery pass and hide later launches after a restart (older than this build) | Fixed: unspent or unreadable ones are refused and retried ever less often; any other failure waits behind launchers not yet tried | `test_discovery_crowded.py` |
| L-1 | Low | A root post still needed an operator coin above the old 0.002 XCH floor | Fixed: any coin that covers the real fee will do | `test_joint_roots.py`, `test_an_operator_coin_under_the_old_floor_is_enough` |
| L-2 | Low | One stray test passed for a weaker reason than its name, and the first reserve was untested | Fixed | `test_strays.py`, `test_stray_review.py` |
| L-3 | Low | The refund route has no check of its own, and the stray listing could be made slow with dust | Accepted: only the compose network reaches the route, and the leaf is open to anyone on chain. The listing now reads the 50 largest, at most every two minutes | `test_stray_service.py` |

Three notes. A refund moves the singleton, so like a delegation it makes a signed veto stale (FLPCR-12, accepted). A
sweep's signature does not go stale, but its distributor spend does, so the router builds that at execution. Both stray
leaves work before `init`, when the reserve is always empty.

**Not covered:** the site and router, Caddy, a real node's mempool, reorgs and hint order, and the Rue compiler itself.
The fixes for M-1, M-2 and L-1 were checked by this repository's tests, which fail on the code before them, and not by the reviewer.

"""Joint root posts: the roots several distributors have due at once, posted in ONE bundle.

A host runs one distributor per reward asset, and they post on the same clock, so their roots fall due
together (Forge issue 741). Together they need one operator coin, one signature and one fee instead of
one each. The chain takes the whole bundle or none of it, and anyone may spend any distributor (a claim,
a delegation), so one other spend refuses all of them. That is why this only ever adds to separate
posting: whatever does not land here is left untouched, the same pass posts it alone, and joint posting
then stays off for `COOL_OFF_SECONDS`, so nobody can delay roots by getting in the way again and again.
"""

from __future__ import annotations

import time
import traceback
from contextlib import ExitStack
from typing import Dict, List, Sequence

from ..chain.node_reader import NodeTrails

MAX_ROOTS = 12  # in one bundle: about 1.7B cost with 12 campaigns each, of the 5.5B a mempool takes
COOL_OFF_SECONDS = 3600


class JointRoots:
    def __init__(self) -> None:
        self.off_until = 0.0

    def post(self, services: Sequence, wait: float = 600, poll: float = 15, log=print) -> Dict[bytes, dict]:
        """Post together what is due on `services` (hosted CampaignServices). Returns {launcher id: the
        posted entry}; empty when fewer than two are due, or when the bundle did not land."""
        if time.time() < self.off_until or len(services) < 2:
            return {}
        with ExitStack() as stack:
            plans: List[tuple] = []
            # Launcher-id order, as joint claims take the same locks: no two holders can deadlock.
            for svc in sorted(services, key=lambda s: s.launcher_id):
                if len(plans) >= MAX_ROOTS or not svc.operators or svc.post_height() is None:
                    continue
                if not svc.write_lock.acquire(blocking=False):  # a claim or create is on it: it posts alone
                    continue
                try:
                    plan = svc.plan_post()
                except NodeTrails as e:
                    log(f"{svc.launcher_id.hex()[:12]}…: root not posted: {e}")
                    plan = None
                except Exception:  # noqa: BLE001 -- one distributor's fault never holds the others' roots
                    traceback.print_exc()
                    plan = None
                if plan is None or (plans and plan.op.puzzle_hash != plans[0][1].op.puzzle_hash):
                    svc.write_lock.release()
                    continue
                stack.callback(svc.write_lock.release)
                plans.append((svc, plan))
            if len(plans) < 2:
                return {}
            first = plans[0][0]
            try:
                spends, signature, fee = first.fund_posts([p for _, p in plans])
                through = {"peers": True} if any(p.peers for _, p in plans) else {}
                first.chain.push(spends, signature, **through)
                for i, (svc, plan) in enumerate(plans):
                    successor = svc.d.successor_coin(plan.prepared).coin_id()
                    if i == 0:  # one bundle: this keeps it in the mempool, the others land in the same block
                        first._wait_pushed(spends, signature, successor, wait, poll, **through)
                    else:
                        svc._wait(successor, max(poll * 4, 60) if poll else 5, poll, **through)
            except Exception as e:  # noqa: BLE001 -- refused, dropped or beaten to a coin: each posts alone
                self.off_until = time.time() + COOL_OFF_SECONDS
                log(f"joint root post of {len(plans)} did not land ({type(e).__name__}: {e}); posting separately")
                for svc, _ in plans:
                    try:
                        svc.boot()  # it may have landed after all: read the chain, not the plan
                    except Exception:  # noqa: BLE001 -- its own pass boots it again
                        traceback.print_exc()
                return {}
            share = fee // len(plans)
            return {svc.launcher_id: svc.record_post(plan, share, joint=len(plans)) for svc, plan in plans}

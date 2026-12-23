"""Write a CAT's holder list, registry/holder_lists/<asset id>.json, which a first read starts from.

    python scripts/holder_list.py ASSET_ID [--network mainnet] [--start COIN_ID] [--work DIR]

Reads the CAT's whole history once (minutes, up to about 20 for a busy CAT; cut short, it carries on),
then proves the list the way a host will before writing it. `--start`: any coin of the CAT, or the one
that issued it. The list holds puzzle hashes only, and a host trusts nothing in it (`CatCrawl.from_list`).
"""

import argparse
import json
import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from flpcr.cat_crawl import CatCrawl, find_issuance  # noqa: E402
from flpcr.holders import LISTS  # noqa: E402
from flpcr.lp_crawl import node_rpc  # noqa: E402

NODES = {"mainnet": "https://api.coinset.org", "testnet11": "https://testnet11.api.coinset.org"}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("asset", type=bytes.fromhex)
    ap.add_argument("--network", choices=sorted(NODES), default="mainnet")
    ap.add_argument("--start", type=bytes.fromhex)
    ap.add_argument("--work", type=pathlib.Path, default=ROOT / "holders-lists")
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()
    rpc = node_rpc(NODES[a.network])
    a.work.mkdir(parents=True, exist_ok=True)
    kept, saved = a.work / f"cat-{a.asset.hex()}.json", [time.monotonic()]
    crawl = (CatCrawl.from_json(json.loads(kept.read_text())) if kept.exists()
             else CatCrawl(a.asset, find_issuance(rpc, a.asset, a.start)))

    def progress(c, every=30.0):
        if time.monotonic() - saved[0] >= every:
            kept.write_text(json.dumps(c.to_json()))
            saved[0] = time.monotonic()
            print(f"{len(c.coins):,} coins, {len(c.expanded):,} spends read", flush=True)

    limit = int(rpc("get_blockchain_state", {})["blockchain_state"]["peak"]["height"]) - 32
    crawl.update(rpc, limit, a.workers, progress=progress)
    progress(crawl, 0)
    data, began = crawl.to_list(), time.monotonic()
    if CatCrawl.from_list(rpc, data, a.workers).balances() != crawl.balances():
        raise SystemExit("the list and the history disagree")
    LISTS.mkdir(parents=True, exist_ok=True)
    (LISTS / f"{a.asset.hex()}.json").write_text(json.dumps(data, indent=0) + "\n", newline="\n")
    print(f"{len(data['puzzle_hashes']):,} puzzle hashes at block {data['height']}; the list alone was proven in {time.monotonic() - began:.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""The site's mainnet build pin (chia-cfmm src/lib/campaigns/pins.ts) against the service's template
(owner, 2026-11-25: mainnet hosting in template mode). The site rebuilds a launch's eve coin from
its pin and refuses a quote whose message goes elsewhere, so every Config number it holds must be
distributor.Config's production default, and its guardian the treasury multisig the host's
compose.yaml names. Skipped where the site is not beside this package (the public slice)."""

import json
import pathlib
import re
import unittest

from flpcr.distributor import DEFAULT_DELEGATE_FEE, DEFAULT_DISPUTE_BOND, Config
from flpcr.model import BLOCKS_PER_DAY, DEFAULT_FEE_BPS

ROOT = pathlib.Path(__file__).resolve().parent.parent
PINS = ROOT.parent / "chia-cfmm" / "src" / "lib" / "campaigns" / "pins.ts"
COMPOSE = ROOT.parent / "chia-cfmm" / "deploy" / "hetzner" / "compose.yaml"
TREASURY = "xch1pvp8x6qcdm20tnc2uml9tu8edga2svvfj9gjc7x64207h2xxh8ys0s53j8"


@unittest.skipUnless(PINS.exists() and COMPOSE.exists(), "the site is not beside this package")
class TestMainnetPin(unittest.TestCase):
    def setUp(self):
        self.ts = PINS.read_text(encoding="utf-8")

    def config(self) -> dict:
        body = re.search(r"export const MAINNET_CONFIG = \{(.*?)\} as const;", self.ts, re.S).group(1)
        return {k: int(v.replace("_", "")) for k, v in re.findall(r"(\w+):\s*([\d_]+)", body)}

    def test_the_site_holds_the_production_config(self):
        d = Config(bytes(32), bytes(32), bytes(32), bytes(32), bytes(32), bytes(32))
        want = {"fee_bps": DEFAULT_FEE_BPS, "dispute_blocks": d.dispute_blocks, "rotate_delay": d.rotate_delay,
                "delegate_fee": DEFAULT_DELEGATE_FEE, "min_campaign_length": d.min_campaign_length,
                "max_campaign_length": d.max_campaign_length, "max_campaigns": d.max_campaigns,
                "dispute_bond": DEFAULT_DISPUTE_BOND}
        # What mainnet's template sets over the defaults (a 1-hour window, a bond of about $100).
        from flpcr.build_pin import MAINNET_TEMPLATE
        want.update(MAINNET_TEMPLATE)
        self.assertEqual(self.config(), want)
        self.assertEqual(d.rotate_delay, BLOCKS_PER_DAY)

    def test_the_guardian_is_the_treasury_on_both_sides(self):
        from flpcr.networks import decode
        ph = re.search(r"MAINNET_GUARDIAN_PH = '([0-9a-f]{64})'", self.ts).group(1)
        self.assertEqual(ph, decode(TREASURY, "mainnet").hex())
        self.assertIn(f"FLPCR_GUARDIAN_ADDRESS: ${{FLPCR_MAINNET_GUARDIAN_ADDRESS:-{TREASURY}}}",
                      COMPOSE.read_text(encoding="utf-8"))

    def test_mainnet_hosts_the_owners_creation_rules(self):
        """Owner, 2026-12-28: LP and NFT campaigns for wizard NFT holders and the admin and dev wallets, CAT for
        those two alone; 2026-12-23: a 2-day claim window, 30 days' reclaim grace, on a commit that knows these settings."""
        from flpcr.build_pin import RECLAIM_GRACE
        from flpcr.model import Kind
        from flpcr.service.main import rules_from_env
        text = COMPOSE.read_text(encoding="utf-8").replace("\r\n", "\n")
        host = re.search(r"\n  flpcr-mainnet:\n(.*?)\n  \S", text, re.S).group(1)
        value = lambda name: re.search(rf"^      {name}: (.*)$", host, re.M).group(1).strip("'\"")  # noqa: E731
        rules = rules_from_env(value("FLPCR_ROUTER_RULES"))
        self.assertEqual(rules.kinds, {Kind.LP_HOLD, Kind.NFT_HOLD, Kind.CAT_HOLD})
        self.assertEqual(rules.restricted_kinds, {Kind.CAT_HOLD})
        self.assertEqual(rules.min_claim_window, 2 * BLOCKS_PER_DAY)
        self.assertFalse(rules.short_claim_divisor, "a shorter claim window is for testnet")
        self.assertEqual(value("FLPCR_CREATE_ROLES_ONLY"), "1")
        self.assertEqual(int(value("FLPCR_RECLAIM_GRACE")), RECLAIM_GRACE)
        site = re.search(r"RECLAIM_GRACE: .*?mainnet: ([\d_]+)", self.ts).group(1)
        self.assertEqual(int(site.replace("_", "")), RECLAIM_GRACE)
        # Before this commit the service ignores restricted_kinds, and everyone admitted could create all three.
        self.assertNotIn("9a3184da9bf58c4c64b62f0bf11ce8cdec184785", host)

    def test_the_site_checks_against_this_builds_vectors(self):
        for ours, theirs in (("vectors.json", "flpcr-vectors.json"), ("vectors_v2.json", "flpcr-vectors-v2.json"),
                             ("vectors_v3.json", "flpcr-vectors-v3.json")):
            site = PINS.parent / "fixtures" / theirs
            self.assertEqual(json.loads(site.read_text(encoding="utf-8")),
                             json.loads((ROOT / "fixtures" / ours).read_text(encoding="utf-8")), theirs)

    def test_host_keys_are_puzzle_hashes_or_unset(self):
        for name in ("MAINNET_ROUTER_PH", "MAINNET_OPERATOR_PH"):
            value = re.search(rf"export const {name} = '([0-9a-f]*)';", self.ts).group(1)
            self.assertIn(len(value), (0, 64), name)


if __name__ == "__main__":
    unittest.main()

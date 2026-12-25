"""The watcher on the simulator: it replays the pending root from chain and the
service's Source, says MATCH, MISMATCH (with the diff) or UNVERIFIABLE, and
prepares (never signs) the dispute, veto or resolve its role may send."""

import contextlib
import dataclasses
import http.server
import io
import json
import tempfile
import pathlib
import threading
import types
import unittest
from unittest import mock

try:
    from chia_wallet_sdk import SecretKey

    from flpcr.chain.driver import HEIGHT_WINDOW
    from flpcr.chain.node_reader import NodeTrails
    from flpcr.chain.sim import SimWorld
    from flpcr.manifest import manifest_hash
    from flpcr.service.chain import SimChain
    from flpcr.service.core import CampaignService, OperatorKey
    from flpcr.service import watcher as watcher_module
    from flpcr.service.watcher import (MATCH, MISMATCH, NO_PENDING, UNCHECKED, UNCHECKED_AFTER, UNVERIFIABLE, AlertSink, Watcher,
                                       manifest_lookup, publish_manifest)

    HAVE_CHAIN = True
except (ImportError, FileNotFoundError):  # pragma: no cover
    HAVE_CHAIN = False

from flpcr import EngineState, FixtureSource, HolderEvent, Kind, run_epoch

POOL, LP = b"\xb0" * 32, b"\x1b" * 32


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class WatcherTest(unittest.TestCase):
    def setUp(self):
        w = self.w = SimWorld()
        w.advance_to(w.h + 3)
        self.alice, self.bob, self.op = w.keys.ph("alice"), w.keys.ph("bob"), w.keys.ph("engine")
        self.src = FixtureSource(lp_assets={POOL: LP}, events={LP: [HolderEvent(0, self.alice, 3), HolderEvent(0, self.bob, 1)]})
        start = w.h + HEIGHT_WINDOW + 2
        self.c = w.campaign("creator", 1_000_000, start, start + 40, Kind.LP_HOLD, POOL, claim_window=160)
        w.create(self.c, "creator")
        w.advance_to(self.c.start + 21)
        self.end = self.c.start + 20
        _, self.honest = run_epoch(self.fresh(), [self.c], self.src, self.end)
        # The operator's forgery: its own address holds a share it never held, so it is paid
        # from alice's and bob's emission. The totals stay inside the schedule.
        forged = FixtureSource(lp_assets={POOL: LP}, events={LP: self.src.events[LP] + [HolderEvent(0, self.op, 4)]})
        _, self.inflated = run_epoch(self.fresh(), [self.c], forged, self.end)
        self.manifests = pathlib.Path(tempfile.mkdtemp())

    def fresh(self):
        return EngineState(self.w.launcher_id, height=self.c.start)

    def post(self, root, with_manifest=False, publish=True):
        mh = manifest_hash(root) if with_manifest else bytes(32)
        if with_manifest and publish:
            publish_manifest(self.manifests, root)
        w = self.w
        w.push([w.d.post_root(w.h, root.root_id, root.start, root.end, root.root, sorted(root.totals.items()),
                              manifest_hash=mh)])

    def watcher(self, role="observer", **kw):
        if role == "disputer":
            kw.setdefault("disputer_ph", self.w.keys.ph("disputer"))
        kw.setdefault("manifests", manifest_lookup(str(self.manifests)))
        # One allocator: the test's driver applies the Prepared the watcher built.
        kw.setdefault("puzzles_factory", lambda: self.w.puzzles)
        return Watcher(SimChain(self.w.sim), self.w.launcher_id, kw.pop("source_for", lambda cs: self.src), role=role, **kw)

    def push_remedy(self, remedy):
        """Sign and push what the watcher prepared, as the role's wallet would."""
        w, p = self.w, remedy.prepared
        spends = list(p.spends)
        for m in p.messages:
            spends.extend(w.send(m.sender, m.message, m.mode))
        for ph, amount, memo in p.creations:
            spends.extend(w.create_from(remedy.disputer_coin, ph, amount, memo, p.concurrent))
        w.sim.spend_coins(spends, [])
        w.d.apply(p)


class TestVerdicts(WatcherTest):
    def test_nothing_pending(self):
        self.assertEqual(self.watcher().check().status, NO_PENDING)

    def test_an_honest_root_matches(self):
        self.post(self.honest)
        r = self.watcher("guardian").check()
        self.assertEqual(r.status, MATCH, r.to_json())
        self.assertEqual(r.diff, [])
        self.assertIsNone(r.remedy)  # nothing to veto
        self.assertEqual(r.blocks_remaining, r.activates_at - self.w.h)
        self.assertFalse(r.should_alert)

    def test_an_honest_root_with_its_manifest_matches(self):
        self.post(self.honest, with_manifest=True)
        r = self.watcher("disputer").check()
        self.assertEqual(r.status, MATCH, r.to_json())
        self.assertEqual(r.holders, [])
        self.assertIsNone(r.remedy)

    def test_a_committed_manifest_nobody_published_is_unverifiable(self):
        self.post(self.honest, with_manifest=True, publish=False)
        r = self.watcher("disputer").check()
        self.assertEqual(r.status, UNVERIFIABLE)
        self.assertTrue(any("not published" in x for x in r.reasons))
        self.assertIsNone(r.remedy)  # never act on what was not checked
        self.assertTrue(r.should_alert)

    def test_no_manifest_when_one_is_required_is_unverifiable(self):
        self.post(self.honest)
        r = self.watcher(require_manifest=True).check()
        self.assertEqual(r.status, UNVERIFIABLE)

    def test_a_source_that_fails_is_unverifiable(self):
        self.post(self.honest)

        def broken(cs):
            raise ConnectionError("node unreachable")
        r = self.watcher("guardian", source_for=broken).check()
        self.assertEqual(r.status, UNVERIFIABLE)
        self.assertIn("node unreachable", r.reasons[0])
        self.assertIsNone(r.remedy)

    def test_a_forged_manifest_names_the_holders(self):
        self.post(self.inflated, with_manifest=True)
        r = self.watcher().check()
        self.assertEqual(r.status, MISMATCH)
        fields = {d["field"] for d in r.diff}
        self.assertIn("root", fields)
        self.assertIn("manifest_hash", fields)
        by = {h["puzzle_hash"]: h for h in r.holders}
        self.assertIsNone(by[self.op.hex()]["expected"])  # paid, never held
        self.assertGreater(by[self.op.hex()]["posted"], 0)
        self.assertLess(by[self.alice.hex()]["posted"], by[self.alice.hex()]["expected"])
        alert = r.alert()
        json.dumps(alert)  # webhook-ready
        self.assertEqual(alert["status"], MISMATCH)

    def test_a_tampered_published_file_is_caught(self):
        self.post(self.honest, with_manifest=True)
        path = self.manifests / f"{manifest_hash(self.honest).hex()}.json"
        data = json.loads(path.read_text())
        data["claims"][0]["cumulative"] += 1
        path.write_text(json.dumps(data))
        r = self.watcher().check()
        self.assertEqual(r.status, MISMATCH)
        self.assertIn("manifest.file_hash", {d["field"] for d in r.diff})


class TestRemedies(WatcherTest):
    def test_a_disputer_watcher_disputes_and_the_root_does_not_activate(self):
        w = self.w
        self.post(self.inflated)
        bond = w.cfg.dispute_bond
        w.sim.new_coin(w.keys.ph("disputer"), bond + 1)
        r = self.watcher("disputer").check()
        self.assertEqual(r.status, MISMATCH)
        self.assertIn("root", {d["field"] for d in r.diff})
        self.assertIsNone(r.holders)  # no manifest: the posted leaves are unknown
        self.assertEqual(r.remedy.action, "dispute")
        self.assertEqual(r.remedy.prepared.creations, [(w.d.bond_launcher_ph(w.keys.ph("disputer"), w.d.pending_root()), bond, w.launcher_id)])
        self.assertEqual(r.remedy.to_json()["creations"][0]["from_coin"], r.remedy.disputer_coin.coin_id().hex())
        self.assertGreater(r.blocks_remaining, 0)
        self.push_remedy(r.remedy)
        st = w.state()
        self.assertEqual(st.dispute.root_id, 1)
        w.advance_to(st.pending.activates_at + 2)
        again = self.watcher("disputer").check()
        self.assertIsNotNone(again.dispute)
        self.assertIsNone(again.remedy)  # already disputed: the guardian settles it
        # The guardian's watcher resolves it upheld: the root is revoked, the bond refunded.
        before = w.xch_balance("disputer")
        g = self.watcher("guardian").check()
        self.assertEqual((g.remedy.action, g.remedy.upheld), ("resolve", 1))
        self.push_remedy(g.remedy)
        st = w.state()
        self.assertIsNone(st.pending)
        self.assertIsNone(st.active)  # never activated
        self.assertEqual(w.xch_balance("disputer"), before + bond)

    def test_the_guardian_rejects_a_dispute_on_an_honest_root(self):
        w = self.w
        self.post(self.honest)
        w.dispute(1)
        g = self.watcher("guardian").check()
        self.assertEqual(g.status, MATCH)
        self.assertEqual((g.remedy.action, g.remedy.upheld), ("resolve", 0))
        self.push_remedy(g.remedy)
        self.assertIsNone(w.state().dispute)
        self.assertIsNotNone(w.state().pending)

    def test_the_guardian_vetoes(self):
        w = self.w
        self.post(self.inflated)
        r = self.watcher("guardian").check()
        self.assertEqual(r.remedy.action, "veto")
        self.assertEqual([m.sender for m in r.remedy.prepared.messages], [w.cfg.guardian_ph])
        self.push_remedy(r.remedy)
        self.assertIsNone(w.state().pending)
        # The operator reposts the honest root under the same id, and it replays.
        self.post(self.honest)
        self.assertEqual(self.watcher("guardian").check().status, MATCH)

    def test_too_late_prepares_nothing(self):
        w = self.w
        self.post(self.inflated)
        w.advance_to(w.state().pending.activates_at + 1)
        r = self.watcher("guardian").check()
        self.assertEqual(r.status, MISMATCH)
        self.assertLessEqual(r.blocks_remaining, 0)
        self.assertIsNone(r.remedy.prepared)
        self.assertIn("too late", r.remedy.refused)

    def test_an_unfunded_disputer_is_told_to_fund(self):
        self.post(self.inflated)
        r = self.watcher("disputer").check()
        self.assertIsNone(r.remedy.prepared)
        self.assertIn("fund it", r.remedy.refused)

    def test_alerts_once(self):
        self.post(self.inflated)
        sent = []
        sink = AlertSink(out=types.SimpleNamespace(write=sent.append, flush=lambda: None))
        watcher = self.watcher()
        self.assertTrue(sink(watcher.check()))
        self.assertFalse(sink(watcher.check()))


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestDelivery(WatcherTest):
    """Alerts as a webhook gets them, over real HTTP. Discord takes only its own message format."""

    def setUp(self):
        super().setUp()
        self.got, self.status = [], 204
        case = self

        class Hook(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                case.got.append(body)
                self.send_response(case.status)
                self.end_headers()

            def log_message(self, *a):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Hook)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}/api/webhooks/1/secret-token"
        self.lines = []
        self.out = types.SimpleNamespace(write=self.lines.append, flush=lambda: None)

    def discord(self):
        return mock.patch.object(watcher_module, "DISCORD_HOSTS", ("127.0.0.1",))

    def test_a_wrong_root_reaches_discord_as_a_message(self):
        self.post(self.inflated)
        report = self.watcher().check()
        with self.discord():
            self.assertTrue(AlertSink(self.url, out=self.out)(report))
        [body] = self.got
        self.assertEqual(set(body), {"content", "allowed_mentions"})
        self.assertEqual(body["allowed_mentions"], {"parse": []})
        text = body["content"]
        for part in ("WRONG", report.launcher_id, f"({report.blocks_remaining} blocks)", "Reward guardian tab", "propose a veto"):
            self.assertIn(part, text)
        self.assertLessEqual(len(text), 2000)

    def test_a_window_that_closed_is_not_said_to_be_open(self):
        self.post(self.inflated)
        self.w.advance_to(self.w.state().pending.activates_at + 1)
        text = watcher_module.discord_message(self.watcher().check().alert())["content"]
        self.assertIn("can no longer be vetoed", text)
        self.assertNotIn("propose a veto", text)

    def test_a_long_alert_is_cut_to_what_discord_takes(self):
        text = watcher_module.discord_message({"status": UNVERIFIABLE, "text": "x", "reasons": ["y" * 5000]})["content"]
        self.assertEqual(len(text), 2000)

    def test_other_webhooks_get_the_whole_report(self):
        self.post(self.inflated)
        report = self.watcher().check()
        AlertSink(self.url, out=self.out)(report)
        self.assertEqual(self.got, [json.loads(json.dumps(report.alert()))])
        self.assertTrue(watcher_module.is_discord("https://discord.com/api/webhooks/1/t"))
        for other in ("https://discord.com/api/webhooks/1/t/slack", "https://discord.com.evil.example/api/webhooks/1/t"):
            self.assertFalse(watcher_module.is_discord(other), other)

    def test_a_refused_alert_is_sent_again_and_never_prints_the_address(self):
        self.post(self.inflated)
        report = self.watcher().check()
        sink = AlertSink(self.url, out=self.out)
        self.status = 500
        sink(report)
        self.status = 204
        self.assertTrue(sink(report))
        self.assertEqual(len(self.got), 2)
        AlertSink("secret-token", out=self.out)(report)  # not an address: the error quotes it
        self.assertIn("HTTP 500", "".join(self.lines))
        self.assertNotIn("secret-token", "".join(self.lines))

    def test_the_same_trouble_on_two_distributors_is_two_alerts(self):
        one = watcher_module.Report(UNVERIFIABLE, "mainnet", "aa" * 32, 1, "observer", root_id=3)
        sink = AlertSink(out=self.out)
        self.assertTrue(sink(one))
        self.assertTrue(sink(dataclasses.replace(one, launcher_id="bb" * 32)))

    def test_the_test_alert(self):
        with self.discord(), contextlib.redirect_stdout(io.StringIO()) as printed:
            self.assertEqual(watcher_module.main(["--test-alert", "--webhook", self.url]), 0)
            self.status = 404
            self.assertEqual(watcher_module.main(["--test-alert", "--webhook", self.url]), 2)
        self.assertIn("Nothing is wrong", self.got[0]["content"])
        self.assertNotIn("secret-token", printed.getvalue())

    def test_one_that_cannot_be_checked_does_not_hide_the_others(self):
        from flpcr.chain.node_reader import NodeTrails
        from flpcr.service.main import watch_all

        def host(check):
            return types.SimpleNamespace(launcher_id=b"\xab" * 32, check=check)
        seen = []
        hosted = [host(mock.Mock(side_effect=KeyError("pool"))), host(mock.Mock(side_effect=NodeTrails("behind"))),
                  host(lambda: "wrong root")]
        with contextlib.redirect_stdout(io.StringIO()) as printed, contextlib.redirect_stderr(io.StringIO()):
            watch_all(hosted, seen.append)
        self.assertEqual(seen, ["wrong root"])
        self.assertIn("abababababab… not checked this pass: behind", printed.getvalue())


class TestUnchecked(WatcherTest):
    """A check that cannot finish has no verdict, and must not pass for one."""

    def setUp(self):
        super().setUp()
        self.now, self.behind = 1000.0, False
        self.x = self.watcher(source_for=self.source)
        self.x.clock = lambda: self.now

    def source(self, campaigns):
        if self.behind:
            raise NodeTrails("the holders are not read yet")
        return self.src

    def fail(self, error=NodeTrails):  # noqa: A003
        with self.assertRaises(error):
            self.x.check()

    def test_a_new_root_is_not_checked_yet_and_then_overdue(self):
        self.assertIsNone(self.x.last)
        self.assertEqual(self.x.check().status, NO_PENDING)
        peak = self.x.last.peak
        self.post(self.honest)
        self.behind = True
        self.now += 60
        self.fail()
        self.assertEqual((self.x.last.status, self.x.last.root_id), (UNCHECKED, 1))
        self.assertEqual(self.x.last.alert()["text"].split(";")[0], "root 1: not checked yet")
        self.now += UNCHECKED_AFTER - 61
        self.assertIsNone(self.x.overdue())
        self.now += 1
        late = self.x.overdue()
        self.assertEqual((late.status, late.root_id, late.checked_at_peak, late.should_alert), (UNCHECKED, 1, peak, True))
        self.assertEqual(late.blocks_remaining, late.activates_at - peak - 48)  # 900 s of blocks since that check
        text = watcher_module.discord_message(late.alert())["content"]
        for part in ("not being checked", "root 1", "15 minutes", "the holders are not read yet", "Nothing is known to be wrong"):
            self.assertIn(part, text)
        self.behind = False
        self.assertEqual(self.x.check().status, MATCH)
        self.assertIsNone(self.x.overdue())
        self.assertEqual(self.x.last.status, MATCH)

    def test_a_chain_that_cannot_be_read_is_overdue_too(self):
        self.post(self.honest)
        self.x.check()
        with mock.patch.object(self.x, "resynced", side_effect=NodeTrails("coin ab… was spent")):
            self.fail()
            self.assertEqual(self.x.last.status, MATCH)
            self.now += UNCHECKED_AFTER
            self.fail()
        late = self.x.last
        self.assertEqual((late.status, late.root_id), (UNCHECKED, None))
        self.assertIn("new roots are not being checked", late.alert()["text"])

    def test_a_root_with_its_verdict_is_not_reported_again(self):
        self.post(self.honest)
        self.x.check()
        self.behind = True
        for _ in range(3):
            self.now += UNCHECKED_AFTER - 1
            self.fail()
            self.assertIsNone(self.x.overdue())
            self.assertEqual(self.x.last.status, MATCH)

    def test_with_nothing_pending_a_failed_check_leaves_nothing_unseen(self):
        self.post(self.honest)
        self.x.check()
        self.w.advance_to(self.w.state().pending.activates_at + 1)
        self.w.claim(self.honest, self.c.id, "alice")  # the first spend after the window activates it
        self.assertIsNone(self.w.state().pending)
        self.behind = True
        self.now += UNCHECKED_AFTER
        self.fail()
        self.assertEqual(self.x.last.status, NO_PENDING)

    def test_a_check_that_never_returns_is_overdue(self):
        self.x.start()
        self.now += UNCHECKED_AFTER
        self.assertIn("no check has finished", self.x.overdue().reasons[0])
        self.x.start()
        self.assertIsNotNone(self.x.overdue())

    def test_another_errors_text_is_not_published(self):
        with mock.patch.object(self.x, "resynced", side_effect=ValueError("https://node/secret-key")):
            self.fail(ValueError)
        self.now += UNCHECKED_AFTER
        self.assertIn("ValueError", json.dumps(self.x.last.alert()))
        self.assertNotIn("secret-key", json.dumps(self.x.last.alert()))

    def test_one_alert_each_time_checks_stop(self):
        from flpcr.service.main import alert_overdue
        sent, lines = [], types.SimpleNamespace(write=lambda s: None, flush=lambda: None)
        sink = AlertSink(out=lines)
        broken = types.SimpleNamespace(start=mock.Mock(side_effect=KeyError("x")))

        def tick():
            with contextlib.redirect_stderr(io.StringIO()):
                alert_overdue([broken, self.x], lambda r: sent.append(sink(r)))
        tick()
        self.now += UNCHECKED_AFTER
        tick()
        self.now += 60
        tick()
        self.assertEqual(sent, [True, False])
        self.x.check()
        tick()
        self.w.advance_to(self.w.h + 1)
        self.x.check()
        self.now += UNCHECKED_AFTER
        tick()
        self.assertEqual(sent, [True, False, True])


@unittest.skipUnless(HAVE_CHAIN, "chia-wallet-sdk or compiled puzzles missing")
class TestServiceAfterAVeto(unittest.TestCase):
    def test_boot_skips_a_vetoed_root(self):
        """A vetoed root stays among the post_root spends; the service must not build on it."""
        sk = SecretKey.from_seed(bytes([7]) * 32).derive_synthetic()
        op = OperatorKey(sk)
        w = SimWorld(engine_ph=op.puzzle_hash)
        w.wallets[op.puzzle_hash] = types.SimpleNamespace(sk=sk, pk=sk.public_key(), puzzle_hash=op.puzzle_hash)
        w.sim.new_coin(op.puzzle_hash, 10**13)
        w.advance_to(w.h + 3)
        src = FixtureSource(lp_assets={POOL: LP}, events={LP: [HolderEvent(0, w.keys.ph("alice"), 1)]})
        start = w.h + HEIGHT_WINDOW + 2
        c = w.campaign("creator", 1_000_000, start, start + 40, Kind.LP_HOLD, POOL, claim_window=160)
        w.create(c, "creator")
        svc = CampaignService(SimChain(w.sim), w.launcher_id, "testnet11", lambda cs: src, operator=op, every=10)
        svc.boot()
        w.d = svc.d
        w.advance_to(c.start + 12)
        self.assertEqual(svc.operator_step(wait=5, poll=0)["root_id"], 1)
        w.veto(1)
        svc.boot()
        self.assertEqual(sorted(svc.s.roots), [])
        self.assertIsNone(svc.s.mismatch)
        w.d = svc.d
        self.assertEqual(svc.operator_step(wait=5, poll=0)["root_id"], 1)  # reposted under the same id


if __name__ == "__main__":
    unittest.main()

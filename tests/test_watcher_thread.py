"""The watcher checks while the fleet's pass waits, and what the two share stands that.

Owner, 2026-12-28: six reward roots came due close together on a full mempool, the pass waited for each
to confirm, and the checks that followed it were 15 minutes late: an alert for every distributor."""

import contextlib
import io
import tempfile
import threading
import types
import unittest
from unittest import mock

try:
    from chia_wallet_sdk import Coin

    import flpcr.service.main as service_main
    from flpcr.chain.node_reader import NodeReader
    from flpcr.live_source import LiveLpSource
    from flpcr.service.watcher import UNCHECKED, AlertSink, Report, discord_message

    HAVE = True
except (ImportError, FileNotFoundError):  # pragma: no cover
    HAVE = False

LAUNCHER = "77a01b02d2379f1a94187fdcb6f440b41cf7b644e74a12979211356d23c8bde2"
WAIT = 60  # seconds a thread is given to do what it should do at once: a failure waits this long, a pass does not


def ending(test, real):
    """`keep_doing`, quick, and its threads stop doing anything once `test` ends."""
    over = threading.Event()
    test.addCleanup(over.set)

    def keep(name, what, every):
        return real(name, lambda: threading.Event().wait() if over.is_set() else what(), 0.01)
    return keep


class Stop(BaseException):
    pass


@unittest.skipUnless(HAVE, "chia-wallet-sdk missing")
class TestChecksDoNotWaitForPosts(unittest.TestCase):
    def test_a_pass_stuck_on_a_post_does_not_hold_the_checks(self):
        posting, release, checks, after = threading.Event(), threading.Event(), threading.Semaphore(0), threading.Event()

        def check():
            if posting.is_set():
                checks.release()
            return "report"
        watcher = types.SimpleNamespace(
            launcher_id=bytes.fromhex(LAUNCHER), check=check, start=lambda: None, overdue=lambda: None)

        def step(**kw):
            if release.is_set():
                after.set()
                raise Stop()  # ends main()
            posting.set()
            release.wait(WAIT)
        fleet = types.SimpleNamespace(booted=True, hosted={}, discover=True, step=step)
        env = {"FLPCR_NETWORK": "mainnet", "FLPCR_LAUNCHER": LAUNCHER, "FLPCR_CACHE_DIR": tempfile.mkdtemp(),
               "FLPCR_WATCH": "1", "FLPCR_LOOP_SECONDS": "0", "PORT": "0"}

        def run():
            with contextlib.suppress(Stop):
                service_main.main()
        with mock.patch.dict("os.environ", env, clear=True), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(service_main, "live_source_factory", lambda *a, **k: (lambda cs: None)), \
                mock.patch.object(service_main, "Watcher", lambda *a, **k: watcher), \
                mock.patch.object(service_main, "Fleet", lambda *a, **k: fleet), \
                mock.patch.object(service_main, "AlertSink", lambda url: (lambda report: None)), \
                mock.patch.object(service_main, "keep_doing", ending(self, service_main.keep_doing)), \
                mock.patch.object(service_main, "serve", lambda *a, **k: types.SimpleNamespace(serve_forever=lambda: None)):
            main = threading.Thread(target=run, daemon=True)
            main.start()
            try:
                self.assertTrue(posting.wait(WAIT))
                for _ in range(3):
                    self.assertTrue(checks.acquire(timeout=WAIT / 4), "no check while a root waits for its block")
                self.assertFalse(after.is_set(), "the pass was still waiting")
            finally:
                release.set()
                main.join(WAIT)
        self.assertFalse(main.is_alive())

    def test_a_hung_check_still_raises_the_alarm(self):
        hung, alarmed, release = threading.Event(), threading.Event(), threading.Event()
        w = types.SimpleNamespace(launcher_id=b"\x01" * 32, check=lambda: (hung.set(), release.wait(WAIT)),
                                  start=lambda: None, overdue=lambda: "late" if hung.is_set() else None)
        with mock.patch.object(service_main, "keep_doing", ending(self, service_main.keep_doing)):
            service_main.start_watching(lambda: [w], lambda r: alarmed.set() if r == "late" else None, 30)
        try:
            self.assertTrue(alarmed.wait(WAIT))
        finally:
            release.set()

    def test_nothing_a_check_raises_ends_the_checks(self):
        """A panic in the chain library is a BaseException: it would end the thread, and the checks with it."""
        turns = threading.Semaphore(0)

        def what():
            turns.release()
            raise Stop("panicked")
        with contextlib.redirect_stderr(io.StringIO()):
            thread = ending(self, service_main.keep_doing)("t", what, 0.01)
            for _ in range(3):
                self.assertTrue(turns.acquire(timeout=WAIT))
            self.assertTrue(thread.is_alive() and thread.daemon)

    def test_checks_that_stop_everywhere_are_one_alert(self):
        """One stop used to be a message for every distributor: five at once, and more with each launch."""
        def late(i, left):
            return Report(UNCHECKED, "mainnet", bytes([i]).hex() * 32, 100, "observer", root_id=i, blocks_remaining=left,
                          checked_at_peak=90)
        sent = []
        sink = AlertSink("https://discord.com/api/webhooks/1/x", out=io.StringIO())
        watchers = [types.SimpleNamespace(start=lambda: None, overdue=lambda r=late(i, 200 - i): r) for i in range(1, 41)]
        with mock.patch("flpcr.service.watcher.post_webhook", lambda url, payload: sent.append(discord_message(payload)["content"])):
            service_main.alert_overdue(watchers, sink)
            service_main.alert_overdue(watchers, sink)  # said once
            self.assertEqual(len(sent), 1)
            service_main.alert_overdue(watchers + [types.SimpleNamespace(start=lambda: None, overdue=lambda: late(41, 9))], sink)
        self.assertIn("on 40 distributors", sent[0])
        self.assertIn("activates in 160 blocks", sent[0])  # the one with the least time left
        self.assertTrue(all(f"`{(bytes([i]).hex() * 32)[:8]}`" in sent[0] for i in range(1, 41)))
        self.assertEqual(len(sent), 2)
        self.assertIn("Distributor: `" + "29" * 32, sent[1])

    def test_an_undelivered_joint_alert_is_sent_again(self):
        reports = [Report(UNCHECKED, "mainnet", bytes([i]).hex() * 32, 100, "observer") for i in (1, 2)]
        sink, tries = AlertSink("https://example.test/x", out=io.StringIO()), []

        def fail(url, payload):
            tries.append(payload)
            raise OSError("down")
        with mock.patch("flpcr.service.watcher.post_webhook", fail):
            sink.together(reports)
            sink.together(reports)
        self.assertEqual(len(tries), 2)


@unittest.skipUnless(HAVE, "chia-wallet-sdk missing")
class TestSharedCrawls(unittest.TestCase):
    """A root or a verdict is never worked out from a crawl another thread is halfway through changing."""

    class Halfway:
        def __init__(self):
            self.seen, self.midway, self.finish, self.protocol = "whole", threading.Event(), threading.Event(), 17

        def update(self, rpc):
            self.seen = "half"
            self.midway.set()
            self.finish.wait(WAIT)
            self.seen = "whole"

        def events(self, *a):
            return [(1, self.seen)]

        def to_json(self):
            return {}

    def read_during(self, change, read):
        got = []
        writer = threading.Thread(target=change, daemon=True)
        writer.start()
        self.assertTrue(self.crawl.midway.wait(WAIT))
        reader = threading.Thread(target=lambda: got.append(read()), daemon=True)
        reader.start()
        reader.join(0.2)
        self.assertEqual(got, [], "answered from a half-read crawl")
        self.crawl.finish.set()
        reader.join(WAIT)
        writer.join(WAIT)
        self.assertEqual(got, [[(1, "whole")]])

    def setUp(self):
        self.crawl, self.key = self.Halfway(), b"\x05" * 32
        self.src = LiveLpSource({self.key: self.key}, None)

    def test_holders(self):
        self.src.crawls[self.key] = self.crawl
        self.read_during(lambda: self.src.refresh([self.key]), lambda: self.src.holder_events(self.key, 9))

    def test_fees(self):
        self.src.fee_walks[self.key] = self.crawl
        self.src._walked.add(self.key)
        with mock.patch.object(LiveLpSource, "protocol", lambda s, p: 17), mock.patch("flpcr.live_source.fee_weight", lambda w: w):
            self.read_during(lambda: self.src.refresh_fees([self.key]), lambda: self.src.fee_events(self.key, 0, 9))


@unittest.skipUnless(HAVE, "chia-wallet-sdk missing")
class TestSharedReader(unittest.TestCase):
    """Another thread's `refresh` may drop an answer the moment it is stored: it is still the answer."""

    class Dropped(dict):
        def __setitem__(self, k, v):
            pass

        def setdefault(self, k, v=None):
            return v

    def setUp(self):
        self.parent = Coin(b"\x01" * 32, b"\x02" * 32, 5)
        self.kid = Coin(self.parent.coin_id(), b"\x03" * 32, 5)

        def rec(c, spent):
            return {"coin": {"parent_coin_info": "0x" + c.parent_coin_info.hex(), "puzzle_hash": "0x" + c.puzzle_hash.hex(), "amount": c.amount},
                    "confirmed_block_index": 3, "spent_block_index": spent, "spent": bool(spent)}
        by_id = {"0x" + self.parent.coin_id().hex(): rec(self.parent, 4), "0x" + self.kid.coin_id().hex(): rec(self.kid, 0)}

        def rpc(endpoint, body):
            if endpoint == "get_coin_record_by_name":
                return {"coin_record": by_id[body["name"]]}
            if endpoint == "get_coin_records_by_names":
                self.reader.refresh()  # as another thread would, while this read is under way
                return {"coin_records": [by_id[n] for n in body["names"]]}
            if endpoint == "get_coin_records_by_parent_ids":
                return {"coin_records": [rec(self.kid, 0)]}
            return {"coin_solution": {"puzzle_reveal": "0x01", "solution": "0x80"}}
        self.reader = NodeReader(rpc)

    def test_answers_dropped_at_once(self):
        r = self.reader
        r._states, r._children, r._spends = self.Dropped(), self.Dropped(), self.Dropped()
        self.assertEqual(r.coin_state(self.kid.coin_id()).created_height, 3)
        self.assertEqual([k.coin.coin_id() for k in r.children(self.parent.coin_id())], [self.kid.coin_id()])
        self.assertEqual(bytes(r.coin_spend(self.parent.coin_id()).solution), b"\x80")

    def test_a_known_coin_is_not_reported_unknown(self):
        self.reader.coin_state(self.kid.coin_id())  # held, unspent: a refresh drops it
        got = self.reader.coin_states([self.kid.coin_id(), self.parent.coin_id()])
        self.assertTrue(all(got.values()), got)


if __name__ == "__main__":
    unittest.main()

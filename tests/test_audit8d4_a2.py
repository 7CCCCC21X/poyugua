"""The 8d4d4fb audit (12-17), group A2: the cases that held, wholly or in part (P1-6 announcements read at once without
a limit, P1-8 the FAILED fills read away and one odd answer of /time taken at once, M7 改绑 in six transactions, M9b a
full disk at the start with a -wal left, and at two writes not caught). Each fails on 8d4d4fb, except those whose
name contains "kept": what a fix must not take away, true on both."""
import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace as N
from unittest import mock

import httpx

from helpers import T0, Clock, FakePublic, make_engine, settings
from test_audit_96203d7_switch import OTHER_ACCOUNT, account_a_record
from test_claims import live_engine, win
from test_review_basis import rec

from preopen import engine as eng
from preopen import feed, gamma
from preopen import markets as mk
from preopen.feed import MarketFeed
from preopen.ledger import Ledger

try:
    import polymarket  # noqa: F401  (the SDK is in the image; a light checkout without it skips the live exchange's case)
    from test_exchange import _Paginator, live
except ImportError:
    live = None

ROOT = Path(__file__).resolve().parent.parent
COINS = ("btc", "eth", "sol", "xrp")


def quiet():
    """The engine's warnings kept out of the test output; e.errors still has them."""
    return mock.patch.object(eng.LOG, "warning")


# ---------------------------------------------------------------- P1-6: announcements of windows no scan has found
class InRangeTest(unittest.TestCase):
    def test_in_range_is_window_starts_without_the_list(self):
        """look_up_announced asks mk.in_range now, not whether the start is in window_starts' list: the same answer
        for every start, on and off the grid, around the cutoff and the range's end, on the weekend and off it."""
        for env in ({}, {"PREOPEN_WEEKEND": "off"}, {"PREOPEN_WEEKEND": "btc"}):
            s = settings(PREOPEN_MARKETS="btc,eth,btc:15m,eth:1h", PREOPEN_AHEAD_MINUTES="1440", **env)
            for key in ("btc", "eth", "btc:15m", "eth:1h"):
                m = s.for_market(key)
                for now in (T0 + 1, T0 + 12 * 3600 + 7, T0 + 86400 + 299.5, T0 + 3 * 86400 + 123):
                    with self.subTest(env=env, key=key, now=now):
                        listed = set(mk.window_starts(now, m, key))
                        span = [t + off for t in range(int(now) // 60 * 60 - 3600, int(now) + m.ahead_s + 3600, 60)
                                for off in (0, 1)]                        # each minute, and a second past it
                        self.assertEqual({t for t in span if mk.in_range(t, now, m, key)}, listed)


class AnnouncedFrameTest(unittest.IsolatedAsyncioTestCase):
    def engine(self):
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS=",".join(COINS), PREOPEN_AHEAD_MINUTES="1440",
                                                PREOPEN_WEEKEND="on"))
        self.addCleanup(e.ledger.close)
        slugs = [mk.slug_of(c, t) for t in mk.window_starts(clock.t, e.s) for c in COINS]   # every window in range
        return e, clock, pub, slugs

    @staticmethod
    def frame(slugs):
        return json.dumps([{"event_type": "new_market", "slug": s} for s in slugs], separators=(",", ":"))

    async def test_a_frame_of_a_thousand_announcements_starts_sixty_reads_and_keeps_them_all(self):
        """One frame of the feed (64 kB) announcing a thousand windows of ours that no scan has found. On 8d4d4fb each
        was checked against its market's list of windows (a day of 5-minute windows: 0.14 s on the event loop in
        all) and read at once: a thousand reads of Gamma, past its 300 in 10 s, and its 429 held every read."""
        e, clock, pub, slugs = self.engine()
        raw = self.frame(slugs[:1000])
        self.assertLessEqual(len(raw), feed.MAX_FRAME)
        heard = MarketFeed(e.on_new_market, clock=clock)
        with mock.patch.object(mk, "window_starts", wraps=mk.window_starts) as listed, \
                self.assertLogs("preopen", "WARNING") as logs:
            self.assertEqual(heard.take(raw), 1000)
        self.assertEqual(listed.call_count, 0)                            # was: 1000
        self.assertEqual(len(e.lookups), eng.LOOKUPS_10S)                 # was: 1000 reads at once
        self.assertEqual(sum("其余等扫描找到" in line for line in logs.output), 1)   # said once
        self.assertTrue(all(s in e.pushed for s in slugs[:1000]))         # every one kept: no fixed wait once found
        await asyncio.gather(*list(e.lookups))
        self.assertEqual(len(pub.path_asked), eng.LOOKUPS_10S)
        clock.advance(10)                                                 # 10 s on: read at once again
        heard.take(self.frame(slugs[1000:1001]))
        await asyncio.gather(*list(e.lookups))
        self.assertEqual(pub.path_asked[-1], [slugs[1000]])

    async def test_kept_a_round_of_openings_is_read_whole_and_at_once(self):
        """Kept: a round of openings announces a window a market (59 at most): every one read at once, and so the
        next round."""
        e, clock, pub, slugs = self.engine()
        for burst in (slugs[:59], slugs[59:118]):
            MarketFeed(e.on_new_market, clock=clock).take(self.frame(burst))
            self.assertEqual(len(e.lookups), 59)
            await asyncio.gather(*list(e.lookups))
            self.assertEqual(sorted(s for (s,) in pub.path_asked[-59:]), sorted(burst))
            clock.advance(10)


# ---------------------------------------------------------------- P1-8 (1): the FAILED fills read away
@unittest.skipIf(live is None, "polymarket-client is not installed")
class FailedFillsTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_settlements_read_leaves_the_failed_fills_for_the_engines(self):
        """The settlement's read of a market's trades (log_fill_times: trade_log, failed_fills) and the engine's
        (trades_of: fills, failed_of) share what the last trade_log saw. On 8d4d4fb failed_fills took it out: a
        failed_of after it found no FAILED fill, and counted the order's own record of it as bought."""
        x, c = live()
        trades = [N(id="t3", status="FAILED", matched_at=None, maker_orders=[N(order_id="0xd", matched_amount="2")])]
        c.list_account_trades = lambda market: _Paginator(trades)
        self.assertEqual(await x.trade_log("0xm"), {})
        self.assertEqual(x.failed_fills("0xm"), {"0xd": D("2")})
        self.assertEqual(x.failed_of("0xm"), {"0xd": D("2")})            # was: {}
        self.assertEqual(x.failed_fills("0xm"), {"0xd": D("2")})


# ---------------------------------------------------------------- P1-8 (2): the clock check
class ServerTimeTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_time_that_is_no_time_is_none(self):
        """The CLOB's /time answered NaN or Infinity (JSON as Python reads it), or a time before 1970: no time. On 8d4d4fb
        NaN and Infinity were handed on as times."""
        for body, expected in (("NaN", None), ("Infinity", None), ("-Infinity", None), ("1e999", None), ("-5", None),
                               ("0", None), ("1797400000", 1797400000.0), ('"1797400000"', 1797400000.0)):
            def handler(request: httpx.Request, body=body) -> httpx.Response:
                return httpx.Response(200, text=body, headers={"content-type": "application/json"})
            api = gamma.PublicApi(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
            with self.subTest(body=body):
                self.assertEqual(await api.server_time(), expected)
            await api.close()


class TimePublic(FakePublic):
    """GET /time answered exactly, half way through a round trip of 0.1 s on the test clock, the CLOB's clock `ahead`
    of this machine's."""

    def __init__(self, clock, ahead=0.0):
        super().__init__(clock)
        self.ahead, self.asked_time = ahead, 0

    async def server_time(self):
        self.asked_time += 1
        self.clock.advance(0.05)
        stamp = self.clock() + self.ahead
        self.clock.advance(0.05)
        return stamp


class ClockJumpTest(unittest.IsolatedAsyncioTestCase):
    async def check(self, e, pub, ahead):
        pub.ahead = ahead
        with quiet():
            await e.sync_clock()

    async def test_one_odd_answer_moves_nothing_and_a_step_found_again_is_taken(self):
        """While running, a difference that jumps from the one in use is taken only when the next check finds it
        again. On 8d4d4fb one odd answer of /time (believed up to 6 hours off) moved every cancel time, and the day of
        the daily loss, at once."""
        clock = Clock(T0 + 0.3)
        pub = TimePublic(clock)
        e, *_ = make_engine(clock=clock, public=pub)
        self.addCleanup(e.ledger.close)
        await self.check(e, pub, 3.0)
        self.assertAlmostEqual(e.skew, 3.0, delta=0.2)                    # the first check: taken as it is
        await self.check(e, pub, 3.0 + 3600)
        self.assertAlmostEqual(e.skew, 3.0, delta=0.2)                    # was: an hour on
        self.assertIn("先不改", e.errors[-1][1])
        await self.check(e, pub, 3.0)                                     # the next check: the old difference
        self.assertAlmostEqual(e.skew, 3.0, delta=0.2)
        self.assertIsNone(e.skew_pending)
        await self.check(e, pub, 3.0 + 3600)                              # a step of this machine's clock: once...
        await self.check(e, pub, 3.0 + 3600)                              # ...and found again: taken
        self.assertAlmostEqual(e.skew, 3603.0, delta=0.2)
        await self.check(e, pub, 3608.0)                                  # a few seconds: taken at once, as always
        self.assertAlmostEqual(e.skew, 3608.0, delta=0.2)

    async def test_kept_a_machine_clock_off_at_the_start_is_taken_at_once(self):
        """Kept: the first check takes the difference as it is, however large (within CLOCK_BELIEVED_S)."""
        clock = Clock(T0 + 0.3)
        pub = TimePublic(clock, ahead=2 * 3600)
        e, *_ = make_engine(clock=clock, public=pub)
        self.addCleanup(e.ledger.close)
        await self.check(e, pub, 2 * 3600)
        self.assertAlmostEqual(e.skew, 7200.0, delta=0.2)

    async def test_a_step_while_running_is_checked_again_a_minute_on(self):
        """The settle loop checks again CLOCK_CONFIRM_S after a jump (not CLOCK_EVERY_S, an hour): a machine clock
        stepped while running is followed about a minute late. Here an order expired before its cancel time (the
        check at once); the CLOB's time an hour on from this machine's from then on."""
        clock = Clock(T0 + 0.3)
        pub = TimePublic(clock, ahead=3.0)
        e, *_ = make_engine(clock=clock, public=pub)
        self.addCleanup(e.ledger.close)
        await self.check(e, pub, 3.0)
        pub.ahead = 3603.0
        skews = []                        # the difference in use at the end of each turn of the loop (10 s apart)

        async def sleep(seconds):
            clock.advance(seconds)
            skews.append(round(e.skew))
            if len(skews) == 1:
                e.clock_at = 0.0          # an order expired before its cancel time: checked at once
            if len(skews) == 10:
                e.stop.set()
            await asyncio.sleep(0)
        e.sleep = sleep
        with quiet():
            await e.settle_loop()
        self.assertEqual(skews[:2], [3, 3])                               # the jump seen at the second turn: not taken
        self.assertEqual(skews[-1], 3603)                                 # taken within 100 s, not an hour later
        self.assertEqual(sum("先不改" in text for _, text in e.errors), 1)


# ---------------------------------------------------------------- M7: 改绑 in one transaction
class FullAt:
    """A ledger's connection whose statements containing `words` fail as on a full disk (the others run as they are)."""

    def __init__(self, conn: sqlite3.Connection, words: str):
        self.conn, self.words = conn, words

    def __getattr__(self, name):
        return getattr(self.conn, name)

    def __enter__(self):
        self.conn.__enter__()
        return self

    def __exit__(self, *exc):
        return self.conn.__exit__(*exc)

    def check(self, sql: str) -> None:
        if self.words in sql:
            raise sqlite3.OperationalError("database or disk is full")

    def execute(self, sql, *args):
        self.check(sql)
        return self.conn.execute(sql, *args)

    def executemany(self, sql, *args):
        self.check(sql)
        return self.conn.executemany(sql, *args)


KEPT = {"funds_shared": json.dumps({"since": T0 - 60, "until": T0 + 86400, "said": T0 - 60}), "id_is_hash": "1",
        "order_limit": json.dumps({"limit": 40, "until": T0 + 3600, "at": T0 - 60})}   # the exchange's rules, learnt
OWN = {"allowance_said": str(T0 - 60),                                                  # the other account's own
       "refusals": json.dumps([{"at": T0 - 60, "slug": mk.slug_of("btc", T0), "code": "balance", "words": "not enough balance"}])}


class RebindTransactionTest(unittest.TestCase):
    def account_a(self) -> str:
        """Account A's live ledger: an archived win left to claim, a window resting, its notes; the identity A's."""
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = str(Path(d.name) / "live.sqlite3")
        led = Ledger(path)
        led.put("identity", OTHER_ACCOUNT)
        led.save(rec("btc", T0 - 3 * 86400, 0, "up", {"up": [(100, 10)]}, condition_id="0xold", redeem="manual",
                     redeem_error="没配 Relayer Key"))
        self.assertEqual(led.archive_old(T0), 1)
        led.save(account_a_record(T0 + 1800, filled_up="10"))
        for k, v in {**KEPT, **OWN, "balance_log": json.dumps([{"day": "2026-11-12", "at": T0 - 86400, "mode": "实盘",
                                                                "cash": 5000.0, "total": 5000.0}])}.items():
            led.put(k, v)
        led.close()
        return path

    def test_a_rebind_cut_short_changes_nothing_and_the_next_press_does_it_all(self):
        """The disk full as the notes are written. On 8d4d4fb the archive had been marked the other account's (its
        own transaction, the first): the ledger, still A's, counted none of A's archive and claimed none of it, and
        the new account's notes kept A's allowance day and refusals."""
        path = self.account_a()
        e, *_ = make_engine(settings(), clock=Clock(T0 + 1), ledger=Ledger(path))
        self.addCleanup(e.ledger.close)
        e.blocked = e.check_identity()
        self.assertTrue(e.blocked)
        self.assertTrue(e.refusal_log)
        real = e.ledger.conn
        e.ledger.conn = FullAt(real, "INTO kv")
        with quiet(), mock.patch.object(eng.LOG, "error"):
            said = e.rebind()
        e.ledger.conn = real
        self.assertIn("改绑没完成", said)
        self.assertIn("什么都没改", said)
        self.assertFalse(any(q.get("foreign") for q in e.ledger.archived()))     # was: all marked
        self.assertEqual(e.ledger.unclaimed_count(), 1)                           # was: 0
        self.assertEqual(e.ledger.get("identity"), OTHER_ACCOUNT)
        (q,) = e.ledger.rows.values()
        self.assertEqual((q.get("foreign"), q["phase"], {o["state"] for o in q["orders"].values()}), (None, "active", {"open"}))
        (data,) = real.execute("SELECT data FROM quotes").fetchone()
        self.assertNotIn("foreign", json.loads(data))
        self.assertEqual({k: e.ledger.get(k) for k in OWN}, OWN)
        self.assertTrue(e.refusal_log)
        self.assertTrue(e.balance_log)
        self.assertIn("已改绑", e.rebind())                                        # pressed again: all of it
        self.assertEqual(e.ledger.get("identity"), e.x.identity())
        self.assertTrue(all(q.get("foreign") for q in e.ledger.archived()))
        self.assertEqual(e.ledger.unclaimed_count(), 0)
        (data,) = real.execute("SELECT data FROM quotes").fetchone()
        self.assertEqual((json.loads(data)["foreign"], json.loads(data)["phase"]), (True, "closed"))
        self.assertEqual({k: e.ledger.get(k) for k in OWN}, {k: "" for k in OWN})   # was: A's, the new account's
        self.assertEqual({k: e.ledger.get(k) for k in KEPT}, KEPT)
        self.assertEqual((e.ledger.get("balance_log"), e.ledger.get("ghosts")), ("[]", "{}"))
        self.assertEqual(len(json.loads(e.ledger.get("balance_log_other"))), 1)
        self.assertEqual((list(e.refusal_log), e.balance_log, e.write_error), ([], [], ""))


# ---------------------------------------------------------------- M9b: a full disk
class ClaimsOnAFullDiskTest(unittest.IsolatedAsyncioTestCase):
    async def test_an_archived_win_claimed_elsewhere_not_marked_does_not_fail_the_read(self):
        """An archived win, claimed on the website, found missing twice: marked claimed in the archive. The disk full
        then: on 8d4d4fb the error went up through read_claims ("never raises") and the day's record and the balance
        read with it failed; now the ledger's write failure (new orders held), marked at the next read."""
        now = T0 + 5 * 86400
        e, clock, pub, x = live_engine(now, claims={})
        self.addCleanup(e.ledger.close)
        e.save(win("btc", T0, "0xddd", T0 + 400))
        self.assertEqual(e.ledger.archive_old(now), 1)
        self.assertTrue(await e.read_claims())                            # missing once
        clock.advance(eng.CLAIMS_EVERY_S)
        with quiet(), mock.patch.object(Ledger, "mark_claimed", side_effect=sqlite3.OperationalError("database or disk is full")):
            self.assertTrue(await e.read_claims())                        # was: raised
        self.assertIn("database or disk is full", e.write_error)
        self.assertEqual(e.ledger.unclaimed_count(), 1)
        clock.advance(eng.CLAIMS_EVERY_S)
        self.assertTrue(await e.read_claims())
        self.assertEqual(e.ledger.unclaimed_count(), 0)


class ArchiveOnAFullDiskTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_archive_not_written_is_the_ledgers_trouble(self):
        """The hourly archive in the settle loop, the disk full: on 8d4d4fb said as 结算循环出错 with a traceback, new
        orders not held; now the ledger's write failure."""
        e, *_ = make_engine()
        self.addCleanup(e.ledger.close)

        async def sleep(seconds):
            e.stop.set()
        e.sleep = sleep
        with quiet(), mock.patch.object(eng.LOG, "error"), \
                mock.patch.object(Ledger, "archive_old", side_effect=sqlite3.OperationalError("database or disk is full")):
            await e.settle_loop()
        self.assertIn("database or disk is full", e.write_error)          # was: ""
        self.assertFalse(any("结算循环出错" in text for _, text in e.errors))
        self.assertTrue(any("账本写不进去" in text for _, text in e.errors))


KILLED = """
import os, sys
sys.path.insert(0, sys.argv[1])
from preopen.ledger import Ledger
led = Ledger(sys.argv[2])
led.put("paused", "1")
for i in range(60):
    led.save({"key": f"k{i}", "slug": "btc-updown-5m-1", "start": 1, "phase": "active", "coin": "btc", "orders": {}})
os._exit(0)   # killed: nothing closed, the records in the -wal and its shared memory as they were
"""

FULL = """
import json, logging, resource, signal, sqlite3, sys
sys.path.insert(0, sys.argv[1])
logging.disable(logging.CRITICAL)
from preopen import ledger
ledger.REOPEN_S = 0.0
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)   # a write past the limit fails (EFBIG), as on a full disk
soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
resource.setrlimit(resource.RLIMIT_FSIZE, (4096, hard))
try:
    led = ledger.Ledger(sys.argv[2])
except sqlite3.Error as error:
    print(json.dumps({"opened": str(error)}))
    raise SystemExit
out = {"opened": [led.read_only, len(led.rows), led.get("paused"),
                  len(list(led.archived_between(float("-inf"), float("inf"))))]}
writes = []
for _ in range(2):
    try:
        led.put("write_probe", "1")
        writes.append("written")
    except sqlite3.Error:
        writes.append("refused")
out["writes"] = writes
resource.setrlimit(resource.RLIMIT_FSIZE, (hard, hard))   # room again
led.put("write_probe", "2")
led.save({"key": "new", "slug": "btc-updown-5m-1", "start": 1, "phase": "active", "coin": "btc", "orders": {}})
out["room"] = [led.read_only, led.get("write_probe")]
led.close()
again = ledger.Ledger(sys.argv[2])
out["again"] = [len(again.rows), again.get("write_probe"), again.get("paused"),
                again.conn.execute("PRAGMA integrity_check").fetchone()[0]]
again.close()
print(json.dumps(out))
"""


@unittest.skipUnless(sys.platform.startswith("linux"), "a file size limit (RLIMIT_FSIZE) stands in for the full disk")
class WalOnAFullDiskTest(unittest.TestCase):
    def test_a_wal_left_by_a_killed_process_is_read_on_a_full_disk(self):
        """The process ended without closing the ledger (killed, the disk full): its -wal holds the last records. The
        next start has no room to grow a file. On 8d4d4fb mode=ro failed (its shared memory made anew, which the disk
        refused) and the immutable read was rightly not tried beside a -wal: the start ended, and again at each restart."""
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        db = str(Path(d.name) / "preopen.sqlite3")
        subprocess.run([sys.executable, "-c", KILLED, str(ROOT), db], check=True, timeout=120)
        self.assertGreater(os.path.getsize(db + "-wal"), 0)
        r = subprocess.run([sys.executable, "-c", FULL, str(ROOT), db], capture_output=True, text=True, timeout=120)
        lines = r.stdout.strip().splitlines()
        self.assertTrue(lines, r.stderr)
        out = json.loads(lines[-1])
        self.assertEqual(out["opened"], ["disk I/O error", 60, "1", 0])  # was: "disk I/O error", raised at the start
        self.assertEqual(out["writes"], ["refused", "refused"])
        self.assertEqual(out["room"], ["", "2"])                          # room again: opened for writing
        self.assertEqual(out["again"], [61, "2", "1", "ok"])


if __name__ == "__main__":
    unittest.main()

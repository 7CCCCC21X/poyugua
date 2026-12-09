"""The 96203d7 audit, the cancel path: the cases that held (P0-1 a mass withdrawal and the cancels falling due
meanwhile, P2-2 late cancels and the clock check, P3-11 strays and late answers, P3-12 the WAL file, and from P0-3 a
review's copy of the working set). Each fails on 96203d7, except those whose name contains "kept": what a fix must not
take away, true on both. A slow cancel bucket (2 a second) stands in for the deployment's thousands of orders at 60 a
second."""
import asyncio
import json
import math
import os
import sqlite3
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path
from unittest import mock

from helpers import T0, Clock, FakePublic, drain, make_engine, settings, tick

from preopen import engine as eng
from preopen import exchange as exch
from preopen import ledger as ledger_mod
from preopen import markets as mk
from preopen.console import Console
from preopen.exchange import Cancelled
from preopen.ledger import Ledger

try:
    import test_live_e2e as e2e  # the SDK's models (in the image; a light checkout without it skips those cases)
except unittest.SkipTest:
    e2e = None

NEEDS_SDK = unittest.skipIf(e2e is None, "polymarket-client is not installed")

FRI_2300 = T0 + 45000      # Fri 2026-11-13 23:00 Beijing: an hour of weekday windows, then the weekend from Sat 00:00
DUE = FRI_2300 + 600       # the 23:10 window, a weekday one: its cancel at 23:09:00 (60 s), its expiry at 23:09:30
CANCEL_RATE = 2            # the cancel bucket: 2 a second...
CHUNK = 10                 # ...10 at once (one DELETE /orders): 56 orders take as long as some 1,500 at the default
RTT = 0.15                 # what one DELETE /orders takes on the test clock
# btc and eth 5-minute windows to 00:30, two levels: 17 windows a coin, 7 of them on the weekend (28 records, 56 orders)
WEEKEND_ENV = {"PREOPEN_MARKETS": "btc,eth", "PREOPEN_AHEAD_MINUTES": "90", "PREOPEN_PRICE_CENTS": "49",
               "PREOPEN_SHARES": "10", "PREOPEN_LEVELS": "48x10", "PREOPEN_WEEKEND": "on",
               "PREOPEN_CANCEL_RATE": str(CANCEL_RATE), "PREOPEN_CANCEL_BURST": str(CHUNK)}
WEEKDAY_ONLY = {**WEEKEND_ENV, "PREOPEN_WEEKEND": "off"}
WEEKEND_RECORDS = 7 * 2 * 2


def quiet():
    """The engine's warnings (a refused cancel, a pause) kept out of the test output; e.errors still has them."""
    return mock.patch.object(eng.LOG, "warning")


class ClockedAsyncio:
    """exchange.py's `asyncio`, its sleep() moving the test clock instead of waiting: the cancel bucket's own code runs
    on the test clock."""

    def __init__(self, clock):
        self.clock = clock

    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, seconds, result=None):
        self.clock.advance(max(0.0, float(seconds)))
        await asyncio.sleep(0)
        return result


class TimedClob(e2e.FakeClob if e2e is not None else object):
    """The e2e fake CLOB, each DELETE /orders taking RTT of the test clock and logged with when it was sent."""

    def __init__(self, clock):
        super().__init__(clock)
        self.deletes = []   # (sent at, ids)

    def list_positions(self, **kw):
        return e2e.Pages([])

    async def cancel_orders(self, *, order_ids):
        self.deletes.append((self.clock(), list(order_ids)))
        self.clock.advance(RTT)
        return await super().cancel_orders(order_ids=order_ids)


async def weekend_engine(db=":memory:"):
    """An engine over the live adapter and the timed fake CLOB at Fri 23:00 Beijing, every window of WEEKEND_ENV listed
    and quoted through the real placement path, its cancel bucket on the test clock."""
    clock = Clock(FRI_2300)
    s = settings(**WEEKEND_ENV)
    fake, pub = TimedClob(clock), FakePublic(clock)
    fake.balance_usd = D(10**9)
    for key in s.coins:
        for t in mk.window_starts(clock(), s.for_market(key), key):
            fake.know(pub.list_window(key, t, created=clock() - 3600))
    x = exch.LiveExchange(s, order_bucket=exch.Bucket(10**9, 10**9),
                          cancel_bucket=exch.Bucket(s.cancel_rate, s.cancel_burst, clock=clock))
    x.client, x.wallet, x.wallet_type = fake, e2e.WALLET, "EOA"
    e, *_ = make_engine(s, clock=clock, ledger=Ledger(db), exchange=x, public=pub)
    await e.account_once()
    await e.discover()
    await drain(e)
    await e.account_once()
    return e, clock, fake


# ---------------------------------------------------------------- P0-1: a mass withdrawal and the cancels falling due
@NEEDS_SDK
class MassWithdrawalTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.e, self.clock, self.fake = await weekend_engine()
        self.addCleanup(self.e.ledger.close)
        patch = mock.patch.object(exch, "asyncio", ClockedAsyncio(self.clock))
        patch.start()
        self.addCleanup(patch.stop)

    def sent(self):
        return {i for _, ids in self.fake.deletes for i in ids}

    async def cancel_loop(self, until, stop=lambda: False):
        """cancel_loop's own schedule (a pass, then cancel_wait()), on the test clock."""
        while self.clock() < until and not stop():
            await self.e.cancel_pass()
            self.clock.advance(self.e.cancel_wait())

    async def test_the_due_windows_cancel_is_not_held_behind_a_withdrawal(self):
        """PREOPEN_WEEKEND on -> off ten seconds before the 23:10 window's cancel time. On 96203d7 the cancel loop sent
        every withdrawn order in one cancel() call, and the due window's cancel waited for all of it (here 17 s; at
        the deployment's scale over a minute, past the window's expiry)."""
        e, clock = self.e, self.clock
        ids = {o["id"] for q in e.ledger.rows.values() if q["start"] == DUE for o in q["orders"].values()}
        self.assertEqual(len(ids), 2 * 2 * 2)                             # btc and eth, two levels, two sides
        cancel_at = DUE - e.ms("btc").cancel_s
        clock.t = cancel_at - 10
        self.assertEqual(e.apply_settings(settings(**WEEKDAY_ONLY)), WEEKEND_RECORDS)
        await self.cancel_loop(DUE + 60, stop=lambda: ids <= self.sent())
        self.assertEqual(ids - self.sent(), set())
        last = max(min(at for at, chunk in self.fake.deletes if i in chunk) for i in ids)
        self.assertLessEqual(last - cancel_at, 1.0)                       # was: +17 s, behind 56 withdrawn orders

    async def test_cancelled_orders_are_marked_a_chunk_at_a_time(self):
        """The same withdrawal, counted at every DELETE /orders. On 96203d7 an order the CLOB had cancelled stayed
        "open" in its record until the whole cancel() call returned: the budget and the console counted it as
        resting for up to the whole withdrawal."""
        e, fake = self.e, self.fake
        self.clock.t = DUE - 70
        e.apply_settings(settings(**WEEKDAY_ONLY))
        still_open, real = [], fake.cancel_orders

        async def counting(*, order_ids):
            done = self.sent()
            still_open.append(sum(1 for q in e.ledger.rows.values() for o in q["orders"].values()
                                  if o.get("id") in done and o["state"] == "open"))
            return await real(order_ids=order_ids)
        fake.cancel_orders = counting
        await self.cancel_loop(DUE + 50)
        self.assertLessEqual(max(still_open), CHUNK)                      # was: 50, all but the last chunk

    async def test_kept_a_withdrawal_still_cancels_every_order_it_withdrew(self):
        """Kept: the withdrawal still cancels every order it withdrew, each marked off the book, within about the time
        the cancel bucket needs for them (56 orders at 2 a second: 28 s)."""
        e = self.e
        self.clock.t = DUE - 300
        e.apply_settings(settings(**WEEKDAY_ONLY))
        withdrawn = [q for q in e.ledger.rows.values() if mk.on_weekend(q["start"])]
        self.assertEqual(len(withdrawn), WEEKEND_RECORDS)
        await self.cancel_loop(DUE - 300 + 2 * WEEKEND_RECORDS / CANCEL_RATE + 5)
        self.assertEqual([o["state"] for q in withdrawn for o in q["orders"].values() if o["state"] == "open"], [])
        self.assertFalse({o["id"] for q in withdrawn for o in q["orders"].values()} & {o.id for o in self.fake.live()})


@NEEDS_SDK
class WithdrawalWritesTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_settings_change_writes_its_withdrawals_in_one_transaction(self):
        """On 96203d7 apply_settings saved each record it withdrew on its own: a transaction a record, on the event
        loop."""
        with tempfile.TemporaryDirectory() as d:
            e, *_ = await weekend_engine(db=os.path.join(d, "l.sqlite3"))
            writes, real = [], e.ledger.save_many
            e.ledger.save_many = lambda qs: (writes.append(len(qs)), real(qs))[1]
            try:
                n = e.apply_settings(settings(**WEEKDAY_ONLY))
            finally:
                e.ledger.close()
        self.assertEqual(n, WEEKEND_RECORDS)
        self.assertLessEqual(len(writes), 2)                              # was: 28, one a record

    async def test_a_full_disk_does_not_make_each_close_rewrite_every_unsaved_record(self):
        """The ledger cannot be written (a full disk). On 96203d7 apply_settings saved each record it withdrew on its
        own, and each save serialised again every record still unsaved: O(N^2) json.dumps on the event loop."""
        e, *_ = await weekend_engine()
        conn = e.ledger.conn
        self.addCleanup(conn.close)

        class FullDisk:   # every write refused as SQLite refuses it on a full disk; reads work
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def executemany(self, sql, rows):
                list(rows)
                raise sqlite3.OperationalError("database or disk is full")

            def execute(self, sql, params=()):
                if sql.lstrip().upper().startswith("SELECT"):
                    return conn.execute(sql, params)
                raise sqlite3.OperationalError("database or disk is full")
        e.ledger.conn = FullDisk()
        e.write_error = "database or disk is full"   # already failing before the change (it stays so)
        dumps, real_dumps = [0], json.dumps

        def counting(obj, *a, **kw):
            dumps[0] += 1
            return real_dumps(obj, *a, **kw)
        with mock.patch.object(ledger_mod.json, "dumps", counting), quiet():
            n = e.apply_settings(settings(**WEEKDAY_ONLY))
        self.assertEqual((n, len(e.unsaved)), (WEEKEND_RECORDS, WEEKEND_RECORDS))   # each kept for the next write
        self.assertLessEqual(dumps[0], 3 * n)                             # was: 408, about n (n + 1) / 2


# ---------------------------------------------------------------- P2-2: the clock check
class ServerTimePublic(FakePublic):
    """GET /time answered as the CLOB answers it: whole seconds (`whole`), stamped half way through a round trip of
    `rtt` on the test clock, the CLOB's clock `ahead` of this machine's."""

    def __init__(self, clock, rtt=0.2, ahead=0.0, whole=True):
        super().__init__(clock)
        self.rtt, self.ahead, self.whole = rtt, ahead, whole

    async def server_time(self):
        self.clock.advance(self.rtt / 2)
        stamp = self.clock() + self.ahead
        self.clock.advance(self.rtt / 2)
        return float(math.floor(stamp)) if self.whole else stamp


class ClockCheckTest(unittest.IsolatedAsyncioTestCase):
    async def checked(self, clock, public, **env):
        """An engine whose clock check has run once against `public`."""
        e, *_ = make_engine(settings(**env), clock=clock, public=public)
        self.addCleanup(e.ledger.close)
        with quiet(), mock.patch.object(eng, "CLOCK_SPACING_S", 0.0):   # the readings' round trips move the test clock
            await e.sync_clock()
        return e

    async def test_a_synced_clock_is_left_as_it_is(self):
        """This machine's clock right, the CLOB's /time in whole seconds, a 0.2 s round trip read at x.95 s. On 96203d7
        the second was taken as exact and set against the clock after the answer: the bot ran 1.05 s behind for an
        hour."""
        clock = Clock(T0 + 0.85)                                          # the CLOB stamps T0 + 0.95 and says T0
        e = await self.checked(clock, ServerTimePublic(clock, rtt=0.2))
        self.assertLess(abs(e.skew), 0.5)                                 # was: -1.05

    async def test_a_skew_under_a_second_does_not_eat_a_one_second_cancel_gap(self):
        """The CLOB 0.95 s ahead, PREOPEN_CANCEL_SECONDS 31 and PREOPEN_EXPIRY_SECONDS 30. On 96203d7 a skew under a
        second was not corrected, and the cancel left 0.05 s before the CLOB expired the order."""
        clock = Clock(T0 + 0.3)
        e = await self.checked(clock, ServerTimePublic(clock, rtt=0.0, ahead=0.95, whole=False),
                               PREOPEN_CANCEL_SECONDS=31, PREOPEN_EXPIRY_SECONDS=30)
        start = T0 + 1800
        cancel_local = start - 31 - e.skew            # when this machine's clock says the cancel is due
        expiry_local = start - 30 - 0.95              # when the CLOB expires the order, on this machine's clock
        self.assertGreaterEqual(expiry_local - cancel_local, 0.5)        # was: 0.05

    async def test_a_skew_under_a_second_read_in_whole_seconds_is_found_at_any_point_of_the_second(self):
        """The CLOB 0.95 s ahead, its /time in whole seconds, read at 20 points of a second (0.05 and 0.2 s round trips).
        On 96203d7 the second was taken as exact and differences up to a second let pass; one reading's second still
        left it at 12 of the 20 points: the cancel 1 s before the expiry (31 s / 30 s) then left 0.05 s."""
        for rtt in (0.05, 0.2):
            for k in range(20):
                with self.subTest(rtt=rtt, at=k / 20):
                    clock = Clock(T0 + k / 20)
                    e = await self.checked(clock, ServerTimePublic(clock, rtt=rtt, ahead=0.95),
                                           PREOPEN_CANCEL_SECONDS=31, PREOPEN_EXPIRY_SECONDS=30)
                    self.assertLessEqual(abs(e.skew - 0.95), 0.5)        # the cancel at least 0.5 s before the expiry

    async def test_kept_a_skew_of_seconds_is_still_corrected(self):
        """Kept: the CLOB three seconds ahead (whole seconds, a 0.2 s round trip) is still taken to be about that."""
        clock = Clock(T0 + 0.3)
        e = await self.checked(clock, ServerTimePublic(clock, rtt=0.2, ahead=3.0))
        self.assertAlmostEqual(e.skew, 3.0, delta=1.0)


# ---------------------------------------------------------------- P2-2: what the console says of a cancel not confirmed
class UnconfirmedCancelTest(unittest.IsolatedAsyncioTestCase):
    async def refused_at_its_cancel_time(self, **env):
        """A btc window placed on paper; at its cancel time the exchange refuses the cancel (busy), as it will every
        time: its orders rest on past their cancel time."""
        e, clock, pub, x = make_engine(settings(**env))
        self.addCleanup(e.ledger.close)
        start = T0 + 1800
        pub.list_window("btc", start)
        await tick(e)
        (q,) = [q for q in e.ledger.rows.values() if q["coin"] == "btc"]

        async def busy(ids):
            return Cancelled(not_canceled={i: "service busy" for i in ids})
        x.cancel = busy
        clock.t = start - e.ms("btc").cancel_s
        with quiet():
            await e.cancel_pass()
        self.assertEqual({o["state"] for o in q["orders"].values()}, {"open"})
        return e, clock, start

    async def test_the_stuck_count_shows_a_refused_cancel_one_to_five_seconds_before_the_expiry(self):
        """The cancel time 1 or 5 s before the expiry (as the review's one-click cancel time sets it). On 96203d7 the
        stuck count (⚠️ 到点没撤掉) began 5 s past the cancel time and ended at the expiry: it never showed such an
        order."""
        for gap in (1, 5):
            with self.subTest(gap=gap):
                e, _, start = await self.refused_at_its_cancel_time(PREOPEN_CANCEL_SECONDS=30 + gap,
                                                                    PREOPEN_EXPIRY_SECONDS=30)
                cancel_at = start - 30 - gap
                shown = max(e.cancel_timing(cancel_at + k / 10)["stuck"] for k in range(10 * gap))
                self.assertGreater(shown, 0)                              # was: 0 at every moment

    async def test_the_pending_list_shows_a_refused_cancel(self):
        """待处理's 撤单还没确认, at the default PREOPEN_CANCEL_SECONDS 60 and with the cancel 1 s before the expiry.
        On 96203d7 it needed a minute past the cancel time, yet before the window's start: it never showed."""
        for env in ({}, {"PREOPEN_CANCEL_SECONDS": 31, "PREOPEN_EXPIRY_SECONDS": 30}):
            with self.subTest(**env):
                e, clock, start = await self.refused_at_its_cancel_time(**env)
                cancel_s = e.ms("btc").cancel_s
                shown = 0
                for k in range(10 * cancel_s):                          # from the cancel time to the start, every 0.1 s
                    clock.t = start - cancel_s + k / 10
                    shown += any(p["what"] == "撤单还没确认" for p in e.pending())
                self.assertGreater(shown, 0)                              # was: never

    async def test_kept_the_stuck_count_at_the_default_cancel_time(self):
        """Kept: at the default cancel time (60 s, the expiry 30 s) an order whose cancel is refused is counted stuck
        seconds later, and no longer once it has expired."""
        e, _, start = await self.refused_at_its_cancel_time()
        self.assertEqual(e.cancel_timing(start - e.ms("btc").cancel_s + 6)["stuck"], 2)
        self.assertEqual(e.cancel_timing(start - e.ms("btc").expiry_s + 1)["stuck"], 0)


# ---------------------------------------------------------------- P3-11: strays, cancel_all and late answers
class StrayCancelTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_strays_cancel_is_sent_once_by_two_passes(self):
        """A stray (a late answer's order) being cancelled by the cancel loop's pass when 🛑 runs a pass of its own. On
        96203d7 the stray stayed due while its cancel was in flight, and the second pass sent it again."""
        e, clock, _, x = make_engine()
        self.addCleanup(e.ledger.close)
        e.strays.add("0xstray")
        e.stray_until["0xstray"] = clock() + 3600
        gate, calls = asyncio.Event(), []

        async def slow_cancel(ids):
            calls.append(list(ids))
            await gate.wait()
            return Cancelled(canceled=set(ids))
        x.cancel = slow_cancel
        with quiet():
            loop_pass = asyncio.create_task(e.cancel_pass())   # the cancel loop's pass, its stray cancel in flight
            await asyncio.sleep(0)
            stop = asyncio.create_task(e.emergency())           # the operator's 🛑 meanwhile
            for _ in range(5):
                await asyncio.sleep(0)
            gate.set()
            await asyncio.gather(loop_pass, stop)
        self.assertEqual(sum(c.count("0xstray") for c in calls), 1)      # was: 2
        self.assertEqual(e.strays, set())

    @NEEDS_SDK
    async def test_cancel_all_then_the_posts_200_is_not_a_late_answer(self):
        """PREOPEN_KEY_EXCLUSIVE=on, 🛑 while a POST is in flight: cancel_all cancels its orders (the CLOB had booked
        them) and marks them gone. On 96203d7 the POST's 200 coming back then was reported as 应答来得太晚, its
        orders taken for strays and cancelled again."""
        clock = Clock()
        fake, pub = e2e.FakeClob(clock), FakePublic(clock)
        fake.list_positions = lambda **kw: e2e.Pages([])
        fake.know(pub.list_window("btc", T0 + 1800))
        s = settings(PREOPEN_KEY_EXCLUSIVE="on")
        e, *_ = make_engine(s, clock=clock, exchange=e2e.adapter(fake, s), public=pub)
        self.addCleanup(e.ledger.close)
        await e.account_once()
        await e.discover()
        gate, post = asyncio.Event(), fake.post_orders

        async def slow_post(orders):
            answer = await post(orders)   # booked: the orders rest
            await gate.wait()             # ...and the answer is on its way
            return answer
        fake.post_orders = slow_post
        placing = asyncio.create_task(drain(e))
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertEqual(len(fake.live()), 2)
        with quiet():
            await e.emergency()
            gate.set()
            await placing
        self.assertEqual((fake.cancel_alls, fake.live()), (1, []))
        self.assertEqual([t for _, t in e.errors if "应答来得太晚" in t], [])  # was: both orders, as late answers
        self.assertEqual(e.strays, set())


# ---------------------------------------------------------------- P3-12: the WAL file
class WalSizeTest(unittest.TestCase):
    def test_the_wal_file_shrinks_back_after_a_big_write(self):
        """One big write (a take-over of thousands of records) grows the WAL file past 8 MB. On 96203d7 it kept that
        size for good: checkpointed and reused, never truncated."""
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "l.sqlite3")
            led = Ledger(path)
            try:
                big = [{"key": f"k{i}", "slug": mk.slug_of("btc", T0 + 300 * i), "start": T0 + 300 * i,
                        "phase": "active", "orders": {s: {"state": "open", "id": f"0x{i:064x}", "note": "x" * 2000}
                                                      for s in ("up", "down")}}
                       for i in range(2500)]
                led.save_many(big)
                peak = os.path.getsize(path + "-wal")
                self.assertGreater(peak, 10 * 2**20)
                for i in range(5):                        # then ordinary small writes: a record that changed
                    led.save_many([{**big[i], "phase": "closing"}])
                after = os.path.getsize(path + "-wal")
            finally:
                led.close()
        self.assertLess(after, peak)
        self.assertLessEqual(after, 8 * 2**20)                            # was: the peak, 11.2 MB


# ---------------------------------------------------------------- P0-3: the review
class ReviewCopiesTest(unittest.IsolatedAsyncioTestCase):
    async def test_one_review_copies_the_working_set_once(self):
        """review_reader() copies every working record, on the event loop. On 96203d7 one review on the page made two
        copies."""
        e, _, pub, _ = make_engine()
        self.addCleanup(e.ledger.close)
        pub.list_window("btc", T0 + 1800)
        await tick(e)
        calls, real = [], e.review_reader
        e.review_reader = lambda: (calls.append(1), real())[1]
        with tempfile.TemporaryDirectory() as d:
            out = await Console(e, {}, Path(d) / "c.json", {}).review({"range": "all"})
        self.assertNotIn("error", out)
        self.assertEqual(len(calls), 1)                                   # was: 2


if __name__ == "__main__":
    unittest.main()

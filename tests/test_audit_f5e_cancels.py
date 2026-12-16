"""f5e3843 audit, the cancel path (group 3): each finding that held, with its case. Each case fails on f5e3843 (and on
b29ed44, whose engine is the same), but the ones whose name says "kept": what a fix must not take away, true there too.

F03     the hashes of sends judged refused (ghosts): the 50 soonest refused in other words kept every place pass after
        pass; a withdrawal asked 50 of them in 5 s, 606 needing a minute.
gone    an order the lists judged off the book, cancelled at its cancel time all the same: marked done before the cancel
        was sent (one 429 or 502 and never asked again), and a failed read's mark ran past the cancel time.
exit    a withdrawal (the exit, 🛑, a switch to paper) sent every order in one call: past its deadline and Railway's
        SIGKILL at the deployment's scale, none marked cancelled till the end.
expiry  an open order whose cancel was refused was asked every 2 s past its signed expiry.
risk    a risk stop withdrew the side pairing an order bought but for a hair, still resting."""
import asyncio
import contextlib
import types
import unittest
from decimal import Decimal as D
from unittest import mock

from helpers import T0, drain, make_engine, settings, tick

from preopen import engine as eng
from preopen import markets as mk
from preopen.exchange import Cancelled, Throttled


def quiet():
    """The engine's warnings (a refused cancel, a pause) kept out of the test output; e.errors still has them."""
    return mock.patch.object(eng.LOG, "warning")


def quotes(e, slug=None):
    return sorted((q for q in e.ledger.rows.values() if slug is None or q["slug"] == slug),
                  key=lambda q: (q["start"], q["coin"], q["level"], q["attempt"]))


async def placed(e, pub, coin="btc", start=T0 + 1800):
    """A window listed and quoted: its one record, both orders resting."""
    m = pub.list_window(coin, start)
    await e.account_once()
    await e.discover()
    await drain(e)
    (q,) = quotes(e, m["slug"])
    assert all(o["state"] == "open" for o in q["orders"].values()), q
    return m, q


def lists_without(x, hidden):
    """open_orders() that leaves `hidden` out (a list read page by page while orders come and go)."""
    real = x.open_orders

    async def open_orders():
        return [r for r in await real() if r.id not in hidden]
    return open_orders


async def left_out_twice(e, clock, x, oid):
    """Two lists in a row leave a resting order out: judged off the book (gone, off_list), its final read pending."""
    x.open_orders = lists_without(x, {oid})
    await e.account_once()
    clock.advance(5)
    await e.account_once()
    del x.open_orders


def ghosts(e, n, start):
    """`n` hashes of sends judged refused, none answered yet, their windows starting a second apart from `start`."""
    hs = []
    for i in range(n):
        h = "0x%064x" % (i + 1)
        t = start + i
        e.ghosts[h] = {"start": t, "slug": mk.slug_of("btc", t - t % 300), "side": "up", "price": "0.49", "shares": "10",
                       "record": None}
        hs.append(h)
    return hs


async def no_reads(todo):   # the answered ghosts' reads (their own task) are not what these cases are about
    return None


class Clocked:
    """engine.py's `asyncio`, its sleep() moving the test clock instead of waiting: a withdrawal's pauses run on it."""

    def __init__(self, clock):
        self.clock = clock

    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, seconds, result=None):
        self.clock.advance(max(0.0, float(seconds)))
        await asyncio.sleep(0)
        return result


@contextlib.contextmanager
def on_the_test_clock(clock):
    """A withdrawal's deadline (time.monotonic) and its pauses on the test clock."""
    with mock.patch.object(eng, "asyncio", Clocked(clock)), \
            mock.patch.object(eng, "time", types.SimpleNamespace(monotonic=clock, time=clock)):
        yield


class CancelBucket:
    """The cancel bucket as LiveExchange keeps it (RATE a second, BURST at most, a chunk of BURST a DELETE /orders): a
    take moves the test clock by the wait."""

    def __init__(self, clock, rate, burst):
        self.clock, self.rate, self.burst = clock, rate, burst
        self.tokens, self.at = float(burst), clock()

    def take(self, n):
        now = self.clock()
        self.tokens, self.at = min(self.burst, self.tokens + (now - self.at) * self.rate), now
        if self.tokens < n:
            self.clock.advance((n - self.tokens) / self.rate)
            self.tokens, self.at = float(n), self.clock()
        self.tokens -= n


# ---------------------------------------------------------------- F03: the ghosts
class GhostRotationTest(unittest.IsolatedAsyncioTestCase):
    async def test_ghosts_refused_in_other_words_do_not_keep_every_place(self):
        """80 ghosts, the 50 soonest refused each time in words that do not say off the book (NEX's internal error
        "could not cancel order"), the others answered "order not found". On f5e3843 the 50 took every place pass after
        pass: three passes asked 50 of the 80, the 30 behind them never till their windows opened."""
        e, clock, pub, x = make_engine()
        hs = ghosts(e, 80, clock.t + 3600)
        refused, asked = set(hs[:50]), []

        async def cancel(ids):
            asked.append(list(ids))
            return Cancelled(not_canceled={h: "could not cancel order" if h in refused else "order not found" for h in ids})
        x.cancel, e.read_answered_ghosts = cancel, no_reads
        e.ghost_at = 0.0
        for _ in range(3):
            await e.ghost_pass(clock.t, wait=False)
            clock.advance(eng.SWEEP_EVERY_S)
        self.assertEqual({h for ids in asked for h in ids}, set(hs))      # was: the 50 refused only
        self.assertTrue(all(sum(h in ids for ids in asked) >= 2 for h in refused))   # the refused asked again
        self.assertTrue(all(len(ids) <= eng.GHOST_CANCEL_MAX for ids in asked))
        self.assertEqual(sum(1 for g in e.ghosts.values() if not g.get("answered")), 50)

    async def test_kept_a_refused_ghost_is_asked_at_every_pass_when_there_is_room(self):
        """Kept: fewer ghosts than a pass asks, each refused every time, each asked at every pass."""
        e, clock, pub, x = make_engine()
        hs = ghosts(e, 10, clock.t + 3600)
        asked = []

        async def cancel(ids):
            asked.append(sorted(ids))
            return Cancelled(not_canceled={h: "could not cancel order" for h in ids})
        x.cancel, e.read_answered_ghosts = cancel, no_reads
        e.ghost_at = 0.0
        for _ in range(3):
            await e.ghost_pass(clock.t, wait=False)
            clock.advance(eng.SWEEP_EVERY_S)
        self.assertEqual(asked, [sorted(hs)] * 3)


class GhostWithdrawalTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_withdrawal_asks_every_ghost_within_its_deadline(self):
        """A switch to paper (30 s) with 606 ghosts (12-16: an exchange pause of 52 minutes left that many), the cancel
        bucket at its default 60 a second. On f5e3843 its passes, a second apart, asked 50 once in 5 s: 300 asked by
        the deadline, 306 left to rest unanswered and the switch refused."""
        e, clock, pub, x = make_engine()
        hs = ghosts(e, 606, clock.t + 3600)
        bucket, asked = CancelBucket(clock, e.s.cancel_rate, e.s.cancel_burst), []

        async def cancel(ids):
            asked.append(list(ids))
            bucket.take(len(ids))
            return Cancelled(not_canceled={h: "order not found" for h in ids})
        x.cancel, e.read_answered_ghosts = cancel, no_reads
        with on_the_test_clock(clock):
            left = await e.withdraw_all("切换到模拟盘", deadline_s=30)
        self.assertEqual({h for ids in asked for h in ids}, set(hs))      # was: 300 of them
        self.assertEqual(left, 0)                                         # was: 306
        self.assertTrue(all(len(ids) <= eng.GHOST_CANCEL_MAX for ids in asked))

    async def test_kept_a_ghost_in_flight_is_not_sent_again_by_a_withdrawal(self):
        """The cancel loop's ghost cancel in flight when 🛑 runs a pass of its own (a withdrawal's passes ask the ghosts
        whatever the last pass's time): the ghosts in flight are not sent a second time."""
        e, clock, pub, x = make_engine()
        hs = ghosts(e, 3, clock.t + 3600)
        gate, calls = asyncio.Event(), []

        async def slow_cancel(ids):
            calls.append(list(ids))
            await gate.wait()
            return Cancelled(not_canceled={h: "order not found" for h in ids})
        x.cancel, e.read_answered_ghosts = slow_cancel, no_reads
        e.ghost_at = 0.0
        with quiet():
            loop_pass = asyncio.create_task(e.cancel_pass())   # the cancel loop's pass, its ghost cancel in flight
            for _ in range(3):
                await asyncio.sleep(0)
            stop = asyncio.create_task(e.emergency())
            for _ in range(5):
                await asyncio.sleep(0)
            gate.set()
            await asyncio.gather(loop_pass, stop)
        self.assertEqual(sorted(h for c in calls for h in c), sorted(hs))   # each once


# ---------------------------------------------------------------- gone: an order the lists left out, at its cancel time
FIRST_ANSWERS = ("429", "502", "unanswered", "could not cancel order")


async def first_answer(kind, ids):
    """The first cancel at the cancel time answered `kind`: a 429 (refused before processing), a 502, a chunk left
    unanswered, or NEX's internal error for each order (docs: check the order's state before retrying)."""
    if kind == "429":
        raise Throttled("429 Too Many Requests", 1.0)
    if kind == "502":
        raise RuntimeError("DELETE /orders: 502 Bad Gateway")
    if kind == "unanswered":
        return Cancelled(unanswered=set(ids), error="502 Bad Gateway")
    return Cancelled(not_canceled={i: kind for i in ids})


class GoneCancelTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_failed_cancel_of_an_order_the_lists_left_out_is_asked_again(self):
        """Two lists left out an order that rested, 30 s before its cancel time, and its reads fail. Its cancel at the
        cancel time fails once. On f5e3843 it was marked done before it was sent: never asked again, it rested to its
        expiry."""
        for kind in FIRST_ANSWERS:
            with self.subTest(first=kind):
                e, clock, pub, x = make_engine()
                m, q = await placed(e, pub)
                up = q["orders"]["up"]["id"]
                cancel_at = q["start"] - e.s.cancel_s
                clock.t = cancel_at - 30
                await left_out_twice(e, clock, x, up)
                self.assertEqual((q["orders"]["up"]["state"], q["orders"]["up"].get("off_list")), ("gone", True))
                x.fail_read = RuntimeError("GET /data/order: 502")   # its reads fail throughout
                real, first = x.cancel, [True]

                async def cancel(ids):
                    if up in ids and first[0]:
                        first[0] = False
                        return await first_answer(kind, ids)
                    return await real(ids)
                x.cancel = cancel
                clock.t = cancel_at
                with quiet():
                    while clock.t < cancel_at + 10:
                        await e.cancel_pass()
                        await e.reconcile_pass()
                        clock.advance(1)
                self.assertFalse(first[0])
                self.assertNotIn(up, x.book)                              # was: resting to its expiry
                self.assertTrue(q["orders"]["up"].get("gone_cancel"))
                sent = sum(c.count(up) for c in x.cancel_calls)
                self.assertEqual(sent, 1)                                 # answered: not asked again

    async def test_kept_an_answered_cancel_of_such_an_order_is_not_sent_again(self):
        """Kept: answered "order not found" (it was off the book after all), it is not asked again."""
        e, clock, pub, x = make_engine()
        m, q = await placed(e, pub)
        up = q["orders"]["up"]["id"]
        cancel_at = q["start"] - e.s.cancel_s
        clock.t = cancel_at - 30
        await left_out_twice(e, clock, x, up)
        x.fail_read = RuntimeError("GET /data/order: 502")
        x.cancel_elsewhere([up])                                          # it had left the book
        clock.t = cancel_at
        with quiet():
            while clock.t < cancel_at + 10:
                await e.cancel_pass()
                await e.reconcile_pass()
                clock.advance(1)
        self.assertEqual(sum(c.count(up) for c in x.cancel_calls), 1)

    async def test_a_failed_read_before_the_cancel_time_is_read_again_at_it(self):
        """Such an order's read fails 3 s before the cancel time: read again at the cancel time (read_retry). On f5e3843
        the read's own mark, 15 s on, held it to 12 s past the cancel time."""
        e, clock, pub, x = make_engine()
        m, q = await placed(e, pub)
        up = q["orders"]["up"]["id"]
        cancel_at = q["start"] - e.s.cancel_s
        clock.t = cancel_at - 40
        await left_out_twice(e, clock, x, up)
        reads = []

        async def order(oid):
            if oid == up:
                reads.append(clock.t - cancel_at)
            raise RuntimeError("GET /data/order: 502")
        x.order = order
        clock.t = cancel_at - 3
        with quiet():
            await e.reconcile_pass()
            while clock.t < cancel_at + 14:
                clock.advance(1)
                await e.cancel_pass()
                await e.reconcile_pass()
        self.assertEqual(reads[0], -3)
        self.assertLessEqual(reads[1], 1)                                 # was: 12

    async def test_a_read_found_resting_does_not_hold_back_the_read_after_its_cancel(self):
        """Such an order read 2 s before the cancel time, found resting, and cancelled at the cancel time: its final read
        comes FINAL_DELAY_S after the cancel. On f5e3843 the earlier read's mark held it to 13 s."""
        e, clock, pub, x = make_engine()
        m, q = await placed(e, pub)
        up = q["orders"]["up"]["id"]
        cancel_at = q["start"] - e.s.cancel_s
        clock.t = cancel_at - 12
        await left_out_twice(e, clock, x, up)
        reads, real = [], x.order

        async def order(oid):
            if oid == up:
                reads.append(clock.t - cancel_at)
            return await real(oid)
        x.order = order
        clock.t = cancel_at - 2
        await e.reconcile_pass()
        self.assertEqual(q["orders"]["up"]["state"], "open")              # it rests: an order like the others
        clock.t = cancel_at
        await e.cancel_pass()
        self.assertEqual(q["orders"]["up"]["state"], "gone")              # cancelled at its cancel time
        while clock.t < cancel_at + 14:
            clock.advance(1)
            await e.reconcile_pass()
        self.assertEqual(reads[0], -2)
        self.assertLessEqual(reads[1], eng.FINAL_DELAY_S + 1)            # was: 13
        self.assertEqual(q["orders"]["up"]["state"], "final")


# ---------------------------------------------------------------- exit: a withdrawal at scale
RATE = BURST = 10    # the cancel bucket: 10 a second, a chunk of 10 (the deployment's 60 and 100, smaller)
MANY = {"PREOPEN_CANCEL_RATE": RATE, "PREOPEN_CANCEL_BURST": BURST, "PREOPEN_LEVELS": "48x10,47x10,46x10"}


class WithdrawalTest(unittest.IsolatedAsyncioTestCase):
    async def resting(self):
        """btc and eth, every window of the hour, four levels: 176 orders resting, none near its cancel time; the
        cancel bucket on the test clock, each call logged with the ids the ledger had marked cancelled by then."""
        e, clock, pub, x = make_engine(settings(**MANY), balance="100000")
        for coin in e.s.coins:
            for t in mk.window_starts(clock(), e.ms(coin), coin):
                if t > clock() + 300:
                    pub.list_window(coin, t)
        await e.account_once()
        await e.discover()
        await drain(e)
        orders = [o for q in e.ledger.rows.values() for o in q["orders"].values() if o["state"] == "open"]
        self.assertGreater(len(orders), 15 * RATE)
        bucket, real, self.calls = CancelBucket(clock, RATE, BURST), x.cancel, []

        async def cancel(ids):
            done = {i for c in x.cancel_calls for i in c}
            self.calls.append((len(ids), sum(1 for o in orders if o["id"] in done and o["state"] == "open")))
            for k in range(0, len(ids), BURST):   # LiveExchange: a chunk a DELETE /orders, the bucket taken for each
                bucket.take(len(ids[k:k + BURST]))
            return await real(ids)
        x.cancel = cancel
        return e, clock, x, orders

    async def test_the_exit_stops_at_its_deadline_each_cancel_marked(self):
        """PREOPEN_CANCEL_ON_EXIT=on: the exit's withdrawal, its deadline 5 s here (30 s in wind_down, Railway's SIGKILL
        60 s after the SIGTERM). On f5e3843 it sent every order in one call: 17 s here (at the deployment's 14,600
        orders, four minutes), none marked cancelled till it returned."""
        e, clock, x, orders = await self.resting()
        began = clock.t
        with on_the_test_clock(clock), quiet():
            left = await e.withdraw_all("程序退出", deadline_s=5)
        self.assertLessEqual(clock.t - began, 5 + 1.5)                   # was: 17 s
        self.assertTrue(all(n <= RATE for n, _ in self.calls))           # was: one call of them all
        self.assertEqual(max(unmarked for _, unmarked in self.calls), 0)  # each answered call marked before the next
        cancelled = {i for c in x.cancel_calls for i in c}
        self.assertEqual({o["id"] for o in orders if o["state"] == "gone"}, cancelled)
        self.assertEqual(left, len(orders) - len(cancelled))
        self.assertGreater(len(cancelled), 0)

    async def test_the_emergency_answers_at_once_and_the_cancel_loop_does_the_rest(self):
        """🛑 with the same orders resting. On f5e3843 its pass sent them all in one call: the page waited 17 s for its
        answer (at the deployment's scale four minutes). Now one pass's worth, the cancel loop the rest at the bucket's
        rate."""
        e, clock, x, orders = await self.resting()
        began = clock.t
        with quiet():
            text = await e.emergency()
            self.assertLessEqual(clock.t - began, 1.5)                   # was: 17 s
            self.assertIn("撤单循环继续", text)
            self.assertIn("撤单循环继续（每秒撤约", text)           # how long the rest take (minutes at the deployment's scale)
            while x.book and clock.t < began + 60:                       # cancel_loop's own schedule
                await e.cancel_pass()
                clock.advance(e.cancel_wait())
        self.assertEqual(x.book, {})
        self.assertLessEqual(clock.t - began, len(orders) / RATE + 5)     # at about the bucket's rate
        self.assertEqual({o["state"] for o in orders}, {"gone"})

    async def test_kept_a_withdrawal_given_the_time_cancels_everything(self):
        """Kept: a withdrawal whose deadline leaves the bucket time for every order cancels them all, at about the
        bucket's rate, and returns 0."""
        e, clock, x, orders = await self.resting()
        began = clock.t
        with on_the_test_clock(clock), quiet():
            left = await e.withdraw_all("切换到模拟盘", deadline_s=60)
        self.assertEqual((left, x.book), (0, {}))
        self.assertLessEqual(clock.t - began, len(orders) / RATE + 5)


# ---------------------------------------------------------------- expiry: an open order past its signed expiry
class PastExpiryTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_refused_cancel_is_not_asked_every_2_s_past_the_orders_expiry(self):
        """An order's cancel refused in words that do not say off the book, again and again (the lists not read
        meanwhile). On f5e3843 it was asked every 2 s past its signed expiry, ahead of the cancels due: now once in
        RETRY_MAX_S there (an answer saying it is off the book is still taken)."""
        e, clock, pub, x = make_engine()
        m, q = await placed(e, pub)
        sent = []

        async def cancel(ids):
            sent.append(clock.t)
            return Cancelled(not_canceled={i: "service busy" for i in ids})
        x.cancel = cancel
        cancel_at, expired = q["start"] - e.s.cancel_s, float(q["expiration"]) + eng.EXPIRED_MARGIN_S
        clock.t = cancel_at
        with quiet():
            while clock.t < expired + 60:
                await e.cancel_pass()
                clock.advance(1)
        self.assertEqual(len([t for t in sent if t >= expired]), 1)       # was: 30, every 2 s
        self.assertGreater(len([t for t in sent if t < expired]), 10)     # kept: asked every 2 s till then

    async def test_kept_an_order_past_its_expiry_is_asked_once_to_learn_its_end(self):
        """Kept: an order still open in its record past its expiry (the bot stopped meanwhile, or a paper order: the
        paper book does not expire them) is cancelled at the first pass, the answer taking it off the book."""
        e, clock, pub, x = make_engine()
        m, q = await placed(e, pub)
        clock.t = float(q["expiration"]) + 600
        await e.cancel_pass()
        self.assertEqual({o["state"] for o in q["orders"].values()}, {"gone"})
        self.assertEqual(x.book, {})


# ---------------------------------------------------------------- risk: an order bought but for a hair
class RiskHairTest(unittest.IsolatedAsyncioTestCase):
    async def window(self, bought):
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc", PREOPEN_MAX_EXPOSURE_USD="4"))
        pub.list_window("btc", T0 + 1800)
        await tick(e)
        (q,) = quotes(e)
        x.fill(q["orders"]["up"]["id"], D(bought))
        await tick(e, 10)
        self.assertEqual(D(q["orders"]["up"]["filled"]), D(bought))
        self.assertTrue(e.risk_hold())
        return e, x, q

    async def test_a_risk_stop_keeps_the_side_pairing_an_order_bought_but_for_a_hair(self):
        """Up bought 9.95 of 10 and still resting for the last 0.05 (takers buy by the dollar), the exposure limit
        reached. On f5e3843 the risk stop withdrew the record, both sides: the 9.95 left one-sided for 0.05 of risk."""
        e, x, q = await self.window("9.95")
        self.assertEqual(q["phase"], "active")                            # was: withdrawn (风控), both sides cancelled
        self.assertIn(q["orders"]["down"]["id"], x.book)                  # the side that pairs it rests on
        self.assertEqual(q["orders"]["up"]["state"], "open")              # ...and its last 0.05

    async def test_kept_one_with_more_than_a_hair_left_is_withdrawn(self):
        """Kept: 9 of 10 bought, 1 left that could add to the one-sided shares: the record is withdrawn (both sides)."""
        e, x, q = await self.window("9")
        self.assertEqual(q["phase"], "closing")
        self.assertNotIn(q["orders"]["down"]["id"], x.book)


if __name__ == "__main__":
    unittest.main()

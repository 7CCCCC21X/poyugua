"""12-17 queue review, item 3: a market's first request in milliseconds (the announcement's delivery, heard to asked,
asked to sent, sent to answered) and the event loop's lateness, in 🩺 — measured before anything more is changed for
speed."""
import time
import unittest
from decimal import Decimal as D

from helpers import T0, drain, make_engine, settings, unpark

from preopen import engine as eng
from preopen import markets as mk
from preopen.exchange import OrderSpec, Placed

try:
    from test_exchange import accepted, live
except (ImportError, unittest.SkipTest):  # the SDK is in the image; a light checkout without it skips the stamps' test
    live = None

ENV = {"PREOPEN_MARKETS": "btc,eth", "PREOPEN_AHEAD_MINUTES": "60"}


class LagTest(unittest.TestCase):
    def test_kept_by_the_second(self):
        e, *_ = make_engine(settings(**ENV))
        self.assertEqual(e.lag_text(), "")
        now = time.monotonic()
        e.note_lag(now, 3)
        e.note_lag(now, 45)                       # the same second: its longest, one stall
        e.note_lag(now, -1)                       # early: no lateness
        e.note_lag(now + 1, 130)
        e.note_lag(now + 1, 25)
        self.assertEqual([lag[1:] for lag in e.lags], [[45, 1], [130, 2]])
        self.assertEqual([round(ms) for _, ms in e.lag_marks], [3, 45, 130, 25])   # under a millisecond: not kept
        self.assertEqual(e.lag_max(now - 0.1, now + 0.01), 45)
        self.assertEqual(e.lag_max(now - 0.1, now + 2), 130)
        self.assertEqual(e.lag_max(now + 0.5, now + 0.95), 130)   # held the loop from now + 0.87 to now + 1
        self.assertEqual(e.lag_max(now + 0.2, now + 0.5), 0)      # the same seconds, no stall meanwhile
        self.assertEqual(e.lag_max(now + 5, now + 9), 0)
        self.assertEqual(e.lag_text(), "最近 10 分钟最长卡 130 毫秒，超过 20 毫秒 3 次（卡着的时候新开盘的第一张单要等它）")
        self.assertIn("⚠️ 主循环：最近 10 分钟最长卡 130 毫秒", e.check_text())
        e.lags.clear()
        e.note_lag(now, 4)
        self.assertIn("✅ 主循环：最近 10 分钟最长卡 4 毫秒（", e.check_text())

    def test_old_seconds_are_not_counted(self):
        e, *_ = make_engine(settings(**ENV))
        e.note_lag(time.monotonic() - eng.LAG_KEPT_S - 5, 500)
        self.assertEqual(e.lag_text(), "")


class TimingTest(unittest.TestCase):
    def test_the_parts(self):
        e, *_ = make_engine(settings(**ENV))
        asked = time.monotonic()
        e.heard["s"] = (asked - 0.004, 0.085)
        e.note_lag(asked - 1, 300)                     # a second before: not this request's
        e.note_lag(asked + 0.05, 12)                   # while it waited for its answer
        answers = [Placed("q/up", "open", sent_at=asked + 0.003, answered_at=asked + 0.123),
                   Placed("q/down", "open", sent_at=asked + 0.003, answered_at=asked + 0.125)]
        self.assertEqual(e.timing("s", asked, answers), {"heard": 4, "deliver": 85, "wait": 3, "rtt": 122, "lag": 12})
        e.heard["s"] = (asked - 30, None)              # heard long before: that request was not the announcement's
        self.assertEqual(e.timing("s", asked, answers), {"wait": 3, "rtt": 122, "lag": 12})
        self.assertEqual(e.timing("t", asked, [Placed("q/up", "open")]), {})   # paper, not announced: nothing to time
        self.assertEqual(eng.ms_text({"deliver": 85, "heard": 4, "wait": 3, "rtt": 122, "lag": 12}),
                         "；毫秒：广播 85，下单 4，发出 3，答复 122，卡 12")
        self.assertEqual(eng.ms_text(None), "")


class OpeningTest(unittest.IsolatedAsyncioTestCase):
    async def test_an_announced_opening_is_timed_in_its_line(self):
        e, clock, pub, x = make_engine(settings(**ENV))
        start = T0 + 1800
        for coin in ("btc", "eth"):
            m = pub.list_window(coin, start, created=clock.t - 80, accepting=None, active=False)
            pub.not_accepting.add(m["conditionId"])
        await e.account_once()
        await e.discover()
        await drain(e)
        pub.not_accepting.clear()
        unpark(e)
        await drain(e)                                             # seen open: the fixed wait begins
        btc = mk.slug_of("btc", start)
        e.on_new_market(btc, time.time() - 0.085)                  # announced: sent at once
        await drain(e)
        o = e.openings[btc]
        self.assertEqual(set(o["ms"]), {"deliver", "heard", "lag"})   # a paper order: no request to time
        self.assertAlmostEqual(o["ms"]["deliver"], 85, delta=30)
        line = next(line for line in e.openings_text() if line.lstrip().startswith(mk.window_name("btc", start)))
        self.assertIn("；毫秒：广播 ", line)
        self.assertIn("首单毫秒中位（1 场）：广播送到 ", "\n".join(e.openings_summary()))
        self.assertNotIn("ms", e.openings.get(mk.slug_of("eth", start)) or {})   # not announced: not timed


@unittest.skipIf(live is None, "polymarket-client is not installed")
class StampTest(unittest.IsolatedAsyncioTestCase):
    async def test_each_answer_has_its_requests_times(self):
        x, c = live()
        specs = [OrderSpec(ref=f"q{i // 2}/{'up' if i % 2 == 0 else 'down'}", asset=str(10**70 + i), price=D("0.49"),
                           size=D("10"), expiration=1794624330) for i in range(18)]
        c.answers = [[accepted(f"0x{i + 1:064x}") for i in range(14)], [accepted(f"0x{i + 50:064x}") for i in range(4)]]
        x.wanted = lambda ref: not ref.startswith("q8/")         # the last record withdrawn while it waited: not sent
        got = await x.place(specs)
        first, second, kept_back = got[:14], got[14:16], got[16:]
        self.assertTrue(all(0 < r.sent_at <= r.answered_at for r in first + second))
        self.assertEqual({r.sent_at for r in first} | {r.sent_at for r in second}, {first[0].sent_at, second[0].sent_at})
        self.assertLessEqual(first[0].answered_at, second[0].sent_at)
        self.assertEqual({(r.code, r.sent_at, r.answered_at) for r in kept_back}, {("withdrawn", 0.0, 0.0)})


if __name__ == "__main__":
    unittest.main()

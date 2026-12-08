"""12-08: more deeper levels (19 past the first, a run of them written once: 48-40x20), the cancel one second before the
orders' own expiry at the least (was five), and with many levels the first level first: cancelled first at the cancel
time, sent ahead of the deeper levels waiting at a market's opening."""
import asyncio
import json
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path

from helpers import T0, make_engine, settings, tick

from preopen import config, web
from preopen.console import Console

ENV = {"PREOPEN_MARKETS": "btc,eth", "PREOPEN_AHEAD_MINUTES": "60"}


def prices(levels):
    return [(lv.price * 100, lv.shares) for lv in levels]


class LevelsTest(unittest.TestCase):
    def test_nineteen_deeper_levels_and_no_more(self):
        s = settings(PREOPEN_LEVELS=",".join(f"{48 - i}x10" for i in range(19)))       # 48 down to 30: was "最多再 7 档"
        self.assertEqual(len(s.levels), 20)
        with self.assertRaises(config.ConfigError) as caught:
            settings(PREOPEN_LEVELS=",".join(f"{48 - i}x10" for i in range(20)))
        self.assertIn("最多再 19 档", str(caught.exception))
        with self.assertRaises(config.ConfigError):
            settings(PREOPEN_LEVELS="48-1x5")                                           # a run past the cap: refused too
        own = settings(PREOPEN_MARKET_SETTINGS=json.dumps({"btc": {"PREOPEN_LEVELS": "48-30x10"}}))
        self.assertEqual(len(own.for_market("btc").levels), 20)                          # a market's own levels the same

    def test_a_run_of_levels_written_once(self):
        run = config.parse_levels("49", "10", "48-40x20")
        self.assertEqual(prices(run[1:]), [(D(48 - i), D(20)) for i in range(9)])
        for same in ("40-48x20", "48~40x20", "48～40×20", " 48 - 40 x 20 ", "48x20,47x20，46x20、45x20;44x20 43x20,42-40x20"):
            with self.subTest(raw=same):
                self.assertEqual(config.parse_levels("49", "10", same), run)
        self.assertEqual(prices(config.parse_levels("49", "10", "48.5-46.5x10")[1:]), [(D("48.5"), D(10)), (D("47.5"), D(10)), (D("46.5"), D(10))])
        for bad, said in (("48.5-46x10", "两头要差整数个 1¢"), ("49-45x10", "要低于上一档"), ("48-45x20,45x10", "要低于上一档"),
                          ("48-40", "48-40x20"), ("48-40x2", "范围")):
            with self.subTest(raw=bad), self.assertRaises(config.ConfigError) as caught:
                config.parse_levels("49", "10", bad)
            self.assertIn(said, str(caught.exception))

    def test_the_value_shown_reads_back_as_the_same_levels(self):
        s = settings(PREOPEN_LEVELS="48x20,47x20,46x20,45x20,44x40,43x40,30x10,29x10")
        shown = config.current_values(s)["PREOPEN_LEVELS"]
        self.assertEqual(shown, "48-45x20,44x40,43x40,30x10,29x10")     # three or more 1¢ apart, same shares: one run
        self.assertEqual(settings(PREOPEN_LEVELS=shown).levels, s.levels)
        self.assertEqual(s.levels_text(), "49¢×10、48～45¢×20（4 档）、44¢×40、43¢×40、30¢×10、29¢×10")
        self.assertTrue(config.same_value("PREOPEN_LEVELS", "48x20,47x20,46x20", "48-46x20"))
        self.assertFalse(config.same_value("PREOPEN_LEVELS", "48x20,47x20,46x20", "48-46x21"))
        self.assertFalse(config.same_value("PREOPEN_SHARES", "10", "10.0"))
        page = web.PAGE_HTML.decode()
        self.assertIn('.replace(/[-~～]/, "～").replace(/[x×*]/i, "¢×")', page)   # the page's summary says 48～45¢×20

    def test_a_burst_too_small_says_how_many_levels_fit(self):
        with self.assertRaises(config.ConfigError) as caught:
            settings(PREOPEN_LEVELS="48-30x10", PREOPEN_ORDER_BURST="30")
        self.assertIn("20 档 × 两边 = 40 张", str(caught.exception))
        self.assertIn("现在最多 15 档", str(caught.exception))


class GapTest(unittest.IsolatedAsyncioTestCase):
    def test_the_cancel_may_come_one_second_before_the_expiry(self):
        s = settings(PREOPEN_CANCEL_SECONDS="31", PREOPEN_EXPIRY_SECONDS="30")         # was: at least 5 s apart
        self.assertEqual((s.cancel_s, s.expiry_s), (31, 30))
        with self.assertRaises(config.ConfigError) as caught:
            settings(PREOPEN_CANCEL_SECONDS="30", PREOPEN_EXPIRY_SECONDS="30")
        self.assertIn("至少多 1 秒", str(caught.exception))
        own = settings(PREOPEN_MARKET_SETTINGS=json.dumps({"btc": {"PREOPEN_CANCEL_SECONDS": "11", "PREOPEN_EXPIRY_SECONDS": "10"}}))
        self.assertEqual((own.for_market("btc").cancel_s, own.for_market("btc").expiry_s), (11, 10))
        self.assertIn("至少比到期多 1 秒", dict((k, h) for k, _, h in config.CONTROL_KEYS)["PREOPEN_CANCEL_SECONDS"])

    async def test_a_cancel_time_applied_keeps_the_gap_chosen(self):
        env = {**ENV, "PREOPEN_CANCEL_SECONDS": "31", "PREOPEN_EXPIRY_SECONDS": "30", "PREOPEN_ENTRY_SECONDS": "300"}
        e, *_ = make_engine(config.from_env(env))
        c = Console(e, env, Path(tempfile.mkdtemp()) / "c.json", {})
        ok, text = await c.set_cancel(60, "网页复盘")
        self.assertTrue(ok, text)
        self.assertEqual((e.s.cancel_s, e.s.expiry_s, e.s.entry_s), (60, 59, 300))    # 1 s behind, as chosen (was 5)
        e, *_ = make_engine(config.from_env(ENV))                                      # 60 / 30: 5 s behind, as before
        c = Console(e, ENV, Path(tempfile.mkdtemp()) / "c.json", {})
        ok, text = await c.set_cancel(120, "网页复盘")
        self.assertTrue(ok, text)
        self.assertEqual((e.s.cancel_s, e.s.expiry_s, e.s.entry_s), (120, 115, 300))

    async def test_a_change_that_leaves_the_deepest_cancels_late_says_so(self):
        env = {"PREOPEN_MARKETS": "all", "PREOPEN_AHEAD_MINUTES": "60"}
        e, *_ = make_engine(config.from_env(env))
        c = Console(e, env, Path(tempfile.mkdtemp()) / "c.json", {})
        ok, text = await c.change({"name": "PREOPEN_LEVELS", "value": "48-30x10"})   # 7 markets x 40 orders at one instant
        self.assertTrue(ok, text)
        self.assertIn("同一时刻要撤 280 张单", text)
        self.assertIn("最深的档约晚 3 秒撤", text)
        self.assertEqual(config.cancel_crowd(e.s), (280, 3.0))
        ok, text = await c.change({"name": "PREOPEN_SHARES", "value": "20"})          # no later than it was: not said again
        self.assertTrue(ok, text)
        self.assertNotIn("最深的档", text)
        ok, text = await c.change({"name": "PREOPEN_LEVELS", "value": "48x20"})
        self.assertNotIn("最深的档", text)

    async def test_a_window_one_second_apart_is_cancelled_then_expires(self):
        e, clock, pub, x = make_engine(settings(**ENV, PREOPEN_CANCEL_SECONDS="31", PREOPEN_EXPIRY_SECONDS="30"))
        start = T0 + 1800
        pub.list_window("btc", start)
        await tick(e)
        (q,) = [q for q in e.ledger.rows.values()]
        self.assertEqual(q["expiration"], start - 30 + 60)                             # stated: the CLOB ends it 60 s before
        clock.t = start - 32
        await tick(e)
        self.assertEqual(q["phase"], "active")
        clock.t = start - 31
        await tick(e)
        self.assertEqual((q["phase"], q["reason"]), ("closing", "到点撤单"))
        self.assertEqual(sorted(x.cancel_calls[-1]), sorted(o["id"] for o in q["orders"].values()))


class FirstLevelFirstTest(unittest.IsolatedAsyncioTestCase):
    async def test_twenty_levels_rest_and_each_window_is_cancelled_first_level_first(self):
        e, clock, pub, x = make_engine(settings(**ENV, PREOPEN_LEVELS="48-30x10"))
        start = T0 + 1800
        pub.list_window("btc", start)
        pub.list_window("eth", start)
        await tick(e)
        records = list(e.ledger.rows.values())
        self.assertEqual(sorted(int(q["level"]) for q in records if q["coin"] == "btc"), list(range(20)))
        self.assertTrue(all(o["state"] == "open" for q in records for o in q["orders"].values()))
        level_of = {o["id"]: int(q["level"]) for q in records for o in q["orders"].values()}
        clock.t = start - 60
        await tick(e)
        asked = [level_of[i] for i in x.cancel_calls[-1]]
        self.assertEqual(len(asked), 80)
        self.assertEqual(asked, sorted(asked))          # both markets' first levels, then their second ... (was: window by window)

    def test_a_levels_value_written_another_way_is_no_settings_change(self):
        e, *_ = make_engine(settings(**ENV, PREOPEN_LEVELS="48x20,47x20,46x20"))
        before = config.current_values(e.s)
        self.assertEqual(before["PREOPEN_LEVELS"], "48-46x20")
        before["PREOPEN_LEVELS"] = "48x20,47x20,46x20"                                  # as it was kept before 12-08
        e.put("settings_now", json.dumps(before, ensure_ascii=False))
        n = len(e.settings_log)
        e.note_settings(e.s, "重启")
        self.assertEqual(len(e.settings_log), n)        # the review's 上次更新起 does not move for how it is written
        e.note_settings(settings(**ENV, PREOPEN_LEVELS="48x20,47x20"), "网页")
        self.assertEqual(e.settings_log[-1]["changes"], [["PREOPEN_LEVELS", "48-46x20", "48x20,47x20"]])


try:
    from test_exchange import FakeClient, accepted, live
except (ImportError, unittest.SkipTest):  # the SDK is in the image; a light checkout without it skips this
    live = None


@unittest.skipIf(live is None, "polymarket-client is not installed")
class SenderTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_first_level_goes_ahead_of_deeper_levels_waiting(self):
        from preopen.exchange import OrderSpec

        def window(name, levels):
            out = []
            for i in levels:
                for side in ("up", "down"):
                    spec = OrderSpec(ref=f"{name}{i}/{side}", asset=str(10**70 + hash((name, i, side)) % 10**9),
                                     price=D("0.40"), size=D("10"), expiration=1794624330)
                    spec.level = i                    # the window's level (set so on the code before 12-08 too)
                    out.append(spec)
            return out
        x, c = live()
        gate = asyncio.Event()
        real = FakeClient.post_orders

        async def post(orders):
            if not c.posted:
                c.posted.append(list(orders))
                await gate.wait()
                return [accepted(f"0x{i:064x}") for i in range(len(orders))]
            return await real(c, orders)
        c.post_orders = post
        c.answers = [[accepted(f"0x{100 + i:064x}") for i in range(14)] for _ in range(4)]
        first = asyncio.create_task(x.place(window("A", [0])))          # its POST in flight
        for _ in range(10):
            await asyncio.sleep(0)
        deep = asyncio.create_task(x.place(window("B", range(1, 8))))   # another market's deeper levels: 14 orders, waiting
        for _ in range(10):
            await asyncio.sleep(0)
        opening = asyncio.create_task(x.place(window("C", [0])))        # a market just opened: its first level
        for _ in range(10):
            await asyncio.sleep(0)
        gate.set()
        await asyncio.gather(first, deep, opening)
        sent = [sorted({o.token_id for o in batch}) for batch in c.posted]
        self.assertEqual(sent[1], sorted({str(s.asset) for s in window("C", [0])}))   # was: behind B's 14 orders
        self.assertEqual(sent[2], sorted({str(s.asset) for s in window("B", range(1, 8))}))


if __name__ == "__main__":
    unittest.main()

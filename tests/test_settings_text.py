"""What a settings change and the status say (11-29: weekend off withdrew the weekend's windows, and the message said
"5661 场 … 撤掉后按新设置重挂": levels counted as windows, and windows that are not quoted again said to be; the status
counted the orders being withdrawn as resting: "383 场 8972 张单，合计 $189,547")."""
import json
import tempfile
import unittest
from pathlib import Path

from helpers import T0, Clock, make_engine, settings, tick

from preopen import markets as mk
from preopen.console import Console

FRIDAY_2335 = T0 + 13 * 3600 + 5 * 60   # Beijing 23:35, the weekend 25 minutes on (Saturday 00:00)
ENV = {"PREOPEN_MARKETS": "btc", "PREOPEN_AHEAD_MINUTES": "60", "PREOPEN_LEVELS": "45x20"}


class SettingsChangeTest(unittest.IsolatedAsyncioTestCase):
    async def quoted(self, **extra):
        env = {**ENV, **extra}
        e, clock, pub, x = make_engine(settings(**env), clock=Clock(FRIDAY_2335))
        starts = mk.window_starts(clock.t, e.s)
        pub.list_range(["btc"], starts)
        await tick(e)
        await tick(e, 1)
        c = Console(e, env, Path(tempfile.mkdtemp()) / "c.json", {})
        return e, c, starts

    async def test_by_window_and_whether_quoted_again(self):
        e, c, starts = await self.quoted()
        weekend = [t for t in starts if mk.on_weekend(t)]
        friday = [t for t in starts if not mk.on_weekend(t)]
        self.assertTrue(weekend and friday)
        self.assertEqual(e.counts()["windows"], len(starts))                        # two levels a window, all resting
        ok, text = await c.change({"name": "PREOPEN_WEEKEND", "value": "off"})
        self.assertTrue(ok, text)
        self.assertIn(f"；{len(weekend)} 场撤掉、不再挂（周末不挂）", text)        # windows, not their levels
        self.assertNotIn("重挂", text)                                                # the weekend's are not quoted again
        status = e.status_text()
        self.assertIn(f"挂着：{len(friday)} 场 {4 * len(friday)} 张单", status)       # what rests, apart from
        self.assertIn(f"另有 {4 * len(weekend)} 张正在撤", status)                    # what is being withdrawn
        r = e.report()
        self.assertEqual((r["resting"] - r["withdrawing"], r["withdrawing"]), (4 * len(friday), 4 * len(weekend)))
        await tick(e, 1)
        self.assertNotIn("正在撤", e.status_text())                                    # gone once cancelled
        ok, text = await c.change({"name": "PREOPEN_EXPIRY_SECONDS", "value": "40"})   # 12-17: what rests stays (its
        self.assertTrue(ok, text)                                                       # queue place), only new orders
        self.assertNotIn("重挂", text)                                                  # take the new expiry
        self.assertNotIn("不再挂", text)
        ok, text = await c.change({"name": "PREOPEN_PRICE_CENTS", "value": "48"})       # every window's first level
        self.assertIn(f"；{len(friday)} 场和新设置不符，撤掉后按新设置重挂", text)
        self.assertNotIn("不再挂", text)

    async def test_a_markets_own_value_equal_to_the_global_one(self):
        e, c, _ = await self.quoted(PREOPEN_WEEKEND="off", PREOPEN_MARKET_SETTINGS=json.dumps({"btc": {"PREOPEN_WEEKEND": "off"}}))
        self.assertIn("单独设置：BTC 现在和全局一样（是单独设的：以后改全局，它不跟着变）", e.status_text())


if __name__ == "__main__":
    unittest.main()

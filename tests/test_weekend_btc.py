"""周末只挂 BTC: PREOPEN_WEEKEND takes on, off or coins (btc): on the weekend (Beijing Saturday 00:00 to Monday 08:00, by
the window's start) those coins' markets alone are quoted, every length; a market's own value stays on/off and wins."""
import json
import tempfile
import unittest
from pathlib import Path

from helpers import T0, Clock, make_engine, settings, tick

from preopen import config
from preopen import markets as mk
from preopen.console import Console

SATURDAY_NOON = T0 + 25 * 3600 + 1800   # Beijing Saturday 12:00 (T0: Friday 10:30)
ENV = {"PREOPEN_MARKETS": "btc,sol,btc:15m", "PREOPEN_AHEAD_MINUTES": "60"}


class ConfigTest(unittest.TestCase):
    def test_on_off_or_the_coins(self):
        s = config.from_env({**ENV, "PREOPEN_WEEKEND": "BTC"})
        self.assertEqual((s.weekend, s.weekend_coins), (False, ("btc",)))
        self.assertEqual([s.for_market(k).quotes_weekend(k) for k in ("btc", "btc:15m", "sol")], [True, True, False])
        self.assertEqual((config.current_values(s)["PREOPEN_WEEKEND"], s.weekend_text()), ("btc", "；周末只挂 BTC"))
        self.assertEqual(config.from_env({**ENV, "PREOPEN_WEEKEND": "off"}).weekend_text(), "；周末不挂")
        own = config.from_env({**ENV, "PREOPEN_WEEKEND": "btc", "PREOPEN_MARKET_SETTINGS": json.dumps(
            {"sol": {"PREOPEN_WEEKEND": "on"}, "btc:15m": {"PREOPEN_WEEKEND": "off"}})})
        self.assertEqual([own.for_market(k).quotes_weekend(k) for k in ("btc", "btc:15m", "sol")], [True, False, True])
        self.assertEqual((own.own_text("btc:15m"), own.own_text("sol")), ("周末不挂", "周末也挂"))   # against the rule
        with self.assertRaisesRegex(config.ConfigError, "SOL 的单独设置：周末只能 on 或 off"):
            config.from_env({**ENV, "PREOPEN_MARKET_SETTINGS": json.dumps({"sol": {"PREOPEN_WEEKEND": "btc"}})})
        with self.assertRaisesRegex(config.ConfigError, "PREOPEN_WEEKEND='abc'"):
            config.from_env({**ENV, "PREOPEN_WEEKEND": "abc"})
        self.assertIn(["btc", "btc 周末只挂 BTC"], config.CONTROL_FORMS["PREOPEN_WEEKEND"]["options"])

    def test_the_weekends_windows_of_btc_alone(self):
        s = config.from_env({**ENV, "PREOPEN_WEEKEND": "btc"})
        starts = {k: mk.window_starts(SATURDAY_NOON, s.for_market(k), k) for k in ("btc", "btc:15m", "sol")}
        self.assertTrue(starts["btc"] and starts["btc:15m"] and all(mk.on_weekend(t) for t in starts["btc"]))
        self.assertEqual(starts["sol"], [])


class EngineTest(unittest.IsolatedAsyncioTestCase):
    async def test_btc_quoted_on_the_weekend_and_the_rest_withdrawn(self):
        e, clock, pub, x = make_engine(settings(**ENV), clock=Clock(SATURDAY_NOON))   # the weekend on
        for key in ("btc", "sol", "btc:15m"):
            for t in mk.window_starts(clock.t, e.ms(key), key):
                pub.list_window(key, t)
        await tick(e)
        await tick(e, 1)
        quoted = {q["coin"] for q in e.ledger.rows.values() if q["phase"] == "active"}
        self.assertEqual(quoted, {"btc", "sol", "btc:15m"})
        c = Console(e, ENV, Path(tempfile.mkdtemp()) / "c.json", {})
        ok, text = await c.change({"name": "PREOPEN_WEEKEND", "value": "btc"})
        self.assertTrue(ok, text)
        sol = len({q["slug"] for q in e.ledger.rows.values() if q["coin"] == "sol"})
        self.assertIn(f"；{sol} 场撤掉、不再挂（周末不挂）", text)                   # SOL's withdrawn, BTC's kept
        self.assertEqual({q["coin"] for q in e.ledger.rows.values() if q["phase"] == "active"}, {"btc", "btc:15m"})
        self.assertIn("300 秒内不新挂；周末只挂 BTC", e.status_text())
        self.assertEqual(e.report()["settings"]["weekend_text"], "；周末只挂 BTC")
        await tick(e, 1)
        await tick(e, 1)
        self.assertFalse(any(q["coin"] == "sol" and q["phase"] == "active" for q in e.ledger.rows.values()))  # not again


if __name__ == "__main__":
    unittest.main()

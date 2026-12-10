"""The 15-minute and 1-hour Up/Down markets beside the 5-minute ones: a market is a coin and a length (key btc, btc:15m,
btc:1h), each on its own grid, settled after its own end, with its own strategy where set (PREOPEN_MARKET_SETTINGS)."""
import json
import unittest
from decimal import Decimal as D

from helpers import T0, Clock, FakePublic, make_engine, settings, tick
from test_review_basis import rec

from preopen import config, journal
from preopen import markets as mk

START = T0 + 1800   # on the 5-minute, 15-minute and hourly grids alike
OWN = {"btc:15m": {"PREOPEN_PRICE_CENTS": "45", "PREOPEN_CANCEL_SECONDS": "120", "PREOPEN_ENTRY_SECONDS": "600"}}


def three(**extra):
    return settings(PREOPEN_MARKETS="btc,btc:15m,btc:1h", PREOPEN_MARKET_SETTINGS=json.dumps(OWN), **extra)


class KeysTest(unittest.TestCase):
    def test_keys_slugs_and_names(self):
        self.assertEqual([mk.slug_of(k, START) for k in ("btc", "btc:15m", "btc:1h")],
                         [f"btc-updown-5m-{START}", f"btc-updown-15m-{START}", f"btc-updown-1h-{START}"])
        self.assertEqual(mk.parse_slug(f"eth-updown-15m-{START}"), ("eth:15m", START))
        self.assertEqual(mk.parse_slug(f"eth-updown-5m-{START}"), ("eth", START))      # the 5-minute key as always
        self.assertIsNone(mk.parse_slug(f"eth-updown-1h-{START + 300}"))                # off the hourly grid
        self.assertEqual([mk.name_of(k) for k in ("btc", "btc:15m", "btc:1h")], ["BTC", "BTC 15分钟", "BTC 1小时"])
        self.assertEqual([mk.period_of(k) for k in ("btc", "btc:15m", "btc:1h")], [300, 900, 3600])
        self.assertEqual([mk.parse_market(w) for w in ("btc", "BTC15m", "btc:1h", "btc 15分钟", "eth1小时")],
                         ["btc", "btc:15m", "btc:1h", "btc:15m", "eth:1h"])
        self.assertEqual(config.parse_coins("btc, btc:5m, eth-15m, sol1h, xrp:60m"), ("btc", "eth:15m", "sol:1h", "xrp:1h"))
        self.assertEqual(config.parse_coins("all"), config.COINS)                       # all: the 5-minute ones, as before

    def test_a_markets_own_settings_are_checked_by_the_same_rules(self):
        s = config.from_env({"PREOPEN_MARKETS": "btc,btc:15m", "PREOPEN_MARKET_SETTINGS": json.dumps(OWN)})
        own = s.for_market("btc:15m")
        self.assertEqual((own.first.price, own.cancel_s, own.entry_s), (D("0.45"), 120, 600))
        self.assertEqual((s.for_market("btc").first.price, s.for_market("btc").cancel_s), (D("0.49"), 60))
        self.assertEqual(json.loads(config.current_values(s)["PREOPEN_MARKET_SETTINGS"]), OWN)
        with self.assertRaisesRegex(config.ConfigError, "BTC 1小时 的单独设置"):
            config.from_env({"PREOPEN_MARKET_SETTINGS": json.dumps({"btc:1h": {"PREOPEN_CANCEL_SECONDS": "400"}})})
        with self.assertRaisesRegex(config.ConfigError, "不能单独设置"):
            config.from_env({"PREOPEN_MARKET_SETTINGS": json.dumps({"btc:1h": {"PREOPEN_MAX_OPEN_USD": "5"}})})


class EngineTest(unittest.IsolatedAsyncioTestCase):
    async def test_each_market_on_its_grid_with_its_own_settings(self):
        e, clock, pub, x = make_engine(three())
        for key in ("btc", "btc:15m", "btc:1h"):
            pub.list_window(key, START)
        clock.t = T0 + 400
        starts = {key: [t for t, k in e.windows_in_range(clock.t) if k == key] for key in ("btc", "btc:15m", "btc:1h")}
        self.assertTrue(all(t % 900 == 0 for t in starts["btc:15m"]) and all(t % 3600 == 0 for t in starts["btc:1h"]))
        self.assertIn(T0 + 900, starts["btc"])                                          # 500 s ahead: past the 5-minute
        self.assertNotIn(T0 + 900, starts["btc:15m"])                                   # cutoff (300 s), not its own (600 s)
        await tick(e)
        placed = {q["coin"]: q for q in e.ledger.rows.values()}
        self.assertEqual(set(placed), {"btc", "btc:15m", "btc:1h"})
        self.assertEqual({k: q["price"] for k, q in placed.items()}, {"btc": "0.49", "btc:15m": "0.45", "btc:1h": "0.49"})
        self.assertEqual({q["slug"] for q in placed.values()}, {mk.slug_of(k, START) for k in placed})
        clock.t = START - 120                                                           # the 15-minute market's own cancel time
        await tick(e)
        self.assertEqual({k: q["phase"] for k, q in placed.items()}["btc:15m"], "closing")
        self.assertEqual({k for k, q in placed.items() if q["phase"] == "active"}, {"btc", "btc:1h"})
        clock.t = START - 60
        await tick(e)
        self.assertFalse(any(q["phase"] == "active" for q in placed.values()))
        self.assertIn("单独设置：BTC 15分钟 每边 45¢×10，开场前 120 秒撤单，600 秒内不新挂", e.status_text())

    async def test_settled_after_its_own_end(self):
        e, clock, pub, x = make_engine(three())
        m = pub.list_window("btc:15m", START)
        await tick(e)
        (q,) = [q for q in e.ledger.rows.values() if q["coin"] == "btc:15m"]
        x.fill(q["orders"]["up"]["id"], D("10"))
        clock.t = START - 120
        await tick(e)
        await tick(e, 6)
        pub.results[m["slug"]] = {**m, "closed": True, "outcomePrices": '["1", "0"]'}
        clock.t = START + 400                                                           # a 5-minute window would settle now
        await e.settle_pass()
        self.assertEqual(q["phase"], "closed")
        clock.t = START + 900 + 61
        await e.settle_pass()
        self.assertEqual((q["phase"], q["result"]), ("settled", "up"))
        self.assertAlmostEqual(q["pnl"], 10 - 4.5)

    async def test_new_lengths_are_off_until_chosen(self):
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="all"))
        pub.list_window("btc:15m", START)
        await tick(e)
        self.assertEqual(list(e.ledger.rows.values()), [])                               # all = the 5-minute markets


class ReviewTest(unittest.TestCase):
    def test_the_review_splits_the_markets(self):
        records = [rec("btc", T0, 0, "up", {"up": [(100, 10)]}),
                   rec("btc:15m", T0, 0, "down", {"up": [(100, 10)]}),
                   rec("btc:1h", T0, 0, "up", {"down": [(100, 10)]})]
        for q in records:
            q["slug"] = mk.slug_of(q["coin"], T0)
        j = journal.journal(records, T0 + 1000, 60)
        self.assertEqual({c["coin"]: c["pnl"] for c in j["by_coin"]}, {"BTC": 5.3, "BTC 15分钟": -4.7, "BTC 1小时": -4.7})
        c = journal.cancel_review(records, T0 + 1000, 60)
        self.assertEqual(c["windows"], 2)                                               # the hour's story is not over yet
        only = journal.journal(records, T0 + 1000, 60, coins=["btc:15m"])
        self.assertEqual(only["totals"]["range"]["filled"], 1)


class ConsoleTest(unittest.IsolatedAsyncioTestCase):
    async def console(self):
        import tempfile
        from pathlib import Path
        from preopen.console import Console
        env = {"PREOPEN_MARKETS": "btc,btc:15m", "PREOPEN_AHEAD_MINUTES": "60"}
        e, clock, pub, x = make_engine(settings(**env))
        return e, Console(e, env, Path(tempfile.mkdtemp()) / "c.json", {})

    async def test_a_markets_own_values_set_and_returned(self):
        e, c = await self.console()
        ok, text = await c.change({"market": "btc:15m", "name": "PREOPEN_SHARES", "value": "20"})
        self.assertTrue(ok, text)
        self.assertIn("BTC 15分钟 的每边份数=20", text)
        self.assertEqual((e.ms("btc:15m").first.shares, e.ms("btc").first.shares), (D(20), D(10)))
        view = {m["key"]: m for m in c.settings()["markets"]}
        self.assertEqual((view["btc:15m"]["own"], view["btc:15m"]["values"]["PREOPEN_SHARES"]), ({"PREOPEN_SHARES": "20"}, "20"))
        self.assertTrue(view["btc:15m"]["on"] and not view["eth:1h"]["on"])
        ok, text = await c.change({"market": "btc:15m", "name": "PREOPEN_CANCEL_SECONDS", "value": "400"})
        self.assertFalse(ok)
        self.assertIn("BTC 15分钟 的单独设置", text)                                   # the same rules, said per market
        ok, text = await c.change({"market": "btc:15m", "reset": "PREOPEN_SHARES"})
        self.assertTrue(ok, text)
        self.assertEqual((e.ms("btc:15m").first.shares, e.s.market_settings), (D(10), {}))

    async def test_the_reviews_cancel_time_is_the_markets_own(self):
        e, c = await self.console()
        ok, text = await c.set_cancel(120, "网页复盘", "btc:15m")
        self.assertTrue(ok, text)
        self.assertIn("BTC 15分钟 已改成开场前 2 分撤单", text)
        self.assertEqual((e.ms("btc:15m").cancel_s, e.ms("btc:15m").entry_s, e.s.cancel_s), (120, 300, 60))
        self.assertEqual((c.cancel_target(["btc:15m"]), c.cancel_target([]), c.cancel_target(["btc", "btc:15m"])),
                         ("btc:15m", None, None))                                       # one has its own: no global change
        self.assertEqual((e.current_cancel(["btc:15m"]), e.current_cancel(["btc"]), e.current_cancel([])), (120, 60, None))
        review = await c.review({"range": "all", "coins": "btc15m"})                     # written any way
        self.assertEqual((review["apply_to"], review["apply_name"]), ("btc:15m", "BTC 15分钟"))
        import main
        handle = main.commander(settings(PREOPEN_MARKETS="btc,btc:15m"), e, None, c)
        reply = await handle("/set_cancel_90_btc:15m", [])
        self.assertIn("BTC 15分钟 已改成开场前 90 秒撤单", reply)
        self.assertEqual(e.ms("btc:15m").cancel_s, 90)
        self.assertIn("（BTC 15分钟）", main.review(e, ["btc15m"]).text.splitlines()[0])



class ProbeTest(unittest.IsolatedAsyncioTestCase):
    """/probe (python main.py probe): every market quoted, on its own grid, by its own settings."""

    async def run_probe(self, s, now):
        from preopen.probe import plan, probe
        pub = FakePublic(Clock(now))
        for key in s.coins:
            for t in plan(s, key, now, 1).every:
                pub.list_window(key, t)
        return (await probe(s, pub, hours=1, now=now)).splitlines()

    async def test_every_market_by_its_own_settings(self):
        lines = await self.run_probe(three(), T0 + 400)
        self.assertIn("单独设置：BTC 15分钟 每边 45¢×10，开场前 120 秒撤单，600 秒内不新挂", lines)
        heads = {line.split("：")[0]: line.split("；")[0] for line in lines if "场可挂" in line}
        self.assertEqual(heads, {"BTC": "BTC：接下来 11 场里 11 场可挂", "BTC 15分钟": "BTC 15分钟：接下来 3 场里 3 场可挂",
                                 "BTC 1小时": "BTC 1小时：接下来 1 场里 1 场可挂"})   # the quarter hours 600 s ahead and more
        self.assertEqual([line.split("：")[0] for line in lines if line.startswith("发布规律")],
                         ["发布规律（5分钟）", "发布规律（15分钟）", "发布规律（1小时）"])
        self.assertIn("最近一场的盘口：", lines)
        (book,) = [line for line in lines if line.startswith(f"    BTC 15分钟 {mk.hm(START)}：")]
        self.assertIn("45¢ 已有 0 份排队", book)                                         # at its own price
        (money,) = [line for line in lines if line.startswith("资金：")]
        self.assertIn("范围内 15 场，每场挂满要 $9.00～$9.80（看市场）", money)
        self.assertIn("余额 ≥ $9.80 就能把这 15 场全挂上（挂单合计 $144.60）", money)  # 12 × 9.80 + 3 × 9.00

    async def test_the_five_minute_markets_alone_read_as_before(self):
        lines = await self.run_probe(settings(), T0 + 400)                               # BTC and ETH, 5 minutes
        self.assertIn(f"最近一场（{mk.hm(T0 + 900)}）的盘口：", lines)
        self.assertTrue(any(line.startswith("    BTC：") for line in lines))
        self.assertTrue(any(line.startswith("发布规律：开场前 23.88 小时发布（中位）；下一场") for line in lines))
        self.assertTrue(any(line.startswith("资金：范围内 22 场，每场挂满要 $9.80。") for line in lines))


class LeftoversTest(unittest.IsolatedAsyncioTestCase):
    """What still read the global strategy once a market could have its own (11-29)."""

    async def test_the_trades_export_reaches_back_to_the_longest_horizon(self):
        import main
        own = {"btc:1h": {"PREOPEN_AHEAD_MINUTES": "180"}}
        e, *_ = make_engine(settings(PREOPEN_MARKETS="btc,btc:1h", PREOPEN_MARKET_SETTINGS=json.dumps(own)),
                            clock=Clock(T0 + 3 * 86400))
        asked = []

        async def account_trades(after, before):
            asked.append((after, before))
            return []
        e.x.live, e.x.account_trades = True, account_trades
        await main.commander(e.s, e, None, None)("/export", ["成交", "昨天"])
        lo, hi = journal.span_args(["昨天"], e.now(), [])[0]
        self.assertEqual(asked, [(lo - 180 * 60 - 600, hi)])                             # the hour's 3 hours, not 1

    async def test_a_short_balance_is_told_by_the_least_a_window_needs(self):
        own = {"btc:15m": {"PREOPEN_PRICE_CENTS": "30"}}
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc,btc:15m", PREOPEN_MARKET_SETTINGS=json.dumps(own)),
                                       balance="5")
        pub.list_window("btc", START)
        pub.list_window("btc:15m", START)
        clock.t = T0 + 400
        await tick(e)
        await tick(e, 5)                                                                  # the next sweep says why
        self.assertIn("2 场一档也挂不上", e.budget_note)
        self.assertIn("一档就要 $6.00", e.budget_note)                                    # 30¢ × 10 × 2, not 49¢'s $9.80

    async def test_the_check_and_the_page_say_each_markets_need(self):
        own = {"btc:15m": {"PREOPEN_SHARES": "30"}}                                       # 49¢ × 30 × 2 = $29.40
        s = settings(PREOPEN_MARKETS="btc,btc:15m", PREOPEN_MARKET_SETTINGS=json.dumps(own))
        e, *_ = make_engine(s, balance="20")
        await e.account_once()
        self.assertIn("⚠️ 余额：$20.00，不够 BTC 15分钟 挂满一场（每场 $9.80～$29.40，看市场）：每场放得下几档挂几档", e.check_text())
        r = e.report()
        self.assertEqual((r["window_usd"], r["window_low"], r["window_high"], r["buffer"]), (9.8, 9.8, 29.4, -9.4))
        rich, *_ = make_engine(s, balance="100")
        await rich.account_once()
        self.assertIn("每场 $9.80～$29.40（看市场），同一笔余额每场都能用；成交缓冲 $70.60", rich.check_text())
        alone, *_ = make_engine(settings(), balance="100")
        await alone.account_once()
        self.assertIn("每场 $9.80，同一笔余额每场都能用；成交缓冲 $90.20", alone.check_text())    # one figure, as before

    def test_the_exports_replay_against_the_markets_own_cancel_time(self):
        from unittest import mock
        import main
        from preopen import export
        e, *_ = make_engine(three())                                                      # BTC 15分钟 at 120 s, the others 60 s
        with mock.patch.object(journal, "journal", wraps=journal.journal) as review:
            main.export(e, ["csv"])
            self.assertIsNone(review.call_args.args[2])                                  # they differ: no one time to compare
        with mock.patch.object(export, "build", wraps=export.build) as build:
            export.from_engine(e, None, "全部", e.review_reader())
            self.assertIsNone(build.call_args.args[2])
        same, *_ = make_engine(settings(PREOPEN_MARKETS="btc,btc:15m"))
        with mock.patch.object(journal, "journal", wraps=journal.journal) as review:
            main.export(same, ["csv"])
            self.assertEqual(review.call_args.args[2], 60)


if __name__ == "__main__":
    unittest.main()

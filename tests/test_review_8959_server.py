"""Review of 8959dcf's 复盘, the server's side: each finding that held, with its case (each fails on 917176f). The fills
list follows the whole-window rule; the first fill is the trades' own time; the speed tables count windows; the model's
shared luck is the coins' alone; no weekend window, no weekend rows; the replay recommends only what the settings take;
the files' names stay short; the fills by lead (by_lead, shown nowhere) are gone."""
import json
import math
import tempfile
import unittest
from pathlib import Path

from helpers import T0, Clock, make_engine, settings
from test_review_basis import rec

from preopen import config, export, journal
from preopen import markets as mk
from preopen.console import Console

LATER = T0 + 3 * 86400   # every window below is over and settled by then


def scratch(test: unittest.TestCase) -> Path:
    d = tempfile.TemporaryDirectory()
    test.addCleanup(d.cleanup)
    return Path(d.name)


def console_on(test: unittest.TestCase, env: dict[str, str], records=(), now: float = LATER) -> Console:
    e, *_ = make_engine(settings(**env), clock=Clock(now))
    test.addCleanup(e.ledger.close)
    for q in records:
        e.save(q)
    return Console(e, env, scratch(test) / "c.json", {})


class DetailWholeWindowTest(unittest.TestCase):
    """1. 成交明细 read each record's own result and P&L: level 1 settled, level 2 still waiting, and the window was
    待结算 in 按市场 and 涨 +$10.60 in 成交明细."""

    def test_a_window_waiting_for_a_level_waits_in_the_fills_too(self):
        first = rec("btc", T0, 0, "up", {"up": [(100, 20)]})                               # settled: +10.60
        second = rec("btc", T0, 1, None, {"down": [(100, 10)]}, price="0.40", phase="closed")   # filled, not settled
        j = journal.journal([first, second], T0 + 3600)
        self.assertEqual([(m["result"], m["pnl"]) for m in j["by_market"]], [("", None)])
        self.assertEqual([(d["level"], d["result"], d["pnl"]) for d in j["detail"]], [(2, "待结算", None), (1, "待结算", None)])   # was: 涨 10.6
        rows = journal.detail_table([first, second])
        self.assertEqual([(r[3], r[10], r[11]) for r in rows[1:]], [(1, "待结算", None), (2, "待结算", None)])   # the CSV and Excel too
        second.update(phase="settled", result="up", pnl=-4.0)                               # the window settled whole
        j = journal.journal([first, second], T0 + 3600)
        self.assertEqual([(d["level"], d["result"], d["pnl"]) for d in j["detail"]], [(2, "涨", -4.0), (1, "涨", 10.6)])
        self.assertEqual([(r[3], r[10], r[11]) for r in journal.detail_table([first, second])[1:]], [(1, "涨", 10.6), (2, "涨", -4.0)])

    def test_kept_the_fills_list_still_takes_its_limit_the_latest_first(self):
        records = [rec("btc", T0 + 300 * i, 0, "up", {"up": [(100, 10)]}) for i in range(5)]
        rows = journal.detail_table(records, limit=3)
        self.assertEqual([r[0] for r in rows[1:]], [mk.hm(T0 + 300 * i) for i in (4, 3, 2)])


class FirstFillTest(unittest.TestCase):
    """2. 首次成交距开场 was the snapshot's time (first_fill: written late) beside the trades' own times read at the
    settlement: 涨成交时刻 120.0:20 and 首次成交距开场 -5 秒 on one row."""

    def test_the_first_fill_is_the_trades_own_time(self):
        q = rec("btc", T0, 0, "up", {"up": [(120, 20)]})
        q["orders"]["up"]["first_fill"] = T0 + 5                 # the snapshot saw it 5 s after the start
        d = journal.detail_row(q)
        self.assertEqual((d["up_times"], d["first_fill_lead_s"]), ("120.0:20", 120))      # was: -5
        head, row = journal.detail_table([q])[:2]
        self.assertEqual((row[head.index("首次成交距开场(秒)")], row[head.index("涨成交时刻(开场前秒:份)")]), (120, "120.0:20"))
        self.assertEqual(journal.price_markets([q], T0 + 3600, 47)["rows"][0]["first_fill_lead_s"], 120)   # 按挂价's rows

    def test_kept_without_the_trades_the_snapshot_says_it(self):
        q = rec("btc", T0, 0, "up", {"up": [(120, 20)]})
        q["orders"]["up"].pop("fills_at")
        q["orders"]["up"]["first_fill"] = T0 - 30
        self.assertEqual(journal.detail_row(q)["first_fill_lead_s"], 30)


class SpeedCountsWindowsTest(unittest.TestCase):
    """5. 抢排队速度 counted records: a first level placed again in its window (a settings change) was two quotes,
    and its two sides filled one in each never made both: 2 报价 / 双边 0 beside 按挂价's 1 / 1."""

    @staticmethod
    def placed_again(**times):
        a = rec("btc", T0, 0, "up", {"up": [(100, 10)]}, **times)
        b = rec("btc", T0, 0, "up", {"down": [(50, 10)]}, attempt=1, **times)
        b["key"] = f"btc-{T0}#0@1"
        return [a, b]

    def test_a_first_level_placed_again_counts_once_in_its_row(self):
        opened = T0 - 3500
        j = journal.journal(self.placed_again(opened=opened, pushed=opened + 0.5), T0 + 3600)
        self.assertEqual([(p["quotes"], p["filled"], p["both"]) for p in j["by_price"]], [(1, 1, 1)])
        self.assertEqual([(r["bucket"], r["quotes"], r["filled"], r["both"]) for r in j["by_speed"]],
                         [(journal.SPEED_LATE, 1, 1, 1)])                               # was: 2, 2, 0
        self.assertEqual([(r["bucket"], r["quotes"], r["filled"], r["both"]) for r in j["by_push"]],
                         [(journal.PUSH_LATE, 1, 1, 1)])
        self.assertEqual(j["by_speed"][0]["shares"], 20.0)                              # the money adds up record by record

    def test_kept_two_rows_count_it_once_each(self):
        """Placed at the opening and again later: each placement in its own row, as a window at two prices."""
        fast, late = self.placed_again(opened=T0 - 3000.3)
        late["placed"] = T0 - 2000
        j = journal.journal([fast, late], T0 + 3600)
        self.assertEqual([(r["bucket"], r["quotes"], r["filled"], r["both"]) for r in j["by_speed"]],
                         [("开放后 0.5 秒内", 1, 1, 0), (journal.SPEED_LATE, 1, 1, 0)])


class ModelGroupsTest(unittest.TestCase):
    """6. The model took every market of a start as the coins (COIN_RHO = 0.62, measured on the seven coins): four
    markets of four groups had their deviation made 1.69 times as big, hiding a z of -2 and below."""

    @staticmethod
    def total(coins, up=10):
        records = []
        for c in coins:
            q = rec(c, T0, 0, "down", {"up": [(100, up)]})
            q["slug"] = mk.slug_of(c, T0)
            records.append(q)
        return journal.journal(records, T0 + 7200, 60)["model"]["total"]

    def test_markets_of_other_groups_have_luck_of_their_own(self):
        self.assertEqual(self.total(["btc", "xau:15m", "usa500:15m", "nvda:15m"])["sd"], 10.0)   # was: 16.9115
        mixed = self.total(["btc", "eth", "xau:15m"])          # the two coins together, gold on its own
        self.assertEqual(mixed["sd"], round(math.sqrt(0.25 * (0.38 * 200 + 0.62 * 400 + 100)), 4))

    def test_kept_the_coins_alone_as_before(self):
        self.assertEqual(self.total(["btc", "eth"], up=30)["sd"], 27.0)                       # sqrt(0.25 x (0.38 x 1800 + 0.62 x 3600))
        self.assertEqual(self.total(["btc", "btc:15m", "zec"])["sd"],
                         round(math.sqrt(0.25 * (0.38 * 300 + 0.62 * 900)), 4))


class WeekendRowsTest(unittest.TestCase):
    """8. 周末的四段 came as four rows of zeros when the filter held no weekend window: the page's 这段时间没有周末的场次
    never showed."""

    def test_no_weekend_window_no_weekend_rows(self):
        self.assertIsNone(journal.weekend_part(T0))                                   # a Friday morning
        j = journal.journal([rec("btc", T0, 0, "up", {"up": [(100, 10)]})], T0 + 3600, 60)
        w = j["weekend"]
        self.assertEqual((w["parts"], w["each"]), ([], []))                           # was: four rows of zeros
        self.assertEqual([r["key"] for r in w["split"]], ["weekday", "weekend"])      # the comparison stays
        rows, _ = journal.weekend_table(j)                                            # the workbook says so
        at = next(i for i, r in enumerate(rows) if r and r[0] == "周末的四段")
        self.assertEqual(rows[at + 1], ["（这段时间没有）"])
        self.assertIn("【周末的四段】", journal.weekend_text({**j, "day_type": "weekend"}))   # Telegram as before

    def test_kept_a_weekend_window_brings_all_four(self):
        saturday = T0 + 86400 + 3600 * 3                                              # Saturday 13:30 Beijing
        j = journal.journal([rec("btc", saturday, 0, "up", {"up": [(100, 10)]})], saturday + 3600, 60)
        self.assertEqual([r["key"] for r in j["weekend"]["parts"]], ["sat_early", "sat_main", "sun_all", "mon_early"])
        self.assertEqual(len(j["weekend"]["each"]), 1)


def lead_windows(coin, n=24):
    """Windows whose fills 2000 s ahead won and 1000 s and 200 s ahead lost: cancelling 30 分 ahead is best (+5.30 a
    window), 4 to 15 分 next (+0.60), 60 s (now) worst (-4.10)."""
    return [rec(coin, T0 + 300 * i, 0, "up", {"up": [(2000, 10)], "down": [(1000, 10), (200, 10)]}) for i in range(n)]


class CancelWithinSettingsTest(unittest.IsolatedAsyncioTestCase):
    """9. The replay recommended 30 分 with PREOPEN_AHEAD_MINUTES=15, and its one-click change was refused
    (PREOPEN_AHEAD_MINUTES=15 太小): no new order 31 分 ahead leaves nothing to quote 15 分 ahead."""

    async def test_the_recommendation_is_one_the_settings_take(self):
        env = {"PREOPEN_MARKETS": "btc", "PREOPEN_AHEAD_MINUTES": "15"}
        c = console_on(self, env, lead_windows("btc"))
        self.assertIn("太小", journal.cancel_refused(c.engine.s, 1800))               # what the click was told
        d = await c.review({"range": "all"})
        cancel = d["cancel"]
        self.assertEqual((d["apply_to"], cancel["recommend"]), ("", 240))            # was: 1800
        self.assertIn("开场前 30 分撤还能多", cancel["advice"])
        self.assertIn("PREOPEN_AHEAD_MINUTES=15 太小", cancel["advice"])
        self.assertEqual(cancel["limit"]["cancel_s"], 1800)
        ok, text = await c.set_cancel(cancel["recommend"], "网页复盘")
        self.assertTrue(ok, text)
        self.assertEqual(c.engine.s.cancel_s, 240)

    async def test_kept_settings_that_take_it_still_get_it(self):
        c = console_on(self, {"PREOPEN_MARKETS": "btc", "PREOPEN_AHEAD_MINUTES": "60"}, lead_windows("btc"))
        cancel = (await c.review({"range": "all"}))["cancel"]
        self.assertEqual((cancel["recommend"], cancel.get("limit")), (1800, None))
        self.assertNotIn("改不了", cancel["advice"])

    async def test_a_markets_own_setting_limits_its_own_recommendation(self):
        """BTC quotes 15 分 ahead (its own), ETH 60 分 (the global): BTC is told 4 分, ETH 30 分; the global change
        would reach BTC's no-new-order time too, so the whole's is 4 分, and the markets are said one by one."""
        env = {"PREOPEN_MARKETS": "btc,eth", "PREOPEN_AHEAD_MINUTES": "60",
               "PREOPEN_MARKET_SETTINGS": json.dumps({"btc": {"PREOPEN_AHEAD_MINUTES": "15"}})}
        c = console_on(self, env, lead_windows("btc") + lead_windows("eth"))
        one = await c.review({"range": "all", "coins": "btc"})
        self.assertEqual((one["apply_to"], one["cancel"]["recommend"]), ("btc", 240))   # was: 1800
        both = (await c.review({"range": "all"}))["cancel"]
        self.assertEqual({m["market"]: m["recommend"] for m in both["by_market"]}, {"BTC": 240, "ETH": 1800})
        self.assertEqual((both["recommend"], both["split"]), (240, True))
        ok, text = await c.set_cancel(240, "网页复盘", "btc")
        self.assertTrue(ok, text)
        self.assertEqual(c.engine.ms("btc").cancel_s, 240)

    def test_no_time_taken_none_offered(self):
        """Every time replayed refused (cancelled 5 分 ahead then, 10 分 ahead quoted now): the best said with why."""
        s = settings(PREOPEN_MARKETS="btc", PREOPEN_AHEAD_MINUTES="10", PREOPEN_ENTRY_SECONDS="290")
        records = [{**q, "cancel_lead": 300.0} for q in lead_windows("btc")]
        c = journal.journal(records, LATER, s.cancel_s, cancel_refused=journal.cancel_check(s))["cancel"]
        self.assertEqual((c["base"], c["recommend"], c["state"], c["limit"]["cancel_s"]), (300, None, "blocked", 1800))
        self.assertIn("但现在的设置改不了：PREOPEN_AHEAD_MINUTES=10 太小", c["advice"])

    def test_the_values_checked_are_the_ones_saved(self):
        s = settings(PREOPEN_MARKETS="btc", PREOPEN_AHEAD_MINUTES="15")
        self.assertEqual(journal.cancel_values(s, 240), {"PREOPEN_CANCEL_SECONDS": "240", "PREOPEN_ENTRY_SECONDS": "300",
                                                          "PREOPEN_EXPIRY_SECONDS": "150"})
        self.assertEqual([c for c in journal.CANCEL_CHOICES if not journal.cancel_refused(s, c)],
                         [c for c in journal.CANCEL_CHOICES if c <= 420])          # 15 分 ahead: 8 分 59 秒 at most


class FileNameTest(unittest.IsolatedAsyncioTestCase):
    """10. An export's name joined every market chosen: 30 of 59 made 325 bytes, past the 255 a file's name may have
    (filesystems, Telegram)."""

    async def test_thirty_markets_make_a_short_name(self):
        env = {"PREOPEN_MARKETS": "btc", "PREOPEN_AHEAD_MINUTES": "60"}
        c = console_on(self, env)
        query = {"range": "7d", "coins": ",".join(config.KNOWN_MARKETS[:30])}
        span, label, coins = c.label(query)
        self.assertEqual(len(coins), 30)
        self.assertIn("等30个市场", label)
        name = export.file_name(label, T0)
        self.assertLessEqual(len(name.encode("utf-8")), 200, name)                   # was: 326
        csv_name, _ = await c.csv("markets", query)
        self.assertLessEqual(len(csv_name.encode("utf-8")), 200, csv_name)

    def test_any_label_is_cut_to_fit(self):
        name = export.file_name("黄金" * 150, T0)
        self.assertLessEqual(len(name.encode("utf-8")), 200)
        self.assertTrue(name.startswith("复盘_黄金") and name.endswith(".xlsx"), name)
        self.assertEqual(export.file_name("近7天_BTCETH", T0)[:13], "复盘_近7天_BTCETH")   # a short one as it was

    def test_kept_three_markets_are_named(self):
        c = console_on(self, {"PREOPEN_MARKETS": "btc", "PREOPEN_AHEAD_MINUTES": "60"})
        self.assertEqual(c.label({"range": "all", "coins": "btc,eth,sol"})[1], "全部_BTCETHSOL")


class DeadCodeTest(unittest.TestCase):
    """13. The fills by how long before the start they came (by_lead) were worked out on every review and shown
    nowhere (the page, the workbook, Telegram, the CSVs): 成交时刻 (the replay's by_fill_time) is the table of it."""

    def test_by_lead_is_gone(self):
        j = journal.journal([rec("btc", T0, 0, "up", {"up": [(100, 10)]})], T0 + 3600, 60)
        self.assertNotIn("by_lead", j)
        self.assertFalse(hasattr(journal, "LEAD_BUCKETS"))
        self.assertEqual([(t["bucket"], t["shares"]) for t in j["cancel"]["by_fill_time"]], [("1～2 分钟", 10.0)])


if __name__ == "__main__":
    unittest.main()

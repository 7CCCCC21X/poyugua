"""每日盈亏: each day's P&L, the windows by their Beijing start day: settled (won, lost), the volume, the windows still
waiting and what their fills cost; first on the review page (每日汇总) and in Telegram (/days, 📅 每日盈亏 under 📈 复盘)."""
import unittest

from helpers import T0, Clock, make_engine, settings
from test_review_basis import rec

import main
from preopen import journal
from preopen.telegram import COMMANDS, HELP, REPORT_BUTTONS

DAY = 86400
NOW = T0 + 3 * DAY   # Monday 11-16 10:30 Beijing (T0: Friday 11-13 10:30)


def records():
    return [rec("btc", T0, 0, "up", {"up": [(100, 10)]}),                          # 11-13: won, +5.30
            rec("sol", T0 + 600, 0, "up", {"down": [(100, 10)]}),                  # 11-13: lost, -4.70
            rec("btc", T0 + DAY, 0, "down", {"up": [(100, 10)]}),                  # 11-14: lost, -4.70
            rec("btc", NOW - 600, 0, None, {"up": [(100, 10)]}, phase="closed"),   # 11-16: filled, waiting ($4.70)
            rec("sol", NOW - 300, 0, None, {}, phase="closed")]                    # 11-16: quoted, no fill


def buttons(reply):
    return [b["callback_data"] for row in reply.markup["inline_keyboard"] for b in row]


class JournalTest(unittest.TestCase):
    def test_a_days_waiting_windows_and_what_they_cost(self):
        j = journal.journal(records(), NOW, 60)
        days = {d["day"]: d for d in j["by_day"]}
        self.assertEqual(list(days), ["2026-11-16", "2026-11-14", "2026-11-13"])        # the latest first
        monday = days["2026-11-16"]
        self.assertEqual((monday["weekday"], monday["open"], monday["open_cost"], monday["pnl"], monday["wins"] + monday["losses"]),
                         ("周一", 1, 4.7, 0.0, 0))
        friday = days["2026-11-13"]
        self.assertEqual((friday["wins"], friday["losses"], friday["open"], friday["open_cost"]), (1, 1, 0, 0.0))
        self.assertAlmostEqual(friday["pnl"], 0.6)
        self.assertEqual((j["totals"]["range"]["open"], j["totals"]["range"]["open_cost"]), (1, 4.7))


class DaysTest(unittest.IsolatedAsyncioTestCase):
    def engine(self, recs=None):
        e, *_ = make_engine(settings(PREOPEN_MARKETS="btc,sol"), clock=Clock(NOW))
        e.save(*(records() if recs is None else recs))
        return e

    async def test_each_day_the_latest_first_after_the_total(self):
        e = self.engine()
        handle = main.commander(e.s, e, None, None)
        reply = await handle("/days", [])
        self.assertEqual(reply.text.splitlines()[:6], [
            "📅 每日盈亏（全部，北京时间按开场日）",
            "合计：-$4.10 · 已结算 3（赢 1 输 2） · 成交 $18.80 · 待结算 1 场（$4.70）",
            "",
            "11-16 周一  +$0.00  未结算  成交 $4.70  待结算 1",
            "11-14 周六  -$4.70  已结算 1（赢 0 输 1）  成交 $4.70",
            "11-13 周五  +$0.60  已结算 2（赢 1 输 1）  成交 $9.40"])
        self.assertEqual(buttons(reply)[:5], ["day_today", "day_yesterday", "day_7", "day_30", "day_all"])   # another time
        sol = await handle("/days", ["sol"])
        self.assertEqual(sol.text.splitlines()[:2], ["📅 每日盈亏（SOL，北京时间按开场日）",
                                                     "合计：-$4.70 · 已结算 1（赢 0 输 1） · 成交 $4.70"])
        today = await handle("/day_today", [])
        self.assertEqual([line[:5] for line in today.text.splitlines()[3:-1]], ["11-16"])
        self.assertIn("看不懂：随便", await handle("/days", ["随便"]))

    async def test_none_and_many(self):
        e = self.engine([])
        self.assertEqual((await main.commander(e.s, e, None, None)("/days", [])).text, "📅 每日盈亏（全部）：还没有记录")
        many = self.engine([rec("btc", T0 - i * DAY, 0, "up", {"up": [(100, 10)]}) for i in range(35)])
        lines = (await main.commander(many.s, many, None, None)("/days", [])).text.splitlines()
        self.assertEqual(sum(1 for line in lines if line[:2] in ("10", "11")), main.DAYS_LISTED)
        self.assertIn("列了最近 31 天，共 35 天", lines[-2])

    def test_found_under_the_review_and_in_the_commands(self):
        e = self.engine()
        self.assertIn("day_all", buttons(main.review(e, [])))                            # 📅 每日盈亏 under 📈 复盘
        self.assertIn("day_", REPORT_BUTTONS)                                             # its report stays
        self.assertIn("days", [name for name, _ in COMMANDS])
        self.assertIn("/days", HELP)


if __name__ == "__main__":
    unittest.main()

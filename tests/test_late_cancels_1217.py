"""12-17, the user: 「加上这两列和完整的晚撤单列表，可以用Tg 机器人导出的」. The review named the three latest cancels
only, and the exports had when each cancel was confirmed but not the time it was set for: how late each one was could
not be read anywhere. Now 全部报价 and 成交明细 have 设定撤单距开场(秒) and 撤单晚了(秒), the page lists every window
cancelled more than 5 s late, and the workbook (the page's and Telegram's /export) and the CSVs have 撤单准时: every
window cancelled at its time, the latest first."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main  # noqa: E402
from helpers import T0  # noqa: E402
from test_review_8959_merge import engine_on  # noqa: E402
from test_review_8959_server import LATER, console_on  # noqa: E402
from test_review_basis import rec  # noqa: E402
from test_review_counts import sheet  # noqa: E402

from preopen import export, journal  # noqa: E402
from preopen.web import PAGE  # noqa: E402


def cancelled(coin, i, due, done, fills=None, **extra):
    """`coin`'s window i, its cancel set `due` seconds before the start and confirmed `done` seconds before it."""
    start = T0 + 300 * i
    return rec(coin, start, 0, "up", fills or {}, cancel_lead=done, reason="到点撤单", cancel_due=start - due, **extra)


def windows():
    """Six windows of BTC set at 66 秒: on time (0.1, 0.2, 3.4 s late) and late (6, 7.5 and 12 s), one of the late
    ones bought 10 up 60 s ahead (after its cancel time, before the confirmation), another whose fill times are a
    snapshot's (not exact); and one withdrawn for a settings change (no cancel time of its own)."""
    out = [cancelled("btc", 0, 66, 65.9), cancelled("btc", 1, 66, 65.8), cancelled("btc", 2, 66, 62.6),
           cancelled("btc", 3, 66, 60.0), cancelled("btc", 4, 66, 58.5, {"up": [(60, 10)]}),
           cancelled("btc", 5, 66, 54.0, {"up": [(70, 10)]})]
    seen = out[5]["orders"]["up"]
    seen["seen"], seen["fills_at"] = seen["fills_at"], []      # a snapshot's times: not exact
    out.append(rec("btc", T0 + 300 * 6, 0, "up", {}, cancel_lead=200.0, reason="设置不同（重挂）"))
    return out


class ColumnsTest(unittest.TestCase):
    def test_the_two_columns(self):
        q = windows()
        self.assertEqual(journal.cancel_timing(q[5]), (66.0, 12.0))
        self.assertEqual(journal.cancel_columns(q[2]), [66.0, 3.4])
        self.assertEqual(journal.cancel_columns(q[6]), [None, None])        # not closed at its cancel time
        self.assertEqual(journal.cancel_columns(rec("btc", T0, 0, "up", {}, reason="到点撤单")), [None, None])   # before 12-05
        early = cancelled("btc", 0, 66, 66.4)                                 # confirmed before its time: not late
        self.assertEqual(journal.cancel_columns(early), [66.0, 0.0])

    def test_quotes_and_fills_carry_them(self):
        quotes = journal.quotes_table(windows())
        head = quotes[0]
        i = head.index("撤单确认距开场(秒)")
        self.assertEqual(head[i:i + 3], ["撤单确认距开场(秒)", "设定撤单距开场(秒)", "撤单晚了(秒)"])
        by_start = {row[0]: row for row in quotes[1:]}
        from preopen import markets as mk
        self.assertEqual(by_start[mk.hm(T0 + 300 * 5)][i:i + 3], [54.0, 66.0, 12.0])
        self.assertEqual(by_start[mk.hm(T0 + 300 * 6)][i:i + 3], [200.0, None, None])
        fills = journal.detail_table(windows())
        j = fills[0].index("撤单确认距开场(秒)")
        self.assertEqual(fills[0][j:j + 3], ["撤单确认距开场(秒)", "设定撤单距开场(秒)", "撤单晚了(秒)"])
        self.assertEqual(sorted(row[j + 2] for row in fills[1:]), [7.5, 12.0])
        csv_text = journal.quotes_csv(windows())
        self.assertIn("设定撤单距开场(秒),撤单晚了(秒)", csv_text)


class ListTest(unittest.TestCase):
    def test_every_late_window_the_latest_first(self):
        p = journal.journal(windows(), LATER, 66)["cancel"]["punctual"]
        self.assertEqual((p["windows"], p["late5"], p["late_more"], p["max"]), (6, 3, 0, 12.0))
        self.assertEqual([w["late"] for w in p["late_list"]], [12.0, 7.5, 6.0])
        first = p["late_list"][0]
        self.assertEqual((first["market"], first["due"], first["done"], first["slug"]), ("BTC", 66.0, 54.0, f"btc-updown-5m-{T0 + 1500}"))
        self.assertEqual((first["transit_fills"], first["transit_shares"], first["transit_pnl"]), (None, None, None))   # not exact
        second = p["late_list"][1]
        self.assertEqual((second["transit_fills"], second["transit_shares"], second["transit_pnl"]), (1, 10.0, 5.3))
        self.assertEqual(p["late_list"][2]["transit_fills"], 0)
        self.assertEqual([w["late"] for w in p["worst"]], [12.0, 7.5, 6.0])
        self.assertEqual(p["transit_fills"], 1)                               # as before: the exact ones
        self.assertNotIn("every", p)                                          # the page is not sent every window

    def test_the_page_list_is_capped_and_says_how_many_more(self):
        with mock.patch.object(journal, "LATE_LISTED", 2):
            p = journal.journal(windows(), LATER, 66)["cancel"]["punctual"]
        self.assertEqual(([w["late"] for w in p["late_list"]], p["late_more"]), ([12.0, 7.5], 1))

    def test_the_text_points_at_the_export_past_three(self):
        late = windows()[:6] + [cancelled("btc", 7, 66, 50.0)]
        text = journal.punctual_text(journal.journal(late, LATER, 66)["cancel"]["punctual"])
        self.assertIn("4 场晚了 5 秒以上（", text)
        self.assertIn("；全部 4 场见导出 Excel 的「撤单准时」表）", text)
        three = journal.punctual_text(journal.journal(windows(), LATER, 66)["cancel"]["punctual"])
        self.assertNotIn("全部", three)


class SheetTest(unittest.TestCase):
    def test_every_window_cancelled_at_its_time(self):
        p = journal.journal(windows(), LATER, 66, punctual_every=True)["cancel"]["punctual"]
        rows = journal.punctual_table(p)
        self.assertEqual(rows[0][3:7], ["设定撤单距开场(秒)", "确认撤掉距开场(秒)", "晚了(秒)", "晚 5 秒以上"])
        self.assertEqual([r[5] for r in rows[1:7]], [12.0, 7.5, 6.0, 3.4, 0.2, 0.1])   # every one, the latest first
        self.assertEqual([r[6] for r in rows[1:7]], ["是", "是", "是", "", "", ""])
        self.assertEqual(rows[7:], [[], ["过了撤单时间才挂上 0 张 · 签名到期后还成交 0 笔"]])   # 12-17: the sheet's end
        self.assertEqual(rows[2][7:], [1, 10.0, 5.3])
        self.assertEqual(rows[1][7:], [None, None, None])
        self.assertEqual(journal.punctual_table({"windows": 0})[1][0][:9], "没有到点撤单的场次")

    def test_the_workbook_has_it(self):
        data, _ = export.build(windows(), LATER, 66, None, "全部", refusal_log=[], settings={}, settings_log=[], mode="paper")
        rows = sheet(data, "撤单准时")
        self.assertEqual(rows[0][:3], ["场次（北京时间）", "日期", "市场"])
        self.assertEqual(len(rows), 9)   # six windows, then a blank row and 12-17's line on what came past its time
        over = sheet(data, "总览")
        line = next(r for r in over if r and r[0] == "撤单准时")
        self.assertTrue(line[1].startswith("6 场到点撤单"), line)
        self.assertTrue(line[1].endswith("（每一场见「撤单准时」表）"), line)
        self.assertIn("撤单准时", [r[0] for r in over if r])                # the guide says what it is for

    def test_telegram_sends_it(self):
        e = engine_on(self, windows(), PREOPEN_MARKETS="btc", PREOPEN_CANCEL_SECONDS="66")
        files = dict(main.export(e, ["csv"]).files)
        name = next(n for n in files if n.startswith("撤单准时_"))
        self.assertIn("设定撤单距开场(秒)", files[name].decode("utf-8"))
        book = main.export(e, ["全部"]).files[0][1]
        self.assertEqual(len(sheet(book, "撤单准时")), 9)


class PageTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_page_csv(self):
        c = console_on(self, {"PREOPEN_MARKETS": "btc", "PREOPEN_CANCEL_SECONDS": "66"}, windows())
        name, text = await c.csv("punctual", {"range": "all"})
        self.assertTrue(name.startswith("preopen-punctual-"), name)
        self.assertEqual(text.count("\n"), 9)
        self.assertIn(",是,", text)

    def test_the_page_lists_them(self):
        self.assertIn('<div id="cLate" hidden></div>', PAGE)
        self.assertIn('id="csvPunctual">撤单准时（每一场）', PAGE)
        self.assertIn('["csvPunctual", "punctual"]', PAGE)
        self.assertIn("function lateList(p)", PAGE)
        self.assertIn("还有 ${p.late_more} 场没列出：导出 Excel 的「撤单准时」表里有全部", PAGE)


if __name__ == "__main__":
    unittest.main()

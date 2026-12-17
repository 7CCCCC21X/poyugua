"""12-17, the user: whether any order was later than the times signed into it. The review counts both with 撤单准时:
the order sides that rested at or after their cancel time (挂上时距开场 against 设定撤单距开场) and the fills matched
after their order's signed expiry (the expiration signed into it, less the 60 s the CLOB takes off). Both are said even
when none, with ⚠️ and each one listed when not: on the page, in Telegram's /review, in the workbook (总览, 撤单时间,
撤单准时) and the CSVs. 全部报价 and 成交明细 have 签名到期距开场(秒) after 撤单晚了(秒)."""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main  # noqa: E402
from helpers import T0  # noqa: E402
from test_late_cancels_1217 import cancelled  # noqa: E402
from test_review_8959_merge import engine_on  # noqa: E402
from test_review_8959_page import NODE, js_function, js_line, run_node  # noqa: E402
from test_review_8959_server import LATER  # noqa: E402
from test_review_basis import rec  # noqa: E402
from test_review_counts import sheet  # noqa: E402

from preopen import export, journal  # noqa: E402
from preopen import markets as mk  # noqa: E402
from preopen.web import PAGE  # noqa: E402

NONE_SAID = "过了撤单时间才挂上 0 张 · 签名到期后还成交 0 笔"


def overdue():
    """Four windows of BTC set at 66 秒, their orders signed to expire 50 s after the start (rec's): they live until 10 s
    before it. One cancelled on time; one whose level rested 50 s ahead, past its cancel time (both its sides: 2 张), and
    was cancelled 49.5 s ahead; one not closed at its cancel time that bought 10 up 5 s ahead and 4 down 3 s after the
    start (after the expiry: 2 笔) and 6 up right at it (not after); one whose fill after the expiry is a snapshot's time
    (not exact: not counted)."""
    seen = cancelled("btc", 3, 66, 65.7, {"up": [(5, 10)]})
    up = seen["orders"]["up"]
    up["seen"], up["fills_at"] = up["fills_at"], []
    return [cancelled("btc", 0, 66, 65.8), cancelled("btc", 1, 66, 49.5, placed=T0 + 300 - 50),
            rec("btc", T0 + 600, 0, "up", {"up": [(5, 10), (10, 6)], "down": [(-3, 4)]}), seen]


class ColumnTest(unittest.TestCase):
    def test_when_the_orders_stopped_living(self):
        q = rec("btc", T0, 0, "up", {"up": [(100, 10)]})          # signed to expire 50 s after the start
        self.assertEqual(journal.signed_lead(q), 10.0)             # alive until 10 s before it
        for stated, lead in ((T0 + 51.26, 8.7), (T0 + 75, -15.0), (str(T0 + 50), 10.0)):   # after the start: negative
            self.assertEqual(journal.signed_lead({**q, "expiration": stated}), lead)
        for odd in (None, "", "abc", 0, -5, float("nan"), float("inf"), {}, []):
            self.assertIsNone(journal.signed_lead({**q, "expiration": odd}), odd)
        del q["expiration"]
        self.assertIsNone(journal.signed_lead(q))

    def test_after_the_lateness_in_both_tables(self):
        records = [rec("btc", T0, 0, "up", {"up": [(100, 10)]}), rec("eth", T0, 0, "up", {"up": [(100, 10)]}, expiration="?"),
                   cancelled("sol", 0, 66, 62.6, {"up": [(100, 10)]})]
        del records[2]["expiration"]
        for rows in (journal.quotes_table(records), journal.detail_table(records)):
            head = rows[0]
            i = head.index("撤单晚了(秒)")
            self.assertEqual(head[i - 1:i + 2], ["设定撤单距开场(秒)", "撤单晚了(秒)", "签名到期距开场(秒)"])
            self.assertEqual({r[2]: r[i - 1:i + 2] for r in rows[1:]},
                             {"BTC": [None, None, 10.0], "ETH": [None, None, None], "SOL": [66.0, 3.4, None]})
        self.assertIn(",撤单晚了(秒),签名到期距开场(秒),涨成交,", journal.quotes_csv(records))
        self.assertIn(",撤单晚了(秒),签名到期距开场(秒),首次成交距开场(秒),", journal.detail_csv(records))
        data, _ = export.build(records, LATER, 66, None, "全部", refusal_log=[], settings={}, settings_log=[], mode="paper")
        for name in ("全部报价", "成交明细"):
            head = sheet(data, name)[0]
            self.assertEqual(head[head.index("撤单晚了(秒)") + 1], "签名到期距开场(秒)", name)


class CountTest(unittest.TestCase):
    def test_none_is_said_as_none(self):
        recs = [cancelled("btc", i, 66, 65.8, {"up": [(100, 10)]} if i == 0 else None) for i in range(3)]
        j = journal.journal(recs, LATER, 66)
        p = j["cancel"]["punctual"]
        self.assertEqual((p["placed_late"], p["expired_fills"], p["placed_list"], p["expired_list"]), (0, 0, [], []))
        line = journal.punctual_text(p)
        self.assertTrue(line.startswith("✅ 撤单准时：3 场到点撤单"), line)
        self.assertTrue(line.endswith("；" + NONE_SAID), line)
        self.assertNotIn("⚠️", line)
        self.assertIn(line, journal.review_text(recs, LATER, 66, j=j))                        # Telegram's /review
        self.assertEqual(journal.punctual_table(journal.journal(recs, LATER, 66, punctual_every=True)["cancel"]["punctual"])[-2:],
                         [[], [NONE_SAID]])                                                   # the 撤单准时 sheet's end

    def test_each_is_counted_and_named(self):
        j = journal.journal(overdue(), LATER, 66)
        p = j["cancel"]["punctual"]
        self.assertEqual((p["windows"], p["placed_late"], p["expired_fills"]), (3, 2, 2))
        self.assertEqual(p["placed_list"], [{"window": mk.window_name("btc", T0 + 300), "when": mk.hm(T0 + 300),
                                             "day": journal.day_of(T0 + 300), "market": "BTC", "slug": f"btc-updown-5m-{T0 + 300}",
                                             "level": 1, "attempt": 1, "sides": 2, "placed": 50.0, "due": 66.0}])
        # the furthest past first; 6 up matched at the expiry itself is not after it, the snapshot's 5 s is not counted
        self.assertEqual([(r["window"], r["side"], r["signed"], r["fill"], r["shares"]) for r in p["expired_list"]],
                         [(mk.window_name("btc", T0 + 600), "跌", 10.0, -3.0, 4.0), (mk.window_name("btc", T0 + 600), "涨", 10.0, 5.0, 10.0)])
        self.assertEqual((p["placed_more"], p["expired_more"]), (0, 0))
        line = journal.punctual_text(p)
        self.assertTrue(line.startswith("⚠️ 撤单准时：3 场到点撤单"), line)
        one, two = mk.window_name("btc", T0 + 300), mk.window_name("btc", T0 + 600)
        self.assertTrue(line.endswith(
            f"；⚠️ 过了撤单时间才挂上 2 张（{one} 第1档 开场前 50 秒挂上，设定开场前 66 秒撤） · ⚠️ 签名到期后还成交 2 笔（"
            f"{two} 第1档跌方 开场后 3 秒成交 4 份，签名开场前 10 秒到期；{two} 第1档涨方 开场前 5 秒成交 10 份，签名开场前 10 秒到期）"), line)
        self.assertIn(line, journal.review_text(overdue(), LATER, 66, j=j))                   # Telegram's /review
        notes = {r[0]: r[1] for r in journal.cancel_notes(j["cancel"]) if len(r) > 1}         # 撤单时间's sheet and CSV
        self.assertIn("⚠️ 过了撤单时间才挂上 2 张（", notes["撤单准时"])

    def test_at_its_cancel_time_counts_an_odd_expiry_does_not(self):
        at = cancelled("btc", 0, 66, 65.0, placed=T0 - 66)                  # rested at its cancel time itself
        before = cancelled("btc", 1, 66, 65.0, placed=T0 + 300 - 66.1)      # 0.1 s before it
        odd = rec("btc", T0 + 600, 0, "up", {"up": [(5, 10)]}, expiration="soon")   # no expiry to read: not counted
        gone = rec("btc", T0 + 900, 0, "up", {"up": [(5, 10)]})
        del gone["expiration"]
        j = journal.journal([at, before, odd, gone], LATER, 66, punctual_every=True)
        p = j["cancel"]["punctual"]
        self.assertEqual((p["placed_late"], [r["placed"] for r in p["placed_list"]], p["expired_fills"]), (2, [66.0], 0))
        self.assertIn("⚠️ 过了撤单时间才挂上 2 张（", journal.punctual_text(p))
        self.assertEqual(len(journal.quotes_table([at, before, odd, gone])), 5)               # and the tables are made

    def test_a_fill_after_its_expiry_is_said_without_a_cancel_time(self):
        """Records before 12-05 kept no cancel time, and the review said no 撤单准时 for them: a fill after its order's
        signed expiry is said all the same; none, nothing, as before."""
        q = rec("btc", T0, 0, "up", {"up": [(5, 10)]})
        j = journal.journal([q], LATER, 66)
        p = j["cancel"]["punctual"]
        self.assertEqual((p["windows"], p["expired_fills"]), (0, 1))
        line = journal.punctual_text(p)
        self.assertEqual(line, f"⚠️ 撤单准时：过了撤单时间才挂上 0 张 · ⚠️ 签名到期后还成交 1 笔（{mk.window_name('btc', T0)} "
                               "第1档涨方 开场前 5 秒成交 10 份，签名开场前 10 秒到期）")
        self.assertIn(line, journal.review_text([q], LATER, 66, j=j))
        clean = rec("btc", T0, 0, "up", {"up": [(100, 10)]})
        self.assertEqual(journal.punctual_text(journal.journal([clean], LATER, 66)["cancel"]["punctual"]), "")

    def test_the_page_list_is_capped_the_export_has_them_all(self):
        many = rec("btc", T0, 0, "up", {"up": [(1, 1), (2, 1), (3, 1), (4, 1)]})   # four fills after the expiry
        with mock.patch.object(journal, "LATE_LISTED", 2):
            p = journal.journal([many], LATER, 66)["cancel"]["punctual"]
            every = journal.journal([many], LATER, 66, punctual_every=True)["cancel"]["punctual"]
        self.assertEqual((p["expired_fills"], len(p["expired_list"]), p["expired_more"]), (4, 2, 2))
        self.assertEqual(([r["fill"] for r in every["expired_list"]], every["expired_more"]), ([1.0, 2.0, 3.0, 4.0], 0))
        text = journal.punctual_text(every)
        self.assertEqual(text.count("成交 1 份"), 3)                                         # three named, then where the rest are
        self.assertTrue(text.endswith("；全部见导出 Excel 的「撤单准时」表）"), text)


class ExportTest(unittest.TestCase):
    def test_the_workbook_says_and_lists_them(self):
        data, _ = export.build(overdue(), LATER, 66, None, "全部", refusal_log=[], settings={}, settings_log=[], mode="paper")
        rows = sheet(data, "撤单准时")
        i = rows.index(["⚠️ 过了撤单时间才挂上 2 张 · ⚠️ 签名到期后还成交 2 笔"])
        self.assertEqual(rows[i - 1], [])
        head = rows.index(["场次（北京时间）", "日期", "市场", "档", "第几次报价", "挂上时距开场(秒)", "设定撤单距开场(秒)", "张数"])
        self.assertEqual(rows[head + 1], [mk.hm(T0 + 300), journal.day_of(T0 + 300), "BTC", "1", "1", "50", "66", "2"])
        head = rows.index(["场次（北京时间）", "日期", "市场", "档", "第几次报价", "方向", "签名到期距开场(秒)", "成交距开场(秒)", "份数"])
        when, day = mk.hm(T0 + 600), journal.day_of(T0 + 600)
        self.assertEqual(rows[head + 1:], [[when, day, "BTC", "1", "1", "跌", "10", "-3", "4"], [when, day, "BTC", "1", "1", "涨", "10", "5", "10"]])
        line = next(r for r in sheet(data, "总览") if r and r[0] == "撤单准时")[1]
        self.assertIn("；⚠️ 过了撤单时间才挂上 2 张（", line)
        self.assertIn(" · ⚠️ 签名到期后还成交 2 笔（", line)
        guide = next(r for r in sheet(data, "总览") if r and r[0] == "撤单准时" and "最下面" in r[1])   # the guide says it
        self.assertIn("签名到期后还成交几笔", guide[1])

    def test_the_csvs_and_telegram(self):
        text = journal.punctual_csv(journal.journal(overdue(), LATER, 66, punctual_every=True)["cancel"])
        self.assertIn("\n⚠️ 过了撤单时间才挂上 2 张 · ⚠️ 签名到期后还成交 2 笔", text)
        self.assertIn("\n场次（北京时间）,日期,市场,档,第几次报价,方向,签名到期距开场(秒),成交距开场(秒),份数", text)
        e = engine_on(self, overdue(), PREOPEN_MARKETS="btc", PREOPEN_CANCEL_SECONDS="66")
        files = {n.split("_")[0]: body.decode("utf-8") for n, body in main.export(e, ["csv"]).files}
        self.assertIn("⚠️ 过了撤单时间才挂上 2 张 · ⚠️ 签名到期后还成交 2 笔", files["撤单准时"])
        self.assertIn("⚠️ 签名到期后还成交 2 笔（", files["撤单时间复盘"])                    # its notes' 撤单准时 line
        self.assertIn(",撤单晚了(秒),签名到期距开场(秒),涨成交,", files["全部报价"])
        self.assertIn(",撤单晚了(秒),签名到期距开场(秒),首次成交距开场(秒),", files["成交明细"])
        said = main.review(e, []).text                                                        # /review
        self.assertIn("；⚠️ 过了撤单时间才挂上 2 张（", said)
        self.assertIn(" · ⚠️ 签名到期后还成交 2 笔（", said)


@unittest.skipUnless(NODE, "node is not installed")
class PageTest(unittest.TestCase):
    def test_the_page_says_and_lists_them(self):
        self.assertIn('<div id="cLate" hidden></div><div id="cOdd" hidden></div>', PAGE)
        self.assertIn("const oddHtml = overdueList(C.punctual)", PAGE)
        js = "\n".join([js_line("const esc = "), js_line("const signed = "), js_line("const shares = "),
                        js_function("marketLink"), js_function("punctualLine"), js_function("overdueList")])
        bad = "<img src=x onerror=alert(1)>"
        none = {"windows": 6, "median": 0.2, "max": 3.4, "late5": 0, "worst": [], "transit_fills": 0,
                "placed_late": 0, "expired_fills": 0, "placed_list": [], "expired_list": [], "placed_more": 0, "expired_more": 0}
        some = {**none, "placed_late": 2, "expired_fills": 1, "expired_more": 3,
                "placed_list": [{"window": bad, "slug": "btc-updown-5m-1", "level": 1, "attempt": 2, "sides": 2, "placed": 50.0, "due": 66.0}],
                "expired_list": [{"window": bad, "slug": None, "level": 2, "attempt": 1, "side": "跌", "signed": 10.0, "fill": -3.2, "shares": 4.0}]}
        alone = {"windows": 0, "placed_late": 0, "expired_fills": 1, "expired_list": some["expired_list"]}
        cases = json.dumps({"none": none, "some": some, "alone": alone}, ensure_ascii=False)
        quiet, quiet_list, loud, loud_list, only, empty = run_node(
            js + f"\nconst P = {cases};\nconsole.log(JSON.stringify([punctualLine(P.none), overdueList(P.none), punctualLine(P.some), "
                 "overdueList(P.some), punctualLine(P.alone), punctualLine(null)]));")
        self.assertIn('<span class="muted">过了撤单时间才挂上 0 张</span><span class="muted"> · </span>'
                      '<span class="muted">签名到期后还成交 0 笔</span>', quiet)
        self.assertNotIn("⚠️", quiet)
        self.assertEqual((quiet_list, empty), ("", ""))
        self.assertIn('<span class="warn">⚠️ 过了撤单时间才挂上 2 张</span>', loud)
        self.assertIn('<span class="warn">⚠️ 签名到期后还成交 1 笔</span><span class="warn">（列在下面）</span>', loud)
        self.assertNotIn("<img", loud_list)                                                    # the record's text is escaped
        self.assertEqual(loud_list.count("&lt;img src=x onerror=alert(1)&gt;"), 2)
        self.assertIn('href="https://polymarket.com/event/btc-updown-5m-1"', loud_list)
        self.assertIn('<summary class="warn">⚠️ 过了撤单时间才挂上的 2 张、签名到期后还成交的 1 笔：是哪几条</summary>', loud_list)
        for words in ("第 1 档（第 2 次报价）", '<td class="warn">开场前 50 秒</td><td>开场前 66 秒</td><td>2</td>',
                      '<td>跌</td><td>开场前 10 秒</td><td class="warn">开场后 3.2 秒</td><td>4</td>', "还有 3 条没列出"):
            self.assertIn(words, loud_list)
        self.assertTrue(only.startswith('<br><span class="muted">撤单准时：</span><span class="muted">过了撤单时间才挂上 0 张</span>'), only)
        self.assertIn("⚠️ 签名到期后还成交 1 笔", only)


if __name__ == "__main__":
    unittest.main()

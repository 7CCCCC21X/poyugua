"""12-16 review of the review's numbers and sentences (b0d6713): each sentence against the rows under it, each total
against the same total elsewhere (the cards against the tables, Telegram's 近 7 天 against the page's, the workbook's
总览 against the page's 结论). Synthetic ledgers, each worked out by hand in its test."""
import datetime as dt
import json
import unittest

from helpers import T0, Clock, make_engine, settings
from test_export import read
from test_review_basis import rec

import main
from preopen import export, journal, web
from preopen import markets as mk

BJ = mk.BEIJING


def at(day: int, hour: int = 0, minute: int = 0) -> int:
    """A moment of December 2026, Beijing time."""
    return int(dt.datetime(2026, 12, day, hour, minute, tzinfo=BJ).timestamp())


def week() -> list[dict]:
    """12-08: lost 4.70 at 09:00 and won 5.30 at 20:00 (+0.60 the day); 12-09 to 12-14: one window a day at 12:00, each
    won 5.30."""
    return ([rec("btc", at(8, 9), 0, "down", {"up": [(100, 10)]}), rec("btc", at(8, 20), 0, "up", {"up": [(100, 10)]})]
            + [rec("btc", at(d, 12), 0, "up", {"up": [(100, 10)]}) for d in range(9, 15)])


def balances() -> list[dict]:
    """The daily records of the week above: the total moves by each day's settled P&L and by nothing else."""
    out, total = [], 1000.0
    pnl_of = {7: 0.0, 8: 0.6, **{d: 5.3 for d in range(9, 15)}}
    for d in range(8, 16):
        total = round(total + pnl_of[d - 1], 2)
        out.append({"day": f"2026-12-{d:02d}", "at": at(d) + 5, "mode": "实盘", "cash": total, "reserved": 0.0, "open_orders": 0,
                    "unsettled": 0.0, "unclaimed": 0.0, "unclaimed_basis": "account", "total": total, "pnl_day_before": pnl_of[d - 1]})
    return out


class DaysTest(unittest.TestCase):
    """A number of days is Beijing days, as the page's 近 7 天; a day the time cuts says so."""

    def test_a_number_of_days_is_beijing_days(self):
        now = at(15, 15)
        span, label, rest = journal.span_args(["7"], now)
        self.assertEqual((span, label, rest), (journal.preset_span("7d", now), "近 7 天", []))    # the page's, to the second
        self.assertEqual(journal.span_args(["30"], now)[:2], (journal.preset_span("30d", now), "近 30 天"))
        self.assertEqual(journal.span_args(["1"], now)[:2], (journal.preset_span("today", now), "今天"))
        self.assertEqual(journal.span_args(["0.5"], now)[:2], ((now - 43200, float("inf")), "最近 0.5 天"))   # a fraction: back from now

    def test_telegrams_seven_days_are_the_pages(self):
        now = at(15, 15)
        e, *_ = make_engine(settings(PREOPEN_MARKETS="btc"), clock=Clock(now))
        e.save(*week())
        text = main.days(e, ["7"]).text
        page = journal.journal(week(), now, 60, journal.preset_span("7d", now))
        self.assertEqual(page["totals"]["range"]["pnl"], 31.8)                 # 12-09..12-14: six windows won
        self.assertIn("📅 每日盈亏（近 7 天，北京时间按开场日）", text)
        self.assertIn("合计：+$31.80 · 已结算 6（赢 6 输 0）", text)            # it was +$37.10: 12-08 from 15:00 on with it
        self.assertNotIn("12-08", text)                                        # ...listed as a day that won 1 and lost 0
        self.assertIn("（近 7 天）", main.review(e, ["7"]).text.splitlines()[0])

    def test_a_day_the_time_cuts_says_which_part_it_holds(self):
        now = at(15, 15)
        span = (at(8, 15), float("inf"))
        j = journal.journal(week(), now, 60, span)
        cut = {d["day"][5:]: d["cut"] for d in j["by_day"]}
        self.assertEqual(cut["12-08"], "15:00 起")
        self.assertEqual(set(cut[d] for d in cut if d != "12-08"), {""})
        self.assertEqual(journal.day_cut("2026-12-08", (at(8), at(8, 12))), "到 12:00")
        self.assertEqual(journal.day_cut("2026-12-08", (at(8, 9), at(8, 12))), "09:00～12:00")
        self.assertEqual(journal.day_cut("2026-12-08", (at(8), at(9))), "")            # the whole day
        self.assertEqual(journal.day_cut("2026-12-08", journal.preset_span("7d", now)), "")
        self.assertEqual(journal.day_cut("2026-12-08", None), "")
        table = journal.daily_table(j)
        self.assertEqual(table[0][-1], "这一天只算（时间范围切到的）")
        self.assertEqual([row[-1] for row in table[1:] if row[0] == "2026-12-08"], ["15:00 起"])
        self.assertNotIn("这一天只算（时间范围切到的）", journal.daily_table(journal.journal(week(), now, 60))[0])
        text = journal.review_text([], now, 60, "x", 100.0, j)
        self.assertIn("  12-08（15:00 起）：成交 1/1 场", text)
        self.assertIn("  12-09：成交 1/1 场", text)

    def test_telegrams_daily_lines_mark_the_cut_day(self):
        now = at(15, 15)
        e, *_ = make_engine(settings(PREOPEN_MARKETS="btc"), clock=Clock(now))
        e.save(rec("btc", at(15, 2), 0, "down", {"up": [(100, 10)]}), rec("btc", at(15, 9), 0, "up", {"up": [(100, 10)]}))
        text = main.days(e, ["0.5"]).text                                      # the last 12 hours: from 03:00
        self.assertIn("12-15 周二（03:00 起）  +$5.30  已结算 1（赢 1 输 0）", text)
        self.assertIn("12-15 周二  +$0.60  已结算 2（赢 1 输 1）", main.days(e, ["1"]).text)   # today, whole

    def test_the_page_shows_the_mark(self):
        self.assertIn("shortDay(x.day, x.weekday, x.cut)", web.PAGE)
        self.assertIn("shortDay(latest.day, latest.weekday, latest.cut)", web.PAGE)


class BalanceTest(unittest.TestCase):
    """The workbook's 余额: a day's review beside the day's change of the balance only when the review holds the day."""

    def rows(self, span):
        data, _ = export.build(week(), at(15, 15), 60, span, "x", refusal_log=[], settings={}, settings_log=[], mode="实盘",
                               balances=balances())
        head, *rows = read(data)["余额"]
        k, gap = head.index("前一天已结算盈亏$"), head.index("差额$（充值提现、奖励、费用、跨零点结算）")
        return {r[0]: (r[k], r[gap] if len(r) > gap else "") for r in rows}

    def test_a_span_beginning_inside_a_day(self):
        rows = self.rows((at(8, 15), float("inf")))            # the review's 12-08 is the 20:00 window alone (+5.30)
        self.assertEqual(rows["2026-12-09"], ("0.6", "0"))     # it read 5.3 and a difference of -4.7: money gone
        self.assertEqual(rows["2026-12-10"], ("5.3", "0"))

    def test_a_span_ending_inside_a_day(self):
        rows = self.rows(journal.custom_span("12-08 00:00", "12-08 12:00", at(15, 15)))   # the morning alone (-4.70)
        self.assertEqual(rows["2026-12-09"], ("0.6", "0"))     # it read -4.7 and a difference of 5.3

    def test_whole_days_take_the_reviews(self):
        rows = self.rows(journal.preset_span("7d", at(15, 15)))
        self.assertEqual(rows["2026-12-10"], ("5.3", "0"))
        self.assertEqual(self.rows(None)["2026-12-09"], ("0.6", "0"))


class WholeWindowTest(unittest.TestCase):
    """A window settled level by level waits whole on the cards, in a span's totals and under a price, as in the tables."""

    def setUp(self):
        self.now = T0 + 3600
        # one window, two levels, 10 up bought at each: 47¢ settled (down won: -4.70), 45¢ bought and not settled yet
        self.recs = [rec("btc", T0, 0, "down", {"up": [(100, 10)]}, price="0.47"),
                     rec("btc", T0, 1, "down", {"up": [(90, 10)]}, price="0.45", phase="closed")]
        self.keys = ("filled", "wins", "losses", "open", "open_cost", "cost", "pnl")
        self.waiting = {"filled": 1, "wins": 0, "losses": 0, "open": 1, "open_cost": 9.2, "cost": 0.0, "pnl": 0.0}

    def test_the_cards(self):
        j = journal.journal(self.recs, self.now, 60)
        self.assertEqual({k: j["totals"]["range"][k] for k in self.keys}, self.waiting)        # the tables' rule
        card = journal._finish(journal.card_totals(self.recs, self.now)["today"])
        self.assertEqual({k: card[k] for k in self.keys}, self.waiting)   # it lost 4.70 on the card while the table waited

    def test_a_spans_totals(self):
        s = journal.span_stats(self.recs, self.now, T0 - 1, self.now)
        self.assertEqual({k: s[k] for k in self.keys}, self.waiting)

    def test_a_price_opened_up(self):
        p = journal.price_markets(self.recs, self.now, 47.0)
        self.assertEqual((p["count"], p["pnl"], p["losing"]), (1, 0.0, 0))
        self.assertEqual((p["rows"][0]["pnl"], p["rows"][0]["result"]), (None, ""))
        by_price = journal.journal(self.recs, self.now, 60)["by_price"]
        self.assertEqual(next(x["pnl"] for x in by_price if x["price"] == 47.0), p["pnl"])

    def test_settled_whole_it_counts_everywhere(self):
        recs = [self.recs[0], rec("btc", T0, 1, "down", {"up": [(90, 10)]}, price="0.45")]     # both lost: -9.20
        card = journal._finish(journal.card_totals(recs, self.now)["today"])
        self.assertEqual((card["losses"], card["open"], card["pnl"]), (1, 0, -9.2))
        self.assertEqual(journal.span_stats(recs, self.now, T0 - 1, self.now)["pnl"], -9.2)
        self.assertEqual(journal.price_markets(recs, self.now, 47.0)["pnl"], -4.7)

    def test_the_cards_take_records_in_any_order_and_other_windows_alone(self):
        other = rec("eth", T0, 0, "up", {"up": [(100, 10)]})                                  # another window, settled: +5.30
        card = journal._finish(journal.card_totals([self.recs[1], other, self.recs[0]], self.now)["today"])
        self.assertEqual((card["wins"], card["open"], card["pnl"], card["open_cost"]), (1, 1, 5.3, 9.2))


class SentencesTest(unittest.TestCase):
    def test_the_rest_of_the_markets_holds_the_losing_ones_not_named(self):
        base = T0 - T0 % 3600
        lost = {"btc": 20, "eth": 18, "btc:15m": 16, "eth:15m": 15, "btc:1h": 14, "eth:1h": 4}   # of 24 windows each
        recs = [rec(m, base + 3600 * i, 0, "down" if i < n else "up", {"up": [(100, 10)]}) for m, n in lost.items() for i in range(24)]
        line = next(x for x in journal.journal(recs, base + 3600 * 30, 60)["summary"] if x["key"] == "coin")
        self.assertEqual(line["head"], "BTC、ETH、BTC 15分钟 等 在亏")
        # ETH 15分钟 -22.80 and BTC 1小时 -12.80 lose too, ETH 1小时 won 87.20: the three not named, +51.60 together
        self.assertEqual(line["text"], "BTC -$72.80；ETH -$52.80；BTC 15分钟 -$32.80；其余 3 个市场合计 +$51.60")

    def test_the_thin_end_of_the_takes_is_named(self):
        recs = [rec("btc", T0 + 300 * i, 0, "up" if i % 2 else "down", {"up": [(100, 50)]}, shares=50) for i in range(400)]
        recs += [rec("btc", T0 + 300 * (400 + i), 0, "up", {"up": [(100, 10)]}, shares=50) for i in range(5)]
        j = journal.journal(recs, T0 + 300 * 500, 60)
        self.assertEqual(j["take_verdict"], "样本还少（一边被吃 30 份以内的不到 30 场或 200 份），先别下结论")   # 5 windows, 50 shares
        few = journal.journal(recs[:3] + recs[-2:], T0 + 300 * 500, 60)
        self.assertIn("一边被吃 30 份以内、30 份以上的都不到 30 场或 200 份", few["take_verdict"])

    def test_filled_windows_are_set_over_the_started_ones(self):
        now = at(15, 15, 2)
        recs = [rec("btc", at(15, 14, 55), 0, "up", {"up": [(100, 10)]}),                        # started, filled, won
                rec("btc", at(15, 15), 0, "up", {}, phase="closed"),                            # started, nothing filled
                rec("btc", at(15, 15, 5), 0, "up", {"up": [(400, 10)]}, phase="active", cancel_lead=None),   # not started, filled
                rec("btc", at(15, 15, 10), 0, "up", {"up": [(700, 10)]}, phase="active", cancel_lead=None),
                rec("btc", at(15, 15, 15), 0, "up", {}, phase="active", cancel_lead=None)]
        j = journal.journal(recs, now, 60)
        self.assertEqual(j["by_day"][0]["fill_rate"], 50.0)                                     # one of the two started
        text = journal.review_text([], now, 60, "", 100.0, j)
        self.assertIn("  12-15：成交 1/2 场（另有 2 场还没开场已成交），30 份 $14.10", text)          # it read 成交 3/2 场
        self.assertIn("今天：报价 5 场（3 场还没开场），成交 3 场（双边 0），成交额 $14.10", text)   # ...and 报价 2 场，成交 3 场
        self.assertEqual(journal.fills_of({"filled": 4, "filled_started": 4, "quoted": 9}), "成交 4/9 场")
        self.assertEqual(journal.counts_of({"quoted": 9, "upcoming": 0, "filled": 4, "both": 1}), "报价 9 场，成交 4 场（双边 1）")

    def test_a_days_loss_is_warned_of_for_the_account_alone(self):
        now = at(15, 15, 2)
        recs = [rec("btc", at(15, 10, 5 * i), 0, "down", {"up": [(100, 10)]}) for i in range(3)]      # BTC today: -14.10
        recs += [rec("eth", at(15, 10, 5 * i), 0, "up", {"up": [(100, 10)]}) for i in range(4)]       # ETH today: +21.20
        e, *_ = make_engine(settings(PREOPEN_MARKETS="btc,eth"), clock=Clock(now))
        e.save(*recs)
        self.assertNotIn("今天已亏", main.review(e, []).text)            # the account is up 7.10 today
        self.assertNotIn("今天已亏", main.review(e, ["btc"]).text)       # it said 今天已亏 14.10 美元: BTC's, under the account's limit
        e.save(rec("eth", at(15, 11), 0, "down", {"up": [(100, 20)]}, shares=20))                   # ETH lost 9.40 more: -2.30 today
        self.assertIn("⚠️ 今天已亏 2.30 美元，没设日亏损上限", main.review(e, []).text)
        self.assertIn("⚠️ 今天已亏 2.30 美元", main.review(e, ["今天"]).text)
        for scope in (["btc"], ["昨天"], ["周末"], ["0.01"]):           # a market, another day, some days, the last minutes
            self.assertNotIn("今天已亏", main.review(e, scope).text, scope)

    def test_the_workbook_calls_a_price_losing_on_a_sample(self):
        now = T0 + 300 * 100
        recs = [rec("btc", T0 + 300 * i, 0, "up" if i < 21 else "down", {"up": [(100, 10)]}) for i in range(40)]   # 47¢: 21 of 40 won
        one = rec("btc", T0 + 300 * 41, 1, "down", {"up": [(100, 10)]}, price="0.45")                               # 45¢: one, lost

        def overview(records):
            data, _ = export.build(records, now, 60, None, "全部", refusal_log=[], settings={}, settings_log=[], mode="实盘")
            return {r[0]: r[1] for r in read(data)["总览"] if len(r) > 1}
        thin = "样本还少的价格（已结算不到 20 场，先别下结论）"
        got = overview(recs + [one])
        self.assertNotIn("亏钱的价格", got)                                   # as the page's 结论, which names no price here
        self.assertEqual([x for x in journal.journal(recs + [one], now, 60)["summary"] if x["key"] == "price"], [])
        self.assertEqual(got[thin], "45¢（1 场已结算，赢 0% < 保本 45%，盈亏 -4.50）")
        many = [rec("btc", T0 + 300 * (41 + i), 1, "up" if i < 5 else "down", {"up": [(100, 10)]}, price="0.45") for i in range(25)]
        got = overview(recs + many)                                           # 45¢: 5 of 25 won: 50 - 112.50 = -62.50
        self.assertEqual(got["亏钱的价格"], "45¢（25 场已结算，赢 20% < 保本 45%，盈亏 -62.50）")
        self.assertNotIn(thin, got)

    def test_the_replays_notes(self):
        # 30 windows cancelled at 60 s with the trades' times; 4 cancelled at 300 s (earlier: left out); 6 whose fill times
        # are not known (lumped: left out)
        recs = [rec("btc", T0 + 300 * i, 0, "up" if i % 2 else "down", {"up": [(100, 10)]}, cancel_lead=59.6, reason="到点撤单",
                    closing_at=T0 + 300 * i - 60) for i in range(30)]
        recs += [rec("btc", T0 + 300 * (30 + i), 0, "up", {"up": [(400, 10)]}, cancel_lead=299.6, reason="到点撤单",
                     closing_at=T0 + 300 * (30 + i) - 300) for i in range(4)]
        for i in range(6):
            start = T0 + 300 * (40 + i)
            q = rec("btc", start, 0, "up", {"up": [(100, 10)]}, cancel_lead=59.6, reason="到点撤单", closing_at=start - 60)
            q["orders"]["up"]["fills_at"] = []
            q["orders"]["up"]["first_fill"] = start - 100
            recs.append(q)
        c = journal.cancel_review(recs, T0 + 300 * 100, current=60)
        self.assertEqual((c["excluded"], c["early"], c["lumped"]), (10, 4, 6))
        note = dict(journal.cancel_notes(c))["说明"]
        self.assertIn("另有 4 场当时撤得更早，没算在内；6 场的成交时刻读不到，没算在内；", note)      # it said 另有 10 场当时撤得更早

    def test_times_guessed_never_say_a_gain_of_less_than_nothing(self):
        def seen(i, lead, result, cancel):
            start = T0 + 300 * i
            q = rec("btc", start, 0, result, {"up": [(lead, 10)]}, cancel_lead=cancel - 0.4, reason="到点撤单",
                    closing_at=start - cancel, cancel_due=start - cancel)
            q["orders"]["up"].update(seen=[[start - lead, "10"]], first_fill=start - lead, fills_at=[])
            return q
        recs = [seen(i, 150.0, "up" if i % 2 else "down", 120) for i in range(30)] + [seen(i, 70.0, "up", 60) for i in range(30, 35)]
        c = journal.cancel_review(recs, T0 + 300 * 100, current=60)
        self.assertEqual(c["state"], "approx")
        self.assertLess(c["gain"], 0)
        self.assertEqual(c["advice"], "成交时刻有 100% 是快照推算的，回放不够准，先不改撤单时间")   # it went on: 撤单会多 -26.50


class ChangesTest(unittest.TestCase):
    def test_a_change_runs_to_the_next_change_of_its_own_markets(self):
        hour = 3600
        base = T0 - T0 % 3600
        recs = [rec(m, base + 300 * i, 0, "up", {"up": [(100, 10)]}) for i in range(12 * 60) for m in ("btc", "eth")]   # 60 hours
        now = base + 60 * hour
        own = lambda d: json.dumps(d, sort_keys=True)  # noqa: E731
        btc = {"btc": {"PREOPEN_PRICE_CENTS": "45"}}
        log = [{"at": base + 20 * hour, "via": "网页", "changes": [["PREOPEN_MARKET_SETTINGS", "", own(btc)]]},
               {"at": base + 40 * hour, "via": "网页",
                "changes": [["PREOPEN_MARKET_SETTINGS", own(btc), own({**btc, "eth": {"PREOPEN_PRICE_CENTS": "44"}})]]}]
        read_ = lambda lo, hi: [q for q in recs if lo <= q["start"] < hi]  # noqa: E731
        eth, btc_row = journal.change_effects(read_, now, log)
        self.assertEqual((btc_row["scope"], btc_row["after_hours"], btc_row["after"]["quoted"]), ("BTC", 40.0, 480))   # to now: ETH's
        self.assertEqual((eth["scope"], eth["after_hours"], eth["before_hours"], eth["before"]["quoted"]), ("ETH", 20.0, 20.0, 240))
        # a global change in between cuts both; one of the same market cuts it
        log.insert(1, {"at": base + 30 * hour, "via": "网页", "changes": [["PREOPEN_SHARES", "10", "20"]]})
        rows = {r["scope"] or "全部": r for r in journal.change_effects(read_, now, log)}
        self.assertEqual((rows["BTC"]["after_hours"], rows["全部"]["after_hours"], rows["ETH"]["before_hours"]), (10.0, 10.0, 10.0))


if __name__ == "__main__":
    unittest.main()

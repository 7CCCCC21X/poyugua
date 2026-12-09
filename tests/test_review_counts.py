"""12-09, the live 7-day workbook checked: 12-06 read 502 windows quoted and none filled, every one of them withdrawn a
day ahead when the weekend was switched off; a level withdrawn and quoted again counted twice in the price table; the
cancel time to change was the six markets' together (2 分), while each market has a cancel time of its own and one of
them lost $222 by it; eight settings changes in an hour were eight rows of 0 hours before and after; the balance
sheet's resting orders read 「含在现金里」 at $404,567 on $1,944 of cash."""
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from helpers import T0, Clock, make_engine, settings
from test_review_basis import ENV, rec

import main
from preopen import config, export, journal
from preopen.console import Console

NOW = T0 + 86400 * 3
NAMES = {k: label for k, label, _ in config.CONTROL_KEYS}


def by_start(records):
    return sorted(records, key=lambda q: (q["start"], q["coin"], q["level"], q.get("attempt") or 0))


def withdrawn(coin, start, ahead, level=0, price="0.47", reason="设置不同（周末不挂）", fills=None, **extra):
    """A quote withdrawn `ahead` seconds before its start (no cancel at its time)."""
    return rec(coin, start, level, "up", fills or {}, price=price, cancel_lead=None, reason=reason,
               closing_at=start - ahead, placed=start - ahead - 3600, **extra)


def sheet(data, name):
    """A workbook sheet's cells as text, row by row."""
    import xml.etree.ElementTree as ET
    z = zipfile.ZipFile(io.BytesIO(data))
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    book = ET.fromstring(z.read("xl/workbook.xml"))
    names = [s.get("name") for s in book.find("m:sheets", ns)]
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        shared = ["".join(t.text or "" for t in si.iter(f"{{{ns['m']}}}t")) for si in ET.fromstring(z.read("xl/sharedStrings.xml"))]
    root = ET.fromstring(z.read(f"xl/worksheets/sheet{names.index(name) + 1}.xml"))
    rows = []
    for r in root.iter(f"{{{ns['m']}}}row"):
        cells = []
        for c in r.iter(f"{{{ns['m']}}}c"):
            v = c.find("m:v", ns)
            t = c.find(".//m:t", ns)
            text = t.text if t is not None else v.text if v is not None else ""
            cells.append(shared[int(text)] if c.get("t") == "s" else text or "")
        rows.append(cells)
    return rows


class QuotedTest(unittest.TestCase):
    def test_quotes_withdrawn_a_day_ahead_are_not_quotes(self):
        """Four windows quoted (and filled) on day 0; six of day 1 withdrawn 20000 s ahead (the weekend switched off):
        day 1 was not quoted at all, so the fill rate is 4 of 4 (it read 4 of 10, and day 1 0 of 6)."""
        day0 = [rec("btc", T0 + 300 * i, 0, "up", {"up": [(100, 10)]}) for i in range(4)]
        gone = [withdrawn("btc", T0 + 86400 + 300 * i, 20000) for i in range(6)]
        records = by_start(day0 + gone)
        j = journal.journal(records, NOW, 60)
        a = j["totals"]["all"]
        self.assertEqual((a["quoted"], a["filled"], a["fill_rate"]), (4, 4, 100.0))
        self.assertEqual(j["totals"]["range"]["quoted"], 4)
        day1 = journal.day_of(T0 + 86400)
        self.assertEqual({d["day"]: d["quoted"] for d in j["by_day"]}.get(day1, 0), 0)
        self.assertEqual(journal.card_totals(records, NOW)["all"]["quoted"], 4)                 # the page's cards
        self.assertEqual(journal.span_stats(records, NOW, T0, NOW)["quoted"], 4)               # 改参对比
        self.assertEqual(journal.cancel_review(records, NOW, 60)["windows"], 4)               # 撤单时间
        self.assertEqual([(p["price"], p["quotes"]) for p in j["by_price"]], [(47.0, 4)])     # 档位
        self.assertEqual(len(journal.quotes_rows(records)[0]) - 1, 10)   # 全部报价 still lists them, with the reason

    def test_what_still_counts(self):
        """Withdrawn 10 minutes ahead (it rested through most of the pre-open), cancelled at its time however early that
        is set, or bought something before it went: each is a quote."""
        records = [withdrawn("btc", T0, 600, reason="暂停"),
                   rec("btc", T0 + 300, 0, "up", {}, cancel_lead=2400.0, reason="到点撤单", closing_at=T0 + 300 - 2400),
                   withdrawn("btc", T0 + 600, 18000, fills={"up": [(19000, 10)]})]
        j = journal.journal(by_start(records), NOW, 60)
        self.assertEqual((j["totals"]["all"]["quoted"], j["totals"]["all"]["filled"]), (3, 1))
        self.assertEqual(j["totals"]["all"]["volume"], 4.7)                                    # its money counts

    def test_a_level_quoted_again_is_one_window_at_each_price(self):
        """Withdrawn a day ahead at 47¢ and quoted again at 48¢: one window, quoted at 48¢ only. Withdrawn 10 minutes
        ahead and quoted again at the same price: one quote there, not two (and its fills once, both sides together)."""
        moved = [withdrawn("btc", T0, 20000, reason="设置不同（价格或份数）"),
                 rec("btc", T0, 0, "up", {"up": [(100, 10)]}, price="0.48", attempt=1)]
        again = [withdrawn("eth", T0, 600, reason="设置不同（到期时间）", fills={"up": [(900, 5)]}),
                 rec("eth", T0, 0, "up", {"down": [(100, 10)]}, attempt=1)]
        j = journal.journal(by_start(moved + again), NOW, 60)
        self.assertEqual(j["totals"]["all"]["quoted"], 2)
        prices = {p["price"]: p for p in j["by_price"]}
        self.assertEqual({k: (p["quotes"], p["filled"], p["both"]) for k, p in prices.items()}, {48.0: (1, 1, 0), 47.0: (1, 1, 1)})
        self.assertEqual(prices[47.0]["shares"], 15.0)                                          # the money: record by record


def adverse(coin, i, n=20):
    """`coin`'s windows i..i+n: up bought 400 s ahead and won, then n more bought 20 s ahead and lost."""
    early = [rec(coin, T0 + 300 * k, 0, "up", {"up": [(400, 10)]}, cancel_lead=10.0) for k in range(i, i + n)]
    late = [rec(coin, T0 + 300 * k, 0, "down", {"up": [(20, 10)]}, cancel_lead=10.0) for k in range(i + n, i + 2 * n)]
    return early + late


def honest(coin, i, n=20):
    """`coin`'s windows bought 20 s ahead and won: cancelling earlier only loses."""
    return [rec(coin, T0 + 300 * k, 0, "up", {"up": [(20, 10)]}, cancel_lead=10.0) for k in range(i, i + n)]


class ByMarketTest(unittest.TestCase):
    NOW = T0 + 300 * 100

    def test_markets_that_want_different_times_are_said_one_by_one(self):
        """BTC loses on its late fills (30 s ahead is its best), ETH wins on them (its cancel time is its best): the
        whole's best is to keep 10 s, which is no market's answer; each market is said, and no button changes them
        all at once."""
        records = by_start(adverse("btc", 0) + honest("eth", 0))
        j = journal.journal(records, self.NOW, 10)
        c = j["cancel"]
        self.assertEqual((c["state"], c["recommend"], c["split"]), ("keep", None, True))
        m = {x["market"]: x for x in c["by_market"]}
        self.assertEqual([x["market"] for x in c["by_market"]], ["BTC", "ETH"])               # the most windows first
        self.assertEqual((m["BTC"]["state"], m["BTC"]["recommend"], m["BTC"]["gain"], m["BTC"]["filled"], m["BTC"]["best_filled"]),
                         ("change", 30, 94.0, 40, 20))
        self.assertEqual((m["ETH"]["state"], m["ETH"]["recommend"], m["ETH"]["actual"]), ("keep", None, 106.0))
        self.assertEqual(len(m["BTC"]["pnls"]), len(c["cands"]))
        self.assertTrue(c["advice"].startswith("几个市场合起来：现在的撤单时间（开场前 10 秒）已经是这些记录里最好的"))
        self.assertIn("各市场分开看不一样：BTC 改成开场前 30 秒（40 场比现在的开场前 10 秒多 94.00，有成交的从 40 场变成 20 场）；"
                      "ETH 不用改（现在的开场前 10 秒已经最好：20 场 +106.00）", c["advice"])
        line = {x["key"]: x for x in j["summary"]}["cancel"]
        self.assertEqual((line["tone"], line["head"]), ("warn", "撤单时间按市场分开看"))
        self.assertTrue(line["text"].startswith("BTC 改成开场前 30 秒"))
        text = journal.review_text([], self.NOW, 10, j=j)
        self.assertIn("按市场分开（各有各的撤单时间，和各自现在的比）", text)
        self.assertIn("BTC：实际 +12.00，现在的开场前 10 秒 +12.00，最好开场前 30 秒 +106.00：改成开场前 30 秒", text)
        rows, bold = journal.replay_sheet(c)
        title = next(i for i, r in enumerate(rows) if r and str(r[0]).startswith("按市场分开回放"))
        self.assertEqual(rows[title + 1][:5], ["市场", "现在的撤单时间", "可比场次", "有成交的场次", "实际盈亏$"])
        self.assertEqual(rows[title + 1][-3:], ["那样有成交的场次", "比现在的$", "建议"])
        self.assertEqual(rows[title + 2][:2], ["BTC", "10 秒"])
        self.assertEqual(rows[title + 2][-2:], [94.0, "改成开场前 30 秒"])
        self.assertEqual(rows[title + 3][-2:], [0.0, "不用改"])
        self.assertLessEqual({title, title + 1}, bold)
        e, clock, pub, x = make_engine(settings(**ENV, PREOPEN_CANCEL_SECONDS="10", PREOPEN_EXPIRY_SECONDS="5"), clock=Clock(self.NOW))
        for q in records:
            e.save(q)
        reply = main.review(e, [])
        self.assertNotIn("set_cancel", json.dumps(reply.markup))

    def test_markets_that_agree_keep_the_one_advice(self):
        """Both markets want 30 s: the whole's advice stands as it was, each market's row beside it."""
        records = by_start(adverse("btc", 0) + adverse("eth", 0))
        c = journal.journal(records, self.NOW, 10)["cancel"]
        self.assertEqual((c["state"], c["recommend"], c["split"], c["market_advice"]), ("change", 30, False, ""))
        self.assertTrue(c["advice"].startswith("改成开场前 30 秒撤单最好"))
        self.assertEqual([x["recommend"] for x in c["by_market"]], [30, 30])

    def test_one_market_and_thin_markets(self):
        one = journal.journal(by_start(adverse("btc", 0)), self.NOW, 10)["cancel"]
        self.assertEqual((one["by_market"], one["split"]), ([], False))
        self.assertEqual(journal.market_replay_table(one), [])
        thin = journal.journal(by_start(adverse("btc", 0) + honest("eth", 0, 5)), self.NOW, 10)["cancel"]
        eth = next(x for x in thin["by_market"] if x["market"] == "ETH")
        self.assertEqual((eth["state"], eth["verdict"]), ("thin", "成交还少，先不看"))
        self.assertFalse(thin["split"])  # BTC's 30 s is the whole's too; ETH's few fills say nothing either way


class ChangesTest(unittest.TestCase):
    LOG = [
        {"at": T0 + 36000, "via": "网页", "changes": [["PREOPEN_PRICE_CENTS", "47", "49"]]},
        {"at": T0 + 36060, "via": "网页", "changes": [["PREOPEN_PRICE_CENTS", "49", "47"]]},   # and back
        {"at": T0 + 36120, "via": "网页：BTC 的每边价格（¢）=48",
         "changes": [["PREOPEN_MARKET_SETTINGS", '{"eth": {"PREOPEN_PRICE_CENTS": "45"}}',
                      '{"btc": {"PREOPEN_PRICE_CENTS": "48"}, "eth": {"PREOPEN_PRICE_CENTS": "45"}}']]},
        {"at": T0 + 37800, "via": "网页：BTC 的开场前几秒撤单=63",
         "changes": [["PREOPEN_MARKET_SETTINGS", '{"btc": {"PREOPEN_PRICE_CENTS": "48"}, "eth": {"PREOPEN_PRICE_CENTS": "45"}}',
                      '{"btc": {"PREOPEN_CANCEL_SECONDS": "63", "PREOPEN_PRICE_CENTS": "48"}, "eth": {"PREOPEN_PRICE_CENTS": "45"}}']]},
    ]

    def records(self):
        return [rec(c, T0 + 300 * i, 0, "up", {"up": [(100, 10)]} if c == "btc" else {}) for i in range(288) for c in ("btc", "eth")]

    def effects(self, log, coins=None, now=T0 + 86400):
        records = self.records()
        return journal.change_effects(lambda lo, hi: [q for q in records if lo <= q["start"] < hi], now, log, coins)

    def test_changes_made_together_are_one_and_count_the_markets_they_touched(self):
        (ch,) = self.effects(self.LOG)
        self.assertEqual((ch["at"], ch["end"], ch["count"], ch["scope"]), (T0 + 36000, T0 + 37800, 4, "BTC"))
        self.assertEqual(ch["changes"], [["btc|PREOPEN_CANCEL_SECONDS", "（跟全局）", "63"], ["btc|PREOPEN_PRICE_CENTS", "（跟全局）", "48"]])
        self.assertEqual(ch["after_hours"], round((T0 + 86400 - (T0 + 37800)) / 3600, 1))      # from the last change on
        self.assertEqual(ch["before_hours"], ch["after_hours"])                                # as long (no change before it)
        self.assertEqual((ch["before"]["quoted"], ch["before"]["filled"]), (120, 120))         # BTC alone: the 10 h recorded
        self.assertEqual(ch["after"]["filled"], ch["after"]["quoted"])
        self.assertTrue(ch["via"].startswith("网页；网页：BTC 的每边价格（¢）=48；网页：BTC 的开场前几秒撤单=63"))
        self.assertEqual(journal.change_name("btc|PREOPEN_PRICE_CENTS", NAMES), "BTC 的" + NAMES["PREOPEN_PRICE_CENTS"])
        rows = journal.changes_table([ch], NAMES)
        self.assertEqual(rows[0][2:4], ["改了什么（几项一起改的，合起来看）", "只算这些市场"])
        self.assertIn(f"BTC 的{NAMES['PREOPEN_CANCEL_SECONDS']}：（跟全局） → 63", rows[1][2])
        self.assertEqual(rows[1][3], "BTC")

    def test_a_change_undone_another_market_and_a_global_one(self):
        undone = self.LOG[:2]
        self.assertEqual(self.effects(undone), [])                                              # changed and changed back
        self.assertEqual(self.effects(self.LOG, coins=["eth"]), [])                            # BTC's change: not ETH's
        glob = self.LOG + [{"at": T0 + 72000, "via": "Telegram", "changes": [["PREOPEN_SHARES", "10", "30"]]}]
        late, early = self.effects(glob)
        self.assertEqual((late["scope"], late["count"], late["changes"]), ("", 1, [["PREOPEN_SHARES", "10", "30"]]))
        self.assertEqual(late["before"]["quoted"], 2 * late["before_hours"] * 12)                # both markets
        self.assertEqual(early["after_hours"], round((T0 + 72000 - (T0 + 37800)) / 3600, 1))   # until the next one
        self.assertEqual(self.effects(glob, coins=["eth"])[0]["scope"], "")                     # the filter's market

    def test_the_page_gets_the_names_of_a_markets_own_settings(self):
        async def run():
            e, clock, pub, x = make_engine(settings(**ENV), clock=Clock(T0 + 86400))
            for q in self.records()[:40]:
                e.save(q)
            e.settings_log.extend(self.LOG)
            c = Console(e, ENV, Path(tempfile.mkdtemp()) / "c.json", {})
            return await c.review({"range": "all"})
        import asyncio
        d = asyncio.run(run())
        self.assertEqual(d["labels"], {"btc|PREOPEN_CANCEL_SECONDS": "BTC 的" + NAMES["PREOPEN_CANCEL_SECONDS"],
                                       "btc|PREOPEN_PRICE_CENTS": "BTC 的" + NAMES["PREOPEN_PRICE_CENTS"]})


class BalanceLabelTest(unittest.TestCase):
    def test_the_resting_orders_are_not_said_to_be_in_the_cash(self):
        head = export.BALANCE_HEAD
        self.assertIn("挂单合计$（各场共用现金，合计可远超现金）", head)
        self.assertFalse(any("含在现金里" in h for h in head))


class PageTest(unittest.TestCase):
    def test_the_page_has_the_markets_replay_and_the_batch_note(self):
        from preopen import web
        page = web.PAGE_HTML.decode()
        for x in ('id="cByMarket"', 'id="cMarkets"', "C.split", "c.scope", "c.end || c.at"):
            self.assertIn(x, page)


if __name__ == "__main__":
    unittest.main()

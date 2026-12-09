"""12-10: the cards at the top of the review were 今天 / 近 7 天 / 累计; yesterday's P&L was only further down (the
filter's 昨天, 每日汇总). A fourth card, 昨天, counted as the others are (the whole ledger, Beijing days by the windows'
start, whatever the filter): in the review, in the console's cards (the days before today kept, today's added), on the
page (one row of four on a desktop, two by two on a phone) and in Telegram's /review."""
import re
import tempfile
import unittest
from pathlib import Path

from helpers import T0, make_engine, settings
from test_review_basis import ENV, rec

import main
from preopen import journal, web
from preopen.console import Console

NOW = T0 + 6 * 3600                              # 2026-11-13 16:30 Beijing
TODAY = journal.day_start(NOW)


def ledger():
    """Two days ago BTC +5.30; yesterday BTC -4.70, ETH on both sides +0.60 and SOL quoted with nothing filled; today
    ETH +5.30."""
    return [rec("btc", int(TODAY - 2 * 86400 + 36000), 0, "up", {"up": [(100, 10)]}),
            rec("btc", int(TODAY - 86400 + 36000), 0, "down", {"up": [(100, 10)]}),
            rec("eth", int(TODAY - 86400 + 36000), 0, "up", {"up": [(100, 10)], "down": [(50, 10)]}),
            rec("sol", int(TODAY - 86400 + 43200), 0, "up", {}),
            rec("eth", int(TODAY + 32400), 0, "up", {"up": [(100, 10)]})]


def figures(t):
    return t["quoted"], t["filled"], t["both"], t["volume"], t["pnl"]


YESTERDAY = (3, 2, 1, 14.1, -4.1)


class CardsTest(unittest.TestCase):
    def test_yesterday_is_a_card_of_the_whole_ledger(self):
        j = journal.journal(ledger(), NOW)
        self.assertEqual(figures(j["totals"]["yesterday"]), YESTERDAY)       # was: no such card
        self.assertEqual([j["totals"][k]["pnl"] for k in ("today", "7d", "all")], [5.3, 6.5, 6.5])
        # the filter's 昨天 says the same, and the card stays whatever the filter shows
        chosen = journal.journal(ledger(), NOW, span=journal.preset_span("yesterday", NOW))
        self.assertEqual(chosen["totals"]["range"], j["totals"]["yesterday"])
        other = journal.journal(ledger(), NOW, span=journal.preset_span("today", NOW), coins=["eth"])
        self.assertEqual(other["totals"]["yesterday"], j["totals"]["yesterday"])

    def test_the_cards_made_in_two_parts_as_the_console_makes_them(self):
        records = sorted(ledger(), key=lambda q: q["start"])
        before = journal.card_totals([q for q in records if q["start"] < TODAY], NOW)
        fresh = journal.card_totals([q for q in records if q["start"] >= TODAY], NOW)
        cards = journal.add_cards(before, fresh)
        self.assertEqual(set(cards), set(journal.CARDS))
        self.assertEqual(set(journal.CARDS), {"today", "yesterday", "7d", "all"})
        self.assertEqual(cards, journal.card_totals(records, NOW))
        j = journal.journal(ledger(), NOW, span=journal.preset_span("today", NOW), cards=cards)
        self.assertEqual(j["totals"]["yesterday"], journal.journal(ledger(), NOW)["totals"]["yesterday"])


class ConsoleTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_page_gets_yesterday_and_the_next_day_moves_it(self):
        e, clock, pub, x = make_engine(settings(**ENV))
        clock.t = NOW
        for q in ledger():
            e.save(q)
        c = Console(e, ENV, Path(tempfile.mkdtemp()) / "c.json", {})
        r = await c.review({"range": "today"})
        self.assertEqual(figures(r["totals"]["yesterday"]), YESTERDAY)
        self.assertEqual(figures(r["totals"]["range"])[-1], 5.3)              # the filter: today
        clock.t = NOW + 86400                                                 # the next day: yesterday is today's ETH
        r = await c.review({"range": "all"})
        self.assertEqual(figures(r["totals"]["yesterday"]), (1, 1, 0, 4.7, 5.3))
        self.assertEqual(figures(r["totals"]["today"]), (0, 0, 0, 0.0, 0.0))


class TelegramTest(unittest.TestCase):
    def test_review_says_yesterday_when_there_was_any(self):
        e, clock, pub, x = make_engine(settings(**ENV))
        clock.t = NOW
        for q in ledger():
            e.save(q)
        text = main.review(e, []).text
        lines = [x for x in text.splitlines() if re.match(r"(今天|昨天|近 7 天|累计)：", x)]
        self.assertEqual([x.split("：")[0] for x in lines], ["今天", "昨天", "近 7 天", "累计"])
        self.assertIn("昨天：报价 3 场，成交 2 场（双边 1），成交额 $14.10，赢 1 输 1，盈亏 -4.10 美元", text)
        # nothing yesterday: no line for it
        quiet = [q for q in ledger() if journal.day_of(q["start"]) != journal.day_of(NOW - 86400)]
        self.assertNotIn("昨天：", journal.review_text(quiet, NOW))
        self.assertIn("近 7 天：", journal.review_text(quiet, NOW))


class PageTest(unittest.TestCase):
    page = web.PAGE_HTML.decode()

    def test_four_cards_one_row_on_a_desktop_two_by_two_on_a_phone(self):
        script = self.page[self.page.index("<script>"):]
        trio = re.search(r"const TRIO = (\[\[.*?\]\]);", script).group(1)
        cards = re.findall(r'\["([\w]+)", "([^"]+)", "([\w]+)"\]', trio)
        self.assertEqual(cards, [("today", "今天", "today"), ("yesterday", "昨天", "yesterday"), ("7d", "近 7 天", "7d"),
                                 ("all", "累计", "all")])
        self.assertEqual([k for k, _, _ in cards], list(journal.CARDS))          # each card the review sends
        presets = set(re.findall(r'\["(\w+)", "[^"]+"\]', re.search(r"const RANGES = (\[\[.*?\]\]);", script).group(1)))
        self.assertLessEqual({r for _, _, r in cards}, presets)                 # a tap on one picks its filter
        style = self.page[:self.page.index("</style>")]
        phone = style.rindex("@media (max-width:640px) {")
        self.assertIn(".trio { grid-template-columns:repeat(4, minmax(0, 1fr)); }", style[:phone])
        self.assertIn(".trio { grid-template-columns:repeat(2, minmax(0, 1fr)); gap:8px; }", style[phone:])
        self.assertIn("这四张是全部记录，不受下面的筛选影响；点一张只看那段时间", self.page)


if __name__ == "__main__":
    unittest.main()

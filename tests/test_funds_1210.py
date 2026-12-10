"""12-10: "资金可以共用的". The same balance backs every window (Polymarket checks each market's orders against the
balance on its own), which the bot already did, but every funds text said "各场分别核对余额，不共用" and read as the
opposite. And a settings change from 8 levels to 9 (BTC, 48¢ first to 49¢ first) showed "61 场余额不够（余额 $1178.80，
一场的第一档要 $29.40 起）": each window's old orders ($968.80) were still being withdrawn when the new 9th level
($236.80) was wanted, so the window had $210 of room; once the old orders went, the whole new ladder ($998.20) fit. A
window that cannot be quoted is now told by why: changing its orders, another order in its market, its own levels
taking the balance (quoted in part), or the balance less than a level, with the need of the level that does not fit."""
import json
import unittest
from decimal import Decimal as D

from helpers import make_engine, settings, tick

from preopen import markets as mk
from preopen import web
from preopen.exchange import OrderSpec


def quotes(e, slug=None, phase=None):
    return sorted((q for q in e.ledger.rows.values() if (slug is None or q["slug"] == slug) and (phase is None or q["phase"] == phase)),
                  key=lambda q: (q["start"], q["coin"], q["level"], q["attempt"]))


class FundsTextTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_window_changing_its_orders_is_not_short_of_money(self):
        """The 12-10 screenshot in small: two levels rest ($29.00 a window, 49¢×10 and 48¢×20, both sides), the
        settings move to three ($39.00: 50¢×10, 49¢×10, 48¢×20) on a $40 balance. Every old level is withdrawn (its
        price changed); the new third level is wanted at once and does not fit beside the old $29.00."""
        old = dict(PREOPEN_MARKETS="btc", PREOPEN_LEVELS="48x20", PAPER_BALANCE_USD="40")
        e, clock, pub, x = make_engine(settings(**old), balance="40")
        start = mk.window_starts(clock.t, e.s)[0]
        slug = pub.list_window("btc", start)["slug"]
        await tick(e)
        self.assertEqual({q["level"] for q in quotes(e, slug, "active")}, {0, 1})
        e.apply_settings(settings(**{**old, "PREOPEN_PRICE_CENTS": "50", "PREOPEN_LEVELS": "49x10,48x20"}))
        listing = e.listings[slug]
        self.assertEqual(e.wanted(listing), [2])                    # the new level; the old two are being withdrawn
        e.sweep()
        self.assertIn("1 场在换单：这一场的旧单撤完就挂新单", e.budget_note)
        self.assertNotIn("余额不够", e.budget_note)                    # was: "1 场余额不够（…第一档要 $10.00 起…）"
        self.assertNotIn("挂不上", e.budget_note)
        why = e.budget_problem(listing, e.wanted(listing))
        self.assertTrue(why.startswith("在换单，这一场的旧单撤完就挂新单：余额 $40.00，正在撤 $29.00，再挂一档要 $19.20"), why)
        await tick(e, 1)                                             # the old orders' cancels
        await tick(e, 1)                                             # the new level rests first
        self.assertEqual({q["level"] for q in quotes(e, slug, "active")}, {2})
        for _ in range(3):                                           # the old records closed, then the free wait:
            await tick(e, 5)                                         # the first two levels again, at their new prices
        self.assertEqual({(q["level"], D(q["price"])) for q in quotes(e, slug, "active")},
                         {(0, D("0.50")), (1, D("0.49")), (2, D("0.48"))})   # the whole new ladder: $39.00 of $40
        self.assertEqual(e.budget_note, "")

    async def test_a_window_quoted_in_part_says_what_a_full_one_needs(self):
        """$60 for a $109.00 ladder (49¢×10, 48¢×20, 40¢×100): the first two levels rest, the third waits. Said as
        quoted in part, with the full need, not "余额不够" with the first level's $9.80."""
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc", PREOPEN_LEVELS="48x20,40x100"), balance="60")
        start = mk.window_starts(clock.t, e.s)[0]
        slug = pub.list_window("btc", start)["slug"]
        await tick(e)
        await tick(e, 5)
        self.assertEqual({q["level"] for q in quotes(e, slug, "active")}, {0, 1})
        self.assertIn("1 场只挂了前几档（一场挂满要 $109.00，余额 $60.00 不够）", e.budget_note)
        self.assertNotIn("第一档要 $9.80", e.budget_note)
        why = e.budget_problem(e.listings[slug], e.wanted(e.listings[slug]))
        self.assertTrue(why.startswith("余额只够这一场的前几档：余额 $60.00，这一场挂着 $29.00，再挂一档要 $80.00"), why)

    async def test_a_balance_below_a_level_says_that_levels_need(self):
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"), balance="5")
        pub.list_window("btc", mk.window_starts(clock.t, e.s)[0])
        await tick(e)
        await tick(e, 5)
        self.assertEqual(x.placed, [])
        self.assertIn("1 场一档也挂不上：余额 $5.00，一档就要 $9.80", e.budget_note)

    async def test_another_order_in_the_window_is_named(self):
        """The website's $10 BUY in window a, $15 balance: a is short because of it, b has all $15."""
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"), balance="15")
        a, b = mk.window_starts(clock.t, e.s)[:2]
        ma = pub.list_window("btc", a)
        pub.list_window("btc", b)
        token = json.loads(ma["clobTokenIds"])[0]
        await x.place([OrderSpec("website/up", token, D("0.50"), D("20"), a + 30, market=ma["conditionId"])])
        await tick(e)
        await tick(e, 5)
        self.assertEqual([q["start"] for q in quotes(e)], [b])
        self.assertIn("1 场被同一场里别的挂单占了余额（账户里不是本程序挂的买单共 $10.00", e.budget_note)
        why = e.budget_problem(e.listings[ma["slug"]], e.wanted(e.listings[ma["slug"]]))
        self.assertTrue(why.startswith("这一场里别的挂单占了余额：余额 $15.00，别的挂单 $10.00，再挂一档要 $9.80"), why)

    async def test_no_text_says_the_windows_do_not_share_the_balance(self):
        """The overview's 余额 card and 每边 line, the status (📌) and the check (🩺) said "各场不共用" / "各场分别核对余额，
        不共用"; they say the same balance backs every window."""
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"), balance="100")
        await e.account_once()
        for text in (e.status_text(), e.check_text(), web.PAGE):
            self.assertNotIn("不共用", text)
        self.assertIn("同一笔余额每场都能用，一场的挂单合计不超过余额就能挂", e.status_text())
        self.assertIn("同一笔余额每场都能用；成交缓冲 $90.20（成交花掉的钱超过它，新挂的场次先挂前几档）", e.check_text())
        self.assertIn("每场占用 ${perWindow(d)}，同一笔余额每场都能用", web.PAGE)
        self.assertIn("放得下几档挂几档", web.PAGE)                    # was: "不够一场，挂不了" (the first levels rest)


if __name__ == "__main__":
    unittest.main()

"""按挂价 a market at a time (12-17: "这里可以各个市场单独看"): the review sends each market's by-price rows beside the
total's, counted the same way (a window once at a price, both sides, settled money only), so that the markets add up to
the total; the page's chips switch the table between them, and 看场次 then lists that market's windows only."""
import unittest

from helpers import T0
from test_review_basis import rec

from preopen import journal, web

SCRIPT = web.PAGE
SUMMED = ("quotes", "upcoming", "filled", "settled_filled", "both", "shares", "volume", "cost", "payout", "pnl")


def records():
    out = []
    for i in range(4):   # BTC: four windows at 47¢ buying up, two won, two lost; 46¢ buying down in the first two
        start, result = T0 + 300 * i, "up" if i % 2 == 0 else "down"
        out.append(rec("btc", start, 0, result, {"up": [(100, 10)]}))
        if i < 2:
            out.append(rec("btc", start, 1, result, {"down": [(90, 20)]}, price="0.46"))
    for i in range(3):   # ETH: three windows at 47¢, both sides bought in the first (counted both), one not settled yet
        start = T0 + 300 * i
        fills = {"up": [(100, 10)], "down": [(80, 10)]} if i == 0 else {"down": [(100, 5)]}
        out.append(rec("eth", start, 0, "down", fills, phase="settled" if i < 2 else "active"))
    out.append(rec("btc:15m", T0, 0, "up", {}, price="0.47"))   # BTC 15分钟: quoted at 47¢, nothing bought
    out.append(rec("sol", T0 + 7200 * 3, 0, None, {}, phase="active"))   # SOL: not started yet (upcoming)
    return out


class PriceByMarketTest(unittest.TestCase):
    def setUp(self):
        self.j = journal.journal(records(), T0 + 7200, 60)

    def test_each_market_alone_adds_up_to_the_total(self):
        per, total = self.j["by_price_market"], {r["price"]: r for r in self.j["by_price"]}
        self.assertEqual(set(per), {"btc", "eth", "btc:15m", "sol"})
        for price, row in total.items():
            mine = [r for rows in per.values() for r in rows if r["price"] == price]
            for k in SUMMED:
                with self.subTest(price=price, field=k):
                    self.assertAlmostEqual(sum(r[k] for r in mine), row[k], places=6)
        self.assertEqual([r["price"] for r in per["btc"]], [47.0, 46.0])       # the highest price first, as the total

    def test_a_markets_rows_are_its_own(self):
        btc = {r["price"]: r for r in self.j["by_price_market"]["btc"]}
        self.assertEqual((btc[47.0]["quotes"], btc[47.0]["filled"], btc[47.0]["win_rate"]), (4, 4, 50.0))
        self.assertAlmostEqual(btc[47.0]["pnl"], 2 * 10 - 4 * 10 * 0.47, places=6)
        self.assertEqual((btc[46.0]["quotes"], btc[46.0]["win_rate"], btc[46.0]["levels"]), (2, 50.0, "2"))
        self.assertAlmostEqual(btc[46.0]["pnl"], 20 - 40 * 0.46, places=6)
        eth = self.j["by_price_market"]["eth"][0]
        self.assertEqual((eth["quotes"], eth["filled"], eth["both"], eth["settled_filled"]), (3, 3, 1, 2))
        self.assertAlmostEqual(eth["pnl"], (10 - 20 * 0.47) + (5 - 5 * 0.47), places=6)   # the waiting window not in it
        quiet = self.j["by_price_market"]["btc:15m"][0]
        self.assertEqual((quiet["quotes"], quiet["filled"], quiet["fill_rate"]), (1, 0, 0.0))
        self.assertEqual(self.j["by_price_market"]["sol"][0]["upcoming"], 1)

    def test_look_at_the_windows_of_one_market_at_a_price(self):
        rows = journal.price_markets(records(), T0 + 7200, 47, None, ["eth"])["rows"]
        self.assertEqual({r["coin"] for r in rows}, {"ETH"})                   # what 看场次 asks with coins=<the market>

    def test_the_page_switches_the_table_not_the_filter(self):
        for text in ('<div class="chips" id="pMkts" hidden></div>', "function renderPrice() {", "  renderPrice();\n",
                     "data-pm=\"\">全部市场</button>", 'const rows = (state.pMkt && keys.length > 1 ? per[state.pMkt] : d.by_price) || [];',
                     'if (one) query.set("coins", one);', "state.pMkt = el.dataset.pm; priceSeq++;",
                     '${one ? esc(marketNames()[one] || one.toUpperCase()) + " · " : ""}${d.price}¢ 成交的',
                     "表上面那排按钮只看一个市场"):
            self.assertIn(text, SCRIPT)
        self.assertNotIn("loadJournal({coins: [el.dataset.pm]", SCRIPT)          # the chips do not change the filter


if __name__ == "__main__":
    unittest.main()

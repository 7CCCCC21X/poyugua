"""导出和复盘按市场: /export eth (the workbook, the CSV files, the raw ledger of a market alone, named so), also for a
market no longer quoted; the ledger lists every market with records, and the page's filters offer them."""
import tempfile
import unittest
from pathlib import Path

from helpers import T0, Clock, make_engine, settings
from test_export import read
from test_export_audit import lines
from test_review_basis import rec

import main
from preopen import markets as mk
from preopen import web
from preopen.console import Console
from preopen.ledger import Ledger

NOW = T0 + 5 * 86400


def slugged(coin, start, *a, **kw):
    """A record keyed as the bot keys them (the slug first)."""
    q = rec(coin, start, *a, **kw)
    q["slug"] = mk.slug_of(coin, start)
    q["key"] = f"{q['slug']}#{q['level']}@0"
    return q


def engine():
    e, *_ = make_engine(settings(PREOPEN_MARKETS="btc,sol"), clock=Clock(NOW))      # ETH no longer quoted
    old = [slugged("eth", T0 + 300 * i, 0, "down", {"up": [(100, 10)]}) for i in range(3)]
    old += [slugged("btc:15m", T0, 0, "up", {"up": [(100, 10)]}), slugged("btc", T0, 0, "up", {"up": [(100, 10)]})]
    e.save(*old)
    e.ledger.archive_old(NOW)
    e.save(slugged("btc", NOW - 3600, 0, "up", {"up": [(100, 10)]}), slugged("sol", NOW - 3600, 0, "down", {"down": [(100, 10)]}))
    return e


class LedgerTest(unittest.TestCase):
    def test_every_market_with_records(self):
        led = Ledger(":memory:")
        self.assertEqual(led.markets_seen(), [])
        e = engine()
        self.assertEqual(e.ledger.archive_count(), 5)
        self.assertEqual(e.ledger.markets_seen(), ["btc", "btc:15m", "eth", "sol"])      # archived and working
        asked = []
        real = e.ledger.conn
        class Counting:
            def execute(self, sql, *a):
                asked.append(sql)
                return real.execute(sql, *a)
            def __getattr__(self, name):
                return getattr(real, name)
        e.ledger.conn = Counting()
        e.ledger.markets_seen()
        self.assertEqual(len(asked), 4)                                                   # a lookup a market, and one more


class ConsoleTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_filters_offer_a_market_no_longer_quoted(self):
        e = engine()
        c = Console(e, {"PREOPEN_MARKETS": "btc,sol"}, Path(tempfile.mkdtemp()) / "c.json", {})
        # with its group and length: the review's quick chips (12-17)
        self.assertEqual(c.known_markets(), [{"key": "btc", "name": "BTC", "on": True, "group": "加密", "kind": "5m"},
                                             {"key": "sol", "name": "SOL", "on": True, "group": "加密", "kind": "5m"},
                                             {"key": "eth", "name": "ETH", "on": False, "group": "加密", "kind": "5m"},
                                             {"key": "btc:15m", "name": "BTC 15分钟", "on": False, "group": "加密", "kind": "15m"}])
        review = await c.review({"range": "all", "coins": "eth"})
        self.assertEqual([m["key"] for m in review["markets"]], ["btc", "sol", "eth", "btc:15m"])
        self.assertEqual(review["totals"]["range"]["filled"], 3)                          # ETH's alone
        orders = await c.orders("all", "eth")
        self.assertEqual((len(orders["rows"]), orders["markets"][2]["on"]), (3, False))
        name, data = await c.xlsx({"range": "all", "coins": "eth"})
        self.assertIn("ETH", name)


class TelegramTest(unittest.IsolatedAsyncioTestCase):
    async def test_export_a_market_alone(self):
        e = engine()
        reply = main.export(e, ["eth"])
        (name, data), = reply.files
        self.assertTrue(name.startswith("复盘_ETH_全部_") and name.endswith(".xlsx"), name)
        self.assertIn("ETH_全部的复盘数据：3 场有成交", reply.text)
        coins = {row[2] for row in read(data)["市场盈亏"][1:]}                              # the market sheet's coin column
        self.assertEqual(coins, {"ETH"})
        both = main.export(e, ["btc", "eth", "7"])
        self.assertTrue(both.files[0][0].startswith("复盘_BTCETH_近7天_"), both.files[0][0])
        files = main.export(e, ["csv", "eth"]).files
        self.assertTrue(all("_ETH_" in name for name, _ in files), [n for n, _ in files])
        self.assertEqual(files[0][1].decode("utf-8").count("\n") - 1, 3)                   # 市场盈亏: ETH's three windows
        raw = main.export(e, ["账本", "eth"])
        self.assertTrue(raw.files[0][0].startswith("账本原始记录_ETH_全部_"), raw.files[0][0])
        self.assertEqual({q["coin"] for q in lines(raw.files[0][1])}, {"eth"})
        self.assertIn("3 条记录", raw.text)
        self.assertIn("看不懂：比特币", main.export(e, ["比特币"]).text)
        self.assertIn("/export eth", main.EXPORT_USAGE)


class DownloadNameTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_csv_named_in_chinese_reads_in_every_browser(self):
        """The page takes the server's name now: a raw 全部 in the header read as å¨é¨ (headers are Latin-1)."""
        from test_web_telegram import FakeApp

        class App(FakeApp):
            async def csv(self, kind, query=None):
                return "preopen-markets-全部_ETH.csv", "a,b\n"
        s = web.WebServer(0, App(), web_key="correct-horse-battery")
        auth = {"authorization": "Bearer correct-horse-battery"}
        status, ctype, body, extra = await s.respond("GET", "/api/journal.csv?kind=markets&coins=eth", auth, b"")
        header = dict(extra)["Content-Disposition"]
        self.assertEqual(status, 200)
        header.encode("ascii")                                                            # nothing a browser misreads
        self.assertIn('filename="preopen-markets-_ETH.csv"', header)
        self.assertIn("filename*=UTF-8''preopen-markets-%E5%85%A8%E9%83%A8_ETH.csv", header)


class PageTest(unittest.TestCase):
    def test_downloads_take_the_servers_name_and_the_filters_the_markets(self):
        page = web.PAGE_HTML.decode()
        self.assertIn("const name = r.name ||", page)                        # the server's name for it, then the page's own
        self.assertIn("a.download = name;", page)
        self.assertIn("state.journal.markets", page)
        self.assertIn("（已不挂）", page)


if __name__ == "__main__":
    unittest.main()

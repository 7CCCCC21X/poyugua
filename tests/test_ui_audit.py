"""The 11-29 UI audits (two reports on 232664a): the console's writes one at a time, a reset that would switch the mode
only once confirmed, Telegram's resume asked first and its daily button keeping the review's scope; and the page's
script as it reads (Telegram's script never in the head, controls a keyboard reaches, fills white text reads on, the
answer to a write said as it is, one polling chain)."""
import asyncio
import re
import tempfile
import unittest
import unittest.mock
from decimal import Decimal as D
from pathlib import Path

from helpers import T0, Clock, make_engine, settings

import main
from preopen import config, web
from preopen.console import Console
from preopen.telegram import CONFIRM_RESUME

ENV = {"PREOPEN_MARKETS": "btc,eth", "PREOPEN_AHEAD_MINUTES": "60"}
KEY = "0x" + "11" * 32


def contrast(a: str, b: str) -> float:
    def lum(hexv: str) -> float:
        rgb = [int(hexv[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        r, g, bl = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
        return 0.2126 * r + 0.7152 * g + 0.0722 * bl
    hi, lo = sorted((lum(a), lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


class ConsoleTest(unittest.IsolatedAsyncioTestCase):
    async def test_one_write_at_a_time(self):
        e, *_ = make_engine(settings(**ENV))
        c = Console(e, ENV, Path(tempfile.mkdtemp()) / "c.json", {})
        seen, real = [], c._change

        async def slow(body):                        # a mode switch waits seconds for its cancels
            seen.append(("in", body["value"]))
            await asyncio.sleep(0.05)
            out = await real(body)
            seen.append(("out", body["value"]))
            return out
        c._change = slow
        await asyncio.gather(c.change({"name": "PREOPEN_SHARES", "value": "20"}), c.change({"name": "PREOPEN_SHARES", "value": "30"}))
        self.assertEqual(seen, [("in", "20"), ("out", "20"), ("in", "30"), ("out", "30")])   # never interleaved
        self.assertEqual(e.s.first.shares, D(30))

    async def test_a_reset_that_switches_the_mode_only_when_confirmed(self):
        env = {**ENV, "LIVE": "on", "POLY_PRIVATE_KEY": KEY}           # the environment says live; the page said paper
        e, *_ = make_engine(config.from_env({**env, "LIVE": "off"}))
        c = Console(e, env, Path(tempfile.mkdtemp()) / "c.json", {"LIVE": "off"})
        switched = []

        async def switch_live(new):
            switched.append(new.live)
            return True, "切换了"
        c.switch_live = switch_live
        for body in ({"reset": "LIVE"}, {"reset_all": True}):
            ok, text = await c.change(body)
            self.assertFalse(ok)
            self.assertIn("这会把模式从「模拟（不下真实单）」切到「实盘」", text)
        self.assertEqual((switched, c.overrides), ([], {"LIVE": "off"}))
        ok, text = await c.change({"reset_all": True, "confirm_live": True})
        self.assertEqual((ok, switched), (True, [True]))
        paper, *_ = make_engine(settings(**ENV, PREOPEN_SHARES="20"))
        c = Console(paper, ENV, Path(tempfile.mkdtemp()) / "c.json", {"PREOPEN_SHARES": "20"})
        ok, text = await c.change({"reset": "PREOPEN_SHARES"})               # a reset that switches nothing: as before
        self.assertTrue(ok, text)
        self.assertEqual(paper.s.first.shares, D(10))


class TelegramTest(unittest.IsolatedAsyncioTestCase):
    async def test_resume_asks_first(self):
        e, *_ = make_engine(settings(**ENV))
        e.pause("测试")
        handle = main.commander(e.s, e, None, None)
        reply = await handle("/resume", [])
        self.assertTrue(e.paused)                                           # one tap starts nothing
        self.assertIn("确定恢复挂单吗", reply.text)
        mark = reply.markup["inline_keyboard"][0][0]["callback_data"]
        self.assertEqual(mark, CONFIRM_RESUME + e.pause_mark())             # the pause it was offered under (12-08)
        self.assertEqual(await handle("/" + mark, []), "▶️ 已恢复挂单")
        self.assertFalse(e.paused)

    async def test_the_daily_button_keeps_the_reviews_scope(self):
        e, *_ = make_engine(settings(**ENV), clock=Clock(T0 + 3 * 86400))
        last = main.review(e, ["btc", "今天"]).markup["inline_keyboard"][-1][0]
        self.assertEqual((last["callback_data"], last["text"]), ("day_btc.today", "📅 每日盈亏（BTC、今天）"))
        reply = await main.commander(e.s, e, None, None)("/day_btc.today", [])
        self.assertTrue(reply.text.startswith("📅 每日盈亏（BTC、今天"), reply.text)   # was 全部, all markets
        self.assertEqual(main.review(e, []).markup["inline_keyboard"][-1][0]["callback_data"], "day_all")
        self.assertEqual(main.scope_key(["11-18", "11-20", "周末"]), "11-18.11-20.weekend")
        self.assertEqual(main.scope_key(["比特币"]), "")                    # cannot be carried: 全部, said so


class PageTest(unittest.TestCase):
    page = web.PAGE_HTML.decode()

    def test_telegrams_script_never_holds_the_page(self):
        self.assertNotIn("<script src=", self.page.split("<body>")[0])
        self.assertIn("telegram-web-app.js", self.page)                    # loaded after the page, waited for briefly
        self.assertIn("if (inTelegram) loadTelegram(6000)", self.page)        # inside Telegram, waited for
        self.assertNotIn("loadTelegram(0)", self.page)                       # in a browser, not at all (audit 12-08)
        self.assertIn("else go(state.tab);", self.page)

    def test_controls_a_keyboard_reaches_and_names(self):
        self.assertIsNone(re.search(r'<span class="chip[ "]', self.page))
        self.assertIsNone(re.search(r'<a class="link"(?![^>]*href=)', self.page))
        for tab in ("overview", "settings", "orders", "journal"):
            self.assertIn(f'<a href="#{tab}" data-tab="{tab}">', self.page)
        self.assertIn(":focus-visible", self.page)
        self.assertIn('aria-live="polite"', self.page)
        self.assertIn('aria-label="保存${esc(it.label)}"', self.page)          # not twenty buttons all called 保存

    def test_white_text_reads_on_every_fill(self):
        fills = [(name, hexv) for block in re.findall(r":root \{([^}]*)\}", self.page)
                 for name, hexv in re.findall(r"--(fill-[a-z]+):(#[0-9a-f]{6})", block)]
        self.assertGreaterEqual(len(fills), 10)                              # both themes
        for name, hexv in fills:
            self.assertGreaterEqual(contrast("#ffffff", hexv), 4.5, (name, hexv))

    def test_answers_said_as_they_are_and_one_polling_chain(self):
        self.assertNotIn('r.data.message || r.data.error || "完成"', self.page)
        self.assertNotIn('toast(r.data.message || "完成", !r.data.ok)', self.page)
        self.assertIn("seq !== tickSeq", self.page)
        self.assertIn("timeout: 90000", self.page)                            # a mode switch takes up to ~45 s


class SmallTest(unittest.TestCase):
    page = web.PAGE_HTML.decode()

    def test_the_small_ones(self):
        self.assertIn('location.pathname === "/journal" ? "journal"', self.page)       # /journal opens the review
        self.assertIn("个市场有单独设置", self.page)                                      # not the raw JSON in a link
        self.assertIn("overflow-wrap:anywhere", self.page)                               # a long error wraps
        with unittest.mock.patch("builtins.print") as said:
            self.assertEqual(main.main(["probe", "bad"]), 2)                              # usage, not a traceback
        self.assertIn("用法：python main.py probe", said.call_args.args[0])


if __name__ == "__main__":
    unittest.main()

"""12-16, the page script read through and driven in a browser (a paper engine, 50,000 records): eight things that left
the operator looking at something stale, cut or mislabelled; none sent a wrong order or setting. What the server does
is tested here by running it; the script's part is pinned by its text (the image has no browser: each was driven in
Chromium before it went out), and parsed and run where node is at hand."""
import re
import shutil
import subprocess
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path

from helpers import T0, make_engine, settings, tick
from test_export_markets import NOW, engine, slugged

from preopen import web
from preopen.console import Console

PAGE = web.PAGE
SCRIPT = re.search(r"<script>(.*)</script>", PAGE, re.S).group(1)
NODE = shutil.which("node")


class PageCase(unittest.TestCase):
    """What the page's text holds, said in a line when it does not (assertIn would print the whole page)."""

    def has(self, text: str) -> None:
        self.assertTrue(text in PAGE, f"the page has no: {text}")

    def has_not(self, text: str) -> None:
        self.assertFalse(text in PAGE, f"the page still has: {text}")


class OrdersTabTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_chip_is_one_number_or_none(self):
        """挂着 is read from the working set (two days of records), the other tabs with the archive: on 挂着 the chips
        read 有成交 2 · 全部 4, and once 有成交 was tapped 有成交 7 · 全部 9. The open tab now counts its own records only."""
        e = engine()                                                     # 5 archived with fills; 2 at work, with fills
        e.save(slugged("btc", NOW + 600, 0, None, {}, phase="active"),   # one resting
               slugged("btc", NOW - 7200, 0, None, {}, phase="closed"))  # one withdrawn with nothing filled
        c = Console(e, {"PREOPEN_MARKETS": "btc,sol"}, Path(tempfile.mkdtemp()) / "c.json", {})
        resting = await c.orders("open", "")
        self.assertEqual(resting["counts"], {"open": 1})                 # was: open 1, filled 2, closed 1, all 4
        self.assertEqual(len(resting["rows"]), 1)
        for tab in ("filled", "closed", "all"):
            self.assertEqual((await c.orders(tab, ""))["counts"], {"open": 1, "filled": 7, "closed": 1, "all": 9}, tab)
        self.assertEqual((await c.orders("open", "sol"))["counts"], {"open": 0})   # a market chosen: its own
        self.assertEqual((await c.orders("nonsense", ""))["tab"], "open")          # an unknown tab is the open one, as before



class CentsTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_price_is_whole_cents(self):
        """The float 0.29 times 100 is 28.999999999999996, and the overview printed it (28, 14 and 7¢ likewise)."""
        for cents in (29, 28, 14, 7, 48):
            e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc", PREOPEN_PRICE_CENTS=cents))
            pub.list_window("btc", T0 + 1800)
            await tick(e)
            q = next(iter(e.ledger.rows.values()))
            x.fill(q["orders"]["up"]["id"], D("5"))
            await tick(e, 10)
            r = e.report()
            self.assertEqual([row["price"] for row in r["upcoming"]], [cents], cents)
            self.assertEqual([row["price"] for row in r["fills"]], [cents], cents)
            self.assertEqual(str(r["upcoming"][0]["price"]), f"{cents}.0")


class OrdersChipTest(PageCase):
    def test_the_page_prints_a_count_only_when_it_has_one(self):
        self.has('${label}${d.counts[k] == null ? "" : " " + d.counts[k]}')
        self.has_not("d.counts[k] ?? 0")                                 # was: a count the answer did not carry read 0


class SettingsTabTest(PageCase):
    def test_it_is_read_again(self):
        """Read once when the tab was entered: a read that failed (a deploy's restart, a proxy's 502) left the tab empty
        and 清除全部 throwing, and after 真实交易 was switched the old mode stayed on it until the tab was tapped again."""
        self.has('if (state.tab === "settings") await loadSettings(!first);')
        self.has_not('if (state.tab === "settings" && first) await loadSettings();')
        self.has("if (quiet && settingsData && (settingsBusy() || writesOut)) return;")   # not under what is typed
        self.has("if (seq !== writeSeq || writesOut) return;")                             # nor over a newer save
        self.has('<button id="resetAll" class="secondary" disabled>')                      # nothing to clear yet
        self.has("自动重试中…")
        self.has('<div id="settingsBody"><p class="muted">正在读取设置…</p></div>')


class ReviewPageTest(PageCase):
    def test_a_prices_fills_say_when_they_were_not_read(self):
        self.has("没读到（断网或超时），再点一次这个价格重试")     # was: 读取中… for good, the rejection unhandled
        self.has("!Array.isArray(r.data.rows)")

    def test_the_charts_are_drawn_again_when_the_tab_is_shown(self):
        """Drawn while another tab was shown they took the 600 of no width at all, and kept it until the data changed."""
        self.has('if (tab === "journal") redrawCharts();')
        self.has("function redrawCharts() { if (!state.journal) return; renderChart(); edges(); }")   # 12-17: one chart, the model in it

    def test_the_bold_day_is_one_that_has_started(self):
        self.has("const latest = d.by_day.find((x) => x.quoted) || d.by_day[0];")   # was: tomorrow's row of zeros

    def test_why_the_cancel_time_is_not_changed_here(self):
        """No filter on and one market with a cancel time of its own: the reader, on 全部, was told 这是筛出来的一部分场次
        …回到「全部」再看."""
        self.has_not('? "；这是筛出来的一部分场次，改之前只选一个市场或回到「全部」再看" : ""')
        self.has_not("选了几个市场（或有市场单独设了撤单时间）")
        for text in ('"有市场单独设了撤单时间，全局的改不到它", "在「币种」只选一个市场"', '"选了几个市场", "在「币种」只选一个市场"',
                     '"先把「时段」改回「全部」"', "const part = replayPart(d), why = replayWhy(d);"):   # (the 结论 line's note went 12-17)
            self.has(text)

    def test_the_custom_inputs_show_the_range_asked_for(self):
        self.has("if (r) { showCustom(r.from, r.to); loadJournal({range: \"custom\", from: r.from, to: r.to, day: \"all\"}); }")
        self.has('if (state.jRange === "custom") showCustom(state.jFrom, state.jTo);')
        # 从某一次更新开始看 keeps its start apart from the custom range's (自定义 opened on a start after its end)
        self.has('if (want.range === "since") { state.jSince = want.from; store.set("jSince", want.from); }')
        self.has('from: state.jRange === "since" ? state.jSince : state.jFrom')
        self.has_not('if (want.range === "since") { state.jFrom = want.from;')


class OpeningTest(PageCase):
    def test_telegrams_address_is_not_a_tab(self):
        """#tgWebAppData=… was taken for a tab's name: the console opened from the bot always started on 概览, and that
        was remembered over the tab last used."""
        self.has('return TABS.includes(h) ? h : location.pathname === "/journal" ? "journal" : store.get("tab", "overview");')
        self.has_not('tab: (location.hash || "").slice(1) ||')

    def test_a_late_telegram_script_still_signs_in(self):
        self.has("if (!late) return done(); bootTelegram(); if (initData) go(state.tab);")
        self.has('const held = inTelegram && !tg && /tgWebApp/.test(location.hash);')   # its data stays in the address till read

    def test_old_sign_in_data_is_said_to_be_old(self):
        self.assertEqual(web.INIT_DATA_MAX_AGE_S, 7 * 86400)             # the page says 7 天
        self.has("Date.now() / 1000 - signedAt > 7 * 86400")
        self.has("这个页面开了 7 天以上，Telegram 的验证过期了：关掉后从机器人重新打开；或输入 WEB_KEY。")

    def test_the_stale_note_stays_when_a_tab_is_tapped(self):
        self.has("if (state.fail) renderStale();")


@unittest.skipUnless(NODE, "node is not installed (the image has none)")
class ScriptTest(unittest.TestCase):
    def node(self, source: str) -> str:
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "page.js"
            path.write_text(source, encoding="utf-8")
            done = subprocess.run([NODE, str(path)], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        return done.stdout.strip()

    def test_the_script_parses(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "page.js"
            path.write_text(SCRIPT, encoding="utf-8")
            done = subprocess.run([NODE, "--check", str(path)], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])

    def test_a_lead_is_read_to_the_second_under_ten_minutes(self):
        """From one minute up it was rounded to minutes: a cancel confirmed 113.5 s before the start and one 119.6 s
        both read 开场前 2 分, and 89 s read 1 分."""
        secs = re.search(r"\nfunction secs\(v\) \{.*?\n\}\n", SCRIPT, re.S).group(0)
        out = self.node(secs + "console.log(JSON.stringify([113.5, 119.6, 120, 89.3, 45.4, 59.6, 600, 1500, 3599.6, 7200, null, -5].map(secs)));")
        self.assertEqual(out, '["1 分 54 秒","2 分","2 分","1 分 29 秒","45 秒","1 分","10 分","25 分","60 分","2.0 小时","—","-5 秒"]')


if __name__ == "__main__":
    unittest.main()

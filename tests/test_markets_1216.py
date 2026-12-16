"""12-16, the Up/Down markets beyond the seven coins (the operator's 补上这些市场): ZEC, and the families with trading
hours, gold, silver, WTI and natural gas, the US, Japanese and Korean indices, nine US stocks. Each is quoted only when
chosen; `all` stays the seven coins' 5-minute markets. A family with trading hours has windows only while its market
trades: the bot waits for none in its shut hours (no watch held on a window never listed, no request a minute for each
of them), counts none of them as 还没发布, and finds the first windows after a closure on Polymarket's announcement."""
import asyncio
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from helpers import T0, FakePublic, gamma_market, make_engine, settings

from preopen import config, markets as mk, web
from preopen import engine as engine_mod
from preopen.probe import probe

DAY = 86400


def day_settings(markets: str):
    return settings(PREOPEN_MARKETS=markets, PREOPEN_AHEAD_MINUTES="1440")


class CatalogueTest(unittest.TestCase):
    def test_the_families_and_their_lengths(self):
        known = set(config.KNOWN_MARKETS)
        for key in ("btc", "btc:15m", "bnb:1h", "zec", "zec:15m", "xau:15m", "xag:1h", "wti:15m", "natgas:1h",
                    "usa500:15m", "usa30:1h", "usa100:15m", "japan225:15m", "korea200:1h", "nvda:15m", "ant:1h"):
            self.assertIn(key, known)
        for key in ("xau", "nvda", "zec:1h", "brent:15m", "usa500"):   # never listed: no 5-minute gold, no ZEC hour
            self.assertNotIn(key, known)
        self.assertEqual(len(known), len(config.KNOWN_MARKETS))         # each once

    def test_all_is_the_seven_coins_as_before(self):
        self.assertEqual(config.parse_coins("all"), ("btc", "eth", "sol", "xrp", "doge", "hype", "bnb"))
        self.assertEqual(config.CONTROL_FORMS["PREOPEN_MARKETS"]["all"], list(config.COINS))
        self.assertEqual(config.current_values(config.from_env({"PREOPEN_MARKETS": "all"}))["PREOPEN_MARKETS"], "all")
        with_zec = config.from_env({"PREOPEN_MARKETS": ",".join(config.COINS) + ",zec"})
        self.assertEqual(config.current_values(with_zec)["PREOPEN_MARKETS"], ",".join(config.COINS) + ",zec")

    def test_names_and_how_they_are_written(self):
        self.assertEqual([mk.name_of(k) for k in ("zec", "xau:15m", "usa500:1h", "japan225:15m", "nvda:15m")],
                         ["ZEC", "黄金 15分钟", "美国500 1小时", "日本225 15分钟", "NVDA 15分钟"])
        self.assertEqual(config.market_label("wti:1h"), "WTI原油 1小时")
        written = {"黄金15分": "xau:15m", "黄金 1小时": "xau:1h", "美国500 1小时": "usa500:1h", "日本225 15分": "japan225:15m",
                   "天然气:1h": "natgas:1h", "WTI原油15分钟": "wti:15m", "btc15m": "btc:15m", "btc": "btc", "zec": "zec",
                   "xau": "xau:15m", "黄金": "xau:15m", "nvda": "nvda:15m", "korea200": "korea200:15m"}
        for word, key in written.items():
            self.assertEqual(mk.parse_market(word), key, word)
        self.assertEqual(config.parse_coins("btc,xau,nvda:1h,zec:15m"), ("btc", "xau:15m", "nvda:1h", "zec:15m"))
        self.assertTrue(all(" " not in a.name for a in config.ASSETS.values()))   # the page shows the word before a space

    def test_a_known_market_is_not_noted_an_unknown_one_is(self):
        self.assertFalse(any("不在已知" in n for n in config.from_env({"PREOPEN_MARKETS": "zec,xau:15m,nvda:1h"}).notes))
        noted = config.from_env({"PREOPEN_MARKETS": "btc,abc:15m"}).notes
        self.assertTrue(any("abc:15m" in n for n in noted))
        self.assertEqual(config.parse_weekend("zec,btc"), (False, ("zec", "btc")))   # any known family, on the weekend

    def test_the_page_form_groups_every_market_once(self):
        form = config.CONTROL_FORMS["PREOPEN_MARKETS"]
        self.assertEqual([g for g, _, _ in form["groups"]], ["加密", "商品", "指数", "美股"])
        grouped = [k for _, _, keys in form["groups"] for k in keys]
        self.assertEqual(sorted(grouped), sorted(o[0] for o in form["options"]))
        self.assertEqual(len(grouped), len(set(grouped)))
        self.assertEqual(dict(form["options"])["xau:15m"], "黄金")
        hours = {k for _, _, keys in form["groups"][1:] for k in keys}
        self.assertTrue(all(mk.has_hours(k) for k in hours))
        self.assertFalse(any(mk.has_hours(k) for k in form["groups"][0][2]))


class ShutHoursTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_window_is_watched_only_where_there_was_one_the_day_before(self):
        """NVDA's next window, a day ahead, is watched at its listing only when NVDA had a window at that time today:
        its shut hours hold no watch (it was the soonest unlisted window, asked every poll and fast around its
        expected listing, for good). A coin's next window is watched as before."""
        e, clock, pub, _ = make_engine(day_settings("nvda:15m,btc:15m"))
        now = clock()
        self.assertNotIn("nvda:15m", e.frontier(now))                    # nothing today at this time: no watch
        btc = e.frontier(now)["btc:15m"]
        self.assertEqual(btc, mk.window_starts(now, e.ms("btc:15m"), "btc:15m")[0])   # the coin: its soonest, as before
        today = mk.slug_of("nvda:15m", T0)                                # NVDA had a window starting now
        e.take([today], {today: gamma_market("nvda:15m", T0)})
        self.assertEqual(e.frontier(now)["nvda:15m"], T0 + DAY)           # ...so tomorrow's is watched
        await e.scan_front()
        self.assertIn([mk.slug_of("nvda:15m", T0 + DAY), mk.slug_of("btc:15m", btc)], pub.path_asked)

    async def test_the_shut_hours_are_asked_now_and_then(self):
        """The full pass asks a market's windows of its shut hours (long past their listing, not listed) every ten
        minutes, not every minute: a US stock's 15-minute market lists 25 of a day's 96."""
        e, clock, pub, _ = make_engine(day_settings("nvda:15m,btc:15m"))
        await e.scan_full()
        first = set(pub.asked[-1]) if pub.asked else set()
        nvda_all = {s for s in first if s.startswith("nvda-")}
        self.assertGreater(len(nvda_all), 90)                             # the first pass: every window
        clock.advance(61)
        await e.scan_full()
        nvda_now = {s for s in pub.asked[-1] if s.startswith("nvda-")}
        btc_now = {s for s in pub.asked[-1] if s.startswith("btc-")}
        self.assertLessEqual(len(nvda_now), 2)                            # the one due now (and the next)
        self.assertGreater(len(btc_now), 90)                              # a coin's: every unlisted window, as before
        clock.advance(engine_mod.SHUT_SCAN_S)
        await e.scan_full()
        self.assertGreater(len({s for s in pub.asked[-1] if s.startswith("nvda-")}), 90)   # now and then: all again

    async def test_a_shut_window_is_no_window_not_yet_listed(self):
        e, clock, pub, _ = make_engine(day_settings("nvda:15m"))
        now = clock()
        starts = mk.window_starts(now, e.ms("nvda:15m"), "nvda:15m")
        pub.list_range(["nvda:15m"], starts[40:50])         # a session of ten windows listed
        await e.scan_full()
        cov = e.coverage()
        self.assertEqual(cov["counts"].get("unlisted", 0), sum(1 for t in starts if t > now + e.lead_of("nvda:15m")
                                                               - engine_mod.SHUT_AFTER_S and t not in starts[40:50]))
        self.assertGreater(cov["shut"], 80)
        self.assertEqual(cov["total"], sum(cov["counts"].values()))       # the shut ones are not counted
        self.assertIn("休市", cov["text"])
        self.assertNotIn("还没发布 8", cov["text"])

    async def test_nothing_but_shut_hours_in_range(self):
        e, clock, pub, _ = make_engine(settings(PREOPEN_MARKETS="nvda:15m", PREOPEN_AHEAD_MINUTES="60"))
        clock.advance(2 * DAY)                                            # an hour ahead, every window long due
        self.assertIn("休市", e.check_text())


class AnnouncedTest(unittest.IsolatedAsyncioTestCase):
    async def test_an_announced_window_no_scan_found_is_read_and_placed(self):
        """Monday's first NVDA windows (none the day before): found on Polymarket's announcement, read at once and
        placed without the fixed wait (it was found by the full pass a minute or more after its opening)."""
        e, clock, pub, x = make_engine(day_settings("nvda:15m"))
        t = T0 + DAY
        pub.list_window("nvda:15m", t, created=clock() - 12)
        e.on_new_market(mk.slug_of("nvda:15m", t), clock())
        await asyncio.gather(*e.lookups)
        slug = mk.slug_of("nvda:15m", t)
        self.assertIn(slug, e.listings)
        self.assertEqual(pub.path_asked, [[slug]])
        self.assertIn(slug, e.queued)
        await e.account_once()
        hold = await e.process(slug)
        self.assertIsNone(hold)
        self.assertTrue(e.quotes_of(slug))                                # placed (on paper) at once

    async def test_only_a_window_of_ours_in_range(self):
        e, clock, pub, _ = make_engine(settings(PREOPEN_MARKETS="nvda:15m", PREOPEN_AHEAD_MINUTES="60"))
        far = T0 + DAY                                                    # beyond an hour's range: the scans find it later
        pub.list_window("nvda:15m", far)
        e.on_new_market(mk.slug_of("nvda:15m", far), clock())
        e.on_new_market(mk.slug_of("tsla:15m", T0 + 1800), clock())      # a market not chosen
        await asyncio.gather(*e.lookups)
        self.assertEqual(pub.path_asked, [])
        self.assertEqual(e.listings, {})

    async def test_a_stop_takes_nothing_new(self):
        e, clock, pub, _ = make_engine(day_settings("nvda:15m"))
        e.stopping = "程序退出"
        pub.list_window("nvda:15m", T0 + DAY)
        e.on_new_market(mk.slug_of("nvda:15m", T0 + DAY), clock())
        await asyncio.gather(*e.lookups)
        self.assertEqual(e.listings, {})


class ProbeTest(unittest.IsolatedAsyncioTestCase):
    async def test_shut_hours_are_said_as_such(self):
        pub = FakePublic(lambda: T0)
        text = await probe(settings(PREOPEN_MARKETS="nvda:15m,btc:15m"), pub, 1.0, now=T0 + 1)
        self.assertIn("NVDA 15分钟：接下来", text)
        self.assertIn("休市时段", text)
        self.assertNotIn("NVDA 15分钟：接下来 4 场里 0 场可挂，4 场没发布", text)
        self.assertIn("一场都没找到（链接对不上？）", text)               # a coin with nothing: as before


SCRIPT = re.search(r"<script>(.*)</script>", web.PAGE, re.S).group(1)
NODE = shutil.which("node")


class PickerScriptTest(unittest.TestCase):
    """The picker's script: a block a group, all = the form's own list (the seven coins), 全开 a row of its group."""

    def test_the_script_reads_the_groups_and_all(self):
        for text in ("marketGroups(f)", "const allOf = (f) => f.all", 'data-kon="${esc(g + "|" + k)}"', 'class="kgroup"'):
            self.assertIn(text, SCRIPT)

    @unittest.skipUnless(NODE, "node not installed")
    def test_the_picker_in_node(self):
        names = ["kindOf", "allOf", "coinsOf", "marketGroups"]
        parts = []
        for name in names:   # each a line of its own in the script
            m = re.search(r"^((?:const " + name + r" = |function " + name + r"\()[^\n]*)$", SCRIPT, re.M)
            self.assertIsNotNone(m, name)
            parts.append(m.group(1))
        form = config.CONTROL_FORMS["PREOPEN_MARKETS"]
        js = "\n".join(parts) + f"""
const f = {json.dumps(form, ensure_ascii=False)};
const out = {{
  all: coinsOf("all", f),
  some: coinsOf("btc,xau:15m", f),
  groups: marketGroups(f).map((g) => [g[0], g[2].length]),
  plain: marketGroups({{options: f.options}}).length,
}};
console.log(JSON.stringify(out));
"""
        path = Path(tempfile.mkdtemp()) / "picker.js"
        path.write_text(js, encoding="utf-8")
        got = json.loads(subprocess.run([NODE, str(path)], capture_output=True, text=True, check=True, timeout=30).stdout)
        self.assertEqual(got["all"], list(config.COINS))                  # ZEC's 5-minute chip is not lit by all
        self.assertEqual(got["some"], ["btc", "xau:15m"])
        self.assertEqual([g for g, _ in got["groups"]], ["加密", "商品", "指数", "美股"])
        self.assertEqual(sum(n for _, n in got["groups"]), len(config.KNOWN_MARKETS))
        self.assertEqual(got["plain"], 1)


if __name__ == "__main__":
    unittest.main()

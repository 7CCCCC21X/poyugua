"""The whole ladder at once on a market's card (12-17: "加个自动识别导入的功能 … 我输入 47x19,46x24,45x25,44x33,43x32,
42x56,41x56,40x101 就不用一个个输入第一个档，深档了"): pasted as one line (or as written elsewhere: 47×19, 47¢×19份,
new lines, a spreadsheet's two columns, dollars, any order), read into the first level and the deeper ones, saved as the
market's own price, shares and deeper levels in one step, with a preview on the page that reads it as the server does.
The same on 价格和份数 for the global ones (12-17, "加")."""
import json
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from decimal import Decimal as D
from pathlib import Path

from helpers import make_engine, settings, tick

from preopen import config, markets as mk, web
from preopen.config import ConfigError, Level
from preopen.console import Console

NODE = shutil.which("node")
EXAMPLE = "47x19,46x24,45x25,44x33,43x32,42x56,41x56,40x101"
LEVELS = [(47, 19), (46, 24), (45, 25), (44, 33), (43, 32), (42, 56), (41, 56), (40, 101)]
ENV = {"PREOPEN_MARKETS": "btc,eth", "PREOPEN_AHEAD_MINUTES": "60"}

# (what is pasted, the levels it reads as [(cents, shares)] or the start of the reason it cannot be read, the notes)
CASES = [
    (EXAMPLE, LEVELS, []),
    ("47×19，46×24、45X25；44*33", LEVELS[:4], []),
    ("47¢ × 19 份\n46¢×24份\n\n45 x 25", LEVELS[:3], []),
    ("47c x19, 46cx24", LEVELS[:2], []),
    ("47\t19\n46\t24\r\n45\t25\n", LEVELS[:3], []),                    # a spreadsheet's price and shares columns
    ("４７ｘ１９，４６ｘ２４", LEVELS[:2], []),                            # full-width
    ("0.47x19,0.46x24,$0.45x25", LEVELS[:3], ["价格按美元读（0.47 = 47¢）"]),
    ("40x101,41x56,42x56,43x32,44x33,45x25,46x24,47x19", LEVELS, ["已按价格从高到低排好"]),
    ("48-40x20", [(48 - k, 20) for k in range(9)], []),
    ("48-46x20,45x30", [(48, 20), (47, 20), (46, 20), (45, 30)], []),
    ("46-48x20", [(48, 20), (47, 20), (46, 20)], []),
    ("48.5-46.5x10", [(48.5, 10), (47.5, 10), (46.5, 10)], []),
    ("47x19", [(47, 19)], []),
    (" ,47x19,, ;46x24 ;", LEVELS[:2], []),
    ("47x19,47x20", "价格 47¢ 写了两次", []),
    ("51x10", "价格 51¢ 超过 50¢", []),
    ("0.05x10", "价格 5¢", None),                                      # dollars: 5¢, a valid price
    ("47x3", "47¢ 那档 3 份", []),
    ("47x200000", "47¢ 那档 200000 份", []),
    ("47y19", "「47y19」认不出", []),
    ("47 19 46 24", "「47」认不出", []),
    ("", "没有档位", []),
    (" \n , ", "没有档位", []),
    ("48-28x5", "最多 20 档", []),
    ("48-29x5", [(48 - k, 5) for k in range(20)], []),
    ("47.5-46x10", "「47.5-46x10」：每 1¢ 一档", []),
    ("47x19.123", "份数 19.123 最多两位小数", []),
    ("47.123x19", "价格 47.123¢ 太细", []),
]


def read(text):
    """(levels as [(cents, shares)] of floats, notes) or the reason it cannot be read, as the server reads it."""
    try:
        values, ladder, notes = config.ladder_values(text)
    except ConfigError as error:
        return str(error), None
    s = config.parse_levels(values["PREOPEN_PRICE_CENTS"], values["PREOPEN_SHARES"], values["PREOPEN_LEVELS"])
    return [(float(lv.price * 100), float(lv.shares)) for lv in s], notes


class LadderTest(unittest.TestCase):
    def test_the_example_reads_as_the_first_level_and_seven_deeper_ones(self):
        values, ladder, notes = config.ladder_values(EXAMPLE)
        self.assertEqual(values, {"PREOPEN_PRICE_CENTS": "47", "PREOPEN_SHARES": "19",
                                  "PREOPEN_LEVELS": "46x24,45x25,44x33,43x32,42x56,41x56,40x101"})
        self.assertEqual((ladder, notes), (EXAMPLE, []))
        self.assertEqual(config.ladder_values("48-40x20")[0]["PREOPEN_LEVELS"], "47-40x20")   # runs written as runs
        self.assertEqual(config.ladder_values("47x19")[0]["PREOPEN_LEVELS"], "")              # only the first level

    def test_what_it_reads_and_refuses(self):
        for text, want, notes in CASES:
            with self.subTest(text=text):
                got, got_notes = read(text)
                if isinstance(want, str):
                    if notes is None:   # read: a valid ladder after all (0.05 dollars = 5¢)
                        self.assertEqual(got, [(5.0, 10.0)])
                        continue
                    self.assertIsInstance(got, str, got)
                    self.assertTrue(got.startswith(want), got)
                else:
                    self.assertEqual(got, [(float(p), float(n)) for p, n in want])
                    self.assertEqual(got_notes, notes)

    def test_long_runs_of_spaces_or_separators_take_no_time(self):
        for text in ["47x19" + " " * 1990 + "x", "47x19" + "," * 1990 + "q", "4" * 1999 + "x",
                     "47" + " x" * 990, "\n" * 1999 + "?"]:
            began = time.perf_counter()
            with self.assertRaises(ConfigError):
                config.ladder_values(text)
            self.assertLess(time.perf_counter() - began, 0.5, text[:20])
        with self.assertRaises(ConfigError) as caught:
            config.ladder_values("47x19," * 400)
        self.assertIn("太长", str(caught.exception))

    def test_the_form_carries_the_limits_the_page_reads_by(self):
        lim = config.CONTROL_FORMS["PREOPEN_MARKET_SETTINGS"]["ladder"]
        self.assertEqual((lim["max"], lim["min_shares"], lim["max_cents"], lim["max_chars"]),
                         (config.MAX_LEVELS, float(config.MIN_SHARES), 50, config.LADDER_MAX_CHARS))
        self.assertEqual(config.CONTROL_FORMS["PREOPEN_LEVELS"]["ladder"], lim)          # 价格和份数' field: the same rules


class ConsoleLadderTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "preopen.control.json"
        self.e, self.clock, self.pub, self.x = make_engine(settings(**ENV))
        self.sent = []
        self.c = Console(self.e, ENV, self.path, {}, notify=self.sent.append)
        self.pub.list_range(["btc", "eth"], mk.window_starts(self.clock.t, self.e.s)[:2])
        await tick(self.e)

    async def asyncTearDown(self):
        self.dir.cleanup()

    async def test_the_ladder_is_the_markets_own_price_shares_and_deeper_levels_at_once(self):
        # the market's own levels first, all under the new first price: one at a time, the new price would be refused
        ok, text = await self.c.change({"market": "btc", "name": "PREOPEN_PRICE_CENTS", "value": "45"})
        self.assertTrue(ok, text)
        ok, text = await self.c.change({"market": "btc", "name": "PREOPEN_LEVELS", "value": "44x10"})
        self.assertTrue(ok, text)
        ok, text = await self.c.change({"market": "btc", "ladder": EXAMPLE})
        self.assertTrue(ok, text)
        self.assertIn(f"BTC 的全部档位={EXAMPLE}", text)
        s = self.e.s.for_market("btc")
        self.assertEqual([(lv.price * 100, lv.shares) for lv in s.levels], [(D(p), D(n)) for p, n in LEVELS])
        self.assertEqual(self.e.s.market_settings["btc"], {"PREOPEN_PRICE_CENTS": "47", "PREOPEN_SHARES": "19",
                                                           "PREOPEN_LEVELS": "46x24,45x25,44x33,43x32,42x56,41x56,40x101"})
        self.assertEqual(self.e.s.for_market("eth").levels, self.e.s.levels)          # the other market as it was
        saved = json.loads(json.loads(self.path.read_text())["env"]["PREOPEN_MARKET_SETTINGS"])
        self.assertEqual(saved["btc"]["PREOPEN_PRICE_CENTS"], "47")                     # kept across a restart
        view = next(m for m in self.c.markets_view() if m["key"] == "btc")
        self.assertEqual(f"{view['values']['PREOPEN_PRICE_CENTS']}x{view['values']['PREOPEN_SHARES']},{view['values']['PREOPEN_LEVELS']}",
                         EXAMPLE)                                                        # what the card prefills next
        ok, text = await self.c.change({"market": "btc", "ladder": "0.48x10\n0.47x20"})
        self.assertTrue(ok, text)
        self.assertIn("BTC 的全部档位=48x10,47x20（价格按美元读（0.47 = 47¢））", text)
        self.assertEqual(self.e.s.market_settings["btc"]["PREOPEN_LEVELS"], "47x20")

    async def test_a_ladder_that_cannot_be_read_changes_nothing_and_says_why(self):
        before = dict(self.e.s.market_settings)
        for ladder, why in [("47y19", "没保存：BTC 的档位：「47y19」认不出"), ("51x10", "没保存：BTC 的档位：价格 51¢ 超过 50¢"),
                            ("", "没保存：BTC 的档位：没有档位")]:
            ok, text = await self.c.change({"market": "btc", "ladder": ladder})
            self.assertFalse(ok)
            self.assertTrue(text.startswith(why), text)
        self.assertEqual(self.e.s.market_settings, before)
        self.assertFalse(self.path.exists())
        ok, text = await self.c.change({"market": "nope:9m", "ladder": EXAMPLE})
        self.assertFalse(ok)

    async def test_the_global_ladder_is_the_price_shares_and_deeper_levels_at_once(self):
        # 价格和份数' field: the global values, saved and applied together; a market without values of its own follows
        ok, text = await self.c.change({"ladder": EXAMPLE})
        self.assertTrue(ok, text)
        self.assertTrue(text.startswith(f"已保存：全部档位={EXAMPLE}（"), text)
        self.assertEqual({k: self.c.overrides[k] for k in ("PREOPEN_PRICE_CENTS", "PREOPEN_SHARES", "PREOPEN_LEVELS")},
                         {"PREOPEN_PRICE_CENTS": "47", "PREOPEN_SHARES": "19",
                          "PREOPEN_LEVELS": "46x24,45x25,44x33,43x32,42x56,41x56,40x101"})
        want = [(D(p), D(n)) for p, n in LEVELS]
        for s in (self.e.s, self.e.s.for_market("eth")):
            self.assertEqual([(lv.price * 100, lv.shares) for lv in s.levels], want)
        self.assertEqual(json.loads(self.path.read_text())["env"]["PREOPEN_PRICE_CENTS"], "47")   # kept across a restart
        self.assertTrue(any("全部档位=" in t for t in self.sent))                                  # told as any change is
        ok, text = await self.c.change({"ladder": "48 10"})                                          # one level: no deeper ones
        self.assertTrue(ok, text)
        self.assertEqual((self.c.overrides["PREOPEN_LEVELS"], len(self.e.s.levels)), ("", 1))

    async def test_a_global_ladder_refused_changes_nothing_and_names_the_market_in_the_way(self):
        ok, text = await self.c.change({"ladder": "47y19"})
        self.assertFalse(ok)
        self.assertTrue(text.startswith("没保存：档位：「47y19」认不出"), text)
        self.assertFalse(self.path.exists())
        # BTC's own deeper levels under the global first level (48¢): a new first level of 47¢ leaves them above it
        ok, text = await self.c.change({"market": "btc", "name": "PREOPEN_LEVELS", "value": "47-40x20"})
        self.assertTrue(ok, text)
        before = (dict(self.c.overrides), self.e.s.levels)
        ok, text = await self.c.change({"ladder": EXAMPLE})
        self.assertFalse(ok)
        self.assertTrue(text.startswith("没保存：BTC 的单独设置："), text)
        self.assertIn("；BTC 单独设的值和新的全局档位合不上，先到「按市场单独设置」改 BTC 的", text)
        self.assertEqual((dict(self.c.overrides), self.e.s.levels), before)
        ok, text = await self.c.change({"ladder": "49x19,48x24"})                                    # above them: saved
        self.assertTrue(ok, text)


SCRIPT = web.PAGE


def js_function(name):
    m = re.search(r"^(function " + name + r"\(.*?\n\})$", SCRIPT, re.M | re.S)
    assert m, name
    return m.group(1)


def js_line(start):
    m = re.search(r"^(" + re.escape(start) + r"[^\n]*)$", SCRIPT, re.M)
    assert m, start
    return m.group(1)


class LadderPageTest(unittest.TestCase):
    def test_the_card_has_the_row_and_sends_the_text(self):
        for text in ("一次填好全部档位", 'data-mladder="1"', "ladderNow(m.values)", "change({market: state.mkt, ladder: text})",
                     'bindLadder($("mlad-" + state.mkt), $("mladNote-" + state.mkt), el, ladderLim("PREOPEN_MARKET_SETTINGS")',
                     "parseLadder(input.value, lim)", '<textarea id="mlad-${esc(m.key)}"',
                     '#settingsBody input, #settingsBody textarea'):   # pasted lines kept; a draft kept from a redraw
            self.assertIn(text, SCRIPT)

    def test_price_and_shares_starts_with_the_global_ladder(self):
        for text in ('(key === "price" ? globalLadder(byName, d) : "")', '<textarea id="glad"', 'data-gladder="1"',
                     'bindLadder($("glad"), $("gladNote"), el, ladderLim("PREOPEN_LEVELS"), (text) => change({ladder: text}))',
                     "ladderNow(v)", "单独设了的市场，那几项不跟这里：",
                     # a ladder typed and refused stays to be fixed; saved, the field shows the levels as saved
                     "if (el.defaultValue === over) el.value = v; else delete drafts[id];", "el.value = el.defaultValue;"):
            self.assertIn(text, SCRIPT)

    @unittest.skipUnless(NODE, "node not installed")
    def test_the_preview_reads_as_the_server_does(self):
        lim = config.CONTROL_FORMS["PREOPEN_MARKET_SETTINGS"]["ladder"]
        texts = [t for t, _, _ in CASES]
        js = "\n".join([js_line("const esc = "), js_line("const money = "), js_line("const ladderNum = "), js_line("const ladderNow = "),
                        js_function("parseLadder"), js_function("ladderNote"), "const state = {report: null};",
                        js_function("ladderFunds")]) + f"""
const lim = {json.dumps(lim)};
const texts = {json.dumps(texts, ensure_ascii=False)};
console.log(JSON.stringify({{
  read: texts.map((t) => parseLadder(t, lim)),
  note: ladderNote(parseLadder({json.dumps(EXAMPLE)}, lim)),
  now: ladderNow({{PREOPEN_PRICE_CENTS: "47", PREOPEN_SHARES: "19", PREOPEN_LEVELS: "46x24,45-43x30"}}),
  bare: ladderNow({{PREOPEN_PRICE_CENTS: "48", PREOPEN_SHARES: "10", PREOPEN_LEVELS: ""}}),
}}));
"""
        path = Path(tempfile.mkdtemp()) / "ladder.js"
        path.write_text(js, encoding="utf-8")
        got = json.loads(subprocess.run([NODE, str(path)], capture_output=True, text=True, check=True, timeout=30).stdout)
        for text, page in zip(texts, got["read"]):
            with self.subTest(text=text):
                server, notes = read(text)
                if isinstance(server, str):
                    self.assertEqual(page["error"], server)                       # the same reason, word for word
                else:
                    self.assertEqual(page["error"], "")
                    self.assertEqual([tuple(x) for x in page["levels"]], server)
                    self.assertEqual(page["notes"], notes)
        self.assertIn("识别为 8 档：第一档 <b>47¢×19</b>；深档 7 档：46¢×24、45¢×25、44¢×33、43¢×32 … 40¢×101", got["note"])
        usd = 2 * sum(D(p) * D(n) / 100 for p, n in LEVELS)
        self.assertIn(f"每场占用 <b>${usd:.2f}</b>（两边）", got["note"])
        self.assertEqual(usd, 2 * sum((Level(D(p) / 100, D(n)).usd for p, n in LEVELS), D(0)))   # as window_usd counts
        self.assertEqual((got["now"], got["bare"]), ("47x19,46x24,45-43x30", "48x10"))


if __name__ == "__main__":
    unittest.main()

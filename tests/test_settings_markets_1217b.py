"""The settings page with 59 markets (12-17b, "全做"):

1. 挂哪些市场: each group (加密, 商品, 指数, 美股) folds, its title saying how many are on (加密 · 开了 4/23); the groups
   with a market on open by default, what the viewer opened or closed is kept in the browser and across the redraws; a
   search over every chip (btc, 黄金, nvda, 15), opening the groups with some found while it lasts, kept across a redraw
   with its focus and caret.
2. 按市场单独设置: its chips the same way (by group, folding, then by length), with the same search; ● and ✎ kept.
3. 套用到其他市场: one ladder as several markets' own levels at once ({"ladder": T, "markets": [keys]}): every key
   checked, the ladder read once, written as each market's own price, shares and deeper levels, checked, saved and
   applied in ONE change (one apply, one settings log entry); a market whose other own values do not hold refuses the
   whole change, named."""
import dataclasses
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path

from helpers import make_engine, settings

from preopen import config, web
from preopen.console import Console

NODE = shutil.which("node")
PAGE = web.PAGE
SCRIPT = re.search(r"<script>(.*?)</script>", PAGE, re.S).group(1)
EXAMPLE = "47x19,46x24,45x25,44x33,43x32,42x56,41x56,40x101"
LEVELS = [(47, 19), (46, 24), (45, 25), (44, 33), (43, 32), (42, 56), (41, 56), (40, 101)]
OWN = {"PREOPEN_PRICE_CENTS": "47", "PREOPEN_SHARES": "19", "PREOPEN_LEVELS": "46x24,45x25,44x33,43x32,42x56,41x56,40x101"}
ENV = {"PREOPEN_MARKETS": "btc,eth,nvda:15m,tsla:15m", "PREOPEN_AHEAD_MINUTES": "60"}


class BatchLadderTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "preopen.control.json"
        self.e, self.clock, self.pub, self.x = make_engine(settings(**ENV))
        self.sent = []
        self.c = Console(self.e, ENV, self.path, {}, notify=self.sent.append)
        self.applied = []
        real = self.e.apply_settings

        def counted(new, via="网页"):
            self.applied.append(via)
            return real(new, via)
        self.e.apply_settings = counted

    async def asyncTearDown(self):
        self.dir.cleanup()

    def levels(self, key):
        return [(lv.price * 100, lv.shares) for lv in self.e.s.for_market(key).levels]

    async def test_one_ladder_is_every_markets_own_levels_in_one_change(self):
        ok, text = await self.c.change({"market": "btc", "name": "PREOPEN_CANCEL_SECONDS", "value": "120"})
        self.assertTrue(ok, text)
        log, sent, self.applied[:] = len(self.e.settings_log), len(self.sent), []
        keys = ["nvda:15m", "tsla:15m", "btc", "xau:15m"]                       # xau:15m is off: kept for when it is on
        ok, text = await self.c.change({"ladder": EXAMPLE, "markets": keys})
        self.assertTrue(ok, text)
        self.assertTrue(text.startswith(f"已保存：NVDA 15分钟、TSLA 15分钟、BTC 等 4 个市场的全部档位={EXAMPLE}（4 个市场的档位改成了这串）"), text)
        self.assertNotIn("PREOPEN_PRICE_CENTS", text)                                       # by market, not value by value
        self.assertIn("NVDA 15分钟 PREOPEN_PRICE_CENTS 49 → 47", self.sent[-1])               # the notice keeps every value
        want = [(D(p), D(n)) for p, n in LEVELS]
        for key in keys:
            self.assertEqual({k: self.e.s.market_settings[key][k] for k in OWN}, OWN, key)
            self.assertEqual(self.levels(key), want, key)
        self.assertEqual(self.e.s.market_settings["btc"]["PREOPEN_CANCEL_SECONDS"], "120")   # its other own value kept
        self.assertNotIn("eth", self.e.s.market_settings)                                  # not picked: as it was
        self.assertEqual(self.levels("eth"), [(lv.price * 100, lv.shares) for lv in self.e.s.levels])
        # checked and applied together: one apply, one entry in the settings log, one notice
        self.assertEqual(len(self.applied), 1)
        self.assertEqual(len(self.e.settings_log), log + 1)
        entry = self.e.settings_log[-1]
        self.assertEqual(entry["via"], f"网页：NVDA 15分钟、TSLA 15分钟、BTC 等 4 个市场的全部档位={EXAMPLE}")
        self.assertEqual([c[0] for c in entry["changes"]], ["PREOPEN_MARKET_SETTINGS"])
        self.assertEqual(len(self.sent), sent + 1)
        saved = json.loads(json.loads(self.path.read_text())["env"]["PREOPEN_MARKET_SETTINGS"])   # kept across a restart
        self.assertEqual(sorted(saved), ["btc", "nvda:15m", "tsla:15m", "xau:15m"])
        view = {m["key"]: m for m in self.c.markets_view()}
        self.assertEqual(view["xau:15m"]["own"], OWN)                                       # the page lists it with ●
        self.assertFalse(view["xau:15m"]["on"])

    async def test_a_few_markets_are_all_named_and_the_notes_said(self):
        ok, text = await self.c.change({"ladder": "0.48x10\n0.47x20", "markets": ["eth", "BTC"]})   # written as anywhere
        self.assertTrue(ok, text)
        self.assertTrue(text.startswith("已保存：ETH、BTC 的全部档位=48x10,47x20（价格按美元读（0.47 = 47¢））"), text)
        ok, text = await self.c.change({"ladder": "48 10", "markets": ["eth"]})   # one level: no deeper ones, as its own
        self.assertTrue(ok, text)
        self.assertTrue(text.startswith("已保存：ETH 的全部档位=48x10"), text)
        self.assertEqual(self.e.s.market_settings["eth"]["PREOPEN_LEVELS"], "")
        self.assertEqual(len(self.e.s.for_market("eth").levels), 1)
        self.assertEqual(len(self.e.s.for_market("btc").levels), 2)
        ok, text = await self.c.change({"ladder": "48x10,47x20", "markets": ["btc", "eth", "nvda:15m"]})   # BTC's already
        self.assertTrue(ok, text)
        self.assertTrue(text.startswith("已保存：BTC、ETH、NVDA 15分钟 的全部档位=48x10,47x20（2 个市场的档位改成了这串；BTC 本来就是这串）"), text)
        ok, text = await self.c.change({"ladder": "48x10,47x20", "markets": ["btc", "eth"]})   # all of them already
        self.assertTrue(ok, text)
        self.assertTrue(text.startswith("已保存：BTC、ETH 的全部档位=48x10,47x20（数值没变）"), text)

    async def test_it_goes_first_whatever_else_the_body_says(self):
        # a body naming one market too is still the batch (the dispatch is at the top of _change)
        ok, text = await self.c.change({"market": "btc", "markets": ["eth"], "ladder": EXAMPLE})
        self.assertTrue(ok, text)
        self.assertIn("eth", self.e.s.market_settings)
        self.assertNotIn("btc", self.e.s.market_settings)
        self.assertEqual(self.c.overrides.keys(), {"PREOPEN_MARKET_SETTINGS"})              # never the global ladder

    async def test_a_market_whose_other_values_clash_refuses_them_all_named(self):
        # TSLA 15分钟's own values do not hold (saved under other rules: an older version's, a variable changed since)
        self.e.s = dataclasses.replace(self.e.s, market_settings={"tsla:15m": {"PREOPEN_CANCEL_SECONDS": "10"}})
        before, log = dict(self.e.s.market_settings), len(self.e.settings_log)
        ok, text = await self.c.change({"ladder": EXAMPLE, "markets": ["nvda:15m", "tsla:15m", "btc"]})
        self.assertFalse(ok)
        self.assertTrue(text.startswith("没保存：TSLA 15分钟 的单独设置：PREOPEN_CANCEL_SECONDS=10"), text)
        self.assertIn("；这 3 个市场都没改：TSLA 15分钟 单独设的其他值和这串档位合不上，先到「按市场单独设置」改 TSLA 15分钟 的，或者这次不选它", text)
        ok, one = await self.c.change({"ladder": EXAMPLE, "markets": ["tsla:15m"]})
        self.assertFalse(ok)
        self.assertTrue(one.endswith("；TSLA 15分钟 单独设的其他值和这串档位合不上，先改它的"), one)
        ok, other = await self.c.change({"ladder": EXAMPLE, "markets": ["nvda:15m"]})   # not one of them: named, no hint
        self.assertFalse(ok)
        self.assertTrue(other.startswith("没保存：TSLA 15分钟 的单独设置："), other)
        self.assertNotIn("这串档位合不上", other)
        self.assertEqual((self.e.s.market_settings, len(self.e.settings_log), self.applied, self.sent), (before, log, [], []))
        self.assertFalse(self.path.exists())

    async def test_what_it_refuses_changes_nothing(self):
        cases = [({"ladder": EXAMPLE, "markets": []}, "没保存：没选要套用的市场"),
                 ({"ladder": EXAMPLE, "markets": None}, "没保存：要套用的市场要写成列表"),
                 ({"ladder": EXAMPLE, "markets": "btc"}, "没保存：要套用的市场要写成列表"),      # never the global ladder
                 ({"ladder": EXAMPLE, "markets": ["btc", "nope:9m"]}, "没保存：没有这个市场：nope:9m"),
                 ({"ladder": EXAMPLE, "markets": ["btc", 5]}, "没保存：没有这个市场：5"),
                 ({"ladder": EXAMPLE, "markets": [None]}, "没保存：没有这个市场：None"),
                 ({"ladder": EXAMPLE, "markets": ["foo:15m"]}, "没保存：没有这个市场：foo:15m"),   # a coin's shape, not one listed
                 ({"ladder": EXAMPLE, "markets": ["x" * 100]}, "没保存：没有这个市场：" + "x" * 40),
                 ({"ladder": EXAMPLE, "markets": [""]}, "没保存：没有这个市场：（空）"),
                 ({"ladder": EXAMPLE, "markets": ["btc", "eth", "BTC"]}, "没保存：BTC 写了两次"),
                 ({"ladder": EXAMPLE, "markets": ["btc:15m", "btc15m"]}, "没保存：BTC 15分钟 写了两次"),
                 ({"ladder": EXAMPLE, "markets": ["btc"] * 101}, "没保存：一次最多套用到 100 个市场（选了 101 个）"),
                 ({"ladder": "47y19", "markets": ["btc"]}, "没保存：档位：「47y19」认不出"),
                 ({"ladder": "51x10", "markets": ["btc"]}, "没保存：档位：价格 51¢ 超过 50¢"),
                 ({"ladder": "", "markets": ["btc"]}, "没保存：档位：没有档位"),
                 ({"ladder": None, "markets": ["btc"]}, "没保存：档位：没有档位"),
                 ({"ladder": "48-28x5", "markets": ["btc"]}, "没保存：档位：最多 20 档")]
        for body, why in cases:
            with self.subTest(body=str(body)[:80]):
                ok, text = await self.c.change(body)
                self.assertFalse(ok)
                self.assertTrue(text.startswith(why), text)
        self.assertLess(len(config.KNOWN_MARKETS), Console.LADDER_MARKETS_MAX)            # room for every market listed
        self.assertEqual((self.e.s.market_settings, self.c.overrides, self.applied, self.sent), ({}, {}, [], []))
        self.assertFalse(self.path.exists())
        self.e.restart = True                                                           # a mode switch under way
        ok, text = await self.c.change({"ladder": EXAMPLE, "markets": ["btc"]})
        self.assertEqual((ok, text), (False, "没保存：程序正在重启（切换了交易模式），重启后再改"))

    async def test_its_flags_go_through_to_the_one_change(self):
        seen = []

        async def change_many(values, what, via="Telegram", **kw):
            seen.append((sorted(json.loads(values["PREOPEN_MARKET_SETTINGS"])), what, via, kw))
            return True, "ok"
        self.c.change_many = change_many
        self.assertEqual(await self.c.change_markets_ladder(["btc", "eth"], "47x19", preview=True), (True, "ok"))
        self.assertEqual(seen, [(["btc", "eth"], "BTC、ETH 的全部档位=47x19", "网页", {"preview": True})])


def js_function(name):
    m = re.search(r"^((?:async )?function " + name + r"\(.*?\n\})$", SCRIPT, re.M | re.S)
    assert m, name
    return m.group(1)


def js_line(start):
    m = re.search(r"^(" + re.escape(start) + r"[^\n]*)$", SCRIPT, re.M)
    assert m, start
    return m.group(1)


def run_node(js):
    path = Path(tempfile.mkdtemp()) / "t.js"
    path.write_text(js, encoding="utf-8")
    return json.loads(subprocess.run([NODE, str(path)], capture_output=True, text=True, check=True, timeout=30).stdout)


class PagePinsTest(unittest.TestCase):
    def test_the_picker_folds_by_group_and_searches(self):
        for text in ('ctl = mktSearch("mkt") + \'<div class="mpick" data-scope="mkt">\'',
                     'return foldBlock("mkt", g, n > 0, `<b>${esc(g)}</b> · 开了 ${n}/${keys.length}`',
                     '<details class="kgroup" data-fold="${scope}" data-group="${esc(g)}"',
                     'const FOLD_KEY = {mkt: "foldMkt", own: "foldOwn"};',
                     'try { v = JSON.parse(store.get(FOLD_KEY[scope], "{}")); } catch (e) { v = null; }',
                     "store.set(FOLD_KEY[scope], JSON.stringify(c))",
                     # a viewer's toggle is kept, the page's own (a redraw, a search) is not
                     'if (d.open === (d.dataset.drawn === "1")) return;',
                     "if (!findWords(mktQuery[d.dataset.fold]).length) foldSet(d.dataset.fold, d.dataset.group, d.open);",
                     # a search survives a redraw: drawn again with its text, its focus and caret put back
                     'value="${esc(mktQuery[scope])}"', "for (const scope of Object.keys(mktQuery)) applySearch(scope);",
                     "const run = () => { mktQuery[scope] = el.value; el.defaultValue = el.value; applySearch(scope); };",
                     "field.setSelectionRange(typing[1], typing[2])",
                     # a row's 全开/全关: only while all of the row is in sight
                     'for (const b of row.querySelectorAll("[data-kon], [data-koff]")) b.hidden = shown < all;'):
            self.assertIn(text, SCRIPT)

    def test_the_markets_card_folds_and_searches_too(self):
        for text in ('let html = mktSearch("own") + \'<div class="mpick" data-scope="own">\' + byGroup(M).map(',
                     'return foldBlock("own", g, here || xs.some((x) => x.on),',
                     '${Object.keys(x.own).length ? " ●" : ""}',              # ● kept
                     'for (const el of document.querySelectorAll("#settingsBody [data-mkt]")) {',   # ✎ kept
                     "if (el.querySelector(\"[data-mkt][title]\")) el.querySelector(\"summary\").append(\" ✎\");",
                     # the chips of the settings tab only (复盘 has a [data-mkt] of its own)
                     'for (const el of document.querySelectorAll("#settingsBody [data-mkt]")) el.onclick = '):
            self.assertIn(text, SCRIPT)
        self.assertNotIn('document.querySelectorAll("[data-mkt]")', js_function("renderSettings"))

    def test_the_chooser_sends_one_change(self):
        for text in ("套用到其他市场…", "同类同周期（${g} ${kind}，", "同类全部（${g}，", '"全部开着的（"',
                     '<div id="mapplyBox">${applyBox(m)}</div>',
                     "if (r.error || !keys.length) return;   // refused here",
                     "change({ladder: text, markets: keys}, applyQuestion(r, keys))",
                     'note.innerHTML = (r.error ? "" : "套用的是上面这串：") + ladderNote(r);',
                     'go.disabled = !!r.error || go.dataset.n === "0";',
                     "if (applyTo && applyTo.market !== m.key) applyTo = null;"):
            self.assertIn(text, SCRIPT)

    def test_the_css_it_needs(self):
        for text in ("details.kgroup > summary {", ".msearch input {", "@media (max-width:640px) { .msearch input { flex:1 1 100%; } }",
                     ".chip.off { border-style:dashed; }"):
            self.assertIn(text, PAGE)


def markets_fixture():
    """settingsData as the page gets it: BTC, ETH, NVDA 15分钟 and TSLA 15分钟 on, 美国500 1小时 off with its own levels."""
    e, *_ = make_engine(settings(PREOPEN_MARKETS="btc,eth,nvda:15m,tsla:15m",
                                 PREOPEN_MARKET_SETTINGS=json.dumps({"usa500:1h": {"PREOPEN_PRICE_CENTS": "45"}})))
    c = Console(e, {}, Path(tempfile.mkdtemp()) / "c.json", {})
    return c.settings()


@unittest.skipUnless(NODE, "node not installed")
class PageNodeTest(unittest.TestCase):
    def test_the_search_finds_by_name_key_and_length(self):
        form = config.CONTROL_FORMS["PREOPEN_MARKETS"]
        js = "\n".join([js_line("const esc = "), js_line("const kindOf = "), js_line("const findNorm = "), js_function("findAttrs"),
                        js_line("const findWords = "), js_line("const findOk = ")]) + f"""
const f = {json.dumps(form, ensure_ascii=False)};
const unesc = (s) => s.replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&");
const chips = [];
for (const [g, , keys] of f.groups) for (const [key, name] of f.options.filter((o) => keys.includes(o[0]))) {{
  const label = f.kinds.find((k) => k[0] === kindOf(key))[1];
  const m = findAttrs(key, name, label, g).match(/ data-find="([^"]*)" data-name="([^"]*)"/);
  chips.push({{key, dataset: {{find: unesc(m[1]), name: unesc(m[2])}}}});
}}
const queries = ["btc", "BTC", "黄金", "nvda", "NvDa", "15", "１５", "5m", "1h", "btc 15", "btc15", "btc:15", "原油", "500", "美股", "us", "xyz", ""];
console.log(JSON.stringify(Object.fromEntries(queries.map((q) => [q, chips.filter((c) => findOk(c, findWords(q))).map((c) => c.key)]))));
"""
        got = run_node(js)
        known = list(config.KNOWN_MARKETS)
        kind = lambda k: k.split(":")[1] if ":" in k else "5m"   # noqa: E731
        self.assertEqual(got["btc"], ["btc", "btc:15m", "btc:1h"])
        self.assertEqual(got["BTC"], got["btc"])                                         # any case
        self.assertEqual(got["黄金"], ["xau:15m", "xau:1h"])
        self.assertEqual(got["nvda"], ["nvda:15m", "nvda:1h"])
        self.assertEqual(got["NvDa"], got["nvda"])
        self.assertEqual(sorted(got["15"]), sorted(k for k in known if kind(k) == "15m"))   # the 15-minute ones, not 5m
        self.assertEqual(got["１５"], got["15"])                                          # full-width
        self.assertEqual(sorted(got["5m"]), sorted(k for k in known if kind(k) == "5m"))   # the 5-minute ones, not 15m
        self.assertEqual(sorted(got["1h"]), sorted(k for k in known if kind(k) == "1h"))
        self.assertEqual(got["btc 15"], ["btc:15m"])                                      # every word
        self.assertEqual(got["btc15"], ["btc:15m"])
        self.assertEqual(got["btc:15"], ["btc:15m"])
        self.assertEqual(got["原油"], ["wti:15m", "wti:1h"])                               # any part of the name
        self.assertEqual(got["500"], ["usa500:15m", "usa500:1h"])
        self.assertEqual(len(got["美股"]), 18)                                             # the group
        self.assertEqual(sorted(got["us"]), ["usa100:15m", "usa100:1h", "usa30:15m", "usa30:1h", "usa500:15m", "usa500:1h"])
        self.assertEqual(got["xyz"], [])
        self.assertEqual(len(got[""]), len(known))                                         # cleared: all of them

    def test_the_groups_fold_as_the_viewer_left_them(self):
        fold = "\n".join([js_line("const store = "), js_line("const FOLD_KEY = "), js_line("const foldChosen = "),
                          js_line("const foldSeen = "), js_function("foldChoice"), js_function("groupOpen"), js_line("function foldSet(")])
        js = f"""
let saved = {{}}, broken = false;
const localStorage = {{
  getItem: (k) => {{ if (broken) throw new Error("denied"); return k in saved ? saved[k] : null; }},
  setItem: (k, v) => {{ if (broken) throw new Error("denied"); saved[k] = String(v); }},
}};
function page() {{   // a page load: what this page remembers starts empty, the browser's storage stays
{fold}
  return {{groupOpen, foldSet}};
}}
const out = {{}};
let p = page();
out.defaults = [p.groupOpen("mkt", "加密", true), p.groupOpen("mkt", "商品", false)];
out.stays = p.groupOpen("mkt", "加密", false);          // its last market turned off: still open on this page
p.foldSet("mkt", "加密", false); p.foldSet("mkt", "商品", true);
out.chosen = [p.groupOpen("mkt", "加密", true), p.groupOpen("mkt", "商品", false)];
out.own = p.groupOpen("own", "加密", false);              // the other picker's are its own
out.saved = JSON.parse(saved.foldMkt);
p = page();                                               // reloaded
out.reload = [p.groupOpen("mkt", "加密", true), p.groupOpen("mkt", "商品", false), p.groupOpen("mkt", "加密", false)];
out.fresh = page().groupOpen("mkt", "指数", false);       // reloaded, its default: no market on
saved.foldMkt = "{{not json";
out.unreadable = page().groupOpen("mkt", "加密", true);
saved.foldMkt = "[1]";
out.array = page().groupOpen("mkt", "加密", false);
broken = true;
p = page();
out.denied = p.groupOpen("mkt", "加密", true);
p.foldSet("mkt", "加密", false);                         // not kept by the browser: kept on this page
out.deniedSet = p.groupOpen("mkt", "加密", true);
console.log(JSON.stringify(out));
"""
        got = run_node(js)
        self.assertEqual(got["defaults"], [True, False])
        self.assertTrue(got["stays"])
        self.assertEqual(got["chosen"], [False, True])
        self.assertFalse(got["own"])
        self.assertEqual(got["saved"], {"加密": False, "商品": True})
        self.assertEqual(got["reload"], [False, True, False])
        self.assertFalse(got["fresh"])
        self.assertTrue(got["unreadable"])
        self.assertFalse(got["array"])
        self.assertTrue(got["denied"])
        self.assertFalse(got["deniedSet"])

    def test_the_chooser_presets_keys_and_question(self):
        data = markets_fixture()
        js = "\n".join([js_line("const esc = "), js_line("const money = "), js_line("const kindOf = "), js_line("const ladderNum = "),
                        js_line("const marketsItem = "), js_function("parseLadder"), js_function("groupsOf"), js_line("const groupOf = "),
                        js_function("applyList"), js_function("applyPresets"), js_function("applyKeys"), js_function("applyQuestion")]) + f"""
const settingsData = {json.dumps(data, ensure_ascii=False)};
let applyTo = null;
const m = (key) => settingsData.markets.find((x) => x.key === key);
const out = {{}};
out.list = applyList(m("nvda:15m")).map((x) => x.key);
out.presets = applyPresets(m("nvda:15m"), applyList(m("nvda:15m")));
out.offPresets = applyPresets(m("usa500:1h"), applyList(m("usa500:1h"))).map(([id, label, ks]) => [label, ks]);
out.cryptoPresets = applyPresets(m("btc"), applyList(m("btc"))).map(([id, label]) => label);
applyTo = {{market: "nvda:15m", picked: ["tsla:15m", "nvda:15m", "btc", "gone:5m"]}};
out.keys = applyKeys(m("nvda:15m"));
out.question = applyQuestion(parseLadder({json.dumps(EXAMPLE)}), out.keys);
out.short = applyQuestion(parseLadder("47x19,46x24"), ["eth"]);
out.long = applyQuestion(parseLadder("49.75-30.75x100000"), out.presets[1][2]);
console.log(JSON.stringify(out));
"""
        got = run_node(js)
        stocks = [k for k in config.KNOWN_MARKETS if config.ASSETS[k.split(":")[0]].group == "美股"]
        self.assertEqual(sorted(got["list"]), sorted(["btc", "eth", "usa500:1h", *stocks]))   # its group, those on, those own
        (kind, kl, kk), (group, gl, gk), (on, ol, ok) = got["presets"]
        self.assertEqual((kind, kl, sorted(kk)), ("kind", "同类同周期（美股 15分钟，9 个）", sorted(k for k in stocks if k.endswith(":15m"))))
        self.assertEqual((group, gl, sorted(gk)), ("group", "同类全部（美股，18 个）", sorted(stocks)))
        self.assertEqual((on, ol, sorted(ok)), ("on", "全部开着的（4 个）", sorted(["btc", "eth", "nvda:15m", "tsla:15m"])))
        # a market not on, being set: in each preset too (the ladder is its field's)
        self.assertEqual(got["offPresets"][2], ["全部开着的（5 个）", ["btc", "eth", "usa500:1h", "nvda:15m", "tsla:15m"]])   # as listed
        self.assertEqual(got["offPresets"][0][0], "同类同周期（指数 1小时，5 个）")
        self.assertEqual(got["cryptoPresets"], ["同类同周期（加密 5分钟，8 个）", "同类全部（加密，23 个）", "全部开着的（4 个）"])
        self.assertEqual(got["keys"], ["nvda:15m", "btc", "tsla:15m"])                    # the one being set first; gone dropped
        self.assertEqual(got["question"], "把 47x19,46x24,45x25,44x33,43x32,42x56…（共 8 档） 设成这 3 个市场的单独档位？"
                                          "（它们的价格、份数、深档都按这个）\nNVDA 15分钟、BTC、TSLA 15分钟")
        self.assertEqual(got["short"], "把 47x19,46x24 设成这 1 个市场的单独档位？（它们的价格、份数、深档都按这个）\nETH")
        self.assertIn(" 等 18 个", got["long"])
        self.assertLessEqual(len(got["long"]), 256)                                       # Telegram's confirm takes 256


if __name__ == "__main__":
    unittest.main()

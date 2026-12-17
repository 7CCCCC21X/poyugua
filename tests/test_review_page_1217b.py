"""复盘 made shorter (12-17 UX review: about nine phone screens, and 59 markets to filter by): one chart of the cumulative
P&L with the model laid over it on a chip each viewer keeps; one 按市场 table where 按币种, the model's markets and the
replay's markets were three tables; a market's name looks at that market alone; quick chips that choose a group's or a
length's markets, the full list folded, the review asked 300 ms after the last tap."""
import json
import re
import tempfile
import time
import unittest
from pathlib import Path

from helpers import T0, Clock, make_engine, settings
from test_review_8959_page import LOAD_SHIM, NODE, SCRIPT, js_function, js_line, run_node
import test_review_counts as counts   # the module: a TestCase imported by name would run here again

from preopen import journal, web
from preopen.console import Console

PAGE = web.PAGE
BASICS = "\n".join(js_line(x) for x in ("const esc = ", "const money = ", "const signed = ", "const pct = ", "function secsLabel(", "const usd = ",
                                         "const shares = "))
HEAD = ["市场", "已结算盈亏", "已结算（赢/输）", "成交场次", "成交率", "成交额", "成交份数", "单场均", "收益率", "模型 EV", "z 值", "撤单建议"]


def cells(row):
    """A row's cells as (class, text)."""
    return [(c or "", re.sub(r"<[^>]*>", "", t)) for c, t in re.findall(r'<td(?: class="([^"]*)")?>(.*?)</td>', row)]


class KnownMarketsTest(unittest.TestCase):
    def test_each_market_says_its_group_and_length(self):
        env = {"PREOPEN_MARKETS": "btc,xau:15m,nvda:15m,usa500:1h"}
        e, *_ = make_engine(settings(**env), clock=Clock(T0))
        c = Console(e, env, Path(tempfile.mkdtemp()) / "c.json", {})
        c._markets = (time.monotonic(), ["eth:15m", "xau", "zzz"])             # records of markets not quoted now
        self.assertEqual([(m["key"], m["name"], m["on"], m["group"], m["kind"]) for m in c.known_markets()],
                         [("btc", "BTC", True, "加密", "5m"), ("xau:15m", "黄金 15分钟", True, "商品", "15m"),
                          ("nvda:15m", "NVDA 15分钟", True, "美股", "15m"), ("usa500:1h", "美国500 1小时", True, "指数", "1h"),
                          ("eth:15m", "ETH 15分钟", False, "加密", "15m"),
                          ("xau", "黄金", False, "商品", ""),                    # gold has no 5-minute windows
                          ("zzz", "ZZZ", False, "", "")])                       # not in config.ASSETS


BY_MARKET_SHIM = r"""
const state = {journal: null, jCoins: []};
const tables = {}, notes = {};
const table = (id, head, rows) => { tables[id] = {head, rows}; };
const how = (id, text) => { notes[id] = text; };
const els = {jCoinHint: {hidden: true}};
const $ = (id) => els[id];
"""
BY_MARKET_PARTS = [js_line(x) for x in ("const settledOf = ", "const settledText = ", "const sigma = ", "const REPLAY_CLASS = ", "const REPLAY_WORDS = ")] + \
    [js_function(f) for f in ("adviceCell", "replayWord", "marketKeys", "marketButton", "renderByMarket")]
JOURNALS = r"""
const coin = (name, pnl, wins, losses, filled, extra) => Object.assign({coin: name, pnl, wins, losses, evens: 0, filled, fill_rate: 50,
  avg_pnl: wins + losses ? pnl / (wins + losses) : null, roi: 4.2, volume: 100, shares: 10, open: 0, quoted: filled * 2, upcoming: 0, both: 0, both_rate: 0}, extra || {});
const markets = [{key: "btc", name: "BTC", on: true}, {key: "eth:15m", name: "ETH 15分钟", on: true}, {key: "xau:15m", name: "黄金 15分钟", on: false}];
const several = {markets,
  by_coin: [coin("BTC", 12.5, 2, 1, 3), coin("ETH 15分钟", -8, 1, 3, 4, {evens: 1}), coin("黄金 15分钟", 0, 0, 0, 1, {fill_rate: 100, roi: null})],
  totals: {range: coin("", 4.5, 3, 4, 8, {evens: 1})},
  model: {total: {windows: 8, ev: 1.25, z: 0.4}, by_coin: [{name: "BTC", windows: 3, ev: 2, z: 1.1}, {name: "ETH 15分钟", windows: 4, ev: -0.75, z: -2.3}]},
  cancel: {windows: 8, state: "change", recommend: 30, gain: 3, split: true, by_market: [
    {market: "BTC", state: "change", verdict: "改成开场前 30 秒", gain: 12.5}, {market: "ETH 15分钟", state: "losing", verdict: "什么时候撤都不赚", gain: -1},
    {market: "黄金 15分钟", state: "thin", verdict: "成交还少，先不看", gain: 0}, {market: "SOL", state: "keep", verdict: "不用改", gain: 0}]}};
const alone = (cancel) => ({markets, by_coin: [coin("BTC", 12.5, 2, 1, 3)], totals: {range: coin("", 12.5, 2, 1, 3)},
  model: {total: {windows: 3, ev: 2, z: 1.1}, by_coin: [{name: "BTC", windows: 3, ev: 2, z: 1.1}]}, cancel});
"""


class ByMarketTest(unittest.TestCase):
    @unittest.skipUnless(NODE, "node not installed")
    def test_three_tables_one_row_a_market(self):
        got = run_node(BY_MARKET_SHIM + BASICS + "\n" + "\n".join(BY_MARKET_PARTS) + JOURNALS + r"""
const out = {};
const look = () => ({head: tables.jCoin.head, rows: tables.jCoin.rows, hint: els.jCoinHint.hidden, note: notes.jCoinNote});
state.journal = several; renderByMarket(); out.several = look();
state.journal = Object.assign({}, several, {cancel: Object.assign({}, several.cancel, {split: false})}); renderByMarket(); out.agreed = look();
state.journal = alone({windows: 3, state: "change", recommend: 120, gain: 5}); renderByMarket(); out.change = look();
state.journal = alone({windows: 3, state: "none"}); renderByMarket(); out.none = look();
state.journal = alone({windows: 0, state: "thin"}); renderByMarket(); out.empty = look();
state.jCoins = ["btc"]; state.journal = alone({windows: 3, state: "losing"}); renderByMarket(); out.shown = look();
console.log(JSON.stringify(out));
""")
        s = got["several"]
        self.assertEqual(s["head"], HEAD)
        rows = [cells(r) for r in s["rows"]]
        self.assertEqual([r[0][1] for r in rows], ["BTC", "ETH 15分钟", "黄金 15分钟", "SOL", "合计"])   # the replay's own market too
        self.assertIn('<button type="button" class="link" data-mkey="btc" title="只看BTC">BTC</button>', s["rows"][0])
        self.assertIn('data-mkey="xau:15m"', s["rows"][2])                     # by the raw name, not marketNames' 已不挂
        self.assertTrue(s["rows"][3].startswith("<tr><td>SOL</td>"))           # not in the review's list: plain
        self.assertEqual([t for _, t in rows[0][1:]], ["+$12.50", "3（赢 2 输 1）", "3", "50.0%", "$100.00", "10", "+$4.17", "4.2%", "+$2.00",
                                                      "+1.1σ", "改成开场前 30 秒（+$12.50）"])
        self.assertEqual(rows[1][2][1], "5（赢 1 输 3 平 1）")
        self.assertEqual([t for _, t in rows[2][8:11]], ["—", "—", "—"])       # no ROI, no model row: —
        self.assertEqual([t for _, t in rows[3][1:11]], ["—"] * 10)
        self.assertEqual([r[-1][0] for r in rows[:4]], ["warn", "bad", "muted", "good"])   # change, losing, thin, keep
        self.assertIn('<span class="bad">-2.3σ</span>', s["rows"][1])
        self.assertTrue(s["rows"][-1].startswith('<tr class="cur" data-keep="end"><td>合计</td>'))
        self.assertEqual(rows[-1][-1], ("muted", "各市场不一样"))               # the markets want different times
        self.assertEqual(cells(got["agreed"]["rows"][-1])[-1], ("warn", "改成开场前 30 秒（+$3.00）"))
        self.assertFalse(s["hint"])
        self.assertEqual([t for _, t in cells(s["rows"][-1])[5:7]], ["$100.00", "10"])   # the total's
        for words in ("成交额（买入花的钱）、成交份数（买到的份数）算全部成交", "点表头可以按它们排序",
                      "待结算、报价场次、双边、双边率在「每日汇总」和导出的文件里", "点市场名只看那个市场", "各市场回放的数字"):
            self.assertIn(words, s["note"])
        # one market reviewed: no by_market, the whole replay's word is its own; no total of one row
        self.assertEqual(len(got["change"]["rows"]), 1)
        self.assertEqual(cells(got["change"]["rows"][0])[-1], ("warn", "改成开场前 2 分（+$5.00）"))
        self.assertEqual(cells(got["none"]["rows"][0])[-1], ("good", "不用改"))
        self.assertEqual(cells(got["empty"]["rows"][0])[-1], ("muted", "—"))
        self.assertNotIn("各市场回放的数字", got["change"]["note"])
        # the page shows that market alone already: its name is plain, the hint goes
        self.assertTrue(got["shown"]["rows"][0].startswith("<tr><td>BTC</td>"))
        self.assertEqual(cells(got["shown"]["rows"][0])[-1], ("bad", "什么时候撤都不赚"))
        self.assertTrue(got["shown"]["hint"])

    @unittest.skipUnless(NODE, "node not installed")
    def test_the_total_stays_under_the_first_rows_and_a_sort(self):
        js = r"""
const box = {classList: {toggle() {}}, nextElementSibling: null, after(m) { this.nextElementSibling = m; }};
const els = {jCoin: {innerHTML: "", querySelectorAll: () => [], parentElement: box}};
const $ = (id) => els[id];
const state = {mSort: "time"};
const document = {createElement: (tag) => {
  if (tag !== "template") return {tag, hidden: false, className: "", classList: {contains: (c) => c === "more"}, replaceChildren() {}, appendChild() {}, setAttribute() {}};
  const tpl = {content: {firstElementChild: null}};
  Object.defineProperty(tpl, "innerHTML", {set(html) {
    const m = html.match(/^<tr([^>]*)>([\s\S]*)<\/tr>$/);
    const attrs = {}; for (const a of m[1].matchAll(/([\w-]+)="([^"]*)"/g)) attrs[a[1]] = a[2];
    const cells = [...m[2].matchAll(/<td[^>]*>([\s\S]*?)<\/td>/g)].map((c) => ({textContent: c[1].replace(/<[^>]*>/g, "")}));
    tpl.content.firstElementChild = {getAttribute: (k) => (k in attrs ? attrs[k] : null), children: cells};
  }});
  return tpl;
}};
""" + BASICS + "\n" + "\n".join([js_line(x) for x in ("const CAPS = ", "const keptEnd = ", "const opened = ", "const SORTABLE = ", "const SERVER_SORT = ", "const headText = ")] +
                                [js_function(f) for f in ("cellNumber", "sortRows", "headCell", "table")]) + r"""
const rows = [];
for (let i = 0; i < 15; i++) rows.push(`<tr><td>M${i}</td><td>${signed(i - 7)}</td></tr>`);
rows.push('<tr class="cur" data-keep="end"><td>合计</td><td>' + signed(0) + "</td></tr>");
const names = () => [...els.jCoin.innerHTML.matchAll(/<tr[^>]*><td>([^<]*)<\/td>/g)].map((m) => m[1]);
table("jCoin", ["市场", "已结算盈亏"], rows); const first = names();
sorts.jCoin = [1, 1]; table("jCoin", ["市场", "已结算盈亏"], rows); const most = names();
const more = box.nextElementSibling && !box.nextElementSibling.hidden;   // 15 rows: 展开 shown (before the short tables below)
// 按市场's 成交额 sorts too (12-17: each market's volume); 明细's (sorted on the server, by P&L) does not
const vrows = ["<tr><td>A</td><td>$5.00</td></tr>", "<tr><td>B</td><td>$120.50</td></tr>", "<tr><td>C</td><td>—</td></tr>", "<tr><td>D</td><td>$1234.00</td></tr>"];
table("jCoin", ["市场", "成交额"], vrows); const volumeHead = [...els.jCoin.innerHTML.matchAll(/data-sort="(\d+)"/g)].map((m) => m[1]);
sorts.jCoin = [1, 1]; table("jCoin", ["市场", "成交额"], vrows); const byVolume = names();
sorts.jCoin = [1, -1]; table("jCoin", ["市场", "成交额"], vrows); const leastVolume = names();
els.jMarket = {innerHTML: "", querySelectorAll: () => [], parentElement: box};
table("jMarket", ["市场（开场）", "盈亏", "结果", "成交额"], []); const marketButtons = [...els.jMarket.innerHTML.matchAll(/data-sort="(\d+)"/g)].map((m) => m[1]);
console.log(JSON.stringify({first, most, more, volumeHead, byVolume, leastVolume, marketButtons}));
"""
        got = run_node(js)
        self.assertEqual(got["first"], [f"M{i}" for i in range(12)] + ["合计"])   # 59 markets: 12 rows, the total, 展开
        self.assertEqual(got["most"], [f"M{i}" for i in range(14, 2, -1)] + ["合计"])
        self.assertTrue(got["more"])
        self.assertEqual(got["volumeHead"], ["1"])
        self.assertEqual(got["byVolume"], ["D", "B", "A", "C"])              # none (—) last either way
        self.assertEqual(got["leastVolume"], ["A", "B", "D", "C"])
        self.assertEqual(got["marketButtons"], ["1"])                         # 盈亏 only


class ReplayAdviceTest(unittest.TestCase):
    @unittest.skipUnless(NODE, "node not installed")
    def test_the_whole_is_said_and_each_market_is_in_the_table(self):
        """Markets that want different times: the replay's 结论 says the whole's answer; every market's sentence (59 of
        them ran three phone screens) is its row's 撤单建议 in 按市场, the numbers under 各市场回放的数字."""
        C = journal.journal(counts.by_start(counts.adverse("btc", 0) + counts.honest("eth", 0)), counts.ByMarketTest.NOW, 10)["cancel"]
        tail = "。各市场分开看不一样：" + C["market_advice"]
        self.assertTrue(C["split"] and C["advice"].endswith(tail))                 # the server's words, as the page cuts them
        lines = js_line("  const tail = ") + "\n" + js_line("  const advice = ")
        got = run_node(f"const out = [];\nfor (const C of {json.dumps([C, {'split': False, 'advice': '不用改', 'market_advice': ''}], ensure_ascii=False, default=str)}) {{\n"
                       + lines + "\nout.push(advice);\n}\nconsole.log(JSON.stringify(out));")
        self.assertEqual(got, [C["advice"][:-len(tail)] + "。", "不用改"])
        self.assertTrue(got[0].startswith("几个市场合起来：现在的撤单时间（开场前 10 秒）已经是这些记录里最好的"))
        self.assertNotIn("BTC 改成", got[0])
        self.assertIn("各市场最好的撤单时间不一样（见「按市场」表的撤单建议，数字在下面「各市场回放的数字」）", SCRIPT)


CHART_SHIM = r"""
const made = [];
function fakeEl(tag) {
  const e = {tag, attrs: {}, children: [], hidden: false, style: {}, textContent: "", innerHTML: "", clientWidth: 600, lit: false,
    setAttribute(k, v) { this.attrs[k] = v; }, appendChild(c) { this.children.push(c); return c; },
    replaceChildren(...c) { this.children = c; }, addEventListener() {}};
  e.classList = {toggle: (k, on) => { if (k === "on") e.lit = !!on; }};
  made.push(e); return e;
}
const document = {createElementNS: (ns, tag) => fakeEl(tag), createElement: (tag) => fakeEl(tag), createTextNode: (text) => ({text})};
const els = {};
for (const id of ["jChart", "jChartBox", "jChartMode", "jModelLegend", "jModelVerdict", "jModelMore"]) els[id] = fakeEl("div");
const $ = (id) => els[id];
const state = {journal: null, jModelOn: false};
const saved = {};
const store = {get: (k, d) => (k in saved ? saved[k] : d), set: (k, v) => { saved[k] = v; }};
const tables = {}, notes = {};
const table = (id, head, rows) => { tables[id] = rows; };
const how = (id, text) => { notes[id] = text; };
"""
CHART_PARTS = [js_line(x) for x in ("function niceStep(", "function tickText(", "const modelHas = ", '$("jChartMode").onclick = ')] + \
    [js_function(f) for f in ("chartDays", "renderChart", "crosshair", "drawDays", "drawModel", "renderModel")]


class ChartTest(unittest.TestCase):
    @unittest.skipUnless(NODE, "node not installed")
    def test_one_chart_the_model_on_a_chip(self):
        got = run_node(CHART_SHIM + BASICS + "\n" + "\n".join(CHART_PARTS) + r"""
const day = (d, quoted, pnl) => ({day: d, quoted, upcoming: 0, pnl, volume: Math.abs(pnl) * 10});
const days = [day("2026-12-17", 100, -5), day("2026-12-16", 200, 12), day("2026-12-15", 50, 3)];   // newest first, as by_day
const model = {total: {windows: 3}, step: 86400, verdict: "和五五开分不出差别", waiting: 2, by_coin: [],
  points: [{label: "12-15", pnl: 3, ev: 1, sd: 2}, {label: "12-16", pnl: 15, ev: 3, sd: 3}, {label: "12-17", pnl: 10, ev: 4, sd: 4}]};
const hours = Object.assign({}, model, {step: 300, points: model.points.map((p, i) => Object.assign({}, p, {label: "10:0" + 5 * i}))});
function look() {
  const texts = made.filter((e) => e.tag === "text");
  return {box: els.jChartBox.hidden, chip: els.jChartMode.hidden, pressed: els.jChartMode.attrs["aria-pressed"], lit: els.jChartMode.lit,
          legend: els.jModelLegend.hidden ? null : els.jModelLegend.children.length,
          days: texts.filter((e) => e.attrs.y === 194).map((e) => e.textContent),     // the chart by day (200 high)
          steps: texts.filter((e) => e.attrs.y === 214).map((e) => e.textContent),    // the chart by the model's steps (220)
          band: made.some((e) => e.attrs.class === "mband"), plan: made.some((e) => e.attrs.class === "mline"),
          end: made.filter((e) => e.attrs.class === "plabel").map((e) => e.textContent), label: els.jChart.attrs["aria-label"]};
}
function run(journal, on) { made.length = 0; state.journal = journal; state.jModelOn = on; els.jChartBox.hidden = false; renderChart(); return look(); }
const out = {
  days: run({by_day: days}, true),                 // no model: the chip is not there, whatever was chosen
  off: run({by_day: days, model}, false), on: run({by_day: days, model}, true),
  one: run({by_day: [days[0]], model: hours}, false), oneOn: run({by_day: [days[0]], model: hours}, true),
  idle: run({by_day: [days[0]], model: Object.assign({}, model, {total: {windows: 0}, points: []})}, true), none: run({by_day: []}, false),
};
state.journal = {by_day: days, model}; state.jModelOn = false; made.length = 0;
els.jChartMode.onclick(); out.tapped = [state.jModelOn, saved.jModelOn, look().band];
made.length = 0; els.jChartMode.onclick(); out.again = [state.jModelOn, saved.jModelOn, look().band];
renderModel(); out.words = {verdict: els.jModelVerdict.hidden ? null : els.jModelVerdict.innerHTML, more: els.jModelMore.hidden, points: tables.jModelPoints.length, note: notes.jModelNote};
state.journal = {by_day: [days[0]], model: hours}; renderModel(); out.oneNote = notes.jModelNote;
state.journal = {by_day: days}; renderModel(); out.gone = [els.jModelVerdict.hidden, els.jModelMore.hidden, notes.jModelNote];
console.log(JSON.stringify(out));
""")
        self.assertEqual((got["days"]["box"], got["days"]["chip"], got["days"]["legend"]), (False, True, None))
        self.assertEqual((got["days"]["days"], got["days"]["band"], got["days"]["end"]), (["12-15", "12-16", "12-17"], False, ["+$10.00"]))
        off, on = got["off"], got["on"]
        self.assertEqual((off["chip"], off["pressed"], off["lit"], off["legend"], off["band"]), (False, "false", False, None, False))
        self.assertEqual(off["days"], ["12-15", "12-16", "12-17"])            # off: by day, as before
        self.assertEqual((on["pressed"], on["lit"], on["legend"], on["band"], on["plan"]), ("true", True, 3, True, True))
        self.assertEqual((on["days"], on["steps"]), ([], ["12-15", "12-16", "12-17"]))
        self.assertEqual(on["label"], "累计盈亏和模型 EV 图，左右方向键看每个点")
        # one day with windows started: the actual line by the model's steps stands in (it was no chart at all)
        one = got["one"]
        self.assertEqual((one["box"], one["chip"], one["band"], one["plan"], one["days"]), (False, False, False, False, []))
        self.assertEqual((one["steps"], one["label"]), (["10:00", "10:05", "10:010"], "累计盈亏图（按开场时间），左右方向键看每个点"))
        self.assertEqual((got["oneOn"]["band"], got["oneOn"]["legend"]), (True, 3))
        self.assertEqual((got["idle"]["box"], got["none"]["box"]), (True, True))
        self.assertEqual(got["tapped"], [True, "1", True])                    # kept for this viewer
        self.assertEqual(got["again"], [False, "", False])
        w = got["words"]
        self.assertEqual((w["verdict"], w["more"], w["points"]), ("<b>运气还是策略：</b>和五五开分不出差别", False, 3))
        self.assertIn("点「叠加模型 EV 和运气范围」", w["note"])
        self.assertIn("各市场的模型 EV 和 z 值在下面「按市场」表里", w["note"])
        self.assertIn("另有 2 场有成交还没结算", w["note"])
        self.assertIn("只有一天的记录，图按开场时间累计（每场一个点）", got["oneNote"])
        self.assertEqual(got["gone"], [True, True, ""])

    def test_the_chart_section_and_its_chip(self):
        self.assertIn('<section class="sec" id="jChartBox" hidden><h2>累计盈亏（已结算）<button type="button" class="chip" id="jChartMode" '
                      'aria-pressed="false" hidden>叠加模型 EV 和运气范围</button></h2>', PAGE)
        self.assertIn('<details class="how" id="jModelMore" hidden><summary>曲线每个点的数字</summary>', PAGE)
        self.assertIn('state.jModelOn = store.get("jModelOn", "") === "1";', SCRIPT)
        for gone in ('id="jModelBox"', 'id="jModel"', 'id="jModelCoin"'):         # the second chart and its table
            self.assertNotIn(gone, PAGE)
        # a phone: a tap shows the crosshair, an up-or-down swipe over the chart still scrolls the page
        self.assertIn(".chart { position:relative; outline:none; touch-action:pan-y; }", PAGE)
        self.assertIn('hit.addEventListener("pointerdown", (ev) => { pick(ev); if (ev.pointerType === "touch") chartAway = [box, hide]; });', SCRIPT)
        self.assertIn("function redrawCharts() { if (!state.journal) return; renderChart(); edges(); }", SCRIPT)


class LayoutTest(unittest.TestCase):
    def test_the_parts_of_the_page(self):
        at = {k: PAGE.index(f'id="{k}"') for k in ("g-result", "s-day", "jChartBox", "s-coin", "g-why", "s-price", "s-cancel", "cByMarket", "g-detail", "s-market")}
        self.assertEqual(sorted(at, key=at.get), list(at))
        self.assertNotIn("<section", PAGE[at["g-why"]:PAGE.rindex("<section", 0, at["s-price"])])   # 原因 starts with 按挂价
        self.assertIn('<details class="how" id="cByMarket" hidden><summary>各市场回放的数字</summary>', PAGE)
        self.assertIn('<h2>按市场<span class="hint" id="jCoinHint" hidden>点市场名只看那个市场</span></h2>', PAGE)
        self.assertNotIn("<h2>按币种", PAGE)                                   # one table where three were
        self.assertIn('const PARTS = [["g-result", "结果"], ["g-why", "原因"], ["g-when", "时段"], ["g-tune", "调参"], ["g-detail", "明细"], ["g-export", "导出"]];', SCRIPT)
        self.assertIn('<div class="frow" id="jCoinRow" style="margin-top:6px"><b>币种</b><span class="chips" id="jCoins"></span></div>\n'
                      '        <div id="jCoinsAll" hidden></div>', PAGE)
        # 按挂价's market chips, many of them: on a phone one row that swipes sideways, its right edge fading while there are more
        self.assertIn("const PRICE_CHIPS_WRAP = 8;", SCRIPT)
        self.assertIn('box.classList.toggle("line", line); box.classList.toggle("scroll", line);', SCRIPT)
        self.assertIn("@media (max-width:640px) { #pMkts.line { flex-wrap:nowrap; overflow-x:auto; scrollbar-width:none; }", PAGE)

    def test_a_name_looks_at_that_market_alone(self):
        self.assertIn("`<tr><td>${marketButton(x.coin, keys)} ${marketLink(x.slug, x.when)}</td>", SCRIPT)   # 每一场: the time opens Polymarket
        self.assertIn('`<tr><td>${marketButton(m.market, keys)}</td><td class="${REPLAY_CLASS[m.state] || "muted"}">${esc(m.verdict)}</td>`', SCRIPT)   # 各市场回放
        self.assertIn("marketLink(x.slug, x.coin + \" \" + x.when)", SCRIPT)   # 成交明细 opens Polymarket, as it did

    @unittest.skipUnless(NODE, "node not installed")
    def test_the_click_filters_and_goes_to_the_results(self):
        m = re.search(r'^(document\.addEventListener\("click", \(ev\) => \{\n  const b = ev\.target\.closest && ev\.target\.closest\("#tab-journal button\[data-mkey\]"\);.*?\n\}\);)$',
                      SCRIPT, re.M | re.S)
        self.assertTrue(m)
        got = run_node(r"""
let handler = null, reduced = false;
const document = {addEventListener: (kind, f) => { handler = f; }};
const window = {innerHeight: 800};
const calm = () => reduced;
const asked = [], went = [];
const loadJournal = (next) => asked.push(next);
let top = -300;
const els = {jBody: {getBoundingClientRect: () => ({top}), scrollIntoView: (o) => went.push(o.behavior)}};
const $ = (id) => els[id];
""" + m.group(1) + r"""
const click = (mkey) => handler({target: {closest: (sel) => mkey && sel === "#tab-journal button[data-mkey]" ? {dataset: {mkey}} : null}});
click("eth:15m"); top = -5000; click("btc"); top = 0; reduced = true; click("xau:1h"); click(null);
console.log(JSON.stringify({asked, went}));
""")
        self.assertEqual(got["asked"], [{"coins": ["eth:15m"]}, {"coins": ["btc"]}, {"coins": ["xau:1h"]}])
        self.assertEqual(got["went"], ["smooth", "auto", "auto"])               # far, or less motion asked: at once


COINS_SHIM = r"""
const fake = (extra) => Object.assign({hidden: false, innerHTML: "", dataset: {}, onclick: null}, extra || {});
const els = {jCoins: fake(), jCoinsAll: fake()};
let more = null;
const $ = (id) => id !== "jCoinsMore" ? els[id] : els.jCoins.innerHTML.includes('id="jCoinsMore"') ? (more = more || {}) : null;
const found = {};
const document = {activeElement: null, querySelector: () => null, querySelectorAll: (sel) => {
  const attr = sel === "[data-jc]" ? "jc" : sel === "[data-jq]" ? "jq" : null;
  if (!attr) return [];
  const list = [];
  for (const html of [els.jCoins.innerHTML, els.jCoinsAll.innerHTML]) for (const m of html.matchAll(new RegExp(`data-${attr}="([^"]*)"`, "g"))) list.push({dataset: {[attr]: m[1]}});
  return (found[attr] = list);
}};
const saved = {};
const store = {get: (k, d) => (k in saved ? saved[k] : d), set: (k, v) => { saved[k] = v; }};
const state = {jRange: "all", jFrom: "", jTo: "", jSince: "", jCoins: [], mSort: "time", jDay: "all", jPending: null, report: null, journal: null, jShown: "range=all"};
let jLoading = null;
const asked = [];
// the server takes what is asked: it is the review shown
const loadJournal = (next) => { asked.push(next.coins.join(",")); state.jCoinWait = null; state.jCoins = next.coins; state.jShown = jQuery(jWant({})); };
let clock = 0, nextId = 1;
const timers = new Map();
const setTimeout = (f, ms) => { const id = nextId++; timers.set(id, [clock + ms, f]); return id; };
const clearTimeout = (id) => { timers.delete(id); };
const advance = (ms) => { clock += ms; for (const [id, [at, f]] of [...timers]) if (at <= clock && timers.has(id)) { timers.delete(id); f(); } };
const tap = (attr, v) => found[attr].find((x) => x.dataset[attr] === v).onclick();
const look = () => {
  const html = els.jCoins.innerHTML;
  return {quick: [...html.matchAll(/data-jq="[^"]*"[^>]*>([^<]*)</g)].map((m) => m[1]),
          lit: [...(html + els.jCoinsAll.innerHTML).matchAll(/class="chip on" aria-pressed="true" data-j[cq]="([^"]*)"/g)].map((m) => m[1]),
          more: (/id="jCoinsMore" aria-expanded="(\w+)"[^>]*>([^<]*)</.exec(html) || []).slice(1).join(" ") || null,
          list: els.jCoinsAll.hidden ? null : [...els.jCoinsAll.innerHTML.matchAll(/class="gname">([^<]*)</g)].map((m) => m[1]),
          inline: [...html.matchAll(/data-jc="([^"]+)"/g)].map((m) => m[1]),
          extra: (/<span class="muted small csel">等 (\d+) 个<\/span>/.exec(html) || [])[1] || null};
};
const mk = (key, name, group, kind) => ({key, name, on: true, group, kind});
const MARKETS = [mk("btc", "BTC", "加密", "5m"), mk("eth", "ETH", "加密", "5m"), mk("btc:15m", "BTC 15分钟", "加密", "15m"), mk("eth:15m", "ETH 15分钟", "加密", "15m"),
  mk("xau:15m", "黄金 15分钟", "商品", "15m"), mk("nvda:15m", "NVDA 15分钟", "美股", "15m"), mk("usa500:1h", "美国500 1小时", "指数", "1h"), mk("zzz", "ZZZ", "", "")];
"""
COINS_PARTS = [js_line(x) for x in ("const GROUPS = ", "const LENGTHS = ", "const EXTRA_SHOWN = ", "const COIN_WAIT_MS = ")] + \
    [js_function(f) for f in ("jFilter", "jWant", "jQuery", "marketNames", "marketMeta", "renderCoins", "tapCoins")]


class CoinChipsTest(unittest.TestCase):
    def run_js(self, body):
        return run_node(COINS_SHIM + BASICS + "\n" + "\n".join(COINS_PARTS) + "\n" + body)

    @unittest.skipUnless(NODE, "node not installed")
    def test_quick_chips_choose_a_group_or_a_length(self):
        got = self.run_js(r"""
state.journal = {markets: MARKETS};
const out = {};
renderCoins(jFilter()); out.start = look();
tap("jq", "g:加密"); advance(100); out.crypto = look();
tap("jq", "k:15m"); advance(100); tap("jq", "k:1h"); out.three = Object.assign(look(), {asked: asked.slice(), filter: jFilter().coins});
advance(299); out.at299 = asked.slice(); advance(1); out.at300 = asked.slice();
tap("jq", "g:加密"); out.off = look();                                // all of them chosen: tapped again, they go
advance(300);
tap("jq", "g:加密"); advance(100); tap("jq", "g:加密"); advance(300);   // and back: the markets shown, nothing asked
out.back = [asked.length, state.jCoinWait];
console.log(JSON.stringify(out));
""")
        self.assertEqual(got["start"]["quick"], ["加密", "商品", "指数", "美股", "5分钟", "15分钟", "1小时"])
        self.assertEqual((got["start"]["lit"], got["start"]["more"], got["start"]["list"]), ([""], "false 选市场 ▾", None))   # 全部; the list folded
        self.assertEqual(got["start"]["inline"], [])                            # no market chip in the row
        self.assertEqual(got["crypto"]["lit"], ["g:加密", "k:5m"])               # lit at once (the 5-minute ones are all crypto)
        self.assertEqual(got["three"]["lit"], ["g:加密", "g:商品", "g:指数", "g:美股", "k:5m", "k:15m", "k:1h"])
        self.assertEqual(got["three"]["asked"], [])
        self.assertEqual(got["three"]["filter"], ["btc", "eth", "btc:15m", "eth:15m", "xau:15m", "nvda:15m", "usa500:1h"])
        self.assertEqual((got["at299"], got["at300"]), ([], ["btc,eth,btc:15m,eth:15m,xau:15m,nvda:15m,usa500:1h"]))   # three taps, one review
        self.assertEqual(got["off"]["lit"], ["g:商品", "g:指数", "g:美股", "k:1h"])
        self.assertEqual(got["back"], [2, None])

    @unittest.skipUnless(NODE, "node not installed")
    def test_the_list_folds_and_the_chosen_stay_in_sight(self):
        got = self.run_js(r"""
const many = MARKETS.concat(["sol", "xrp", "doge", "bnb", "hype", "ltc", "ada"].map((k) => mk(k, k.toUpperCase(), "加密", "5m")));
state.journal = {markets: many};
const out = {};
renderCoins(jFilter());
more.onclick(); out.open = Object.assign(look(), {saved: saved.jCoinsOpen});
tap("jc", "btc"); out.picked = look();
more.onclick(); out.folded = Object.assign(look(), {saved: saved.jCoinsOpen});
state.jCoinWait = ["sol", "xrp", "doge", "bnb", "hype", "ltc", "ada", "btc"]; renderCoins(jFilter()); out.eight = look();
tap("jc", "sol"); out.less = look().inline;
state.jCoinWait = null; state.journal = {markets: MARKETS.slice(0, 4)}; renderCoins(jFilter()); out.short = look();
state.journal = {markets: [mk("btc", "BTC", "加密", "5m"), mk("eth", "ETH", "加密", "5m"), mk("sol", "SOL", "加密", "5m"), mk("xrp", "XRP", "加密", "5m"), mk("doge", "DOGE", "加密", "5m")]};
state.jCoins = ["doge", "bnb"]; renderCoins(jFilter()); out.oneKind = look();
console.log(JSON.stringify(out));
""")
        o = got["open"]
        self.assertEqual((o["more"], o["saved"], o["list"]), ("true 收起 ▴", "1", ["加密", "商品", "指数", "美股", "其他"]))   # by group, kept
        self.assertEqual(got["picked"]["lit"], ["btc"])
        f = got["folded"]
        self.assertEqual((f["more"], f["saved"], f["list"], f["inline"]), ("false 选市场 ▾", "", None, ["btc"]))   # 已选 BTC × beside it
        # eight chosen one by one: six named, how many said; a lit 5分钟 would name its own (not all of them here)
        self.assertEqual((got["eight"]["inline"], got["eight"]["extra"]), (["sol", "xrp", "doge", "bnb", "hype", "ltc"], "8"))
        self.assertEqual(got["less"], ["xrp", "doge", "bnb", "hype", "ltc", "ada"])   # × takes it off
        # four markets, or one group of one length: no quick chips, the markets in the row as before
        self.assertEqual((got["short"]["quick"], got["short"]["more"], got["short"]["inline"]), ([], None, ["btc", "eth", "btc:15m", "eth:15m"]))
        self.assertEqual((got["oneKind"]["quick"], got["oneKind"]["inline"]), ([], ["btc", "eth", "sol", "xrp", "doge", "bnb"]))   # a chosen one not listed too
        self.assertEqual(got["oneKind"]["lit"], ["doge", "bnb"])


class DebounceTest(unittest.TestCase):
    @unittest.skipUnless(NODE, "node not installed")
    def test_taps_wait_and_go_with_the_next_ask(self):
        js = LOAD_SHIM + "\n".join([js_function("jFilter"), js_function("jWant"), js_function("jQuery"), js_line("let priceSeq = 0;"),
                                    js_line("let jLoading = null, jSeq = 0;"), js_function("loadJournal"),
                                    js_line("const COIN_WAIT_MS = "), js_function("tapCoins")]) + r"""
let clock = 0, nextId = 1;
const timers = new Map();
const setTimeout = (f, ms) => { const id = nextId++; timers.set(id, [clock + ms, f]); return id; };
const clearTimeout = (id) => { timers.delete(id); };
const settle = () => new Promise((r) => setImmediate(r));
const advance = async (ms) => { clock += ms; for (const [id, [at, f]] of [...timers]) if (at <= clock && timers.has(id)) { timers.delete(id); f(); } await settle(); };
const lit = [];
const renderCoins = (F) => lit.push(F.coins.join(","));
(async () => {
  const markets = [{key: "btc"}, {key: "eth"}, {key: "sol"}];
  answers = [{status: 200, data: {markets, n: 1}}];
  await loadJournal();
  const first = paths.length;
  tapCoins(["btc"]); await advance(100); tapCoins(["btc", "eth"]); await advance(100); tapCoins(["btc", "eth", "sol"]);
  const before = {asked: paths.length - first, lit: lit.slice(), filter: jFilter().coins, query: jQuery()};
  answers = [{status: 200, data: {markets, n: 2}}];
  await advance(299); const at299 = paths.length - first;
  await advance(1); await settle();
  const after = {paths: paths.slice(first), coins: state.jCoins, wait: state.jCoinWait};
  tapCoins(["btc"]); await advance(50); tapCoins(["btc", "eth", "sol"]); await advance(400);
  const back = paths.length - first;
  answers = [{status: 200, data: {markets, n: 3}}];
  tapCoins(["eth"]); await loadJournal({range: "7d"}); await advance(400);
  console.log(JSON.stringify({before, at299, after, back, time: paths.slice(first + 1), coins: state.jCoins, range: state.jRange}));
})();
"""
        got = run_node(js)
        self.assertEqual(got["before"], {"asked": 0, "lit": ["btc", "btc,eth", "btc,eth,sol"], "filter": ["btc", "eth", "sol"],
                                         "query": "range=all&coins=btc%2Ceth%2Csol"})
        self.assertEqual(got["at299"], 0)
        self.assertEqual(got["after"], {"paths": ["/api/journal?range=all&coins=btc%2Ceth%2Csol"], "coins": ["btc", "eth", "sol"], "wait": None})
        self.assertEqual(got["back"], 1)                                        # tapped back to the review shown: nothing asked
        # a time chip meanwhile takes the markets waiting with it, once; the wait is over
        self.assertEqual((got["time"], got["coins"], got["range"]), (["/api/journal?range=7d&coins=eth"], ["eth"], "7d"))
        self.assertIn("clearTimeout(state.jCoinTimer); state.jCoinWait = null;", SCRIPT)
        self.assertIn('for (const el of document.querySelectorAll("[data-jd]")) el.onclick = () => loadJournal({day: el.dataset.jd});', SCRIPT)   # 时段 at once


if __name__ == "__main__":
    unittest.main()

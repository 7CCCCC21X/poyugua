"""The review tab after the audit of 8959dcf (12-17): a lead after the start reads 开场后; the cumulative chart stops at the
newest day with a window started; an update's start keeps its second (the dropdown, 从这次改参开始看, the server's
since), a start none of the updates listed is said in the dropdown, and 自定义 opens on both its ends; the weekend's
tables when the filter holds no weekend; a market remembered that is not known goes; a price opened is read again with
the review; the files are of the span on the page; 按市场's sort chip is lit at once; 抢排队速度's late row on two lines."""
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from helpers import T0, Clock, make_engine, settings
from test_review_basis import ENV, rec

from preopen import journal, web
from preopen.console import Console

NODE = shutil.which("node")
SCRIPT = web.PAGE[web.PAGE.index("<script>"):web.PAGE.index("</script>")]


def js_function(name):
    m = re.search(r"^((?:async )?function " + name + r"\(.*?\n\})$", SCRIPT, re.M | re.S)
    assert m, name
    return m.group(1)


def js_line(start):
    m = re.search(r"^(" + re.escape(start) + r"[^\n]*)$", SCRIPT, re.M)
    assert m, start
    return m.group(1)


def js_block(start):   # a const over several lines, to its closing "};"
    m = re.search(r"^(" + re.escape(start) + r".*?\n\};)$", SCRIPT, re.M | re.S)
    assert m, start
    return m.group(1)


def run_node(js):
    path = Path(tempfile.mkdtemp()) / "t.js"
    path.write_text(js, encoding="utf-8")
    out = subprocess.run([NODE, str(path)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


BASICS = "\n".join(js_line(x) for x in ("const esc = ", "const money = ", "const signed = ", "const pct = ", "const twoLine = "))


class SinceToTheSecondTest(unittest.IsolatedAsyncioTestCase):
    """An update's start is to the second, as 上次更新起's (a change at 12:10:45 started from 12:10, and the window of
    12:10, quoted on the settings before it, was counted after it; two changes in one minute were one start)."""

    def test_a_moment_to_the_second_is_read(self):
        self.assertEqual(journal.parse_when("2026-11-13T10:30:45", T0), (T0 + 45, True))
        self.assertEqual(journal.parse_when("11-13 10:30:45", T0), (T0 + 45, True))
        self.assertEqual(journal.parse_when("2026-11-13T10:30", T0), (T0, True))     # the picker's, to the minute
        self.assertEqual(journal.parse_when("11-13", T0), (journal.day_start(T0), False))
        for bad in ("2026-11-13T10:30:61", "2026-11-13T10:30:4", "2026-11-13T10:30:45:00"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                journal.parse_when(bad, T0)

    def test_the_update_points_start_at_their_second(self):
        now = T0 + 7200
        ups = [{"at": T0 + 6050.1, "kind": "改参数", "text": "网页：每边份数", "when": "11-13 12:10"},
               {"at": T0 + 6045.3, "kind": "改参数", "text": "网页：开场前几秒撤单", "when": "11-13 12:10"},
               {"at": T0 + 6000.4, "kind": "改参数", "text": "网页：价格", "when": "11-13 12:10"},
               {"at": T0 + 3600, "kind": "版本更新", "text": "第二版", "when": "11-13 11:30"}]
        span, info = journal.span_from("update", "", "", now, ups)
        # a fraction of a second up (the windows start on the minute: the same ones as from the moment itself); a whole
        # minute as the picker writes it
        self.assertEqual([u["from"] for u in info["updates"]],
                         ["2026-11-13T12:10:51", "2026-11-13T12:10:46", "2026-11-13T12:10:01", "2026-11-13T11:30"])
        self.assertEqual((span, info["from"]), ((T0 + 6050.1, float("inf")), "2026-11-13T12:10:51"))
        span, info = journal.span_from("since", info["updates"][1]["from"], "", now, ups)
        self.assertEqual((span, info["from"], info["to"]), ((T0 + 6046, float("inf")), "2026-11-13T12:10:46", ""))
        # the picker's own bounds stay to the minute: the presets, a custom span
        self.assertEqual(info["presets"]["today"], {"from": "2026-11-13T00:00", "to": "2026-11-14T00:00"})
        span, info = journal.span_from("custom", "2026-11-13T09:05", "2026-11-13T12:10", now, ups)
        self.assertEqual((info["from"], info["to"]), ("2026-11-13T09:05", "2026-11-13T12:10"))
        # the span a preset shows, sent back as a custom one (what the page's files ask now): the same windows
        today = journal.span_from("today", "", "", now)[1]
        self.assertEqual(journal.span_from("custom", today["from"], today["to"], now)[0], journal.preset_span("today", now))

    async def test_since_an_update_counts_what_its_last_update_counts(self):
        now = T0 + 300 * 40
        e, clock, pub, x = make_engine(settings(**ENV), clock=Clock(now))
        for i in range(30):
            e.save(rec("btc", T0 + 300 * i, 0, "up" if i % 3 else "down", {"up": [(100, 10)]}))
        c = Console(e, ENV, Path(tempfile.mkdtemp()) / "c.json", {})
        e.settings_log.append({"at": T0 + 300 * 20 + 45.3, "via": "网页", "changes": [["PREOPEN_SHARES", "10", "20"]]})
        d = await c.review({"range": "update"})
        self.assertEqual(d["totals"]["range"]["quoted"], 9)                    # windows 21 to 29: 12:10's ran before it
        start = d["span"]["updates"][0]["from"]
        self.assertEqual(start, "2026-11-13T12:10:46")
        minute = await c.review({"range": "since", "from": start[:16]})         # from the minute, as it was
        self.assertEqual(minute["totals"]["range"]["quoted"], 10)
        since = await c.review({"range": "since", "from": start})               # kept apart from the minute's
        self.assertEqual((since["totals"]["range"]["quoted"], since["span"]["from"]), (9, start))


class LeadTest(unittest.TestCase):
    def test_every_lead_in_the_tables_goes_through_lead(self):
        self.assertNotIn('"开场前 " + secs(', SCRIPT)                          # was: 开场前 -3 秒
        self.assertNotIn("secs(x.", SCRIPT)
        self.assertIn("<td>${lead(x.placed_lead_s)}</td><td>${lead(x.cancel_lead_s, true)}</td><td>${lead(x.first_fill_lead_s)}</td>", SCRIPT)
        self.assertIn('<td>${x.pnl == null ? "—" : signed(x.pnl)}</td><td>${lead(x.first_fill_lead_s)}</td></tr>`));', SCRIPT)   # 看场次

    @unittest.skipUnless(NODE, "node not installed")
    def test_a_lead_after_the_start_reads_kaichanghou(self):
        got = run_node(js_function("secs") + "\n" + js_function("lead") + r"""
console.log(JSON.stringify([lead(-3), lead(-5.4, true), lead(59, true), lead(80), lead(null), lead(undefined, true), lead(-0.4, true),
  lead(-4000), lead(3, true), lead(-61), lead(0)]));
""")
        self.assertEqual(got, ["开场后 3 秒", "开场后 5 秒", "开场前 59 秒", "1 分 20 秒", "—", "—", "开场前 0 秒",
                               "开场后 1.1 小时", "开场前 3 秒", "开场后 1 分 1 秒", "0 秒"])


CHART_SHIM = r"""
const made = [];
function fakeEl(tag) {
  const e = {tag, attrs: {}, children: [], hidden: false, style: {}, textContent: "", clientWidth: 600,
    setAttribute(k, v) { this.attrs[k] = v; }, appendChild(c) { this.children.push(c); return c; },
    replaceChildren(...c) { this.children = c; }, addEventListener() {}, classList: {toggle() {}}};
  made.push(e); return e;
}
const document = {createElementNS: (ns, tag) => fakeEl(tag), createElement: (tag) => fakeEl(tag), createTextNode: (t) => ({t})};
// the chip that lays the model over it, and its legend (12-17: one chart)
const els = {jChart: fakeEl("div"), jChartBox: fakeEl("section"), jChartMode: fakeEl("button"), jModelLegend: fakeEl("div")};
const $ = (id) => els[id];
const state = {journal: null, jModelOn: false};
"""
# what draws the curve by day (12-17: renderChart picks it, or the model's, and the crosshair is shared); the one-line
# helpers by their line (a function read to its closing brace ran on into the next ones, a const twice over)
CHART_LINES = ("function niceStep(", "function tickText(", "const usd = ", "const modelHas = ")
CHART_FUNCTIONS = ("chartDays", "renderChart", "crosshair", "drawDays", "drawModel")


class ChartTest(unittest.TestCase):
    @unittest.skipUnless(NODE, "node not installed")
    def test_the_curve_stops_at_the_newest_day_with_a_window_started(self):
        js = CHART_SHIM + "\n".join([js_line(x) for x in CHART_LINES] + [js_function(f) for f in CHART_FUNCTIONS]) + r"""
const day = (d, quoted, pnl, upcoming) => ({day: d, quoted, upcoming: upcoming || 0, pnl, volume: Math.abs(pnl) * 10});
function run(days) {
  made.length = 0; state.journal = {by_day: days}; els.jChartBox.hidden = false; renderChart();
  return {hidden: els.jChartBox.hidden, ticks: made.filter((e) => e.tag === "text" && e.attrs.y === 194).map((e) => e.textContent),
          end: (made.find((e) => e.attrs.class === "plabel") || {}).textContent || null};
}
const tomorrow = day("2026-12-18", 0, 0, 382);
console.log(JSON.stringify({
  ahead: run([tomorrow, day("2026-12-17", 100, -5, 20), day("2026-12-16", 200, 12)]),
  one: run([tomorrow, day("2026-12-17", 100, -5, 20)]),      // one day with windows started: no curve of one point
  none: run([tomorrow]),
  gap: run([day("2026-12-17", 100, -5), day("2026-12-16", 0, 0), day("2026-12-15", 50, 3)]),   // a past day of none stays
}));
"""
        got = run_node(js)
        self.assertEqual(got["ahead"], {"hidden": False, "ticks": ["12-16", "12-17"], "end": "+$7.00"})   # was: on to 12-18
        self.assertEqual((got["one"]["hidden"], got["none"]["hidden"]), (True, True))
        self.assertEqual((got["gap"]["ticks"], got["gap"]["end"]), (["12-15", "12-16", "12-17"], "-$2.00"))
        self.assertIn("const newest = days.findIndex((x) => x.quoted);", SCRIPT)   # the rule of the line over 每日汇总
        self.assertIn("const latest = d.by_day.find((x) => x.quoted) || d.by_day[0];", SCRIPT)


FILTER_SHIM = r"""
const fake = (extra) => Object.assign({hidden: false, innerHTML: "", value: "", dataset: {}, onclick: null}, extra || {});
function fakeSelect() {
  return {options: [], disabled: false, onchange: null, _v: "",
    replaceChildren() { this.options = []; this._v = ""; },
    appendChild(o) { this.options.push(o); if (this.options.length === 1) this._v = o.value; return o; },
    get value() { return this._v; }, set value(v) { this._v = this.options.some((o) => o.value === v) ? v : ""; }};
}
const els = {jRanges: fake(), jCustom: fake(), jUpdateRow: fake(), jUpdates: fakeSelect(), jDays: fake(), jCoins: fake(), jCoinsAll: fake(), jFrom: fake(), jTo: fake()};
const $ = (id) => els[id];
let chips = [];
const document = {createElement: () => ({value: "", textContent: ""}), querySelectorAll: (sel) => sel === "[data-jr]" ? chips : []};
const asked = [];
const loadJournal = (next) => asked.push(next);
const state = {jRange: "all", jFrom: "", jTo: "", jSince: "", jCoins: [], mSort: "time", jDay: "all", jPending: null, report: null, journal: null};
"""
INFO = {"range": "since", "label": "11-13 12:10 以来", "from": "2026-11-13T12:10:46", "to": "",
        "presets": {"today": {"from": "2026-11-13T00:00", "to": "2026-11-14T00:00"}, "7d": {"from": "2026-11-07T00:00", "to": "2026-11-14T00:00"}},
        "updates": [{"when": "11-13 12:10", "kind": "改参数", "text": "网页：每边份数", "from": "2026-11-13T12:10:51"},
                    {"when": "11-13 12:10", "kind": "改参数", "text": "网页：开场前几秒撤单", "from": "2026-11-13T12:10:46"},
                    {"when": "11-13 11:30", "kind": "版本更新", "text": "第二版", "from": "2026-11-13T11:30"}]}


class FilterTest(unittest.TestCase):
    """The dropdown picks the update chosen, and says a start that is none of them; 自定义 opens on both ends of it."""

    def setUp(self):
        self.js = FILTER_SHIM + "\n".join([BASICS, js_line("const RANGES = "), js_line("const DAYS = "), js_function("jFilter"),
                                            js_function("marketNames"), js_function("showCustom"), js_function("pickerTime"),
                                            js_function("renderFilters"), js_line("const GROUPS = "), js_line("const LENGTHS = "),
                                            js_line("const EXTRA_SHOWN = "), js_function("marketMeta"), js_function("renderCoins")]) + \
            "\nconst INFO = " + json.dumps(INFO, ensure_ascii=False) + ";\n"   # the market chips (12-17: renderCoins)

    @unittest.skipUnless(NODE, "node not installed")
    def test_the_update_chosen_and_a_start_none_of_them(self):
        got = run_node(self.js + r"""
const sel = els.jUpdates, out = {};
const look = () => ({value: sel.value, text: (sel.options.find((o) => o.value === sel.value) || {}).textContent, n: sel.options.length,
                     disabled: sel.disabled, row: els.jUpdateRow.hidden});
Object.assign(state, {jRange: "since", jSince: "2026-11-13T12:10:46"}); renderFilters(INFO); out.second = look();   // the 2nd of one minute
Object.assign(state, {jSince: "2026-11-13T12:10:51"}); renderFilters(INFO); out.first = look();
Object.assign(state, {jRange: "update"}); renderFilters(INFO); out.update = look();
Object.assign(state, {jRange: "7d"}); renderFilters(INFO); out.week = look();
Object.assign(state, {jRange: "since", jSince: "2026-11-02T09:09"}); renderFilters(INFO); out.older = look();
sel.onchange(); out.asked = asked.length;   // choosing it again: it is the filter already
renderFilters(Object.assign({}, INFO, {updates: []})); out.none = look();
console.log(JSON.stringify(out));
""")
        self.assertEqual((got["second"]["value"], got["second"]["text"]), ("1", "11-13 12:10 改参数：网页：开场前几秒撤单"))   # was: the first
        self.assertEqual((got["first"]["value"], got["update"]["value"], got["week"]["value"]), ("0", "0", ""))
        self.assertEqual(got["week"]["n"], 4)
        self.assertEqual(got["older"], {"value": "since", "text": "11-02 09:09 起", "n": 5, "disabled": False, "row": False})
        self.assertEqual(got["asked"], 0)
        self.assertEqual((got["none"]["value"], got["none"]["text"], got["none"]["disabled"], got["none"]["row"]), ("since", "11-02 09:09 起", False, False))

    @unittest.skipUnless(NODE, "node not installed")
    def test_custom_opens_on_both_ends_of_a_start_with_no_end(self):
        got = run_node(self.js + r"""
const out = {};
chips = RANGES.map(([k]) => ({dataset: {jr: k}, onclick: null}));
const custom = () => { chips = RANGES.map(([k]) => ({dataset: {jr: k}, onclick: null})); renderFilters(info); chips.find((c) => c.dataset.jr === "custom").onclick(); return [els.jFrom.value, els.jTo.value, els.jCustom.hidden]; };
let info = INFO;
Object.assign(state, {jRange: "since", jSince: INFO.from, jFrom: "2026-11-01T00:00", jTo: "2026-11-02T00:00"});
els.jFrom.value = "2026-11-01T00:00"; els.jTo.value = "2026-11-02T00:00";   // a custom range typed before: not what is shown
out.since = custom();
els.jFrom.value = "2026-11-13T15:00"; out.open = custom();                 // the picker open already: what is typed stays
els.jCustom.dataset.open = ""; info = Object.assign({}, INFO, {range: "update", from: "2026-11-13T11:30"}); Object.assign(state, {jRange: "update"});
out.update = custom();
els.jCustom.dataset.open = ""; els.jFrom.value = els.jTo.value = ""; Object.assign(state, {jRange: "7d", jFrom: "", jTo: ""});
info = Object.assign({}, INFO, {range: "7d", from: "2026-11-07T00:00", to: "2026-11-14T00:00"});
out.week = custom();                                                       // a span with an end: as it was
out.times = [pickerTime("2026-12-17T10:30:45"), pickerTime("2026-12-17T10:30"), pickerTime("2026-12-31T00:00", 1), pickerTime(undefined, 1), pickerTime("")];
console.log(JSON.stringify(out));
""")
        # from the minute after the start (the same windows), to the end of tomorrow (windows are quoted a day ahead)
        self.assertEqual(got["since"], ["2026-11-13T12:11", "2026-11-15T00:00", False])   # was: the end empty, 开始和结束都要选
        self.assertEqual(got["open"], ["2026-11-13T15:00", "2026-11-15T00:00", False])
        self.assertEqual(got["update"], ["2026-11-13T11:30", "2026-11-15T00:00", False])
        self.assertEqual(got["week"], ["2026-11-07T00:00", "2026-11-14T00:00", False])
        self.assertEqual(got["times"], ["2026-12-17T10:31", "2026-12-17T10:30", "2027-01-01T00:00", "", ""])


class ChangeLinkTest(unittest.TestCase):
    @unittest.skipUnless(NODE, "node not installed")
    def test_from_this_change_starts_where_the_server_starts_its_update(self):
        stats = {"quoted": 3, "fill_rate": 50.0, "both_rate": 10.0, "volume": 4.7, "pnl": 1.0, "avg_pnl": 0.3}
        changes = [{"when": "11-13 12:10", "via": "网页", "changes": [["PREOPEN_SHARES", "10", "20"]], "at": T0 + 6045.3, "end": T0 + 6050.1,
                    "count": 2, "scope": "", "before_hours": 1.0, "after_hours": 1.0, "before": stats, "after": stats},
                   {"when": "11-13 11:30", "via": "网页", "changes": [["PREOPEN_PRICE_CENTS", "48", "47"]], "at": T0 + 3600, "end": T0 + 3600,
                    "count": 1, "scope": "", "before_hours": 1.0, "after_hours": 1.0, "before": stats, "after": stats}]
        js = BASICS + "\n" + js_line("const CHANGES_SHOWN = ") + r"""
const box = {innerHTML: "", _b: null, querySelectorAll(sel) { return this._b = this._b || [...this.innerHTML.matchAll(/data-since="(\d+)"/g)].map((m) => ({dataset: {since: m[1]}, onclick: null})); }};
const els = {jChanges: box, jChangesHow: {hidden: true}, jCustom: {dataset: {open: "1"}}};
const $ = (id) => els[id];
const opened = new Set(), asked = [];
const loadJournal = (next) => asked.push(next);
""" + js_function("renderChanges") + "\nrenderChanges(" + json.dumps(changes, ensure_ascii=False) + r""", {});
box._b[0].onclick(); const open = els.jCustom.dataset.open; box._b[1].onclick();
console.log(JSON.stringify({asked, open}));
"""
        got = run_node(js)
        server = journal.span_from("update", "", "", T0 + 7200, [{"at": T0 + 6050.1, "kind": "改参数", "when": ""},
                                                                  {"at": T0 + 3600, "kind": "改参数", "when": ""}])[1]["updates"]
        self.assertEqual(got["asked"], [{"range": "since", "from": "2026-11-13T12:10:51"}, {"range": "since", "from": "2026-11-13T11:30"}])
        self.assertEqual([a["from"] for a in got["asked"]], [u["from"] for u in server])   # the dropdown's entry is picked by it
        self.assertEqual(got["open"], "")                                                  # the custom picker closed, as by a chip


def weekend_row(key, name, quoted=0, filled=0, upcoming=0, **extra):
    return {"key": key, "name": name, "quoted": quoted, "filled": filled, "upcoming": upcoming, "pnl": 0.0, "ev": 0.0, "diff": 0.0,
            "z": None, "one_win_rate": None, "one_breakeven": None, "fill_rate": None, "both_rate": None, "volume": 0.0,
            "avg_pnl": None, "roi": None, **extra}


class WeekendTest(unittest.TestCase):
    @unittest.skipUnless(NODE, "node not installed")
    def test_no_weekend_window_is_said_once(self):
        parts = [weekend_row(k, name) for k, name in journal.WEEKEND_PARTS]
        busy = [weekend_row(k, name, quoted=3 if i == 1 else 0, filled=1 if i == 1 else 0) for i, (k, name) in enumerate(journal.WEEKEND_PARTS)]
        ahead = [weekend_row(k, name, upcoming=5 if i == 0 else 0) for i, (k, name) in enumerate(journal.WEEKEND_PARTS)]
        each = [weekend_row("each:2026-11-14", "11-14～11-16", quoted=3, filled=1, ongoing=False, **{"from": "2026-11-14T00:00", "to": "2026-11-16T08:00"})]
        split = [weekend_row("weekday", "工作日", quoted=10, filled=5), weekend_row("weekend", "周末")]
        forms = {"zeros": {"split": split, "parts": parts, "each": []},          # the server's form today: four rows of zeros
                 "empty": {"split": split, "parts": [], "each": []},             # the form it may take
                 "weekend": {"split": split, "parts": busy, "each": each},
                 "ahead": {"split": split, "parts": ahead, "each": [dict(each[0], quoted=0, filled=0, upcoming=5, ongoing=True)]},
                 "nothing": {"split": [weekend_row("weekday", "工作日"), weekend_row("weekend", "周末")], "parts": parts, "each": []}}
        js = BASICS + r"""
const calls = {};
const table = (id, head, rows, empty) => { calls[id] = {rows: rows.length, empty}; };
const fake = (extra) => Object.assign({hidden: false, innerHTML: "", onclick: null}, extra || {});
const eachHead = fake(), eachBox = fake({previousElementSibling: eachHead});
const els = {jWeekendBox: fake(), jWeekendVerdict: fake(), jWeekendSplit: fake(), jWeekendParts: fake(), jWeekendEach: fake({parentElement: eachBox})};
const $ = (id) => els[id];
const how = () => {};
const state = {journal: null, jDay: "all"};
""" + js_function("renderWeekend") + "\nconst FORMS = " + json.dumps(forms, ensure_ascii=False) + r""";
const out = {};
for (const [k, W] of Object.entries(FORMS)) {
  for (const id in calls) delete calls[id];
  eachBox.hidden = eachHead.hidden = false;
  state.journal = {weekend: Object.assign({definition: "周末", verdict: "这段时间没有周末的成交"}, W)}; renderWeekend();
  out[k] = {box: els.jWeekendBox.hidden, parts: calls.jWeekendParts ? calls.jWeekendParts.rows : null,
            empty: calls.jWeekendParts ? calls.jWeekendParts.empty : null,
            each: eachBox.hidden || eachHead.hidden ? "hidden" : calls.jWeekendEach ? calls.jWeekendEach.rows : null};
}
console.log(JSON.stringify(out));
"""
        got = run_node(js)
        none = {"box": False, "parts": 0, "empty": "这段时间没有周末的场次", "each": "hidden"}
        self.assertEqual(got["zeros"], none)                                    # was: four rows of zeros, an empty table
        self.assertEqual(got["empty"], none)
        self.assertEqual(got["weekend"], {"box": False, "parts": 4, "empty": "这段时间没有周末的场次", "each": 1})
        self.assertEqual(got["ahead"], {"box": False, "parts": 4, "empty": "这段时间没有周末的场次", "each": 1})   # Friday: windows ahead
        self.assertEqual(got["nothing"]["box"], True)


LOAD_SHIM = r"""
const fake = (extra) => Object.assign({hidden: false, innerHTML: "", classList: {add() {}, remove() {}}}, extra || {});
let priceOpen = null;
const els = {jPriceDetail: fake({querySelector: () => priceOpen}), jBody: fake(), jProg: fake(), jWait: fake(), jNav: fake()};
const $ = (id) => els[id];
const document = {querySelectorAll: () => []};
const saved = {};
const store = {get: (k, d) => (k in saved ? saved[k] : d), set: (k, v) => { saved[k] = v; }};
const state = {jRange: "all", jFrom: "", jTo: "", jSince: "", jCoins: [], mSort: "time", jDay: "all", jPending: null, journal: null, report: null};
const paths = [], drawn = [], prices = [];
let answers = [];
const api = async (path) => { paths.push(path); return answers.shift(); };
const renderFilters = () => {}, renderTrio = () => {}, renderMSort = () => {}, jWaiting = () => {}, toast = () => {};
const renderJournal = () => drawn.push(state.jCoins.join(","));
const openPrice = (price, quiet) => prices.push([price, quiet]);
"""


class LoadTest(unittest.TestCase):
    def setUp(self):
        self.js = LOAD_SHIM + "\n".join([js_function("jFilter"), js_function("jWant"), js_function("jQuery"), js_line("let priceSeq = 0;"),
                                          js_line("let jLoading = null, jSeq = 0;"), js_function("loadJournal")]) + "\n"

    @unittest.skipUnless(NODE, "node not installed")
    def test_a_market_the_server_does_not_know_goes(self):
        got = run_node(self.js + r"""
(async () => {
  const markets = [{key: "btc", name: "BTC", on: true}, {key: "eth", name: "ETH", on: false}];
  answers = [{status: 200, data: {markets, n: 1}}, {status: 200, data: {markets, n: 2}}];
  state.jCoins = ["btc", "zzz"];
  await loadJournal();
  const one = {paths: paths.slice(), coins: state.jCoins, saved: saved.jCoins, drawn: drawn.slice(), shown: state.jShown, n: state.journal.n};
  answers = [{status: 200, data: {markets, n: 3}}];
  state.jAt = 0; await loadJournal();             // the minute's refresh: nothing more asked again
  console.log(JSON.stringify({one, again: paths.slice(one.paths.length), drawn}));
})();
""")
        self.assertEqual(got["one"]["paths"], ["/api/journal?range=all&coins=btc%2Czzz", "/api/journal?range=all&coins=btc"])
        self.assertEqual((got["one"]["coins"], got["one"]["saved"], got["one"]["shown"], got["one"]["n"]), (["btc"], "btc", "range=all&coins=btc", 2))
        self.assertEqual(got["one"]["drawn"], ["btc"])                          # what the server used, drawn once
        self.assertEqual(got["again"], ["/api/journal?range=all&coins=btc"])

    @unittest.skipUnless(NODE, "node not installed")
    def test_a_price_open_is_read_again_with_the_review(self):
        got = run_node(self.js + r"""
(async () => {
  const markets = [{key: "btc"}];
  answers = [{status: 200, data: {markets, n: 1}}, {status: 200, data: {markets, n: 2}}, {status: 200, data: {markets, n: 2}}, {status: 200, data: {markets, n: 4}}];
  await loadJournal();
  priceOpen = {dataset: {open: "47", mkt: ""}};
  state.jAt = 0; await loadJournal();                                     // changed: read again, quietly
  await loadJournal({}, false);                                           // the same answer: nothing drawn, nothing read
  state.pMkt = "eth"; els.jPriceDetail.innerHTML = "<h3>…</h3>"; await loadJournal({}, true);   // another market chosen since
  console.log(JSON.stringify({prices, cleared: els.jPriceDetail.innerHTML}));
})();
""")
        self.assertEqual(got["prices"], [["47", True]])
        self.assertEqual(got["cleared"], "")
        self.assertIn('box.innerHTML = `<h3 class="small" data-open="${esc(price)}" data-mkt="${esc(one)}">', SCRIPT)
        self.assertIn("if (!quiet) { box.innerHTML = '<p class=\"muted small\">读取中…</p>'; opened.delete(\"jPriceRows\"); }", SCRIPT)


class FilesAndChipsTest(unittest.TestCase):
    @unittest.skipUnless(NODE, "node not installed")
    def test_the_files_are_of_the_span_on_the_page(self):
        js = "const jQuery = () => 'range=all';\nconst state = {jShown: null, journal: null};\n" + js_block("const shownQuery = () => {") + r"""
const span = (range, from, to) => ({range, from, to});
const ask = (shown, S) => { state.jShown = shown; state.journal = S ? {span: S} : null; return Object.fromEntries(new URLSearchParams(shownQuery())); };
console.log(JSON.stringify({
  today: ask("range=today&coins=btc&day=weekend", span("today", "2026-12-17T00:00", "2026-12-18T00:00")),
  week: ask("range=7d", span("7d", "2026-12-11T00:00", "2026-12-18T00:00")),
  update: ask("range=update&sort=loss", span("update", "2026-12-17T09:00:51", "")),
  none: ask("range=update", span("update", "", "")),
  all: ask("range=all", span("all", "", "")),
  custom: ask("range=custom&from=2026-12-01T00%3A00&to=2026-12-02T00%3A00", span("custom", "2026-12-01T00:00", "2026-12-02T00:00")),
  first: ask(null, null),
}));
"""
        got = run_node(js)
        self.assertEqual(got["today"], {"range": "custom", "coins": "btc", "day": "weekend", "from": "2026-12-17T00:00", "to": "2026-12-18T00:00"})
        self.assertEqual(got["week"], {"range": "custom", "from": "2026-12-11T00:00", "to": "2026-12-18T00:00"})
        self.assertEqual(got["update"], {"range": "since", "sort": "loss", "from": "2026-12-17T09:00:51"})
        self.assertEqual((got["none"], got["all"], got["first"]), ({"range": "update"}, {"range": "all"}, {"range": "all"}))
        self.assertEqual(got["custom"], {"range": "custom", "from": "2026-12-01T00:00", "to": "2026-12-02T00:00"})
        self.assertIn('action: "send_export", query: Object.fromEntries(new URLSearchParams(shownQuery()))', SCRIPT)
        self.assertIn('const r = await api("/api/journal.xlsx?" + shownQuery(), {timeout: 60000});', SCRIPT)

    @unittest.skipUnless(NODE, "node not installed")
    def test_the_sort_chip_is_lit_when_clicked(self):
        js = "const els = {mSort: {innerHTML: ''}};\nconst $ = (id) => els[id];\nconst document = {querySelectorAll: () => []};\n" + \
             "const state = {jRange: 'all', jCoins: [], mSort: 'loss', jDay: 'all', jPending: null};\n" + \
             "\n".join([js_line("const MSORT = "), js_function("jFilter"), js_function("renderMSort")]) + r"""
const lit = () => (els.mSort.innerHTML.match(/class="chip on" aria-pressed="true" data-ms="(\w+)"/) || [])[1];
renderMSort(); const shown = lit();
state.jPending = {range: "all", coins: [], sort: "gain", day: "all"}; renderMSort();
console.log(JSON.stringify([shown, lit()]));
"""
        self.assertEqual(run_node(js), ["loss", "gain"])                        # was: loss until the answer came
        self.assertIn("renderFilters(state.journal && state.journal.span); renderTrio(state.journal && state.journal.totals); renderMSort();", SCRIPT)
        self.assertIn("if (!quiet) { renderFilters(d && d.span); renderTrio(d && d.totals); renderMSort(); }", SCRIPT)
        self.assertIn("get: () => ({gain: 1, loss: -1})[state.mSort] || 0", SCRIPT)   # the header's arrow: the rows shown

    def test_the_speed_tables_late_row_and_the_fills_links(self):
        self.assertIn("<tr><td>${twoLine(x.bucket)}</td><td>${x.quotes}</td>", SCRIPT)
        self.assertRegex(journal.SPEED_LATE, r"^开放 60 秒后（.+）$")             # its why under its name
        self.assertIn('<tr><td>${x.slug ? marketLink(x.slug, x.coin + " " + x.when) : esc(x.coin + " " + x.when)}</td><td>${x.level}</td>', SCRIPT)


if __name__ == "__main__":
    unittest.main()

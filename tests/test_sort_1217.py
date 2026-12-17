"""The P&L columns of 复盘 sort (12-17: "然后复盘里面的盈亏可以升降序"): a click on 盈亏 (已结算盈亏, 单场均, 收益率 …)
sorts the table by it, the most first, then the least first, then back as the rows came; a row without a figure goes
last either way, a total stays at its end; 按市场 sorts on the server over every window, as its chips do."""
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from preopen import journal, web

NODE = shutil.which("node")
SCRIPT = web.PAGE


def js_function(name):
    m = re.search(r"^(function " + name + r"\(.*?\n\})$", SCRIPT, re.M | re.S)
    assert m, name
    return m.group(1)


def js_line(start):
    m = re.search(r"^(" + re.escape(start) + r"[^\n]*)$", SCRIPT, re.M)
    assert m, start
    return m.group(1)


# a <template> enough for sortRows: a row's attributes and its cells' text (node has no DOM)
SHIM = r"""
const document = {createElement: () => {
  const tpl = {content: {firstElementChild: null}};
  Object.defineProperty(tpl, "innerHTML", {set(html) {
    const m = html.match(/^<tr([^>]*)>([\s\S]*)<\/tr>$/);
    if (!m) { tpl.content.firstElementChild = null; return; }
    const attrs = {}; for (const a of m[1].matchAll(/([\w-]+)="([^"]*)"/g)) attrs[a[1]] = a[2];
    const cells = [...m[2].matchAll(/<td[^>]*>([\s\S]*?)<\/td>/g)].map((c) => ({textContent: c[1].replace(/<[^>]*>/g, "")}));
    tpl.content.firstElementChild = {getAttribute: (k) => (k in attrs ? attrs[k] : null), children: cells};
  }});
  return tpl;
}};
"""


class SortPageTest(unittest.TestCase):
    def test_the_tables_sort_by_their_pnl_headers(self):
        for text in ("const list = !server && dir && col >= 0 && col < head.length ? sortRows(rows, col, dir) : rows;",
                     "head.map((h, i) => headCell(h, i, i === col ? dir : 0, id))",   # the table's own: SORT_ALSO
                     "(long && !open ? list.slice(0, cap).concat(list.slice(cap).filter(keptEnd)) : list)",   # sorted, the first rows (and a total)
                     "next = now > 0 ? -1 : now < 0 ? 0 : 1",                   # ▼, then ▲, then as they came
                     "if (again) again.focus();"):                              # the keyboard stays on the header
            self.assertIn(text, SCRIPT)

    def test_by_market_sorts_on_the_server_as_its_chips_do(self):
        self.assertIn('set: (dir) => loadJournal({sort: dir > 0 ? "gain" : dir < 0 ? "loss" : "time"})', SCRIPT)
        self.assertIn("get: () => ({gain: 1, loss: -1})[state.mSort] || 0", SCRIPT)
        chips = dict(re.findall(r'\["(\w+)", "([^"]+)"\]', js_line("const MSORT = ")))
        self.assertEqual(chips, {"time": "按时间", "loss": "亏最多", "gain": "赚最多"})
        rows = [{"pnl": 3.0, "start": 1, "coin": "btc"}, {"pnl": -7.0, "start": 2, "coin": "btc"},
                {"pnl": None, "start": 3, "coin": "btc"}, {"pnl": 9.0, "start": 4, "coin": "eth"}]
        self.assertEqual([m["pnl"] for m in journal.sort_markets(rows, "gain")], [9.0, 3.0, -7.0, None])   # ▼
        self.assertEqual([m["pnl"] for m in journal.sort_markets(rows, "loss")], [-7.0, 3.0, 9.0, None])   # ▲

    def test_the_rows_kept_at_their_end_and_the_price_buttons(self):
        self.assertIn('<tr class="cur" data-keep="end"><td>合计</td>', SCRIPT)                    # 按市场's total (the model's, 12-17)
        self.assertIn('(A ? [`<tr data-keep="start"><td><b>实际发生的</b>', SCRIPT)               # the replay's actual
        # 看场次 bound on the table: a sort writes the rows again, and buttons bound one by one lost their clicks
        self.assertIn('$("jPrice").onclick = (ev) => { const b = ev.target.closest && ev.target.closest("[data-price]")', SCRIPT)
        self.assertNotIn('document.querySelectorAll("[data-price]")', SCRIPT)

    @unittest.skipUnless(NODE, "node not installed")
    def test_how_the_rows_sort(self):
        js = SHIM + "\n".join([js_line("const money = "), js_line("const signed = "), js_line("const pct = "),
                               js_line("const SORTABLE = "), js_line("const headText = "), js_function("cellNumber"),
                               js_function("sortRows"), js_function("headCell")]) + r"""
const row = (name, pnl, roi, keep) => `<tr${keep ? ` data-keep="${keep}"` : ""}><td>${name}</td><td>${signed(pnl)}</td><td>${pct(roi)}</td></tr>`;
const rows = [row("12-15", 5, 10), row("12-16", -12.5, -3), row("12-17", null, null), row("12-14", 5, 2),
              row("合计", -2.5, null, "end"), row("实际", 100, null, "start"), row("12-13", 0.4, 1.5)];
const names = (list) => list.map((h) => h.match(/<td>([^<]*)<\/td>/)[1]);
const cell = (text) => cellNumber({textContent: text});
console.log(JSON.stringify({
  most: names(sortRows(rows, 1, 1)), least: names(sortRows(rows, 1, -1)), roi: names(sortRows(rows, 2, 1)),
  numbers: ["+$12.34", "-$5.00", "12.3%", "—", "$1,234.50", "待结算", "\u2212$3.00", ""].map(cell),
  heads: [headCell("盈亏", 1, 0), headCell("成交额", 2, 0), headCell("已结算盈亏", 0, -1), headCell("单场均", 3, 1),
          headCell("收益率", 4, 0), headCell("累计实际", 1, 0), headCell("比" + "<b>x</b>", 2, 0),
          headCell("成交额", 5, 0, "jCoin"), headCell("成交份数", 6, 0, "jCoin"), headCell("成交额", 3, 0, "jMarket")],
}));
"""
        path = Path(tempfile.mkdtemp()) / "sort.js"
        path.write_text(js, encoding="utf-8")
        got = json.loads(subprocess.run([NODE, str(path)], capture_output=True, text=True, check=True, timeout=30).stdout)
        # the actual result first and the total last whatever the order; a tie as it came; no figure last either way
        self.assertEqual(got["most"], ["实际", "12-15", "12-14", "12-13", "12-16", "12-17", "合计"])
        self.assertEqual(got["least"], ["实际", "12-16", "12-13", "12-15", "12-14", "12-17", "合计"])
        self.assertEqual(got["roi"], ["实际", "12-15", "12-14", "12-13", "12-16", "12-17", "合计"])
        self.assertEqual(got["numbers"], [12.34, -5, 12.3, None, 1234.5, None, -3, None])
        h = got["heads"]
        self.assertIn('aria-sort="none"><button type="button" class="thsort" data-sort="1"', h[0])
        self.assertIn(">↕</span>", h[0])
        self.assertEqual(h[1], "<th>成交额</th>")                                     # only the P&L columns
        self.assertIn('aria-sort="ascending"', h[2])
        self.assertIn(">▲</span>", h[2])
        self.assertIn('aria-sort="descending"', h[3])
        self.assertIn(">▼</span>", h[3])
        self.assertIn('data-sort="4"', h[4])
        self.assertEqual((h[5], h[6]), ("<th>累计实际</th>", "<th>比<b>x</b></th>"))   # a running total does not sort
        self.assertIn('data-sort="5"', h[7])                                    # 按市场's volume sorts (12-17)
        self.assertIn('data-sort="6"', h[8])
        self.assertEqual(h[9], "<th>成交额</th>")                                     # ...no other table's


if __name__ == "__main__":
    unittest.main()

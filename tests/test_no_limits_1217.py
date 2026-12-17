"""Live with none of the three risk limits set (12-17, item F of the architecture review's proposal).

The review said a live bot with 挂单合计上限, 持仓最坏亏损上限 and 日亏损上限 all at 0 (the default: 不限) does not stop on
its own when the market turns or it is filled on one side again and again. That is the operator's choice, so nothing is
forced: the report says so (`no_limits`), and the overview's health strip shows a low-key chip (info: the calm line
stays) that opens to what it means, a 去设置 to the 资金与风控 section and a 不再提醒 kept in this browser until a limit
is set (taken off again later: said again).
"""

import unittest

from helpers import make_engine, settings
from test_safety_1217b import NODE, js, run_node


class ReportTest(unittest.TestCase):
    def report(self, live: bool, **env) -> dict:
        e, *_ = make_engine(settings(**env))
        e.x.live = live
        return e.report()

    def test_live_with_no_limit_is_said(self):
        self.assertTrue(self.report(True)["no_limits"])

    def test_any_one_limit_set_is_enough(self):
        for name in ("PREOPEN_MAX_OPEN_USD", "PREOPEN_MAX_EXPOSURE_USD", "PREOPEN_MAX_DAILY_LOSS_USD"):
            with self.subTest(name):
                self.assertFalse(self.report(True, **{name: "50"})["no_limits"])

    def test_paper_is_not_reminded(self):
        self.assertFalse(self.report(False)["no_limits"])


@unittest.skipUnless(NODE, "node is not installed (the image has none)")
class PageTest(unittest.TestCase):
    def test_the_chip_its_buttons_and_dismissal(self):
        script = "\n".join([
            js(r"\nconst esc = .*?;\n"), js(r"\nconst money = .*?;\n"), js(r"\nfunction secs\(v\) \{.*?\n\}\n"),
            js(r"\nconst NO_LIMITS_KEY = .*?;\n"), js(r"\nfunction healthItems\(d\) \{.*?\n\}\n"),
            js(r"\nlet healthHtml = \"\", healthMoreHtml = \"\";\nfunction renderHealth\(d\) \{.*?\n\}\n"),
            """
const kept = {}, store = {get: (k, d) => k in kept ? kept[k] : d, set: (k, v) => { kept[k] = v; }};
const els = {health: {innerHTML: ""}, healthMore: {hidden: true, innerHTML: ""}}, $ = (id) => els[id], state = {healthOpen: ""};
const fine = {blocked: "", hold: "", paused: false, risk: "", cooldown: "", refused: "", refused_hour: 0, v2: "", twins: 0,
  unknown: 0, balance_stale: false, snapshot_stale: false, feed_down: null, rate: {limited_hour: 0}, budget_note: "",
  funds_shared: false, shared_room: null, order_limit: null, feed: "", limits: {exposure: 0, daily_loss: 0}, settings: {max_open: 0}};
const bare = Object.assign({}, fine, {no_limits: true});
const keys = (d) => healthItems(d).map((x) => x.key + ":" + x.sev);
const out = {};
out.paper = keys(fine);
renderHealth(bare); out.strip = els.health.innerHTML;
state.healthOpen = "limits"; renderHealth(bare);
out.more = {html: els.healthMore.innerHTML, hidden: els.healthMore.hidden};
const first = els.healthMore.innerHTML; renderHealth(bare); out.same = els.healthMore.innerHTML === first;
kept[NO_LIMITS_KEY] = "1";                                   // 不再提醒
out.hidden = keys(bare);
renderHealth(Object.assign({}, fine, {limits: {exposure: 0, daily_loss: 50}}));   // a limit set: the dismissal is spent
out.cleared = kept[NO_LIMITS_KEY];
out.again = keys(bare);                                      // taken off again later: said again
console.log(JSON.stringify(out));
"""])
        out = run_node(script)
        self.assertEqual(out["paper"], [])
        self.assertIn("✅ 一切正常", out["strip"])                  # a reminder, not a fault: the calm line stays
        self.assertIn("🛡 没设风控上限", out["strip"])
        html = out["more"]["html"]
        self.assertFalse(out["more"]["hidden"])
        for words in ("挂单合计上限", "持仓最坏亏损上限", "日亏损上限", "资金与风控"):
            self.assertIn(words, html)
        self.assertIn('data-hact="limits-go">去设置</button>', html)
        self.assertIn('data-hact="limits-hide">不再提醒</button>', html)
        self.assertTrue(out["same"])                                 # not drawn again: a tap on a button is not lost
        self.assertEqual(out["hidden"], [])
        self.assertEqual(out["cleared"], "")
        self.assertEqual(out["again"], ["limits:info"])

    def test_the_buttons_are_wired(self):
        page = js(r"\n\$\(\"healthMore\"\)\.onclick = .*?\n\};\n")
        self.assertIn('store.set(NO_LIMITS_KEY, "1")', page)
        self.assertIn('state.jumpSec = "money"; go("settings", true)', page)
        self.assertIn('const target = $("sec-" + state.jumpSec); state.jumpSec = "";', js(r"\nfunction renderSettings\(\) \{.*?\n\}\n"))


if __name__ == "__main__":
    unittest.main()

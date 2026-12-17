"""12-17 review of the console (8959dcf): three small things of the settings and overview tabs.

1. UI-1: a redraw put back what was typed in an <input> whatever had happened to the value since: after its own save,
   normalized (46x20,45x20,44x20 saved as 46-44x20), or a preset tapped, the old text came back over the saved value
   and the field stayed "typed" for good (the refresh held off). What was typed now stays only while the value it was
   typed over stands, as the ladder's textarea already did; and a market's fields typed in are no longer dropped when
   another market is chosen (they wait, and come back with their market, its chip marked ✎).
2. Once the exchange is seen to check the account's open orders together (learn_funds), the overview's 余额 card and
   每边 line, the status and the check still said 同一笔余额每场都能用: they say all the orders share the balance then,
   and the room left.
3. A ladder typed on 价格和份数 or a market's card that costs more a window than the balance said nothing of it."""
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path

from helpers import make_engine, settings

from preopen import engine as eng
from preopen import web

NODE = shutil.which("node")
PAGE = web.PAGE


def js_function(name):
    m = re.search(r"^(function " + name + r"\(.*?\n\})$", PAGE, re.M | re.S)
    assert m, name
    return m.group(1)


def js_line(start):
    m = re.search(r"^(" + re.escape(start) + r"[^\n]*)$", PAGE, re.M)
    assert m, start
    return m.group(1)


def run_node(js):
    path = Path(tempfile.mkdtemp()) / "t.js"
    path.write_text(js, encoding="utf-8")
    return json.loads(subprocess.run([NODE, str(path)], capture_output=True, text=True, check=True, timeout=30).stdout)


def share(e):
    """The funds as learn_funds leaves them once the exchange counted the account's orders."""
    now = e.now()
    e.funds = {"since": now, "until": now + eng.FUNDS_SHARED_S, "said": now}


class SharedFundsTextTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_overview_status_and_check_say_the_orders_share_the_balance(self):
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"), balance="100")
        await e.account_once()
        r = e.report()
        self.assertFalse(r["funds_shared"])
        self.assertIsNone(r["shared_room"])                               # (inf is no JSON)
        json.dumps(r, allow_nan=False)
        share(e)
        r = e.report()
        self.assertTrue(r["funds_shared"])
        self.assertEqual(r["shared_room"], float(e.balance - e.reserved() - e.unmanaged_usd()))
        json.dumps(r, allow_nan=False)
        status, check = e.status_text(), e.check_text()
        self.assertIn("（交易所按整个账户核对余额：所有挂单合计不超过余额，开场最近的先挂）", status)
        self.assertNotIn("同一笔余额每场都能用", status)                    # was: said under the shared note
        self.assertIn("，所有挂单合计不超过余额；还能再挂 $100.00", check)
        self.assertNotIn("同一笔余额每场都能用", check)
        self.assertIn("ℹ️ 资金：交易所按整个账户核对余额", check)             # the note of it, as before

    async def test_no_room_left_is_said_as_that(self):
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"), balance="100")
        await e.account_once()
        share(e)
        e.balance = D("20")                                               # enough for a window, all taken by the orders
        e.reserved = lambda: D("40")
        self.assertIn("挂单已占满余额，开场最近的先挂，其余等前面的场次撤单", e.check_text())
        self.assertLess(e.report()["shared_room"], 0)

    def test_the_page_says_it_too(self):
        self.assertIn("d.funds_shared ? `每场占用 ${perWindow(d)}，交易所按整个账户核对：所有挂单合计不超过余额`", PAGE)
        self.assertIn("`<br>还能再挂 ${money(d.shared_room)}`", PAGE)
        self.assertIn("（每场占用 ${money(d.window_usd)}；交易所按整个账户核对余额：所有挂单合计不超过余额，开场最近的先挂）", PAGE)
        self.assertIn("每场占用 ${perWindow(d)}，同一笔余额每场都能用", PAGE)      # not shared: as before


class DraftsTest(unittest.TestCase):
    def test_a_draft_stays_only_over_the_value_it_was_typed_over(self):
        self.assertIn("const drafts = {};", PAGE)
        self.assertIn("if (el.id && el.value !== el.defaultValue) drafts[el.id] = [el.value, el.defaultValue]; else delete drafts[el.id];", PAGE)
        self.assertIn("if (el.defaultValue === over) el.value = v; else delete drafts[id];", PAGE)
        self.assertNotIn("over === null", PAGE)                            # was: an <input>'s draft put back whatever

    @unittest.skipUnless(NODE, "node not installed")
    def test_drafts_across_a_save_and_a_market_switch(self):
        capture = re.search(r'\n(  for \(const el of document\.querySelectorAll\("#settingsBody input, #settingsBody textarea"\)\) \{\n.*?\n  \}\n)', PAGE, re.S)
        # (12-17b: the market chips are looked for in the settings tab only: 复盘 has a [data-mkt] of its own)
        restore = re.search(r"\n(  for \(const \[id, \[v, over\]\] of Object\.entries\(drafts\)\) \{\n.*?\n  \}\n  for \(const el of document\.querySelectorAll\(\"#settingsBody \[data-mkt\]\"\)\) \{.*?\n  \}\n)", PAGE, re.S)
        self.assertIsNotNone(capture)
        self.assertIsNotNone(restore)
        js = js_line("const drafts = ") + r"""
let dom = [];
const field = (id, value, defaultValue) => ({id, value, defaultValue});
const chip = (mkt) => ({dataset: {mkt}, textContent: mkt.toUpperCase(), title: ""});
const document = {querySelectorAll: (q) => q.includes("data-mkt") ? dom.filter((x) => x.dataset) : dom.filter((x) => !x.dataset)};
const $ = (id) => dom.find((x) => x.id === id) || null;
function capture() {
""" + capture.group(1) + "}\nfunction restore() {\n" + restore.group(1) + r"""}
const out = {};
// typed: the global deep levels (to be saved, normalized) and BTC's ladder (not saved)
dom = [field("in-PREOPEN_LEVELS", "46x20,45x20,44x20", "48x20"), field("mlad-btc", "46x15,45x15", "47-40x20"), chip("btc"), chip("eth")];
capture();
// saved as 46-44x20, and ETH chosen: BTC's field is not drawn
dom = [field("in-PREOPEN_LEVELS", "46-44x20", "46-44x20"), field("mlad-eth", "48x20", "48x20"), chip("btc"), chip("eth")];
restore();
out.saved = $("in-PREOPEN_LEVELS").value;
out.kept = Object.keys(drafts);
out.chips = dom.filter((x) => x.dataset).map((x) => x.textContent);
// BTC chosen again
capture();
dom = [field("in-PREOPEN_LEVELS", "46-44x20", "46-44x20"), field("mlad-btc", "47-40x20", "47-40x20"), chip("btc"), chip("eth")];
restore();
out.back = $("mlad-btc").value;
// BTC's levels changed meanwhile (saved from Telegram, another tab): its draft goes
capture();
dom = [field("mlad-eth", "48x20", "48x20"), chip("btc"), chip("eth")];
restore();
capture();
dom = [field("mlad-btc", "45-40x20", "45-40x20"), chip("btc"), chip("eth")];
restore();
out.stale = $("mlad-btc").value;
out.left = Object.keys(drafts);
console.log(JSON.stringify(out));
"""
        got = run_node(js)
        self.assertEqual(got["saved"], "46-44x20")                        # was: the old text back over the saved value
        self.assertEqual(got["kept"], ["mlad-btc"])
        self.assertEqual(got["chips"], ["BTC ✎", "ETH"])
        self.assertEqual(got["back"], "46x15,45x15")                      # was: dropped once ETH was chosen
        self.assertEqual(got["stale"], "45-40x20")
        self.assertEqual(got["left"], [])


class LadderFundsTest(unittest.TestCase):
    def test_the_preview_adds_the_funds(self):
        self.assertIn("ladderFunds(usd) + (r.notes.length ?", PAGE)

    @unittest.skipUnless(NODE, "node not installed")
    def test_what_the_preview_says_of_the_balance(self):
        js = "\n".join([js_line("const money = "), "const state = {report: null};", js_function("ladderFunds")]) + r"""
const out = [];
out.push(ladderFunds(460));                                           // no balance read yet
state.report = {balance: 120, funds_shared: false};
out.push(ladderFunds(460));                                           // short of one window
out.push(ladderFunds(98));                                            // fits: nothing to say
state.report = {balance: 120, funds_shared: true};
out.push(ladderFunds(39.2));                                          // shared: about how many windows
out.push(ladderFunds(0));
console.log(JSON.stringify(out));
"""
        got = run_node(js)
        self.assertEqual(got[0], "")
        self.assertIn("⚠️ 余额 $120.00 不够挂满一场（要 $460.00）：每场放得下几档挂几档，深档等余额够了再挂", got[1])
        self.assertEqual(got[2], "")
        self.assertIn("交易所按整个账户核对余额：余额 $120.00 约够挂满 3 场，开场最近的先挂", got[3])
        self.assertEqual(got[4], "")


class LoginFieldTest(unittest.TestCase):
    def test_the_key_typed_is_not_kept_once_in(self):
        """Signed in, the WEB_KEY typed stayed in the hidden password field for as long as the tab was open."""
        self.assertIn('if (r.status === 200) { $("key").value = ""; $("login").hidden = true;', PAGE)


class CancelCardTest(unittest.TestCase):
    def test_a_cancel_confirmed_after_the_start_reads_so(self):
        self.assertIn('(d.lags.cancel < 0 ? "开场后 " + -d.lags.cancel : "开场前 " + d.lags.cancel) + " 秒"', PAGE)


class PhoneFieldTest(unittest.TestCase):
    def test_the_ladder_field_takes_the_width_on_a_phone(self):
        self.assertIn("@media (max-width:640px) { .mladder .custom { flex-wrap:wrap; } .mladder textarea { flex:1 1 100%; }", PAGE)


if __name__ == "__main__":
    unittest.main()

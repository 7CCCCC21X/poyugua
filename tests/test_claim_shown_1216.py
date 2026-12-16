"""领取 on the overview (12-16, "自动领取多久一次，官方自带的", then "改"): Polymarket claims the winnings of most wallets
by itself about 40 seconds after a window ends (public wallets, 12-16: 36-48 s, 42 s the median), yet a win this bot
leaves to it (no Relayer key, or its claims turned off) read 需手动领取 in the 有成交的场次 table, with the note that the
bot cannot claim, for the 15-25 minutes until the account reads marked it claimed. It reads 等自动领取 now, until it is
late: still claimable at a read 15 minutes after it settled, or no read of the account since it could show."""
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path

from helpers import T0
from test_claims import WHY, live_engine, win

from preopen import engine as eng
from preopen import web

NODE = shutil.which("node")


def row(e, q):
    (r,) = [f for f in e.report()["fills"] if f["start"] == q["start"]]
    return r


class ClaimShownTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_win_polymarket_claims_waits_and_is_then_claimed(self):
        now = T0 + 5 * 86400
        e, clock, pub, x = live_engine(now, claims={})                  # claimed by Polymarket: not on the account
        q = win("btc", now - 400, "0xAAA", now - 60)                    # settled a minute ago
        e.save(q)
        r = row(e, q)
        self.assertEqual((r["claim"], r["claim_note"]), ("wait", eng.CLAIM_WAIT_NOTE))
        self.assertEqual((r["redeem"], r["redeem_error"]), ("manual", WHY))            # the record's own, as it was
        self.assertIn("40 秒", eng.CLAIM_WAIT_NOTE)
        clock.advance(360)
        self.assertTrue(await e.read_claims())                          # 7 min on: not held, not yet marked claimed
        self.assertEqual(e.ledger.rows[q["key"]]["redeem"], "manual")
        self.assertEqual(row(e, q)["claim"], "wait")
        clock.advance(eng.CLAIMS_EVERY_S)                               # 17 min on, past CLAIM_LATE_S: still waiting
        self.assertEqual(row(e, q)["claim"], "wait")                   # (the last read did not hold it)
        self.assertTrue(await e.read_claims())                          # the second read: claimed
        r = row(e, q)
        self.assertEqual((r["claim"], r["claim_note"]), ("done", ""))
        self.assertEqual(e.ledger.rows[q["key"]]["redeem_tx"], eng.CLAIMED_ELSEWHERE)

    async def test_a_win_still_held_fifteen_minutes_on_is_to_be_claimed_by_hand(self):
        now = T0 + 5 * 86400
        e, clock, pub, x = live_engine(now, claims={"0xaaa": D("10")})
        q = win("btc", now - 400, "0xAAA", now - 60)
        e.save(q)
        clock.advance(360)
        self.assertTrue(await e.read_claims())                          # 7 min on, held: Polymarket may yet claim it
        self.assertEqual(row(e, q)["claim"], "wait")
        clock.advance(eng.CLAIM_LATE_S - 360)                           # 16 min on, that read the last: late
        r = row(e, q)
        self.assertEqual(r["claim"], "manual")
        self.assertTrue(r["claim_note"].startswith("结算 15 分钟后账户里还能领，没被自动领取：到 Polymarket 网页上领。"), r["claim_note"])
        self.assertTrue(r["claim_note"].endswith(WHY))
        self.assertEqual([p["key"] for p in e.late_claims()], [q["key"]])   # what the alert says, the same win

    async def test_without_a_read_of_the_account_it_is_said_by_hand_when_late(self):
        now = T0 + 5 * 86400
        e, clock, pub, x = live_engine(now, error=RuntimeError("data api down"))
        q = win("btc", now - 400, "0xAAA", now - 60)
        e.save(q)
        self.assertEqual(row(e, q)["claim"], "wait")
        clock.advance(eng.CLAIM_LATE_S)
        self.assertFalse(await e.read_claims())
        r = row(e, q)
        self.assertEqual(r["claim"], "manual")
        self.assertTrue(r["claim_note"].startswith("结算后一直没读到账户里能领多少"), r["claim_note"])
        # a read too soon after it settled to show it (CLAIM_SEEN_S) tells nothing of it either
        e2, clock2, _, _ = live_engine(now, claims={})
        q2 = win("eth", now - 400, "0xBBB", now - 60)
        e2.save(q2)
        self.assertTrue(await e2.read_claims())
        clock2.advance(eng.CLAIM_LATE_S)
        self.assertEqual(row(e2, q2)["claim"], "manual")

    async def test_claims_turned_off_wait_too_and_the_other_states_are_as_they_are(self):
        now = T0 + 5 * 86400
        e, clock, pub, x = live_engine(now, claims={"0xccc": D("10")})
        off = win("btc", now - 4000, "0xccc", now - 1200, redeem_error="")             # PREOPEN_AUTO_REDEEM=off
        fresh = win("sol", now - 400, "0xddd", now - 60, redeem_error="")
        others = [win(c, now - 3000 - 300 * i, f"0x{i}", now - 1200, redeem=r, redeem_error=err)
                  for i, (c, r, err) in enumerate((("eth", "pending", ""), ("xrp", "retry", "relayer 502"),
                                                     ("doge", "failed", "relayer 502"), ("hype", "done", ""), ("bnb", "none", "")))]
        foreign = win("btc", now - 5000, "0xeee", now - 60, foreign=True)
        e.save(off, fresh, *others, foreign)
        clock.advance(eng.CLAIM_SEEN_S)
        self.assertTrue(await e.read_claims())
        self.assertEqual((row(e, fresh)["claim"], row(e, fresh)["claim_note"]), ("wait", eng.CLAIM_WAIT_NOTE))
        r = row(e, off)
        self.assertEqual((r["claim"], r["claim_note"]), ("manual", "结算 15 分钟后账户里还能领，没被自动领取：到 Polymarket 网页上领"))
        for q in others:
            r = row(e, q)
            self.assertEqual((r["claim"], r["claim_note"]), (q["redeem"], q["redeem_error"]), q["coin"])
        self.assertEqual(e.claim_shown(foreign, clock.t), ("manual", WHY))          # another account's: not in the table
        x.live = False                                                  # paper: as it was
        self.assertEqual(row(e, fresh)["claim"], "manual")

    async def test_the_check_says_forty_seconds(self):
        now = T0 + 5 * 86400
        e, clock, pub, x = live_engine(now, claims={})
        await e.claims_pass()
        self.assertIn("赢的由 Polymarket 自动领取（结束后约 40 秒到账）", e.check_text())


SCRIPT = web.PAGE


class ClaimCellScriptTest(unittest.TestCase):
    def test_the_page_shows_the_servers_claim(self):
        for text in ('wait:"等自动领取"', "function claimCell(q)", "claimCell(q)", "q.claim ?? q.redeem"):
            self.assertIn(text, SCRIPT)

    @unittest.skipUnless(NODE, "node not installed")
    def test_the_cell_in_node(self):
        esc = re.search(r"^(const esc = [^\n]*)$", SCRIPT, re.M).group(1)
        redeem = re.search(r"^(const REDEEM = [^\n]*)$", SCRIPT, re.M).group(1)
        cell = re.search(r"^(function claimCell\(q\) \{\n.*?\n\})$", SCRIPT, re.M | re.S).group(1)
        rows = [{"claim": "wait", "claim_note": eng.CLAIM_WAIT_NOTE, "redeem": "manual", "redeem_error": WHY},
                {"claim": "manual", "claim_note": "x" * 70, "redeem": "manual"},
                {"redeem": "done", "redeem_error": ""},                          # an older server's row: no claim
                {"claim": "pending", "claim_note": "<b>", "redeem": "pending"}]
        js = "\n".join([esc, redeem, cell]) + f"\nconsole.log(JSON.stringify({json.dumps(rows, ensure_ascii=False)}.map(claimCell)));\n"
        path = Path(tempfile.mkdtemp()) / "cell.js"
        path.write_text(js, encoding="utf-8")
        got = json.loads(subprocess.run([NODE, str(path)], capture_output=True, text=True, check=True, timeout=30).stdout)
        self.assertEqual(got[0], f'<td title="{eng.CLAIM_WAIT_NOTE}">等自动领取<div class="muted small">{eng.CLAIM_WAIT_NOTE}</div></td>')
        self.assertEqual(got[1], f'<td title="{"x" * 70}">需手动领取<div class="muted small">{"x" * 60}…</div></td>')
        self.assertEqual(got[2], "<td title=\"\">已领取</td>")              # no note: nothing under it, no "…"
        self.assertEqual(got[3], '<td title="&lt;b&gt;">待领取<div class="muted small">&lt;b&gt;</div></td>')


if __name__ == "__main__":
    unittest.main()

"""领取 against the account (12-06, "这个数据不准 / 有开自动领取"): the day's record said 待领取 $35,766.95 though Polymarket
had claimed every win of the smart wallet by itself half a minute after its window ended. The bot, which cannot claim
without a Relayer key, kept each win as owed for ever. Now what is owed is the account's own (its resolved positions
still held, read with the cash), the wins claimed elsewhere are marked so, a win is said only when it stays unclaimed,
and today's wrong record is taken again once."""
import asyncio
import json
import types
import unittest
from decimal import Decimal as D

from helpers import T0, Clock, make_engine
from test_audit import settle_win
from test_exchange import live
from test_review_basis import rec

from preopen import engine as eng
from preopen import export, journal, ledger
from preopen.exchange import CLAIM_FLOOR
from preopen.ledger import Ledger

MIDNIGHT = journal.day_start(T0) + 86400   # 2026-11-14 00:00 Beijing
WHY = "没配 Relayer Key，领取不了：网页钱包（智能钱包）领取要走 Relayer。……或者先到网页上手动领取"


def position(cond: str, value: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(condition_id=cond, current_value=D(value), redeemable=True, status="REDEEMABLE")


class Positions:
    """client.list_positions: its pages (a page may be an exception), and what it was asked."""

    def __init__(self, *pages):
        self.pages, self.asked = pages, []

    def __call__(self, **kw):
        self.asked.append(kw)
        pages = self.pages

        async def gen():
            for page in pages:
                if isinstance(page, Exception):
                    raise page
                yield types.SimpleNamespace(items=page)
        return gen()


class ExchangeTest(unittest.IsolatedAsyncioTestCase):
    async def test_what_the_accounts_resolved_positions_still_held_pay(self):
        x, c = live()
        c.list_positions = Positions([position("0xAB", "10"), position("0xab", "5.5"), position("0xcd", "0")],
                                     [position("0xef", "2.25")])
        self.assertEqual(await x.claimable(), {"0xab": D("15.5"), "0xef": D("2.25")})   # by market; lost ones out
        self.assertEqual(c.list_positions.asked, [{"user": x.wallet, "status": "REDEEMABLE", "filter_type": "CASH",
                                                   "filter_amount": CLAIM_FLOOR, "include_archived": True, "page_size": 500}])
        c.list_positions = Positions([position("0xab", "1")], RuntimeError("page 2 failed"))
        with self.assertRaises(RuntimeError):                                             # a part read is no answer
            await x.claimable()


def live_engine(clock_at: float, claims=None, error=None, ledger=None, balance="47.74"):
    e, clock, pub, x = make_engine(clock=Clock(clock_at), ledger=ledger, balance=balance)
    x.live = True
    x.redeem_problem = lambda: WHY
    asked = []

    async def claimable():
        asked.append(clock.t)
        if error:
            raise error
        return dict(claims or {})
    x.claimable = claimable
    e.asked = asked   # type: ignore[attr-defined]
    return e, clock, pub, x


def win(coin, start, cond, settled_at, **extra):
    """A won record left for the website (no Relayer key), as settle_pass leaves it."""
    return rec(coin, start, 0, "up", {"up": [(100, 10)]}, condition_id=cond, settled_at=settled_at,
               **{"redeem": "manual", "redeem_error": WHY, **extra})


class ReconcileTest(unittest.IsolatedAsyncioTestCase):
    async def test_wins_claimed_elsewhere_are_marked_so_and_no_longer_owed(self):
        now = T0 + 5 * 86400
        e, clock, pub, x = live_engine(now, claims={"0xccc": D("10"), "0xeee": D("3"), "0x999": D("1.5")})
        e.save(win("btc", T0, "0xddd", T0 + 400), win("eth", T0, "0xeee", T0 + 400))     # two days old: archived
        self.assertEqual(e.ledger.archive_old(now), 2)
        self.assertEqual(e.ledger.unclaimed_count(), 2)
        claimed = win("btc", now - 3600, "0xAAA", now - 600)        # settled 10 min ago, not held: Polymarket claimed it
        fresh = win("eth", now - 600, "0xbbb", now - 60)            # settled a minute ago: the positions may lag
        late = win("sol", now - 1800, "0xccc", now - 1200)          # 20 min on, still held: not claimed by itself
        mine = win("xrp", now - 3600, "0xfff", now - 600, redeem="pending", redeem_error="")   # the bot's own claim
        other = win("doge", now - 3600, "0x777", now - 600, foreign=True)
        e.save(claimed, fresh, late, mine, other)
        self.assertTrue(await e.read_claims())
        status = {q["coin"]: e.ledger.rows[q["key"]]["redeem"] for q in (claimed, fresh, late, mine, other)}
        # one read that leaves a market out is not taken for its claim (audit 96203d7: an empty answer marked every
        # win owed as claimed): the next read, ten minutes on, that leaves it out again is
        self.assertEqual(status, {"btc": "manual", "eth": "manual", "sol": "manual", "xrp": "pending", "doge": "manual"})
        self.assertEqual(e.ledger.unclaimed_count(), 2)
        clock.advance(eng.CLAIMS_EVERY_S)
        self.assertTrue(await e.read_claims())
        status = {q["coin"]: e.ledger.rows[q["key"]]["redeem"] for q in (claimed, fresh, late, mine, other)}
        self.assertEqual(status, {"btc": "done", "eth": "manual", "sol": "manual", "xrp": "pending", "doge": "manual"})
        self.assertEqual(e.ledger.rows[claimed["key"]]["redeem_tx"], eng.CLAIMED_ELSEWHERE)
        self.assertEqual(e.ledger.unclaimed_count(), 1)                                  # 0xddd claimed, 0xeee held
        (gone,) = [q for q in e.ledger.archived() if q["condition_id"] == "0xddd"]
        self.assertEqual((gone["redeem"], gone["redeem_tx"]), ("done", eng.CLAIMED_ELSEWHERE))
        held = e.holdings()
        self.assertEqual((held["unclaimed"], held["unclaimed_basis"]), (14.5, "account"))  # the account's, whoever's
        said = [n for n in e.notes if "还没被自动领取" in n]
        self.assertEqual(len(said), 1)
        self.assertIn("账户里这几场能领 $10.00", said[0])
        self.assertIn("没配 Relayer Key", said[0])
        check = e.check_text()
        self.assertIn("⚠️ 领取：没配 Relayer Key，本程序不领；赢的由 Polymarket 自动领取", check)
        self.assertIn("账户里现在能领 $14.50（3 场", check)
        self.assertIn("其中 1 场结算 15 分钟后还没被领取", check)
        self.assertIn("更早的 1 场已归档、账户里还能领", check)
        clock.advance(eng.CLAIMS_EVERY_S)
        await e.claims_pass()                                                            # read again: said once
        self.assertEqual(len([n for n in e.notes if "还没被自动领取" in n]), 1)
        self.assertEqual(len(e.asked), 3)

    async def test_nothing_owed_reads_as_all_well(self):
        now = T0 + 5 * 86400
        e, clock, pub, x = live_engine(now, claims={})
        e.save(win("btc", now - 3600, "0xaaa", now - 600))
        await e.claims_pass()
        check = e.check_text()
        self.assertIn("✅ 领取：没配 Relayer Key，本程序不领", check)
        self.assertIn("账户里没有待领的", check)
        self.assertNotIn("Railway", check.split("✅ 领取")[1].split("\n")[0])          # nothing to set up for

    async def test_a_win_is_said_only_when_polymarket_did_not_claim_it(self):
        """Settled with no Relayer key: was said at once, every win (12-05 15:00); now only when still held later."""
        x0 = make_engine()[3]
        x0.live = True
        x0.redeem_problem = lambda: WHY
        e, clock, pub, x = make_engine(exchange=x0, clock=x0.clock)
        held: dict[str, D] = {}

        async def claimable():
            return dict(held)
        x.claimable = claimable
        q = await settle_win(e, clock, pub, x)
        q = e.ledger.rows[q["key"]]
        self.assertEqual((q["redeem"], q["redeem_error"]), ("manual", WHY))
        self.assertFalse([t for _, t in e.errors if "Relayer" in t])                    # not said at the settlement
        held[q["condition_id"].lower()] = D("10")                                         # Polymarket did not claim it
        clock.advance(eng.CLAIM_LATE_S)
        await e.claims_pass()
        self.assertEqual(len([t for _, t in e.errors if "还没被自动领取" in t]), 1)


class RecordTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_days_record_takes_the_accounts_claims_read_with_the_cash(self):
        now = MIDNIGHT + 2
        e, clock, pub, x = live_engine(now, claims={"0xccc": D("10")})
        e.save(win("btc", now - 7200, "0xaaa", now - 3600),                               # claimed by Polymarket: not owed
               rec("eth", now - 300, 0, None, {"up": [(100, 10)]}, phase="closed", condition_id="0xccc"),  # resolved
               rec("sol", now + 600, 0, None, {"up": [(100, 10)]}, phase="active", condition_id="0x555"))  # 10 × 47¢ waits
        await e.account_once()
        (b,) = e.balance_log
        self.assertEqual(len(e.asked), 1)                                                 # with the cash, at one moment
        self.assertEqual((b["cash"], b["unsettled"], b["unclaimed"], b["unclaimed_basis"]), (47.74, 4.7, 10.0, "account"))
        self.assertAlmostEqual(b["total"], 62.44)                     # eth counted once, by what it pays on the account
        note = [n for n in e.notes if n.startswith("📒")][-1]
        self.assertIn("待领取 $10.00，合计 $62.44", note)
        self.assertNotIn("没读到", note)

    async def test_a_failed_read_falls_back_to_the_records_and_says_so(self):
        e, clock, pub, x = live_engine(MIDNIGHT + 2, error=RuntimeError("data api down"))
        e.save(win("btc", MIDNIGHT - 7200, "0xaaa", MIDNIGHT - 3600))
        await e.account_once()
        (b,) = e.balance_log
        self.assertEqual((b["unclaimed"], b["unclaimed_basis"]), (10.0, "records"))
        self.assertIn("待领取 $10.00（账户持仓没读到，按本程序记录）", e.notes[-1])
        self.assertIn("账户里能领多少没读到（0 秒前：data api down）", e.check_text())
        self.assertIn("待领取是按本程序记录（账户持仓没读到）", e.check_text())
        self.assertEqual(e.ledger.rows[next(iter(e.ledger.rows))]["redeem"], "manual")   # nothing marked on no answer

    async def test_a_slow_read_is_given_up_and_the_records_stand(self):
        e, clock, pub, x = live_engine(MIDNIGHT + 2)

        async def never():
            await asyncio.Event().wait()
        x.claimable = never
        old, eng.CLAIMS_READ_S = eng.CLAIMS_READ_S, 0.01
        try:
            await e.account_once()
        finally:
            eng.CLAIMS_READ_S = old
        self.assertEqual(e.balance_log[-1]["unclaimed_basis"], "records")
        self.assertIn("TimeoutError", e.claims["error"])

    async def test_paper_never_reads_the_account(self):
        e, clock, pub, x = make_engine()

        async def claimable():
            raise AssertionError("read on paper")
        x.claimable = claimable
        await e.account_once()
        await e.claims_pass()
        self.assertEqual(e.balance_log[-1]["unclaimed_basis"], "paper")
        self.assertNotIn("待领取是", e.check_text())                                      # no note on paper

    async def test_todays_record_by_the_older_version_is_taken_again_once(self):
        """The 12-06 record: 现金 $47.74，待领取 $35766.95，合计 $35814.69; the one before counted the same way."""
        led = Ledger(":memory:")
        old = [{"day": "2026-11-13", "at": MIDNIGHT - 86400 + 3, "mode": "实盘", "cash": 168.68, "reserved": 0.0, "open_orders": 0,
                "unsettled": 0.0, "unclaimed": 35766.95, "total": 35935.63, "pnl_day_before": 0.0},
               {"day": "2026-11-14", "at": MIDNIGHT + 3, "mode": "实盘", "cash": 47.74, "reserved": 0.0, "open_orders": 0,
                "unsettled": 0.0, "unclaimed": 35766.95, "total": 35814.69, "pnl_day_before": -86.73}]
        led.put("balance_log", json.dumps(old))
        e, clock, pub, x = live_engine(MIDNIGHT + 3000, claims={}, ledger=led, balance="52.10")
        self.assertTrue(e.restate_due())
        await e.claims_pass()
        self.assertEqual(len(e.balance_log), 2)                                           # in its place, not beside it
        b = e.balance_log[-1]
        self.assertEqual((b["day"], b["cash"], b["unclaimed"], b["unclaimed_basis"], b["total"]),
                         ("2026-11-14", 52.1, 0.0, "account", 52.1))
        self.assertEqual(b["restated"], {"at": MIDNIGHT + 3, "cash": 47.74, "unsettled": 0.0, "unclaimed": 35766.95,
                                         "total": 35814.69})
        note = [n for n in e.notes if n.startswith("📒")][-1]
        self.assertTrue(note.startswith("📒 11-14 记账更正（"), note)
        self.assertIn("现金 $52.10", note)
        self.assertIn("比上次（11-13，不算待领取：那条的待领取多算了）-116.58", note)      # 52.10 against 168.68
        self.assertIn("00:00 那条的待领取 $35766.95 把已经被自动领取（或网页上领了）的奖金也算进去了，以这条为准", note)
        self.assertFalse(e.restate_due())
        clock.advance(eng.CLAIMS_EVERY_S)
        await e.claims_pass()
        self.assertEqual(len([n for n in e.notes if n.startswith("📒")]), 1)            # once
        rows = export.balance_table(e.balance_log, {}, None)
        self.assertEqual(rows[2][9], -116.58)                                             # was -35883.53
        self.assertIn("比上一次不算待领取", rows[2][12])
        self.assertIn("更正了 00:00 记的那条（待领取 $35766.95）", rows[2][12])
        self.assertTrue(rows[1][12].startswith("旧版"))
        self.assertEqual(rows[2][12].split("；")[0], "账户里实际能领的")

    def test_a_record_beside_an_older_versions_leaves_what_is_owed_out(self):
        old = {"day": "2026-11-13", "mode": "实盘", "total": 1000.0, "unclaimed": 900.0}
        paper = {"day": "2026-11-13", "mode": "模拟（不下真实单）", "total": 1000.0, "unclaimed": 900.0}
        for basis, apart in (("account", True), ("records", True), ("paper", False)):
            entry = {"day": "2026-11-14", "total": 150.0, "unclaimed": 20.0, "unclaimed_basis": basis}
            self.assertEqual(ledger.balance_change(old, entry), (30.0, True) if apart else (-850.0, False), basis)
        self.assertEqual(ledger.balance_change(paper, {"total": 150.0, "unclaimed": 20.0, "unclaimed_basis": "paper"}),
                         (-850.0, False))                                                # paper was never counted wrong
        new = {"total": 120.0, "unclaimed": 9.0, "unclaimed_basis": "account"}
        self.assertEqual(ledger.balance_change(new, {"total": 150.0, "unclaimed": 20.0, "unclaimed_basis": "records"}),
                         (30.0, False))                                                  # both of this version: as they are

    async def test_the_next_day_compares_like_with_like(self):
        led = Ledger(":memory:")
        led.put("balance_log", json.dumps([{"day": "2026-11-13", "at": MIDNIGHT - 86400 + 3, "mode": "实盘", "cash": 50.0,
                                             "unsettled": 0.0, "unclaimed": 9.0, "unclaimed_basis": "account", "total": 59.0}]))
        e, clock, pub, x = live_engine(MIDNIGHT + 2, claims={"0xab": D("1")}, ledger=led, balance="60")
        self.assertFalse(e.restate_due())                                                 # yesterday's: a new day instead
        await e.account_once()
        self.assertIn("比上次（11-13）+2.00", e.notes[-1])


if __name__ == "__main__":
    unittest.main()

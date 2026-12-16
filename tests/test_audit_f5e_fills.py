"""Audit f5e3843, the fills on NEX, the 50/50 result and today's P&L: each test fails on b29ed44, but those named
"still" (what stays as it was).

F01a  a fill whose trade the chain FAILED for now (NEX tries it again; it can still be CONFIRMED) counted as bought by
      read_final only: a ghost eaten whole read as one that never rested (dropped, its fill in no record); an order of
      unknown state eaten whole given up as never placed (its level quoted again, its fill out of the exposure), or read
      past its expiry as one that bought nothing.
F01b  a record holding none of the shares of a FAILED trade did not wait for it: settled at 0 for good.
F01c  the settlement's three reads of the trades spent in 20 s of a failing API (10 s apart), the window then settled
      without them, a fill they listed late dropped, nothing said.
2     a closed market at 0.5 / 0.5 with no resolution status (its last trades' prices) settled 50/50; "settled", UMA's
      last state, never taken for a result.
3     today's P&L on the overview and 📌 counted a window's settled levels while others waited; the review's cards count
      a window once all of it is settled."""
import json
import unittest
from decimal import Decimal as D

from helpers import T0, make_engine, settings, tick

from preopen import engine as eng
from preopen import journal
from preopen import markets as mk
from preopen.exchange import Row
from test_audit_96203d7_orders import ghosted


def quotes(e, slug=None):
    return sorted((q for q in e.ledger.rows.values() if slug is None or q["slug"] == slug),
                  key=lambda q: (q["start"], q["coin"], q["level"], q["attempt"]))


def nex(x):
    """NEX: an order read answers for open orders only; a FAILED trade is not in the fills (LiveExchange.trade_log keeps
    it apart), only in failed_of / failed_fills (x.failed_log: order id -> shares)."""
    real_order, real_fills = x.order, x.fills

    async def order(order_id):
        return await real_order(order_id) if order_id in x.book else None

    async def fills(condition_id):
        out = {oid: n - x.failed_log.get(oid, D(0)) for oid, n in (await real_fills(condition_id)).items()}
        return {oid: n for oid, n in out.items() if n > 0}
    x.order, x.fills = order, fills


def failed_fill(x, oid, shares):
    """A fill on the book whose trade the chain FAILED for now: bought, and not in the trade log."""
    x.fill(oid, D(shares))
    x.fill_log[oid].pop()
    if not x.fill_log[oid]:
        del x.fill_log[oid]
    x.failed_log[oid] = x.failed_log.get(oid, D(0)) + D(shares)


def confirmed(x, oid, at):
    """NEX tried the FAILED trade again, and it is CONFIRMED: in the trade log now."""
    x.fill_log.setdefault(oid, []).append((at, x.failed_log.pop(oid)))


def said(e, since=0):
    return [text for _, text in list(e.errors)[since:]]


def holding(e, oid):
    return [(q, side) for q in quotes(e) for side, o in q["orders"].items() if o.get("id") == oid]


class GhostFailedTest(unittest.IsolatedAsyncioTestCase):
    """F01a: a send judged refused that rested after all, its fill's trade FAILED for now."""

    async def test_one_eaten_whole_is_restored_with_its_fill(self):
        e, clock, pub, x = make_engine()
        nex(x)
        m, hu = await ghosted(e, pub, x)
        x.book[hu] = Row(hu, "tok-up", m["conditionId"], "BUY", D("0.49"), D("10"), D(0), "LIVE")
        failed_fill(x, hu, "10")
        clock.advance(6)
        await e.ghost_pass(clock.t)
        self.assertNotIn(hu, e.ghosts)
        found = holding(e, hu)
        self.assertEqual(len(found), 1)                    # was: none, the ghost dropped as one that never rested
        q, side = found[0]
        o = q["orders"][side]
        self.assertEqual((side, o["state"], D(o["filled"]), o["by_trades"]), ("up", "final", D(10), True))
        self.assertIn("FAILED", o["note"])
        self.assertEqual(e.exposure(), D("4.90"))
        self.assertTrue([t for t in said(e) if "成交 10 份，其中 10 份链上暂时失败（FAILED）" in t])

    async def test_one_cancelled_after_a_fill_is_restored_with_it(self):
        e, clock, pub, x = make_engine()
        nex(x)
        m, hu = await ghosted(e, pub, x)
        x.book[hu] = Row(hu, "tok-up", m["conditionId"], "BUY", D("0.49"), D("10"), D(0), "LIVE")
        failed_fill(x, hu, "3")                            # 3 of it bought, then it is cancelled by its hash
        clock.advance(6)
        await e.ghost_pass(clock.t)
        found = holding(e, hu)
        self.assertEqual(len(found), 1)                    # was: none, said "（没有成交）"
        q, side = found[0]
        self.assertEqual(D(q["orders"][side]["filled"]), D(3))
        self.assertFalse([t for t in said(e) if "没有成交" in t])


class UnknownFailedTest(unittest.IsolatedAsyncioTestCase):
    """F01a: a placement whose answer was lost (its id is its hash), eaten whole, its trade FAILED for now."""

    async def unknown(self, start, bought=True):
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"))
        nex(x)
        e.id_is_hash = True
        m = pub.list_window("btc", start)
        await tick(e)
        (q,) = quotes(e, m["slug"])
        o = q["orders"]["up"]
        row = x.book.pop(o["id"])
        e.by_id.pop(o["id"])
        h = "0x" + "ee" * 32
        o.update(state="unknown", id="", hash=h, sent=clock.t)
        e.save(q)
        if bought:
            x.gone[h] = Row(h, row.asset, m["conditionId"], "BUY", row.price, row.size, D("10"), "MATCHED")
            x.failed_log[h] = D("10")
        return e, clock, pub, x, m, q, h

    async def test_given_up_it_keeps_what_it_bought_and_its_level_is_not_quoted_again(self):
        e, clock, pub, x, m, q, h = await self.unknown(T0 + 1800)
        for _ in range(18):                                # past GIVE_UP_S
            await tick(e, 10)
        o = q["orders"]["up"]
        self.assertEqual((o["state"], D(o["filled"]), o["id"]), ("final", D(10), h))   # was: not_found, 0
        self.assertIn("FAILED", o["note"])
        self.assertEqual(len(quotes(e, m["slug"])), 1)    # was: quoted again 3 s after, a second pair resting
        self.assertEqual(x.book, {})
        self.assertEqual(e.exposure(), D("4.90"))         # was: 0

    async def test_still_given_up_as_never_placed_when_nothing_was_bought(self):
        e, clock, pub, x, m, q, h = await self.unknown(T0 + 1800, bought=False)
        for _ in range(18):
            await tick(e, 10)
        self.assertEqual(q["orders"]["up"]["state"], "not_found")
        self.assertEqual(len(quotes(e, m["slug"])), 2)    # its level quoted again

    async def test_past_its_expiry_it_keeps_what_it_bought(self):
        start = T0 + 900
        e, clock, pub, x, m, q, h = await self.unknown(start)
        real = x.order

        async def order(order_id):                         # its GET failing till the expiry: never given up early
            if order_id == h:
                raise RuntimeError("GET /order: 502 Bad Gateway")
            return await real(order_id)
        x.order = order
        clock.t = float(q["expiration"]) + eng.EXPIRED_MARGIN_S + 1
        for _ in range(3):
            await tick(e, 61)
        o = q["orders"]["up"]
        self.assertEqual((o["state"], D(o["filled"])), ("final", D(10)))   # was: not_found, 0
        self.assertIn("FAILED", o["note"])
        pub.results[m["slug"]] = {**m, "closed": True, "outcomePrices": '["1", "0"]'}
        clock.t = start + mk.period_of("btc") + eng.SETTLE_AFTER_S + 1
        await e.settle_pass()
        self.assertEqual(q["phase"], "closed")             # waits for the FAILED trade (was: settled at 0)
        confirmed(x, h, float(start - 100))
        clock.advance(eng.FAILED_RETRY_S + 1)
        await e.settle_pass()
        self.assertEqual((q["phase"], q["pnl"]), ("settled", 5.1))


class FailedNotHeldTest(unittest.IsolatedAsyncioTestCase):
    """F01b: an order ended by its trades with nothing listed then; at settlement the trade of a fill of it is listed,
    FAILED for now."""

    async def ended(self):
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"), balance="100")
        nex(x)
        start = T0 + 1800
        m = pub.list_window("btc", start)
        await tick(e)
        clock.t = start - e.s.cancel_s + 1
        for _ in range(6):
            await tick(e, 5)
        (q,) = quotes(e, m["slug"])
        self.assertEqual(q["phase"], "closed")
        self.assertTrue(all(o.get("by_trades") and not D(o["filled"]) for o in q["orders"].values()))
        up = q["orders"]["up"]["id"]
        x.gone[up].matched = D("3")
        x.failed_log[up] = D("3")
        pub.results[m["slug"]] = {**m, "closed": True, "outcomePrices": '["1", "0"]'}
        clock.t = start + mk.period_of("btc") + eng.SETTLE_AFTER_S + 1
        await e.settle_pass()
        return e, clock, x, q, up, start

    async def test_it_waits_for_the_trade_and_settles_with_it_once_confirmed(self):
        e, clock, x, q, up, start = await self.ended()
        self.assertEqual(q["phase"], "closed")             # was: settled at 0 at once, for good
        confirmed(x, up, float(start - e.s.cancel_s - 1))
        clock.advance(eng.FAILED_RETRY_S + 1)
        await e.settle_pass()
        self.assertEqual((q["phase"], D(q["orders"]["up"]["filled"])), ("settled", D(3)))
        self.assertEqual(round(q["pnl"], 2), 1.53)

    async def test_still_settled_at_0_when_it_stays_failed_past_the_grace(self):
        e, clock, x, q, up, start = await self.ended()
        clock.t = start + mk.period_of("btc") + eng.FAILED_GRACE_S + 1
        await e.settle_pass()
        self.assertEqual((q["phase"], q["pnl"], D(q["orders"]["up"]["filled"])), ("settled", 0.0, D(0)))


class TradesDownTest(unittest.IsolatedAsyncioTestCase):
    """F01c: the trades API failing at the settlement of a window whose orders only the trades tell the fills of."""

    async def settle(self, down_s, by_trades=True, bought=True):
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"), balance="100")
        if by_trades:
            nex(x)
        start = T0 + 1800
        m = pub.list_window("btc", start)
        await tick(e)
        (q,) = quotes(e, m["slug"])
        up = q["orders"]["up"]["id"]
        if not by_trades:                                  # the old CLOB: its record says what it bought
            x.fill(up, D("10"))
        clock.t = start - e.s.cancel_s + 1
        for _ in range(6):
            await tick(e, 5)
        if by_trades and bought:                           # a fill the trades listed only after the read at the cancel
            x.fill_log.setdefault(up, []).append((float(start - e.s.cancel_s - 1), D("3")))
            x.gone[up].matched = D("3")
        pub.results[m["slug"]] = {**m, "closed": True, "outcomePrices": '["1", "0"]'}
        clock.t = start + mk.period_of("btc") + eng.SETTLE_AFTER_S + 1
        until, real = clock.t + down_s, x.trade_log

        async def trade_log(condition_id):
            if clock.t < until:
                raise RuntimeError("GET /data/trades: 502 Bad Gateway")
            return await real(condition_id)
        x.trade_log = trade_log
        since = len(e.errors)
        for _ in range(40):                                # the settle loop's passes, 10 s apart
            await e.settle_pass()
            if q["phase"] == "settled":
                break
            clock.advance(10)
        return e, clock, q, said(e, since)

    async def test_a_short_failure_does_not_settle_the_window_without_them(self):
        e, clock, q, _ = await self.settle(30)
        self.assertEqual((q["phase"], D(q["orders"]["up"]["filled"])), ("settled", D(3)))   # was: settled at 0
        self.assertEqual(round(q["pnl"], 2), 1.53)
        self.assertTrue(q["fills_logged"])

    async def test_trades_unreadable_for_long_are_said_and_left_unverified(self):
        e, clock, q, told = await self.settle(600)
        self.assertEqual(q["phase"], "settled")
        self.assertTrue(all(o.get("unverified") for o in q["orders"].values()))           # was: neither
        self.assertTrue([t for t in told if "结算时成交记录读了 3 次都没读到" in t])        # was: nothing said
        self.assertEqual(journal.journal(e.all_records(), clock.t)["unverified"]["count"], 1)

    async def test_nothing_bought_it_still_settles_without_a_notice_of_its_own(self):
        """The trades unreadable for long, nothing known bought: recorded unverified and said as above, but settled at 0
        as an unfilled window is, without a result read or its own "结算 … 成交 涨 0 / 跌 0" (one message a window for as
        long as the trades are down; the unverified notice comes once in ten minutes for all)."""
        e, clock, q, told = await self.settle(600, bought=False)
        self.assertEqual((q["phase"], q["pnl"]), ("settled", 0.0))
        self.assertTrue(all(o.get("unverified") for o in q["orders"].values()))
        self.assertTrue([t for t in told if "结算时成交记录读了 3 次都没读到" in t])
        self.assertEqual(journal.journal(e.all_records(), clock.t)["unverified"]["count"], 1)
        self.assertNotIn("result", q)
        self.assertFalse([t for t in e.notes if t.startswith(("结算", "重新结算"))])

    async def test_still_settled_on_its_own_record_where_it_has_one(self):
        e, clock, q, told = await self.settle(600, by_trades=False)
        self.assertEqual((q["phase"], q["pnl"]), ("settled", 5.1))
        self.assertFalse(any(o.get("unverified") for o in q["orders"].values()))
        self.assertFalse([t for t in told if "没读到" in t])


class ResolutionTest(unittest.TestCase):
    """2: what Gamma's record of a closed market says of its result."""

    @staticmethod
    def market(prices, **status):
        return {"closed": True, "outcomes": '["Up", "Down"]', "outcomePrices": json.dumps(prices), **status}

    def test_half_and_half_without_a_status_is_no_result(self):
        for status in ({}, {"umaResolutionStatus": ""}, {"umaResolutionStatus": None}, {"resolutionStatus": ""}):
            m = self.market(["0.5", "0.5"], **status)
            self.assertFalse(mk.split(m), status)          # was: settled 50/50 on the last trades' prices
            self.assertIsNone(mk.winner(m))

    def test_settled_is_a_final_status(self):
        m = self.market(["0", "1"], umaResolutionStatus="settled")
        self.assertTrue(mk.resolved(m))                    # was: never settled, never claimed
        self.assertEqual(mk.winner(m), "down")
        self.assertTrue(mk.split(self.market(["0.5", "0.5"], umaResolutionStatus="Settled")))

    def test_results_still_read_as_before(self):
        self.assertEqual(mk.winner(self.market(["1", "0"])), "up")    # a 1 / 0 is no trade's price: no status needed
        self.assertEqual(mk.winner(self.market(["0", "1"], umaResolutionStatus="resolved")), "down")
        for status in ({"umaResolutionStatus": "resolved"}, {"resolutionStatus": "resolved"}):
            self.assertTrue(mk.split(self.market(["0.5", "0.5"], **status)))
        for status in ({"umaResolutionStatus": "proposed"}, {"umaResolutionStatus": "disputed"},
                       {"resolutionStatus": "active"}):
            for prices in (["1", "0"], ["0.5", "0.5"]):
                m = self.market(prices, **status)
                self.assertFalse(mk.winner(m) or mk.split(m), (status, prices))
        self.assertFalse(mk.split({**self.market(["0.5", "0.5"], umaResolutionStatus="resolved"), "closed": False}))


class HalfBeforeResultTest(unittest.IsolatedAsyncioTestCase):
    """2: a window whose market closed, its last trades at 0.50 / 0.50, its result not in yet."""

    async def test_the_last_trades_prices_are_waited_out(self):
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"))
        start = T0 + 1800
        m = pub.list_window("btc", start)
        await tick(e)
        (q,) = quotes(e, m["slug"])
        x.fill(q["orders"]["up"]["id"], D("10"))
        clock.t = start - e.s.cancel_s + 1
        for _ in range(6):
            await tick(e, 5)
        self.assertEqual(q["phase"], "closed")
        pub.results[m["slug"]] = {**m, "closed": True, "outcomePrices": '["0.5", "0.5"]', "umaResolutionStatus": ""}
        clock.t = start + mk.period_of("btc") + eng.SETTLE_AFTER_S + 1
        await e.settle_pass()
        self.assertEqual(q["phase"], "closed")             # was: settled 50/50, +0.10
        pub.results[m["slug"]] = {**m, "closed": True, "outcomePrices": '["1", "0"]', "umaResolutionStatus": "resolved"}
        clock.advance(eng.RESULT_RETRY_S + 1)
        await e.settle_pass()
        self.assertEqual((q["phase"], q["result"], q["pnl"]), ("settled", "up", 5.1))
        self.assertFalse([t for t in said(e) if "50/50" in t])


class TodayTest(unittest.IsolatedAsyncioTestCase):
    """3: a two-level window, one level settled, the other waiting for a FAILED trade."""

    async def test_a_window_counts_once_all_of_it_is_settled(self):
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc", PREOPEN_PRICE_CENTS="49", PREOPEN_SHARES="10",
                                                PREOPEN_LEVELS="48x10"))
        nex(x)
        start = T0 + 1800
        m = pub.list_window("btc", start)
        await tick(e)
        a, b = quotes(e, m["slug"])
        x.fill(a["orders"]["up"]["id"], D("10"))
        failed_fill(x, b["orders"]["up"]["id"], "10")
        clock.t = start - e.s.cancel_s + 1
        for _ in range(8):
            await tick(e, 5)
        pub.results[m["slug"]] = {**m, "closed": True, "outcomePrices": '["1", "0"]'}
        clock.t = start + mk.period_of("btc") + eng.SETTLE_AFTER_S + 1
        await e.settle_pass()
        self.assertEqual((a["phase"], b["phase"]), ("settled", "closed"))

        def card():
            return journal.card_totals(sorted(e.all_records(), key=lambda q: q["start"]), clock.t)["today"]
        self.assertEqual(e.today(), {"fills": 1, "both": 0, "settled": 0, "pnl": 0.0})   # was: pnl 5.1, 0 settled
        self.assertEqual(card()["pnl"], 0)
        self.assertEqual(e.day_pnl(), D("5.1"))           # the loss stop counts each settled record at once, as before
        confirmed(x, b["orders"]["up"]["id"], float(start - 600))
        clock.advance(eng.FAILED_RETRY_S + 1)
        await e.settle_pass()
        self.assertEqual(b["phase"], "settled")
        t = e.today()
        self.assertEqual((t["settled"], round(t["pnl"], 2)), (1, 10.3))
        self.assertEqual(card()["pnl"], D("10.3"))


if __name__ == "__main__":
    unittest.main()

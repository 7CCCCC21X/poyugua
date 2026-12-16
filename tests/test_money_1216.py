"""12-16 security check, the money paths since 12-09 on NEX (whose order reads answer for open orders only): each test
fails on 214d1a3.

B1  an order eaten whole whose trade is FAILED for now (NEX tries it again; it can still be CONFIRMED) read as one that
    vanished having bought nothing: the window quoted again, the fill out of the exposure till the settlement.
B2  orders the exchange removes because a fill took the balance below them (the old CLOB: CANCELED_NOT_ENOUGH_BALANCE)
    read as the website's 取消所有: the bot paused and withdrew everything.
B3  a backlog of hashes of sends judged refused cancelled all at once inside the cancel loop: the windows due were late.
B4  one window cancelled on the website again and again quoted again without end (not charged an attempt).
B5  a claim made between a ghost's restore and the re-settlement put back to "pending": the market claimed twice.
B6  every unfilled window read its result and said "成交 涨 0 / 跌 0，盈亏 +0.00 美元"."""
import asyncio
import unittest
from decimal import Decimal as D

from helpers import T0, make_engine, settings, tick

from preopen import engine as eng
from preopen import markets as mk
from preopen.exchange import Cancelled
import test_review_1215   # its GhostAfterSettlementTest's helpers (imported as a module: its tests not run again here)


def quotes(e, slug=None, phase=None):
    return sorted((q for q in e.ledger.rows.values()
                   if (slug is None or q["slug"] == slug) and (phase is None or q["phase"] == phase)),
                  key=lambda q: (q["start"], q["coin"], q["level"], q["attempt"]))


def nex_reads(x):
    """NEX: an order read answers for open orders only; one off the book, whatever ended it, has no record."""
    real = x.order

    async def order(order_id):
        return await real(order_id) if order_id in x.book else None
    x.order = order


def failed_for_now(x):
    """The FAILED trades left out of the fills, as LiveExchange.fills leaves them (x.failed_log: order id -> shares)."""
    real = x.fills

    async def fills(condition_id):
        return {oid: n for oid, n in (await real(condition_id)).items() if oid not in x.failed_log}
    x.fills = fills


class FailedFillTest(unittest.IsolatedAsyncioTestCase):
    """B1: an order eaten whole on NEX, its trade FAILED for the time being."""

    async def test_the_fill_counts_and_the_window_is_not_quoted_again(self):
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc", PREOPEN_MAX_EXPOSURE_USD="4"), balance="1000")
        m = pub.list_window("btc", T0 + 1800)
        nex_reads(x)
        failed_for_now(x)
        await tick(e)
        (q,) = quotes(e)
        up = q["orders"]["up"]["id"]
        x.fill(up, D("10"))
        x.failed_log[up] = D("10")
        for _ in range(eng.SHORT_READS + 4):
            await tick(e, eng.SHORT_READ_S)
        self.assertEqual(len(quotes(e, m["slug"])), 1)                    # was: a second pair placed in the window
        self.assertEqual((q["phase"], q["orders"]["up"]["state"], D(q["orders"]["up"]["filled"])), ("active", "final", D(10)))
        self.assertIn("FAILED", q["orders"]["up"]["note"])
        self.assertIn(q["orders"]["down"]["id"], x.book)                   # its other side rests to pair it
        self.assertEqual(e.exposure(), D("4.90"))                         # was: 0 till the settlement
        self.assertTrue(e.risk_hold())

    async def test_three_windows_in_a_minute_do_not_pause(self):
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc,eth,sol", PREOPEN_MAX_EXPOSURE_USD="100"),
                                       balance="1000")
        start = T0 + 1800
        for coin in ("btc", "eth", "sol"):
            pub.list_window(coin, start)
        nex_reads(x)
        failed_for_now(x)
        await tick(e)
        first = quotes(e)
        for q in first:
            oid = q["orders"]["up"]["id"]
            x.fill(oid, D("10"))
            x.failed_log[oid] = D("10")
        for _ in range(eng.SHORT_READS + 4):
            await tick(e, eng.SHORT_READ_S)
        self.assertFalse(e.paused)                                         # was: "在别处被成批撤掉", all withdrawn
        self.assertTrue(all(q["phase"] == "active" and q["orders"]["down"]["id"] in x.book for q in first))
        self.assertEqual(e.exposure(), D("14.70"))


class BalanceRemovalTest(unittest.IsolatedAsyncioTestCase):
    """B2: $12 on the account, five windows of $9.80 each (each market checked on its own); the first window's Up eaten
    whole takes $4.90, and the exchange removes the other windows' orders for the balance."""

    async def scenario(self, nex: bool):
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"), balance="12")
        starts = [T0 + 1800 + 300 * i for i in range(5)]
        pub.list_range(["btc"], starts)
        if nex:
            nex_reads(x)
        await tick(e)
        first = quotes(e)[0]
        x.fill(first["orders"]["up"]["id"], D("10"))
        self.assertTrue(any(r.status == "CANCELED_NOT_ENOUGH_BALANCE" for r in x.gone.values()))
        for _ in range(eng.SHORT_READS + 4):
            await tick(e, eng.SHORT_READ_S)
        return e, x, first

    async def test_on_nex_it_reads_as_the_balance_not_a_stop(self):
        e, x, first = await self.scenario(nex=True)
        self.assertFalse(e.paused)                                         # was: paused, every order withdrawn
        self.assertEqual(first["phase"], "active")
        self.assertIn(first["orders"]["down"]["id"], x.book)              # the filled window's other side kept
        removed = [q for q in quotes(e) if q["key"] != first["key"] and q["attempt"] == 0]
        self.assertEqual(len(removed), 4)
        for q in removed:
            self.assertIn("因余额不足被交易所撤掉（查不到记录；余额 $7.10，不够这一场的挂单的 $9.80）", q["reason"])
            self.assertFalse(q.get("counted"))
        said = [n for n in e.notes if "余额降到了一场的挂单合计以下" in n]
        self.assertEqual(len(said), 1)
        self.assertIn("按余额不够算", said[0])

    async def test_the_old_exchange_is_as_before(self):
        e, x, first = await self.scenario(nex=False)
        self.assertFalse(e.paused)
        self.assertIn(first["orders"]["down"]["id"], x.book)
        said = [n for n in e.notes if "余额降到了一场的挂单合计以下" in n]
        self.assertEqual(len(said), 1)
        self.assertNotIn("按余额不够算", said[0])

    async def test_a_cancel_with_the_balance_there_is_still_a_stop(self):
        """The website's 取消所有 with the money there: the balance does not explain it, the bot pauses as before."""
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"), balance="1000")
        starts = [T0 + 1800 + 300 * i for i in range(3)]
        pub.list_range(["btc"], starts)
        nex_reads(x)
        await tick(e)
        x.cancel_elsewhere([q["orders"]["up"]["id"] for q in quotes(e)])
        for _ in range(eng.SHORT_READS + 3):
            await tick(e, eng.SHORT_READ_S)
        self.assertTrue(e.paused)
        self.assertIn(eng.EXTERNAL_WHY, e.hold())
        self.assertFalse(any(q.get("counted") for q in quotes(e)))        # a batch: no window charged for it

    async def test_the_account_checked_as_one(self):
        """With the account checked as one (learnt from a refusal), the balance is weighed against all the bot's
        windows: two of $9.80 on $15 cannot both rest; one market checked on its own, they can."""
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"), balance="15")
        starts = [T0 + 1800, T0 + 2100]
        pub.list_range(["btc"], starts)
        await tick(e)
        a, b = quotes(e)
        self.assertEqual((a["phase"], b["phase"]), ("active", "active"))
        self.assertEqual(await e.balance_short(a), "")
        e.funds["until"] = clock.t + 3600
        e.balance_at = 0.0
        self.assertEqual(await e.balance_short(a), "$15.00，不够账户上所有挂单的 $19.60")


class GhostPaceTest(unittest.IsolatedAsyncioTestCase):
    """B3: 300 hashes of sends judged refused, none answered yet."""

    async def test_a_pass_cancels_fifty_the_soonest_first(self):
        e, clock, pub, x = make_engine()
        starts = [T0 + 3600 + 60 * (i % 30) for i in range(300)]
        for i, start in enumerate(starts):
            e.ghosts["0x%064x" % (i + 1)] = {"start": start, "slug": mk.slug_of("btc", start - start % 300), "side": "up",
                                            "price": "0.49", "shares": "10", "record": None}
        sent = []

        async def cancel(ids):
            sent.append(list(ids))
            return Cancelled(canceled=set(), not_canceled={h: "order not found" for h in ids})
        x.cancel = cancel
        e.ghost_at = 0.0
        await e.ghost_pass(clock.t, wait=False)
        self.assertEqual(len(sent), 1)
        self.assertEqual(len(sent[0]), eng.GHOST_CANCEL_MAX)              # was: all 300 in one call
        soonest = sorted(e.ghosts, key=lambda h: e.ghosts[h]["start"])[:eng.GHOST_CANCEL_MAX]
        self.assertEqual(max(e.ghosts[h]["start"] for h in sent[0]), max(e.ghosts[h]["start"] for h in soonest))
        for _ in range(10):                                                # the rest in the passes after, 5 s apart
            clock.advance(eng.SWEEP_EVERY_S)
            await e.ghost_pass(clock.t, wait=False)
        self.assertEqual(sum(len(ids) for ids in sent), 300)
        self.assertTrue(all(len(ids) <= eng.GHOST_CANCEL_MAX for ids in sent))
        if e.ghost_reader is not None:
            e.ghost_reader.cancel()
            await asyncio.gather(e.ghost_reader, return_exceptions=True)


class SiteCancelTest(unittest.IsolatedAsyncioTestCase):
    """B4: one window's orders cancelled on the website again and again, never three windows in a minute."""

    async def test_charged_as_a_cancel_the_record_shows(self):
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"), balance="1000")
        pub.list_window("btc", T0 + 3300)
        nex_reads(x)
        await tick(e)
        for _ in range(6):
            x.cancel_elsewhere(list(x.book))
            for _ in range(24):
                await tick(e, 5)
        qs = quotes(e)
        self.assertEqual(len(qs), e.s.max_attempts)                       # was: 7 records, quoted again without end
        self.assertTrue(all(q.get("counted") for q in qs))
        self.assertEqual(len(x.book), 0)
        self.assertFalse(e.paused)


class ClaimOnceTest(unittest.IsolatedAsyncioTestCase):
    """B5: the down side found after the settlement, the claim of up's win made before the settlement again (the
    setting of test_review_1215's GhostAfterSettlementTest, its helpers borrowed, its tests not run twice)."""

    async def test_a_claim_made_before_the_settlement_again_stands(self):
        base = test_review_1215.GhostAfterSettlementTest("test_a_side_found_after_the_settlement_is_settled_again_and_its_win_claimed")
        e, clock, pub, x, m, q = await base.both_filled(late="down", live=True)
        await base.settled(e, clock, pub, x, m, "up", trades_read=False)
        self.assertEqual((q["phase"], q["redeem"], len(x.claims)), ("settled", "pending", 0))
        x.order = base.read_order
        clock.advance(eng.RETRY_MAX_S + 10)
        await e.ghost_pass(clock.t)
        self.assertEqual((q["phase"], q.get("resettle")), ("closed", "pending"))
        await e.redeem_pass()                                              # the claim goes out before the settlement
        self.assertEqual((q["redeem"], len(x.claims)), ("done", 1))
        tx = q["redeem_tx"]
        await e.settle_pass()
        self.assertEqual((q["phase"], round(q["pnl"], 2), q["redeem"]), ("settled", -0.43, "done"))   # was: pending
        clock.advance(30)
        await e.redeem_pass()
        self.assertEqual(len(x.claims), 1)                                 # was: claimed a second time
        self.assertEqual(q["redeem_tx"], tx)


class QuietZeroTest(unittest.IsolatedAsyncioTestCase):
    """B6: on NEX every order cancelled at its cancel time is ended by its trades (no record of it)."""

    async def window(self, late_fill: bool):
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"), balance="100")
        start = T0 + 1800
        m = pub.list_window("btc", start)
        nex_reads(x)
        await tick(e)
        clock.t = start - e.s.cancel_s + 1
        for _ in range(6):
            await tick(e, 5)
        (q,) = quotes(e, m["slug"])
        self.assertEqual(q["phase"], "closed")
        self.assertTrue(all(o.get("by_trades") for o in q["orders"].values()))
        if late_fill:                                    # a fill the trades listed only after the read at the cancel
            up = q["orders"]["up"]["id"]
            x.fill_log.setdefault(up, []).append((float(start - e.s.cancel_s - 1), D("3")))
            x.gone[up].matched = D("3")
        reads = []
        real = pub.market

        async def market(slug):
            reads.append(slug)
            return await real(slug)
        pub.market = market
        pub.results[m["slug"]] = {**m, "closed": True, "outcomePrices": '["1", "0"]'}
        clock.t = start + mk.period_of("btc") + 120
        said = len(e.notes)
        for _ in range(4):
            await e.settle_pass()
            clock.advance(10)
        return e, q, reads, e.notes[said:]

    async def test_an_unfilled_window_settles_quietly(self):
        e, q, reads, said = await self.window(late_fill=False)
        self.assertEqual((q["phase"], q["pnl"]), ("settled", 0.0))
        self.assertEqual(reads, [])                                        # was: its result read
        self.assertFalse([n for n in said if "结算" in n])                 # was: "成交 涨 0 / 跌 0，盈亏 +0.00 美元"

    async def test_a_fill_listed_late_is_still_found_and_settled(self):
        e, q, reads, said = await self.window(late_fill=True)
        self.assertEqual((q["phase"], D(q["orders"]["up"]["filled"])), ("settled", D(3)))
        self.assertEqual(round(q["pnl"], 2), 1.53)
        self.assertEqual(len(reads), 1)
        self.assertTrue([n for n in said if n.startswith("结算 BTC")])


if __name__ == "__main__":
    unittest.main()

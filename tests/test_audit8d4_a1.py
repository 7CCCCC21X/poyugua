"""12-17 audit of 8d4d4fb (group A1). P1-2: a level whose send timed out was placed again once the cancel of its hash
was answered, before what the first order bought was read; and a timed-out send without a hash was dropped, its level
placed again beside it. P1-7: the exit waited for the loops to stop (the feed's close, up to a second) before signed
orders waiting to be sent were dropped, and they went out meanwhile; an order withdrawn from a request that raised was
taken for sent. M1: the exchange's balance in millionths, under a thousandth of the bot's, read as dollars. M9a: an
order that never rested weighed as resting; a negative fill or size kept as read; a conditionId not checked as hex."""
import asyncio
import unittest
from decimal import Decimal as D
from types import SimpleNamespace

from helpers import T0, Clock, FakePublic, drain, gamma_market, make_engine, settings, tick, unpark

from preopen import engine as eng
from preopen import markets as mk
from preopen.exchange import Bucket, OrderSpec, PaperExchange, Placed, Row

from test_nex import refuse_window

try:
    from test_live_e2e import FakeClob, adapter   # the SDK's fakes (it is in the image; a light checkout skips those cases)
    from test_exchange import live, specs
    from polymarket.models.clob.order_response import AcceptedOrder
except (ImportError, unittest.SkipTest):   # the SDK is in the image; a light checkout without it skips those
    FakeClob = adapter = live = specs = AcceptedOrder = None
NO_SDK = "polymarket-client is not installed"


def quotes(e, slug):
    return [q for q in e.ledger.rows.values() if q["slug"] == slug]


class AnsweredGhostTest(unittest.IsolatedAsyncioTestCase):
    """P1-2: a timed-out send is settled only once what it bought is read, not once its cancel is answered."""

    async def refused(self):
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"))
        m = pub.list_window("btc", T0 + 1800)
        for side in mk.SIDES:
            x.reject[f"{m['slug']}#0@0/{side}"] = ("not_sent", "timed_out")
        await e.account_once()
        await e.discover()
        await drain(e)
        self.assertEqual(quotes(e, m["slug"]), [])
        self.assertEqual(len(e.ghosts), 2)
        listing = e.listings[m["slug"]]
        for h, g in e.ghosts.items():   # the refusal was misread: both orders rested
            x.book[h] = Row(id=h, asset=listing.asset(g["side"]), market=listing.condition_id, side="BUY",
                            price=D(g["price"]), size=D(g["shares"]), matched=D(0), status="LIVE", created=clock())
        return e, clock, x, listing

    async def again(self, e, clock, slug, seconds: float):
        clock.advance(seconds)
        await e.account_once()
        unpark(e)
        e.enqueue(slug)
        await drain(e)

    async def test_a_cancel_answered_holds_the_level_till_its_fills_are_read(self):
        e, clock, x, listing = await self.refused()
        slug = listing.slug
        up = next(h for h, g in e.ghosts.items() if g["side"] == "up")
        x.fill(up, D("10"))                                                # eaten whole before its cancel
        x.fail_read = OSError("read failed")                               # what they bought cannot be read yet
        await e.ghost_pass(clock(), wait=True)
        self.assertEqual({g["side"]: g.get("answered") for g in e.ghosts.values()},
                         {"up": "not_canceled", "down": "canceled"})
        self.assertTrue(e.unsure_ghost(slug, 0))                           # was: False once answered
        self.assertNotIn(0, e.wanted(listing))
        await self.again(e, clock, slug, eng.HOLD_RETRY_S + 1)
        self.assertEqual(quotes(e, slug), [])                              # was: placed again, a second $4.90 bought
        self.assertEqual(x.placed, [])
        x.fail_read = None
        clock.advance(eng.RETRY_S + 1)                                     # the read asked again: what it bought is back
        await e.ghost_pass(clock(), wait=True)
        self.assertEqual(e.ghosts, {})
        self.assertFalse(e.unsure_ghost(slug, 0))
        (q,) = quotes(e, slug)
        self.assertEqual((q["phase"], q["orders"]["up"]["filled"]), ("closed", "10"))
        await self.again(e, clock, slug, 0)
        self.assertEqual(len(quotes(e, slug)), 1)                          # filled: the level is not quoted again
        self.assertEqual(x.placed, [])

    async def test_nothing_bought_frees_the_level_once_read(self):
        e, clock, x, listing = await self.refused()
        await e.ghost_pass(clock(), wait=True)                             # cancelled, and read at once: no fill
        self.assertEqual(e.ghosts, {})
        self.assertFalse(e.unsure_ghost(listing.slug, 0))
        self.assertIn(0, e.wanted(listing))
        await self.again(e, clock, listing.slug, eng.HOLD_RETRY_S + 1)
        (q,) = quotes(e, listing.slug)
        self.assertEqual((q["phase"], {o["state"] for o in q["orders"].values()}), ("active", {"open"}))


class Hashless(PaperExchange):
    """No hash could be computed for any order (order_hash gave ""), and every send "timed out" alone: yet it rested."""
    timing_out = True

    async def place(self, specs, on_signed=None):
        def unhashed(hashes):
            if on_signed is not None:
                on_signed([(ref, "", salt) for ref, _, salt in hashes])
        out = await super().place(specs, on_signed=unhashed)
        if not self.timing_out:
            return out
        return [Placed(r.ref, "not_sent", code="timed_out", message="order timed out", salt=r.salt, alone=True, wait=5.0)
                if r.status == "open" else r for r in out]


class HashlessTimeoutTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_timed_out_send_without_a_hash_is_kept_and_looked_for(self):
        clock = Clock()
        x = Hashless(D("1000"), clock=clock)
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"), clock=clock, exchange=x)
        slug = pub.list_window("btc", T0 + 1800)["slug"]
        await e.account_once()
        await e.discover()
        await drain(e)
        self.assertEqual(len(x.book), 2)                                   # both rested after all
        (q,) = quotes(e, slug)                                             # was: dropped, nothing to cancel it by
        self.assertEqual((q["phase"], {o["state"] for o in q["orders"].values()}), ("active", {"unknown"}))
        self.assertEqual(e.ghosts, {})
        self.assertNotIn(0, e.wanted(e.listings[slug]))
        x.timing_out = False
        await tick(e, eng.SEEN_MARGIN_S + 1)                               # found in the open orders by its look
        (q,) = quotes(e, slug)
        self.assertEqual((q["phase"], {o["state"] for o in q["orders"].values()}), ("active", {"open"}))
        self.assertEqual({o["id"] for o in q["orders"].values()}, set(x.book))
        await tick(e, eng.HOLD_RETRY_S + 1)
        self.assertEqual(len(x.placed), 2)                                 # was: 4, the level placed again beside it


class StillQuotedTest(unittest.IsolatedAsyncioTestCase):
    async def test_nothing_is_sent_while_stopping_paused_or_blocked(self):
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"))
        pub.list_window("btc", T0 + 1800)
        await tick(e)
        (q,) = e.ledger.rows.values()
        ref = f"{q['key']}/up"
        self.assertTrue(e.still_quoted(ref))
        for flag, value in (("paused", True), ("stopping", "程序退出"), ("blocked", "另一个账户")):
            before = getattr(e, flag)
            setattr(e, flag, value)
            self.assertFalse(e.still_quoted(ref), flag)
            setattr(e, flag, before)
        self.assertTrue(e.still_quoted(ref))
        self.assertEqual(q["phase"], "active")                             # nothing closed by the question


class KeptBackIsNoRefusalTest(unittest.IsolatedAsyncioTestCase):
    async def test_orders_kept_back_on_a_record_still_active_are_not_logged_as_refused(self):
        """still_quoted says no while paused, stopping or blocked without closing the record: its orders are answered
        not sent (withdrawn) on a record still active. Not the exchange's refusal: nothing in /rejects; the record is
        dropped and the window placed afresh when it may."""
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"))

        async def kept_back(specs, on_signed=None):
            return [Placed(spec.ref, "not_sent", code="withdrawn", message="等发的时候这一档已撤回，没发", sent=False)
                    for spec in specs]
        x.place = kept_back
        pub.list_window("btc", T0 + 1800)
        await tick(e)
        self.assertEqual([r for r in e.refusal_log if r.get("code") == "withdrawn"], [])
        self.assertEqual([q for q in e.ledger.rows.values() if q["phase"] == "active"], [])


@unittest.skipIf(FakeClob is None, NO_SDK)
class ExitWhileLoopsStopTest(unittest.IsolatedAsyncioTestCase):
    async def test_orders_waiting_while_the_loops_stop_are_not_sent(self):
        """The exit, a window's orders waiting for the order bucket (0.2 s), a loop slow to stop (the feed's close
        handshake): on 8d4d4fb the unsent orders were dropped only after the loops stopped, and the batch went out."""
        clock = Clock()
        fake, pub = FakeClob(clock), FakePublic(clock)
        fake.know(pub.list_window("btc", T0 + 1800))
        s = settings()
        x = adapter(fake, s)
        e, *_ = make_engine(s, clock=clock, exchange=x, public=pub)
        await e.account_once()
        await e.discover()
        x.orders = Bucket(10, 10)
        x.orders.tokens = 0.0
        *_, slug = e.queue.get_nowait()
        e.queued.discard(slug)
        task = asyncio.create_task(e.process(slug))
        await asyncio.sleep(0.05)                                          # signed, waiting for its tokens
        self.assertIn(slug, e.placing)
        stopped_first = []

        async def feed():
            try:
                await asyncio.sleep(3600)
            finally:
                stopped_first.append(x._stopped)
                await asyncio.sleep(0.5)                                   # a close handshake
        loop = asyncio.create_task(feed(), name="feed")
        await asyncio.sleep(0)
        await e.wind_down([loop])
        await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(stopped_first, [True])
        self.assertEqual(fake.posted, 0)                                   # was: 2
        self.assertEqual(quotes(e, slug), [])                              # not sent: no record, nothing rests


@unittest.skipIf(live is None, NO_SDK)
class SenderBatchTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_request_that_raised_leaves_the_orders_kept_back_unsent(self):
        """Two windows in one sender batch; one withdrawn while it waited, the other's POST raising an error that is
        not the SDK's: on 8d4d4fb both callers got the error, and the withdrawn one was looked for as sent."""
        x, c = live()
        x.wanted = lambda ref: not ref.startswith("qa/")
        c.answers = [RuntimeError("boom")]

        def pair(record, n):
            return [OrderSpec(ref=f"{record}/{side}", asset=str(10**70 + n + i), price=D("0.49"), size=D("10"),
                              expiration=1794624330) for i, side in enumerate(mk.SIDES)]
        a, b = await asyncio.gather(x.place(pair("qa", 0)), x.place(pair("qb", 2)))
        self.assertEqual(len(c.posted), 1)                                 # one request, B's two orders alone
        self.assertEqual(len(c.posted[0]), 2)
        self.assertEqual([(p.status, p.code, p.sent) for p in a], [("not_sent", "withdrawn", False)] * 2)
        self.assertEqual([(p.status, p.code) for p in b], [("unknown", "exception")] * 2)
        self.assertTrue(all(p.hash for p in b))


class LearnFundsUnitsTest(unittest.IsolatedAsyncioTestCase):
    """M1: the exchange's figures in millionths are told by this order, not by the bot's balance alone."""

    def setup(self, balance="1000"):
        e, clock, pub, x = make_engine(balance=balance)
        starts = [T0 + 1800, T0 + 2100, T0 + 2400]
        pub.list_range(["btc", "eth"], starts)
        return e, clock, pub, x, mk.slug_of("eth", starts[-1])

    async def test_a_drained_balance_in_millionths_is_not_read_as_dollars(self):
        """The bot's balance $1000 (read before the account was drained), the exchange's $0.50 in millionths, asking
        $4.90, this order alone: on 8d4d4fb $0.50 was read as $500,000 and this market's check as the account's."""
        e, clock, pub, x, last = self.setup()
        refuse_window(x, last, "not_enough_balance", "not enough balance / allowance: balance: 500000, required amount: 4900000")
        await tick(e)
        self.assertFalse(e.funds_shared())                                 # was: shared for a day
        self.assertFalse(any("按整个账户核对余额" in n for n in e.notes))

    async def test_the_accounts_refusal_in_millionths_is_still_learnt(self):
        e, clock, pub, x, last = self.setup()
        refuse_window(x, last, "not_enough_balance", "not enough balance / allowance: balance: 500000, required amount: 53900000")
        await tick(e)
        self.assertTrue(e.funds_shared())
        self.assertTrue(any("交易所说余额 $0.50" in n for n in e.notes))   # was: $500000.00

    async def test_figures_with_a_fraction_are_dollars(self):
        e, clock, pub, x, last = self.setup()
        refuse_window(x, last, "not_enough_balance", "not enough balance / allowance: balance: 0.5, required amount: 53.9")
        await tick(e)
        self.assertTrue(e.funds_shared())
        self.assertTrue(any("交易所说余额 $0.50" in n for n in e.notes))


class NeverPlacedTest(unittest.IsolatedAsyncioTestCase):
    async def test_an_order_that_never_rested_is_not_weighed_against_the_balance(self):
        """A level's record taken over after a restart with its orders never signed (not sent) is still active till the
        reconcile pass closes it: on 8d4d4fb its orders were weighed as resting, and the window read as short."""
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc", PREOPEN_LEVELS="48x10"), balance="20")
        pub.list_window("btc", T0 + 1800)
        await tick(e)
        a, b = sorted(e.ledger.rows.values(), key=lambda q: q["level"])
        self.assertEqual((a["phase"], b["phase"]), ("active", "active"))
        for o in b["orders"].values():   # as the last process left it: stopped before signing, nothing sent
            x.book.pop(o["id"])
            o.update(state="placing", id="", hash="")
        e.take_over()
        self.assertEqual((b["phase"], {o["state"] for o in b["orders"].values()}), ("active", {"not_sent"}))
        x.cash = D("10")                                                   # $9.80 rests
        e.balance_at = 0.0
        self.assertEqual(await e.balance_short(a), "")                     # was: "$10.00，不够这一场的挂单的 $19.40"
        x.cash = D("9")
        e.balance_at = 0.0
        self.assertEqual(await e.balance_short(a), "$9.00，不够这一场的挂单的 $9.80")


@unittest.skipIf(live is None, NO_SDK)
class MalformedNumbersTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_negative_fill_at_placement_is_none(self):
        x, c = live()
        c.answers = [[AcceptedOrder(order_id="0x" + "01" * 32, status="matched", making_amount=D("4.9"), taking_amount=D("-10"),
                                    trade_ids=(), transactions_hashes=())]]
        (p,) = await x.place(specs(1))
        self.assertEqual((p.status, p.matched), ("open", D(0)))           # was: -10

    async def test_an_order_read_with_a_negative_figure_is_no_answer(self):
        x, c = live()
        good = SimpleNamespace(id="0x" + "02" * 32, asset_id=str(10**70), condition_id="0x" + "03" * 32, side="BUY",
                               price=D("0.49"), original_size=D("10"), size_matched=D("10"), status="MATCHED", created_at=None)
        bad = SimpleNamespace(**{**vars(good), "size_matched": D("-10")})

        async def get_order(order_id):
            return {good.id: good}.get(order_id, bad)
        c.get_order = get_order
        row = await x.order(good.id)
        self.assertEqual((row.matched, row.resting), (D("10"), False))
        with self.assertRaises(ValueError):                                # was: a Row with -10 bought
            await x.order("0x" + "04" * 32)


class ConditionIdTest(unittest.TestCase):
    def test_a_condition_id_must_be_hex(self):
        start = T0 + 1800
        listing, why = mk.parse_listing(gamma_market("btc", start), "btc", start)
        self.assertIsNotNone(listing, why)
        listing, why = mk.parse_listing(gamma_market("btc", start, conditionId="0x" + "zz" * 32), "btc", start)
        self.assertEqual((listing, why), (None, "conditionId 格式不对"))
        listing, why = mk.parse_listing(gamma_market("btc", start, conditionId="0x" + "ab/" * 21 + "a"), "btc", start)
        self.assertEqual((listing, why), (None, "conditionId 格式不对"))


if __name__ == "__main__":
    unittest.main()

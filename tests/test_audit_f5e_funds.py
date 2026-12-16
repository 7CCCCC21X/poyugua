"""Audit f5e3843, the funds on NEX (whose order reads answer for open orders only). Each test fails on b29ed44 unless it
says it is a control.

F1  orders the exchange removed together for want of balance, weighed one by one: the need fell below the balance part
    way through, and the rest of the batch (a window's deeper levels; the other windows, the funds shared) read as the
    website's 取消所有: the bot paused and withdrew everything, the filled window's other side with it. And orders placed
    in the room the gone ones left were counted as resting when they left: the website's 取消所有 read as the balance.
F2  an allowance refused per order in a 200 (NEX answers POST /orders so) taken for the balance: polymarket-client
    0.18.0 maps any "not enough balance / allowance" to not_enough_balance.
F3  an open-order limit learnt while the bot counted (almost) nothing on the account left no room for a level for six
    hours; a NEX balance refusal on a V2 market, ExchangeV3's allowance not reported, taken for the V2 approval (not
    learnt from); a refused order counted twice in the account's need, which told the account's check from a market's
    with one window on the account."""
import json
import unittest
from decimal import Decimal as D

from helpers import T0, make_engine, settings, tick

from preopen import engine as eng
from preopen import markets as mk
from preopen.exchange import STANDARD_EXCHANGE, Placed

try:
    from polymarket._internal.actions.orders.post import parse_order_responses
    from test_exchange import live, specs
except (ImportError, unittest.SkipTest):   # the SDK is in the image; a light checkout without it skips that test
    live = None

BTC9 = "48x20,47x40,46x60,45x80,44x150,43x200,42x300,37x320"   # with 49x10: nine levels, $986.60 a window (12-10: $998.20)
NEX_SHORT = "not enough balance / allowance: the balance is not enough -> balance: 40, required amount: 53.9"


def quotes(e, start=None, attempt=None):
    return sorted((q for q in e.ledger.rows.values()
                   if (start is None or q["start"] == start) and (attempt is None or q["attempt"] == attempt)),
                  key=lambda q: (q["start"], q["level"], q["attempt"]))


def nex_reads(x):
    """NEX: an order read answers for open orders only; one off the book, whatever ended it, has no record."""
    real = x.order

    async def order(order_id):
        return await real(order_id) if order_id in x.book else None
    x.order = order


def cancel_all(x):
    """The website's 取消所有: every order on the book cancelled."""
    return x.cancel_elsewhere()


def remove(x, ids):
    """The exchange removes these orders (no record left on NEX)."""
    for oid in ids:
        row = x.book.pop(oid)
        row.status = "CANCELED"
        x.gone[oid] = row


def refuse(x, refs, code, words):
    """Every placement of these refs refused with the exchange's own words (nothing of them left on the book)."""
    real = x.place

    async def place(found, on_signed=None):
        out = []
        for p in await real(found, on_signed):
            if p.ref in refs:
                x.book.pop(p.order_id, None)
                p = Placed(p.ref, "rejected", code=code, message=words, hash=p.hash, salt=p.salt)
            out.append(p)
        return out
    x.place = place


async def settle_reads(e):
    for _ in range(eng.SHORT_READS + 4):
        await tick(e, eng.SHORT_READ_S)


class BatchTest(unittest.IsolatedAsyncioTestCase):
    """F1."""

    async def nine_levels(self):
        """Each market checked on its own; BTC at nine levels on $1,200 (a window ~$987, the production setting). The
        first window's Up eaten down its first seven levels ($248.90): the other windows' orders, each now over the
        balance, removed by the exchange, every level of them."""
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc", PREOPEN_LEVELS=BTC9), balance="1200")
        starts = [T0 + 1800 + 300 * i for i in range(4)]
        pub.list_range(["btc"], starts)
        nex_reads(x)
        await tick(e)
        self.assertEqual(len(quotes(e)), 36)
        first = quotes(e, starts[0])
        for q in first[:7]:
            x.fill(q["orders"]["up"]["id"], D(q["shares"]))
        self.assertEqual(x.cash, D("951.10"))
        self.assertEqual(sum(1 for r in x.gone.values() if r.status == "CANCELED_NOT_ENOUGH_BALANCE"), 54)
        await settle_reads(e)
        return e, clock, x, starts, first

    async def test_a_window_of_many_levels_removed_for_the_balance_is_not_a_stop(self):
        e, clock, x, starts, first = await self.nine_levels()
        self.assertFalse(e.paused)                                         # was: "在别处被成批撤掉", all withdrawn
        self.assertTrue(all(q["orders"]["down"]["id"] in x.book for q in first[:7]))   # the fills' other sides kept
        removed = [q for q in quotes(e, attempt=0) if q["start"] != starts[0]]
        self.assertEqual(len(removed), 27)
        for q in removed:                                                  # was: one level a window, the rest "别处"
            self.assertIn("因余额不足被交易所撤掉（查不到记录；余额 $951.10，不够这一场的挂单的 $986.60）", q["reason"])
            self.assertFalse(q.get("counted"))

    async def test_a_cancel_all_minutes_after_still_stops(self):
        """The windows quoted again within the balance left; then the website's 取消所有: a stop, as before."""
        e, clock, x, starts, first = await self.nine_levels()
        for _ in range(30):
            await tick(e, 10)
        again = [q for q in quotes(e, attempt=1) if q["phase"] == "active"]
        self.assertTrue(again)                                             # quoted again in what $951.10 holds
        self.assertFalse(e.paused)
        cancel_all(x)
        await settle_reads(e)
        self.assertTrue(e.paused)
        self.assertIn(eng.EXTERNAL_WHY, e.hold())

    async def test_windows_removed_together_with_the_funds_shared_are_not_a_stop(self):
        """The audit's numbers: the account checked as one, five windows of $9.80 ($49), the balance down to $44 (a
        withdrawal: shared, a fill lowers the need as much as the balance), four windows' orders removed at once."""
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"), balance="60")
        starts = [T0 + 1800 + 300 * i for i in range(5)]
        pub.list_range(["btc"], starts)
        e.funds = {"since": clock.t, "until": clock.t + 86400, "said": clock.t}
        nex_reads(x)
        await tick(e)
        qs = quotes(e)
        self.assertEqual((len(qs), e.reserved()), (5, D("49.00")))
        x.cash = D("44")
        remove(x, [o["id"] for q in qs[1:] for o in q["orders"].values()])
        await settle_reads(e)
        self.assertFalse(e.paused)                                         # was: paused after three of them
        self.assertEqual(qs[0]["phase"], "active")
        for q in qs[1:]:
            self.assertIn("因余额不足被交易所撤掉（查不到记录；余额 $44.00，不够账户上所有挂单的 $49.00）", q["reason"])

    async def test_a_cancel_all_while_windows_wait_for_room_is_a_stop(self):
        """The account checked as one, $30: three windows of five rest, two wait for room. The website's 取消所有: the
        two waiting are placed in the room at once, before the gone orders are judged; counted as resting when those
        left, they made the balance look short."""
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"), balance="30")
        pub.list_range(["btc"], [T0 + 1800 + 300 * i for i in range(5)])
        e.funds = {"since": clock.t, "until": clock.t + 86400, "said": clock.t}
        nex_reads(x)
        await tick(e)
        self.assertEqual(len(x.book), 6)
        cancel_all(x)
        await settle_reads(e)
        self.assertTrue(e.paused)                                          # was: read as the balance, quoting on
        self.assertIn(eng.EXTERNAL_WHY, e.hold())


@unittest.skipIf(live is None, "polymarket-client is not installed")
class AllowanceAnswerTest(unittest.IsolatedAsyncioTestCase):
    """F2: POST /orders answered 200, one order refused for the allowance and one for the balance, as the SDK parses it."""

    async def test_the_allowance_is_told_from_the_balance(self):
        allowance = (f"not enough balance / allowance: the allowance is not enough -> spender: {STANDARD_EXCHANGE}, "
                     "missing approvals: 1")
        body = [{"errorMsg": words, "orderID": "", "takingAmount": "", "makingAmount": "", "status": "", "success": False}
                for words in (allowance, NEX_SHORT)]
        answers = parse_order_responses(body)
        self.assertEqual([a.code for a in answers], ["not_enough_balance", "not_enough_balance"])   # the SDK's mapping
        x, c = live()
        c.answers = [list(answers)]
        out = await x.place(specs(2))
        self.assertEqual([(p.status, p.code) for p in out],
                         [("rejected", "not_enough_allowance"), ("rejected", "not_enough_balance")])   # was: both balance


class LimitAndV2Test(unittest.IsolatedAsyncioTestCase):
    """F3."""

    async def test_a_limit_learnt_with_nothing_resting_leaves_room_for_a_level(self):
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"))
        pub.list_range(["btc"], [T0 + 1800 + 300 * i for i in range(4)])
        real, calls = x.place, []

        async def place(found, on_signed=None):
            out = await real(found, on_signed)
            if not calls:   # the first request refused for the limit: NEX counts orders the bot does not see
                for p in out:
                    x.book.pop(p.order_id, None)
                out = [Placed(p.ref, "rejected", code="open_order_limit", message="open order limit reached", hash=p.hash,
                              salt=p.salt) for p in out]
            calls.append(len(found))
            return out
        x.place = place
        for _ in range(4):
            await tick(e, 5)
        self.assertEqual(e.order_limit["limit"], eng.ORDER_LIMIT_MARGIN + 2)   # was: 2, no room for a level
        self.assertEqual(len(x.book), 2)                                   # the soonest window's first level rests
        self.assertEqual(e.open_count(), 2)
        self.assertTrue(any("当时账户上有 0 张挂单，上限记为 4 张" in n for n in e.notes))

    async def v2_refused(self, words):
        """$22: two ETH windows rest ($19.60), each market checked on its own so far; then a BTC window on V2, both its
        orders refused, ExchangeV3's allowance not reported."""
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc,eth"), balance="22")
        start = T0 + 1800
        pub.list_range(["eth"], [start, start + 300])
        m = pub.list_window("btc", start + 600, version="v2")
        m["positionIds"] = [str(int(t) + 1) for t in json.loads(m["clobTokenIds"])]
        refuse(x, {f"{m['slug']}#0@0/{side}" for side in mk.SIDES}, "not_enough_balance", words)
        self.assertIsNone(x.v2_allowance)
        await tick(e)
        self.assertEqual(len(x.book), 4)                                   # the ETH windows rest
        self.assertTrue(all(q["phase"] != "active" for q in quotes(e) if q["coin"] == "btc"))
        return e

    async def test_a_nex_balance_refusal_on_a_v2_market_is_the_balance(self):
        """NEX's words: the balance and what it needed, the ETH windows counted (19.60 + 4.90)."""
        e = await self.v2_refused("not enough balance / allowance: the balance is not enough -> balance: 22, "
                                  "required amount: 24.5")
        self.assertTrue(e.funds_shared())                                  # was: not learnt from
        self.assertEqual(e.v2_blocked(), "")                               # was: "V2 市场还没授权"
        self.assertIn("余额不够", e.hold())                                 # held as any balance refusal
        self.assertFalse(any("还没授权给 Polymarket Protocol V2" in n for n in e.notes))

    async def test_the_old_words_on_a_v2_market_still_hold_v2_alone(self):
        """Control: the bare words, no figures, and the allowance not reported: the V2 approval, as before."""
        e = await self.v2_refused("not enough balance / allowance")
        self.assertIn("V2 市场还没授权", e.v2_blocked())
        self.assertEqual(e.hold(), "")                                     # the old markets go on
        self.assertFalse(e.funds_shared())

    async def test_one_window_alone_refused_tells_nothing_of_the_account(self):
        """One window alone on the account, both its orders refused for the balance, the exchange's balance below the
        bot's (a withdrawal not read yet): the market's own check and the account's look the same, nothing learnt. Its
        second order was counted twice (as being placed, and as the order), the account read as twice the market."""
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"), balance="40")
        m = pub.list_window("btc", T0 + 1800)
        refuse(x, {f"{m['slug']}#0@0/{side}" for side in mk.SIDES}, "not_enough_balance",
               "not enough balance / allowance: the balance is not enough -> balance: 4, required amount: 4.9")
        await tick(e)
        self.assertIn("余额不够", e.hold())
        self.assertFalse(e.funds_shared())                                 # was: shared for a day
        self.assertFalse(any("按整个账户核对余额" in n for n in e.notes))


if __name__ == "__main__":
    unittest.main()

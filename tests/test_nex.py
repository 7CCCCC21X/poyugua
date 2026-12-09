"""NEX, the exchange Polymarket's CLOB runs on from 12-14 (its taker delay down to 100 ms on 12-18), and the maximum pUSD
allowance, the only one it accepts from 12-29 (changelog 12-09; docs: nex/*). What the bot reads and does differently:
the refusals' new words, a fill per (trade id, order id), FAILED trades that can still settle, order reads that answer
for open orders only, the account's open orders checked together against the balance, an open-order limit, and an
allowance that is not the maximum."""
import dataclasses
import json
import unittest
from decimal import Decimal as D
from types import SimpleNamespace as N

from helpers import T0, make_engine, tick

from preopen import engine as eng
from preopen import markets as mk
from preopen.exchange import STANDARD_EXCHANGE, V2_EXCHANGE, Row, refusal_code

try:
    from polymarket import RequestRejectedError
    from polymarket.models.clob.order_response import RejectedOrder
    from test_exchange import _Paginator, live, specs
except (ImportError, unittest.SkipTest):   # the SDK is in the image; a light checkout without it skips those tests
    live = None

MAX = 2 ** 256 - 1   # the allowance the website's "unlimited" approval sets
V2_SPENDER = f"not enough balance / allowance: the allowance is not enough -> spender: {V2_EXCHANGE}, missing approvals: 1"
OLD_SPENDER = f"not enough balance / allowance: the allowance is not enough -> spender: {STANDARD_EXCHANGE}, missing approvals: 1"


def quotes(e, slug=None, phase=None):
    return sorted((q for q in e.ledger.rows.values() if (slug is None or q["slug"] == slug) and (phase is None or q["phase"] == phase)),
                  key=lambda q: (q["start"], q["coin"], q["level"], q["attempt"]))


def v2_window(pub, coin, start, **kw):
    m = pub.list_window(coin, start, version="v2", **kw)
    m["positionIds"] = [str(int(t) + 1) for t in json.loads(m["clobTokenIds"])]
    return m


def say(x, ref, code, words, status="rejected"):
    """The next placement of `ref` refused with the exchange's own words (the paper book says its code alone)."""
    x.reject[ref] = (status, code)
    real = x.place

    async def place(found, on_signed=None):
        return [dataclasses.replace(p, message=words) if p.ref == ref else p for p in await real(found, on_signed)]
    x.place = place


def refuse_window(x, slug, code, words):
    for side in mk.SIDES:
        say(x, f"{slug}#0@0/{side}", code, words)


def no_record_of(x, *ids):
    """NEX's order reads answer for open orders only: these, off the book, have no record."""
    real = x.order

    async def order(order_id):
        return None if order_id in ids else await real(order_id)
    x.order = order


class RefusalWordsTest(unittest.TestCase):
    def test_nex_refusals_are_told_apart(self):
        for words, code in [
                (V2_SPENDER, "not_enough_allowance"),          # was: the balance (it starts with the same words)
                ("not enough balance / allowance: balance: 10.5, required amount: 25", "not_enough_balance"),
                ("account is frozen", "account_frozen"),
                ("account is not registered", "account_not_registered"),
                ("open order limit reached", "open_order_limit"),
                ("order exceeded the matching work limit", "match_work_limit"),
                ("could not process order", "process_failed"),
                ("order expired while held for the market's taker delay", "held_failed"),
                ("order failed risk checks when released", "held_failed"),
                ("market was cleared while the order was held", "held_failed")]:
            self.assertEqual(refusal_code(words, "other"), code, words)


@unittest.skipIf(live is None, "polymarket-client is not installed")
class LiveAnswersTest(unittest.IsolatedAsyncioTestCase):
    async def test_could_not_process_order_may_rest(self):
        """NEX: "could not process order" is its internal error: the order may rest. Looked for by its hash, not dropped."""
        x, c = live()
        c.answers = [[RejectedOrder(code="unknown", message="could not process order"),
                      RejectedOrder(code="unknown", message="could not process order")]]
        out = await x.place(specs(2))
        self.assertEqual({(p.status, p.code) for p in out}, {("unknown", "process_failed")})   # was: rejected
        c.answers = [RequestRejectedError("could not process order", status=400)]
        out = await x.place(specs(2))
        self.assertEqual({(p.status, p.code) for p in out}, {("unknown", "process_failed")})

    async def test_a_fill_is_a_trade_and_a_maker_order(self):
        """NEX: one trade id is a settlement group, several makers' fills (deduplicate by trade id and order id); a FAILED
        trade can still be CONFIRMED."""
        x, c = live()
        trades = [N(id="t1", status="CONFIRMED", matched_at=None, maker_orders=[N(order_id="0xa", matched_amount="4")]),
                  N(id="t1", status="CONFIRMED", matched_at=None, maker_orders=[N(order_id="0xb", matched_amount="6")]),
                  N(id="t1", status="CONFIRMED", matched_at=None, maker_orders=[N(order_id="0xa", matched_amount="4")]),
                  N(id="t2", status="FAILED", matched_at=None, maker_orders=[N(order_id="0xc", matched_amount="5")]),
                  N(id="t2", status="CONFIRMED", matched_at=None, maker_orders=[N(order_id="0xc", matched_amount="5")]),
                  N(id="t3", status="FAILED", matched_at=None, maker_orders=[N(order_id="0xd", matched_amount="2")])]
        c.list_account_trades = lambda market: _Paginator(trades)
        self.assertEqual(await x.fills("0xm"), {"0xa": D("4"), "0xb": D("6"), "0xc": D("5")})   # was: 0xb lost, 0xc failed
        self.assertEqual(x.failed_fills("0xm"), {"0xd": D("2")})


class AllowanceTest(unittest.IsolatedAsyncioTestCase):
    """From 12-29 the CLOB accepts only the maximum pUSD allowance: an order is refused under any other, even one that
    covers it."""

    async def test_an_allowance_not_the_maximum_is_said_once_a_day(self):
        e, clock, pub, x = make_engine()
        pub.list_window("btc", T0 + 1800)
        x.allowances = {STANDARD_EXCHANGE.lower(): 10 ** 12}   # $1,000,000: covers every order, still not the maximum
        await tick(e)
        await tick(e, 30)                                         # read with the balance, once the listings are known
        said = [n for n in e.notes if "授权额度不是最大" in n]
        self.assertEqual(len(said), 1)
        self.assertIn("$1,000,000.00", said[0])
        self.assertIn("12-29", said[0])
        self.assertIn("⚠️ pUSD 授权额度不是最大", e.check_text())
        await tick(e, 60)
        e2, *_ = make_engine(ledger=e.ledger, clock=clock, exchange=x, public=pub)   # a deploy restarts: not said again
        await tick(e2, 60)
        self.assertEqual(len([n for n in e.notes + e2.notes if "授权额度不是最大" in n]), 1)
        clock.advance(eng.ALLOWANCE_NOTE_S)
        await tick(e2)
        self.assertEqual(len([n for n in e2.notes if "授权额度不是最大" in n]), 1)   # the next day

    async def test_the_maximum_is_shown_in_the_check(self):
        e, clock, pub, x = make_engine()
        pub.list_window("btc", T0 + 1800)
        x.allowances = {STANDARD_EXCHANGE.lower(): MAX}
        await tick(e)
        await tick(e, 30)
        self.assertEqual(e.allowance_problem(), "")
        self.assertFalse(any("授权额度不是最大" in n for n in e.notes))
        x.live = True                                             # the check line of a live account
        try:
            self.assertIn("✅ pUSD 授权：最大额度", e.check_text())
        finally:
            x.live = False

    async def test_a_refusal_for_exchange_v3s_allowance_holds_the_v2_markets_alone(self):
        e, clock, pub, x = make_engine()
        start = T0 + 1800
        btc, eth = mk.slug_of("btc", start), mk.slug_of("eth", start)
        v2_window(pub, "btc", start)
        pub.list_window("eth", start)
        x.v2_allowance = D(10 ** 9)                               # approved, but not to the maximum
        x.allowances = {STANDARD_EXCHANGE.lower(): MAX, V2_EXCHANGE.lower(): 10 ** 15}
        refuse_window(x, btc, "not_enough_allowance", V2_SPENDER)
        await tick(e)
        self.assertEqual(e.hold(), "")                            # the old markets go on
        self.assertEqual({q["slug"] for q in quotes(e, phase="active")}, {eth})
        self.assertIn("ExchangeV3", e.v2_blocked())
        self.assertIn("⛔ V2 市场：不挂", e.check_text())
        self.assertFalse(any(q.get("counted") for q in quotes(e, btc)))   # not the window's doing
        sent = len(x.placed)
        await tick(e, 60)
        self.assertFalse(any(spec.ref.startswith(btc) for spec in x.placed[sent:]))
        x.allowances[V2_EXCHANGE.lower()] = MAX                   # approved in full on the website
        await tick(e, 60)
        self.assertEqual(e.v2_blocked(), "")
        self.assertIn(btc, {q["slug"] for q in quotes(e, phase="active")})

    async def test_a_refusal_for_the_old_exchanges_allowance_holds_every_market(self):
        e, clock, pub, x = make_engine()
        start = T0 + 1800
        btc, eth = mk.slug_of("btc", start), mk.slug_of("eth", start)
        pub.list_window("btc", start)
        pub.list_window("eth", start + 300)
        refuse_window(x, btc, "not_enough_allowance", OLD_SPENDER)
        await tick(e)
        self.assertIn("授权", e.hold())                           # was: the window's own refusal, the others placed
        self.assertNotIn(mk.slug_of("eth", start + 300), {spec.ref.split("#")[0] for spec in x.placed})
        self.assertFalse(any(q.get("counted") for q in quotes(e, btc)))


class SharedFundsTest(unittest.IsolatedAsyncioTestCase):
    """NEX checks an order against the balance less the account's other open orders (its refusal's "required amount"
    counts them): the windows no longer each have the whole balance."""

    def setup(self, balance="40"):
        e, clock, pub, x = make_engine(balance=balance)
        starts = [T0 + 1800, T0 + 2100, T0 + 2400]
        pub.list_range(["btc", "eth"], starts)
        return e, clock, pub, x, starts

    async def test_a_refusal_counting_the_accounts_orders_shares_the_balance(self):
        e, clock, pub, x, starts = self.setup()
        last = mk.slug_of("eth", starts[-1])
        refuse_window(x, last, "not_enough_balance", "not enough balance / allowance: balance: 40, required amount: 53.9")
        await tick(e)
        self.assertTrue(e.funds_shared())                         # 5 windows rest ($49): more than the $40 balance
        self.assertEqual(len([n for n in e.notes if "按整个账户核对余额" in n]), 1)
        self.assertIn("ℹ️ 资金：交易所按整个账户核对余额", e.check_text())
        for _ in range(3):                                        # the balance's hold over: no room left to place it
            await tick(e, eng.BALANCE_HOLD_S)
        self.assertNotIn(last, {q["slug"] for q in quotes(e, phase="active")})   # was: placed again, refused again
        self.assertIn("场等余额（交易所按整个账户核对余额", e.budget_note)
        e2, *_ = make_engine(ledger=e.ledger, clock=e.clock, exchange=x, public=pub)   # kept across a restart
        self.assertTrue(e2.funds_shared())
        clock.advance(eng.FUNDS_SHARED_S)
        self.assertFalse(e2.funds_shared())                       # checked afresh after a day

    async def test_the_soonest_windows_go_first_and_the_later_wait_for_room(self):
        e, clock, pub, x, starts = self.setup()
        last = mk.slug_of("eth", starts[-1])
        refuse_window(x, last, "not_enough_balance", "not enough balance / allowance: balance: 40, required amount: 53.9")
        await tick(e)
        await tick(e, eng.BALANCE_HOLD_S)
        self.assertNotIn(last, {q["slug"] for q in quotes(e, phase="active")})
        clock.t = starts[0] - e.s.cancel_s + 1                    # the first windows' cancels make room
        for _ in range(4):
            await tick(e, 6)
        self.assertIn(last, {q["slug"] for q in quotes(e, phase="active")})
        self.assertLessEqual(e.reserved(), D("40"))

    async def test_a_refusal_counting_this_market_alone_keeps_each_market_on_its_own(self):
        e, clock, pub, x, starts = self.setup()
        last = mk.slug_of("eth", starts[-1])
        refuse_window(x, last, "not_enough_balance", "not enough balance / allowance: balance: 40, required amount: 4.9")
        await tick(e)
        self.assertFalse(e.funds_shared())


class OrderLimitTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_open_order_limit_is_learnt_and_kept_under(self):
        e, clock, pub, x = make_engine()
        starts = [T0 + 1800 + 300 * i for i in range(4)]
        pub.list_range(["btc"], starts)
        refuse_window(x, mk.slug_of("btc", starts[-1]), "open_order_limit", "open order limit reached")
        await tick(e)
        self.assertEqual(e.order_limit["limit"], 6)               # the three windows' orders resting then
        self.assertEqual(json.loads(e.ledger.get("order_limit"))["limit"], 6)
        self.assertEqual(len([n for n in e.notes if "挂单数到了上限" in n]), 1)
        self.assertIn("ℹ️ 挂单数：交易所的上限按 6 张算", e.check_text())
        self.assertFalse(any(q.get("counted") for q in quotes(e, mk.slug_of("btc", starts[-1]))))
        pub.list_range(["btc"], [T0 + 1800 + 300 * i for i in range(4, 8)])
        sent = len(x.placed)
        for _ in range(3):
            await tick(e, 30)
        self.assertEqual(len(x.placed), sent)                     # was: placed again and again, refused each time
        clock.t = starts[1] - e.s.cancel_s + 1                    # two windows' cancels: room for one more
        for _ in range(4):
            await tick(e, 6)
        self.assertLessEqual(e.open_count(), 6 - eng.ORDER_LIMIT_MARGIN)
        self.assertGreater(len(x.placed), sent)
        e2, *_ = make_engine(ledger=e.ledger, clock=clock, exchange=x, public=pub)
        self.assertEqual(e2.order_limit["limit"], 6)              # kept across a restart
        clock.advance(eng.ORDER_LIMIT_KEEP_S)
        self.assertIsNone(e2.slots())                             # then tried anew


class OpenOrdersOnlyTest(unittest.IsolatedAsyncioTestCase):
    """NEX's order reads answer for open orders only: an order off the book has no record, whatever ended it."""

    async def unknown_order(self, filled):
        e, clock, pub, x = make_engine()
        e.id_is_hash = True
        start = T0 + 1800
        m = pub.list_window("btc", start)
        await tick(e)
        (q,) = quotes(e, m["slug"])
        o = q["orders"]["up"]
        row = x.book.pop(o["id"])
        e.by_id.pop(o["id"])
        h = "0x" + "ee" * 32
        o.update(state="unknown", id="", hash=h, sent=clock.t)   # its answer lost; placed, then eaten
        e.save(q)
        x.gone[h] = Row(h, row.asset, m["conditionId"], "BUY", row.price, row.size, D(filled), "MATCHED")
        no_record_of(x, h)
        for _ in range(16):
            await tick(e, 10)
        return e, q, o, x

    async def test_an_unknown_order_found_in_the_trades_is_not_given_up(self):
        """Its answer lost, the order placed and eaten, it has no record on NEX: was given up as never placed, what it
        bought left out of the record (and of the exposure)."""
        for filled in ("10", "3"):
            e, q, o, x = await self.unknown_order(filled)
            self.assertEqual((o["state"], o["filled"], o["id"]), ("final", filled, "0x" + "ee" * 32))   # was: not_found
            self.assertIn("按成交记录：有成交", o["note"])
            self.assertEqual(e.exposure(), D(filled) * D("0.49"))

    async def test_an_unknown_order_not_in_the_trades_is_given_up(self):
        e, q, o, x = await self.unknown_order("0")
        self.assertEqual(o["state"], "not_found")
        self.assertIn("成交记录里也没有", o["note"])
        self.assertTrue(o.get("by_trades"))                       # read again at settlement: a fill listed late is added

    async def test_three_windows_gone_without_a_record_in_a_minute_are_a_stop(self):
        """The website's 取消所有 on NEX: the cancelled orders have no record, and no fills. Was: each window withdrawn on
        its own and quoted again, the bot not paused."""
        e, clock, pub, x = make_engine()
        starts = [T0 + 1800 + 300 * i for i in range(3)]
        pub.list_range(["btc"], starts)
        await tick(e)
        ups = [q["orders"]["up"]["id"] for q in quotes(e)]
        x.cancel_elsewhere(ups)
        no_record_of(x, *ups)
        for _ in range(eng.SHORT_READS + 3):
            await tick(e, eng.SHORT_READ_S)
        self.assertTrue(e.paused)
        self.assertIn(eng.EXTERNAL_WHY, e.hold())
        self.assertTrue(all("被别处成批撤掉（查不到记录）" in q["reason"] for q in quotes(e) if q["start"] in starts and q["attempt"] == 0))
        self.assertIn("交易所状态 查不到记录", e.pause_note["detail"])
        self.assertFalse(any(q.get("counted") for q in quotes(e)))

    async def test_orders_gone_after_buying_some_are_not_a_stop(self):
        """Gone with no record after buying some: more likely eaten, its last fills not listed yet, than cancelled. Each
        window withdrawn as before; the bot not paused for them."""
        e, clock, pub, x = make_engine()
        starts = [T0 + 1800 + 300 * i for i in range(3)]
        pub.list_range(["btc"], starts)
        await tick(e)
        ups = [q["orders"]["up"]["id"] for q in quotes(e)]
        for oid in ups:
            x.fill(oid, D("3"))
        x.cancel_elsewhere(ups)
        no_record_of(x, *ups)
        for _ in range(eng.SHORT_READS + 3):
            await tick(e, eng.SHORT_READ_S)
        self.assertFalse(e.paused)
        self.assertTrue(all("交易所查不到记录（成交 3 份）" in q["reason"] for q in quotes(e) if q["attempt"] == 0))


class FailedTradesTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_failed_trade_is_waited_for_and_kept_once_confirmed(self):
        e, clock, pub, x = make_engine()
        m = pub.list_window("btc", T0 + 1800)
        await tick(e)
        (q,) = quotes(e, m["slug"])
        oid = q["orders"]["up"]["id"]
        x.fill(oid, D("10"))
        clock.t = T0 + 1800 - e.s.cancel_s
        await tick(e)
        await tick(e, 6)
        log = x.fill_log.pop(oid)                                 # FAILED on chain for now
        x.failed_log[oid] = D("10")
        pub.results[m["slug"]] = {**m, "closed": True, "outcomePrices": '["1", "0"]'}
        clock.t = T0 + 1800 + 400
        await e.settle_pass()
        self.assertEqual((q["phase"], q["orders"]["up"]["filled"]), ("closed", "10"))   # was: taken out at once
        x.failed_log.pop(oid)                                     # NEX retried it: CONFIRMED
        x.fill_log[oid] = log
        clock.advance(eng.FAILED_RETRY_S)
        await e.settle_pass()
        self.assertEqual((q["phase"], q["orders"]["up"]["filled"]), ("settled", "10"))
        self.assertAlmostEqual(q["pnl"], 10 * (1 - 0.49))
        self.assertFalse(any("链上失败" in t for _, t in e.errors))


class AccountRefusalsTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_frozen_account_holds_every_market(self):
        e, clock, pub, x = make_engine()
        start = T0 + 1800
        pub.list_window("btc", start)
        pub.list_window("eth", start + 300)
        refuse_window(x, mk.slug_of("btc", start), "account_frozen", "account is frozen")
        await tick(e)
        self.assertIn("冻结", e.hold())
        self.assertNotIn(mk.slug_of("eth", start + 300), {spec.ref.split("#")[0] for spec in x.placed})

    async def test_too_much_matching_work_is_the_windows_own(self):
        e, clock, pub, x = make_engine()
        start = T0 + 1800
        btc = mk.slug_of("btc", start)
        pub.list_window("btc", start)
        refuse_window(x, btc, "match_work_limit", "order exceeded the matching work limit")
        await tick(e)
        self.assertTrue(quotes(e, btc)[0].get("counted"))         # counted: not placed again and again
        self.assertEqual(e.hold(), "")


if __name__ == "__main__":
    unittest.main()

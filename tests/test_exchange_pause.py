"""12-15 23:37, the page: "暂不新挂：接口冷却中（trading_disabled：前一批被拒，没发，还有 18 秒）", read as a rate limit.
It was the exchange itself: every 5-minute window of BTC and ETH live between 23:25 and 00:00 (Beijing) kept one price
for its whole life (the public price history), 41 minutes without a trade; the bot's orders were answered 503
"trading is disabled". The bot waited a flat 30 s at each refusal and said neither what the exchange had said nor that
it was not a limit. Now: asked again after 2, 4, 8, 16, 30 s (what the exchange names, a Retry-After, first), said as
the exchange's pause with its own words, once when it begins and once when it is over, one entry in 🧾 拒单."""
import asyncio
import unittest

from helpers import T0, Clock, FakePublic, drain, make_engine, settings, unpark

try:
    from polymarket import RateLimitError, RequestRejectedError
except ImportError:  # the SDK is in the image (requirements.lock); a light checkout without it skips this suite
    raise unittest.SkipTest("polymarket-client is not installed") from None
from test_exchange import accepted, live, pairs
from test_live_e2e import FakeClob, adapter

import preopen.markets as mk
from preopen import exchange, refusals, web
from preopen.exchange import PAUSE_CODES, PAUSE_WAITS

DISABLED = "trading is disabled"


def disabled() -> RequestRejectedError:
    return RequestRejectedError(DISABLED, status=503)


class WaitTest(unittest.IsolatedAsyncioTestCase):
    async def test_each_refusal_in_a_row_waits_longer_and_an_accepted_order_starts_afresh(self):
        x, c = live()
        got = []
        for _ in range(7):
            c.answers = [disabled()]
            out = await x.place(pairs(2))
            got.append(out[0].wait)
            self.assertEqual({(r.status, r.code, r.sent) for r in out}, {("not_sent", "trading_disabled", True)})
        self.assertEqual(got, [2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 30.0])          # was: 30 s every time
        self.assertEqual(tuple(got[:5]), PAUSE_WAITS)
        c.answers = [[accepted("0x" + "01" * 32), accepted("0x" + "02" * 32)]]
        self.assertEqual({r.status for r in await x.place(pairs(2))}, {"open"})
        c.answers = [disabled()]
        self.assertEqual((await x.place(pairs(2)))[0].wait, 2.0)                # the next pause: from the shortest
        c.answers = [disabled()]
        self.assertEqual((await x.place(pairs(2)))[0].wait, 4.0)
        x._paused_at -= exchange.PAUSE_FORGOTTEN_S + 1                           # none for a quarter of an hour, and no
        c.answers = [disabled()]                                                 # order accepted since: a new pause too
        self.assertEqual((await x.place(pairs(2)))[0].wait, 2.0)

    async def test_what_the_exchange_names_goes_first(self):
        x, c = live()
        c.answers = [RequestRejectedError("restarting", status=425, restriction="restarting", retry_after=1)]
        self.assertEqual((await x.place(pairs(2)))[0].wait, 1.0)                # a restart: its Retry-After
        c.answers = [RequestRejectedError("post only mode", status=503, code="post_only_mode", restriction="post_only", retry_after=45)]
        self.assertEqual((await x.place(pairs(2)))[0].wait, 45.0)
        c.answers = [RequestRejectedError("restarting", status=425, restriction="restarting")]
        self.assertEqual((await x.place(pairs(2)))[0].wait, 8.0)                # none named: the third in a row
        c.answers = [RequestRejectedError("Trading is currently cancel-only", status=503, restriction="cancel_only")]
        self.assertEqual((await x.place(pairs(2)))[0].wait, 16.0)

    async def test_the_key_refused_and_a_rate_limit_wait_as_before(self):
        x, c = live()
        c.answers = [RequestRejectedError("unauthorized", status=401)]
        out = await x.place(pairs(2))
        self.assertEqual((out[0].code, out[0].wait), ("auth", 60.0))
        c.answers = [RateLimitError("slow down", retry_after=7)]
        out = await x.place(pairs(2))
        self.assertEqual((out[0].code, out[0].wait), ("rate_limited", 7.0))
        c.answers = [disabled()]
        self.assertEqual((await x.place(pairs(2)))[0].wait, 2.0)                # neither counted as the exchange's pause
        self.assertNotIn("auth", PAUSE_CODES)
        self.assertNotIn("rate_limited", PAUSE_CODES)

    async def test_an_order_kept_back_says_what_the_exchange_said(self):
        x, c = live()
        c.answers = [disabled()]
        out = await x.place(pairs(20))                                           # two requests: the second is not sent
        self.assertEqual(len(c.posted), 1)
        first, kept = out[0], out[-1]
        self.assertEqual(first.message, f"下单被拒（503 trading_disabled）：{DISABLED}")
        self.assertEqual((kept.status, kept.sent, kept.wait, kept.code), ("not_sent", False, 2.0, "trading_disabled"))
        self.assertEqual(kept.message, f"前一批被拒，没发：下单被拒（503 trading_disabled）：{DISABLED}")   # was: "前一批被拒，没发"
        c.answers = [disabled()]
        out = await x.place(pairs(2))
        self.assertEqual(out[0].message, f"下单被拒（503 trading_disabled，连续第 2 次）：{DISABLED}")

    async def test_what_waits_behind_a_refused_request_says_it_too(self):
        x, c = live()
        gate = asyncio.Event()
        real = c.post_orders

        async def post_orders(orders):
            await gate.wait()                                                    # the first request is out...
            return await real(orders)
        c.post_orders = post_orders
        c.answers = [disabled()]
        one = asyncio.create_task(x.place(pairs(2)))
        await asyncio.sleep(0.01)
        two = asyncio.create_task(x.place(pairs(4)[2:]))                         # ...when another window's orders arrive
        await asyncio.sleep(0.01)
        gate.set()
        a, b = await asyncio.gather(one, two)
        self.assertEqual(len(c.posted), 1)
        self.assertEqual({r.sent for r in a}, {True})
        self.assertEqual({(r.sent, r.message) for r in b},
                         {(False, f"前一批被拒，没发：下单被拒（503 trading_disabled）：{DISABLED}")})


class Halted(FakeClob):
    """A CLOB that takes no new order while `words` is set, as on 12-15."""

    def __init__(self, clock):
        super().__init__(clock)
        self.words = ""
        self.asked = 0

    async def post_orders(self, orders):
        self.asked += 1
        if self.words:
            raise RequestRejectedError(self.words, status=503)
        return await super().post_orders(orders)


class PauseTest(unittest.IsolatedAsyncioTestCase):
    def engine(self, windows=3, **env):
        clock = Clock()
        fake, pub = Halted(clock), FakePublic(clock)
        s = settings(**env)
        e = make_engine(s, clock=clock, exchange=adapter(fake, s), public=pub)[0]
        for m in (pub.list_window(coin, start) for coin in ("btc", "eth") for start in mk.window_starts(clock.t, s)[:windows]):
            fake.know(m)
        return e, clock, fake

    async def again(self, e, clock):
        """The cooldown waited out, the windows it held tried again."""
        clock.advance(max(0.0, e.cooldown_until - clock.t) + 0.1)
        await e.account_once()                                                   # the account read, as its loop does
        unpark(e)
        await drain(e)

    async def test_the_exchanges_pause_is_said_as_one_with_its_words_and_waited_out_by_steps(self):
        e, clock, fake = self.engine()
        await e.account_once()
        await e.discover()
        fake.words = DISABLED
        began = clock.t
        slugs = [e.queue.get_nowait()[-1] for _ in range(e.queue.qsize())]
        for slug in slugs:
            e.queued.discard(slug)
        await asyncio.gather(*(e.process(slug) for slug in slugs))               # six windows at once: one request
        self.assertEqual(fake.asked, 1)
        self.assertEqual(e.cooldown_reason, f"交易所暂停了交易，原话：{DISABLED}")   # was: "trading_disabled：前一批被拒，没发"
        self.assertEqual(e.hold(), f"交易所暂停收新单（交易所暂停了交易，原话：{DISABLED}），2 秒后自动再试")   # was: 接口冷却中（…还有 30 秒）
        self.assertTrue(e.report()["cooldown_pause"])
        said = [t for t in e.notes if "交易所暂停收新单" in t]
        self.assertEqual(len(said), 1, e.notes)
        self.assertIn("不是限流，也不是这个账户的问题", said[0])
        self.assertIn(f"原话：{DISABLED}", said[0])
        self.assertFalse(any("接口冷却" in t for t in e.notes))
        waited = []
        for _ in range(6):
            await self.again(e, clock)
            waited.append(round(e.cooldown_until - clock.t))
        self.assertEqual(waited, [4, 8, 16, 30, 30, 30])                         # was: 30 at every one
        self.assertEqual(fake.asked, 7)                                          # one request a round: the rest held
        self.assertEqual(len([t for t in e.notes if "交易所暂停收新单" in t]), 1)   # said once, not at every try
        self.assertEqual(len([t for _, t in e.errors if "交易所暂停收新单" in t]), 1)   # 最近的问题: one line
        lasted = clock.t - began
        self.assertGreater(lasted, 60)
        self.assertIn(f"），已停 {mk.span(lasted)}，30 秒后自动再试", e.hold())
        check = e.check_text().splitlines()
        self.assertTrue(check[1].startswith("⛔ 暂不新挂：交易所暂停收新单（") or any(
            t.startswith("⛔ 暂不新挂：交易所暂停收新单（") for t in check), check[:3])
        line = next(t for t in check if t.startswith("⚠️ 交易所暂停收新单"))
        self.assertTrue(line.startswith(f"⚠️ 交易所暂停收新单（不是限流）：交易所暂停了交易，原话：{DISABLED}（已停 "), line)
        self.assertIn("已挂的单留在盘口，撤单照常按时发", line)
        self.assertFalse(any(q["phase"] == "active" for q in e.ledger.rows.values()))
        # 🧾 拒单: one entry for the whole pause, with its span and how many requests
        (entry,) = [x for x in e.refusal_log if x["code"] == "trading_disabled"]
        self.assertEqual((entry["times"], entry["windows"], entry["at"]), (7, 6, round(began, 2)))
        (group,) = refusals.summary(e.refusal_log, clock.t, 1)
        self.assertEqual((group["code"], group["count"], group["title"]), ("trading_disabled", 7, "交易所暂停了交易"))
        self.assertIn(f"{mk.hms(began)}～{mk.hms(entry['until'])} 一直被拒（{mk.span(entry['until'] - began)}，自动试了 7 次）", group["evidence"])
        self.assertNotIn("同时下单太多", group["evidence"])
        self.assertIn("不是限流", group["why"])
        text = refusals.text(e.refusal_log, clock.t, 1)
        self.assertIn("交易所暂停了交易 × 7", text)
        self.assertIn("共 7 次，1 种原因", text)
        # the exchange takes orders again: they rest at the next try, and it is said once, with the times
        last = e.pause_last
        fake.words = ""
        await self.again(e, clock)
        self.assertEqual(len([q for q in e.ledger.rows.values() if q["phase"] == "active"]), 6)
        self.assertEqual(e.hold(), "")
        done = [t for t in e.notes if "交易所恢复收新单了" in t]
        self.assertEqual(len(done), 1, e.notes)
        self.assertEqual(done[0], f"✅ 交易所恢复收新单了：{mk.hms(began)} 到 {mk.hms(last)} 一直被拒（{mk.span(last - began)}），"
                                  f"{mk.hms(clock.t)} 挂上了第一张单，机器人已继续挂单")
        self.assertEqual((e.pause_since, e.pause_last), (0.0, 0.0))
        self.assertFalse(e.report()["cooldown_pause"])
        fake.words = DISABLED                                                     # the next pause: from two seconds again
        e2 = e
        for m in (e2.pub.list_window("btc", mk.window_starts(clock.t, e2.s)[4]),):
            fake.know(m)
        await e2.discover()
        await drain(e2)
        self.assertEqual(round(e2.cooldown_until - clock.t), 2)

    async def test_a_restart_of_a_second_is_waited_out_and_not_announced_as_a_recovery(self):
        e, clock, fake = self.engine(windows=1)
        await e.account_once()
        await e.discover()
        real = fake.post_orders
        calls = []

        async def post_orders(orders):
            calls.append(len(orders))
            if len(calls) == 1:
                raise RequestRejectedError("matching engine is restarting", status=425, restriction="restarting", retry_after=1)
            return await real(orders)
        fake.post_orders = post_orders
        await drain(e)
        self.assertEqual(round(e.cooldown_until - clock.t), 1)
        self.assertIn("交易所暂停收新单（交易所撮合引擎在重启（425），原话：matching engine is restarting），1 秒后自动再试", e.hold())
        await self.again(e, clock)
        self.assertEqual(len([q for q in e.ledger.rows.values() if q["phase"] == "active"]), 2)
        self.assertFalse(any("恢复收新单" in t for t in e.notes))                  # a refusal or two: not worth a message
        self.assertEqual(e.pause_since, 0.0)

    async def test_a_rate_limit_is_still_said_as_a_cooldown(self):
        e, clock, fake = self.engine(windows=1)
        await e.account_once()
        await e.discover()
        fake.answers = ["429"]
        await drain(e)
        self.assertTrue(e.hold().startswith("接口冷却中（rate_limited："), e.hold())
        self.assertFalse(e.report()["cooldown_pause"])
        self.assertEqual(e.pause_since, 0.0)
        self.assertFalse(any("交易所暂停收新单" in t for t in e.notes))

    def test_every_pause_code_is_explained_and_the_page_does_not_call_it_a_cooldown(self):
        for code in PAUSE_CODES:
            title, why, action = refusals.explain(code)
            self.assertNotEqual((title, why, action), refusals.DEFAULT, code)
            self.assertIn(code, refusals.ACCOUNT_WIDE)
        self.assertIn("先隔 2 秒，连续被拒就 4、8、16、30 秒地加长", refusals.explain("trading_disabled")[2])
        self.assertIn('d.cooldown_pause ? "交易所暂停收新单（不是限流；已挂的单不受影响）" : "接口冷却"', web.PAGE)


if __name__ == "__main__":
    unittest.main()

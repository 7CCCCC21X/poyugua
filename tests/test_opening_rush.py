"""12-06: "⚠️ 接口冷却 1 秒 / 2 秒：rate_limited：下单被限流（429）" on Telegram every ten minutes all day, and twice
"连续 10 次 invalid token id". The 429s came at the markets' openings: the moment the exchange announces a new market
hundreds of other bots' orders land, and the bot's first order, 3 s after it saw the market accepting, lands among them
(engine.OPENING_RUSH_S). Such a 429 is waited out as the exchange asks and counted (🩺, 🧾), not sent; one of the bot's
own pace, of another program on the signer, or away from the openings still is; a window still not resting a minute
after its opening is said once, and again when it rests."""
import time
import unittest
from types import SimpleNamespace

from helpers import T0, drain, make_engine, settings, unpark

from preopen import engine as eng
from preopen import markets as mk
from preopen import refusals
from preopen.exchange import LiveExchange, Placed

WORDS = "下单被限流（429）：Request to https://clob.polymarket.com/orders was rate limited"


def quotes(e, phase=None):
    return [q for q in e.ledger.rows.values() if phase is None or q["phase"] == phase]


async def opened(e, clock, pub, coins=("btc", "eth"), start=T0 + 1800):
    """Fresh listings seen opening (the CLOB's own flag) and their settle waited: the next pass sends their first orders."""
    for coin in coins:
        m = pub.list_window(coin, start, created=clock.t - 80, accepting=None, active=False)
        pub.not_accepting.add(m["conditionId"])
    await e.account_once()
    await e.discover()
    await drain(e)
    pub.not_accepting.clear()
    unpark(e)
    await drain(e)
    clock.advance(eng.OPEN_SETTLE_S)
    return [mk.slug_of(coin, start) for coin in coins]


def limited_once(x, kind="elsewhere", wait=2.0):
    """The next order request answered 429 (Retry-After `wait`), recorded as the live adapter records it (note_limited's
    kind: "elsewhere" another limiter of the exchange's, "own" the bot's own pace, "signer" another program on the key)."""
    real = x.place
    if not hasattr(x, "limited"):
        x.limited = []
        x.last_limited = lambda: x.limited[-1] if x.limited else None

    async def place(specs, on_signed=None):
        x.place = real
        x.limited.append({"at": time.time(), "orders": len(specs), "kind": kind})
        return [Placed(spec.ref, "not_sent", code="rate_limited", message=WORDS, wait=wait) for spec in specs]
    x.place = place


class OpeningRushTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_429_at_an_opening_is_waited_out_and_counted_not_sent(self):
        e, clock, pub, x = make_engine()
        slugs = await opened(e, clock, pub)
        limited_once(x, "elsewhere", 2.0)
        unpark(e)
        await drain(e)
        self.assertEqual(quotes(e), [])
        self.assertIn("接口冷却", e.hold_note)                       # held, and tried again as the wait ends, as before
        self.assertFalse(any("接口冷却" in text for text in e.notes))   # not sent
        self.assertFalse(any("接口冷却" in text for _, text in e.errors))   # nor among the check's problems
        self.assertTrue(x.limited[-1]["rush"])                         # marked on the adapter's record of it
        (entry,) = [r for r in e.refusal_log if r["code"] == "rate_limited"]
        self.assertTrue(entry["rush"])
        (group,) = refusals.summary(e.refusal_log, clock.t, 24)        # /rejects: its own cause, named as it is
        self.assertEqual((group["code"], group["title"]), (refusals.RUSH, "开盘限流（429）"))
        self.assertIn("不推送", group["action"])
        self.assertIn("开盘限流（429）", refusals.text(e.refusal_log, clock.t, 24))
        self.assertEqual(refusals.table(e.refusal_log)[1][3], "开盘限流（429）")   # the workbook's 拒单 sheet
        self.assertNotIn("最近 1 小时拒单", e.check_text())             # not a refusal to look into
        self.assertEqual(e.report()["refusals"], [])                   # nor among the page's alerts
        clock.advance(2.0 + eng.WAIT_MARGIN_S)
        unpark(e)
        await drain(e)
        self.assertEqual({q["slug"] for q in quotes(e, "active")}, set(slugs))   # both rest on the retry
        self.assertEqual([t for t in e.notes if not t.startswith("📒")], [])     # the day's record aside: nothing said
        summary, = e.openings_summary()
        self.assertTrue(summary.startswith("最近 2 场开放（开放后 0.6 秒发第一张单）："), summary)
        self.assertIn("1 场先被开盘限流（429）、等 1～2 秒重发挂上", summary)
        self.assertIn("1 场第一次就挂上", summary)                      # held by the cooldown, sent as it ended
        self.assertIn(summary, e.check_text())

    async def test_a_429_away_from_the_openings_or_of_the_bots_own_pace_is_said(self):
        e, clock, pub, x = make_engine()
        await opened(e, clock, pub)
        clock.advance(eng.OPENING_RUSH_S + 1)                          # the opening long past
        limited_once(x, "elsewhere", 1.0)
        unpark(e)
        await drain(e)
        self.assertEqual(len([t for t in e.notes if "接口冷却 1 秒" in t]), 1)
        (said,) = [t for t in e.notes if "接口冷却" in t]               # why it is said, and whose doing it was
        self.assertTrue(said.endswith(f"（离最近一场开放 {clock.t - e.last_opened:.0f} 秒；私钥额度够用，是交易所另一道限流）"), said)
        self.assertFalse(x.limited[-1]["rush"])
        self.assertNotIn("rush", e.refusal_log[-1])
        self.assertEqual(refusals.summary(e.refusal_log, clock.t, 24)[0]["code"], "rate_limited")
        self.assertIn("最近 1 小时拒单 1 次：下单太快被限流（429）", e.check_text())
        for kind in ("own", "signer"):                                 # at an opening, but the bot's pace or another program
            e, clock, pub, x = make_engine()
            await opened(e, clock, pub)
            limited_once(x, kind, 1.0)
            unpark(e)
            await drain(e)
            self.assertEqual(len([t for t in e.notes if "接口冷却" in t]), 1, kind)
            self.assertFalse(x.limited[-1]["rush"], kind)
            (said,) = [t for t in e.notes if "接口冷却" in t]
            self.assertIn("（离最近一场开放 ", said)
            self.assertIn({"own": "本程序自己发得太密，已自动减速）", "signer": "：可能有别的程序在用同一把私钥下单）"}[kind], said)

    async def test_the_pace_line_counts_the_rush_apart(self):
        x = LiveExchange(settings())
        now = time.time()
        x.limited.extend([{"at": now - 30, "orders": 2, "kind": "elsewhere", "rush": True, "remaining": 58.0},
                          {"at": now - 20, "orders": 2, "kind": "unreported", "rush": True},
                          {"at": now - 4000, "orders": 2, "kind": "elsewhere", "rush": True}])   # over an hour ago
        self.assertIs(x.last_limited(), x.limited[-1])
        status = x.rate_status()
        self.assertEqual((status["limited_hour"], status["rush_hour"], status["kinds"], status["last"]), (0, 2, {}, None))
        self.assertEqual(refusals.rate_note(status), "")
        x.limited.append({"at": now - 10, "orders": 3, "kind": "unreported", "own_left": 60.0, "burst": 60, "per_s": 40,
                          "own10": 3})
        status = x.rate_status()
        self.assertEqual((status["limited_hour"], status["rush_hour"], status["kinds"]), (1, 2, {"unreported": 1}))
        e = make_engine()[0]
        e.x.rate_status = lambda: {**status, "limited_hour": 0, "kinds": {}, "last_of": {}}
        line = next(t for t in e.check_text().splitlines() if "下单速度" in t)
        self.assertTrue(line.startswith("✅"), line)                    # the rush alone: nothing to look into
        self.assertIn("最近 1 小时开盘限流 2 次", line)
        self.assertIn("不是发太快，不推送", line)
        e.x.rate_status = lambda: status
        line = next(t for t in e.check_text().splitlines() if "下单速度" in t)
        self.assertTrue(line.startswith("⚠️"), line)
        self.assertIn("最近 1 小时被限流（429）1 次", line)

    async def test_a_window_not_resting_a_minute_after_its_opening_is_said_once_and_again_when_it_rests(self):
        e, clock, pub, x = make_engine()
        (btc,) = await opened(e, clock, pub, coins=("btc",))
        opening = e.listings[btc].opened
        real = x.place

        async def place(specs, on_signed=None):   # the matching engine does not know the token for 70 s
            if clock.t - opening < 70:
                return [Placed(spec.ref, "rejected", code="token_not_ready", message="invalid token id") for spec in specs]
            return await real(specs, on_signed)
        x.place = place
        for _ in range(45):
            await e.account_once()                                     # the account read, as the loop does
            unpark(e)
            await drain(e)
            clock.advance(2.0)
        late = [t for t in e.notes if "第一档还没挂上" in t]
        self.assertEqual(len(late), 1, e.notes)                        # once, however many tries went on
        self.assertIn(f"{mk.window_name('btc', T0 + 1800)} 开放 6", late[0])
        self.assertIn("交易所回 不认代币 ×", late[0])
        self.assertIn("挂上了再说一声", late[0])
        rested = [t for t in e.notes if "第一档挂上了" in t]
        self.assertEqual(len(rested), 1, e.notes)
        self.assertTrue(rested[0].startswith(f"✅ {mk.window_name('btc', T0 + 1800)} 第一档挂上了（开放后 7"), rested[0])
        self.assertEqual(len(quotes(e, "active")), 1)
        self.assertFalse(any("invalid token id" in t or "接口冷却" in t for t in e.notes))
        self.assertNotIn(btc, e.late_openings)
        said = len(e.notes)
        for _ in range(3):                                             # resting: nothing more said
            await e.account_once()
            unpark(e)
            await drain(e)
            clock.advance(2.0)
        self.assertEqual(len(e.notes), said)
        # a second late window within ten minutes: kept for /check, not sent, and so no "rested" line for it either
        e.late_openings["other"] = e.problem("另一场开放 61 秒了第一档还没挂上", key="opening-late")
        self.assertFalse(e.late_openings["other"])
        self.assertEqual(len(e.notes), said)

    async def test_ten_invalid_token_ids_are_kept_for_the_check_not_sent(self):
        e, clock, pub, x = make_engine()
        start = T0 + 1800
        m = pub.list_window("btc", start, version="v2")
        m["positionIds"] = [str(int(t) + 1) for t in __import__("json").loads(m["clobTokenIds"])]
        slug = m["slug"]
        await e.account_once()
        await e.discover()
        for i in range(eng.TOKEN_FAST_TRIES_V2):
            x.reject[f"{slug}#0@0/up"] = ("rejected", "token_not_ready")
            x.reject[f"{slug}#0@0/down"] = ("rejected", "token_not_ready")
            if i:
                e.enqueue(slug)
            await drain(e)
            for handle in list(e.timers.values()):
                handle.cancel()
            e.timers.clear()
        self.assertNotIn(slug, e.listings)                             # read afresh, as before
        self.assertTrue(any("重新读一遍" in text for _, text in e.errors))
        self.assertFalse(any("invalid token id" in text for text in e.notes))

    def test_the_openings_in_one_line(self):
        e = make_engine()[0]
        self.assertEqual(e.openings_summary(), [])
        base = {"coin": "btc", "start": T0 + 3600, "version": "v2", "opened": T0, "delay": 3.0}
        e.openings = {"a": {**base, "tries": [(3.0, 3.1, "挂上")], "rested": 3.1, "ahead": (900, 640)},
                      "b": {**base, "tries": [(3.0, 3.1, "429 等1秒"), (4.2, 4.3, "挂上")], "rested": 4.3},
                      "c": {**base, "tries": [(3.0, 3.1, "不认代币"), (5.1, 5.2, "挂上")], "rested": 5.2},
                      "e": {**base, "tries": [(3.0, 3.1, "余额不足"), (5.1, 5.2, "挂上")], "rested": 5.2},
                      "d": {**base, "tries": [(3.0, 3.1, "429 等2秒")], "rested": None}}
        self.assertEqual(e.openings_summary(), [
            "最近 5 场开放（开放后 3 秒发第一张单）：1 场第一次就挂上，1 场先被开盘限流（429）、等 1～2 秒重发挂上，"
            "1 场先被拒成不认代币（invalid token id）后挂上，1 场被别的原因拒过后挂上，1 场还没挂上；开放到挂上中位 4.8 秒，"
            "挂上时同价排在前面中位 770 份（2 边读到）"])

    def test_a_listing_read_afresh_keeps_its_first_opening_on_the_timeline(self):
        e = make_engine()[0]
        first = SimpleNamespace(slug="btc-updown-5m-1", coin="btc", start=T0 + 3600, version="v2", opened=T0 + 100.0)
        e.note_opening(first, T0 + 103.0, T0 + 103.1, "不认代币")
        again = SimpleNamespace(**{**vars(first), "opened": T0 + 125.0})   # dropped after ten refusals, seen opening anew
        e.note_opening(again, T0 + 128.0, T0 + 128.1, "挂上")
        o = e.openings["btc-updown-5m-1"]
        self.assertEqual((o["opened"], o["tries"], o["rested"]), (T0 + 100.0, [(3.0, 3.1, "不认代币"), (28.0, 28.1, "挂上")], 28.1))
        e.note_opening(again, T0 + 200.0, T0 + 200.1, "不认代币")       # past the watch of the first opening: not kept
        self.assertEqual(len(o["tries"]), 2)


if __name__ == "__main__":
    unittest.main()

"""Since 12-17 a cancel-time change keeps the resting orders (their queue place) with the expiry they were signed with.
When that expiry comes before the new cancel time, the orders end on their own then: not a cancel made elsewhere (audit
8d4d4fb: on NEX, whose order reads answer for open orders only, three such windows read as the website's 取消所有 and
paused the bot), nor a clock behind the CLOB's; and a cancel past its time is waited on till the order's own expiry,
not the settings'."""
import unittest
from decimal import Decimal as D

from helpers import T0, make_engine, settings, tick
from test_nex import no_record_of

from preopen import engine as eng

OLD = {"PREOPEN_MARKETS": "btc,eth,sol", "PREOPEN_AHEAD_MINUTES": "60", "PREOPEN_CANCEL_SECONDS": "300",
       "PREOPEN_EXPIRY_SECONDS": "295", "PREOPEN_ENTRY_SECONDS": "450"}
LATER = dict(OLD, PREOPEN_CANCEL_SECONDS="60", PREOPEN_EXPIRY_SECONDS="55", PREOPEN_ENTRY_SECONDS="300")


class KeptOrdersEndOnTheirOwnTest(unittest.IsolatedAsyncioTestCase):
    async def kept(self, old, new, start=T0 + 1800):
        e, clock, pub, x = make_engine(settings(**old))
        pub.list_range(["btc", "eth", "sol"], [start])
        await tick(e)
        qs = [q for q in e.open_quotes() if q["start"] == start and q["phase"] == "active"]
        self.assertEqual(len(qs), 3)
        self.assertEqual(e.apply_settings(settings(**new)), 0)                  # kept, their queue place too
        return e, clock, x, qs, start

    async def test_kept_orders_ending_before_a_later_cancel_time_are_not_a_stop(self):
        e, clock, x, qs, start = await self.kept(OLD, LATER)
        clock.advance(start - 290 - clock.t)                                    # their own end (295 s before) passed
        ids = [o["id"] for q in qs for o in q["orders"].values()]
        x.cancel_elsewhere(ids)                                                 # off the book, no record (NEX)
        no_record_of(x, *ids)
        for _ in range(eng.SHORT_READS + 3):
            await tick(e, eng.SHORT_READ_S)
        self.assertFalse(e.paused)                                              # was: 被别处成批撤掉, paused, all cancelled
        self.assertNotIn(eng.EXTERNAL_WHY, e.hold() or "")
        for q in qs:
            self.assertEqual(q["phase"], "closed")
            self.assertIn("到了下单时定的到期时间（开场前 295 秒）", q["reason"])
            self.assertNotIn("被别处", q["reason"])
            self.assertFalse(q.get("counted"))                                  # no attempt charged

    async def test_gone_before_its_own_end_is_still_a_cancel_elsewhere(self):
        e, clock, x, qs, start = await self.kept(OLD, LATER)
        clock.advance(start - 299 - clock.t)                                    # before their own end
        ids = [o["id"] for q in qs for o in q["orders"].values()]
        x.cancel_elsewhere(ids)
        no_record_of(x, *ids)
        await tick(e)                                                           # seen gone then: before their own end
        for _ in range(eng.SHORT_READS + 3):
            await tick(e, eng.SHORT_READ_S)
        self.assertTrue(e.paused)
        self.assertIn(eng.EXTERNAL_WHY, e.hold())

    async def test_an_expired_row_at_its_own_end_is_not_a_slow_clock(self):
        """The old CLOB answers EXPIRED for it: before the cancel time, that read as this clock being behind."""
        e, clock, x, qs, start = await self.kept(OLD, LATER)
        e.clock_at = 123.0                                                      # checked: not asked again at once
        clock.advance(start - 290 - clock.t)
        for q in qs:
            for o in q["orders"].values():
                row = x.book.pop(o["id"])
                row.status = "EXPIRED"
                x.gone[o["id"]] = row
        for _ in range(3):
            await tick(e, 5)
        self.assertFalse(e.paused)
        self.assertFalse([text for _, text in e.errors if "时钟可能比交易所慢" in text])
        self.assertEqual(e.clock_at, 123.0)
        for q in qs:
            self.assertIn(q["phase"], ("closed", "settled"))                    # nothing bought: nothing to wait for
            self.assertIn("到了下单时定的到期时间（开场前 295 秒）", q["reason"])

    async def test_a_cancel_past_its_time_is_waited_on_till_the_orders_own_end(self):
        """Cancel time made earlier (60 s -> 300 s): the kept orders still end 30 s before the start; one whose cancel
        is not confirmed is in 待处理 till then (was: gone from it 5 s on, at the new expiry, while it rested)."""
        old = dict(OLD, PREOPEN_CANCEL_SECONDS="60", PREOPEN_EXPIRY_SECONDS="30", PREOPEN_ENTRY_SECONDS="300")
        e, clock, x, qs, start = await self.kept(old, OLD)
        real = x.cancel

        async def refused(ids):                                                 # the cancels are not taken
            got = await real([])
            got.not_canceled.update({i: "busy" for i in ids})
            return got
        x.cancel = refused
        clock.advance(start - 300 - clock.t)
        await tick(e)
        clock.advance(70)                                                       # 230 s before: past the new expiry (295)
        await tick(e)
        late = [p for p in e.pending() if p["what"] == "撤单还没确认"]
        self.assertEqual(len(late), 3)
        timing = e.cancel_timing()                                              # they end 30 s before, not 295
        self.assertGreater(timing["stuck"], 0)
        self.assertEqual(timing["backstop"], "开场前 30 秒")
        clock.advance(start - 25 - clock.t)                                     # past their own end (30 s before)
        self.assertEqual([p for p in e.pending() if p["what"] == "撤单还没确认"], [])


class UnknownExpiredTest(unittest.IsolatedAsyncioTestCase):
    async def test_its_fill_is_dated_at_its_own_expiry(self):
        e, clock, x, qs, start = await KeptOrdersEndOnTheirOwnTest.kept(self, OLD, LATER)
        q = qs[0]
        o = q["orders"]["up"]
        h = o["id"]
        o.update(state="unknown", hash=h)
        x.fill(h, D(5))
        clock.advance(float(q["expiration"]) + eng.EXPIRED_MARGIN_S + 1 - clock.t)
        await e.unknown_expired(q, "up")
        self.assertEqual(o["state"], "final")
        self.assertEqual(float(o["first_fill"]), start - 295)                   # was: the settings' (55 s before)


if __name__ == "__main__":
    unittest.main()

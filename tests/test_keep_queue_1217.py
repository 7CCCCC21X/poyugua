"""12-17 queue review, item 1: a cancel-time or expiry change keeps the orders already resting. The review's one-tap
改成开场前 X 秒撤单 moves the expiry with the cancel time, and a record whose expiry differed from the settings was
withdrawn and quoted again: every resting window without a fill (a day of them) lost its place in the queue. Now the
cancel goes by the settings of now and a resting order keeps the expiry it was signed with (its backstop)."""
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path

from helpers import T0, Clock, make_engine, settings, tick

from preopen import markets as mk
from preopen.console import Console, kept_text
from preopen.engine import GTD_THRESHOLD_S

ENV = {"PREOPEN_MARKETS": "btc", "PREOPEN_AHEAD_MINUTES": "60", "PREOPEN_LEVELS": "45x20"}


class KeepQueueTest(unittest.IsolatedAsyncioTestCase):
    async def quoted(self, **extra):
        env = {**ENV, **{k: str(v) for k, v in extra.items()}}
        e, clock, pub, x = make_engine(settings(**env), clock=Clock(T0 + 1))
        starts = mk.window_starts(clock.t, e.s)
        pub.list_range(["btc"], starts)
        await tick(e)
        await tick(e, 1)
        c = Console(e, env, Path(tempfile.mkdtemp()) / "c.json", {})
        return e, c, clock, pub, starts

    @staticmethod
    def resting(e):
        return {q["key"]: (q["expiration"], tuple(sorted(o["id"] for o in q["orders"].values())))
                for q in e.open_quotes() if q["phase"] == "active"}

    async def test_an_expiry_change_leaves_what_rests_and_new_orders_take_it(self):
        e, c, clock, pub, starts = await self.quoted()
        before = self.resting(e)
        self.assertEqual(len(before), 2 * len(starts))                       # two levels a window, all resting
        self.assertEqual(e.settings_preview(settings(**ENV, PREOPEN_EXPIRY_SECONDS="20"))["requote"], [])
        ok, text = await c.change({"name": "PREOPEN_EXPIRY_SECONDS", "value": "20"})
        self.assertTrue(ok, text)
        self.assertNotIn("重挂", text)
        await tick(e, 1)
        self.assertEqual(self.resting(e), before)                            # the same orders, the same expiry
        later = starts[-1] + mk.PERIOD_S                                     # a window listed after the change
        pub.list_window("btc", later)
        clock.advance(mk.PERIOD_S)
        await tick(e, 1)
        new = [q for q in e.open_quotes() if q["start"] == later]
        self.assertTrue(new)
        self.assertEqual({int(q["expiration"]) for q in new}, {later - 20 + GTD_THRESHOLD_S})

    async def test_a_price_change_still_places_again(self):
        e, c, clock, pub, starts = await self.quoted()
        preview = e.settings_preview(settings(**ENV, PREOPEN_PRICE_CENTS="48"))
        self.assertEqual(len(preview["requote"]), len(starts))              # a new price is a new order
        ok, text = await c.change({"name": "PREOPEN_PRICE_CENTS", "value": "48"})
        self.assertIn(f"；{len(starts)} 场和新设置不符，撤掉后按新设置重挂", text)

    async def test_the_one_tap_cancel_change_keeps_the_queue_and_cancels_at_the_new_time(self):
        e, c, clock, pub, starts = await self.quoted()                       # cancel 60 s, expiry 30 s (defaults)
        before = self.resting(e)
        ok, text = await c.set_cancel(120)                                   # earlier: the expiry moves to 115 s
        self.assertTrue(ok, text)
        self.assertEqual((e.s.cancel_s, e.s.expiry_s), (120, 115))
        self.assertIn("已经挂着的单不重挂（保住排队位置），照新时间撤；万一撤单失败，按原来的开场前 30 秒到期", text)
        await tick(e, 1)
        self.assertEqual(self.resting(e), before)
        first = starts[0]
        clock.t = first - 121
        await tick(e)
        self.assertTrue(any(q["start"] == first and q["phase"] == "active" for q in e.open_quotes()))
        await tick(e, 1.5)                                                   # the new cancel time, not the old 60 s
        self.assertFalse(any(q["start"] == first and q["phase"] == "active" for q in e.open_quotes()))

    async def test_a_later_cancel_says_the_resting_windows_end_at_their_old_expiry(self):
        e, c, clock, pub, starts = await self.quoted(PREOPEN_CANCEL_SECONDS=120, PREOPEN_EXPIRY_SECONDS=100)
        before = self.resting(e)
        ok, text = await c.set_cancel(40)                                    # later: the expiry moves to 35 s
        self.assertTrue(ok, text)
        self.assertEqual((e.s.cancel_s, e.s.expiry_s), (40, 35))
        self.assertIn("它们还是在开场前 100 秒到期，比新的撤单时间早，这些场次会在那时提前结束", text)
        await tick(e, 1)
        self.assertEqual(self.resting(e), before)

    def test_the_note(self):
        self.assertIn("照新时间撤", kept_text(30, 120))
        self.assertIn("照新时间撤", kept_text(60, 60))                       # at the same time: no earlier end
        self.assertIn("提前结束", kept_text(100, 40))

    async def test_a_window_with_a_fill_is_unchanged_by_it(self):
        e, c, clock, pub, starts = await self.quoted()
        q = next(q for q in e.open_quotes() if q["start"] == starts[0] and int(q["level"]) == 0)
        q["orders"]["up"]["filled"] = "5"
        self.assertEqual(e.matches_settings(q), "")
        ok, text = await c.change({"name": "PREOPEN_EXPIRY_SECONDS", "value": "20"})
        self.assertTrue(ok, text)
        self.assertNotIn("有成交，另一边留着配对", text)                     # nothing to keep: nothing withdrawn


if __name__ == "__main__":
    unittest.main()

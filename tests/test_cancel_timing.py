"""Cancels on the dot (12-05, "会不会准时，会不会到时间没撤单"): the cancel pass wakes at the next cancel time instead of
up to a second later, the orders due go out before the stray and ghost cancels and their reads, and how late each cancel
was confirmed is kept and said (status, check, page, review), with the orders whose cancel is not confirmed yet."""
import unittest

from helpers import T0, make_engine, settings, tick
from test_review_basis import rec

from preopen import engine as eng
from preopen import journal
from preopen import markets as mk


def quotes(e):
    return sorted(e.ledger.rows.values(), key=lambda q: (q["start"], q["level"]))


def order_ids(e):
    return {o["id"] for q in quotes(e) for o in q["orders"].values()}


class WakeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.e, self.clock, self.pub, self.x = make_engine(settings(PREOPEN_MARKETS="btc"))
        self.start = T0 + 1800
        self.pub.list_window("btc", self.start)
        await tick(self.e)
        self.assertTrue(quotes(self.e))

    async def test_the_cancel_pass_wakes_at_the_next_cancel_time(self):
        e, clock, start = self.e, self.clock, self.start
        clock.t = start - 100
        await e.cancel_pass()
        self.assertEqual(e.next_cancel_at, start - 60)
        self.assertEqual(e.cancel_wait(), eng.CANCEL_TICK_S)          # 40 s away: the usual second
        clock.t = start - 60.3
        await e.cancel_pass()
        self.assertAlmostEqual(e.cancel_wait(), 0.3 + eng.CANCEL_HAIR_S, places=5)   # was: up to a second
        self.assertEqual({q["phase"] for q in quotes(e)}, {"active"})
        clock.t += e.cancel_wait()
        await e.cancel_pass()
        self.assertEqual({q["phase"] for q in quotes(e)}, {"closing"})
        self.assertEqual({q["cancel_due"] for q in quotes(e)}, {start - 60})
        self.assertEqual(set(self.x.cancel_calls[-1]), order_ids(e))
        self.assertEqual(e.cancel_wait(), eng.CANCEL_TICK_S)          # nothing else due

    async def test_a_failed_cancel_is_asked_again_at_its_retry_not_up_to_a_second_later(self):
        e, clock, start, x = self.e, self.clock, self.start, self.x
        clock.t = start - 60
        x.fail_cancel = RuntimeError("boom")
        await e.cancel_pass()
        self.assertEqual(e.next_cancel_at, clock.t + eng.SPRINT_S)
        self.assertEqual(e.cancel_wait(), eng.CANCEL_TICK_S)
        clock.t += 1.5
        await e.cancel_pass()                                          # its retry is half a second away
        self.assertAlmostEqual(e.cancel_wait(), 0.5 + eng.CANCEL_HAIR_S, places=5)
        x.fail_cancel = None
        clock.t += e.cancel_wait()
        await e.cancel_pass()
        self.assertEqual({o["state"] for q in quotes(e) for o in q["orders"].values()}, {"gone"})

    async def test_a_pass_that_raises_waits_the_usual_second(self):
        e = self.e
        e.next_cancel_at = e.now() - 100                              # what a pass cut short might leave

        async def boom():
            raise RuntimeError("boom")
        e.cancel_pass = boom
        waits = []

        async def sleep(seconds):
            waits.append(seconds)
            e.stop.set()
        e.sleep = sleep
        await e.cancel_loop()
        self.assertEqual(waits, [eng.CANCEL_TICK_S])                  # never a busy loop of failing passes

    async def test_the_orders_due_go_out_before_the_stray_and_ghost_cancels_and_reads(self):
        e, clock, start, x = self.e, self.clock, self.start, self.x
        ids = order_ids(e)
        calls = []
        cancel, order = x.cancel, x.order

        async def logged_cancel(batch):
            calls.append(("cancel", set(batch)))
            return await cancel(batch)

        async def logged_order(h):
            calls.append(("order", h))
            return await order(h)
        x.cancel, x.order = logged_cancel, logged_order
        e.strays = {"0xstray"}
        e.ghosts["0xghost"] = {"slug": mk.slug_of("btc", start), "side": "up", "start": start, "answered": "not_canceled"}
        e.ghost_at = 0.0
        clock.t = start - 60
        await e.cancel_pass()
        self.assertEqual(calls[0], ("cancel", ids))                    # was: after the stray's cancel and the ghost's read
        self.assertEqual(calls[1:], [("cancel", {"0xstray"})])         # the ghost's read: not in the pass (12-09)...
        await e.ghost_reader                                           # ...but in a task of its own
        self.assertEqual(calls[1:], [("cancel", {"0xstray"}), ("order", "0xghost")])


class LatenessTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.e, self.clock, self.pub, self.x = make_engine(settings(PREOPEN_MARKETS="btc"))
        self.start = T0 + 1800
        self.pub.list_window("btc", self.start)
        await tick(self.e)

    async def test_how_late_each_cancel_was_confirmed_is_kept_and_said(self):
        e, clock, start = self.e, self.clock, self.start
        self.assertEqual(e.cancel_timing_text(e.cancel_timing()), "")  # nothing to say before the first cancel
        clock.t = start - 60 + 0.4
        await e.cancel_pass()
        t = e.cancel_timing()
        self.assertEqual((t["median"], t["max"], t["stuck"], t["backstop"]), (0.4, 0.4, 0, "开场前 30 秒"))
        self.assertIn("比设定晚中位 0.4 秒、最慢 0.4 秒", e.status_text())
        self.assertIn("✅ 撤单准时：最近", e.check_text())
        self.assertEqual(e.report()["cancel_timing"]["max"], 0.4)
        self.assertEqual({q["cancel_lead"] for q in quotes(e)}, {59.6})

    async def test_a_slow_cancel_is_marked(self):
        e, clock, start = self.e, self.clock, self.start
        clock.t = start - 60 + 6
        await e.cancel_pass()
        self.assertIn("⚠️ 撤单准时：", e.check_text())

    async def test_an_order_whose_cancel_is_not_confirmed_is_said_until_it_expires(self):
        e, clock, start, x = self.e, self.clock, self.start, self.x

        async def failing(ids):                                        # every cancel fails (fail_cancel fails one)
            raise RuntimeError("cancel down")
        x.cancel = failing
        clock.t = start - 60
        await e.cancel_pass()
        self.assertEqual(e.cancel_timing()["stuck"], 0)                # just asked: not late yet
        clock.t = start - 54
        await e.cancel_pass()
        t = e.cancel_timing()
        self.assertEqual((t["stuck"], t["stuck_max"]), (len(order_ids(e)), 6.0))
        self.assertIn("⚠️ 到点没撤掉：", e.check_text())
        self.assertIn("开场前 30 秒自己失效", e.check_text())
        self.assertIn("到点没撤掉", e.status_text())
        self.assertEqual(e.report()["cancel_timing"]["stuck"], len(order_ids(e)))
        clock.t = start - 30                                           # past their own expiry they rest nowhere
        self.assertEqual(e.cancel_timing()["stuck"], 0)


class ReviewTest(unittest.TestCase):
    def records(self):
        out = []
        for i in range(6):
            start = T0 + 300 * i
            late = 7.0 if i == 5 else 0.5
            fills = {"up": [(59.8, 10)]} if i == 0 else {}   # after the cancel time (60 s), before the confirmation (59.5 s)
            out.append(rec("btc", start, 0, "down", fills, cancel_lead=60 - late, reason="到点撤单", closing_at=start - 60,
                           cancel_due=start - 60))
        out.append(rec("eth", T0, 0, "up", {}, cancel_lead=59.0, reason="到点撤单", closing_at=T0 - 60))   # older: no cancel_due
        return out

    def test_the_review_says_how_late_the_cancels_were_and_what_came_meanwhile(self):
        now = T0 + 9000
        recs = self.records()
        j = journal.journal(recs, now, 60)
        p = j["cancel"]["punctual"]
        self.assertEqual((p["windows"], p["median"], p["max"], p["late2"], p["late5"]), (6, 0.5, 7.0, 1, 1))
        self.assertEqual([w["late"] for w in p["worst"]], [7.0])
        self.assertEqual((p["transit_fills"], p["transit_shares"]), (1, 10.0))
        self.assertAlmostEqual(p["transit_pnl"], -4.7)                # bought Up at 47¢ while the cancel was on its way; Down won
        self.assertEqual(j["cancel"]["after_cancel"], 0)               # it came before the confirmation: not a late fill
        line = journal.punctual_text(p)
        self.assertTrue(line.startswith("⚠️ 撤单准时：6 场到点撤单，确认比设定晚中位 0.5 秒、最慢 7.0 秒"), line)
        self.assertIn("1 场晚了 5 秒以上", line)
        self.assertIn("撤单在路上（过了撤单时间、还没确认）成交 1 笔 10 份，盈亏 -4.70", line)
        self.assertIn(line, journal.review_text(recs, now, 60, j=j))
        self.assertIn(["撤单准时", line.split(" ", 1)[1].removeprefix("撤单准时：")], journal.cancel_notes(j["cancel"]))

    def test_nothing_is_said_before_a_record_kept_its_cancel_time(self):
        recs = [q for q in self.records() if "cancel_due" not in q]
        j = journal.journal(recs, T0 + 9000, 60)
        self.assertEqual(j["cancel"]["punctual"]["windows"], 0)
        self.assertEqual(journal.punctual_text(j["cancel"]["punctual"]), "")
        self.assertNotIn("撤单准时", journal.review_text(recs, T0 + 9000, 60, j=j))

    def test_the_page_shows_them(self):
        from preopen import web
        page = web.PAGE if hasattr(web, "PAGE") else web.page()
        self.assertIn("cancelNote(d.cancel_timing)", page)
        self.assertIn("punctualLine(C.punctual)", page)


if __name__ == "__main__":
    unittest.main()

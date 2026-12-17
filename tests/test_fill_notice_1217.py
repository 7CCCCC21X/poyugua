"""12-17: "机器人回复的这边显示秒数". The fill notices said how long before the start in whole minutes (开场前 3 分 for
anything from 3 to 4 minutes), taken when the notice was written, and a fill seen after the start read 开场前 -5 秒. They
say it to the second now, from when the fill was seen, and after the start 开场后 N 秒."""
import unittest
from decimal import Decimal as D

from helpers import T0, Clock, make_engine, settings
from test_review_basis import ENV, rec

from preopen import markets as mk


class SpanTest(unittest.TestCase):
    def test_to_the_second(self):
        self.assertEqual([mk.span_s(x) for x in (0, 47, 167, 180, 3599.6, 3903)],
                         ["0 秒", "47 秒", "2 分 47 秒", "3 分 0 秒", "1 小时 0 分 0 秒", "1 小时 5 分 3 秒"])
        self.assertEqual([mk.lead_text(x) for x in (167, 59.6, -5, -0.4, -75)],
                         ["开场前 2 分 47 秒", "开场前 1 分 0 秒", "开场后 5 秒", "开场前 0 秒", "开场后 1 分 15 秒"])
        self.assertEqual(mk.span(167), "2 分")                             # the other texts as they were


class FillNoticeTest(unittest.TestCase):
    def engine(self, now):
        e, clock, *_ = make_engine(settings(**ENV), clock=Clock(now))
        self.addCleanup(e.ledger.close)
        q = rec("btc", T0, 0, "up", {}, phase="active", cancel_lead=None)
        for o in q["orders"].values():
            o["state"] = "open"
        e.save(q)
        return e, e.ledger.rows[q["key"]]

    def test_the_notice_says_the_seconds_from_when_the_fill_was_seen(self):
        e, live = self.engine(T0 - 100)
        e.note_fill(live, "up", D(10), at=T0 - 167)                         # seen 167 s ahead, noted 67 s later
        self.assertTrue(e.fills_pending[-1].endswith("份 @47¢（开场前 2 分 47 秒）"), e.fills_pending[-1])   # was: 开场前 1 分
        e.note_fill(live, "down", D(5))                                    # seen now
        self.assertTrue(e.fills_pending[-1].endswith("（开场前 1 分 40 秒）"), e.fills_pending[-1])

    def test_after_the_start(self):
        e, live = self.engine(T0 + 5)
        e.note_fill(live, "up", D(10))
        self.assertTrue(e.fills_pending[-1].endswith("（开场后 5 秒）"), e.fills_pending[-1])   # was: 开场前 -5 秒


if __name__ == "__main__":
    unittest.main()

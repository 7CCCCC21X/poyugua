"""12-16, the security check of the public feed's announcements in the engine (reviewer A). Any spelling of a window's
slug, and starts years ahead, were each kept as long as they were ahead; an announcement heard long before the opening
cut the fixed wait at it all the same, and the first requests went before the matching engine knew the token; a "not
ready" refusal forgot the announcement, so one heard while the request was out was lost and one said again was taken
again, a request each time; an announcement cut short a wait the exchange had named for the window."""
import asyncio
import unittest

from helpers import T0, drain, make_engine, unpark
from test_open_push import BTC, START, quotes, requests, seen_open, waits

from preopen import engine as eng
from preopen import markets as mk
from preopen.exchange import Placed


class SpellingTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_the_exchanges_spelling_of_a_window_starting_within_two_days_is_kept(self):
        e, clock, pub, x = make_engine()
        slug = await seen_open(e, clock, pub)
        digits = str(START)
        for other in (slug + "\n", f"btc-updown-5m-0{START}", f"btc-updown-5m-{'0' * 20}{START}",
                      "btc-updown-5m-" + "".join(chr(0x0660 + int(c)) for c in digits),       # Arabic-Indic digits
                      "btc-updown-5m-" + "".join(chr(0xFF10 + int(c)) for c in digits),       # fullwidth digits
                      f"btc-updown-5m-{START + 300 * 10 ** 6}", "btc-updown-5m-" + "9" * 180 + "00",
                      mk.slug_of("btc", int(clock.t) // 300 * 300 + 300 * 577 + 300 * 100)):   # three days ahead
            e.on_new_market(other)
        await drain(e)
        self.assertEqual((e.pushed, x.placed), ({}, []))                  # was: each kept, years ahead for years
        self.assertIn(slug, e.timers)                                     # its fixed wait goes on
        e.on_new_market(slug)
        self.assertEqual(list(e.pushed), [slug])


class EarlyTest(unittest.IsolatedAsyncioTestCase):
    async def test_an_announcement_heard_long_before_the_opening_does_not_cut_its_fixed_wait(self):
        e, clock, pub, x = make_engine()
        slug = await seen_open(e, clock, pub, accepting=False)
        e.on_new_market(slug)                                             # two minutes before the CLOB opens
        await drain(e)
        clock.advance(120)
        await e.account_once()                                            # (the account read meanwhile: not stale)
        pub.not_accepting.clear()
        unpark(e)
        await drain(e)
        self.assertEqual(x.placed, [], e.hold())                          # was: sent at the opening, token unknown yet
        self.assertAlmostEqual(waits(e), eng.OPEN_SETTLE_V2_S, delta=0.2)
        clock.advance(eng.OPEN_SETTLE_V2_S)
        unpark(e)
        await drain(e)
        (q,) = quotes(e, phase="active")
        self.assertNotIn("pushed", q)                                     # not counted as sent at the announcement
        self.assertNotIn("push", e.openings[slug])

    async def test_one_heard_shortly_before_the_opening_still_sends_at_it(self):
        e, clock, pub, x = make_engine()
        slug = await seen_open(e, clock, pub, accepting=False)
        e.on_new_market(slug)
        await drain(e)
        clock.advance(20)                                                 # the CLOB's flag read late: within the minute
        await e.account_once()
        pub.not_accepting.clear()
        unpark(e)
        await drain(e)
        (q,) = quotes(e, phase="active")
        self.assertEqual(q["placed"], q["opened"])


class NotReadyTest(unittest.IsolatedAsyncioTestCase):
    async def test_announced_while_a_not_ready_request_was_out_the_next_try_goes_without_the_wait(self):
        e, clock, pub, x = make_engine()
        slug = await seen_open(e, clock, pub)
        clock.advance(eng.OPEN_SETTLE_V2_S)                               # the fixed wait over: the timer sends
        real = x.place

        async def place(specs, on_signed=None):
            clock.advance(0.1)
            e.on_new_market(slug)                                         # heard while the request is out
            return [Placed(spec.ref, "rejected", code="market_not_ready", message="not ready") for spec in specs]
        x.place = place
        unpark(e)
        await drain(e)
        x.place = real
        self.assertNotIn(slug, e.push_spent)
        self.assertAlmostEqual(waits(e), eng.ARM_RETRY_S, delta=0.1)
        clock.advance(eng.ARM_RETRY_S)
        unpark(e)
        await drain(e)
        self.assertEqual(len(quotes(e, phase="active")), 1)               # was: its fixed wait again, 3 s more

    async def test_the_same_announcement_said_again_sends_nothing_more(self):
        e, clock, pub, x = make_engine()
        slug = await seen_open(e, clock, pub)
        asked = requests(x)
        clock.advance(1.0)
        e.on_new_market(slug)
        for side in mk.SIDES:
            x.reject[f"{slug}#0@0/{side}"] = ("rejected", "market_not_ready")
        await drain(e)
        self.assertEqual(asked, [2])
        for _ in range(20):                                               # said again every 0.05 s
            clock.advance(0.05)
            e.on_new_market(slug)
            await drain(e)
        self.assertEqual(asked, [2])                                      # was: a request at each (582 in 30 s)


class FirmWaitTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_backoff_the_exchange_named_for_the_window_is_not_cut_short(self):
        e, clock, pub, x = make_engine()
        slug = await seen_open(e, clock, pub)
        clock.advance(eng.OPEN_SETTLE_V2_S)
        real = x.place
        sent = []

        async def place(specs, on_signed=None):
            sent.append(clock.t)
            if len(sent) == 1:   # (with their hashes, as sent: 12-17 audit 8d4d4fb, one without is kept as unknown)
                return [Placed(spec.ref, "not_sent", code="timed_out", message="order timed out", wait=8.0, alone=True,
                               hash=f"0x{i + 1:064x}") for i, spec in enumerate(specs)]
            return await real(specs, on_signed)
        x.place = place
        unpark(e)
        await drain(e)
        self.assertEqual(len(sent), 1)
        await e.ghost_pass(clock(), wait=True)                            # its hashes answered and read: nothing rested
        clock.advance(0.3)
        e.on_new_market(slug)                                             # announced 0.3 s into the 8 s backoff
        await drain(e)
        self.assertEqual(len(sent), 1)                                    # was: sent at once
        clock.advance(8.0)
        unpark(e)
        await drain(e)
        self.assertEqual(len(sent), 2)
        self.assertEqual(len(quotes(e, phase="active")), 1)

    async def test_a_window_whose_placement_failed_waits_its_retry(self):
        e, clock, pub, x = make_engine()
        slug = await seen_open(e, clock, pub)
        real = e.place_window
        calls = []

        async def broken(s):
            calls.append(s)
            raise RuntimeError("示例")
        e.place_window = broken
        clock.advance(eng.OPEN_SETTLE_V2_S)
        unpark(e)
        await drain(e)
        e.place_window = real
        clock.advance(1.0)
        e.on_new_market(slug)
        await drain(e)
        self.assertEqual((len(calls), x.placed), (1, []))                 # its 30 s retry stands
        self.assertGreater(waits(e), 20)


class FeedWatchTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_feed_down_or_mute_ten_minutes_is_said_once_and_its_return(self):
        """🩺 alone showed it, and a connection that only answered PINGs read as healthy."""
        e, clock, pub, x = make_engine()
        said: list[str] = []
        e.notify_cb = lambda text, key: said.append(text)
        up = [False]

        class Feed:
            def healthy(self):
                return up[0]

            def state_text(self):
                return "连着，但已经 15 分 没收到任何新市场推送"
        e.feed = Feed()
        for _ in range(12):                                               # two hours of passes a minute apart
            e.feed_watch()
            clock.advance(60)
        self.assertEqual(len(said), 1)
        self.assertIn("新市场推送已经 10 分用不上：连着，但已经 15 分 没收到任何新市场推送", said[0])
        up[0] = True
        e.feed_watch()
        e.feed_watch()
        self.assertEqual(len(said), 2)
        self.assertIn("新市场推送恢复了", said[1])
        up[0] = False
        clock.advance(300)
        e.feed_watch()                                                    # down again, five minutes: nothing yet
        clock.advance(300)
        e.feed_watch()
        self.assertEqual(len(said), 2)
        up[0] = True
        e.feed_watch()                                                    # back before it was said: nothing to say
        self.assertEqual(len(said), 2)


if __name__ == "__main__":
    unittest.main()

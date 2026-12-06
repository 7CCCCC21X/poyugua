"""12-06 15:46: the exchange's matching engine refused everyone's orders on BTC and ETH 12-07 15:45 ("invalid token
id") for 5 min 20 s, while SOL, opened 9 s before, and the next batch were fine; the others' orders came back over a
minute from 15:51:37. Telegram said "不认代币 ×18" at 62 s: after ten refusals the window was read afresh and queued,
and the 10 s retry it had been parked for still fired, so two retries went on, one every 5 s. Now a window queued
drops the retry it was parked for, and a window still refused after its fast tries has its two public books read
every second: the moment one of them, empty until then, holds orders (someone's order rested: the engine knows the
token), it is tried at once (engine.BOOK_WATCH_S)."""
import asyncio
import json
import unittest

from helpers import T0, drain, make_engine, unpark

from preopen import engine as eng
from preopen import markets as mk
from preopen.gamma import PublicThrottled

BID = {"bids": [{"price": "0.49", "size": "165"}], "asks": []}


def live(e, slug):
    return [q for q in e.ledger.rows.values() if q["slug"] == slug and q["phase"] == "active"]


async def stuck(e, clock, pub, x, coin="btc", start=T0 + 1800, opened=False):
    """A V2 window the matching engine refuses through its fast tries, read afresh and refused once more: its 10 s
    retry parked and its books watched. `opened`: seen opening (the CLOB's own flag), as a fresh listing is."""
    m = pub.list_window(coin, start, version="v2",
                        **({"accepting": None, "active": False, "created": clock.t - 80} if opened else {}))
    m["positionIds"] = json.loads(m["clobTokenIds"])
    slug, cid = m["slug"], m["conditionId"]
    x.refuse_market[cid] = ("rejected", "token_not_ready")
    if opened:
        pub.not_accepting.add(cid)
    await e.account_once()
    await e.discover()
    await drain(e)
    if opened:
        pub.not_accepting.clear()
        unpark(e)
        await drain(e)                                     # seen opening: its first order after the wait
        clock.advance(eng.OPEN_SETTLE_V2_S)
    for _ in range(eng.TOKEN_FAST_TRIES_V2 + 3):          # tried every 2 s till the tenth refusal reads it afresh
        if slug not in e.listings:
            break
        unpark(e)
        await drain(e)
        clock.advance(eng.TOKEN_RETRY_V2_S)
    assert slug not in e.listings and slug in e.stuck, (list(e.listings), e.stuck)
    parked = e.timers[slug]
    e.take([slug], {slug: m})                             # read afresh (the next poll): queued at once
    unpark(e)
    await drain(e)
    if opened:                                             # seen opening anew: its wait, then the try
        clock.advance(eng.OPEN_SETTLE_V2_S)
        unpark(e)
        await drain(e)
    return slug, cid, parked


class StuckWindowTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_window_queued_again_drops_the_retry_it_was_parked_for(self):
        e, clock, pub, x = make_engine()
        slug, cid, parked = await stuck(e, clock, pub, x)
        self.assertTrue(parked.cancelled())               # 12-06: it fired all the same, a second retry beside the first
        self.assertEqual(e.token_refusals[slug], eng.TOKEN_FAST_TRIES_V2 + 1)
        (timer,) = [h for s, h in e.timers.items() if s == slug]
        self.assertFalse(timer.cancelled())
        self.assertAlmostEqual(timer.when() - asyncio.get_running_loop().time(), eng.TOKEN_SLOW_RETRY_S, delta=0.5)
        self.assertIn("10 秒后再挂，盘口一有别人的单就马上挂", e.hold_note)

        e.park(slug, 3.0)                                 # parked already: the earlier retry stands
        self.assertIs(e.timers[slug], timer)
        e.enqueue(slug)                                   # queued by anything else: the parked retry goes
        self.assertTrue(timer.cancelled())
        self.assertNotIn(slug, e.timers)

    async def test_a_stuck_window_goes_the_moment_its_book_holds_orders(self):
        e, clock, pub, x = make_engine()
        slug, cid, _ = await stuck(e, clock, pub, x)
        listing, timer = e.listings[slug], e.timers[slug]
        for _ in range(3):                                # both books empty: nothing sent, the 10 s retry stands
            clock.advance(eng.BOOK_WATCH_S)
            self.assertEqual(await e.stuck_pass(), eng.BOOK_WATCH_S)
        self.assertNotIn(slug, e.queued)
        self.assertFalse(timer.cancelled())
        self.assertEqual(e.stuck[slug]["empty"], {listing.up: True, listing.down: True})

        del x.refuse_market[cid]                          # the engine knows the token: someone's order rests
        pub.books[listing.down] = BID
        await e.stuck_pass()
        self.assertIn(slug, e.queued)                     # at once, not at the 10 s retry
        self.assertTrue(timer.cancelled())
        await drain(e)
        self.assertTrue(live(e, slug))
        self.assertEqual(min(int(q["level"]) for q in live(e, slug)), 0)
        self.assertNotIn(slug, e.stuck)                   # resting: watched no more
        self.assertNotIn(slug, e.token_refusals)
        self.assertEqual(e.stuck_text(), "")

    async def test_each_book_that_fills_is_one_try_and_a_full_one_no_more(self):
        e, clock, pub, x = make_engine()
        slug, cid, _ = await stuck(e, clock, pub, x)
        listing = e.listings[slug]
        await e.stuck_pass()                              # empty
        pub.books[listing.down] = BID                     # Down known first (12-06: 15:51:37, Up 5-9 s later)
        await e.stuck_pass()
        self.assertIn(slug, e.queued)
        await drain(e)                                    # refused all the same (the request holds Up too)
        tries = e.token_refusals[slug]
        for _ in range(5):                                # the same full book: not tried again and again
            await e.stuck_pass()
            self.assertNotIn(slug, e.queued)
        self.assertIn(slug, e.timers)                     # the 10 s retry goes on
        del x.refuse_market[cid]
        pub.books[listing.up] = BID                       # Up's book fills: tried once more, and it rests
        await e.stuck_pass()
        self.assertIn(slug, e.queued)
        await drain(e)
        self.assertEqual(tries, eng.TOKEN_FAST_TRIES_V2 + 2)
        self.assertTrue(live(e, slug))
        self.assertNotIn(slug, e.stuck)

    async def test_a_book_full_at_the_first_read_is_one_try(self):
        e, clock, pub, x = make_engine()
        slug, cid, _ = await stuck(e, clock, pub, x)
        pub.books[e.listings[slug].up] = BID              # others rest while the window is refused
        await e.stuck_pass()
        self.assertIn(slug, e.queued)
        await drain(e)
        await e.stuck_pass()
        self.assertNotIn(slug, e.queued)

    async def test_a_window_read_afresh_is_not_watched_till_it_is_back_and_the_watch_ends(self):
        e, clock, pub, x = make_engine()
        slug, cid, _ = await stuck(e, clock, pub, x)
        listing = e.listings.pop(slug)                    # being read afresh: nothing to queue
        pub.books[listing.up] = BID
        self.assertEqual(await e.stuck_pass(), eng.BOOK_WATCH_S)
        self.assertNotIn(slug, e.queued)
        e.listings[slug] = listing

        async def throttled(asset):
            raise PublicThrottled("clob.polymarket.com", 7.0)
        pub.book = throttled                              # the public host cooling down: waited out, nothing queued
        self.assertEqual(await e.stuck_pass(), 7.0)
        self.assertNotIn(slug, e.queued)
        self.assertIsNone(e.stuck[slug]["empty"])

        async def broken(asset):
            raise RuntimeError("read failed")
        pub.book = broken
        self.assertEqual(await e.stuck_pass(), eng.BOOK_WATCH_S)
        self.assertNotIn(slug, e.queued)

        clock.advance(eng.BOOK_WATCH_MAX_S + 1)           # watched long enough: the 10 s tries alone go on
        await e.stuck_pass()
        self.assertNotIn(slug, e.stuck)
        self.assertIn(slug, e.timers)
        await e.account_once()
        e.enqueue(slug)
        await drain(e)                                    # refused again: tried in 10 s, the books no more said
        self.assertTrue(e.hold_note.endswith("这一场 10 秒后再挂"), e.hold_note)
        e.token_refusals.pop(slug)
        e.stuck[slug] = {"since": clock.t, "empty": None}
        await e.stuck_pass()                              # resting (no refusal counted): watched no more
        self.assertNotIn(slug, e.stuck)

    async def test_the_late_notice_and_the_check_say_it(self):
        e, clock, pub, x = make_engine()
        slug, cid, _ = await stuck(e, clock, pub, x, opened=True)
        for _ in range(8):                                # the 10 s retries, the account read as the loop does
            clock.advance(eng.TOKEN_SLOW_RETRY_S)
            await e.account_once()
            unpark(e)
            await drain(e)
        (late,) = [t for t in e.notes if "第一档还没挂上" in t]
        self.assertIn("交易所回 不认代币 ×", late)
        self.assertIn("程序继续自动重试（每秒看一次盘口，别人的单一挂上就马上挂），挂上了再说一声", late)
        text = e.stuck_text()
        self.assertTrue(text.startswith("⏳ 交易所还不认代币，每秒看一次盘口、别人的单一挂上就马上挂："), text)
        self.assertIn(mk.window_name("btc", T0 + 1800) + "（开放 ", text)
        self.assertIn(f"被拒 {e.token_refusals[slug]} 次）", text)

    async def test_the_loop_reads_the_books_while_a_window_is_stuck(self):
        e, clock, pub, x = make_engine()
        reads = []

        async def book(asset):
            reads.append(asset)
            return {"bids": [], "asks": []}
        pub.book = book
        task = asyncio.create_task(e.stuck_loop())
        await asyncio.sleep(0.05)
        self.assertEqual(reads, [])                       # no window stuck: no read
        slug = mk.slug_of("btc", T0 + 1800)
        pub.list_window("btc", T0 + 1800)
        await e.discover()
        e.token_refusals[slug] = eng.TOKEN_FAST_TRIES_V2
        e.stuck[slug] = {"since": clock.t, "empty": None}
        await asyncio.sleep(eng.BOOK_WATCH_S + 0.2)
        e.stop.set()
        await asyncio.wait_for(task, 2)
        self.assertEqual(set(reads), {e.listings[slug].up, e.listings[slug].down})


if __name__ == "__main__":
    unittest.main()

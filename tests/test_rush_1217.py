"""12-17 queue review, items 2 and 4: a market's first order in its opening's race goes before every other request
waiting, a window's requests wait one by one (an opening goes between them), a window the matching engine may not know
yet is never in one request with others (one "invalid token id" refused the whole request, and each window was sent
again one after another), and a fresh window does not wait for a free worker."""
import asyncio
import unittest
from decimal import Decimal as D

from helpers import T0, make_engine, settings, tick

from preopen import engine as eng
from preopen import markets as mk
from preopen.exchange import OrderSpec, Placed, lane

try:
    from test_exchange import accepted, live, signed
except (ImportError, unittest.SkipTest):  # the SDK is in the image; a light checkout without it skips the sender's
    live = None

ENV = {"PREOPEN_MARKETS": "btc,eth,sol", "PREOPEN_AHEAD_MINUTES": "60"}


def window(name, levels, fresh=False, unsure=False):
    """A window's specs as the engine makes them: each level's up and down (one record), the flags as it sets them."""
    return [OrderSpec(ref=f"{name}{i}/{side}", asset=str(10**70 + abs(hash((name, i, side))) % 10**9), price=D("0.40"),
                      size=D("10"), expiration=1794624330, level=i, fresh=fresh and i == 0, unsure=unsure)
            for i in levels for side in ("up", "down")]


def tokens(specs):
    return sorted({str(s.asset) for s in specs})


class LaneTest(unittest.TestCase):
    def test_the_line(self):
        def signed_(specs):
            return [(s, None, "") for s in specs]
        self.assertEqual(lane(signed_(window("A", [0], fresh=True))), 0)
        self.assertEqual(lane(signed_(window("A", [0], fresh=True, unsure=True))), 1)
        self.assertEqual(lane(signed_(window("A", [0, 1]))), 2)          # a re-placed first level
        self.assertEqual(lane(signed_(window("A", [1, 2], fresh=True))), 3)   # deeper levels only: fresh is the first's


@unittest.skipIf(live is None, "polymarket-client is not installed")
class SenderTest(unittest.IsolatedAsyncioTestCase):
    async def held(self, first, *rest):
        """`first` placed and its POST held in flight; then each of `rest` placed in turn while it is; then let go.
        Returns the requests sent, as token lists, and each placement's answers."""
        x, c = live()
        gate = asyncio.Event()
        async def post(orders):
            n = len(c.posted)
            c.posted.append(list(orders))
            if n == 0:
                await gate.wait()
            return [accepted(f"0x{100 * n + i:064x}") for i in range(len(orders))]   # an answer each order
        c.post_orders = post
        tasks = [asyncio.create_task(x.place(first))]
        for _ in range(10):
            await asyncio.sleep(0)
        for specs in rest:
            tasks.append(asyncio.create_task(x.place(specs)))
            for _ in range(10):
                await asyncio.sleep(0)
        gate.set()
        answers = await asyncio.gather(*tasks)
        return [sorted({o.token_id for o in batch}) for batch in c.posted], answers

    async def test_an_opening_goes_between_the_requests_of_a_window_being_sent(self):
        b, opening = window("B", range(10)), window("C", [0], fresh=True)     # B: 20 orders, two requests
        sent, answers = await self.held(b, opening)
        self.assertEqual([len(s) for s in sent], [14, 8])
        self.assertEqual(sent[1], tokens(opening + b[14:]))                     # was: a request after B's second
        self.assertTrue(all(r.status == "open" for got in answers for r in got))

    async def test_a_fresh_first_level_goes_ahead_of_re_placed_first_levels(self):
        busy, again, opening = window("A", [0]), window("R", range(7)), window("F", [0], fresh=True)
        sent, _ = await self.held(busy, again, opening)                         # R: a re-placed window, 14 orders
        self.assertEqual(sent[1:], [tokens(opening), tokens(again)])            # was: R, then F
        again = window("R", [0])
        sent, _ = await self.held(busy, window("D", range(1, 8)), again, opening)
        self.assertEqual(sent[1], tokens(opening + again))                      # first levels, then the deeper ones
        self.assertEqual(sent[2], tokens(window("D", range(1, 8))))

    async def test_a_market_the_engine_may_not_know_goes_alone(self):
        busy = window("A", [0])
        known, unknown, known2 = window("K", [0], fresh=True), window("U", [0], fresh=True, unsure=True), \
            window("L", [0], fresh=True)
        sent, _ = await self.held(busy, unknown, known, known2)
        self.assertEqual(sent[1], tokens(known + known2))                       # the known ones first, together
        self.assertEqual(sent[2], tokens(unknown))                              # the unknown one in a request alone

    async def test_a_whole_request_refused_is_sent_again_the_known_and_first_levels_first(self):
        x, c = live()
        groups = []
        for specs in (window("D", [1, 2]), window("R", [0]), window("U", [0], fresh=True, unsure=True), window("F", [0], fresh=True)):
            groups.append([(s, signed(s.asset, salt=i + 1), f"0x{i + 1:064x}") for i, s in enumerate(specs)])
        c.answers = [[accepted(f"0x{200 + 10 * j + i:064x}") for i in range(n)] for j, n in enumerate((2, 2, 4, 2))]
        out = await x._post_apart(groups)
        self.assertEqual([sorted({o.token_id for o in b}) for b in c.posted],
                         [tokens(window("F", [0])), tokens(window("R", [0])), tokens(window("D", [1, 2])),
                          tokens(window("U", [0]))])
        self.assertTrue(all(r.status == "open" for r in out.values()))

    async def test_a_request_that_blows_up_answers_its_own_orders_alone(self):
        x, c = live()
        c.answers = [[accepted(f"0x{i + 1:064x}") for i in range(14)], RuntimeError("boom")]
        got = await x.place(window("B", range(10)))
        self.assertEqual([r.status for r in got[:14]], ["open"] * 14)          # its first request answered
        self.assertEqual({(r.status, r.code) for r in got[14:]}, {("unknown", "exception")})   # read by the hash
        self.assertTrue(all(r.hash for r in got[14:]))
        x, c = live()
        c.answers = [RuntimeError("boom")]
        got = await x.place(window("C", [0, 1]))                                 # one request: answered as such, no
        self.assertEqual({(r.status, r.code) for r in got}, {("unknown", "exception")})   # longer raised (12-17 audit
        self.assertTrue(all(r.hash for r in got))                                # 8d4d4fb: it reached the batch's others)


class EngineTest(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def spy(x):
        seen = []
        real = x.place

        async def place(specs, on_signed=None):
            seen.append(list(specs))
            return await real(specs, on_signed=on_signed)
        x.place = place
        return seen

    async def test_the_flags_of_a_fresh_window(self):
        e, clock, pub, x = make_engine(settings(**ENV, PREOPEN_LEVELS="45x20"))
        seen = self.spy(x)
        start = mk.window_starts(clock.t, e.s)[3]
        pub.list_window("btc", start, created=clock.t - 30)                     # listed 30 s ago, open, not announced
        pub.list_window("eth", start, created=clock.t - 3600)                   # listed an hour ago
        e.on_new_market(mk.slug_of("sol", start))                               # announced before it is read
        pub.list_window("sol", start, created=clock.t - 20)
        await tick(e)
        flags = {s.ref: (s.level, s.fresh, s.unsure) for specs in seen for s in specs}
        by = {}
        for specs in seen:
            for s in specs:
                coin = next(c for c in ("btc", "eth", "sol") if f"{c}-" in s.ref or s.ref.startswith(c))
                by.setdefault(coin, set()).add((s.level, s.fresh, s.unsure))
        self.assertTrue(flags)
        self.assertEqual(by["btc"], {(0, True, True), (1, False, True)})        # first level first; may be unknown
        self.assertEqual(by["eth"], {(0, False, False), (1, False, False)})     # an old listing: in the usual line
        self.assertEqual(by["sol"], {(0, True, False), (1, False, False)})      # announced: known to the engine

    async def test_a_window_with_an_order_taken_is_known(self):
        e, clock, pub, x = make_engine(settings(**ENV, PREOPEN_LEVELS="45x20"))
        start = mk.window_starts(clock.t, e.s)[3]
        pub.list_window("btc", start, created=clock.t - 30)
        await tick(e)
        slug = mk.slug_of("btc", start)
        self.assertTrue(e.on_clob(slug))
        self.assertFalse(e.on_clob(mk.slug_of("eth", start)))

    async def test_a_fresh_window_does_not_wait_for_a_free_worker(self):
        e, clock, pub, x = make_engine(settings(**ENV, PREOPEN_WORKERS="1"))
        starts = mk.window_starts(clock.t, e.s)
        old, new = mk.slug_of("eth", starts[5]), mk.slug_of("btc", starts[3])
        pub.list_window("eth", starts[5], created=clock.t - 3600)
        pub.list_window("btc", starts[3], created=clock.t - 30)
        await e.account_once()
        await e.discover()
        while not e.queue.empty():                                              # taken by hand below
            *_, slug = e.queue.get_nowait()
            e.queued.discard(slug)
        gate = asyncio.Event()
        real = x.place

        async def place(specs, on_signed=None):
            if any(s.ref.startswith(old) for s in specs):
                await gate.wait()                                              # its answer slow to come
            return await real(specs, on_signed=on_signed)
        x.place = place
        worker = asyncio.create_task(e.worker())
        e.enqueue(old)
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertEqual(e.busy, 1)
        e.enqueue(new)                                                          # every worker busy: one more for it
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertTrue(any(q["slug"] == new and q["phase"] == "active" and all(o["state"] == "open" for o in q["orders"].values())
                            for q in e.open_quotes()))                          # placed while the other waits
        self.assertFalse(any(q["slug"] == old and q["orders"]["up"]["state"] == "open" for q in e.open_quotes()))
        gate.set()
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertTrue(any(q["slug"] == old and q["orders"]["up"]["state"] == "open" for q in e.open_quotes()))
        self.assertEqual((e.busy, len(e.rushers)), (0, 0))
        e.enqueue(mk.slug_of("sol", starts[3]))                                 # a free worker: no rush
        self.assertEqual(len(e.rushers), 0)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    async def test_the_race_heads_the_work_queue(self):
        e, clock, pub, x = make_engine(settings(**ENV))
        starts = mk.window_starts(clock.t, e.s)
        pub.list_window("btc", starts[5], created=clock.t - 3600)
        pub.list_window("eth", starts[3], created=clock.t - 3600)
        await e.discover()
        btc, eth = mk.slug_of("btc", starts[5]), mk.slug_of("eth", starts[3])
        self.assertEqual(e.priority(btc), (0, 1, starts[5]))                    # listed an hour ago: by its start
        e.pushed[btc] = clock.t - 10                                            # announced 10 s ago: in its race
        self.assertEqual(e.priority(btc), (0, 0, starts[5]))
        e.listings[eth].opened = clock.t - 5                                    # seen opening 5 s ago: so is it
        self.assertEqual(e.priority(eth), (0, 0, starts[3]))
        e.listings[eth].opened = clock.t - eng.ARM_FRESH_S - 1
        self.assertEqual(e.priority(eth)[:2], (0, 1))

    async def test_a_rusher_takes_a_racing_window_only(self):
        e, clock, pub, x = make_engine(settings(**ENV))
        starts = mk.window_starts(clock.t, e.s)
        pub.list_window("eth", starts[3], created=clock.t - 3600)
        await e.discover()
        while not e.queue.empty():
            *_, slug = e.queue.get_nowait()
            e.queued.discard(slug)
        eth = mk.slug_of("eth", starts[3])
        e.enqueue(eth)                                                          # a worker took the racing one: this
        await e.rush_one()                                                      # one is the front now
        self.assertEqual((e.queue.qsize(), eth in e.queued, len(e.open_quotes())), (1, True, 0))

    async def test_no_rush_while_stopping(self):
        e, clock, pub, x = make_engine(settings(**ENV, PREOPEN_WORKERS="1"))
        e.busy, e.stopping = 1, "程序退出"
        e.rush()
        self.assertEqual(len(e.rushers), 0)


if __name__ == "__main__":
    unittest.main()

"""12-17 (B): each coin's next window is asked by the direct path at every fast poll only while its listing is
expected (or seen half listed); every coin's at the normal pace, the ones due first. The public client reads 8 at a
time and keeps an idle connection 30 s. On 44801e9 every coin's was asked at every poll, half a second apart while any
coin's was due: 59 markets were ~1180 reads in 10 s, where Gamma takes 300 on /markets (more are queued)."""
import asyncio
import collections
import unittest
from unittest import mock

from helpers import make_engine, settings

from preopen import config, gamma
from preopen import markets as mk


def leads(e, now: float, due: tuple[str, ...] = (), later: float = 3600) -> list[str]:
    """Each watched coin's listings' lead: the next window's listing expected now for the coins `due`, `later` seconds
    on for the others (a coin with no lead of its own takes the coins' median: every one alike). The due ones' slugs."""
    out = []
    for coin, t in e.frontier(now).items():
        e.leads[coin] = collections.deque([t - now - (0 if coin in due else later)])
        if coin in due:
            out.append(mk.slug_of(coin, t))
    return out


class FastPollTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_the_coins_due_at_each_fast_poll_every_coin_at_the_normal_pace(self):
        e, clock, pub, _ = make_engine(settings(PREOPEN_MARKETS="btc,eth,sol,xrp"))
        now = clock()
        front = e.frontier(now)
        self.assertEqual(sorted(front), ["btc", "eth", "sol", "xrp"])
        (sol,) = leads(e, now, due=("sol",))
        self.assertFalse(any(e.fast_due(c, front[c], now) for c in ("btc", "eth", "xrp")))
        others = sorted(mk.slug_of(c, front[c]) for c in ("btc", "eth", "xrp"))
        self.assertEqual(e.poll_wait(), e.s.fast_poll_s)
        await e.scan_front()
        self.assertEqual(pub.path_asked[-1][0], sol)                       # every coin's, SOL's first
        self.assertEqual(sorted(pub.path_asked[-1][1:]), others)
        for _ in range(9):                                                 # the fast polls of the next 4.5 s
            clock.advance(e.s.fast_poll_s)
            await e.scan_front()
            self.assertEqual(pub.path_asked[-1], [sol])                    # SOL's alone (was: all four, each time)
        clock.advance(e.s.fast_poll_s)                                     # 5 s on: every coin's again, SOL's first
        await e.scan_front()
        self.assertEqual(pub.path_asked[-1][0], sol)
        self.assertEqual(sorted(pub.path_asked[-1][1:]), others)

    async def test_none_due_every_coin_at_the_normal_pace(self):
        e, clock, pub, _ = make_engine(settings(PREOPEN_MARKETS="btc,eth"))
        self.assertEqual(e.poll_wait(), e.s.poll_s)
        await e.scan_front()
        self.assertEqual(len(pub.path_asked[-1]), 2)
        clock.advance(1)
        await e.scan_front()                                               # not due, not yet the normal pace: none
        self.assertEqual(len(pub.path_asked), 1)
        clock.advance(e.s.poll_s)
        await e.scan_front()
        self.assertEqual(len(pub.path_asked), 2)

    async def ten_seconds(self, e, clock, pub) -> int:
        """The direct-path reads of 10 s of fast polls (20)."""
        before = sum(len(asked) for asked in pub.path_asked)
        for _ in range(20):
            await e.scan_front()
            self.assertEqual(e.poll_wait(), e.s.fast_poll_s)
            clock.advance(e.s.fast_poll_s)
        return sum(len(asked) for asked in pub.path_asked) - before

    async def test_59_markets_one_due_stay_within_gammas_limit(self):
        e, clock, pub, _ = make_engine(settings(PREOPEN_MARKETS=",".join(config.KNOWN_MARKETS)))
        self.assertEqual(len(e.s.coins), len(config.KNOWN_MARKETS))
        now = clock()
        watched = len(e.frontier(now))                                     # shut hours hold no watch (frontier)
        leads(e, now, due=("btc",))
        reads = await self.ten_seconds(e, clock, pub)
        self.assertEqual(reads, 2 * watched + 18)                          # every coin's twice, BTC's at the other 18
        self.assertGreater(20 * watched, 300)                              # each poll asking all of them (44801e9)

    async def test_59_markets_all_due_at_once_stay_within_the_budget(self):
        """Every watched window listed at once (the hour's): each fast poll asks fast_cap of them, the longest unasked
        first, so each is asked every few polls and 10 s stay within GAMMA_BUDGET_10S."""
        from preopen import engine as eng
        e, clock, pub, _ = make_engine(settings(PREOPEN_MARKETS=",".join(config.KNOWN_MARKETS)))
        now = clock()
        watched = len(e.frontier(now))
        due = leads(e, now, due=tuple(e.frontier(now)))
        cap = e.fast_cap(watched)
        self.assertLess(cap, watched)
        reads = await self.ten_seconds(e, clock, pub)
        self.assertLessEqual(reads, eng.GAMMA_BUDGET_10S)
        asked_at = {slug: [i for i, asked in enumerate(pub.path_asked) if slug in asked] for slug in due}
        for slug, polls in asked_at.items():                               # none waits more than its turn
            self.assertTrue(polls)
            gaps = [b - a for a, b in zip(polls, polls[1:])]
            self.assertLessEqual(max(gaps), -(-watched // cap), slug)

    async def test_a_window_seen_half_listed_is_asked_again_at_the_next_fast_poll(self):
        """A fresh listing with fields still missing: its coin is polled fast (being listed now) whatever its listings'
        usual lead, asked again at the next fast poll and taken once complete; then no longer kept as coming."""
        e, clock, pub, _ = make_engine(settings(PREOPEN_MARKETS="btc,eth"))
        start = e.frontier(clock())["btc"]
        slug = mk.slug_of("btc", start)
        m = pub.list_window("btc", start, created=clock() - 1)
        tokens = m.pop("clobTokenIds")
        self.assertEqual(e.poll_wait(), e.s.poll_s)
        await e.scan_front()
        self.assertNotIn(slug, e.listings)
        self.assertIn(slug, e.coming)
        self.assertEqual(e.poll_wait(), e.s.fast_poll_s)                   # its coin now polled fast
        m["clobTokenIds"] = tokens
        clock.advance(e.s.fast_poll_s)
        await e.scan_front()
        self.assertEqual(pub.path_asked[-1], [slug])
        self.assertIn(slug, e.listings)
        e.prune(clock())
        self.assertNotIn(slug, e.coming)


class PublicClientTest(unittest.IsolatedAsyncioTestCase):
    async def test_markets_reads_eight_at_a_time_in_the_order_asked(self):
        api = gamma.PublicApi()
        try:
            in_flight, most, order = 0, 0, []

            async def market(slug):
                nonlocal in_flight, most
                order.append(slug)
                in_flight += 1
                most = max(most, in_flight)
                await asyncio.sleep(0.01)
                in_flight -= 1
                return {"slug": slug}

            api.market = market
            slugs = [f"m{i}" for i in range(20)]
            got = await api.markets(slugs)
            self.assertEqual(most, gamma.MARKETS_AT_ONCE)
            self.assertEqual(gamma.MARKETS_AT_ONCE, 8)
            self.assertEqual(order, slugs)                                 # the ones due (asked first) go first
            self.assertEqual(sorted(got), sorted(slugs))
        finally:
            await api.close()

    def test_an_idle_connection_is_kept_30_s(self):
        with mock.patch.object(gamma.httpx, "AsyncClient") as client:
            gamma.PublicApi()
        limits = client.call_args.kwargs["limits"]
        self.assertEqual(limits.keepalive_expiry, 30.0)                    # httpx's default 5 s: dropped between polls


if __name__ == "__main__":
    unittest.main()

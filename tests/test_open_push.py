"""12-15, asked how to fix the queue speed (the review's 抢排队速度 had no row under two seconds). Watched from outside
over four rounds of openings: Polymarket announces a new market on its public feed (new_market) 0.9-4 s after the CLOB
says the market accepts orders, others' first orders rest 4-7 ms after the announcement, and the bot, sending a fixed
3 s after it saw the opening, rested over a second behind them whenever the announcement came early, or two seconds
behind after a first try refused. The first order now goes at the announcement or at the fixed wait, whichever comes
first; a token refused before the announcement is tried again at it; PREOPEN_OPEN_PUSH=off is the old timing."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import T0, drain, make_engine, settings, tick, unpark
from test_review_basis import rec

import main
from preopen import config, export, feed, journal, web
from preopen import engine as eng
from preopen import markets as mk
from preopen.console import Console
from preopen.exchange import Placed
from preopen.feed import MarketFeed

ENV = {"PREOPEN_MARKETS": "btc,eth", "PREOPEN_AHEAD_MINUTES": "60"}
START = T0 + 1800
BTC = mk.slug_of("btc", START)


def quotes(e, slug=BTC, phase=None):
    return [q for q in e.ledger.rows.values() if q["slug"] == slug and (phase is None or q["phase"] == phase)]


def refuse_token(x, slug=BTC):
    for side in mk.SIDES:
        x.reject[f"{slug}#0@0/{side}"] = ("rejected", "token_not_ready")


async def seen_open(e, clock, pub, coin="btc", start=START, accepting=True):
    """A fresh V2 listing, shut when found, then (unless `accepting` is False) seen accepting: its first order waits
    its three seconds from this moment."""
    m = pub.list_window(coin, start, created=clock.t - 5, accepting=None, active=False, version="v2")
    m["positionIds"] = [str(int(t) + 1) for t in json.loads(m["clobTokenIds"])]
    pub.not_accepting.add(m["conditionId"])
    await e.account_once()
    await e.discover()
    await drain(e)
    if accepting:
        pub.not_accepting.clear()
        unpark(e)
        await drain(e)
    return mk.slug_of(coin, start)


def requests(x) -> list[int]:
    """The order requests made from now on (a refused one leaves nothing in the paper book's `placed`)."""
    calls: list[int] = []
    real = x.place

    async def place(specs, on_signed=None):
        calls.append(len(specs))
        return await real(specs, on_signed)
    x.place = place
    return calls


def waits(e, slug=BTC) -> float:
    """How long the window is parked for."""
    return e.timers[slug].when() - asyncio.get_running_loop().time()


class AnnouncementTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_first_order_goes_at_the_announcement_not_three_seconds_after_the_opening(self):
        e, clock, pub, x = make_engine()
        slug = await seen_open(e, clock, pub)
        opened = e.listings[slug].opened
        self.assertEqual(x.placed, [])
        self.assertAlmostEqual(waits(e), eng.OPEN_SETTLE_V2_S, delta=0.2)       # parked for its fixed wait
        self.assertIn("等交易所广播新市场", e.hold_note)
        clock.advance(1.2)
        e.on_new_market(slug, clock.t - 0.05)                             # the feed: announced 1.2 s after the opening
        self.assertNotIn(slug, e.timers)                                  # its timer dropped: queued now
        await drain(e)
        self.assertEqual({spec.ref.split("#")[0] for spec in x.placed}, {slug})
        (q,) = quotes(e, phase="active")
        self.assertAlmostEqual(q["placed"] - q["opened"], 1.2, delta=0.01)   # was: 3.0
        self.assertAlmostEqual(q["pushed"], opened + 1.2, delta=0.01)      # on record: the journal's 比广播晚几秒
        self.assertEqual(e.openings[slug]["push"], 1.2)
        self.assertIn("1.2 秒收到推送，最多等 3 秒发", "\n".join(e.openings_text()))

    async def test_without_an_announcement_the_fixed_wait_decides_as_before(self):
        e, clock, pub, x = make_engine()
        slug = await seen_open(e, clock, pub)
        clock.advance(eng.OPEN_SETTLE_V2_S - 0.1)
        unpark(e)
        await drain(e)
        self.assertEqual(x.placed, [])                                    # not yet
        clock.advance(0.1)
        unpark(e)
        await drain(e)
        (q,) = quotes(e, phase="active")
        self.assertAlmostEqual(q["placed"] - q["opened"], eng.OPEN_SETTLE_V2_S, delta=0.01)
        self.assertNotIn("pushed", q)
        clock.advance(0.4)
        e.on_new_market(slug)                                             # announced after it rested: on its record
        (q,) = quotes(e, phase="active")
        self.assertAlmostEqual(q["pushed"] - q["placed"], 0.4, delta=0.01)
        self.assertEqual(len(x.placed), 2)                                # and nothing sent again

    async def test_switched_off_an_announcement_sends_nothing(self):
        e, clock, pub, x = make_engine(settings(PREOPEN_OPEN_PUSH="off"))
        slug = await seen_open(e, clock, pub)
        clock.advance(1.2)
        e.on_new_market(slug)
        self.assertIn(slug, e.timers)                                     # still parked for its fixed wait
        await drain(e)
        self.assertEqual(x.placed, [])
        self.assertEqual(e.openings.get(slug), None)                      # (no request yet: no timeline)
        clock.advance(eng.OPEN_SETTLE_V2_S - 1.2)
        unpark(e)
        await drain(e)
        (q,) = quotes(e, phase="active")
        self.assertAlmostEqual(q["placed"] - q["opened"], eng.OPEN_SETTLE_V2_S, delta=0.01)
        self.assertAlmostEqual(q["placed"] - q["pushed"], eng.OPEN_SETTLE_V2_S - 1.2, delta=0.01)   # measured all the same

    async def test_a_token_refused_before_the_announcement_is_tried_again_at_it(self):
        """The announcement 3.6 s after the opening: the try at 3 s is refused "invalid token id" and was tried again
        two seconds on (resting 5 s after the opening, hundreds of shares behind); now at the announcement."""
        e, clock, pub, x = make_engine()
        slug = await seen_open(e, clock, pub)
        asked = requests(x)
        clock.advance(eng.OPEN_SETTLE_V2_S)
        refuse_token(x)
        unpark(e)
        await drain(e)
        self.assertEqual((asked, e.token_refusals[slug]), ([2], 1))
        self.assertAlmostEqual(waits(e), eng.TOKEN_RETRY_V2_S, delta=0.2)  # not announced: two seconds, as before
        clock.advance(0.6)
        e.on_new_market(slug)
        self.assertNotIn(slug, e.timers)
        await drain(e)
        self.assertEqual(asked, [2, 2])
        (q,) = quotes(e, phase="active")
        self.assertAlmostEqual(q["placed"] - q["opened"], eng.OPEN_SETTLE_V2_S + 0.6, delta=0.01)   # was: 5.0
        self.assertAlmostEqual(q["placed"] - q["pushed"], 0.0, delta=0.01)

    async def test_refused_after_the_announcement_one_quick_try_then_two_seconds(self):
        e, clock, pub, x = make_engine()
        slug = await seen_open(e, clock, pub)
        clock.advance(1.0)
        e.on_new_market(slug)
        refuse_token(x)
        await drain(e)                                                    # sent at the announcement: refused
        self.assertEqual(e.token_refusals[slug], 1)
        self.assertAlmostEqual(waits(e), eng.TOKEN_RETRY_PUSHED_S, delta=0.2)   # once more, soon
        clock.advance(eng.TOKEN_RETRY_PUSHED_S)
        refuse_token(x)
        unpark(e)
        await drain(e)
        self.assertEqual(e.token_refusals[slug], 2)
        self.assertAlmostEqual(waits(e), eng.TOKEN_RETRY_V2_S, delta=0.2)  # refused again: the two seconds (11-25: tries
        clock.advance(eng.TOKEN_RETRY_V2_S)                                # sooner went on being refused)
        unpark(e)
        await drain(e)
        self.assertEqual(len(quotes(e, phase="active")), 1)

    async def test_announced_while_the_refused_request_was_out_it_is_tried_again_at_once(self):
        e, clock, pub, x = make_engine()
        slug = await seen_open(e, clock, pub)
        clock.advance(eng.OPEN_SETTLE_V2_S)
        real = x.place

        async def place(specs, on_signed=None):
            clock.advance(0.1)
            e.on_new_market(slug)                                         # the announcement, the request still out
            return [Placed(spec.ref, "rejected", code="token_not_ready", message="invalid token id") for spec in specs]
        x.place = place
        unpark(e)
        await drain(e)
        self.assertAlmostEqual(waits(e), max(0.05, eng.WAIT_MARGIN_S), delta=0.04)   # was: two seconds
        x.place = real
        unpark(e)
        await drain(e)
        self.assertEqual(len(quotes(e, phase="active")), 1)

    async def test_announced_before_the_opening_was_seen_it_goes_once_the_clob_accepts(self):
        e, clock, pub, x = make_engine()
        slug = await seen_open(e, clock, pub, accepting=False)
        asks = pub.accept_asks
        e.on_new_market(slug)
        await drain(e)
        self.assertEqual((pub.accept_asks, x.placed), (asks + 1, []))     # asked at once; the CLOB still says no
        self.assertAlmostEqual(waits(e), eng.ARM_RETRY_S, delta=0.1)
        pub.not_accepting.clear()
        clock.advance(eng.ARM_RETRY_S)
        unpark(e)
        await drain(e)
        (q,) = quotes(e, phase="active")
        self.assertEqual(q["placed"], q["opened"])                        # sent the moment it accepted: no fixed wait

    async def test_a_market_announced_and_still_not_ready_is_not_asked_five_times_a_second(self):
        """The announcement skips the fixed wait; a market that then answers "not ready" waits it again, or it would be
        sent every 0.2 s (the CLOB's flag says open, the announcement is on record)."""
        e, clock, pub, x = make_engine()
        slug = await seen_open(e, clock, pub)
        asked = requests(x)
        clock.advance(1.0)
        e.on_new_market(slug)
        for side in mk.SIDES:
            x.reject[f"{slug}#0@0/{side}"] = ("rejected", "market_not_ready")
        await drain(e)
        self.assertEqual(asked, [2])
        self.assertIn(slug, e.push_spent)                                 # used up (12-16: was forgotten, and taken
        clock.advance(eng.ARM_RETRY_S)                                    # again each time it was said again)
        unpark(e)
        await drain(e)                                                    # seen open again: its fixed wait, from now
        self.assertEqual(asked, [2])
        self.assertAlmostEqual(waits(e), eng.OPEN_SETTLE_V2_S, delta=0.2)
        clock.advance(eng.OPEN_SETTLE_V2_S)
        unpark(e)
        await drain(e)
        self.assertEqual((asked, len(quotes(e, phase="active"))), ([2, 2], 1))

    async def test_only_a_coming_window_of_the_bots_own_markets_is_taken_and_once(self):
        e, clock, pub, x = make_engine()
        slug = await seen_open(e, clock, pub)
        for other in (mk.slug_of("sol", START), "will-it-rain-in-paris", "btc-updown-5m-12345", "", mk.slug_of("btc", T0 - 600)):
            e.on_new_market(other)
        self.assertEqual((e.pushed, x.placed), ({}, []))
        self.assertIn(slug, e.timers)
        clock.advance(1.0)
        e.on_new_market(slug)
        heard = e.pushed[slug]
        await drain(e)
        clock.advance(5.0)
        e.on_new_market(slug)                                             # said again: nothing more
        await drain(e)
        self.assertEqual((e.pushed[slug], len(x.placed)), (heard, 2))
        self.assertEqual(list(e.push_lags), [1.0])
        clock.advance(START - clock.t + eng.PUSH_KEPT_S + 1)
        e.prune_memory()
        self.assertEqual(e.pushed, {})                                    # not kept for ever

    async def test_the_engine_stopping_or_paused_an_announcement_sends_nothing(self):
        e, clock, pub, x = make_engine()
        slug = await seen_open(e, clock, pub)
        e.pause("测试")
        clock.advance(1.0)
        e.on_new_market(slug)
        await drain(e)
        self.assertEqual(x.placed, [])


class ReportTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_check_and_the_page_show_the_feed(self):
        e, clock, pub, x = make_engine()
        self.assertEqual((e.feed, e.feed_text(), e.report()["feed"]), (None, "", ""))   # no feed given: nothing said
        self.assertNotIn("新市场推送", e.check_text())
        now = [100.0]
        e.feed = MarketFeed(e.on_new_market, clock=clock, enabled=lambda: e.s.open_push, monotonic=lambda: now[0])
        line = next(t for t in e.check_text().splitlines() if "新市场推送" in t)
        self.assertTrue(line.startswith("⚠️ 新市场推送：没连上"), line)
        self.assertIn("这期间按固定秒数发第一张单", line)
        e.feed.connected, e.feed.connected_at, e.feed.heard_at, e.feed.pushes = True, 40.0, 99.0, 7
        e.feed.delays.extend([0.05, 0.06, 0.3])
        slug = await seen_open(e, clock, pub)
        clock.advance(1.5)
        e.on_new_market(slug)
        line = next(t for t in e.check_text().splitlines() if "新市场推送" in t)
        self.assertEqual(line, "✅ 新市场推送：已连接 1 分，收到 7 条新市场推送，送达中位 60 毫秒；"
                               "推送比看到开放晚 1.5～1.5 秒（中位 1.5，最近 1 场）")
        self.assertEqual(e.report()["feed"], line[len("✅ 新市场推送："):])
        e.apply_settings(settings(PREOPEN_OPEN_PUSH="off"))
        line = next(t for t in e.check_text().splitlines() if "新市场推送" in t)
        self.assertEqual(line, "✅ 新市场推送：已关闭（PREOPEN_OPEN_PUSH=off），只按固定秒数发第一张单")

    def test_the_page_names_the_feed_the_setting_and_the_second_table(self):
        self.assertIn('...(d.feed ? [["新市场推送", d.feed]] : [])', web.PAGE)
        self.assertIn('"PREOPEN_OPEN_DELAY_SECONDS", "PREOPEN_OPEN_PUSH"]', web.PAGE)      # in the 参数 page's section
        self.assertIn('id="jPush"', web.PAGE)
        self.assertIn('$("jPushBox").hidden = !(d.by_push || []).length', web.PAGE)
        self.assertIn("比交易所广播新市场晚几秒挂上", web.PAGE)


class SettingTest(unittest.IsolatedAsyncioTestCase):
    def test_on_unless_switched_off(self):
        self.assertTrue(config.from_env(ENV).open_push)
        for raw, want in (("on", True), ("off", False), ("", True)):
            self.assertEqual(config.from_env({**ENV, "PREOPEN_OPEN_PUSH": raw}).open_push, want, raw)
        with self.assertRaises(config.ConfigError):
            config.from_env({**ENV, "PREOPEN_OPEN_PUSH": "maybe"})
        self.assertIn("PREOPEN_OPEN_PUSH", config.CONTROL_KEY_SET)
        self.assertEqual(config.CONTROL_FORMS["PREOPEN_OPEN_PUSH"]["kind"], "choice")
        self.assertEqual(config.current_values(config.from_env({**ENV, "PREOPEN_OPEN_PUSH": "off"}))["PREOPEN_OPEN_PUSH"], "off")
        self.assertNotIn("PREOPEN_OPEN_PUSH", config.MARKET_KEYS)          # one feed: not a market's own

    async def test_the_page_switches_it_without_moving_an_order(self):
        e, clock, pub, x = make_engine(settings(**ENV))
        pub.list_range(["btc", "eth"], mk.window_starts(clock.t, e.s)[:2])
        await tick(e)
        resting = sorted(q["key"] for q in e.ledger.rows.values() if q["phase"] == "active")
        self.assertEqual(len(resting), 4)
        with tempfile.TemporaryDirectory() as d:
            c = Console(e, ENV, Path(d) / "c.json", {})
            ok, text = await c.change({"name": "PREOPEN_OPEN_PUSH", "value": "off"})
            self.assertTrue(ok, text)
            self.assertFalse(e.s.open_push)
            await tick(e)
            self.assertEqual(sorted(q["key"] for q in e.ledger.rows.values() if q["phase"] == "active"), resting)
            self.assertEqual(x.cancel_calls, [])


class WiringTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_program_gives_the_engine_its_feed_and_no_test_can_connect(self):
        with tempfile.TemporaryDirectory() as d:
            s = config.from_env({**ENV, "PREOPEN_DB": str(Path(d) / "preopen.sqlite3")})
            seen = {}

            async def engine_run(engine):
                seen["engine"] = engine
            with mock.patch.object(main.Engine, "run", engine_run), \
                    mock.patch.object(main.Engine, "notify", lambda self, text, key="", every_s=600: True):
                await main.run(s, dict(ENV), {}, [])
            e = seen["engine"]
            self.assertIsInstance(e.feed, MarketFeed)
            self.assertEqual(e.feed.on_new_market, e.on_new_market)
            self.assertTrue(e.feed.enabled())
            e.s = settings(PREOPEN_OPEN_PUSH="off")                       # read at each use: switched on the page
            self.assertFalse(e.feed.enabled())
            with self.assertRaises(OSError):                               # helpers: the tests never dial out
                e.feed._open()
        self.assertEqual(feed.URL, "wss://ws-subscriptions-clob.polymarket.com/ws/market")


class Socket:
    """A WebSocket connection as the feed uses one: frames to receive (an exception among them is raised), what was sent."""

    def __init__(self, *frames):
        self.sent: list[str] = []
        self.frames: asyncio.Queue = asyncio.Queue()
        for f in frames:
            self.frames.put_nowait(f)
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed = True
        return False

    async def send(self, text):
        self.sent.append(text)

    async def recv(self):
        item = await self.frames.get()
        if isinstance(item, Exception):
            raise item
        return item


def announcement(slug=BTC, at=1797400000123, **extra):
    return json.dumps({"event_type": "new_market", "slug": slug, "timestamp": str(at), "market": "0xabc", **extra})


class FeedTest(unittest.IsolatedAsyncioTestCase):
    def test_a_frame_hands_on_its_announcements_and_nothing_else(self):
        heard = []
        f = MarketFeed(lambda slug, at: heard.append((slug, at)), clock=lambda: 1797400000.2)
        f.take(announcement())
        f.take(announcement().encode())                                   # bytes too
        f.take(json.dumps([json.loads(announcement("eth-updown-5m-1797439200")), {"event_type": "book", "slug": "x"}]))
        self.assertEqual(heard, [(BTC, 1797400000.123)] * 2 + [("eth-updown-5m-1797439200", 1797400000.123)])
        self.assertEqual((f.pushes, [round(d, 3) for d in f.delays]), (3, [0.077] * 3))
        for junk in ("PONG", "PING", "", "not json", "[1, 2]", "42", json.dumps({"event_type": "price_change", "slug": BTC}),
                     json.dumps({"event_type": "new_market"}), json.dumps({"event_type": "new_market", "slug": 7}),
                     json.dumps({"event_type": "new_market", "slug": "x" * 201}), None, 3.5,
                     "[" + announcement() + "," * (feed.MAX_FRAME + 1)):
            f.take(junk)
        self.assertEqual(len(heard), 3)
        f.take(announcement(at="soon"))                                   # a time that cannot be read: taken, time 0
        f.take(json.dumps({"event_type": "new_market", "slug": BTC}))
        self.assertEqual(heard[3:], [(BTC, 0.0)] * 2)
        self.assertEqual(len(f.delays), 3)                                # no delay told without the event's time

    def test_the_engines_trouble_with_one_announcement_does_not_end_the_connection(self):
        def boom(slug, at):
            raise RuntimeError("ledger")
        f = MarketFeed(boom)
        with self.assertLogs("preopen.feed", "ERROR"):
            f.take(announcement())
        self.assertEqual(f.pushes, 1)

    async def test_it_subscribes_to_every_new_market_pings_and_ends_when_told(self):
        heard, sock = [], Socket()
        f = MarketFeed(lambda slug, at: heard.append(slug), connect=lambda: sock, ping_s=0.03, silent_s=5.0)
        self.assertFalse(f.healthy())
        self.assertIn("没连上", f.state_text())
        stop = asyncio.Event()
        task = asyncio.create_task(f.session(stop))
        await asyncio.sleep(0.01)
        self.assertEqual(json.loads(sock.sent[0]), {"assets_ids": [], "type": "market", "custom_feature_enabled": True})
        self.assertTrue(f.healthy())
        sock.frames.put_nowait(announcement())
        sock.frames.put_nowait("PONG")
        await asyncio.sleep(0.12)
        self.assertEqual(heard, [BTC])
        self.assertGreaterEqual(sock.sent.count("PING"), 2)               # the server's keep-alive: text, every ping_s
        self.assertIn("已连接", f.state_text())
        self.assertIn("收到 1 条新市场推送", f.state_text())
        stop.set()
        await asyncio.wait_for(task, 1.0)
        self.assertTrue(sock.closed)

    async def test_a_connection_gone_silent_is_given_up(self):
        sock = Socket("PONG")
        f = MarketFeed(lambda slug, at: None, connect=lambda: sock, ping_s=0.02, silent_s=0.08)
        with self.assertRaises(ConnectionError) as raised:
            await asyncio.wait_for(f.session(asyncio.Event()), 1.0)
        self.assertIn("没有任何消息", str(raised.exception))
        self.assertTrue(sock.closed)

    async def test_a_lost_connection_is_made_again_each_failure_in_a_row_later(self):
        made, slept = [], []
        stop = asyncio.Event()

        def connect():
            made.append(len(made))
            if len(made) == 5:
                stop.set()
            raise OSError("refused")
        f = MarketFeed(lambda slug, at: None, connect=connect, retry_s=(0.01, 0.02, 0.03))
        real = asyncio.wait_for

        async def wait_for(aw, timeout):
            slept.append(timeout)
            return await real(aw, timeout)
        with mock.patch.object(feed.asyncio, "wait_for", wait_for):
            await real(f.run(stop), 2.0)
        self.assertEqual(len(made), 5)
        self.assertEqual(slept, [0.01, 0.02, 0.03, 0.03, 0.03])           # the last wait ends at once: stopped
        self.assertEqual((f.failures, f.connected), (5, False))
        self.assertIn("OSError: refused", f.state_text())
        self.assertIn("连续失败 5 次", f.state_text())

    async def test_a_connection_that_held_starts_the_count_again(self):
        now = [0.0]
        stop = asyncio.Event()
        socks = [Socket(), Socket(ConnectionResetError("reset")), Socket(ConnectionResetError("reset"))]
        socks[0].frames.put_nowait(ConnectionResetError("reset"))
        made = []

        def connect():
            made.append(1)
            if len(made) == 1:
                now[0] += 1.0
                raise OSError("refused")                                  # one failure before the long connection
            sock = socks[len(made) - 2]
            now[0] += feed.STEADY_S + 1 if len(made) == 2 else 1.0        # the first connection holds a minute
            return sock
        f = MarketFeed(lambda slug, at: None, connect=connect, retry_s=(0.01, 0.5, 9.0), monotonic=lambda: now[0])
        counts = []
        real = asyncio.wait_for

        async def wait_for(aw, timeout):
            if not asyncio.iscoroutine(aw) or aw.cr_code.co_name != "recv":   # the waits between connections
                counts.append((f.failures, timeout))
                if len(counts) == 3:
                    stop.set()
            return await real(aw, timeout)
        with mock.patch.object(feed.asyncio, "wait_for", wait_for):
            await real(f.run(stop), 3.0)
        # refused (1: 0.01 s); held a minute then lost (the count from 1 again: 0.01 s); lost at once (2: 0.5 s)
        self.assertEqual(counts, [(1, 0.01), (1, 0.01), (2, 0.5)])

    async def test_switched_off_nothing_is_connected(self):
        made = []
        on = [False]
        stop = asyncio.Event()
        f = MarketFeed(lambda slug, at: None, connect=lambda: made.append(1), enabled=lambda: on[0])
        self.assertIn("已关闭", f.state_text())
        task = asyncio.create_task(f.run(stop))
        await asyncio.sleep(0.05)
        self.assertEqual(made, [])
        stop.set()
        await asyncio.wait_for(task, 1.0)

    async def test_switched_off_a_connection_in_use_is_closed(self):
        on = [True]
        sock = Socket()
        f = MarketFeed(lambda slug, at: None, connect=lambda: sock, enabled=lambda: on[0], ping_s=0.02)
        task = asyncio.create_task(f.session(asyncio.Event()))
        await asyncio.sleep(0.03)
        self.assertTrue(f.healthy())
        on[0] = False
        await asyncio.wait_for(task, 1.0)
        self.assertTrue(sock.closed)

    async def test_without_the_library_it_says_so_and_stays_off(self):
        stop = asyncio.Event()

        def connect():
            stop.set()
            raise ImportError("No module named 'websockets'")
        f = MarketFeed(lambda slug, at: None, connect=connect)
        await asyncio.wait_for(f.run(stop), 1.0)
        self.assertIn("缺 websockets 库", f.state_text())
        self.assertFalse(f.healthy())


class RealLibraryTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_feed_over_the_websockets_library_and_a_server_on_this_machine(self):
        """The connection as the program makes it (feed.dial: the library's own, its arguments, text PING / PONG),
        against a server on 127.0.0.1 that plays Polymarket's: an argument the installed library does not take would
        otherwise show only in production, as a feed that never connects."""
        try:
            import websockets
        except ImportError:
            self.skipTest("websockets is not installed")
        import helpers
        got, pings = [], []

        async def server(ws):
            got.append(json.loads(await ws.recv()))
            await ws.send(announcement())
            async for message in ws:
                pings.append(message)
                await ws.send("PONG")
        heard = []
        with mock.patch.dict("os.environ", {"NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}):
            async with websockets.serve(server, "127.0.0.1", 0) as listening:
                port = listening.sockets[0].getsockname()[1]
                f = MarketFeed(lambda slug, at: heard.append((slug, at)), url=f"ws://127.0.0.1:{port}",
                               connect=lambda: helpers.real_dial(f"ws://127.0.0.1:{port}"), ping_s=0.05, silent_s=2.0,
                               retry_s=(0.05,))
                stop = asyncio.Event()
                task = asyncio.create_task(f.run(stop))
                for _ in range(100):
                    if heard and len(pings) >= 2:
                        break
                    await asyncio.sleep(0.02)
                self.assertEqual(got, [{"assets_ids": [], "type": "market", "custom_feature_enabled": True}])
                self.assertEqual(heard, [(BTC, 1797400000.123)])
                self.assertEqual(set(pings), {"PING"})
                self.assertTrue(f.healthy())
                self.assertEqual((f.connects, f.failures, f.last_error), (1, 0, ""))
                stop.set()
                await asyncio.wait_for(task, 3.0)
                self.assertFalse(f.connected)


class JournalTest(unittest.TestCase):
    def records(self):
        """Four first levels by how long after the announcement they rested, one before it, one never announced."""
        out = []
        for i, behind in enumerate((-0.4, 0.2, 0.3, 0.8, 2.1, 4.0, None)):
            start = T0 + 300 * i
            placed = start - 3000
            extra = {"placed": placed, "opened": placed - 3.0}
            if behind is not None:
                extra["pushed"] = placed - behind
            out.append(rec("btc", start, 0, "up", {"up": [(100, 10)]} if i % 2 else {}, **extra))
        return out

    def test_the_first_level_by_how_long_after_the_announcement_it_rested(self):
        j = journal.journal(self.records(), T0 + 86400, 60)
        self.assertEqual([(r["bucket"], r["quotes"], r["filled"]) for r in j["by_push"]],
                         [("广播之前就挂上", 1, 0), ("广播后 0.5 秒内", 2, 1), ("0.5～1 秒", 1, 1), ("1～3 秒", 1, 0), ("广播 3 秒后", 1, 1)])
        self.assertEqual([(r["bucket"], r["quotes"]) for r in j["by_speed"]], [("2～5 秒", 7)])   # the old table: all alike
        table = journal.speed_table(j)
        self.assertEqual(table[0][0], "开放后几秒挂上（第一档）")
        self.assertEqual(table[2], [])
        self.assertTrue(table[3][0].startswith("比交易所广播新市场晚几秒挂上"))
        self.assertEqual([row[:3] for row in table[4:9]], [["广播之前就挂上", 1, 0], ["广播后 0.5 秒内", 2, 1], ["0.5～1 秒", 1, 1],
                                                          ["1～3 秒", 1, 0], ["广播 3 秒后", 1, 1]])
        self.assertEqual(table[9][0], "怎么看")

    def test_no_announcement_on_record_no_second_table(self):
        j = journal.journal([rec("btc", T0, 0, "up", {}, placed=T0 - 3000, opened=T0 - 3003)], T0 + 86400, 60)
        self.assertEqual(j["by_push"], [])
        self.assertEqual(len(journal.speed_table(j)), 2)                  # as before: the head and the one row
        self.assertTrue(hasattr(export, "build"))


if __name__ == "__main__":
    unittest.main()

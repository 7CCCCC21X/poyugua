"""12-09 security re-review of 2d23368 (three read-only reviews: the orders, the web and Telegram, the settings and the
start): each finding that held, with its case. Each case fails on a23ca64 (2d23368 and its deploy fix), but the two
marked "kept": what a fix must not take away, true there too."""
import asyncio
import collections
import gzip
import io
import json
import os
import random
import re
import stat
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from decimal import Decimal as D
from pathlib import Path
from unittest import mock

from helpers import T0, Clock, make_engine, settings, tick

import main
from preopen import config, export, journal, redact, web, xlsx
from preopen import engine as eng
from preopen import markets as mk
from preopen.console import Console
from preopen import exchange as exch
from preopen.exchange import PaperExchange
from preopen.ledger import Ledger
from preopen.telegram import Reply, Telegram

try:
    import test_exchange as tx   # the SDK's fakes (it is in the image; a light checkout without it skips those cases)
except unittest.SkipTest:
    tx = None

ENV = {"PREOPEN_MARKETS": "btc,eth", "PREOPEN_AHEAD_MINUTES": "60"}
KEY = "0x" + "11" * 32
WEB_KEY = "correct-horse-battery-staple"
JSON = {"content-type": "application/json"}


def quotes(e, slug=None):
    return sorted((q for q in e.ledger.rows.values() if slug is None or q["slug"] == slug),
                  key=lambda q: (q["start"], q["coin"], q["level"], q["attempt"]))


# ---------------------------------------------------------------- the settings: the mode the process runs in (C1)
class LiveHeldStartTest(unittest.IsolatedAsyncioTestCase):
    """A start held live because live orders were left (LIVE off in the variables and the page's file): the console
    worked on that paper view. On a23ca64 a market's value or the review's cancel time put paper settings on the live
    engine (its orders still real, then labelled 模拟, and LIVE=off a change of nothing), and a global change switched it
    to paper unasked, withdrawing every order and restarting."""

    def setUp(self):
        live = config.from_env({**ENV, "LIVE": "on", "POLY_PRIVATE_KEY": KEY})
        x = PaperExchange(D("1000"), clock=Clock())
        x.live = True
        self.e, *_ = make_engine(live, exchange=x, clock=x.clock)
        self.e.pause("实盘账本里还有挂单")
        self.withdrawn = []

        async def withdraw_all(reason, deadline_s=60.0):
            self.withdrawn.append(reason)
            return 0
        self.e.withdraw_all = withdraw_all
        self.c = Console(self.e, {**ENV, "POLY_PRIVATE_KEY": KEY}, Path(tempfile.mkdtemp()) / "c.json", {})

    async def test_a_markets_own_value_keeps_the_live_mode(self):
        ok, text = await self.c.change({"market": "eth", "name": "PREOPEN_PRICE_CENTS", "value": "48"})
        self.assertTrue(ok, text)
        self.assertTrue(self.e.s.live)                                    # was: paper settings, real orders
        self.assertNotIn("LIVE", text)
        self.assertEqual(self.e.ms("eth").levels[0].price, D("0.48"))

    async def test_the_reviews_cancel_time_keeps_the_live_mode(self):
        ok, text = await self.c.set_cancel(130, "Telegram")
        self.assertTrue(ok, text)
        self.assertTrue(self.e.s.live)                                    # was: paper

    async def test_a_global_change_does_not_switch_to_paper(self):
        ok, text = await self.c.change({"name": "PREOPEN_MAX_OPEN_USD", "value": "100"})
        self.assertTrue(ok, text)
        self.assertEqual((self.withdrawn, self.e.restart, self.e.s.live), ([], False, True))   # was: withdrawn, restarted

    async def test_live_off_on_the_page_still_switches(self):
        """Kept: the mode pinned for every other change, LIVE=off itself still withdraws and switches."""
        ok, text = await self.c.change({"name": "LIVE", "value": "off", "confirm_live": True})
        self.assertTrue(ok, text)
        self.assertEqual((self.withdrawn, self.e.restart), (["切换到模拟盘"], True))
        self.assertEqual(config.load_overrides(self.c.path), {"LIVE": "off"})


# ---------------------------------------------------------------- the orders
class SnapshotTest(unittest.IsolatedAsyncioTestCase):
    """One open-orders list that leaves a resting order out (read page by page while orders come and go): on a23ca64 it
    was "gone" at once, and till its record was read it was not cancelled at its cancel time, nor by 🛑, a switch to
    paper or the exit, and may_rest() counted it as off the book."""

    async def asyncSetUp(self):
        self.e, self.clock, self.pub, self.x = make_engine(settings(PREOPEN_MARKETS="btc"))
        self.start = T0 + 1800
        self.pub.list_window("btc", self.start)
        await tick(self.e)
        (self.q,) = quotes(self.e)
        self.up = self.q["orders"]["up"]["id"]
        self.real = self.x.open_orders

    def leave_out(self, times=1):
        left = [times]

        async def open_orders():
            rows = await self.real()
            if left[0] > 0:
                left[0] -= 1
                return [r for r in rows if r.id != self.up]
            return rows
        self.x.open_orders = open_orders

    async def test_one_list_without_it_leaves_it_resting(self):
        self.leave_out()
        self.clock.advance(10)
        await self.e.account_once()
        self.assertEqual(self.q["orders"]["up"]["state"], "open")         # was: gone
        self.assertEqual(self.e.may_rest(), 2)                            # was: 1
        text = await self.e.emergency()
        self.assertNotIn(self.up, self.x.book)                            # was: resting, "all cancelled"
        self.assertIn("本程序的挂单都已撤掉", text)

    async def test_its_cancel_time_cancels_it(self):
        self.leave_out()
        self.clock.advance(10)
        await self.e.account_once()
        self.x.fail_read = RuntimeError("GET /data/order: 429")           # its record could not be read
        self.clock.t = self.start - 60
        await tick(self.e, account=False)
        self.assertIn(self.up, {i for call in self.x.cancel_calls for i in call})   # was: never sent
        self.assertNotIn(self.up, self.x.book)

    async def test_two_lists_in_a_row_without_it_take_it_off(self):
        """Kept: an order off the book is still found so, a list later."""
        self.leave_out(2)
        self.clock.advance(10)
        await self.e.account_once()
        self.clock.advance(10)
        await self.e.account_once()
        self.assertEqual(self.q["orders"]["up"]["state"], "gone")

    async def test_seen_again_between_the_two_it_starts_over(self):
        self.leave_out()
        self.clock.advance(10)
        await self.e.account_once()
        self.clock.advance(10)
        await self.e.account_once()                                       # there again
        self.assertNotIn("missing", self.q["orders"]["up"])
        self.leave_out()
        self.clock.advance(10)
        await self.e.account_once()
        self.assertEqual(self.q["orders"]["up"]["state"], "open")


class GhostReadTest(unittest.IsolatedAsyncioTestCase):
    """The sends judged refused whose cancel was answered are read for fills. On a23ca64 the cancel pass read them one
    by one before it went on, and again every 5 s while the reads failed: the next window's cancel waited for them."""

    def ghosts(self, e, n):
        start = T0 + 1800
        e.ghosts = {f"0xg{i}": {"start": start, "slug": mk.slug_of("btc", start), "side": "up", "answered": "canceled"}
                    for i in range(n)}

    async def test_the_reads_do_not_hold_the_cancel_pass(self):
        e, clock, pub, x = make_engine(settings(**ENV))
        self.ghosts(e, 12)

        async def order(h):
            await asyncio.sleep(0.2)
            return None
        x.order = order
        began = time.monotonic()
        await e.cancel_pass()
        self.assertLess(time.monotonic() - began, 0.15)                   # was 2.4 s: 12 reads of 0.2 s in turn
        began = time.monotonic()
        await e.ghost_reader
        self.assertLess(time.monotonic() - began, 1.0)                    # side by side, GHOST_READS_AT_ONCE at a time
        self.assertEqual(e.ghosts, {})                                    # read: none of them rested

    async def test_a_failed_read_is_asked_again_later_and_later(self):
        e, clock, pub, x = make_engine(settings(**ENV))
        self.ghosts(e, 1)
        reads = []

        async def order(h):
            reads.append(clock.t)
            raise RuntimeError("GET /data/order: 502")
        x.order = order
        await e.ghost_pass(clock.t)
        for _ in range(6):                                                # 30 s of passes, one every 5 s
            clock.advance(eng.SWEEP_EVERY_S)
            await e.ghost_pass(clock.t)
        self.assertLess(len(reads), 4)                                    # was 7: at every pass
        self.assertIn("0xg0", e.ghosts)                                   # kept, read again later
        self.assertGreater(e.ghosts["0xg0"]["read_at"], clock.t)

    async def test_a_hanging_read_is_cut_off(self):
        e, clock, pub, x = make_engine(settings(**ENV))
        self.ghosts(e, 1)

        async def order(h):
            await asyncio.sleep(3600)
        x.order = order
        with mock.patch.object(eng, "GHOST_READ_S", 0.05):
            await asyncio.wait_for(e.ghost_pass(clock.t), 1.0)
        self.assertEqual(e.ghosts["0xg0"]["read_tries"], 1)


class StartScaleTest(unittest.IsolatedAsyncioTestCase):
    """A day of deep levels (40000 records): on a23ca64 the start wrote each record taken over on its own (1.7 s, the
    event loop waiting) and began the cancel loop only after the first read of the account, which pages through every
    open order when live."""

    async def test_the_cancels_go_out_while_the_first_account_read_pages(self):
        e, clock, pub, x = make_engine(settings(**ENV))
        gate, passes = asyncio.Event(), []

        async def account_once():
            await gate.wait()

        async def cancel_pass(sweep_all=False):
            passes.append(clock.t)
        e.account_once, e.cancel_pass = account_once, cancel_pass
        task = asyncio.create_task(e.run())
        try:
            for _ in range(200):
                if passes:
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(passes)                                       # was: none till the read was done
        finally:
            gate.set()
            e.stop.set()
            await asyncio.wait_for(task, 10)

    async def test_the_records_taken_over_are_written_in_one_go(self):
        e, clock, pub, x = make_engine(settings(**ENV))
        for coin in ("btc", "eth"):
            pub.list_window(coin, T0 + 1800)
        await tick(e)
        self.assertGreaterEqual(len(e.open_quotes()), 2)
        writes = []
        real = e.ledger.save_many
        e.ledger.save_many = lambda qs: (writes.append(len(qs)), real(qs))[1]
        e.take_over()
        self.assertEqual(writes, [len(e.open_quotes())])                  # was: one write a record


class BatchTest(unittest.IsolatedAsyncioTestCase):
    """More than 15 orders: a level's two (one record) never in different requests. On a23ca64 it was 14 to a request,
    which kept the pairs together only while every side was signed: one side missing shifted every pair after it."""

    def test_a_record_is_never_cut(self):
        class Spec:
            def __init__(self, ref):
                self.ref = ref
        items = [(Spec("r0/up"), None, "")] + [(Spec(f"r{i}/{side}"), None, "") for i in range(1, 9) for side in ("up", "down")]
        cut = exch.batches(items)
        self.assertEqual([len(b) for b in cut], [15, 2])
        for b in cut:
            self.assertLessEqual(len(b), 15)
        where = collections.defaultdict(set)
        for n, b in enumerate(cut):
            for spec, _, _ in b:
                where[spec.ref.rpartition("/")[0]].add(n)
        self.assertTrue(all(len(v) == 1 for v in where.values()), dict(where))

    async def test_the_requests_sent_keep_each_level_whole(self):
        if tx is None:
            self.skipTest("polymarket-client is not installed")
        x, c = tx.live()
        specs = tx.pairs(18)
        del specs[1]                                                      # the first level's down side not signed
        c.answers = [[tx.accepted(f"0x{i:064x}") for i in range(15)], [tx.accepted(f"0x{i:064x}") for i in range(15, 17)]]
        out = await x.place(specs)
        record = {str(10**70 + i): i // 2 for i in range(18)}
        for b in c.posted:
            for other in c.posted:
                if other is not b:
                    self.assertFalse({record[o.token_id] for o in b} & {record[o.token_id] for o in other})   # was: one cut
        self.assertTrue(all(p.status == "open" for p in out))


# ---------------------------------------------------------------- the web console
class WebApp:
    ACTIONS = ("pause", "resume", "emergency")

    def __init__(self):
        self.calls = []

    def report(self):
        return {"ok": True}

    def settings(self):
        return {}

    async def action(self, body):
        self.calls.append(body)
        return "done"

    async def change(self, body):
        self.calls.append(body)
        return True, "saved"


async def raw(port: int, data: bytes) -> bytes:
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(data)
    await w.drain()
    answer = await asyncio.wait_for(r.read(), 5)
    w.close()
    return answer.split(b"\r\n", 1)[0]


class LoginTest(unittest.IsolatedAsyncioTestCase):
    async def test_another_sites_page_cannot_have_its_visitors_guess(self):
        """A login is a "simple" POST to a browser: on a23ca64 another site's page could send it with any Content-Type,
        no question asked, from each visitor's address (each one a source of its own), and time the answer."""
        s = web.WebServer(0, WebApp(), web_key=WEB_KEY)
        body = json.dumps({"key": "guess"}).encode()
        for headers, status in (({"content-type": "text/plain"}, 400),
                                ({}, 400),
                                ({**JSON, "sec-fetch-site": "cross-site"}, 403),
                                ({**JSON, "origin": "https://evil.example", "host": "console.example"}, 403)):
            answer = await s.respond("POST", "/api/login", {"x-forwarded-for": "203.0.113.9", **headers}, body)
            self.assertEqual(answer[0], status, headers)                  # was 401: guessed, and counted against the key
        self.assertEqual(s.fails, {})
        status, *_ = await s.respond("POST", "/api/login", {**JSON, "sec-fetch-site": "same-origin"}, json.dumps({"key": WEB_KEY}).encode())
        self.assertEqual(status, 200)

    def test_past_the_ceiling_every_key_is_refused(self):
        """Fresh sources with fewer than 3 wrong keys each could go on guessing on a23ca64, however many there were."""
        s = web.WebServer(0, WebApp(), web_key=WEB_KEY)
        now = 1_000_000.0
        for i in range(1000):
            s.failed(f"10.0.{i // 256}.{i % 256}", now + i * 0.1)
        self.assertTrue(s.locked("192.0.2.1", now + 100))                 # was: a new source may try
        self.assertFalse(s.locked("192.0.2.1", now + 100 + web.LOGIN_WINDOW_S))   # once they are old, again

    def test_an_ipv6_network_is_one_source(self):
        """A network hands its machines any address in its /64: on a23ca64 each one was a source of its own."""
        src = web.WebServer.source
        self.assertEqual(src({"x-forwarded-for": "2001:db8:1:2::1"}), src({"x-forwarded-for": "2001:db8:1:2:ffff::9"}))
        self.assertNotEqual(src({"x-forwarded-for": "2001:db8:1:2::1"}), src({"x-forwarded-for": "2001:db8:1:3::1"}))
        self.assertEqual(src({"x-forwarded-for": "::ffff:203.0.113.9"}), "203.0.113.9")
        self.assertEqual(src({"x-forwarded-for": "203.0.113.9"}), "203.0.113.9")
        s = web.WebServer(0, WebApp(), web_key=WEB_KEY)
        for i in range(web.LOGIN_FAILS_MAX):
            s.failed(src({"x-forwarded-for": f"2001:db8:1:2::{i + 1:x}"}), 1000.0)
        self.assertTrue(s.locked(src({"x-forwarded-for": "2001:db8:1:2::beef"}), 1001.0))

    def test_a_check_does_not_walk_every_source(self):
        """locked() rebuilt every source's failures at each request on a23ca64: 15 ms a request at 40000 sources."""
        s = web.WebServer(0, WebApp(), web_key=WEB_KEY)
        now = 1_000_000.0
        for i in range(40000):
            s.failed(f"src{i}", now)
        began = time.perf_counter()
        for j in range(100):
            s.locked(f"new{j}", now + 1)
        self.assertLess(time.perf_counter() - began, 0.3)                 # was 1.5 s

    async def test_a_login_body_that_never_comes_is_a_wrong_key(self):
        """On a23ca64 a held login body was answered 400 after 5 s and never counted: four addresses could hold every
        login place (8 each of 32) for as long as they liked, unseen."""
        self.assertGreater(web.OPEN_MAX, 4 * web.SOURCE_CONNECTIONS_MAX)   # was 32 and 4 × 8
        s = web.WebServer(0, WebApp(), web_key=WEB_KEY, session_secret=b"k" * 32, host="127.0.0.1")
        await s.start()
        port = s.server.sockets[0].getsockname()[1]
        try:
            with mock.patch.object(web, "LOGIN_READ_S", 0.2):
                line = await raw(port, b"POST /api/login HTTP/1.1\r\nContent-Type: application/json\r\nContent-Length: 50\r\n\r\n")
            self.assertEqual(line, b"HTTP/1.1 400 Bad Request")
            self.assertEqual(len(s.fails.get("127.0.0.1", ())), 1)        # was: not counted
        finally:
            await s.close()


class PageResumeTest(unittest.IsolatedAsyncioTestCase):
    """The page's ▶️ named no pause on a23ca64: confirmed after a later 🛑 or the guard's pause (the dialog open, the
    request slow), it lifted that one, and nobody was told."""

    async def test_a_resume_lifts_only_the_pause_it_was_shown(self):
        e, clock, *_ = make_engine(settings(**ENV))
        told = []
        c = Console(e, ENV, Path(tempfile.mkdtemp()) / "c.json", {}, notify=told.append)
        e.pause("网页上点了 ⏸ 暂停")
        shown = e.pause_mark()                                            # the status the page showed
        clock.advance(5)
        e.pause(eng.EXTERNAL_WHY, "BTC 11-24 03:10，共 1 场")               # meanwhile: the guard's
        with self.assertRaises(ValueError) as said:
            await c.action({"action": "resume", "mark": shown})
        self.assertIn("又暂停过", str(said.exception))
        self.assertTrue(e.paused)                                         # was: resumed
        with self.assertRaises(ValueError):
            await c.action({"action": "resume"})                          # no mark: a page from before
        self.assertTrue(e.paused)
        self.assertEqual(e.report()["pause_mark"], e.pause_mark())
        self.assertEqual(await c.action({"action": "resume", "mark": e.report()["pause_mark"]}), "已恢复挂单")
        self.assertFalse(e.paused)
        self.assertIn("▶️ 网页上恢复了挂单", told)                          # was: not told
        self.assertEqual(await c.action({"action": "resume", "mark": "-"}), "现在没暂停，不用恢复")

    def test_the_page_sends_the_mark_it_showed(self):
        self.assertIn('act("resume", "恢复挂单？", {mark: (state.report && state.report.pause_mark) || ""})', web.PAGE)


# ---------------------------------------------------------------- Telegram
def tap(uid: int, data: str) -> dict:
    return {"update_id": uid, "callback_query": {"id": f"c{uid}", "data": data, "from": {"id": 5},
                                                 "message": {"message_id": 100 + uid, "chat": {"id": 5}, "date": int(time.time())}}}


class TelegramLaneTest(unittest.IsolatedAsyncioTestCase):
    """On a23ca64 the reader waited for a free turn before it read on: four slow reports and one more update, anyone's
    tap, held every later update, ⏸ and its confirmation too, till a report was done."""

    def tg(self, batches_):
        tg = Telegram("1:x", "5", admins=["5"])
        tg.posts = []

        async def post(method, **kw):
            tg.posts.append((method, kw))
            if method == "getUpdates":
                if batches_:
                    return batches_.pop(0)
                await asyncio.sleep(3600)
            return True
        tg._post = post
        return tg

    async def run_reader(self, tg, handle, until):
        task = asyncio.create_task(tg.commands(handle))
        try:
            await asyncio.wait_for(until(), 1.0)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_a_pause_after_five_slow_taps_is_handled_at_once(self):
        slow, done = asyncio.Event(), asyncio.Event()

        async def handle(cmd, args):
            if cmd == "/pause!":
                done.set()
                return Reply("paused")
            await slow.wait()
            return Reply("ok")
        tg = self.tg([[tap(1, "exp_all"), tap(2, "exp_7"), tap(3, "rev_all"), tap(4, "exp_30"), tap(5, "exp_1"), tap(6, "pause!")]])
        try:
            await self.run_reader(tg, handle, done.wait)                  # was: not before a slow one ended
        finally:
            slow.set()

    async def test_past_the_waiting_line_a_tap_is_told_busy(self):
        slow = asyncio.Event()

        async def handle(cmd, args):
            await slow.wait()
            return Reply("ok")
        n = 4 + 50 + 1
        tg = self.tg([[tap(i, f"exp_{i}") for i in range(1, n + 1)]])

        async def told():
            while not any(m == "answerCallbackQuery" and kw.get("callback_query_id") == f"c{n}" for m, kw in tg.posts):
                await asyncio.sleep(0.01)
        try:
            await self.run_reader(tg, handle, told)
        finally:
            slow.set()
        said = [kw["text"] for m, kw in tg.posts if m == "answerCallbackQuery" and kw.get("callback_query_id") == f"c{n}"]
        self.assertIn("前面的请求还在处理", said[0])

    def test_a_resume_typed_with_its_mark_is_not_held_by_slow_ones(self):
        tg = Telegram("1:x", "5", admins=["5"])

        def typed(text):
            return {"message": {"message_id": 1, "chat": {"id": 5}, "from": {"id": 5}, "date": int(time.time()), "text": text}}
        self.assertTrue(tg.urgent(typed("/resume!3f2a")))                 # was: queued behind the slow reports
        self.assertTrue(tg.urgent(typed("/pause")))
        self.assertFalse(tg.urgent(typed("/export 7")))


# ---------------------------------------------------------------- the secrets' words (W5)
SECRET = "0x" + "5a" * 32


class RedactTest(unittest.IsolatedAsyncioTestCase):
    """2d23368 blotted the secrets out of send() and problem() only: a tap's answer and the page's texts went out as
    they were, and a text cut before it was blotted out kept half a secret."""

    def setUp(self):
        self.saved = (set(redact._words), {k: getattr(redact, k) for k in ("_state", "_pattern") if hasattr(redact, k)})
        redact.register(SECRET)

    def tearDown(self):
        redact._words.clear()
        redact._words.update(self.saved[0])
        for k, v in self.saved[1].items():
            setattr(redact, k, v)

    def leaks(self, text) -> bool:
        text = text.lower() if isinstance(text, str) else text.decode("utf-8", "replace").lower()
        word = SECRET[2:]
        return any(word[i:i + 16] in text for i in range(len(word) - 15))

    async def test_a_taps_answer(self):
        tg = Telegram("1:x", "5", admins=["5"])
        sent = []

        class Answer:
            def json(self):
                return {"ok": True, "result": True}

        class Http:
            async def post(self, url, json=None, **kw):
                sent.append(json or {})
                return Answer()
        tg.http = Http()

        async def handle(cmd, args):
            raise RuntimeError(f"signing failed for key {SECRET.upper()}")
        msg = {"message_id": 7, "chat": {"id": 5}, "date": int(time.time())}
        await tg.on_tap({"id": "c1", "data": "x", "from": {"id": 5}, "message": msg}, msg, "x", True, handle)
        texts = [p.get("text", "") for p in sent]
        self.assertTrue(texts)
        self.assertFalse(any(self.leaks(t) for t in texts), texts)        # was: the whole key, in the answer and the edit

    async def test_the_pages_answers(self):
        class App(WebApp):
            def report(self):
                return {"pause_detail": f"撤单时出错（{SECRET}）"}

            async def action(self, body):
                raise ValueError(f"切换没完成（{SECRET}）")
        s = web.WebServer(0, App(), web_key=WEB_KEY)
        bearer = {"authorization": "Bearer " + WEB_KEY, **JSON}
        status, _, body, _ = await s.respond("POST", "/api/action", bearer, b'{"action":"pause"}')
        self.assertEqual(status, 400)
        self.assertFalse(self.leaks(body), body)                          # was: the whole key
        status, _, body, _ = await s.respond("GET", "/api/status", bearer, b"")
        self.assertFalse(self.leaks(body), body)

    def test_a_text_cut_after_it_is_blotted_out(self):
        e, *_ = make_engine(settings(**ENV))
        e.refuse("auth", "x" * 100 + SECRET)
        self.assertFalse(self.leaks(e.refused_reason), e.refused_reason)  # was: 18 hex digits of it
        self.assertFalse(any(self.leaks(text) for _, text in e.errors))
        e.set_cooldown("y" * 110 + SECRET, 5)
        self.assertFalse(self.leaks(e.cooldown_reason))

    def test_the_exports(self):
        self.assertFalse(self.leaks(journal.to_csv([["拒单原话", f"invalid signature {SECRET}"]])))
        book = xlsx.workbook([xlsx.Sheet("拒单", [["原话"], [f"invalid signature {SECRET}"]])])
        with zipfile.ZipFile(io.BytesIO(book)) as z:
            self.assertFalse(any(self.leaks(z.read(n)) for n in z.namelist()))
        parts, n, _ = export.jsonl_gz([{"words": f"invalid signature {SECRET}"}])
        self.assertFalse(self.leaks(gzip.decompress(parts[0])))
        files, _, _ = export.raw_ledger(lambda lo, hi: iter([]), None, "全部", time.time(),
                                        {"refusals": [{"words": f"invalid signature {SECRET}"}]})
        self.assertFalse(any(self.leaks(data) for _, data in files))     # the notes JSON beside it

    def test_a_secret_as_json_writes_it(self):
        quoted = 'pass"word\\with-marks'
        redact.register(quoted)
        self.assertNotIn("with-marks", redact.redact(json.dumps({"x": quoted})))

    def test_the_quick_look_misses_nothing_the_pattern_finds(self):
        """redact() skips the pattern when a quick look finds no secret: it must give what the pattern alone gives, for
        texts with Chinese, the letters re.IGNORECASE takes for ASCII ones, and secrets in any case, whole or cut."""
        redact.register("Kelvin-key-ski", "0xDeadBeefCafe1234")
        pattern = redact._state[0]
        rng = random.Random(1209)
        pieces = ["撤单", "开盘", "{\"x\":", "，", " ", "0x", "ı", "İ", "ſ", "\u212a", "ß", "Σ", "é", "abc", "123"]
        for _ in range(4000):
            parts = []
            for _ in range(rng.randint(0, 8)):
                if rng.random() < 0.3:
                    word = rng.choice([SECRET, SECRET[2:], "Kelvin-key-ski", "deadbeefcafe1234"])
                    word = word[:rng.randint(len(word) - 2, len(word))]
                    word = "".join(c.upper() if rng.random() < 0.5 else c for c in word)
                    if rng.random() < 0.3:   # an odd letter in place of its ASCII twin
                        word = word.replace("k", "\u212a").replace("s", "ſ").replace("i", rng.choice("ıİ"))
                    parts.append(word)
                else:
                    parts.append(rng.choice(pieces))
            text = "".join(parts)
            self.assertEqual(redact.redact(text), pattern.sub("***", text), repr(text))

    def test_the_odd_letters_are_the_interpreters(self):
        """ODD: every character outside ASCII that re.IGNORECASE takes for an ASCII one, by this interpreter's tables
        (the image's own Python runs this test at the build)."""
        every = "".join(map(chr, range(128, sys.maxunicode + 1)))
        self.assertEqual(set(re.findall("[\x00-\x7f]", every, re.IGNORECASE)), set(redact.ODD))

    def test_a_secret_with_letters_outside_ascii(self):
        redact.register("密码-WEB-key-ünïcode")
        self.assertIsNone(redact._state[1])   # no quick look: the pattern every time
        self.assertEqual(redact.redact("登录 密码-web-KEY-ÜNÏCODE 失败"), "登录 *** 失败")
        self.assertFalse(self.leaks(redact.redact(f"x {SECRET.upper()} y")))


# ---------------------------------------------------------------- the settings and the start
class HoldTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_hold_makes_the_live_ledger_a_paper_bot_has_not_got_yet(self):
        """A bot that had only run on paper: on a23ca64 its damaged settings file held the paper start, and the live
        ledger, not there yet, was passed over; the page's LIVE=on then started live, unpaused, on the variables."""
        with tempfile.TemporaryDirectory() as d:
            db = str(Path(d) / "preopen.sqlite3")
            s = config.from_env({**ENV, "PREOPEN_DB": db})                 # this start: paper; no live ledger
            seen = {}

            async def engine_run(engine):
                seen.update(paused=engine.paused)
            with mock.patch.object(main.Engine, "run", engine_run), \
                    mock.patch.object(main.Engine, "notify", lambda self, text, key="": None, create=True):
                await main.run(s, dict(ENV), {}, [], hold="网页保存的设置文件坏了（读不了）")
            self.assertTrue(seen["paused"])
            self.assertTrue(Path(db).is_file())                           # was: not made
            live = Ledger(db)
            self.assertEqual(live.get("paused"), "1")
            self.assertEqual(json.loads(live.get("pause_note"))["why"], main.HOLD_WHY)
            self.assertFalse(live.get("identity"))                        # bound at its own first start
            live.close()


class StartTest(unittest.TestCase):
    def run_main(self, d, write=None, effective=None):
        db = str(Path(d) / "preopen.sqlite3")
        path = config.control_path(db)
        if write:
            write(path)
        seen = {}

        async def fake_run(settings, env, kept, dropped, hold="", aside=None, why=""):
            seen.update(settings=settings, kept=kept, dropped=dropped, hold=hold, aside=aside, why=why)
            return False
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("PREOPEN_", "POLY_", "LIVE", "WEB_", "TELEGRAM_"))}
        patches = [mock.patch.object(main, "run", fake_run), mock.patch.object(main, "setup_logging", lambda *a: None),
                   mock.patch.dict(os.environ, {**clean, "PREOPEN_DB": db, "PREOPEN_MARKETS": "btc"}, clear=True),
                   mock.patch("builtins.print"), mock.patch.object(main.time, "sleep", lambda s: None)]
        if effective:
            patches.append(mock.patch.object(config, "effective", effective))
        for p in patches:
            p.start()
        try:
            code = main.main([])
        finally:
            for p in reversed(patches):
                p.stop()
        return code, path, seen

    def test_a_market_setting_nested_too_deep_holds_the_start(self):
        """Nested past the parser's depth: on a23ca64 a RecursionError ended the start, every restart the same, the live
        orders unwatched."""
        deep = "[" * 20000 + "]" * 20000
        with tempfile.TemporaryDirectory() as d:
            code, path, seen = self.run_main(d, lambda p: p.write_text(
                json.dumps({"env": {"PREOPEN_MARKET_SETTINGS": deep, "PREOPEN_MAX_OPEN_USD": "50"}}), encoding="utf-8"))
            self.assertEqual(code, 0)                                     # was 1
            self.assertIn("PREOPEN_MARKET_SETTINGS", seen["hold"])
            self.assertEqual(seen["kept"], {"PREOPEN_MAX_OPEN_USD": "50"})

    def test_saved_values_that_break_the_reading_hold_the_start_and_go_aside(self):
        real = config.effective
        calls = []

        def effective(env, saved):
            calls.append(dict(saved))
            if saved:
                raise MemoryError()
            return real(env, saved)
        with tempfile.TemporaryDirectory() as d:
            code, path, seen = self.run_main(d, lambda p: p.write_text(json.dumps({"env": {"PREOPEN_MAX_OPEN_USD": "50"}}),
                                                                       encoding="utf-8"), effective)
            self.assertEqual(code, 0)                                     # was: the error ended the start
            self.assertEqual(seen["aside"], path)
            self.assertIn("读不出来", seen["hold"])
            self.assertEqual(calls, [{"PREOPEN_MAX_OPEN_USD": "50"}, {}])


class SettingsTest(unittest.IsolatedAsyncioTestCase):
    async def test_set_cancel_reads_a_markets_own_times_however_it_is_written(self):
        """/set_cancel_130_btc15m: on a23ca64 the times were read for the spelling (none: the global ones), and BTC 15m's
        own no-new-order time (900 s) was saved over with the global 300 s."""
        env = {**ENV, "PREOPEN_MARKETS": "btc,btc:15m",
               "PREOPEN_MARKET_SETTINGS": json.dumps({"btc:15m": {"PREOPEN_ENTRY_SECONDS": "900"}})}
        e, *_ = make_engine(config.from_env(env))
        c = Console(e, env, Path(tempfile.mkdtemp()) / "c.json", {})
        ok, text = await c.set_cancel(130, "Telegram", "btc15m")
        self.assertTrue(ok, text)
        self.assertEqual((e.ms("btc:15m").cancel_s, e.ms("btc:15m").entry_s), (130, 900))   # was (130, 300)
        self.assertIn(mk.name_of("btc:15m"), text)
        ok, text = await c.set_cancel(130, "Telegram", "btc!15m")
        self.assertFalse(ok)

    def test_levels_written_too_long_are_refused_at_once(self):
        """Every parse of 47x20, 16000 spaces, 46x20 took 1.2 s on a23ca64 (quadratic), the trading loop waiting."""
        began = time.monotonic()
        with self.assertRaises(config.ConfigError):
            config.level_parts("47x20" + " " * 16000 + "46x20")
        self.assertLess(time.monotonic() - began, 0.1)
        began = time.monotonic()
        parts = config.level_parts("47x20" + " " * 900 + "46 -　 45 x 10")
        self.assertLess(time.monotonic() - began, 0.05)
        self.assertEqual([(p, n) for p, n, _ in parts], [(D(47), D(20)), (D(46), D(10)), (D(45), D(10))])

    async def test_a_markets_levels_saved_as_shown_are_no_change(self):
        """BTC's own levels saved as 48x20,47x20,46x20, shown as 48-46x20: saved as shown, a23ca64 said 数值没变 and logged
        a settings change all the same (the review's 上次更新起 began there)."""
        env = {**ENV, "PREOPEN_MARKET_SETTINGS": json.dumps({"btc": {"PREOPEN_LEVELS": "48x20,47x20,46x20"}})}
        e, *_ = make_engine(config.from_env(env))
        c = Console(e, env, Path(tempfile.mkdtemp()) / "c.json", {})
        before = len(e.settings_log)
        ok, text = await c.change({"market": "btc", "name": "PREOPEN_LEVELS", "value": "48-46x20"})
        self.assertTrue(ok, text)
        self.assertIn("数值没变", text)
        self.assertEqual(len(e.settings_log), before)                     # was: one more
        ok, text = await c.change({"market": "btc", "name": "PREOPEN_LEVELS", "value": "48-45x20"})
        self.assertEqual(len(e.settings_log), before + 1)                 # a real change still is one


@unittest.skipUnless(hasattr(os, "mkfifo"), "needs a FIFO")
class WebSecretFileTest(unittest.TestCase):
    def test_a_fifo_in_its_place_does_not_hold_the_start(self):
        """main.web_secret read <stem>.web.key with read_text on a23ca64: a FIFO there held the start before the engine
        (the process alive, so never restarted), and a file of any size was read whole."""
        with tempfile.TemporaryDirectory() as d:
            db = str(Path(d) / "preopen.sqlite3")
            path = main.web_secret_path(db)
            os.mkfifo(path)
            out = []
            t = threading.Thread(target=lambda: out.append(main.web_secret(db)), daemon=True)
            t.start()
            t.join(2)
            if t.is_alive():   # the old reader: let it go before failing
                fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
                os.close(fd)
                t.join(2)
                self.fail("web_secret waited on a FIFO")
            self.assertEqual(len(out[0]), 32)
            self.assertTrue(stat.S_ISREG(os.stat(path).st_mode))           # replaced by the secret's own file
            self.assertEqual(main.web_secret(db), out[0])


if __name__ == "__main__":
    unittest.main()

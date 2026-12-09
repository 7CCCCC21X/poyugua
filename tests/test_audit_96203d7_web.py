"""96203d7 audit, group E (the web console, Telegram, the secrets): each finding that held, with its case. Each case
fails on 96203d7, but those named "kept": what a fix must not take away, true there too. Left as they are by design: a
client that reaches the console directly, not through Railway's proxy, can write X-Forwarded-For itself and hold
connections that send nothing (P3-2, and P2-1 reached directly; see the README)."""
import asyncio
import gzip
import hashlib
import json
import os
import stat
import tempfile
import time
import unittest
import urllib.parse
from decimal import Decimal as D
from pathlib import Path
from unittest import mock

from helpers import T0, make_engine, settings, tick

import main
from preopen import config, export, journal, redact, web
from preopen.console import Console
from preopen.exchange import Cancelled
from preopen.ledger import Ledger
from preopen.telegram import Reply, Telegram

WEB_KEY = "correct-horse-battery-staple"
SESSION_SECRET = b"k" * 32
OPERATOR, GUESSER = "203.0.113.50", "198.51.100.66"
ADMIN, MEMBER, GROUP = 5, 9, -100777
PRIVATE_KEY = "0x" + hashlib.sha256(b"group-e").hexdigest()   # a private key's shape, registered as main() does


async def wait_until(cond, timeout: float = 1.0) -> bool:
    """True as soon as cond() is (looked at every 10 ms); False once `timeout` seconds have gone by."""
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() >= end:
            return False
        await asyncio.sleep(0.01)
    return True


# ---------------------------------------------------------------- the web console (P2-1, P3-1)
class ConsoleStub:
    ACTIONS = ("pause", "emergency")

    def __init__(self):
        self.calls = []

    def report(self):
        return {"ok": True}

    def settings(self):
        return {}

    async def action(self, body):
        self.calls.append(body["action"])
        return "done"

    async def change(self, body):
        return True, "saved"


async def status_line(port: int, data: bytes) -> bytes:
    """A request sent whole (as Railway's proxy forwards one it has read), and its answer's status line."""
    r, w = await asyncio.open_connection("127.0.0.1", port)
    try:
        w.write(data)
        await w.drain()
        return (await asyncio.wait_for(r.read(), 5)).split(b"\r\n", 1)[0]
    finally:
        w.close()


def forwarded(source: str) -> bytes:
    """X-Forwarded-For as the proxy writes it: the client's address last."""
    return b"X-Forwarded-For: " + source.encode() + b"\r\n"


def bearer_request(source: str, key: str) -> bytes:
    return (b"GET /api/status HTTP/1.1\r\nHost: x\r\n" + forwarded(source)
            + b"Authorization: Bearer " + key.encode() + b"\r\n\r\n")


def empty_login(source: str) -> bytes:
    """A login with no body: a wrong key."""
    return (b"POST /api/login HTTP/1.1\r\nHost: x\r\n" + forwarded(source)
            + b"Content-Type: application/json\r\nContent-Length: 0\r\n\r\n")


def stop_request() -> bytes:
    """The operator's 🛑 from the page: signed in by its session cookie, same-origin, JSON."""
    body = b'{"action": "emergency"}'
    cookie = f"{web.COOKIE}={web.session_token(WEB_KEY, SESSION_SECRET, int(time.time()))}".encode()
    return (b"POST /api/action HTTP/1.1\r\nHost: console.example\r\n" + forwarded(OPERATOR)
            + b"Sec-Fetch-Site: same-origin\r\nContent-Type: application/json\r\nCookie: " + cookie + b"\r\n"
            + b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)


class ConsoleServerCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = ConsoleStub()
        self.server = web.WebServer(0, self.app, web_key=WEB_KEY, session_secret=SESSION_SECRET, host="127.0.0.1")
        await self.server.start()
        self.port = self.server.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        await self.server.close()

    def flood(self, make, sources: int, each: int) -> list:
        """`each` wrong keys from each of `sources` addresses, all at once."""
        return [asyncio.create_task(status_line(self.port, make(f"198.51.100.{1 + i // each}")))
                for i in range(sources * each)]

    async def answered_or_held(self, flood: list) -> None:
        """Until every request of the flood is answered, 0.4 s at most (96203d7 held each one 1 s)."""
        await wait_until(lambda: all(t.done() for t in flood), 0.4)


class WrongKeyHoldTest(ConsoleServerCase):
    """P2-1: a wrong key slept 1 s before its answer, holding its connection, counted in neither OPEN_MAX nor its
    address's SOURCE_CONNECTIONS_MAX: 20 from each of four addresses (an address's allowance) took all CONNECTIONS_MAX."""

    async def test_wrong_bearer_keys_from_four_addresses_leave_room_for_the_stop(self):
        """On 96203d7 wrong keys in the Authorization header held every connection for a second: the operator's 🛑 that
        came meanwhile was refused 503."""
        flood = self.flood(lambda source: bearer_request(source, "wrong-guess"), 4, web.LOGIN_FAILS_MAX)
        await self.answered_or_held(flood)
        stop = await status_line(self.port, stop_request())
        await asyncio.gather(*flood)
        self.assertEqual(stop, b"HTTP/1.1 200 OK")                        # was 503 Service Unavailable
        self.assertEqual(self.app.calls, ["emergency"])

    async def test_empty_logins_from_four_addresses_leave_room_for_the_stop(self):
        """On 96203d7 logins with no body (Content-Length: 0) skipped the login's own limits and slept 1 s as a wrong
        key: the operator's 🛑 was refused 503 the same way."""
        flood = self.flood(empty_login, 4, web.LOGIN_FAILS_MAX)
        await self.answered_or_held(flood)
        stop = await status_line(self.port, stop_request())
        await asyncio.gather(*flood)
        self.assertEqual(stop, b"HTTP/1.1 200 OK")                        # was 503 Service Unavailable
        self.assertEqual(self.app.calls, ["emergency"])

    async def test_one_address_holds_no_more_than_its_share(self):
        """SOURCE_CONNECTIONS_MAX (2) is one address's share of the connections: one address's 20 wrong Bearer keys held
        20 at once on 96203d7."""
        flood = self.flood(lambda source: bearer_request(source, "wrong-guess"), 1, web.LOGIN_FAILS_MAX)
        await self.answered_or_held(flood)
        held = self.server.busy
        await asyncio.gather(*flood)
        self.assertLessEqual(held, web.SOURCE_CONNECTIONS_MAX)            # was 20

    async def test_kept_behind_the_proxy_the_address_it_appends_is_the_one_locked(self):
        """Kept: a wrong key is charged to the address the proxy appends to X-Forwarded-For, not to one the client wrote
        before it: a guesser's 20 wrong keys lock the guesser out, not the operator whose address it wrote."""
        await asyncio.gather(*[status_line(self.port, bearer_request(f"{OPERATOR}, {GUESSER}", "wrong-guess"))
                               for _ in range(web.LOGIN_FAILS_MAX)])
        self.assertEqual(await status_line(self.port, bearer_request(GUESSER, WEB_KEY)),
                         b"HTTP/1.1 429 Too Many Requests")
        self.assertEqual(await status_line(self.port, bearer_request(OPERATOR, WEB_KEY)), b"HTTP/1.1 200 OK")


class LoginLockRaceTest(ConsoleServerCase):
    async def test_a_login_body_that_comes_after_its_source_is_locked_is_refused(self):
        """P3-1: gate() looked at the lock on a login's head only. On 96203d7 a login let through while its source had
        19 wrong keys had its key looked at after another login's wrong key, the 20th, had locked that source."""
        src = "198.51.100.7"
        for _ in range(web.LOGIN_FAILS_MAX - 1):
            self.server.failed(src, time.time())
        bad, good = json.dumps({"key": "guess-0001"}).encode(), json.dumps({"key": WEB_KEY}).encode()

        def head(n: int) -> bytes:
            return (b"POST /api/login HTTP/1.1\r\nHost: x\r\n" + forwarded(src)
                    + b"Content-Type: application/json\r\nContent-Length: " + str(n).encode() + b"\r\n\r\n")
        ra, wa = await asyncio.open_connection("127.0.0.1", self.port)
        rb, wb = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            wa.write(head(len(bad)))
            wb.write(head(len(good)))
            self.assertTrue(await wait_until(lambda: self.server.opening == 2))   # both heads let through
            wa.write(bad)
            self.assertTrue(await wait_until(lambda: self.server.locked(src, time.time())))   # the 20th wrong key
            wb.write(good)
            line_b = (await asyncio.wait_for(rb.read(), 5)).split(b"\r\n", 1)[0]
            line_a = (await asyncio.wait_for(ra.read(), 5)).split(b"\r\n", 1)[0]
        finally:
            wa.close()
            wb.close()
        self.assertEqual(line_a, b"HTTP/1.1 401 Unauthorized")
        self.assertEqual(line_b, b"HTTP/1.1 429 Too Many Requests")       # was 200 OK: signed in past the lock


# ---------------------------------------------------------------- Telegram (P2-6, P3-6(b), the typed /resume! mark)
def tg_message(uid: int, text: str, chat: int = ADMIN, user: int = ADMIN) -> dict:
    return {"update_id": uid, "message": {"message_id": uid, "chat": {"id": chat}, "from": {"id": user},
                                          "date": int(time.time()), "text": text}}


def tg_tap(uid: int, data: str, chat: int = ADMIN, user: int = ADMIN) -> dict:
    return {"update_id": uid, "callback_query": {"id": f"c{uid}", "data": data, "from": {"id": user},
                                                 "message": {"message_id": 100 + uid, "chat": {"id": chat},
                                                             "date": int(time.time())}}}


def reading_bot(chat: int, batches: list) -> Telegram:
    """A Telegram whose getUpdates hands out `batches`, then waits; every other call succeeds and is recorded."""
    tg = Telegram("1:x", str(chat), admins=[str(ADMIN)])
    tg.posts = []

    async def post(method, **kw):
        tg.posts.append((method, kw))
        if method == "getUpdates":
            if batches:
                return batches.pop(0)
            await asyncio.sleep(3600)
        return True
    tg._post = post
    return tg


def outbox_items(tg: Telegram) -> list:
    """The messages queued to send: (text, markup, file)."""
    return [tg.outbox.get_nowait() for _ in range(tg.outbox.qsize())]


class GroupMemberTurnTest(unittest.IsolatedAsyncioTestCase):
    async def read_group_batch(self, updates) -> list:
        """The commands handled out of one batch read in the group chat."""
        tg = reading_bot(GROUP, [updates])
        handled = []

        async def handle(cmd, args):
            handled.append(cmd)
            return "ok"
        reader = asyncio.create_task(tg.commands(handle))
        try:
            await wait_until(lambda: handled or tg.outbox.qsize())
            await asyncio.sleep(0.05)                                     # the rest of the batch
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        return handled

    async def test_a_members_taps_take_no_turn_from_the_admin(self):
        """P2-6(a): in a group chat 96203d7 gave a member's tap a turn before it looked at whose it was: 55 of them took
        the four turns and the waiting line, and the admin's /review after them was answered busy."""
        handled = await self.read_group_batch([tg_tap(i, "exp_7", chat=GROUP, user=MEMBER) for i in range(1, 56)]
                                              + [tg_message(56, "/review", chat=GROUP)])
        self.assertEqual(handled, ["/review"])                            # was []: told busy

    async def test_kept_a_members_messages_take_no_turn(self):
        """Kept: a member's messages were passed over before they took a turn, and still are."""
        handled = await self.read_group_batch([tg_message(i, "/review", chat=GROUP, user=MEMBER) for i in range(1, 56)]
                                              + [tg_message(56, "/review", chat=GROUP)])
        self.assertEqual(handled, ["/review"])


class ReaderStopTest(unittest.IsolatedAsyncioTestCase):
    async def test_nothing_waiting_starts_once_the_reader_is_cancelled(self):
        """P2-6(b): at the exit main.run() cancels the reader. On 96203d7 its handlers ran on and, as they ended,
        started the updates waiting for a turn (here a review's 120 s button) while main closed the ledger."""
        slow, stopped, calls = asyncio.Event(), [False], []
        tg = reading_bot(ADMIN, [[tg_message(i, "/review") for i in range(1, 5)] + [tg_tap(5, "set_cancel_120")]])

        async def handle(cmd, args):
            calls.append((cmd, stopped[0]))
            if cmd == "/review":
                await slow.wait()
            return "ok"
        reader = asyncio.create_task(tg.commands(handle))
        self.assertTrue(await wait_until(lambda: len(calls) == 4))       # four slow reports, the tap waiting its turn
        reader.cancel()                                                   # main.run()'s finally
        await asyncio.gather(reader, return_exceptions=True)
        stopped[0] = True
        slow.set()                                                        # the reports end
        await wait_until(lambda: any(after for _, after in calls), 0.2)
        self.assertEqual([cmd for cmd, after in calls if after], [])     # was ['/set_cancel_120']

    async def test_the_settings_file_is_not_written_after_the_ledger_closed(self):
        """P2-6(b) with the real commander: on 96203d7 the waiting button set the cancel time and wrote the saved
        settings after the reader was cancelled and the ledger closed."""
        e, clock, pub, x = make_engine(settings())
        self.addCleanup(e.ledger.close)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "preopen.control.json"
            console = Console(e, {"PREOPEN_MARKETS": "btc,eth", "PREOPEN_AHEAD_MINUTES": "60"}, path, {})
            handle = main.commander(settings(), e, pub, console)
            slow, started = asyncio.Event(), []

            async def gated(cmd, args):
                started.append(cmd)
                if cmd == "/review":
                    await slow.wait()
                    return "ok"
                return await handle(cmd, args)
            tg = reading_bot(ADMIN, [[tg_message(i, "/review") for i in range(1, 5)] + [tg_tap(5, "set_cancel_120")]])
            reader = asyncio.create_task(tg.commands(gated))
            self.assertTrue(await wait_until(lambda: len(started) == 4))
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
            e.ledger.close()                                              # main.run(): after the reader
            slow.set()
            await wait_until(path.exists, 0.3)
            written = path.exists() and "PREOPEN_CANCEL_SECONDS" in path.read_text(encoding="utf-8")
        self.assertFalse(written)                                         # was: written


class TapStopTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_tap_being_handled_stops_with_the_reader(self):
        """A tap's command runs as a task of its own while its answer is awaited: the reader cancelled (the exit), it
        ran on (the first fix stopped the reader's tasks, not this one: a settings button wrote after the ledger closed)."""
        gate, stopped, calls = asyncio.Event(), [False], []
        tg = reading_bot(ADMIN, [[tg_tap(1, "set_cancel_120")]])

        async def handle(cmd, args):
            calls.append(cmd)
            await gate.wait()
            calls.append(("went on", stopped[0]))
            return "ok"
        reader = asyncio.create_task(tg.commands(handle))
        self.assertTrue(await wait_until(lambda: calls == ["/set_cancel_120"]))
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
        stopped[0] = True
        gate.set()
        await asyncio.sleep(0.05)
        self.assertEqual(calls, ["/set_cancel_120"])                      # was: it went on after the stop

    async def test_kept_a_slow_taps_result_still_comes_after_its_answer(self):
        """Kept: a tap slower than CALLBACK_WAIT_S is answered "处理中…" at once and its result edited in after."""
        gate = asyncio.Event()
        tg = reading_bot(ADMIN, [[tg_tap(1, "withdraw_all")]])

        async def handle(cmd, args):
            await gate.wait()
            return "done"
        with mock.patch("preopen.telegram.CALLBACK_WAIT_S", 0.05):
            reader = asyncio.create_task(tg.commands(handle))
            try:
                self.assertTrue(await wait_until(lambda: any(m == "answerCallbackQuery" for m, _ in tg.posts)))
                gate.set()
                self.assertTrue(await wait_until(lambda: any(m == "editMessageText" for m, _ in tg.posts)))
            finally:
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)
        answers = [kw.get("text") for m, kw in tg.posts if m == "answerCallbackQuery"]
        edits = [kw.get("text") for m, kw in tg.posts if m == "editMessageText"]
        self.assertEqual((answers, edits), (["处理中…"], ["done"]))


class TapAnswerFailsTest(unittest.IsolatedAsyncioTestCase):
    def answer_fails(self) -> Telegram:
        """A Telegram whose answerCallbackQuery fails (a query too old: the answer came after a slow report)."""
        tg = Telegram("1:x", str(ADMIN), admins=[str(ADMIN)])
        tg.posts = []

        async def post(method, **kw):
            tg.posts.append(method)
            if method == "answerCallbackQuery":
                raise RuntimeError("Telegram answerCallbackQuery: Bad Request: query is too old and response timeout "
                                   "expired or query ID is invalid")
            return True
        tg._post = post
        return tg

    async def test_the_reports_reply_and_file_still_go(self):
        """P2-6(c): on 96203d7 a tap's failed answer skipped what came after it: the export's reply and its file were
        never sent."""
        tg = self.answer_fails()

        async def handle(cmd, args):
            return Reply("📤 近 7 天的复盘数据", files=[("复盘_近7天.xlsx", b"PK\x03\x04 workbook")])
        with self.assertLogs("preopen.telegram", "WARNING"):              # the failed answer is said
            await tg.on_callback(tg_tap(1, "exp_7")["callback_query"], handle)
        sent = outbox_items(tg)
        self.assertEqual([text for text, _, f in sent if f is None], ["📤 近 7 天的复盘数据"])   # was: nothing
        self.assertEqual([f[0] for _, _, f in sent if f], ["复盘_近7天.xlsx"])

    async def test_the_confirmation_is_still_edited(self):
        """P2-6(c): on 96203d7 a failed answer to ⏸'s confirmation skipped its edit: the message never said the pause
        was done (it was)."""
        tg, done = self.answer_fails(), []

        async def handle(cmd, args):
            done.append(cmd)
            return "⏸ 已暂停"
        with self.assertLogs("preopen.telegram", "WARNING"):
            await tg.on_callback(tg_tap(2, "pause!")["callback_query"], handle)
        self.assertEqual(done, ["/pause!"])
        self.assertIn("editMessageText", tg.posts)                        # was: not edited


class FloodControlTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_429_is_waited_out_and_the_message_sent(self):
        """P2-6(c): Telegram's flood control answers 429 with the seconds to wait (retry_after); on 96203d7 the sender
        tried again after 3 and 6 s regardless, then dropped the message, here the 🛑 notice."""
        clock, attempts, delivered = [0.0], [], []

        class FloodAnswer:
            def __init__(self, data):
                self.data = data

            def json(self):
                return self.data

        class FloodHttp:
            async def post(self, url, json=None, **kw):
                attempts.append(clock[0])
                if clock[0] < 20:
                    return FloodAnswer({"ok": False, "error_code": 429, "parameters": {"retry_after": 20},
                                        "description": "Too Many Requests: retry after 20"})
                delivered.append((json or {}).get("text"))
                return FloodAnswer({"ok": True, "result": {}})

            async def aclose(self):
                pass
        tg = Telegram("1:x", str(ADMIN), http=FloodHttp(), admins=[str(ADMIN)])
        tg.keyboard_sent = True
        tg.send("🛑 风控暂停：已撤掉全部挂单")
        tg.send("结算 BTC 11-13 11:00：结果涨")
        real_sleep = asyncio.sleep

        async def fake_sleep(delay, *a, **k):   # the sender's waits, on a clock of the test's
            clock[0] += delay
            await real_sleep(0)
        with mock.patch("asyncio.sleep", fake_sleep):
            sender = asyncio.create_task(tg.sender())
            for _ in range(500):
                await real_sleep(0)
                if len(delivered) == 2 or clock[0] > 60:
                    break
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
        self.assertEqual(delivered, ["🛑 风控暂停：已撤掉全部挂单", "结算 BTC 11-13 11:00：结果涨"])   # was: no 🛑
        self.assertGreaterEqual(attempts[1], 20)                          # was 3: tried again before the 20 s

    @staticmethod
    async def run_sender(tg: Telegram, clock: list, done) -> None:
        """The sender run on a clock of the test's (its waits move it on) till done() or 300 s."""
        real_sleep = asyncio.sleep

        async def fake_sleep(delay, *a, **k):
            clock[0] += delay
            await real_sleep(0)
        with mock.patch("asyncio.sleep", fake_sleep):
            sender = asyncio.create_task(tg.sender())
            for _ in range(2000):
                await real_sleep(0)
                if done() or clock[0] > 300:
                    break
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)

    async def test_a_files_429_is_waited_out_too(self):
        """A file sent while the flood control holds: on the first fix sendDocument's 429 was still read as an error,
        tried again after 3 and 6 s, then dropped."""
        clock, attempts, delivered = [0.0], [], []

        class Answer:
            def __init__(self, data):
                self.data = data

            def json(self):
                return self.data

        class FloodHttp:
            async def post(self, url, json=None, data=None, files=None, **kw):
                attempts.append(clock[0])
                if clock[0] < 20:
                    return Answer({"ok": False, "error_code": 429, "parameters": {"retry_after": 20},
                                   "description": "Too Many Requests: retry after 20"})
                delivered.append(files["document"][0] if files else (json or {}).get("text"))
                return Answer({"ok": True, "result": {}})

            async def aclose(self):
                pass
        tg = Telegram("1:x", str(ADMIN), http=FloodHttp(), admins=[str(ADMIN)])
        tg.send_file("复盘_近7天.xlsx", b"PK", "复盘")
        await self.run_sender(tg, clock, lambda: delivered)
        self.assertEqual(delivered, ["复盘_近7天.xlsx"])                  # was: dropped
        self.assertGreaterEqual(attempts[1], 20)                          # was 3

    async def test_a_message_dropped_after_the_flood_waits_is_said_in_the_log(self):
        """A message still held back after six waits goes: said in the log (the first fix dropped it unsaid)."""
        clock = [0.0]

        class Answer:
            def json(self):
                return {"ok": False, "error_code": 429, "parameters": {"retry_after": 5},
                        "description": "Too Many Requests: retry after 5"}

        class FloodHttp:
            async def post(self, url, **kw):
                return Answer()

            async def aclose(self):
                pass
        tg = Telegram("1:x", str(ADMIN), http=FloodHttp(), admins=[str(ADMIN)])
        tg.keyboard_sent = True
        tg.send("结算 BTC 11-13 11:00：结果涨")
        with self.assertLogs("preopen.telegram", "WARNING") as logs:
            await self.run_sender(tg, clock, lambda: tg.outbox.empty() and clock[0] > 40)
        self.assertTrue(any("丢弃" in line and "结算 BTC" in line for line in logs.output), logs.output)


class SettleNoticeTest(unittest.IsolatedAsyncioTestCase):
    async def test_one_notice_for_a_window_of_ten_levels(self):
        """P2-6(d): on 96203d7 settle_pass sent a notice for each record, i.e. each level of a window: ten for a window
        of ten levels, ahead of any alert in an outbox that sends one message a second."""
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc", PREOPEN_LEVELS="48-40x10"))
        self.addCleanup(e.ledger.close)
        start = T0 + 1800
        m = pub.list_window("btc", start)
        await tick(e)
        levels = [q for q in e.ledger.rows.values() if q["start"] == start]
        for q in levels:
            x.fill(q["orders"]["up"]["id"], D("10"))
        clock.t = start - e.s.cancel_s
        await tick(e)
        await tick(e, 6)
        clock.t = start + 400
        pub.results[m["slug"]] = {**m, "closed": True, "outcomePrices": '["1", "0"]'}
        before = len(e.notes)
        await e.settle_pass()
        notices = [t for t in e.notes[before:] if t.startswith("结算")]
        self.assertEqual(len(levels), 10)
        self.assertEqual(len(notices), 1, notices)                        # was 10
        for part in ("10 档", "涨 100 / 跌 0", f"{sum(q['pnl'] for q in levels):+.2f} 美元"):   # the whole window
            self.assertIn(part, notices[0])


class BadUpdateTest(unittest.IsolatedAsyncioTestCase):
    async def test_one_bad_update_is_skipped(self):
        """P3-6(b): an update whose message was not an object raised out of the reader on 96203d7 and ended it for
        good: the admin's /pause in the same batch and every update after it went unread."""
        tg = reading_bot(ADMIN, [[{"update_id": 1, "message": "not an object"}, tg_message(2, "/pause")],
                                 [tg_message(3, "/pause")]])
        handled = []

        async def handle(cmd, args):
            handled.append(cmd)
            return "ok"
        reader = asyncio.create_task(tg.commands(handle))
        with self.assertLogs("preopen.telegram", "ERROR"):               # the bad one is said, and skipped
            try:
                await wait_until(lambda: reader.done() or len(handled) >= 2)
                self.assertEqual(handled, ["/pause", "/pause"])           # was []: the reader ended
            finally:
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)


class TypedResumeMarkTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_mark_typed_after_a_space_is_checked(self):
        """/resume! typed with a pause's mark after a space: 96203d7 read the mark only when it followed the command at
        once, so a stale one was taken for none and the later pause (the page's 🛑) was lifted."""
        e, clock, pub, x = make_engine()
        self.addCleanup(e.ledger.close)
        handle = main.commander(settings(), e, pub)
        e.pause("Telegram 上点了 ⏸ 暂停")
        shown = e.pause_mark()
        clock.advance(5)
        e.pause("网页上点了 🛑 紧急停止")                                   # a later pause: `shown` is stale
        tg = Telegram("1:x", str(ADMIN), admins=[str(ADMIN)])
        await tg.on_message(tg_message(1, f"/resume!{shown}")["message"], handle)
        self.assertTrue(e.paused)
        await tg.on_message(tg_message(2, f"/resume! {shown}")["message"], handle)
        self.assertTrue(e.paused)                                         # was: resumed
        self.assertIn("又暂停过", outbox_items(tg)[-1][0])


# ---------------------------------------------------------------- the secrets (P2-7, P3-3, P3-4)
def key_piece(text) -> str:
    """The longest run (16 hex digits or more) of PRIVATE_KEY in the text, in any case; "" when there is none."""
    text = text if isinstance(text, str) else text.decode("utf-8", "replace")
    word, low = PRIVATE_KEY[2:], text.lower()
    best = ""
    for i in range(len(word)):
        for j in range(len(word), i + 15, -1):
            if j - i > len(best) and word[i:j] in low:
                best = word[i:j]
                break
    return best


class RedactWordsCase(unittest.IsolatedAsyncioTestCase):
    """PRIVATE_KEY registered to be blotted out, as main() registers the keys; the words registered before put back."""

    def setUp(self):
        self.saved_words = (set(redact._words),
                            {k: getattr(redact, k) for k in ("_state", "_pattern") if hasattr(redact, k)})
        redact.register(PRIVATE_KEY)

    def tearDown(self):
        redact._words.clear()
        redact._words.update(self.saved_words[0])
        for k, v in self.saved_words[1].items():
            setattr(redact, k, v)


class BlotBeforeCutTest(RedactWordsCase):
    async def resting_quote(self):
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"))
        self.addCleanup(e.ledger.close)
        pub.list_window("btc", T0 + 1800)
        await tick(e)
        (q,) = [q for q in e.ledger.rows.values() if q["start"] == T0 + 1800]
        return e, q

    async def test_a_refused_cancels_reason_on_the_page(self):
        """P2-7: on 96203d7 the exchange's reason a cancel was refused was cut at 100 characters for the problems shown
        before its secrets were blotted out: the cut left 38 of the key's 64 hex digits, which went out as they were."""
        e, q = await self.resting_quote()
        e.mark_cancelled(Cancelled(set(), {q["orders"]["up"]["id"]: "order is being processed, retry later; ref "
                                           + "x" * 17 + PRIVATE_KEY}))
        page = web.WebServer._json(200, {"errors": [{"text": e.errors[-1][1]}]})[2]   # /api/status: blotted out again
        self.assertEqual(key_piece(page), "")                             # was 38 hex digits

    async def test_a_refused_cancels_note_in_the_ledgers_export(self):
        """P2-7: on 96203d7 the same reason, kept as the order's cancel_note, was cut at 200 first: the ledger and its
        export (/export 账本) kept a piece of the key."""
        e, q = await self.resting_quote()
        e.mark_cancelled(Cancelled(set(), {q["orders"]["up"]["id"]: "y" * 170 + PRIVATE_KEY}))
        parts, _, _ = export.jsonl_gz([q])
        self.assertEqual(key_piece(gzip.decompress(parts[0])), "")        # was 28 hex digits
        self.assertEqual(key_piece(q["orders"]["up"]["cancel_note"]), "")

    async def test_the_claims_error(self):
        """P2-7: on 96203d7 the error reading the account's claimable positions (shown by /check, logged) was cut at
        200 first, and a piece of the key was left in it."""
        e, clock, pub, x = make_engine()
        self.addCleanup(e.ledger.close)

        async def claimable():
            raise RuntimeError("positions read failed: " + "z" * 140 + PRIVATE_KEY)
        x.claimable = claimable
        await e.read_claims()
        self.assertEqual(key_piece(redact.redact(e.claims["error"])), "")   # was 35 hex digits

    def test_an_unverified_fills_note_on_the_review(self):
        """P2-7: on 96203d7 an unverified fill's note was cut to its last 120 characters for /api/journal first: the
        key's last 20 hex digits were shown."""
        q = {"coin": "btc", "start": T0, "slug": "s", "level": 0,
             "orders": {"up": {"unverified": True, "filled": "10", "note": PRIVATE_KEY + " w" * 50}}}
        page = web.WebServer._json(200, {"unverified": {"latest": [journal.unverified_row(q)]}})[2]
        self.assertEqual(key_piece(page), "")                             # was 20 hex digits


class SecretFormsTest(RedactWordsCase):
    def test_in_json_with_its_letters_escaped(self):
        """P3-3: a secret with letters outside ASCII, as json.dumps writes it (\\u00e4 for ä), went out on 96203d7:
        only the form with its letters as they are was blotted out."""
        redact.register("pässwörd-geheim-sehr-lang")
        self.assertNotIn("geheim-sehr-lang", redact.redact(json.dumps({"key": "pässwörd-geheim-sehr-lang"})))

    def test_percent_encoded_in_a_url(self):
        """P3-3: a secret percent-encoded in a URL (spaces as %20, & as %26) went out on 96203d7."""
        redact.register("web key with spaces&more")
        self.assertNotIn("spaces", redact.redact("GET /x?k=" + urllib.parse.quote("web key with spaces&more")))

    def test_percent_encoded_with_its_slashes_kept(self):
        """A secret with slashes (a base64 API secret) as quote() writes it by default, its / kept, or as a path keeps
        its delimiters: the first fix blotted out only the form with every / escaped."""
        word = "Zm9vYmFy/YmF6cXV4+cXV1eA==/c2VjcmV0"
        redact.register(word)
        for text in (urllib.parse.quote(word), urllib.parse.quote(word, safe="/:@!$&'()*+,;=")):
            self.assertNotIn("cXV1eA", redact.redact("GET /x/" + text), text)

    def test_in_a_repr(self):
        """P3-3: a secret with quotes, as repr() writes it (its ' escaped), went out on 96203d7."""
        word = 'it\'s a "quoted" secret'
        redact.register(word)
        self.assertNotIn("quoted", redact.redact(repr({"key": word})))

    def test_the_web_session_secret(self):
        """P3-3: the secret that signs the page's sessions (main.web_secret) was never registered on 96203d7: written
        anywhere, it went out as it was."""
        with tempfile.TemporaryDirectory() as d:
            secret = main.web_secret(str(Path(d) / "preopen.sqlite3"))
        self.assertNotIn(secret.hex(), redact.redact(f"session secret {secret.hex()}"))


class OldFileModeTest(RedactWordsCase):
    def test_an_old_ledger_is_made_private_and_loses_its_copy_of_the_session_secret(self):
        """P3-4: files made before 12-08 under the shell's umask stayed readable by every user (0644) on 96203d7, the
        ledger's -wal and -shm too (SQLite gives them the ledger's mode), and the ledger kept the web session secret in
        its kv table after it was taken over into <stem>.web.key."""
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "preopen.sqlite3"
            base = settings(PREOPEN_DB=str(db))                           # its ledgers: db (live), the paper one beside
            old = os.umask(0o022)                                         # before 12-08
            try:
                ledger = Ledger(str(db))
                ledger.put("web_session_secret", "ab" * 32)
                ledger.close()
                Ledger(base.ledger_path).close()
                config.control_path(str(db)).write_text('{"env": {}}', encoding="utf-8")
            finally:
                os.umask(old)
            old = os.umask(0o077)                                         # a start now: main() sets it first
            try:
                ledger = Ledger(str(db))
                try:
                    secret = main.web_secret(str(db), ledger)
                    main.tighten(base)
                    left = ledger.get("web_session_secret")
                    modes = {p.name: stat.S_IMODE(p.stat().st_mode) for p in Path(d).iterdir()}
                finally:
                    ledger.close()
            finally:
                os.umask(old)
        self.assertEqual(secret.hex(), "ab" * 32)                         # taken over: the browsers stay signed in
        self.assertEqual(modes, dict.fromkeys(modes, 0o600))              # was 0o644: ledgers, -wal, -shm, settings
        self.assertFalse(left)                                            # was: kept in the ledger too

    def test_the_copies_go_from_both_ledgers_when_the_file_was_written_before(self):
        """Every start since 12-08 finds <stem>.web.key there already: the copies 12-07 kept in the live and the paper
        ledger go all the same (the first fix dropped them only when it wrote the file, so they stayed for good)."""
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "preopen.sqlite3"
            base = settings(PREOPEN_DB=str(db))
            for path, word in ((str(db), "ab"), (base.ledger_path, "cd")):   # 12-07: one in each mode's ledger
                ledger = Ledger(path)
                ledger.put("web_session_secret", word * 32)
                ledger.close()
            main.web_secret_path(str(db)).write_text("ef" * 32)           # 12-08 on: the file holds the secret
            ledger = Ledger(base.ledger_path)                             # a start in paper mode
            try:
                secret = main.web_secret(str(db), ledger, others=(str(db), base.ledger_path))
                left = [ledger.get("web_session_secret")]
            finally:
                ledger.close()
            live = Ledger(str(db))
            left.append(live.get("web_session_secret"))
            live.close()
        self.assertEqual(secret.hex(), "ef" * 32)
        self.assertEqual(left, ["", ""])                                  # was: both kept

    def test_kept_the_copy_stays_while_the_file_cannot_be_written(self):
        """A secret that could not be written to the file is this run's alone: the ledger's copy stays, for the next
        start to take over."""
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "preopen.sqlite3"
            ledger = Ledger(str(db))
            try:
                ledger.put("web_session_secret", "ab" * 32)
                real_open = os.open

                def full(path, flags, *a):
                    if str(path).endswith(".tmp"):
                        raise OSError(28, "No space left on device")
                    return real_open(path, flags, *a)
                with mock.patch.object(main.os, "open", side_effect=full):
                    secret = main.web_secret(str(db), ledger)
                left = ledger.get("web_session_secret")
            finally:
                ledger.close()
        self.assertEqual(secret.hex(), "ab" * 32)
        self.assertEqual(left, "ab" * 32)


if __name__ == "__main__":
    unittest.main()

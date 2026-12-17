"""Audit f5e3843, the console, the exports and Telegram: what held on the code (b29ed44). Each test fails there but
the controls.

- The order list's 全部 / 有成交 / 已撤无成交 were worked out anew at every ask, each ask copying the working records on
  the event loop and holding its copy while it waited its turn at Engine.heavy. Two pages left on 全部 over a 120-day
  ledger (881 000 records, 14 s an answer) never got one before their fetch gave up, and held a connection more every
  20 s (16 after six minutes, ~45 MB each) on the way to CONNECTIONS_MAX, where the operator's 🛑 is answered 503.
- A refusal waited 0.1 s for the body its head announced: 1 500 such requests a second, no key needed, had the
  operator's 🛑 answered 503 half the time, 3 000 every time.
- A browser that sends no Sec-Fetch-Site (Safari before 16.4) and was sent to /api/journal.xlsx by a link on another
  site was taken with its cookie. With no WEB_KEY set, a Bearer header or a login was told to the operator as a wrong
  WEB_KEY ("换一个 WEB_KEY"). A Mini App sign-in dated ahead of the clock was taken.
- /export 成交 made its file on the event loop: 50 000 trades held it 6 s.
- ⏸'s 确认 question waited behind a file being sent (up to 120 s a try, three tries); one tap on 0（不限） took a risk
  limit off, saved at once."""
import asyncio
import datetime as dt
import json
import logging
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import T0, make_engine, settings
from test_door_1216 import ADMIN, TOKEN, init_data, login
from test_exchange import live
from test_export_audit import Pages, trade
from test_export_markets import NOW, engine, slugged

import main
from preopen import console as console_module
from preopen import exchange, web
from preopen.console import Console
from preopen.telegram import CONFIRM_PAUSE, Reply, Telegram, confirm_markup

WEB_KEY = "correct-horse-battery-staple"
SECRET = b"k" * 32
JSON = {"content-type": "application/json"}
PAGE_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"   # what a browser asks for opening an address
SCRIPT = re.search(r"<script>(.*)</script>", web.PAGE, re.S).group(1)
NODE = shutil.which("node")


def setUpModule():      # the notices go to the log too, kept out of the build's output
    global _level
    _level = web.LOG.level
    web.LOG.setLevel(logging.ERROR)


def tearDownModule():
    web.LOG.setLevel(_level)


async def wait_until(done, limit: float = 2.0) -> None:
    end = time.monotonic() + limit
    while not done() and time.monotonic() < end:
        await asyncio.sleep(0.005)


class App:
    ACTIONS = ("pause", "emergency")

    def __init__(self):
        self.made = 0

    def report(self):
        return {"ok": True}

    def settings(self):
        return {}

    async def xlsx(self, query):
        self.made += 1
        return "review.xlsx", b"PK"

    async def action(self, body):
        return "done"


# ---------------------------------------------------------------- 1(a): the order list's whole-ledger tabs
class OrdersTest(unittest.IsolatedAsyncioTestCase):
    def console(self):
        e = engine()                                                          # 5 records archived, 2 at work
        c = Console(e, {"PREOPEN_MARKETS": "btc,sol"}, Path(tempfile.mkdtemp()) / "c.json", {})
        copies = []
        real = e.review_reader

        def counted():
            copies.append(1)
            return real()
        e.review_reader = counted
        return e, c, copies

    async def test_asks_meanwhile_wait_for_the_one_worked_out(self):
        """Three pages (or one page's asks its fetch gave up on) asking 全部 at once: one copy of the working records,
        one answer worked out, the same for all; asked again within ORDERS_CACHE_S, the same answer."""
        e, c, copies = self.console()
        answers = await asyncio.gather(*(c.orders("all", "") for _ in range(3)))
        self.assertEqual(len(copies), 1)                                      # was 3, each held while it waited
        self.assertEqual(answers[0], answers[1])
        self.assertEqual(answers[0]["counts"]["all"], 7)
        await c.orders("all", "")
        self.assertEqual(len(copies), 1)                                      # was 4
        await c.orders("filled", "")
        self.assertEqual(len(copies), 2)                                      # another tab: its own
        self.assertLessEqual(console_module.ORDERS_CACHE_S, 15)               # the page asks every 10 s and gives up at 15

    async def test_the_open_tab_is_live_and_the_others_catch_up(self):
        """Controls: 挂着 is read from the working set at every ask, no copy made; the whole-ledger tabs show a new
        record once ORDERS_CACHE_S has passed."""
        e, c, copies = self.console()
        before = await c.orders("all", "")
        made = len(copies)
        e.save(slugged("btc", NOW + 600, 0, None, {}, phase="active"))
        self.assertEqual((await c.orders("open", ""))["counts"], {"open": 1})   # at once
        self.assertEqual(len(copies), made)
        with mock.patch.object(console_module, "ORDERS_CACHE_S", 0, create=True):
            self.assertEqual((await c.orders("all", ""))["counts"]["all"], before["counts"]["all"] + 1)


# ---------------------------------------------------------------- 1(b): a refusal's wait for a body that never comes
class RefusalTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = web.WebServer(0, App(), web_key=WEB_KEY, session_secret=SECRET, host="127.0.0.1")
        await self.server.start()
        self.port = self.server.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        await self.server.close()

    async def ask(self, data: bytes, n: int = web.CONNECTIONS_MAX) -> tuple[list, float]:
        """`n` connections, each sending `data` (no key) at once and keeping its side open: their answers, and how long
        the last took."""
        conns = [await asyncio.open_connection("127.0.0.1", self.port) for _ in range(n)]
        try:
            began = time.monotonic()
            for _, w in conns:
                w.write(data)
            answers = await asyncio.wait_for(asyncio.gather(*(r.read() for r, _ in conns)), 5)
            return answers, time.monotonic() - began
        finally:
            for _, w in conns:
                w.close()

    def stop(self) -> bytes:
        body = b'{"action": "emergency"}'
        cookie = f"{web.COOKIE}={web.session_token(WEB_KEY, SECRET, int(time.time()))}".encode()
        return (b"POST /api/action HTTP/1.1\r\nHost: console.example\r\nSec-Fetch-Site: same-origin\r\n"
                b"Content-Type: application/json\r\nCookie: " + cookie + b"\r\nContent-Length: " + str(len(body)).encode()
                + b"\r\n\r\n" + body)

    async def stop_answer(self) -> bytes:
        r, w = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            w.write(self.stop())
            return (await asyncio.wait_for(r.read(), 5)).split(b"\r\n", 1)[0]
        finally:
            w.close()

    async def test_a_body_that_never_comes_holds_no_connection(self):
        """A head announcing a body that never comes, refused (401) by the head: its connection was held 0.1 s for the
        body. At 1 500 such requests a second all CONNECTIONS_MAX were held and the operator's 🛑 answered 503 one
        time in two; now the slots are given back at once, and the 🛑 that follows is taken."""
        head = b"POST /api/action HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n"
        took = [(await self.ask(head, 1))[1] for _ in range(5)]
        self.assertLess(min(took), 0.08, took)                                # was 0.1 s at least, each time
        answers, _ = await self.ask(head)                                     # CONNECTIONS_MAX of them at once
        self.assertTrue(all(a.startswith(b"HTTP/1.1 401") for a in answers), answers[:2])
        self.assertEqual(await self.stop_answer(), b"HTTP/1.1 200 OK")

    async def test_a_body_sent_with_its_head_is_read_and_the_refusal_comes(self):
        """Control: what came with the head is read before the refusal (closed on unread bytes, the socket would reset
        and the client see that instead of the answer)."""
        body = b'{"action": "pause"}' * 4
        answers, _ = await self.ask(b"POST /api/action HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                                    b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
        self.assertTrue(all(a.startswith(b"HTTP/1.1 401") for a in answers), answers[:2])


# ---------------------------------------------------------------- 2: the door
class OldBrowserTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_link_from_another_site_is_refused(self):
        """A browser that sends neither Sec-Fetch-Site nor Origin, signed in by its cookie (SameSite=Lax: a link or a
        redirect from another site brings it along) and sent to the console's API by another site: taken, a workbook
        worked out for each (the other site cannot read it, but can send the browser again and again)."""
        app = App()
        s = web.WebServer(0, app, web_key=WEB_KEY, session_secret=SECRET)
        *_, extra = await s.respond("POST", "/api/login", JSON, json.dumps({"key": WEB_KEY}).encode())
        cookie = {"cookie": dict(extra)["Set-Cookie"].split(";")[0], "host": "console.example"}
        for headers, status in (({"accept": PAGE_ACCEPT}, 403),                                  # was 200 (no Referer)
                                ({"accept": PAGE_ACCEPT, "referer": "https://evil.example/a"}, 403),   # was 200
                                ({"referer": "https://evil.example/a"}, 403),                     # was 200
                                ({"accept": PAGE_ACCEPT, "referer": "https://console.example/"}, 200),  # from the console
                                ({"accept": "*/*"}, 200),                  # the page's own fetch (it sends no Referer)
                                ({}, 200),                                 # no browser: no cookie came unasked
                                ({"accept": PAGE_ACCEPT, "sec-fetch-site": "none"}, 200),        # typed in, a bookmark
                                ({"accept": PAGE_ACCEPT, "origin": "https://console.example"}, 200)):
            for path in ("/api/status", "/api/journal.xlsx"):
                answer = await s.respond("GET", path, {**cookie, **headers}, b"")
                self.assertEqual(answer[0], status, (path, headers))
        self.assertEqual(app.made, 5)                                          # was 8: three for another site
        await s.close()


class NoWebKeyTest(unittest.IsolatedAsyncioTestCase):
    async def test_no_key_set_no_wrong_key_told(self):
        """WEB_KEY empty (Telegram's sign-in alone): a Bearer header or a login was counted and told to the operator as
        a wrong WEB_KEY, "WEB_KEY 不够长、不够随机的话…换一个", of a key that is not there."""
        told: list[str] = []
        s = web.WebServer(0, App(), web_key="", bot_token=TOKEN, admin_id=ADMIN, alert=told.append)
        bearer = await s.respond("GET", "/api/status", {"authorization": "Bearer guess", "x-forwarded-for": "203.0.113.9"}, b"")
        signed = await login(s, "guess")
        self.assertEqual((bearer[0], signed[0]), (401, 401))
        self.assertEqual(told, [])                                             # was: 🔐 网页控制台：WEB_KEY 输错 …
        self.assertEqual(len(s.fails_all), 0)                                  # was 2
        self.assertIs(json.loads(signed[2])["web_key"], False)                 # the page says no WEB_KEY is set
        mini_app = await s.respond("GET", "/api/status", {"x-telegram-init-data": init_data({"id": int(ADMIN)})}, b"")
        self.assertEqual(mini_app[0], 200)                                     # Telegram's sign-in as before
        await s.close()

    async def test_with_a_key_a_wrong_one_is_told_as_ever(self):
        told: list[str] = []
        s = web.WebServer(0, App(), web_key=WEB_KEY, bot_token=TOKEN, admin_id=ADMIN, alert=told.append)
        bearer = await s.respond("GET", "/api/status", {"authorization": "Bearer guess", "x-forwarded-for": "203.0.113.9"}, b"")
        self.assertEqual(bearer[0], 401)
        self.assertEqual(len(told), 1)
        self.assertIn("WEB_KEY 输错", told[0])
        await s.close()


class InitDataDateTest(unittest.TestCase):
    def test_a_sign_in_dated_ahead_is_not_taken(self):
        """Telegram signs auth_date with its clock: one well ahead of this one was taken, good until 7 days after it."""
        now, user = time.time(), {"id": int(ADMIN)}
        self.assertIsNone(web.telegram_user(init_data(user, auth_date=int(now) + 3600), TOKEN, now))   # was: taken
        for at in (int(now) + 60, int(now) - 6 * 86400):                      # controls: a clock a minute apart, 6 days old
            self.assertEqual(web.telegram_user(init_data(user, auth_date=at), TOKEN, now)["id"], int(ADMIN), at)
        self.assertIsNone(web.telegram_user(init_data(user, auth_date=int(now) - 8 * 86400), TOKEN, now))


# ---------------------------------------------------------------- 3: /export 成交
class TradesExportTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_file_is_made_off_the_event_loop(self):
        e, *_ = make_engine()
        rows = [{"id": str(i), "status": "CONFIRMED"} for i in range(3)]

        async def account_trades(after, before):
            return rows
        e.x.live, e.x.account_trades = True, account_trades
        loop, made_on = threading.get_ident(), []
        real = main.xls.jsonl_gz

        def spy(r):
            made_on.append(threading.get_ident())
            return real(r)
        with mock.patch.object(main.xls, "jsonl_gz", spy):
            reply = await main.commander(settings(), e, None, None)("/exp_trades", [])
        self.assertEqual(len(made_on), 1)
        self.assertNotEqual(made_on[0], loop)                                  # was: on the event loop
        self.assertEqual(len(reply.files), 1)
        self.assertIn("3 笔", reply.text)

    async def test_the_trades_are_read_into_rows_off_the_event_loop(self):
        x, c = live()
        t = dt.datetime.fromtimestamp(T0, dt.timezone.utc)
        c.list_account_trades = Pages([trade("2", "CONFIRMED", t + dt.timedelta(minutes=5), "0xb", "10"),
                                       trade("1", "FAILED", t, "0xa", "10"),
                                       trade("3", "CONFIRMED", t + dt.timedelta(days=2), "0xc", "4.716982")])
        loop, made_on = threading.get_ident(), set()
        real = exchange._plain

        def spy(v):
            made_on.add(threading.get_ident())
            return real(v)
        with mock.patch.object(exchange, "_plain", spy):
            rows = await x.account_trades()
        self.assertEqual([r["id"] for r in rows], ["1", "2", "3"])             # the oldest first, as before
        self.assertNotIn(loop, made_on)                                        # was: on the event loop


# ---------------------------------------------------------------- 4(b): ⏸'s question behind a file
class Uploading(Telegram):
    """Telegram whose file upload hangs until released; what is posted is kept."""

    def __init__(self):
        super().__init__(TOKEN, ADMIN)
        self.keyboard_sent = True
        self.posts, self.uploading, self.release = [], False, asyncio.Event()

    async def _post(self, method, **payload):
        self.posts.append((method, payload))
        return True

    async def _send_document(self, name, data, caption):
        self.uploading = True
        await self.release.wait()


def message(text: str) -> dict:
    return {"chat": {"id": int(ADMIN)}, "from": {"id": int(ADMIN)}, "text": text, "date": int(time.time())}


async def handle(cmd, args):
    if cmd == "/pause":
        return Reply("确认暂停并撤掉全部挂单？", markup=confirm_markup(CONFIRM_PAUSE, "确认暂停"))
    return Reply("📈 复盘")


class UrgentBehindFileTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_pauses_question_goes_while_a_file_is_sent(self):
        """An export's file being uploaded (120 s a try, three tries when it fails): ⏸'s 确认 question waited in the
        outbox behind it, and the pause with it."""
        tg = Uploading()
        tg.send_file("全部报价_全部.csv", b"x" * 1000, "全部报价")
        sender = asyncio.create_task(tg.sender())
        try:
            await wait_until(lambda: tg.uploading)
            await tg.on_message(message("⏸ 暂停"), handle)
            self.assertEqual([m for m, _ in tg.posts], ["sendMessage"])        # was []: queued behind the upload
            self.assertEqual(tg.posts[0][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"], CONFIRM_PAUSE)
            await tg.on_message(message("📈 复盘"), handle)                     # control: a report waits its turn
            self.assertEqual((len(tg.posts), tg.outbox.qsize()), (1, 1))
        finally:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
            await tg.close()

    async def test_with_no_file_out_it_is_queued_as_ever(self):
        tg = Uploading()
        await tg.on_message(message("⏸ 暂停"), handle)
        self.assertEqual((tg.posts, tg.outbox.qsize()), ([], 1))
        await tg.close()


class Refused(Uploading):
    """Telegram that never takes the file."""

    async def _send_document(self, name, data, caption):
        raise RuntimeError("sendDocument: 502 Bad Gateway")


class FileNotSentTest(unittest.IsolatedAsyncioTestCase):
    """A file Telegram does not take (over its 50 MB, which the 全部报价 CSV passes after about 70 days; or refused three
    times): dropped with a log line only, the operator left waiting for it. Now said in the chat."""

    async def test_a_file_over_the_limit_is_said_not_tried(self):
        tg = Uploading()
        with mock.patch("preopen.telegram.FILE_MAX", 1000):
            self.assertFalse(tg.send_file("全部报价_全部.csv", b"x" * 1001, "全部报价"))       # was: queued, tried 3 times
        text, _, document = tg.outbox.get_nowait()
        self.assertIsNone(document)
        self.assertIn("全部报价_全部.csv 有 0 MB，超过 Telegram 的 50 MB 上限", text)
        self.assertEqual((tg.files_out, tg.outbox.qsize()), (0, 0))
        await tg.close()

    async def test_a_file_refused_three_times_is_said(self):
        tg = Refused()
        tg.send_file("全部报价_全部.csv", b"x" * 1000, "全部报价")
        real_sleep = asyncio.sleep

        async def quick(_seconds, *args, **kwargs):
            await real_sleep(0)
        with mock.patch("asyncio.sleep", quick), self.assertLogs("preopen.telegram", "WARNING"):
            sender = asyncio.create_task(tg.sender())
            try:
                await wait_until(lambda: tg.posts)
            finally:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
        self.assertEqual(len(tg.posts), 1)                                           # was: nothing said
        self.assertIn("文件 全部报价_全部.csv 没发出去", tg.posts[0][1]["text"])
        self.assertEqual(tg.files_out, 0)
        await tg.close()

    async def test_the_pages_send_says_a_workbook_too_large(self):
        e, *_ = make_engine(settings())
        sent = []
        c = Console(e, {}, Path(tempfile.mkdtemp()) / "c.json", {}, send_file=lambda *a: sent.append(a))
        with mock.patch.object(console_module, "FILE_MAX", 10):
            with self.assertRaisesRegex(ValueError, "超过 Telegram 的 50 MB 上限"):    # was: handed over, never came
                await c.send_export({"range": "all"})
        self.assertEqual(sent, [])


# ---------------------------------------------------------------- 4(c): a risk limit off with one tap
def piece(pattern: str) -> str:
    found = re.search(pattern, SCRIPT, re.S)
    assert found, f"the page has no {pattern}"
    return found.group(0)


class RiskLimitPageTest(unittest.IsolatedAsyncioTestCase):
    """12-17: the question is worded by the server (Console.preview, the change's own path stopped before it saves),
    in the one dialog that says everything a change does; the page asks for it before the change, in paper mode too
    for a risk limit (confirmChange)."""
    def has(self, text: str) -> None:
        self.assertTrue(text in web.PAGE, f"the page has no: {text}")   # (assertIn would print the whole page)

    def test_a_loosened_limit_is_asked_first(self):
        self.has("LIMITS.includes(body.name) || LIMITS.includes(body.reset) || !!body.reset_all;")   # previewed in paper too
        self.has('const LIMITS = ["PREOPEN_MAX_OPEN_USD", "PREOPEN_MAX_EXPOSURE_USD", "PREOPEN_MAX_DAILY_LOSS_USD"];')
        self.has("if (!(await confirmChange(body, question))) return false;")   # asked before it is sent

    @staticmethod
    async def questions(limit: str) -> dict[str, dict]:
        """What the server answers the page's preview of each change below, the limit set to `limit`."""
        env = {"PREOPEN_MARKETS": "btc,eth", "PREOPEN_AHEAD_MINUTES": "60", "PREOPEN_MAX_OPEN_USD": limit}
        e, *_ = make_engine(settings(**{k: v for k, v in env.items()}))
        c = Console(e, env, Path(tempfile.mkdtemp()) / "c.json", {})
        bodies = [{"name": "PREOPEN_MAX_OPEN_USD", "value": v} for v in ("0", "500", "", "20", "100")]
        bodies.append({"name": "PREOPEN_SHARES", "value": "100"})
        out = {json.dumps(b, separators=(",", ":")): await c.preview(b) for b in bodies}
        assert c.overrides == {} and e.s.max_open_usd == int(limit or 0)   # nothing saved by a preview
        return out

    async def test_the_question_a_loosened_limit_gets(self):
        """0（不限）, a higher limit or an empty one asks; a lower limit, a first limit and any other setting do not."""
        fifty, none = await self.questions("50"), await self.questions("0")
        q = lambda answers, value, name="PREOPEN_MAX_OPEN_USD": answers[json.dumps({"name": name, "value": value}, separators=(",", ":"))]["question"]   # noqa: E731
        self.assertEqual(q(fifty, "0"), "把「挂单合计上限（$）」从 50 $ 改成 0（不限）？风控放宽，保存后立即生效。")
        self.assertIn("改成 500 $", q(fifty, "500"))
        self.assertIn("改成 0（不限）", q(fifty, ""))                      # empty is the default: no limit
        self.assertEqual((q(fifty, "20"), q(fifty, "100", "PREOPEN_SHARES"), q(none, "100")), ("", "", ""))

    @unittest.skipUnless(NODE, "node is not installed (the image has none)")
    async def test_what_is_asked_and_what_goes_at_once(self):
        """The page's own saveSetting, weighs, confirmChange, change and sendChange run on a stub page in paper mode,
        the server's answers to the previews as Console.preview gives them: 0（不限）, a higher limit or an empty one asks
        (declined: nothing sent); a lower limit, a first limit and any other setting go at once, the last unpreviewed."""
        answers = {"50": await self.questions("50"), "0": await self.questions("0")}
        script = "\n".join([
            piece(r"\nasync function saveSetting\(name, value\) \{.*?\n\}\n"),
            piece(r"\nconst LIMITS = .*?;\n"),
            piece(r"\nconst weighs = .*?;\n"),
            piece(r"\nasync function confirmChange\(body, question\) \{.*?\n\}\n"),
            piece(r"\nlet writes = Promise\.resolve\(\);\n.*?\n  finally \{ writesOut--; writeSeq\+\+; \}\n\}\n"),
            """
const answers = %s;
const asked = [], sent = [], previewed = [];
let limit = "50";
const ask = async (q) => { asked.push(q); return false; };
const native = false, state = {report: {live: false}}, LOST = "lost";
const toast = () => {}, showSettings = () => {}, said = (r) => ({ok: r.status === 200, text: ""});
const api = async (path, opts) => {
  const body = JSON.parse(opts.body);
  if (path === "/api/settings/preview") { previewed.push(body.name); const a = answers[limit][JSON.stringify(body)]; return {status: a.ok ? 200 : 400, data: a}; }
  sent.push(body.name + "=" + body.value); return {status: 200, data: {ok: true}};
};
const settingsData = {live: false, items: []};
(async () => {
  for (const v of ["0", "500", "", "20"]) await saveSetting("PREOPEN_MAX_OPEN_USD", v);
  await saveSetting("PREOPEN_SHARES", "100");
  limit = "0";
  await saveSetting("PREOPEN_MAX_OPEN_USD", "100");
  console.log(JSON.stringify({asked, sent, previewed}));
})();
""" % json.dumps(answers, ensure_ascii=False)])
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "page.js"
            path.write_text(script, encoding="utf-8")
            done = subprocess.run([NODE, str(path)], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        out = json.loads(done.stdout)
        self.assertEqual(out["sent"], ["PREOPEN_MAX_OPEN_USD=20", "PREOPEN_SHARES=100", "PREOPEN_MAX_OPEN_USD=100"])
        self.assertEqual(len(out["asked"]), 3)                                 # was 0: all six sent at once
        self.assertEqual(out["asked"][0], "把「挂单合计上限（$）」从 50 $ 改成 0（不限）？风控放宽，保存后立即生效。")
        self.assertIn("改成 500 $", out["asked"][1])
        self.assertIn("改成 0（不限）", out["asked"][2])                         # empty is the default: no limit
        self.assertNotIn("PREOPEN_SHARES", out["previewed"])                   # paper mode: only a limit is previewed


if __name__ == "__main__":
    unittest.main()

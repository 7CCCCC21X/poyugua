"""12-16 security check, the console and Telegram (reviewer C): each test fails on 214d1a3 but the controls.

- A read signed in by the browser's cookie and sent from another site's page (an export, a review) was taken: another
  site could make the signed-in browser work out a workbook every 100 ms.
- The review threads read the archive under the ledger's write lock: the trading loop's saves waited for each batch.
- Reports and exports worked out side by side without bound (the page's, Telegram's).
- A date past what a date holds (9999-12-31) answered 500.
- In an ordinary browser, a link with #tgWebApp... in it made the page take itself for Telegram's: no key form; a
  Telegram field with other than ASCII letters broke every request; a Telegram that threw on showConfirm stopped the
  action."""
import asyncio
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from helpers import make_engine

from preopen import journal, web
from preopen.console import Console
from preopen.ledger import Ledger

WEB_KEY = "correct-horse-battery-staple"
JSON = {"content-type": "application/json"}


class App:
    ACTIONS = ("pause", "resume")

    def __init__(self):
        self.made = 0

    def report(self):
        return {"ok": True}

    def settings(self):
        return {}

    async def xlsx(self, query):
        self.made += 1
        return "review.xlsx", b"PK"


class CrossSiteReadTest(unittest.IsolatedAsyncioTestCase):
    async def signed_in(self):
        app = App()
        s = web.WebServer(0, app, web_key=WEB_KEY, session_secret=b"k" * 32)
        *_, extra = await s.respond("POST", "/api/login", JSON, json.dumps({"key": WEB_KEY}).encode())
        cookie = {"cookie": dict(extra)["Set-Cookie"].split(";")[0], "host": "console.example"}
        return app, s, cookie

    async def test_a_read_from_another_site_is_refused(self):
        app, s, cookie = await self.signed_in()
        for headers, status in (({"sec-fetch-site": "cross-site"}, 403),           # was: 200
                                ({"sec-fetch-site": "same-site"}, 403),
                                ({"origin": "https://evil.example"}, 403),
                                ({"sec-fetch-site": "same-origin"}, 200),
                                ({"sec-fetch-site": "none"}, 200),                  # typed in, a bookmark
                                ({"origin": "https://console.example"}, 200),
                                ({}, 200)):                                         # no browser: no cookie came unasked
            answer = await s.respond("GET", "/api/status", {**cookie, **headers}, b"")
            self.assertEqual(answer[0], status, headers)

    async def test_an_export_from_another_site_is_not_made(self):
        app, s, cookie = await self.signed_in()
        status, *_ = await s.respond("GET", "/api/journal.xlsx", {**cookie, "sec-fetch-site": "cross-site"}, b"")
        self.assertEqual((status, app.made), (403, 0))                              # was: 200, a workbook made
        status, *_ = await s.respond("GET", "/api/journal.xlsx", {**cookie, "sec-fetch-site": "same-origin"}, b"")
        self.assertEqual((status, app.made), (200, 1))


class ArchiveReaderTest(unittest.TestCase):
    def test_the_archive_is_read_while_the_ledger_writes(self):
        """The review's archive read on a connection of its own: the writer's lock held (a save in progress), the read
        goes through."""
        with tempfile.TemporaryDirectory() as d:
            led = Ledger(str(Path(d) / "l.sqlite3"))
            rows = [(f"k{i:03d}", 1000 + i * 300, json.dumps({"key": f"k{i:03d}", "start": 1000 + i * 300})) for i in range(50)]
            with led.lock, led.conn:
                led.conn.executemany("INSERT INTO archive (key, start, data) VALUES (?, ?, ?)", rows)
            got, done = [], threading.Event()

            def read():
                got.extend(r["key"] for r in led.archived_between(float("-inf"), float("inf"), batch=7))
                done.set()
            with led.lock:                                       # the trading loop saving
                worker = threading.Thread(target=read)
                worker.start()
                through = done.wait(3.0)
            worker.join(10)
            self.assertTrue(through)                             # was: waited for the lock
            self.assertEqual(got, [k for k, _, _ in rows])
            led.close()

    def test_a_ledger_in_memory_is_read_under_the_lock(self):
        led = Ledger(":memory:")
        self.assertIsNone(led.reader())
        with led.lock, led.conn:
            led.conn.execute("INSERT INTO archive (key, start, data) VALUES ('a', 1, '{\"key\": \"a\"}')")
        self.assertEqual([r["key"] for r in led.archived_between(0, 10)], ["a"])

    def test_the_reader_cannot_write(self):
        with tempfile.TemporaryDirectory() as d:
            led = Ledger(str(Path(d) / "l.sqlite3"))
            own = led.reader()
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    own.execute("DELETE FROM archive")
            finally:
                own.close()
                led.close()


class HeavyTest(unittest.IsolatedAsyncioTestCase):
    async def test_two_reports_at_once_at_most(self):
        e = make_engine()[0]
        with tempfile.TemporaryDirectory() as d:
            c = Console(e, {}, Path(d) / "c.json", {})
            gate, lock, running, peak = threading.Event(), threading.Lock(), [0], [0]

            def work(read):
                with lock:
                    running[0] += 1
                    peak[0] = max(peak[0], running[0])
                gate.wait(10)
                with lock:
                    running[0] -= 1
                return 1
            asks = [asyncio.ensure_future(c.computed(("t", i), work, read=True, keep=False)) for i in range(6)]
            for _ in range(50):
                await asyncio.sleep(0.02)
                if peak[0] >= 2:
                    break
            await asyncio.sleep(0.2)
            self.assertEqual(peak[0], 2)                         # was: 6 side by side
            gate.set()
            self.assertEqual(await asyncio.gather(*asks), [1] * 6)
            self.assertEqual(peak[0], 2)


class FarDateTest(unittest.TestCase):
    def test_a_date_past_what_a_date_holds_is_not_a_time(self):
        now = time.time()
        for text in ("9999-12-31", "1999-01-01"):
            with self.assertRaises(ValueError):
                journal.parse_when(text, now)
            with self.assertRaises(ValueError):                  # was: OverflowError, a 500
                journal.span_from("custom", text, text, now, [])
        journal.parse_when("2026-12-16", now)


class PageTest(unittest.TestCase):
    def test_the_page_takes_itself_for_telegrams_only_with_its_bridge(self):
        self.assertIn("const inTelegram = bridged && (", web.PAGE)       # was: #tgWebApp in the link was enough
        self.assertIn("window.TelegramWebviewProxy || window.parent !== window", web.PAGE)

    def test_the_telegram_header_is_ascii_or_not_sent(self):
        self.assertIn('if (initData && /^[\\x20-\\x7e]*$/.test(initData)) headers["X-Telegram-Init-Data"] = initData;', web.PAGE)

    def test_a_confirm_that_throws_falls_back_to_the_browsers(self):
        self.assertIn("try { return tg.showConfirm(q, ok); } catch (e) {} } ok(window.confirm(q));", web.PAGE)


if __name__ == "__main__":
    unittest.main()

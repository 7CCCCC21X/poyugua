"""12-17 audit of 8d4d4fb, the web console (group B): the findings that held, each case failing on 8d4d4fb but those
whose name holds "kept" (what the fix must not take away).

- P1-3: 退出所有设备 moved its moment a second further on each time (Revoked.end_all): 301 of them within a few seconds
  (each signed in: the key in a Bearer header does it) put it past session_ok's 300 s ahead, and every browser signing
  in after it got a cookie refused at once, after a restart too and after a new WEB_KEY, for as long as there had been
  calls. Sign-ins faster than one a second ran ahead the same way. The last session issued was in memory alone: a
  restart, then 退出所有设备, left the sessions issued ahead of the clock good. Two threads could write the file at once
  (a write whose answer was cancelled goes on in its thread).
- M3: past DOOR_MAX lines the oldest wrong keys went first, then the oldest of any: 300 lines of the door shut or of
  other Telegram accounts (no key needed) pushed every sign-in and 退出所有设备 out of 🔐 登录记录.
- M5: a review copied the working records (~30 MB, ~50 ms of the event loop at 22 000 records) and worked out its
  cards before it looked for the same review being worked out; every ask copied them when it was made and held the
  copy while it waited its turn at Engine.heavy.
- M6 (its CSP part): the page's policy said who may frame it, nothing more; the page writes the server's data into
  itself as HTML, so an escape missed anywhere would have run as script."""
import asyncio
import base64
import hashlib
import json
import logging
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import T0, make_engine
from test_audit_96203d7_review import ThreadGate, console_of, until
from test_safety_1217b import JSON, WEB_KEY, logout, server, signed_in, status

from preopen import engine as eng
from preopen import journal, web
from preopen.console import Console

LOGIN = json.dumps({"key": WEB_KEY}).encode()
BEARER = {"authorization": "Bearer " + WEB_KEY}


def setUpModule():      # the notices go to the log too, kept out of the build's output
    global _level
    _level = web.LOG.level
    web.LOG.setLevel(logging.ERROR)


def tearDownModule():
    web.LOG.setLevel(_level)


def scratch(test: unittest.TestCase) -> Path:
    d = tempfile.TemporaryDirectory()
    test.addCleanup(d.cleanup)
    return Path(d.name)


def at(t: float):
    """The clock (time.time) held at `t`: every request below comes within the same second."""
    return mock.patch("time.time", return_value=t)


# ---------------------------------------------------------------- P1-3: the moment 退出所有设备 keeps
class LogoutAllTest(unittest.IsolatedAsyncioTestCase):
    async def test_logout_all_over_and_over_never_shuts_the_browsers_out(self):
        """305 退出所有设备 with the key in a Bearer header (0.3 s): on 8d4d4fb its moment was 304 s ahead, and a sign-in
        after a restart got a cookie refused at once."""
        path = scratch(self) / "x.web.revoked.json"
        s = server(revoked=web.Revoked(path))
        for _ in range(305):
            code, data, _ = await logout(s, all_=True, **BEARER)
            self.assertEqual((code, data["saved"]), (200, True))
        self.assertLessEqual(s.revoked.before, int(time.time()))           # was 304 s ahead
        again = server(revoked=web.Revoked(path))                            # a restart
        cookie = await signed_in(again)
        self.assertEqual((await status(again, {"cookie": cookie}))[0], 200)   # was 401

    async def test_a_burst_of_sign_ins_is_ended_by_logout_all_after_a_restart(self):
        """Ten sign-ins in one second are issued a second apart, the last nine ahead of the clock: on 8d4d4fb a restart
        three seconds later forgot them, and 退出所有设备 then left six of them good."""
        path, now = scratch(self) / "x.web.revoked.json", int(time.time()) + 0.5
        with at(now):
            s = server(revoked=web.Revoked(path))
            cookies = [await signed_in(s) for _ in range(10)]
        with at(now + 3):
            again = server(revoked=web.Revoked(path))                        # a restart
            self.assertEqual([(await status(again, {"cookie": c}))[0] for c in cookies], [200] * 10)
            self.assertEqual((await logout(again, all_=True, **BEARER))[0], 200)
            self.assertEqual([(await status(again, {"cookie": c}))[0] for c in cookies], [401] * 10)   # was 6 of them 200
            fresh = await signed_in(again)                                   # kept: one signed in after it is in
            self.assertEqual((await status(again, {"cookie": fresh}))[0], 200)

    async def test_sign_ins_far_ahead_of_the_clock_wait_and_none_gets_a_dead_cookie(self):
        """310 sign-ins within one second: on 8d4d4fb each took the next second, and the last nine got a cookie that
        session_ok refuses (more than 300 s ahead), as would every sign-in after them for minutes. Now none is issued
        more than ISSUE_AHEAD_S ahead: past it the sign-in is refused (429, the page's 点得太快，稍后再试), and a second
        later one is let in again."""
        now = int(time.time()) + 0.5
        with at(now):
            s = server()
            answers = [await s.respond("POST", "/api/login", JSON, LOGIN) for _ in range(310)]
            cookies = [dict(extra)["Set-Cookie"].split(";")[0] for code, _, _, extra in answers if code == 200]
            dead = [c for c in cookies if (await status(s, {"cookie": c}))[0] != 200]
            self.assertEqual(dead, [])                                        # was 9
            self.assertEqual(len(cookies), web.ISSUE_AHEAD_S + 1)
            refused = {(code, body) for code, _, body, _ in answers if code != 200}
            self.assertEqual(refused, {(429, b'{"error": "too many sign-ins"}')})
            self.assertEqual(s.fails, {})                                     # the right key: no wrong one counted
        self.assertLess(web.ISSUE_AHEAD_S, web.SESSION_AHEAD_S)
        with at(now + 1):
            cookie = await signed_in(s)
            self.assertEqual((await status(s, {"cookie": cookie}))[0], 200)

    async def test_a_write_left_by_a_cancelled_answer_is_not_overlapped(self):
        """The answer waiting for a write is cancelled; its thread goes on. On 8d4d4fb the next write began in another
        thread meanwhile, both on the same file beside the record."""
        path = scratch(self) / "x.web.revoked.json"
        r = web.Revoked(path)
        inside, peak, count, began = [0], [0], threading.Lock(), threading.Event()
        real = web.write_private

        def slow(where, data):
            with count:
                inside[0] += 1
                peak[0] = max(peak[0], inside[0])
            began.set()
            time.sleep(0.2)
            try:
                real(where, data)
            finally:
                with count:
                    inside[0] -= 1
        with mock.patch.object(web, "write_private", slow):
            first = asyncio.ensure_future(r.save())
            self.assertTrue(await asyncio.to_thread(began.wait, 5))
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)
            r.end_all(time.time())
            self.assertTrue(await r.save())
            for _ in range(100):
                if not inside[0]:
                    break
                await asyncio.sleep(0.02)
        self.assertEqual(peak[0], 1)                                          # was 2
        self.assertEqual(json.loads(path.read_text())["before"], r.before)   # the later state is the one kept

    def test_kept_a_file_from_before_reads_as_it_was(self):
        """A file 8d4d4fb wrote (no last session issued in it) is read without a word, as it was."""
        path, now = scratch(self) / "x.web.revoked.json", time.time()
        path.write_text(json.dumps({"before": int(now) - 10, "tokens": {}}))
        with self.assertNoLogs(web.LOG, "WARNING"):
            r = web.Revoked(path, now)
        self.assertEqual((r.before, r.issued, r.tokens), (int(now) - 10, 0, {}))

    def test_a_last_session_that_is_no_count_is_a_damaged_file(self):
        """As any other field of it: the sessions issued before this start are ended (signed in once more)."""
        path, now = scratch(self) / "x.web.revoked.json", time.time()
        path.write_text(json.dumps({"before": int(now) - 10, "tokens": {}, "issued": "soon"}))
        with self.assertLogs(web.LOG, "WARNING"):
            r = web.Revoked(path, now)
        self.assertEqual((r.before, r.issued), (int(now), 0))


# ---------------------------------------------------------------- M3: what 🔐 登录记录 lets go first
class DoorTrimTest(unittest.TestCase):
    def test_lines_no_key_was_needed_for_never_push_out_a_sign_in(self):
        now = time.time() - 86400
        d = web.DoorLog(None, now)
        d.login("login", "203.0.113.9", "Mac", now)
        d.logout_all("203.0.113.9", "Mac", now + 1)
        d.wrong("198.51.100.1", "Linux", now + 2, False)
        for i in range(web.DOOR_MAX):                                         # other Telegram accounts, a line each
            d.telegram(str(1000 + i), "", "", now + 10 + i)
        for i in range(web.DOOR_MAX):                                         # the door shut for everyone, 10 min apart
            d.closed(now + 1000 + 601 * i)
        kinds = [e["kind"] for e in d.entries]
        self.assertEqual(len(kinds), web.DOOR_MAX)
        self.assertEqual(kinds[:2], ["login", "logout"])                     # was: both pushed out
        self.assertNotIn("wrong", kinds)                                       # kept: a wrong key goes first
        self.assertIn("✅ 用 WEB_KEY 登录 · 203.0.113.9 · Mac", d.text(now + 1000 + 601 * web.DOOR_MAX))


# ---------------------------------------------------------------- M5: the working records copied in their turn
class ReviewCopyTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_same_review_asked_meanwhile_copies_nothing_of_its_own(self):
        """A review being worked out, and the same asked again (the minute's refresh of a second page): on 8d4d4fb the
        second copied the working records and added up today's cards before it found the first, then waited for it."""
        c, e, clock = console_of(self, T0 + 300 * 40)
        copies, real = [], e.review_reader
        e.review_reader = lambda: (copies.append(1), real())[1]
        gate = ThreadGate(lambda fn: getattr(fn, "__name__", "") == "run")   # computed()'s worker
        with mock.patch.object(asyncio, "to_thread", gate), \
                mock.patch.object(journal, "card_totals", wraps=journal.card_totals) as totals:
            first = asyncio.create_task(c.review({"range": "all"}))
            await until(self, lambda: gate.held, "the review is in its thread")
            second = asyncio.create_task(c.review({"range": "all"}))
            for _ in range(50):
                await asyncio.sleep(0)
            gate.open.set()
            a, b = await first, await second
        self.assertIs(a, b)
        self.assertNotIn("error", a)
        self.assertEqual(len(copies), 1)                                      # was 2
        self.assertEqual(totals.call_count, 2)                                # was 3: the days before today, today
        self.assertEqual((a["totals"]["all"]["quoted"], a["totals"]["all"]["filled"]), (10, 10))   # kept: every window's card

    async def test_asks_waiting_their_turn_hold_no_copy(self):
        """Six order tabs asked at once, two worked out at a time (Engine.heavy): on 8d4d4fb each ask copied the working
        records when it was made, and the four waiting held their copies."""
        e = make_engine()[0]
        self.addCleanup(e.ledger.close)
        c = Console(e, {}, scratch(self) / "c.json", {})
        copies, real = [], e.review_reader
        e.review_reader = lambda: (copies.append(1), real())[1]
        gate = ThreadGate(lambda fn: getattr(fn, "__name__", "") == "run")
        with mock.patch.object(asyncio, "to_thread", gate):
            asks = [asyncio.ensure_future(c.orders(tab, coin)) for tab in ("all", "filled", "closed") for coin in ("", "btc")]
            await until(self, lambda: gate.held >= eng.HEAVY_AT_ONCE, "two in their threads")
            for _ in range(50):
                await asyncio.sleep(0)
            waiting = len(copies)
            gate.open.set()
            answers = await asyncio.gather(*asks)
        self.assertEqual(waiting, eng.HEAVY_AT_ONCE)                          # was 6
        self.assertEqual(len(copies), 6)
        self.assertEqual({a["tab"] for a in answers}, {"all", "filled", "closed"})


# ---------------------------------------------------------------- M6: the page's scripts
class PagePolicyTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_page_runs_its_own_script_and_telegrams_alone(self):
        """Its one inline script, by its hash, and Telegram's (loaded inside Telegram alone); no plugin, no <base>.
        Checked in Chromium (12-17): the page, the login, the tabs, the downloads and a Polymarket link as before, the
        page inside Telegram signed in by its initData, an injected inline handler and script refused."""
        s = server()
        for path in ("/", "/index.html", "/control", "/journal"):
            code, _, body, extra = await s.respond("GET", path, {}, b"")
            policies = [v for k, v in extra if k == "Content-Security-Policy"]
            self.assertEqual(code, 200)
            self.assertIn(web.FRAME_ANCESTORS, policies)                      # kept: who may frame it
            scripts = re.findall(rb"<script>(.*?)</script>", body, re.S)
            self.assertEqual(len(scripts), 1)
            digest = base64.b64encode(hashlib.sha256(scripts[0]).digest()).decode()
            policy = [p for p in policies if p.startswith("script-src ")]     # was: none
            self.assertEqual(policy, [f"script-src 'sha256-{digest}' https://telegram.org https://*.telegram.org; "
                                      "object-src 'none'; base-uri 'none'"])
        page = web.PAGE_HTML.decode()
        # nothing the page needs is what the policy refuses: no other script, no inline handler, no javascript: link
        self.assertEqual(page.count("<script"), 1)
        self.assertIsNone(re.search(r"""\son[a-z]+\s*=\s*["'`]""", page))
        self.assertNotIn("javascript:", page)
        self.assertIn('const TG_SCRIPT = "https://telegram.org/js/telegram-web-app.js"', page)


if __name__ == "__main__":
    unittest.main()

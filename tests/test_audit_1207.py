"""12-07 audit (a read-only review of 414d523): each finding that held, with its case. The numbers are the audit's;
3, 7 and 10 (the SDK part) did not hold, and are not here."""
import asyncio
import json
import logging
import os
import sqlite3
import tempfile
import time
import unittest
from decimal import Decimal as D
from pathlib import Path
from unittest import mock

from helpers import T0, Clock, drain, make_engine, settings, tick, unpark

import main
from preopen import config, web
from preopen import engine as eng
from preopen import markets as mk
from preopen.console import Console
from preopen.exchange import Cancelled, PaperExchange, Placed, Row
from preopen.ledger import Ledger
from preopen.telegram import Reply, Telegram

ENV = {"PREOPEN_MARKETS": "btc,eth", "PREOPEN_AHEAD_MINUTES": "60"}
KEY = "0x" + "11" * 32


def quotes(e, slug=None):
    return sorted((q for q in e.ledger.rows.values() if slug is None or q["slug"] == slug),
                  key=lambda q: (q["start"], q["coin"], q["level"], q["attempt"]))


class App:
    def report(self):
        return {"ok": True}


# ---------------------------------------------------------------- the web console (1, 2, 12)
class WebTest(unittest.IsolatedAsyncioTestCase):
    def test_1_a_session_ends_and_is_this_servers_own(self):
        """A cookie was the key's HMAC, the same for ever and on every server: now it carries when it was issued, is
        signed with the server's own secret too, and ends after SESSION_DAYS."""
        secret, other = b"s" * 32, b"o" * 32
        now = time.time()
        token = web.session_token("correct-horse-battery", secret, int(now))
        self.assertTrue(web.session_ok(token, "correct-horse-battery", secret, now))
        self.assertTrue(web.session_ok(token, "correct-horse-battery", secret, now + web.SESSION_S - 60))
        self.assertFalse(web.session_ok(token, "correct-horse-battery", secret, now + web.SESSION_S + 60))   # ended
        self.assertFalse(web.session_ok(token, "correct-horse-battery", other, now))      # another server's secret
        self.assertFalse(web.session_ok(token, "another-key-of-twelve", secret, now))    # the key changed: all end
        issued, _, mac = token.partition(".")
        self.assertFalse(web.session_ok(f"{int(issued) + 86400}.{mac}", "correct-horse-battery", secret, now))   # moved
        self.assertFalse(web.session_ok(web.session_token("correct-horse-battery", secret, int(now) + 3600),
                                        "correct-horse-battery", secret, now))           # issued in the future
        for bad in ("", ".", "abc.def", f"{issued}.", "１２.x", "9" * 13 + ".x"):
            self.assertFalse(web.session_ok(bad, "correct-horse-battery", secret, now), bad)

    async def test_1_the_login_cookie_signs_in_and_a_wrong_key_gets_none(self):
        s = web.WebServer(0, App(), web_key="correct-horse-battery", session_secret=b"k" * 32)
        h = {"x-forwarded-for": "3.3.3.3", "content-type": "application/json"}

        async def no_wait(_):
            return None
        with mock.patch.object(web.asyncio, "sleep", no_wait):
            status, _, _, extra = await s.respond("POST", "/api/login", h, b'{"key": "guess"}')
        self.assertEqual((status, extra), (401, []))
        status, _, _, extra = await s.respond("POST", "/api/login", h, b'{"key": "correct-horse-battery"}')
        cookie = dict(extra)["Set-Cookie"]
        self.assertIn(f"Max-Age={web.SESSION_S}", cookie)
        value = cookie.split(";")[0]
        self.assertEqual((await s.respond("GET", "/api/status", {**h, "cookie": value}, b""))[0], 200)
        other = web.WebServer(0, App(), web_key="correct-horse-battery", session_secret=b"z" * 32)
        self.assertEqual((await other.respond("GET", "/api/status", {**h, "cookie": value}, b""))[0], 401)

    def test_1_the_signing_secret_is_kept_across_a_restart(self):
        with tempfile.TemporaryDirectory() as d:
            db = str(Path(d) / "preopen.sqlite3")
            first = main.web_secret(db)
            self.assertEqual(len(first), 32)
            self.assertEqual(main.web_secret(db), first)      # a deploy keeps a browser signed in
            main.web_secret_path(db).write_text("zz")         # damaged: a new one
            self.assertNotEqual(main.web_secret(db), first)

    def test_2_old_failures_of_every_source_go(self):
        s = web.WebServer(0, App(), web_key="correct-horse-battery")
        now = 1_000_000.0
        for i in range(50):
            s.failed(f"10.0.0.{i}", now)
        self.assertEqual(len(s.fails), 50)
        self.assertFalse(s.locked("9.9.9.9", now + web.LOGIN_WINDOW_S + 1))
        self.assertEqual((s.fails, list(s.fails_all)), ({}, []))   # was: only the asking source's were pruned

    async def test_2_one_source_cannot_take_every_connection(self):
        s = web.WebServer(0, App(), web_key="k" * 20, host="127.0.0.1")
        await s.start()
        port = s.server.sockets[0].getsockname()[1]
        held = []
        try:
            for _ in range(web.SOURCE_CONNECTIONS_MAX):   # each sends its head and holds its body back
                r, w = await asyncio.open_connection("127.0.0.1", port)
                w.write(b"POST /api/login HTTP/1.1\r\nX-Forwarded-For: 7.7.7.7\r\nContent-Type: application/json\r\nContent-Length: 10\r\n\r\n")
                await w.drain()
                held.append((r, w))
            for _ in range(50):
                if s.serving.get("7.7.7.7") == web.SOURCE_CONNECTIONS_MAX:
                    break
                await asyncio.sleep(0.01)
            r, w = await asyncio.open_connection("127.0.0.1", port)
            w.write(b"POST /api/login HTTP/1.1\r\nX-Forwarded-For: 7.7.7.7\r\nContent-Type: application/json\r\nContent-Length: 10\r\n\r\n")
            await w.drain()
            self.assertEqual((await r.read()).split(b"\r\n", 1)[0], b"HTTP/1.1 429 Too Many Requests")
            w.close()
            r, w = await asyncio.open_connection("127.0.0.1", port)   # 12-08: what needs no body is answered at once
            w.write(b"GET /health HTTP/1.1\r\nX-Forwarded-For: 7.7.7.7\r\n\r\n")
            await w.drain()
            self.assertEqual((await r.read()).split(b"\r\n", 1)[0], b"HTTP/1.1 200 OK")
            w.close()
            r, w = await asyncio.open_connection("127.0.0.1", port)
            w.write(b"GET /health HTTP/1.1\r\nX-Forwarded-For: 8.8.8.8\r\n\r\n")   # another source: served
            await w.drain()
            answer = await r.read()
            self.assertEqual(answer.split(b"\r\n", 1)[0], b"HTTP/1.1 200 OK")
            self.assertIn(b"Strict-Transport-Security: max-age=31536000", answer)
            w.close()
        finally:
            for _, w in held:
                w.close()
            await s.close()
        self.assertEqual(s.serving, {})

    async def test_12_close_does_not_wait_for_a_connection_that_hangs(self):
        s = web.WebServer(0, App(), web_key="k" * 20, host="127.0.0.1")
        await s.start()
        port = s.server.sockets[0].getsockname()[1]
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(b"GET /health HTTP/1.1\r\n")                   # never finished
        await w.drain()
        await asyncio.sleep(0.05)
        began = time.monotonic()
        with mock.patch.object(web, "CLOSE_S", 0.2):
            await asyncio.wait_for(s.close(), 5)
        self.assertLess(time.monotonic() - began, 2.0)
        w.close()


# ---------------------------------------------------------------- start-up, the saved settings, the logs (4, 5, 13, 16)
class StartTest(unittest.TestCase):
    def run_main(self, d, argv, write):
        db = str(Path(d) / "preopen.sqlite3")
        path = config.control_path(db)
        write(path)
        seen = {}

        async def fake_run(settings, env, kept, dropped, hold="", aside=None, why=""):
            seen.update(settings=settings, kept=kept, dropped=dropped, hold=hold, aside=aside)
            return False
        with mock.patch.object(main, "run", fake_run), mock.patch.object(main, "setup_logging", lambda *a: None), \
                mock.patch.dict(os.environ, {"PREOPEN_DB": db, "PREOPEN_MARKETS": "btc"}, clear=False), \
                mock.patch("builtins.print"):
            code = main.main(argv)
        return code, path, seen

    def test_4_a_damaged_settings_file_starts_paused_and_is_set_aside(self):
        with tempfile.TemporaryDirectory() as d:
            code, path, seen = self.run_main(d, [], lambda p: p.write_text('{"env": {"PREOPEN_SHARES": "20"', encoding="utf-8"))
            self.assertEqual(code, 0)
            self.assertIn("设置文件坏了", seen["hold"])                 # run() pauses on it (below)
            self.assertEqual(seen["aside"], path)                      # ...and sets it aside once paused (12-08)
            self.assertTrue(path.exists())
        for text in ('["not", "a", "dict"]', '{"env": ["x"]}', '\xff\xfe'):
            with tempfile.TemporaryDirectory() as d:
                path = Path(d) / "c.json"
                path.write_bytes(text.encode("latin-1"))
                with self.assertRaises(config.OverridesUnreadable):
                    config.load_overrides(path)
                self.assertTrue(path.exists())                         # reading moves nothing
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(config.load_overrides(Path(d) / "none.json"), {})

    def test_4_status_and_probe_write_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            raw = json.dumps({"env": {"PREOPEN_SHARES": "20", "PREOPEN_PRICE_CENTS": "99"}})
            code, path, _ = self.run_main(d, ["status"], lambda p: p.write_text(raw, encoding="utf-8"))
            self.assertEqual(code, 0)
            self.assertEqual(path.read_text(encoding="utf-8"), raw)     # was: the 99¢ dropped and the file rewritten
            code, path, seen = self.run_main(d, [], lambda p: None)     # the running bot: started paused on it,
            self.assertEqual(seen["kept"], {"PREOPEN_SHARES": "20"})   # the file left as it is (12-08)
            self.assertIn("现在用不了", seen["hold"])
            self.assertEqual(path.read_text(encoding="utf-8"), raw)

    def test_5_values_that_hold_together_stay_together(self):
        """A saved LIVE=on without a key cannot start; the cancel, expiry and cutoff saved with it hold only together:
        they were taken one at a time, each refused alone, and dropped for good with it."""
        saved = {"PREOPEN_CANCEL_SECONDS": "300", "PREOPEN_EXPIRY_SECONDS": "210", "PREOPEN_ENTRY_SECONDS": "360", "LIVE": "on"}
        s, kept, notes = config.effective(dict(ENV), saved)
        self.assertEqual((s.cancel_s, s.expiry_s, s.entry_s, s.live), (300, 210, 360, False))
        self.assertEqual(kept, {k: v for k, v in saved.items() if k != "LIVE"})
        self.assertEqual(len(notes), 1)
        self.assertIn("LIVE=on", notes[0])

    def test_13_secrets_are_blotted_out_of_every_log_line(self):
        s = config.from_env({**ENV, "POLY_PRIVATE_KEY": KEY, "TELEGRAM_BOT_TOKEN": "123456:SECRETTOKEN", "WEB_KEY": "w" * 20})
        f = main.Redacting("%(message)s", main.secrets_of(s))
        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "GET https://api.telegram.org/bot%s/x key=%s %s",
                                   ("123456:SECRETTOKEN", "11" * 32, "w" * 20), None)
        text = f.format(record)
        self.assertNotIn("SECRETTOKEN", text)
        self.assertNotIn("11" * 32, text)                             # the key without its 0x too
        self.assertNotIn("w" * 20, text)
        self.assertEqual(text.count("***"), 3)
        try:
            raise RuntimeError(f"signed with {KEY}")
        except RuntimeError:
            import sys
            record = logging.LogRecord("x", logging.ERROR, __file__, 1, "boom", (), sys.exc_info())
        self.assertNotIn("11" * 32, f.format(record))                 # tracebacks too

    def test_16_the_exports_say_the_hashes_lead_to_the_wallet(self):
        text = Path(main.__file__).read_text(encoding="utf-8")
        self.assertIn("凭哈希能查到钱包地址", text)


class RunHoldTest(unittest.IsolatedAsyncioTestCase):
    async def test_4_run_starts_paused_and_says_so(self):
        with tempfile.TemporaryDirectory() as d:
            s = config.from_env({**ENV, "PREOPEN_DB": str(Path(d) / "preopen.sqlite3")})
            seen = {}

            async def engine_run(engine):   # started: what it starts with
                seen.update(paused=engine.paused, why=engine.pause_note.get("why"), notes=list(engine.notes))
            with mock.patch.object(main.Engine, "run", engine_run), \
                    mock.patch.object(main.Engine, "notify", lambda self, text, key="": self.notes.append(text), create=True), \
                    mock.patch.object(main.Engine, "notes", [], create=True):
                await main.run(s, dict(ENV), {}, [], hold="网页保存的设置文件坏了（读不了）")
            self.assertEqual((seen["paused"], seen["why"]), (True, "网页保存的设置文件坏了"))
            self.assertTrue(any("已暂停新挂" in n for n in seen["notes"]))
            ledger = Ledger(s.ledger_path)
            self.assertEqual(ledger.get("paused"), "1")          # kept across a restart too
            ledger.close()


# ---------------------------------------------------------------- the console (6, 14)
class ConsoleTest(unittest.IsolatedAsyncioTestCase):
    async def test_6_paper_is_saved_only_once_no_live_order_rests(self):
        env = {**ENV, "LIVE": "on", "POLY_PRIVATE_KEY": KEY}
        x = PaperExchange(D("1000"), clock=Clock())
        x.live = True
        e, clock, pub, x = make_engine(config.from_env(env), exchange=x, clock=x.clock)
        pub.list_window("btc", T0 + 1800)
        await tick(e)
        path = Path(tempfile.mkdtemp()) / "c.json"
        c = Console(e, env, path, {"PREOPEN_SHARES": "10"})
        config.save_overrides(path, {"PREOPEN_SHARES": "10"})
        during = {}

        async def withdraw(reason, deadline_s=60.0):
            # a restart now (a deploy, a crash) must come back live and paused: the file and the ledger say so
            during.update(saved=config.load_overrides(path), paused=e.ledger.get("paused"),
                          why=json.loads(e.ledger.get("pause_note") or "{}").get("why"))
            e.stopping = e.stopping or reason
            return 0
        e.withdraw_all = withdraw
        ok, text = await c.change({"name": "LIVE", "value": "off", "confirm_live": True})
        self.assertTrue(ok, text)
        self.assertEqual(during, {"saved": {"PREOPEN_SHARES": "10"}, "paused": "1", "why": "切换到模拟盘中"})
        self.assertEqual(config.load_overrides(path), {"PREOPEN_SHARES": "10", "LIVE": "off"})
        self.assertEqual((e.paused, e.ledger.get("paused"), e.pause_note), (False, "0", {}))   # as it was before
        self.assertTrue(e.restart)

    async def test_6_a_pause_before_the_switch_is_kept(self):
        env = {**ENV, "LIVE": "on", "POLY_PRIVATE_KEY": KEY}
        x = PaperExchange(D("1000"), clock=Clock())
        x.live = True
        e, clock, pub, x = make_engine(config.from_env(env), exchange=x, clock=x.clock)
        e.pause("手动暂停")
        e.withdraw_all = lambda reason, deadline_s=60.0: asyncio.sleep(0, 0)
        c = Console(e, env, Path(tempfile.mkdtemp()) / "c.json", {})
        ok, _ = await c.change({"name": "LIVE", "value": "off", "confirm_live": True})
        self.assertTrue(ok)
        self.assertEqual((e.paused, e.pause_note["why"]), (True, "手动暂停"))

    async def test_6_the_settings_not_written_leave_it_live_and_paused(self):
        env = {**ENV, "LIVE": "on", "POLY_PRIVATE_KEY": KEY}
        x = PaperExchange(D("1000"), clock=Clock())
        x.live = True
        e, clock, pub, x = make_engine(config.from_env(env), exchange=x, clock=x.clock)
        e.withdraw_all = lambda reason, deadline_s=60.0: asyncio.sleep(0, 0)
        c = Console(e, env, Path(tempfile.mkdtemp()) / "c.json", {})
        with mock.patch.object(config, "save_overrides", side_effect=OSError("disk full")):
            ok, text = await c.change({"name": "LIVE", "value": "off", "confirm_live": True})
        self.assertFalse(ok)
        self.assertIn("设置文件没存上", text)
        self.assertEqual((e.paused, e.restart, e.stopping, c.overrides), (True, False, "", {}))

    async def test_14_a_market_value_emptied_follows_the_global_one(self):
        e, *_ = make_engine(settings(**ENV, PREOPEN_CANCEL_SECONDS="120"))
        c = Console(e, ENV, Path(tempfile.mkdtemp()) / "c.json", {"PREOPEN_CANCEL_SECONDS": "120"})
        ok, text = await c.change({"market": "btc", "name": "PREOPEN_CANCEL_SECONDS", "value": "90"})
        self.assertTrue(ok, text)
        self.assertEqual(e.ms("btc").cancel_s, 90)
        ok, text = await c.change({"market": "btc", "name": "PREOPEN_CANCEL_SECONDS", "value": ""})
        self.assertTrue(ok, text)
        self.assertEqual(e.ms("btc").cancel_s, 120)                    # was 60, the built-in default
        self.assertEqual(e.s.market_settings, {})
        for name in config.MARKET_EMPTY_OWN:                           # empty is a value of its own here
            ok, text = await c.change({"market": "btc", "name": name, "value": ""})
            self.assertTrue(ok, text)
        self.assertEqual(e.s.market_settings, {"btc": {"PREOPEN_LEVELS": "", "PREOPEN_OPEN_DELAY_SECONDS": ""}})


# ---------------------------------------------------------------- the orders (8, 9, 11, 15 and the rest of the state)
class OrdersTest(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def no_record_of(x, oid):
        """The CLOB has no record of this order any more (its trades are still read)."""
        real = x.order

        async def order(order_id):
            return None if order_id == oid else await real(order_id)
        x.order = order

    async def test_8_off_the_book_with_no_record_withdraws_the_window(self):
        e, clock, pub, x = make_engine()
        m = pub.list_window("btc", T0 + 1800)
        await tick(e)
        (q,) = quotes(e, m["slug"])
        up, down = q["orders"]["up"]["id"], q["orders"]["down"]["id"]
        x.fill(up, D("3"))
        x.cancel_elsewhere([up])                          # off the book, 3 of 10 bought
        self.no_record_of(x, up)
        await tick(e, 6)
        await tick(e, eng.FINAL_DELAY_S + 1)
        for _ in range(eng.SHORT_READS):                  # the trades read again first: they may be behind (12-08)
            self.assertEqual(e.ledger.rows[q["key"]]["phase"], "active")
            await tick(e, eng.SHORT_READ_S)
        q = e.ledger.rows[q["key"]]
        self.assertEqual((q["orders"]["up"]["state"], q["orders"]["up"]["filled"]), ("final", "3"))
        self.assertIn("离开盘口、交易所查不到记录", q["reason"])        # was: left active, the down side alone
        await tick(e, 1)
        self.assertNotIn(down, x.book)                    # withdrawn

    async def test_8_eaten_whole_with_no_record_keeps_the_pair(self):
        e, clock, pub, x = make_engine()
        m = pub.list_window("btc", T0 + 1800)
        await tick(e)
        (q,) = quotes(e, m["slug"])
        up, down = q["orders"]["up"]["id"], q["orders"]["down"]["id"]
        x.fill(up, D("10"))
        self.no_record_of(x, up)
        await tick(e, 6)
        await tick(e, eng.FINAL_DELAY_S + 1)
        await tick(e, 1)
        self.assertEqual(e.ledger.rows[q["key"]]["phase"], "active")
        self.assertIn(down, x.book)                       # its other side rests to pair it

    async def test_9_a_late_answers_order_is_cancelled_until_answered(self):
        e, clock, pub, x = make_engine()
        e.strays = {"0xs1", "0xs2", "0xs3"}
        answers = [Cancelled(canceled={"0xs1"}, not_canceled={"0xs2": "order already canceled", "0xs3": "Trading is paused"})]

        async def cancel(ids):
            x.cancel_calls.append(list(ids))
            return answers.pop(0) if answers else Cancelled(canceled=set(ids))
        x.cancel = cancel
        await e.cancel_pass()
        self.assertEqual(e.strays, {"0xs3"})               # was: any answer dropped it
        await e.cancel_pass()                              # asked again after SWEEP_EVERY_S, not every pass
        self.assertEqual(len(x.cancel_calls), 1)
        clock.advance(eng.SWEEP_EVERY_S)
        await e.cancel_pass()
        self.assertEqual((x.cancel_calls[-1], e.strays), (["0xs3"], set()))

    async def test_9_a_send_judged_refused_is_dropped_only_on_a_real_answer(self):
        e, clock, pub, x = make_engine()
        start = T0 + 1800
        e.ghosts = {h: {"start": start, "slug": mk.slug_of("btc", start), "side": "up"} for h in ("0xg1", "0xg2")}
        x.cancel = lambda ids: asyncio.sleep(0, Cancelled(not_canceled={"0xg1": "Trading is paused", "0xg2": "order not found"}))
        await e.ghost_pass(clock.t)
        self.assertEqual(list(e.ghosts), ["0xg1"])         # refused in other words: still asked (was: answered)
        self.assertFalse(e.ghosts["0xg1"].get("answered"))
        self.assertEqual(e.may_rest(), 1)
        resting = Row("0xg1", "1", "0xc", "BUY", D("0.49"), D("10"), D(0), "LIVE")
        x.cancel = lambda ids: asyncio.sleep(0, Cancelled(canceled=set(ids)))
        x.order = lambda h: asyncio.sleep(0, resting)     # answered cancelled, yet read resting
        await e.ghost_pass(clock.t + eng.SWEEP_EVERY_S)
        self.assertIn("0xg1", e.ghosts)
        self.assertFalse(e.ghosts["0xg1"].get("answered"))  # cancelled again at the next pass
        resting.status = "CANCELED"
        await e.ghost_pass(clock.t + 2 * eng.SWEEP_EVERY_S)
        self.assertEqual(e.ghosts, {})

    async def test_9_a_withdrawal_waits_for_strays_and_ghosts(self):
        e, clock, pub, x = make_engine()
        e.strays = {"0xs1"}
        e.ghosts = {"0xg1": {"start": T0 + 1800, "slug": mk.slug_of("btc", T0 + 1800), "side": "up"}}
        x.cancel = lambda ids: asyncio.sleep(0, Cancelled(unanswered=set(ids), error="down"))
        self.assertEqual(e.withdraw_waits(clock.t), 2)
        with mock.patch.object(eng, "WITHDRAW_PAUSE_S", 0.01):
            left = await e.withdraw_all("测试", deadline_s=0.05)
        self.assertEqual(left, 2)                          # was 0: a switch to paper went ahead with them resting

    async def test_11_another_accounts_fills_are_not_this_ones_risk(self):
        e, clock, pub, x = make_engine()
        m = pub.list_window("btc", T0 + 1800)
        await tick(e)
        (q,) = quotes(e, m["slug"])
        q["orders"]["up"].update(state="final", filled="10")   # up eaten whole here: the down side rests to pair it
        self.assertEqual(e.risk_withdrawals(m["slug"]), [])
        old = json.loads(json.dumps(q))
        old.update(key=q["key"] + "~old", foreign=True, phase="closed")
        old["orders"]["up"].update(state="final", filled="0")
        old["orders"]["down"].update(state="final", filled="10")   # the other account's 10 down there
        e.ledger.rows[old["key"]] = old
        e._index(old)
        self.assertEqual(e.risk_withdrawals(m["slug"]), [])   # was [q]: "both alike", the pair withdrawn

    async def test_11_rebind_leaves_the_other_accounts_ghosts(self):
        e, clock, pub, x = make_engine()
        e.ghosts = {"0xg": {"start": T0 + 1800, "slug": mk.slug_of("btc", T0 + 1800), "side": "up"}}
        e.keep_ghosts()
        e.blocked = "账本属于另一个账户"
        e.rebind()
        self.assertEqual((e.ghosts, e.ledger.get("ghosts")), ({}, "{}"))

    async def test_15_half_rested_with_a_token_unknown_goes_slow_and_watches(self):
        e, clock, pub, x = make_engine()
        m = pub.list_window("btc", T0 + 1800, version="v2")
        m["positionIds"] = json.loads(m["clobTokenIds"])
        slug = m["slug"]
        await e.account_once()
        await e.discover()
        listing = e.listings[slug]
        real = x.place

        async def half(specs, on_signed=None):   # the up token known, the down one not yet
            for spec in specs:
                if spec.ref.endswith("/down"):
                    x.reject[spec.ref] = ("rejected", "token_not_ready")
            return await real(specs, on_signed)

        async def withdrawn_and_closed():
            await e.cancel_pass()
            self.assertEqual(len(x.book), 0)              # the up side withdrawn
            clock.advance(eng.FINAL_DELAY_S + 1)
            await e.reconcile_pass()
            clock.advance(eng.FREE_REQUOTE_S + 1)
        x.place = half
        await drain(e)
        self.assertEqual(e.token_refusals[slug], eng.TOKEN_FAST_TRIES_V2)      # straight to the slow retry
        self.assertIn("只认这一场的一个代币", e.hold_note)
        self.assertIn(f"{eng.TOKEN_SLOW_RETRY_S:g} 秒后再挂，盘口一有别人的单就马上挂", e.hold_note)
        self.assertEqual(e.stuck[slug]["empty"], {listing.asset("up"): False})   # its known book is not waited for
        (q,) = quotes(e, slug)
        self.assertIn("单边没挂上", q["reason"])
        await withdrawn_and_closed()
        e.take([slug], {slug: m})                        # read afresh, tried once more: half again
        unpark(e)
        await drain(e)
        self.assertEqual(len(quotes(e, slug)), 2)
        self.assertEqual(e.token_refusals[slug], eng.TOKEN_FAST_TRIES_V2 + 1)   # the rest reset nothing (was: 0)
        await withdrawn_and_closed()
        x.place = real
        e.take([slug], {slug: m})
        unpark(e)
        await drain(e)
        self.assertEqual(len(x.book), 2)                  # rested whole
        self.assertNotIn(slug, e.token_refusals)          # the count starts again
        self.assertNotIn(slug, e.stuck)

    async def test_15_a_side_not_sent_beside_one_resting_is_cancelled_by_its_hash(self):
        e, clock, pub, x = make_engine()
        m = pub.list_window("btc", T0 + 1800)
        await e.account_once()
        await e.discover()
        real = x.place

        async def half(specs, on_signed=None):
            for spec in specs:
                if spec.ref.endswith("/down"):
                    x.reject[spec.ref] = ("not_sent", "transport")
            return await real(specs, on_signed)
        x.place = half
        await drain(e)
        (q,) = quotes(e, m["slug"])
        h = q["orders"]["down"]["hash"]
        self.assertIn(h, e.ghosts)                         # was: left alone, a misread one rested unwatched
        rec = e.ghosts[h]["record"]
        self.assertEqual((rec["orders"]["up"]["state"], rec["orders"]["up"]["id"]), ("not_sent", ""))   # not twice

    async def test_cancels_in_flight_are_not_sent_twice(self):
        e, clock, pub, x = make_engine()
        m = pub.list_window("btc", T0 + 1800)
        await tick(e)
        e.pause("测试")
        gate, sent = asyncio.Event(), []
        real = x.cancel

        async def slow(ids):
            sent.append(list(ids))
            await gate.wait()
            return await real(ids)
        x.cancel = slow
        first = asyncio.create_task(e.cancel_pass())
        await asyncio.sleep(0)
        self.assertEqual(len(sent), 1)
        await asyncio.wait_for(e.cancel_pass(), 2)         # a withdrawal's pass meanwhile: nothing sent again
        gate.set()
        await first
        self.assertEqual(len(sent), 1)
        self.assertEqual(e.canceling, set())

    async def test_closes_are_written_once(self):
        e, clock, pub, x = make_engine()
        pub.list_range(["btc", "eth"], [T0 + 1800, T0 + 2700])
        await tick(e)
        writes = []
        real = e.ledger.save_many
        e.ledger.save_many = lambda rows: (writes.append(len(rows)), real(rows))[1]
        n = e.close_all("测试")
        self.assertEqual((n, writes), (4, [4]))           # was one write a record

    async def test_the_exit_stops_the_sender_first(self):
        e, clock, pub, x = make_engine()
        order = []
        x.drop_unsent = lambda why: order.append(("drop", why)) or 0
        x.stop_sending = lambda: order.append(("stop",))

        async def withdraw(reason, deadline_s=60.0):
            order.append(("withdraw",))
            return 0
        e.withdraw_all = withdraw
        e.s = config.from_env({**ENV, "PREOPEN_CANCEL_ON_EXIT": "on"})
        await e.wind_down([])
        self.assertEqual(order[:3], [("drop", "程序退出"), ("stop",), ("withdraw",)])


# ---------------------------------------------------------------- the exchange's answers (9b, 10, 15b)
try:
    from polymarket import RequestRejectedError
    from polymarket.models.clob.order_response import RejectedOrder
    from test_exchange import accepted, live, specs
except (ImportError, unittest.SkipTest):  # the SDK is in the image; a light checkout without it skips these
    RequestRejectedError = None


@unittest.skipIf(RequestRejectedError is None, "polymarket-client is not installed")
class ExchangeTest(unittest.IsolatedAsyncioTestCase):
    async def test_9_only_a_400_that_says_so_is_no_such_order(self):
        x, c = live()
        for error, none in [(RequestRejectedError("Not Found", status=404), True),
                            (RequestRejectedError("order 0xab not found", status=400), True),
                            (RequestRejectedError("Invalid order id", status=400), True),
                            (RequestRejectedError("Invalid api key", status=400), False),
                            (RequestRejectedError("bad request", status=400), False)]:
            async def get_order(order_id, error=error):
                raise error
            c.get_order = get_order
            if none:
                self.assertIsNone(await x.order("0x" + "ab" * 32), str(error))
            else:
                with self.assertRaises(RequestRejectedError):     # no answer: no conclusion (was: no such order)
                    await x.order("0x" + "ab" * 32)

    async def test_10_one_order_timed_out_backs_off(self):
        x, c = live()
        c.answers = [[accepted("0x" + "01" * 32), RejectedOrder(code="unknown", message="order timed out")]]
        out = await x.place(specs(2))
        self.assertEqual([(r.status, r.code) for r in out], [("open", ""), ("not_sent", "timed_out")])   # was rejected
        self.assertEqual(out[1].wait, 5.0)
        self.assertTrue(out[1].hash)                      # cancelled by its hash all the same, should it rest
        c.answers = [[RejectedOrder(code="unknown", message="order timed out")]]
        out = await x.place(specs(1))
        self.assertEqual(out[0].wait, 10.0)               # doubling: the 200 it came in reset nothing
        c.answers = [[accepted("0x" + "02" * 32)]]
        await x.place(specs(1))
        self.assertEqual(x._timeouts, 0)

    async def test_10_nothing_taken_by_the_sender_goes_after_a_stop(self):
        x, c = live()
        gate = asyncio.Event()
        real_take = x.orders.take

        async def take(n):
            await gate.wait()                             # the bucket makes it wait
            await real_take(n)
        x.orders.take = take
        c.answers = [[accepted("0x" + "01" * 32)]]
        task = asyncio.create_task(x.place(specs(1)))
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertEqual(x._outbox, [])                   # the sender took it already
        x.drop_unsent("已暂停")                            # a pause: the queue is empty, what was taken waits
        gate.set()
        (r,) = await task
        self.assertEqual((r.status, r.code, c.posted), ("not_sent", "stopped", []))   # was: sent after the pause

    async def test_10_orders_signed_during_a_stop_are_not_sent(self):
        x, c = live()
        real = c.create_limit_order

        async def sign(**kw):
            x.drop_unsent("已暂停")                        # the pause comes while signing
            return await real(**kw)
        c.create_limit_order = sign
        signed = []
        out = await x.place(specs(2), on_signed=signed.append)
        self.assertEqual({(r.status, r.code) for r in out}, {("not_sent", "stopped")})
        self.assertEqual((c.posted, signed), ([], []))
        c.create_limit_order = real
        x.stop_sending()                                   # the exit: nothing at all from then on
        out = await x.place(specs(2))
        self.assertEqual(({r.status for r in out}, c.posted), ({"not_sent"}, []))


# ---------------------------------------------------------------- the archive read (the review's speed)
class ArchiveTest(unittest.TestCase):
    def test_batches_go_on_from_the_last_row_in_both_directions(self):
        led = Ledger(":memory:")
        rows = [{"key": f"k{i:03d}", "start": 1000 + (i // 3) * 300, "slug": "s"} for i in range(30)]   # three a start
        with led.lock, led.conn:
            led.conn.executemany("INSERT INTO archive (key, start, data) VALUES (?, ?, ?)",
                                 [(r["key"], r["start"], json.dumps(r)) for r in rows])
        got = [r["key"] for r in led.archived_between(1000, 1000 + 8 * 300, batch=4)]
        self.assertEqual(got, [r["key"] for r in rows if r["start"] < 1000 + 8 * 300])
        got = [r["key"] for r in led.archived_between(float("-inf"), float("inf"), newest_first=True, batch=4)]
        self.assertEqual(got, [r["key"] for r in sorted(rows, key=lambda r: (r["start"], r["key"]), reverse=True)])

    def test_each_batch_seeks_to_where_the_last_one_ended(self):
        """The review reads the archive a batch at a time: each batch used to scan from the start of the range again
        (1.15 s for 300 000 records; 0.13 s now). Counted in SQLite's own steps: in batches about what one read costs."""
        led = Ledger(":memory:")
        rows = [(f"k{i:05d}", 1000 + (i // 2) * 300, json.dumps({"key": f"k{i:05d}"})) for i in range(6000)]
        with led.lock, led.conn:
            led.conn.executemany("INSERT INTO archive (key, start, data) VALUES (?, ?, ?)", rows)

        def steps(**kw):
            n = [0]

            def step():
                n[0] += 1
                return 0
            led.conn.set_progress_handler(step, 100)
            try:
                self.assertEqual(len(list(led.archived_between(float("-inf"), float("inf"), **kw))), len(rows))
            finally:
                led.conn.set_progress_handler(None, 100)
            return n[0]
        whole = steps(batch=100_000)
        for newest_first in (False, True):
            self.assertLess(steps(batch=100, newest_first=newest_first), 3 * whole)   # was about 30 times


# ---------------------------------------------------------------- Telegram (12b)
class TelegramTest(unittest.IsolatedAsyncioTestCase):
    def tg(self):
        tg = Telegram.__new__(Telegram)
        tg.token, tg.chat_id, tg.admins, tg.offset = "1:x", "5", {"5"}, 0
        tg.tapping = set()
        tg.posts = []

        async def post(method, **kw):
            tg.posts.append((method, kw))
            return []
        tg._post = post
        tg.allowed = lambda chat, user: True
        tg.chat = lambda: "5"
        tg.sent = []
        tg.send = lambda text, markup=None: tg.sent.append(text)
        tg.send_file = lambda name, data: None
        tg.keyboard = lambda: None
        return tg

    async def test_12_a_slow_tap_is_answered_first_and_its_result_follows(self):
        tg = self.tg()

        async def handle(cmd, args):
            await asyncio.sleep(0.2)
            return Reply("已撤")
        with mock.patch("preopen.telegram.CALLBACK_WAIT_S", 0.05):
            await tg.on_callback({"id": "c", "data": "pause!", "from": {"id": 5}, "message": {"message_id": 9, "chat": {"id": 5}}},
                                 handle)
        self.assertEqual([(m, kw.get("text")) for m, kw in tg.posts],
                         [("answerCallbackQuery", "处理中…"), ("editMessageText", "已撤")])

    async def test_12_a_slow_command_holds_no_other_back(self):
        tg = self.tg()
        done = []
        slow_started = asyncio.Event()

        async def handle(cmd, args):
            if cmd == "/export":
                slow_started.set()
                await asyncio.sleep(0.3)
            done.append(cmd)
            return Reply("ok")
        batches = [[{"update_id": 1, "message": {"text": "/export", "chat": {"id": 5}, "from": {"id": 5}}},
                    {"update_id": 2, "message": {"text": "/pause", "chat": {"id": 5}, "from": {"id": 5}}}]]

        async def post(method, **kw):
            if method == "getUpdates":
                if batches:
                    return batches.pop(0)
                await asyncio.sleep(10)
            return []
        tg._post = post
        tg.on_message = lambda msg, h: h(msg["text"], [])
        task = asyncio.create_task(tg.commands(handle))
        await asyncio.wait_for(slow_started.wait(), 1)
        for _ in range(20):
            if "/pause" in done:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(done, ["/pause"])                 # was: after the export
        task.cancel()


class DeployTest(unittest.TestCase):
    def test_12_railway_waits_out_the_exit(self):
        """The exit: the placements in flight (PLACING_DRAIN_S), then the withdrawal (30 s): Railway's 30 s killed it."""
        path = Path(main.__file__).parent / "railway.json"
        if not path.is_file():   # the image holds main.py, preopen and tests alone (Dockerfile): the checkout checks it
            self.skipTest("railway.json is not in the image")   # (12-09: read in the image, it failed the build)
        deploy = json.loads(path.read_text(encoding="utf-8"))["deploy"]
        self.assertGreaterEqual(float(deploy["drainingSeconds"]), eng.PLACING_DRAIN_S + 30 + 5)


if __name__ == "__main__":
    unittest.main()

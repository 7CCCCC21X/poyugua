"""12-08 security re-review of c496537 (three read-only reviews: the orders, the web and Telegram, the settings and the
start): each finding that held, with its case. Each case fails on c496537."""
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


def no_record_of(x, oid):
    """The CLOB has no record of this order any more (its trades are still read)."""
    real = x.order

    async def order(order_id):
        return None if order_id == oid else await real(order_id)
    x.order = order


# ---------------------------------------------------------------- the orders
class FinalReadTest(unittest.IsolatedAsyncioTestCase):
    async def test_eaten_whole_with_no_record_and_the_trades_behind_keeps_the_pair(self):
        """12-07 withdrew a window whose order left the book with no record and fewer fills than its size by the
        trades. An order eaten whole whose trades were not listed yet was taken for one cancelled: its pair closed,
        what it bought left alone."""
        e, clock, pub, x = make_engine()
        m = pub.list_window("btc", T0 + 1800)
        await tick(e)
        (q,) = quotes(e, m["slug"])
        up, down = q["orders"]["up"]["id"], q["orders"]["down"]["id"]
        x.fill(up, D("10"))                                       # eaten whole: off the book
        no_record_of(x, up)
        real = x.fills
        listed_at = clock.t + 20                                  # the trades list it 20 s later

        async def fills(cid):
            return {} if clock.t < listed_at else await real(cid)
        x.fills = fills
        await tick(e, 6)
        await tick(e, eng.FINAL_DELAY_S + 1)
        await tick(e, 1)
        self.assertEqual(e.ledger.rows[q["key"]]["phase"], "active")   # was: closed, its down side cancelled
        self.assertIn(down, x.book)
        await tick(e, eng.SHORT_READ_S)
        q = e.ledger.rows[q["key"]]
        self.assertEqual((q["phase"], q["orders"]["up"]["state"], q["orders"]["up"]["filled"]), ("active", "final", "10"))
        self.assertIn(down, x.book)

    async def test_a_fill_a_snapshot_saw_counts_when_the_trades_list_nothing(self):
        e, clock, pub, x = make_engine()
        m = pub.list_window("btc", T0 + 1800)
        await tick(e)
        (q,) = quotes(e, m["slug"])
        up, down = q["orders"]["up"]["id"], q["orders"]["down"]["id"]
        x.fill(up, D("9.95"))
        await tick(e, 6)                                          # a snapshot saw 9.95 bought
        self.assertEqual(e.ledger.rows[q["key"]]["orders"]["up"]["filled"], "9.95")
        x.fill(up, D("0.05"))                                     # eaten whole
        no_record_of(x, up)

        async def nothing(cid):
            return {}
        x.fills = nothing
        await tick(e, 11)
        await tick(e, eng.FINAL_DELAY_S + 1)
        await tick(e, 1)
        q = e.ledger.rows[q["key"]]
        self.assertEqual((q["phase"], q["orders"]["up"]["state"]), ("active", "final"))   # was: closed on "0 bought"
        self.assertIn(down, x.book)


class Refused(Exception):
    """A GET answered in words of its own (a 400 that is not "no such order"): no answer, no conclusion."""


class OrderReadsTest(unittest.IsolatedAsyncioTestCase):
    async def test_an_unknown_order_whose_lookup_keeps_failing_is_judged_by_its_trades_past_its_expiry(self):
        e, clock, pub, x = make_engine()
        e.id_is_hash = True
        start = T0 + 1800
        pub.list_window("btc", start)
        await tick(e)
        (q,) = quotes(e, mk.slug_of("btc", start))
        o = q["orders"]["up"]
        x.book.pop(o["id"])
        e.by_id.pop(o["id"])
        h = "0x" + "ee" * 32
        o.update(state="unknown", id="", hash=h, sent=clock.t)
        e.save(q)
        real = x.order

        async def order(oid):
            if oid == h:
                raise Refused("Request to https://clob/data/order/… failed with status 400")
            return await real(oid)
        x.order = order
        for _ in range(60):
            await tick(e, 60)
        q = e.ledger.rows[q["key"]]
        self.assertGreater(clock.t, float(q["expiration"]) + eng.EXPIRED_MARGIN_S)
        self.assertNotIn(q["orders"]["up"]["state"], eng.UNSURE)   # was: unknown for ever
        self.assertTrue(q["orders"]["up"].get("by_trades"))
        self.assertEqual(e.may_rest(), 0)

    async def test_an_order_whose_final_record_cannot_be_read_ends_by_its_trades(self):
        e, clock, pub, x = make_engine()
        m = pub.list_window("btc", T0 + 1800)
        await tick(e)
        (q,) = quotes(e, m["slug"])
        up = q["orders"]["up"]["id"]
        x.fill(up, D("4"))
        x.cancel_elsewhere([up])
        real = x.order

        async def order(oid):
            if oid == up:
                raise Refused("400 Bad Request: invalid signature for this request")
            return await real(oid)
        x.order = order
        for _ in range(60):
            await tick(e, 60)
        q = e.ledger.rows[q["key"]]
        self.assertEqual(q["orders"]["up"]["state"], "final")      # was: read for ever, never closed nor settled
        self.assertEqual(q["orders"]["up"]["filled"], "4")
        self.assertIn("最终记录一直读不到", q["orders"]["up"]["note"])
        self.assertEqual(q["phase"], "closed")
        pub.results[m["slug"]] = {**m, "closed": True, "outcomePrices": '["1", "0"]'}
        await tick(e, eng.RESULT_RETRY_S)
        self.assertEqual(e.ledger.rows[q["key"]]["phase"], "settled")
        self.assertEqual(e.exposure(), 0)

    async def test_an_order_past_its_expiry_is_not_counted_as_resting(self):
        e, clock, pub, x = make_engine()
        pub.list_window("btc", T0 + 1800)
        await tick(e)
        (q,) = quotes(e)
        q["orders"]["up"].update(state="unknown", id="", hash="")
        e.save(q)
        self.assertEqual(e.may_rest(), 2)
        clock.advance(float(q["expiration"]) + eng.EXPIRED_MARGIN_S - clock.t)
        self.assertEqual(e.may_rest(), 0)                           # was: 1 for ever, every switch to paper refused
        self.assertEqual(e.withdraw_waits(clock.t), 0)


class StraysTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_stray_left_out_of_an_answered_cancel_is_done(self):
        e, clock, pub, x = make_engine()
        e.strays = {"0xstray"}
        calls = []

        async def cancel(ids):
            calls.append(list(ids))
            return Cancelled()                                      # answered: neither cancelled nor refused
        x.cancel = cancel
        await e.cancel_pass()
        self.assertEqual((calls, e.strays, e.may_rest()), ([["0xstray"]], set(), 0))   # was: asked for ever

    async def test_a_stray_unanswered_is_asked_again_until_its_expiry(self):
        e, clock, pub, x = make_engine()
        e.strays, e.stray_until = {"0xstray"}, {"0xstray": clock.t + 30}
        x.cancel = lambda ids: asyncio.sleep(0, Cancelled(unanswered=set(ids)))
        await e.cancel_pass()
        self.assertEqual((e.strays, e.may_rest()), ({"0xstray"}, 1))
        clock.advance(31)
        self.assertEqual(e.may_rest(), 0)                           # past its signed expiry it rests nowhere
        await e.cancel_pass()
        self.assertEqual((e.strays, e.stray_until), (set(), {}))

    async def test_a_late_answer_keeps_its_orders_expiry(self):
        e, clock, pub, x = make_engine()
        pub.list_window("btc", T0 + 1800)
        await tick(e)
        (q,) = quotes(e)
        q["orders"]["up"]["state"] = "not_found"                    # judged meanwhile
        e.apply_placed(q, "up", Placed("x/up", "open", order_id="0xlate", hash="0xlate"), clock.t)
        self.assertEqual(e.stray_until, {"0xlate": float(q["expiration"]) + eng.EXPIRED_MARGIN_S})

    async def test_a_stray_is_counted_while_its_cancel_is_in_flight(self):
        e, clock, pub, x = make_engine()
        e.strays = {"0xstray"}
        gate = asyncio.Event()

        async def slow(ids):
            await gate.wait()
            return Cancelled(not_canceled={i: "Trading is paused" for i in ids})
        x.cancel = slow
        first = asyncio.create_task(e.cancel_pass())
        for _ in range(5):
            await asyncio.sleep(0)
        self.assertEqual(e.may_rest(), 1)                           # was: 0, a switch to paper went ahead
        self.assertEqual(e.withdraw_waits(clock.t), 1)
        gate.set()
        await first
        self.assertEqual(e.strays, {"0xstray"})

    async def test_the_exit_stopping_a_stray_cancel_keeps_it(self):
        e, clock, pub, x = make_engine()
        e.strays = {"0xstray"}
        gate = asyncio.Event()

        async def slow(ids):
            await gate.wait()
            return Cancelled(canceled=set(ids))
        x.cancel = slow
        task = asyncio.create_task(e.cancel_pass())
        for _ in range(5):
            await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(e.strays, {"0xstray"})                     # was: dropped for good

    async def test_the_emergency_counts_strays_and_ghosts_as_left(self):
        e, clock, pub, x = make_engine()
        e.strays = {"0xstray"}
        x.cancel = lambda ids: asyncio.sleep(0, Cancelled(not_canceled={i: "Trading is paused" for i in ids}))
        text = await e.emergency()
        self.assertIn("还有 1 张在撤/核对中", text)                 # was: "本程序的挂单都已撤掉"


class GhostsTest(unittest.IsolatedAsyncioTestCase):
    async def test_two_passes_reading_one_ghost_do_not_fail(self):
        e, clock, pub, x = make_engine()
        start = int(clock.t) + 2
        e.ghosts = {"0xg": {"start": start, "slug": mk.slug_of("btc", T0 + 1800), "side": "up", "answered": "canceled"}}
        gate = asyncio.Event()

        async def order(h):
            await gate.wait()
            return Row(h, "1", "0xc", "BUY", D("0.49"), D("10"), D("3"), "CANCELED")
        x.order = order
        first = asyncio.create_task(e.ghost_pass(clock.t))
        await asyncio.sleep(0)
        await e.ghost_pass(clock.t + 3)                             # the other pass: its start passed, dropped
        gate.set()
        await first                                                 # was: KeyError out of the cancel pass
        self.assertEqual(e.ghosts, {})

    async def test_a_window_refused_on_its_own_ghosts_its_side_not_sent(self):
        e, clock, pub, x = make_engine()
        m = pub.list_window("btc", T0 + 1800)
        await e.account_once()
        await e.discover()
        slug = m["slug"]
        e.refused_at[slug] = clock.t - 10                           # refused before in words not recognised...
        e.accepted_at = clock.t - 5                                 # ...other windows' orders accepted since
        real = x.place

        async def place(specs, on_signed=None):
            for spec in specs:
                x.reject[spec.ref] = ("rejected", "unknown") if spec.ref.endswith("/up") else ("not_sent", "timed_out")
            return await real(specs, on_signed)
        x.place = place
        await drain(e)
        (q,) = quotes(e, slug)
        self.assertIn("交易所只拒这一场", q["reason"])
        self.assertIn(q["orders"]["down"]["hash"], e.ghosts)        # was: closed first, never cancelled by its hash

    async def test_an_order_never_sent_is_not_ghosted(self):
        e, clock, pub, x = make_engine()
        m = pub.list_window("btc", T0 + 1800)
        await e.account_once()
        await e.discover()
        real = x.place

        def unsent(r):
            p = Placed(r.ref, "not_sent", code="stopped", message="前一批被拒，没发", hash=r.hash, salt=r.salt, wait=5.0)
            p.sent = False                                          # not one byte of it went out (set so on c496537 too)
            return p

        async def kept_back(specs, on_signed=None):
            out = await real(specs, on_signed)
            for spec in specs:
                x.book.pop(next(r.order_id for r in out if r.ref == spec.ref), None)
            return [unsent(r) for r in out]
        x.place = kept_back
        await drain(e)
        self.assertEqual(e.ghosts, {})                              # was: both cancelled by hash until the start


try:
    from polymarket import RequestRejectedError
    from polymarket.models.clob.order_response import RejectedOrder
    from test_exchange import FakeClient, accepted, live, specs
except (ImportError, unittest.SkipTest):  # the SDK is in the image; a light checkout without it skips these
    RequestRejectedError = None


@unittest.skipIf(RequestRejectedError is None, "polymarket-client is not installed")
class SenderTest(unittest.IsolatedAsyncioTestCase):
    async def test_one_order_timed_out_holds_its_window_alone(self):
        """A per-order "order timed out" answered every window waiting behind it not sent (ghosted by hash) and held the
        whole account for the backoff."""
        from preopen.exchange import OrderSpec
        x, c = live()
        gate = asyncio.Event()
        real = FakeClient.post_orders

        async def post(orders):
            if not c.posted:
                c.posted.append(list(orders))
                await gate.wait()
                return [accepted("0x" + "01" * 32), RejectedOrder(code="unknown", message="order timed out")]
            return await real(c, orders)
        c.post_orders = post
        c.answers = [[accepted("0x" + "03" * 32), accepted("0x" + "04" * 32)]]
        a = asyncio.create_task(x.place(specs(2)))                 # window A: its POST in flight
        for _ in range(10):
            await asyncio.sleep(0)
        b = asyncio.create_task(x.place([OrderSpec(ref=f"B/{s}", asset=str(10**71 + i), price=D("0.49"), size=D("10"),
                                                   expiration=1794624330) for i, s in enumerate(("up", "down"))]))
        for _ in range(10):
            await asyncio.sleep(0)
        gate.set()
        ra, rb = await a, await b
        self.assertEqual([(r.status, r.code, r.alone) for r in ra], [("open", "", False), ("not_sent", "timed_out", True)])
        self.assertEqual(ra[1].wait, 5.0)                          # its own window waits the backoff out
        self.assertEqual([r.status for r in rb], ["open", "open"])  # was: not sent, "前一批被拒，没发"
        self.assertEqual(len(c.posted), 2)

    async def test_a_whole_request_timed_out_still_holds_what_waits(self):
        x, c = live()
        c.answers = [RequestRejectedError("order timed out", status=500)]
        out = await x.place(specs(2))
        self.assertEqual({(r.status, r.code, r.alone, r.wait) for r in out}, {("not_sent", "timed_out", False, 5.0)})

    async def test_orders_never_sent_say_so(self):
        x, c = live()
        gate = asyncio.Event()
        real = x.orders.take

        async def take(n):
            await gate.wait()
            await real(n)
        x.orders.take = take
        c.answers = [[accepted("0x" + "01" * 32)]]
        first = asyncio.create_task(x.place(specs(1)))             # taken by the sender, waiting on the bucket
        for _ in range(20):
            await asyncio.sleep(0)
        second = asyncio.create_task(x.place(specs(1)))            # queued behind it
        for _ in range(20):
            await asyncio.sleep(0)
        x.drop_unsent("已暂停")
        gate.set()
        (r1,), (r2,) = await first, await second
        self.assertEqual((r1.status, r1.sent, bool(r1.hash)), ("not_sent", False, True))
        self.assertEqual((r2.status, r2.sent, bool(r2.hash)), ("not_sent", False, True))
        self.assertEqual(c.posted, [])


class EngineHoldTest(unittest.IsolatedAsyncioTestCase):
    async def test_one_windows_timed_out_order_holds_no_other_window(self):
        e, clock, pub, x = make_engine()
        m = pub.list_window("btc", T0 + 1800)
        pub.list_window("eth", T0 + 1800)
        await e.account_once()
        await e.discover()
        real = x.place

        async def place(specs, on_signed=None):
            out = await real(specs, on_signed)
            if specs[0].ref.startswith(m["slug"]):
                out = [Placed(r.ref, "not_sent", code="timed_out", message="order timed out", hash=r.hash, salt=r.salt,
                              wait=5.0, alone=True) if r.ref.endswith("/down") else r for r in out]
                for r in out:
                    if r.ref.endswith("/down"):
                        x.book.pop(r.hash, None)
            return out
        x.place = place
        await drain(e)
        self.assertEqual(e.cooldown_until, 0.0)                    # was: every market held for the backoff
        eth = [q for q in quotes(e) if q["coin"] == "eth"]
        self.assertTrue(eth and all(o["state"] == "open" for q in eth for o in q["orders"].values()))
        (btc,) = quotes(e, m["slug"])
        self.assertIn(btc["orders"]["down"]["hash"], e.ghosts)     # it was sent: cancelled by its hash all the same
        self.assertIn(m["slug"], e.timers)                         # its window waits the backoff out


# ---------------------------------------------------------------- the settings and the start
def live_record(start: int, states=("open", "open")) -> dict:
    return {"key": f"btc-updown-5m-{start}#0@0", "slug": f"btc-updown-5m-{start}", "coin": "btc", "start": start,
            "level": 0, "attempt": 0, "phase": "active", "price": "0.49", "shares": "10", "expiration": start - 30 + 60,
            "orders": {"up": {"state": states[0], "id": "0xaaa"}, "down": {"state": states[1], "id": "0xbbb"}}}


class StartTest(unittest.TestCase):
    def run_main(self, d, env=None, argv=(), write=None):
        db = str(Path(d) / "preopen.sqlite3")
        path = config.control_path(db)
        if write:
            write(path)
        seen = {}

        async def fake_run(settings, env, kept, dropped, hold="", aside=None, why=""):
            seen.update(settings=settings, kept=kept, dropped=dropped, hold=hold, aside=aside, why=why)
            return False
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("PREOPEN_", "POLY_", "LIVE", "WEB_", "TELEGRAM_"))}
        with mock.patch.object(main, "run", fake_run), mock.patch.object(main, "setup_logging", lambda *a: None), \
                mock.patch.dict(os.environ, {**clean, "PREOPEN_DB": db, "PREOPEN_MARKETS": "btc", **(env or {})}, clear=True), \
                mock.patch("builtins.print"), mock.patch.object(main.time, "sleep", lambda s: None):
            code = main.main(list(argv))
        return code, path, seen

    def test_live_orders_left_are_not_left_unwatched_by_a_paper_start(self):
        """The page had switched to live (LIVE=on saved, the variable off); the file then could not be read: the bot
        came back as paper on the paper ledger, the live ledger's resting orders never looked at again."""
        with tempfile.TemporaryDirectory() as d:
            db = str(Path(d) / "preopen.sqlite3")
            live = Ledger(db)
            live.save(live_record(int(time.time()) + 3 * 3600))
            live.close()
            bad = lambda p: p.write_text('{"env": {"LIVE": "on", "PREOPEN_MAX_EXPOSURE_USD": "50",}}', encoding="utf-8")
            code, path, seen = self.run_main(d, {"POLY_PRIVATE_KEY": KEY}, write=bad)
            self.assertEqual(code, 0)
            self.assertTrue(seen["settings"].live)                     # was: paper, the live orders unwatched
            self.assertEqual(seen["why"], "实盘账本里还有挂单")
            self.assertIn("实盘账本里还有 2 张真实挂单", seen["hold"])
            self.assertIn("设置文件坏了", seen["hold"])
            self.assertNotIn("LIVE", seen["kept"])                     # the mode saved is not changed
            code, path, seen = self.run_main(d, write=lambda p: None)  # no key: paper, said loudly
            self.assertFalse(seen["settings"].live)
            self.assertIn("没有私钥撤不了", seen["hold"])

    def test_live_orders_past_their_expiry_or_ended_do_not_hold(self):
        with tempfile.TemporaryDirectory() as d:
            db = str(Path(d) / "preopen.sqlite3")
            live = Ledger(db)
            live.save(live_record(int(time.time()) - 3600))            # expired
            live.save({**live_record(int(time.time()) + 3600, ("final", "not_found")), "key": "x#0@0"})
            live.close()
            code, path, seen = self.run_main(d)
            self.assertEqual((seen["settings"].live, seen["hold"]), (False, ""))

    def test_a_saved_value_that_cannot_be_used_holds_and_is_kept(self):
        with tempfile.TemporaryDirectory() as d:
            raw = json.dumps({"env": {"LIVE": "on", "PREOPEN_MAX_DAILY_LOSS_USD": "20"}})
            code, path, seen = self.run_main(d, write=lambda p: p.write_text(raw, encoding="utf-8"))   # LIVE=on, no key
            self.assertEqual(seen["kept"], {"PREOPEN_MAX_DAILY_LOSS_USD": "20"})
            self.assertIn("LIVE=on", seen["hold"])                     # was: no hold, trading on
            self.assertEqual(seen["why"], "网页保存的设置有用不了的")
            self.assertEqual(path.read_text(encoding="utf-8"), raw)    # was: rewritten without LIVE, for good

    def test_the_lock_is_one_for_both_modes(self):
        with tempfile.TemporaryDirectory() as d:
            db = str(Path(d) / "preopen.sqlite3")
            config.save_overrides(config.control_path(db), {"LIVE": "on", "PREOPEN_SHARES": "20"})
            held = main.acquire_lock(db)                               # a live process runs on it
            try:
                code, path, seen = self.run_main(d)                    # a second one, paper (no key)
            finally:
                held.close()
            self.assertEqual((code, seen), (3, {}))                    # was: started on its own lock, rewrote the file
            self.assertEqual(config.load_overrides(path), {"LIVE": "on", "PREOPEN_SHARES": "20"})

    def test_status_makes_no_ledger(self):
        with tempfile.TemporaryDirectory() as d:
            code, path, seen = self.run_main(d, argv=["status"])
            self.assertEqual((code, sorted(os.listdir(d))), (0, []))   # was: the folder, the file and its WAL made

    def test_an_exception_out_of_the_start_is_logged_not_raised(self):
        with tempfile.TemporaryDirectory() as d:
            async def boom(*a, **kw):
                raise RuntimeError(f"signed with {KEY}")
            db = str(Path(d) / "preopen.sqlite3")
            with mock.patch.object(main, "run", boom), mock.patch.object(main, "setup_logging", lambda *a: None), \
                    mock.patch.dict(os.environ, {"PREOPEN_DB": db, "PREOPEN_MARKETS": "btc"}), \
                    self.assertLogs("preopen", "ERROR") as logs:
                self.assertEqual(main.main([]), 1)                     # was: raised, printed by the interpreter
            self.assertIn("预挂机器人异常退出", logs.output[0])


class SettingsFileTest(unittest.TestCase):
    def test_only_the_shape_written_here_is_read(self):
        bad = ['{"env": null}', '{"env": []}', '{"env": 0}', '{"env": ""}', '{}', '{"Env": {"LIVE": "on"}}', '[]',
               '{"env": {"LIVE": true}}', '{"env": {"PREOPEN_MAX_EXPOSURE_USD": null}}', '{"env": {"PREOPEN_SHARES": NaN}}',
               '{"env": {"PREOPEN_SHARES": 20}}', '{"env": {"x": ' + "[" * 100000 + "]" * 100000 + "}}"]
        for text in bad:
            with tempfile.TemporaryDirectory() as d:
                path = Path(d) / "c.json"
                path.write_text(text, encoding="utf-8")
                with self.assertRaises(config.OverridesUnreadable, msg=text[:40]):   # was: read as {} or raised
                    config.load_overrides(path)                                      # past the hold (RecursionError)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.json"
            path.write_text(json.dumps({"env": {"PREOPEN_SHARES": "20", "POLY_PRIVATE_KEY": "0xevil"}}), encoding="utf-8")
            self.assertEqual(config.load_overrides(path), {"PREOPEN_SHARES": "20"})   # never a key from the file
            path.write_bytes(b" " * (config.CONTROL_MAX_BYTES + 1))
            with self.assertRaises(config.OverridesUnreadable):
                config.load_overrides(path)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "no FIFOs here")
    def test_a_fifo_in_its_place_does_not_block_the_start(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.json"
            os.mkfifo(path)
            with self.assertRaises(config.OverridesUnreadable):        # was: blocked for good
                config.load_overrides(path)

    def test_one_markets_clash_sets_aside_its_own_values_only(self):
        saved = {"PREOPEN_MARKETS": "btc,eth", "PREOPEN_CANCEL_SECONDS": "240",
                 "PREOPEN_MARKET_SETTINGS": json.dumps({"btc": {"PREOPEN_ENTRY_SECONDS": "290"},
                                                         "eth": {"PREOPEN_SHARES": "20"}})}
        s, kept, notes = config.effective(dict(ENV), saved)
        self.assertEqual(s.cancel_s, 240)                              # was: the global cancel time dropped
        self.assertEqual(json.loads(kept["PREOPEN_MARKET_SETTINGS"]), {"eth": {"PREOPEN_SHARES": "20"}})
        self.assertEqual(s.for_market("eth").first.shares, D("20"))
        self.assertEqual(len(notes), 1)
        self.assertIn("BTC 单独设置", notes[0])

    def test_a_markets_empty_value_follows_the_global_one_however_written(self):
        own = config.parse_market_settings(json.dumps({"btc": {"PREOPEN_CANCEL_SECONDS": "", "PREOPEN_PRICE_CENTS": "",
                                                               "PREOPEN_LEVELS": ""}, "eth": {"PREOPEN_WEEKEND": ""}}))
        self.assertEqual(own, {"btc": {"PREOPEN_LEVELS": ""}})          # was: "" kept, the built-in default used
        s = config.from_env({**ENV, "PREOPEN_CANCEL_SECONDS": "240", "PREOPEN_ENTRY_SECONDS": "400",
                             "PREOPEN_MARKET_SETTINGS": json.dumps({"btc": {"PREOPEN_CANCEL_SECONDS": ""}})})
        self.assertEqual(s.for_market("btc").cancel_s, 240)

    def test_a_number_of_any_size_is_refused_at_once(self):
        for raw in ("1e999999999", "-1e999999999", "1e-999999999"):
            started = time.monotonic()
            with self.assertRaises(config.ConfigError):
                config.parse_decimal("PREOPEN_SHARES", raw, D("10"), D("0"), D("1000"))
            self.assertLess(time.monotonic() - started, 1)


class RunTest(unittest.IsolatedAsyncioTestCase):
    async def run_with(self, s, **kw):
        seen = {}

        async def engine_run(engine):
            seen.update(paused=engine.paused, why=engine.pause_note.get("why"), notes=list(engine.notes))
        with mock.patch.object(main.Engine, "run", engine_run), \
                mock.patch.object(main.Engine, "notify", lambda self, text, key="": self.notes.append(text), create=True), \
                mock.patch.object(main.Engine, "notes", [], create=True):
            await main.run(s, dict(ENV), {}, [], **kw)
        return seen

    async def test_the_hold_is_kept_in_both_ledgers(self):
        with tempfile.TemporaryDirectory() as d:
            db = str(Path(d) / "preopen.sqlite3")
            Ledger(db).close()                                         # the live mode's, from before
            s = config.from_env({**ENV, "PREOPEN_DB": db})             # this start: paper
            seen = await self.run_with(s, hold="网页保存的设置文件坏了（读不了）")
            self.assertTrue(seen["paused"])
            live = Ledger(db)
            self.assertEqual(live.get("paused"), "1")                  # was: unpaused, the page's LIVE switch traded
            self.assertEqual(json.loads(live.get("pause_note"))["why"], main.HOLD_WHY)
            live.close()

    async def test_the_damaged_file_is_set_aside_once_the_pause_is_written(self):
        with tempfile.TemporaryDirectory() as d:
            db = str(Path(d) / "preopen.sqlite3")
            path = config.control_path(db)
            path.write_text("{", encoding="utf-8")
            s = config.from_env({**ENV, "PREOPEN_DB": db})
            seen = await self.run_with(s, hold="网页保存的设置文件坏了", aside=path)
            self.assertFalse(path.exists())
            self.assertTrue(any(".bad" in n for n in seen["notes"]))
            path.write_text("{", encoding="utf-8")
            real = Ledger.put

            def full(self, k, v):
                if k == "paused":
                    raise sqlite3.OperationalError("database or disk is full")
                return real(self, k, v)
            with mock.patch.object(Ledger, "put", full):
                await self.run_with(s, hold="网页保存的设置文件坏了", aside=path)
            self.assertTrue(path.exists())                             # the pause not written: the file stays


class WebSecretTest(unittest.TestCase):
    def test_one_secret_for_both_modes_kept_beside_the_ledger(self):
        with tempfile.TemporaryDirectory() as d:
            db = str(Path(d) / "preopen.sqlite3")
            old = Ledger(db)
            old.put("web_session_secret", "ab" * 32)                   # 12-07 kept it in the ledger
            self.assertEqual(main.web_secret(db, old), bytes.fromhex("ab" * 32))   # taken over: still signed in
            old.close()
            paper = Ledger(config.from_env({**ENV, "PREOPEN_DB": db}).ledger_path)
            self.assertEqual(main.web_secret(db, paper), bytes.fromhex("ab" * 32))   # was: the paper ledger's own
            paper.close()
            self.assertEqual(oct(main.web_secret_path(db).stat().st_mode & 0o777), "0o600")

    def test_a_damaged_row_or_a_full_disk_does_not_stop_the_start(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(str(Path(d) / "l.sqlite3"))
            with ledger.lock, ledger.conn:
                ledger.conn.execute("INSERT INTO kv(k, v) VALUES (?, ?)", ("web_session_secret", b"\x01" * 32))
            with mock.patch.object(main.os, "open", side_effect=OSError(28, "No space left on device")):
                secret = main.web_secret(str(Path(d) / "preopen.sqlite3"), ledger)   # was: TypeError, the start ended
            self.assertEqual(len(secret), 32)
            ledger.close()


class RedactTest(unittest.IsolatedAsyncioTestCase):
    async def test_telegram_never_sends_a_secret(self):
        from preopen import redact
        redact.register(KEY)
        tg = Telegram("123:abc", "42", admins="42")
        tg.send(f"❌ 预挂机器人异常退出：signer={KEY.upper()}")
        text = tg.outbox.get_nowait()[0]
        self.assertNotIn("11" * 32, text.lower())                      # was: sent as it was, in any case
        self.assertIn("***", text)
        await tg.close()

    def test_the_log_lines_blot_out_a_key_in_upper_case(self):
        s = config.from_env({**ENV, "POLY_PRIVATE_KEY": "0x" + "ab" * 32})
        f = main.Redacting("%(message)s", main.secrets_of(s))
        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "key %s", (("AB" * 32),), None)
        self.assertEqual(f.format(record), "key ***")                  # was: shown

    def test_the_pages_problems_are_blotted_out(self):
        from preopen import redact
        redact.register(KEY)
        e, *_ = make_engine()
        e.problem(f"读单失败：{KEY}")
        self.assertNotIn(KEY[2:], e.errors[-1][1])



# ---------------------------------------------------------------- the web console
WEB_KEY = "correct-horse-battery-staple"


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


class WebTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_guess_spread_over_many_addresses_does_not_lock_the_right_key_out(self):
        """200 wrong keys from 10 addresses, 20 each: c496537 then refused every login and Bearer, the operator's
        right key from a new address too, for 10 minutes and as long as one more came every 3 s."""
        s = web.WebServer(0, WebApp(), web_key=WEB_KEY, session_secret=b"k" * 32)
        await asyncio.gather(*(s.respond("POST", "/api/login", {"x-forwarded-for": f"203.0.113.{i}", "content-type": "application/json"}, b'{"key":"guess"}')
                               for i in range(10) for _ in range(20)))
        self.assertEqual(len(s.fails_all), web.LOGIN_FAILS_ALL)
        new = {"x-forwarded-for": "192.0.2.55", "content-type": "application/json"}
        status, _, _, extra = await s.respond("POST", "/api/login", new, json.dumps({"key": WEB_KEY}).encode())
        self.assertEqual(status, 200)                                     # was 429
        self.assertTrue(dict(extra)["Set-Cookie"].startswith(web.COOKIE + "="))
        status, *_ = await s.respond("POST", "/api/action", {**new, "authorization": "Bearer " + WEB_KEY,
                                                             "content-type": "application/json"}, b'{"action":"pause"}')
        self.assertEqual(status, 200)                                     # was 429
        status, *_ = await s.respond("POST", "/api/login", {"x-forwarded-for": "203.0.113.1", "content-type": "application/json"}, json.dumps({"key": WEB_KEY}).encode())
        self.assertEqual(status, 429)                                     # a guessing address stays refused
        for _ in range(web.LOGIN_FAILS_FRESH):                            # ...and a new one after a few wrong keys
            await s.respond("POST", "/api/login", {"x-forwarded-for": "198.51.100.9", "content-type": "application/json"}, b'{"key":"guess"}')
        status, *_ = await s.respond("POST", "/api/login", {"x-forwarded-for": "198.51.100.9", "content-type": "application/json"}, json.dumps({"key": WEB_KEY}).encode())
        self.assertEqual(status, 429)

    async def test_bodies_that_never_come_hold_no_slot_from_the_signed_in(self):
        """4 addresses x 8 login heads whose bodies never come: on c496537 they held all 32 connections for 15 s, and
        the operator's 🛑 was answered 503."""
        app = WebApp()
        s = web.WebServer(0, app, web_key=WEB_KEY, session_secret=b"k" * 32, host="127.0.0.1")
        await s.start()
        port = s.server.sockets[0].getsockname()[1]
        held = []
        try:
            for i in range(4):
                for _ in range(web.SOURCE_CONNECTIONS_MAX):
                    r, w = await asyncio.open_connection("127.0.0.1", port)
                    w.write(f"POST /api/login HTTP/1.1\r\nX-Forwarded-For: 203.0.113.{i}\r\nContent-Type: application/json\r\n"
                            "Content-Length: 16000\r\n\r\n".encode())
                    await w.drain()
                    held.append((r, w))
            for _ in range(100):
                if sum(s.serving.values()) >= 32:
                    break
                await asyncio.sleep(0.01)
            body = b'{"action":"emergency"}'
            line = await raw(port, b"POST /api/action HTTP/1.1\r\nX-Forwarded-For: 192.0.2.55\r\nAuthorization: Bearer "
                             + WEB_KEY.encode() + b"\r\nContent-Type: application/json\r\nContent-Length: "
                             + str(len(body)).encode() + b"\r\n\r\n" + body)
            self.assertEqual(line, b"HTTP/1.1 200 OK")                     # was 503
            self.assertEqual(app.calls, [{"action": "emergency"}])
            began = time.monotonic()                                      # not signed in: refused off its head, its
            line = await raw(port, b"POST /api/action HTTP/1.1\r\nX-Forwarded-For: 192.0.2.66\r\n"   # body not waited for
                             b"Content-Type: application/json\r\nContent-Length: 100\r\n\r\n")
            self.assertEqual(line, b"HTTP/1.1 401 Unauthorized")
            self.assertLess(time.monotonic() - began, 1.0)
        finally:
            for _, w in held:
                w.close()
            await s.close()

    async def test_a_login_body_is_waited_for_a_few_seconds_only(self):
        s = web.WebServer(0, WebApp(), web_key=WEB_KEY, session_secret=b"k" * 32, host="127.0.0.1")
        await s.start()
        port = s.server.sockets[0].getsockname()[1]
        try:
            with mock.patch.object(web, "LOGIN_READ_S", 0.2):
                began = time.monotonic()
                line = await raw(port, b"POST /api/login HTTP/1.1\r\nContent-Type: application/json\r\nContent-Length: 50\r\n\r\n")
            self.assertEqual(line, b"HTTP/1.1 400 Bad Request")
            self.assertLess(time.monotonic() - began, 2.0)                # was 15 s
        finally:
            await s.close()

    async def test_input_that_trips_the_comparison_is_a_wrong_key_not_a_500(self):
        """On c496537 these raised out of the sign-in (compare_digest refuses str with letters outside ASCII, the JSON
        parser its depth): a 500 and a traceback each, never counted as a wrong key nor slowed."""
        s = web.WebServer(0, WebApp(), web_key=WEB_KEY, bot_token="1:x", admin_id="5", session_secret=b"k" * 32)
        now = int(time.time())
        cases = [("POST", "/api/login", {"content-type": "application/json"}, '{"key": "été"}'.encode()),
                 ("POST", "/api/login", {"content-type": "application/json"}, b"[" * 15000),
                 ("POST", "/api/login", {"content-type": "application/json"}, b'{"key": "\\ud800"}'),
                 ("GET", "/api/status", {"authorization": "Bearer \xe9\xe9\xe9"}, b""),
                 ("GET", "/api/status", {"cookie": f"{web.COOKIE}={now}.\xe9"}, b""),
                 ("GET", "/api/status", {"x-telegram-init-data": "auth_date=1&hash=%C3%A9"}, b"")]
        answers = await asyncio.gather(*(s.respond(m, path, {**h, "x-forwarded-for": "6.6.6.6"}, b) for m, path, h, b in cases))
        self.assertEqual([a[0] for a in answers], [401] * len(cases))
        self.assertEqual(len(s.fails["6.6.6.6"]), 4)                      # the logins and the Bearer: wrong keys

    async def test_one_traceback_a_minute_however_many_requests_fail(self):
        class Broken(WebApp):
            def report(self):
                raise RuntimeError("boom")
        s = web.WebServer(0, Broken(), web_key=WEB_KEY, session_secret=b"k" * 32, host="127.0.0.1")
        await s.start()
        port = s.server.sockets[0].getsockname()[1]
        try:
            with self.assertLogs("preopen.web", "ERROR") as logs:
                for _ in range(5):
                    line = await raw(port, f"GET /api/status HTTP/1.1\r\nAuthorization: Bearer {WEB_KEY}\r\n\r\n".encode())
                    self.assertEqual(line, b"HTTP/1.1 500 Internal Server Error")
            self.assertEqual(len(logs.records), 1)                        # was 5
            self.assertEqual(s.trouble_quiet, 4)
        finally:
            await s.close()

    async def test_a_forwarded_for_line_the_client_wrote_is_charged_to_nobody_it_names(self):
        """X-Forwarded-For twice (the proxy's line, then one the client wrote): c496537 took the last line's last
        address, an address the client chose (the operator's, to lock them out)."""
        s = web.WebServer(0, WebApp(), web_key=WEB_KEY)

        async def head(data: bytes) -> dict:
            reader = asyncio.StreamReader()
            reader.feed_data(data)
            reader.feed_eof()
            return (await s._read_head(reader))[2]
        two = await head(b"POST /api/login HTTP/1.1\r\nX-Forwarded-For: 203.0.113.9\r\nX-Forwarded-For: 192.0.2.55\r\n"
                         b"_peer: 192.0.2.55\r\nContent-Length: 0\r\n\r\n")
        self.assertEqual(s.source(two), web.SHARED_SOURCE)                # was 192.0.2.55
        self.assertNotIn("_peer", two)                                    # the server's own mark, not the client's
        one = await head(b"GET / HTTP/1.1\r\nX-Forwarded-For: 192.0.2.55, 203.0.113.9\r\n\r\n")
        self.assertEqual(s.source(one), "203.0.113.9")                    # the proxy's, appended last

    async def test_a_write_from_another_site_is_refused(self):
        """c496537 took a write signed in by its cookie with "application/json" anywhere in Content-Type (a form from
        another site of the same domain can send "text/plain; x=application/json" without asking first)."""
        app = WebApp()
        s = web.WebServer(0, app, web_key=WEB_KEY, session_secret=b"k" * 32)
        *_, extra = await s.respond("POST", "/api/login", {"content-type": "application/json"}, json.dumps({"key": WEB_KEY}).encode())
        cookie = {"cookie": dict(extra)["Set-Cookie"].split(";")[0], "host": "console.example"}
        body = b'{"action":"resume"}'
        for headers, status in (({"content-type": "text/plain; x=application/json"}, 400),
                                ({"content-type": "application/json", "sec-fetch-site": "cross-site"}, 403),
                                ({"content-type": "application/json", "sec-fetch-site": "same-site"}, 403),
                                ({"content-type": "application/json", "origin": "https://evil.example"}, 403),
                                ({"content-type": "application/json; charset=utf-8", "sec-fetch-site": "same-origin"}, 200),
                                ({"content-type": "application/json", "origin": "https://console.example"}, 200),
                                ({"content-type": "application/json"}, 200)):   # no browser: no cookie came unasked
            answer = await s.respond("POST", "/api/action", {**cookie, **headers}, body)
            self.assertEqual(answer[0], status, headers)
        self.assertEqual(len(app.calls), 3)

    async def test_the_page_runs_no_other_sites_script_in_a_browser_and_says_who_may_frame_it(self):
        s = web.WebServer(0, WebApp(), web_key=WEB_KEY)
        status, _, _, extra = await s.respond("GET", "/", {}, b"")
        self.assertEqual(dict(extra)["Content-Security-Policy"], "frame-ancestors 'self' https://*.telegram.org")
        self.assertNotIn("loadTelegram(0)", web.PAGE)                     # was: loaded after the page in any browser

    def test_wrong_keys_are_told_at_once_then_at_most_hourly(self):
        told = []
        s = web.WebServer(0, WebApp(), web_key=WEB_KEY, alert=told.append)   # c496537: no alert, a log line at 20 and 200
        s.failed("203.0.113.9", 1000.0)
        self.assertEqual(len(told), 1)
        self.assertIn("WEB_KEY 输错 1 次（来源 203.0.113.9）", told[0])
        s.failed("203.0.113.9", 1010.0)
        self.assertEqual(len(told), 1)
        s.failed("198.51.100.1", 1000.0 + web.ALERT_EVERY_S)
        self.assertEqual(len(told), 2)
        self.assertIn("上次提醒以来 WEB_KEY 又输错 2 次", told[1])


# ---------------------------------------------------------------- Telegram
def tap(uid: int, data: str, date: float | None = None) -> dict:
    return {"update_id": uid, "callback_query": {"id": f"c{uid}", "data": data, "from": {"id": 5},
                                                 "message": {"message_id": 100 + uid, "chat": {"id": 5},
                                                             "date": int(time.time() if date is None else date)}}}


class TelegramTest(unittest.IsolatedAsyncioTestCase):
    def tg(self, batches=None):
        tg = Telegram("1:x", "5", admins=["5"])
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

    async def asyncTearDown(self):
        await asyncio.sleep(0)

    async def test_pause_is_not_held_behind_slow_taps(self):
        """Four slow report taps took every turn on c496537: the ⏸ confirmation after them waited till one ended."""
        slow = asyncio.Event()
        done = asyncio.Event()

        async def handle(cmd, args):
            if cmd == "/pause!":
                done.set()
                return Reply("paused")
            await slow.wait()
            return Reply("ok")
        tg = self.tg([[tap(1, "exp_all"), tap(2, "exp_7"), tap(3, "rev_all"), tap(4, "exp_30"), tap(5, "pause!")]])
        task = asyncio.create_task(tg.commands(handle))
        try:
            await asyncio.wait_for(done.wait(), 1.0)                      # was: not before a slow one ended
        finally:
            slow.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_a_resume_confirmed_after_a_later_pause_is_refused(self):
        """The admin taps 确认恢复挂单 and it is held back; meanwhile 🛑 on the page. On c496537 the tap, when it came,
        resumed trading after the emergency stop."""
        e, clock, *_ = make_engine(settings(**ENV))
        e.pause("Telegram 上点了 ⏸ 暂停")
        handle = main.commander(e.s, e, None, None)
        offered = (await handle("/resume", [])).markup["inline_keyboard"][0][0]["callback_data"]
        clock.advance(5)
        await e.emergency()
        answer = await handle("/" + offered, [])
        self.assertTrue(e.paused)                                         # was: resumed
        self.assertIn("之后又暂停过", answer)
        offered = (await handle("/resume", [])).markup["inline_keyboard"][0][0]["callback_data"]
        self.assertEqual(await handle("/" + offered, []), "▶️ 已恢复挂单")   # offered now: taken
        self.assertFalse(e.paused)

    async def test_an_old_or_unnamed_resume_confirmation_is_refused(self):
        called = []

        async def handle(cmd, args):
            called.append(cmd)
            return Reply("▶️ 已恢复挂单")
        tg = self.tg()
        await tg.on_callback(tap(1, "resume!123.000", time.time() - 120)["callback_query"], handle)
        await tg.on_callback(tap(2, "resume!")["callback_query"], handle)   # a button of the version before
        self.assertEqual(called, [])                                      # was: both resumed
        texts = [kw.get("text") for m, kw in tg.posts if m == "editMessageText"]
        self.assertIn("过期", texts[0])
        self.assertIn("旧版本", texts[1])
        await tg.on_callback(tap(3, "resume!123.000")["callback_query"], handle)
        self.assertEqual(called, ["/resume!123.000"])
        await tg.on_message({"chat": {"id": 5}, "from": {"id": 5}, "text": "/resume!", "date": int(time.time()) - 600}, handle)
        self.assertEqual(len(called), 1)                                  # typed 10 minutes ago: not now
        self.assertIn("过期", tg.outbox.get_nowait()[0])
        await tg.close()

    async def test_the_same_tap_twice_runs_once_and_a_reports_buttons_go_at_once(self):
        gate = asyncio.Event()
        called = []

        async def handle(cmd, args):
            called.append(cmd)
            await gate.wait()
            return Reply("导出好了")
        tg = self.tg()
        first = asyncio.create_task(tg.on_callback(tap(1, "exp_7")["callback_query"], handle))
        await asyncio.sleep(0.05)
        self.assertIn("editMessageReplyMarkup", [m for m, _ in tg.posts])  # was: only once the export was done
        await tg.on_callback(tap(1, "exp_7")["callback_query"], handle)   # the same button again meanwhile
        gate.set()
        await first
        self.assertEqual(called, ["/exp_7"])                              # was: the export twice
        await tg.close()


# ---------------------------------------------------------------- the console's operations
LIVE_ENV = {**ENV, "LIVE": "on", "POLY_PRIVATE_KEY": KEY}


def live_console():
    x = PaperExchange(D("1000"), clock=Clock())
    x.live = True
    e, *_ = make_engine(config.from_env(LIVE_ENV), exchange=x, clock=x.clock)
    return e, Console(e, LIVE_ENV, Path(tempfile.mkdtemp()) / "c.json", {})


class ConsoleOpsTest(unittest.IsolatedAsyncioTestCase):
    async def test_an_error_in_a_switch_to_paper_lifts_the_stop_and_pauses(self):
        """c496537: the error came out of the page's request (a 500), the stop stayed set, and a resume did not lift it:
        nothing was placed till a restart."""
        e, c = live_console()

        async def withdraw(reason, deadline_s=60.0):
            raise RuntimeError("unexpected")
        e.withdraw_all = withdraw
        ok, text = await c.change({"name": "LIVE", "value": "off", "confirm_live": True})   # was: RuntimeError
        self.assertFalse(ok)
        self.assertIn("撤单时出错", text)
        self.assertEqual((e.stopping, e.paused, e.restart), ("", True, False))
        e.resume()
        self.assertFalse(e.hold().startswith("正在撤单停止"))

    async def test_a_pause_made_during_a_switch_to_paper_stays(self):
        e, c = live_console()

        async def withdraw(reason, deadline_s=60.0):
            e.stopping = e.stopping or reason
            await asyncio.sleep(0)
            e.pause("Telegram 上点了 ⏸ 暂停")                          # meanwhile, from Telegram
            return 0
        e.withdraw_all = withdraw
        ok, _ = await c.change({"name": "LIVE", "value": "off", "confirm_live": True})
        self.assertTrue(ok)
        self.assertEqual(e.ledger.get("paused"), "1")                     # was "0": the switch put back the pause before
        self.assertEqual(json.loads(e.ledger.get("pause_note"))["why"], "Telegram 上点了 ⏸ 暂停")

    async def test_a_resume_waits_for_an_emergency_stop_in_progress(self):
        e, *_ = make_engine(settings(**ENV))
        c = Console(e, ENV, Path(tempfile.mkdtemp()) / "c.json", {})
        hold = asyncio.Event()

        async def cancel_pass(sweep_all=False):
            await hold.wait()
        e.cancel_pass = cancel_pass
        stop = asyncio.create_task(c.action({"action": "emergency"}))
        await asyncio.sleep(0.01)
        resume = asyncio.create_task(c.action({"action": "resume", "mark": e.pause_mark()}))   # the stop's, as shown
        await asyncio.sleep(0.05)
        self.assertFalse(resume.done())                                   # was: resumed in the middle of the stop
        self.assertTrue(e.paused)
        hold.set()
        await stop
        self.assertEqual(await resume, "已恢复挂单")
        self.assertFalse(e.paused)

    async def test_infinity_seconds_is_refused_not_a_500(self):
        e, *_ = make_engine(settings(**ENV))
        c = Console(e, ENV, Path(tempfile.mkdtemp()) / "c.json", {})
        s = web.WebServer(0, c, web_key=WEB_KEY)
        status, _, body, _ = await s.respond("POST", "/api/action", {"authorization": "Bearer " + WEB_KEY,
                                             "content-type": "application/json"},
                                             b'{"action":"set_cancel","seconds":Infinity}')
        self.assertEqual((status, json.loads(body)["error"]), (400, "撤单秒数不对"))   # was: OverflowError, a 500

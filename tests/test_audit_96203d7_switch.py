"""Audit of 96203d7, group C: the switches between live and paper, the start, the account checks, Telegram's resume.
These are the cases of that audit that held (P1-2, P1-3, P1-4, P1-5, P1-8, P2-5, P3-6, P3-7), each failing on 96203d7
except those whose name contains "kept": what a fix must not take away, true on both. Offline: a live account is a
paper book marked live, or the SDK's client faked (FakeClob of test_live_e2e)."""
import asyncio
import json
import os
import sqlite3
import tempfile
import time
import unittest
from decimal import Decimal as D
from pathlib import Path
from unittest import mock

from helpers import T0, Clock, FakePublic, drain, make_engine, settings, unpark

import main
from preopen import config, web
from preopen import engine as eng
from preopen import markets as mk
from preopen.console import Console
from preopen.engine import Engine
from preopen.exchange import Bucket, PaperExchange
from preopen.ledger import Ledger
from preopen.telegram import Reply, Telegram

try:
    from test_live_e2e import FakeClob, adapter   # the SDK's fakes (it is in the image; a light checkout skips those cases)
except unittest.SkipTest:
    FakeClob = adapter = None
NO_SDK = "polymarket-client is not installed"

KEY = "0x" + "11" * 32
OTHER_ACCOUNT = "0x" + "aa" * 20 + "|0x" + "aa" * 20   # the ledger's account (wallet|signer), not the connected key's
ENV = {"PREOPEN_MARKETS": "btc,eth", "PREOPEN_AHEAD_MINUTES": "60"}
LIVE_ENV = {**ENV, "LIVE": "on", "POLY_PRIVATE_KEY": KEY}
WEB_KEY = "correct-horse-battery-staple"
JSON = {"content-type": "application/json"}
HELD_LIVE = "实盘账本里还有挂单"   # why a start in paper mode is held live: the live ledger's orders


def temp_dir(test: unittest.TestCase) -> Path:
    """A directory in the system's temp dir, removed when the test ends."""
    d = tempfile.TemporaryDirectory()
    test.addCleanup(d.cleanup)
    return Path(d.name)


def account_a_record(start: int, filled_up: str = "0") -> dict:
    """A BTC 5m record of account A (the ledger's), both orders resting, the up one `filled_up` shares filled."""
    slug = mk.slug_of("btc", start)
    return {"key": f"{slug}#0@0", "slug": slug, "coin": "btc", "start": start, "level": 0, "attempt": 0, "phase": "active",
            "reason": "", "price": "0.49", "shares": "10", "expiration": start - 30 + 60, "condition_id": "0xc1",
            "orders": {"up": {"state": "open", "id": "0x" + "a1" * 32, "hash": "0x" + "a1" * 32, "filled": filled_up},
                       "down": {"state": "open", "id": "0x" + "a2" * 32, "hash": "0x" + "a2" * 32, "filled": "0"}}}


def resting_live_record(start: int) -> dict:
    """A live ledger's record whose two orders may still rest: a start in paper mode is held live for it."""
    slug = mk.slug_of("btc", start)
    return {"key": f"{slug}#0@0", "slug": slug, "coin": "btc", "start": start, "level": 0, "attempt": 0, "phase": "active",
            "price": "0.49", "shares": "10", "expiration": start - 30 + 60,
            "orders": {"up": {"state": "open", "id": "0xaaa"}, "down": {"state": "open", "id": "0xbbb"}}}


def container_env(db: str) -> dict[str, str]:
    """The process environment as Railway gives it: the ledger in `db`, BTC, a private key, LIVE not set (off); this
    machine's own variables of the bot left out."""
    clean = {k: v for k, v in os.environ.items()
             if not k.startswith(("PREOPEN_", "POLY_", "LIVE", "WEB_", "TELEGRAM_", "PORT"))}
    return {**clean, "PREOPEN_DB": db, "PREOPEN_MARKETS": "btc", "POLY_PRIVATE_KEY": KEY}


async def region_allowed():
    """region.check() offline: trading allowed from here."""
    return True, "ok"


# ---------------------------------------------------------------- P1-2: a key of another account than the ledger's
@unittest.skipIf(FakeClob is None, NO_SDK)
class HeldStartOnAnotherAccountTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_held_start_leaves_another_accounts_records_alone(self):
        """A start held (the page's settings file unreadable) with account B's key on account A's live ledger: on 96203d7
        the hold's pause ran before the identity check and closed A's records as 暂停, saved to disk."""
        d = temp_dir(self)
        db = str(d / "preopen.sqlite3")
        start = int(time.time()) + 3 * 3600
        ledger = Ledger(db)                                               # the live ledger, bound to account A
        ledger.put("identity", OTHER_ACCOUNT)
        ledger.save(account_a_record(start))
        ledger.close()
        clock = Clock(time.time())
        fake = FakeClob(clock)
        blocked = []
        real_check = Engine.check_identity

        def check(engine):
            why = real_check(engine)
            blocked.append(why)
            engine.stop.set()                                             # the blocked run() returns at once
            return why

        def live_exchange(s):
            x = adapter(fake, s)

            async def started():                                          # no SDK client made, no network
                return None
            x.start = started
            return x
        with mock.patch.object(main, "LiveExchange", live_exchange), \
                mock.patch.object(main, "PublicApi", lambda: FakePublic(clock)), \
                mock.patch.object(main.region, "check", region_allowed), \
                mock.patch.object(Engine, "check_identity", check):
            await main.run(config.from_env({**LIVE_ENV, "PREOPEN_DB": db}), {**LIVE_ENV, "PREOPEN_DB": db}, {}, [],
                           hold="网页保存的设置文件坏了（读不了）")
        self.assertTrue(blocked and blocked[-1])                          # the identity check did block it
        after = Ledger(db)
        q = after.rows[account_a_record(start)["key"]]
        after.close()
        self.assertEqual(fake.cancel_calls, [])                           # B's key cannot cancel A's orders
        self.assertEqual((q["phase"], q.get("reason")), ("active", ""))   # was: closing, 暂停


@unittest.skipIf(FakeClob is None, NO_SDK)
class BlockedEngineCancelAllTest(unittest.IsolatedAsyncioTestCase):
    """PREOPEN_KEY_EXCLUSIVE=on (🛑 and a switch to paper also cancel every open order of the API key)."""

    def engine(self, identity: str = OTHER_ACCOUNT):
        clock = Clock(time.time())
        self.fake = FakeClob(clock)
        s = config.from_env({**LIVE_ENV, "PREOPEN_KEY_EXCLUSIVE": "on"})
        e, *_ = make_engine(s, clock=clock, exchange=adapter(self.fake, s), public=FakePublic(clock))
        if identity:
            e.ledger.put("identity", identity)                            # the ledger is account A's
        e.blocked = e.check_identity()                                    # as run() does
        return e

    async def keys_own_orders(self) -> set[str]:
        """Open orders of the connected key that this bot did not place (by hand, or another program)."""
        ids = set()
        for asset in ("111", "222"):
            order = await self.fake.create_limit_order(asset_id=asset, price="0.30", size="10", side="BUY", post_only=True,
                                                       expiration=int(time.time()) + 7200)
            ids.add(self.fake.book(order))
        return ids

    async def test_the_emergency_stop_of_a_blocked_engine_cancels_none_of_the_keys_orders(self):
        """🛑 on an engine blocked on account A's ledger with account B's key: on 96203d7 it still sent cancel_all(), and
        every open order of B's key was cancelled."""
        e = self.engine()
        self.assertTrue(e.blocked)
        theirs = await self.keys_own_orders()
        await e.emergency()
        self.assertEqual(self.fake.cancel_alls, 0)                        # was: 1
        self.assertEqual({o.id for o in self.fake.live()}, theirs)

    async def test_a_switch_to_paper_of_a_blocked_engine_cancels_none_of_them(self):
        """LIVE=off on the page of that blocked engine: on 96203d7 the switch's withdrawal sent cancel_all() too."""
        e = self.engine()
        self.assertTrue(e.blocked)
        theirs = await self.keys_own_orders()
        c = Console(e, {**LIVE_ENV, "PREOPEN_KEY_EXCLUSIVE": "on"}, temp_dir(self) / "c.json", {})
        await c.change({"name": "LIVE", "value": "off", "confirm_live": True})
        self.assertEqual(self.fake.cancel_alls, 0)                        # was: 1
        self.assertEqual({o.id for o in self.fake.live()}, theirs)

    async def test_kept_an_engine_on_its_own_account_still_cancels_every_order_of_its_key(self):
        """Kept: an engine not blocked (the ledger is the key's account's) still cancels every open order of the key on 🛑."""
        e = self.engine(identity="")
        self.assertEqual(e.blocked, "")
        await self.keys_own_orders()
        await e.emergency()
        self.assertEqual(self.fake.cancel_alls, 1)
        self.assertEqual(self.fake.live(), [])


# ---------------------------------------------------------------- P1-3: a start held live, then resumed
class HeldLiveResumeTest(unittest.TestCase):
    """The variables hold a key and no LIVE (off), the live ledger an order that may rest: main() holds the start live
    and paused, and the operator resumes it (the hold's advice: 要继续实盘：核对设置后恢复挂单)."""

    def until_run(self, d: Path) -> dict:
        """main.main() as the container runs it, up to run(): what run() is given."""
        seen = {}

        async def fake_run(settings, env, kept, dropped, hold="", aside=None, why=""):
            seen.update(settings=settings, env=env, kept=kept, hold=hold, why=why)
            return False
        with mock.patch.object(main, "run", fake_run), mock.patch.object(main, "setup_logging", lambda *a: None), \
                mock.patch.dict(os.environ, container_env(str(d / "preopen.sqlite3")), clear=True), \
                mock.patch("builtins.print"), mock.patch.object(main.time, "sleep", lambda s: None):
            self.assertEqual(main.main([]), 0)
        return seen

    def held_and_resumed(self, d: Path) -> Ledger:
        db = str(d / "preopen.sqlite3")
        live = Ledger(db)
        live.save(resting_live_record(int(time.time()) + 3 * 3600))
        live.close()
        seen = self.until_run(d)
        self.assertEqual((seen["settings"].live, seen["why"]), (True, HELD_LIVE))   # held live
        x = PaperExchange(D("1000"), clock=Clock())
        x.live = True
        led = Ledger(db)
        e, *_ = make_engine(seen["settings"], exchange=x, clock=x.clock, ledger=led)
        e.pause(seen["why"], seen["hold"])                                # as run() does
        c = Console(e, seen["env"], config.control_path(db), seen["kept"])
        said = asyncio.run(c.action({"action": "resume", "mark": e.pause_mark()}))
        self.assertTrue(said.startswith("已恢复挂单"), said)
        self.assertFalse(e.paused)
        return led

    def test_resumed_it_starts_again_live_and_unpaused(self):
        """On 96203d7 the resume saved LIVE=on nowhere: the next start (any deploy) held the bot again, paused, and
        cancelled every order."""
        d = temp_dir(self)
        self.held_and_resumed(d).close()                                  # a deploy: the process starts again
        again = self.until_run(d)
        self.assertTrue(again["settings"].live)
        self.assertEqual(again["hold"], "")                               # was: held again

    def test_resumed_and_no_order_left_it_does_not_start_again_as_paper(self):
        """On 96203d7, with no live order left at the next start, the bot came back as paper with no hold and no word,
        while the page had shown LIVE=on."""
        d = temp_dir(self)
        led = self.held_and_resumed(d)
        for q in list(led.rows.values()):                                 # later: every live order ended (filled,
            q["phase"] = "settled"                                        # expired, withdrawn at the exit)
            led.save(q)
        led.close()
        self.assertTrue(self.until_run(d)["settings"].live)               # was: paper


# ---------------------------------------------------------------- P1-4: writes while a switch to paper withdraws
class SwitchToPaperBase(unittest.IsolatedAsyncioTestCase):
    """A live engine (a paper book marked live) and its console; the switch's withdrawal (about 45 s of cancels) held
    until the test lets it go."""

    def switching(self) -> asyncio.Task:
        x = PaperExchange(D("1000"), clock=Clock())
        x.live = True
        self.e, *_ = make_engine(config.from_env(LIVE_ENV), exchange=x, clock=x.clock)
        self.path = temp_dir(self) / "c.json"
        self.c = Console(self.e, LIVE_ENV, self.path, {})
        self.gate = asyncio.Event()

        async def withdraw_all(reason, deadline_s=60.0):
            self.e.stopping = self.e.stopping or reason
            await self.gate.wait()
            return 0
        self.e.withdraw_all = withdraw_all
        return asyncio.create_task(self.c.change({"name": "LIVE", "value": "off", "confirm_live": True}))

    def restart_would_be(self) -> tuple[bool, bool]:
        """What a crash or a deploy at this moment starts: live or not (the mode saved), and paused or not (the live
        ledger's pause)."""
        saved = config.load_overrides(self.path) if self.path.exists() else {}
        return config.effective(LIVE_ENV, saved)[0].live, self.e.ledger.get("paused") == "1"


class ResumeDuringSwitchTest(SwitchToPaperBase):
    async def test_a_restart_in_the_middle_of_a_switch_comes_back_paused(self):
        """A resume (▶️ or /resume!) while a switch to paper withdraws: on 96203d7 it wrote paused=0 to the live ledger
        (the switch holds only the console's lock), so a crash or a deploy then came back live and trading."""
        switch = self.switching()
        await asyncio.sleep(0.05)
        self.assertEqual(self.restart_would_be(), (True, True))           # live and paused, as designed
        try:
            await self.c.action({"action": "resume", "mark": self.e.report()["pause_mark"]})
        except ValueError:                                                # refused (the page's 400): a fix may
            pass
        try:
            self.assertEqual(self.restart_would_be(), (True, True))       # was: (True, False)
        finally:
            self.gate.set()
            await switch


class QueuedWriteAfterSwitchTest(SwitchToPaperBase):
    async def behind_the_switch(self, body: dict) -> tuple[bool, str]:
        switch = self.switching()
        await asyncio.sleep(0.05)
        queued = asyncio.create_task(self.c.change(body))                 # waits for the switch (the console's lock)
        await asyncio.sleep(0.05)
        self.gate.set()
        ok, text = await switch
        self.assertTrue(ok and self.e.restart and self.e.stop.is_set(), text)
        return await queued

    async def test_reset_all_behind_a_switch_does_not_undo_it_unasked(self):
        """全部恢复默认 queued behind a switch to paper: on 96203d7 it ran after LIVE=off was saved, judged against the old
        live mode, and saved Railway's LIVE=on back, with no word of a mode switch: the restart came back live."""
        ok, text = await self.behind_the_switch({"reset_all": True})
        live, _ = self.restart_would_be()
        self.assertFalse(live and ok and "LIVE" not in text, (live, ok, text))

    async def test_a_write_after_the_switch_is_refused_until_the_restart(self):
        """LIVE=on queued behind a switch to paper: on 96203d7 it was saved ("数值没变", judged against the old live
        mode), and the restart came back live."""
        ok, text = await self.behind_the_switch({"name": "LIVE", "value": "on", "confirm_live": True})
        self.assertFalse(ok, text)                                        # was: 已保存：LIVE=on（数值没变）
        self.assertFalse(self.restart_would_be()[0])                      # the switch to paper stands


# ---------------------------------------------------------------- P1-5: orders signed and waiting to be sent
@unittest.skipIf(FakeClob is None, NO_SDK)
class QueuedOrdersBase(unittest.IsolatedAsyncioTestCase):
    """The engine over LiveExchange and the fake CLOB; the order bucket empty, so a window's two orders, signed and
    their hashes written, wait about 0.2 s to be sent."""

    async def placing(self) -> tuple[asyncio.Task, dict]:
        self.clock = Clock()
        self.fake, self.pub = FakeClob(self.clock), FakePublic(self.clock)
        self.fake.know(self.pub.list_window("btc", T0 + 1800))
        s = settings()
        self.x = adapter(self.fake, s)
        self.e, *_ = make_engine(s, clock=self.clock, exchange=self.x, public=self.pub)
        await self.e.account_once()
        await self.e.discover()
        self.x.orders = Bucket(10, 10)
        self.x.orders.tokens = 0.0                                        # the batch waits for its tokens
        *_, self.slug = self.e.queue.get_nowait()
        self.e.queued.discard(self.slug)
        task = asyncio.create_task(self.e.process(self.slug))
        await asyncio.sleep(0.05)                                         # signed, in the outbox, the sender waiting
        self.assertEqual(self.fake.posted, 0)
        self.assertIn(self.slug, self.e.placing)
        (q,) = self.e.ledger.rows.values()
        return task, q

    async def placed_again(self) -> None:
        """A later round: past any retry hold, the account read, the windows looked for and placed (the bucket full)."""
        self.clock.advance(eng.HOLD_RETRY_S + 1)
        self.x.orders = Bucket(1000, 1000)
        await self.e.account_once()
        unpark(self.e)
        await self.e.discover()
        self.e.enqueue(self.slug)                                         # asked for even if not looked for
        await drain(self.e)


class QueuedAtExitTest(QueuedOrdersBase):
    async def test_orders_waiting_when_the_exit_begins_are_not_sent(self):
        """SIGTERM (a deploy), or the restart of a switch or a rebind, while a window's orders wait for the order bucket:
        on 96203d7 wind_down waited for the placements before it dropped the unsent orders, and the batch went out."""
        task, q = await self.placing()
        await self.e.wind_down([])
        await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(self.fake.posted, 0)                             # was: 2


class WithdrawnWhileWaitingTest(QueuedOrdersBase):
    async def test_a_record_withdrawn_by_new_settings_is_not_sent(self):
        """A price change on the page while the record's orders waited: on 96203d7 they were POSTed at the old price
        after the record was withdrawn (_post checked only the stop and the epoch)."""
        task, q = await self.placing()
        self.e.apply_settings(settings(PREOPEN_PRICE_CENTS="47"))         # this record no longer fits
        self.assertEqual(q["phase"], "closing")
        await task
        self.assertEqual(self.fake.posted, 0)                             # was: 2

    async def test_a_record_withdrawn_by_hand_is_not_sent(self):
        """撤 on the page while the record's orders waited: on 96203d7 they were POSTed all the same."""
        task, q = await self.placing()
        self.e.withdraw(q["key"])
        await task
        self.assertEqual(self.fake.posted, 0)                             # was: 2

    async def test_withdrawn_by_hand_it_closes_and_its_window_is_not_placed_again(self):
        """撤 while the orders waited: on 96203d7 both were POSTed and rested until the next cancel pass. Not sent now, the
        record stays (closing, marked by hand), closes at the next reconcile pass, and its level is not quoted again."""
        task, q = await self.placing()
        self.e.withdraw(q["key"])
        await task
        self.assertEqual(self.fake.posted, 0)                             # was: 2
        self.assertIs(self.e.ledger.rows.get(q["key"]), q)
        self.assertEqual((q["phase"], q.get("manual"), q.get("permanent")), ("closing", True, True))
        self.assertEqual({side: (o["state"], o.get("code")) for side, o in q["orders"].items()},
                         {"up": ("not_sent", "withdrawn"), "down": ("not_sent", "withdrawn")})
        await self.e.reconcile_pass()
        self.assertEqual(q["phase"], "closed")
        await self.placed_again()
        self.assertEqual(list(self.e.ledger.rows), [q["key"]])            # no new record for the window
        self.assertEqual(self.fake.posted, 0)

    async def test_withdrawn_by_new_settings_it_is_dropped_and_placed_at_the_new_price(self):
        """A price change while the orders waited: on 96203d7 they were POSTed at the old price. Not sent now, the record
        is dropped as one never placed, and the window is placed afresh at the new price."""
        task, q = await self.placing()
        self.e.apply_settings(settings(PREOPEN_PRICE_CENTS="47"))
        await task
        self.assertEqual(self.fake.posted, 0)                             # was: 2, at 0.49
        self.assertEqual(self.e.ledger.rows, {})                          # forgotten
        await self.placed_again()
        (again,) = self.e.ledger.rows.values()
        self.assertEqual((again["phase"], again["price"]), ("active", "0.47"))
        self.assertEqual({o["state"] for o in again["orders"].values()}, {"open"})
        self.assertEqual(self.fake.posted, 2)
        self.assertEqual(sorted(o.price for o in self.fake.live()), ["0.47", "0.47"])


# ---------------------------------------------------------------- P1-8: 改绑 (rebind to the account connected)
class RebindForeignRecordsTest(unittest.IsolatedAsyncioTestCase):
    """Account A's live ledger opened with another account (the paper book's identity): blocked. 改绑 marks A's records
    foreign and binds the ledger to the account connected; the process starts again."""

    def rebound(self, records: list[dict], balance_log: list | None = None) -> tuple[Engine, FakePublic, Clock]:
        path = str(temp_dir(self) / "live.sqlite3")
        led = Ledger(path)
        led.put("identity", OTHER_ACCOUNT)
        for q in records:
            led.save(q)
        if balance_log:
            led.put("balance_log", json.dumps(balance_log))
        led.close()
        clock = Clock(T0 + 1)
        e1, *_ = make_engine(settings(), clock=clock, ledger=Ledger(path))
        e1.blocked = e1.check_identity()
        self.assertTrue(e1.blocked)
        self.assertIn("已改绑", e1.rebind())
        e1.ledger.close()
        pub = FakePublic(clock)                                           # the restart: the new account's process
        e2, *_ = make_engine(settings(), clock=clock, ledger=Ledger(path), public=pub)
        self.addCleanup(e2.ledger.close)
        self.assertEqual(e2.check_identity(), "")
        return e2, pub, clock

    async def test_an_old_accounts_fill_does_not_keep_the_new_account_off_the_window(self):
        """On 96203d7 the old account's records, marked foreign, still steered the new account: a level the old account
        had a fill on was not quoted for the new one (current() and failures() did not skip foreign records)."""
        start = T0 + 1800
        e, pub, clock = self.rebound([account_a_record(start, filled_up="10")])
        pub.list_window("btc", start)
        pub.list_window("btc", start + 300)
        await e.discover()
        clock.advance(5)
        self.assertEqual(e.wanted(e.listings[mk.slug_of("btc", start + 300)]), [0])   # a window with no old record
        self.assertEqual(e.wanted(e.listings[mk.slug_of("btc", start)]), [0])         # was: [] (the old fill)

    async def test_the_new_accounts_first_day_is_recorded(self):
        """On 96203d7 the old account's balance_log stayed on as the new account's: the old account's record of the day
        counted as today's, and the new account's first day was not recorded."""
        e, *_ = self.rebound([], balance_log=[{"day": "2026-11-13", "at": T0, "mode": "实盘", "cash": 5000.0,
                                               "total": 5000.0, "unclaimed_basis": "account"}])
        self.assertTrue(e.balance_due())                                  # was: False

    def test_kept_a_partial_rebind_is_completed_by_pressing_it_again(self):
        """Kept: 改绑's writes are not one transaction, but one cut short (the disk full as the identity is written)
        leaves the engine blocked, and pressing 改绑 again completes it."""
        path = str(temp_dir(self) / "live.sqlite3")
        led = Ledger(path)
        led.put("identity", OTHER_ACCOUNT)
        led.save(account_a_record(T0 + 1800, filled_up="10"))
        led.close()
        e, *_ = make_engine(settings(), clock=Clock(T0 + 1), ledger=Ledger(path))
        self.addCleanup(e.ledger.close)
        e.blocked = e.check_identity()
        real_put = Ledger.put

        def disk_full(ledger, k, v):
            if k == "identity":
                raise sqlite3.OperationalError("database or disk is full")
            return real_put(ledger, k, v)
        with mock.patch.object(Ledger, "put", disk_full):
            self.assertIn("改绑没完成", e.rebind())
        self.assertTrue(all(q.get("foreign") for q in e.ledger.rows.values()))     # half done: the records marked...
        self.assertEqual(e.ledger.get("identity"), OTHER_ACCOUNT)                  # ...the identity not: still blocked
        self.assertIn("已改绑", e.rebind())                                         # a second press completes it
        self.assertEqual(e.ledger.get("identity"), e.x.identity())


# ---------------------------------------------------------------- P2-5: the other mode's pause; 全部恢复 when held live
class HoldElsewhereTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_file_is_not_set_aside_while_the_other_ledger_has_no_pause(self):
        """A paper start held for a damaged settings file, the live ledger not writable: on 96203d7 hold_elsewhere()
        swallowed the failed write of the live mode's pause and the file was set aside all the same, its LIVE=on and
        limits gone."""
        db = str(temp_dir(self) / "preopen.sqlite3")                      # the live ledger: not writable now
        path = config.control_path(db)
        path.write_text('{"env": {"LIVE": "on", "PREOPEN_MAX_EXPOSURE_USD": "50",}}', encoding="utf-8")   # damaged
        real_ledger = Ledger

        def ledger(p):
            if p == db:
                raise sqlite3.OperationalError("database or disk is full")
            return real_ledger(p)

        async def engine_run(engine):
            return None
        with mock.patch.object(main, "Ledger", ledger), mock.patch.object(main.Engine, "run", engine_run), \
                mock.patch.object(main.Engine, "notify", lambda self, text, key="": True):
            await main.run(config.from_env({**ENV, "PREOPEN_DB": db}), dict(ENV), {}, [],   # paper, on the variables
                           hold="网页保存的设置文件坏了（JSON）", aside=path)
        self.assertTrue(path.exists())                                    # was: set aside (renamed .bad)


class ResetAllHeldLiveTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_pages_reset_all_is_not_refused(self):
        """全部恢复默认 in a start held live (LIVE off in the variables): on 96203d7 it was refused with HTTP 400, as the
        page's liveSwitch() asked, and sent confirm_live, only when LIVE's source was 网页."""
        x = PaperExchange(D("1000"), clock=Clock())
        x.live = True
        e, *_ = make_engine(config.from_env(LIVE_ENV), exchange=x, clock=x.clock)
        e.pause(HELD_LIVE)
        c = Console(e, {**ENV, "POLY_PRIVATE_KEY": KEY}, temp_dir(self) / "c.json", {"PREOPEN_MAX_OPEN_USD": "200"})
        it = next(i for i in c.settings()["items"] if i["name"] == "LIVE")
        self.assertNotIn('it.source !== "网页"', web.PAGE)                 # was: the page asked only then
        page_asks = str(it["env_value"]) != str(it["value"])              # liveSwitch(): the mode shown is not Railway's
        body = {"reset_all": True, **({"confirm_live": True} if page_asks else {})}
        server = web.WebServer(0, c, web_key=WEB_KEY)
        status, _, raw, _ = await server.respond("POST", "/api/settings", {"authorization": "Bearer " + WEB_KEY, **JSON},
                                                 json.dumps(body).encode())
        self.assertEqual(status, 200, json.loads(raw).get("message"))


# ---------------------------------------------------------------- P3-6: Telegram's resume and its reader
class TelegramResumeTest(unittest.IsolatedAsyncioTestCase):
    async def test_resume_when_not_paused_leaves_the_backoffs_alone(self):
        """The confirmation /resume offers even when nothing is paused: on 96203d7 it still ran engine.resume(), which
        dropped every parked retry (an "invalid token id" or timed-out backoff) and queued the window at once."""
        e, clock, pub, _ = make_engine(settings())
        pub.list_window("btc", T0 + 1800)
        await e.discover()
        slug = mk.slug_of("btc", T0 + 1800)
        e.queue = asyncio.PriorityQueue()
        e.queued.clear()
        e.park(slug, 10.0)                                                # e.g. "invalid token id": tried again in 10 s
        handle = main.commander(e.s, e, pub, None)
        offered = (await handle("/resume", [])).markup["inline_keyboard"][0][0]["callback_data"]
        await handle("/" + offered, [])                                   # the button: /resume!-
        self.assertIn(slug, e.timers)                                     # was: the backoff dropped...
        self.assertEqual(e.queue.qsize(), 0)                              # ...and the window queued at once

    async def test_a_typed_mark_after_a_space_is_checked(self):
        """"/resume! <mark>" typed with a space (the command and its argument) after a later pause: on 96203d7 it was
        taken as a bare /resume!, its mark ignored, and the later pause was lifted."""
        e, clock, *_ = make_engine(settings())
        e.pause("Telegram 上点了 ⏸ 暂停")
        old = e.pause_mark()
        clock.advance(5)
        e.pause("网页上点了 🛑 紧急停止")                                    # a later pause
        handle = main.commander(e.s, e, None, None)
        await handle("/resume!", [old])
        self.assertTrue(e.paused)                                         # was: resumed


class TelegramReaderTest(unittest.IsolatedAsyncioTestCase):
    async def test_one_malformed_update_does_not_end_the_reader(self):
        """A getUpdates answer holding something that is not an update: on 96203d7 it ended Telegram.commands() for good,
        and no command was read again until a restart."""
        tg = Telegram("1:x", "5", admins=["5"])
        self.addAsyncCleanup(tg.close)
        handled = asyncio.Event()
        batches = [["not an update"],
                   [{"update_id": 2, "message": {"message_id": 1, "chat": {"id": 5}, "from": {"id": 5},
                                                 "date": int(time.time()), "text": "/status"}}]]

        async def post(method, **kw):
            if method == "getUpdates":
                if batches:
                    return batches.pop(0)
                await asyncio.Event().wait()                              # nothing more: till the reader is cancelled
            return True
        tg._post = post

        async def handle(cmd, args):
            handled.set()
            return Reply("ok")
        reader = asyncio.create_task(tg.commands(handle))
        try:
            await asyncio.wait_for(handled.wait(), 0.5)
        except asyncio.TimeoutError:
            self.fail("/status after the malformed update was never read")   # the reader had ended
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)


# ---------------------------------------------------------------- P3-7: the paper ledger of a start held live
class HeldLivePaperLedgerTest(unittest.TestCase):
    def test_a_start_held_live_for_its_orders_alone_leaves_the_paper_ledger_unpaused(self):
        """A start held live only for the live ledger's orders (its settings sound): on 96203d7 its pause was written into
        the paper ledger too, and the paper bot the operator then switched to started paused, for orders it has not."""
        db = str(temp_dir(self) / "preopen.sqlite3")
        live = Ledger(db)                                                 # an order resting, 3 h ahead
        live.save(resting_live_record(int(time.time()) + 3 * 3600))
        live.close()
        seen = {}

        def live_exchange(s):
            x = PaperExchange(D("1000"), clock=Clock())
            x.live = True
            return x

        async def engine_run(engine):
            seen.update(live=engine.s.live, paused=engine.paused, why=engine.pause_note.get("why"))
        with mock.patch.dict(os.environ, container_env(db), clear=True), \
                mock.patch.object(main, "setup_logging", lambda *a: None), \
                mock.patch.object(main, "LiveExchange", live_exchange), \
                mock.patch.object(main, "PublicApi", lambda: FakePublic(Clock())), \
                mock.patch.object(main.region, "check", region_allowed), \
                mock.patch.object(main.Engine, "run", engine_run), \
                mock.patch.object(main.Engine, "notify", lambda self, text, key="": True):
            self.assertEqual(main.main([]), 0)
        self.assertEqual(seen, {"live": True, "paused": True, "why": HELD_LIVE})   # held live, paused
        paper_settings = config.from_env({"PREOPEN_DB": db, "PREOPEN_MARKETS": "btc"})
        paper = Ledger(paper_settings.ledger_path)
        self.addCleanup(paper.close)
        self.assertNotEqual(paper.get("paused"), "1")                     # was: paused, 实盘账本里还有挂单
        e, *_ = make_engine(paper_settings, ledger=paper)                 # the switch the hold advises: LIVE=off
        self.assertFalse(e.paused)


if __name__ == "__main__":
    unittest.main()

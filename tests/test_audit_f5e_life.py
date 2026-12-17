"""Audit of f5e3843, the bot's life: its start and its stop, a full disk, the claims read around Beijing midnight, the
orders a killed process had not signed yet, the Telegram reader, the example environment. Each case fails on b29ed44
except those whose name contains "kept": what a fix must not take away, true on both. Offline: a live account is a paper
book marked live; a full disk is SQLite's own error, raised where the disk raises it."""
import asyncio
import sqlite3
import tempfile
import time
import unittest
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from helpers import T0, Clock, FakePublic, make_engine, settings

import main
from preopen import config
from preopen import engine as eng
from preopen import markets as mk
from preopen.console import Console
from preopen.exchange import PaperExchange, Row
from preopen.ledger import Ledger
from preopen import web
from preopen.telegram import Reply, Telegram

KEY = "0x" + "11" * 32
OTHER_ACCOUNT = "0x" + "aa" * 20 + "|0x" + "aa" * 20   # the ledger's account (wallet|signer), not the connected key's
LIVE_ENV = {"PREOPEN_MARKETS": "btc,eth", "PREOPEN_AHEAD_MINUTES": "60", "LIVE": "on", "POLY_PRIVATE_KEY": KEY}
DISK_FULL = sqlite3.OperationalError("database or disk is full")
ROOT = Path(__file__).resolve().parent.parent


async def region_allowed():
    """region.check() offline: trading allowed from here."""
    return True, "ok"


def resting(start: int) -> dict:
    """A BTC 5m record of the ledger's account, both of its orders resting."""
    slug = mk.slug_of("btc", start)
    return {"key": f"{slug}#0@0", "slug": slug, "coin": "btc", "start": start, "level": 0, "attempt": 0, "phase": "active",
            "reason": "", "price": "0.49", "shares": "10", "expiration": start - 30 + 60, "condition_id": "0xc1",
            "orders": {"up": {"state": "open", "id": "0x" + "a1" * 32, "hash": "0x" + "a1" * 32, "filled": "0"},
                       "down": {"state": "open", "id": "0x" + "a2" * 32, "hash": "0x" + "a2" * 32, "filled": "0"}}}


def settled_win(start: int, cid: str, redeem: str, settled_at: float, **extra) -> dict:
    """A settled BTC window won on its up side (10 bought), its claim in the state `redeem`."""
    slug = mk.slug_of("btc", start)
    return {"key": f"{slug}#0@0", "slug": slug, "coin": "btc", "start": start, "level": 0, "attempt": 0,
            "phase": "settled", "price": "0.49", "shares": "10", "condition_id": cid, "result": "up", "pnl": 5.1,
            "orders": {s: {"asset": f"{start}{i}", "state": "final", "id": f"{s}{start}", "hash": "",
                           "filled": "10" if s == "up" else "0"} for i, s in enumerate(mk.SIDES)},
            "redeem": redeem, "settled_at": settled_at, **extra}


def unsigned(start: int, signed: bool = False) -> dict:
    """A record as place_window writes it before the orders are signed ("placing", no hash); `signed`: as on_signed
    leaves it, the hashes written before the first byte is sent."""
    slug = mk.slug_of("btc", start)
    q = {"key": f"{slug}#0@0", "slug": slug, "coin": "btc", "start": start, "level": 0, "attempt": 0, "phase": "active",
         "reason": "", "price": "0.49", "shares": "10", "expiration": start - 30 + 60, "condition_id": "0xc2",
         "created": start - 3000,
         "orders": {s: {"asset": f"{start}{i}", "state": "placing", "id": "", "hash": "", "salt": 0, "filled": "0",
                        "error": "", "sent": start - 3000} for i, s in enumerate(mk.SIDES)}}
    if signed:
        for i, o in enumerate(q["orders"].values()):
            o.update(hash="0x" + f"{i + 1:02x}" * 32, salt=i + 1)
    return q


# ---------------------------------------------------------------- P1-1 (a): the console before the account is checked
class StartingTest(unittest.IsolatedAsyncioTestCase):
    async def held_start(self, identity: str) -> SimpleNamespace:
        """main.run() on a live ledger bound to `identity` (one record resting), PREOPEN_KEY_EXCLUSIVE=on, its exchange's
        start held at a gate (the SDK's client and keys made in the first seconds): the console is open meanwhile."""
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        db = str(Path(d.name) / "preopen.sqlite3")
        start = (int(time.time()) // 300 + 8) * 300   # 35-40 minutes on: within the range, its cancel time far
        q = resting(start)
        ledger = Ledger(db)
        ledger.put("identity", identity)
        ledger.save(q)
        ledger.close()
        x = PaperExchange(D("1000"))
        x.live = True
        theirs = Row("0x" + "b1" * 32, "777", "0xother", "BUY", D("0.30"), D("5"), D("0"), "LIVE")
        x.book[theirs.id] = theirs                     # an order of the key's own account, not the bot's
        entered, gate, swept = asyncio.Event(), asyncio.Event(), []

        async def start_():
            entered.set()
            await gate.wait()
        x.start = start_
        cancel_all = x.cancel_all

        async def sweep():
            swept.append(time.time())
            return await cancel_all()
        x.cancel_all = sweep
        consoles = []

        def console(*a, **kw):
            consoles.append(Console(*a, **kw))
            return consoles[-1]
        env = {**LIVE_ENV, "PREOPEN_DB": db, "PREOPEN_KEY_EXCLUSIVE": "on"}
        for p in (mock.patch.object(main, "LiveExchange", lambda s: x),
                  mock.patch.object(main, "PublicApi", lambda: FakePublic(Clock(time.time()))),
                  mock.patch.object(main.region, "check", region_allowed),
                  mock.patch.object(main, "Console", console)):
            p.start()
            self.addCleanup(p.stop)
        task = asyncio.create_task(main.run(config.from_env(env), env, {}, []))
        await asyncio.wait_for(entered.wait(), 5)
        e = consoles[0].engine

        async def finish():
            gate.set()
            if not task.done():
                for _ in range(500):   # the identity checked (blocked, or the loops running)
                    if e.blocked != getattr(eng, "STARTING", None) and e.started_at:
                        break
                    await asyncio.sleep(0.01)
                e.stop.set()
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 20)
        self.addAsyncCleanup(finish)
        return SimpleNamespace(console=consoles[0], engine=e, x=x, theirs=theirs, swept=swept, key=q["key"], db=db,
                               gate=gate, finish=finish)

    async def test_an_emergency_stop_before_the_check_cancels_nothing_of_another_account(self):
        """🛑, 撤 and 改绑 pressed in the seconds before run() has checked the account, with account B's key on account A's
        ledger. On b29ed44 the 🛑 cancelled every order of B (PREOPEN_KEY_EXCLUSIVE=on) and withdrew A's record, its
        cancels sent under B's key (the identity check came only after)."""
        s = await self.held_start(OTHER_ACCOUNT)
        c, e = s.console, s.engine
        await c.action({"action": "emergency"})
        withdrawn = await c.action({"action": "withdraw", "key": s.key})
        rebound = await c.action({"action": "rebind"})
        self.assertEqual(s.swept, [])                                     # was: B's orders all cancelled
        self.assertIn(s.theirs.id, s.x.book)
        self.assertEqual(e.ledger.rows[s.key]["phase"], "active")         # was: closing (暂停)
        self.assertTrue(e.paused)                                         # the 🛑's pause is kept
        self.assertIn("还没核对账户", withdrawn)
        self.assertIn("还没核对账户", rebound)                             # was: "账本和当前账户一致，不用改绑"
        await s.finish()
        self.assertIn("账本属于另一个账户", e.blocked)                     # the check then blocked it, as before
        after = Ledger(s.db)
        q = after.rows[s.key]
        after.close()
        self.assertEqual((q["phase"], q["orders"]["up"]["state"], q["orders"]["down"]["state"]), ("active", "open", "open"))

    async def test_a_switch_to_paper_before_the_check_is_not_made(self):
        """LIVE=off saved on the page in those seconds. On b29ed44 the switch withdrew under the key not checked yet (B's
        orders cancelled at once, A's record closed), saved LIVE=off and restarted the process."""
        s = await self.held_start(OTHER_ACCOUNT)
        ok, text = await s.console.change({"name": "LIVE", "value": "off", "confirm_live": True})
        self.assertFalse(ok)                                              # was: switched
        self.assertIn("还没核对账户", text)
        self.assertFalse(s.engine.restart)
        self.assertEqual(s.swept, [])
        self.assertEqual(s.engine.ledger.rows[s.key]["phase"], "active")
        self.assertNotIn("LIVE", config.load_overrides(config.control_path(s.db)))

    async def test_kept_a_pause_before_the_check_withdraws_once_the_account_is_known(self):
        """The same ⏸ on the ledger's own account: the pause is carried out by the first cancel pass after the check."""
        s = await self.held_start("paper")                                # the paper book's own account
        await s.console.action({"action": "pause"})
        s.gate.set()
        q = None
        for _ in range(500):
            q = s.engine.ledger.rows[s.key]
            if q["phase"] != "active":
                break
            await asyncio.sleep(0.01)
        self.assertEqual((q["phase"], q["reason"]), ("closing", "暂停"))
        self.assertEqual(s.engine.blocked, "")

    async def test_the_first_seconds_are_said_as_a_start_not_a_stop(self):
        """Till the check, the page and 🩺 say it is starting (no 改绑 button offered: the account is not known to be
        another's); once checked, the same as ever."""
        s = await self.held_start("paper")
        e = s.engine
        self.assertTrue(e.report()["starting"])
        self.assertIn("⏳ 程序正在启动，还没核对账户，过几秒再看", e.check_text())   # the verdict
        self.assertIn("⏳ 账本账户：程序正在启动", e.check_text())
        s.gate.set()
        for _ in range(500):
            if e.blocked != eng.STARTING:
                break
            await asyncio.sleep(0.01)
        self.assertFalse(e.report()["starting"])
        self.assertNotIn("程序正在启动", e.check_text())
        self.assertIn('$("rebindBtn").hidden = !!d.starting;', web.PAGE)
        self.assertIn('d.starting ? "启动中"', web.PAGE)


# ---------------------------------------------------------------- P1-1 (b): a rebind while the process stops
class StoppingTest(unittest.TestCase):
    def blocked_engine(self):
        e, clock, pub, x = make_engine()
        e.ledger.put("identity", OTHER_ACCOUNT)
        e.blocked = e.check_identity()
        self.assertIn("账本属于另一个账户", e.blocked)
        return e

    def test_a_rebind_once_the_stop_is_set_is_refused(self):
        """改绑 pressed while a blocked process stops (a deploy's SIGTERM: main.run still serves the console a few
        seconds). On b29ed44 it went through and set restart: main() execv'd the old code instead of exiting, the
        SIGTERM already received lost, and it traded under the rebound account till the platform's SIGKILL."""
        e = self.blocked_engine()
        e.stop.set()
        text = e.rebind()
        self.assertFalse(e.restart)                                       # was: True
        self.assertEqual(e.ledger.get("identity"), OTHER_ACCOUNT)
        self.assertIn("退出", text)

    def test_kept_a_rebind_of_a_running_blocked_process_goes_through(self):
        e = self.blocked_engine()
        self.assertIn("已改绑当前账户", e.rebind())
        self.assertTrue(e.restart)
        self.assertEqual(e.ledger.get("identity"), e.x.identity())


# ---------------------------------------------------------------- P1-1 (c): the Telegram reader
class TelegramReaderTest(unittest.IsolatedAsyncioTestCase):
    async def test_an_answer_that_is_not_a_list_does_not_end_the_reader(self):
        """getUpdates answered `true` (a proxy's answer, a changed API) instead of a list: on b29ed44 the loop over it
        raised, Telegram.commands() ended for good, unsaid (the sender went on), and no command was read again."""
        tg = Telegram("1:x", "5", admins=["5"])
        self.addAsyncCleanup(tg.close)
        handled = asyncio.Event()
        batches = [True, [{"update_id": 2, "message": {"message_id": 1, "chat": {"id": 5}, "from": {"id": 5},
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
        real_sleep = asyncio.sleep

        async def quick(seconds, *a, **kw):                               # the reader's wait before it reads again
            await real_sleep(0)
        with mock.patch("preopen.telegram.asyncio.sleep", quick):
            reader = asyncio.create_task(tg.commands(handle))
            try:
                await asyncio.wait_for(handled.wait(), 1)
            except asyncio.TimeoutError:
                self.fail(f"/status was never read: the reader ended ({reader.done() and reader.exception()!r})")
            finally:
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)


# ---------------------------------------------------------------- P1-2: a full disk at the start, the disk running low
class FullDiskStartTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_start_on_a_full_disk_reaches_the_cancel_loop(self):
        """A live start with archived wins waiting to be claimed again, the disk full: moving them back into the working
        set (restore_unclaimed) fails. On b29ed44 that error ended run() before the cancel loop, and every restart ended
        the same way (Railway restarting it for ever); the records' cancels never went out."""
        clock = Clock()
        x = PaperExchange(D("1000"), clock=clock)
        x.live = True
        e, clock, pub, _ = make_engine(settings(PREOPEN_MARKETS="btc"), clock=clock, exchange=x)
        now = e.now()
        e.save(settled_win(T0 - 4 * 86400, "0x" + "c3" * 32, "failed", T0 - 4 * 86400 + 400, redeem_error="relayer down"))
        self.assertEqual((e.ledger.archive_old(now), e.ledger.unclaimed_count()), (1, 1))
        reached = []

        async def cancel_loop():
            reached.append(e.now())
            e.stop.set()
        e.cancel_loop = cancel_loop
        with mock.patch.object(e.ledger, "restore_unclaimed", side_effect=DISK_FULL):
            try:
                await asyncio.wait_for(e.run(), 10)
            except sqlite3.Error as error:
                self.fail(f"run() ended on the full disk: {error}")       # was: OperationalError, before the cancel loop
        self.assertTrue(reached)
        self.assertIn("disk is full", e.write_error)                      # held, and said so
        self.assertEqual(e.ledger.unclaimed_count(), 1)                   # still listed: claimed after a later start


class DiskLowTest(unittest.IsolatedAsyncioTestCase):
    async def settle_once(self, e, free: int) -> None:
        e.ledger.size = lambda: (300 * 2**20, free)

        async def once(seconds):
            e.stop.set()
        e.sleep = once
        e.stop.clear()
        await e.settle_loop()

    async def test_the_disk_running_low_is_said_once_a_day(self):
        """The ledger keeps every record (the review reads them all): about 15 MB a day at 6 markets and 9 levels. On
        b29ed44 the disk running low was said only in 🩺 when asked; full, no new order could be recorded and the bot
        held (and a start with wins to claim again ended)."""
        e, clock, pub, x = make_engine()
        await self.settle_once(e, 400 * 2**20)
        said = [n for n in e.notes if "磁盘只剩" in n]
        self.assertEqual(len(said), 1)                                    # was: none
        self.assertIn("只剩 400 MB", said[0])
        clock.advance(3601)
        await self.settle_once(e, 390 * 2**20)
        self.assertEqual(len([n for n in e.notes if "磁盘只剩" in n]), 1)  # an hour on: not again
        clock.advance(86400)
        await self.settle_once(e, 380 * 2**20)
        self.assertEqual(len([n for n in e.notes if "磁盘只剩" in n]), 2)  # a day on: again

    async def test_kept_a_disk_with_room_is_not_said(self):
        e, clock, pub, x = make_engine()
        await self.settle_once(e, 5 * 2**30)
        self.assertEqual([n for n in e.notes if "磁盘只剩" in n], [])


# ---------------------------------------------------------------- P1-3: two reads of the claims close together
class ClaimsApartTest(unittest.IsolatedAsyncioTestCase):
    def owed(self, answer=None, gate: asyncio.Event | None = None):
        """A live engine owing two wins (one left for the website 10 minutes after it settled, one archived after six
        failed claims), the account's claimable positions answering `answer` (none)."""
        clock = Clock(T0 + 5 * 86400)
        x = PaperExchange(D("1000"), clock=clock)
        x.live = True
        x.redeem_problem = lambda: "没配 Relayer Key"

        async def claimable():
            if gate is not None:
                await gate.wait()
            return dict(answer or {})
        x.claimable = claimable
        e, clock, pub, _ = make_engine(settings(PREOPEN_MARKETS="btc"), clock=clock, exchange=x)
        now = e.now()
        manual = settled_win(int(now) // 300 * 300 - 3600, "0x" + "d1" * 32, "manual", now - 600, redeem_error="没配 Relayer Key")
        old = settled_win(T0, "0x" + "d2" * 32, "failed", T0 + 400, redeem_error="relayer down")
        e.save(manual, old)
        e.ledger.archive_old(now)
        self.assertEqual(e.ledger.unclaimed_count(), 1)
        return e, clock, manual

    async def test_two_empty_reads_seconds_apart_do_not_mark_the_wins_claimed(self):
        """The account's claimable positions read empty twice, 5 s apart (an empty spell of the data API). On b29ed44
        the second read took them for claimed elsewhere: redeem "done", the archived one off the unclaimed list, for
        good — 12-09 had made it two reads ten minutes apart, but any two reads counted."""
        e, clock, manual = self.owed()
        self.assertTrue(await e.read_claims())
        clock.advance(5)
        self.assertTrue(await e.read_claims())
        self.assertEqual(e.ledger.rows[manual["key"]]["redeem"], "manual")    # was: done
        self.assertEqual(e.ledger.unclaimed_count(), 1)                       # was: 0

    async def test_the_days_first_account_pass_just_after_a_read_does_not_confirm_it(self):
        """The way two reads come seconds apart: the day's first account pass (Beijing midnight) reads the claims with
        the cash whenever the last read was. Here the regular read was 5 s before it."""
        e, clock, manual = self.owed()
        self.assertTrue(await e.read_claims())                               # claims_pass, 23:59:55
        clock.advance(5)
        self.assertTrue(e.balance_due())                                     # 00:00: the day's record is due
        await e.account_once()
        self.assertEqual(e.ledger.rows[manual["key"]]["redeem"], "manual")    # was: done
        self.assertEqual(e.ledger.unclaimed_count(), 1)

    async def test_two_reads_under_way_at_once_do_not_confirm_each_other(self):
        """Both reads in flight together (the midnight pass and claims_pass), both answered by the same empty spell."""
        gate = asyncio.Event()
        e, clock, manual = self.owed(gate=gate)
        first = asyncio.create_task(e.read_claims())
        await asyncio.sleep(0)
        clock.advance(1)
        second = asyncio.create_task(e.read_claims())
        await asyncio.sleep(0)
        gate.set()
        self.assertEqual(await asyncio.gather(first, second), [True, True])
        self.assertEqual(e.ledger.rows[manual["key"]]["redeem"], "manual")    # was: done
        self.assertEqual(e.ledger.unclaimed_count(), 1)

    async def test_kept_two_empty_reads_ten_minutes_apart_mark_them_claimed(self):
        e, clock, manual = self.owed()
        self.assertTrue(await e.read_claims())
        clock.advance(eng.CLAIMS_EVERY_S)
        self.assertTrue(await e.read_claims())
        q = e.ledger.rows[manual["key"]]
        self.assertEqual((q["redeem"], q["redeem_tx"]), ("done", eng.CLAIMED_ELSEWHERE))
        self.assertEqual(e.ledger.unclaimed_count(), 0)

    async def test_kept_a_read_that_shows_it_held_starts_the_count_again(self):
        e, clock, manual = self.owed()
        self.assertTrue(await e.read_claims())                               # left out
        clock.advance(eng.CLAIMS_EVERY_S)
        e.x.claimable = lambda: asyncio.sleep(0, {"0x" + "d1" * 32: D("10"), "0x" + "d2" * 32: D("10")})
        self.assertTrue(await e.read_claims())                               # held
        clock.advance(eng.CLAIMS_EVERY_S)
        e.x.claimable = lambda: asyncio.sleep(0, {})
        self.assertTrue(await e.read_claims())                               # left out again: a first time
        self.assertEqual(e.ledger.rows[manual["key"]]["redeem"], "manual")
        self.assertEqual(e.ledger.unclaimed_count(), 1)


# ---------------------------------------------------------------- P2-4: orders a killed process had not signed
class UnsignedAtRestartTest(unittest.IsolatedAsyncioTestCase):
    def restarted(self, q: dict):
        x = PaperExchange(D("1000"), clock=Clock())
        x.live = True
        e, clock, pub, _ = make_engine(settings(PREOPEN_MARKETS="btc"), clock=x.clock, exchange=x)
        e.save(q)
        return e, clock

    async def test_orders_never_signed_are_not_taken_for_sent(self):
        """The process killed (an OOM, the platform's SIGKILL) between the record's write and the hashes' (the orders
        were being signed): nothing was sent, a hash being written before the first byte of an order goes. On b29ed44
        the restart took them for unknown: they counted as resting till their signed expiry (up to a day), so a switch
        to paper trading was refused and its level not quoted again, and at the expiry they were said unverifiable."""
        e, clock = self.restarted(unsigned(T0 + 3 * 3600))
        e.take_over()
        q = e.ledger.rows[unsigned(T0 + 3 * 3600)["key"]]
        self.assertEqual({o["state"] for o in q["orders"].values()}, {"not_sent"})   # was: unknown
        self.assertEqual(e.may_rest(), 0)                                 # was: 2 (a switch to paper refused)
        await e.reconcile_pass()
        self.assertEqual(q["phase"], "closed")                            # its level free to be quoted again
        self.assertEqual(await e.withdraw_all("切换到模拟盘", deadline_s=1), 0)

    async def test_kept_orders_signed_before_the_stop_are_looked_for(self):
        e, clock = self.restarted(unsigned(T0 + 3 * 3600, signed=True))
        e.take_over()
        q = e.ledger.rows[unsigned(T0 + 3 * 3600)["key"]]
        self.assertEqual({o["state"] for o in q["orders"].values()}, {"unknown"})     # may rest: looked for by hash
        self.assertEqual(e.may_rest(), 2)


# ---------------------------------------------------------------- P3-5: the example environment
class EnvExampleTest(unittest.TestCase):
    def lines(self) -> dict[str, str]:
        path = ROOT / ".env.example"
        if not path.exists():   # the image copies main.py, preopen and tests only (12-09: railway.json read there failed the build)
            self.skipTest(".env.example is not in the image")
        text = path.read_text(encoding="utf-8")
        return {line.split("=", 1)[0]: line for line in text.splitlines() if "=" in line and not line.startswith("#")}

    def test_the_relayer_address_is_not_called_optional(self):
        """Filled without it, the Relayer key stops every start (config: the two together or neither)."""
        line = self.lines()["POLY_RELAYER_API_KEY_ADDRESS"]
        self.assertNotIn("可选", line)                                    # was: 可选
        with self.assertRaises(config.ConfigError):
            config.from_env({"POLY_RELAYER_API_KEY": "k" * 20})

    def test_the_deeper_levels_allowed_are_the_codes(self):
        line = self.lines()["PREOPEN_LEVELS"]
        self.assertIn(f"最多再 {config.MAX_LEVELS - 1} 档", line)          # was: 最多再 7 档


if __name__ == "__main__":
    unittest.main()

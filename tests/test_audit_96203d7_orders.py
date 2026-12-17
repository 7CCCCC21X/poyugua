"""96203d7 audit, the orders (groups B and D: the sends judged refused and their reads, reading what an order bought,
placing, claiming and settling): each finding that held, with its case. Each case fails on 96203d7, but the one whose
name says "kept": what a fix must not take away, true there too."""
import asyncio
import json
import sqlite3
import tempfile
import types
import unittest
from decimal import Decimal as D
from pathlib import Path
from unittest import mock

from helpers import T0, Clock, drain, make_engine, settings, tick

from preopen import config
from preopen import engine as eng
from preopen import markets as mk
from preopen.console import Console
from preopen.exchange import OrderSpec, PaperExchange, Placed, Row
from preopen.ledger import Ledger

try:
    import test_exchange as tx   # the SDK's fakes (it is in the image; a light checkout without it skips those cases)
except unittest.SkipTest:
    tx = None

ENV = {"PREOPEN_MARKETS": "btc,eth", "PREOPEN_AHEAD_MINUTES": "60"}
KEY = "0x" + "11" * 32
GHOST_UP, GHOST_DOWN = "0x" + "aa" * 32, "0x" + "bb" * 32   # live hashes are random (paper's are 0x00..01, 0x00..02)


def quotes(e, slug=None):
    return sorted((q for q in e.ledger.rows.values() if slug is None or q["slug"] == slug),
                  key=lambda q: (q["start"], q["coin"], q["level"], q["attempt"]))


def bought_by(ledger, h):
    """What the ledger's records say the order `h` bought."""
    return sum((D(o.get("filled") or 0) for q in ledger.rows.values() for o in q["orders"].values()
                if o.get("id") == h), D(0))


async def placed(e, pub, coin="btc", start=T0 + 1800):
    """A window listed and quoted: its one record, both orders resting."""
    m = pub.list_window(coin, start)
    await e.account_once()
    await e.discover()
    await drain(e)
    (q,) = quotes(e, m["slug"])
    assert all(o["state"] == "open" for o in q["orders"].values()), q
    return m, q


async def ghosted(e, pub, x, start=T0 + 1800):
    """A level whose two sends were answered 429 (judged not processed): both ghosts, each with its record's copy. The
    market and the up side's hash."""
    m = pub.list_window("btc", start)
    for side in mk.SIDES:
        x.reject[f"{m['slug']}#0@0/{side}"] = ("not_sent", "rate_limited")
    await e.account_once()
    await e.discover()
    await drain(e)
    return m, next(h for h, g in e.ghosts.items() if g["side"] == "up")


def rested(x, m, h, bought):
    """The up order judged refused was processed after all: it rests, `bought` shares of it filled."""
    x.book[h] = Row(h, "tok-up", m["conditionId"], "BUY", D("0.49"), D("10"), D(bought), "LIVE")


def lists_without(x, hidden):
    """open_orders() that leaves `hidden` out (a list read page by page while orders come and go)."""
    real = x.open_orders

    async def open_orders():
        return [r for r in await real() if r.id not in hidden]
    return open_orders


async def trades_down(condition_id):
    raise RuntimeError("GET /data/trades: 502 Bad Gateway")


def settled_win(start, cid, redeem="pending", settled_at=None, **extra):
    """A settled window won on its up side (10 bought), its claim in the state `redeem`."""
    slug = mk.slug_of("btc", start)
    return {"key": f"{slug}#0@0", "slug": slug, "coin": "btc", "start": start, "level": 0, "attempt": 0,
            "phase": "settled", "price": "0.49", "shares": "10", "condition_id": cid, "result": "up", "pnl": 5.1,
            "orders": {s: {"asset": f"{start}{i}", "state": "final", "id": f"{s}{start}", "hash": "",
                           "filled": "10" if s == "up" else "0"} for i, s in enumerate(mk.SIDES)},
            "redeem": redeem, "settled_at": start + 400 if settled_at is None else settled_at, **extra}


class Answering(PaperExchange):
    """The paper book, with chosen sides' answers rewritten (and their orders taken off the paper book)."""

    def __init__(self, *a, rewrite=None, **k):
        super().__init__(*a, **k)
        self.rewrite = rewrite or {}   # side -> fn(Placed) -> Placed

    async def place(self, specs, on_signed=None):
        out = []
        for r in await super().place(specs, on_signed):
            fn = self.rewrite.get(r.ref.rsplit("/", 1)[1])
            if fn is not None:
                self.book.pop(r.order_id, None)
                r = fn(r)
            out.append(r)
        return out


class DownNotReady(PaperExchange):
    """Every down order refused as "invalid token id" (a token the CLOB does not know yet)."""

    async def place(self, specs, on_signed=None):
        out = []
        for r in await super().place(specs, on_signed):
            if r.ref.endswith("/down"):
                self.book.pop(r.order_id, None)
                r = Placed(r.ref, "rejected", code="token_not_ready", message="invalid token id", hash=r.hash,
                           salt=r.salt)
            out.append(r)
        return out


class ClaimsAnswer(PaperExchange):
    """The paper book, with the account's claimable positions answered as given."""

    def __init__(self, *a, answer=None, **k):
        super().__init__(*a, **k)
        self.answer = answer

    async def claimable(self):
        return self.answer


class ClaimsMade(PaperExchange):
    """The paper book as a live account: each claim's market and positions written down."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.live = True
        self.claims = []

    async def redeem(self, condition_id, positions=None):
        self.claims.append((condition_id, positions))
        return "0xtx"


class SlowClaim(PaperExchange):
    """A claim that waits for its transaction (LiveExchange.redeem waits up to 180 s)."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.live = True
        self.entered = []

    async def redeem(self, condition_id, positions=None):
        self.entered.append(condition_id)
        await asyncio.sleep(180)
        return "0xtx"


# ---------------------------------------------------------------- the sends judged refused (ghosts) and their reads
class GhostSwitchTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_switch_to_paper_waits_for_a_rested_ghosts_read(self):
        """A send judged refused (a 429) rested and bought 3 shares; its cancel by hash was answered, its read in
        flight. On 96203d7 the switch to paper did not wait for that read: the restart's exit cancelled it and the paper
        start never reads the live ledger, so the 3 shares were in no record."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        db = str(d / "preopen.sqlite3")
        ledger = Ledger(db)
        self.addCleanup(ledger.close)
        x = PaperExchange(D("1000"), clock=Clock())
        x.live = True
        live = config.from_env({**ENV, "LIVE": "on", "POLY_PRIVATE_KEY": KEY, "PREOPEN_DB": db})
        e, clock, pub, x = make_engine(live, exchange=x, clock=x.clock, ledger=ledger)
        m, hu = await ghosted(e, pub, x)
        rested(x, m, hu, "3")
        gate = asyncio.Event()
        real = x.order

        async def slow_order(oid):   # the ghost's GET comes back 50 ms into the switch
            await gate.wait()
            return await real(oid)
        x.order = slow_order
        asyncio.get_running_loop().call_later(0.05, gate.set)
        c = Console(e, {**ENV, "POLY_PRIVATE_KEY": KEY, "PREOPEN_DB": db}, d / "c.json", {})
        ok, text = await c.change({"name": "LIVE", "value": "off", "confirm_live": True})
        self.assertTrue(ok, text)
        self.assertEqual(bought_by(e.ledger, hu), D(3))                   # was 0: switched with the read in flight
        await e.wind_down([])                                             # the restart's exit
        again = Ledger(db)
        self.addCleanup(again.close)
        self.assertEqual(bought_by(again, hu), D(3))                      # in the live ledger's file


class GhostAtTheStartTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_read_in_flight_at_the_start_keeps_its_fills(self):
        """An answered ghost's read was in flight when its window started. On 96203d7 the pass at the start dropped
        every ghost, this one too, and the read that came back with 3 bought found nothing to restore."""
        e, clock, pub, x = make_engine()
        start = T0 + 1800
        m, hu = await ghosted(e, pub, x, start)
        rested(x, m, hu, "3")
        clock.t = start - 2
        gate = asyncio.Event()
        real = x.order

        async def slow_order(oid):
            await gate.wait()
            return await real(oid)
        x.order = slow_order
        await e.ghost_pass(clock.t, wait=False)                           # cancelled by hash: answered; the read starts
        self.assertEqual(e.ghosts[hu].get("answered"), "canceled")
        clock.t = start + 1
        await e.ghost_pass(clock.t, wait=False)                           # the start passed, its read in flight
        gate.set()
        await e.ghost_reader                                              # the read comes back: 3 bought
        self.assertEqual(bought_by(e.ledger, hu), D(3))                   # was 0: dropped


class GhostWithoutRecordTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_cancelled_ghost_without_a_record_is_read_from_the_trades(self):
        """A ghost whose cancel by hash was answered "canceled" (so it rested) and whose GET finds no record. On 96203d7
        it was dropped unread and unsaid, though its market's trades showed 3 bought."""
        e, clock, pub, x = make_engine()
        m, hu = await ghosted(e, pub, x)
        rested(x, m, hu, "3")
        real = x.order

        async def no_record(oid):   # the CLOB has no record of it now
            return None if oid == hu else await real(oid)
        x.order = no_record
        clock.advance(6)
        await e.ghost_pass(clock.t)
        self.assertEqual(bought_by(e.ledger, hu), D(3))                   # was 0
        self.assertTrue(any("成交 3 份" in text for _, text in e.errors), list(e.errors))   # and said


class GhostPairTest(unittest.IsolatedAsyncioTestCase):
    async def test_both_sides_restored_count_each_fill_once(self):
        """Both sides of a level judged refused (a 429), both rested and filled (3 up, 4 down). On 96203d7 each came
        back as a record of its own carrying the other side's hash, and the settlement read that hash's trades into it
        as well: every fill was counted twice."""
        e, clock, pub, x = make_engine()
        start = T0 + 1800
        m, _ = await ghosted(e, pub, x, start)
        rename = {next(h for h, g in e.ghosts.items() if g["side"] == s): new for s, new in (("up", GHOST_UP),
                                                                                            ("down", GHOST_DOWN))}
        for h, g in list(e.ghosts.items()):                               # the same ghosts under live-looking hashes
            for o in g["record"]["orders"].values():
                o["hash"] = rename.get(o["hash"], o["hash"])
            e.ghosts[rename[h]] = e.ghosts.pop(h)
        for h, side, bought in ((GHOST_UP, "up", "3"), (GHOST_DOWN, "down", "4")):
            x.book[h] = Row(h, f"tok-{side}", m["conditionId"], "BUY", D("0.49"), D("10"), D(0), "LIVE")
            x.fill(h, D(bought))
        clock.advance(6)
        await e.ghost_pass(clock.t)                                       # cancelled by hash, read, restored
        mine = quotes(e, m["slug"])
        clock.t = start + mk.period_of("btc") + 61
        pub.results[m["slug"]] = {**m, "closed": True, "outcomePrices": '["1", "0"]'}
        await e.settle_pass()
        self.assertEqual((sum(D(q["orders"]["up"]["filled"]) for q in mine),
                          sum(D(q["orders"]["down"]["filled"]) for q in mine)), (D(3), D(4)))   # was 6, 8


# ---------------------------------------------------------------- reading what an order bought
class NoRecordTradesDownTest(unittest.IsolatedAsyncioTestCase):
    async def test_unreadable_trades_are_read_again_till_they_say_what_it_bought(self):
        """An order off the book with no record at the CLOB, its market's trades unreadable. On 96203d7 it was given up
        after six failures, long before its signed expiry: final at nothing bought, marked unverified, never read
        again, and its other side left resting alone till the cancel time."""
        e, clock, pub, x = make_engine()
        m, q = await placed(e, pub)
        up, down = q["orders"]["up"], q["orders"]["down"]
        x.book.pop(up["id"])                     # off the book (part eaten, then cancelled elsewhere): no record of it
        x.fills = trades_down
        for _ in range(40):                      # 13 minutes of passes; the cancel time still a quarter of an hour off
            clock.advance(20)
            await e.account_once()
            await e.reconcile_pass()
            await e.cancel_pass()
        self.assertLess(clock.t, q["start"] - e.s.cancel_s)
        self.assertEqual(up["state"], "gone")                             # was: final, unverified
        self.assertFalse(up.get("unverified"))
        self.assertGreater(int(up.get("trade_tries") or 0), 0)
        self.assertGreater(float(up.get("retry") or 0), clock.t)          # read again later
        self.assertEqual((q["phase"], down["state"]), ("active", "open"))   # the other side rests, to pair it
        self.assertIn(down["id"], x.book)

        async def trades(condition_id):          # the trades read again: it bought 3 of its 10
            return {up["id"]: D("3")}
        x.fills = trades
        for _ in range(10):
            if up["state"] != "gone":
                break
            clock.t = max(clock.t, float(up.get("retry") or 0)) + 1
            await e.account_once()
            await e.reconcile_pass()
        self.assertEqual((up["state"], up.get("by_trades"), D(up["filled"])), ("final", True, D(3)))
        self.assertEqual(q["phase"], "closing")  # short of its size before the cancel time: the window withdrawn
        await e.cancel_pass()
        self.assertNotIn(down["id"], x.book)


class TradeTriesTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_trades_fallback_gets_retries_of_its_own(self):
        """An order eaten whole, past its signed expiry, whose record could not be read six times. On 96203d7 the
        trades read that follows shared that count: one failure of it ended the order at the 0 its snapshot knew,
        unverified."""
        e, clock, pub, x = make_engine()
        m, q = await placed(e, pub)
        up = q["orders"]["up"]
        x.fill(up["id"], D("10"))                # eaten whole: off the book, 10 bought (the trades know it)
        up.update(state="gone", gone=clock.t, read_at=clock.t)
        clock.t = float(q["expiration"]) + 10    # past its signed expiry

        async def order_fails(oid):
            raise RuntimeError("GET /data/order: 502 Bad Gateway")
        x.order = order_fails
        calls = []
        real_fills = x.fills

        async def fills_once_down(condition_id):   # one trades failure, then they read fine
            calls.append(clock.t)
            if len(calls) == 1:
                raise RuntimeError("GET /data/trades: 502 Bad Gateway")
            return await real_fills(condition_id)
        x.fills = fills_once_down
        for _ in range(12):
            if up["state"] == "gone":
                clock.t = max(clock.t, float(up.get("retry") or 0)) + 1
                await e.read_final(q, "up")
        self.assertEqual((up["state"], D(up["filled"]), bool(up.get("unverified"))), ("final", D(10), False))   # was 0


class TradesCacheTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_fill_during_the_request_is_not_taken_from_the_cache(self):
        """Order B filled 4 and left the book while order A's read of the market's trades was in flight. On 96203d7 the
        cache was stamped when that read came back, so B's read a second later took it for fresh and missed B's fill."""
        e, clock, pub, x = make_engine()
        cid = "0xcond"
        server = {"0xA": D("10")}                # the account's trades as the server lists them
        gate = asyncio.Event()

        async def fills(condition_id):
            seen = dict(server)                  # the listing is taken when the request is served...
            await gate.wait()                    # ...and arrives later
            return seen
        x.fills = fills
        first = asyncio.create_task(e.trades_of(cid, since=clock.t - 5))   # order A's final read
        await asyncio.sleep(0)
        clock.advance(1)
        server["0xB"] = D("4")                   # B fills and leaves the book while A's read is in flight
        gone_b = clock.t
        clock.advance(1)
        gate.set()
        await first
        got = await e.trades_of(cid, since=gone_b)   # B's final read
        self.assertEqual(got.get("0xB"), D("4"))                          # was None


class MissingAcrossRestartTest(unittest.IsolatedAsyncioTestCase):
    async def test_kept_a_list_without_it_on_each_side_of_a_restart_is_not_two_in_a_row(self):
        """Kept: the mark of one list without an order is kept across a restart, and the new process's first list that
        has the order clears it: one more list without it later leaves it resting, not gone."""
        e, clock, pub, x = make_engine()
        m, q = await placed(e, pub)
        up = q["orders"]["up"]["id"]
        x.open_orders = lists_without(x, {up})
        clock.advance(10)
        await e.account_once()                                            # the last list before the restart: missing
        self.assertIn("missing", q["orders"]["up"])
        e2, *_ = make_engine(ledger=e.ledger, clock=clock, exchange=x, public=pub)   # the restart (a deploy)
        q2 = e2.ledger.rows[q["key"]]
        del x.open_orders                                                 # the first list after it has it again
        clock.advance(60)
        await e2.account_once()
        self.assertEqual(q2["orders"]["up"]["state"], "open")
        self.assertNotIn("missing", q2["orders"]["up"])
        x.open_orders = lists_without(x, {up})
        clock.advance(10)
        await e2.account_once()                                           # one list without it: missing only
        self.assertEqual(q2["orders"]["up"]["state"], "open")


class GoneAgainTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_new_gone_starts_its_read_backoff_afresh(self):
        """An order once taken off the book by two lists that missed it (its reads failed four times, then found it
        resting), and off the book for real later. On 96203d7 the new "gone" kept the old read count: its first failed
        read waited the 120 s cap instead of 15 s."""
        e, clock, pub, x = make_engine()
        m, q = await placed(e, pub)
        up = q["orders"]["up"]
        real_order, failing = x.order, {"on": False}

        async def order(oid):
            if failing["on"]:
                raise RuntimeError("GET /data/order: 502")
            return await real_order(oid)
        x.order = order
        x.open_orders = lists_without(x, {up["id"]})   # the first time: two lists miss it while it rests
        for _ in range(2):
            clock.advance(10)
            await e.account_once()
        self.assertEqual(up["state"], "gone")
        failing["on"] = True
        for _ in range(4):
            clock.t = max(clock.t, float(up.get("retry") or 0), float(up.get("read_at") or 0)) + 1
            await e.reconcile_pass()
        failing["on"] = False
        clock.t = float(up["retry"]) + 1
        await e.reconcile_pass()
        self.assertEqual(up["state"], "open")
        del x.open_orders                        # the second time (hours later): it really leaves the book
        x.cancel_elsewhere([up["id"]])
        for _ in range(2):
            clock.advance(10)
            await e.account_once()
        self.assertEqual(up["state"], "gone")
        failing["on"] = True
        clock.advance(eng.FINAL_DELAY_S + 1)
        await e.reconcile_pass()                 # its first final read fails
        self.assertLessEqual(float(up["retry"]) - clock.t, eng.RETRY_S)   # was the 120 s cap


class GoneAtTheCancelTimeTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_gone_order_still_resting_is_cancelled_at_the_cancel_time(self):
        """Two lists left out an order that rested, 30 s before its cancel time, and its reads failed. On 96203d7 only
        open orders were cancelled at the cancel time and the reads' backoff ran past it: the order rested on."""
        e, clock, pub, x = make_engine()
        m, q = await placed(e, pub)
        up = q["orders"]["up"]["id"]
        cancel_at = q["start"] - e.s.cancel_s
        clock.t = cancel_at - 30
        x.open_orders = lists_without(x, {up})   # two lists in a row leave it out while it rests
        await e.account_once()
        clock.advance(5)
        await e.account_once()
        del x.open_orders
        self.assertEqual(q["orders"]["up"]["state"], "gone")
        real_order = x.order

        async def order(oid):                    # its final read fails (502s) till 25 s past the cancel time
            if clock.t < cancel_at + 25:
                raise RuntimeError("GET /data/order: 502")
            return await real_order(oid)
        x.order = order
        while clock.t < cancel_at + 20:
            clock.advance(1)
            await e.reconcile_pass()
            await e.cancel_pass()
        self.assertNotIn(up, x.book)                                      # was: resting past its cancel time

    async def test_kept_orders_cancelled_at_their_cancel_time_are_cancelled_once(self):
        """The case above is for orders the lists judged off the book. Orders the bot cancelled itself, the exchange
        answering "canceled", are off the book: the passes after the cancel time do not cancel them a second time (the
        first version of that fix did, each one, taking twice the cancel rate at the cancel times)."""
        e, clock, pub, x = make_engine()
        m, q = await placed(e, pub)
        ids = sorted(o["id"] for o in q["orders"].values())
        clock.t = q["start"] - e.s.cancel_s
        await e.cancel_pass()                    # due: both cancelled, answered "canceled"
        self.assertEqual({o["state"] for o in q["orders"].values()}, {"gone"})
        for _ in range(5):
            clock.advance(0.2)
            await e.cancel_pass()
        self.assertEqual(sorted(i for c in x.cancel_calls for i in c if i in ids), ids)   # each once

    async def test_kept_an_order_cancelled_just_before_its_cancel_time_is_not_cancelled_again_there(self):
        """The same for one cancelled a few seconds before its cancel time (a settings change), its record not read
        yet when the cancel time comes."""
        e, clock, pub, x = make_engine()
        m, q = await placed(e, pub)
        ids = sorted(o["id"] for o in q["orders"].values())
        cancel_at = q["start"] - e.s.cancel_s
        clock.t = cancel_at - 3
        e.close(q, "改参", free=True)
        await e.cancel_pass()
        self.assertEqual({o["state"] for o in q["orders"].values()}, {"gone"})
        while clock.t < cancel_at + 2:
            clock.advance(0.5)
            await e.cancel_pass()
        self.assertEqual(sorted(i for c in x.cancel_calls for i in c if i in ids), ids)   # each once


class HungReadsTest(unittest.IsolatedAsyncioTestCase):
    async def test_reads_that_hang_do_not_starve_the_other_markets(self):
        """The final reads of the two earliest windows' orders hang past a reconcile pass's budget. On 96203d7 they were
        cut off unstamped and took all four slots again at every pass: another market's orders were never read."""
        e, clock, pub, x = make_engine()
        slugs = [pub.list_window(coin, start)["slug"] for coin, start in
                 (("btc", T0 + 600), ("btc", T0 + 900), ("eth", T0 + 1800))]
        await e.account_once()
        await e.discover()
        await drain(e)
        qs = [quotes(e, slug)[0] for slug in slugs]
        for q in qs:
            for o in q["orders"].values():
                o.update(state="gone", gone=clock.t - 10, read_at=clock.t - 5)
        hang = {o["id"] for q in qs[:2] for o in q["orders"].values()}   # the four earliest
        eth = qs[2]
        x.cancel_elsewhere([o["id"] for o in eth["orders"].values()])
        real_order = x.order

        async def order(oid):
            if oid in hang:
                await asyncio.Event().wait()     # a GET that does not come back within the pass
            return await real_order(oid)
        x.order = order
        with mock.patch.object(eng, "RECONCILE_BUDGET_S", 0.1):
            for _ in range(5):
                clock.advance(1)
                await e.reconcile_pass()
        self.assertEqual([o["state"] for o in eth["orders"].values()], ["final", "final"])   # was: gone, never read


class BusyCancelTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_withdrawal_keeps_asking_an_unknown_order_answered_busy(self):
        """An order of unknown state (its placement's answer lost) that rests, its cancel by hash answered "matching
        engine is busy". On 96203d7 any refusal counted as an answer: the withdrawal (the exit) asked once and
        stopped."""
        e, clock, pub, x = make_engine()
        m, q = await placed(e, pub)
        up = q["orders"]["up"]
        h = up["hash"]
        up.update(state="unknown", id="", unknown_at=clock.t)   # its answer was lost; it rests (it is in x.book)
        e.by_id.pop(h, None)
        asked = []
        real_cancel = x.cancel

        async def cancel(ids):
            asked.extend(i for i in ids if i == h)
            r = await real_cancel([i for i in ids if i != h])
            if h in ids:
                r.not_canceled[h] = "matching engine is busy, please retry"
            return r
        x.cancel = cancel
        with mock.patch.object(eng, "WITHDRAW_PAUSE_S", 0.02):
            await e.withdraw_all("程序退出", deadline_s=0.3)
        self.assertGreater(len(asked), 1)                                 # was 1


class UnverifiedGapTest(unittest.IsolatedAsyncioTestCase):
    async def test_an_unexplained_gap_stays_unverified(self):
        """A side kept unverified at 5 shares bought, its trades listing 3 and no failed trade to explain the rest. On
        96203d7 the settlement's check marked it verified all the same, at 5."""
        e, clock, pub, x = make_engine()
        start = T0 + 1800
        m, q = await placed(e, pub, start=start)
        up = q["orders"]["up"]
        x.fill(up["id"], D("3"))                 # the trades list 3
        up.update(state="final", unverified=True, filled="5", note="最终记录和成交记录都读不到，按已知成交")
        q["orders"]["down"].update(state="final", filled="5")
        q.update(phase="closed", closed_at=clock.t)
        e.save(q)
        clock.t = start + mk.period_of("btc") + 61
        pub.results[m["slug"]] = {**m, "closed": True, "outcomePrices": '["1", "0"]'}
        await e.settle_pass()
        self.assertTrue(up.get("unverified") or D(up["filled"]) == D(3), up)   # was: 5, verified


class BoundedTradesTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_429_on_the_bounded_read_is_raised_not_answered_with_the_whole_history(self):
        """The account's trades between two times answered 429. On 96203d7 any failure there fell back to the account's
        whole trade history, read unbounded."""
        if tx is None:
            self.skipTest("polymarket-client is not installed")
        from polymarket import RateLimitError
        x, c = tx.live()
        calls = []

        def list_account_trades(**kw):
            calls.append(kw)
            if kw:
                raise RateLimitError("slow down", retry_after=5)
            return tx._Paginator([])
        c.list_account_trades = list_account_trades
        with self.assertRaises(RateLimitError):                           # was: answered with the whole history
            await x.account_trades(after=T0, before=T0 + 86400)
        self.assertNotIn({}, calls)


# ---------------------------------------------------------------- placing
class UnsignedSideTest(unittest.IsolatedAsyncioTestCase):
    async def place_with_down_failing(self, error):
        x, c = tx.live()
        real = c.create_limit_order

        async def create(**kw):
            if kw["asset_id"] == str(10**70 + 1):   # the first level's down side (tx.pairs: q0/up, q0/down)
                raise error
            return await real(**kw)
        c.create_limit_order = create
        c.answers = [[tx.accepted("0x" + "01" * 32)]]
        return c, await x.place(tx.pairs(2))

    async def test_a_side_refused_at_signing_does_not_send_the_other_alone(self):
        """A level's down order refused at signing (its expiration too near). On 96203d7 its up order was POSTed alone:
        a one-sided quote."""
        if tx is None:
            self.skipTest("polymarket-client is not installed")
        from polymarket import UserInputError
        too_near = UserInputError("expiration must be at least 180 seconds in the future.")
        c, out = await self.place_with_down_failing(too_near)
        self.assertEqual(c.posted, [])                                    # was: the up order
        self.assertEqual(out[0].status, "not_sent")

    async def test_a_side_whose_market_could_not_be_read_does_not_send_the_other_alone(self):
        """A level's down order not signed (its market's metadata could not be read). On 96203d7 its up order was POSTed
        alone: a one-sided quote."""
        if tx is None:
            self.skipTest("polymarket-client is not installed")
        from polymarket import UnexpectedResponseError
        c, out = await self.place_with_down_failing(UnexpectedResponseError("metadata read failed"))
        self.assertEqual(c.posted, [])                                    # was: the up order
        self.assertEqual(out[0].status, "not_sent")


class LateSendTest(unittest.IsolatedAsyncioTestCase):
    async def test_an_order_too_near_its_expiry_is_not_sent(self):
        """Orders signed in time that reach the sender with less than the CLOB's 180 s left before their expiry (a long
        queue, a slow bucket). On 96203d7 they were POSTed all the same, to be refused "invalid expiration": a refusal
        that holds new orders on every market."""
        if tx is None:
            self.skipTest("polymarket-client is not installed")
        x, c = tx.live()
        clock = Clock()
        x.now = clock                            # the engine's clock (Engine sets it; the adapter alone checks nothing)
        posted = []

        async def post_orders(orders):
            posted.extend(o.token_id for o in orders)
            return [tx.accepted("0x" + format(len(posted) - len(orders) + i + 1, "064x")) for i in range(len(orders))]
        c.post_orders = post_orders
        specs = [OrderSpec(ref=f"{w}/{side}", asset=str(10**70 + 2 * n + i), price=D("0.49"), size=D("10"),
                           expiration=int(clock.t) + ahead)
                 for n, (w, ahead) in enumerate((("late", 100), ("timely", 3600))) for i, side in enumerate(mk.SIDES)]
        out = await x.place(specs)
        self.assertEqual(posted, [s.asset for s in specs[2:]])            # was: the late ones too
        self.assertEqual([(r.status, r.code, r.sent) for r in out[:2]], [("not_sent", "too_late", False)] * 2)
        self.assertEqual([r.status for r in out[2:]], ["open", "open"])


class HashWriteFailsTest(unittest.IsolatedAsyncioTestCase):
    async def test_orders_never_sent_do_not_become_ghosts(self):
        """The write of the signed orders' hashes failed (disk I/O), so nothing was sent. On 96203d7 those orders were
        taken for sends judged refused (ghosts), cancelled by hash and read as if they might rest."""
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"))
        pub.list_window("btc", T0 + 1800)
        await e.account_once()
        await e.discover()
        real, calls = e.ledger.save_many, []

        def flaky(qs):
            calls.append(len(qs))
            if len(calls) == 2:                  # the placement's second write: the hashes from on_signed
                raise sqlite3.OperationalError("disk I/O error")
            return real(qs)
        e.ledger.save_many = flaky
        await drain(e)
        self.assertEqual(x.placed, [])
        self.assertEqual(e.ghosts, {})                                    # was: both orders


class TimedOutBackoffTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_sides_timed_out_wait_outlasts_the_other_sides_token_retry(self):
        """One side refused "invalid token id" (tried again in half a second), the other "order timed out" for this
        window alone (20 s). On 96203d7 the window was tried again after the half second: the 20 s wait was dropped."""
        clock = Clock()
        x = Answering(D("1000"), clock=clock, rewrite={
            "up": lambda r: Placed(r.ref, "rejected", code="token_not_ready", message="invalid token id", hash=r.hash,
                                   salt=r.salt),
            "down": lambda r: Placed(r.ref, "not_sent", code="timed_out", message="order timed out", hash=r.hash,
                                     salt=r.salt, wait=20.0, alone=True)})
        e, clock, pub, _ = make_engine(settings(PREOPEN_MARKETS="btc"), clock=clock, exchange=x)
        m = pub.list_window("btc", T0 + 1800)
        await e.account_once()
        await e.discover()
        hold = await e.process(m["slug"])
        self.assertGreaterEqual(hold.retry, 20.0)                         # was 0.5


class TimeoutsOverflowTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_1025th_timeout_in_a_row_keeps_the_resting_orders_id(self):
        """One more "order timed out" after 1024 in a row. On 96203d7 the backoff's 2 ** n overflowed a float once the
        POST was answered: place() raised, and the id of the order that did rest was lost."""
        if tx is None:
            self.skipTest("polymarket-client is not installed")
        from polymarket.models.clob.order_response import RejectedOrder
        x, c = tx.live()
        x._timeouts = 1024
        c.answers = [[RejectedOrder(code="unknown", message="order timed out"), tx.accepted("0x" + "02" * 32)]]
        out = await x.place(tx.specs(2))                                  # was: OverflowError
        self.assertEqual((out[1].status, out[1].order_id), ("open", "0x" + "02" * 32))


class StuckHalfTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_known_sides_book_does_not_queue_it_again(self):
        """A window watched as stuck: its up order rested, its down token not known to the CLOB yet ("invalid token
        id"). On 96203d7 a bid resting on its up book alone queued it again while the down side was still unknown."""
        clock = Clock()
        x = DownNotReady(D("1000"), clock=clock)
        e, clock, pub, _ = make_engine(settings(PREOPEN_MARKETS="btc"), clock=clock, exchange=x)
        m = pub.list_window("btc", T0 + 1800)
        await e.account_once()
        await e.discover()
        slug = m["slug"]
        listing = e.listings[slug]
        await drain(e)                                                    # up rests, down refused: watched at once
        self.assertIn(slug, e.stuck)
        e.listings[slug] = listing                                        # read afresh by the next poll
        while not e.queue.empty():
            e.queue.get_nowait()
        e.queued.clear()
        for h in e.timers.values():
            h.cancel()
        e.timers.clear()
        await e.stuck_pass()                                              # up empty (its order withdrawn), down empty
        self.assertNotIn(slug, e.queued)
        pub.books[listing.up] = {"bids": [{"price": "0.49", "size": "10"}], "asks": []}   # someone rests on up only
        await e.stuck_pass()
        self.assertNotIn(slug, e.queued)                                  # was: queued again


class DeepAheadLoweredTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_deep_level_out_of_its_new_range_is_withdrawn(self):
        """PREOPEN_DEEP_AHEAD_MINUTES lowered to 10 while a window 50 minutes ahead rested two levels deep. On 96203d7
        the check of the resting records against the new settings ignored the deep range: the second level rested on."""
        e, clock, pub, x = make_engine(settings(PREOPEN_LEVELS="48x10"))
        m = pub.list_window("btc", T0 + 3000)    # 50 minutes ahead
        await e.account_once()
        await e.discover()
        await drain(e)
        levels = {int(q["level"]): q for q in quotes(e, m["slug"])}
        self.assertEqual(sorted(levels), [0, 1])
        e.apply_settings(settings(PREOPEN_LEVELS="48x10", PREOPEN_DEEP_AHEAD_MINUTES="10"), via="test")
        self.assertNotEqual(levels[1]["phase"], "active")                 # was: active


# ---------------------------------------------------------------- claiming and settling
class V2ClaimTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_adapter_claims_a_v2_win_by_its_positions(self):
        """A Protocol V2 market's win claimed. On 96203d7 it was claimed by its condition, which the SDK looks up among
        the CTF (v1) markets only: every V2 claim failed ("No market found")."""
        if tx is None:
            self.skipTest("polymarket-client is not installed")
        from polymarket import UserInputError
        asked = []

        class Handle:
            async def wait(self):
                return types.SimpleNamespace(transaction_hash="0xfeed")

        class Client:
            async def redeem_positions(self, **kw):
                asked.append(kw)
                if kw.get("position_id") == "222":   # the losing side: nothing held there
                    raise UserInputError("no balance to redeem")
                return Handle()
        x, _ = tx.live()
        x.client, x.wallet_type = Client(), "EOA"
        got = await x.redeem("0x" + "ab" * 32, positions=["111", "222"])   # was: TypeError (by condition only)
        self.assertEqual(asked, [{"position_id": "111"}, {"position_id": "222"}])   # none by condition
        self.assertEqual(got, "0xfeed")

    async def test_the_engine_claims_a_v2_win_by_the_records_positions(self):
        """A settled V2 win and a v1 win waiting for their claims. On 96203d7 both were claimed by their condition
        alone: the V2 one could not be found."""
        clock = Clock()
        x = ClaimsMade(D("1000"), clock=clock)
        e, clock, pub, _ = make_engine(settings(PREOPEN_MARKETS="btc"), clock=clock, exchange=x)
        v2 = settled_win(T0 - 3600, "0x" + "c5" * 32, version="v2")
        v1 = settled_win(T0 - 7200, "0x" + "c6" * 32, version="v1")
        e.save(v2, v1)
        await e.redeem_pass()
        clock.advance(30)
        await e.redeem_pass()
        won = [v2["orders"]["up"]["asset"]]   # the winning side's position: the losing one's claim would pay nothing
        self.assertEqual(x.claims, [(v2["condition_id"], won), (v1["condition_id"], None)])   # was: None, None
        self.assertEqual((v2["redeem"], v1["redeem"]), ("done", "done"))

    async def test_a_v2_market_resolved_50_50_is_claimed_on_both_sides(self):
        """Both sides of a 50/50 market pay half: both positions are claimed."""
        clock = Clock()
        x = ClaimsMade(D("1000"), clock=clock)
        e, clock, pub, _ = make_engine(settings(PREOPEN_MARKETS="btc"), clock=clock, exchange=x)
        split = settled_win(T0 - 3600, "0x" + "c7" * 32, version="v2", result=mk.SPLIT)
        split["orders"]["down"]["filled"] = "10"
        e.save(split)
        await e.redeem_pass()
        self.assertEqual(x.claims, [(split["condition_id"], sorted(o["asset"] for o in split["orders"].values()))])


class EmptyClaimsTest(unittest.IsolatedAsyncioTestCase):
    async def test_one_empty_answer_does_not_mark_the_wins_claimed(self):
        """Wins still to be claimed (one whose claim failed, one to claim by hand, one archived) and one read of the
        account's claimable positions answering none. On 96203d7 that one empty answer marked every win claimed."""
        clock = Clock()
        x = ClaimsAnswer(D("1000"), clock=clock, answer={})
        e, clock, pub, _ = make_engine(settings(PREOPEN_MARKETS="btc"), clock=clock, exchange=x)
        now = e.now()
        failed = settled_win(T0 - 3600, "0x" + "c1" * 32, "failed", now - 400, redeem_error="relayer down")
        manual = settled_win(T0 - 7200, "0x" + "c2" * 32, "manual", now - 400, redeem_error="no relayer key")
        old = settled_win(T0 - 4 * 86400, "0x" + "c3" * 32, "manual", redeem_error="no relayer key")
        e.save(failed, manual, old)
        e.ledger.archive_old(now)
        await e.read_claims()
        self.assertEqual((failed["redeem"], manual["redeem"], e.ledger.unclaimed_count()),
                         ("failed", "manual", 1))                         # was: done, done, 0


class RedeemLoopTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_settlement_goes_on_while_a_claim_waits(self):
        """A claim waits up to three minutes for its transaction. On 96203d7 it was made inside the settle loop: the
        settlement, the day's loss stop and the clock check waited behind it."""
        clock = Clock()
        x = SlowClaim(D("1000"), clock=clock)
        e, clock, pub, _ = make_engine(settings(PREOPEN_MARKETS="btc"), clock=clock, exchange=x)
        win = settled_win(T0 - 3600, "0x" + "c4" * 32, settled_at=e.now() - 100)
        e.save(win)
        calls = []
        real_settle = e.settle_pass

        async def settle_pass():
            calls.append(1)
            await real_settle()
        e.settle_pass = settle_pass

        async def fast_sleep(seconds):
            await asyncio.sleep(0.01)
        e.sleep = fast_sleep
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(e.settle_loop(), 0.2)
        self.assertGreater(len(calls), 1)                                 # was 1: held behind the claim
        with self.assertRaises(asyncio.TimeoutError):                     # the claim made, in a loop of its own
            await asyncio.wait_for(e.redeem_loop(), 0.05)
        self.assertEqual(x.entered, [win["condition_id"]])


class ResolutionTest(unittest.IsolatedAsyncioTestCase):
    def test_a_split_needs_a_resolution(self):
        """A closed V2 market at 0.5/0.5 that Gamma says is not resolved (resolutionStatus active). On 96203d7 it read
        as a 50/50 split."""
        m = {"closed": True, "outcomes": '["Up", "Down"]', "outcomePrices": '["0.5", "0.5"]', "version": "v2",
             "resolutionStatus": "active"}
        self.assertFalse(mk.split(m))

    def test_a_winner_needs_a_resolution(self):
        """A closed market at 1/0.01 whose resolution is only proposed (umaResolutionStatus proposed). On 96203d7 it
        read as an up win."""
        m = {"closed": True, "outcomes": '["Up", "Down"]', "outcomePrices": '["1", "0.01"]', "version": "v1",
             "umaResolutionStatus": "proposed"}
        self.assertIsNone(mk.winner(m))

    async def test_the_engine_does_not_settle_a_market_not_resolved(self):
        """A filled V2 window whose market closed at 0.5/0.5 but is not resolved yet. On 96203d7 its record settled as a
        split."""
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"))
        start = mk.window_starts(clock.t, e.s)[0]
        m = pub.list_window("btc", start, version="v2")
        m["positionIds"] = json.loads(m["clobTokenIds"])   # a V2 market's outcome ids
        await tick(e)
        (q,) = quotes(e, m["slug"])
        x.fill(q["orders"]["up"]["id"], D("10"))
        clock.t = start - e.s.cancel_s
        await tick(e)
        await tick(e, 6)
        clock.t = start + mk.period_of("btc") + 120
        pub.results[m["slug"]] = {**m, "closed": True, "outcomePrices": '["0.5", "0.5"]', "resolutionStatus": "active"}
        await tick(e)
        await tick(e, 30)
        self.assertNotEqual(q["phase"], "settled")                        # was: settled

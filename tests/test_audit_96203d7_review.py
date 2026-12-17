"""96203d7 audit, the review, its exports and the web console (P2-8 the review's threads, P2-9 the settings changes'
markets and the per-market cancel replay, P2-10 the cost of a review, P3-8 to P3-10 the console's caches and writes,
the summary's and the takes' verdicts, the one-market export, the page's script): each finding that held, with its
case. Each case fails on 96203d7, but those whose name contains "kept": what a fix must not take away, true there too."""
import asyncio
import io
import json
import random
import re
import tempfile
import threading
import types
import unittest
import xml.etree.ElementTree as ET
import zipfile
from decimal import Decimal as D
from pathlib import Path
from unittest import mock

from helpers import T0, Clock, make_engine, settings
from test_review_basis import ENV, rec

import main
from preopen import config, export, journal, web
from preopen import console as console_mod
from preopen.console import Console

LATER = T0 + 86400 * 3                       # every window below is over and settled by then
MIDNIGHT = journal.day_start(T0) + 86400     # the Beijing midnight after T0
CROWD_ENV = {"PREOPEN_MARKETS": "all", "PREOPEN_AHEAD_MINUTES": "60", "PREOPEN_LEVELS": "47-30x20"}


def engine_at(test: unittest.TestCase, now: float, env: dict[str, str] = ENV, **values: str):
    """A paper engine at `now` on `env` and `values`, its ledger (in memory) closed after the test."""
    e, clock, *_ = make_engine(settings(**env, **values), clock=Clock(now))
    test.addCleanup(e.ledger.close)
    return e, clock


def scratch(test: unittest.TestCase) -> Path:
    """A folder in the system's temp dir for the console's settings file, removed after the test."""
    d = tempfile.TemporaryDirectory()
    test.addCleanup(d.cleanup)
    return Path(d.name)


def in_order(records):
    return sorted(records, key=lambda q: (q["start"], q["coin"], q["level"], q.get("attempt") or 0))


def run_of(coin, first, n, fills, cancel_lead=60.0):
    """n windows of `coin` from the `first`-th after T0, settled; fills(k) -> (result, fills) of the k-th."""
    return [rec(coin, T0 + 300 * k, 0, *fills(k), cancel_lead=cancel_lead) for k in range(first, first + n)]


def console_of(test, now, env=ENV, **kw):
    """A console on an engine at `now` with ten settled BTC windows from T0 (every other one won)."""
    e, clock = engine_at(test, now, env)
    for i in range(10):
        e.save(rec("btc", T0 + 300 * i, 0, "up" if i % 2 else "down", {"up": [(100, 10)]}))
    return Console(e, env, scratch(test) / "c.json", {}, **kw), e, clock


def sheet_rows(data: bytes, name: str) -> list[list[str]]:
    """A workbook sheet's cells by position (an empty cell is left out of the XML: placed by its reference)."""
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    z = zipfile.ZipFile(io.BytesIO(data))
    names = [x.get("name") for x in ET.fromstring(z.read("xl/workbook.xml")).find("m:sheets", ns)]
    root = ET.fromstring(z.read(f"xl/worksheets/sheet{names.index(name) + 1}.xml"))
    rows = []
    for r in root.iter(f"{{{ns['m']}}}row"):
        cells = {}
        for c in r.iter(f"{{{ns['m']}}}c"):
            col = 0
            for ch in re.match(r"[A-Z]+", c.get("r")).group():
                col = col * 26 + ord(ch) - 64
            v, t = c.find("m:v", ns), c.find(".//m:t", ns)
            cells[col - 1] = t.text if t is not None else v.text if v is not None else ""
        rows.append([cells.get(i, "") for i in range(max(cells) + 1)] if cells else [])
    return rows


class ThreadGate:
    """asyncio.to_thread run inline, the calls `hold` picks waiting for `open`: an interleaving made certain."""

    def __init__(self, hold):
        self.hold, self.open, self.held = hold, asyncio.Event(), 0

    async def __call__(self, fn, *args, **kw):
        if self.hold(fn) and not self.open.is_set():
            self.held += 1
            await self.open.wait()
        return fn(*args, **kw)


async def until(test, cond, what):
    for _ in range(10000):
        if cond():
            return
        await asyncio.sleep(0)
    test.fail(f"never: {what}")


def take_rows(small, big):
    """by_take's five rows (10 shares or fewer, 10 to 30, 30 to 60, 60 to 120, more than 120 taken on a side): `small`
    in the first, `big` in the third, each (windows, shares, pnl)."""
    def row(windows=0, shares=0.0, pnl=0.0):
        return {"windows": windows, "shares": float(shares), "pnl": float(pnl)}
    return [row(*small), row(), row(*big), row(), row()]


# ---------------------------------------------------------------- P2-8: the review's thread and the event loop's state
class SettingsLogThreadTest(unittest.TestCase):
    def test_days_in_a_thread_while_the_loop_logs_a_change(self):
        """/days runs in a thread, and its engine.update_points() looped over the live settings_log: on 96203d7 a change
        the event loop logged meanwhile made it raise "deque mutated during iteration" (the thread switch made certain
        here: the worker's first look at an entry waits for the main thread's append)."""
        e, _ = engine_at(self, T0 + 86400)
        inside, logged, where = threading.Event(), threading.Event(), []

        class Entry(dict):
            def get(self, key, default=None):
                if key == "changes" and not inside.is_set():
                    where.append("in the loop")
                    inside.set()
                    logged.wait(2)
                return super().get(key, default)

        e.settings_log.append(Entry(at=T0 + 60, via="网页", changes=[["PREOPEN_PRICE_CENTS", "47", "48"]]))
        e.settings_log.append({"at": T0 + 120, "via": "网页", "changes": [["PREOPEN_SHARES", "10", "20"]]})
        read = e.review_reader()   # made on the event loop, as the bot does
        answers, errors = [], []

        def worker():
            try:
                answers.append(main.days(e, ["7"], read))
            except RuntimeError as error:
                errors.append(repr(error))
            finally:
                inside.set()

        t = threading.Thread(target=worker)
        t.start()
        self.assertTrue(inside.wait(2))
        e.settings_log.append({"at": T0 + 180, "via": "网页", "changes": [["PREOPEN_SHARES", "20", "30"]]})
        logged.set()
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertEqual(where, ["in the loop"])
        self.assertEqual(errors, [])                                       # was: deque mutated during iteration
        self.assertIn("每日盈亏", answers[0].text)


class ReaderCopyTest(unittest.TestCase):
    def test_a_fill_after_the_copy_stays_out_of_it(self):
        """review_reader() copied each order one level deep, its "seen" fill list still the live one: on 96203d7 a fill
        noted after the copy was in the review's fill times but not in its filled count."""
        e, _ = engine_at(self, T0 - 600)
        q = rec("btc", T0, 0, "up", {}, phase="active", cancel_lead=None)
        for o in q["orders"].values():
            o["state"] = "open"
        e.save(q)
        live = e.ledger.rows[q["key"]]
        e.note_fill(live, "up", D(5), at=T0 - 500)
        read = e.review_reader()                                           # the copy a review's thread reads
        e.note_fill(live, "up", D(10), at=T0 - 400)                        # the loop goes on: five shares more
        (copy,) = [r for r in read() if r["key"] == q["key"]]
        up = copy["orders"]["up"]
        self.assertEqual(up["filled"], "5")
        self.assertEqual(len(up["seen"]), 1, up["seen"])                   # was: the later fill's too
        self.assertEqual(sum(D(shares) for _, shares in up["seen"]), D(up["filled"]))


# ---------------------------------------------------------------- P2-9: the markets a settings change touched
class ChangeScopeTest(unittest.TestCase):
    @staticmethod
    def scope(old, new):
        return journal.net_changes([{"at": T0, "via": "网页", "changes": [["PREOPEN_MARKETS", old, new]]}])[1]

    def test_all_and_none_are_the_markets_they_mean(self):
        """PREOPEN_MARKETS is saved as "all" (the seven coins) or "none": on 96203d7 net_changes took the words as they
        were, so all -> the six other coins touched "all" and those six, not BNB, the one turned off."""
        self.assertEqual(self.scope("all", "btc,eth,sol,xrp,doge,hype"), {"bnb"})   # was: all, btc, ... hype
        self.assertEqual(self.scope("none", "btc"), {"btc"})                         # was: none, btc
        self.assertEqual(self.scope("all", "none"), set(config.COINS))
        self.assertEqual(journal.market_set("all"), set(config.COINS))

    def test_the_change_effects_count_the_market_turned_off(self):
        """The 改参对比 of all -> the six other coins: on 96203d7 it was labelled "ALL、BTC、DOGE、ETH、HYPE、SOL、XRP"
        and counted BTC's windows before it, not those of BNB, the one market it changed."""
        log = [{"at": T0 + 3600, "via": "网页", "changes": [["PREOPEN_MARKETS", "all", "btc,eth,sol,xrp,doge,hype"]]}]
        records = in_order([rec("bnb", T0 + 300 * i, 0, "up", {"up": [(100, 10)]}) for i in range(12)]
                           + [rec("btc", T0 + 300 * i, 0, "down", {}) for i in range(6)])
        (change,) = journal.change_effects(lambda lo, hi: [q for q in records if lo <= q["start"] < hi], T0 + 7200, log)
        self.assertEqual(change["scope"], "BNB")                                     # was: ALL、BTC、DOGE、...
        self.assertNotIn("ALL", change["scope"])
        self.assertEqual((change["before"]["quoted"], change["before"]["filled"]), (12, 12))   # was: BTC's 6, none filled

    def test_kept_a_list_against_a_list_is_the_markets_added_or_dropped(self):
        """Kept: two lists touch the markets added or dropped; a global setting, every market (None)."""
        self.assertEqual(self.scope("btc,eth", "btc,eth,sol"), {"sol"})
        self.assertEqual(self.scope("btc,eth,sol", "eth"), {"btc", "sol"})
        log = [{"at": T0, "via": "网页", "changes": [["PREOPEN_PRICE_CENTS", "47", "48"]]}]
        self.assertIsNone(journal.net_changes(log)[1])


# ---------------------------------------------------------------- P2-9: each market replayed against its own cancel time
class MarketReplayTest(unittest.TestCase):
    NOW = T0 + 300 * 400

    @staticmethod
    def late_fills(lead, late, cancel_lead):
        """BTC: 30 windows that bought up `lead` s ahead and won, six of them also down `late` s ahead, after their
        cancel was confirmed `cancel_lead` s ahead (a cancel slow to take effect, no reason to change the time); ETH: 30
        windows cancelled 60 s ahead that bought up 100 s ahead, half of them won."""
        btc = run_of("btc", 0, 24, lambda k: ("up", {"up": [(lead, 10)]}), cancel_lead)
        btc += run_of("btc", 24, 6, lambda k: ("up", {"up": [(lead, 10)], "down": [(late, 10)]}), cancel_lead)
        eth = run_of("eth", 0, 30, lambda k: ("up" if k % 2 else "down", {"up": [(100, 10)]}))
        return in_order(btc + eth)

    def test_a_market_is_not_told_to_change_to_the_time_it_already_has(self):
        """Both markets cancel 60 s ahead, six of BTC's windows filled after the cancel was confirmed: on 96203d7 the
        per-market replay compared each time with what happened, and the review said "各市场分开看不一样：BTC 改成开场前
        60 秒", the time BTC had."""
        records = self.late_fills(100, 50, 60.0)
        c = journal.journal(records, self.NOW, 60)["cancel"]
        by = {m["market"]: m for m in c["by_market"]}
        self.assertEqual((by["BTC"]["state"], by["BTC"]["verdict"], by["BTC"]["recommend"]), ("keep", "不用改", None))   # was: 60
        self.assertNotIn(60, [m["recommend"] for m in c["by_market"]])
        self.assertFalse(c["split"])                                       # was: the markets "differ"
        e, _ = engine_at(self, self.NOW, PREOPEN_CANCEL_SECONDS="60")
        for q in records:
            e.save(q)
        text = main.review(e, []).text
        self.assertNotIn("改成开场前 60 秒", text)
        line = next(x for x in text.splitlines() if x.startswith("    BTC：实际"))
        self.assertTrue(line.endswith("：不用改"), line)

    def test_a_market_on_its_own_cancel_time_is_judged_against_it(self):
        """BTC cancels 90 s ahead (its own setting), ETH 60 s (the global one), BTC's late fills as above: on 96203d7 the
        review told BTC 改成开场前 90 秒, its own time; each market is now replayed against its own (by its name, "" the
        global one)."""
        records = self.late_fills(100, 80, 90.0)
        env = {**ENV, "PREOPEN_MARKET_SETTINGS": json.dumps({"btc": {"PREOPEN_CANCEL_SECONDS": "90"}})}
        e, _ = engine_at(self, self.NOW, env)
        for q in records:
            e.save(q)
        text = main.review(e, []).text
        line = next(x for x in text.splitlines() if x.startswith("    BTC：实际"))
        self.assertTrue(line.endswith("：不用改"), line)                    # was: 改成开场前 90 秒
        self.assertNotIn("BTC 改成开场前 90 秒", text)
        self.assertEqual(e.cancel_times(), {"BTC": 90, "": 60})
        c = journal.journal(records, self.NOW, None, cancel_times=e.cancel_times())["cancel"]
        self.assertEqual({m["market"]: (m["current"], m["state"]) for m in c["by_market"]},
                         {"BTC": (90, "keep"), "ETH": (60, "keep")})

    def test_a_market_cancelling_earlier_is_replayed_too(self):
        """BTC cancels 60 s ahead (100 windows), ETH 5 minutes (24): on 96203d7 each market was replayed on the whole's
        windows from the whole's base (60 s), so every ETH window was "cancelled earlier", left out, and ETH had no row."""
        btc = run_of("btc", 0, 100, lambda k: ("up" if k % 3 else "down", {"up": [(100, 10)]}))
        eth = run_of("eth", 0, 24, lambda k: ("down", {"up": [(400, 10)], "down": [(320, 10)]}), cancel_lead=300.0)
        c = journal.journal(in_order(btc + eth), self.NOW, None)["cancel"]
        by = {m["market"]: m for m in c["by_market"]}
        self.assertIn("ETH", by)                                           # was: BTC alone
        self.assertEqual((by["ETH"]["base"], by["ETH"]["windows"]), (300, 24))

    def test_kept_a_market_whose_time_loses_is_still_told_to_change(self):
        """Kept: a market whose fills between 90 and 60 s ahead lose is still told to cancel 90 s ahead."""
        btc = run_of("btc", 0, 30, lambda k: ("up", {"up": [(100, 10)]}))
        eth = run_of("eth", 0, 30, lambda k: ("up", {"up": [(100, 10)], "down": [(75, 10)]}))
        c = journal.journal(in_order(btc + eth), self.NOW, 60)["cancel"]
        by = {m["market"]: m for m in c["by_market"]}
        self.assertEqual((by["ETH"]["state"], by["ETH"]["recommend"], by["ETH"]["verdict"]), ("change", 90, "改成开场前 90 秒"))
        self.assertEqual(by["BTC"]["state"], "keep")


# ---------------------------------------------------------------- P2-10: what a review and an export cost
class ExportFlightTest(unittest.IsolatedAsyncioTestCase):
    async def test_two_identical_exports_are_made_once(self):
        """Console.computed read its cache before the work and wrote it after: on 96203d7 a second identical ask
        meanwhile (a second tab, 导出 Excel then 发到 Telegram) made the whole workbook again."""
        e, _ = engine_at(self, T0 + 300 * 40)
        for i in range(30):
            e.save(rec("btc", T0 + 300 * i, 0, "up", {"up": [(100, 10)]}))
        c = Console(e, ENV, scratch(self) / "c.json", {})
        with mock.patch.object(export, "build", wraps=export.build) as build:
            a, b = await asyncio.gather(c.xlsx({"range": "all"}), c.xlsx({"range": "all"}))
        self.assertEqual(build.call_count, 1)                              # was: 2
        self.assertEqual(a, b)


class ChangesCacheTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_settings_changes_are_compared_once_for_every_time_filter(self):
        """The 改参对比 is the same whatever the time filter: on 96203d7 each review (each filter, each minute) worked it
        out again, reading the ledger before and after every change."""
        c, e, clock = console_of(self, T0 + 300 * 40)
        e.settings_log.append({"at": T0 + 1500, "via": "网页", "changes": [["PREOPEN_PRICE_CENTS", "47", "48"]]})
        with mock.patch.object(journal, "change_effects", wraps=journal.change_effects) as effects:
            reviews = [await c.review({"range": r}) for r in ("all", "today", "7d")]
        self.assertEqual(effects.call_count, 1)                            # was: 3
        self.assertEqual([len(r["changes"]) for r in reviews], [1, 1, 1])

    async def test_kept_a_change_saved_on_the_page_is_compared_at_once(self):
        """Kept: a setting saved on the page is in the next review's 改参对比."""
        c, e, clock = console_of(self, T0 + 300 * 40)
        await c.review({"range": "all"})
        ok, text = await c.change({"name": "PREOPEN_SHARES", "value": "20"})
        self.assertTrue(ok, text)
        after = await c.review({"range": "today"})
        self.assertIn("PREOPEN_SHARES", {ch[0] for entry in after["changes"] for ch in entry["changes"]})


# ---------------------------------------------------------------- P3-8, P3-9, P3-10(d): the console's caches and writes
class CardsMidnightTest(unittest.IsolatedAsyncioTestCase):
    async def test_two_card_reads_across_beijing_midnight(self):
        """Console.cards kept the days before today on itself and added today's after an await: on 96203d7 a second
        read just after midnight put its own there meanwhile (holding the first read's today), and the first counted
        that day twice."""
        c, e, clock = console_of(self, MIDNIGHT - 10)                      # ten windows, all on the day ending at MIDNIGHT
        firsts = []
        gate = ThreadGate(lambda fn: fn is journal.card_totals and not firsts and not firsts.append(1))
        with mock.patch.object(asyncio, "to_thread", gate):
            a = asyncio.create_task(c.cards(e.review_reader()))
            await until(self, lambda: gate.held, "the first read waits for today's totals")
            clock.t = MIDNIGHT + 10
            b = await c.cards(e.review_reader())
            gate.open.set()
            a = await a
        self.assertEqual(b["all"]["quoted"], 10)
        self.assertEqual(a["all"]["quoted"], 10)                           # was: 20


class ReviewCacheTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_review_in_flight_is_not_kept_past_a_cancel_change(self):
        """A review being worked out when the cancel time was changed: on 96203d7 set_cancel emptied the cache, then the
        review begun before it was put there, and the page showed the old cancel time for a minute."""
        c, e, clock = console_of(self, T0 + 300 * 40)
        gate = ThreadGate(lambda fn: getattr(fn, "__name__", "") == "run")   # computed()'s worker
        with mock.patch.object(asyncio, "to_thread", gate):
            first = asyncio.create_task(c.review({"range": "all"}))
            await until(self, lambda: gate.held, "the review is in its thread")
            ok, text = await c.set_cancel(90, "网页")
            self.assertTrue(ok, text)
            gate.open.set()
            await first
            again = await c.review({"range": "all"})
        self.assertEqual(e.current_cancel(), 90)
        self.assertEqual(again["cancel"]["current"], 90)                   # was: 60, the review from before

    async def test_a_settings_change_on_the_page_drops_the_kept_reviews(self):
        """On 96203d7 a change saved on the page's settings tab left the reviews kept, and for a minute the review was
        of the settings before it."""
        c, e, clock = console_of(self, T0 + 300 * 40)
        before = await c.review({"range": "all"})
        ok, text = await c.change({"name": "PREOPEN_CANCEL_SECONDS", "value": "90"})
        self.assertTrue(ok, text)
        after = await c.review({"range": "all"})
        self.assertEqual((before["cancel"]["current"], e.current_cancel()), (60, 90))
        self.assertEqual(after["cancel"]["current"], 90)                   # was: 60

    async def test_kept_a_review_asked_twice_is_worked_out_once(self):
        """Kept: the same review asked again within the minute, nothing changed between, is the one kept."""
        c, e, clock = console_of(self, T0 + 300 * 40)
        with mock.patch.object(journal, "journal", wraps=journal.journal) as made:
            first = await c.review({"range": "all"})
            again = await c.review({"range": "all"})
        self.assertIs(again, first)
        self.assertEqual(made.call_count, 1)


class SendGapTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_failed_send_keeps_a_later_sends_time(self):
        """Two files sent from the page at once: on 96203d7 the first one's failure put back the time before it over the
        second's, and a third a second after the second went out with no gap. From 12-16 one is made at a time, and the
        gap counts from the hand-over."""
        sent, t = [], [1000.0]
        c, e, clock = console_of(self, T0 + 300 * 40, send_file=lambda name, data, caption="": sent.append(name))
        release, calls = asyncio.Event(), []

        async def xlsx(query=None):
            calls.append(query)
            if len(calls) == 1:                                            # the first: slow, then it fails
                await release.wait()
                raise ValueError("the first failed")
            return "f.xlsx", b"PK"
        c.xlsx = xlsx
        with mock.patch.object(console_mod, "time", types.SimpleNamespace(monotonic=lambda: t[0])):
            first = asyncio.create_task(c.send_export({"range": "all"}))
            await until(self, lambda: calls, "the first send is making its file")
            t[0] = 1006.0                                                  # the second, 6 s later, the first not made yet
            with self.assertRaisesRegex(ValueError, "上一份还在生成"):
                await c.send_export({"range": "all"})
            release.set()
            with self.assertRaises(ValueError):
                await first
            t[0] = 1007.0                                                  # the first failed: no wait for the next
            await c.send_export({"range": "all"})
            t[0] = 1008.0                                                  # one second after that one went
            with self.assertRaisesRegex(ValueError, "刚发过一份"):
                await c.send_export({"range": "all"})
        self.assertEqual(sent, ["f.xlsx"])


class NanPriceTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_price_that_is_no_number_is_refused(self):
        """/api/journal/price?price=nan: on 96203d7 float() took nan (and inf), and the answer carried NaN (Infinity),
        which is not JSON."""
        c, e, clock = console_of(self, T0 + 300 * 40)
        for word in ("nan", "inf", "-inf"):
            d = await c.price_detail({"range": "all", "price": word})
            self.assertIn("error", d, word)                                # was: {"price": nan, ...}
            json.loads(web.WebServer._json(200, d)[2], parse_constant=lambda name: self.fail(f"{name} in the answer"))

    async def test_price_nan_leaves_the_kept_review(self):
        """Each nan was a cache key of its own (nan != nan): on 96203d7 33 of them filled the cache past its 32 and
        emptied it, the page's review with it."""
        c, e, clock = console_of(self, T0 + 300 * 40)
        await c.review({"range": "all"})
        key = next(k for k in c._reviews if k[0] == "review")
        for _ in range(33):
            await c.price_detail({"range": "all", "price": "nan"})
        self.assertIn(key, c._reviews)                                     # was: evicted


class CrowdReplyTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_crowd_warning_reaches_set_cancels_reply(self):
        """Seven markets of many levels, BTC alone on 90 s set to 60 s like the others: on 96203d7 the warning that the
        deepest levels' cancels would be seconds late was in the notice only, not in the reply the page shows."""
        env = {**CROWD_ENV, "PREOPEN_MARKET_SETTINGS": json.dumps({"btc": {"PREOPEN_CANCEL_SECONDS": "90"}})}
        notes = []
        c, e, clock = console_of(self, T0 + 300 * 40, env=env, notify=notes.append)
        before = e.s
        ok, text = await c.set_cancel(60, "网页", "btc")
        self.assertTrue(ok, text)
        warning = console_mod.crowd_text(before, e.s)
        self.assertIn("整点各市场同时开场", warning)
        self.assertIn(warning, text)                                       # was: in the notice only
        self.assertTrue(any(warning in n for n in notes), notes)


class CancelCrowdTest(unittest.TestCase):
    @staticmethod
    def seven_markets(btc_eth_sol_cancel):
        return config.from_env({**CROWD_ENV, "PREOPEN_MARKET_SETTINGS": json.dumps(
            {k: {"PREOPEN_CANCEL_SECONDS": str(btc_eth_sol_cancel)} for k in ("btc", "eth", "sol")})})

    def test_cancel_times_a_second_apart_are_one_crowd(self):
        """Four markets cancel 60 s ahead and three 61 s: on 96203d7 config.cancel_crowd took each second on its own
        (four markets' orders, under a second late, no warning), though all seven's are due within one second."""
        s = self.seven_markets(61)
        per_market = 2 * len(s.for_market("btc").levels)
        crowd, late = config.cancel_crowd(s)
        self.assertEqual(crowd, 7 * per_market)                            # was: 4 markets' 152
        self.assertGreaterEqual(late, 1)                                   # crowd_text's threshold

    def test_kept_cancel_times_two_seconds_apart_are_two_crowds(self):
        """Kept: 60 s and 62 s are two crowds, the bigger one counted."""
        s = self.seven_markets(62)
        per_market = 2 * len(s.for_market("btc").levels)
        crowd, late = config.cancel_crowd(s)
        self.assertEqual(crowd, 4 * per_market)
        self.assertAlmostEqual(late, (crowd - s.cancel_burst) / s.cancel_rate)


# ---------------------------------------------------------------- P3-10(e): the page's script
class PageScriptTest(unittest.TestCase):
    page = web.PAGE

    def test_the_csv_download_keeps_its_bom(self):
        """The server's CSV starts with the BOM Excel needs to read UTF-8 Chinese, but the page read it with r.text(),
        which drops it: on 96203d7 the file the page saved had none."""
        self.assertTrue(journal.quotes_csv(iter(())).startswith("﻿"))
        download = re.search(r"\nfunction download\(kind, b\) \{\n.*?\n\}\n", self.page, re.S)
        self.assertIsNotNone(download)
        self.assertIn('new Blob([r.data.charCodeAt(0) === 0xFEFF ? "" : "\\ufeff", r.data]', download.group())

    def test_a_markets_typed_value_stays_with_that_market(self):
        """The per-market inputs were all id="min-<setting>", and a redraw puts back what was typed by the input's id: on
        96203d7 a value typed for BTC and not saved showed in ETH's box once ETH was picked, and its 保存 saved it there."""
        self.assertIn("drafts[el.id] = [el.value, el.defaultValue]", self.page)   # (12-17: kept by its id, its market's in it)
        self.assertIn('<input id="min-${esc(m.key)}-${name}"', self.page)
        self.assertNotIn('id="min-${name}"', self.page)
        self.assertIn('value: $("min-" + state.mkt + "-" + el.dataset.msave).value', self.page)


# ---------------------------------------------------------------- P3-10(a)-(c): the review's verdicts
class SummaryGateTest(unittest.TestCase):
    def test_a_market_and_a_price_are_called_losing_on_settled_windows_only(self):
        """BTC at 40¢: two settled windows, both lost, and 20 filled ones not settled yet; ETH won 30 at 47¢. On 96203d7
        the summary counted the filled windows waiting toward its 20, and named BTC and 40¢ losing on two windows."""
        settled = [rec("btc", T0 + 300 * i, 0, "down", {"up": [(100, 10)]}, price="0.40") for i in range(2)]
        waiting = [rec("btc", LATER + 300 * i, 0, None, {"up": [(5000, 10)]}, price="0.40", phase="active", cancel_lead=None)
                   for i in range(1, 21)]
        eth = [rec("eth", T0 + 300 * i, 0, "up", {"up": [(100, 10)]}) for i in range(30)]
        heads = {x["key"]: x["head"] for x in journal.journal(in_order(settled + waiting + eth), LATER, 60)["summary"]}
        self.assertNotIn("coin", heads)                                    # was: BTC 在亏
        self.assertNotIn("price", heads)                                   # was: 40¢ 在亏

    def test_kept_a_market_losing_on_enough_settled_windows_is_named(self):
        """Kept: 25 settled windows lost at 40¢ on BTC are named, the market and the price."""
        lost = [rec("btc", T0 + 300 * i, 0, "down", {"up": [(100, 10)]}, price="0.40") for i in range(25)]
        eth = [rec("eth", T0 + 300 * i, 0, "up", {"up": [(100, 10)]}) for i in range(30)]
        heads = {x["key"]: x["head"] for x in journal.journal(in_order(lost + eth), LATER, 60)["summary"]}
        self.assertEqual((heads.get("coin"), heads.get("price")), ("BTC 在亏", "40¢ 在亏"))


class TakesVerdictTest(unittest.TestCase):
    def test_five_big_windows_are_too_few_for_a_verdict(self):
        """40 windows of 10 shares, five of 40 (three lost): the five passed the 200 shares the verdict asked for, and
        on 96203d7 they read "bigger takes lose more" (bad)."""
        small = [rec("btc", T0 + 300 * i, 0, "up" if i % 2 else "down", {"up": [(100, 10)]}) for i in range(40)]
        big = [rec("btc", T0 + 300 * (100 + i), 0, "down" if i < 3 else "up", {"up": [(100, 40)]}, shares=40) for i in range(5)]
        j = journal.journal(in_order(small + big), LATER, 60)
        self.assertEqual(journal.takes_read(j["by_take"])["tone"], "thin")   # was: bad
        self.assertNotIn("take", {x["key"] for x in j["summary"]})

    def test_thirty_windows_at_each_end_before_a_verdict(self):
        """+2¢ a share on 40 small takes, -30¢ on the big ones: on 96203d7 29 big windows (past the 200 shares) were a
        verdict as well as 30; 30 at each end are asked now."""
        self.assertEqual(journal.takes_read(take_rows((40, 400, 8), (29, 1160, -348)))["tone"], "thin")   # was: bad
        self.assertEqual(journal.takes_read(take_rows((29, 290, 5.8), (40, 1600, -480)))["tone"], "thin")  # was: bad
        self.assertEqual(journal.takes_read(take_rows((40, 400, 8), (30, 1200, -360)))["tone"], "bad")

    def test_a_gap_a_fair_coin_explains_is_no_verdict(self):
        """30 windows at each end (10 and 40 shares at 47¢), every side won on a fair coin's toss: on 96203d7 any gap
        over 3¢ a share was a verdict, "bad" in nearly a third of the runs and "good" in nearly half."""
        rng, runs, tones = random.Random(7), 1000, []

        def end(windows, shares):
            won = sum(rng.random() < 0.5 for _ in range(windows))
            return windows, windows * shares, won * shares * 0.53 - (windows - won) * shares * 0.47
        for _ in range(runs):
            tones.append(journal.takes_read(take_rows(end(30, 10), end(30, 40)))["tone"])
        self.assertLess(tones.count("bad") / runs, 0.05)                   # was: 0.32
        self.assertLess(tones.count("good") / runs, 0.05)                  # was: 0.45

    def test_two_losing_ends_are_never_good(self):
        """5000 windows at each end, the small takes losing 10¢ a share and the big ones 5¢: on 96203d7 the big end
        losing less read "good" (the big takes are not after you)."""
        t = journal.takes_read(take_rows((5000, 50000, -5000), (5000, 200000, -10000)))
        self.assertEqual((round(t["small"], 1), round(t["big"], 1)), (-10.0, -5.0))   # past the gates: a verdict's figures
        self.assertNotEqual(t["tone"], "good")                             # was: good

    def test_kept_a_gap_beyond_chance_is_still_called(self):
        """Kept: 40 windows at each end, +2¢ a share on the small takes, -30¢ (or +30¢) on the big ones."""
        self.assertEqual(journal.takes_read(take_rows((40, 400, 8), (40, 1600, -480)))["tone"], "bad")
        self.assertEqual(journal.takes_read(take_rows((40, 400, 8), (40, 1600, 480)))["tone"], "good")


# ---------------------------------------------------------------- P3-10(a)-(c): the one-market export
class ExportCancelTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_one_market_export_says_what_the_page_says(self):
        """BTC cancels 120 s ahead (its own setting), ETH 60 s: on 96203d7 export.from_engine replayed BTC against every
        market's cancel time (None: they differ), and BTC's file said 改成开场前 2 分, its own time, where the page said
        不用改."""
        env = {**ENV, "PREOPEN_MARKET_SETTINGS": json.dumps({"btc": {"PREOPEN_CANCEL_SECONDS": "120"}})}
        e, _ = engine_at(self, LATER, env)
        for i in range(30):   # BTC bought 200 s ahead and won; five also bought after the cancel was confirmed, and lost
            e.save(rec("btc", T0 + 300 * i, 0, "up", {"up": [(200, 10)], **({"down": [(100, 10)]} if i < 5 else {})},
                       cancel_lead=120.0))
            e.save(rec("eth", T0 + 300 * i, 0, "up", {"up": [(100, 10)]}, cancel_lead=60.0))
        seen, build = {}, export.build

        def spy(*a, **kw):
            seen["current"] = a[2]
            return build(*a, **kw)
        with mock.patch.object(export, "build", spy):
            _, data, _ = export.from_engine(e, None, "全部_BTC", e.review_reader(), ["btc"])
        overview = {}
        for r in sheet_rows(data, "总览"):
            if len(r) > 1:
                overview.setdefault(r[0], r[1])
        page = (await Console(e, env, scratch(self) / "c.json", {}).review({"range": "all", "coins": "btc"}))["cancel"]
        self.assertEqual(seen["current"], 120)                             # was: None
        self.assertNotIn("改成开场前 2 分", overview["撤单时间"])
        self.assertEqual(overview["撤单时间"], page["advice"])


class BalanceSheetTest(unittest.TestCase):
    def test_a_one_market_export_books_no_other_markets_pnl_as_outside_money(self):
        """The 余额 sheet sets the account's change beside the day's P&L: on 96203d7 a BTC export took BTC's P&L alone,
        and ETH's (-18.80) landed in the 差额 column, money from outside the ledger."""
        day = journal.day_start(T0)
        records = [rec("btc", T0 + 300 * i, 0, "up", {"up": [(100, 10)]}) for i in range(4)]      # BTC +5.30 x4
        records += [rec("eth", T0 + 300 * i, 0, "down", {"up": [(100, 10)]}) for i in range(4)]   # ETH -4.70 x4
        pnl = sum(q["pnl"] for q in records)
        balances = [{"day": journal.day_of(day), "at": day + 5, "mode": "实盘", "total": 1000.0, "unclaimed_basis": "account"},
                    {"day": journal.day_of(day + 86400), "at": day + 86405, "mode": "实盘", "total": 1000.0 + pnl,
                     "unclaimed_basis": "account", "pnl_day_before": pnl}]
        data, _ = export.build(in_order(records), LATER, 60, (day, day + 86400), "x", refusal_log=[], settings={},
                               settings_log=[], mode="实盘", coins=["btc"], balances=balances)
        rows = sheet_rows(data, "余额")
        self.assertTrue(rows[0][11].startswith("差额"), rows[0])
        self.assertAlmostEqual(float(rows[2][10]), pnl)                     # the day's P&L, every market's (was: BTC's 21.2)
        self.assertEqual(float(rows[2][11]), 0.0)                          # was: -18.8


if __name__ == "__main__":
    unittest.main()

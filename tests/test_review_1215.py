"""12-15 code review (a7a3db6): each finding that held, with its case. Each case fails on a7a3db6 but the ones whose name
says "still": what a fix must not take away, true there too."""
import asyncio
import datetime as dt
import json
import tempfile
import typing
import unittest
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from helpers import T0, Clock, make_engine, settings

from preopen import config, journal
from preopen import engine as eng
from preopen import markets as mk
from preopen import probe as pr
from preopen.console import Console
from preopen.exchange import Row
from test_audit_96203d7_orders import GHOST_DOWN, GHOST_UP, ClaimsMade, ghosted, quotes

try:
    from test_audit_96203d7_switch import QueuedOrdersBase   # over the SDK's fakes (a light checkout skips them)
except unittest.SkipTest:
    QueuedOrdersBase = None


# ---------------------------------------------------------------- a level withdrawn by hand, its request out
@unittest.skipIf(QueuedOrdersBase is None, "needs the SDK")
class WithdrawnWhileSentTest(QueuedOrdersBase or unittest.IsolatedAsyncioTestCase):
    async def test_a_level_withdrawn_by_hand_whose_send_is_answered_429_is_not_placed_again(self):
        """撤 on the page while the level's request was at the CLOB, the answer a 429: on a7a3db6 the record was forgotten
        as one never placed, its mark with it, and the next round quoted the level again (two more orders)."""
        from polymarket.errors import RateLimitError
        task, q = await self.placing()
        sent, answer = asyncio.Event(), asyncio.Event()
        fake = self.fake

        async def limited(orders):
            fake.posted += len(orders)
            sent.set()
            await answer.wait()
            raise RateLimitError("Request to https://clob.polymarket.com/orders was rate limited", retry_after=1.0,
                                 rate_limit=SimpleNamespace(remaining=-2, reset=None, tier="standard", warning=False))
        fake.post_orders = limited
        self.x.orders.tokens = 10.0
        await asyncio.wait_for(sent.wait(), 5)
        self.e.withdraw(q["key"])
        answer.set()
        await task
        self.assertIs(self.e.ledger.rows.get(q["key"]), q)                # was: forgotten
        self.assertEqual((q.get("manual"), q.get("permanent")), (True, True))
        await self.e.reconcile_pass()
        self.assertEqual(q["phase"], "closed")
        fake.post_orders = type(fake).post_orders.__get__(fake)
        await self.placed_again()
        self.assertEqual(list(self.e.ledger.rows), [q["key"]])            # no new record for the window
        self.assertEqual(fake.posted, 2)                                  # was: 4


# ---------------------------------------------------------------- a ghost's fill found after its window settled
class GhostAfterSettlementTest(unittest.IsolatedAsyncioTestCase):
    """Both sides of a level judged refused (a 429), both rested and filled: 3 up, 4 down, at 49¢."""

    async def both_filled(self, late: str, live: bool = False):
        """The side `late` unreadable for now (its order's read fails): the other one is back in the ledger. `live`:
        on an account that claims (each claim written down)."""
        clock = Clock()
        e, clock, pub, x = make_engine(clock=clock, exchange=ClaimsMade(D("1000"), clock=clock) if live else None)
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
        hidden = GHOST_UP if late == "up" else GHOST_DOWN
        self.read_order = x.order

        async def order(oid):
            if oid == hidden:
                raise RuntimeError("502 Bad Gateway")
            return await self.read_order(oid)
        x.order = order
        clock.advance(6)
        await e.ghost_pass(clock.t)
        (q,) = quotes(e, m["slug"])
        self.assertEqual([g["side"] for g in e.ghosts.values()], [late])
        return e, clock, pub, x, m, q

    async def settled(self, e, clock, pub, x, m, win: str, trades_read: bool):
        """The window over and resolved `win`; the settlement with or without the account's trades."""
        self.trade_log = x.trade_log

        async def down(condition_id):
            raise RuntimeError("GET /data/trades: 502 Bad Gateway")
        if not trades_read:
            x.trade_log = down
        clock.t = m_start(m) + mk.period_of("btc") + 61
        pub.results[m["slug"]] = {**m, "closed": True, "outcomePrices": '["1", "0"]' if win == "up" else '["0", "1"]'}
        for _ in range(eng.FILL_LOG_TRIES + 2):
            await e.settle_pass()
            clock.advance(eng.RESULT_RETRY_S + 1)
        x.trade_log = self.trade_log

    async def back(self, e, clock, x):
        """The late side's order readable again: read, restored, and the settlement's passes run."""
        x.order = self.read_order
        clock.advance(eng.RETRY_MAX_S + 10)
        await e.ghost_pass(clock.t)
        for _ in range(3):
            await e.settle_pass()
            clock.advance(5)
        self.assertEqual(e.ghosts, {})

    async def test_a_side_found_after_the_settlement_is_settled_again_and_its_win_claimed(self):
        """The down side read only after the window settled (the trades unreadable at the settlement), and down won: on
        a7a3db6 its 4 shares went into the record, which stayed settled as it was: a loss of 1.47 on record for a
        window that made 0.57, nothing to claim."""
        e, clock, pub, x, m, q = await self.both_filled(late="down")
        await self.settled(e, clock, pub, x, m, "down", trades_read=False)
        self.assertEqual((q["phase"], round(q["pnl"], 2), q["redeem"]), ("settled", -1.47, "none"))
        said = len(e.notes)
        await self.back(e, clock, x)
        self.assertEqual({s: D(o["filled"]) for s, o in q["orders"].items()}, {"up": D(3), "down": D(4)})
        self.assertEqual((q["phase"], round(q["pnl"], 2)), ("settled", 0.57))           # was: -1.47
        self.assertEqual(q["redeem"], "manual")                                          # was: none (paper: left to claim)
        self.assertNotIn("resettle", q)
        (again,) = settlements(e.notes[said:])
        self.assertTrue(again.startswith("重新结算 BTC"), again)                         # not a second window's
        self.assertIn("+0.57", again)

    async def test_a_win_found_after_the_settlement_is_claimed_by_an_account_that_claims(self):
        """The same on an account that claims its wins: nothing was owed at the first settlement (the side read then
        lost); the win found afterwards is claimed, once."""
        e, clock, pub, x, m, q = await self.both_filled(late="down", live=True)
        await self.settled(e, clock, pub, x, m, "down", trades_read=False)
        await e.redeem_pass()
        self.assertEqual((q["redeem"], x.claims), ("none", []))
        await self.back(e, clock, x)
        self.assertEqual(q["redeem"], "pending")                                         # was: none
        for _ in range(2):
            clock.advance(30)
            await e.redeem_pass()
        self.assertEqual((q["redeem"], x.claims), ("done", [(q["condition_id"], None)]))

    async def test_a_losing_side_found_after_the_settlement_leaves_the_claim_made_as_it_was(self):
        """Up won, was settled and claimed; the down side (4 shares, lost) is read after. Its cost goes into the P&L
        (on a7a3db6: 1.53 kept on record for a window that lost 0.43); the claim made is not made again."""
        e, clock, pub, x, m, q = await self.both_filled(late="down", live=True)
        await self.settled(e, clock, pub, x, m, "up", trades_read=False)
        self.assertEqual((q["phase"], round(q["pnl"], 2), q["redeem"]), ("settled", 1.53, "pending"))
        await e.redeem_pass()
        self.assertEqual((q["redeem"], q["redeem_tx"], len(x.claims)), ("done", "0xtx", 1))
        await self.back(e, clock, x)
        self.assertEqual((q["phase"], round(q["pnl"], 2)), ("settled", -0.43))          # was: 1.53
        for _ in range(2):
            clock.advance(30)
            await e.redeem_pass()
        self.assertEqual((q["redeem"], q["redeem_tx"], len(x.claims)), ("done", "0xtx", 1))   # not claimed again

    async def test_a_side_the_settlement_found_in_the_trades_is_settled_once_and_keeps_the_trades_time(self):
        """The trades readable at the settlement: they tell the late side's fill and when it matched. Read afterwards,
        the order changes nothing of the settlement, and the moment of its first fill stays the trade's (on a7a3db6
        it became the moment of the read, long after the window: a first fill "after the start")."""
        e, clock, pub, x, m, q = await self.both_filled(late="down")
        filled_at = x.fill_log[GHOST_DOWN][0][0]
        await self.settled(e, clock, pub, x, m, "down", trades_read=True)
        self.assertEqual((q["phase"], round(q["pnl"], 2), D(q["orders"]["down"]["filled"])), ("settled", 0.57, D(4)))
        said, settled_at = len(e.notes), q["settled_at"]
        await self.back(e, clock, x)
        self.assertEqual((q["phase"], round(q["pnl"], 2), q["settled_at"]), ("settled", 0.57, settled_at))
        self.assertEqual(settlements(e.notes[said:]), [])
        self.assertEqual(q["orders"]["down"]["first_fill"], filled_at)                  # was: the read's moment
        self.assertLess(q["orders"]["down"]["first_fill"], q["start"])


def m_start(m: dict) -> int:
    return mk.parse_slug(m["slug"])[1]


def settlements(notes: list[str]) -> list[str]:
    """The settlement notices among what was said."""
    return [n for n in notes if n.startswith(("结算 ", "重新结算 "))]


# ---------------------------------------------------------------- the smaller ones
class NoMarketProbeTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_check_with_no_market_quoted_says_so(self):
        """PREOPEN_MARKETS=none (every market switched off on the page): on a7a3db6 the check's funds line took the
        first of no window's needs and raised IndexError, so /probe and the start's check said nothing but an error."""
        class Pub:
            async def listings(self, slugs, closed=False):
                return {}

            async def book(self, asset):
                return None
        text = await pr.probe(config.from_env({"PREOPEN_MARKETS": "none"}), Pub(), 1.0)
        self.assertIn("一个市场都不挂", text)


class SpanTypedTest(unittest.TestCase):
    NOW = dt.datetime(2026, 12, 15, 15, 0, tzinfo=mk.BEIJING).timestamp()

    def days(self, frm: str, to: str) -> tuple[str, str]:
        lo, hi = journal.custom_span(frm, to, self.NOW)
        return journal.day_of(lo), journal.day_of(hi - 1)

    def test_a_span_of_this_month_ending_after_today_is_this_years(self):
        """/review 12-01 12-31 typed on 12-15: on a7a3db6 the end, later than tomorrow, was read as last year's and the
        span refused as ending before it starts."""
        self.assertEqual(self.days("12-01", "12-31"), ("2026-12-01", "2026-12-31"))
        self.assertEqual(self.days("12/10", "12/20"), ("2026-12-10", "2026-12-20"))
        lo, hi = journal.custom_span("12-01", "12-31 08:30", self.NOW)
        self.assertEqual(dt.datetime.fromtimestamp(hi, mk.BEIJING).strftime("%Y-%m-%d %H:%M"), "2026-12-31 08:30")

    def test_a_span_typed_backwards_is_still_refused(self):
        for frm, to in (("12-10", "12-05"), ("12-25", "12-20"), ("2026-12-10", "2026-12-05")):
            with self.assertRaises(ValueError, msg=(frm, to)):
                journal.custom_span(frm, to, self.NOW)

    def test_spans_read_as_before_are_still_read_so(self):
        self.assertEqual(self.days("11-18", "11-20"), ("2026-11-18", "2026-11-20"))
        self.assertEqual(self.days("12-20", "12-25"), ("2025-12-20", "2025-12-25"))    # both after tomorrow: last year's
        self.assertEqual(self.days("2025-12-01", "12-31"), ("2025-12-01", "2025-12-31"))


class ResultTest(unittest.TestCase):
    def market(self, prices) -> dict:
        return {"closed": True, "umaResolutionStatus": "resolved", "outcomes": json.dumps(["Up", "Down"]),
                "outcomePrices": json.dumps(prices)}

    def test_a_price_that_is_no_number_is_no_result(self):
        """Gamma's outcomePrices with an empty price beside a 1: on a7a3db6 the two were sorted, None against a number,
        and winner() raised TypeError (the settlement caught it and waited, but took it for a failed read: the prices
        it would say with a late result were not kept)."""
        for prices in (["1", ""], ["", "0"], ["1", None], ["x", "1"]):
            self.assertIsNone(mk.winner(self.market(prices)), prices)

    def test_a_result_is_still_read(self):
        self.assertEqual((mk.winner(self.market(["1", "0"])), mk.winner(self.market(["0", "1"]))), ("up", "down"))
        self.assertIsNone(mk.winner(self.market(["0.5", "0.5"])))


class SettingsFileTest(unittest.IsolatedAsyncioTestCase):
    ENV = {"PREOPEN_MARKETS": "btc", "PREOPEN_AHEAD_MINUTES": "60"}

    async def test_a_settings_file_that_cannot_be_written_is_said_and_nothing_applied(self):
        """The volume full, or gone: on a7a3db6 the OSError went up through the page's and Telegram's handlers as an
        error of the program, not an answer that the setting was not saved."""
        e, *_ = make_engine(settings(**self.ENV))
        c = Console(e, self.ENV, Path(tempfile.mkdtemp()) / "c.json", {})
        before = e.s
        with mock.patch.object(config, "save_overrides", side_effect=OSError(28, "No space left on device")):
            for change in (c.change({"name": "PREOPEN_SHARES", "value": "20"}),
                           c.change({"market": "btc", "name": "PREOPEN_SHARES", "value": "20"}),
                           c.change_many({"PREOPEN_SHARES": "20"}, "每边份数=20")):
                ok, text = await change
                self.assertFalse(ok)
                self.assertIn("没保存", text)
                self.assertIn("No space left", text)
        self.assertIs(e.s, before)
        self.assertEqual(c.overrides, {})


class ConfigNamesTest(unittest.TestCase):
    def test_every_annotation_of_the_settings_module_names_something(self):
        """parse_strategy was annotated with typing.Any, never imported: nothing at run time (annotations are not
        evaluated), an error for whatever reads them."""
        for name, f in vars(config).items():
            if callable(f) and getattr(f, "__module__", "") == config.__name__ and not isinstance(f, type):
                typing.get_type_hints(f)


if __name__ == "__main__":
    unittest.main()

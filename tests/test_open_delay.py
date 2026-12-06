"""12-06, asked to try it: the wait between a market seen open and its first order (3 s on a V2 market, 0.6 s on an old
one) lands that order in the opening rush, answered 429 at nearly every opening. PREOPEN_OPEN_DELAY_SECONDS sets the
wait, for all markets or (PREOPEN_MARKET_SETTINGS) one alone, to try an earlier one on one market beside the others;
🩺 最近开盘 sets the waits side by side: refused how, resting how soon, and how many shares at its price were ahead of
it when it rested (a book read just after)."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from helpers import T0, drain, make_engine, settings, tick, unpark

from preopen import config
from preopen import engine as eng
from preopen import markets as mk
from preopen.console import Console

ENV = {"PREOPEN_MARKETS": "btc,eth", "PREOPEN_AHEAD_MINUTES": "60"}


def own(market, **values):
    return {"PREOPEN_MARKET_SETTINGS": json.dumps({market: values})}


def quotes(e, slug, phase=None):
    return [q for q in e.ledger.rows.values() if q["slug"] == slug and (phase is None or q["phase"] == phase)]


async def seen_open(e, clock, pub, coins=("btc", "eth"), start=T0 + 1800):
    """Fresh listings, shut when found, then seen accepting: their first orders wait from this moment."""
    for coin in coins:
        m = pub.list_window(coin, start, created=clock.t - 80, accepting=None, active=False)
        pub.not_accepting.add(m["conditionId"])
    await e.account_once()
    await e.discover()
    await drain(e)
    pub.not_accepting.clear()
    unpark(e)
    await drain(e)
    return [mk.slug_of(coin, start) for coin in coins]


class SettingTest(unittest.TestCase):
    def test_empty_is_by_the_version_else_seconds_to_a_tenth(self):
        self.assertIsNone(config.from_env(ENV).open_delay_s)
        for raw, want in (("", None), ("auto", None), ("0", 0.0), ("0.3", 0.3), ("2", 2.0), ("10", 10.0)):
            self.assertEqual(config.from_env({**ENV, "PREOPEN_OPEN_DELAY_SECONDS": raw}).open_delay_s, want, raw)
        for raw in ("0.25", "11", "-1", "soon"):
            with self.assertRaises(config.ConfigError, msg=raw):
                config.from_env({**ENV, "PREOPEN_OPEN_DELAY_SECONDS": raw})
        # the automatic wait is said as the engine has it
        self.assertIn(f"V2 市场 {eng.OPEN_SETTLE_V2_S:g} 秒", config.OPEN_DELAY_AUTO)
        self.assertIn(f"旧市场 {eng.OPEN_SETTLE_S:g} 秒", config.OPEN_DELAY_AUTO)

    def test_one_market_may_have_its_own(self):
        s = config.from_env({**ENV, **own("eth", PREOPEN_OPEN_DELAY_SECONDS="0.3")})
        self.assertEqual((s.for_market("eth").open_delay_s, s.for_market("btc").open_delay_s), (0.3, None))
        self.assertEqual(s.own_text("eth"), "开放后 0.3 秒发第一张单")
        self.assertEqual(config.current_values(s.for_market("eth"))["PREOPEN_OPEN_DELAY_SECONDS"], "0.3")
        self.assertEqual(config.current_values(s)["PREOPEN_OPEN_DELAY_SECONDS"], "")
        s = config.from_env({**ENV, "PREOPEN_OPEN_DELAY_SECONDS": "1", **own("eth", PREOPEN_OPEN_DELAY_SECONDS="")})
        self.assertEqual(s.own_text("eth"), f"开放后自动等（{config.OPEN_DELAY_AUTO}）再发第一张单")   # back to automatic
        with self.assertRaises(config.ConfigError):
            config.from_env({**ENV, **own("eth", PREOPEN_OPEN_DELAY_SECONDS="0.05")})

    def test_the_page_offers_it_alone_and_per_market(self):
        self.assertIn("PREOPEN_OPEN_DELAY_SECONDS", config.MARKET_KEYS)
        self.assertIn("PREOPEN_OPEN_DELAY_SECONDS", config.CONTROL_KEY_SET)
        form = config.CONTROL_FORMS["PREOPEN_OPEN_DELAY_SECONDS"]
        self.assertEqual((form["kind"], form["presets"][0]), ("text", ""))
        self.assertIn(config.OPEN_DELAY_AUTO, form["empty"])


class OpeningWaitTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_market_with_its_own_wait_goes_then_and_the_others_as_before(self):
        e, clock, pub, x = make_engine(settings(**own("eth", PREOPEN_OPEN_DELAY_SECONDS="0.3")))
        btc, eth = await seen_open(e, clock, pub)
        loop = asyncio.get_running_loop()
        self.assertEqual(x.placed, [])                                # seen open: neither sent at once
        self.assertAlmostEqual(e.timers[eth].when() - loop.time(), 0.3, delta=0.1)
        self.assertAlmostEqual(e.timers[btc].when() - loop.time(), eng.OPEN_SETTLE_S, delta=0.1)   # an old market: 0.6 s
        clock.advance(0.3)
        unpark(e)
        await drain(e)
        self.assertEqual({spec.ref.split("#")[0] for spec in x.placed}, {eth})
        clock.advance(eng.OPEN_SETTLE_S - 0.3)
        unpark(e)
        await drain(e)
        self.assertEqual({spec.ref.split("#")[0] for spec in x.placed}, {btc, eth})
        self.assertAlmostEqual(quotes(e, eth)[0]["placed"] - quotes(e, eth)[0]["opened"], 0.3, delta=0.01)
        self.assertEqual((e.openings[eth]["delay"], e.openings[btc]["delay"]), (0.3, eng.OPEN_SETTLE_S))
        lines = e.openings_summary()                                  # a line for each wait
        self.assertEqual([line.split("：")[0] for line in lines], ["开放后 0.3 秒发的 1 场", "开放后 0.6 秒发的 1 场"])
        check = e.check_text()
        self.assertIn("等 0.3 秒发", check)
        self.assertIn("开放后 0.6 秒发的 1 场：1 场第一次就挂上", check)

    async def test_a_global_wait_holds_every_market(self):
        e, clock, pub, x = make_engine(settings(PREOPEN_OPEN_DELAY_SECONDS="2"))
        btc, eth = await seen_open(e, clock, pub)
        clock.advance(eng.OPEN_SETTLE_S)
        unpark(e)
        await drain(e)
        self.assertEqual(x.placed, [])                                # the usual 0.6 s is not enough now
        clock.advance(2 - eng.OPEN_SETTLE_S)
        unpark(e)
        await drain(e)
        self.assertEqual({spec.ref.split("#")[0] for spec in x.placed}, {btc, eth})

    async def test_changing_it_moves_no_resting_order(self):
        e, clock, pub, x = make_engine(settings(**ENV))
        pub.list_range(["btc", "eth"], mk.window_starts(clock.t, e.s)[:2])
        await tick(e)
        resting = sorted(q["key"] for q in e.ledger.rows.values() if q["phase"] == "active")
        self.assertEqual(len(resting), 4)
        with tempfile.TemporaryDirectory() as d:
            c = Console(e, ENV, Path(d) / "c.json", {})
            ok, text = await c.change({"market": "eth", "name": "PREOPEN_OPEN_DELAY_SECONDS", "value": "0.3"})
            self.assertTrue(ok, text)
            self.assertEqual(e.s.for_market("eth").open_delay_s, 0.3)
            self.assertIn("（ETH PREOPEN_OPEN_DELAY_SECONDS （空） → 0.3）", text)   # what changed, not "数值没变"
            ok, text = await c.change({"name": "PREOPEN_OPEN_DELAY_SECONDS", "value": "1"})
            self.assertTrue(ok, text)
            self.assertEqual((e.s.open_delay_s, e.s.for_market("eth").open_delay_s), (1.0, 0.3))
        self.assertEqual(sorted(q["key"] for q in e.ledger.rows.values() if q["phase"] == "active"), resting)


class QueueAheadTest(unittest.IsolatedAsyncioTestCase):
    async def test_what_rested_at_its_price_when_its_first_level_rested(self):
        e, clock, pub, x = make_engine()
        btc, eth = await seen_open(e, clock, pub)
        listing = e.listings[eth]
        pub.books[listing.up] = {"bids": [{"price": "0.49", "size": "900"}, {"price": "0.48", "size": "50"}], "asks": []}
        pub.books[listing.down] = {"bids": [{"price": "0.49", "size": "640.5"}], "asks": []}
        clock.advance(eng.OPEN_SETTLE_S)
        unpark(e)
        await drain(e)
        await asyncio.gather(*list(e.side_tasks))
        self.assertEqual(e.openings[eth]["ahead"], (900, 640.5))       # paper: its own order is on no book
        self.assertEqual(e.openings[btc]["ahead"], (0, 0))
        self.assertIn("挂上时同价排在前面 涨 900 / 跌 640.5 份", "\n".join(e.openings_text()))
        self.assertIn("挂上时同价排在前面中位 320 份（4 边读到）", e.openings_summary()[0])   # of 0, 0, 640.5, 900
        e.read_queue(listing, quotes(e, eth)[0], clock.t)            # once a window
        self.assertEqual(len(e.side_tasks), 0)

    async def test_live_its_own_order_is_taken_off_and_a_side_not_showing_it_is_unknown(self):
        e, clock, pub, x = make_engine()
        listing = SimpleNamespace(slug="eth-updown-5m-1", coin="eth", start=T0 + 3600, version="v2", opened=clock.t,
                                  up="111", down="222")
        e.note_opening(listing, clock.t + 3.0, clock.t + 3.1, "挂上")
        pub.books["111"] = {"bids": [{"price": "0.49", "size": "130"}], "asks": []}
        pub.books["222"] = {"bids": [{"price": "0.49", "size": "7"}], "asks": []}   # its own 10 not shown yet
        x.live = True
        try:
            e.read_queue(listing, {"price": "0.49", "shares": "10"}, clock.t + 3.1)
        finally:
            x.live = False
        await asyncio.gather(*list(e.side_tasks))
        self.assertEqual(e.openings[listing.slug]["ahead"], (120, None))
        self.assertIn("涨 120 / 跌 ? 份", "\n".join(e.openings_text()))

    async def test_a_failed_read_leaves_the_timeline_as_it_was(self):
        e, clock, pub, x = make_engine()
        listing = SimpleNamespace(slug="eth-updown-5m-1", coin="eth", start=T0 + 3600, version="v2", opened=clock.t,
                                  up="111", down="222")
        e.note_opening(listing, clock.t + 3.0, clock.t + 3.1, "挂上")

        async def broken(asset):
            raise RuntimeError("boom")
        pub.book = broken
        e.read_queue(listing, {"price": "0.49", "shares": "10"}, clock.t + 3.1)
        await asyncio.gather(*list(e.side_tasks))
        self.assertIsNone(e.openings[listing.slug]["ahead"])
        self.assertNotIn("排在前面", "\n".join(e.openings_text()))


if __name__ == "__main__":
    unittest.main()

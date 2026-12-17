"""12-17, the user's 撤单时间回放: BTC's cancel time 66 秒 and ETH's 70 秒 read 「算不出」. The replay took its earliest
time from the fixed choices (60, 90, …) only, so a time between two of them could never be replayed, even when every
window had been cancelled at it. And the markets with too few fills were said one by one in the advice (20 of them,
most 「成交还少（0 场），先不看」), and again line by line in Telegram's review."""
import unittest

from helpers import T0
from test_review_basis import rec
from test_review_counts import adverse, by_start, honest

from preopen import journal

NOW = T0 + 300 * 200


def at(coin, i, n, lead, fill_lead, result="up"):
    """`coin`'s windows i..i+n, cancelled `lead` seconds ahead, each with 10 up bought `fill_lead` seconds ahead."""
    return [rec(coin, T0 + 300 * k, 0, result, {"up": [(fill_lead, 10)]}, cancel_lead=lead) for k in range(i, i + n)]


def quiet(coin, n):
    """`coin`'s windows that rested to their cancel time and never filled."""
    return [rec(coin, T0 + 300 * k, 0, "up", {}, cancel_lead=10.0) for k in range(n)]


class BaseTest(unittest.TestCase):
    def test_the_time_in_force_is_one_of_the_choices(self):
        self.assertEqual(journal.base_of([65.9] * 10), 90)                 # as before: the next fixed choice up
        self.assertEqual(journal.base_of([65.9] * 10, 66), 66)             # 66 秒 in force: replayed from it
        self.assertEqual(journal.base_of([65.9] * 8 + [89.9] * 2, 66), 66)   # 8 of 10 rested until 66 秒
        self.assertEqual(journal.base_of([65.9] * 7 + [89.9] * 3, 66), 90)   # 3 of 10 at an older 90 秒: not
        self.assertEqual(journal.base_of([59.0] * 10, 66), 60)             # a fixed choice still comes first
        self.assertEqual(journal.base_of([], 66), journal.CANCEL_CHOICES[0])
        self.assertEqual(journal.base_of([65.9] * 10, None), 90)
        self.assertEqual(journal.base_of([65.9] * 10, 0), 90)


class ByMarketTest(unittest.TestCase):
    def records(self):
        # BTC (66 秒): 20 windows bought 100 s ahead and won, 20 bought 80 s ahead and lost: 90 秒 is its best
        btc = at("btc", 0, 20, 65.9, 100) + at("btc", 20, 20, 65.9, 80, result="down")
        # ETH (70 秒): 20 windows bought 80 s ahead and won: the time it has is its best
        eth = at("eth", 0, 20, 69.9, 80)
        return by_start(btc + eth)

    def test_a_cancel_time_between_the_choices_is_replayed(self):
        j = journal.journal(self.records(), NOW, 60, cancel_times={"BTC": 66, "ETH": 70})
        c = j["cancel"]
        m = {x["market"]: x for x in c["by_market"]}
        btc, eth = m["BTC"], m["ETH"]
        self.assertEqual((btc["base"], btc["cands"][0], btc["current"], btc["current_pnl"]), (66, 66, 66, 12.0))
        self.assertEqual((btc["baseline"], btc["state"], btc["recommend"], btc["gain"]), ("现在的开场前 66 秒", "change", 90, 94.0))
        self.assertIn("BTC 改成开场前 90 秒（40 场比现在的开场前 66 秒多 94.00，有成交的从 40 场变成 20 场）", btc["advice"])
        self.assertEqual((eth["base"], eth["current_pnl"], eth["state"]), (70, 106.0, "keep"))
        self.assertEqual(eth["advice"], "ETH 不用改（现在的开场前 70 秒已经最好：20 场 +106.00）")
        # read 「66 秒（算不出）」 and 「比当时撤得早都不更好」 before
        text = journal.review_text([], NOW, 60, j=j)
        self.assertIn("BTC：实际 +12.00，现在的开场前 66 秒 +12.00，最好开场前 90 秒 +106.00：改成开场前 90 秒", text)

    def test_windows_cancelled_earlier_under_an_older_time_still_cannot_replay_it(self):
        """Half of BTC's windows were cancelled at 90 秒 (its time before): at 66 秒 they had no orders left, so 66 秒
        cannot be replayed for the whole sample, and the market is compared with what happened."""
        btc = at("btc", 0, 10, 65.9, 100) + at("btc", 10, 10, 89.9, 100)
        c = journal.journal(by_start(btc + at("eth", 0, 20, 69.9, 80)), NOW, 60, cancel_times={"BTC": 66, "ETH": 70})["cancel"]
        btc_m = next(x for x in c["by_market"] if x["market"] == "BTC")
        self.assertEqual((btc_m["base"], btc_m["current_pnl"], btc_m["baseline"]), (90, None, "实际"))

    def test_the_whole_replays_from_the_global_time_in_force(self):
        c = journal.cancel_review(at("btc", 0, 20, 65.9, 100) + at("btc", 20, 20, 65.9, 80, result="down"), NOW, current=66)
        self.assertEqual((c["base"], c["cands"][0], c["recommend"]), (66, 66, 90))
        self.assertEqual(c["baseline"]["pnl"], 12.0)


class ThinMarketsTest(unittest.TestCase):
    NOW = T0 + 300 * 100

    def test_the_thin_markets_are_one_clause(self):
        records = by_start(adverse("btc", 0) + honest("eth", 0) + honest("sol", 0, 5) + honest("xrp", 0, 3) + quiet("doge", 4))
        j = journal.journal(records, self.NOW, 10)
        c = j["cancel"]
        self.assertTrue(c["split"])
        self.assertEqual(c["market_advice"],
                         "BTC 改成开场前 30 秒（40 场比现在的开场前 10 秒多 94.00，有成交的从 40 场变成 20 场）；"
                         "ETH 不用改（现在的开场前 10 秒已经最好：20 场 +106.00）；另有 3 个市场有成交的不到 20 场，先不看")
        self.assertNotIn("成交还少（", c["advice"])
        self.assertEqual({x["market"] for x in c["by_market"] if x["state"] == "thin"}, {"SOL", "XRP", "DOGE"})   # rows kept
        text = journal.review_text([], self.NOW, 10, j=j)
        self.assertIn("\n    另有 3 个市场有成交的不到 20 场，先不看", text)
        self.assertNotIn("SOL：", text)
        self.assertIn("    BTC：实际 +12.00", text)

    def test_one_thin_market_is_said_as_itself(self):
        records = by_start(adverse("btc", 0) + honest("eth", 0) + honest("sol", 0, 5))
        j = journal.journal(records, self.NOW, 10)
        self.assertTrue(j["cancel"]["market_advice"].endswith("；SOL 成交还少（5 场），先不看"))
        self.assertIn("SOL：实际", journal.review_text([], self.NOW, 10, j=j))


if __name__ == "__main__":
    unittest.main()

"""复盘的「按被吃的份数」: the one-sided shares of each settled window by how many were taken on that side: where bigger
takes win less than their price, size is being picked off (12-03, from the public trades: on ETH 10 shares or fewer
lost 2¢ a share and 30 to 60 lost 16¢, while on BTC the bigger takes won more)."""
import unittest

from helpers import T0
from test_export import read
from test_review_basis import rec

from preopen import export, journal, web

NOW = T0 + 86400


def picked_off():
    """Small takes at a coin's toss, big ones (two levels swept) mostly lost."""
    out = []
    for i in range(40):     # 10 shares a window: 20 won, 20 lost
        out.append(rec("eth", T0 + 300 * i, 0, "up" if i % 2 else "down", {"up": [(100, 10)]}))
    for i in range(40, 76):  # 30 + 20 swept on one side: 6 won of 36 (30 windows at least: one end of the verdict)
        result = "up" if i < 46 else "down"
        out.append(rec("eth", T0 + 300 * i, 0, result, {"up": [(100, 30)]}, shares=30))
        out.append(rec("eth", T0 + 300 * i, 1, result, {"up": [(100, 20)]}, price="0.44", shares=20))
    return out


class TakesTest(unittest.TestCase):
    def test_five_big_windows_are_not_a_verdict(self):
        """Audit 96203d7: 200 shares were the only gate, and five windows of 40 shares passed it: a fair coin read
        "picked off" in about half the runs. Both ends need 30 windows, and a gap more than a coin's toss explains."""
        import random
        rng, bad = random.Random(1), 0
        for _ in range(200):
            recs = [rec("btc", T0 + 300 * i, 0, rng.choice(("up", "down")), {"up": [(100, 10)]}) for i in range(60)]
            recs += [rec("btc", T0 + 300 * (100 + i), 0, rng.choice(("up", "down")), {"up": [(100, 40)]}, shares=40) for i in range(40)]
            bad += journal.takes_read(journal.journal(recs, NOW, 60)["by_take"])["tone"] == "bad"
        self.assertLess(bad, 10)   # one-sided, two standard errors: about 2% of fair runs
        five = [rec("btc", T0 + 300 * i, 0, "up" if i % 2 else "down", {"up": [(100, 10)]}) for i in range(40)]
        five += [rec("btc", T0 + 300 * (100 + i), 0, "down" if i < 3 else "up", {"up": [(100, 40)]}, shares=40) for i in range(5)]
        self.assertEqual(journal.takes_read(journal.journal(five, NOW, 60)["by_take"])["tone"], "thin")
        both_losing = [{"shares": 9000.0, "pnl": -900.0, "windows": 900}, {"shares": 0.0, "pnl": 0.0, "windows": 0},
                       {"shares": 9000.0, "pnl": -450.0, "windows": 900}, {"shares": 0.0, "pnl": 0.0}, {"shares": 0.0, "pnl": 0.0}]
        self.assertEqual(journal.takes_read(both_losing)["tone"], "")   # -10¢ and -5¢ a share: not "good"

    def test_bigger_takes_that_win_less_are_said(self):
        j = journal.journal(picked_off(), NOW, 60)
        rows = {r["name"]: r for r in j["by_take"]}
        small, big = rows["10 份以内"], rows["30～60 份"]
        self.assertEqual((small["windows"], small["shares"], small["win_rate"], small["breakeven"]), (40, 400.0, 50.0, 47.0))
        self.assertEqual((big["windows"], big["shares"], big["win_rate"]), (36, 1800.0, 16.7))
        self.assertAlmostEqual(big["breakeven"], 45.8)                                # 30 at 47¢ and 20 at 44¢
        self.assertEqual((small["per_share"], round(big["per_share"], 1)), (3.0, -29.1))
        self.assertAlmostEqual(sum(r["pnl"] for r in j["by_take"]), j["totals"]["range"]["pnl"])   # all one-sided here
        self.assertIn("被吃得多的亏得多：一边 30 份以内每份 +3.0¢，30 份以上每份 -29.1¢", j["take_verdict"])
        text = journal.review_text([], NOW, 60, "ETH", 0.0, j)
        self.assertIn("【按被吃的份数】", text)
        self.assertIn("30～60 份：36 场 1800 份，赢 17%（保本 46%），每份 -29.1¢", text)

    def test_pairs_are_left_out_and_a_thin_sample_is_not_called(self):
        records = [rec("btc", T0, 0, "up", {"up": [(100, 10)], "down": [(90, 10)]}),      # a pair: locked, not taken
                   rec("btc", T0 + 300, 0, "up", {"up": [(100, 30)], "down": [(90, 10)]}, shares=30)]   # 20 left alone
        j = journal.journal(records, NOW, 60)
        rows = {r["name"]: r for r in j["by_take"]}
        self.assertEqual((rows["10 份以内"]["shares"], rows["10～30 份"]["shares"], rows["10～30 份"]["thin"]), (0.0, 20.0, True))
        self.assertIn("样本还少", j["take_verdict"])
        even = [rec("btc", T0 + 300 * i, 0, "up" if i % 2 else "down", {"up": [(100, 10)]}) for i in range(30)]
        even += [rec("btc", T0 + 300 * (40 + i), 0, "up" if i % 2 else "down", {"up": [(100, 50)]}, shares=50) for i in range(30)]
        self.assertIn("被吃多少差别不大", journal.journal(even, NOW, 60)["take_verdict"])

    def test_in_the_workbook_and_on_the_page(self):
        data, _ = export.build(picked_off(), NOW, 60, None, "全部", refusal_log=[], settings={}, settings_log=[], mode="模拟")
        rows = read(data)["方向"]
        head = next(i for i, r in enumerate(rows) if r and r[0].startswith("按被吃的份数"))
        self.assertEqual(rows[head + 1][0], "10 份以内")
        self.assertEqual(rows[head + 2][:2], ["30～60 份", "1800"])
        self.assertTrue(rows[head + 3][1].startswith("被吃得多的亏得多"))
        page = web.PAGE_HTML.decode()
        self.assertIn('id="jTake"', page)
        self.assertIn("d.by_take", page)


if __name__ == "__main__":
    unittest.main()

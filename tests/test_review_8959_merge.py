"""The 8959dcf review's fixes where the page's and the server's met: Telegram's /review offers only a cancel time its
button can apply (as the page's replay), the CSVs' names (Telegram's and the page's), the fills' links, the notes."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main  # noqa: E402
from helpers import T0, Clock, make_engine, settings  # noqa: E402
from test_review_8959_server import LATER, console_on, lead_windows  # noqa: E402

from preopen import config, journal  # noqa: E402
from preopen.web import PAGE  # noqa: E402


def engine_on(test: unittest.TestCase, records=(), **env: str):
    e, *_ = make_engine(settings(**env), clock=Clock(LATER))
    test.addCleanup(e.ledger.close)
    for q in records:
        e.save(q)
    return e


class TelegramButtonTest(unittest.TestCase):
    """/review's 改成开场前 X 撤单 button was the unchecked best: 30 分 with PREOPEN_AHEAD_MINUTES=15, which the tap
    then had refused (PREOPEN_AHEAD_MINUTES=15 太小). It is the page's recommendation now."""

    def first_button(self, e) -> dict:
        return main.review(e, []).markup["inline_keyboard"][0][0]

    def test_the_button_is_a_time_the_settings_take(self):
        b = self.first_button(engine_on(self, lead_windows("btc"), PREOPEN_MARKETS="btc", PREOPEN_AHEAD_MINUTES="15"))
        self.assertEqual((b["callback_data"], b["text"]), ("set_cancel_240", "改成开场前 4 分撤单"))   # was: 1800

    def test_kept_settings_that_take_the_best_get_it(self):
        b = self.first_button(engine_on(self, lead_windows("btc"), PREOPEN_MARKETS="btc", PREOPEN_AHEAD_MINUTES="60"))
        self.assertEqual(b["callback_data"], "set_cancel_1800")

    def test_kept_one_market_changes_its_own(self):
        e = engine_on(self, lead_windows("btc") + lead_windows("eth"), PREOPEN_MARKETS="btc,eth", PREOPEN_AHEAD_MINUTES="60")
        self.assertEqual(main.review(e, ["btc"]).markup["inline_keyboard"][0][0]["callback_data"], "set_cancel_1800_btc")


class TelegramCsvTest(unittest.TestCase):
    """/export csv named its files with every market chosen (30 of them: past the 255 bytes a name may have) and replayed
    the cancel times unchecked."""

    def test_thirty_markets_make_short_names_and_the_replay_is_checked(self):
        e = engine_on(self, PREOPEN_MARKETS="btc", PREOPEN_AHEAD_MINUTES="60")
        with mock.patch.object(journal, "journal", wraps=journal.journal) as review:
            reply = main.export(e, ["csv", *config.KNOWN_MARKETS[:30]])
        self.assertTrue(callable(review.call_args.kwargs.get("cancel_refused")))
        names = [name for name, _ in reply.files]
        self.assertEqual(len(names), 6)   # 撤单准时 too (12-17)
        for name in names:
            self.assertIn("等30个市场", name)
            self.assertLessEqual(len(name.encode("utf-8")), 200, name)

    def test_kept_three_markets_are_named(self):
        e = engine_on(self, PREOPEN_MARKETS="btc", PREOPEN_AHEAD_MINUTES="60")
        self.assertTrue(main.export(e, ["csv", "btc", "eth", "sol"]).files[0][0].startswith("市场盈亏_BTCETHSOL_"))


class PageCsvNameTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_span_of_days_reads_from_to(self):
        """The page's CSV dropped the ～ of 11-18 ～ 11-20: preopen-quotes-11-1811-20.csv (the workbook says 至)."""
        c = console_on(self, {"PREOPEN_MARKETS": "btc", "PREOPEN_AHEAD_MINUTES": "60"})
        name, _ = await c.csv("quotes", {"range": "custom", "from": "2026-11-18", "to": "2026-11-20"})
        self.assertEqual(name, "preopen-quotes-11-18至11-20.csv")
        self.assertEqual((await c.csv("quotes", {"range": "7d"}))[0], "preopen-quotes-近7天.csv")   # as it was


class FillLinkTest(unittest.TestCase):
    def test_a_fill_row_carries_its_market(self):
        """成交明细 links each row to its market on Polymarket: the row says which."""
        records = lead_windows("btc", 2)
        d = journal.journal(records, LATER)
        self.assertEqual({x["slug"] for x in d["detail"]}, {q["slug"] for q in records})
        self.assertNotIn("slug", journal.detail_table(records)[0])   # the CSV's columns are as they were


class NotesTest(unittest.TestCase):
    def test_the_star_says_when_it_is_the_best_the_settings_take(self):
        self.assertIn('★ 是${C.limit && C.state !== "blocked" ? "现在的设置允许的里" : ""}最好的一行'
                      '${C.state === "blocked" ? "（现在的设置改不了，见上面）" : ""}', PAGE)

    def test_the_button_says_the_time_as_the_advice_does(self):
        self.assertIn('function secsLabel(v) { return v < 120 || v % 60 ? v + " 秒" : v / 60 + " 分"; }', PAGE)
        self.assertIn('改成开场前 ${esc(secsLabel(rec))}撤单</button>', PAGE)
        self.assertIn('撤单改成开场前 ${secsLabel(rec)}？', PAGE)

    def test_the_models_note_names_the_coins_correlation(self):
        self.assertIn("同一场各个加密币的结果又往往同方向，都算进去了；商品、指数、美股按各自独立算", PAGE)


if __name__ == "__main__":
    unittest.main()

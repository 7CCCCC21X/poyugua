"""12-09, the review page walked through as its user (a phone and a desktop, 88,000 records): eighteen screens with
the conclusions scattered through them, nothing said while the review was worked out, tables cut at the edge with no
sign, no way to get a file inside Telegram. What the server does for the page's new shape: the review in a few lines
(结论), the replay saying plainly when "the best cancel time" is not to trade, the settings' Chinese names for the
changes table, and the Excel file sent into the Telegram chat."""
import asyncio
import json
import re
import tempfile
import unittest
from pathlib import Path

from helpers import T0, Clock, make_engine, settings
from test_by_take import picked_off
from test_review_basis import ENV, rec

import main
from preopen import config, journal, web
from preopen.console import SEND_GAP_S, Console
from preopen.telegram import Telegram

NOW = T0 + 86400
WEB_KEY = "correct-horse-battery"
JSON = {"authorization": "Bearer " + WEB_KEY, "content-type": "application/json"}


def by_start(records):
    return sorted(records, key=lambda q: (q["start"], q["coin"], q["level"]))


class CancelLineTest(unittest.TestCase):
    NOW = T0 + 300 * 30

    def test_no_change_and_a_change_follow_the_replay(self):
        tie = [rec(c, T0 + 300 * i, 0, "up", {"up": [(400, 10)]}, cancel_lead=10.0) for i in range(10) for c in ("btc", "eth")]
        j = journal.journal(by_start(tie), self.NOW, 60)
        self.assertEqual((j["cancel"]["state"], j["cancel"]["gain"], j["cancel"]["recommend"]), ("keep", 0.0, None))
        self.assertTrue(j["cancel"]["advice"].startswith("现在的撤单时间（开场前 60 秒）已经是这些记录里最好的"))
        late = [rec(c, T0 + 300 * i, 0, "down", {"up": [(20, 10)]}, cancel_lead=10.0) for i in range(10) for c in ("btc", "eth")]
        early = [rec(c, T0 + 300 * i, 1, "up", {"up": [(400, 10)]}, price="0.40", cancel_lead=10.0) for i in range(10) for c in ("btc", "eth")]
        j = journal.journal(by_start(late + early), self.NOW, 10)
        self.assertEqual((j["cancel"]["state"], j["cancel"]["gain"], j["cancel"]["recommend"]), ("change", 94.0, 30))
        self.assertTrue(j["cancel"]["advice"].startswith("改成开场前 30 秒撤单最好：这 20 场会是"))

    def test_a_change_says_the_fills_it_costs(self):
        """Half the windows filled 20 s ahead and lost, half 400 s ahead and won: cancelling 30 s ahead keeps ten of
        the twenty. The advice says so (the gain alone read as free money): the page's 结论 line did, gone 12-17."""
        records = [rec("btc", T0 + 300 * i, 0, "down", {"up": [(20, 10)]}, cancel_lead=10.0) for i in range(10)]
        records += [rec("eth", T0 + 300 * i, 0, "up", {"up": [(400, 10)]}, cancel_lead=10.0) for i in range(10)]
        j = journal.journal(by_start(records), self.NOW, 10)
        self.assertEqual((j["cancel"]["state"], j["cancel"]["recommend"]), ("change", 30))
        self.assertEqual(j["cancel"]["advice"], "改成开场前 30 秒撤单最好：这 20 场会是 +53.00 美元，比现在的开场前 10 秒（+6.00）多 47.00，"
                                             "有成交的从 20 场变成 10 场")

    def test_the_best_time_that_fills_nothing_is_not_offered_as_a_change(self):
        """Every fill lost: the replay's best was to cancel before any of them, said as 改成开场前 2 分撤单最好 with a
        button to apply it, on the page and on Telegram."""
        lost = [rec(c, T0 + 300 * i, 0, "down", {"up": [(100, 10)]}, cancel_lead=10.0) for i in range(10) for c in ("btc", "eth")]
        j = journal.journal(by_start(lost), self.NOW, 60)
        c = j["cancel"]
        self.assertEqual((c["state"], c["recommend"], c["best"], c["gain"]), ("losing", None, 120, 94.0))
        self.assertTrue(c["advice"].startswith("这些记录里什么时候撤都不赚：最好的是开场前 2 分就撤，那样一场都不成交"))
        self.assertIn("少亏 94.00", c["advice"])
        e, clock, pub, x = make_engine(settings(**ENV, PREOPEN_CANCEL_SECONDS="60"), clock=Clock(self.NOW))
        for q in by_start(lost):
            e.save(q)
        reply = main.review(e, [])
        self.assertNotIn("set_cancel", json.dumps(reply.markup))             # was: a button 改成开场前 2 分撤单
        self.assertIn("什么时候撤都不赚", reply.text)


class TakesTest(unittest.TestCase):
    def test_how_it_reads_goes_with_the_sentence(self):
        def read(records):
            return journal.takes_read(journal.journal(records, NOW, 60)["by_take"])
        even = [rec("btc", T0 + 300 * i, 0, "up" if i % 2 else "down", {"up": [(100, 10)]}) for i in range(30)]
        same = even + [rec("btc", T0 + 300 * (40 + i), 0, "up" if i % 2 else "down", {"up": [(100, 50)]}, shares=50) for i in range(30)]
        more = even + [rec("btc", T0 + 300 * (40 + i), 0, "up" if i % 5 else "down", {"up": [(100, 50)]}, shares=50) for i in range(30)]
        bad = read(picked_off())
        self.assertEqual((bad["tone"], bad["small"], round(bad["big"], 1)), ("bad", 3.0, -29.1))
        self.assertEqual((read(same)["tone"], read(more)["tone"], read(even[:5])["tone"]), ("", "good", "thin"))
        self.assertEqual(read(even[:5])["small"], None)
        j = journal.journal(picked_off(), NOW, 60)
        self.assertEqual(j["take_verdict"], journal.takes_read(j["by_take"])["text"])   # the sentence the tables print


class SendTest(unittest.IsolatedAsyncioTestCase):
    async def console(self, send_file=None):
        e, clock, pub, x = make_engine(settings(**ENV), clock=Clock(T0 + 300 * 40))
        for i in range(30):
            e.save(rec("btc", T0 + 300 * i, 0, "up" if i % 3 else "down", {"up": [(100, 10)]}))
            e.save(rec("eth", T0 + 300 * i, 0, "down", {"up": [(100, 10)]}))
        return Console(e, ENV, Path(tempfile.mkdtemp()) / "c.json", {}, send_file=send_file), e

    async def test_the_file_goes_into_the_chat_for_the_filter_shown(self):
        sent = []
        c, e = await self.console(lambda name, data, caption="": sent.append((name, data, caption)))
        text = await c.action({"action": "send_export", "query": {"range": "all", "coins": "btc"}})
        (name, data, caption), = sent
        self.assertTrue(name.startswith("复盘_全部_BTC_") and name.endswith(".xlsx"), name)
        self.assertEqual(data[:2], b"PK")                                    # the workbook itself
        self.assertEqual(caption, "📤 网页复盘导出的 全部 · BTC：第一张「总览」写着每张表看什么")
        self.assertEqual(text, "已交给机器人，几秒后在 Telegram 聊天里收到：" + name)
        self.assertIn("send_export", Console.ACTIONS)

    async def test_no_bot_a_full_queue_and_a_bad_filter_are_said(self):
        c, e = await self.console()
        with self.assertRaisesRegex(ValueError, "没配置 Telegram 机器人"):
            await c.action({"action": "send_export"})
        full, _ = await self.console(lambda *a: False)
        with self.assertRaisesRegex(ValueError, "发件队列满了"):
            await full.action({"action": "send_export", "query": {"range": "all"}})
        sent = []
        picky, _ = await self.console(lambda *a: sent.append(a))
        with self.assertRaises(ValueError):
            await picky.action({"action": "send_export", "query": {"range": "custom", "from": "x", "to": "y"}})
        self.assertEqual(sent, [])                                           # not everything instead
        await picky.action({"action": "send_export", "query": "range=all"})  # not a filter at all: the whole review
        self.assertEqual(len(sent), 1)                                       # (and no wait after the ones that failed)

    async def test_one_file_at_a_time_and_a_few_seconds_apart(self):
        """The page's button is a tap; a script (or a stuck key) asking over and over had each file made and left
        waiting in the trading process for Telegram to take it."""
        sent = []
        c, e = await self.console(lambda name, data, caption="": sent.append(name))
        asks = await asyncio.gather(*(c.action({"action": "send_export", "query": {"range": "all", "coins": coin}})
                                      for coin in ("btc", "eth", "btc,eth")), return_exceptions=True)
        self.assertEqual(len(sent), 1)
        self.assertEqual([type(a) for a in asks], [str, ValueError, ValueError])
        self.assertRegex(str(asks[1]), r"刚发过一份，\d 秒后再点|上一份还在生成")
        c._sent_at -= SEND_GAP_S                                             # the seconds gone by
        await c.action({"action": "send_export", "query": {"range": "all", "coins": "eth"}})
        self.assertEqual(len(sent), 2)

    async def test_through_the_web_server(self):
        sent = []
        c, e = await self.console(lambda name, data, caption="": sent.append(name))
        s = web.WebServer(0, c, web_key=WEB_KEY)
        status, _, body, _ = await s.respond("POST", "/api/action", JSON, json.dumps({"action": "send_export", "query": {"range": "all"}}).encode())
        self.assertEqual((status, len(sent)), (200, 1))
        self.assertEqual(json.loads(body)["message"], "已交给机器人，几秒后在 Telegram 聊天里收到：" + sent[0])
        none, _ = await self.console()
        s = web.WebServer(0, none, web_key=WEB_KEY)
        status, _, body, _ = await s.respond("POST", "/api/action", JSON, b'{"action":"send_export"}')
        self.assertEqual(status, 400)
        self.assertIn("没配置 Telegram 机器人", json.loads(body)["error"])

    async def test_the_review_says_whether_there_is_a_bot_and_names_the_settings_changed(self):
        c, e = await self.console()
        e.settings_log.append({"at": T0 + 300 * 15, "via": "网页", "changes": [["PREOPEN_CANCEL_SECONDS", "30", "60"]]})
        d = await c.review({"range": "all"})
        self.assertIs(d["telegram"], False)
        names = {k: label for k, label, _ in config.CONTROL_KEYS}
        self.assertEqual(d["labels"], {"PREOPEN_CANCEL_SECONDS": names["PREOPEN_CANCEL_SECONDS"]})   # the changed ones only
        self.assertNotIn("summary", d)                                    # 12-17: the 结论 lines went (no use to the operator)
        with_bot, _ = await self.console(lambda *a: True)
        self.assertIs((await with_bot.review({"range": "all"}))["telegram"], True)

    async def test_the_bot_says_whether_it_took_the_file(self):
        tg = Telegram("1:x", "5", admins=["5"])
        self.assertIs(tg.send_file("a.xlsx", b"x", "cap"), True)
        self.assertEqual(tg.outbox.get_nowait(), ("cap", None, ("a.xlsx", b"x")))
        for i in range(tg.outbox.maxsize):
            tg.outbox.put_nowait(("", None, None))
        with self.assertLogs("preopen", "WARNING"):
            self.assertIs(tg.send_file("b.xlsx", b"x"), False)               # was: dropped without a word to the caller


class PageTest(unittest.TestCase):
    page = web.PAGE_HTML.decode()
    script = page[page.index("<script>"):]
    ids = set(re.findall(r'id="([A-Za-z][\w-]*)"', page))

    def test_every_part_has_its_place(self):
        parts = re.findall(r'\["([\w-]+)", "[^"]+"\]', re.search(r"const PARTS = (\[\[.*?\]\]);", self.script).group(1))
        self.assertEqual(parts, ["g-result", "g-why", "g-when", "g-tune", "g-detail", "g-export"])
        self.assertLessEqual(set(parts), self.ids)                           # each is an element of the page
        # 12-17: the 结论 lines at the top went ("没参考价值"), and the server no longer writes them
        for gone in ('id="s-sum"', 'id="jSummary"', "renderSummary", "SUMMARY_AT", '"结论"]'):
            self.assertNotIn(gone, self.page)
        self.assertFalse(hasattr(journal, "summary"))

    def test_the_elements_the_script_reads_are_in_the_page(self):
        used = set(re.findall(r'\$\("([A-Za-z][\w-]*)"\)', self.script))
        made = tuple(re.findall(r'id="([\w-]+)\$\{', self.page))             # ids written with a name in them (sec-…)
        self.assertEqual({x for x in used - self.ids if not x.startswith(made)}, set())
        for x in ("jNav", "jNavChips", "jProg", "jWait", "jRetry", "jBody", "jTrioNote", "xlsxSend", "xNote",
                  "navState", "stick", "top"):
            self.assertIn(x, self.ids)

    def test_waiting_a_miss_and_the_minutes_refresh(self):
        self.assertIn('id="jNav" role="navigation" aria-label="复盘的各部分" hidden>', self.page)   # nothing to jump to yet
        self.assertIn("正在计算复盘…记录多的时候要几秒", self.page)
        self.assertIn('$("jRetry").onclick = () => loadJournal({}, true);', self.script)
        self.assertIn("const quiet = !next && !force && !!state.journal && query === state.jShown;", self.script)
        self.assertIn('else if (failed && !quiet) toast(failed + "，页面上还是上一次的结果", true);', self.script)
        self.assertIn('if (want.range !== "all" && (!next || !state.journal)) loadJournal({range: "all"});', self.script)
        self.assertIn('<select id="jUpdates" aria-label="从哪一次更新开始看" disabled>', self.page)   # there from the start: no jump
        self.assertIn("#jTotals .card .s { min-height:4.5em; }", self.page)

    def test_the_files(self):
        self.assertIn('action: "send_export", query: Object.fromEntries(new URLSearchParams(shownQuery()))', self.script)
        self.assertIn('$("xlsxSend").hidden = !d.telegram;', self.script)
        self.assertIn('$("xlsxAll").onclick = () => exporting($("xlsxAll"), async () => {', self.script)
        self.assertIn('b.disabled = true; b.textContent = "正在生成…";', self.script)       # one file a tap, and it says so
        self.assertNotIn("a.download = r.name", self.script)
        self.assertEqual(self.script.count("const name = r.name ||"), 2)                   # the server's name, CSV and Excel

    def test_a_phone_keeps_the_tabs_in_sight_and_not_the_whole_header(self):
        phone = self.page[self.page.rindex("@media (max-width:640px) {"):self.page.index("</style>")]
        self.assertIn(".top { display:contents; }", phone)
        self.assertIn(".stick { position:sticky; top:0;", phone)
        self.assertIn("#runstate { display:none; } #navState { display:inline-block; }", phone)
        self.assertIn('for (const id of ["runstate", "navState"])', self.script)            # the run state in both places
        self.assertIn("#tab-journal .scroll th:first-child, #tab-journal .scroll td:first-child { position:sticky; left:0;", self.page)
        self.assertIn(".scroll.more {", self.page)
        self.assertIn("const CAPS = {jDay: 10, jCoin: 12, jMarket: 12, jDetail: 12, jWeekendEach: 6, jPriceRows: 12};", self.script)


if __name__ == "__main__":
    unittest.main()

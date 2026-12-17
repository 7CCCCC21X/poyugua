"""8d4d4fb audit, group C (Telegram's outbox, the console's confirmations, the review's button on Telegram): each finding
that held, with its case. Each case fails on 8d4d4fb but those named "kept": what a fix must not take away, true there
too.

- P1-5: the answer to a command or a tap (⏸'s 确认 question too) went into the outbox behind every notice waiting (sent
  one a second: a busy minute's settlements and fills, Telegram's flood waits), and was dropped unsaid once the notices
  filled it (500). It now goes ahead of the notices waiting, with room of its own. Kept: the sender's pace, Telegram's
  flood waits, the notices' order and room, a file's turn among them (an upload never holds back the alerts before it).
- M4: in live trading PREOPEN_KEY_EXCLUSIVE off → on was saved at a tap, unasked (from then on 🛑 and a switch to paper
  cancel every open order of the API key, another strategy's too): now asked, in the page's one question. A change of
  LIVE itself was made without confirm_live (only a reset was held to it; the page sends it with LIVE's on / off). The
  review's 改成开场前 X 秒撤单 on Telegram applied its recommendation however old the review: REVIEW_APPLY_TTL_S. Not
  added: a second question under that button (one labelled tap, reversible, and since 12-17 it keeps the resting orders).
- P3-5, Telegram's part: nothing changed. A tap is obeyed only from an admin in the admin chat, and its data is asked of
  the commands as a command the same admin can type: a list of allowed prefixes would add nothing (kept)."""
import asyncio
import tempfile
import time
import unittest
from decimal import Decimal as D
from pathlib import Path
from unittest import mock

from helpers import Clock, make_engine, settings, tick

import main
from preopen import config, web
from preopen import markets as mk
from preopen import telegram
from preopen.console import Console
from preopen.exchange import PaperExchange
from preopen.telegram import CONFIRM_PAUSE, HELP, Reply, RetryAfter, Telegram, confirm_markup

ADMIN, MEMBER, GROUP = 5, 9, -100777
ENV = {"PREOPEN_MARKETS": "btc,eth", "PREOPEN_AHEAD_MINUTES": "60"}
KEY = "0x" + "11" * 32
TTL = getattr(telegram, "REVIEW_APPLY_TTL_S", 600)   # (none on 8d4d4fb)
PAUSE_Q = "确定暂停吗？会撤掉本程序挂着的单"


async def wait_until(cond, timeout: float = 2.0) -> bool:
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() >= end:
            return False
        await asyncio.sleep(0.01)
    return True


def message(text: str) -> dict:
    return {"chat": {"id": ADMIN}, "from": {"id": ADMIN}, "text": text, "date": int(time.time())}


def tap(data: str, age: float | None = 0.0, user: int = ADMIN, chat: int = ADMIN, uid: int = 1) -> dict:
    """A tap on a button under a message sent `age` seconds ago (None: one too old for Telegram to give its date)."""
    msg = {"message_id": 100 + uid, "chat": {"id": chat}}
    if age is not None:
        msg["date"] = int(time.time() - age)
    return {"id": f"c{uid}", "data": data, "from": {"id": user}, "message": msg}


async def handle(cmd, args):
    """The commands' answers, as the commander gives them."""
    if cmd == "/pause":
        return Reply(PAUSE_Q, confirm_markup(CONFIRM_PAUSE, "确认暂停并撤单"))
    if cmd == "/export":
        return Reply("📤 近 7 天的复盘数据", files=[("复盘_近7天.xlsx", b"PK")])
    return Reply("📈 复盘")


class Bot(Telegram):
    """Telegram with every call recorded and answered ok: nothing leaves the process."""

    def __init__(self):
        super().__init__("1:x", str(ADMIN), admins=[str(ADMIN)])
        self.posts = []
        self.keyboard_sent = True   # the keyboard went with the process's first message

    async def _post(self, method, **payload):
        self.posts.append((method, payload))
        return True

    async def _send_document(self, name, data, caption):
        self.posts.append(("sendDocument", {"name": name}))


def drain(tg: Telegram) -> list:
    """What the outbox holds, in the order the sender takes it: (text, markup, file)."""
    return [tg.outbox.get_nowait() for _ in range(tg.outbox.qsize())]


class BotCase(unittest.IsolatedAsyncioTestCase):
    def bot(self) -> Bot:
        tg = Bot()
        self.addAsyncCleanup(tg.close)
        return tg


# ---------------------------------------------------------------- P1-5: the answers before the notices
class AnswerFirstTest(BotCase):
    async def test_a_commands_answer_goes_before_the_notices_waiting(self):
        tg = self.bot()
        for i in range(40):                                               # a busy minute: settlements, fills
            tg.send(f"结算 {i}")
        await tg.on_message(message("⏸ 暂停"), handle)
        await tg.on_message(message("📈 复盘"), handle)
        sent = drain(tg)
        self.assertEqual(sent[0][0], PAUSE_Q)                             # was 41st: 40 s behind, one a second
        self.assertEqual(sent[0][1]["inline_keyboard"][0][0]["callback_data"], CONFIRM_PAUSE)
        self.assertEqual(sent[1][0], "📈 复盘")                            # the answers in the order asked
        self.assertEqual([t for t, _, _ in sent[2:]], [f"结算 {i}" for i in range(40)])   # the notices in theirs

    async def test_kept_a_file_keeps_its_turn_among_the_notices(self):
        """A reply's file is not put ahead: an upload (up to 120 s a try) never holds back the alerts queued before it."""
        tg = self.bot()
        tg.send("⛔ 账本账户对不上")
        await tg.on_message(message("/export 7"), handle)
        order = [f[0] if f else t for t, _, f in drain(tg)]
        self.assertLess(order.index("⛔ 账本账户对不上"), order.index("复盘_近7天.xlsx"))

    async def test_an_answer_is_not_dropped_when_the_notices_fill_the_outbox(self):
        tg = self.bot()
        with self.assertLogs("preopen.telegram", "WARNING") as logs:
            for i in range(tg.outbox.maxsize + 1):
                tg.send(f"成交 {i}")
        self.assertEqual(len(logs.output), 1)                             # the notices keep their room: one too many, said
        await tg.on_message(message("⏸ 暂停"), handle)
        self.assertEqual(tg.outbox.qsize(), tg.outbox.maxsize + 1)        # was maxsize: the question dropped
        self.assertEqual(tg.outbox.get_nowait()[0], PAUSE_Q)
        with self.assertLogs("preopen.telegram", "WARNING"):              # (kept) still full for a notice
            tg.send("成交 x")
        self.assertEqual(tg.outbox.qsize(), tg.outbox.maxsize)

    async def test_a_taps_answer_and_the_busy_answer_go_first(self):
        tg = self.bot()
        for i in range(5):
            tg.send(f"结算 {i}")
        await tg.on_callback(tap("rev_7"), handle)                        # a button under a report: its answer
        await tg.too_busy({"update_id": 2, "message": message("/review")})
        sent = [t for t, _, _ in drain(tg)]
        self.assertEqual(sent[:2], ["📈 复盘", "前面的请求还在处理，这条没执行，稍后再发"])   # was: after the five

    async def test_an_urgent_answer_refused_beside_an_upload_is_queued_first(self):
        """With a file out, ⏸'s answer is sent at once (send_now); refused there (a flood wait), it was queued last."""
        tg = self.bot()
        tg.send_file("全部报价_全部.csv", b"x", "全部报价")
        tg.send("结算 0")

        async def flood(method, **payload):
            raise RetryAfter("Telegram sendMessage: Too Many Requests: retry after 30", 30)
        tg._post = flood
        with self.assertLogs("preopen.telegram", "WARNING"):
            await tg.on_message(message("⏸ 暂停"), handle)
        self.assertEqual(tg.outbox.get_nowait()[0], PAUSE_Q)              # was: behind the file and the notice

    async def test_the_sender_sends_the_answer_next_at_its_pace(self):
        """The sender at work, a notice in flight: the answer is the next message sent, one a second as ever."""
        tg = self.bot()
        gate, sent, sleeps = asyncio.Event(), [], []

        async def post(method, **payload):
            if method == "sendMessage":
                if not sent:
                    await gate.wait()                                     # the first notice in flight
                sent.append(payload["text"])
            return True
        tg._post = post
        for i in range(20):
            tg.send(f"结算 {i}")
        real_sleep = asyncio.sleep

        async def quick(seconds, *args, **kwargs):
            sleeps.append(seconds)
            await real_sleep(0)
        with mock.patch("asyncio.sleep", quick):
            sender = asyncio.create_task(tg.sender())
            try:
                self.assertTrue(await wait_until(lambda: tg.outbox.qsize() == 19))
                await tg.on_message(message("⏸ 暂停"), handle)
                gate.set()
                self.assertTrue(await wait_until(lambda: len(sent) == 21))
            finally:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
        self.assertEqual(sent[:3], ["结算 0", PAUSE_Q, "结算 1"])          # was: the question the 21st
        self.assertEqual(sent[3:], [f"结算 {i}" for i in range(2, 20)])
        self.assertEqual(set(s for s in sleeps if s != 0.01), {1.0})      # (the waits of wait_until aside) one a second


# ---------------------------------------------------------------- M4: the confirmations
class ConsoleCase(unittest.IsolatedAsyncioTestCase):
    async def console(self, live: bool, env: dict | None = None, overrides: dict | None = None):
        """BTC and ETH quoted three windows ahead, live or paper, and the console on them."""
        env = {**ENV, **(env or {}), **({"LIVE": "on", "POLY_PRIVATE_KEY": KEY} if live else {})}
        x = PaperExchange(D("1000"), clock=Clock())
        x.live = live
        e, clock, pub, x = make_engine(config.from_env({**env, **(overrides or {})}), exchange=x, clock=x.clock)
        self.addCleanup(e.ledger.close)
        pub.list_range(["btc", "eth"], mk.window_starts(clock.t, e.s)[:3])
        await tick(e)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        return e, Console(e, env, Path(folder.name) / "c.json", dict(overrides or {}))


class KeyExclusiveTest(ConsoleCase):
    async def test_the_key_made_the_bots_alone_is_asked_in_live_trading(self):
        e, c = await self.console(live=True)
        body = {"name": "PREOPEN_KEY_EXCLUSIVE", "value": "on"}
        p = await c.preview(body)
        self.assertTrue(p["ok"], p)
        self.assertIn("一次撤光这个 API Key 的全部挂单", p["question"])     # was "": saved at a tap, unasked
        self.assertIn("同一个 Key 下别的策略", p["question"])
        self.assertLessEqual(len(p["question"]), 256)                     # Telegram's dialog shows it whole
        self.assertEqual((c.overrides, e.s.key_exclusive), ({}, False))   # a preview saves nothing
        ok, text = await c.change(body)                                   # asked, then made as before
        self.assertTrue(ok, text)
        self.assertTrue(e.s.key_exclusive)
        self.assertEqual((await c.preview({"name": "PREOPEN_KEY_EXCLUSIVE", "value": "off"}))["question"], "")

    async def test_a_reset_that_turns_it_on_says_so_with_the_rest(self):
        e, c = await self.console(live=True, env={"PREOPEN_KEY_EXCLUSIVE": "on"},
                                  overrides={"PREOPEN_KEY_EXCLUSIVE": "off", "PREOPEN_SHARES": "20"})
        q = (await c.preview({"reset_all": True}))["question"]
        head, _, tail = q.partition("\n\n")
        self.assertEqual(head, "实盘：会撤掉 6 场挂着的单、按新设置重挂（排队位置从头来）。")   # its own question follows
        self.assertTrue(tail.startswith("把「API Key 只给本程序用」改成 on？"), q)
        self.assertIn("一次撤光", (await c.preview({"reset": "PREOPEN_KEY_EXCLUSIVE"}))["question"])

    async def test_kept_paper_trading_and_the_other_changes_ask_as_before(self):
        e, c = await self.console(live=False)
        self.assertEqual(await c.preview({"name": "PREOPEN_KEY_EXCLUSIVE", "value": "on"}),
                         {"ok": True, "question": "", "text": ""})        # nothing real to cancel there
        e, c = await self.console(live=True)
        self.assertEqual((await c.preview({"name": "PREOPEN_SHARES", "value": "20"}))["question"],
                         "实盘：会撤掉 6 场挂着的单、按新设置重挂（排队位置从头来）；BTC 每场占用 $9.80 → $19.60（共 2 个市场变多）。确定保存？")


class LiveConfirmTest(ConsoleCase):
    async def test_a_change_of_live_itself_is_made_only_once_confirmed(self):
        for live, value, words in ((False, "on", "从「模拟（不下真实单）」切到「实盘」"), (True, "off", "从「实盘」切到「模拟（不下真实单）」")):
            e, c = await self.console(live=live, env={"POLY_PRIVATE_KEY": KEY})
            switched = []

            async def switch_live(new, trial=None):
                switched.append(new.live)
                return True, "切换了"
            c.switch_live = switch_live
            ok, text = await c.change({"name": "LIVE", "value": value})
            self.assertFalse(ok, text)                                    # was: switched, unasked
            self.assertIn(f"这会把模式{words}，要先确认", text)
            self.assertEqual((switched, c.overrides, c.path.exists()), ([], {}, False))
            p = await c.preview({"name": "LIVE", "value": value})        # refused as the change would be
            self.assertEqual((p["ok"], p["text"]), (False, text))
            ok, text = await c.change({"name": "LIVE", "value": value, "confirm_live": True})   # the page's body
            self.assertEqual((ok, switched), (True, [not live]), text)

    def test_kept_the_page_asks_and_sends_it(self):
        self.assertIn("return change({name, value, confirm_live: true}, q);", web.PAGE)


# ---------------------------------------------------------------- M4: the review's button on Telegram
class ReviewButtonTest(BotCase):
    async def test_an_old_reviews_button_is_refused(self):
        e, clock, pub, x = make_engine(settings())
        self.addCleanup(e.ledger.close)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        commander = main.commander(e.s, e, pub, Console(e, ENV, Path(folder.name) / "c.json", {}))
        asked = []

        async def spy(cmd, args):
            asked.append(cmd)
            return await commander(cmd, args)
        tg = self.bot()
        self.assertEqual(e.s.cancel_s, 60)
        for uid, age in ((1, TTL + 60), (2, 3 * 86400), (3, None)):     # past its time; days old; too old to be dated
            await tg.on_callback(tap("set_cancel_120", age, uid=uid), spy)
        self.assertEqual((asked, e.s.cancel_s), ([], 60))                 # was: 120, the old recommendation applied
        answers = [kw["text"] for m, kw in tg.posts if m == "answerCallbackQuery"]
        self.assertEqual(len(answers), 3)
        for said in answers + [t for t, _, _ in drain(tg)]:
            self.assertIn(f"这条复盘超过 {TTL // 60} 分钟了", said)
            self.assertIn("重新发 /review", said)
        await tg.on_callback(tap("set_cancel_120", 60, uid=4), spy)        # read for a minute: taken, as before
        self.assertEqual((asked, e.s.cancel_s), (["/set_cancel_120"], 120))


# ---------------------------------------------------------------- P3-5: who a tap is obeyed from (not changed)
class TapDataTest(BotCase):
    async def test_kept_a_tap_is_obeyed_only_from_the_admin_and_as_a_command_they_could_type(self):
        e, clock, pub, x = make_engine(settings())
        self.addCleanup(e.ledger.close)
        commander = main.commander(e.s, e, pub)
        asked = []

        async def spy(cmd, args):
            asked.append(cmd)
            return await commander(cmd, args)
        tg = self.bot()
        await tg.on_callback(tap(CONFIRM_PAUSE, user=MEMBER), spy)        # not an admin
        await tg.on_callback(tap(CONFIRM_PAUSE, chat=GROUP, uid=2), spy)  # an admin, in another chat
        self.assertEqual((asked, e.paused), ([], False))
        self.assertEqual([kw["text"] for m, kw in tg.posts], ["只接受管理员的操作"] * 2)
        await tg.on_callback(tap("no_such_button", uid=3), spy)           # the admin's own, unknown: a command
        self.assertEqual(asked, ["/no_such_button"])
        self.assertEqual(tg.posts[-1], ("editMessageText", {"chat_id": ADMIN, "message_id": 103, "text": HELP}))
        self.assertEqual(await commander("/no_such_button", []), Reply(HELP))   # as typed


if __name__ == "__main__":
    unittest.main()

"""Optional Telegram link: notifications to the admin chat, commands and buttons from it.

Buttons:
    the menu button (left of the input)   opens the web console inside Telegram (a Mini App, signed in by
                                          Telegram) when the service has a public domain; the command list otherwise
    the keyboard under the input          📊 状态  🩺 体检  🧾 拒单 / 📈 复盘  📤 导出  🔎 探测 / 🌐 网页  ⏸ 暂停  ▶️ 恢复 /
                                          🔐 登录记录
    ⏸ 暂停                               asks first (an inline 确认 / 取消), then withdraws every resting order
Commands: /status /check /probe [h] /web /logins /pause /resume /help — obeyed only in TELEGRAM_CHAT_ID and only from a user
in TELEGRAM_ADMIN_IDS (by default the private chat's own user): in a group, a member who is not an admin is ignored.
"""
from __future__ import annotations

import asyncio
import collections
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx

from .redact import clip, redact

LOG = logging.getLogger(__name__)
API = "https://api.telegram.org"
MAX_LEN = 3900
FILE_MAX = 50 * 2**20   # the Bot API's sendDocument takes files up to 50 MB: a larger one is refused, however often tried

BUTTONS = {  # keyboard button text -> command
    "📊 状态": "/status",
    "🩺 体检": "/check",
    "🔎 探测": "/probe",
    "🌐 网页": "/web",
    "⏸ 暂停": "/pause",
    "▶️ 恢复": "/resume",
    "📈 复盘": "/review",
    "📤 导出": "/export",
    "🧾 拒单": "/rejects",
    "🔐 登录记录": "/logins",
}
COMMANDS = [("status", "状态"), ("check", "体检"), ("probe", "只读探测接下来的场次"), ("web", "打开网页控制台"),
            ("logins", "网页控制台登录记录：谁登录了、谁输错了密码（最近 30 天）"),
            ("pause", "暂停并撤掉全部挂单"), ("resume", "恢复挂单"), ("review", "复盘：/review 今天、/review 昨天、/review 7（近 7 天）、/review 11-18 11-20、/review 更新（上次更新起）、/review btc"),
            ("export", "导出复盘 Excel（点按钮选时间）：/export 昨天、/export 7、/export 11-18 11-20、/export 更新（上次更新起）；/export csv = CSV 文件"),
            ("rejects", "拒单：真实原因、证据和现场检测（/rejects 1 = 最近 1 小时）"),
            ("days", "每日盈亏：/days、/days 7（近 7 天）、/days btc、/days 11-18 11-28"),
            ("deposits", "充值提现记录：/deposits、/deposits 7（近 7 天）、/deposits 11-29"), ("help", "说明和按钮")]
CONFIRM_PAUSE = "pause!"  # callback data of the inline 确认 button: the handler is asked "/pause!"
CONFIRM_RESUME = "resume!"  # ...and of resuming (the web page asks first too), followed by the pause it was offered
                            # under (Engine.pause_mark): one tapped after a later pause is refused (audit 12-08)
CONFIRM_TTL_S = 60        # a resume confirmed (tapped, or /resume! typed) later than this after it was offered or
                          # sent is refused: asked again (audit 12-08: a tap held back undid an emergency stop made after)
REPORT_BUTTONS = ("set_", "chk_", "exp_", "rev_", "day_")   # buttons under a report: the report stays, the answer comes after it
SET_CANCEL = "set_cancel_"  # the review's 改成开场前 X 秒撤单 (callback data set_cancel_<seconds>[_<market>])...
REVIEW_APPLY_TTL_S = 3600   # ...tapped later than this after the review was sent is refused: a new /review offers it again
                            # (12-17 audit 8d4d4fb: an old review's button, days later, applied its stale recommendation)
CANCEL = "cancel"
UPDATES_AT_ONCE = 4       # commands and taps handled at once: a slow one (an export, a withdrawal) does not hold the others
UPDATES_WAITING = 50      # ...the others waiting their turn, in order; past that one is answered busy (never waited for)
PRIORITY = {"/pause", "/resume", "/status", "/preopen", "/logins", "/" + CONFIRM_PAUSE, "/" + CONFIRM_RESUME}   # ...and these
                          # (and their confirmations, 取消 too) are not held by slow ones at all: they take no turn
                          # (audit 12-08: four slow taps held ⏸ back, and a resume confirmation queued behind them)
CALLBACK_WAIT_S = 5.0     # a tap's result waited for this long before the tap is answered "处理中…" (Telegram drops an
                          # answer later than about 15 s, and the button spins till then); the result follows

HELP = ("按钮：📊 状态、🩺 体检、🧾 拒单、📈 复盘、📤 导出、🔎 探测、🌐 网页、🔐 登录记录、⏸ 暂停（会先确认）、▶️ 恢复；"
        "左下角菜单按钮打开网页控制台。\n"
        "命令：/status 状态 /check 体检 /rejects [小时] 拒单原因 /probe [小时] 只读探测 /review [时间] [币种] 复盘 /export [时间] 导出复盘 Excel（/export csv = CSV 文件；对账用 /export 账本、/export 成交） /web 网页 /logins 网页控制台登录记录 "
        "/days [时间] [币种] 每日盈亏 /deposits [时间] 充值提现记录 /pause 暂停并撤单 /resume 恢复 /help 本说明\n"
        "时间可以写：今天、昨天、7（近 7 天：今天和之前 6 天）、11-20（那一天）、11-18 11-20（这几天）")


MIME = {".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", ".csv": "text/csv",
        ".pdf": "application/pdf", ".json": "application/json", ".txt": "text/plain"}


def mime_of(name: str) -> str:
    """The file's type by its name (11-21 review: the Excel file went as text/csv, and some phones opened it as text)."""
    return next((t for ext, t in MIME.items() if name.lower().endswith(ext)), "application/octet-stream")


class RetryAfter(RuntimeError):
    """Telegram's 429: try again after `seconds` (parameters.retry_after)."""

    def __init__(self, text: str, seconds: float):
        super().__init__(text)
        self.seconds = seconds


class Outbox(asyncio.Queue):
    """What waits to be sent (Telegram.sender: one a second, Telegram's flood waits waited out), in the order it came;
    but an answer to the operator (put_first) goes ahead of the notices waiting, after the answers before it, and has
    room of its own: the notices filling the outbox never drop it (12-17 audit 8d4d4fb: ⏸'s 确认 question, any
    command's answer, waited behind every notice of a busy minute (many markets settled at once, fills, a flood wait)
    and was dropped unsaid once they filled the outbox). Built on asyncio.Queue's own hooks (_init, _put, _get)."""

    def _init(self, maxsize: int) -> None:
        super()._init(maxsize)
        self.answers = 0          # answers at the head of the queue
        self.answering = False    # ...one being put now (put_first)

    def full(self) -> bool:
        return 0 < self.maxsize <= self.answers if self.answering else super().full()

    def _put(self, item: Any) -> None:
        if self.answering:
            self._queue.insert(self.answers, item)
            self.answers += 1
        else:
            super()._put(item)

    def _get(self) -> Any:
        self.answers = max(0, self.answers - 1)
        return super()._get()

    def put_first(self, item: Any) -> None:
        """Put ahead of the notices waiting; QueueFull only once the answers alone fill the outbox's size."""
        self.answering = True
        try:
            self.put_nowait(item)
        finally:
            self.answering = False


@dataclass
class Reply:
    text: str
    markup: dict | None = None    # reply_markup; None = the keyboard
    files: list[tuple[str, bytes]] = field(default_factory=list)   # (file name, content) sent after the text


Handler = Callable[[str, list[str]], Awaitable["Reply | str"]]


def confirm_markup(action: str, yes: str) -> dict:
    return {"inline_keyboard": [[{"text": yes, "callback_data": action}, {"text": "取消", "callback_data": CANCEL}]]}


def web_markup(url: str) -> dict:
    return {"inline_keyboard": [[{"text": "打开控制台", "web_app": {"url": url}}]]}


class Telegram:
    def __init__(self, token: str, chat_id: str, http: httpx.AsyncClient | None = None, web_url: str = "",
                 admins: tuple[str, ...] | list[str] | None = None):
        self.token, self.chat_id = token, str(chat_id).strip()
        # the users whose commands are obeyed: by default the private chat's own user (its id is the chat's)
        self.admins = {str(a).strip() for a in (admins if admins is not None else [self.chat_id]) if str(a).strip().isdigit()}
        self.web_url = web_url
        self.http = http or httpx.AsyncClient(timeout=40)
        self.outbox: Outbox = Outbox(maxsize=500)   # (text, markup, (file name, content) or None)
        self.files_out = 0   # files in the outbox or being sent: an urgent command's answer does not wait behind them
        self.offset = 0
        self.keyboard_sent = False
        self.tapping: set[tuple[Any, str]] = set()   # (message, button) taps being handled: the same tap again waits

    def keyboard(self) -> dict:
        # 🔐 登录记录 (12-16) on a row of its own: the other buttons stay where the hand knows them, and its four
        # letters would not fit a quarter of a phone's width
        return {"keyboard": [[{"text": "📊 状态"}, {"text": "🩺 体检"}, {"text": "🧾 拒单"}],
                             [{"text": "📈 复盘"}, {"text": "📤 导出"}, {"text": "🔎 探测"}],
                             [{"text": "🌐 网页"}, {"text": "⏸ 暂停"}, {"text": "▶️ 恢复"}],
                             [{"text": "🔐 登录记录"}]],
                "resize_keyboard": True, "is_persistent": True}

    def send(self, text: str, key: str = "", markup: dict | None = None, first: bool = False) -> None:
        """Queue a message (callable from any coroutine, never blocks). The first message of a process brings the
        keyboard along, so a restart refreshes it. `first`: an answer to the operator's command or tap, sent before
        the notices waiting (Outbox.put_first; its files keep their turn among the notices: an upload never holds back
        the alerts queued before it)."""
        if markup is None and not self.keyboard_sent:
            markup, self.keyboard_sent = self.keyboard(), True
        item = (redact(text)[:MAX_LEN], markup, None)   # a secret an error quotes never goes out
        try:
            if first:
                self.outbox.put_first(item)
            else:
                self.outbox.put_nowait(item)
        except asyncio.QueueFull:
            LOG.warning("Telegram 发件队列满，丢弃：%s", clip(text, 80))

    def send_file(self, name: str, data: bytes, caption: str = "") -> bool:
        """Queue a file (a document: up to 50 MB through the Bot API), sent in turn after the messages before it.
        False where the queue is full and the file was dropped (the page's 发到 Telegram says so), or the file is larger
        than Telegram takes: said in the chat instead (audit f5e3843: tried three times and dropped, a log line only; the
        全部报价 CSV passes 50 MB after about 70 days)."""
        if len(data) > FILE_MAX:
            LOG.warning("Telegram 文件太大，没发 %s（%.1f MB）", name, len(data) / 2**20)
            self.send(f"📤 {name} 有 {len(data) / 2**20:.0f} MB，超过 Telegram 的 50 MB 上限，发不出去：选短一点的时间段，"
                      "或者只导一个市场，再导一次")
            return False
        try:
            self.outbox.put_nowait((redact(caption)[:1000], None, (name, data)))
            self.files_out += 1
            return True
        except asyncio.QueueFull:
            LOG.warning("Telegram 发件队列满，丢弃文件 %s", name)
            return False

    async def _send_document(self, name: str, data: bytes, caption: str) -> None:
        r = await self.http.post(f"{API}/bot{self.token}/sendDocument", data={"chat_id": str(self.chat()), "caption": caption},
                                 files={"document": (name, data, mime_of(name))}, timeout=120)
        result = r.json()
        if not result.get("ok"):
            self.refused("sendDocument", result)

    def scrub(self, error: Any) -> str:
        """An error's words without the bot token (it is in every request's URL, which an error may quote)."""
        text = str(error)
        return text.replace(self.token, "<TELEGRAM_BOT_TOKEN>") if self.token else text

    async def _post(self, method: str, **payload: Any) -> Any:
        for field in ("text", "caption"):   # whatever is said, a tap's answer too (audit 12-09: only send() blotted out);
            if isinstance(payload.get(field), str):   # half a character as ? (12-17 audit 8d4d4fb: the message was dropped)
                payload[field] = redact(payload[field]).encode("utf-8", "replace").decode("utf-8")
        r = await self.http.post(f"{API}/bot{self.token}/{method}", json=payload)
        data = r.json()
        if not data.get("ok"):
            self.refused(method, data)
        return data.get("result")

    @staticmethod
    def refused(method: str, data: dict) -> None:
        """Telegram's refusal raised: its flood control (429 with parameters.retry_after) as RetryAfter, so the sender
        waits what it says; a file's too (audit 96203d7: sendDocument's 429 was retried after 3 s, 6 s, then dropped)."""
        wait = (data.get("parameters") or {}).get("retry_after")
        if data.get("error_code") == 429 and wait:
            raise RetryAfter(f"Telegram {method}: {data.get('description')}", float(wait))
        raise RuntimeError(f"Telegram {method}: {data.get('description')}")

    def chat(self) -> int | str:
        return int(self.chat_id) if self.chat_id.lstrip("-").isdigit() else self.chat_id

    async def setup(self) -> None:
        """The command list (the menu) and the menu button: the web console when there is a public https address."""
        try:
            await self._post("setMyCommands", commands=[{"command": c, "description": d} for c, d in COMMANDS])
            button = ({"type": "web_app", "text": "控制台", "web_app": {"url": self.web_url}}
                      if self.web_url.startswith("https://") else {"type": "commands"})
            await self._post("setChatMenuButton", chat_id=self.chat(), menu_button=button)
        except Exception as error:  # the buttons are a convenience: the bot runs without them
            LOG.warning("Telegram 菜单设置失败：%s", self.scrub(error))

    async def sender(self) -> None:
        while True:
            text, markup, document = await self.outbox.get()
            payload: dict[str, Any] = {"chat_id": self.chat(), "text": text, "disable_web_page_preview": True}
            if markup:
                payload["reply_markup"] = markup
            attempt, waits, sent = 0, 0, False
            while attempt < 3:
                try:
                    if document is not None:
                        await self._send_document(document[0], document[1], text)
                    else:
                        await self._post("sendMessage", **payload)
                    sent = True
                    break
                except RetryAfter as error:   # flood control: wait what it says (a few times at most)
                    waits += 1
                    if waits > 5:
                        break
                    await asyncio.sleep(min(error.seconds, 120.0) + 0.5)
                except Exception as error:
                    attempt += 1
                    LOG.warning("Telegram 发送失败（第 %d 次）：%s", attempt, self.scrub(error))
                    if attempt < 3:
                        await asyncio.sleep(3 * attempt)
            if not sent:   # said where it can be read (audit 96203d7: one dropped after the flood waits went unsaid)
                LOG.warning("Telegram 没发出去，丢弃%s：%s", f"文件 {document[0]}" if document is not None else "消息",
                            clip(text, 80))
                if document is not None:   # and a file in the chat too, where it was waited for (audit f5e3843)
                    self.send(f"⚠️ 文件 {document[0]} 没发出去（Telegram 一直没收下），过一会儿再导一次")
            if document is not None:
                self.files_out = max(0, self.files_out - 1)
            await asyncio.sleep(1.0)

    async def send_now(self, text: str, markup: dict) -> None:
        """A message sent at once, not through the outbox: an urgent command's answer while a file is in the outbox or
        being sent (audit f5e3843: an export's upload, up to 120 s a try and three tries, held ⏸'s 确认 question back
        that long, and the pause with it). Queued when Telegram refuses it here (its flood control: the sender waits
        it out), ahead of the notices waiting (12-17 audit 8d4d4fb: behind them)."""
        try:
            await self._post("sendMessage", chat_id=self.chat(), text=redact(text)[:MAX_LEN], disable_web_page_preview=True,
                             reply_markup=markup)
        except Exception as error:
            LOG.warning("Telegram 发送失败，改为排队发：%s", self.scrub(error))
            self.send(text, markup=markup, first=True)

    def allowed(self, chat: dict | None, user: dict | None) -> bool:
        """The admin chat, and in it an admin: a group's other members (and anyone elsewhere) are ignored."""
        return str((chat or {}).get("id")) == self.chat_id and str((user or {}).get("id")) in self.admins

    async def on_message(self, msg: dict, handle: Handler) -> None:
        if not self.allowed(msg.get("chat"), msg.get("from")):
            return
        text = str(msg.get("text") or "").strip()
        if text in BUTTONS:
            text = BUTTONS[text]
        if not text.startswith("/"):
            return
        parts = text.split()
        cmd = parts[0].split("@")[0].lower()
        age = time.time() - float(msg.get("date") or 0)
        if cmd.startswith("/" + CONFIRM_RESUME) and age > CONFIRM_TTL_S:   # typed long ago (the bot was down, a restart):
            # not now; with a pause's mark typed too (audit 12-09: only the bare /resume! was held to the time)
            self.send(f"没恢复：这条 /{CONFIRM_RESUME} 是 {age / 60:.0f} 分钟前发的，过期了。要恢复请重新发 /resume",
                      markup=self.keyboard(), first=True)
            return
        try:
            reply = await handle(cmd, parts[1:])
        except Exception as error:
            LOG.exception("命令 %s 出错", cmd)
            reply = f"命令出错：{error}"
        if isinstance(reply, str):
            reply = Reply(reply)
        if reply and reply.text and self.files_out and self.urgent({"message": msg}):
            await self.send_now(reply.text, reply.markup or self.keyboard())   # not behind a file (audit f5e3843)
        elif reply and reply.text:   # ahead of the notices waiting (12-17 audit 8d4d4fb)
            self.send(reply.text, markup=reply.markup or self.keyboard(), first=True)
        for name, data in (reply.files if reply else []):
            self.send_file(name, data)

    def stale(self, data: str, msg: dict) -> str:
        """Why a resume confirmation is not taken ("" when it is): offered by a version before the confirmations
        named their pause, or offered more than CONFIRM_TTL_S ago (the message's own date); nor the review's cancel-time
        button more than REVIEW_APPLY_TTL_S after the review (a message too old for Telegram to give its date: old)."""
        age = time.time() - float(msg.get("date") or 0)
        if data.startswith(SET_CANCEL):
            return (f"没改：这条复盘超过 {REVIEW_APPLY_TTL_S // 60} 分钟了，里面的建议可能已经变了。"
                    "要改请重新发 /review，按新复盘下面的按钮") if age > REVIEW_APPLY_TTL_S else ""
        if not data.startswith(CONFIRM_RESUME):
            return ""
        if data == CONFIRM_RESUME:
            return "没恢复：这个确认按钮是旧版本的，过期了。要恢复请重新发 /resume"
        if age > CONFIRM_TTL_S:
            return f"没恢复：这个确认是 {age / 60:.0f} 分钟前的，过期了（{CONFIRM_TTL_S} 秒内有效）。要恢复请重新发 /resume"
        return ""

    async def on_callback(self, cb: dict, handle: Handler) -> None:
        msg = cb.get("message") or {}
        mine = self.allowed(msg.get("chat"), cb.get("from"))
        data = str(cb.get("data") or "")
        tap = (msg.get("message_id"), data)
        if mine and tap in self.tapping:   # the same button again while its first tap is handled: not done twice
            try:
                await self._post("answerCallbackQuery", callback_query_id=cb.get("id"), text="正在处理，请稍候")
            except Exception as error:
                LOG.warning("Telegram 按钮应答失败：%s", self.scrub(error))
            return
        if mine:
            self.tapping.add(tap)
        try:
            await self.on_tap(cb, msg, data, mine, handle)
        finally:
            self.tapping.discard(tap)

    async def on_tap(self, cb: dict, msg: dict, data: str, mine: bool, handle: Handler) -> None:
        result = "只接受管理员的操作"
        markup, files = None, []
        answered = False
        report = mine and msg.get("message_id") and data.startswith(REPORT_BUTTONS)
        if report:   # a button under a report: its buttons go at once, so it is not tapped again meanwhile
            try:
                await self._post("editMessageReplyMarkup", chat_id=self.chat(), message_id=msg["message_id"],
                                 reply_markup={"inline_keyboard": []})
            except Exception as error:
                LOG.warning("Telegram 按钮应答失败：%s", self.scrub(error))
        if mine:
            if data == CANCEL:
                result = "已取消"
            elif why := self.stale(data, msg):
                result = why
            else:
                task = asyncio.ensure_future(handle("/" + data, []))
                try:
                    done, _ = await asyncio.wait({task}, timeout=CALLBACK_WAIT_S)
                except asyncio.CancelledError:   # the reader stopped (the exit): the command stops with it (audit
                    task.cancel()                # 96203d7: a task of its own, it ran on, a settings button writing the
                    raise                        # saved settings after the ledger closed)
                if not done:  # a slow one: the tap answered now, its result after (audit 12-07: answered only when
                    answered = True   # done, a slow one's answer came too late for Telegram and was lost)
                    try:
                        await self._post("answerCallbackQuery", callback_query_id=cb.get("id"), text="处理中…")
                    except asyncio.CancelledError:
                        task.cancel()
                        raise
                    except Exception as error:
                        LOG.warning("Telegram 按钮应答失败：%s", self.scrub(error))
                try:
                    reply = await task   # a cancel of this one cancels the task it waits for
                    result = reply.text if isinstance(reply, Reply) else str(reply)
                    if isinstance(reply, Reply):
                        markup, files = reply.markup, reply.files
                except Exception as error:
                    LOG.exception("按钮 %s 出错", data)
                    result = f"操作出错：{error}"
        result = redact(result)   # before it is cut: a secret cut in two is not blotted out (audit 12-09)
        if not answered:
            try:
                await self._post("answerCallbackQuery", callback_query_id=cb.get("id"), text=result[:190])
            except Exception as error:
                LOG.warning("Telegram 按钮应答失败：%s", self.scrub(error))
        try:
            if report:
                # a button under a report (the review, the export's choice): the report stays, its buttons gone, the
                # result comes as a message of its own (with its own buttons and files), ahead of the notices waiting
                self.send(result, markup=markup, first=True)
                for name, blob in files:
                    self.send_file(name, blob)
            elif mine and msg.get("message_id"):
                await self._post("editMessageText", chat_id=self.chat(), message_id=msg["message_id"], text=result[:MAX_LEN])
        except Exception as error:
            LOG.warning("Telegram 按钮应答失败：%s", self.scrub(error))

    async def commands(self, handle: Handler) -> None:
        """Updates read in order and handled side by side: an urgent one (urgent()) at once, the others UPDATES_AT_ONCE
        at a time and the rest waiting their turn in order (UPDATES_WAITING; past that, answered busy). The reader
        never waits for a turn (audit 12-09: it waited for a free place before it read on, so four slow reports and
        one message more, anyone's, held ⏸ and its confirmation back until a report was done; audit 12-07: one at a
        time, a slow export held every command after it back)."""
        running: set[asyncio.Task] = set()
        waiting: collections.deque[dict] = collections.deque()
        busy = 0

        def start(u: dict, counted: bool) -> None:
            task = asyncio.create_task(self.on_update(u, handle, done if counted else None))
            running.add(task)
            task.add_done_callback(running.discard)

        def done() -> None:   # a turn ended: the next waiting one takes it
            nonlocal busy
            if waiting:
                start(waiting.popleft(), True)
            else:
                busy -= 1
        try:
            while True:
                try:
                    updates = await self._post("getUpdates", offset=self.offset, timeout=30,
                                               allowed_updates=["message", "callback_query"])
                except Exception as error:
                    LOG.warning("Telegram 收消息失败：%s", self.scrub(error))
                    await asyncio.sleep(10)
                    continue
                if not isinstance(updates, list):   # not a list of updates (Telegram's answer is one): read again later,
                    LOG.warning("Telegram 收消息：回的不是消息列表（%s），10 秒后再读", type(updates).__name__)   # the
                    await asyncio.sleep(10)          # reader never ends on it (audit f5e3843: a `true` ended it for good,
                    continue                         # unsaid, the sender going on)
                for u in updates:
                    try:
                        self.offset = max(self.offset, int(u.get("update_id", 0)) + 1)
                        msg, cb = u.get("message"), u.get("callback_query")
                        if not (cb or msg):
                            continue
                        if msg and not self.allowed(msg.get("chat"), msg.get("from")):
                            continue   # not the admin's: nothing to do, no turn taken
                        if cb and not self.allowed((cb.get("message") or {}).get("chat"), cb.get("from")):
                            continue   # a tap that is not the admin's: no turn either
                        if self.urgent(u):
                            start(u, False)
                        elif busy < UPDATES_AT_ONCE:
                            busy += 1
                            start(u, True)
                        elif len(waiting) < UPDATES_WAITING:
                            waiting.append(u)
                        else:
                            task = asyncio.create_task(self.too_busy(u))
                            running.add(task)
                            task.add_done_callback(running.discard)
                    except Exception:
                        LOG.exception("Telegram 消息读不懂，跳过")
        finally:   # the reader stopped (the process ends): nothing waiting starts, nothing running goes on
            waiting.clear()
            for task in list(running):
                task.cancel()

    async def too_busy(self, u: dict) -> None:
        """An update past UPDATES_WAITING: said busy, not handled."""
        try:
            cb = u.get("callback_query")
            if cb:
                await self._post("answerCallbackQuery", callback_query_id=cb.get("id"), text="前面的请求还在处理，稍后再点")
            else:
                self.send("前面的请求还在处理，这条没执行，稍后再发", first=True)
        except Exception as error:
            LOG.warning("Telegram 应答失败：%s", self.scrub(error))

    def urgent(self, u: dict) -> bool:
        """An admin's pause, resume or status, or a confirmation (取消 too): handled at once, never after slow ones."""
        cb = u.get("callback_query")
        if cb:
            data = str(cb.get("data") or "")
            return (self.allowed((cb.get("message") or {}).get("chat"), cb.get("from"))
                    and (data == CANCEL or data.startswith((CONFIRM_PAUSE, CONFIRM_RESUME))))
        msg = u.get("message") or {}
        if not self.allowed(msg.get("chat"), msg.get("from")):
            return False
        text = str(msg.get("text") or "").strip()
        words = BUTTONS.get(text, text).split()
        if not words:
            return False
        cmd = words[0].split("@")[0].lower()
        return cmd in PRIORITY or cmd.startswith("/" + CONFIRM_RESUME)   # with the pause's mark typed too (12-09)

    async def on_update(self, u: dict, handle: Handler, done: Callable[[], None] | None = None) -> None:
        try:
            if u.get("callback_query"):
                await self.on_callback(u["callback_query"], handle)
            else:
                await self.on_message(u["message"], handle)
        except Exception:
            LOG.exception("Telegram 处理消息出错")
        finally:
            if done is not None:
                done()

    async def run(self, handle: Handler) -> None:
        await self.setup()
        await asyncio.gather(self.sender(), self.commands(handle))

    async def close(self) -> None:
        await self.http.aclose()

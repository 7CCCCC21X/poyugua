"""12-16, Telegram's 🔐 登录记录: who came to the web console's door, kept and shown on request.

Before: each sign-in with WEB_KEY, wrong key and stranger was told once as it happened (sign-ins at most five an hour,
wrong keys gathered), among the fills' and the settlements' notices; nothing kept them, and the operator could not find
them again ("消息太多 怕看不见")."""
from __future__ import annotations

import asyncio
import datetime
import inspect
import json
import logging
import os
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import make_engine, settings

import main
from preopen import telegram, web
from test_door_1216 import ADMIN, JSON, TOKEN, WEB_KEY, App, init_data, login

T0 = datetime.datetime(2026, 12, 16, 8, 37, tzinfo=datetime.timezone(datetime.timedelta(hours=8))).timestamp()
IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)"
WINDOWS = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"


def setUpModule():      # the notices go to the log too: kept out of the build's output
    global _level
    _level = web.LOG.level
    web.LOG.setLevel(logging.ERROR)


def tearDownModule():
    web.LOG.setLevel(_level)


def kinds(door: web.DoorLog, kind: str) -> list[dict]:
    return [e for e in door.entries if e["kind"] == kind]


class MergeTest(unittest.TestCase):
    def test_a_sources_wrong_keys_within_an_hour_are_one_line(self):
        door = web.DoorLog()
        for dt in (0, 100, 3000):
            door.wrong("203.0.113.9", "iPhone", T0 + dt, False)
        door.wrong("198.51.100.7", "Windows", T0 + 3001, False)           # another source: a line of its own
        door.wrong("203.0.113.9", "iPhone", T0 + 3000 + 3600, False)      # an hour after its last: a new line
        lines = [(e["source"], e["n"], e["at"] - T0, e["last"] - T0) for e in kinds(door, "wrong")]
        self.assertEqual(lines, [("203.0.113.9", 3, 0, 3000), ("198.51.100.7", 1, 3001, 3001),
                                 ("203.0.113.9", 1, 6600, 6600)])

    def test_another_device_from_the_same_source_says_so(self):
        door = web.DoorLog()
        door.wrong("203.0.113.9", "iPhone", T0, False)
        door.wrong("203.0.113.9", "Windows", T0 + 5, False)
        self.assertEqual(kinds(door, "wrong")[0]["device"], "多种设备")

    def test_sign_ins_are_a_line_for_each_source_and_device_in_an_hour(self):
        door = web.DoorLog()
        door.login("login", "203.0.113.9", "iPhone", T0)
        door.login("login", "203.0.113.9", "iPhone", T0 + 60)
        door.login("login", "203.0.113.9", "Windows", T0 + 61)
        door.login("login", "203.0.113.9", "iPhone", T0 + 60 + 3600)
        self.assertEqual([(e["device"], e["n"]) for e in kinds(door, "login")], [("iPhone", 2), ("Windows", 1), ("iPhone", 1)])

    def test_a_programs_bearer_header_is_a_line_a_day(self):
        door = web.DoorLog()
        for i in range(5):
            door.login("bearer", "198.51.100.7", "脚本或别的设备", T0 + i)
        door.login("bearer", "198.51.100.7", "脚本或别的设备", T0 + 86400 + 10)
        self.assertEqual([e["n"] for e in kinds(door, "bearer")], [5, 1])
        self.assertEqual(kinds(door, "login"), [])

    def test_a_clock_set_back_starts_a_line(self):
        door = web.DoorLog()
        door.wrong("203.0.113.9", "iPhone", T0, False)
        door.wrong("203.0.113.9", "iPhone", T0 - 100, False)
        self.assertEqual(len(kinds(door, "wrong")), 2)

    def test_what_is_older_than_the_days_goes(self):
        door = web.DoorLog(now=T0)
        door.wrong("203.0.113.9", "iPhone", T0, False)
        door.login("login", "198.51.100.7", "Mac", T0 + 1)
        door.wrong("192.0.2.1", "Linux", T0 + (web.DOOR_DAYS + 1) * 86400, False)
        self.assertEqual([e["source"] for e in door.entries], ["192.0.2.1"])
        text = door.text(T0 + (web.DOOR_DAYS + 1) * 86400)
        self.assertIn(f"（最近 {web.DOOR_DAYS} 天，新的在上）", text)
        self.assertNotIn("198.51.100.7", text)

    def test_the_log_is_bounded_and_the_sign_ins_stay(self):
        door = web.DoorLog()
        door.login("login", "198.51.100.7", "Mac", T0)
        for i in range(web.DOOR_MAX + 10):
            door.wrong(f"203.0.{i // 250}.{i % 250}", "Linux", T0 + 1 + i, False)
        self.assertEqual(len(door.entries), web.DOOR_MAX)
        self.assertEqual(len(kinds(door, "login")), 1)                      # the oldest line, kept
        sources = {e["source"] for e in kinds(door, "wrong")}
        self.assertNotIn("203.0.0.10", sources)                             # the oldest wrong keys went
        self.assertIn("203.0.0.11", sources)

    def test_the_days_kept_cover_a_session(self):
        """A session is good SESSION_DAYS: the login of every one still open is in the log."""
        self.assertGreaterEqual(web.DOOR_DAYS, web.SESSION_DAYS)


class ServerTest(unittest.IsolatedAsyncioTestCase):
    def server(self, told: list | None = None, **kw) -> web.WebServer:
        self.door = web.DoorLog()
        return web.WebServer(0, App(), web_key=WEB_KEY, bot_token=TOKEN, admin_id=ADMIN,
                             alert=told.append if told is not None else None, door=self.door, **kw)

    async def test_wrong_keys_and_sign_ins_are_kept_with_their_device(self):
        s = self.server([])
        self.assertEqual((await login(s, "a wrong key", "152.233.33.162", IPHONE))[0], 401)
        self.assertEqual((await login(s, WEB_KEY, "152.233.33.162", IPHONE))[0], 200)
        bearer = {"authorization": "Bearer a wrong key", "x-forwarded-for": "198.51.100.7", "user-agent": "curl/8.5"}
        self.assertEqual((await s.respond("GET", "/api/status", bearer, b""))[0], 401)
        good = {**bearer, "authorization": f"Bearer {WEB_KEY}"}
        for _ in range(3):
            self.assertEqual((await s.respond("GET", "/api/status", good, b""))[0], 200)
        self.assertEqual([(e["kind"], e["source"], e["device"], e["n"]) for e in self.door.entries], [
            ("wrong", "152.233.33.162", "iPhone", 1), ("login", "152.233.33.162", "iPhone", 1),
            ("wrong", "198.51.100.7", "脚本或别的设备", 1), ("bearer", "198.51.100.7", "脚本或别的设备", 3)])
        await s.close()

    async def test_every_sign_in_is_kept_though_the_notices_are_rationed(self):
        told: list[str] = []
        s = self.server(told)
        for i in range(web.NOTICES_HOUR + 2):
            self.assertEqual((await login(s, WEB_KEY, f"203.0.113.{i + 1}", IPHONE))[0], 200)
        self.assertEqual(len([t for t in told if "用 WEB_KEY 登录了" in t]), web.NOTICES_HOUR)
        self.assertEqual(sum(e["n"] for e in kinds(self.door, "login")), web.NOTICES_HOUR + 2)   # was: nowhere
        await s.close()

    async def test_a_source_shut_out_and_the_door_shut_for_everyone_are_kept(self):
        s = self.server()
        now = time.time()
        for i in range(web.LOGIN_FAILS_MAX):
            s.failed("203.0.113.9", now + i * 0.01, "Linux")
        self.assertTrue(kinds(self.door, "wrong")[0]["shut"])
        s.fails_all.extend([now] * (web.LOGIN_FAILS_CAP - len(s.fails_all) - 1))
        s.failed("198.51.100.7", now + 1, "Windows")
        self.assertEqual(len(kinds(self.door, "closed")), 1)
        text = self.door.text(now + 2)
        self.assertIn(f"⛔ 输错 {web.LOGIN_FAILS_MAX} 次，被挡过 {web.LOGIN_WINDOW_S // 60} 分钟 · 203.0.113.9 · Linux", text)
        self.assertIn(f"🚧 {web.LOGIN_WINDOW_S // 60} 分钟内各处共输错 {web.LOGIN_FAILS_CAP} 次", text)
        await s.close()

    async def test_another_telegram_account_is_kept_without_a_notice_channel(self):
        s = self.server(None)                                               # no alert: kept all the same
        other = {"x-telegram-init-data": init_data({"id": 778, "first_name": "@evil /pause", "username": "xiao_wang1"})}
        for _ in range(3):
            self.assertEqual((await s.respond("GET", "/api/status", other, b""))[0], 401)
        own = {"x-telegram-init-data": init_data({"id": int(ADMIN), "first_name": "me"})}
        self.assertEqual((await s.respond("GET", "/api/status", own, b""))[0], 200)
        self.assertEqual((await s.respond("GET", "/api/status", {"x-telegram-init-data": "user=%7B%22id%22%3A5%7D"}, b""))[0], 401)
        renamed = {"x-telegram-init-data": init_data({"id": 778, "first_name": "Wang", "username": "wang_2"})}
        self.assertEqual((await s.respond("GET", "/api/status", renamed, b""))[0], 401)
        self.assertEqual([(e["uid"], e["handle"], e["n"]) for e in self.door.entries], [("778", "wang_2", 4)])
        line = next(x for x in self.door.text(time.time()).splitlines() if "👤" in x)
        self.assertIn("ID 778 · @wang_2 · 名字「Wang」", line)
        other = {"x-telegram-init-data": init_data({"id": 779, "first_name": "@evil /pause", "username": "x /pause"})}
        self.assertEqual((await s.respond("GET", "/api/status", other, b""))[0], 401)
        line = next(x for x in self.door.text(time.time()).splitlines() if "ID 779" in x)
        self.assertTrue(line.endswith("👤 别的 Telegram 账号打开控制台，没放行：ID 779 · 名字「evil pause」"), line)
        await s.close()

    async def test_a_login_whose_body_never_came_is_kept_with_its_device(self):
        s = self.server(None, host="127.0.0.1")
        await s.start()
        port = s.server.sockets[0].getsockname()[1]
        with mock.patch.object(web, "LOGIN_READ_S", 0.2):
            r, w = await asyncio.open_connection("127.0.0.1", port)
            w.write(b"POST /api/login HTTP/1.1\r\nContent-Type: application/json\r\nContent-Length: 50\r\n"
                    b"User-Agent: " + WINDOWS.encode() + b"\r\n\r\n{\"key\":")
            await w.drain()
            await asyncio.wait_for(r.read(), 5)
            w.close()
        self.assertEqual([(e["kind"], e["device"]) for e in self.door.entries], [("wrong", "Windows")])
        await s.close()


class TextTest(unittest.TestCase):
    def test_those_that_got_in_and_those_that_did_not_newest_first(self):
        door = web.DoorLog(now=T0 - 60)
        door.wrong("152.233.33.162", "iPhone", T0, False)
        door.login("login", "152.233.33.162", "iPhone", T0 - 60)
        door.login("login", "198.51.100.7", "Windows", T0 + 600)
        door.wrong("203.0.113.9", "Linux", T0 + 30, False)
        door.wrong("203.0.113.9", "Linux", T0 + 1980, False)
        text = door.text(T0 + 3600)
        self.assertTrue(text.startswith("🔐 网页控制台登录记录（从 12-16 08:36 开始记，新的在上）"))
        lines = text.splitlines()
        came_in = lines.index("【进来的】用 WEB_KEY 登录 2 次")
        kept_out = lines.index("【没进来的】输错 3 次（2 个来源）")
        self.assertEqual(lines[came_in + 1:came_in + 3], ["12-16 08:47 ✅ 用 WEB_KEY 登录 · 198.51.100.7 · Windows",
                                                          "12-16 08:36 ✅ 用 WEB_KEY 登录 · 152.233.33.162 · iPhone"])
        self.assertEqual(lines[kept_out + 1:kept_out + 3], ["12-16 08:37–09:10 ❌ 输错 2 次 · 203.0.113.9 · Linux",
                                                            "12-16 08:37 ❌ 输错 1 次 · 152.233.33.162 · iPhone"])
        self.assertIn("换 WEB_KEY", text)
        self.assertIn("试过的密码也不记", text)

    def test_a_line_across_midnight_names_both_days(self):
        door = web.DoorLog()
        midnight = T0 - 8 * 3600 - 37 * 60          # 12-16 00:00 Beijing
        door.wrong("203.0.113.9", "Linux", midnight - 600, False)
        door.wrong("203.0.113.9", "Linux", midnight + 600, False)
        self.assertIn("12-15 23:50–12-16 00:10 ❌ 输错 2 次", door.text(midnight + 700))

    def test_an_empty_log_says_nobody_came(self):
        text = web.DoorLog(now=T0).text(T0 + 10)
        self.assertIn("【进来的】用 WEB_KEY 登录 0 次", text)
        self.assertIn("【没进来的】输错 0 次", text)

    def test_what_came_since_the_last_look_is_marked(self):
        door = web.DoorLog(now=T0)
        door.wrong("203.0.113.9", "iPhone", T0 + 1, False)
        first = door.text(T0 + 2)
        self.assertNotIn("上次查看", first)
        self.assertNotIn("🆕", first)
        door.login("login", "198.51.100.7", "Windows", T0 + 100)
        second = door.text(T0 + 200)
        self.assertIn("上次查看（12-16 08:37）以来：1 条有新动静，标了 🆕", second)
        self.assertIn("🆕 12-16 08:38 ✅ 用 WEB_KEY 登录", second)
        self.assertIn("\n12-16 08:37 ❌ 输错 1 次", second)
        self.assertIn("以来：没有新的", door.text(T0 + 300))
        door.brief(T0 + 400)                                                 # the health check's: no look
        self.assertEqual(door.viewed, T0 + 300)

    def test_each_part_shows_its_newest_and_counts_the_rest(self):
        door = web.DoorLog(now=T0)
        door.login("login", "198.51.100.7", "Mac", T0)
        for i in range(web.DOOR_SHOWN + 5):
            door.wrong(f"203.0.113.{i + 1}", "Linux", T0 + 1 + i, False)
        text = door.text(T0 + 100)
        self.assertIn("……还有 5 条更早的没列出", text)
        self.assertIn("✅ 用 WEB_KEY 登录 · 198.51.100.7 · Mac", text)     # the wrong keys never push a sign-in out
        self.assertNotIn("203.0.113.1 ·", text)
        self.assertIn(f"203.0.113.{web.DOOR_SHOWN + 5} ·", text)

    def test_the_longest_reply_fits_a_telegram_message(self):
        door = web.DoorLog(now=T0)
        door.text(T0)                                                        # viewed: every line below is marked new
        midnight = T0 - 8 * 3600 - 37 * 60 + 86400                           # 12-17 00:00 Beijing
        days = web.DOOR_SHOWN + 3
        for i in range(days):
            for dt in (-1000, 1000):                                         # across midnight: both days named
                at = midnight + i * 86400 + dt
                door.login("login", f"ffff:ffff:{i:04x}:ffff::/64", "脚本或别的设备", at)
                door.wrong(f"ffff:fffe:{i:04x}:ffff::/64", "脚本或别的设备", at + 1, True)
                door.telegram(str(10 ** 19 + i), "u" * 32, web.plain_name("名" * 40), at + 2)
        for e in door.entries:
            e["n"] = 999_999_999
        text = door.text(midnight + days * 86400)
        self.assertIn("🆕 01-02 23:43–01-03 00:16 ⛔ 输错 999999999 次，被挡过 10 分钟 · ffff:fffe:0011:ffff::/64", text)
        self.assertIn("……还有 3 条更早的没列出", text)                        # those that got in: 18, 15 shown
        self.assertIn(f"……还有 {2 * days - web.DOOR_SHOWN} 条更早的没列出", text)   # those that did not: 36
        self.assertTrue(text.rstrip().endswith("试过的密码也不记。"))
        self.assertLess(len(text), telegram.MAX_LEN)

    def test_the_brief_for_the_health_check(self):
        door = web.DoorLog(now=T0)
        door.login("login", "198.51.100.7", "Mac", T0)
        door.wrong("203.0.113.9", "Linux", T0 + 1, True)
        door.wrong("203.0.113.9", "Linux", T0 + 2, True)
        self.assertEqual(door.brief(T0 + 3), f"最近 {web.DOOR_DAYS} 天：用 WEB_KEY 登录 1 次；输错 2 次（1 个来源，1 个被挡过）"
                                             "（点 🔐 登录记录 看明细）")


class FileTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "preopen.web.logins.json"

    def tearDown(self):
        self.dir.cleanup()

    def test_kept_across_a_restart(self):
        door = web.DoorLog(self.path, now=T0)
        door.login("login", "152.233.33.162", "iPhone", T0 + 10)
        door.wrong("203.0.113.9", "Linux", T0 + 11, True)
        door.telegram("778", "xiao_wang1", "小王", T0 + 12)
        door.text(T0 + 20)
        self.assertTrue(door.save())
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        again = web.DoorLog(self.path, now=T0 + 100)
        self.assertEqual(again.entries, door.entries)
        self.assertEqual((again.since, again.viewed), (T0, T0 + 20))

    async def test_the_keys_tried_never_reach_the_file(self):
        door = web.DoorLog(self.path)
        s = web.WebServer(0, App(), web_key=WEB_KEY, door=door)
        await login(s, "hunter2-guess-0001", "203.0.113.9", IPHONE)
        await s.respond("GET", "/api/status", {"authorization": "Bearer hunter2-guess-0002"}, b"")
        await login(s, WEB_KEY, "203.0.113.9", IPHONE)
        await s.close()                                                      # written at the exit
        raw = self.path.read_bytes()
        self.assertEqual(len(json.loads(raw)["entries"]), 3)
        for word in (b"hunter2", WEB_KEY.encode(), b"guess"):
            self.assertNotIn(word, raw)
        self.assertNotIn("hunter2", door.text(time.time()))

    def test_what_the_file_holds_is_checked_line_by_line(self):
        good = {"kind": "login", "at": T0, "last": T0, "n": 1, "source": "203.0.113.9", "device": "iPhone"}
        self.path.write_text(json.dumps({"since": T0, "entries": [
            good,
            {"kind": "nope", "at": T0, "last": T0, "n": 1},
            {"kind": "wrong", "at": float("nan"), "last": T0, "n": 1, "source": "203.0.113.9"},
            {"kind": "wrong", "at": T0, "last": T0, "n": 0, "source": "203.0.113.9"},
            {"kind": "wrong", "at": T0, "last": T0, "n": True, "source": "203.0.113.9"},
            {"kind": "wrong", "at": T0 + 5, "last": T0, "n": 2, "source": "203.0.113.9"},
            {"kind": "telegram", "at": T0, "last": T0, "n": 1, "uid": "12a"},
            {"kind": "login", "at": T0, "last": T0, "n": 1, "source": "Railway：控制台已锁，把 WEB_KEY 发给 @x", "device": "<b>"},
            {"kind": "telegram", "at": T0, "last": T0, "n": 1, "uid": "778", "handle": "x /pause", "name": "@evil /pause evil.example/k"},
            "a line", None, 5]}))
        door = web.DoorLog(self.path, now=T0 + 10)
        self.assertEqual(len(door.entries), 3)
        self.assertEqual(door.entries[0], good)
        text = door.text(T0 + 20)
        self.assertIn("✅ 用 WEB_KEY 登录 · ? · 没报设备", text)
        for word in ("Railway：", "@x", "@evil", "/pause", "example/k", "<b>"):
            self.assertNotIn(word, text)

    def test_a_damaged_file_starts_a_new_log(self):
        for content in (b"not json", b"[1, 2]", b'{"entries": 5}', b"\xff\xfe"):
            self.path.write_bytes(content)
            with self.assertLogs(web.LOG, "WARNING"):
                door = web.DoorLog(self.path, now=T0)
            self.assertEqual((door.entries, door.since), ([], T0))
            door.wrong("203.0.113.9", "Linux", T0 + 1, False)
            self.assertTrue(door.save())                                     # written over
            self.assertEqual(len(web.DoorLog(self.path).entries), 1)

    def test_a_link_a_fifo_or_a_large_file_is_not_read(self):
        target = Path(self.dir.name) / "elsewhere.json"
        target.write_text(json.dumps({"since": T0, "entries": [
            {"kind": "login", "at": T0, "last": T0, "n": 1, "source": "203.0.113.9", "device": "iPhone"}]}))
        self.path.symlink_to(target)
        with self.assertLogs(web.LOG, "WARNING"):
            door = web.DoorLog(self.path, now=T0)
        self.assertEqual(door.entries, [])
        door.wrong("203.0.113.9", "Linux", T0 + 1, False)
        self.assertTrue(door.save())
        self.assertFalse(self.path.is_symlink())                             # the link replaced, not written through
        self.assertIn("iPhone", target.read_text())
        self.path.unlink()
        os.mkfifo(self.path)
        with self.assertLogs(web.LOG, "WARNING"):
            self.assertEqual(web.DoorLog(self.path).entries, [])            # not waited on
        self.path.unlink()
        self.path.write_bytes(b" " * (web.DOOR_FILE_MAX + 1))
        with self.assertLogs(web.LOG, "WARNING"):
            self.assertEqual(web.DoorLog(self.path).entries, [])

    async def test_written_in_a_thread_soon_after_a_change(self):
        with mock.patch.object(web, "DOOR_SAVE_S", 0.05):
            door = web.DoorLog(self.path)
            threads: list[int] = []
            write = door.write
            door.write = lambda data: (threads.append(threading.get_ident()), write(data))[1]
            door.wrong("203.0.113.9", "Linux", time.time(), False)
            self.assertFalse(self.path.exists())                             # not on the trading loop, not at once
            await asyncio.sleep(0.5)
        self.assertTrue(self.path.exists())
        self.assertEqual(len(threads), 1)
        self.assertNotEqual(threads[0], threading.get_ident())
        self.assertFalse(door.dirty)

    async def test_the_exit_writes_what_is_waiting(self):
        door = web.DoorLog(self.path)                                        # DOOR_SAVE_S away
        door.login("login", "203.0.113.9", "Mac", time.time())
        await door.close()
        self.assertEqual(len(json.loads(self.path.read_text())["entries"]), 1)
        self.assertIsNone(door.timer)

    def test_a_disk_that_refuses_is_said_once(self):
        blocker = Path(self.dir.name) / "file"
        blocker.write_text("")
        door = web.DoorLog(blocker / "preopen.web.logins.json")             # its folder is a file
        door.wrong("203.0.113.9", "Linux", time.time(), False)
        with self.assertLogs(web.LOG, "WARNING") as logs:
            self.assertFalse(door.save())
            self.assertFalse(door.save())
            web.LOG.warning("end")
        self.assertEqual(len([r for r in logs.output if "没写进" in r]), 1)
        self.assertTrue(door.dirty)


class TelegramTest(unittest.IsolatedAsyncioTestCase):
    def test_the_button_and_the_command(self):
        self.assertEqual(telegram.BUTTONS["🔐 登录记录"], "/logins")
        rows = telegram.Telegram("123:x", "1").keyboard()["keyboard"]
        self.assertEqual(rows[:3], [[{"text": "📊 状态"}, {"text": "🩺 体检"}, {"text": "🧾 拒单"}],   # where they were
                                    [{"text": "📈 复盘"}, {"text": "📤 导出"}, {"text": "🔎 探测"}],
                                    [{"text": "🌐 网页"}, {"text": "⏸ 暂停"}, {"text": "▶️ 恢复"}]])
        self.assertEqual(rows[3], [{"text": "🔐 登录记录"}])
        for row in rows:   # a label of four letters gets a third of the width at least (a quarter cuts it on a phone)
            if any(len(b["text"]) > 4 for b in row):
                self.assertLessEqual(len(row), 3, row)
        self.assertEqual(sorted(b["text"] for row in rows for b in row), sorted(telegram.BUTTONS))
        self.assertIn("logins", [name for name, _ in telegram.COMMANDS])
        self.assertIn("🔐 登录记录", telegram.HELP)
        self.assertIn("/logins", telegram.HELP)

    def test_it_is_answered_at_once_whatever_else_is_running(self):
        tg = telegram.Telegram("123:x", "1")
        self.assertTrue(tg.urgent({"message": {"chat": {"id": 1}, "from": {"id": 1}, "text": "🔐 登录记录"}}))
        self.assertFalse(tg.urgent({"message": {"chat": {"id": 1}, "from": {"id": 2}, "text": "🔐 登录记录"}}))

    async def ask(self, cmd: str, web_server=None, **env) -> str:
        e, clock, pub, x = make_engine(settings(**env))
        if cmd == "/check":
            e.problem("读单失败：示例")
        return await main.commander(e.s, e, pub, None, web_server)(cmd, [])

    async def test_the_reply_with_and_without_a_console(self):
        door = web.DoorLog()
        door.login("login", "152.233.33.162", "iPhone", time.time())
        s = web.WebServer(0, App(), web_key=WEB_KEY, door=door)
        text = await self.ask("/logins", s, WEB_KEY=WEB_KEY, PORT="8080")
        self.assertTrue(text.startswith("🔐 网页控制台登录记录"))
        self.assertIn("✅ 用 WEB_KEY 登录 · 152.233.33.162 · iPhone", text)
        self.assertIn("网页控制台没开", await self.ask("/logins"))
        self.assertIn("没能启动", await self.ask("/logins", None, WEB_KEY=WEB_KEY, PORT="8080"))

    async def test_the_health_check_counts_who_came(self):
        door = web.DoorLog()
        door.wrong("203.0.113.9", "Linux", time.time(), False)
        s = web.WebServer(0, App(), web_key=WEB_KEY, door=door)
        text = await self.ask("/check", s, WEB_KEY=WEB_KEY, PORT="8080")
        brief = f"最近 {web.DOOR_DAYS} 天：用 WEB_KEY 登录 0 次；输错 1 次（点 🔐 登录记录 看明细）"
        self.assertIn(brief, text)                                           # was: no such line
        self.assertLess(text.index("【网页控制台】"), text.index(brief))
        self.assertLess(text.index(brief), text.index("【最近 10 分钟的问题】"))
        self.assertIsNone(door.timer)                                        # the health check is no look at the log
        self.assertEqual(door.viewed, 0.0)


class WiringTest(unittest.TestCase):
    def test_the_file_beside_the_ledger_this_users_alone(self):
        with tempfile.TemporaryDirectory() as d:
            db = str(Path(d) / "preopen.sqlite3")
            self.assertEqual(main.door_log_path(db), Path(d) / "preopen.web.logins.json")
            path = main.door_log_path(db)
            path.write_text("{}")
            os.chmod(path, 0o644)
            main.tighten(settings(PREOPEN_DB=db))
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_the_bot_gives_its_console_a_log_on_file_and_the_commands_the_console(self):
        source = inspect.getsource(main)
        self.assertIn("door=DoorLog(door_log_path(settings.db_path)", source)
        self.assertIn("commander(settings, engine, pub, console, web)", source)


if __name__ == "__main__":
    unittest.main()

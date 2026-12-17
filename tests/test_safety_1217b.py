"""12-17 (b): a second question before a risky change in live trading, 退出登录, and the overview's health strip.

- In live trading a tap brushed on a price chip, a ladder saved or the markets' 全开 withdrew and re-placed every
  resting order (their queue places lost) or started quoting real money on new markets, unasked. The page now asks the
  server what the change would do (Console.preview: the change's own path, stopped before anything is saved; the
  engine's settings_preview, a dry run of apply_settings) and asks once, saying it.
- A browser signed in stayed so for 30 days, its cookie good anywhere it was copied, with no way out but a new WEB_KEY.
  退出登录 ends its session on the server, 退出所有设备 every browser's; a restart keeps them ended (Revoked).
- The overview's health strip: report() carries what it shows (v2, order_limit, feed_down, refused_hour, the stale
  balance and snapshot)."""
import asyncio
import copy
import hashlib
import json
import logging
import re
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from decimal import Decimal as D
from pathlib import Path
from unittest import mock

from helpers import Clock, make_engine, tick
from test_door_1216 import ADMIN, TOKEN, init_data

import main
from preopen import config, web
from preopen import engine as eng
from preopen import markets as mk
from preopen.console import Console
from preopen.exchange import PaperExchange

ENV = {"PREOPEN_MARKETS": "btc,eth", "PREOPEN_AHEAD_MINUTES": "60"}
KEY = "0x" + "11" * 32
WEB_KEY = "correct-horse-battery-staple"
SECRET = b"k" * 32
JSON = {"content-type": "application/json"}
NODE = shutil.which("node")
SCRIPT = re.search(r"<script>(.*?)</script>", web.PAGE, re.S).group(1)


def setUpModule():      # the notices go to the log too, kept out of the build's output
    global _level
    _level = web.LOG.level
    web.LOG.setLevel(logging.ERROR)


def tearDownModule():
    web.LOG.setLevel(_level)


async def quoted(live: bool, env: dict | None = None, overrides: dict | None = None):
    """BTC and ETH quoted three windows ahead (a level each, $9.80 a window), live or paper, and the console on them."""
    env = {**ENV, **(env or {}), **({"LIVE": "on", "POLY_PRIVATE_KEY": KEY} if live else {})}
    x = PaperExchange(D("1000"), clock=Clock())
    x.live = live
    e, clock, pub, x = make_engine(config.from_env({**env, **(overrides or {})}), exchange=x, clock=x.clock)
    pub.list_range(["btc", "eth"], mk.window_starts(clock.t, e.s)[:3])
    await tick(e)
    c = Console(e, env, Path(tempfile.mkdtemp()) / "c.json", dict(overrides or {}))
    return e, c, x


def resting(e) -> list[dict]:
    return [q for q in e.ledger.rows.values() if q["phase"] == "active"]


# ---------------------------------------------------------------- the engine's dry run
class DryRunTest(unittest.IsolatedAsyncioTestCase):
    async def test_what_new_settings_would_withdraw_and_nothing_more(self):
        """settings_preview says what apply_settings then does (the windows quoted again, those dropped and why, the
        levels), and does none of it: not a record, a note, an order, the settings in force."""
        e, c, x = await quoted(False)
        rows, book, s = copy.deepcopy(e.ledger.rows), dict(x.book), e.s
        more = config.from_env({**ENV, "PREOPEN_SHARES": "20"})
        p = e.settings_preview(more)
        self.assertEqual((len(p["requote"]), p["dropped"], p["levels"]), (6, [], 6))
        btc = e.settings_preview(config.from_env({**ENV, "PREOPEN_MARKETS": "btc"}))
        self.assertEqual((btc["requote"], len(btc["dropped"]), btc["reasons"]), ([], 3, {"不再挂这个市场": 3}))
        self.assertTrue(all("-eth-" in slug or slug.startswith("eth") for slug in btc["dropped"]))
        self.assertEqual(e.settings_preview(e.s), {"requote": [], "dropped": [], "reasons": {}, "levels": 0})
        self.assertEqual(e.ledger.rows, rows)                                   # no record, no note
        self.assertEqual((dict(x.book), e.s, e.hedges_kept), (book, s, 0))      # no order, the settings as they were
        changed = e.apply_settings(more)                                        # and the real thing does what it said
        self.assertEqual(p, {"requote": sorted(e.withdrawn["requote"]), "dropped": sorted(e.withdrawn["dropped"]),
                             "reasons": dict(e.withdrawn["reasons"]), "levels": changed})

    async def test_a_level_whose_other_side_only_pairs_a_fill_stays(self):
        """The record whose up side was eaten whole keeps its down side (it pairs the fill): not counted, and no note
        written on it, no hedge counted, as settings_withdraw does for real."""
        e, c, x = await quoted(False, {"PREOPEN_MARKETS": "btc"})
        half, untouched, partial = sorted(resting(e), key=lambda q: q["start"])
        x.fill(half["orders"]["up"]["id"], D("10"))      # eaten whole: its down side can only pair it
        x.fill(partial["orders"]["up"]["id"], D("4"))    # partly: its up side may still fill one-sided
        await tick(e, 10)
        await tick(e, 6)
        rows = copy.deepcopy(e.ledger.rows)
        more = config.from_env({**ENV, "PREOPEN_MARKETS": "btc", "PREOPEN_SHARES": "20"})
        p = e.settings_preview(more)
        self.assertEqual((p["requote"], p["levels"]), (sorted([untouched["slug"], partial["slug"]]), 2))
        self.assertEqual((e.ledger.rows, e.hedges_kept), (rows, 0))
        self.assertNotIn("note", half)
        self.assertEqual(e.apply_settings(more), 2)
        self.assertEqual((half["phase"], e.hedges_kept), ("active", 1))


# ---------------------------------------------------------------- the console's preview
class PreviewTest(unittest.IsolatedAsyncioTestCase):
    async def assert_unsaved(self, e, c, rows):
        self.assertEqual((c.overrides, c.path.exists(), c.previewing), ({}, False, False))
        self.assertEqual(e.ledger.rows, rows)

    async def test_live_resting_windows_withdrawn_and_more_money(self):
        e, c, _ = await quoted(True)
        rows = copy.deepcopy(e.ledger.rows)
        body = {"name": "PREOPEN_SHARES", "value": "20"}
        self.assertEqual(await c.preview(body), {"ok": True, "text": "", "question":
                         "实盘：会撤掉 6 场挂着的单、按新设置重挂（排队位置从头来）；BTC 每场占用 $9.80 → $19.60（共 2 个市场变多）。确定保存？"})
        await self.assert_unsaved(e, c, rows)
        self.assertEqual(e.s.first.shares, D(10))
        ok, _ = await c.change(body)                                            # the change itself does what it said
        self.assertTrue(ok)
        self.assertEqual((len(e.withdrawn["requote"]), e.s.first.shares), (6, D(20)))

    async def test_live_markets_turned_on_and_off(self):
        e, c, _ = await quoted(True)
        rows = copy.deepcopy(e.ledger.rows)
        on = await c.preview({"name": "PREOPEN_MARKETS", "value": "btc,eth,sol,xrp,doge,hype"})
        self.assertEqual(on["question"], "实盘：开始在 SOL、XRP、DOGE…（共 4 个）用真钱挂单。确定保存？")
        one = await c.preview({"name": "PREOPEN_MARKETS", "value": "btc,eth,sol"})
        self.assertEqual(one["question"], "实盘：开始在 SOL 用真钱挂单。确定保存？")
        off = await c.preview({"name": "PREOPEN_MARKETS", "value": "btc"})
        self.assertEqual(off["question"], "实盘：会撤掉 3 场挂着的单、不再挂（不再挂这个市场）。确定保存？")
        await self.assert_unsaved(e, c, rows)

    async def test_live_a_markets_own_ladder(self):
        """A market's own values go through change_market and change_many: stopped there, the same question."""
        e, c, _ = await quoted(True)
        rows = copy.deepcopy(e.ledger.rows)
        p = await c.preview({"market": "btc", "ladder": "47x20,46x20"})
        self.assertEqual(p["question"], "实盘：会撤掉 3 场挂着的单、按新设置重挂（排队位置从头来）；BTC 每场占用 $9.80 → $37.20。确定保存？")
        self.assertEqual(e.s.market_settings, {})
        await self.assert_unsaved(e, c, rows)

    async def test_a_new_kind_of_change_through_change_many_is_previewed(self):
        """Any kind of change made through change_many is previewed as it is, and nothing of it saved: the flag stops
        change_many itself (here a stand-in for _change; the real one for several markets: the next test)."""
        e, c, _ = await quoted(True)

        async def several(body):
            own = {k: {"PREOPEN_PRICE_CENTS": "47"} for k in body["markets"]}
            return await c.change_many({"PREOPEN_MARKET_SETTINGS": json.dumps(own)}, "批量", "网页")
        c._change = several
        p = await c.preview({"ladder": "47x10", "markets": ["btc", "eth"]})
        self.assertTrue(p["question"].startswith("实盘：会撤掉 6 场挂着的单、按新设置重挂"))
        self.assertEqual((c.overrides, e.s.market_settings), ({}, {}))

    async def test_live_one_ladder_for_several_markets(self):
        """套用到其他市场 (Console.change_markets_ladder, through change_many): in live trading the page is told what it
        would withdraw and what each window would take, before anything is saved; then the change itself does it."""
        e, c, _ = await quoted(True)
        rows = copy.deepcopy(e.ledger.rows)
        body = {"ladder": "47x20,46x20", "markets": ["btc", "eth"]}
        p = await c.preview(body)
        self.assertEqual(p, {"ok": True, "text": "", "question":
                         "实盘：会撤掉 6 场挂着的单、按新设置重挂（排队位置从头来）；BTC 每场占用 $9.80 → $37.20（共 2 个市场变多）。确定保存？"})
        self.assertEqual(e.s.market_settings, {})
        await self.assert_unsaved(e, c, rows)
        refused = await c.preview({"ladder": "47x20", "markets": ["btc", "nope-market"]})   # refused as the change would be
        self.assertEqual((refused["ok"], refused["question"]), (False, ""))
        self.assertTrue(refused["text"].startswith("没保存："), refused)
        ok, _ = await c.change(body)
        self.assertTrue(ok)
        self.assertEqual(sorted(e.s.market_settings), ["btc", "eth"])
        self.assertEqual(len(e.withdrawn["requote"]), 6)

    async def test_only_a_stop_before_saving_asks_and_a_save_past_it_is_logged(self):
        """The question is what a stop before saving worked out: a kind of change done without one ("already so") asks
        nothing, never its own text; one that saved all the same is a bug, logged."""
        e, c, _ = await quoted(True)

        async def already(body):
            return True, "已经是这样了"
        c._change = already
        self.assertEqual(await c.preview({"ladder": "47x10", "markets": ["btc"]}), {"ok": True, "question": "", "text": ""})

        async def saves(body):
            c.overrides = {"PREOPEN_SHARES": "20"}
            return True, "已保存：PREOPEN_SHARES=20"
        c._change = saves
        with self.assertLogs("preopen.console", "ERROR") as logged:
            self.assertEqual((await c.preview({"ladder": "47x10", "markets": ["btc"]}))["question"], "")
        self.assertIn("ladder、markets", logged.output[0])

    async def test_paper_only_a_loosened_limit_is_asked(self):
        e, c, _ = await quoted(False, {"PREOPEN_MAX_EXPOSURE_USD": "50"})
        for body in ({"name": "PREOPEN_SHARES", "value": "20"}, {"name": "PREOPEN_MARKETS", "value": "btc,eth,sol"},
                     {"market": "btc", "ladder": "47x20,46x20"}):
            self.assertEqual(await c.preview(body), {"ok": True, "question": "", "text": ""}, body)
        p = await c.preview({"name": "PREOPEN_MAX_EXPOSURE_USD", "value": "0"})
        self.assertEqual(p["question"], "把「持仓最坏亏损上限（$）」从 50 $ 改成 0（不限）？风控放宽，保存后立即生效。")
        self.assertEqual((await c.preview({"name": "PREOPEN_MAX_EXPOSURE_USD", "value": "20"}))["question"], "")

    async def test_live_all_of_it_in_one_question(self):
        """全部恢复 that withdraws the windows and lifts a limit: one question saying both."""
        e, c, _ = await quoted(True, overrides={"PREOPEN_SHARES": "20", "PREOPEN_MAX_OPEN_USD": "500"})
        p = await c.preview({"reset_all": True})
        self.assertEqual(p["question"], "实盘：会撤掉 6 场挂着的单、按新设置重挂（排队位置从头来）。\n\n"
                                        "把「挂单合计上限（$）」从 500 $ 改成 0（不限）？风控放宽，保存后立即生效。")
        self.assertEqual(c.overrides, {"PREOPEN_SHARES": "20", "PREOPEN_MAX_OPEN_USD": "500"})

    async def test_refused_as_the_change_would_be(self):
        e, c, _ = await quoted(True)
        body = {"name": "PREOPEN_PRICE_CENTS", "value": "80"}
        p = await c.preview(body)
        ok, text = await c.change(body)
        self.assertEqual((p["ok"], p["question"], p["text"]), (False, "", text))
        self.assertFalse(ok)
        e.restart = True                                                        # switching modes: nothing written
        self.assertEqual(await c.preview({"name": "PREOPEN_SHARES", "value": "20"}),
                         {"ok": False, "question": "", "text": c.restarting()})

    async def test_nothing_more_to_ask_and_never_a_switch(self):
        """The mode switch is the page's own question (the switch is not made by a preview); a value as it is, a time
        that fits the windows resting: nothing to ask."""
        e, c, _ = await quoted(True)
        switched = []

        async def switch_live(new, trial=None):
            switched.append(new.live)
            return True, "切换了"
        c.switch_live = switch_live
        for body in ({"name": "LIVE", "value": "off", "confirm_live": True}, {"name": "PREOPEN_SHARES", "value": "10"},
                     {"name": "PREOPEN_WEEKEND", "value": "on"}):
            self.assertEqual(await c.preview(body), {"ok": True, "question": "", "text": ""}, body)
        self.assertEqual((switched, e.s.live, c.overrides), ([], True, {}))

    async def test_a_preview_waits_for_a_write_in_progress(self):
        """Under the writes' lock: a preview after a write in progress sees its result, never its middle."""
        e, c, _ = await quoted(True)
        order = []
        real = c._change

        async def slow(body):
            order.append(("in", body.get("value")))
            await asyncio.sleep(0.05)
            out = await real(body)
            order.append(("out", body.get("value")))
            return out
        c._change = slow
        _, p = await asyncio.gather(c.change({"name": "PREOPEN_SHARES", "value": "20"}),
                                    c.preview({"name": "PREOPEN_SHARES", "value": "30"}))
        self.assertEqual(order, [("in", "20"), ("out", "20"), ("in", "30"), ("out", "30")])
        self.assertIn("BTC 每场占用 $19.60 → $29.40", p["question"])


# ---------------------------------------------------------------- the server
class App:
    ACTIONS = ("pause",)

    def __init__(self):
        self.previewed, self.changed = [], []

    def report(self):
        return {"ok": True}

    def settings(self):
        return {}

    async def change(self, body):
        self.changed.append(body)
        return True, "已保存"

    async def preview(self, body):
        self.previewed.append(body)
        if body.get("value") == "80":
            return {"ok": False, "question": "", "text": "没保存：范围 0.1～50"}
        return {"ok": True, "question": "实盘：会撤掉 6 场挂着的单。确定保存？", "text": ""}

    async def action(self, body):
        return "done"


def server(**kw) -> web.WebServer:
    return web.WebServer(0, kw.pop("app", None) or App(), web_key=WEB_KEY, session_secret=SECRET, **kw)


async def signed_in(s: web.WebServer) -> str:
    status, _, _, extra = await s.respond("POST", "/api/login", JSON, json.dumps({"key": WEB_KEY}).encode())
    assert status == 200, status
    return dict(extra)["Set-Cookie"].split(";")[0]


def token_of(cookie: str) -> str:
    return cookie.split("=", 1)[1]


def cookie_of(issued: float) -> str:
    return f"{web.COOKIE}={web.session_token(WEB_KEY, SECRET, int(issued))}"


async def status(s: web.WebServer, headers: dict) -> tuple[int, dict]:
    code, _, body, _ = await s.respond("GET", "/api/status", headers, b"")
    return code, json.loads(body) if code == 200 else {}


async def logout(s: web.WebServer, cookie: str = "", all_: bool = False, **headers) -> tuple:
    head = {**JSON, **({"cookie": cookie} if cookie else {}), **headers}
    code, _, body, extra = await s.respond("POST", "/api/logout", head, json.dumps({"all": True} if all_ else {}).encode())
    return code, json.loads(body) if body.startswith(b"{") else {}, dict(extra)


class PreviewEndpointTest(unittest.IsolatedAsyncioTestCase):
    async def test_preview_signed_in_from_this_site_only(self):
        app = App()
        s = server(app=app)
        cookie = await signed_in(s)
        post = lambda head, value: s.respond("POST", "/api/settings/preview", head,   # noqa: E731
                                              json.dumps({"name": "PREOPEN_SHARES", "value": value}).encode())
        code, _, body, _ = await post({**JSON, "cookie": cookie}, "20")
        self.assertEqual((code, json.loads(body)), (200, {"ok": True, "question": "实盘：会撤掉 6 场挂着的单。确定保存？", "text": ""}))
        code, _, body, _ = await post({**JSON, "cookie": cookie}, "80")
        self.assertEqual((code, json.loads(body)["text"]), (400, "没保存：范围 0.1～50"))
        self.assertEqual((await post({**JSON, "cookie": cookie, "sec-fetch-site": "cross-site"}, "20"))[0], 403)
        self.assertEqual((await post({**JSON, "cookie": cookie, "origin": "https://evil.example", "host": "bot.example"}, "20"))[0], 403)
        self.assertEqual((await post(JSON, "20"))[0], 401)
        self.assertEqual((await post({"cookie": cookie, "content-type": "text/plain"}, "20"))[0], 400)
        self.assertEqual((len(app.previewed), app.changed), (2, []))           # a preview is never the change


class LogoutTest(unittest.IsolatedAsyncioTestCase):
    async def test_logout_clears_the_cookie_and_its_token_stays_refused(self):
        s = server()
        cookie = await signed_in(s)
        code, data = await status(s, {"cookie": cookie})
        self.assertEqual((code, data["via"]), (200, "cookie"))
        code, data, extra = await logout(s, cookie)
        self.assertEqual((code, data), (200, {"ok": True, "saved": True}))
        self.assertEqual(extra["Set-Cookie"], "preopen_session=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax")
        self.assertEqual((await status(s, {"cookie": cookie}))[0], 401)        # a copy of it too
        self.assertEqual((await logout(s, cookie))[0], 401)
        again = await signed_in(s)                                              # a sign-in after it is a new session
        self.assertNotEqual(again, cookie)
        self.assertEqual((await status(s, {"cookie": again}))[0], 200)

    async def test_logout_all_ends_every_browser_but_not_telegram_or_a_key(self):
        told = []
        s = server(bot_token=TOKEN, admin_id=ADMIN, alert=told.append)
        now = time.time()
        a, b = cookie_of(now - 100), cookie_of(now - 50)
        self.assertEqual([(await status(s, {"cookie": c}))[0] for c in (a, b)], [200, 200])
        code, data, extra = await logout(s, a, all_=True, **{"x-forwarded-for": "203.0.113.9", "user-agent": "Macintosh"})
        self.assertEqual((code, data["ok"]), (200, True))
        self.assertIn("Max-Age=0", extra["Set-Cookie"])
        self.assertEqual([(await status(s, {"cookie": c}))[0] for c in (a, b)], [401, 401])
        tg = {"x-telegram-init-data": init_data({"id": int(ADMIN), "first_name": "me"})}
        self.assertEqual((await status(s, tg))[1]["via"], "telegram")
        self.assertEqual((await status(s, {"authorization": "Bearer " + WEB_KEY}))[1]["via"], "bearer")
        fresh = await signed_in(s)                                              # in the same second: issued after it
        self.assertEqual((await status(s, {"cookie": fresh}))[0], 200)
        door = s.door.text(time.time())
        self.assertIn("🚪 退出所有设备：之前登录的浏览器都要重新输入 WEB_KEY · 203.0.113.9 · Mac", door)
        self.assertIn("退出所有设备 1 次", door)
        self.assertTrue(any("退出所有设备" in t for t in told))

    async def test_another_site_cannot_log_out(self):
        s = server()
        cookie = await signed_in(s)
        self.assertEqual((await logout(s, cookie, **{"sec-fetch-site": "cross-site"}))[0], 403)
        self.assertEqual((await logout(s, cookie, all_=True, **{"sec-fetch-site": "cross-site"}))[0], 403)
        self.assertEqual((await logout(s, cookie, origin="https://evil.example", host="bot.example"))[0], 403)
        self.assertEqual((await status(s, {"cookie": cookie}))[0], 200)        # still signed in
        self.assertEqual((await logout(s))[0], 401)                             # nor anyone not signed in

    async def test_a_key_or_telegram_has_no_session_to_end(self):
        s = server()
        code, data, extra = await logout(s, authorization="Bearer " + WEB_KEY)
        self.assertEqual((code, data["saved"], s.revoked.tokens, s.revoked.before), (200, True, {}, 0))
        self.assertIn("Max-Age=0", extra["Set-Cookie"])

    async def test_kept_across_a_restart_by_digest(self):
        path = Path(tempfile.mkdtemp()) / "x.web.revoked.json"
        s1 = server(revoked=web.Revoked(path))
        a = await signed_in(s1)
        await logout(s1, a)
        text = path.read_text()
        self.assertNotIn(token_of(a), text)                                     # never the token itself
        self.assertIn(hashlib.sha256(token_of(a).encode()).hexdigest(), text)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        b = cookie_of(time.time() - 100)
        s2 = server(revoked=web.Revoked(path))                                  # a restart
        self.assertEqual([(await status(s2, {"cookie": c}))[0] for c in (a, b)], [401, 200])
        await logout(s2, b, all_=True)
        s3 = server(revoked=web.Revoked(path))
        self.assertEqual([(await status(s3, {"cookie": c}))[0] for c in (a, b, cookie_of(time.time() - 1))], [401, 401, 401])
        self.assertEqual((await status(s3, {"cookie": await signed_in(s3)}))[0], 200)

    async def test_a_write_that_fails_holds_for_the_run(self):
        path = Path(tempfile.mkdtemp()) / "x.web.revoked.json"
        s = server(revoked=web.Revoked(path))
        cookie = await signed_in(s)
        with mock.patch.object(web, "write_private", side_effect=OSError("disk full")), \
                self.assertLogs(web.LOG, "WARNING") as logs:
            code, data, _ = await logout(s, cookie)
        self.assertEqual((code, data), (200, {"ok": True, "saved": False}))
        self.assertIn("这次运行里照样作废", "\n".join(logs.output))
        self.assertEqual((await status(s, {"cookie": cookie}))[0], 401)
        self.assertFalse(path.exists())

    def test_what_its_own_age_refuses_is_dropped(self):
        r, now = web.Revoked(), time.time()
        old = web.session_token(WEB_KEY, SECRET, int(now - web.SESSION_S + 5))   # 5 s left to it
        r.end(old, now)
        self.assertTrue(r.refused(old))
        r.trim(now + 10)
        self.assertEqual(r.tokens, {})
        r.end_all(now)
        self.assertEqual(r.before, int(now))
        r.trim(now + web.SESSION_S + 2)
        self.assertEqual(r.before, 0)
        with mock.patch.object(web, "REVOKED_MAX", 3):                          # too many one by one: all of them
            tokens = [web.session_token(WEB_KEY, SECRET, int(now) - i - 1) for i in range(4)]
            for t in tokens:
                r.end(t, now)
        self.assertEqual((r.tokens, r.before), ({}, int(now)))
        self.assertTrue(all(r.refused(t) for t in tokens))
        self.assertFalse(r.refused(web.session_token(WEB_KEY, SECRET, r.issue(now))))

    def test_a_file_that_cannot_be_read_ends_the_sessions_before_it(self):
        path = Path(tempfile.mkdtemp()) / "x.web.revoked.json"
        now = time.time()
        for bad in ("{not json", json.dumps({"before": -1, "tokens": {}}), json.dumps({"before": 0, "tokens": {"ab": 1}})):
            path.write_text(bad)
            with self.assertLogs(web.LOG, "WARNING"):
                r = web.Revoked(path, now)
            self.assertEqual(r.before, int(now))
            self.assertTrue(r.refused(web.session_token(WEB_KEY, SECRET, int(now) - 1)))
            self.assertEqual(json.loads(path.read_text()), {"before": int(now), "tokens": {}})   # written as it is now

    async def test_the_door_log_keeps_it(self):
        path = Path(tempfile.mkdtemp()) / "x.web.logins.json"
        now = time.time()
        d = web.DoorLog(path, now)
        d.logout_all("203.0.113.9", "Mac", now)
        d.logout_all("203.0.113.9", "Mac", now + 5)
        await d.close()
        text = web.DoorLog(path, now + 10).text(now + 10)
        self.assertIn("🚪 退出所有设备 2 次：之前登录的浏览器都要重新输入 WEB_KEY · 203.0.113.9 · Mac", text)

    def test_main_keeps_it_beside_the_ledger(self):
        self.assertEqual(main.web_revoked_path("data/preopen.sqlite3"), Path("data/preopen.web.revoked.json"))


# ---------------------------------------------------------------- the health strip's figures
class Feed:
    def healthy(self):
        return False

    def state_text(self):
        return "没连上（timeout），连续失败 3 次，自动重连；这期间按固定秒数发第一张单"


class ReportTest(unittest.IsolatedAsyncioTestCase):
    async def test_what_the_strip_reads(self):
        e, c, x = await quoted(False)
        r = e.report()
        self.assertEqual({k: r[k] for k in ("v2", "order_limit", "feed_down", "refused_hour", "balance_stale", "snapshot_stale")},
                         {"v2": "", "order_limit": None, "feed_down": None, "refused_hour": 0, "balance_stale": False,
                          "snapshot_stale": False})
        now = e.now()
        e.order_limit = {"limit": 40, "until": now + 3600, "at": now - 60}
        e.feed, e.feed_down_at = Feed(), now - 125
        x.v2_allowance = D(0)
        e.refusal_log.extend([{"at": now - 60, "code": "not_enough_balance", "words": "no", "coin": "btc"},
                              {"at": now - 30, "code": "rate_limited", "rush": True, "words": "429", "coin": "btc"},
                              {"at": now - 7200, "code": "not_enough_balance", "words": "old", "coin": "btc"}])
        e.balance_at, e.snapshot_at = now - eng.BALANCE_STALE_S - 1, now - e.stale_after() - 1
        r = e.report()
        self.assertEqual(r["order_limit"], {"limit": 40, "open": e.open_count(), "room": 40 - 2 - e.open_count(), "margin": 2,
                                            "at": mk.hm(now - 60), "until": mk.hm(now + 3600)})
        self.assertEqual((r["feed_down"], r["refused_hour"], r["balance_stale"], r["snapshot_stale"]), (125, 1, True, True))
        self.assertTrue(r["v2"].startswith("V2 市场还没授权"))
        json.dumps(r, allow_nan=False)
        e.s = config.from_env({**ENV, "PREOPEN_OPEN_PUSH": "off"})               # the push not used: nothing to say of it
        self.assertIsNone(e.report()["feed_down"])


# ---------------------------------------------------------------- the page
def js(pattern: str) -> str:
    found = re.search(pattern, SCRIPT, re.S)
    assert found, f"the page has no {pattern}"
    return found.group(0)


def run_node(script: str) -> dict:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "page.js"
        path.write_text(script, encoding="utf-8")
        done = subprocess.run([NODE, str(path)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout)


WRITES = "\n".join([
    js(r"\nasync function saveSetting\(name, value\) \{.*?\n\}\n"),
    js(r"\nconst LIMITS = .*?;\n"),
    js(r"\nconst weighs = .*?;\n"),
    js(r"\nasync function confirmChange\(body, question\) \{.*?\n\}\n"),
    js(r"\nlet writes = Promise\.resolve\(\);\n.*?\n  finally \{ writesOut--; writeSeq\+\+; \}\n\}\n"),
])


class PageTest(unittest.TestCase):
    def has(self, text: str) -> None:
        self.assertTrue(text in web.PAGE, f"the page has no: {text}")

    def test_the_pieces_are_there(self):
        self.has('<div id="blocked" class="notice" hidden><span id="blockedText"></span> <button id="rebindBtn" class="danger">改绑当前账户</button></div>')
        self.has('<div id="hold" class="notice" hidden></div>')
        self.assertLess(web.PAGE.index('<div id="health"'), web.PAGE.index('<div id="blocked"'))   # the strip on top
        self.has('$("acct").hidden = d.via !== "cookie" || inTelegram;')         # a browser signed in by its cookie
        self.has('ask("所有浏览器都要重新输入 WEB_KEY 登录（Telegram 里的不受影响），确定？")')
        self.has('api("/api/logout", {method: "POST", body: JSON.stringify(all ? {all: true} : {})})')
        self.assertNotIn("function loosened(", web.PAGE)                       # worded by the server now

    @unittest.skipUnless(NODE, "node is not installed (the image has none)")
    def test_live_every_change_asks_once_with_the_servers_words(self):
        script = WRITES + """
const asked = [], sent = [], previewed = [], toasts = [], log = [];
let answer = (body) => ({ok: true, question: "实盘：会撤掉 6 场挂着的单。确定保存？", text: ""}), yes = false, native = false, fail = false;
const ask = async (q) => { asked.push(q); log.push("ask " + q); return yes; };
const state = {report: {live: true}}, settingsData = {live: true, items: []}, LOST = "lost";
const toast = (t, err) => toasts.push(t), showSettings = () => {}, said = (r) => ({ok: r.status === 200, text: ""});
const tg = {};
const api = async (path, opts) => {
  const body = JSON.parse(opts.body);
  if (path === "/api/settings/preview") { if (fail) throw new Error("timeout"); previewed.push(body); const a = answer(body); return {status: a.ok ? 200 : 400, data: a}; }
  sent.push(body); await new Promise((ok) => setTimeout(ok, 5)); log.push("sent " + body.value); return {status: 200, data: {ok: true}};
};
(async () => {
  const out = {};
  await saveSetting("PREOPEN_SHARES", "20");                                 // declined: nothing sent
  out.chip = {asked: asked.splice(0), sent: sent.splice(0)};
  yes = true;
  await change({reset: "PREOPEN_SHARES"}, "恢复成 Railway 变量的值？");          // the reset's own question first
  out.reset = {asked: asked.splice(0), sent: sent.splice(0)};
  answer = () => ({ok: true, question: "", text: ""});
  await saveSetting("LIVE", "off");                                          // the switch's question alone, once
  out.live = {asked: asked.splice(0), sent: sent.splice(0)};
  await change({ladder: "47x20", markets: ["btc", "eth"]});                  // a body the page knows nothing of
  out.batch = {previewed: previewed.slice(-1), asked: asked.splice(0), sent: sent.splice(0)};
  answer = () => ({ok: false, question: "", text: "没保存：范围 0.1～50"});
  toasts.splice(0);
  out.refused = {ok: await saveSetting("PREOPEN_PRICE_CENTS", "80"), asked: asked.splice(0), sent: sent.splice(0), toasts: toasts.splice(0)};
  fail = true;
  out.lost = {ok: await saveSetting("PREOPEN_SHARES", "30"), sent: sent.splice(0), toasts: toasts.splice(0)};
  fail = false; native = true;
  answer = () => ({ok: true, question: "长".repeat(300), text: ""});
  await saveSetting("PREOPEN_SHARES", "40");
  out.clip = {asked: asked.splice(0).map((q) => q.length), sent: sent.splice(0).length};
  native = false; answer = (body) => ({ok: true, question: "Q" + body.value, text: ""});
  log.splice(0);
  await Promise.all([saveSetting("PREOPEN_SHARES", "50"), saveSetting("PREOPEN_SHARES", "60")]);
  out.order = log.splice(0);
  console.log(JSON.stringify(out));
})();
"""
        out = run_node(script)
        self.assertEqual(out["chip"], {"asked": ["实盘：会撤掉 6 场挂着的单。确定保存？"], "sent": []})
        self.assertEqual(out["reset"]["asked"], ["恢复成 Railway 变量的值？\n\n实盘：会撤掉 6 场挂着的单。确定保存？"])
        self.assertEqual(out["reset"]["sent"], [{"reset": "PREOPEN_SHARES"}])
        self.assertEqual(len(out["live"]["asked"]), 1)
        self.assertTrue(out["live"]["asked"][0].startswith("切到模拟盘？"))
        self.assertEqual(out["live"]["sent"], [{"name": "LIVE", "value": "off", "confirm_live": True}])
        self.assertEqual(out["batch"], {"previewed": [{"ladder": "47x20", "markets": ["btc", "eth"]}], "asked": [],
                                        "sent": [{"ladder": "47x20", "markets": ["btc", "eth"]}]})
        self.assertEqual(out["refused"], {"ok": False, "asked": [], "sent": [], "toasts": ["没保存：范围 0.1～50"]})
        self.assertEqual(out["lost"], {"ok": False, "sent": [], "toasts": ["没保存：连不上服务器（超时或断网），稍后再试"]})
        self.assertEqual(out["clip"], {"asked": [256], "sent": 1})              # Telegram's dialog takes 256 letters
        self.assertEqual(out["order"], ["ask Q50", "sent 50", "ask Q60", "sent 60"])   # each asked once the one before is done

    @unittest.skipUnless(NODE, "node is not installed (the image has none)")
    def test_paper_asks_nothing_more(self):
        script = WRITES + """
const asked = [], sent = [], previewed = [];
const ask = async (q) => { asked.push(q); return true; };
const native = false, state = {report: {live: false}}, settingsData = {live: false, items: []}, LOST = "lost";
const toast = () => {}, showSettings = () => {}, said = (r) => ({ok: r.status === 200, text: ""});
const api = async (path, opts) => {
  const body = JSON.parse(opts.body);
  if (path === "/api/settings/preview") { previewed.push(body); return {status: 200, data: {ok: true, question: "", text: ""}}; }
  sent.push(body); return {status: 200, data: {ok: true}};
};
(async () => {
  await saveSetting("PREOPEN_SHARES", "20");
  await change({market: "btc", ladder: "47x20"});
  await change({name: "PREOPEN_MARKETS", value: "btc,eth,sol"});
  await change({reset: "PREOPEN_MAX_OPEN_USD"});
  console.log(JSON.stringify({asked, sent: sent.length, previewed}));
})();
"""
        out = run_node(script)
        self.assertEqual((out["asked"], out["sent"]), ([], 4))
        self.assertEqual(out["previewed"], [{"reset": "PREOPEN_MAX_OPEN_USD"}])   # a limit may loosen: asked of it

    @unittest.skipUnless(NODE, "node is not installed (the image has none)")
    def test_the_health_strip(self):
        script = "\n".join([
            js(r"\nconst esc = .*?;\n"), js(r"\nconst money = .*?;\n"), js(r"\nfunction secs\(v\) \{.*?\n\}\n"),
            js(r"\nfunction healthItems\(d\) \{.*?\n\}\n"), js(r"\nlet healthHtml = \"\", healthMoreHtml = \"\";\nfunction renderHealth\(d\) \{.*?\n\}\n"),
            """
const els = {health: {innerHTML: ""}, healthMore: {hidden: true, innerHTML: ""}}, $ = (id) => els[id], state = {healthOpen: ""};
const fine = {blocked: "", hold: "", paused: false, risk: "", cooldown: "", refused: "", refused_hour: 0, v2: "", twins: 0,
  unknown: 0, balance_stale: false, snapshot_stale: false, feed_down: null, rate: {limited_hour: 0}, budget_note: "",
  funds_shared: false, shared_room: null, order_limit: null, feed: ""};
const keys = (d) => healthItems(Object.assign({}, fine, d)).map((x) => x.key + ":" + x.sev);
const out = {};
renderHealth(fine); out.calm = els.health.innerHTML;
renderHealth(Object.assign({}, fine, {funds_shared: true, shared_room: 120, order_limit: {limit: 40, open: 10, room: 28, margin: 2, at: "12-17 10:00", until: "12-17 16:00"}}));
out.calmInfo = els.health.innerHTML;
out.cooldown = keys({hold: "接口冷却中（429）", cooldown: "429"});                       // the hold says the same: one chip
out.pause = keys({hold: "交易所暂停收新单", cooldown: "paused", cooldown_pause: true});
out.hold = keys({hold: "账户快照还没读到"});
out.refused = keys({hold: "交易所拒单", refused: "not enough", refused_hour: 3});
out.hour = keys({refused_hour: 3, rate: {limited_hour: 2}, twins: 6, unknown: 2});
out.full = healthItems(Object.assign({}, fine, {funds_shared: true, shared_room: 0, budget_note: "2 场等余额（交易所按整个账户核对余额）；1 场在换单：旧单撤完就挂新单"}));
out.budget = healthItems(Object.assign({}, fine, {budget_note: "3 场只挂了前几档（一场挂满要 $40.00）；1 场一档也挂不上：余额 $1.00"})).map((x) => x.label);
out.swap = keys({budget_note: "1 场在换单：这一场的旧单撤完就挂新单"});
out.stale = keys({balance_stale: true, balance_age: 200, snapshot_stale: true, snapshot_age: 300, hold: "账户快照过期（300 秒前）", feed_down: 30, feed: "x"});
out.feed = healthItems(Object.assign({}, fine, {feed_down: 125, feed: "没连上"})).map((x) => [x.key, x.sev, x.label, x.more]);
out.blocked = keys({blocked: "账本属于另一个账户", hold: "账本属于另一个账户", paused: true, v2: "V2 市场还没授权"});
renderHealth(Object.assign({}, fine, {blocked: "正在启动", starting: true, hold: "正在启动"})); out.starting = els.health.innerHTML;
const risky = Object.assign({}, fine, {risk: "今天已亏 $60，超过上限", hold: "今天已亏 $60，超过上限"});
renderHealth(risky); state.healthOpen = "risk"; renderHealth(risky);
out.open = {more: els.healthMore.innerHTML, hidden: els.healthMore.hidden};
renderHealth(fine); out.closed = {hidden: els.healthMore.hidden, open: state.healthOpen};
console.log(JSON.stringify(out));
"""])
        out = run_node(script)
        self.assertIn("✅ 一切正常", out["calm"])
        self.assertNotIn("hitem", out["calm"])
        self.assertIn("✅ 一切正常", out["calmInfo"])                           # how it works now is no trouble
        self.assertIn("💰 按整个账户核对余额", out["calmInfo"])
        self.assertIn("📋 挂单数 10/40", out["calmInfo"])
        self.assertEqual(out["cooldown"], ["cooldown:warn"])
        self.assertEqual(out["pause"], ["cooldown:bad"])
        self.assertEqual(out["hold"], ["hold:warn"])
        self.assertEqual(out["refused"], ["refused:bad"])                       # the hour's count folded into it
        self.assertEqual(out["hour"], ["refused:warn", "twins:bad", "unknown:warn", "rate:warn"])
        self.assertEqual([(x["key"], x["sev"], x["label"]) for x in out["full"]], [("funds", "warn", "💰 挂单占满余额")])
        self.assertIn("2 场等余额", out["full"][0]["more"])                      # the funds' note in the one chip
        self.assertEqual(out["budget"], ["💰 3 场只挂了前几档 等"])
        self.assertEqual(out["swap"], ["budget:info"])
        self.assertEqual(out["stale"], ["balance:warn", "snapshot:warn"])       # the push down 30 s: not yet
        self.assertEqual(out["feed"][0][:3], ["feed", "warn", "📡 新市场推送断了 2 分 5 秒"])
        self.assertIn("没连上", out["feed"][0][3])
        self.assertEqual(out["blocked"], ["blocked:bad", "v2:bad"])
        self.assertIn("⏳ 启动中", out["starting"])
        self.assertNotIn("一切正常", out["starting"])
        self.assertEqual(out["open"], {"more": "今天已亏 $60，超过上限", "hidden": False})
        self.assertEqual(out["closed"], {"hidden": True, "open": ""})


if __name__ == "__main__":
    unittest.main()

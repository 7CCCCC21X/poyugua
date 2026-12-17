#!/usr/bin/env python3
"""Polymarket 5-minute up/down pre-listing quoter (预挂机器人).

    python -u main.py            run (LIVE=off by default: a paper exchange, nothing real is sent)
    python main.py probe [hours] read-only: the coming windows, the listings, the books (no key needed)
    python main.py status        the records in the local database (no network)

Settings come from the environment (or a local .env); see .env.example and README.md.
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import logging
import os
import signal
import socket
import sqlite3
import stat
import sys
import threading
import time
import urllib.parse
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from typing import Any


from preopen import config, export as xls, journal, refusals, region
from preopen import markets as mk
from preopen.engine import EXPIRED_MARGIN_S, STARTING, Engine
from preopen.exchange import LiveExchange, PaperExchange
from preopen.feed import MarketFeed
from preopen.gamma import PublicApi
from preopen.ledger import MAY_REST, Ledger
from preopen.probe import probe
from preopen.redact import clip, redact, register
from preopen.telegram import CONFIRM_PAUSE, CONFIRM_RESUME, CONFIRM_TTL_S, HELP, Reply, Telegram, confirm_markup, web_markup
from preopen.console import Console
from preopen.web import DoorLog, Revoked, WebServer, door_text, weak_key

LOG = logging.getLogger("preopen")


class Redacting(logging.Formatter):
    """Every log line with the secrets' own words blotted out, tracebacks too: a library that ever puts a key in an
    error's words (a request's URL, a header) does not write it to the logs (audit 12-07: a net under the fields kept
    out of repr and the Telegram token scrubbed from its errors). The same words leave Telegram blotted out too
    (preopen.redact), in any letters' case (audit 12-08)."""

    def __init__(self, fmt: str, secrets: list[str]):
        super().__init__(fmt)
        register(*secrets)

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def secrets_of(settings: config.Settings) -> list[str]:
    return [settings.private_key, settings.relayer_key, settings.clob_key, settings.clob_secret, settings.clob_passphrase,
            settings.telegram_token, settings.web_key]


def proxy_secrets(env: dict[str, str]) -> list[str]:
    """The user:password, and the password, of each proxy the environment names (every *_PROXY variable, any case:
    httpx and websockets read them all through urllib), blotted out as the keys are (12-17 audit 8d4d4fb: not
    registered; websockets quotes a proxy it cannot use whole, and one written without its scheme,
    user:password@host:port, which httpx takes, went to the log and the feed's 🩺 line as it was: feed.error_text
    cleans ://…@ alone)."""
    words: list[str] = []
    for name, value in env.items():
        if name.lower().endswith("_proxy"):
            userinfo = str(value or "").strip().split("://", 1)[-1].rpartition("@")[0]
            password = userinfo.partition(":")[2]
            words += [userinfo, password, urllib.parse.unquote(password)]
    return words


def unraisable(u: Any) -> None:
    """sys.unraisablehook: an exception no one could catch (a __del__, a generator closed by the collector, an atexit
    call) goes through the redacting log lines too (12-17 audit 8d4d4fb: the interpreter printed it to stderr as it
    was). The object is named, not kept (keeping it would bring back what is being finalized)."""
    try:
        what = f"：{u.object!r}" if u.object is not None else ""
    except Exception:
        what = ""
    LOG.error("被忽略的异常%s%s", f"（{u.err_msg}）" if u.err_msg else "", what,
              exc_info=(u.exc_type, u.exc_value, u.exc_traceback) if u.exc_type is not None else None)


def setup_logging(level: str, secrets: list[str] | None = None) -> None:
    fmt = "%(asctime)s %(levelname)s %(name)s: %(message)s"
    logging.basicConfig(level=getattr(logging, level, logging.INFO), format=fmt, stream=sys.stdout)
    for handler in logging.getLogger().handlers:
        handler.setFormatter(Redacting(fmt, secrets or []))
    for noisy in ("httpx", "httpcore", "hpack", "polymarket"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    # what would reach the console another way goes through the same redacting log lines (audit 12-08: an exception
    # out of main(), a thread's or a warning were printed by the interpreter, keys and all)
    logging.captureWarnings(True)
    sys.excepthook = lambda kind, value, tb: LOG.critical("未处理的异常", exc_info=(kind, value, tb))
    threading.excepthook = lambda a: LOG.error("线程 %s 出错", getattr(a.thread, "name", "?"),
                                               exc_info=(a.exc_type, a.exc_value, a.exc_traceback))
    sys.unraisablehook = unraisable


WEB_SECRET_MAX_BYTES = 256   # the sessions' signing secret as kept (64 hex digits): more is not read


def web_secret_path(db_path: str) -> Path:
    p = Path(db_path or "data/preopen.sqlite3")
    return p.with_name(p.stem + ".web.key")


def door_log_path(db_path: str) -> Path:
    """The console's door log (web.DoorLog, the 🔐 登录记录 button): beside the ledger, the live and the paper mode's."""
    p = Path(db_path or "data/preopen.sqlite3")
    return p.with_name(p.stem + ".web.logins.json")


def web_revoked_path(db_path: str) -> Path:
    """The browser sessions ended before their time (web.Revoked: 退出登录, 退出所有设备): beside the ledger, as the
    door log, so a restart keeps them refused."""
    p = Path(db_path or "data/preopen.sqlite3")
    return p.with_name(p.stem + ".web.revoked.json")


OLD_SECRET_KEY = "web_session_secret"   # where 12-07 kept the web secret: in each mode's ledger


def web_secret(db_path: str, ledger: Ledger | None = None, others: tuple[str, ...] = ()) -> bytes:
    """The web sessions' signing secret (_web_secret), blotted out of whatever is shown or exported should it ever be
    in it, as the keys are (audit 96203d7: it was not registered). Once the file holds it, the copies 12-07 kept in the
    ledgers go: this mode's (`ledger`) and the other mode's (`others`, its path) (audit 96203d7: they stayed there; the
    first fix dropped them only when it wrote the file, which every start since 12-08 finds there already)."""
    secret, kept = _web_secret(db_path, ledger)
    register(secret.hex())
    if kept:
        forget_old_secret(ledger, others)
    return secret


def forget_old_secret(ledger: Ledger | None, others: tuple[str, ...] = ()) -> None:
    """The ledgers' copies of the web secret (12-07's) dropped: `ledger`'s, and those of the ledgers at `others` that
    are there (none is made for this). One that cannot be dropped is said and left."""
    if ledger is not None:
        try:
            if ledger.get(OLD_SECRET_KEY):
                ledger.drop(OLD_SECRET_KEY)
        except sqlite3.Error as error:
            LOG.warning("账本里旧的网页签名密钥没删掉：%s", error)
    for path in others:
        if path == ":memory:" or (ledger is not None and path == ledger.path) or not Path(path).is_file():
            continue
        try:
            conn = sqlite3.connect(path, timeout=5)
            try:
                with conn:
                    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kv'").fetchone():
                        conn.execute("DELETE FROM kv WHERE k=?", (OLD_SECRET_KEY,))
            finally:
                conn.close()
        except sqlite3.Error as error:
            LOG.warning("另一个模式的账本 %s 里旧的网页签名密钥没删掉：%s", Path(path).name, error)


def _web_secret(db_path: str, ledger: Ledger | None = None) -> tuple[bytes, bool]:
    """The web sessions' signing secret (web.session_token): made once and kept beside the ledger in <PREOPEN_DB
    stem>.web.key (this user's alone), one for the live and the paper mode, so a restart (every deploy) or a switch
    keeps a browser signed in; never shown or exported. Changing WEB_KEY still ends every session. One that 12-07 kept
    in a ledger is taken over. One that cannot be written is used for this run alone, the start going on (audit 12-08:
    kept in each mode's ledger, a switch signed everyone out; a full disk or a damaged row ended the start before the
    engine ran). With it whether the file holds it."""
    path = web_secret_path(db_path) if db_path != ":memory:" else None
    secret = b""
    if path is not None:
        try:   # a regular file's first bytes, never waited on (audit 12-09: a FIFO there held the start, any size was read)
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))
            try:
                raw = os.read(fd, WEB_SECRET_MAX_BYTES) if stat.S_ISREG(os.fstat(fd).st_mode) else b""
            finally:
                os.close(fd)
            secret = bytes.fromhex(raw.decode("ascii").strip())
        except (OSError, ValueError):
            secret = b""
    if len(secret) >= 32:
        return secret, True
    if ledger is not None:
        try:
            secret = bytes.fromhex(str(ledger.get(OLD_SECRET_KEY) or ""))
        except (ValueError, TypeError, sqlite3.Error):
            secret = b""
    if len(secret) < 32:
        secret = os.urandom(32)
    if path is None:
        return secret, False
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileNotFoundError):   # whatever is in the way (a FIFO would hold the open)
            tmp.unlink()
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(secret.hex())
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except OSError as error:
        LOG.warning("网页登录的签名密钥写不进 %s（%s）：这次先用临时的，重启后要重新登录", path.name, error)
        return secret, False
    return secret, True


def tighten(base: config.Settings) -> None:
    """The files of the ledgers, the saved settings and the web secret made this user's alone (0600). The umask makes
    new ones so since 12-08; those made before kept the shell's mode, readable by every user of the machine (audit
    96203d7). Regular files only; one that cannot be changed is left as it is."""
    paths = [config.control_path(base.db_path), web_secret_path(base.db_path), door_log_path(base.db_path),
             web_revoked_path(base.db_path)]
    paths.append(paths[0].with_name(paths[0].name + ".bad"))
    for db in {base.db_path, replace(base, live=False).ledger_path}:
        if db != ":memory:":
            p = Path(db)
            paths += [p, *(p.with_name(p.name + end) for end in ("-wal", "-shm", "-journal"))]
    for p in paths:
        try:
            st = os.lstat(p)
            if stat.S_ISREG(st.st_mode) and st.st_mode & 0o077:
                os.chmod(p, stat.S_IMODE(st.st_mode) & 0o700)
        except OSError:
            continue


WEB_HOWTO = ("网页控制台还没开：在 Railway 打开这个服务 → Settings → Networking → Generate Domain 生成一个域名，"
             "再在 Variables 里加 WEB_KEY（至少 12 位的密码）后重新部署。之后左下角的菜单按钮就能直接打开控制台。")


class InstanceLocked(RuntimeError):
    pass


def acquire_lock(ledger_path: str):
    """One process per PREOPEN_DB: a second one (a second replica, a deploy overlapping the old one, a local run on the
    same file) would quote every window twice. An exclusive lock on <PREOPEN_DB>.lock, whichever mode either runs in,
    taken before the saved settings are read (audit 12-08: <ledger>.lock was one per mode, and a paper process beside a
    live one rewrote their shared settings file), held for the life of the process (the OS lets it go when the
    process ends, however it ends). None where there is nothing to lock."""
    if ledger_path == ":memory:":
        return None
    try:
        import fcntl
    except ImportError:  # pragma: no cover - Windows
        return None
    path = Path(ledger_path).with_name(Path(ledger_path).name + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+", encoding="utf-8")
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.seek(0)
        holder = f.read().strip()
        f.close()
        raise InstanceLocked(f"账本 {ledger_path} 正被另一个进程使用（{holder or '未知'}）：同一个账本只能跑一个实例，这个实例退出")
    try:   # who holds it, for the next one turned away; written past the text buffer (a failed flush is not tried again
        f.seek(0)   # at the close)
        f.truncate()
        os.write(f.fileno(), f"pid {os.getpid()} @ {socket.gethostname()} since {time.strftime('%Y-%m-%d %H:%M:%S')}".encode())
    except OSError as error:   # a full disk (12-17: every start ended here, the cancel loop never running): the lock is
        LOG.error("锁文件写不进去（%s）：磁盘满了？照常启动（锁已拿到）", error)   # held all the same (flock)
    return f


REVIEW_USAGE = ("用法：/review（全部）、/review 今天、/review 昨天、/review 7（近 7 天：今天和之前 6 天）、/review 11-20（那一天）、"
                "/review 11-18 11-20（这几天）、/review 更新（上次改参数或更新版本以来）、/review btc、/review btc eth 3、"
                "/review btc:15m（BTC 15 分钟；btc:1h = 1 小时）；"
                "加「周末」或「工作日」只看那几天：/review 周末、/review 30 周末、/review 更新 工作日")
EXPORT_USAGE = ("用法：/export（点按钮选时间）、/export 今天、/export 昨天、/export 7（近 7 天：今天和之前 6 天）、/export 11-20、/export 11-18 11-20、"
                "/export eth（只导一个市场，已经不挂的也行）、/export btc:15m 7、"
                "/export 更新（上次改参数或更新版本以来）、/export 全部、/export 30 周末、/export 工作日；/export csv 7 = 旧的 CSV 文件；"
                "对账用：/export 账本 [时间] = 账本原始记录，/export 成交 [时间] = 交易所的成交记录")
DAYS_USAGE = ("用法：/days（全部，列最近 31 天）、/days 7（近 7 天：今天和之前 6 天）、/days 11-18 11-28、/days 更新（上次更新起）、/days btc、"
              "/days btc:15m 30、/days 周末")
DAYS_LISTED = 31   # /days lists this many days (the latest first); the total is over all of the time named
DEPOSITS_USAGE = "用法：/deposits（全部）、/deposits 今天、/deposits 昨天、/deposits 7（近 7 天：今天和之前 6 天）、/deposits 11-29、/deposits 11-25 11-29"
TRANSFERS_SHOWN = 20   # /deposits lists the latest this many one by one (its totals are over all of them)
TRANSFERS_NOTE = ("数据来自 Polymarket 官方的账户动态，按钱包地址查。每笔下面一行是链上交易哈希，可以在 polygonscan.com 搜。"
                  "从别的链或交易所转来的，到账后才会出现在这里；领取赢的钱（Claim）不算充值，不在这里。")
RAW_WORDS = {"账本", "原始", "原始记录", "db", "raw"}           # /export 账本: the ledger's records as stored
TRADE_WORDS = {"成交", "交易所成交", "成交记录", "trades"}      # /export 成交: the exchange's trades of the account
RANGE_BUTTONS = (("今天", "today"), ("昨天", "yesterday"), ("近 7 天", "7"), ("近 30 天", "30"), ("全部", "all"), ("上次更新起", "update"))
RANGE_WORDS = {"today": "今天", "yesterday": "昨天", "all": "全部", "update": "更新",   # a button's callback -> its words
               "weekend": "周末", "weekday": "工作日", "raw": "账本"}
DAY_NAMES = {"weekend": "周末", "weekday": "工作日"}


def scope_key(words: list[str]) -> str:
    """A review's time, markets and days as a button's key (day_<key>): ASCII words joined by dots (今天 → today ...);
    "" when they cannot be put in one (a Telegram button carries 64 bytes)."""
    keys = {word: key for key, word in RANGE_WORDS.items()}
    out = []
    for w in words:
        k = keys.get(w, w)
        if not k or not k.isascii() or "." in k or " " in k:
            return ""
        out.append(k)
    key = ".".join(out) or "all"
    return key if len(("day_" + key).encode()) <= 64 else ""


def range_buttons(prefix: str, engine: Engine | None = None, day_scope: tuple[str, str] | None = None) -> list[list[dict]]:
    """今天 / 昨天 / 近 7 天 / 近 30 天 / 全部 / 上次更新起 as inline buttons whose callback is prefix + the range (the last
    one says which update it starts from, and is left out while no update is kept)."""
    keys = [{"text": text, "callback_data": f"{prefix}{key}"} for text, key in RANGE_BUTTONS if key != "update"]
    rows = [keys[:3], keys[3:]]
    latest = (engine.update_points(1) if engine is not None else [])[:1]
    if latest:
        rows.append([{"text": f"上次更新起（{latest[0]['when']} {latest[0]['kind']}）", "callback_data": f"{prefix}update"}])
    rows.append([{"text": "仅看周末", "callback_data": f"{prefix}weekend"}, {"text": "仅看工作日", "callback_data": f"{prefix}weekday"}])
    if prefix == "rev_":  # the same records day by day: the review's own scope when it has one
        key, label = day_scope or ("all", "")
        rows.append([{"text": f"📅 每日盈亏{f'（{label}）' if label else ''}", "callback_data": f"day_{key}"}])
    if prefix == "exp_":  # an audit's files: the records as stored, and the exchange's side of them
        rows.append([{"text": "账本原始记录（对账用）", "callback_data": "exp_raw"},
                     {"text": "交易所成交记录（对账用）", "callback_data": "exp_trades"}])
        rows.append([{"text": "💰 充值提现记录", "callback_data": "exp_transfers"}])
    return rows


def market_words(engine: Engine, words: list[str]) -> tuple[set[str], list[str]]:
    """The markets named (btc, btc:15m, btc15m, eth 1h ...) and the words that name none."""
    coins, bad = set(), []
    for a in words:
        key = mk.parse_market(a) or ""
        if key and (key in engine.s.coins or config.known_market(key) or mk.coin_of(key) in config.COINS):
            coins.add(key)
        else:
            bad.append(a)
    return coins, bad


def usd(x: float) -> str:
    return f"{'-' if x < 0 else '+'}${abs(x):,.2f}"


def days(engine: Engine, args: list[str], read: Any = None) -> Reply | str:
    """/days [time] [market ...] [周末|工作日]: each day's P&L, the latest first, the windows by their Beijing start day:
    settled (won, lost), the volume, the windows still waiting; the total over the time first. As the page's 每日汇总."""
    now = engine.now()
    day_type, args = journal.day_args(args)
    try:
        span, label, rest = journal.span_args(args, now, engine.update_points())
    except ValueError as error:
        return f"{error}。{DAYS_USAGE}"
    coins, bad = market_words(engine, rest)
    if bad:
        return f"看不懂：{' '.join(bad)}。{DAYS_USAGE}"
    read = read or engine.review_reader()
    lo, hi = span or (float("-inf"), float("inf"))
    with journal.quiet_gc():
        j = journal.journal((q for q in read(lo, hi) if not coins or q["coin"] in coins), now, engine.current_cancel(sorted(coins)),
                            span, market_limit=0, day_type=day_type, cancel_times=engine.cancel_times())
    scope = "、".join(x for x in (" ".join(mk.name_of(c) for c in sorted(coins)), label, DAY_NAMES.get(day_type, "")) if x) or "全部"
    shown = [d for d in j["by_day"] if d["quoted"] or d["upcoming"] or d["filled"]]
    if not shown:
        return Reply(f"📅 每日盈亏（{scope}）：还没有记录", {"inline_keyboard": range_buttons("day_", engine)})
    t = j["totals"]["range"]

    def settled(x: dict) -> str:
        n = x["wins"] + x["losses"] + x["evens"]
        return f"已结算 {n}（赢 {x['wins']} 输 {x['losses']}" + (f" 平 {x['evens']}" if x["evens"] else "") + "）" if n else "未结算"

    lines = [f"📅 每日盈亏（{scope}，北京时间按开场日）",
             f"合计：{usd(t['pnl'])} · {settled(t)} · 成交 ${t['volume']:,.2f}"
             + (f" · 待结算 {t['open']} 场（${t['open_cost']:,.2f}）" if t["open"] else ""), ""]
    for d in shown[:DAYS_LISTED]:
        lines.append(f"{d['day'][5:]} {d['weekday']}{journal.cut_text(d)}  {usd(d['pnl'])}  {settled(d)}  成交 ${d['volume']:,.2f}"
                     + (f"  待结算 {d['open']}" if d["open"] else ""))
    if len(shown) > DAYS_LISTED:
        lines.append(f"（列了最近 {DAYS_LISTED} 天，共 {len(shown)} 天；更早的加时间看，如 /days 11-01 11-15，或者网页「复盘」的每日汇总）")
    lines.append("盈亏只算已结算的场次；成交 = 买到的份数 × 买价（没结算的也算）。")
    return Reply("\n".join(lines), {"inline_keyboard": range_buttons("day_", engine)})


def review(engine: Engine, args: list[str], read: Any = None) -> Reply | str:
    """/review [time] [coin ...]: the analysis as a message, for the windows starting in the time named (今天, 昨天, a
    number of days back, a date or two) and the coins named (default: all). `read`: the engine's reader, made on the
    event loop (Engine.review_reader), so that this runs in a thread of its own."""
    now = engine.now()
    raw_args = [a.strip() for a in args if a.strip()]   # as asked: the daily button under the review carries them
    day_type, args = journal.day_args(args)
    try:
        span, label, rest = journal.span_args(args, now, engine.update_points())
    except ValueError as error:
        return f"{error}。{REVIEW_USAGE}"
    coins, bad = market_words(engine, rest)
    if bad:
        return f"看不懂：{' '.join(bad)}。{REVIEW_USAGE}"
    read = read or engine.review_reader()
    lo, hi = span or (float("-inf"), float("inf"))
    scope = "、".join(x for x in (" ".join(mk.name_of(c) for c in sorted(coins)), label, DAY_NAMES.get(day_type, "")) if x)
    settings_now = engine.s   # what its button would change, as the settings are now
    with journal.quiet_gc():
        current = engine.current_cancel(sorted(coins))   # the markets' own cancel time (None: they differ)
        j = journal.journal((q for q in read(lo, hi) if not coins or q["coin"] in coins), now, current, span, market_limit=0,
                            day_type=day_type, cancel_times=engine.cancel_times(),
                            cancel_refused=journal.cancel_check(settings_now, sorted(coins)))   # a time the button can apply
    whole_today = not coins and day_type == "all" and lo <= journal.day_start(now) and now < hi   # the account's day, all of it
    text = journal.review_text([], now, current, scope, float(engine.s.max_daily_loss_usd), j, account_today=whole_today)
    rec = j["cancel"]["recommend"]   # the same recommendation as the page's (none on a tie, a thin sample, a cent)
    key = scope_key(raw_args)
    rows = range_buttons("rev_", engine, (key, scope or "全部") if key else ("all", "全部"))   # another time a tap away;
                                                                                            # the same, day by day
    target = journal.cancel_target(settings_now, sorted(coins))   # one market's own, the global one, or none (the page's)
    if rec and target is not None and day_type == "all" and not j["cancel"].get("split"):
        # the weekend's sample, or several markets' (or markets that want different times), changes nothing
        rows = [[{"text": f"{mk.name_of(target) + ' ' if target else ''}改成开场前 {journal.secs_label(rec)}撤单",
                  "callback_data": f"set_cancel_{rec}" + (f"_{target}" if target else "")}]] + rows
    return Reply(text, {"inline_keyboard": rows})


async def set_cancel(engine: Engine, console: Console | None, seconds: int, market: str = "") -> str:
    """The review's button: the cancel time changed with the times tied to it (Console.set_cancel, as the page's): a
    market's own when the review was of one market, else the global one."""
    if console is None:
        return "这里改不了设置：控制台没启动"
    return (await console.set_cancel(seconds, "Telegram", market))[1]


def export(engine: Engine, args: list[str], read: Any = None) -> Reply:
    """/export: buttons to choose the time; /export <time>: the review as one Excel file (every table of the review,
    the refusals, the settings and their changes, a first sheet saying what each is for); /export csv [time]: the
    tables as CSV files, as before. The time as /review takes it."""
    if not args:
        names = ["总览"] + [name for name, _ in xls.GUIDE]
        return Reply(f"📤 导出哪段时间的复盘数据？一个 Excel 文件，里面 {len(names)} 张表：{'、'.join(names)}"
                     "（第一张表说明每张表看什么）。要拿去复盘分析，把这个文件直接发过去就行。\n"
                     "要找人对账（核对实盘到底赚了多少）：点下面的「账本原始记录」和「交易所成交记录」，两个文件一起发过去；"
                     "「充值提现记录」列出账户的每笔充值和提现（也可以发 /deposits）。",
                     {"inline_keyboard": range_buttons("exp_", engine)})
    now = engine.now()
    if args[0].strip().lower() in RAW_WORDS:
        return export_raw(engine, args[1:], read)
    csv_files = args[0].lower() == "csv"
    day_type, args = journal.day_args(args[1:] if csv_files else args)
    try:
        span, label, rest = journal.span_args(args, now, engine.update_points())
    except ValueError as error:
        return Reply(f"{error}。{EXPORT_USAGE}")
    coins, bad = market_words(engine, rest)   # /export eth, /export btc:15m 7: those markets alone (one turned off too)
    if bad:
        return Reply(f"看不懂：{' '.join(bad)}。{EXPORT_USAGE}")
    names = xls.markets_tag(sorted(coins)).replace(" ", "")   # three markets named at most, then 等N个市场 (12-17 review)
    label = "_".join(x for x in (names, label or ("全部" if day_type == "all" else ""), DAY_NAMES.get(day_type, "")) if x)
    read = read or engine.review_reader()
    if coins:
        whole = read
        read = lambda lo=float("-inf"), hi=float("inf"), newest=False: (q for q in whole(lo, hi, newest) if q["coin"] in coins)  # noqa: E731
    lo, hi = span or (float("-inf"), float("inf"))
    if not csv_files:
        name, data, t = xls.from_engine(engine, span, label or "全部", read, sorted(coins) or None, day_type=day_type)
        return Reply(f"📤 {label or '全部'}的复盘数据：{t['filled']} 场有成交，成交额 ${t['volume']:.2f}，已结算盈亏 {t['pnl']:+.2f} 美元。"
                     "Excel 文件马上发过来，第一张「总览」写着每张表看什么。", files=[(name, data)])
    stamp = time.strftime("%Y%m%d-%H%M", time.gmtime(now + 8 * 3600))
    with journal.quiet_gc():
        review = journal.journal(read(lo, hi), now, engine.current_cancel(sorted(coins)), span, day_type=day_type,
                                 cancel_times=engine.cancel_times(),
                                 cancel_refused=journal.cancel_check(engine.s, sorted(coins)),   # as the page's replay
                                 punctual_every=True)   # 撤单准时: every window cancelled at its time (12-17)
        tag = f"{names}_{stamp}" if names else stamp
        files = [(f"市场盈亏_{tag}.csv", journal.markets_csv(review)), (f"每日汇总_{tag}.csv", journal.daily_csv(review)),
                 (f"成交明细_{tag}.csv", journal.detail_csv(q for q in read(lo, hi, True) if journal.day_ok(q["start"], day_type))),
                 (f"全部报价_{tag}.csv", journal.quotes_csv(q for q in read(lo, hi, True) if journal.day_ok(q["start"], day_type))),
                 (f"撤单时间复盘_{tag}.csv", journal.cancel_csv(review["cancel"])),
                 (f"撤单准时_{tag}.csv", journal.punctual_csv(review["cancel"]))]
    t = review["totals"]["range"]   # the records read, narrowed to the days asked
    quoted = t["quoted"] + t["upcoming"]
    return Reply(f"📤 导出{label or '全部'}的记录：{quoted} 条报价，{t['filled']} 场有成交，成交额 ${t['volume']:.2f}，"
                 f"已结算盈亏 {t['pnl']:+.2f} 美元。{len(files)} 个 CSV 文件马上发过来"
                 "（Excel 可以直接打开；成交时刻一栏是「开场前几秒:份数」）。", files=[(name, text.encode("utf-8")) for name, text in files])


def export_raw(engine: Engine, args: list[str], read: Any = None) -> Reply:
    """/export 账本 [time]: the ledger's records as stored, every field (order ids, fill times, notes), for an audit."""
    now = engine.now()
    try:
        span, label, rest = journal.span_args(args, now, engine.update_points())
    except ValueError as error:
        return Reply(f"{error}。{EXPORT_USAGE}")
    coins, bad = market_words(engine, rest)   # /export 账本 eth: that market's records alone
    if bad:
        return Reply(f"看不懂：{' '.join(bad)}。{EXPORT_USAGE}")
    read = read or engine.review_reader()
    if coins:
        whole = read
        read = lambda lo=float("-inf"), hi=float("inf"), newest=False: (q for q in whole(lo, hi, newest) if q["coin"] in coins)  # noqa: E731
        label = "_".join(x for x in ("".join(mk.name_of(c).replace(" ", "") for c in sorted(coins)), label or "全部") if x)
    notes = {"settings": config.current_values(engine.s), "settings_log": list(engine.settings_log),
             "trading_versions": list(getattr(engine, "version_log", [])), "refusals": list(engine.refusal_log),
             "balance_log": list(getattr(engine, "balance_log", []))}
    files, n, cut = xls.raw_ledger(read, span, label or "全部", now, notes)
    parts = len(files) - 1
    return Reply(f"📤 {label or '全部'}的账本原始记录：{n} 条记录" + (f"，分 {parts} 个文件" if parts > 1 else "") + "，文件马上发过来。\n"
                 "· .jsonl.gz：解压后一行一条记录（一个币一个 5 分钟的一档、一次报价），和数据库里存的一模一样：订单号（就是订单哈希）、"
                 "每一笔成交的时刻和份数、怎么结束的、结果、盈亏、领取状态、备注；时间都是 Unix 秒。\n"
                 "· 账本附加 .json：现在的参数、每次改参数、交易逻辑的每次更新、拒单记录、每天 0 点记的余额（balance_log）。\n"
                 "里面没有私钥和 API Key，也没有钱包地址；但领取记录里有链上交易哈希，在 Polygonscan 上凭哈希能查到钱包地址，"
                 "发给别人前请注意。要和交易所对账，再发 /export 成交 拿交易所那边的成交记录，按订单号对上。"
                 + (f"\n⚠️ 记录太多，只发了最早的 {n} 条（每个文件最多 40 MB）：后面的用更短的时间再导，比如 /export 账本 7" if cut else ""),
                 files=files)


async def deposits(engine: Engine, args: list[str]) -> Reply:
    """/deposits [time]: the account's deposits and withdrawals as Polymarket's activity lists them (the wallet's
    DEPOSIT and WITHDRAWAL rows), the totals and the latest ones; all of them for no time."""
    if not getattr(engine.x, "live", False) or not hasattr(engine.x, "account_transfers"):
        return Reply("模拟盘没有真实账户，查不到充值记录（实盘时按钱包地址查 Polymarket 的账户动态）")
    now = engine.now()
    try:
        span, label, rest = journal.span_args(args, now, engine.update_points())
    except ValueError as error:
        return Reply(f"{error}。{DEPOSITS_USAGE}")
    if rest:
        return Reply(f"看不懂：{' '.join(rest)}。{DEPOSITS_USAGE}")
    lo, hi = span or (float("-inf"), float("inf"))
    try:
        rows = await engine.x.account_transfers(lo if lo != float("-inf") else None, hi if hi != float("inf") else None)
    except Exception as error:
        return Reply(f"读充值记录失败：{clip(error, 200)}，稍后再试")
    label = label or "全部"
    if not rows:
        return Reply(f"💰 {label}没有充值或提现记录。\n{TRANSFERS_NOTE}")
    money = {kind: [D(r["amount"]) for r in rows if r["type"] == kind] for kind in ("DEPOSIT", "WITHDRAWAL")}
    paid_in, paid_out = sum(money["DEPOSIT"], D(0)), sum(money["WITHDRAWAL"], D(0))
    net = paid_in - paid_out
    lines = [f"💰 {label}的充值和提现：充值 {len(money['DEPOSIT'])} 笔 ${paid_in:,.2f}，提现 {len(money['WITHDRAWAL'])} 笔 "
             f"${paid_out:,.2f}，净转入 {'-' if net < 0 else '+'}${abs(net):,.2f}",
             f"最近 {min(len(rows), TRANSFERS_SHOWN)} 笔（北京时间）："]
    for r in reversed(rows[-TRANSFERS_SHOWN:]):
        deposit = r["type"] == "DEPOSIT"
        tx = str(r.get("tx") or "")
        lines.append(f"  {mk.hm(r['at'])}  {'充值 +' if deposit else '提现 -'}${D(r['amount']):,.2f}")
        if tx:
            lines.append(f"    {tx}")   # in full, on its own line: to copy for Polygonscan or support
    if len(rows) > TRANSFERS_SHOWN:
        lines.append(f"（只列了最近 {TRANSFERS_SHOWN} 笔，上面的合计按这段时间全部 {len(rows)} 笔算；要看更早的，加上时间，比如 /deposits 30）")
    lines.append(TRANSFERS_NOTE)
    return Reply("\n".join(lines))


async def export_trades(engine: Engine, args: list[str]) -> Reply:
    """/export 成交 [time]: this account's trades as the exchange lists them (every status, FAILED too), for an audit."""
    if not getattr(engine.x, "live", False) or not hasattr(engine.x, "account_trades"):
        return Reply("模拟盘没有交易所的成交记录（模拟的成交都在账本里：/export 账本）")
    now = engine.now()
    try:
        span, label, rest = journal.span_args(args, now, engine.update_points())
    except ValueError as error:
        return Reply(f"{error}。{EXPORT_USAGE}")
    if rest:
        return Reply(f"看不懂：{' '.join(rest)}。{EXPORT_USAGE}")
    lo, hi = span or (float("-inf"), float("inf"))
    # the windows starting in the span were quoted up to the placement horizon before (the longest a market has):
    # their fills from then on
    horizon = max(s.ahead_s for s in (engine.s, *engine.s.per_market.values()))
    after = lo - horizon - 600 if lo != float("-inf") else None
    before = hi if hi != float("inf") else None
    try:
        rows = await engine.x.account_trades(after, before)
    except Exception as error:
        return Reply(f"读交易所的成交记录失败：{clip(error, 200)}，稍后再试")
    # the file made in a thread, as the other exports are (audit f5e3843: on the event loop, 50 000 trades held it 5 s,
    # and every cancel due meanwhile)
    async with engine.heavy:
        parts, n, cut = await asyncio.to_thread(xls.jsonl_gz, rows)
    files = xls.named(parts, xls.file_name(label or "全部", now, "交易所成交", "jsonl.gz"))
    statuses = collections.Counter(str(r.get("status") or "?") for r in rows)
    return Reply(f"📤 {label or '全部'}的交易所成交记录：{n} 笔" + (f"（{'、'.join(f'{k} {v}' for k, v in statuses.most_common())}）" if rows else "")
                 + "，文件马上发过来。\n· 解压后一行一笔成交，是交易所接口原样给的：成交号、状态（CONFIRMED 已上链；FAILED 链上失败，没拿到份额）、"
                 "成交时间、价格、份数、手续费率、链上交易哈希；maker_orders 里的 order_id 就是账本里的订单号。\n"
                 "· 按成交时间：包含这段时间开场的场次提前挂单时的成交。账户标识（API Key 编号、钱包地址，别人的也一样）都去掉了；"
                 "但链上交易哈希还在，在 Polygonscan 上凭哈希能查到钱包地址，发给别人前请注意。"
                 + (f"\n⚠️ 成交太多，只发了 {n} 笔：用更短的时间再导" if cut else ""), files=files)


def commander(settings: config.Settings, engine: Engine, pub: PublicApi, console: Console | None = None,
              web: WebServer | None = None):
    """The Telegram commands and buttons: one reply each (the pause asks first). `web`: the console's server, whose
    door's log is 🔐 登录记录's (None: no console running)."""
    async def handle(cmd: str, args: list[str]) -> Reply | str:
        if cmd in ("/status", "/preopen"):
            return engine.status_text()
        if cmd in ("/start", "/help", "/menu"):
            return Reply(HELP)
        if cmd == "/check":   # with the console's door (12-16), before the last ten minutes' problems
            head, mark, tail = engine.check_text().partition("\n【最近 10 分钟的问题】")
            door = door_text(settings.web_port, settings.web_key)
            if door and web is not None:   # who came to it lately (12-16), the details under 🔐 登录记录
                door += "\n" + web.door.brief(time.time())
            return head + (f"\n{door}" if door else "") + mark + tail
        if cmd == "/review":  # the work in a thread through a reader: the trading loops never wait for a review
            async with engine.heavy:   # two reports at once at most, the page's and these (Engine.heavy)
                return await asyncio.to_thread(review, engine, args, engine.review_reader())
        if cmd == "/rejects":
            try:
                hours = float(args[0]) if args else 24.0
            except ValueError:
                return "用法：/rejects（最近 24 小时）、/rejects 1（最近 1 小时）"
            hours = max(0.1, min(hours, 24 * 7))
            rate = engine.x.rate_status() if hasattr(engine.x, "rate_status") else None
            text = refusals.text(engine.refusal_log, engine.now(), hours, rate)
            if refusals.recent(engine.refusal_log, engine.now(), hours):
                return Reply(text, {"inline_keyboard": [[{"text": "🔬 现场检测", "callback_data": "chk_rejects"}]]})
            return text
        if cmd == "/chk_rejects":
            return await refusals.live_check(engine)
        if cmd.startswith("/set_cancel_"):
            raw, _, market = cmd.removeprefix("/set_cancel_").partition("_")   # set_cancel_120, set_cancel_120_btc:15m
            try:
                seconds = int(raw)
            except ValueError:
                return "看不懂这个撤单时间"
            return await set_cancel(engine, console, seconds, market)
        if cmd in ("/days", "/daily"):   # each day's P&L
            async with engine.heavy:
                return await asyncio.to_thread(days, engine, args, engine.review_reader())
        if cmd.startswith("/day_"):   # a time button under 📅 每日盈亏, or the one under 📈 复盘 with the review's scope
            words = [RANGE_WORDS.get(k, k) for k in cmd[5:].split(".") if k]
            async with engine.heavy:
                return await asyncio.to_thread(days, engine, words, engine.review_reader())
        if cmd in ("/deposits", "/deposit", "/exp_transfers"):   # the account's deposits and withdrawals
            return await deposits(engine, args if cmd != "/exp_transfers" else [])
        if (cmd == "/export" and args and args[0].strip().lower() in TRADE_WORDS) or cmd == "/exp_trades":
            return await export_trades(engine, args[1:] if cmd == "/export" else [])   # the exchange read on the event loop
        if cmd == "/export":
            if not args:
                return export(engine, args)   # the time buttons
            async with engine.heavy:
                return await asyncio.to_thread(export, engine, args, engine.review_reader())
        if cmd.startswith(("/exp_", "/rev_")):  # a time button under 📤 导出 or 📈 复盘
            key = cmd[5:]
            words = [RANGE_WORDS.get(key, key)]
            async with engine.heavy:
                return await asyncio.to_thread(export if cmd.startswith("/exp_") else review, engine, words, engine.review_reader())
        if cmd == "/probe":
            try:
                hours = float(args[0]) if args else 1.0
            except ValueError:
                hours = 1.0
            return await probe(engine.s, pub, hours=max(0.1, min(hours, 24.0)))   # the settings in force (the page's too)
        if cmd == "/logins":   # who came to the console's door: the notices went by among the others (12-16)
            if web is not None:
                return web.door.text(time.time())
            if settings.web_port:
                return f"网页控制台这次没能启动（端口 {settings.web_port}），没有登录记录：看一下部署日志"
            return "网页控制台没开，没有登录记录。\n" + WEB_HOWTO
        if cmd == "/web":
            if settings.web_url.startswith("https://") and settings.web_port:
                return Reply("点下面的按钮在 Telegram 里打开控制台（也可以用左下角的菜单按钮）。"
                             f"\n浏览器打开：{settings.web_url}（输入 WEB_KEY 登录）", web_markup(settings.web_url))
            return WEB_HOWTO
        if cmd == "/pause":
            c = engine.counts()
            return Reply(f"确定暂停吗？会撤掉本程序挂着的 {c['resting']} 张单（{c['windows']} 场），之后不再新挂，直到恢复。",
                         confirm_markup(CONFIRM_PAUSE, "确认暂停并撤单"))
        if cmd == "/" + CONFIRM_PAUSE:
            n = engine.pause("Telegram 上点了 ⏸ 暂停")
            return f"⏸ 已暂停：{n} 场在撤单，不再新挂（▶️ 恢复 / /resume）"
        if cmd == "/resume":   # asked first, like the pause: one tap on the keyboard does not start quoting
            c = engine.counts()
            return Reply(f"确定恢复挂单吗？{engine.s.mode()}，{len(engine.s.coins)} 个市场按现在的设置重新开始挂"
                         + (f"（现在挂着 {c['resting']} 张）" if c["resting"] else "") + f"。{CONFIRM_TTL_S} 秒内有效。",
                         confirm_markup(CONFIRM_RESUME + engine.pause_mark(), "确认恢复挂单"))
        if cmd.startswith("/" + CONFIRM_RESUME):   # the button names the pause it was offered under; /resume! typed, none
            mark = cmd[len("/" + CONFIRM_RESUME):] or (args[0] if args else "")   # typed with a space: the same mark
            async with engine.ops:   # after a 🛑 in progress, never in its middle
                if not engine.paused:   # nothing to lift (audit 96203d7: the resume ran all the same, and every window
                    return "现在没暂停，不用恢复"   # waiting out a refusal or a timeout was queued again at once)
                if engine.stopping:     # a switch to paper or the exit under way: its pause stays
                    return f"没恢复：正在{engine.stopping}"
                if mark and mark != engine.pause_mark():   # paused again since it was offered (audit 12-08)
                    return (f"没恢复：这个确认之后又暂停过（{engine.pause_text()}）。要恢复请重新发 /resume")
                engine.resume()
            note = await console.keep_mode() if console is not None else ""
            return "▶️ 已恢复挂单" + note
        return Reply(HELP)
    return handle


HOLD_WHY = "网页保存的设置文件坏了"
HELD_LIVE_WHY = "实盘账本里还有挂单"


def hold_elsewhere(settings: config.Settings, note: dict[str, Any]) -> bool:
    """The start's pause kept in the other mode's ledger too, made for it when it has none yet: a start in that mode
    (the page's LIVE restored first, a mode the next deploy brings) starts paused as well (audit 12-08: the hold was in
    the paper ledger, and the live process the page's LIVE switch restarted traded at once, without the limits not yet
    set again; audit 12-09: a live ledger not made yet, a paper bot's first switch to live, was passed over). A ledger
    that cannot be written is said; False then (audit 96203d7: the damaged settings file was set aside all the same,
    and a start in the other mode traded without the pause)."""
    written = True
    for path in {settings.db_path, replace(settings, live=False).ledger_path}:   # the live mode's, the paper mode's
        if path == settings.ledger_path or path == ":memory:":
            continue
        try:
            other = Ledger(path)   # one not there yet holds the pause alone: bound to an account at its first start
            try:
                other.put("paused", "1")
                other.put("pause_note", json.dumps(note, ensure_ascii=False))
            finally:
                other.close()
        except (sqlite3.Error, OSError, ValueError) as error:
            LOG.warning("另一个模式的账本 %s 没能记下暂停：%s", Path(path).name, error)
            written = False
    return written


def live_orders_left(db_path: str, now: float) -> tuple[int, str]:
    """Orders the live ledger says may still rest (before their signed expiry), with the sends judged refused that are
    cancelled by hash until their window starts: how many, and why it could not be read ("" when it was). Read only;
    a ledger not there is none."""
    path = Path(db_path)
    if db_path == ":memory:" or not path.is_file():
        return 0, ""
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error:
        conn = None
    try:
        if conn is None:
            conn = sqlite3.connect(str(path))   # it is there: nothing is made by opening it
        n = 0
        for (data,) in conn.execute("SELECT data FROM quotes WHERE phase != 'settled'"):
            q = json.loads(data)
            if now < float(q.get("expiration") or 0) + EXPIRED_MARGIN_S:
                n += sum(1 for o in (q.get("orders") or {}).values() if o.get("state") in MAY_REST)
        row = conn.execute("SELECT v FROM kv WHERE k = 'ghosts'").fetchone()
        ghosts = json.loads(row[0]) if row and row[0] else {}
        if isinstance(ghosts, dict):
            n += sum(1 for g in ghosts.values() if isinstance(g, dict) and not g.get("answered")
                     and now < float(g.get("start") or 0))
        return n, ""
    except (sqlite3.Error, ValueError, TypeError, AttributeError) as error:
        return 0, str(error) or type(error).__name__
    finally:
        if conn is not None:
            conn.close()


async def run(settings: config.Settings, env: dict[str, str] | None = None, overrides: dict[str, str] | None = None,
              dropped: list[str] | None = None, hold: str = "", aside: Path | None = None, why: str = HOLD_WHY) -> bool:
    """Run until stopped. True when the console asked for a restart (a LIVE switch). `hold`: why the bot starts paused
    (the page's saved settings could not be read or used, the live ledger's orders when the start is not live), kept
    in both modes' ledgers; `aside`: the unreadable settings file, set aside once the pause is on record (audit 12-08:
    set aside first, a start that ended before the pause lost it, and the next one traded on the environment's values)."""
    env = dict(os.environ) if env is None else env
    ledger = Ledger(settings.ledger_path)
    pub = PublicApi()
    exchange = LiveExchange(settings) if settings.live else PaperExchange(settings.paper_balance)
    tg = (Telegram(settings.telegram_token, settings.telegram_chat, web_url=settings.web_url if settings.web_port else "",
                   admins=settings.telegram_admins)
          if settings.telegram_token and settings.telegram_chat else None)
    engine = Engine(settings, exchange, pub, ledger, notify=tg.send if tg else None)
    # the console and Telegram take commands before engine.run() has checked whose account the key is: till then the
    # engine is blocked (a pause is kept, nothing is closed or cancelled; audit f5e3843: a 🛑 in those seconds cancelled
    # every order of the key's account, another's, and withdrew the ledger's records, their cancels sent under that key)
    engine.blocked = STARTING
    # Polymarket's public feed of new markets: a market's first order goes the moment it is announced, not a fixed wait
    # after the opening was seen (PREOPEN_OPEN_PUSH; read at each use: the page switches it without a restart)
    engine.feed = MarketFeed(engine.on_new_market, clock=engine.now, enabled=lambda: engine.s.open_push)
    for note in settings.notes:
        LOG.warning(note)
    for note in dropped or []:   # on the page's 最近的问题 too; the hold below says them
        engine.problem(note)
    if hold:
        # not closed here: the records are closed by the cancel pass, once the account is known to be the ledger's
        # (audit 96203d7: closed before the check, another account's key marked them all 暂停)
        engine.pause(why, hold, close=False)
        # the other mode's ledger paused too, unless the hold is only about this start's live orders (audit 96203d7:
        # the paper ledger was paused for them, and the paper bot started paused for good later)
        elsewhere = hold_elsewhere(settings, engine.pause_note) if why != HELD_LIVE_WHY or aside is not None or dropped \
            else True
        if aside is not None and "paused" not in engine.unsaved_kv and elsewhere:   # the pause written: the file may go
            hold += config.set_aside(aside)
        engine.notify(f"⚠️ {hold}。已暂停新挂（不按不确定的设置下单）：到网页上核对市场、价格、风控，再点「恢复挂单」或发 /resume")
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, engine.stop.set)
        except (NotImplementedError, RuntimeError):  # pragma: no cover - Windows
            pass
    console = Console(engine, env, config.control_path(settings.db_path), overrides or {},
                      notify=(lambda text: tg.send(text)) if tg else None,
                      send_file=tg.send_file if tg else None)
    web = None
    if settings.web_port:
        secret = web_secret(settings.db_path, ledger,   # the other mode's ledger cleaned of the old copy too
                            others=(settings.db_path, replace(settings, live=False).ledger_path))
        web = WebServer(settings.web_port, console, web_key=settings.web_key, bot_token=settings.telegram_token,
                        admin_id=settings.telegram_admins, session_secret=secret,
                        alert=(lambda text: tg.send(text)) if tg else None,   # wrong keys told (audit 12-08)
                        door=DoorLog(door_log_path(settings.db_path) if settings.db_path != ":memory:" else None),
                        revoked=Revoked(web_revoked_path(settings.db_path) if settings.db_path != ":memory:" else None))
        try:
            await web.start()
        except OSError as error:
            LOG.warning("网页控制台没能启动（端口 %d）：%s", settings.web_port, error)
            web = None
        if web and (why := weak_key(settings.web_key)):   # a key a guesser tries early: said at each start
            text = (f"⚠️ 网页控制台的 WEB_KEY 容易被猜中（{why}）。到 Railway 的 Variables 里换成 32 位以上的随机串；"
                    "换了之后浏览器要重新登录")
            LOG.warning(text)
            if tg:
                tg.send(text)
    side_tasks = []
    if tg:
        side_tasks.append(asyncio.create_task(tg.run(commander(settings, engine, pub, console, web)), name="telegram"))
    LOG.info("启动：%s，币种 %s，每边 %s，数据库 %s%s", settings.mode(), ",".join(settings.coins), settings.levels_text(),
             settings.ledger_path, f"，网页 {settings.web_url or '端口 ' + str(settings.web_port)}" if web else "")
    if settings.live:
        allowed, line = await region.check()
        (LOG.info if allowed else LOG.warning)(line)
        if tg and allowed is not True:
            tg.send(line)
    try:
        await engine.run()
    except Exception as error:   # logged once, by main(); the notice's words blotted out like every message's
        if tg:
            tg.send(f"❌ 预挂机器人异常退出：{error}")
        raise
    finally:
        if web:
            web.tell_held()   # wrong keys not told yet: now, a restart would drop them
        if tg:
            await asyncio.sleep(2.0)  # let the last messages out before the sender stops
        for t in side_tasks:
            t.cancel()
        await asyncio.gather(*side_tasks, return_exceptions=True)
        if web:
            await web.close()
        if tg:
            await tg.close()
        await exchange.close()
        await pub.close()
        ledger.close()
    return engine.restart


def offline_status(settings: config.Settings) -> str:
    if settings.ledger_path != ":memory:" and not Path(settings.ledger_path).is_file():   # not made by looking
        return f"数据库 {settings.ledger_path} 还没有（这个模式还没运行过）"
    ledger = Ledger(settings.ledger_path)
    try:
        phases: dict[str, int] = {}
        pnl = 0.0
        for q in ledger.rows.values():
            phases[q["phase"]] = phases.get(q["phase"], 0) + 1
            pnl += 0.0 if q.get("foreign") else float(q.get("pnl") or 0)
        archived = sum((0.0 if q.get("foreign") else float(q.get("pnl") or 0) for q in ledger.archived_between(float("-inf"), float("inf"))), 0.0)
        return (f"数据库 {settings.ledger_path}：{len(ledger.rows)} 条记录 {phases}，已归档 {ledger.archive_count()} 条；"
                f"已结算盈亏合计 {pnl + archived:+.2f} 美元（近两天 {pnl:+.2f}，归档的 {archived:+.2f}；改绑前旧账户的不算）；"
                f"暂停={ledger.get('paused') == '1'}")
    finally:
        ledger.close()


def main(argv: list[str]) -> int:
    os.umask(0o077)   # the ledgers, their journals, the saved settings and the web secret: this user's alone (audit
    config.load_dotenv()   # 12-08: `status` made a ledger under the shell's umask, readable by all, kept so after)
    env = dict(os.environ)
    cmd = argv[0] if argv else "run"
    try:
        base = config.from_env(env)  # the environment alone must hold
    except config.ConfigError as error:
        print(f"设置有误：{error}", file=sys.stderr)
        return 2
    # keys are the environment's alone (the page sets none), and so are the proxies' passwords
    setup_logging(base.log_level, secrets_of(base) + proxy_secrets(env))
    tighten(base)
    lock = None
    if cmd == "run":
        try:
            lock = acquire_lock(base.db_path)   # before the saved settings are read: one process reads and keeps them
        except InstanceLocked as error:
            LOG.error("%s", error)
            time.sleep(30)  # the platform starts it again: not in a tight loop
            return 3
    try:
        code = start(cmd, argv, env, base)
    except Exception:   # logged once, its words blotted out (the interpreter's own print would not blot them)
        LOG.exception("预挂机器人异常退出")
        return 1
    finally:
        if lock is not None:
            lock.close()
    if code == RESTART:
        LOG.info("按网页的设置重启")
        sys.stdout.flush()
        os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])
        return 0   # not reached: the process is replaced
    return code


RESTART = -1   # start(): the console asked for a restart (a LIVE switch)


def start(cmd: str, argv: list[str], env: dict[str, str], base: config.Settings) -> int:
    path = config.control_path(base.db_path)
    try:
        saved, unreadable = config.load_overrides(path), ""
    except config.OverridesUnreadable as error:
        saved, unreadable = {}, str(error)
    try:
        settings, kept, dropped = config.effective(env, saved)
    except config.ConfigError:
        raise   # the environment's own values: said as they are
    except Exception as error:   # saved values that break the reading itself: like a file not read, held and set aside
        if not saved:            # (audit 12-09: one nested too deep ended every start, the file left as it was)
            raise
        saved, unreadable = {}, f"网页保存的设置读不出来（{type(error).__name__}）"
        settings, kept, dropped = config.effective(env, saved)
    if unreadable:
        LOG.error("%s", unreadable)
    if cmd == "probe":
        try:
            hours = float(argv[1]) if len(argv) > 1 else 1.0
            if not 0.1 <= hours <= 24:
                raise ValueError(hours)
        except ValueError:
            print("用法：python main.py probe [小时数，0.1～24，默认 1]")
            return 2

        async def go() -> str:
            pub = PublicApi()
            try:
                return await probe(settings, pub, hours=hours)
            finally:
                await pub.close()
        print(asyncio.run(go()))
        return 0
    if cmd == "status":
        print(offline_status(settings))
        return 0
    if cmd != "run":
        print(__doc__)
        return 2
    holds, why = [], HOLD_WHY
    if unreadable:  # started on the environment's values, paused: the page's markets, prices and limits are not known
        holds.append(unreadable + "，已按环境变量启动")
    if dropped:     # a saved value that cannot be used now: started paused, the file left as it is (the page's next
        # save writes it). Audit 12-08: dropped and the file rewritten at once, trading on without it (a limit, LIVE)
        why = why if unreadable else "网页保存的设置有用不了的"
        holds.append(f"网页保存的设置有 {len(dropped)} 项现在用不了：" + "；".join(dropped))
    if not settings.live:   # the live ledger's orders are not left unwatched by a start in paper mode (audit 12-08: a
        left, error = live_orders_left(settings.db_path, time.time())   # damaged file brought a live bot back as paper)
        if left:
            try:
                live = config.from_env({**env, **kept, "LIVE": "on"})
            except config.ConfigError:
                live = None
            why = HELD_LIVE_WHY
            if live is not None:   # this start live, paused: they are cancelled. The mode saved is changed only by a
                settings = live    # resume (Console.keep_mode) or the page's LIVE
                holds.append(f"这次启动的设置是模拟盘，但实盘账本里还有 {left} 张真实挂单可能挂着：先按实盘启动并暂停，把它们撤掉。"
                             "要继续实盘：核对设置后恢复挂单（会把网页设置存为 LIVE=on）；要模拟盘：撤完后在网页上把 LIVE 改成 off")
            else:
                holds.append(f"⛔ 实盘账本里还有 {left} 张真实挂单可能挂着，但没有私钥撤不了（这次按模拟盘启动）：请马上到 Polymarket "
                             "网页上撤掉，或者把 POLY_PRIVATE_KEY 填回 Railway Variables 重新部署")
        elif error:
            holds.append(f"实盘账本读不了（{error}）：真实挂单的情况不明，请到 Polymarket 核对")
    restart = asyncio.run(run(settings, env, kept, dropped, hold="；".join(holds), aside=path if unreadable else None,
                              why=why))
    return RESTART if restart else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

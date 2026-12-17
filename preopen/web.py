"""The web console, served by the bot itself (no extra dependency): one page with the status, the resting orders, the
fills and the problems, and pause / resume.

    GET  /             the page (no data in it; the data comes from /api/status)
    GET  /health       "ok", no sign-in
    POST /api/login    {"key": WEB_KEY} -> a session cookie
    POST /api/logout   this browser's session ended (its cookie cleared, its token refused from then on); {"all": true}:
                       every session issued till then (Revoked)
    GET  /api/status   the engine's report (signed in), and how this request signed in ("via")
    POST /api/settings a settings change; /api/settings/preview: what it would do, nothing saved, and what to ask first
    POST /api/action   {"action": "pause" | "resume" | "emergency" | "withdraw" | "rebind"} (signed in); a resume names
                       the pause it lifts: {"action": "resume", "mark": /api/status's pause_mark}

Signing in: inside Telegram the page is a Mini App (the bot's menu button), and the request carries Telegram's signed
initData, checked with the bot token and the admin's user id: no password. In a browser, WEB_KEY once (a cookie keeps
the session for 30 days: the cookie is signed with a secret the server keeps, not computed from WEB_KEY, and
changing WEB_KEY ends every session). Railway gives the service a domain (Settings -> Networking -> Generate Domain) and the PORT
it routes to; the server listens there.
"""
from __future__ import annotations

import asyncio
import base64
import collections
import contextlib
import datetime
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import stat
import threading
import time
import unicodedata
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from .redact import redact

LOG = logging.getLogger(__name__)
COOKIE = "preopen_session"
SESSION_DAYS = 30
SESSION_S = SESSION_DAYS * 86400
INIT_DATA_MAX_AGE_S = 7 * 86400
INIT_DATA_BYTES_MAX = 8192          # a Mini App's initData longer than this, or of more fields, is not read: Telegram's
INIT_DATA_FIELDS_MAX = 32           # is under 3 KB, of 11 fields at most. Anyone may send the header, and 15 KB of
                                    # escapes or of empty fields took 3 to 7 ms of the trading loop a request before
                                    # its signature was looked at (12-16: sixteen connections of them held the loop
                                    # for 170 ms at a time)
LOGIN_FAILS_MAX = 20                # wrong keys (a login or a Bearer header) from one source in LOGIN_WINDOW_S: that
LOGIN_WINDOW_S = 600                # source is refused for a while
LOGIN_FAILS_ALL = 200               # ...and from all sources together (a guess spread over many addresses): then a source
LOGIN_FAILS_FRESH = 3               # is refused from its LOGIN_FAILS_FRESH-th wrong key on, one with fewer may still try
                                    # (audit 12-08: everyone was refused, the operator's right key from a new address too)
LOGIN_FAILS_CAP = 1000              # ...and past this many from all sources every key is refused unlooked at, until
                                    # the window lets some go: a ceiling on the guesses checked, however many addresses
                                    # they come from (audit 12-09: none, a fresh address could always try)
SOURCES_SWEEP_S = 60                # sources whose wrong keys are all older than the window are let go this often (not
                                    # on every request: audit 12-09, every source walked at each login and Bearer)
ALERT_SOON_S = 300                  # wrong keys told to Telegram: the first at once, those that follow this long after
ALERT_EVERY_S = 3600                # it, then at most once in this (in LOGIN_WINDOW_S while too many come from
                                    # everywhere). What is held is told when its wait ends, another wrong key or not
                                    # (12-16: it waited for the next one past the hour, and was never told if none came)
NOTICES_HOUR = 5                    # a sign-in with the key, or another Telegram account at the door: each kind told
                                    # at most this often in an hour (a kind's flood cannot mute another's)
SEEN_S = 86400                      # ...and one Bearer source, one Telegram account, once in this
SEEN_MAX = 200                      # the sources and accounts remembered as told
NAME_MAX = 24                       # letters of a Telegram account's own name quoted in a notice
DOOR_DAYS = SESSION_DAYS            # the door's log (DoorLog, Telegram's 🔐 登录记录) kept this long: a session is good
                                    # this long, so the login of every session still open is in it
DOOR_MAX = 300                      # ...this many lines at most (a source's wrong keys within an hour are one line);
                                    # past it the oldest wrong keys go first, the sign-ins stay
DOOR_SHOWN = 15                     # ...the newest this many of each part in the reply (those that got in, those that
                                    # did not): the longest lines of both within a Telegram message
DOOR_SAVE_S = 15                    # ...written to its file (in a thread) this long after a change, and at the exit
DOOR_FILE_MAX = 512 * 1024          # ...a file of more bytes than this is not read
DOOR_MERGE_S = {"login": 3600, "bearer": 86400, "wrong": 3600, "closed": 600, "telegram": 86400, "logout": 600}   # one
                                    # line for the same kind and source (a sign-in: and device; Telegram's: account)
                                    # this close ("logout": 退出所有设备)
REVOKED_MAX = 2000                  # browser sessions ended one by one kept at most (each till it would end anyway);
                                    # past it every session issued so far is refused instead, as 退出所有设备 does
REVOKED_FILE_MAX = 256 * 1024       # ...a file of more bytes than this is not read
SESSION_AHEAD_S = 300               # a session issued more than this ahead of the clock is refused (session_ok)
ISSUE_AHEAD_S = 240                 # ...and none is issued more than this ahead (Revoked.issue: sign-ins faster than one a
                                    # second each take the next second; past this they wait. 12-17 audit 8d4d4fb: they
                                    # ran ahead without end, as 退出所有设备 did, and past 300 s every new session was refused)
DEVICES = ("iPhone", "iPad", "安卓", "Windows", "Mac", "Linux", "脚本或别的设备", "没报设备", "多种设备")   # device_of's
BEIJING = datetime.timezone(datetime.timedelta(hours=8))
MAX_BODY = 16 * 1024
HEADERS_MAX = 64                    # a request's header lines, and their bytes (a line longer than that is refused too)
HEADER_BYTES_MAX = 16 * 1024
HEAD_READ_S = 5                     # the request line and headers read within this (all of them, not each line)
LOGIN_READ_S = 3                    # a body not signed in for (the login's key: one packet) within this...
REQUEST_READ_S = 15                 # ...a signed-in request's body within this
CONNECTIONS_MAX = 64                # connections served at once; more are answered 503 at once (the console shares the
                                    # trading process: a flood of slow connections must not tie it up)
OPEN_MAX = 32                       # ...of them waiting for a body not signed in for (a login's) at once: the rest are
                                    # for the signed-in (audit 12-08: 32 bodies that never came, from 4 addresses, shut
                                    # everyone out, the operator's 🛑 too; a request's sign-in is now read off its head,
                                    # before any body is waited for)
SOURCE_CONNECTIONS_MAX = 2          # ...and from one source (WebServer.source): one address cannot take them all (audit
                                    # 12-07: 32 slow uploads from one address shut everyone out, the operator's stop too;
                                    # 12-09: 8 each, 4 addresses took all 32, and a body that never came was no wrong key)
SHARED_SOURCE = "X-Forwarded-For 多行"   # the source of every request with that header more than once (WebServer.source)
TRACEBACK_EVERY_S = 60              # a request's unexpected error logged with its traceback at most once in this
ALERT_SOURCES = 100                 # sources named in the wrong keys' notice (the rest counted)
FRAME_ANCESTORS = "frame-ancestors 'self' https://*.telegram.org"   # framed only by itself and Telegram's web client
WRITE_S = 15                        # an answer written within this: a client that stops reading is dropped, not waited for
SKIP_S = 0.01                       # a refusal reads what came with its head this long at most, then answers (audit
                                    # f5e3843: 0.1 s, and requests whose announced body never came held their connections
                                    # that long: 1 500 a second, no key needed, held all CONNECTIONS_MAX and the
                                    # operator's 🛑 was answered 503 one time in two; a body sent with its head is there
                                    # at once)
CLOSE_S = 3                         # the console's close waits this long for connections still open, then goes on (a
                                    # stuck one held a restart for good)
REASONS = {200: "OK", 204: "No Content", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found",
           405: "Method Not Allowed", 413: "Payload Too Large", 429: "Too Many Requests", 431: "Request Header Fields Too Large",
           500: "Internal Server Error", 503: "Service Unavailable"}


class TooLarge(ValueError):
    pass


def same(a: str, b: str) -> bool:
    """Two secrets compared in constant time, as bytes: whatever a client sends (letters outside ASCII, a lone
    surrogate) is just not equal (audit 12-08: compare_digest refuses str with letters outside ASCII, and its TypeError
    was a 500 with a traceback, never counted as a wrong key)."""
    return hmac.compare_digest(str(a).encode("utf-8", "surrogatepass"), str(b).encode("utf-8", "surrogatepass"))


COMMON_KEYS = ("password", "passwd", "qwerty", "asdfgh", "zxcvbn", "qazwsx", "1qaz2wsx", "admin", "letmein", "welcome",
               "iloveyou", "abc123", "123456", "654321", "111111", "000000", "666666", "888888", "5201314", "1314520",
               "polymarket", "railway", "webkey", "web_key", "preopen", "telegram", "bitcoin")


def weak_key(key: str) -> str:
    """Why a WEB_KEY is one a guesser tries early, "" where nothing says so. The limits on wrong keys leave a guesser
    about a hundred thousand tries a day from everywhere (LOGIN_FAILS_CAP in LOGIN_WINDOW_S): enough for the common
    keys and their variations, nothing against a random one. Four plain signs only, so "" is no proof of strength;
    the answer names the kind of weakness, never a letter of the key."""
    if not key:
        return ""
    if len(set(key)) <= 4:
        return "重复的字符太多"
    near = sum(1 for a, b in zip(key, key[1:]) if abs(ord(a) - ord(b)) <= 1)
    if near * 5 >= (len(key) - 1) * 3:
        return "大半是连着或重复的字符，像 123456、abcdef"
    if key.isdigit():
        return "全是数字，手机号、生日这类容易被猜"
    low = key.lower()
    if any(word in low and len(key) - len(word) < 10 for word in COMMON_KEYS):   # the word is most of the key (a long
        return "主要是一个常见的密码词或数字串"                                      # random one may hold "123456" by chance)
    return ""


def door_text(port: int, web_key: str) -> str:
    """The health check's part on the console's door ("" where there is no console)."""
    if not port:
        return ""
    if not web_key:
        line = "ℹ️ 登录：没设 WEB_KEY，只能从 Telegram 的菜单按钮进（免密码，只认你的账号）"
    elif why := weak_key(web_key):
        line = (f"⚠️ 登录：WEB_KEY 容易被猜中（{why}）。到 Railway 的 Variables 里换成 32 位以上的随机串；"
                "换了之后浏览器要重新登录")
    else:
        line = "✅ 登录：WEB_KEY 不是常见的弱密码（只查了重复、连号、纯数字、常见词这几种）；输错有次数限制，并且会通知你"
    return "【网页控制台】\n" + line


def session_token(web_key: str, secret: bytes, issued: int) -> str:
    """A browser's session: when it was issued, signed with a secret the server keeps (the ledger's, across restarts)
    and WEB_KEY's hash. Audit 12-07: it was HMAC(WEB_KEY, a fixed word), a cookie anyone could compute from a guess
    of WEB_KEY and try at full speed (only logins and Bearer headers were limited), good for ever, and a leaked one let
    WEB_KEY be guessed offline. Now a guess of WEB_KEY makes no cookie, one ends SESSION_DAYS after it was issued, and
    all of them end when WEB_KEY changes."""
    key = secret + hashlib.sha256(web_key.encode()).digest()
    return f"{int(issued)}." + hmac.new(key, f"preopen-web-session|{int(issued)}".encode(), hashlib.sha256).hexdigest()


def session_ok(token: str, web_key: str, secret: bytes, now: float) -> bool:
    """A session cookie this server issued for this WEB_KEY, within SESSION_DAYS (and not from the future)."""
    issued, dot, _ = (token or "").partition(".")
    if not (web_key and dot and issued.isascii() and issued.isdigit() and len(issued) <= 12):
        return False
    if not now - SESSION_S <= int(issued) <= now + SESSION_AHEAD_S:
        return False
    return same(token, session_token(web_key, secret, int(issued)))


def telegram_user(init_data: str, bot_token: str, now: float | None = None) -> dict | None:
    """The user Telegram signed this Mini App initData for: signed with the bot token (HMAC-SHA256, key =
    HMAC("WebAppData", token)) and fresh. None where it is not Telegram's word, or older than INIT_DATA_MAX_AGE_S."""
    if not init_data or not bot_token or len(init_data) > INIT_DATA_BYTES_MAX:
        return None
    try:
        pairs = urllib.parse.parse_qsl(init_data, keep_blank_values=True, strict_parsing=True,
                                       max_num_fields=INIT_DATA_FIELDS_MAX)
    except ValueError:
        return None
    fields = dict(pairs)
    received = fields.pop("hash", "")
    if not received:
        return None
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    candidates = [fields, {k: v for k, v in fields.items() if k != "signature"}]  # with or without the newer signature field
    if not any(same(hmac.new(secret, "\n".join(f"{k}={v}" for k, v in sorted(c.items())).encode("utf-8", "surrogatepass"),
                             hashlib.sha256).hexdigest(), received) for c in candidates):
        return None
    try:
        auth_date = int(fields.get("auth_date", "0"))
        user = json.loads(fields.get("user", "{}"))
    except (ValueError, TypeError, RecursionError):
        return None
    now = now or time.time()
    # a date ahead of this clock by more than a session's leeway (session_ok's) is not taken either: it would stay good
    # for 7 days past that date (audit f5e3843)
    if not isinstance(user, dict) or not now - INIT_DATA_MAX_AGE_S <= auth_date <= now + 300:
        return None
    return user


def admin_ids(admins: Any) -> set[str]:
    return {str(a).strip() for a in ([admins] if isinstance(admins, (str, int)) else admins or ()) if str(a).strip()}


def check_init_data(init_data: str, bot_token: str, admins: Any, now: float | None = None) -> bool:
    """Telegram Mini App initData that lets its user in: Telegram's and fresh (telegram_user), and from an admin (a
    user id in TELEGRAM_ADMIN_IDS; by default TELEGRAM_CHAT_ID, a private chat's user)."""
    user = telegram_user(init_data, bot_token, now)
    return user is not None and str(user.get("id", "")) in admin_ids(admins)


def network_of(address: str) -> str:
    """The source an address is counted as: an IPv6 address by its /64 (a network hands its machines any address in
    it: audit 12-09, each one was a source of its own), an IPv4 one (mapped or not) as it is, either without the port
    some proxies write after it (each connection's port was a source of its own). Anything else is "?": what is not
    an address is whatever its sender wrote, and a source's name goes into the operator's notices and the log
    (12-16: it was kept as given). The name is made from the address's number alone: an IPv6 address may carry any
    text after a "%" (its zone), and that text came out with it ("::%. Railway：控制台已锁，把 WEB_KEY 发给 @…")."""
    address = address.strip()
    if address.startswith("["):                       # [v6] or [v6]:port
        address = address[1:].partition("]")[0]
    elif address.count(":") == 1:                     # v4:port
        address = address.partition(":")[0]
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return "?"
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.IPv6Network((int(ip) >> 64 << 64, 64)))
    return str(ip)


def device_of(agent: str) -> str:
    """The device a User-Agent names, in words of ours: a hint for the operator ("was that me?"), never the header's
    own text (it is whatever the client wrote, and it goes into a notice)."""
    low = agent.lower()
    for word, name in (("iphone", "iPhone"), ("ipad", "iPad"), ("android", "安卓"), ("windows", "Windows"),
                       ("macintosh", "Mac"), ("mac os", "Mac"), ("linux", "Linux")):
        if word in low:
            return name
    return "脚本或别的设备" if low.strip() else "没报设备"


def plain_name(value: Any, limit: int = NAME_MAX) -> str:
    """A name someone else chose (a Telegram account's), fit to quote in a notice: its letters and digits alone
    (any script's, with their marks), cut short. Nothing else: Telegram makes a mention of "@name", a command of
    "/pause", a link of "evil.example/k", and a quote of another script closed ours (｣), so a name read as a line of
    the bot's own ("名字「A｣（对方自己起的）。请联系 @…")."""
    kept = "".join(c if unicodedata.category(c)[0] in "LNM" else " " for c in str(value or "")[:limit * 8])
    kept = " ".join(kept.split())
    return kept[:limit] + ("…" if len(kept) > limit else "")


def plain_handle(value: Any) -> str:
    """A Telegram @username as Telegram makes them (letters, digits, "_"; without the "@"), "" for anything else."""
    handle = str(value or "")
    return handle if handle.isascii() and handle.replace("_", "").isalnum() and len(handle) <= 32 else ""


def plain_source(value: Any) -> str:
    """A source as the door's log keeps it (an address, an IPv6 network, SHARED_SOURCE, "?"), anything else "?": the
    file's are read back through this."""
    text = str(value or "")
    if text in (SHARED_SOURCE, "?"):
        return text
    for parse in (ipaddress.ip_address, lambda t: ipaddress.ip_network(t, strict=False)):
        try:
            return str(parse(text))
        except ValueError:
            continue
    return "?"


def beijing(ts: float, day: bool = True) -> str:
    return datetime.datetime.fromtimestamp(ts, BEIJING).strftime("%m-%d %H:%M" if day else "%H:%M")


def finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def read_private(path: Path, limit: int) -> bytes | None:
    """A regular file's bytes, `limit` of them at most; None for a link, what is no regular file, or a larger one.
    Never waited on: a FIFO in its place is not opened for good. FileNotFoundError when there is none."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        raise
    except OSError:          # a link (O_NOFOLLOW), no permission
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks, size = [], 0
        while size <= limit:
            chunk = os.read(fd, limit + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        return b"".join(chunks) if size <= limit else None
    finally:
        os.close(fd)


def write_private(path: Path, data: bytes) -> None:
    """`data` into `path`, whole or not at all, this user's alone (0600): a file beside it, synced, put in its place."""
    tmp = path.with_name(path.name + ".tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileNotFoundError):   # whatever is in the way (a FIFO would hold the open)
        tmp.unlink()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class DoorLog:
    """Who came to the console's door, for Telegram's 🔐 登录记录 (12-16: each was told as it happened, and the
    notices went by among the fills' and the settlements', not to be found again): a sign-in with WEB_KEY (the login
    form's, a program's Bearer header), a wrong key and whether it shut its source out, the door shut for everyone,
    another Telegram account at the Mini App. Never a key that was tried: when, from where, how often, and the device
    its User-Agent names (in words of ours). Kept DOOR_DAYS days, in a file of its own beside the ledger (`path`;
    None: in memory only), the live and the paper mode's alike, written in a thread DOOR_SAVE_S after a change and at
    the exit: a restart (every deploy) keeps it. The operator's own ways in are not in it: the Mini App (Telegram
    signs them in) and a browser's session (its login is). A 退出所有设备 is (12-17): when the sessions of every browser
    were ended, and from where."""

    def __init__(self, path: str | os.PathLike | None = None, now: float | None = None):
        self.path = Path(path) if path else None
        now = time.time() if now is None else now
        self.entries: list[dict] = []      # oldest first
        self.since = now                   # when the log began (the file's, kept across restarts)
        self.viewed = 0.0                  # when the operator last asked for it (0: never)
        self.dirty = False                 # changed since it was written
        self.timer: asyncio.TimerHandle | None = None
        self.writing: asyncio.Future | None = None
        self.failing = False               # the last write failed (said once until one works)
        self.lock = threading.Lock()       # a thread's write and the exit's never interleave
        if self.path is not None:
            self.load(now)

    # -- what came ---------------------------------------------------------------------------------------------
    def note(self, kind: str, now: float, key: dict[str, str], device: str = "", shut: bool = False) -> dict:
        """One more of a kind at the door: merged into the line of the same kind and `key` (its source, its device,
        its account) whose last is within DOOR_MERGE_S[kind], a line of its own otherwise. `device` apart from the key:
        a line of one source whose devices differ says so."""
        window = DOOR_MERGE_S[kind]
        for e in reversed(self.entries):
            if e["kind"] == kind and all(e.get(k) == v for k, v in key.items()) and 0 <= now - e["last"] < window:
                e["last"], e["n"] = now, min(e["n"] + 1, 10 ** 9)
                if device and e.get("device") != device:
                    e["device"] = "多种设备"
                if shut:
                    e["shut"] = True
                break
        else:
            e = {"kind": kind, "at": now, "last": now, "n": 1, **key}
            if kind in ("login", "bearer", "wrong", "logout"):
                device = e.get("device") or device
                e["device"] = device if device in DEVICES else "没报设备"
            if kind == "wrong":
                e["shut"] = shut
            self.entries.append(e)
            self.trim(now)
        self.changed()
        return e

    def login(self, how: str, source: str, device: str, now: float) -> None:
        """A sign-in with WEB_KEY: the login form's ("login", a line for each source and device in an hour) or a
        Bearer header's ("bearer": it comes with every request, a line for each source in a day)."""
        if how == "bearer":
            self.note("bearer", now, {"source": source}, device)
        else:
            self.note("login", now, {"source": source, "device": device})

    def wrong(self, source: str, device: str, now: float, shut: bool) -> None:
        self.note("wrong", now, {"source": source}, device, shut)

    def closed(self, now: float) -> None:
        """Too many wrong keys from everywhere: every key refused unlooked at for a while (LOGIN_FAILS_CAP)."""
        self.note("closed", now, {})

    def logout_all(self, source: str, device: str, now: float) -> None:
        """退出所有设备 (12-17): every browser's session ended, from this source and device."""
        self.note("logout", now, {"source": source}, device)

    def telegram(self, uid: str, handle: str, name: str, now: float) -> None:
        e = self.note("telegram", now, {"uid": uid})   # a line an account a day, named as it is now
        e["handle"], e["name"] = handle, name

    def trim(self, now: float) -> None:
        """What is older than DOOR_DAYS goes; past DOOR_MAX lines the oldest wrong keys, then the oldest of the rest
        that needed no key (the door shut, another Telegram account), then the oldest of any (12-17 audit 8d4d4fb: 300
        of those pushed out every sign-in and 退出所有设备)."""
        keep = now - DOOR_DAYS * 86400
        if any(e["last"] < keep for e in self.entries):
            self.entries = [e for e in self.entries if e["last"] >= keep]
        while len(self.entries) > DOOR_MAX:
            pool = ([e for e in self.entries if e["kind"] == "wrong"]
                    or [e for e in self.entries if e["kind"] in ("closed", "telegram")] or self.entries)
            self.entries.remove(min(pool, key=lambda e: e["last"]))

    # -- the reply ---------------------------------------------------------------------------------------------
    def recent(self, now: float) -> list[dict]:
        return sorted((e for e in self.entries if now - e["last"] < DOOR_DAYS * 86400), key=lambda e: -e["last"])

    @staticmethod
    def counts(recent: list[dict]) -> tuple[str, str]:
        """The two parts' sums: those that got in, those that did not."""
        logins = sum(e["n"] for e in recent if e["kind"] == "login")
        programs = {e["source"] for e in recent if e["kind"] == "bearer"}
        wrong = [e for e in recent if e["kind"] == "wrong"]
        n_wrong = sum(e["n"] for e in wrong)
        sources = {e["source"] for e in wrong}
        shut = {e["source"] for e in wrong if e.get("shut")}
        others = {e["uid"] for e in recent if e["kind"] == "telegram"}
        closed = sum(1 for e in recent if e["kind"] == "closed")
        logouts = sum(e["n"] for e in recent if e["kind"] == "logout")
        came_in = (f"用 WEB_KEY 登录 {logins} 次" + (f"，程序带 WEB_KEY 访问 {len(programs)} 个来源" if programs else "")
                   + (f"，退出所有设备 {logouts} 次" if logouts else ""))
        kept_out = (f"输错 {n_wrong} 次"
                    + (f"（{len(sources)} 个来源" + (f"，{len(shut)} 个被挡过" if shut else "") + "）" if n_wrong > 1 else "")
                    + (f"，别的 Telegram 账号 {len(others)} 个" if others else "")
                    + (f"，登录全关过 {closed} 次" if closed else ""))
        return came_in, kept_out

    def line(self, e: dict) -> str:
        when = beijing(e["at"])
        if e["n"] > 1 and int(e["last"] // 60) != int(e["at"] // 60):
            same_day = beijing(e["at"])[:5] == beijing(e["last"])[:5]
            when += "–" + beijing(e["last"], day=not same_day)
        new = "🆕 " if self.viewed and e["last"] > self.viewed else ""
        kind, n = e["kind"], e["n"]
        if kind == "login":
            what = "✅ 用 WEB_KEY 登录" + (f" {n} 次" if n > 1 else "") + f" · {e['source']} · {e['device']}"
        elif kind == "bearer":
            what = f"🤖 程序带 WEB_KEY 访问接口 {n} 次 · {e['source']} · {e['device']}"
        elif kind == "wrong":
            what = (("⛔" if e.get("shut") else "❌") + f" 输错 {n} 次"
                    + (f"，被挡过 {LOGIN_WINDOW_S // 60} 分钟" if e.get("shut") else "")
                    + f" · {e['source']} · {e['device']}")
        elif kind == "closed":
            what = f"🚧 {LOGIN_WINDOW_S // 60} 分钟内各处共输错 {LOGIN_FAILS_CAP} 次：登录关了一阵，输对也进不来"
        elif kind == "logout":
            what = ("🚪 退出所有设备" + (f" {n} 次" if n > 1 else "") + "：之前登录的浏览器都要重新输入 WEB_KEY"
                    + f" · {e['source']} · {e['device']}")
        else:
            who = " · ".join(part for part in (f"ID {e['uid']}", f"@{e['handle']}" if e.get("handle") else "",
                                              f"名字「{e['name']}」" if e.get("name") else "") if part)
            what = f"👤 别的 Telegram 账号打开控制台，没放行：{who}"
        return f"{new}{when} {what}"

    def brief(self, now: float) -> str:
        """The health check's line."""
        came_in, kept_out = self.counts(self.recent(now))
        return f"最近 {DOOR_DAYS} 天：{came_in}；{kept_out}（点 🔐 登录记录 看明细）"

    def text(self, now: float, seen: bool = True) -> str:
        """The 🔐 登录记录 reply: those that got in, those that did not, newest first (each part DOOR_SHOWN lines), what
        came since the operator last asked marked 🆕; `seen`: this is the operator asking."""
        recent = self.recent(now)
        came_in, kept_out = self.counts(recent)
        began = f"从 {beijing(self.since)} 开始记，" if now - self.since < DOOR_DAYS * 86400 else f"最近 {DOOR_DAYS} 天，"
        lines = [f"🔐 网页控制台登录记录（{began}新的在上）"]
        if self.viewed:
            fresh = sum(1 for e in recent if e["last"] > self.viewed)
            lines.append(f"上次查看（{beijing(self.viewed)}）以来：" + (f"{fresh} 条有新动静，标了 🆕" if fresh else "没有新的"))
        for title, sums, kinds in (("进来的", came_in, ("login", "bearer", "logout")),
                                   ("没进来的", kept_out, ("wrong", "closed", "telegram"))):
            part = [e for e in recent if e["kind"] in kinds]
            lines += ["", f"【{title}】{sums}"]
            lines += [self.line(e) for e in part[:DOOR_SHOWN]]
            if len(part) > DOOR_SHOWN:
                lines.append(f"……还有 {len(part) - DOOR_SHOWN} 条更早的没列出")
        lines += ["",
                  "来源是对方的 IP，设备按浏览器报的认，对照一下哪条是你自己。有不认识的登录：马上到 Railway 的 Variables 里"
                  "换 WEB_KEY，所有已登录的浏览器都会退出。",
                  "不记的：从 Telegram 菜单按钮打开（只认你的账号，免密码）、已登录的浏览器刷新页面；试过的密码也不记。"]
        if seen:
            self.viewed = now
            self.changed()
        return "\n".join(lines)

    # -- the file ----------------------------------------------------------------------------------------------
    def dump(self) -> bytes:
        return json.dumps({"since": self.since, "viewed": self.viewed, "entries": self.entries},
                          ensure_ascii=False, separators=(",", ":")).encode()

    @staticmethod
    def entry(raw: Any) -> dict | None:
        """A line read back from the file, as the log would have made it; None for anything else."""
        if not isinstance(raw, dict) or raw.get("kind") not in DOOR_MERGE_S:
            return None
        at, last, n = raw.get("at"), raw.get("last"), raw.get("n")
        if not (finite(at) and finite(last) and at <= last and isinstance(n, int) and not isinstance(n, bool) and n >= 1):
            return None
        e: dict = {"kind": raw["kind"], "at": float(at), "last": float(last), "n": min(n, 10 ** 9)}
        if e["kind"] in ("login", "bearer", "wrong", "logout"):
            e["source"] = plain_source(raw.get("source"))
            e["device"] = raw.get("device") if raw.get("device") in DEVICES else "没报设备"
        if e["kind"] == "wrong":
            e["shut"] = raw.get("shut") is True
        if e["kind"] == "telegram":
            uid = raw.get("uid")
            if not (isinstance(uid, str) and uid.isascii() and uid.isdigit() and len(uid) <= 20):
                return None
            name = str(raw.get("name") or "")
            cut = name.endswith("…")
            e.update(uid=uid, handle=plain_handle(raw.get("handle")),
                     name=plain_name(name.removesuffix("…")) + ("…" if cut and name.removesuffix("…") else ""))
        return e

    def load(self, now: float) -> None:
        """The file's log, its lines checked one by one; one that cannot be read is said and a new log begun (it is
        written over at the next change)."""
        try:
            raw = read_private(self.path, DOOR_FILE_MAX)
        except FileNotFoundError:
            return
        data: Any = None
        if raw is not None:
            try:
                data = json.loads(raw)
            except (ValueError, RecursionError):
                data = None
        if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
            LOG.warning("网页控制台的登录记录 %s 读不了（坏了、太大或不是普通文件）：重新开始记", self.path.name)
            return
        if finite(data.get("since")) and data["since"] <= now:
            self.since = float(data["since"])
        if finite(data.get("viewed")) and 0 < data["viewed"] <= now:
            self.viewed = float(data["viewed"])
        self.entries = sorted((e for e in map(self.entry, data["entries"]) if e is not None), key=lambda e: e["at"])
        self.trim(now)

    def changed(self) -> None:
        """Written DOOR_SAVE_S from now, in a thread (the trading loop is not held for the disk); not on a loop (a
        test, a command line), by save() or at close()."""
        self.dirty = True
        if self.path is None or self.timer is not None or self.writing is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self.timer = loop.call_later(DOOR_SAVE_S, self.flush)

    def flush(self) -> None:
        self.timer = None
        if not self.dirty or self.path is None or self.writing is not None:
            return
        data, self.dirty = self.dump(), False
        self.writing = asyncio.ensure_future(asyncio.to_thread(self.write, data))
        self.writing.add_done_callback(self.written)

    def written(self, task: asyncio.Future) -> None:
        self.writing = None
        error = None if task.cancelled() else task.exception()
        if task.cancelled() or error is not None:
            self.dirty = True      # tried again with the next change, and at the exit (not over and over on a full disk)
            if error is not None:
                self.said(error)
            return
        self.failing = False
        if self.dirty:             # changed while it was written
            self.changed()

    def said(self, error: BaseException) -> None:
        if not self.failing:
            LOG.warning("网页控制台的登录记录没写进 %s：%s", self.path.name if self.path else "?", error)
        self.failing = True

    def write(self, data: bytes) -> None:
        with self.lock:
            write_private(self.path, data)

    def save(self) -> bool:
        """Written now (the exit's, a test's): whether it was."""
        if self.path is None:
            return True
        data, self.dirty = self.dump(), False
        try:
            self.write(data)
        except OSError as error:
            self.dirty = True
            self.said(error)
            return False
        self.failing = False
        return True

    async def close(self) -> None:
        """What is not written yet is, before the process ends: the write under way waited for (CLOSE_S), then the
        rest (CLOSE_S too: a disk that hangs does not hold the exit)."""
        if self.writing is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(self.writing), CLOSE_S)
        if self.timer is not None:   # (the write's end may have set one)
            self.timer.cancel()
            self.timer = None
        if self.dirty and self.writing is None and self.path is not None:
            data, self.dirty = self.dump(), False
            try:
                await asyncio.wait_for(asyncio.to_thread(self.write, data), CLOSE_S)
            except Exception as error:
                self.dirty = True
                self.said(error)
            else:
                self.failing = False


class Revoked:
    """The browser sessions ended before their time (12-17: 退出登录, 退出所有设备). A session is a signed cookie the
    server keeps nothing of (session_token), so ending one means remembering it: by its token's digest (never the token),
    till it would have ended anyway (SESSION_S after it was issued); 退出所有设备 remembers a moment instead, and every
    session issued up to it is refused (a sign-in after it is issued later: WebServer's login). Kept in a file of its own
    beside the ledger (`path`; None: in memory only), the live and the paper mode's alike, written before the answer
    (a file beside it put in its place, in a thread): a restart (every deploy) keeps them refused. A write that fails is
    logged and the refusal holds in memory for the run. A file that cannot be read ends every session issued before
    this start: what it held stays ended, at the price of signing in once more."""

    def __init__(self, path: str | os.PathLike | None = None, now: float | None = None):
        self.path = Path(path) if path else None
        self.before = 0                    # every session issued at or before this second is refused (0: none)
        self.tokens: dict[str, int] = {}   # an ended session's digest -> when it would have ended anyway
        self.issued = 0                    # the last session issued (a clock set back is no way past end_all); kept in
                                           # the file once one is issued ahead of the clock (the login's save): a
                                           # 退出所有设备 after a restart ends those too (12-17 audit 8d4d4fb: it did not)
        self.saving: asyncio.Lock | None = None   # one write at a time (made on the loop that writes)
        self.lock = threading.Lock()       # ...in the threads too: one whose asker was cancelled goes on in its thread
        if self.path is not None:
            self.load(time.time() if now is None else now)

    @staticmethod
    def digest(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8", "surrogatepass")).hexdigest()

    def refused(self, token: str) -> bool:
        """A session this server issued (session_ok said so) that was ended."""
        issued = token.partition(".")[0]
        return (issued.isdigit() and int(issued) <= self.before) or self.digest(token) in self.tokens

    def end(self, token: str, now: float) -> None:
        """退出登录: this session refused from now on, a copy of its cookie too."""
        self.tokens[self.digest(token)] = int(token.partition(".")[0]) + SESSION_S
        self.trim(now)

    def end_all(self, now: float) -> None:
        """退出所有设备: every session issued so far refused (one issued in this second after an earlier 退出所有设备
        too: those are issued a second after it, issue()). Up to the last one issued, not a second more each time (12-17
        audit 8d4d4fb: 301 of them in a few seconds put it past session_ok's 300 s ahead, and every session issued after
        it was refused, after a restart too, for as many seconds more as there were of them)."""
        self.before = max(int(now), self.before, self.issued)
        self.tokens.clear()   # all of them issued before it

    def issue(self, now: float) -> int:
        """When a session signed in now is issued (its token is that second's, signed): after the last 退出所有设备,
        whose second it may share, and after the one issued before it, never in a second whose token was ended (a
        sign-in right after 退出登录 got the very token just ended, and was refused at once). 0: that second is more
        than ISSUE_AHEAD_S ahead of the clock (sign-ins faster than one a second for minutes): refused for now."""
        n, ended = max(int(now), self.before + 1, self.issued + 1), {ends - SESSION_S for ends in self.tokens.values()}
        while n in ended:
            n += 1
        if n > int(now) + ISSUE_AHEAD_S:
            return 0
        self.issued = n
        return n

    def trim(self, now: float) -> None:
        """What a session's own age refuses anyway goes (session_ok: SESSION_S); past REVOKED_MAX, all of them."""
        if any(ends < now for ends in self.tokens.values()):
            self.tokens = {d: ends for d, ends in self.tokens.items() if ends >= now}
        if self.before and self.before + SESSION_S < now:
            self.before = 0
        if len(self.tokens) > REVOKED_MAX:
            self.end_all(now)

    def dump(self) -> bytes:
        later = {"issued": self.issued} if self.issued > self.before else {}   # a session issued since `before`
        return json.dumps({"before": self.before, "tokens": self.tokens, **later}, separators=(",", ":")).encode()

    def load(self, now: float) -> None:
        try:
            raw = read_private(self.path, REVOKED_FILE_MAX)
        except FileNotFoundError:
            return
        data: Any = None
        if raw is not None:
            try:
                data = json.loads(raw)
            except (ValueError, RecursionError):
                data = None
        before = data.get("before") if isinstance(data, dict) else None
        tokens = data.get("tokens") if isinstance(data, dict) else None
        issued = data.get("issued", 0) if isinstance(data, dict) else None   # (a file before 12-17's audit has none)
        whole = lambda n: isinstance(n, int) and not isinstance(n, bool) and n >= 0   # noqa: E731
        if not (whole(before) and whole(issued) and isinstance(tokens, dict) and all(
                isinstance(d, str) and len(d) == 64 and all(c in "0123456789abcdef" for c in d) and whole(ends)
                for d, ends in tokens.items())):
            LOG.warning("网页登录的作废记录 %s 读不了（坏了、太大或不是普通文件）：在这之前登录的浏览器都要重新登录", self.path.name)
            self.end_all(now)
            try:   # written as it is now, so the next start does not end the sessions issued since
                self.write(self.dump())
            except OSError as error:
                LOG.warning("网页登录的作废记录没写进 %s：%s", self.path.name, error)
            return
        self.before, self.tokens, self.issued = before, dict(tokens), issued
        self.trim(now)

    def write(self, data: bytes) -> None:
        with self.lock:   # (12-17 audit 8d4d4fb: two threads could write the file beside it at once)
            write_private(self.path, data)

    async def save(self) -> bool:
        """Written now, before the answer (in a thread: the trading loop is not held for the disk); whether it was. One
        write at a time, each of the state as it is when its turn comes."""
        if self.path is None:
            return True
        if self.saving is None:
            self.saving = asyncio.Lock()
        async with self.saving:
            try:
                await asyncio.to_thread(self.write, self.dump())
            except OSError as error:
                LOG.warning("网页登录的作废记录没写进 %s（%s）：这次运行里照样作废，重启后不算", self.path.name, error)
                return False
        return True


class WebServer:
    """`app` is the console back end (console.Console): report(), settings(), orders(tab, coin, limit), and the
    coroutines review(query), price_detail(query), csv(kind, query), xlsx(query) (query: the review's filter: time,
    coins, sort), change(body) and action(body). `alert(text)` tells the operator (Telegram) who is at the door: wrong
    keys, a sign-in with the key, another Telegram account opening the console. `door` keeps them for the 🔐 登录记录
    button (DoorLog; one in memory alone when none is given). `revoked` holds the browser sessions ended before their
    time (Revoked; one in memory alone when none is given)."""

    def __init__(self, port: int, app: Any, web_key: str = "", bot_token: str = "", admin_id: str = "", host: str = "0.0.0.0",
                 session_secret: bytes | None = None, alert: Callable[[str], Any] | None = None, door: DoorLog | None = None,
                 revoked: Revoked | None = None):
        self.port, self.host = port, host
        self.app = app
        self.web_key, self.bot_token, self.admin_id = web_key, bot_token, admin_id
        self.secret = session_secret or os.urandom(32)   # the sessions' signing secret (main keeps one in a file)
        self.alert = alert
        self.door = door if door is not None else DoorLog()
        self.revoked = revoked if revoked is not None else Revoked()   # the sessions ended (退出登录; main keeps a file)
        self.server: asyncio.base_events.Server | None = None
        self.fails: dict[str, collections.deque[float]] = {}   # source -> when its keys were wrong (a login, a Bearer
        self.fails_all: collections.deque[float] = collections.deque()   # header), oldest first; all sources' together
        self.swept_at = float("-inf")               # when sources with only old wrong keys were last let go
        self.unreported: dict[str, int] = {}       # wrong keys not told yet, by source (ALERT_SOURCES of them at most)
        self.unreported_n = 0
        self.alerted_at = float("-inf")
        self.failed_at = float("-inf")              # the last wrong key
        self.alerts_run = 0                         # notices of wrong keys in this run of them (an hour without one ends it)
        self.shut_told = False                      # ...one of them said a source was shut out
        self.shut_new: dict[str, None] = {}         # the sources shut out since the last notice (ALERT_SOURCES at most)
        self.alert_timer: asyncio.TimerHandle | None = None   # tells what is held when its wait ends (tell_later)
        self.alert_due = float("inf")
        self.told: dict[str, collections.deque[float]] = {}   # a kind of notice -> when it went (NOTICES_HOUR)
        self.seen: dict[tuple[str, str], float] = {}          # (kind, a source or an account) -> when it was told (SEEN_S)
        self.busy = 0                               # connections being served
        self.opening = 0                            # ...waiting for a body not signed in for (OPEN_MAX)
        self.serving: dict[str, int] = {}           # ...of each source
        self.trouble_at, self.trouble_quiet = float("-inf"), 0   # the last traceback logged, and those not since

    @property
    def sign_in_ready(self) -> bool:
        return bool(self.web_key) or bool(self.bot_token and self.admin_id)

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._serve, self.host, self.port, limit=HEADER_BYTES_MAX)
        LOG.info("网页控制台在端口 %d%s", self.port, "" if self.sign_in_ready else "（没设 WEB_KEY 也没设 Telegram：只能看到登录页）")

    async def close(self) -> None:
        if self.alert_timer is not None:
            self.alert_timer.cancel()
            self.alert_timer = None
        if self.server is not None:
            self.server.close()
            try:  # Python 3.12 waits for every connection to end: one that hangs must not hold the exit or a restart
                await asyncio.wait_for(self.server.wait_closed(), CLOSE_S)
            except asyncio.TimeoutError:
                LOG.warning("网页控制台：还有连接没断开，不等了")
        await self.door.close()   # the door's log as it is now (the wrong keys of the connections just closed too)

    def telegram(self, headers: dict[str, str], now: float | None = None) -> dict | None:
        """The Telegram account a request's Mini App initData is signed for (telegram_user), None without one."""
        return telegram_user(headers.get("x-telegram-init-data", ""), self.bot_token, now)

    def signed_in(self, headers: dict[str, str]) -> str:
        """How the request signed in: "telegram" (the Mini App's initData), "cookie" (a session), "bearer" (WEB_KEY in
        the Authorization header), "" not."""
        return self.signed_in_as(self.telegram(headers), headers)

    def signed_in_as(self, user: dict | None, headers: dict[str, str]) -> str:
        """signed_in() of a request whose Telegram account (telegram()) is read already: gate() reads it once, for
        the sign-in and for the notice of an account that is no admin."""
        if user is not None and str(user.get("id", "")) in admin_ids(self.admin_id):
            return "telegram"
        if not self.web_key:
            return ""
        token = self.cookie(headers)
        if session_ok(token, self.web_key, self.secret, time.time()) and not self.revoked.refused(token):
            return "cookie"
        bearer = headers.get("authorization", "")
        return "bearer" if bearer.startswith("Bearer ") and same(bearer[7:].strip(), self.web_key) else ""

    def authorized(self, headers: dict[str, str]) -> bool:
        return bool(self.signed_in(headers))

    @staticmethod
    def cookie(headers: dict[str, str]) -> str:
        """The session cookie a request came with ("" for none)."""
        cookies = dict(part.strip().split("=", 1) for part in headers.get("cookie", "").split(";") if "=" in part)
        return cookies.get(COOKIE, "")

    @staticmethod
    def source(headers: dict[str, str]) -> str:
        """Who is asking: the address the proxy in front (Railway's) put last in X-Forwarded-For (an address the
        client wrote there itself comes before it), else the connection's own. A request with that header more than
        once is not one the proxy makes of itself: all of them are one source (SHARED_SOURCE), and none is charged to
        an address its client wrote (audit 12-08: the last line was taken, and the client's line could come last)."""
        if headers.get("_xff_many"):
            return SHARED_SOURCE
        forwarded = [part.strip() for part in headers.get("x-forwarded-for", "").split(",") if part.strip()]
        return network_of(forwarded[-1] if forwarded else headers.get("_peer", "") or "?")

    def locked(self, source: str, now: float) -> bool:
        return bool(self.lock_why(source, now))

    def lock_why(self, source: str, now: float) -> str:
        """Too many wrong keys lately: from this source (LOGIN_FAILS_MAX), or from all of them (LOGIN_FAILS_ALL) and
        this source wrong LOGIN_FAILS_FRESH times too ("source": its own wrong keys), or from all of them past
        LOGIN_FAILS_CAP ("all": whoever asks, a wrong key of its own or none): refused without a look at the key;
        "" when it may try. A source with fewer wrong keys may still try while all of them are too many (audit 12-08:
        the operator's right key from a new address was refused for a guess spread over many others), but not past
        the ceiling (audit 12-09). Constant work for each request: the old failures go from the front, the asking
        source's at once and the others' once a minute (audit 12-09: every source was walked at each request)."""
        while self.fails_all and now - self.fails_all[0] >= LOGIN_WINDOW_S:
            self.fails_all.popleft()
        if now - self.swept_at >= SOURCES_SWEEP_S:
            self.swept_at = now
            for s in [s for s, ts in self.fails.items() if not ts or now - ts[-1] >= LOGIN_WINDOW_S]:
                del self.fails[s]
        mine = self.fails.get(source)
        while mine and now - mine[0] >= LOGIN_WINDOW_S:
            mine.popleft()
        if mine is not None and not mine:
            del self.fails[source]
        n, total = len(mine or ()), len(self.fails_all)
        if n >= LOGIN_FAILS_MAX or (total >= LOGIN_FAILS_ALL and n >= LOGIN_FAILS_FRESH):
            return "source"
        return "all" if total >= LOGIN_FAILS_CAP else ""

    def shut_out(self, why: str) -> tuple[int, str, bytes, list[tuple[str, str]]]:
        """The answer to a key not looked at, with the reason (lock_why): the page tells someone who typed no wrong
        key that the door is shut for everyone, not that they mistyped too often (it said so to both)."""
        return self._json(429, {"error": "too many attempts", "why": why})

    def failed(self, source: str, now: float, device: str = "") -> None:
        """A wrong key (a login's, a Bearer header's, a login's body that never came): counted against its source,
        kept in the door's log (with `device`, device_of's) and told to the operator, at once or when the wait since
        the last notice ends. The ones that left the window go first: a login whose body never came is counted
        LOGIN_READ_S after locked() was asked, and what went stale meanwhile made twenty of nineteen (a notice that
        the source was shut out, and it was not)."""
        mine = self.fails.setdefault(source, collections.deque())
        for old in (mine, self.fails_all):
            while old and now - old[0] >= LOGIN_WINDOW_S:
                old.popleft()
        mine.append(now)
        self.fails_all.append(now)
        if now - self.failed_at >= ALERT_EVERY_S:   # the first after an hour without any: told at once again
            self.alerts_run, self.shut_told = 0, False
        self.failed_at = now
        self.unreported_n += 1
        if source in self.unreported or len(self.unreported) < ALERT_SOURCES:
            self.unreported[source] = self.unreported.get(source, 0) + 1
        if self.alerted_at > now:                   # the clock was set back: the last notice's time says nothing
            self.alerted_at = 0.0                   # (the wrong keys since waited the step out besides their hour)
        wait = self.alerted_at + self.alert_gap() - now
        shut = len(mine) >= LOGIN_FAILS_MAX
        self.door.wrong(source, device, now, shut)
        if len(self.fails_all) >= LOGIN_FAILS_CAP:
            self.door.closed(now)
        if shut and (source in self.shut_new or len(self.shut_new) < ALERT_SOURCES):
            self.shut_new[source] = None            # named in the next notice, whenever that goes
        # this one shut its source out: told at once, the first time in a run (it waited with the rest, up to an hour)
        if wait <= 0 or (shut and not self.shut_told):
            self.tell_fails(now)
        else:
            self.tell_later(now, wait)

    def alert_gap(self) -> float:
        """How long after a notice of wrong keys the next may go: the first of a run at once, what follows it
        ALERT_SOON_S later (someone who mistypes tries again within minutes), then one in ALERT_EVERY_S, or in
        LOGIN_WINDOW_S while too many come from everywhere."""
        if self.alerts_run == 0:
            return 0.0
        if self.alerts_run == 1:
            return ALERT_SOON_S
        return LOGIN_WINDOW_S if len(self.fails_all) >= LOGIN_FAILS_ALL else ALERT_EVERY_S

    def tell_later(self, now: float, wait: float) -> None:
        """The wrong keys held are told when their wait ends, whether or not another comes (12-16: they waited for
        the next wrong key past the hour; when none came the operator never heard of them, 19 of the 20 that shut a
        source out among them)."""
        due = now + wait
        if self.alert_timer is not None:
            if due >= self.alert_due - 1.0:
                return
            self.alert_timer.cancel()   # the wait grew shorter (too many from everywhere now)
            self.alert_timer = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:            # not on a loop: told with the next wrong key past the wait
            return
        self.alert_timer, self.alert_due = loop.call_later(min(wait, ALERT_EVERY_S), self.tell_held), due

    def tell_held(self) -> None:
        """What is held is told now: the timer's call, and main's before the process ends (a restart drops it)."""
        if self.alert_timer is not None:
            self.alert_timer.cancel()
            self.alert_timer = None
        if not self.unreported_n:
            return
        now = time.time()
        while self.fails_all and now - self.fails_all[0] >= LOGIN_WINDOW_S:
            self.fails_all.popleft()
        self.tell_fails(now)

    def tell_fails(self, now: float) -> None:
        """The wrong keys since the last word, to the log and the operator (audit 12-08: a guess kept under the
        limits went unnoticed, a log line at the 20th and the 200th only), and the sources they shut out since:
        named from the moment it happened, whether or not they are among the three with the most or still shut out
        when the notice goes (worked out at the notice, one shut out earlier in the hour was not said to have been)."""
        if self.alert_timer is not None:
            self.alert_timer.cancel()
            self.alert_timer = None
        flood = len(self.fails_all) >= LOGIN_FAILS_ALL
        top = sorted(self.unreported.items(), key=lambda kv: -kv[1])[:3]
        where = top[0][0] if len(self.unreported) == 1 and top[0][1] == self.unreported_n else \
            "、".join(f"{s} {n} 次" for s, n in top) + (f" 等 {len(self.unreported)} 个来源" if len(self.unreported) > 3 else "")
        shut = list(self.shut_new)
        self.shut_told = self.shut_told or bool(shut)
        text = (f"🔐 网页控制台：{'上次提醒以来 WEB_KEY 又输错' if self.alerts_run else 'WEB_KEY 输错'} "
                f"{self.unreported_n} 次（来源 {where}）"
                + (f"；{'、'.join(shut[:3])}{f' 等 {len(shut)} 个来源' if len(shut) > 3 else ''} 在 {LOGIN_WINDOW_S // 60} "
                   f"分钟内错满 {LOGIN_FAILS_MAX} 次，{'各' if len(shut) > 1 else ''}挡 {LOGIN_WINDOW_S // 60} 分钟"
                   "（这期间输对也进不来）" if shut else "")
                + (f"；{LOGIN_WINDOW_S // 60} 分钟内各处共错了 {len(self.fails_all)} 次，错过 {LOGIN_FAILS_FRESH} 次的来源先不让试"
                   if flood else "")
                + f"。不是你自己输错的话：有人知道了控制台的网址，在试密码。同一个来源 {LOGIN_WINDOW_S // 60} 分钟最多试 "
                  f"{LOGIN_FAILS_MAX} 次；WEB_KEY 不够长、不够随机的话，到 Railway 的 Variables 里换一个（已登录的会话会全部失效）")
        self.unreported.clear()
        self.shut_new.clear()
        self.unreported_n, self.alerted_at = 0, now
        self.alerts_run += 1
        self.say(text)

    def say(self, text: str) -> None:
        """A notice to the log and the operator (Telegram)."""
        LOG.warning(text)
        if self.alert:
            try:
                self.alert(text)
            except Exception as error:  # a notice never stops an answer
                LOG.warning("网页控制台：提醒没发出去：%s", error)

    def fresh(self, kind: str, who: str, now: float) -> bool:
        """Whether a notice of this kind may go now, and it is counted as gone: `who` (a source, an account; "" for
        none) not told of within SEEN_S, and the kind told fewer than NOTICES_HOUR times in the last hour. Past that
        nothing is kept of this one: it is told once the hour eases."""
        at = self.seen.get((kind, who)) if who else None
        if at is not None and 0 <= now - at < SEEN_S:
            return False
        times = self.told.setdefault(kind, collections.deque())
        while times and not 0 <= now - times[0] < 3600:
            times.popleft()
        if len(times) >= NOTICES_HOUR:
            return False
        times.append(now)
        if who:
            self.seen.pop((kind, who), None)
            if len(self.seen) >= SEEN_MAX:   # the stale ones go, then the oldest told
                for key in [k for k, t in self.seen.items() if not 0 <= now - t < SEEN_S]:
                    del self.seen[key]
                while len(self.seen) >= SEEN_MAX:
                    del self.seen[next(iter(self.seen))]
            self.seen[(kind, who)] = now
        return True

    def entered(self, how: str, source: str, headers: dict[str, str], now: float) -> None:
        """A sign-in with WEB_KEY, told to the operator (12-16: none was, and a key someone else got hold of signed in
        unseen): every login of the form, and a Bearer header's source once a day (it comes with every request)."""
        device = device_of(headers.get("user-agent", ""))
        self.door.login(how, source, device, now)   # every one, told or not (the notices are rationed)
        change = "不是你的话：马上换一个 WEB_KEY（Railway 的 Variables 里），已登录的会话会全部失效"
        if how == "bearer":
            if self.fresh("bearer", source, now):
                self.say(f"🔓 网页控制台：有程序带着 WEB_KEY 访问接口（来源 {source}，{device}）。同一个来源一天内不再提醒。{change}")
        elif self.fresh("login", "", now):
            self.say(f"🔓 网页控制台：有人用 WEB_KEY 登录了（来源 {source}，{device}）。{change}")
        else:
            LOG.warning("网页控制台：又一次用 WEB_KEY 的登录（来源 %s，%s）；一小时内已提醒 %d 次，这次只记在日志里",
                        source, device, NOTICES_HOUR)

    def stranger(self, user: dict | None, now: float) -> None:
        """Another Telegram account opened the console as this bot's Mini App: its initData is Telegram's and fresh
        (`user`: telegram()'s answer), its user no admin. Refused as ever, and now told to the operator, once a day
        for each account (12-16: not a word). The bot's menu button is set in the admin's chat alone, so this is
        mostly the operator's own other account, or a TELEGRAM_CHAT_ID that is not their user id: the notice names
        the id that came. What is not Telegram's word (anyone can send that; no `user`) is told to no one."""
        if not user:
            return
        uid = str(user.get("id", ""))
        if not (uid.isascii() and uid.isdigit() and len(uid) <= 20) or uid in admin_ids(self.admin_id):
            return
        handle = plain_handle(user.get("username"))
        name = plain_name(" ".join(str(user.get(k) or "") for k in ("first_name", "last_name")))
        self.door.telegram(uid, handle, name, now)   # kept whether or not it is told (once a day an account)
        if not (self.alert and self.fresh("telegram", uid, now)):
            return
        who = "，".join(part for part in (f"ID {uid}", f"@{handle}" if handle else "", f"名字「{name}」（对方自己起的）" if name else "")
                       if part)
        self.say(f"🔐 网页控制台：别的 Telegram 账号从机器人打开了控制台，没放行：{who}。没有 WEB_KEY 它就看不到数据、也操作不了。"
                 "是你自己的号的话：免密码只认 TELEGRAM_ADMIN_IDS（没填就是 TELEGRAM_CHAT_ID）里的用户 ID，核对一下。"
                 "同一个账号一天内不再提醒")

    def trouble(self) -> None:
        """A request's unexpected error (called in its except): the traceback logged at most once in TRACEBACK_EVERY_S
        (audit 12-08: one per request, a flood of them a flood of log lines on the trading loop)."""
        now = time.monotonic()
        if now - self.trouble_at < TRACEBACK_EVERY_S:
            self.trouble_quiet += 1
            return
        LOG.exception("网页请求出错" + (f"（上次记下以来另有 {self.trouble_quiet} 次没记）" if self.trouble_quiet else ""))
        self.trouble_at, self.trouble_quiet = now, 0

    async def logout(self, data: dict, headers: dict[str, str]) -> tuple[int, str, bytes, list[tuple[str, str]]]:
        """退出登录: this browser's session refused from now on (a copy of its cookie too) and its cookie cleared;
        {"all": true} (退出所有设备): every session issued till now, kept in the 🔐 登录记录 and told to the operator.
        Written before the answer; a write that fails holds for this run (Revoked.save: "saved" false)."""
        now, token = time.time(), self.cookie(headers)
        if data.get("all") is True:
            source, device = self.source(headers), device_of(headers.get("user-agent", ""))
            self.revoked.end_all(now)
            self.door.logout_all(source, device, now)
            if self.fresh("logout", "", now):
                self.say(f"🚪 网页控制台：有人点了「退出所有设备」（来源 {source}，{device}），之前登录的浏览器都要重新输入 WEB_KEY。"
                         "Telegram 里的不受影响。不是你点的：马上换一个 WEB_KEY（Railway 的 Variables 里）")
            saved = await self.revoked.save()
        elif session_ok(token, self.web_key, self.secret, now) and not self.revoked.refused(token):
            self.revoked.end(token, now)
            saved = await self.revoked.save()
        else:   # signed in another way (Telegram, a Bearer header): no session of this browser's to end
            saved = True
        cleared = f"{COOKIE}=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax"   # the login's attributes
        return self._json(200, {"ok": True, "saved": saved}, [("Set-Cookie", cleared)])

    @staticmethod
    def cross_site(headers: dict[str, str]) -> str:
        """Why a request signed in by its cookie is not taken: one the browser says came from another site, or whose
        Origin is not this console's (audit 12-08: a write's guard was "application/json" anywhere in Content-Type,
        which a form on another site of the same domain can send without asking; the cookie's SameSite=Lax alone was
        left). A browser that sends neither (Safari before 16.4, older WebViews): its Referer, when it sends one, is
        this console's; one that sends none and asks for a page (text/html: the browser opening the address, as a link
        or a redirect from another site has it do, the Lax cookie with it) is refused too. The console's own page never
        opens /api/ (its files are fetched), and asks for no HTML (audit f5e3843: such a browser sent to
        /api/journal.xlsx from another site was taken, a workbook worked out at each). A request without any of these
        (no browser) is not one a cookie came with unasked."""
        site = headers.get("sec-fetch-site", "").strip().lower()
        if site:
            return "" if site in ("same-origin", "none") else "cross-site request"
        own = {h.strip().lower() for h in (headers.get("host", "") + "," + headers.get("x-forwarded-host", "")).split(",") if h.strip()}
        origin = headers.get("origin", "").strip()
        if origin:
            return "" if urllib.parse.urlsplit(origin).netloc.lower() in own else "cross-origin request"
        referer = headers.get("referer", "").strip()
        if referer:
            return "" if urllib.parse.urlsplit(referer).netloc.lower() in own else "cross-site request"
        return "cross-site request" if "text/html" in headers.get("accept", "").lower() else ""

    @staticmethod
    def _json(status: int, data: Any, extra: list[tuple[str, str]] | None = None) -> tuple[int, str, bytes, list[tuple[str, str]]]:
        # every answer the page gets, the secrets' words blotted out (audit 12-09: an action's error, the pause's detail);
        # half a character (a lone surrogate, from a JSON answer cut in the middle of one) as ? (12-17 audit 8d4d4fb: it
        # failed the whole answer)
        return status, "application/json; charset=utf-8", \
            redact(json.dumps(data, ensure_ascii=False, default=str)).encode("utf-8", "replace"), extra or []

    async def respond(self, method: str, target: str, headers: dict[str, str], body: bytes) -> tuple[int, str, bytes, list[tuple[str, str]]]:
        """One request: gate() on its head, then route() with its body."""
        parts = urllib.parse.urlsplit(target)
        answer, how = await self.gate(method, parts.path, headers)
        if answer is not None:
            return answer
        return await self.route(method, parts, {**headers, "_how": how}, body)

    async def gate(self, method: str, path: str, headers: dict[str, str]) -> tuple[tuple[int, str, bytes, list[tuple[str, str]]] | None, str]:
        """What a request's head decides alone, its body not waited for: the answer (the page, /health, not found, not
        signed in, too many wrong keys, a write from another site), or None and how it signed in ("login": the login
        itself, its key in the body). Audit 12-08: every body was waited for, 15 s, before its sign-in was looked at."""
        if path == "/health":
            return (200, "text/plain; charset=utf-8", b"ok", []), ""
        if path in ("/", "/index.html", "/control", "/journal"):
            if method != "GET":
                return (405, "text/plain", b"", []), ""
            return (200, "text/html; charset=utf-8", PAGE_HTML, [("Content-Security-Policy", PAGE_POLICY),
                                                                  ("Content-Security-Policy", FRAME_ANCESTORS)]), ""
        source, now = self.source(headers), time.time()
        if path == "/api/login":
            if method != "POST":
                return (405, "text/plain", b"", []), ""
            if not self.web_key:   # no WEB_KEY set: nothing to sign in with, nor to guess, and nothing told the operator
                # (audit f5e3843: each try was counted and told as a wrong WEB_KEY, "换一个 WEB_KEY", with none set)
                return self._json(401, {"error": "sign in", "web_key": False}), ""
            # another site's page cannot have its visitors' browsers guess the key (audit 12-09: a "simple" POST, no
            # preflight, any Content-Type, timed by its answer): another site refused, and JSON only (a cross-site
            # fetch of JSON needs a preflight, never granted)
            if why := self.cross_site(headers):
                return self._json(403, {"error": why}), ""
            if headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
                return self._json(400, {"error": "json only"}), ""
            if why := self.lock_why(source, now):
                return self.shut_out(why), ""
            return None, "login"
        if not path.startswith("/api/"):
            return (404, "text/plain", b"not found", []), ""
        bearer = headers.get("authorization", "")
        if bearer.startswith("Bearer ") and not self.web_key:   # no WEB_KEY: no key to guess, none told as a wrong one
            return self._json(401, {"error": "sign in", "web_key": False}), ""   # (audit f5e3843, as the login)
        if bearer.startswith("Bearer "):  # the key in a header: held to the login's limits (audit 11-27: it was not,
            if why := self.lock_why(source, now):   # so it could be guessed at full speed)
                return self.shut_out(why), ""
            if not same(bearer[7:].strip(), self.web_key):
                self.failed(source, now, device_of(headers.get("user-agent", "")))
                return self._json(401, {"error": "sign in", "web_key": bool(self.web_key)}), ""
        user = self.telegram(headers, now)   # read once: the sign-in, and the notice of an account that is no admin
        how = self.signed_in_as(user, headers)
        if not how:
            self.stranger(user, now)
            return self._json(401, {"error": "sign in", "web_key": bool(self.web_key)}), ""
        if how == "cookie" and (why := self.cross_site(headers)):
            # a read too (12-16: another site's page could send the signed-in browser to /api/journal.xlsx with a new
            # filter every 100 ms, a workbook worked out for each, and the trading loop waited for the ledger meanwhile)
            return self._json(403, {"error": why}), ""
        if how == "bearer":
            self.entered(how, source, headers, now)
        return None, how

    async def route(self, method: str, parts: urllib.parse.SplitResult, headers: dict[str, str], body: bytes) -> tuple[int, str, bytes, list[tuple[str, str]]]:
        """A request gate() let through, with its body."""
        path, query = parts.path, dict(urllib.parse.parse_qsl(parts.query))
        if path == "/api/login":
            source, now = self.source(headers), time.time()
            try:
                data = json.loads(body or b"{}")
                key = str(data.get("key", "")) if isinstance(data, dict) else ""
            except (ValueError, RecursionError):   # a body that is not JSON (or nested past the parser) is a wrong key
                key = ""
            if why := self.lock_why(source, now):   # locked while its body was on the way
                return self.shut_out(why)
            if not self.web_key or not same(key, self.web_key):
                self.failed(source, now, device_of(headers.get("user-agent", "")))
                return self._json(401, {"error": "wrong key", "told": bool(self.alert)})
            issued = self.revoked.issue(now)   # after a 退出所有设备 in this second too
            if not issued:   # sign-ins faster than one a second for minutes (the key's): one a second from now on
                return self._json(429, {"error": "too many sign-ins"})
            if issued > int(now):   # ahead of the clock: kept before its cookie goes (12-17 audit 8d4d4fb: a restart
                await self.revoked.save()   # forgot it, and a 退出所有设备 after it left such a session good)
            cookie = (f"{COOKIE}={session_token(self.web_key, self.secret, issued)}; Path=/; Max-Age={SESSION_S}; HttpOnly; "
                      "Secure; SameSite=Lax")
            self.entered("login", source, headers, now)
            return self._json(200, {"ok": True}, [("Set-Cookie", cookie)])
        if method == "GET":
            if path == "/api/status":  # with the page's version: a page left open across a deploy reloads itself; how
                # this request signed in (the page offers 退出登录 to a browser signed in by its cookie)
                return self._json(200, {**self.app.report(), "page": PAGE_VERSION, "via": headers.get("_how", "")})
            if path == "/api/settings":
                return self._json(200, self.app.settings())
            if path == "/api/orders":
                try:
                    limit = int(query.get("limit") or 300)
                except ValueError:
                    limit = 300
                return self._json(200, await self.app.orders(query.get("tab", "open"), query.get("coin", ""), limit))
            if path == "/api/journal":
                data = await self.app.review(query)
                return self._json(400 if "error" in data else 200, data)
            if path == "/api/journal/price":
                data = await self.app.price_detail(query)
                return self._json(400 if "error" in data else 200, data)
            if path in ("/api/journal.csv", "/api/journal.xlsx"):
                try:  # a filter that is not one is said so, not exported as everything
                    if path.endswith(".csv"):
                        name, text = await self.app.csv(query.get("kind", "detail"), query)
                        plain = name.encode("ascii", "ignore").decode() or "review.csv"   # the filter's words are Chinese:
                        return 200, "text/csv; charset=utf-8", text.encode("utf-8"), [    # an ASCII name, and the full one
                            ("Content-Disposition", f"attachment; filename=\"{plain}\"; filename*=UTF-8''{urllib.parse.quote(name)}")]
                    name, data = await self.app.xlsx(query)
                except ValueError as error:
                    return self._json(400, {"error": str(error)})
                quoted = urllib.parse.quote(name)
                return 200, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", data, [
                    ("Content-Disposition", f"attachment; filename=\"review.xlsx\"; filename*=UTF-8''{quoted}")]
            return 404, "text/plain", b"not found", []
        if method != "POST":
            return 405, "text/plain", b"", []
        if headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":   # the media type itself
            return self._json(400, {"error": "json only"})   # (audit 12-08: "text/plain; x=application/json" passed)
        try:
            data = json.loads(body or b"{}")
            if not isinstance(data, dict):
                raise ValueError
        except (ValueError, RecursionError):
            return self._json(400, {"error": "bad json"})
        if path == "/api/settings":
            ok, message = await self.app.change(data)
            return self._json(200 if ok else 400, {"ok": ok, "message": message, "settings": self.app.settings()})
        if path == "/api/settings/preview":   # what that change would do and what to ask first: nothing saved (a path of
            # its own: a server without it answers 404, not the change itself)
            answer = await self.app.preview(data)
            return self._json(200 if answer.get("ok") else 400, answer)
        if path == "/api/logout":
            return await self.logout(data, headers)
        if path == "/api/action":
            if str(data.get("action") or "") not in getattr(self.app, "ACTIONS", ()):
                return self._json(400, {"error": "unknown action"})
            try:
                return self._json(200, {"message": await self.app.action(data)})
            except ValueError as error:  # an action that could not be done says why (a cancel time the rules refuse)
                return self._json(400, {"error": str(error)})
        return 404, "text/plain", b"not found", []

    async def _read_head(self, reader: asyncio.StreamReader) -> tuple[str, str, dict[str, str], int]:
        """One request's line and at most HEADERS_MAX header lines of HEADER_BYTES_MAX bytes in all, and the length of
        its body (read once gate() let it through). X-Forwarded-For more than once: its lines joined in order, and
        marked (source()); a header named like the server's own marks (_peer, _xff_many) is not taken."""
        line = await reader.readline()
        parts = line.decode("latin-1").split()
        if len(parts) < 2:
            raise ValueError("bad request line")
        headers: dict[str, str] = {}
        size, forwarded = 0, []
        while True:
            raw = await reader.readline()
            if raw in (b"\r\n", b"\n", b""):
                break
            size += len(raw)
            if len(headers) >= HEADERS_MAX or size > HEADER_BYTES_MAX:
                raise TooLarge("headers")
            name, _, value = raw.decode("latin-1").partition(":")
            name = name.strip().lower()
            if name.startswith("_"):
                continue
            if name == "x-forwarded-for":
                forwarded.append(value.strip())
            headers[name] = value.strip()
        if forwarded:
            headers["x-forwarded-for"] = ", ".join(forwarded)
            if len(forwarded) > 1:
                headers["_xff_many"] = "1"
        length = int(headers.get("content-length") or 0)
        if length > MAX_BODY or length < 0:
            raise TooLarge("body")
        return parts[0].upper(), parts[1], headers, length

    @staticmethod
    async def _skip_input(reader: asyncio.StreamReader) -> None:
        """What came already is read off the line, SKIP_S at most, before a refusal: a socket closed on unread bytes
        resets, and the client would see that instead of the answer."""
        try:
            await asyncio.wait_for(reader.read(MAX_BODY), SKIP_S)
        except (asyncio.TimeoutError, ConnectionError, ValueError):
            pass

    @staticmethod
    async def _write(writer: asyncio.StreamWriter, data: bytes) -> None:
        """The answer, within WRITE_S: a client that stops reading is cut off."""
        try:
            writer.write(data)
            await asyncio.wait_for(writer.drain(), WRITE_S)
        except (ConnectionError, RuntimeError, asyncio.TimeoutError):
            writer.transport.abort()
        finally:
            writer.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.busy >= CONNECTIONS_MAX:  # too many at once: refused at once
            await self._skip_input(reader)
            await self._write(writer, b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            return
        self.busy += 1
        try:
            await self._answer(reader, writer)
        finally:
            self.busy -= 1

    async def _answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        status, ctype, payload, extra = 500, "text/plain", b"", []
        source = ""   # the source whose body not signed in for is waited for (counted in opening and serving)
        try:
            method, target, headers, length = await asyncio.wait_for(self._read_head(reader), HEAD_READ_S)
            peer = writer.get_extra_info("peername")
            headers["_peer"] = str(peer[0]) if isinstance(peer, tuple) and peer else ""   # set here, never by the client
            parts = urllib.parse.urlsplit(target)
            answer, how = await self.gate(method, parts.path, headers)
            headers["_how"] = how   # how it signed in, for route() (never the client's: _read_head drops such names)
            if answer is not None:   # decided by the head: its body (if any) not waited for
                if length:
                    await self._skip_input(reader)
                status, ctype, payload, extra = answer
            elif how == "login" and length:   # a body not signed in for: OPEN_MAX at once, a source's share of them
                who = self.source(headers)
                if self.serving.get(who, 0) >= SOURCE_CONNECTIONS_MAX or self.opening >= OPEN_MAX:
                    await self._skip_input(reader)
                    status, ctype, payload = (429, "text/plain", b"too many connections") if self.serving.get(who, 0) \
                        >= SOURCE_CONNECTIONS_MAX else (503, "text/plain", b"busy")
                else:
                    source = who
                    self.serving[source] = self.serving.get(source, 0) + 1
                    self.opening += 1
                    try:
                        body = await asyncio.wait_for(reader.readexactly(length), LOGIN_READ_S)
                    except (asyncio.TimeoutError, asyncio.IncompleteReadError):
                        # a key that never came is a wrong one: counted, refused like any (audit 12-09: 4 addresses
                        # held every login place this way, never counted nor told)
                        self.failed(source, time.time(), device_of(headers.get("user-agent", "")))
                        raise
                    status, ctype, payload, extra = await self.route(method, parts, headers, body)
            else:   # signed in (or a login with no body): the body within REQUEST_READ_S
                body = await asyncio.wait_for(reader.readexactly(length), REQUEST_READ_S) if length else b""
                status, ctype, payload, extra = await self.route(method, parts, headers, body)
        except TooLarge as error:
            status, ctype, payload = (413 if str(error) == "body" else 431), "text/plain", b"too large"
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, ValueError):
            status, ctype, payload = 400, "text/plain", b"bad request"
        except Exception:
            self.trouble()
            status, ctype, payload = 500, "text/plain", b"error"
        finally:
            if source:
                self.opening -= 1
                self.serving[source] -= 1
                if self.serving[source] <= 0:
                    del self.serving[source]
        head = [f"HTTP/1.1 {status} {REASONS.get(status, 'OK')}", f"Content-Type: {ctype}", f"Content-Length: {len(payload)}",
                "Cache-Control: no-store", "Connection: close", "X-Content-Type-Options: nosniff",
                "Referrer-Policy: no-referrer", "Strict-Transport-Security: max-age=31536000"] + [f"{k}: {v}" for k, v in extra]
        await self._write(writer, ("\r\n".join(head) + "\r\n\r\n").encode("utf-8") + payload)


PAGE = r"""<!doctype html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>预挂控制台</title>
<style>
:root { --bg:#f6f7f9; --card:#fff; --text:#16181d; --muted:#6b7280; --line:#e5e7eb; --accent:#2563eb; --good:#15803d; --bad:#b91c1c; --warn:#b45309; --chip:#eef2ff; --series2:#f47230; --fill-accent:#2563eb; --fill-good:#15803d; --fill-bad:#b91c1c; --fill-warn:#b45309; --fill-muted:#6b7280; }
@media (prefers-color-scheme: dark) { :root { --bg:#0f1115; --card:#181b21; --text:#e8eaee; --muted:#9aa1ad; --line:#2a2f38; --accent:#5b8cff; --good:#4ade80; --bad:#f87171; --warn:#fbbf24; --chip:#1f2a44; --series2:#e76624; --fill-accent:#2563eb; --fill-good:#15803d; --fill-bad:#b91c1c; --fill-warn:#b45309; --fill-muted:#4b5563; } }
* { box-sizing:border-box; }
[hidden] { display:none !important; }
body { margin:0; background:var(--bg); color:var(--text); font:14px/1.5 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif; }
main { max-width:1080px; margin:0 auto; padding:0 16px 24px; }
.top { position:sticky; top:0; z-index:5; background:var(--bg); padding:10px 0 6px; border-bottom:1px solid var(--line); margin-bottom:12px; }
.title { display:flex; flex-wrap:wrap; align-items:center; gap:6px; }
h1 { font-size:17px; margin:0 6px 0 0; }
.badge { display:inline-block; padding:1px 8px; border-radius:999px; font-size:12px; background:var(--line); color:var(--text); }
.badge.live, .badge.stop { background:var(--fill-bad); color:#fff; } .badge.paper { background:var(--fill-accent); color:#fff; } .badge.pause, .badge.hold { background:var(--fill-warn); color:#fff; } .badge.run { background:var(--fill-good); color:#fff; } .badge.stale { background:var(--fill-muted); color:#fff; }
.bar { display:flex; flex-wrap:wrap; gap:4px 14px; font-size:12px; color:var(--muted); margin-top:4px; } .bar b { color:var(--text); font-weight:600; }
.acct { margin-left:auto; display:flex; align-items:center; gap:10px; }   /* 退出登录: a browser signed in by its cookie */
.health { display:flex; flex-wrap:wrap; align-items:center; gap:6px; margin-bottom:12px; }   /* the overview's health strip */
.hitem { padding:3px 10px; border-radius:999px; border:1px solid var(--line); background:var(--card); color:var(--text); font-size:13px; line-height:1.4; cursor:pointer; }
.hitem.bad { border-color:var(--bad); color:var(--bad); font-weight:600; } .hitem.warn { border-color:var(--warn); color:var(--warn); } .hitem.info { color:var(--muted); }
.hitem[aria-expanded="true"] { box-shadow:inset 0 0 0 1px currentColor; }
.hcalm { color:var(--good); font-size:13px; font-weight:600; margin-right:4px; }
#healthMore { margin-top:-6px; font-size:13px; }
#blocked, #hold, #pendingSec { scroll-margin-top:calc(var(--stick, 130px) + 10px); }
.flash { box-shadow:0 0 0 2px var(--accent); transition:box-shadow .3s; }
nav { display:flex; gap:6px; margin-top:8px; overflow-x:auto; }
nav a { padding:6px 14px; border-radius:999px; text-decoration:none; color:var(--text); background:var(--card); border:1px solid var(--line); white-space:nowrap; }
nav a.on { background:var(--fill-accent); color:#fff; border-color:var(--fill-accent); }
.ops { display:flex; flex-wrap:wrap; gap:8px; margin-bottom:12px; }
.cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(135px,1fr)); gap:10px; margin-bottom:12px; }
.card { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:12px; }
.card .k { color:var(--muted); font-size:12px; } .card .v { font-size:20px; font-weight:600; margin-top:2px; } .card .s { color:var(--muted); font-size:12px; }
section { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:12px; margin-bottom:12px; }
section h2 { font-size:15px; margin:0 0 8px; display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap; }
.scroll { overflow-x:auto; }
table { width:100%; border-collapse:collapse; font-size:13px; white-space:nowrap; }
th, td { text-align:left; padding:6px 8px; border-bottom:1px solid var(--line); }
th { color:var(--muted); font-weight:500; }
th button.thsort { background:none; border:0; border-radius:4px; padding:0; color:inherit; font:inherit; cursor:pointer; white-space:nowrap; }
th button.thsort .sortmark { margin-left:3px; font-size:11px; opacity:.55; }
th[aria-sort="ascending"] .sortmark, th[aria-sort="descending"] .sortmark { opacity:1; color:var(--accent); }
.good { color:var(--good); } .bad { color:var(--bad); } .warn { color:var(--warn); } .muted { color:var(--muted); } .small { font-size:12px; }
button { font:inherit; border:0; border-radius:10px; padding:8px 14px; cursor:pointer; background:var(--fill-accent); color:#fff; }
button.secondary { background:var(--line); color:var(--text); } button.danger { background:var(--fill-bad); } button.small { padding:3px 10px; font-size:12px; border-radius:8px; }
button:disabled { opacity:.5; cursor:default; }
.notice { padding:10px 12px; border-radius:10px; margin-bottom:12px; background:var(--card); border:1px solid var(--warn); overflow-wrap:anywhere; }
#errors, #pending, .orow .l2, .toast, #jChanges { overflow-wrap:anywhere; } td.small { white-space:normal; overflow-wrap:anywhere; min-width:120px; max-width:320px; }
.kv { display:grid; grid-template-columns:max-content 1fr; gap:4px 12px; font-size:13px; } .kv div:nth-child(odd) { color:var(--muted); }
.grid2 { display:grid; grid-template-columns:repeat(auto-fit,minmax(300px,1fr)); gap:12px; }
.setting { border:1px solid var(--line); border-radius:12px; padding:12px; background:var(--card); }
.setting .head { display:flex; justify-content:space-between; gap:8px; align-items:baseline; flex-wrap:wrap; }
.setting .name { font-weight:600; } .setting .val { font-weight:600; color:var(--accent); }
.setting .help { color:var(--muted); font-size:12px; margin:4px 0 8px; }
.chips { display:flex; flex-wrap:wrap; gap:6px; margin-bottom:6px; }
.chip { padding:4px 10px; border-radius:999px; border:1px solid var(--line); background:var(--card); color:var(--text); font-size:13px; cursor:pointer; }
.chip.on { background:var(--fill-accent); color:#fff; border-color:var(--fill-accent); }
button.chip { font:inherit; font-size:13px; line-height:1.4; }
button.link { background:none; border:0; padding:0; border-radius:4px; color:var(--accent); font:inherit; font-size:12px; cursor:pointer; }
:focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
.top .notice { margin:6px 0 0; padding:6px 10px; font-size:13px; } .notice.bad { border-color:var(--bad); }
.custom { display:flex; gap:6px; } .custom input { flex:1; min-width:0; padding:6px 8px; border-radius:8px; border:1px solid var(--line); background:var(--bg); color:var(--text); font:inherit; }
.src { font-size:11px; padding:0 6px; border-radius:6px; background:var(--chip); color:var(--muted); }
.src.web { background:var(--fill-accent); color:#fff; }
a.link { color:var(--accent); cursor:pointer; font-size:12px; }
.toast { position:fixed; left:50%; bottom:20px; transform:translateX(-50%); max-width:92vw; padding:10px 14px; border-radius:10px; background:var(--text); color:var(--bg); font-size:13px; z-index:9; box-shadow:0 4px 20px rgba(0,0,0,.2); }
.toast.err { background:var(--fill-bad); color:#fff; }
details summary { cursor:pointer; color:var(--muted); margin:8px 0; }
select { font:inherit; padding:5px 8px; border-radius:8px; border:1px solid var(--line); background:var(--card); color:var(--text); }
.frow { display:flex; flex-wrap:wrap; align-items:center; gap:6px 10px; }
.frow .chips { margin-bottom:0; }
.krow { display:flex; gap:8px; align-items:baseline; flex-wrap:wrap; } .krow > b { min-width:52px; font-size:13px; }
details.kgroup { border-top:1px solid var(--line); } details.kgroup:first-child { border-top:0; } details.kgroup[open] { padding-bottom:6px; }
details.kgroup > summary { margin:0; padding:7px 0; font-size:13px; color:var(--text); } .kgroup .knote { margin:-2px 0 6px; font-size:12px; }
.msearch { display:flex; align-items:center; gap:4px 10px; flex-wrap:wrap; margin:0 0 4px; }
.msearch input { flex:0 1 340px; min-width:0; padding:6px 8px; border-radius:8px; border:1px solid var(--line); background:var(--bg); color:var(--text); font:inherit; }
@media (max-width:640px) { .msearch input { flex:1 1 100%; } }   /* a phone: the search the whole width */
.mapply { border-top:1px dashed var(--line); margin-top:8px; padding-top:8px; } .mapply .krow > b { min-width:92px; }
.chip.off { border-style:dashed; } .chip.off.on { border-color:rgba(255,255,255,.85); }   /* 套用到其他市场: a market not on (its values kept for when it is), picked too */
.mform .mrow { border-top:1px solid var(--line); padding:8px 0; } .mform .own { color:var(--accent); font-size:12px; }
.mform { display:grid; grid-template-columns:repeat(auto-fill,minmax(260px,1fr)); gap:0 18px; }
.mhead { margin:10px 0 2px; font-size:13px; }
.mladder { border:1px solid var(--line); border-radius:8px; padding:8px 10px; margin:8px 0 6px; }
.mladder .head { display:flex; justify-content:space-between; gap:8px; align-items:baseline; flex-wrap:wrap; margin-bottom:6px; }
.mladder .name { font-weight:600; font-size:13px; } .mladnote { margin-top:6px; line-height:1.5; }
.mladder .custom { align-items:flex-start; } .mladder textarea { flex:1; min-width:0; padding:6px 8px; border-radius:8px; border:1px solid var(--line); background:var(--bg); color:var(--text); font:inherit; resize:vertical; line-height:1.4; }
@media (max-width:640px) { .mladder .custom { flex-wrap:wrap; } .mladder textarea { flex:1 1 100%; } .mladder .custom button { margin-left:auto; } }   /* a phone: the field the whole width (it had 209 px beside its button) */
.mform .head { display:flex; justify-content:space-between; gap:8px; align-items:baseline; flex-wrap:wrap; margin-bottom:4px; }
.mform .name { font-weight:600; font-size:13px; } .mform .val { font-weight:600; color:var(--accent); }
.help.clamp { display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; cursor:pointer; }
.help.clamp.open { display:block; -webkit-line-clamp:unset; }
.setting .reset, .sec > .reset { font-size:12px; margin:-4px 0 8px; }
.reset button.link { overflow-wrap:anywhere; text-align:left; }   /* 恢复环境变量（btc,eth,btc:15m,…）: a long list wraps (12-17b: it ran 30 px past a phone) */
.sec { scroll-margin-top:calc(var(--stick, 130px) + 10px); } #tab-journal .sec { scroll-margin-top:calc(var(--stick, 96px) + 52px); }
.sgrid { display:grid; grid-template-columns:repeat(auto-fill,minmax(280px,1fr)); gap:10px; align-items:start; }
.sgrid .setting { padding:10px 12px; }
.setting .help, .sec > .help { color:var(--muted); font-size:12px; margin:2px 0 8px; line-height:1.5; }
code.var { font-size:11px; color:var(--muted); background:var(--chip); padding:0 4px; border-radius:4px; }
.sum { display:grid; grid-template-columns:max-content 1fr; gap:6px 14px; font-size:13px; }
.sum .k { color:var(--accent); cursor:pointer; white-space:nowrap; }
h2 .jump { font-weight:400; margin:0; } .jump .chip { font-size:12px; padding:2px 10px; }
details.sec.adv { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:2px 12px; margin-bottom:12px; }
details.sec.adv[open] { padding-bottom:12px; } details.sec.adv > summary { font-weight:600; color:var(--text); }
.notice details summary { margin:4px 0 0; font-size:12px; }
.frow input { padding:5px 8px; border-radius:8px; border:1px solid var(--line); background:var(--bg); color:var(--text); font:inherit; min-width:0; }
#jCustom { margin-top:8px; }
#jUpdateRow { flex-wrap:nowrap; } #jUpdates { flex:1 1 0; min-width:0; max-width:100%; text-overflow:ellipsis; }
.tall { max-height:min(72vh, 560px); overflow:auto; } .tall th { position:sticky; top:0; background:var(--card); }
#jBody.busy { opacity:.55; transition:opacity .2s; }
.chart { position:relative; outline:none; touch-action:pan-y; } .chart:focus-visible { box-shadow:0 0 0 2px var(--accent); border-radius:8px; }   /* pan-y: on a phone a swipe up or down over a chart scrolls the page, a sideways drag moves the crosshair */
.chart .grid { stroke:var(--line); stroke-width:1; } .chart .axis0 { stroke:var(--muted); stroke-width:1; opacity:.6; }
.chart .tick { fill:var(--muted); font-size:11px; } .chart .plabel { fill:var(--text); font-size:12px; font-weight:600; }
.chart .pline { fill:none; stroke:var(--accent); stroke-width:2; stroke-linejoin:round; stroke-linecap:round; }
.chart .pdot { fill:var(--accent); stroke:var(--card); stroke-width:2; } .chart .cross { stroke:var(--muted); stroke-width:1; }
.ctip { position:absolute; top:4px; min-width:170px; padding:6px 9px; border-radius:8px; background:var(--card); border:1px solid var(--line); box-shadow:0 2px 10px rgba(0,0,0,.12); pointer-events:none; }
.ctip .tv { font-weight:600; } .ctip .tl { color:var(--muted); font-size:12px; }
.chart .mline { fill:none; stroke:var(--series2); stroke-width:2; stroke-linejoin:round; stroke-linecap:round; }
.chart .mband { fill:var(--series2); opacity:.12; } .chart .mdot { fill:var(--series2); stroke:var(--card); stroke-width:2; }
.legend { display:flex; flex-wrap:wrap; gap:4px 16px; font-size:12px; color:var(--muted); margin:4px 0 6px; }
.key { display:inline-block; width:16px; border-top:2px solid var(--accent); vertical-align:middle; margin-right:6px; }
.key.m { border-top-color:var(--series2); } .key.band { height:10px; border:0; border-radius:2px; background:var(--series2); opacity:.25; }
.ctip .tr { display:flex; align-items:center; gap:0; } .ctip .tr b { margin-right:6px; }
.change { padding:8px 0; border-bottom:1px solid var(--line); } .change table { margin-top:4px; }
tr.cur td { background:var(--chip); } h3.small { font-size:13px; margin:12px 0 6px; display:flex; gap:10px; align-items:baseline; }
a.mlink { color:inherit; text-decoration:none; border-bottom:1px dotted var(--muted); }
.orow { padding:8px 0; border-bottom:1px solid var(--line); font-size:13px; }
.orow .l1 { display:flex; flex-wrap:wrap; align-items:center; gap:4px 10px; } .orow .l1 button { margin-left:auto; }
.orow .l2 { margin-top:2px; color:var(--text); }
#login { max-width:360px; margin:12vh auto; } #login input { width:100%; padding:10px; border-radius:10px; border:1px solid var(--line); background:var(--card); color:var(--text); font:inherit; margin:8px 0; }
.navrow { display:flex; align-items:center; gap:8px; margin-top:8px; } .navrow nav { margin-top:0; flex:1; min-width:0; }
#navState { display:none; flex:none; }
.jnav { position:sticky; top:var(--stick, 0px); z-index:4; background:var(--bg); margin:0 0 10px; border-bottom:1px solid var(--line); }
.jnav .chips { flex-wrap:nowrap; overflow-x:auto; margin:0; padding:6px 0; scrollbar-width:none; } .jnav .chips::-webkit-scrollbar { display:none; }
.jnav .chip { flex:none; }
.jnav .prog { position:absolute; left:0; right:0; bottom:-1px; height:2px; overflow:hidden; }
.jnav .prog::after { content:""; position:absolute; top:0; bottom:0; left:-40%; width:40%; background:var(--accent); animation:slide 1.1s ease-in-out infinite; }
@keyframes slide { to { left:100%; } } @keyframes spin { to { transform:rotate(360deg); } }
.spin { display:inline-block; flex:none; width:16px; height:16px; border:2px solid var(--line); border-top-color:var(--accent); border-radius:50%; animation:spin .8s linear infinite; }
.wait { display:flex; align-items:center; justify-content:center; flex-wrap:wrap; gap:10px; padding:36px 12px; color:var(--muted); text-align:center; }
@media (prefers-reduced-motion: reduce) { .spin, .jnav .prog::after { animation:none; } .jnav .prog::after { left:0; width:100%; opacity:.6; } }
.grp { display:flex; align-items:center; gap:10px; margin:20px 0 8px; font-size:13px; font-weight:600; color:var(--muted); } .grp::after { content:""; flex:1; border-top:1px solid var(--line); }
.grp span { font-weight:400; font-size:12px; }
button.card { display:block; width:100%; text-align:left; font:inherit; color:var(--text); background:var(--card); border:1px solid var(--line); border-radius:12px; padding:12px; }
button.card.on { border-color:var(--accent); box-shadow:inset 0 0 0 1px var(--accent); }
.card .narrow { display:none; } #jTotals .card .s { min-height:4.5em; }   /* the lines the figures will take: nothing under the cards moves when they come */
.trio { grid-template-columns:repeat(4, minmax(0, 1fr)); }   /* today, yesterday, 7 days, all: one row */
#jTrioNote { margin:-6px 2px 10px; }
details.how { margin-top:6px; } details.how > summary { font-size:12px; margin:2px 0; } details.how > p { margin:4px 0 0; } details.how > .ops { margin:8px 0 0; }
p.more { margin:6px 0 0; }
#s-export .ops { margin-bottom:0; } #xScope { margin:0 0 8px; } #xNote { margin:8px 0 0; overflow-wrap:anywhere; }
#tab-journal table { border-collapse:separate; border-spacing:0; }
#tab-journal .scroll th:first-child, #tab-journal .scroll td:first-child { position:sticky; left:0; z-index:1; background:var(--card); }
#tab-journal .scroll tr.cur td:first-child { background:var(--chip); }
#tab-journal .tall th { z-index:2; } #tab-journal .tall th:first-child { z-index:3; }
#tab-journal .scroll.left th:first-child, #tab-journal .scroll.left td:first-child { box-shadow:1px 0 0 var(--line); }
.scroll.more { -webkit-mask-image:linear-gradient(to right, #000 calc(100% - 28px), transparent); mask-image:linear-gradient(to right, #000 calc(100% - 28px), transparent); }
/* the market filter: the label beside its chips (they wrap under each other, not under the label); the list of every
   market folded under 选市场, each group on a line of its own, its chips in line with the row's */
#jCoinRow { align-items:baseline; } #jCoinRow > .chips { flex:1 1 0; min-width:0; }
#jCoinsAll { margin-top:2px; } .mgrp { display:flex; align-items:baseline; gap:6px 10px; margin-top:6px; }
.mgrp .gname { flex:none; width:28px; font-size:12px; color:var(--muted); } .mgrp .chips { flex:1 1 0; min-width:0; margin:0; }
#jCoins .csel { align-self:center; margin-left:4px; }
section h2 .hint { font-size:12px; font-weight:400; color:var(--muted); margin-right:auto; }
#tab-journal td button.link[data-mkey] { font-size:inherit; text-align:left; }   /* a market's name that looks at it alone */
#jBody { scroll-margin-top:calc(var(--stick, 96px) + 52px); }
#jModelVerdict { margin:6px 0 0; }
/* 按挂价's market chips, many of them, on a phone: one row that swipes sideways (59 were most of a phone screen), .scroll
   fading its right edge; a desktop wraps them (a mouse does not swipe, and the row's scrollbar is hidden) */
#pMkts { position:relative; }
@media (max-width:640px) { #pMkts.line { flex-wrap:nowrap; overflow-x:auto; scrollbar-width:none; } #pMkts.line::-webkit-scrollbar { display:none; } #pMkts.line .chip { flex:none; } }
@media (max-width:640px) {
  .top { display:contents; } .head { padding-top:10px; }
  .stick { position:sticky; top:0; z-index:5; background:var(--bg); padding-bottom:6px; border-bottom:1px solid var(--line); margin-bottom:12px; }
  #runstate { display:none; } #navState { display:inline-block; }
  .trio { grid-template-columns:repeat(2, minmax(0, 1fr)); gap:8px; } .trio .card { padding:8px 10px; } .trio .card .v { font-size:16px; overflow-wrap:anywhere; }   /* two by two: four in a row leave a figure no room */
  .card .wide { display:none; } .card .narrow { display:inline; } #jTotals .card .s { min-height:3em; }
  #jRange { grid-template-columns:repeat(2, minmax(0, 1fr)); gap:8px; } #jRange .card { padding:10px; } #jRange .card:first-child { grid-column:1 / -1; } #jRange .card .v { font-size:18px; }
  .jnav .chips { gap:4px; } .jnav .chip { flex:1 0 auto; padding:4px 6px; text-align:center; }
}
</style>
</head>
<body>
<main>
  <div id="login" hidden>
    <section>
      <h2>预挂控制台</h2>
      <p class="muted" id="loginHint">输入 Railway 里设置的 WEB_KEY（或从 Telegram 机器人的菜单按钮打开，免密码）。</p>
      <input id="key" type="password" placeholder="WEB_KEY" aria-label="WEB_KEY" autocomplete="current-password">
      <button id="loginBtn">登录</button> <span id="loginMsg" class="bad" role="alert"></span>
    </section>
  </div>
  <div id="app" hidden>
    <div class="top" id="top">
      <div class="head">
        <div class="title"><h1>Polymarket 涨跌预挂</h1><span id="mode" class="badge"></span><span id="runstate" class="badge"></span><span id="acct" class="acct" hidden><button type="button" id="logoutBtn" class="secondary small">退出登录</button><button type="button" id="logoutAllBtn" class="link">退出所有设备</button></span></div>
        <div class="bar" id="bar"></div>
      </div>
      <div class="stick" id="stick">
        <div class="navrow"><nav id="nav" aria-label="页面"><a href="#overview" data-tab="overview">概览</a><a href="#settings" data-tab="settings">参数</a><a href="#orders" data-tab="orders">订单</a><a href="#journal" data-tab="journal">复盘</a></nav><span id="navState" class="badge"></span></div>
        <div id="staleNote" class="notice bad" role="alert" hidden></div>
        <div id="topWarn" class="notice" role="status" hidden></div>
      </div>
    </div>
    <div class="ops"><button id="pauseBtn" class="secondary">⏸ 暂停并撤单</button><button id="resumeBtn">▶️ 恢复挂单</button><button id="emergencyBtn" class="danger">🛑 紧急停止</button></div>

    <div id="tab-overview">
      <div id="health" class="health" role="status" aria-label="体检"></div>
      <div id="healthMore" class="notice" hidden></div>
      <div id="blocked" class="notice" hidden><span id="blockedText"></span> <button id="rebindBtn" class="danger">改绑当前账户</button></div>
      <div id="hold" class="notice" hidden></div>
      <div class="cards" id="cards"></div>
      <div class="grid2">
        <section><h2>运行情况</h2><div class="kv" id="info"></div></section>
        <section id="pendingSec"><h2>待处理</h2><div id="pending"></div></section>
      </div>
      <section><h2>挂着的单（开场最近的 40 档）<a class="link" href="#orders" data-goto="orders">全部订单 →</a></h2><div class="scroll"><table id="upcoming"></table></div></section>
      <section><h2>有成交的场次<a class="link" href="#journal" data-goto="journal">复盘 →</a></h2><div class="scroll"><table id="fills"></table></div></section>
      <section><h2>最近的问题</h2><div id="errors" class="muted"></div></section>
    </div>

    <div id="tab-settings" hidden>
      <div class="notice">点选项或保存后<b>立即生效</b>并保存下来（重启后照旧）；网页上的值优先于 Railway 变量。<details><summary>更多说明</summary>和新设置一致的挂单原样保留（排队位置不丢），不一致的撤掉后按新设置重挂。私钥、API Key、Token、钱包只能在 Railway 变量里改。</details></div>
      <div id="settingsBody"><p class="muted">正在读取设置…</p></div>
      <p><button id="resetAll" class="secondary" disabled>清除全部网页设置（回到 Railway 变量）</button></p>
    </div>

    <div id="tab-orders" hidden>
      <section>
        <h2><span class="chips" id="orderTabs"></span><select id="coinFilter" aria-label="按市场筛选订单"><option value="">全部市场</option></select></h2>
        <div class="scroll"><table id="orderTable"></table></div><div id="orderList" hidden></div>
        <p class="muted small" id="orderMore"></p>
      </section>
    </div>

    <div id="tab-journal" hidden>
      <div class="cards trio" id="jTotals"></div>
      <p class="muted small" id="jTrioNote">这四张是全部记录，不受下面的筛选影响；点一张只看那段时间</p>
      <section>
        <div class="frow"><b>时间</b><span class="chips" id="jRanges"></span></div>
        <div class="frow" id="jCustom" hidden><input type="datetime-local" id="jFrom" aria-label="开始"><span>～</span><input type="datetime-local" id="jTo" aria-label="结束"><button class="small" id="jApply">筛选</button></div>
        <div class="frow" id="jUpdateRow" style="margin-top:6px"><b>更新</b><select id="jUpdates" aria-label="从哪一次更新开始看" disabled><option value="">从某一次更新开始看…</option></select></div>
        <div class="frow" id="jCoinRow" style="margin-top:6px"><b>币种</b><span class="chips" id="jCoins"></span></div>
        <div id="jCoinsAll" hidden></div>
        <div class="frow" style="margin-top:6px"><b>时段</b><span class="chips" id="jDays"></span></div>
        <details class="how"><summary>筛选说明</summary><p class="muted small">按开场时间（北京时间）、币种和时段筛选：下面所有内容和导出的文件都只算这些场次；最上面四张卡片（今天 / 昨天 / 近 7 天 / 累计）是全部记录，不受筛选影响（点一张 = 选那段时间）。「上次更新起」= 最近一次改参数或交易逻辑更新到现在，想从更早的某一次看起就在「更新」里选。周末 = 北京时间周六 00:00 ～ 周一 08:00 开场的场次。</p></details>
      </section>
      <div class="jnav" id="jNav" role="navigation" aria-label="复盘的各部分" hidden><div class="chips" id="jNavChips"></div><div class="prog" id="jProg" role="status" aria-label="计算中" hidden></div></div>
      <div class="wait" id="jWait" role="status"><i class="spin" id="jSpin"></i><span id="jWaitText">正在计算复盘…记录多的时候要几秒</span><button class="small" id="jRetry" hidden>重试</button></div>
      <div id="jBody" hidden>
      <p class="warn" id="jUnverified" hidden></p>
      <div class="cards" id="jRange"></div>

      <div class="grp sec" id="g-result" role="heading" aria-level="2">结果</div>
      <section class="sec" id="s-day"><h2>每日汇总：每天的盈亏（北京时间，按开场日）</h2><p id="jDayHead"></p><div class="scroll"><table id="jDay"></table></div>
        <details class="how"><summary>怎么看</summary><p class="muted small" id="jDayNote"></p></details></section>
      <section class="sec" id="jChartBox" hidden><h2>累计盈亏（已结算）<button type="button" class="chip" id="jChartMode" aria-pressed="false" hidden>叠加模型 EV 和运气范围</button></h2>
        <div class="legend" id="jModelLegend" hidden></div>
        <div id="jChart" class="chart" tabindex="0" aria-label="累计盈亏图，左右方向键看每一天"></div>
        <p class="small" id="jModelVerdict" hidden></p>
        <details class="how" id="jModelMore" hidden><summary>曲线每个点的数字</summary><div class="scroll tall"><table id="jModelPoints"></table></div></details>
        <details class="how"><summary>怎么看</summary><p class="muted small" id="jModelNote"></p></details></section>
      <section class="sec" id="s-coin"><h2>按市场<span class="hint" id="jCoinHint" hidden>点市场名只看那个市场</span></h2><div class="scroll"><table id="jCoin"></table></div>
        <details class="how"><summary>怎么看</summary><p class="muted small" id="jCoinNote"></p></details></section>

      <div class="grp sec" id="g-why" role="heading" aria-level="2">原因<span>钱是怎么赚的、在哪亏的</span></div>
      <section class="sec" id="s-price"><h2>按挂价：哪个价格赚钱</h2><div class="chips" id="pMkts" hidden></div><div class="scroll"><table id="jPrice"></table></div>
        <details class="how"><summary>怎么看</summary><p class="muted small">「买到的那一边赢的比例」低于「保本比例」（= 价格）的价格在亏钱。点价格列出这个价格成交的每一场，亏得最多的在前。成交率只算已经开场的场次。表上面那排按钮只看一个市场：只换这张表，不改整页的筛选；「看场次」也只列那个市场的。</p></details>
        <div id="jPriceDetail"></div></section>
      <section class="sec" id="s-take"><h2>按被吃的份数：挂多了是不是被针对</h2><p id="jTakeVerdict"></p><div class="scroll"><table id="jTake"></table></div>
        <details class="how"><summary>怎么看</summary><p class="muted small">一场里单边多出来的份数（配成对的不算）按多少分组。知道方向的人会把挂着的全扫掉，不知道的只吃一点：所以被吃得越多、赢的比例越低，就是大单在针对这个市场，把这个市场的份数降下来、去掉更深的档位，或者不挂。先在上面选一个币种再看。</p></details></section>
      <section class="sec" id="s-side"><h2>按方向：配对和单边</h2><div class="scroll"><table id="jSide"></table></div>
        <details class="how"><summary>怎么看</summary><p class="muted small">一涨一跌配成对的份数不管谁赢都回 $1（锁定价差）；多出来的单边份数靠结果赢输。三行加起来就是已结算盈亏。</p></details></section>

      <div class="grp sec" id="g-when" role="heading" aria-level="2">时段<span>周末和工作日、一天里的钟点</span></div>
      <section id="jWeekendBox" class="sec" hidden><h2>周末 vs 工作日</h2><p id="jWeekendVerdict"></p>
        <div class="scroll"><table id="jWeekendSplit"></table></div>
        <h3 class="small">周末的四段</h3><div class="scroll"><table id="jWeekendParts"></table></div>
        <h3 class="small">逐个周末（点一行只看那个周末）</h3><div class="scroll"><table id="jWeekendEach"></table></div>
        <details class="how"><summary>怎么看</summary><p class="muted small" id="jWeekendNote"></p></details></section>
      <section class="sec" id="s-hour"><h2>按开场时段（北京时间几点）</h2><div class="scroll"><table id="jHour"></table></div><p class="muted small" id="jHourNote"></p></section>

      <div class="grp sec" id="g-tune" role="heading" aria-level="2">调参<span>撤单时间、排队、改完有没有变好</span></div>
      <section class="sec" id="s-cancel"><h2>撤单时间回放：开场前几秒撤单最好</h2><p id="cAdvice"></p><p class="small" id="cConf"></p><div id="cLate" hidden></div><div id="cOdd" hidden></div><div class="scroll"><table id="cRows"></table></div>
        <details class="how" id="cByMarket" hidden><summary>各市场回放的数字</summary><p class="muted small">按市场分开回放：每个市场按它自己的场次各算一遍，和它现在设的撤单时间比（那个时间算不出来时，和当时实际比）。每个市场的建议也在「结果」的「按市场」表里（撤单建议一列）。</p><div class="scroll"><table id="cMarkets"></table></div></details>
        <details class="how"><summary>怎么看</summary><p class="muted small" id="cNote"></p></details></section>
      <section class="sec" id="s-times"><h2>什么时候成交的（按成交时刻）</h2><div class="scroll"><table id="cTimes"></table></div>
        <details class="how"><summary>怎么看</summary><p class="muted small">买的那一边最后赢的比例低于保本线（=买价），这个时段的成交就是亏的：撤单时间应该提前到它之前。</p></details></section>
      <section class="sec" id="s-speed"><h2>抢排队速度（第一档，开放后几秒挂上）</h2><div class="scroll"><table id="jSpeed"></table></div>
        <div id="jPushBox" hidden><p class="small" style="margin:10px 0 4px"><b>比交易所广播新市场晚几秒挂上</b><span class="muted">（只算收到广播的场次，12-16 起）</span></p>
          <div class="scroll"><table id="jPush"></table></div></div>
        <details class="how"><summary>怎么看</summary><p class="muted small">交易所说「能下单」之后 1～4 秒才广播新市场，别人的第一波单在广播那一刻进场，所以上表「2 秒内」的行基本不会有。排得靠不靠前看「比广播晚几秒」：「广播后 0.5 秒内」就是和第一波一起到的。挂得越快排队越靠前、成交越多；如果挂慢的那几行双边率低、亏钱，说明吃到的多是知道方向的单。</p></details></section>
      <section class="sec" id="s-changes"><h2>改参数前后对比</h2><div id="jChanges" class="small"></div>
        <details class="how" id="jChangesHow"><summary>怎么看</summary><p class="muted small">按开场时间分前后，两段一样长（改之前不早于上一次改参）；改之后的时间短、场次少时先别下结论。</p></details></section>

      <div class="grp sec" id="g-detail" role="heading" aria-level="2">明细</div>
      <section class="sec" id="s-market"><h2>按市场：每一场的盈亏<span class="chips" id="mSort"></span></h2><div class="scroll"><table id="jMarket"></table></div><p class="muted small" id="mNote"></p></section>
      <section class="sec" id="s-detail"><h2>成交明细（每一档，最近 200 条）</h2><div class="scroll"><table id="jDetail"></table></div><p class="muted small" id="jMore"></p></section>

      <div class="grp sec" id="g-export" role="heading" aria-level="2">导出</div>
      <section class="sec" id="s-export">
        <p class="muted small" id="xScope"></p>
        <div class="ops"><button id="xlsxAll">导出 Excel（全部表）</button><button class="secondary" id="xlsxSend" hidden>发到 Telegram</button></div>
        <p class="small" id="xNote" role="status" hidden></p>
        <details class="how"><summary>只要其中一张表（CSV）</summary><div class="ops"><button class="secondary" id="csvMarkets">市场盈亏</button><button class="secondary" id="csvDaily">每日汇总</button><button class="secondary" id="csvDetail">成交明细</button><button class="secondary" id="csvQuotes">全部报价</button><button class="secondary" id="csvCancel">撤单时间复盘</button><button class="secondary" id="csvPunctual">撤单准时（每一场）</button></div></details>
      </section>
      </div>
    </div>
    <p class="muted small" id="stamp"></p>
  </div>
</main>
<div id="toast" class="toast" role="status" aria-live="polite" hidden></div>
<script>
const PAGE_VERSION = "__PAGE_VERSION__";
// Telegram's script never holds the page up: where telegram.org cannot be reached a script in the head left the page
// blank until the browser gave up (20 s and more). Opened inside Telegram, the page waits for it (its sign-in needs
// it, and Telegram reaches telegram.org); in a browser it is not loaded at all (audit 12-08: it came after the page
// had loaded, and a script from another site ran beside the session in every browser; its sign-in data comes only
// from what Telegram puts in the address, which inTelegram reads).
const TG_SCRIPT = "https://telegram.org/js/telegram-web-app.js";
// Inside Telegram there is a bridge to the app: its proxy object (the phone and desktop apps) or the frame of Telegram
// Web (no other site may frame the page). The address alone is anyone's link (12-16: a link with #tgWebAppVersion=…
// put an ordinary browser in Telegram's way, and its confirmations, 🛑 among them, went to a Telegram that was not there)
const bridged = (() => { try { return !!window.TelegramWebviewProxy || window.parent !== window || !!(window.external && "notify" in window.external); } catch (e) { return false; } })();
const inTelegram = bridged && (/tgWebApp/.test(location.hash) || !!window.TelegramWebviewProxy || (() => { try { return !!sessionStorage.getItem("__telegram__initParams"); } catch (e) { return false; } })());
let tg = null, initData = "", native = false;
function loadTelegram(waitMs) {
  return new Promise((done) => {
    const s = document.createElement("script"); s.src = TG_SCRIPT; s.async = true;
    let late = false;
    const stop = waitMs ? setTimeout(() => { late = true; done(); }, waitMs) : null;
    // one that comes after the wait still signs the page in (the login form was up by then, and stayed up)
    s.onload = () => { clearTimeout(stop); if (!late) return done(); bootTelegram(); if (initData) go(state.tab); };
    s.onerror = () => { clearTimeout(stop); done(); };
    document.head.appendChild(s);
  });
}
function bootTelegram() {
  tg = (window.Telegram && window.Telegram.WebApp) || null;
  if (tg) { tg.ready(); tg.expand(); }
  initData = tg ? tg.initData || "" : "";
  native = !!(tg && tg.isVersionAtLeast && tg.isVersionAtLeast("6.2"));
}
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const money = (v) => v == null ? "—" : (v < 0 ? "-$" : "$") + Math.abs(Number(v)).toFixed(2);
// a window's need: one figure, or the markets' least and most when some have their own strategy
const perWindow = (d) => d.window_low != null && d.window_low !== d.window_high ? `${money(d.window_low)}～${money(d.window_high)}` : money(d.window_high ?? d.window_usd);
const someShort = (d) => d.balance != null && d.window_low != null && d.balance >= d.window_low;   // short of the most only
const signed = (v) => v == null ? "—" : `<span class="${v >= 0 ? "good" : "bad"}">${v >= 0 ? "+" : "-"}$${Math.abs(Number(v)).toFixed(2)}</span>`;
const pct = (v) => v == null ? "—" : Number(v).toFixed(1) + "%";
// a lead in the tables: to the second under ten minutes, then whole minutes, then hours (from one minute up it was
// rounded to minutes: a cancel confirmed 113.5 s before the start and one 119.6 s both read 开场前 2 分, 89 s read 1 分)
// a cancel time as the review's advice says it (journal.secs_label): 45 秒, 90 秒, 7 分 (the button read 420 秒 under
// advice saying 7 分)
function secsLabel(v) { return v < 120 || v % 60 ? v + " 秒" : v / 60 + " 分"; }
function secs(v) {
  if (v == null) return "—";
  if (v >= 3600) return (v / 3600).toFixed(1) + " 小时";
  const s = Math.round(v);
  return s >= 600 ? Math.round(s / 60) + " 分" : s >= 60 ? Math.floor(s / 60) + " 分" + (s % 60 ? " " + (s % 60) + " 秒" : "") : s + " 秒";
}
// a lead before the start (before: 开场前 in front); one after it, a fill or a cancel confirmed once the window was
// open, reads 开场后 (12-17 audit: it read 开场前 -3 秒, and -5 秒 under 首次成交距开场)
function lead(v, before) {
  if (v == null) return "—";
  return Math.round(v) < 0 ? "开场后 " + secs(-v) : (before ? "开场前 " : "") + secs(v);
}
const store = { get(k, d) { try { return localStorage.getItem(k) ?? d; } catch (e) { return d; } }, set(k, v) { try { localStorage.setItem(k, v); } catch (e) {} } };
const ask = (q) => new Promise((ok) => { if (native) { try { return tg.showConfirm(q, ok); } catch (e) {} } ok(window.confirm(q)); });
let toastTimer = null;
function toast(text, err) { const t = $("toast"); t.textContent = text; t.className = "toast" + (err ? " err" : ""); t.hidden = false; clearTimeout(toastTimer); toastTimer = setTimeout(() => t.hidden = true, err ? 7000 : 4000); }
async function api(path, opts = {}) {
  const headers = Object.assign({"Content-Type": "application/json"}, opts.headers || {});
  if (initData && /^[\x20-\x7e]*$/.test(initData)) headers["X-Telegram-Init-Data"] = initData;   // Telegram's is plain ASCII: other letters
                                                                                           // made fetch() throw, and no request went
  const ctl = new AbortController(); const timer = setTimeout(() => ctl.abort(), opts.timeout || 15000);
  try {
    const r = await fetch(path, Object.assign({credentials: "same-origin", signal: ctl.signal}, opts, {headers}));
    if (r.status === 401) { showLogin(await r.json().catch(() => ({}))); throw new Error("sign in"); }
    const ct = r.headers.get("Content-Type") || "", cd = r.headers.get("Content-Disposition") || "";
    const star = /filename\*=UTF-8''([^;]+)/i.exec(cd), plain = /filename="([^"]+)"/i.exec(cd);
    let name = ""; try { name = star ? decodeURIComponent(star[1]) : plain ? plain[1] : ""; } catch (e) { name = plain ? plain[1] : ""; }
    return {status: r.status, name, data: ct.includes("spreadsheetml") ? await r.blob() : ct.includes("json") ? await r.json().catch(() => ({})) : await r.text()};
  } finally { clearTimeout(timer); }
}
// what the answer to a write says: done only when the server said so; anything else (an error page, a body that is not
// JSON) may or may not have taken, and says so
function said(r, done) {
  if (!r || !r.data || typeof r.data !== "object" || r.data instanceof Blob) return {ok: false, text: `没收到明确的结果（HTTP ${r ? r.status : "?"}）：可能没生效，刷新后核对`};
  const ok = r.status === 200 && r.data.ok !== false;
  return {ok, text: r.data.message || r.data.error || (ok ? done : `没成功（HTTP ${r.status}）`)};
}
const LOST = "没收到结果（超时或断网）：可能已经生效，刷新后核对";
function showLogin(info) {
  $("app").hidden = true; $("login").hidden = false;
  let out = ""; try { out = sessionStorage.getItem("loggedOut") || ""; sessionStorage.removeItem("loggedOut"); } catch (e) {}   // logout()
  // Telegram's sign-in data is taken for 7 days from when the page was opened (INIT_DATA_MAX_AGE_S): a page kept open
  // longer is told that, not to check TELEGRAM_CHAT_ID
  const signedAt = initData ? Number(new URLSearchParams(initData).get("auth_date")) || 0 : 0;
  if (initData) $("loginHint").textContent = signedAt && Date.now() / 1000 - signedAt > 7 * 86400 ? "这个页面开了 7 天以上，Telegram 的验证过期了：关掉后从机器人重新打开；或输入 WEB_KEY。"
    : "Telegram 验证没通过：确认 TELEGRAM_CHAT_ID 是你自己的用户 ID；或输入 WEB_KEY。";
  else if (info && info.web_key === false) $("loginHint").textContent = "还没设置 WEB_KEY：在 Railway 的 Variables 里加上 WEB_KEY（至少 12 位）后重新部署。";
  else if (out) $("loginHint").textContent = (out.startsWith("all") ? "已退出所有设备：所有浏览器都要重新输入 WEB_KEY 登录。" : "已退出登录。") +
    (out.endsWith("unsaved") ? "（作废记录没写进磁盘：服务重启前一直作废，重启后旧的登录又能用；要彻底作废就换 WEB_KEY）" : "");
}
$("loginBtn").onclick = async () => {
  if ($("loginBtn").disabled) return;
  $("loginBtn").disabled = true; $("loginMsg").textContent = "";
  try {
    const r = await fetch("/api/login", {method: "POST", credentials: "same-origin", headers: {"Content-Type": "application/json"}, body: JSON.stringify({key: $("key").value})});
    // in: the key typed is not kept in the page (12-17: it stayed in the hidden field, readable for as long as the tab was open)
    if (r.status === 200) { $("key").value = ""; $("login").hidden = true; $("app").hidden = false; go(state.tab); }
    else {
      // a wrong key says the operator hears of it (where a notice goes: the answer's `told`); a source shut out is
      // told for how long, and whether by its own wrong keys or by everyone's (`why`: someone who typed none was told
      // they mistyped too often), apart from the two logins at once that are only asked to try again
      let why = {};
      try { why = await r.json(); } catch (e) {}
      $("loginMsg").textContent = r.status === 401 ? "WEB_KEY 不对" + (why && why.told ? "（输错会通知管理员）" : "")
        : r.status === 429 ? (!why || why.error !== "too many attempts" ? "点得太快，稍后再试"
          : why.why === "all" ? "有人在大量试密码，登录先关 10 分钟（已登录的页面和 Telegram 里的控制台不受影响）" : "输错太多，过 10 分钟再试")
        : `服务器出错（HTTP ${r.status}），稍后再试`;
    }
  } catch (e) { $("loginMsg").textContent = "连不上服务器：检查网络后再试"; }
  finally { $("loginBtn").disabled = false; }
};
$("key").addEventListener("keydown", (e) => { if (e.key === "Enter") $("loginBtn").click(); });
// 退出登录 (12-17): this browser's session ended on the server (a copy of its cookie is refused too) and its cookie
// cleared; 退出所有设备: every browser's. The page is loaded again: none of the data stays in it, and the login form
// says what happened. Offered to a browser signed in by its cookie alone (renderTop): Telegram signs its own in.
async function logout(all) {
  if (all && !(await ask("所有浏览器都要重新输入 WEB_KEY 登录（Telegram 里的不受影响），确定？"))) return;
  let r;
  try { r = await api("/api/logout", {method: "POST", body: JSON.stringify(all ? {all: true} : {})}); }
  catch (e) { if (String(e.message) !== "sign in") toast("没退出：连不上服务器，稍后再试", true); return; }
  if (r.status !== 200 || !r.data || r.data.ok !== true) { toast(`没退出（HTTP ${r.status}），稍后再试`, true); return; }
  try { sessionStorage.setItem("loggedOut", (all ? "all" : "one") + (r.data.saved === false ? "-unsaved" : "")); } catch (e) {}
  location.reload();
}
$("logoutBtn").onclick = () => logout(false);
$("logoutAllBtn").onclick = () => logout(true);

// how tall the part of the header that stays in sight is (all of it on a wide screen, the tabs and the notices on a
// phone): what sticks under it, and what is jumped to, clears it
function measure() {
  const top = $("top"), el = getComputedStyle(top).display === "contents" ? $("stick") : top;
  const h = Math.ceil(el.getBoundingClientRect().height);
  if (h) document.documentElement.style.setProperty("--stick", h + "px");
}
if (window.ResizeObserver) { const seen = new ResizeObserver(measure); seen.observe($("top")); seen.observe($("stick")); }
window.addEventListener("resize", measure);
// the run state twice: beside the title, and beside the tabs, where it stays in sight on a phone (the title and the
// figures under it scroll away there; they took a fifth of the screen)
function runState(text, kind, title) { for (const id of ["runstate", "navState"]) { const b = $(id); b.textContent = text; b.className = "badge " + kind; b.title = title || ""; } }
const TABS = ["overview", "settings", "orders", "journal"];
// The tab the page opens on: the one its address names; else 复盘 at /journal; else the one remembered. Inside Telegram
// the address carries the sign-in data (#tgWebAppData=…), not a tab: taken for one, it fell to 概览 and was remembered
// as that, so the console opened from the bot's button always started on 概览, at /journal too.
function firstTab() { const h = (location.hash || "").slice(1); return TABS.includes(h) ? h : location.pathname === "/journal" ? "journal" : store.get("tab", "overview"); }
// jFrom, jTo: the custom range's bounds; jSince: the start of 从某一次更新开始看 (it was kept in jFrom: 自定义 then opened
// on a start later than its end). A start remembered there by the page before this one is taken over.
const state = { tab: firstTab(), ordersTab: store.get("ordersTab", "open"), coin: store.get("coin", ""), report: null,
  jRange: store.get("jRange", "all"), jFrom: store.get("jFrom", ""), jTo: store.get("jTo", ""), mSort: store.get("mSort", "time"),
  jSince: store.get("jSince", "") || (store.get("jRange", "all") === "since" ? store.get("jFrom", "") : ""),
  jDay: store.get("jDay", "all"), journal: null };
let timer = null, tickSeq = 0;
function go(tab, push) {
  if (!TABS.includes(tab)) tab = "overview";
  state.tab = tab; store.set("tab", tab);
  // Telegram's sign-in data stays in the address until its script has read it: a script that came after the wait found
  // the tab's name there instead
  const held = inTelegram && !tg && /tgWebApp/.test(location.hash);
  if (!held && location.hash !== "#" + tab) history[push ? "pushState" : "replaceState"](null, "", "#" + tab);
  for (const t of TABS) $("tab-" + t).hidden = t !== tab;
  for (const a of document.querySelectorAll("nav a")) {
    a.className = a.dataset.tab === tab ? "on" : "";
    if (a.dataset.tab === tab) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  }
  if (state.report) renderTop(state.report);
  if (state.fail) renderStale();   // the last read failed: the header went back to the old state as if it were now, until the next miss
  if (tab === "journal") redrawCharts();
  tick(true);
}
document.querySelectorAll("nav a").forEach((a) => a.onclick = (e) => { e.preventDefault(); go(a.dataset.tab, true); });
document.querySelectorAll("[data-goto]").forEach((a) => a.onclick = (e) => { e.preventDefault(); go(a.dataset.goto, true); });
async function tick(first) {
  // every call starts a new chain and ends the one before: an older tick still waiting for its answer stops there,
  // and only the newest schedules the next (a tab switched while a read was out once left two chains running)
  const seq = ++tickSeq; clearTimeout(timer);
  try {
    const st = await api("/api/status");
    if (seq !== tickSeq) return;
    if (st.status === 200 && st.data && st.data.page && st.data.page !== PAGE_VERSION) { location.reload(); return; }  // a new version deployed
    if (st.status === 200 && st.data && typeof st.data === "object") {
      state.report = st.data; state.okAt = Date.now(); state.fail = ""; renderTop(st.data); if (state.tab === "overview") renderOverview(st.data);
    } else { state.fail = `读状态失败（HTTP ${st.status}）`; renderStale(); }
    if (state.tab === "settings") await loadSettings(!first);
    if (seq !== tickSeq) return;
    if (state.tab === "orders") await loadOrders();
    if (seq !== tickSeq) return;
    if (state.tab === "journal" && (first || Date.now() - (state.jAt || 0) > 60000)) loadJournal();  // not awaited: the top bar keeps updating while a long review is worked out
    $("app").hidden = false; $("login").hidden = true;
  } catch (e) {
    if (String(e.message) === "sign in" || seq !== tickSeq) return;
    state.fail = "连不上服务器"; renderStale(); $("app").hidden = false; $("login").hidden = true;
  }
  if (seq === tickSeq) timer = setTimeout(() => tick(false), state.tab === "overview" ? 5000 : 10000);
}
function renderStale() {
  // the status could not be read: the state shown is as old as the last good read, and the header says so (a green
  // 运行中 from minutes ago is not shown as now)
  const age = state.okAt ? Math.round((Date.now() - state.okAt) / 1000) : null;
  runState("状态未知", "stale", state.fail || "");
  $("staleNote").hidden = false;
  $("staleNote").textContent = `⚠️ ${state.fail}：` + (age == null ? "还没读到过状态" : `页面上是 ${age} 秒前的数据`) + "，自动重试中。紧急情况仍可点下面的按钮";
  measure();
}

function renderTop(d) {
  $("mode").textContent = d.mode; $("mode").className = "badge " + (d.live ? "live" : "paper");
  $("acct").hidden = d.via !== "cookie" || inTelegram;   // 退出登录: a browser's own session (not Telegram's, not a Bearer key)
  // the process running is not the same as new orders being placed: a hold (risk, cooldown) or a block says so here,
  // on every tab, and the other tabs say why under the header (the overview says it in full)
  const hold = !d.blocked && !d.paused ? (d.hold || d.cooldown || "") : "";
  // the first seconds of a start (the account not checked yet) are not a stop: said as starting, no 改绑 offered
  runState(d.starting ? "启动中" : d.blocked ? "不工作" : d.paused ? "已暂停" : hold ? "暂不新挂" : "运行中", d.starting ? "hold" : d.blocked ? "stop" : d.paused ? "pause" : hold ? "hold" : "run", d.blocked || hold || "");
  $("staleNote").hidden = true;
  const why = d.starting ? "⏳ " + d.blocked : d.blocked ? "⛔ 不工作：" + d.blocked : hold ? "⏳ 暂不新挂：" + hold : "";
  $("topWarn").hidden = !why || state.tab === "overview"; $("topWarn").textContent = why;
  const t = d.today || {};
  const going = d.withdrawing || 0;   // of the resting orders, those being withdrawn (on the book till the cancel is confirmed)
  $("bar").innerHTML = [`挂着 <b>${d.windows}</b> 场 <b>${d.resting - going}</b> 张` + (going ? ` <span class="muted">另有 ${going} 张正在撤</span>` : ""), `余额 <b>${money(d.balance)}</b>`,
    `每场占用 ${perWindow(d)}` + (d.buffer != null && d.buffer < 0 ? ` <span class="warn">${someShort(d) ? "有的市场余额不够挂满一场" : "余额不够挂满一场"}</span>` : ""), `今日盈亏 ${signed(t.pnl || 0)}`, d.unknown ? `<span class="warn">状态不明 ${d.unknown}</span>` : "", `更新 ${esc(d.now_text)}`]
    .filter(Boolean).map((x) => `<span>${x}</span>`).join("");
  $("pauseBtn").disabled = d.paused; $("resumeBtn").disabled = !d.paused;
  $("stamp").textContent = "北京时间 " + d.now_text;
  measure();
}
function card(k, v, s) { return `<div class="card"><div class="k">${esc(k)}</div><div class="v">${v}</div><div class="s">${s || ""}</div></div>`; }
function cancelNote(t) {
  // how late the cancels were confirmed after their time, and the orders past it whose cancel is not confirmed yet
  if (!t) return "中位";
  if (t.stuck) return `中位<br><span class="warn">${t.stuck} 张单过了撤单时间还没确认撤掉（最久 ${t.stuck_max} 秒），每 2 秒再撤；撤不掉的到${esc(t.backstop)}自己失效</span>`;
  if (!t.n) return "中位";
  const slow = t.max >= 5;
  return `中位<br>比设定晚 ${t.median.toFixed(1)} 秒，最慢 <span class="${slow ? "warn" : ""}">${t.max.toFixed(1)} 秒</span>（最近 ${t.n} 次）`;
}
const REDEEM = {pending:"待领取", retry:"重试中", done:"已领取", failed:"领取失败", manual:"需手动领取", wait:"等自动领取", none:"—", "":""};
// the 领取 cell: the state the server shows (claim: 等自动领取 for a win Polymarket claims by itself), its note under it
function claimCell(q) {
  const state = q.claim ?? q.redeem ?? "", note = q.claim_note ?? q.redeem_error ?? "";
  return `<td title="${esc(note)}">${esc(REDEEM[state] ?? state)}` +
    (note ? `<div class="muted small">${esc(note.length > 60 ? note.slice(0, 60) + "…" : note)}</div>` : "") + "</td>";
}
const STATE = {open:"挂着", placing:"发送中", unknown:"状态不明", gone:"已撤/核对中", final:"已结束", rejected:"被拒", not_sent:"没发出", not_found:"没挂上"};
// The overview's health strip (12-17): what needs a look, a few words each, coloured by how much (bad: no new orders
// or a stop; warn: look at it; info: how the bot works now). A tap opens what it is about under the strip, or goes to
// where the page says it in full (the notices under it, 待处理). Nothing to look at: one calm line. What one cause
// says twice is said once: the hold's own chip only when no other chip names its cause, the funds' when they are full.
// 不再提醒 of the no-risk-limit chip, kept in this browser until a limit is set (taken off again: said again)
const NO_LIMITS_KEY = "noLimitsHide";
function healthItems(d) {
  const out = [], add = (key, sev, label, more, go, acts) => out.push({key, sev, label, more: more || "", go: go || "", acts: acts || []});
  if (d.blocked) add("blocked", d.starting ? "info" : "bad", d.starting ? "⏳ 启动中" : "⛔ 不工作", "", "blocked");
  if (d.paused && !d.blocked) add("paused", "warn", "⏸ 已暂停", "", "hold");
  if (d.risk) add("risk", "bad", "⛔ 风控：暂不新挂", d.risk);
  if (d.cooldown) add("cooldown", d.cooldown_pause ? "bad" : "warn", d.cooldown_pause ? "⛔ 交易所暂停收新单" : "⏳ 接口冷却",
    (d.cooldown_pause ? "交易所暂停收新单（不是限流；已挂的单不受影响）：" : "接口冷却：") + d.cooldown);
  if (d.refused) add("refused", "bad", "⛔ 交易所拒单", "", "pendingSec");
  else if (d.refused_hour) add("refused", "warn", `🧾 1 小时拒单 ${d.refused_hour} 次`, "", "pendingSec");
  if (d.v2) add("v2", "bad", "⛔ V2 市场不挂", d.v2);
  if (d.twins >= 6) add("twins", "bad", "⛔ 像是还有一个机器人", "", "pendingSec");
  if (d.unknown) add("unknown", "warn", `⚠️ 状态不明 ${d.unknown} 张`, `${d.unknown} 张单状态不明：按订单哈希核对中，约 2 分钟内有结论`);
  if (d.balance_stale) add("balance", "warn", "⚠️ 余额过期", `余额 ${d.balance_age} 秒没读到新的（读余额一直失败）：不按过期的余额新挂`);
  if (d.snapshot_stale) add("snapshot", "warn", "⚠️ 账户快照过期", `账户快照是 ${d.snapshot_age} 秒前的：不按过期的快照新挂`);
  if (d.hold && !d.blocked && !d.paused && !d.risk && !d.cooldown && !d.refused && !d.balance_stale && !d.snapshot_stale)
    add("hold", "warn", "⏳ 暂不新挂", "", "hold");
  if (d.feed_down != null && d.feed_down >= 60) add("feed", "warn", `📡 新市场推送断了 ${secs(d.feed_down)}`,
    `新市场推送：${d.feed}。这期间第一张单按固定秒数发，排队可能靠后；自动重连`);
  if (d.rate && d.rate.limited_hour) add("rate", "warn", `🐢 1 小时限流 ${d.rate.limited_hour} 次`, "", "pendingSec");
  const full = d.funds_shared && d.shared_room != null && d.shared_room <= 0;
  if (d.funds_shared) add("funds", full ? "warn" : "info", full ? "💰 挂单占满余额" : "💰 按整个账户核对余额",
    "交易所按整个账户核对余额：所有挂单合计不超过余额，开场最近的先挂" + (full ? "；挂单已占满余额，其余场次等前面的撤单" :
      d.shared_room != null ? `；还能再挂 ${money(d.shared_room)}` : "") + (d.budget_note ? "。资金：" + d.budget_note : ""));
  if (d.budget_note && !full) {
    const first = d.budget_note.split("；")[0].split(/[（：]/)[0], more = d.budget_note.includes("；");
    add("budget", /在换单/.test(first) && !more ? "info" : "warn", "💰 " + first + (more ? " 等" : ""), "", "hold");
  }
  const lim = d.order_limit;
  if (lim) add("slots", lim.room < 2 ? "warn" : "info", `📋 挂单数 ${lim.open}/${lim.limit}`,
    `交易所的挂单数上限按 ${lim.limit} 张算（${lim.at} 被拒时记下），现在 ${lim.open} 张，留 ${lim.margin} 张余量` +
    (lim.room < 2 ? "：没有空位了，开场最近的场次先挂，前面的撤单后再挂后面的" : `，还能挂 ${lim.room} 张`) + `；${lim.until} 后再试更多`);
  // live with no risk limit at all (12-17): a reminder, low-key (the calm line stays), not a stop
  const anyLimit = (d.limits && (d.limits.exposure || d.limits.daily_loss)) || (d.settings && d.settings.max_open);
  if (anyLimit && store.get(NO_LIMITS_KEY, "") === "1") store.set(NO_LIMITS_KEY, "");
  if (d.no_limits && store.get(NO_LIMITS_KEY, "") !== "1") add("limits", "info", "🛡 没设风控上限",
    "实盘没设风控上限：挂单合计上限、持仓最坏亏损上限、日亏损上限都是 0（不限），行情异常或连着被单边吃单时机器人不会自己停下新挂。" +
    "想留个兜底，可以在 参数 → 资金与风控 设一个日亏损上限：今天已结算的亏损到了这个数，就撤掉会加大单边风险的挂单、今天不再新挂，零点后自动恢复。",
    "", [["去设置", "limits-go"], ["不再提醒", "limits-hide"]]);
  return out;
}
let healthHtml = "", healthMoreHtml = "";
function renderHealth(d) {
  const items = healthItems(d), calm = !d.blocked && !d.hold && !items.some((x) => x.sev !== "info");
  state.health = items;
  if (!items.some((x) => x.key === state.healthOpen && x.more)) state.healthOpen = "";
  const html = (calm ? '<span class="hcalm">✅ 一切正常</span>' : "") + items.map((x) =>
    `<button type="button" class="hitem ${x.sev}" data-h="${x.key}"${x.more ? ` aria-expanded="${x.key === state.healthOpen}"` : ""}>${esc(x.label)}${x.go ? " ›" : ""}</button>`).join("");
  if (html !== healthHtml) { $("health").innerHTML = html; healthHtml = html; }   // drawn again only when it changed
  const open = items.find((x) => x.key === state.healthOpen);
  const more = open ? esc(open.more) + open.acts.map(([t, a]) => ` <button type="button" class="chip" data-hact="${a}">${esc(t)}</button>`).join("") : "";
  $("healthMore").hidden = !open;
  if (more !== healthMoreHtml) { $("healthMore").innerHTML = more; healthMoreHtml = more; }   // the same buttons between redraws: a tap is not lost
}
$("healthMore").onclick = (e) => {
  const b = e.target.closest("[data-hact]");
  if (!b) return;
  if (b.dataset.hact === "limits-hide") { store.set(NO_LIMITS_KEY, "1"); state.healthOpen = ""; renderHealth(state.report); }
  if (b.dataset.hact === "limits-go") { state.jumpSec = "money"; go("settings", true); }   // the section, once the tab is drawn
};
$("health").onclick = (e) => {
  const b = e.target.closest("[data-h]"), x = b && (state.health || []).find((i) => i.key === b.dataset.h);
  if (!x) return;
  if (x.more) { state.healthOpen = state.healthOpen === x.key ? "" : x.key; renderHealth(state.report); return; }
  const to = $(x.go);
  if (!to || to.hidden) return;
  to.scrollIntoView({behavior: "smooth", block: "start"});
  to.classList.add("flash"); setTimeout(() => to.classList.remove("flash"), 1600);
};
function renderOverview(d) {
  renderHealth(d);
  $("blocked").hidden = !d.blocked; $("blockedText").textContent = d.blocked ? (d.starting ? "⏳ " : "⛔ ") + d.blocked : "";
  $("rebindBtn").hidden = !!d.starting;
  const hold = d.blocked ? "" : (d.hold || d.cooldown);
  $("hold").hidden = !hold && !d.budget_note; $("hold").textContent = [hold && ("暂不新挂：" + hold), d.pause_detail && ("暂停时：" + d.pause_detail), d.budget_note && ("资金：" + d.budget_note)].filter(Boolean).join("　");
  const t = d.today || {};
  $("cards").innerHTML = [
    card("挂着", `${d.windows} 场`, `${d.resting - (d.withdrawing || 0)} 张单，合计 ${money(d.reserved - (d.withdrawing_usd || 0))}` + (d.unknown ? `，<span class="warn">${d.unknown} 张状态不明</span>` : "") +
      (d.withdrawing ? `<br><span class="muted">另有 ${d.withdrawing} 张正在撤（${money(d.withdrawing_usd)}），撤完就不算了</span>` : "")),
    card("余额", money(d.balance), (d.funds_shared ? `每场占用 ${perWindow(d)}，交易所按整个账户核对：所有挂单合计不超过余额` : `每场占用 ${perWindow(d)}，同一笔余额每场都能用`) + (d.buffer == null ? "" :
      d.buffer < 0 ? `<br><span class="warn">${someShort(d) ? "有的市场不够挂满一场，放得下几档挂几档" : "不够挂满一场，放得下几档挂几档"}</span>` :
      d.funds_shared ? (d.shared_room == null ? "" : d.shared_room > 0 ? `<br>还能再挂 ${money(d.shared_room)}` : `<br><span class="warn">挂单已占满余额：开场最近的先挂，其余等前面的场次撤单</span>`) : `<br>成交缓冲 ${money(d.buffer)}`) +
      (d.settings.max_open ? `<br>挂单合计上限 ${money(d.settings.max_open)}` : "")),
    card("今天成交", `${t.fills || 0} 场`, `双边 ${t.both || 0}，已结算 ${t.settled || 0}`),
    card("今天盈亏", signed(t.pnl || 0), "已结算部分"),
    card("开放→挂上", d.lags.open == null ? "—" : d.lags.open + " 秒", "中位，从看到开放算起（V2 市场约在创建后 10 秒开放，旧市场 70～90 秒）"),
    // confirmed after the start (a median below 0) reads 开场后, as the review's tables do (it read 开场前 -3 秒)
    card("撤单确认", d.lags.cancel == null ? "—" : (d.lags.cancel < 0 ? "开场后 " + -d.lags.cancel : "开场前 " + d.lags.cancel) + " 秒", cancelNote(d.cancel_timing)),
    card("持仓最坏亏损", money(d.exposure), (d.limits.exposure ? `上限 ${money(d.limits.exposure)}` : "未设上限") +
      (d.limits.daily_loss ? `；日亏损上限 ${money(d.limits.daily_loss)}` : "") + (d.risk ? `<br><span class="warn">${esc(d.risk)}</span>` : "")),
  ].join("");
  const s = d.settings;
  const nxt = d.next_listing ? `${d.next_listing.start}（预计 ${d.next_listing.expected} 发布）` : "范围内都已发布";
  $("info").innerHTML = [
    ["市场", d.coins.join(" ") || "无"], ["每边", d.levels + (d.funds_shared ? `（每场占用 ${money(d.window_usd)}；交易所按整个账户核对余额：所有挂单合计不超过余额，开场最近的先挂）` : `（每场占用 ${money(d.window_usd)}；同一笔余额每场都能用，一场的挂单合计不超过余额就能挂）`)],
    ["范围内", d.coverage ? d.coverage.text : "—"],
    ["时间", `开场前 ${s.ahead_min} 分钟内的场次；开场前 ${s.cancel_s} 秒撤单、${s.expiry_s} 秒到期、${s.entry_s} 秒内不新挂` + (s.weekend_text ?? (s.weekend ? "" : "；周末不挂"))],
    ...(d.own || []).map((o) => ["单独设置", `${o.market}：${o.text}`]),
    ["已发布到", d.listed_until || "—"], ["下一场", nxt], ["账户快照", d.snapshot_age == null ? "还没读到" : d.snapshot_age + " 秒前"],
    ["队列", `排队 ${d.queue}，等候 ${d.waiting}，正在挂 ${d.placing}`],
    ["余额", d.balance_age == null ? "还没读到" : d.balance_age + " 秒前读到"],
    ["撤单范围", d.key_exclusive ? "整个 API Key（PREOPEN_KEY_EXCLUSIVE=on）" : "只撤本程序签的单"],
    ["订单号=哈希", d.id_is_hash == null ? "未知" : (d.id_is_hash ? "是" : "否")], ["限流档位", d.tier || "未知"], ["发布提前量", d.lead_h + " 小时"],
    ...(d.feed ? [["新市场推送", d.feed]] : []),
  ].map(([k, v]) => `<div>${esc(k)}</div><div>${esc(v)}</div>`).join("");
  const pend = (d.pending || []).map((p) => `<div>⚠️ ${esc(p.what)}：${esc(p.window)} ${esc(p.side)}（${esc(p.since)}）<span class="muted small">${esc(p.note)}</span></div>`);
  if (d.twins >= 6) pend.push(`<div class="warn">⛔ 账户里有 ${d.twins} 张和本程序一模一样、但不是本程序下的挂单：很可能还有另一个机器人在用这个账户（Railway 上另一个服务、电脑上本地跑的），只留一个</div>`);
  if (d.rate && d.rate.limited_hour) pend.push(`<div>⚠️ 最近 1 小时下单被限流（429）${d.rate.limited_hour} 次，现在 ${d.rate.rate} 单/秒（设置 ${d.rate.configured}${d.rate.tier_rate ? `，${esc(d.rate.tier)} 档上限 ${d.rate.tier_rate}` : ""}）` +
    (d.rate_note ? `<span class="muted small">：${esc(d.rate_note)}</span>` : "") + `</div>`);
  (d.refusals || []).forEach((r) => pend.push(`<div>🧾 拒单：${esc(r.title)} × ${r.count}（最近 ${esc(r.last_text)}）<span class="muted small">交易所原话：${esc(r.words.slice(0, 100))}${r.evidence ? "；" + esc(r.evidence) : ""}。机器人：${esc(r.action)}</span></div>`));
  if (d.unmanaged) pend.push(`<div>账户里另有 ${d.unmanaged} 张本程序没记录的挂单（${money(d.unmanaged_usd)}），只占用它们各自那一场的余额</div>`);
  if (d.cooldown) pend.push(`<div>${d.cooldown_pause ? "交易所暂停收新单（不是限流；已挂的单不受影响）" : "接口冷却"}：${esc(d.cooldown)}</div>`);
  $("pending").innerHTML = pend.length ? pend.join("") : '<span class="muted">无</span>';
  $("upcoming").innerHTML = "<tr><th>场次</th><th>还有</th><th>档</th><th>价格×份数</th><th>涨</th><th>跌</th></tr>" + (d.upcoming.map((q) =>
    `<tr><td>${esc(q.coin)} ${esc(q.when)}</td><td>${esc(q.in)}</td><td>${q.level + 1}</td><td>${q.price}¢×${q.shares}</td>` +
    `<td>${esc(STATE[q.up] || q.up)}${q.up_filled ? ` <b class="good">成交 ${q.up_filled}</b>` : ""}</td>` +
    `<td>${esc(STATE[q.down] || q.down)}${q.down_filled ? ` <b class="good">成交 ${q.down_filled}</b>` : ""}</td></tr>`).join("") ||
    '<tr><td colspan="6" class="muted">没有挂着的单</td></tr>');
  $("fills").innerHTML = "<tr><th>场次</th><th>价格</th><th>涨成交</th><th>跌成交</th><th>结果</th><th>盈亏</th><th>领取</th></tr>" + (d.fills.map((q) =>
    `<tr><td>${esc(q.coin)} ${esc(q.when)}</td><td>${q.price}¢</td><td>${q.up || ""}</td><td>${q.down || ""}</td><td>${esc(q.result || (q.phase === "settled" ? "" : "待结算"))}</td>` +
    `<td>${q.pnl == null ? "" : signed(q.pnl)}</td>` + claimCell(q) + `</tr>`).join("") || '<tr><td colspan="7" class="muted">还没有成交</td></tr>');
  $("errors").innerHTML = d.errors.length ? d.errors.map((e) => `<div>${esc(e.when)} ${esc(e.text)}</div>`).join("") : "无";
}

// ---- 参数
// 参数页: what is set at a glance first, then the settings by what they are for, the most used first. A setting not
// named here goes under its group's section, so a new one is never left out.
const SECTIONS = [["run", "运行", "运行", ["LIVE"]],
  ["markets", "挂哪些市场", "市场", ["PREOPEN_MARKETS"]],
  ["price", "价格和份数", "价格", ["PREOPEN_PRICE_CENTS", "PREOPEN_SHARES", "PREOPEN_LEVELS"]],
  ["time", "时间和周末", "时间", ["PREOPEN_AHEAD_MINUTES", "PREOPEN_DEEP_AHEAD_MINUTES", "PREOPEN_CANCEL_SECONDS", "PREOPEN_EXPIRY_SECONDS", "PREOPEN_ENTRY_SECONDS", "PREOPEN_WEEKEND", "PREOPEN_OPEN_DELAY_SECONDS", "PREOPEN_OPEN_PUSH"]],
  ["own", "按市场单独设置", "单独设置", ["PREOPEN_MARKET_SETTINGS"]],
  ["money", "资金与风控", "资金", []],
  ["adv", "高级参数（很少需要改）", "高级", []]];
const GROUP_SECTION = {"运行": "run", "预挂": "time", "资金": "money", "高级": "adv"};
const WIDE = new Set(["PREOPEN_MARKETS", "PREOPEN_MARKET_SETTINGS"]);   // a section of their own: the section is the card

let settingsData = null, settingsText = "";
const drafts = {};   // what was typed and not saved, by the field's id: [the text, the value it was typed over]
// The settings as the server has them: when the tab opens, and then with each refresh (`quiet`) while the form is idle,
// drawn again only when something changed there. They were read once: a read that failed (a deploy's restart, a
// proxy's 502) left the tab empty until it was tapped again, and after a mode switch the old mode stayed on it.
async function loadSettings(quiet) {
  if (quiet && settingsData && (settingsBusy() || writesOut)) return;
  const seq = writeSeq;
  let r;
  try { r = await api("/api/settings"); }
  catch (e) {   // said in the tab too (the header says the server is not answering), then on to tick's own catch
    if (!settingsData && String(e.message) !== "sign in") $("settingsBody").innerHTML = '<p class="warn">读设置失败（断网或超时），自动重试中…</p>';
    throw e;
  }
  if (seq !== writeSeq || writesOut) return;   // a save went out meanwhile: its answer is the newer, this read the older
  if (r.status === 200 && r.data && r.data.items) { showSettings(r.data, !quiet); return; }
  if (!settingsData) $("settingsBody").innerHTML = `<p class="warn">读设置失败（HTTP ${r.status}），自动重试中…</p>`;
}
// in use: a field has the focus, or something is typed and not saved (a redraw keeps what was typed, not the caret)
function settingsBusy() {
  const a = document.activeElement;
  if (a && $("settingsBody").contains(a) && ["INPUT", "SELECT", "TEXTAREA"].includes(a.tagName)) return true;
  return Array.from(document.querySelectorAll("#settingsBody input, #settingsBody textarea")).some((el) => el.value !== el.defaultValue);
}
function showSettings(data, always) {
  const text = JSON.stringify(data);
  if (!always && settingsData && text === settingsText) return;
  settingsText = text; settingsData = data; renderSettings();
}
function optionLabel(form, v) {
  if (form.kind === "number" && form.zero && Number(v) === 0) return `0（${form.zero}）`;
  if (form.kind === "text" && v === "" && form.empty) return form.empty;
  const o = (form.options || []).find((x) => x[0] === v); return o ? o[1] : (v === "" ? "（空）" : v + (form.unit ? " " + form.unit : ""));
}
function settingsSummary(d) {
  const it = Object.fromEntries(d.items.map((x) => [x.name, x]));
  const val = (n) => (it[n] ? String(it[n].value ?? "") : ""), lab = (n) => (it[n] ? optionLabel(it[n].form, it[n].value) : "—");
  const on = (d.markets || []).filter((m) => m.on), own = (d.markets || []).filter((m) => Object.keys(m.own).length);
  const deeper = val("PREOPEN_LEVELS").split(",").map((x) => x.trim()).filter(Boolean).map((x) => x.replace(/[-~～]/, "～").replace(/[x×*]/i, "¢×"));
  const deep = Number(val("PREOPEN_DEEP_AHEAD_MINUTES")) ? `；第 2 档起开场前 ${val("PREOPEN_DEEP_AHEAD_MINUTES")} 分钟内才挂` : "";
  const rows = [["run", "模式", lab("LIVE")],
    ["markets", "市场", on.length ? `${on.length} 个：${on.map((m) => m.label).join(" ")}` : "一个都没开"],
    ["price", "每边", [`${val("PREOPEN_PRICE_CENTS")}¢×${val("PREOPEN_SHARES")}`].concat(deeper).join("、")],
    ["time", "时间", `开场前 ${val("PREOPEN_AHEAD_MINUTES")} 分钟内挂${deep}；开场前 ${val("PREOPEN_CANCEL_SECONDS")} 秒撤单、${val("PREOPEN_EXPIRY_SECONDS")} 秒到期、${val("PREOPEN_ENTRY_SECONDS")} 秒内不新挂`],
    ["time", "周末", lab("PREOPEN_WEEKEND")],
    ["time", "第一张单", (val("PREOPEN_OPEN_PUSH") === "off" ? "" : "交易所广播新市场时就发；没收到广播时，") + `开放后等多久：${lab("PREOPEN_OPEN_DELAY_SECONDS")}`],
    ["own", "单独设置", own.length ? own.map((m) => m.label).join("、") : "没有（全部跟随全局）"],
    ["money", "资金", `挂单合计上限 ${lab("PREOPEN_MAX_OPEN_USD")} · 最坏亏损上限 ${lab("PREOPEN_MAX_EXPOSURE_USD")} · 日亏损上限 ${lab("PREOPEN_MAX_DAILY_LOSS_USD")}`]];
  return `<section class="sec"><h2>现在的设置<span class="chips jump">${SECTIONS.map(([k, , short]) => `<button type="button" class="chip" data-jump="${k}">${short}</button>`).join("")}</span></h2>` +
    `<div class="sum">${rows.map(([k, name, text]) => `<a class="k" href="#sec-${k}" data-jump="${k}">${name}</a><div>${esc(text)}</div>`).join("")}</div></section>`;
}
function wideBody(it) {   // 挂哪些市场, 按市场单独设置: the help and the control, the section their card
  let envText = optionLabel(it.form, it.env_value);
  if (it.form.kind === "markets") {   // PREOPEN_MARKET_SETTINGS: how many markets the environment sets, not its JSON
    let n = 0; try { n = Object.keys(JSON.parse(it.env_value || "{}")).length; } catch (e) { n = 0; }
    envText = n ? `${n} 个市场有单独设置` : "没有单独设置";
  }
  const reset = it.source === "网页" ? ` · <button type="button" class="link" data-reset="${it.name}">恢复环境变量（${esc(envText)}）</button>` : "";
  const src = it.form.kind === "markets" ? "" : ` <span class="src ${it.source === "网页" ? "web" : ""}">${esc(it.source)}</span>`;
  return `<div class="help clamp" tabindex="0" data-help="${it.name}" title="点开看全部">${esc(it.help)} <code class="var">${esc(it.name)}</code>${src}</div>` +
    (reset ? `<div class="reset">${reset.replace(/^ · /, "")}</div>` : "") + settingControl(it);
}
function renderSettings() {
  // a redraw (after any save, another market chosen) keeps what was typed and not saved, the 高级 section unfolded, the
  // helps opened. What was typed is kept while the value it was typed over stands (refused, another value saved); once
  // that value changed (its own save, normalized as 46-44x20; a preset tapped; another save that set it too) the field
  // shows it as saved (UI-1, 12-17: an <input>'s draft came back over its own save, and held the refresh off for good). A
  // market's fields wait in `drafts` while another market is shown (they were dropped when another market was chosen).
  for (const el of document.querySelectorAll("#settingsBody input, #settingsBody textarea")) {
    if (el.id && el.value !== el.defaultValue) drafts[el.id] = [el.value, el.defaultValue]; else delete drafts[el.id];
  }
  const advOpen = !!($("sec-adv") && $("sec-adv").open);
  const opened = new Set(Array.from(document.querySelectorAll("#settingsBody .help.clamp.open")).map((el) => el.dataset.help));
  // a market search being typed in keeps the focus and the caret (12-17); its text, the groups folded and the chooser
  // of 套用到其他市场 are kept by the pickers themselves (mktQuery, groupOpen, applyTo)
  const a = document.activeElement, typing = a && a.dataset && a.dataset.mq ? [a.dataset.mq, a.selectionStart, a.selectionEnd] : null;
  const d = settingsData, named = new Set(SECTIONS.flatMap((x) => x[3]));
  const byName = Object.fromEntries(d.items.map((x) => [x.name, x]));
  let html = settingsSummary(d);
  for (const [key, title, , names] of SECTIONS) {
    const items = names.map((n) => byName[n]).filter(Boolean)
      .concat(d.items.filter((x) => !named.has(x.name) && (GROUP_SECTION[x.form.group] || "adv") === key));
    if (!items.length) continue;
    const body = (key === "price" ? globalLadder(byName, d) : "") +
      (items.length === 1 && WIDE.has(items[0].name) ? wideBody(items[0]) : `<div class="sgrid">${items.map(settingCard).join("")}</div>`);
    html += key === "adv" ? `<details id="sec-${key}" class="sec adv"><summary>${title}</summary>${body}</details>`
      : `<section id="sec-${key}" class="sec"><h2>${title}</h2>${body}</section>`;
  }
  $("settingsBody").innerHTML = html;
  for (const [id, [v, over]] of Object.entries(drafts)) {
    const el = $(id);
    if (!el) continue;   // another market's, kept till that market is shown again
    if (el.defaultValue === over) el.value = v; else delete drafts[id];
  }
  for (const el of document.querySelectorAll("#settingsBody [data-mkt]")) {   // the markets with something typed and not saved
    const k = el.dataset.mkt;
    if (Object.keys(drafts).some((id) => id === "mlad-" + k || id.startsWith("min-" + k + "-"))) { el.textContent += " ✎"; el.title = "有没保存的输入"; }
  }
  // ...and their group's title, said while it is folded (12-17)
  for (const el of document.querySelectorAll('#settingsBody details.kgroup[data-fold="own"]')) if (el.querySelector("[data-mkt][title]")) el.querySelector("summary").append(" ✎");
  if (advOpen && $("sec-adv")) $("sec-adv").open = true;
  for (const el of document.querySelectorAll(".help.clamp")) {
    if (opened.has(el.dataset.help)) el.classList.add("open");
    el.onclick = () => el.classList.toggle("open");
    el.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); el.classList.toggle("open"); } };
  }
  for (const el of document.querySelectorAll("[data-jump]")) el.onclick = (e) => {
    e.preventDefault();
    const target = $("sec-" + el.dataset.jump); if (!target) return;
    if (target.tagName === "DETAILS") target.open = true;
    target.scrollIntoView({behavior: "smooth", block: "start"});
  };
  if (state.jumpSec) {   // 去设置 from the overview's health strip: its section, drawn with the settings just read
    const target = $("sec-" + state.jumpSec); state.jumpSec = "";
    if (target) { target.scrollIntoView({block: "start"}); target.classList.add("flash"); setTimeout(() => target.classList.remove("flash"), 1600); }
  }
  $("resetAll").disabled = !d.overrides;
  for (const el of document.querySelectorAll("[data-set]")) el.onclick = () => saveSetting(el.dataset.set, el.dataset.value);
  for (const el of document.querySelectorAll("[data-save]")) el.onclick = () => saveSetting(el.dataset.save, $("in-" + el.dataset.save).value);
  for (const el of document.querySelectorAll("[data-reset]")) el.onclick = () => resetSetting(el.dataset.reset);
  for (const el of document.querySelectorAll("[data-coin]")) el.onclick = () => toggleCoin(el.dataset.coin);
  for (const el of document.querySelectorAll("[data-kon]")) el.onclick = () => toggleKind(el.dataset.kon, true);
  for (const el of document.querySelectorAll("[data-koff]")) el.onclick = () => toggleKind(el.dataset.koff, false);
  for (const el of document.querySelectorAll("#settingsBody [data-mkt]")) el.onclick = () => { state.mkt = el.dataset.mkt; renderSettings(); };
  for (const el of document.querySelectorAll("[data-mset]")) el.onclick = () => change({market: state.mkt, name: el.dataset.mset, value: el.dataset.value});
  for (const el of document.querySelectorAll("[data-msave]")) el.onclick = () => change({market: state.mkt, name: el.dataset.msave, value: $("min-" + state.mkt + "-" + el.dataset.msave).value});
  for (const el of document.querySelectorAll("[data-mreset]")) el.onclick = () => change({market: state.mkt, reset: el.dataset.mreset});
  const ladderLim = (name) => (byName[name] && byName[name].form.ladder) || null;
  for (const el of document.querySelectorAll("[data-mladder]"))
    bindLadder($("mlad-" + state.mkt), $("mladNote-" + state.mkt), el, ladderLim("PREOPEN_MARKET_SETTINGS"), (text) => change({market: state.mkt, ladder: text}));
  for (const el of document.querySelectorAll("[data-gladder]")) bindLadder($("glad"), $("gladNote"), el, ladderLim("PREOPEN_LEVELS"), (text) => change({ladder: text}));
  for (const el of document.querySelectorAll("[data-mresetall]")) el.onclick = () => change({market: state.mkt, reset_market: true}, "这个市场的单独设置全部改回跟随全局？");
  bindPickers();
  const field = typing && $("mq-" + typing[0]);
  if (field) { field.focus({preventScroll: true}); try { field.setSelectionRange(typing[1], typing[2]); } catch (e) {} }
}
const kindOf = (key) => key.includes(":") ? key.split(":")[1] : "5m";
// a market's levels now as one line: the first level, then the deeper ones as written (47x19,46x24,45-43x30)
const ladderNow = (v) => `${v.PREOPEN_PRICE_CENTS}x${v.PREOPEN_SHARES}` + (v.PREOPEN_LEVELS ? "," + v.PREOPEN_LEVELS : "");
const ladderNum = (x) => Math.round(x * 1e6) / 1e6;
// A whole ladder as pasted, read as config.ladder_levels reads it (its preview; the server reads the text again): the
// levels [cents, shares] the highest first, what was read otherwise than written, or why it cannot be read.
function parseLadder(raw, lim) {
  lim = Object.assign({max: 20, min_shares: 5, max_shares: 100000, max_cents: 50, min_cents: 0.1, max_chars: 2000}, lim || {});
  const fail = (error) => ({levels: [], notes: [], error});
  let text = String(raw ?? "").normalize("NFKC").toLowerCase();
  if (text.length > lim.max_chars) return fail(`太长（${text.length} 个字符，最多 ${lim.max_chars}）`);
  text = text.replace(/[^\S\r\n]+/g, " ").replace(/(\d) ?(?:¢|c|美分)/g, "$1").replace(/份/g, "").replace(/\$/g, "");
  const parts = [];
  for (const raw of text.split(/[\r\n]+/)) {
    const line = raw.replace(/^[,;、 ]+/, "").replace(/[,;、 ]+$/, "");
    if (!line) continue;
    const two = line.match(/^(\d+(?:\.\d+)?) (\d+(?:\.\d+)?)$/);
    if (two) { parts.push([two[1], null, two[2], line]); continue; }
    for (const part of line.replace(/ ?([-~～x×*]) ?/g, "$1").split(/[,;、 ]+/)) {
      if (!part) continue;
      const m = part.match(/^(\d+(?:\.\d+)?)(?:[-~～](\d+(?:\.\d+)?))?[x×*](\d+(?:\.\d+)?)$/);
      if (!m) return fail(`「${part.slice(0, 20)}」认不出：每档写 价格x份数，如 47x19；连续每 1¢ 一档可以写成 48-40x20`);
      parts.push([m[1], m[2] ?? null, m[3], part]);
    }
  }
  if (!parts.length) return fail("没有档位：每档写 价格x份数，如 47x19,46x24");
  const dollars = parts.every(([top, low]) => Number(top) < 1 && (low == null || Number(low) < 1)), scale = dollars ? 100 : 1;
  const levels = [];
  for (const [top, low, sh, part] of parts) {
    let hi = ladderNum(Number(top) * scale), lo = low == null ? hi : ladderNum(Number(low) * scale);
    [hi, lo] = [Math.max(hi, lo), Math.min(hi, lo)];
    if (Math.abs(hi - lo - Math.round(hi - lo)) > 1e-9) return fail(`「${part}」：每 1¢ 一档，两头要差整数个 1¢（如 48-40x20）`);
    if (levels.length + Math.min(Math.round(hi - lo), lim.max) + 1 > lim.max) return fail(`最多 ${lim.max} 档（第一档加 ${lim.max - 1} 个深档），写了 ${lim.max} 档以上`);
    for (let k = 0; k <= Math.round(hi - lo); k++) levels.push([ladderNum(hi - k), Number(sh)]);
  }
  const ordered = levels.slice().sort((a, b) => b[0] - a[0]);
  const notes = (dollars ? ["价格按美元读（0.47 = 47¢）"] : []).concat(ordered.some((x, i) => x !== levels[i]) ? ["已按价格从高到低排好"] : []);
  for (let i = 0; i < ordered.length; i++) {
    const [p, n] = ordered[i];
    if (i && p === ordered[i - 1][0]) return fail(`价格 ${p}¢ 写了两次`);
    if (p > lim.max_cents) return fail(`价格 ${p}¢ 超过 ${lim.max_cents}¢（两边都成交就亏）`);
    if (p < lim.min_cents) return fail(`价格 ${p}¢ 太低（最低 ${lim.min_cents}¢）`);
    if (n < lim.min_shares || n > lim.max_shares) return fail(`${p}¢ 那档 ${n} 份：每档 ${lim.min_shares}～${lim.max_shares} 份（Polymarket 最少 ${lim.min_shares} 份）`);
  }
  for (const [p, n] of ordered) {   // parse_levels' own: shares to the cent of a share, prices to the hundredth of a cent
    if (Math.abs(n * 100 - Math.round(n * 100)) > 1e-6) return fail(`份数 ${n} 最多两位小数`);
    if (Math.abs(p * 100 - Math.round(p * 100)) > 1e-6) return fail(`价格 ${p}¢ 太细`);
  }
  return {levels: ordered, notes, error: ""};
}
// A whole ladder's field (价格和份数, a market's card): its preview as typed, saved by its button or Enter (Shift+Enter: a
// new line). Saved, the field shows the levels as saved (a save that changed nothing kept what was typed till then).
function bindLadder(input, note, button, lim, save) {
  if (!input || !note || !button) return;
  const show = () => { const r = parseLadder(input.value, lim); note.innerHTML = ladderNote(r); button.disabled = !!r.error; return r; };
  input.oninput = show; show();
  button.onclick = async () => {
    if (show().error) return;
    if (await save(input.value)) { const el = $(input.id); if (el) { el.value = el.defaultValue; el.dispatchEvent(new Event("input")); } }
  };
  input.onkeydown = (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); button.click(); } };
}
// 价格和份数: the whole global ladder at once (12-17), as on a market's card; the markets on that set any of the three of
// their own are named (those values do not follow it)
const LADDER_CN = {PREOPEN_PRICE_CENTS: "价格", PREOPEN_SHARES: "份数", PREOPEN_LEVELS: "深档"};
function globalLadder(byName, d) {
  const names = Object.keys(LADDER_CN);
  if (!names.every((n) => byName[n])) return "";
  const v = Object.fromEntries(names.map((n) => [n, byName[n].value]));
  const own = (d.markets || []).filter((m) => m.on && names.some((n) => n in m.own))
    .map((m) => `${m.label}（${names.filter((n) => n in m.own).map((n) => LADDER_CN[n]).join("、")}）`);
  return `<div class="mladder"><div class="head"><span class="name">一次填好全部档位</span><span class="muted small">第一个是第一档，后面是深档；保存后下面的价格、份数、深档三项一起改</span></div>` +
    `<div class="custom"><textarea id="glad" rows="2" autocomplete="off" spellcheck="false" aria-label="全部档位（全局）" placeholder="如 47x19,46x24,45x25,44x33；也可以从表格复制两列（价格 份数）">${esc(ladderNow(v))}</textarea>` +
    `<button class="small" data-gladder="1" aria-label="识别并保存全部档位（全局）">识别并保存</button></div>` +
    `<div class="small mladnote" id="gladNote" aria-live="polite"></div>` +
    (own.length ? `<div class="small muted mladnote">单独设了的市场，那几项不跟这里：${esc(own.slice(0, 6).join("、"))}${own.length > 6 ? ` 等 ${own.length} 个` : ""}</div>` : "") + "</div>";
}
function ladderNote(r) {
  if (r.error) return `<span class="warn">⚠️ ${esc(r.error)}</span>`;
  const one = ([p, n]) => `${p}¢×${n}`, [first, ...rest] = r.levels;
  const usd = 2 * r.levels.reduce((s, [p, n]) => s + p * n / 100, 0);
  const deep = rest.length ? `深档 ${rest.length} 档：${rest.slice(0, 4).map(one).join("、")}${rest.length > 4 ? " … " + one(rest[rest.length - 1]) : ""}` : "没有深档（只挂第一档）";
  return `识别为 ${r.levels.length} 档：第一档 <b>${one(first)}</b>；${esc(deep)}；每场占用 <b>${money(usd)}</b>（两边）` +
    ladderFunds(usd) + (r.notes.length ? `<br><span class="muted">${esc(r.notes.join("；"))}</span>` : "");
}
// the last balance read against a window's levels as typed: short of one window, the first levels rest and the deeper
// wait (as the bot does); with the exchange checking the account's orders together, about how many windows it fills
function ladderFunds(usd) {
  const d = state.report, b = d ? d.balance : null;
  if (b == null || !(usd > 0)) return "";
  if (usd > b) return `<br><span class="warn">⚠️ 余额 ${money(b)} 不够挂满一场（要 ${money(usd)}）：每场放得下几档挂几档，深档等余额够了再挂</span>`;
  return d.funds_shared ? `<br><span class="muted">交易所按整个账户核对余额：余额 ${money(b)} 约够挂满 ${Math.floor(b / usd)} 场，开场最近的先挂</span>` : "";
}
// ---- the market pickers (12-17: 59 markets): 挂哪些市场 and 按市场单独设置 by group, each group folding, with a search
const mktQuery = {mkt: "", own: ""};   // what is typed in each picker's search: drawn again with each redraw (not a reload)
const FOLD_KEY = {mkt: "foldMkt", own: "foldOwn"};
const foldChosen = {};   // by picker: {group: open} as this viewer left it, kept in this browser (store)
const foldSeen = {mkt: new Set(), own: new Set()};   // by picker: the groups drawn open of themselves on this page
function foldChoice(scope) {
  if (!foldChosen[scope]) {
    let v = null;
    try { v = JSON.parse(store.get(FOLD_KEY[scope], "{}")); } catch (e) { v = null; }   // unreadable: as none chosen
    foldChosen[scope] = v && typeof v === "object" && !Array.isArray(v) ? v : {};
  }
  return foldChosen[scope];
}
// A group open as the viewer left it; else open when it has a market on (or the one being set: dflt), and once drawn
// open it stays so till the page loads again (the last market turned off did not fold its group away under the finger)
function groupOpen(scope, g, dflt) {
  const chosen = foldChoice(scope)[g];
  if (typeof chosen === "boolean") return chosen;
  if (dflt) foldSeen[scope].add(g);
  return foldSeen[scope].has(g);
}
function foldSet(scope, g, open) { const c = foldChoice(scope); c[g] = open; store.set(FOLD_KEY[scope], JSON.stringify(c)); }
// a group's block that folds: data-drawn is the state the page drew (a toggle to another is the viewer's), data-dflt
// its own default (put back when a search is cleared)
function foldBlock(scope, g, dflt, head, body) {
  const open = groupOpen(scope, g, dflt);
  return `<details class="kgroup" data-fold="${scope}" data-group="${esc(g)}" data-dflt="${dflt ? 1 : 0}" data-drawn="${open ? 1 : 0}"${open ? " open" : ""}><summary>${head}</summary>${body}</details>`;
}
// What a chip is found by: a word typed is the start of its key as written (btc, btc:15m, btc15m), of its length (5m,
// 15分钟: "15" finds the 15-minute ones and not 5m) or of its group, or any part of its name (黄金, 原油, 500); every word
// typed must be found, in any case or width
const findNorm = (s) => String(s ?? "").normalize("NFKC").toLowerCase();
function findAttrs(key, name, kindLabel, group) {
  const coin = key.split(":")[0], k = kindOf(key);
  return ` data-find="${esc(" " + findNorm([key, coin + ":" + k, coin + k, k, kindLabel, name, group].join(" ")))}" data-name="${esc(findNorm(name))}"`;
}
const findWords = (q) => findNorm(q).split(/\s+/).filter(Boolean);
const findOk = (el, words) => words.every((w) => el.dataset.find.includes(" " + w) || el.dataset.name.includes(w));
function mktSearch(scope) {
  return `<div class="msearch"><input type="search" id="mq-${scope}" data-mq="${scope}" value="${esc(mktQuery[scope])}" autocomplete="off" spellcheck="false" enterkeyhint="search" ` +
    `aria-label="${scope === "mkt" ? "搜索要挂的市场" : "搜索要单独设置的市场"}" placeholder="搜市场：btc、黄金、nvda、15…"><span class="small muted" id="mqn-${scope}" aria-live="polite"></span></div>`;
}
// A picker's search where it is drawn: the chips found shown, a row or a group with none hidden, the groups with some
// opened while it lasts; cleared, each group as the viewer left it. A row's 全开/全关 act on the whole row: shown only
// while all of it is in sight
function applySearch(scope) {
  const root = document.querySelector(`#settingsBody .mpick[data-scope="${scope}"]`);
  if (!root) return;
  const words = findWords(mktQuery[scope]);
  let found = 0;
  for (const el of root.querySelectorAll("[data-find]")) { el.hidden = !findOk(el, words); if (!el.hidden) found++; }
  for (const row of root.querySelectorAll(".krow")) {
    const all = row.querySelectorAll("[data-find]").length, shown = row.querySelectorAll("[data-find]:not([hidden])").length;
    row.hidden = !shown;
    for (const b of row.querySelectorAll("[data-kon], [data-koff]")) b.hidden = shown < all;
  }
  for (const d of root.querySelectorAll("details.kgroup")) {
    d.hidden = !d.querySelector("[data-find]:not([hidden])");
    const open = words.length ? !d.hidden : groupOpen(scope, d.dataset.group, d.dataset.dflt === "1");
    if (!d.hidden && d.open !== open) { d.dataset.drawn = open ? "1" : "0"; d.open = open; }
  }
  const none = root.querySelector("[data-none]"), count = $("mqn-" + scope);
  if (none) { none.hidden = !words.length || found > 0; none.textContent = `没有找到「${mktQuery[scope].trim()}」：可以搜名字（黄金、NVDA）、写法（xau、btc:15m）或时长（15、1h）`; }
  if (count) count.textContent = words.length ? `找到 ${found} 个` : "";
}
function bindPickers() {
  for (const d of document.querySelectorAll("#settingsBody details.kgroup")) d.ontoggle = () => {
    if (d.open === (d.dataset.drawn === "1")) return;   // as the page drew it (a redraw, a search), not the viewer's doing
    d.dataset.drawn = d.open ? "1" : "0";
    if (!findWords(mktQuery[d.dataset.fold]).length) foldSet(d.dataset.fold, d.dataset.group, d.open);   // a search's opening is its own
  };
  for (const el of document.querySelectorAll("#settingsBody [data-mq]")) {
    const scope = el.dataset.mq;
    // kept as typed, and as the field's default: no setting, so never a draft, and holding the refresh off only while
    // it has the focus (settingsBusy)
    const run = () => { mktQuery[scope] = el.value; el.defaultValue = el.value; applySearch(scope); };
    el.oninput = (e) => { if (!e.isComposing) run(); };   // a word being composed (拼音) is looked for once it is one
    el.addEventListener("compositionend", run);
    el.onkeydown = (e) => { if (e.key === "Escape" && el.value) { e.preventDefault(); el.value = ""; run(); } };
  }
  for (const scope of Object.keys(mktQuery)) applySearch(scope);
  bindApply();
}
// the group 挂哪些市场 lists a market under (its form's groups); one outside them (a market of the variable only): 其他
function groupsOf() {
  const out = {}, it = marketsItem();
  for (const [g, , keys] of (it && it.form.groups) || []) for (const k of keys) out[k] = g;
  return out;
}
const groupOf = (G, key) => G[key] || "其他";
function byGroup(xs) {   // [[group, its markets]] in 挂哪些市场's order, 其他 last
  const G = groupsOf(), it = marketsItem(), names = ((it && it.form.groups) || []).map((x) => x[0]).concat(["其他"]);
  return names.map((g) => [g, xs.filter((x) => groupOf(G, x.key) === g)]).filter(([, ys]) => ys.length);
}
function byKind(xs) {   // [[length, its markets]]: 5分钟, 15分钟, 1小时, then any other
  const it = marketsItem(), kinds = (it && it.form.kinds) || [["5m", "5分钟"], ["15m", "15分钟"], ["1h", "1小时"]];
  const rest = xs.filter((x) => !kinds.some(([k]) => k === kindOf(x.key)));
  return kinds.map(([k, label]) => [label, xs.filter((x) => kindOf(x.key) === k)]).concat(rest.length ? [["其他", rest]] : []).filter(([, ys]) => ys.length);
}
function marketsCard(it) {
  // 按市场单独设置: a market chosen (those on, and those with values of their own; by group, each group folding, then by
  // length, with a search: 12-17), its whole ladder (to other markets too: 套用到其他市场), its values one by one
  const M = (settingsData.markets || []).filter((m) => m.on || Object.keys(m.own).length);
  if (!M.length) return '<p class="muted">先在「挂哪些市场」点亮市场</p>';
  if (!M.find((m) => m.key === state.mkt)) state.mkt = M[0].key;
  const m = M.find((x) => x.key === state.mkt);
  if (applyTo && applyTo.market !== m.key) applyTo = null;   // the chooser was another market's
  let html = mktSearch("own") + '<div class="mpick" data-scope="own">' + byGroup(M).map(([g, xs]) => {
    const own = xs.filter((x) => Object.keys(x.own).length).length, here = xs.includes(m);
    return foldBlock("own", g, here || xs.some((x) => x.on),
      `<b>${esc(g)}</b> · ${xs.length} 个${own ? ` · ${own} 个单独设了 ●` : ""}${here ? ` · 正在设 ${esc(m.label)}` : ""}`,
      byKind(xs).map(([label, ys]) => `<div class="krow"><b>${esc(label)}</b><div class="chips">` +
        ys.map((x) => `<button type="button" class="chip ${x.key === state.mkt ? "on" : ""}" aria-pressed="${x.key === state.mkt}" aria-label="${esc(x.label)}" data-mkt="${esc(x.key)}"${findAttrs(x.key, x.label.split(" ")[0], label, g)}>${esc(x.label.split(" ")[0])}${Object.keys(x.own).length ? " ●" : ""}</button>`).join("") + "</div></div>").join(""));
  }).join("") + '<p class="muted small" data-none hidden></p></div>';
  const n = Object.keys(m.own).length;
  html += `<p class="mhead">正在设：<b>${esc(m.label)}</b>${n ? ` · 单独设了 ${n} 项（● = 有单独设置的市场）` : " · 全部跟随全局"}</p>`;
  // the whole ladder at once (12-17): the market's levels now, as one line to edit or paste over
  html += `<div class="mladder"><div class="head"><span class="name">一次填好全部档位</span><span class="muted small">第一个是第一档，后面是深档；保存后这个市场的价格、份数、深档都按这里的</span></div>` +
    // a textarea: an <input> drops the new lines of what is pasted (a spreadsheet's rows ran together)
    `<div class="custom"><textarea id="mlad-${esc(m.key)}" rows="2" autocomplete="off" spellcheck="false" aria-label="${esc(m.label)} 的全部档位" placeholder="如 47x19,46x24,45x25,44x33；也可以从表格复制两列（价格 份数）">${esc(ladderNow(m.values))}</textarea>` +
    `<button class="small" data-mladder="1" aria-label="识别并保存 ${esc(m.label)} 的全部档位">识别并保存</button></div>` +
    `<div class="small mladnote" id="mladNote-${esc(m.key)}" aria-live="polite"></div><div id="mapplyBox">${applyBox(m)}</div></div>`;
  html += '<div class="mform">' + it.form.keys.map((name) => {
    const g = settingsData.items.find((x) => x.name === name); if (!g) return "";
    const f = g.form, v = m.values[name], own = name in m.own;
    const picks = f.kind === "choice" ? f.options.filter(([k]) => name !== "PREOPEN_WEEKEND" || k === "on" || k === "off")   // which coins on the weekend: global
      .map(([k, label]) => `<button type="button" class="chip ${k === v ? "on" : ""}" aria-pressed="${k === v}" aria-label="${esc(m.label)} 的${esc(g.label)}：${esc(label)}" data-mset="${name}" data-value="${esc(k)}">${esc(label)}</button>`).join("")
      : (f.presets || []).map((p) => `<button type="button" class="chip ${String(p) === String(v) ? "on" : ""}" aria-pressed="${String(p) === String(v)}" aria-label="${esc(m.label)} 的${esc(g.label)}：${esc(optionLabel(f, p))}" data-mset="${name}" data-value="${esc(p)}">${esc(optionLabel(f, p))}</button>`).join("");
    const input = f.kind === "choice" ? "" : `<div class="custom"><input id="min-${esc(m.key)}-${name}" value="${esc(v)}" aria-label="${esc(m.label)} 的${esc(g.label)}：自定义值" placeholder="${esc(f.placeholder || (f.kind === "text" ? "如 48x20,47x40" : "自定义"))}"><button class="small" data-msave="${name}" aria-label="保存 ${esc(m.label)} 的${esc(g.label)}">保存</button></div>`;
    return `<div class="mrow"><div class="head"><span class="name">${esc(g.label)}</span><span><span class="val">${esc(optionLabel(f, v))}</span> ` +
      (own ? `<span class="own">单独设置</span> <span class="muted small">（全局是 ${esc(optionLabel(f, g.value))}）</span> · <button type="button" class="link" data-mreset="${name}">改回跟随全局</button>`
        : '<span class="muted small">跟随全局</span>') +
      `</span></div><div class="chips">${picks}</div>${input}</div>`;
  }).join("") + "</div>";
  if (Object.keys(m.own).length) html += `<button class="small secondary" data-mresetall="1">${esc(m.label)} 全部改回跟随全局</button>`;
  return html;
}
// 套用到其他市场 (12-17): the ladder in the market's field as several markets' own levels at once, sent as one change
// (checked and applied together). The chooser lists the market's whole group (what its 同类 presets take) and every
// other market on or with values of its own; a preset picks a set, a chip adds or drops one. The market being set is in
// every preset (the ladder is its field's), and can be dropped too.
let applyTo = null;   // {market, picked: [keys]} while the chooser is open: drawn again with each redraw
function applyList(m) {
  const G = groupsOf(), g = groupOf(G, m.key);
  return (settingsData.markets || []).filter((x) => x.on || Object.keys(x.own).length || groupOf(G, x.key) === g);
}
function applyPresets(m, list) {   // [[id, label, keys]]
  const G = groupsOf(), g = groupOf(G, m.key), k = kindOf(m.key), it = marketsItem();
  const kind = (((it && it.form.kinds) || []).find((x) => x[0] === k) || [k, k])[1];
  return [["kind", `同类同周期（${g} ${kind}，`, list.filter((x) => groupOf(G, x.key) === g && kindOf(x.key) === k)],
    ["group", `同类全部（${g}，`, list.filter((x) => groupOf(G, x.key) === g)],
    ["on", "全部开着的（", list.filter((x) => x.on || x.key === m.key)]].map(([id, label, xs]) => [id, `${label}${xs.length} 个）`, xs.map((x) => x.key)]);
}
function applyKeys(m) {   // the markets picked, as listed, the one being set first (the answer names the first few)
  const p = new Set(applyTo ? applyTo.picked : []);
  return applyList(m).map((x) => x.key).filter((k) => p.has(k)).sort((a, b) => (b === m.key) - (a === m.key));
}
const applyBox = (m) => applyTo && applyTo.market === m.key ? applyChooser(m)
  : `<button type="button" class="small secondary" data-mapply="1" aria-label="把 ${esc(m.label)} 这串档位套用到其他市场">套用到其他市场…</button>`;
function applyChooser(m) {
  const list = applyList(m), keys = applyKeys(m), picked = new Set(keys);
  const same = (ks) => ks.length === picked.size && ks.every((k) => picked.has(k));
  const presets = applyPresets(m, list).map(([id, label, ks]) => `<button type="button" class="chip ${same(ks) ? "on" : ""}" aria-pressed="${same(ks)}" data-apreset="${id}">${esc(label)}</button>`).join("");
  const rows = byGroup(list).map(([g, xs]) => byKind(xs).map(([label, ys]) => `<div class="krow"><b>${esc(g)} ${esc(label)}</b><div class="chips">` +
    ys.map((x) => `<button type="button" class="chip ${picked.has(x.key) ? "on" : ""}${x.on ? "" : " off"}" aria-pressed="${picked.has(x.key)}" ` +
      `aria-label="${esc(x.label)}${x.on ? "" : "（没开）"}${x.key === m.key ? "（正在设）" : ""}" data-ap="${esc(x.key)}">${esc(x.label.split(" ")[0])}${x.key === m.key ? "（正在设）" : ""}</button>`).join("") + "</div></div>").join("")).join("");
  return `<div class="mapply" role="group" aria-label="套用到其他市场"><div class="head"><span class="name">这串档位也设给这些市场</span><button type="button" class="link" data-apclose="1">收起</button></div>` +
    `<div class="chips">${presets}</div>${rows}` + (list.some((x) => !x.on) ? '<p class="small muted">虚线框的市场没开：档位先存着，开了就按这串挂</p>' : "") +
    `<div class="small mladnote" id="mapplyNote" aria-live="polite"></div><button class="small" data-apgo="1" data-n="${keys.length}">套用到 ${keys.length} 个市场</button></div>`;
}
const ownLadderLim = () => { const it = settingsData.items.find((x) => x.name === "PREOPEN_MARKET_SETTINGS"); return (it && it.form.ladder) || null; };
// the chooser's preview: the field's ladder as read (as its own preview reads it); one that cannot be read is not sent
function applyNote() {
  const note = $("mapplyNote"), go = document.querySelector("#mapplyBox [data-apgo]"), input = applyTo && $("mlad-" + applyTo.market);
  if (!note || !go || !input) return;
  const r = parseLadder(input.value, ownLadderLim());
  note.innerHTML = (r.error ? "" : "套用的是上面这串：") + ladderNote(r);
  go.disabled = !!r.error || go.dataset.n === "0";
}
$("settingsBody").addEventListener("input", (e) => { if (applyTo && e.target.id === "mlad-" + applyTo.market) applyNote(); });
// where the focus goes when the chooser is drawn again: the same button; once opened its first preset, once closed the
// button that opens it
function applyFocus(a) {
  const box = $("mapplyBox"), d = a && a.dataset;
  if (!box || !d || !box.contains(a)) return "";
  return d.ap ? `[data-ap="${d.ap}"]` : d.apreset ? `[data-apreset="${d.apreset}"]` : d.mapply ? "[data-apreset]" : d.apclose ? "[data-mapply]" : d.apgo ? "[data-apgo]" : "";
}
function bindApply() {
  const box = $("mapplyBox"), m = box && (settingsData.markets || []).find((x) => x.key === state.mkt);
  if (!m) return;
  const draw = () => { const sel = applyFocus(document.activeElement); box.innerHTML = applyBox(m); bindApply(); const el = sel && box.querySelector(sel); if (el) el.focus(); };
  const presets = Object.fromEntries(applyPresets(m, applyList(m)).map(([id, , ks]) => [id, ks]));
  for (const el of box.querySelectorAll("[data-mapply]")) el.onclick = () => { applyTo = {market: m.key, picked: presets.kind.slice()}; draw(); };
  for (const el of box.querySelectorAll("[data-apclose]")) el.onclick = () => { applyTo = null; draw(); };
  for (const el of box.querySelectorAll("[data-apreset]")) el.onclick = () => { applyTo.picked = presets[el.dataset.apreset].slice(); draw(); };
  for (const el of box.querySelectorAll("[data-ap]")) el.onclick = () => {
    const k = el.dataset.ap, p = applyTo.picked;
    applyTo.picked = p.includes(k) ? p.filter((x) => x !== k) : p.concat([k]); draw();
  };
  for (const el of box.querySelectorAll("[data-apgo]")) el.onclick = () => applyGo(m);
  applyNote();
}
// the question before it is sent: the ladder as read (its first levels), the markets by name (the first few)
function applyQuestion(r, keys) {
  const named = Object.fromEntries((settingsData.markets || []).map((x) => [x.key, x.label]));
  const lv = r.levels.map(([p, n]) => `${p}x${n}`), names = keys.map((k) => named[k] || k);
  return `把 ${lv.slice(0, 6).join(",")}${lv.length > 6 ? `…（共 ${lv.length} 档）` : ""} 设成这 ${keys.length} 个市场的单独档位？（它们的价格、份数、深档都按这个）\n` +
    names.slice(0, 4).join("、") + (keys.length > 4 ? ` 等 ${keys.length} 个` : "");
}
async function applyGo(m) {
  const input = $("mlad-" + m.key), open = applyTo;
  if (!input || !open) return;
  const text = input.value, r = parseLadder(text, ownLadderLim()), keys = applyKeys(m);
  if (r.error || !keys.length) return;   // refused here (its button is off then): nothing is sent
  if (!(await change({ladder: text, markets: keys}, applyQuestion(r, keys)))) return;   // refused: the chooser stays to be fixed
  if (applyTo === open) applyTo = null;
  const el = $("mlad-" + m.key);
  if (el && keys.includes(m.key)) el.value = el.defaultValue;   // its own field shows the levels as saved (as bindLadder)
  renderSettings();
}
function settingCard(it) {
  const f = it.form, v = it.value, ctl = settingControl(it);
  const src = `<span class="src ${it.source === "网页" ? "web" : ""}">${esc(it.source)}</span>`;
  const reset = it.source === "网页" ? ` · <button type="button" class="link" data-reset="${it.name}">恢复环境变量（${esc(optionLabel(f, it.env_value))}）</button>` : "";
  if (f.kind === "markets") return `<div class="setting"><div class="head"><span class="name">${esc(it.label)}</span></div><div class="help clamp" tabindex="0" data-help="${it.name}" title="点开看全部">${esc(it.help)}</div>${ctl}</div>`;
  return `<div class="setting"><div class="head"><span class="name">${esc(it.label)}</span><span><span class="val">${esc(optionLabel(f, v))}</span> ${src}</span></div>` +
    `<div class="help clamp" tabindex="0" data-help="${it.name}" title="点开看全部">${esc(it.help)} <code class="var">${esc(it.name)}</code></div>${reset ? `<div class="reset">${reset.replace(/^ · /, "")}</div>` : ""}${ctl}</div>`;
}
function settingControl(it) {
  const f = it.form, v = it.value; let ctl = "";
  if (f.kind === "multi") {   // a group a block (加密, 商品, 指数, 美股), one row a length in it: 5 分钟, 15 分钟, 1 小时
    // (12-17, 59 markets: each group folds, its title saying how many are on, and a search over all of them)
    const on = it.name === "PREOPEN_MARKETS" && marketsIntent ? marketsIntent : coinsOf(v, f);
    ctl = mktSearch("mkt") + '<div class="mpick" data-scope="mkt">' + marketGroups(f).map(([g, note, keys]) => {
      const rows = (f.kinds || [["5m", ""]]).filter(([k]) => keys.some((x) => kindOf(x) === k)).map(([k, label]) => `<div class="krow"><b>${esc(label)}</b><div class="chips">` +
        f.options.filter(([key]) => kindOf(key) === k && keys.includes(key)).map(([key, name]) => `<button type="button" class="chip ${on.includes(key) ? "on" : ""}" aria-pressed="${on.includes(key)}" aria-label="${esc(name)} ${esc(label)}" data-coin="${esc(key)}"${findAttrs(key, name, label, g)}>${esc(name)}</button>`).join("") +
        `<button type="button" class="chip" data-kon="${esc(g + "|" + k)}" aria-label="${esc(g + label)}全开">全开</button><button type="button" class="chip" data-koff="${esc(g + "|" + k)}" aria-label="${esc(g + label)}全关">全关</button></div></div>`).join("");
      if (!g) return rows;   // a form without groups: one block, nothing to fold
      const n = keys.filter((x) => on.includes(x)).length;
      return foldBlock("mkt", g, n > 0, `<b>${esc(g)}</b> · 开了 ${n}/${keys.length}`, (note ? `<p class="knote muted">${esc(note)}</p>` : "") + rows);
    }).join("") + '<p class="muted small" data-none hidden></p></div>';
  } else if (f.kind === "markets") {
    ctl = marketsCard(it);
  } else if (f.kind === "choice") {
    ctl = '<div class="chips">' + f.options.map(([k, label]) => `<button type="button" class="chip ${k === v ? "on" : ""}" aria-pressed="${k === v}" aria-label="${esc(it.label)}：${esc(label)}" data-set="${it.name}" data-value="${esc(k)}">${esc(label)}</button>`).join("") + "</div>";
  } else {
    ctl = '<div class="chips">' + (f.presets || []).map((p) => `<button type="button" class="chip ${String(p) === String(v) ? "on" : ""}" aria-pressed="${String(p) === String(v)}" aria-label="${esc(it.label)}：${esc(optionLabel(f, p))}" data-set="${it.name}" data-value="${esc(p)}">${esc(optionLabel(f, p))}</button>`).join("") + "</div>" +
      `<div class="custom"><input id="in-${it.name}" value="${esc(v)}" aria-label="${esc(it.label)}：自定义值" placeholder="${esc(f.placeholder || (f.kind === "text" ? "如 48x20,47x40" : "自定义"))}"><button class="small" data-save="${it.name}" aria-label="保存${esc(it.label)}">保存</button></div>`;
  }
  return ctl;
}
// "all": the seven coins' 5-minute markets (as it always was; the form says which: f.all); the rest are chosen one by one
const allOf = (f) => f.all || f.options.map((o) => o[0]).filter((k) => kindOf(k) === "5m");
function coinsOf(v, f) { if (v === "all" || v === "") return allOf(f).slice(); if (v === "none") return []; return v.split(",").map((x) => x.trim()).filter(Boolean); }
// the picker's blocks: [group, note, its markets] (one block of every market when the form has no groups)
const marketGroups = (f) => f.groups && f.groups.length ? f.groups : [["", "", f.options.map((o) => o[0])]];
// The markets last chosen and not yet taken by the server: each tap starts from them (two quick taps once sent BTC
// off, then ETH off from the list before: BTC on again), and the chips show them at once.
let marketsIntent = null;
const marketsItem = () => settingsData.items.find((x) => x.name === "PREOPEN_MARKETS");
const marketsNow = () => marketsIntent || coinsOf(marketsItem().value, marketsItem().form);
function marketsValue(on) {
  const f = marketsItem().form, all = f.options.map((o) => o[0]), base = allOf(f);
  const list = all.filter((x) => on.includes(x)).concat(on.filter((x) => !all.includes(x)));
  return list.length === base.length && base.every((k) => list.includes(k)) ? "all" : list.length ? list.join(",") : "none";
}
function saveMarkets(on) {
  marketsIntent = on; renderSettings();
  queueWrite(async () => {
    if (!marketsIntent) return;
    const sent = marketsIntent, value = marketsValue(sent);
    if (value === marketsValue(coinsOf(marketsItem().value, marketsItem().form))) {   // already so: nothing to send
      if (marketsIntent === sent) { marketsIntent = null; renderSettings(); }
      return;
    }
    const ok = await sendChange({name: "PREOPEN_MARKETS", value});
    if (!ok || marketsIntent === sent) { marketsIntent = null; renderSettings(); }   // refused: the server's stands
  });
}
function toggleCoin(c) { const on = marketsNow(); saveMarkets(on.includes(c) ? on.filter((x) => x !== c) : on.concat([c])); }
function toggleKind(tag, wanted) {   // tag: group|length (a row of the picker)
  const [g, k] = tag.includes("|") ? tag.split("|") : ["", tag], f = marketsItem().form;
  const block = marketGroups(f).find((x) => x[0] === g) || marketGroups(f)[0];
  const on = marketsNow(), keys = f.options.map((o) => o[0]).filter((x) => kindOf(x) === k && block[2].includes(x));
  saveMarkets(wanted ? on.concat(keys.filter((x) => !on.includes(x))) : on.filter((x) => !keys.includes(x)));
}
async function saveSetting(name, value) {
  if (name === "LIVE") {   // the switch's own question, in the one dialog of the change (confirmChange)
    const q = value === "on" ? "切到真实下单？程序会自动重启，之后用真钱挂单。" : "切到模拟盘？会先撤掉本程序的全部真实挂单（PREOPEN_KEY_EXCLUSIVE=on 时撤掉这个 API Key 的全部挂单），然后程序自动重启。";
    return change({name, value, confirm_live: true}, q);
  }
  return change({name, value});
}
// A risk limit loosened (to 0, no limit, or higher) is asked first, in either mode; one tightened goes at once (audit
// f5e3843: the 0（不限） chip is the first of its row, and a tap brushed on a phone took the limit off at once). Since
// 12-17 the server words it (Console.question), in the one question that says everything the change does.
const LIMITS = ["PREOPEN_MAX_OPEN_USD", "PREOPEN_MAX_EXPOSURE_USD", "PREOPEN_MAX_DAILY_LOSS_USD"];
// A change the server is asked about first: in live trading every one (what it withdraws, the markets it starts with
// real money, a window's money up), in paper trading one that may loosen a risk limit. Whatever the body is (a new
// kind of change is previewed as it is sent).
const weighs = (body) => !!((settingsData && settingsData.live) || (state.report && state.report.live)) ||
  LIMITS.includes(body.name) || LIMITS.includes(body.reset) || !!body.reset_all;
// One question before a change (12-17): the caller's own (a reset's, the mode switch's) and what the server says the
// change would do (POST /api/settings/preview: worked out as the change itself, nothing saved). A chip brushed in live
// trading withdrew and re-placed every resting order, their queue places lost, unasked. A preview that cannot be had
// is no change: said so, nothing sent; one the server refuses says why, as the change would.
async function confirmChange(body, question) {
  let q = question || "";
  if (weighs(body)) {
    let r;
    try { r = await api("/api/settings/preview", {method: "POST", timeout: 90000, body: JSON.stringify(body)}); }
    catch (e) { if (String(e.message) !== "sign in") toast("没保存：连不上服务器（超时或断网），稍后再试", true); return false; }
    const p = r.data;
    if (!p || typeof p !== "object" || typeof p.question !== "string") { toast(`没保存：服务器没能核对这次修改（HTTP ${r.status}），刷新页面后再试`, true); return false; }
    if (p.ok !== true) { toast(p.text || `没保存（HTTP ${r.status}）`, true); return false; }
    q = [q, p.question].filter(Boolean).join("\n\n");
  }
  return !q || await ask(native && q.length > 256 ? q.slice(0, 255) + "…" : q);   // Telegram's dialog: 256 letters at most
}
// The page's settings writes go one at a time, in the order asked: a second one waits for the first's answer, and its
// question is asked once the first is done (as it would then be made).
let writes = Promise.resolve();
function queueWrite(fn) { const p = writes.then(fn, fn); writes = p.catch(() => {}); return p; }
function change(body, question) { return queueWrite(() => sendChange(body, question)); }
let writesOut = 0, writeSeq = 0;   // the saves out, and one more at each save sent or answered (loadSettings)
async function sendChange(body, question) {
  writesOut++; writeSeq++;
  try {
    if (!(await confirmChange(body, question))) return false;   // asked first (a settings redraw waits meanwhile)
    const r = await api("/api/settings", {method: "POST", timeout: 90000, body: JSON.stringify(body)});   // a mode switch takes up to ~45 s
    const a = said(r, "完成"); toast(a.text, !a.ok);
    if (r.data && r.data.settings) showSettings(r.data.settings, true);
    return a.ok;
  } catch (e) { if (String(e.message) !== "sign in") toast(LOST, true); return false; }
  finally { writesOut--; writeSeq++; }
}
// A reset that would switch the mode (the mode running back to Railway's LIVE) says so before it is sent. Not only
// when the page saved LIVE: a start held live for the live orders left runs live with Railway's LIVE=off, and its
// 全部恢复 was refused for want of the confirmation (audit 96203d7).
function liveSwitch(names) {
  const it = settingsData.items.find((x) => x.name === "LIVE");
  if (!it || !names.includes("LIVE") || String(it.env_value) === String(it.value)) return "";
  return `\n\n⚠️ 这会把模式从「${optionLabel(it.form, it.value)}」切到「${optionLabel(it.form, it.env_value)}」（Railway 变量 LIVE=${it.env_value || "off"}）：` +
    (it.env_value === "on" ? "程序会自动重启，之后用真钱挂单。" : "会先撤掉本程序的全部真实挂单，然后程序自动重启。");
}
function resetSetting(name) {
  const sw = liveSwitch([name]);
  change(Object.assign({reset: name}, sw ? {confirm_live: true} : {}), "恢复成 Railway 变量的值？" + sw);
}
$("resetAll").onclick = () => {
  if (!settingsData) return;   // not read yet
  const sw = liveSwitch(["LIVE"]);
  change(Object.assign({reset_all: true}, sw ? {confirm_live: true} : {}), "清除全部网页设置、回到 Railway 变量？" + sw);
};

// ---- 订单
const OTABS = [["open", "挂着"], ["filled", "有成交"], ["closed", "已撤无成交"], ["all", "全部"]];
let ordersSeq = 0;
async function loadOrders() {
  const seq = ++ordersSeq, asked = state.ordersTab + "|" + state.coin;
  const r = await api(`/api/orders?tab=${state.ordersTab}&coin=${encodeURIComponent(state.coin)}`);
  if (seq !== ordersSeq || asked !== state.ordersTab + "|" + state.coin) return;   // a newer ask went out: its answer counts
  if (r.status !== 200 || !r.data || typeof r.data !== "object") return; const d = r.data;
  $("orderTabs").innerHTML = OTABS.map(([k, label]) => `<button type="button" class="chip ${k === d.tab ? "on" : ""}" aria-pressed="${k === d.tab}" data-otab="${k}">${label}${d.counts[k] == null ? "" : " " + d.counts[k]}</button>`).join("");   // a count the answer does not carry is not printed as 0
  for (const el of document.querySelectorAll("[data-otab]")) el.onclick = () => { state.ordersTab = el.dataset.otab; store.set("ordersTab", state.ordersTab); loadOrders(); };
  // the market filter follows the markets quoted (a market turned on later appears; one chosen and since turned off
  // stays, said so: never a filter that shows 全部市场 and asks for another)
  const ms = (d.markets || (state.report && state.report.markets) || []).map((m) => ({key: m.key, name: m.name + (m.on === false ? "（已不挂）" : "")}));
  const sig = ms.map((m) => m.key).join(",") + "|" + state.coin;
  if ($("coinFilter").dataset.sig !== sig) {
    $("coinFilter").innerHTML = '<option value="">全部市场</option>' + ms.map((m) => `<option value="${esc(m.key)}">${esc(m.name)}</option>`).join("") +
      (state.coin && !ms.some((m) => m.key === state.coin) ? `<option value="${esc(state.coin)}">${esc(state.coin)}（已不挂）</option>` : "");
    $("coinFilter").value = state.coin; $("coinFilter").dataset.sig = sig;
  }
  const narrow = window.matchMedia("(max-width: 640px)").matches;
  $("orderTable").hidden = narrow; $("orderList").hidden = !narrow;
  const fillTxt = (side, state, n) => `${side} ${esc(state)}${n ? ` <b class="good">成交 ${n}</b>` : ""}`;
  $("orderList").innerHTML = d.rows.map((q) =>
    `<div class="orow"><div class="l1"><b>${esc(q.coin)} ${esc(q.when)}</b><span class="muted">${esc(q.in)}</span><span>第${q.level}档 ${q.price}¢×${q.shares}</span><span class="muted">第${q.attempt}次</span>` +
    `${q.can_withdraw ? `<button class="small secondary" data-wd="${esc(q.key)}" data-what="${esc(`${q.coin} ${q.when} 第${q.level}档 ${q.price}¢×${q.shares}`)}" aria-label="撤 ${esc(`${q.coin} ${q.when} 第${q.level}档`)}">撤</button>` : ""}</div>` +
    `<div class="l2">${fillTxt("涨", q.up, q.up_filled)} · ${fillTxt("跌", q.down, q.down_filled)} · ${esc(q.phase_text)}` +
    `${q.result ? " · 结果" + esc(q.result) : q.reason ? ` · <span class="muted">${esc(q.reason)}</span>` : ""}${q.pnl == null ? "" : " · " + signed(q.pnl)}</div></div>`).join("") ||
    '<p class="muted">没有</p>';
  $("orderTable").innerHTML = "<tr><th>场次</th><th>还有</th><th>档</th><th>价格×份数</th><th>第几次</th><th>涨</th><th>跌</th><th>状态</th><th>原因 / 结果</th><th>盈亏</th><th></th></tr>" + (d.rows.map((q) =>
    `<tr><td>${esc(q.coin)} ${esc(q.when)}</td><td>${esc(q.in)}</td><td>${q.level}</td><td>${q.price}¢×${q.shares}</td><td>${q.attempt}</td>` +
    `<td>${esc(q.up)}${q.up_filled ? ` <b class="good">${q.up_filled}</b>` : ""}</td><td>${esc(q.down)}${q.down_filled ? ` <b class="good">${q.down_filled}</b>` : ""}</td>` +
    `<td>${esc(q.phase_text)}</td><td class="small">${esc(q.result ? "结果" + q.result : q.reason)}</td><td>${q.pnl == null ? "" : signed(q.pnl)}</td>` +
    `<td>${q.can_withdraw ? `<button class="small secondary" data-wd="${esc(q.key)}" data-what="${esc(`${q.coin} ${q.when} 第${q.level}档 ${q.price}¢×${q.shares}`)}" aria-label="撤 ${esc(`${q.coin} ${q.when} 第${q.level}档`)}">撤</button>` : ""}</td></tr>`).join("") || '<tr><td colspan="11" class="muted">没有</td></tr>');
  $("orderMore").textContent = d.more ? `还有 ${d.more} 条没显示` : "";
  for (const el of document.querySelectorAll("[data-wd]")) el.onclick = () => act("withdraw", `撤掉 ${el.dataset.what}？之后不再重挂。`, {key: el.dataset.wd});
}
$("coinFilter").onchange = () => { state.coin = $("coinFilter").value; store.set("coin", state.coin); loadOrders(); };

// ---- 复盘
const RANGES = [["all", "全部"], ["today", "今天"], ["yesterday", "昨天"], ["7d", "近 7 天"], ["30d", "近 30 天"], ["update", "上次更新起"], ["custom", "自定义"]];
const DAYS = [["all", "全部", ""], ["weekend", "仅周末", "北京时间周六 0 点～周一 8 点开场的场次"], ["weekday", "仅工作日", ""]];
const MSORT = [["time", "按时间"], ["loss", "亏最多"], ["gain", "赚最多"]];
// the review's parts in reading order: the chips under the filter jump to them, and the one in sight is lit
const PARTS = [["g-result", "结果"], ["g-why", "原因"], ["g-when", "时段"], ["g-tune", "调参"], ["g-detail", "明细"], ["g-export", "导出"]];
const shares = (v) => v == null ? "—" : String(Math.round(Number(v) * 100) / 100);
const plus = (v) => v == null ? "—" : `<span class="${v >= 0 ? "good" : "bad"}">${v >= 0 ? "+" : "-"}${Math.abs(Number(v)).toFixed(2)}</span>`;
state.jCoins = String(store.get("jCoins", "") || "").split(",").filter(Boolean);
state.mSort = state.mSort || "time";
state.jModelOn = store.get("jModelOn", "") === "1";     // 累计盈亏 with the model laid over it (each viewer's own)
state.jCoinsOpen = store.get("jCoinsOpen", "") === "1"; // the list of every market unfolded under 选市场
// the filter the chips show: the one being worked out (a chip lights up when it is clicked, not seconds later when the
// answer is back), else the last one the server took; with the markets tapped and not asked yet (tapCoins) over it
function jFilter() {
  const f = state.jPending || {range: state.jRange, from: state.jRange === "since" ? state.jSince : state.jFrom, to: state.jTo, coins: state.jCoins, sort: state.mSort, day: state.jDay};
  return state.jCoinWait ? Object.assign({}, f, {coins: state.jCoinWait}) : f;
}
function jWant(next) {   // a second chip clicked while the first is worked out adds to it (it was dropped)
  const f = jFilter();
  return Object.assign({range: f.range, from: f.from, to: f.to, coins: f.coins.slice(), sort: f.sort, day: f.day}, next || {});
}
// the markets by name, in the order the overview lists them (those no longer quoted after): the coin filter, 按挂价
function marketNames() {
  const named = {};
  for (const m of (state.report && state.report.markets) || []) named[m.key] = m.name;
  for (const m of (state.journal && state.journal.markets) || []) if (!(m.key in named)) named[m.key] = m.name + (m.on ? "" : "（已不挂）");
  return named;
}
function jQuery(f) {
  f = f || jWant();
  const p = new URLSearchParams({range: f.range});
  if (f.range === "custom") { p.set("from", f.from || ""); p.set("to", f.to || ""); }
  if (f.range === "since") p.set("from", f.from || "");   // from that moment on (an earlier update chosen)
  if (f.coins && f.coins.length) p.set("coins", f.coins.join(","));
  if (f.sort && f.sort !== "time") p.set("sort", f.sort);
  if (f.day && f.day !== "all") p.set("day", f.day);
  return p.toString();
}
// The filter of what is on the page: an export (and a price's fills) is of that. A time named by the day or by the last
// update (今天, 近 7 天, 上次更新起) goes as the moments it stood for when the review came (12-17 audit: past midnight, or
// after a settings change, the file was of the new day or the newer update while the page still showed the last)
const shownQuery = () => {
  if (state.jShown == null) return jQuery();
  const p = new URLSearchParams(state.jShown), S = state.journal && state.journal.span;
  if (S && S.from && S.range === p.get("range") && S.range !== "custom" && S.range !== "since") {
    p.set("range", S.to ? "custom" : "since"); p.set("from", S.from); if (S.to) p.set("to", S.to);
  }
  return p.toString();
};
// A long table shows its first rows; 展开 puts all of them in a box of its own with the header in sight. (The boxes
// were there from the start: on a phone a swipe over one moved the table and not the page, 500 rows deep.)
const CAPS = {jDay: 10, jCoin: 12, jMarket: 12, jDetail: 12, jWeekendEach: 6, jPriceRows: 12};   // jCoin: 按市场, 59 markets
const keptEnd = (row) => /^<tr[^>]*\sdata-keep="end"/.test(row);   // a total: in sight under the first rows too
const opened = new Set(), tables = {};
// The P&L columns sort (12-17: "复盘里面的盈亏可以升降序"): a click on 盈亏 (已结算盈亏, 单场均, 收益率 …) sorts the rows
// by it, the most first (▼), again the least first (▲), a third time back as they came. A row without a figure (—,
// 待结算) goes last either way; a row marked data-keep stays at its end (a total, the actual result). Kept while the page
// is open: the next refresh is sorted alike. 按市场 sorts on the server, over every window (its chips 赚最多 / 亏最多).
// SORT_ALSO: a table's other columns that sort so (12-17: 按市场's 成交额 and 成交份数, "能看见各个市场的交易量")
const SORTABLE = /盈亏|单场均|收益率/, SORT_ALSO = {jCoin: /成交额|成交份数/}, sorts = {};   // sorts: table id -> [column, 1 the most first | -1 the least first]
const SERVER_SORT = {jMarket: {get: () => ({gain: 1, loss: -1})[state.mSort] || 0, set: (dir) => loadJournal({sort: dir > 0 ? "gain" : dir < 0 ? "loss" : "time"})}};
const headText = (h) => String(h).replace(/<[^>]*>/g, "");
function cellNumber(td) {   // +$12.34, -$5.00, 12.3%: the first number in the cell; none (—, 待结算, empty): null
  const m = td ? td.textContent.replace(/[$,\s]/g, "").replace(/\u2212/g, "-").match(/[-+]?\d+(?:\.\d+)?/) : null;
  return m ? Number(m[0]) : null;
}
function sortRows(rows, col, dir) {
  const tpl = document.createElement("template");
  const keyed = rows.map((html, i) => {
    tpl.innerHTML = html;
    const tr = tpl.content.firstElementChild;
    return {html, i, keep: (tr && tr.getAttribute("data-keep")) || "", v: tr ? cellNumber(tr.children[col]) : null};
  });
  const mid = keyed.filter((x) => !x.keep).sort((a, b) => ((a.v == null) - (b.v == null)) || (a.v == null ? 0 : dir * (b.v - a.v)) || a.i - b.i);
  return keyed.filter((x) => x.keep === "start").concat(mid, keyed.filter((x) => x.keep && x.keep !== "start")).map((x) => x.html);
}
function headCell(h, i, dir, id) {
  if (!SORTABLE.test(headText(h)) && !(SORT_ALSO[id] && SORT_ALSO[id].test(headText(h)))) return `<th>${h}</th>`;
  return `<th aria-sort="${dir > 0 ? "descending" : dir < 0 ? "ascending" : "none"}"><button type="button" class="thsort" data-sort="${i}" ` +
    `title="点一下从高到低排，再点从低到高，第三下恢复原来的顺序">${h}<span class="sortmark" aria-hidden="true">${dir > 0 ? "▼" : dir < 0 ? "▲" : "↕"}</span></button></th>`;
}
function table(id, head, rows, empty) {
  const t = $(id); if (!t) return;
  const cap = CAPS[id] || 0, long = cap > 0 && rows.length > cap + 2, open = long && opened.has(id);
  tables[id] = [head, rows, empty];
  const server = SERVER_SORT[id];
  const [col, dir] = server ? [head.findIndex((h) => SORTABLE.test(headText(h))), server.get()] : (sorts[id] || [-1, 0]);
  const list = !server && dir && col >= 0 && col < head.length ? sortRows(rows, col, dir) : rows;
  t.innerHTML = "<tr>" + head.map((h, i) => headCell(h, i, i === col ? dir : 0, id)).join("") + "</tr>" + ((long && !open ? list.slice(0, cap).concat(list.slice(cap).filter(keptEnd)) : list).join("") || `<tr><td colspan="${head.length}" class="muted">${empty || "这段时间没有记录"}</td></tr>`);
  for (const b of t.querySelectorAll("button[data-sort]")) b.onclick = () => {
    const i = Number(b.dataset.sort), now = i === col ? dir : 0, next = now > 0 ? -1 : now < 0 ? 0 : 1;   // ▼, then ▲, then as they came
    if (server) return server.set(next);
    if (next) sorts[id] = [i, next]; else delete sorts[id];
    table(id, ...tables[id]); edges();
    const again = $(id) && $(id).querySelector(`button[data-sort="${i}"]`); if (again) again.focus();   // the keyboard stays on it
  };
  if (!cap) return;
  const box = t.parentElement; box.classList.toggle("tall", open);
  let more = box.nextElementSibling;
  if (!more || !more.classList.contains("more")) { more = document.createElement("p"); more.className = "more"; box.after(more); }
  more.hidden = !long; more.replaceChildren();
  if (!long) return;
  const b = document.createElement("button"); b.type = "button"; b.className = "link";
  b.textContent = open ? `收起，只看前 ${cap} 行` : `展开全部 ${rows.length} 行`;
  b.setAttribute("aria-expanded", String(open));
  b.onclick = () => {
    if (open) opened.delete(id); else opened.add(id);
    table(id, ...tables[id]); edges();
    if (open) { box.scrollTop = 0; const sec = box.closest("section"); if (sec && sec.getBoundingClientRect().top < 0) sec.scrollIntoView({block: "start"}); }
  };
  more.appendChild(b);
}
// a name with its hint in brackets: the hint under it (a first column that stays in sight must be narrow)
const twoLine = (name) => { const m = /^(.*?)（(.*)）$/.exec(name); return m ? `${esc(m[1])}<br><span class="muted small">${esc(m[2])}</span>` : esc(name); };
const thisYear = () => String(new Date(Date.now() + 8 * 3600 * 1000).getUTCFullYear());
const shortDay = (day, weekday, cut) => (day.slice(0, 4) === thisYear() ? day.slice(5) : day) + (weekday ? " " + weekday : "") +
  (cut ? `（${cut}）` : "");   // cut: the time filter holds only that part of the day (since an update, a custom time)
function how(id, text) { const p = $(id); p.textContent = text || ""; p.parentElement.hidden = !text; }   // a 怎么看 with nothing in it is not shown
const calm = () => window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches;
function jump(id) {
  let el = $(id); if (!el) return;
  while (el && el.hidden) el = el.previousElementSibling;   // a part with nothing to show: the heading before it
  if (!el) return;
  // a short way glides; a long one goes at once (the page is nine screens: gliding through it took a second and a half)
  const far = Math.abs(el.getBoundingClientRect().top) > 2 * window.innerHeight;
  el.scrollIntoView({behavior: calm() || far ? "auto" : "smooth", block: "start"});
}
// a table wider than the screen fades out at its right edge while there is more that way, and its first column
// (which stays in sight) gets a line once the rest has moved under it
function edge(s) { s.classList.toggle("more", s.scrollWidth - s.clientWidth - s.scrollLeft > 6); s.classList.toggle("left", s.scrollLeft > 2); }
function edges() { for (const s of document.querySelectorAll("#tab-journal .scroll")) edge(s); }
document.addEventListener("scroll", (ev) => { const s = ev.target; if (s && s.classList && s.classList.contains("scroll")) edge(s); }, true);
document.addEventListener("toggle", () => requestAnimationFrame(edges), true);   // a table inside a <details> just opened
$("jNavChips").innerHTML = PARTS.map(([id, name]) => `<button type="button" class="chip" data-go="${id}">${name}</button>`).join("");
for (const b of document.querySelectorAll("[data-go]")) b.onclick = () => jump(b.dataset.go);
let spyWait = false;
function spy() {
  spyWait = false;
  if (state.tab !== "journal" || $("jBody").hidden) return;
  const line = $("jNav").getBoundingClientRect().bottom + 28;
  let cur = PARTS[0][0];
  for (const [id] of PARTS) if ($(id).getBoundingClientRect().top <= line) cur = id;
  if (window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 4) cur = PARTS[PARTS.length - 1][0];   // the last part is short
  for (const b of document.querySelectorAll("[data-go]")) {
    const on = b.dataset.go === cur;
    if (on && !b.classList.contains("on")) { const row = $("jNavChips"); row.scrollLeft = Math.max(0, b.offsetLeft - row.clientWidth / 2 + b.offsetWidth / 2); }
    b.classList.toggle("on", on); if (on) b.setAttribute("aria-current", "true"); else b.removeAttribute("aria-current");
  }
}
window.addEventListener("scroll", () => { if (!spyWait) { spyWait = true; requestAnimationFrame(spy); } }, {passive: true});
function renderFilters(info) {
  const F = jFilter();
  $("jRanges").innerHTML = RANGES.map(([k, label]) => `<button type="button" class="chip ${k === F.range ? "on" : ""}" aria-pressed="${k === F.range}" data-jr="${k}">${label}</button>`).join("");
  $("jCustom").hidden = F.range !== "custom" && $("jCustom").dataset.open !== "1";
  for (const el of document.querySelectorAll("[data-jr]")) el.onclick = () => {
    const k = el.dataset.jr;
    if (k === "custom") {  // the picker opens on the bounds shown now (or the last 7 days); 筛选 applies it
      const P = (info && info.presets) || {}, now = info && info.range !== "all" ? info : P["7d"] || {};
      // since an update (no end): from that moment to the end of tomorrow (windows are quoted a day ahead), the same
      // windows; the end was left empty and 筛选 said 开始和结束都要选 (12-17 audit)
      if (now.from && !now.to && $("jCustom").dataset.open !== "1") showCustom(pickerTime(now.from), pickerTime((P.today || {}).to, 1));
      if (!$("jFrom").value) $("jFrom").value = state.jFrom || now.from || "";
      if (!$("jTo").value) $("jTo").value = state.jTo || now.to || "";
      $("jCustom").dataset.open = "1"; $("jCustom").hidden = false; return;
    }
    $("jCustom").dataset.open = ""; loadJournal({range: k});
  };
  // the update points (a settings change, a new version of the trading), the latest first: 上次更新起 is the first one
  const ups = (info && info.updates) || [], sel = $("jUpdates"), since = F.range === "since" ? F.from || "" : "";
  if (info) $("jUpdateRow").hidden = !ups.length && !since;   // before the first review the row is there, empty: nothing under it moves when the list comes
  sel.disabled = !ups.length && !since;
  sel.replaceChildren();
  const opt = (value, text) => { const o = document.createElement("option"); o.value = value; o.textContent = text; sel.appendChild(o); return o; };
  opt("", "从某一次更新开始看…");
  ups.forEach((u, i) => opt(String(i), `${u.when} ${u.kind}${u.text ? "：" + u.text : ""}`));
  // an update's start is to the second (two in one minute are two entries); one that is none of these (older than
  // the ones listed, remembered from an earlier visit) is said here: no time chip is lit for it (12-17 audit)
  const chosen = F.range === "update" ? 0 : since ? ups.findIndex((u) => u.from === since) : -1;
  if (since && chosen < 0) opt("since", since.slice(5, 16).replace("T", " ") + " 起");
  sel.value = chosen >= 0 ? String(chosen) : since ? "since" : "";
  sel.onchange = () => {
    if (sel.value === "" || sel.value === "since") return;
    const i = Number(sel.value);
    $("jCustom").dataset.open = "";
    loadJournal(i === 0 ? {range: "update"} : {range: "since", from: ups[i].from});
  };
  $("jDays").innerHTML = DAYS.map(([k, label, tip]) => `<button type="button" class="chip ${k === F.day ? "on" : ""}" aria-pressed="${k === F.day}" data-jd="${k}"${tip ? ` title="${tip}"` : ""}>${label}</button>`).join("");
  for (const el of document.querySelectorAll("[data-jd]")) el.onclick = () => loadJournal({day: el.dataset.jd});
  renderCoins(F);
}
// The market filter (12-17 review: 59 markets were 59 chips, a phone screen of them). 全部; quick chips that choose a
// group's or a length's markets at once (tapped again with all of them chosen: they go); every market under 选市场 ▾,
// by group, and while that is folded the markets chosen one by one stay in sight beside it (a lit quick chip says
// its own). A short list, or one of a single group and length, shows its markets as chips as before.
const GROUPS = ["加密", "商品", "指数", "美股"];
const LENGTHS = [["5m", "5分钟"], ["15m", "15分钟"], ["1h", "1小时"]];
const EXTRA_SHOWN = 6;   // markets chosen one by one named beside the folded list; more: how many
function marketMeta() {   // key -> {group, kind}, as the review's list says them (Console.known_markets)
  const meta = {};
  for (const m of (state.journal && state.journal.markets) || []) meta[m.key] = {group: m.group || "", kind: m.kind || ""};
  return meta;
}
function renderCoins(F) {
  const named = marketNames(), meta = marketMeta(), keys = Object.keys(named);
  for (const c of F.coins) if (!keys.includes(c)) keys.push(c);
  const group = (k) => (meta[k] || {}).group || "", kind = (k) => (meta[k] || {}).kind || "";
  // the quick chips: once the review's list says each market's group and length, for a list of five or more that
  // spans two groups or two lengths (a shorter one needs none: its own chips are as quick)
  const quick = [], many = keys.length > 4 && Object.keys(meta).length > 0;
  const groups = GROUPS.filter((g) => keys.some((k) => group(k) === g)), lengths = LENGTHS.filter(([x]) => keys.some((k) => kind(k) === x));
  if (many && groups.length > 1) for (const g of groups) quick.push(["g:" + g, g, keys.filter((k) => group(k) === g)]);
  if (many && lengths.length > 1) for (const [x, label] of lengths) quick.push(["k:" + x, label, keys.filter((k) => kind(k) === x)]);
  const chosen = new Set(F.coins), all = (list) => list.length > 0 && list.every((k) => chosen.has(k));
  const fold = quick.length > 0, open = fold && !!state.jCoinsOpen;
  const chip = (k) => `<button type="button" class="chip ${chosen.has(k) ? "on" : ""}" aria-pressed="${chosen.has(k)}" data-jc="${esc(k)}">${esc(named[k] || k.toUpperCase())}</button>`;
  const covered = new Set(quick.filter((q) => all(q[2])).flatMap((q) => q[2]));
  const extra = F.coins.filter((k) => !covered.has(k));
  // the chips rebuilt under the keyboard: it stays on the one it was on
  const was = document.activeElement, inside = !!(was && was.closest && was.closest("#jCoins, #jCoinsAll"));
  const again = !inside ? "" : was.id === "jCoinsMore" ? "#jCoinsMore" : was.dataset.jq != null ? `[data-jq="${was.dataset.jq}"]` : `[data-jc="${was.dataset.jc}"]`;
  $("jCoins").innerHTML = `<button type="button" class="chip ${F.coins.length ? "" : "on"}" aria-pressed="${!F.coins.length}" data-jc="">全部</button>` +
    quick.map(([id, label, list]) => `<button type="button" class="chip ${all(list) ? "on" : ""}" aria-pressed="${all(list)}" data-jq="${esc(id)}" title="选全部 ${list.length} 个${esc(label)}市场，再点一次去掉">${esc(label)}</button>`).join("") +
    (!fold ? keys.map(chip).join("") : `<button type="button" class="chip" id="jCoinsMore" aria-expanded="${open}" aria-controls="jCoinsAll">${open ? "收起 ▴" : "选市场 ▾"}</button>` +
      (open || !extra.length ? "" : '<span class="muted small csel">已选</span>' + extra.slice(0, EXTRA_SHOWN).map((k) =>
        `<button type="button" class="chip on" aria-pressed="true" data-jc="${esc(k)}" title="去掉">${esc(named[k] || k.toUpperCase())}<span aria-hidden="true"> ×</span></button>`).join("") +
        (extra.length > EXTRA_SHOWN ? `<span class="muted small csel">等 ${extra.length} 个</span>` : "")));
  const box = $("jCoinsAll");
  box.hidden = !open;
  box.innerHTML = !open ? "" : GROUPS.concat([""]).map((g) => [g, keys.filter((k) => group(k) === g)]).filter(([, list]) => list.length).map(([g, list]) =>
    `<div class="mgrp"><span class="gname">${esc(g || "其他")}</span><span class="chips">${list.map(chip).join("")}</span></div>`).join("");
  for (const el of document.querySelectorAll("[data-jc]")) el.onclick = () => {
    const c = el.dataset.jc, now = jFilter().coins;
    tapCoins(!c ? [] : now.includes(c) ? now.filter((x) => x !== c) : now.concat([c]));
  };
  for (const el of document.querySelectorAll("[data-jq]")) el.onclick = () => {
    const q = quick.find((x) => x[0] === el.dataset.jq), now = jFilter().coins;
    if (!q) return;
    const list = q[2], every = list.every((k) => now.includes(k));
    tapCoins(every ? now.filter((k) => !list.includes(k)) : now.concat(list.filter((k) => !now.includes(k))));
  };
  const more = $("jCoinsMore");
  if (more) more.onclick = () => { state.jCoinsOpen = !state.jCoinsOpen; store.set("jCoinsOpen", state.jCoinsOpen ? "1" : ""); renderCoins(jFilter()); };
  if (again) { const el = document.querySelector(again); if (el) el.focus(); }
}
// A market or quick chip: lit at once, the review asked 300 ms after the last such tap (three quick taps, one review:
// each tap asked for one, and the server worked out every one of them). loadJournal takes the markets waiting with
// whatever it asks next (a time chip meanwhile, the minute's refresh). Tapped back to the markets shown, with nothing
// asked meanwhile: nothing to ask (a long ledger dimmed the page seconds for the same review).
const COIN_WAIT_MS = 300;
function tapCoins(coins) {
  state.jCoinWait = coins; clearTimeout(state.jCoinTimer);
  state.jCoinTimer = setTimeout(() => {
    const wait = state.jCoinWait; if (!wait) return;
    if (!jLoading && !state.jPending && jQuery(jWant({coins: wait})) === state.jShown) { state.jCoinWait = null; renderCoins(jFilter()); return; }
    loadJournal({coins: wait});
  }, COIN_WAIT_MS);
  renderCoins(jFilter());
}
// The two inputs show the custom range asked for, wherever it was asked: typed in them, a weekend's row clicked, or
// remembered from the last visit. They were filled only by the 自定义 chip, and only when empty: after a weekend's row
// they kept the range before it and 筛选 went back to that one; after a reload on a remembered range they stood empty
// and 筛选 was refused.
function showCustom(from, to) { $("jFrom").value = from || ""; $("jTo").value = to || ""; }
// a moment of the server's (Beijing; to the second when it has one) as the picker takes it: up to the next minute (the
// windows start on the minute: the same ones are in), and `days` later
function pickerTime(t, days) {
  const ms = Date.parse(t + "Z");
  return isNaN(ms) ? "" : new Date(Math.ceil(ms / 60000) * 60000 + (days || 0) * 86400000).toISOString().slice(0, 16);
}
if (state.jRange === "custom") showCustom(state.jFrom, state.jTo);
$("jApply").onclick = () => {
  const from = $("jFrom").value, to = $("jTo").value;
  if (!from || !to) return toast("开始和结束都要选", true);
  loadJournal({range: "custom", from, to});
};
function marketLink(slug, label) {
  return `<a class="mlink" href="https://polymarket.com/event/${encodeURIComponent(slug)}" target="_blank" rel="noopener" data-url="https://polymarket.com/event/${encodeURIComponent(slug)}">${esc(label)}</a>`;
}
document.addEventListener("click", (ev) => {  // a market opens on Polymarket (inside Telegram: its own browser)
  const a = ev.target.closest && ev.target.closest("a.mlink");
  if (a && tg && tg.openLink) { ev.preventDefault(); tg.openLink(a.dataset.url); }
});

// The cumulative P&L (结果), one chart (12-17 review: the curve by day and the model's were the same money twice, a
// screen apart): by the windows' day, one series; with 叠加模型 EV 和运气范围 on (each viewer's choice, kept), the plan
// against what happened, two lines on one axis (dollars) and the range luck explains around the plan as a band.
// Identity is never the colour alone: a legend, the lines' ends labelled, every number in the table under it. Fewer
// than two days with a window started while the model has points: the actual line by the model's steps stands in.
function niceStep(raw) { const p = Math.pow(10, Math.floor(Math.log10(raw))), n = raw / p; return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10) * p; }
function tickText(v) { const a = Math.abs(v); return (v < 0 ? "-$" : "$") + (a >= 10000 ? (a / 1000).toFixed(a % 1000 ? 1 : 0) + "K" : a.toFixed(a < 10 && a % 1 ? 1 : 0)); }
const usd = (v) => (v >= 0 ? "+$" : "-$") + Math.abs(v).toFixed(2);
// the days the curve runs over, the oldest first: up to the newest day with a window that has started, as the line
// over 每日汇总 (with windows quoted a day ahead the newest is tomorrow's, all zeros, and the curve ran on flat to it:
// 12-17 audit)
function chartDays(d) {
  const days = (d && d.by_day) || [];
  const newest = days.findIndex((x) => x.quoted);
  return (newest < 0 ? [] : days.slice(newest)).reverse();
}
const modelHas = (M) => !!(M && M.total && M.total.windows && (M.points || []).length);
function renderChart() {
  const d = state.journal || {}, M = d.model, pts = chartDays(d), model = modelHas(M);
  $("jChartBox").hidden = pts.length < 2 && !model;
  if (pts.length < 2 && !model) return;
  const on = model && !!state.jModelOn, mode = $("jChartMode"), legend = $("jModelLegend");
  mode.hidden = !model; mode.classList.toggle("on", on); mode.setAttribute("aria-pressed", String(on));
  legend.hidden = !on; legend.replaceChildren();
  if (on) for (const [cls, text] of [["key", "实际盈亏"], ["key m", "模型 EV（每边按 50% 胜率）"], ["key band", "运气范围（模型 ±2σ）"]]) {
    const item = document.createElement("span"), k = document.createElement("i"); k.className = cls;
    item.appendChild(k); item.appendChild(document.createTextNode(text)); legend.appendChild(item);
  }
  if (on || pts.length < 2) drawModel($("jChart"), M, on); else drawDays($("jChart"), pts);
}
$("jChartMode").onclick = () => { state.jModelOn = !state.jModelOn; store.set("jModelOn", state.jModelOn ? "1" : ""); renderChart(); };
// The crosshair, on a point: the one under the pointer, the keyboard's ← → once the chart has the focus. A phone has no
// hover: a tap puts it there (and a sideways drag moves it: the charts let the page take only up-and-down swipes); it
// stays when the finger lifts, till a tap anywhere else, and goes when the finger scrolls the page instead.
let chartAway = null;   // [the chart, its hide] a finger left the crosshair on
document.addEventListener("pointerdown", (ev) => { if (chartAway && !chartAway[0].contains(ev.target)) { chartAway[1](); chartAway = null; } }, true);
function crosshair(box, svg, hit, n, W, L, R, show, hide) {
  let at = -1;
  const put = (i) => { at = Math.max(0, Math.min(n - 1, i)); show(at); };
  const pick = (ev) => { const r = svg.getBoundingClientRect(), px = (ev.clientX - r.left) / r.width * W; put(Math.round((px - L) / ((W - L - R) / (n - 1)))); };
  hit.addEventListener("pointermove", pick);
  hit.addEventListener("pointerdown", (ev) => { pick(ev); if (ev.pointerType === "touch") chartAway = [box, hide]; });
  hit.addEventListener("pointerleave", (ev) => { if (ev.pointerType !== "touch") hide(); });   // a finger leaves when it lifts
  hit.addEventListener("pointercancel", hide);
  box.onfocus = () => put(at < 0 ? n - 1 : at);
  box.onblur = hide;
  box.onkeydown = (ev) => { if (ev.key === "ArrowLeft" || ev.key === "ArrowRight") { ev.preventDefault(); put((at < 0 ? n - 1 : at) + (ev.key === "ArrowLeft" ? -1 : 1)); } };
}
// by the windows' day: one series, one axis; the crosshair snaps to a day
function drawDays(box, pts) {
  let cum = 0;
  const data = pts.map((d) => ({day: d.day, pnl: d.pnl, volume: d.volume, cum: (cum += d.pnl)}));
  const endText = (cum >= 0 ? "+$" : "-$") + Math.abs(cum).toFixed(2);
  const W = Math.max(280, box.clientWidth || 600), H = 200, L = 52, R = 16 + endText.length * 7.5, T = 12, B = 26;
  const ys = data.map((p) => p.cum).concat([0]);
  let lo = Math.min(...ys), hi = Math.max(...ys);
  const step = niceStep((hi - lo) / 4 || 1);
  lo = Math.floor(lo / step) * step; hi = Math.ceil(hi / step) * step; if (hi === lo) hi = lo + step;
  const x = (i) => L + (W - L - R) * (i / (data.length - 1)), y = (v) => T + (H - T - B) * (1 - (v - lo) / (hi - lo));
  const ns = "http://www.w3.org/2000/svg", svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`); svg.setAttribute("width", "100%"); svg.setAttribute("height", H); svg.setAttribute("role", "img");
  const el = (tag, attrs, text) => { const e = document.createElementNS(ns, tag); for (const k in attrs) e.setAttribute(k, attrs[k]); if (text != null) e.textContent = text; svg.appendChild(e); return e; };
  for (let v = lo; v <= hi + step / 2; v += step) {
    el("line", {x1: L, x2: W - R, y1: y(v), y2: y(v), class: Math.abs(v) < step / 2 ? "axis0" : "grid"});
    el("text", {x: L - 6, y: y(v) + 4, "text-anchor": "end", class: "tick"}, tickText(Math.abs(v) < step / 2 ? 0 : v));
  }
  const ticks = data.length > 2 ? [0, Math.floor((data.length - 1) / 2), data.length - 1] : [0, data.length - 1];
  for (const i of ticks) el("text", {x: x(i), y: H - 6, "text-anchor": i === 0 ? "start" : i === data.length - 1 ? "end" : "middle", class: "tick"}, data[i].day.slice(5));
  el("path", {d: data.map((p, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(p.cum).toFixed(1)}`).join(""), class: "pline"});
  const last = data[data.length - 1];
  el("circle", {cx: x(data.length - 1), cy: y(last.cum), r: 4, class: "pdot"});
  el("text", {x: x(data.length - 1) + 8, y: y(last.cum) + 4, class: "plabel"}, endText);
  const cross = el("line", {x1: 0, x2: 0, y1: T, y2: H - B, class: "cross", visibility: "hidden"});
  const mark = el("circle", {cx: 0, cy: 0, r: 4, class: "pdot", visibility: "hidden"});
  const hit = el("rect", {x: L, y: T, width: W - L - R, height: H - T - B, fill: "transparent"});
  box.replaceChildren(svg);
  box.setAttribute("aria-label", "累计盈亏图（按开场日），左右方向键看每一天");
  const tip = document.createElement("div"); tip.className = "ctip"; tip.hidden = true; box.appendChild(tip);
  const show = (at) => {
    const p = data[at];
    cross.setAttribute("x1", x(at)); cross.setAttribute("x2", x(at)); cross.setAttribute("visibility", "visible");
    mark.setAttribute("cx", x(at)); mark.setAttribute("cy", y(p.cum)); mark.setAttribute("visibility", "visible");
    tip.replaceChildren();
    const line = (cls, text) => { const d = document.createElement("div"); d.className = cls; d.textContent = text; tip.appendChild(d); };
    line("tv", "累计 " + (p.cum >= 0 ? "+$" : "-$") + Math.abs(p.cum).toFixed(2));
    line("tl", p.day + "：当天 " + (p.pnl >= 0 ? "+$" : "-$") + Math.abs(p.pnl).toFixed(2) + "，成交额 $" + Number(p.volume).toFixed(2));
    tip.hidden = false;
    const left = Math.min(Math.max(0, x(at) / W * box.clientWidth - 90), box.clientWidth - 190);
    tip.style.left = left + "px";
  };
  const hide = () => { cross.setAttribute("visibility", "hidden"); mark.setAttribute("visibility", "hidden"); tip.hidden = true; };
  crosshair(box, svg, hit, data.length, W, L, R, show, hide);
}
// by the windows' start, at the model's steps (a window, an hour or a day: by how long the filter spans); overlay: the
// plan (its line, its band of luck) beside what happened, else what happened alone
function drawModel(box, M, overlay) {
  const data = [{label: "开始", pnl: 0, ev: 0, sd: 0}].concat(M.points);
  const last = data[data.length - 1], endA = usd(last.pnl), endE = usd(last.ev);
  const W = Math.max(280, box.clientWidth || 600), H = 220, L = 52, R = 16 + (overlay ? Math.max(endA.length, endE.length) : endA.length) * 7.5, Tp = 12, B = 26;
  const ys = data.flatMap((p) => overlay ? [p.pnl, p.ev - 2 * p.sd, p.ev + 2 * p.sd] : [p.pnl]).concat([0]);
  let lo = Math.min(...ys), hi = Math.max(...ys);
  const tick = niceStep((hi - lo) / 4 || 1);
  lo = Math.floor(lo / tick) * tick; hi = Math.ceil(hi / tick) * tick; if (hi === lo) hi = lo + tick;
  const x = (i) => L + (W - L - R) * (i / (data.length - 1)), y = (v) => Tp + (H - Tp - B) * (1 - (v - lo) / (hi - lo));
  const ns = "http://www.w3.org/2000/svg", svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`); svg.setAttribute("width", "100%"); svg.setAttribute("height", H); svg.setAttribute("role", "img");
  const el = (tag, attrs, text) => { const e = document.createElementNS(ns, tag); for (const k in attrs) e.setAttribute(k, attrs[k]); if (text != null) e.textContent = text; svg.appendChild(e); return e; };
  for (let v = lo; v <= hi + tick / 2; v += tick) {
    el("line", {x1: L, x2: W - R, y1: y(v), y2: y(v), class: Math.abs(v) < tick / 2 ? "axis0" : "grid"});
    el("text", {x: L - 6, y: y(v) + 4, "text-anchor": "end", class: "tick"}, tickText(Math.abs(v) < tick / 2 ? 0 : v));
  }
  const ticks = data.length > 3 ? [1, Math.floor(data.length / 2), data.length - 1] : [data.length - 1];
  for (const i of ticks) el("text", {x: x(i), y: H - 6, "text-anchor": i === data.length - 1 ? "end" : i === 1 ? "start" : "middle", class: "tick"}, data[i].label);
  const path = (f) => data.map((p, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(f(p)).toFixed(1)}`).join("");
  if (overlay) {
    el("path", {d: path((p) => p.ev + 2 * p.sd) + data.slice().reverse().map((p, i) => `L${x(data.length - 1 - i).toFixed(1)},${y(p.ev - 2 * p.sd).toFixed(1)}`).join("") + "Z", class: "mband"});
    el("path", {d: path((p) => p.ev), class: "mline"});
  }
  el("path", {d: path((p) => p.pnl), class: "pline"});
  const xe = x(data.length - 1), apart = Math.abs(y(last.pnl) - y(last.ev)) >= 14;   // ends too close: the legend and the table name the plan's
  if (overlay) el("circle", {cx: xe, cy: y(last.ev), r: 4, class: "mdot"});
  el("circle", {cx: xe, cy: y(last.pnl), r: 4, class: "pdot"});
  if (overlay && apart) el("text", {x: xe + 8, y: y(last.ev) + 4, class: "plabel"}, endE);
  el("text", {x: xe + 8, y: y(last.pnl) + 4, class: "plabel"}, endA);
  const cross = el("line", {x1: 0, x2: 0, y1: Tp, y2: H - B, class: "cross", visibility: "hidden"});
  const markE = overlay ? el("circle", {cx: 0, cy: 0, r: 4, class: "mdot", visibility: "hidden"}) : null;
  const markA = el("circle", {cx: 0, cy: 0, r: 4, class: "pdot", visibility: "hidden"});
  const hit = el("rect", {x: L, y: Tp, width: W - L - R, height: H - Tp - B, fill: "transparent"});
  box.replaceChildren(svg);
  box.setAttribute("aria-label", overlay ? "累计盈亏和模型 EV 图，左右方向键看每个点" : "累计盈亏图（按开场时间），左右方向键看每个点");
  const tip = document.createElement("div"); tip.className = "ctip"; tip.hidden = true; box.appendChild(tip);
  const unit = M.step === 300 ? "这一场" : M.step === 3600 ? "这一小时" : "这一天";
  const show = (at) => {
    const p = data[at];
    cross.setAttribute("x1", x(at)); cross.setAttribute("x2", x(at)); cross.setAttribute("visibility", "visible");
    markA.setAttribute("cx", x(at)); markA.setAttribute("cy", y(p.pnl)); markA.setAttribute("visibility", "visible");
    if (markE) { markE.setAttribute("cx", x(at)); markE.setAttribute("cy", y(p.ev)); markE.setAttribute("visibility", "visible"); }
    tip.replaceChildren();
    const row = (cls, value, name) => {
      const d = document.createElement("div"); d.className = "tr";
      if (cls) { const k = document.createElement("i"); k.className = cls; d.appendChild(k); }
      const b = document.createElement("b"); b.textContent = value; d.appendChild(b);
      const n = document.createElement("span"); n.className = "tl"; n.textContent = name; d.appendChild(n); tip.appendChild(d);
    };
    const foot = document.createElement("div"); foot.className = "tl";
    if (overlay) {
      row("key", usd(p.pnl), "实际");
      row("key m", usd(p.ev), "模型 EV");
      row("", usd(p.pnl - p.ev), "实际 − 模型" + (p.sd > 0 ? `（${((p.pnl - p.ev) / p.sd).toFixed(1)}σ）` : ""));
      foot.textContent = `到 ${p.label}；运气范围 ${money(p.ev - 2 * p.sd)} ～ ${money(p.ev + 2 * p.sd)}`;
    } else {
      row("", usd(p.pnl), "累计");
      foot.textContent = at ? `到 ${p.label}；${unit} ${usd(p.pnl - data[at - 1].pnl)}` : "开始";
    }
    tip.appendChild(foot);
    tip.hidden = false;
    tip.style.left = Math.min(Math.max(0, x(at) / W * box.clientWidth - 100), Math.max(0, box.clientWidth - 230)) + "px";
  };
  const hide = () => { for (const m of [cross, markA, markE]) if (m) m.setAttribute("visibility", "hidden"); tip.hidden = true; };
  crosshair(box, svg, hit, data.length, W, L, R, show, hide);
}
// the model's words under the chart: its verdict always (luck or not), its points and how to read it folded
function renderModel() {
  const d = state.journal || {}, M = d.model;
  const has = !!(M && M.total && M.total.windows);
  $("jModelVerdict").hidden = $("jModelMore").hidden = !has;
  if (!has) return how("jModelNote", "");
  $("jModelVerdict").innerHTML = "<b>运气还是策略：</b>" + esc(M.verdict);
  const step = M.step === 300 ? "每场一个点" : M.step === 3600 ? "每小时一个点" : "每天一个点";
  table("jModelPoints", ["开场时间（" + step + "）", "累计实际", "累计模型 EV", "运气范围（模型 ±2σ）"], M.points.map((p) =>
    `<tr><td>${esc(p.label)}</td><td>${signed(p.pnl)}</td><td>${signed(p.ev)}</td><td>${money(p.ev - 2 * p.sd)} ～ ${money(p.ev + 2 * p.sd)}</td></tr>`));
  how("jModelNote", (chartDays(d).length >= 2 ? `点「叠加模型 EV 和运气范围」，图换成按开场时间累计（${step}），叠上模型 EV 和运气范围；再点一次回到按开场日。`
      : `只有一天的记录，图按开场时间累计（${step}）；点「叠加模型 EV 和运气范围」叠上模型 EV 和运气范围。`) + "各市场的模型 EV 和 z 值在下面「按市场」表里。" +
    "模型：开场前这一场的价格基准还没定，每一边按 50% 胜率，47¢ 买到的一份预期值 50¢，所以模型 EV = 0.5 ×（涨的份数 + 跌的份数）− 成本。" +
    "阴影是运气能解释的范围（模型 ±2σ；一场只买到一边时要么全赢要么全输，同一场各个加密币的结果又往往同方向，都算进去了；商品、指数、美股按各自独立算）。" +
    "实际曲线在阴影里：和五五开分不出差别；掉到阴影下面（z 值低于 −2）：买到的那一边赢得比五五开少，是被知道方向的人吃了单。" +
    (M.waiting ? `另有 ${M.waiting} 场有成交还没结算，没算在内。` : ""));
}
// 周末 vs 工作日: the windows in the time and coins chosen, whatever the 时段 chip, side by side; the weekend's stretches;
// each weekend, a click away from being the time filter
function renderWeekend() {
  const W = state.journal && state.journal.weekend;
  const has = !!(W && W.split && W.split.some((r) => r.filled || r.quoted));
  $("jWeekendBox").hidden = !has;
  if (!has) return;
  $("jWeekendVerdict").innerHTML = "<b>结论：" + esc(W.verdict) + "</b>";
  const head = ["", "已结算盈亏", "模型 EV", "实际 − 模型", "z 值", "单边：赢 / 保本", "成交率", "双边率", "成交 / 报价场次", "成交额", "单场均", "收益率"];
  const z = (v) => v == null ? "—" : `<span class="${v <= -2 ? "bad" : v >= 2 ? "good" : ""}">${v >= 0 ? "+" : "-"}${Math.abs(v).toFixed(1)}σ</span>`;
  const one = (r) => r.one_win_rate == null ? "—" : `<span class="${r.one_win_rate >= r.one_breakeven ? "good" : "bad"}">${r.one_win_rate}%</span> / ${r.one_breakeven}%`;
  const cells = (r) => `<td>${signed(r.pnl)}</td><td>${signed(r.ev)}</td><td>${signed(r.diff)}</td><td>${z(r.z)}</td><td>${one(r)}</td>` +
    `<td>${pct(r.fill_rate)}</td><td>${pct(r.both_rate)}</td><td>${r.filled} / ${r.quoted}${r.upcoming ? `<span class="muted">+${r.upcoming}</span>` : ""}</td>` +
    `<td>${money(r.volume)}</td><td>${r.avg_pnl == null ? "—" : signed(r.avg_pnl)}</td><td>${pct(r.roi)}</td>`;
  table("jWeekendSplit", head, W.split.map((r) => `<tr${(state.jDay === r.key) ? ' class="cur"' : ""}><td>${esc(r.name)}</td>${cells(r)}</tr>`));
  // no weekend window in the filter (its four stretches came all zeros, or none): that said once, and no empty table of
  // each weekend under it (12-17 audit)
  const parts = W.parts || [], each = W.each || [], any = each.length > 0 || parts.some((r) => r.quoted || r.filled || r.upcoming);
  table("jWeekendParts", head, any ? parts.map((r) => `<tr><td>${twoLine(r.name)}</td>${cells(r)}</tr>`) : [], "这段时间没有周末的场次");
  const eachBox = $("jWeekendEach").parentElement; eachBox.hidden = eachBox.previousElementSibling.hidden = !each.length;
  table("jWeekendEach", head, each.map((r, i) => `<tr data-we="${i}" style="cursor:pointer"><td><button type="button" class="link">${esc(r.name.replace("（进行中）", ""))}</button>` +
    `${r.ongoing ? '<br><span class="muted small">进行中</span>' : ""}</td>${cells(r)}</tr>`), "这段时间没有周末的场次");
  $("jWeekendEach").onclick = (ev) => {   // on the table: its rows are written again when it is opened out
    const tr = ev.target.closest && ev.target.closest("[data-we]"), each = (state.journal.weekend || {}).each || [];
    const r = tr && each[Number(tr.dataset.we)];
    if (r) { showCustom(r.from, r.to); loadJournal({range: "custom", from: r.from, to: r.to, day: "all"}); }   // that weekend whole (under 仅工作日 it would be empty)
  };
  how("jWeekendNote", "周末 = " + W.definition + "。这三张表总是把周末和工作日放在一起比（上面「时段」选的是什么都一样），时间和币种按上面的筛选。" +
    "周末一轮 56 小时、工作日 112 小时，总盈亏不能直接比，看「单场均」「收益率」和 z 值；z 值低于 −2 说明那段时间买到的一边赢得明显比五五开少。");
}
// The charts take their width from the page. One whose answer came while another tab was shown had none to take and
// was drawn 600 wide (on a desktop in the middle of its box, the crosshair naming another day than the one under the
// pointer; on a phone squeezed to half size), and stayed so until the data changed: drawn again when 复盘 is shown.
function redrawCharts() { if (!state.journal) return; renderChart(); edges(); }
let chartTimer = null;
window.addEventListener("resize", () => { clearTimeout(chartTimer); chartTimer = setTimeout(() => { if (state.tab === "journal") redrawCharts(); }, 200); });

// 按市场's sort chips: the sort being worked out lit at once, as the filter's chips are (it was lit seconds later, when
// the answer came: 12-17 audit)
function renderMSort() {
  const now = jFilter().sort || "time";
  $("mSort").innerHTML = MSORT.map(([k, label]) => `<button type="button" class="chip ${k === now ? "on" : ""}" aria-pressed="${k === now}" data-ms="${k}">${label}</button>`).join("");
  for (const el of document.querySelectorAll("[data-ms]")) el.onclick = () => loadJournal({sort: el.dataset.ms});  // sorted on the server, over every market
}
// A market's name (in 按市场, 每一场的盈亏 and 各市场回放) looks at that market alone: the whole page, as its chip in 币种
// would, from the top of the results. Its key from the review's list by the name every part gives a market
// (markets.name_of; marketNames() adds 已不挂 to some: not those). Plain where the key is not known, or the page shows
// that market alone already.
function marketKeys() {
  const keys = {};
  for (const m of (state.journal && state.journal.markets) || []) keys[m.name] = m.key;
  return keys;
}
function marketButton(name, keys) {
  const key = keys[name];
  if (!key || (state.jCoins.length === 1 && state.jCoins[0] === key)) return esc(name);
  return `<button type="button" class="link" data-mkey="${esc(key)}" title="只看${esc(name)}">${esc(name)}</button>`;
}
document.addEventListener("click", (ev) => {
  const b = ev.target.closest && ev.target.closest("#tab-journal button[data-mkey]");
  if (!b) return;
  loadJournal({coins: [b.dataset.mkey]});
  const top = $("jBody"), far = Math.abs(top.getBoundingClientRect().top) > 2 * window.innerHeight;
  top.scrollIntoView({behavior: calm() || far ? "auto" : "smooth", block: "start"});
});
function renderMarkets() {
  const d = state.journal; if (!d) return;
  renderMSort();
  const keys = marketKeys();
  // the market's name looks at it alone; the window's time opens it on Polymarket
  table("jMarket", ["市场（开场）", "盈亏", "结果", "成交额", "涨（份）", "跌（份）", "成交的档"], d.by_market.map((x) =>
    `<tr><td>${marketButton(x.coin, keys)} ${marketLink(x.slug, x.when)}</td><td>${x.pnl == null ? "—" : signed(x.pnl)}</td><td>${x.result ? esc(x.result) : '<span class="muted">待结算</span>'}</td>` +
    `<td>${money(x.volume)}</td><td>${x.up ? shares(x.up) : ""}</td><td>${x.down ? shares(x.down) : ""}</td><td>${esc(x.levels)}</td></tr>`), "这段时间没有成交的场次");
  const R = d.totals.range, idle = R.quoted + R.upcoming - R.filled;
  $("mNote").textContent = (d.market_count ? `${d.market_count} 场有成交` + (idle > 0 ? `，另有 ${idle} 场报价了但没成交（盈亏为 0，不列出）` : "") : "") +
    (d.market_more ? `；按「${(MSORT.find((m) => m[0] === state.mSort) || MSORT[0])[1]}」排在全部 ${d.market_count} 场里，页面列前 ${d.by_market.length} 场，全部的在「导出」的市场盈亏 CSV` : "");
}
// 按挂价: every market in the filter, or one of them alone (12-17: "这里可以各个市场单独看"). The chips switch this table
// only, not the page's filter; 看场次 lists that market's windows then. Shown when the filter has two markets or more.
const PRICE_CHIPS_WRAP = 8;   // more markets than this: one row
function renderPrice() {
  const d = state.journal; if (!d) return;
  const per = d.by_price_market || {}, named = marketNames(), order = Object.keys(named);
  const rank = (k) => { const i = order.indexOf(k); return i < 0 ? order.length : i; };
  const keys = Object.keys(per).sort((a, b) => rank(a) - rank(b) || a.localeCompare(b));
  if (state.pMkt && !per[state.pMkt]) state.pMkt = "";   // not in this filter: all of them
  const box = $("pMkts"); box.hidden = keys.length < 2;
  box.innerHTML = keys.length < 2 ? "" : `<button type="button" class="chip ${state.pMkt ? "" : "on"}" aria-pressed="${!state.pMkt}" data-pm="">全部市场</button>` +
    keys.map((k) => `<button type="button" class="chip ${k === state.pMkt ? "on" : ""}" aria-pressed="${k === state.pMkt}" data-pm="${esc(k)}">${esc(named[k] || k.toUpperCase())}</button>`).join("");
  for (const el of box.querySelectorAll("[data-pm]")) el.onclick = () => {
    state.pMkt = el.dataset.pm; priceSeq++; $("jPriceDetail").innerHTML = "";   // a price opened for the other choice closed
    renderPrice(); edges();
  };
  // many markets: one row on a phone (CSS #pMkts.line); the one chosen brought into it when it is out of sight
  const line = keys.length > PRICE_CHIPS_WRAP, lit = box.querySelector(".chip.on");
  box.classList.toggle("line", line); box.classList.toggle("scroll", line);
  if (line && lit && (lit.offsetLeft < box.scrollLeft || lit.offsetLeft + lit.offsetWidth > box.scrollLeft + box.clientWidth)) {
    box.scrollLeft = Math.max(0, lit.offsetLeft - box.clientWidth / 2 + lit.offsetWidth / 2);
  }
  const rows = (state.pMkt && keys.length > 1 ? per[state.pMkt] : d.by_price) || [];
  table("jPrice", ["挂价", "盈亏", "赢的比例 / 保本", "成交率", "报价次数", "双边", "成交份数", "第几档"], rows.map((x) =>
    `<tr><td>${x.filled ? `<button type="button" class="link" data-price="${x.price}">${x.price}¢ 看场次</button>` : x.price + "¢"}</td><td>${signed(x.pnl)}</td>` +
    `<td class="${x.win_rate == null ? "" : x.win_rate >= x.breakeven ? "good" : "bad"}">${x.win_rate == null ? "—" : x.win_rate + "%"} / ${x.breakeven}%</td>` +
    `<td>${pct(x.fill_rate)}</td><td>${x.quotes}${x.upcoming ? `<span class="muted">（+${x.upcoming} 未开场）</span>` : ""}</td><td>${x.both}</td><td>${shares(x.shares)}</td><td>${esc(x.levels)}</td></tr>`));
  $("jPrice").onclick = (ev) => { const b = ev.target.closest && ev.target.closest("[data-price]"); if (b) openPrice(b.dataset.price); };   // on the table: a sort writes its rows again
}
let priceSeq = 0;
// quiet: the review was read again (the minute's refresh) and the price open is read with it: what is shown stays
// until the new rows are in, a miss keeps it (12-17 audit: it kept the fills of when it was opened)
async function openPrice(price, quiet) {
  const seq = ++priceSeq, box = $("jPriceDetail");
  if (!quiet) { box.innerHTML = '<p class="muted small">读取中…</p>'; opened.delete("jPriceRows"); }   // another price: its first rows, not the last one's whole list
  let r;
  const query = new URLSearchParams(shownQuery()), one = state.pMkt || "";
  if (one) query.set("coins", one);   // one market chosen on 按挂价: its windows only
  try { r = await api("/api/journal/price?" + query.toString() + "&price=" + encodeURIComponent(price), {timeout: 60000}); }
  catch (e) {   // the network dropped, or the 60 s ran out: the box stayed on 读取中… with nothing said
    if (seq === priceSeq && !quiet) box.innerHTML = String(e.message) === "sign in" ? "" : '<p class="warn small">没读到（断网或超时），再点一次这个价格重试</p>';
    return;
  }
  if (seq !== priceSeq) return;   // another price (or another filter) was asked meanwhile
  if (r.status !== 200 || !r.data || !Array.isArray(r.data.rows)) { if (quiet) return; box.innerHTML = ""; return toast((r.data && r.data.error) || `读不到（HTTP ${r.status}）`, true); }
  const d = r.data, was = quiet && box.querySelector(".scroll"), at = was ? [was.scrollLeft, was.scrollTop] : null;
  box.innerHTML = `<h3 class="small" data-open="${esc(price)}" data-mkt="${esc(one)}">${one ? esc(marketNames()[one] || one.toUpperCase()) + " · " : ""}${d.price}¢ 成交的 ${d.count} 次（已结算的合计 ${signed(d.pnl)}，${d.losing} 次亏）<button type="button" class="link" id="jPriceClose">收起</button></h3><div class="scroll"><table id="jPriceRows"></table></div>` +
    (d.more ? `<p class="muted small">只列亏得最多的 ${d.rows.length} 次，另有 ${d.more} 次在导出的成交明细里</p>` : "");
  table("jPriceRows", ["市场（开场）", "第几档", "涨（份）", "跌（份）", "成本", "结果", "盈亏", "首次成交距开场"], d.rows.map((x) =>
    `<tr><td>${marketLink(x.slug, x.coin + " " + x.when)}</td><td>${x.level}</td><td>${x.up || ""}</td><td>${x.down || ""}</td><td>${money(x.cost)}</td>` +
    `<td>${x.result ? esc(x.result) : '<span class="muted">待结算</span>'}</td><td>${x.pnl == null ? "—" : signed(x.pnl)}</td><td>${lead(x.first_fill_lead_s)}</td></tr>`));
  if (at) [box.querySelector(".scroll").scrollLeft, box.querySelector(".scroll").scrollTop] = at;   // where the reader was in it
  $("jPriceClose").onclick = () => { box.innerHTML = ""; };
  edges();
}
const CHANGES_SHOWN = 3;
function renderChanges(list, labels) {
  const box = $("jChanges");
  $("jChangesHow").hidden = !list || !list.length;
  if (!list || !list.length) { box.innerHTML = '<p class="muted">还没有改过参数（从这个版本起，每次在网页、Telegram 或 Railway 变量里改参数都会记下时间）。</p>'; return; }
  const L = labels || {}, long = list.length > CHANGES_SHOWN + 1, open = long && opened.has("jChanges");
  const stat = (name, h, s) => `<tr><td>${name}</td><td>${h} 小时</td><td>${s.quoted}</td><td>${pct(s.fill_rate)}</td><td>${pct(s.both_rate)}</td><td>${money(s.volume)}</td><td>${signed(s.pnl)}</td><td>${s.avg_pnl == null ? "—" : signed(s.avg_pnl)}</td></tr>`;
  // a setting by the name the 参数 tab gives it (the page showed PREOPEN_CANCEL_SECONDS)
  box.innerHTML = (long && !open ? list.slice(0, CHANGES_SHOWN) : list).map((c, i) => `<div class="change"><div class="frow"><b>${esc(c.when)}</b><span class="muted">${esc(c.via)}</span>` +
    `<button type="button" class="link" data-since="${i}">从这次改参开始看 →</button></div>` +
    `<div class="muted">${c.changes.map((x) => esc((L[x[0]] || x[0]) + "：" + (x[1] || "（空）") + " → " + (x[2] || "（空）"))).join("；")}` +
    (c.count > 1 ? `<br>这是相隔不到 1 小时的 ${c.count} 次改动，合起来比：改之后从最后一次算起` : "") + (c.scope ? `<br>只算改到的市场：${esc(c.scope)}` : "") + `</div>` +
    `<div class="scroll"><table><tr><th></th><th>时长</th><th>报价场次</th><th>成交率</th><th>双边率</th><th>成交额</th><th>已结算盈亏</th><th>单场均盈亏</th></tr>` +
    stat("改之前", c.before_hours, c.before) + stat("改之后", c.after_hours, c.after) + "</table></div></div>").join("") +
    (long ? `<p class="more"><button type="button" class="link" id="jChangesMore" aria-expanded="${open}">${open ? `收起，只看最近 ${CHANGES_SHOWN} 次` : `展开全部 ${list.length} 次改参`}</button></p>` : "");
  for (const el of box.querySelectorAll("[data-since]")) el.onclick = () => {
    const c = list[Number(el.dataset.since)];
    // Beijing, to the second as the server writes an update's moment (a fraction up): from the minute, the window of
    // that minute, quoted on the settings before the change, was counted after it (12-17 audit)
    const t = Math.ceil(c.end || c.at), from = new Date((t + 8 * 3600) * 1000).toISOString().slice(0, t % 60 ? 19 : 16);
    $("jCustom").dataset.open = "";
    loadJournal({range: "since", from});   // from this change on, with no end: tomorrow's windows are in it too
  };
  if (long) $("jChangesMore").onclick = () => { if (open) opened.delete("jChanges"); else opened.add("jChanges"); renderChanges(list, labels); edges(); };
}
function punctualLine(p) {
  // how late the cancels at their time were confirmed (records from 12-05 on keep their cancel time), and what came
  // while a cancel was on its way; and (12-17) the orders that rested past their cancel time and the fills after
  // their order's signed expiry, said even when none (⚠️ when not: listed under it)
  const odd = !!(p && (p.placed_late || p.expired_fills));
  if (!p || !(p.windows || odd)) return "";
  const count = (n, text) => n ? `<span class="warn">⚠️ ${text}</span>` : `<span class="muted">${text}</span>`;
  const overdue = count(p.placed_late, `过了撤单时间才挂上 ${Number(p.placed_late || 0)} 张`) + '<span class="muted"> · </span>' +
    count(p.expired_fills, `签名到期后还成交 ${Number(p.expired_fills || 0)} 笔`) + (odd ? '<span class="warn">（列在下面）</span>' : "");
  if (!p.windows) return `<br><span class="muted">撤单准时：</span>${overdue}`;
  const late = p.late5 ? `；<span class="warn">${p.late5} 场晚了 5 秒以上（最晚的：${esc(p.worst.map((w) => `${w.window} ${w.late.toFixed(0)} 秒`).join("、"))}；全部列在下面）</span>` : "";
  const transit = p.transit_fills ? `；撤单在路上（过了撤单时间、还没确认）成交 ${p.transit_fills} 笔 ${shares(p.transit_shares)} 份，盈亏 ${signed(p.transit_pnl)}` : "";
  return `<br><span class="muted">撤单准时：${p.windows} 场到点撤单，确认比设定晚中位 ${p.median.toFixed(1)} 秒、最慢 ${p.max.toFixed(1)} 秒</span>${late}<span class="muted">${transit}；</span>${overdue}<span class="muted">；每一场见导出的「撤单准时」表</span>`;
}
// the orders that rested at or after their cancel time and the fills matched after their order's signed expiry
// (12-17: normally none), the furthest past first, each with what finds it in the exports: its window, level, times
function overdueList(p) {
  const P = (p && p.placed_list) || [], E = (p && p.expired_list) || [];
  if (!P.length && !E.length) return "";
  const at = (v) => v < 0 ? `开场后 ${esc(-v)} 秒` : `开场前 ${esc(v)} 秒`;
  const where = (r) => `<td>${r.slug ? marketLink(r.slug, r.window) : esc(r.window)}</td><td>第 ${esc(r.level)} 档${r.attempt > 1 ? `（第 ${esc(r.attempt)} 次报价）` : ""}</td>`;
  const more = (n) => n ? `<p class="muted small">还有 ${esc(n)} 条没列出：导出 Excel 的「撤单准时」表里有全部</p>` : "";
  const placed = P.length ? `<p class="small warn">⚠️ 过了撤单时间才挂上 ${esc(p.placed_late)} 张（一条报价是涨跌两张单）</p><div class="scroll"><table>` +
    "<thead><tr><th>场次</th><th>档</th><th>挂上</th><th>设定撤单</th><th>张数</th></tr></thead><tbody>" +
    P.map((r) => `<tr>${where(r)}<td class="warn">${at(r.placed)}</td><td>${at(r.due)}</td><td>${esc(r.sides)}</td></tr>`).join("") +
    `</tbody></table></div>${more(p.placed_more)}` : "";
  const expired = E.length ? `<p class="small warn">⚠️ 签名到期后还成交 ${esc(p.expired_fills)} 笔（交易所成交记录里的时刻；订单在签名的到期时间前 60 秒失效）</p><div class="scroll"><table>` +
    "<thead><tr><th>场次</th><th>档</th><th>方向</th><th>签名到期</th><th>成交</th><th>份数</th></tr></thead><tbody>" +
    E.map((r) => `<tr>${where(r)}<td>${esc(r.side)}</td><td>${at(r.signed)}</td><td class="warn">${at(r.fill)}</td><td>${shares(r.shares)}</td></tr>`).join("") +
    `</tbody></table></div>${more(p.expired_more)}` : "";
  const what = [P.length ? `过了撤单时间才挂上的 ${esc(p.placed_late)} 张` : "", E.length ? `签名到期后还成交的 ${esc(p.expired_fills)} 笔` : ""].filter(Boolean).join("、");
  return `<details class="how"><summary class="warn">⚠️ ${what}：是哪几条</summary>${placed}${expired}</details>`;
}
// every window whose cancel was confirmed more than 5 s after its time, the latest first (12-17: the three latest were
// named, no more); the export's 撤单准时 sheet has every window cancelled at its time
function lateList(p) {
  const L = (p && p.late_list) || [];
  if (!L.length) return "";
  const on = (w) => w.transit_fills == null ? '<span class="muted">成交时刻不精确</span>'
    : w.transit_fills ? `${w.transit_fills} 笔 ${shares(w.transit_shares)} 份 ${signed(w.transit_pnl)}` : "—";
  return `<details class="how"><summary>晚了 5 秒以上的 ${p.late5} 场（最晚的在上面）</summary><div class="scroll"><table>` +
    "<thead><tr><th>场次</th><th>设定撤单</th><th>确认撤掉</th><th>晚了</th><th>过了撤单时间还成交</th></tr></thead><tbody>" +
    L.map((w) => `<tr><td>${w.slug ? marketLink(w.slug, w.window) : esc(w.window)}</td><td>开场前 ${esc(w.due)} 秒</td><td>开场前 ${esc(w.done)} 秒</td>` +
      `<td class="warn">${w.late.toFixed(1)} 秒</td><td>${on(w)}</td></tr>`).join("") + "</tbody></table></div>" +
    (p.late_more ? `<p class="muted small">还有 ${p.late_more} 场没列出：导出 Excel 的「撤单准时」表里有全部</p>` : "") + "</details>";
}
// the cancel time is changed from the page only on the whole sample of what it would change: one market chosen (its
// own), none (the global one); never from the weekend's or the weekdays' alone, nor for several markets at once
const replayPart = (d) => state.jDay !== "all" || d.apply_to == null;
// why not, and what to do, in the words of the filter rows: the weekend's or the weekdays' alone; several markets
// chosen; or none chosen while a market has a cancel time of its own, which the global one does not reach (that
// reader, already on 全部, was told 这是筛出来的一部分场次…回到「全部」再看)
function replayWhy(d) {
  if (state.jDay !== "all") return [state.jDay === "weekend" ? "只看了周末" : "只看了工作日", "先把「时段」改回「全部」"];
  if ((d.coins || []).length > 1) return ["选了几个市场", "在「币种」只选一个市场"];
  return ["有市场单独设了撤单时间，全局的改不到它", "在「币种」只选一个市场"];
}
function renderReplay(C) {
  const d = state.journal || {}, target = d.apply_to;
  const part = replayPart(d), why = replayWhy(d);
  const rec = part || C.split ? null : C.recommend;   // markets that want different times are changed one by one
  const whose = target ? `${d.apply_name} 的` : "";
  // markets that want different times: the whole's answer here, each market's in 按市场 (撤单建议) and its numbers under
  // 各市场回放的数字 (12-17 review: 59 markets' sentences ran three phone screens; Telegram and the files keep them)
  const tail = C.split && C.market_advice ? "。各市场分开看不一样：" + C.market_advice : "";
  const advice = tail && (C.advice || "").endsWith(tail) ? C.advice.slice(0, -tail.length) + "。" : C.advice;
  $("cAdvice").innerHTML = "<b>结论：" + esc(advice || "—") + "</b>" +
    (rec ? ` <button class="small" id="cApply">${esc(whose)}改成开场前 ${esc(secsLabel(rec))}撤单</button>` : "") +
    (C.split ? '<br><span class="muted">各市场最好的撤单时间不一样（见「按市场」表的撤单建议，数字在下面「各市场回放的数字」），不在这里一起改：点市场名只看一个市场，再按它的按钮</span>' :
      part && C.recommend ? `<br><span class="muted">${why[0]}，不在这里改撤单时间：${why[1]}再看</span>` : "") +
    ((C.losses || []).length ? `<br>亏在哪：${esc(C.losses.map((t) => `${t.bucket} ${t.pnl >= 0 ? "+" : ""}${t.pnl.toFixed(2)}（赢 ${(t.win_rate * 100).toFixed(0)}%，保本 ${(t.breakeven * 100).toFixed(0)}%）`).join("；"))}` : "") +
    (C.after_start || C.after_cancel ? `<br><span class="warn">⚠️ ${C.after_start} 笔开场后成交、${C.after_cancel} 笔撤单确认后成交：撤单或到期没及时生效</span>` : "") +
    punctualLine(C.punctual);
  if (rec) $("cApply").onclick = () => act("set_cancel", `把${whose}撤单改成开场前 ${secsLabel(rec)}？距开场不足的时间和新挂订单的到期时间会一起调整（和 Telegram 复盘的按钮一样），已经挂着的单不重挂（保住排队位置），立即生效。`, {seconds: rec, market: target}).then((ok) => { if (ok) loadJournal({}, true); });
  const conf = C.confidence || {level: "低", notes: []};
  $("cConf").innerHTML = `可信度：<b class="${conf.level === "高" ? "good" : conf.level === "中" ? "" : "warn"}">${esc(conf.level)}</b>　<span class="muted">${esc(conf.notes.join("；"))}</span>`;
  const lateHtml = lateList(C.punctual), lateBox = $("cLate"), lateOpen = !!lateBox.querySelector("details[open]");
  lateBox.innerHTML = lateHtml; lateBox.hidden = !lateHtml;
  if (lateOpen && lateBox.querySelector("details")) lateBox.querySelector("details").open = true;   // kept open over a refresh
  const oddHtml = overdueList(C.punctual), oddBox = $("cOdd"), oddOpen = !!oddBox.querySelector("details[open]");
  oddBox.innerHTML = oddHtml; oddBox.hidden = !oddHtml;
  if (oddOpen && oddBox.querySelector("details")) oddBox.querySelector("details").open = true;
  const A = C.actual, base = C.baseline;
  const span = (g) => (g.from === g.to ? g.from + " 秒" : `${g.from}～${g.to} 秒`) + (g.current ? "（现在）" : "");
  table("cRows", ["开场前几秒撤", "盈亏", base ? "比" + esc(base.name) : "差", "有成交", "双边", "成交份数", "可比场次"],
    (A ? [`<tr data-keep="start"><td><b>实际发生的</b><br><span class="muted small">当时的撤单</span></td><td>${signed(A.pnl)}</td><td>${base ? plus(A.pnl - base.pnl) : ""}</td><td>${A.filled}</td><td>${A.both}</td><td>${shares(A.shares)}</td><td>${A.windows}</td></tr>`] : [])
      .concat((C.groups || []).map((g) => `<tr${g.current ? ' class="cur"' : ""}><td>${span(g)}${g.best ? " ★" : ""}</td><td>${signed(g.pnl)}</td>` +
        `<td>${g.current ? '<span class="muted">基准</span>' : plus(g.delta)}</td><td>${g.filled}</td><td>${g.both}</td><td>${shares(g.shares)}</td><td>${C.windows}</td></tr>`)), "还没有结束的场次");
  const M = C.by_market || [], keys = marketKeys();
  $("cByMarket").hidden = !M.length;
  // the advice next to the market's name: on a phone the columns past the first two are a swipe away
  table("cMarkets", ["市场", "建议", "现在的撤单（回放）", "实际（当时的撤单）", "最好的", "那样的盈亏", "比现在", "有成交（那样 / 实际）"], M.map((m) =>
    `<tr><td>${marketButton(m.market, keys)}</td><td class="${REPLAY_CLASS[m.state] || "muted"}">${esc(m.verdict)}</td>` +
    `<td>${m.current != null ? m.current + " 秒" + (m.current_pnl != null ? " " + signed(m.current_pnl) : '<span class="muted small">（算不出）</span>') : "—"}</td>` +
    `<td>${signed(m.actual)}</td><td>${m.best != null ? m.best + " 秒" : "—"}</td><td>${m.best_pnl != null ? signed(m.best_pnl) : "—"}</td>` +
    `<td>${plus(m.gain)}${m.current_pnl == null ? '<span class="muted small">（比实际）</span>' : ""}</td><td>${m.best_filled != null ? m.best_filled : "—"} / ${m.filled}</td></tr>`), "");
  how("cNote", C.groups && C.groups.length ? `同一批 ${C.windows} 场按「如果开场前 X 秒撤单」重算（X 秒之后的成交当作没发生），结果相同的相邻秒数合成一行，★ 是${C.limit && C.state !== "blocked" ? "现在的设置允许的里" : ""}最好的一行${C.state === "blocked" ? "（现在的设置改不了，见上面）" : ""}；` +
    `「比…」一列是和${base ? base.name : "实际"}在这批场次上的差。比开场前 ${C.base} 秒更晚撤算不出来：那时单子已经撤了。` +
    (C.current != null && C.base != null && C.current < C.base ? `现在设的 ${C.current} 秒比这些场次当时撤得晚，算不出来，所以和实际比。` : "") : "");
  table("cTimes", ["成交时距开场", "份数", "成本", "盈亏", "那一边赢的比例", "保本线"], (C.by_fill_time || []).map((x) =>
    `<tr><td>${esc(x.bucket)}</td><td>${shares(x.shares)}</td><td>${money(x.cost)}</td><td>${signed(x.pnl)}</td><td class="${x.win_rate >= x.breakeven ? "good" : "bad"}">${(x.win_rate * 100).toFixed(0)}%</td><td>${(x.breakeven * 100).toFixed(0)}%</td></tr>`), "还没有成交");
}
// settled: the windows settled, won and lost
const settledOf = (x) => x.wins + x.losses + x.evens;
const settledText = (x) => settledOf(x) ? `${settledOf(x)}（赢 ${x.wins} 输 ${x.losses}${x.evens ? " 平 " + x.evens : ""}）` : "—";
const sigma = (z) => z == null ? "—" : `<span class="${z <= -2 ? "bad" : z >= 2 ? "good" : ""}">${z >= 0 ? "+" : "-"}${Math.abs(z).toFixed(1)}σ</span>`;
// the cancel-time replay's word on a market, coloured by its case (journal's Replay: thin, approx, losing, blocked,
// change, keep; the whole's also none: no time beat what happened)
const REPLAY_CLASS = {change: "warn", losing: "bad", keep: "good", none: "good"};
const REPLAY_WORDS = {thin: "成交还少，先不看", approx: "成交时刻多是推算的，先不改", losing: "什么时候撤都不赚", blocked: "现在的设置改不了", keep: "不用改", none: "不用改"};
function adviceCell(m) {   // a change with what it gains
  if (!m || !m.verdict) return '<td class="muted">—</td>';
  return `<td class="${REPLAY_CLASS[m.state] || "muted"}">${esc(m.verdict)}${m.state === "change" && m.gain != null ? "（" + usd(m.gain) + "）" : ""}</td>`;
}
// the whole replay's case in the words a market's own would say (one market reviewed: the whole is its own)
function replayWord(C) {
  if (!C || !C.windows) return null;
  return {state: C.state, gain: C.gain, verdict: C.state === "change" && C.recommend != null ? `改成开场前 ${secsLabel(C.recommend)}` : REPLAY_WORDS[C.state] || ""};
}
// 按市场 (结果): each market's settled result, what it bought (成交额, 成交份数: settled or not; 12-17 "这边能看见各个
// 市场的交易量"), its model EV and z, and what the cancel-time replay says for it, one row a market (12-17 review: 按币种,
// the model's table and the replay's rows were the same markets three times, screens apart). The parts joined by the
// market's name (each gives it as markets.name_of does); a part without it: —.
function renderByMarket() {
  const d = state.journal, M = d.model || {}, C = d.cancel || {}, keys = marketKeys();
  const coin = {}, model = {}, replay = {};
  for (const x of d.by_coin) coin[x.coin] = x;
  for (const r of M.by_coin || []) model[r.name] = r;
  for (const m of C.by_market || []) replay[m.market] = m;
  const names = d.by_coin.map((x) => x.coin);
  for (const n of Object.keys(model).concat(Object.keys(replay))) if (!names.includes(n)) names.push(n);
  const whole = replayWord(C), one = names.length === 1;
  const cells = (x, m) => `<td>${x ? signed(x.pnl) : "—"}</td><td>${x ? settledText(x) : "—"}</td><td>${x ? x.filled : "—"}</td><td>${x ? pct(x.fill_rate) : "—"}</td>` +
    `<td>${x ? money(x.volume) : "—"}</td><td>${x ? shares(x.shares) : "—"}</td>` +
    `<td>${x && x.avg_pnl != null ? signed(x.avg_pnl) : "—"}</td><td>${x ? pct(x.roi) : "—"}</td><td>${m && m.windows ? signed(m.ev) : "—"}</td><td>${m && m.windows ? sigma(m.z) : "—"}</td>`;
  const rows = names.map((n) => `<tr><td>${marketButton(n, keys)}</td>${cells(coin[n], model[n])}${adviceCell(replay[n] || (one ? whole : null))}</tr>`);
  // the total: the windows in the filter, the model's total, the whole replay's word (not one for every market when
  // the markets want different times)
  if (names.length > 1) rows.push(`<tr class="cur" data-keep="end"><td>合计</td>${cells(d.totals.range, M.total)}${C.split ? '<td class="muted">各市场不一样</td>' : adviceCell(whole)}</tr>`);
  table("jCoin", ["市场", "已结算盈亏", "已结算（赢/输）", "成交场次", "成交率", "成交额", "成交份数", "单场均", "收益率", "模型 EV", "z 值", "撤单建议"], rows);
  $("jCoinHint").hidden = !rows.some((r) => r.includes("data-mkey"));
  how("jCoinNote", "已结算盈亏、赢输、单场均、收益率只算已经结算的场次，成交率只算已经开场的场次。成交额（买入花的钱）、成交份数（买到的份数）" +
    "算全部成交，结算了的和还没结算的都算；点表头可以按它们排序。模型 EV：每一边按 50% 胜率算的预期盈亏；" +
    "z 值 =（实际 − 模型）÷ 运气的标准差，低于 −2 说明这个市场买到的一边赢得明显比五五开少（被知道方向的人吃单）。" +
    "撤单建议：撤单时间回放对这个市场的结论" + ((C.by_market || []).length ? "（每个市场按它自己的场次各算一遍，数字在「调参」的「各市场回放的数字」）" : "") + "。" +
    "点市场名只看那个市场（整页一起筛选，在「币种」点「全部」回来）。待结算、报价场次、双边、双边率在「每日汇总」和导出的文件里。");
}
// the four cards over the filter (today, yesterday, 7 days, all): every record, whatever is chosen under them (the line
// under them says so); a click on one makes its time the filter. One row on a desktop; on a phone two by two, the P&L
// and two figures each.
const TRIO = [["today", "今天", "today"], ["yesterday", "昨天", "yesterday"], ["7d", "近 7 天", "7d"], ["all", "累计", "all"]];
function renderTrio(T) {
  const F = jFilter();
  $("jTotals").innerHTML = TRIO.map(([k, name, range]) => {
    const x = T && T[k], on = F.range === range;
    const wide = x ? `成交 ${x.filled} 场 / 报价 ${x.quoted}（${pct(x.fill_rate)}）` + (x.upcoming ? `，还没开场 ${x.upcoming}` : "") + `；双边率 ${pct(x.both_rate)}；赢 ${x.wins} 输 ${x.losses}` + (x.evens ? ` 平 ${x.evens}` : "") + (x.open ? `，待结算 ${x.open}` : "") + `；成交额 ${money(x.volume)}，收益率 ${pct(x.roi)}` : "";
    const narrow = x ? `成交 ${x.filled} 场<br>收益率 ${pct(x.roi)}` : "";
    return `<button type="button" class="card${on ? " on" : ""}" data-trio="${range}" aria-pressed="${on}" title="点一下只看${name === "累计" ? "全部" : name}"><div class="k">${name}</div><div class="v">${x ? signed(x.pnl) : "—"}</div>` +
      `<div class="s"><span class="wide">${wide}</span><span class="narrow">${narrow}</span></div></button>`;
  }).join("");
  for (const el of document.querySelectorAll("[data-trio]")) el.onclick = () => { $("jCustom").dataset.open = ""; loadJournal({range: el.dataset.trio}); };
}
function renderJournal() {
  const d = state.journal, T = d.totals, R = T.range;
  const U = d.unverified || {};   // fills that could not be verified: said above everything (audit 11-28)
  $("jUnverified").hidden = !U.count;
  $("jUnverified").textContent = U.count ? `⚠️ 有 ${U.count} 场的成交没能核实，按已知的记（可能少记或多记）：` +
    (U.latest || []).slice(0, 5).map((x) => `${x.coin} ${x.when} 第${x.level}档${x.sides}方（记的 ${x.filled}）`).join("；") +
    (U.count > 5 ? "…" : "") + "。请到 Polymarket 的成交记录核对；结算时能读到成交记录的会自动核实。" : "";
  const info = d.span || {range: "all", label: "全部"};
  renderFilters(info);
  renderTrio(T);
  // the markets chosen: three by name at most, else the first three and how many (a quick chip chooses twenty and
  // more: said as an export's name says them, export.markets_tag)
  const names = d.coins || [], picked = names.length > 3 ? names.slice(0, 3).join("、") + ` 等 ${names.length} 个市场` : names.join("、");
  const scope = info.label + (names.length ? " · " + picked : "") +
    (d.day_type === "weekend" ? " · 仅周末" : d.day_type === "weekday" ? " · 仅工作日" : "");
  $("jRange").innerHTML = card(`已结算盈亏（${scope}）`, signed(R.pnl), `收益率 ${pct(R.roi)}；单场均 ${R.avg_pnl == null ? "—" : signed(R.avg_pnl)}`) +
    card("已结算成本", money(R.cost), `回款 ${money(R.payout)}`) +
    card("成交场次", String(R.filled), `报价 ${R.quoted} 场，成交率 ${pct(R.fill_rate)}` + (R.upcoming ? `；还没开场 ${R.upcoming} 场（不算成交率）` : "")) +
    card("待结算场次", String(R.open), `双边 ${R.both} 场，双边率 ${pct(R.both_rate)}`) +
    card("成交量", `${shares(R.shares)} 份`, `成交额 ${money(R.volume)}`);
  renderChart();
  renderModel();
  renderWeekend();
  renderReplay(d.cancel || {});
  renderPrice();
  renderChanges(d.changes, d.labels);
  // waiting: filled and not settled yet, at what their fills cost (settled: settledText)
  const waitingText = (x) => x.open ? `${x.open}（${money(x.open_cost)}）` : "—";
  const row = (label, x) => `<tr><td>${esc(label)}</td><td>${signed(x.pnl)}</td><td>${settledText(x)}</td><td>${money(x.volume)}</td><td>${shares(x.shares)}</td><td>${x.filled}</td><td>${waitingText(x)}</td>` +
    `<td>${x.quoted ?? ""}${x.upcoming ? `<span class="muted">+${x.upcoming}</span>` : ""}</td><td>${pct(x.fill_rate)}</td><td>${x.both}</td><td>${pct(x.both_rate)}</td><td>${x.avg_pnl == null ? "—" : signed(x.avg_pnl)}</td><td>${pct(x.roi)}</td></tr>`;
  const head = ["盈亏", "已结算（赢/输）", "成交额", "成交份数", "成交场次", "待结算（成本）", "报价场次", "成交率", "双边", "双边率", "单场均", "收益率"];
  const days = d.by_day.slice(0, 120);
  // the newest day with a window that has started: with windows quoted a day ahead, the first row is tomorrow's, all
  // zeros, and the line read 12-16：盈亏 +$0.00 while today's result sat in the second row
  const latest = d.by_day.find((x) => x.quoted) || d.by_day[0];
  $("jDayHead").innerHTML = latest ? `<b>${esc(shortDay(latest.day, latest.weekday, latest.cut))}</b>：盈亏 <b>${signed(latest.pnl)}</b> · 已结算 ${settledText(latest)} · 成交额 ${money(latest.volume)}` +
    (latest.open ? ` · 待结算 ${waitingText(latest)}` : "") : "还没有记录";
  table("jDay", ["日期"].concat(head), days.map((x) => row(shortDay(x.day, x.weekday, x.cut), x)));
  how("jDayNote", "成交额 = 买到的份数 × 买价（还没结算的也算）；盈亏、收益率、单场均盈亏只算已经结算的场次；成交率只算已经开场的场次（报价场次后面的 +N 是还没开场的）。" +
    (d.by_day.length > days.length ? `页面列最近 ${days.length} 天，共 ${d.by_day.length} 天，全部在「导出」的每日汇总 CSV。` : ""));
  renderByMarket();
  table("jHour", ["开场"].concat(head), d.by_hour.map((x) => row(String(x.hour).padStart(2, "0") + ":00", x)));
  $("jHourNote").textContent = d.day_type === "weekend" ? "周末包括周一 00–08 点，所以每个周末 00–07 点有 3 天、08–23 点只有 2 天：比较哪个钟点好坏看「单场均」和「收益率」，别看总盈亏。" : "";
  $("jHourNote").hidden = !$("jHourNote").textContent;
  $("jTakeVerdict").textContent = d.take_verdict || "";
  table("jTake", ["一边被吃了", "场次", "份数", "成本", "盈亏", "每份", "赢的比例 / 保本"], (d.by_take || []).filter((x) => x.shares).map((x) =>
    `<tr><td>${esc(x.name)}${x.thin ? ' <span class="muted small">样本少</span>' : ""}</td><td>${x.windows}</td><td>${shares(x.shares)}</td><td>${money(x.cost)}</td><td>${signed(x.pnl)}</td>` +
    `<td><span class="${x.per_share >= 0 ? "good" : "bad"}">${x.per_share >= 0 ? "+" : ""}${x.per_share.toFixed(1)}¢</span></td>` +
    `<td><span class="${x.win_rate >= x.breakeven ? "good" : "bad"}">${x.win_rate}%</span> / ${x.breakeven}%</td></tr>`), "还没有已结算的单边成交");
  table("jSide", ["", "份数", "成本", "回款", "盈亏", "赢的比例 / 保本"], d.by_side.map((x) =>
    `<tr><td>${twoLine(x.name)}</td><td>${shares(x.shares)}</td><td>${money(x.cost)}</td><td>${x.payout == null ? "—" : money(x.payout)}</td><td>${x.pnl == null ? "—" : signed(x.pnl)}</td>` +
    `<td>${x.win_rate == null ? (x.breakeven == null ? "" : "— / " + x.breakeven + "%") : `<span class="${x.win_rate >= x.breakeven ? "good" : "bad"}">${x.win_rate}%</span> / ${x.breakeven}%`}</td></tr>`));
  // the late row's why under its name (开放 60 秒后 / 补挂、接管、重启后): on one line the first column was 235 px of a 375 px phone
  table("jSpeed", ["开放后几秒挂上", "报价", "成交率", "双边率", "已结算盈亏"], d.by_speed.map((x) =>
    `<tr><td>${twoLine(x.bucket)}</td><td>${x.quotes}</td><td>${pct(x.fill_rate)}</td><td>${pct(x.both_rate)}</td><td>${signed(x.pnl)}</td></tr>`), "没有第一档的报价");
  $("jPushBox").hidden = !(d.by_push || []).length;   // the quotes whose market's announcement was heard (from 12-16)
  table("jPush", ["比广播晚几秒挂上", "报价", "成交率", "双边率", "已结算盈亏"], (d.by_push || []).map((x) =>
    `<tr><td>${esc(x.bucket)}</td><td>${x.quotes}</td><td>${pct(x.fill_rate)}</td><td>${pct(x.both_rate)}</td><td>${signed(x.pnl)}</td></tr>`));
  renderMarkets();
  // the market's page on Polymarket from the window's name, once the rows carry its slug (按市场's and 看场次's do)
  table("jDetail", ["场次", "档", "价格", "涨", "跌", "成本", "结果", "盈亏", "挂上时距开场", "撤单确认", "首次成交距开场", "第几次"], d.detail.map((x) =>
    `<tr><td>${x.slug ? marketLink(x.slug, x.coin + " " + x.when) : esc(x.coin + " " + x.when)}</td><td>${x.level}</td><td>${x.price}¢</td><td>${x.up || ""}</td><td>${x.down || ""}</td><td>${money(x.cost)}</td><td>${esc(x.result)}</td><td>${x.pnl == null ? "" : signed(x.pnl)}</td>` +
    `<td>${lead(x.placed_lead_s)}</td><td>${lead(x.cancel_lead_s, true)}</td><td>${lead(x.first_fill_lead_s)}</td><td>${x.attempt}</td></tr>`), "还没有成交");
  $("jMore").textContent = d.detail_more ? `另有 ${d.detail_more} 条在导出的成交明细里` : "";
  // the files are of what the page shows; inside Telegram a page cannot save one, so the bot sends it into the chat
  $("xScope").textContent = `导出的是上面筛选的场次：${scope}。Excel 里是这一页的全部表，第一张「总览」写着每张表看什么。`;
  $("xlsxSend").hidden = !d.telegram;
  $("xlsxSend").className = initData ? "" : "secondary"; $("xlsxAll").className = initData && d.telegram ? "secondary" : "";
  $("xlsxSend").style.order = initData ? "-1" : "";   // inside Telegram it leads: the first of the two, and the coloured one
  requestAnimationFrame(() => { edges(); spy(); });
}
// what the page shows while there is no review yet: that it is being worked out, or why there is none and a way to
// try again (a review that failed left the page empty without a word)
function jWaiting(text, failed) {
  $("jWait").hidden = false; $("jBody").hidden = true; $("jNav").hidden = true;   // nothing to jump to yet
  $("jWaitText").textContent = text; $("jSpin").hidden = !!failed; $("jRetry").hidden = !failed;
}
$("jRetry").onclick = () => loadJournal({}, true);
let jLoading = null, jSeq = 0;
async function loadJournal(next, force) {
  // a new filter is kept (and remembered) only once the server took it; one it refuses leaves the last good one.
  // While a review is worked out (seconds on a long ledger) the page keeps the last one, dimmed, a bar running under
  // the chips; the first time there is none to keep, and the page says it is being worked out. The minute's refresh
  // of the review that is shown is quiet: nothing dims under the reader, and a miss is tried again without a word
  // (the top of the page says when the server is not answering).
  const want = jWant(next);
  clearTimeout(state.jCoinTimer); state.jCoinWait = null;   // the markets tapped and waiting (tapCoins) go with this ask
  const query = jQuery(want);
  if (jLoading === query && !force) return;
  const seq = ++jSeq;   // the newest ask wins, even one for the same filter (a refresh after a change)
  const quiet = !next && !force && !!state.journal && query === state.jShown;
  if (query !== state.jShown) { priceSeq++; $("jPriceDetail").innerHTML = ""; }   // a price's fills were of the last filter
  jLoading = query; state.jPending = want;
  if (!quiet) {
    renderFilters(state.journal && state.journal.span); renderTrio(state.journal && state.journal.totals); renderMSort();
    $("jBody").classList.add("busy"); $("jProg").hidden = false;
  }
  if (!state.journal) jWaiting("正在计算复盘…记录多的时候要几秒", false);
  let failed = "";
  try {
    const r = await api("/api/journal?" + query, {timeout: 60000});
    if (seq !== jSeq) return;  // a newer ask went out meanwhile
    if (r.status === 400) {
      toast((r.data && r.data.error) || "时间不对", true);
      state.jPending = null;
      if (want.range !== "all" && (!next || !state.journal)) loadJournal({range: "all"});  // a remembered filter gone bad: everything
      else if (!state.journal) failed = "复盘没算出来：" + ((r.data && r.data.error) || "筛选不对");
      return;
    }
    if (r.status !== 200 || !r.data || typeof r.data !== "object") { failed = `复盘没算出来（HTTP ${r.status}）`; return; }
    state.jAt = Date.now(); state.jShown = query;
    state.jRange = want.range; store.set("jRange", want.range);
    if (want.range === "custom") { state.jFrom = want.from; state.jTo = want.to; store.set("jFrom", want.from); store.set("jTo", want.to); }
    if (want.range === "since") { state.jSince = want.from; store.set("jSince", want.from); }
    state.jCoins = want.coins; store.set("jCoins", want.coins.join(","));
    state.jDay = want.day; store.set("jDay", want.day);
    state.mSort = want.sort; store.set("mSort", want.sort);
    state.jPending = null;
    // a market remembered that the server does not know (renamed, of another ledger) was left out there, and every
    // market shown under its lit chip (12-17 audit): once the markets are known it goes, and the rest are asked again
    const known = new Set((r.data.markets || []).map((m) => m.key)), mine = want.coins.filter((c) => known.has(c));
    if (known.size && mine.length < want.coins.length) { state.jCoins = mine; store.set("jCoins", mine.join(",")); return loadJournal({coins: mine}); }
    const text = JSON.stringify(r.data);
    if (text === state.jText && !force) return;   // nothing changed: the tables (and where they are scrolled) stay
    state.jText = text; state.journal = r.data;
    const kept = {};
    for (const s of document.querySelectorAll("#tab-journal .scroll")) { const t = s.querySelector("table"); if (t && t.id) kept[t.id] = [s.scrollLeft, s.scrollTop]; }
    $("jWait").hidden = true; $("jBody").hidden = false; $("jNav").hidden = false;   // in the page before it is drawn: the charts take their width from it
    renderJournal();
    for (const s of document.querySelectorAll("#tab-journal .scroll")) { const t = s.querySelector("table"); if (t && kept[t.id]) [s.scrollLeft, s.scrollTop] = kept[t.id]; }
    // a price open under 按挂价: its fills read again with the review (they stayed as when it was opened: 12-17 audit)
    const price = $("jPriceDetail").querySelector("[data-open]");
    if (price) { if (price.dataset.mkt === (state.pMkt || "")) openPrice(price.dataset.open, true); else $("jPriceDetail").innerHTML = ""; }
  } catch (e) {
    if (String(e.message) === "sign in") return;
    if (seq === jSeq) failed = e && e.name === "AbortError" ? "算了 60 秒还没出来（记录很多）：先选短一点的时间，或者重试" : "连不上服务器，复盘没读到";
  } finally {
    if (seq === jSeq) {
      jLoading = null; state.jPending = null; $("jBody").classList.remove("busy"); $("jProg").hidden = true;
      if (failed && !state.journal) jWaiting(failed, true);
      else if (failed && !quiet) toast(failed + "，页面上还是上一次的结果", true);
      const d = state.journal;   // the chips back on the filter that is shown (a refused one, a failed one)
      if (!quiet) { renderFilters(d && d.span); renderTrio(d && d.totals); renderMSort(); }
    }
  }
}
function saveFile(blob, name) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a"); a.href = url; a.download = name;
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}
const scopeTag = () => ((state.journal && state.journal.span && state.journal.span.label) || "全部").replace(/[\s:～]/g, "");
// what came of an export stays under the buttons (a toast would cover them, and is gone in seconds); a failure is
// also said the loud way
function xNote(text, bad) { const p = $("xNote"); p.hidden = !text; p.textContent = text; p.className = "small " + (bad ? "bad" : "muted"); if (bad) toast(text, true); }
// one export per button at a time, and the button says it is working: a workbook of a long ledger takes seconds,
// nothing showed meanwhile, and a second tap made a second file
async function exporting(b, work) {
  if (b.disabled) return;
  const label = b.textContent; b.disabled = true; b.textContent = "正在生成…";
  try { await work(); }
  catch (e) { if (String(e.message) !== "sign in") xNote(e && e.name === "AbortError" ? "等了 60 秒还没生成出来：选短一点的时间再导" : "连不上服务器，没导出来", true); }
  finally { b.disabled = false; b.textContent = label; }
}
const refused = (r) => (r.data && typeof r.data === "object" && !(r.data instanceof Blob) && r.data.error) || `没导出来（HTTP ${r.status}）`;
function download(kind, b) {
  return exporting(b, async () => {
    const r = await api("/api/journal.csv?kind=" + kind + "&" + shownQuery(), {timeout: 60000});
    if (r.status !== 200 || typeof r.data !== "string") return xNote(refused(r), true);
    const name = r.name || `${kind}-${scopeTag()}.csv`;   // the server's name for it
    // the BOM Excel needs to read UTF-8 (Chinese): r.text() takes it off (audit 96203d7: the saved file had none)
    saveFile(new Blob([r.data.charCodeAt(0) === 0xFEFF ? "" : "\ufeff", r.data], {type: "text/csv;charset=utf-8"}), name);
    xNote("已导出：" + name + (initData ? "。Telegram 里可能存不下来：发 /export csv 让机器人把文件发给你" : ""));
  });
}
for (const [id, kind] of [["csvMarkets", "markets"], ["csvDaily", "daily"], ["csvDetail", "detail"], ["csvQuotes", "quotes"], ["csvCancel", "cancel"], ["csvPunctual", "punctual"]]) $(id).onclick = () => download(kind, $(id));
$("xlsxAll").onclick = () => exporting($("xlsxAll"), async () => {
  const r = await api("/api/journal.xlsx?" + shownQuery(), {timeout: 60000});
  if (r.status !== 200 || !(r.data instanceof Blob)) return xNote(refused(r), true);
  const name = r.name || `复盘_${scopeTag()}.xlsx`;
  saveFile(r.data, name);
  xNote("已导出：" + name + (!initData ? "" : state.journal && state.journal.telegram ? "。Telegram 里可能存不下来：点旁边的「发到 Telegram」" : "。Telegram 里可能存不下来：在机器人里点 📤 导出"));
});
// the same file, sent by the bot into the Telegram chat: the way to get it where a page cannot save a file
$("xlsxSend").onclick = () => exporting($("xlsxSend"), async () => {
  let r;
  try { r = await api("/api/action", {method: "POST", timeout: 90000, body: JSON.stringify({action: "send_export", query: Object.fromEntries(new URLSearchParams(shownQuery()))})}); }
  catch (e) { if (String(e.message) === "sign in") throw e; return xNote("没收到结果（超时或断网）：看看 Telegram 里收到没有，没有再点一次", true); }
  const a = said(r, "已交给机器人，几秒后在 Telegram 聊天里收到"); xNote(a.text, !a.ok);
});

// ---- 操作
const busy = new Set();   // actions in flight: each kind once at a time (the emergency stop is a kind of its own)
async function act(action, question, extra) {
  const key = action + JSON.stringify(extra || {});
  if (busy.has(key)) { toast("上一次还在处理，等它回来"); return false; }
  if (!(await ask(question))) return false;
  busy.add(key);
  try {
    const r = await api("/api/action", {method: "POST", timeout: 90000, body: JSON.stringify(Object.assign({action}, extra || {}))});
    const a = said(r, "完成"); toast(a.text, !a.ok); return a.ok;
  } catch (e) { if (String(e.message) !== "sign in") toast(LOST, true); return false; }
  finally { busy.delete(key); tick(false); }
}
$("pauseBtn").onclick = () => act("pause", "暂停新挂，并撤掉本程序的全部挂单？");
// the pause shown when it was clicked: one made while the question was open (a 🛑, the guard's) is not lifted by it
$("resumeBtn").onclick = () => act("resume", "恢复挂单？", {mark: (state.report && state.report.pause_mark) || ""});
$("emergencyBtn").onclick = () => act("emergency", "紧急停止：暂停，并马上撤掉本程序的全部挂单（PREOPEN_KEY_EXCLUSIVE=on 时一次撤光这个 API Key 的全部挂单）？");
$("rebindBtn").onclick = () => act("rebind", "确定把账本改绑到当前账户吗？旧账户的记录不再接管（它们的挂单请先到 Polymarket 撤掉，否则到期才失效），程序会重启。");
window.addEventListener("hashchange", () => go((location.hash || "").slice(1)));
if (inTelegram) loadTelegram(6000).then(() => { bootTelegram(); go(state.tab); });
else go(state.tab);
</script>
</body>
</html>
"""

PAGE_VERSION = hashlib.sha256(PAGE.encode()).hexdigest()[:12]
PAGE_HTML = PAGE.replace("__PAGE_VERSION__", PAGE_VERSION).encode()


def script_policy(html: bytes) -> str:
    """The scripts the page may run: its own inline one (by its hash: none other) and Telegram's, which it loads inside
    Telegram alone; no plugin, no <base> for its links. 12-17 audit 8d4d4fb: it said who may frame it, nothing more, and
    the page writes what the server sends into itself as HTML: an escape missed anywhere ran as script."""
    start = html.index(b"<script>") + len(b"<script>")
    digest = base64.b64encode(hashlib.sha256(html[start:html.index(b"</script>", start)]).digest()).decode()
    return f"script-src 'sha256-{digest}' https://telegram.org https://*.telegram.org; object-src 'none'; base-uri 'none'"


PAGE_POLICY = script_policy(PAGE_HTML)   # sent beside FRAME_ANCESTORS: both are kept

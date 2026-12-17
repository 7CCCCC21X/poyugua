"""The web console's back end: the settings saved on the page (控制台在线改参数), the operator's actions, the order list
and the review — what preopen/web.py serves.

A saved setting beats the environment variable of the same name, takes effect at once (Engine.apply_settings: a resting
quote that no longer fits is withdrawn and quoted again, one that fits keeps its queue place) and is kept in
<PREOPEN_DB stem>.control.json, so a restart runs on it too. LIVE is the one that needs a restart: switching it saves the
value and starts the process again (leaving live trading, every order the bot signed is cancelled first; with
PREOPEN_KEY_EXCLUSIVE=on every open order of the API key).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import math
import logging
import time
from decimal import Decimal as D
from pathlib import Path
from typing import Any, Callable

from . import config, export, journal
from . import markets as mk
from .config import ConfigError
from .engine import STARTING
from .telegram import FILE_MAX

LOG = logging.getLogger(__name__)
REVIEW_CACHE_S = 60       # one review (one filter) is worked out at most this often: the page refreshes it every minute
ORDERS_CACHE_S = 15       # the order list's 全部 / 有成交 / 已撤无成交 (the whole ledger), one tab and coin: worked out at
                          # most this often. The page asks every 10 s and gives up at 15: two pages share one answer, and
                          # a page that gave up finds it on its next ask (Console.orders)
CHANGES_CACHE_S = 120     # the settings changes' before-and-after (the same for every time filter): worked out this often
CARDS_CACHE_S = 600       # the cards' days before today: worked out again after this, a new day or a grown archive
MARKETS_CACHE_S = 600     # the markets with records (for the filters): asked of the ledger this often
SEND_GAP_S = 5.0          # between two files the page has the bot send: a tap each, never a stream of megabytes waiting
                          # in this process for Telegram to take them
SWITCH_WHY = "切换到模拟盘中"   # the pause a switch to paper trading puts on record while it withdraws



def settings_diff(old: config.Settings, new: config.Settings) -> list[str]:
    """What a change changed, "NAME before → after": the global values, then a market's own (PREOPEN_MARKET_SETTINGS:
    the values it sets or did set, by the market's name; a change of one market's value once read "数值没变")."""
    before, after = config.current_values(old), config.current_values(new)
    diff = [f"{k} {before[k] or '（空）'} → {after[k] or '（空）'}" for k in after
            if before.get(k) != after.get(k) and k != "PREOPEN_MARKET_SETTINGS"]
    for key in sorted(set(old.market_settings) | set(new.market_settings)):
        mine = set(old.market_settings.get(key, {})) | set(new.market_settings.get(key, {}))
        b, a = config.current_values(old.for_market(key)), config.current_values(new.for_market(key))
        diff += [f"{mk.name_of(key)} {k} {b[k] or '（空）'} → {a[k] or '（空）'}" for k in config.MARKET_KEYS
                 if k in mine and b[k] != a[k]]
    return diff

LIMIT_KEYS = ("PREOPEN_MAX_OPEN_USD", "PREOPEN_MAX_EXPOSURE_USD", "PREOPEN_MAX_DAILY_LOSS_USD")   # the risk limits


def value_label(name: str, value: str) -> str:
    """A value as the page shows it beside its setting (the page's optionLabel): 50 $, 0（不限）."""
    form = config.CONTROL_FORMS.get(name, {})
    if form.get("kind") == "number" and form.get("zero") and D(value or "0") == 0:
        return f"0（{form['zero']}）"
    option = next((o[1] for o in form.get("options") or () if o[0] == value), None)
    if option is not None:
        return option
    return "（空）" if value == "" else value + (f" {form['unit']}" if form.get("unit") else "")


def loosened_text(old: config.Settings, new: config.Settings) -> str:
    """A risk limit loosened (to 0, no limit, or higher; one first set is not) as the question the page asked of it
    (audit f5e3843), "" when none is. Worked out here since 12-17, so that one question says everything a change does."""
    before, after = config.current_values(old), config.current_values(new)
    labels = {k: label for k, label, _ in config.CONTROL_KEYS}
    loose = [f"「{labels[k]}」从 {value_label(k, before[k])} 改成 {value_label(k, after[k])}" for k in LIMIT_KEYS
             if D(before[k]) > 0 and (D(after[k]) == 0 or D(after[k]) > D(before[k]))]
    return f"把{'、'.join(loose)}？风控放宽，保存后立即生效。" if loose else ""


def exclusive_text(old: config.Settings, new: config.Settings) -> str:
    """PREOPEN_KEY_EXCLUSIVE turned on in live trading, as the question the page asks of it ("" when it is not): from
    then on a 🛑 or a switch to paper cancels every open order of the API key, another strategy's on it too, and the
    cancel time sweeps the markets (12-17 audit 8d4d4fb: saved at a tap, unasked). Short: Telegram's dialog cuts at 256."""
    if not (old.live and new.live and new.key_exclusive and not old.key_exclusive):
        return ""
    label = next(lb for k, lb, _ in config.CONTROL_KEYS if k == "PREOPEN_KEY_EXCLUSIVE")
    return (f"把「{label}」改成 on？之后紧急停止、切到模拟盘时会一次撤光这个 API Key 的全部挂单，到撤单时间还按市场整场扫撤："
            "同一个 Key 下别的策略、手动挂的单也会被撤掉。")


def kept_text(old_expiry: int, cancel: int) -> str:
    """What a cancel-time change does to the orders already resting (12-17): not placed again (their queue place kept);
    cancelled at the new time, their own expiry the old one (`old_expiry`, seconds before the start). When that comes
    before the new cancel time (`cancel`), those windows end there."""
    if old_expiry > cancel:
        return (f"已经挂着的单不重挂（保住排队位置），它们还是在开场前 {journal.secs_label(old_expiry)}到期，"
                "比新的撤单时间早，这些场次会在那时提前结束")
    return f"已经挂着的单不重挂（保住排队位置），照新时间撤；万一撤单失败，按原来的开场前 {journal.secs_label(old_expiry)}到期"


def crowd_text(old: config.Settings, new: config.Settings) -> str:
    """Said with a change that leaves the deepest levels' cancels a second or more behind the cancel time (many
    levels in many markets due within a second; config.cancel_crowd), and later than before it (12-08)."""
    crowd, late = config.cancel_crowd(new)
    if late < 1 or late <= config.cancel_crowd(old)[1]:
        return ""
    return (f"；注意：整点各市场同时开场时一秒内要撤 {crowd} 张单，本地撤单限速每秒 {config.fmt_num(D(str(new.cancel_rate)))} 张、"
            f"一次最多 {new.cancel_burst} 张：第一档先撤，最深的档约晚 {late:.0f} 秒撤（订单自己的到期时间兜底）。"
            "想撤得更齐：少挂几档，或者调高「本地撤单限速」（Standard 档位每秒 80 张）")


class Console:
    def __init__(self, engine: Any, env: dict[str, str], path: Path, overrides: dict[str, str],
                 notify: Callable[[str], None] | None = None,
                 send_file: Callable[[str, bytes, str], Any] | None = None):
        self.engine = engine
        self.env = dict(env)
        self.path = path
        self.overrides = dict(overrides)
        self.notify_cb = notify
        self.send_file_cb = send_file   # a file into the Telegram chat (the review's export, from the page)
        self._sent_at = float("-inf")   # when the page last had a file sent (SEND_GAP_S)
        self._sending = False           # ...and one is being made for it now
        self._reviews: dict[tuple, tuple[float, Any]] = {}
        self._flights: dict[tuple, asyncio.Task] = {}   # a review being worked out: the same asked meanwhile waits for it
        self._writes_done = 0   # settings writes so far: a review begun before one is not kept after it (forget)
        self._changes: tuple[tuple, float, list] | None = None   # the last change_effects: its key, when, the table
        self._older: tuple[tuple, float, dict] | None = None   # (today, archive size), when, the raw cards before today
        self._markets: tuple[float, list[str]] | None = None   # when, the markets with records
        self._writes = asyncio.Lock()   # the settings writes, one at a time: a mode switch waits ~45 s for its cancels,
                                        # and a second write meanwhile read and saved the half-made state
        self.previewing = False   # a change worked out to be shown, not made (preview): it stops before anything is saved
        self.previewed: str | None = None   # ...and what it would ask, once stopped there (stop_here)

    # ------------------------------------------------------------------ reads
    def report(self) -> dict[str, Any]:
        return self.engine.report()

    def settings(self) -> dict[str, Any]:
        now = config.current_values(self.engine.s)
        try:
            env_values = config.current_values(config.from_env(self.env))
        except ConfigError:
            env_values = {}
        items = []
        for name, label, help_text in config.CONTROL_KEYS:
            form = dict(config.CONTROL_FORMS[name])
            source = "网页" if name in self.overrides else "环境变量" if self.env.get(name, "").strip() else "默认"
            items.append({"name": name, "label": label, "help": help_text, "form": form, "value": now.get(name, ""),
                          "source": source, "env_value": env_values.get(name, ""), "saved": self.overrides.get(name)})
        return {"items": items, "live": bool(self.engine.s.live), "has_key": bool(self.env.get("POLY_PRIVATE_KEY", "").strip()),
                "overrides": len(self.overrides), "markets": self.markets_view()}

    def markets_view(self) -> list[dict[str, Any]]:
        """Every market the page offers (each coin's 5-minute, 15-minute and hourly market, and any other quoted): on or
        not, its own values (PREOPEN_MARKET_SETTINGS) and the values it trades by."""
        s = self.engine.s
        keys = [o[0] for o in config.CONTROL_FORMS["PREOPEN_MARKETS"]["options"]]
        keys += [k for k in [*s.coins, *s.market_settings] if k not in keys]
        out = []
        for key in keys:
            values = config.current_values(s.for_market(key))
            out.append({"key": key, "label": mk.name_of(key), "kind": mk.kind_of(key), "on": key in s.coins,
                        "own": dict(s.market_settings.get(key, {})), "values": {k: values[k] for k in config.MARKET_KEYS}})
        return out

    def cancel_target(self, coins: list[str]) -> str | None:
        """What the review's 改成开场前 X 秒撤单 changes (journal.cancel_target)."""
        return journal.cancel_target(self.engine.s, coins)

    async def orders(self, tab: str, coin: str, limit: int = 300) -> dict[str, Any]:
        """The order list: the open tab from the working set; the others with the archive, read in a thread. The open
        tab's answer counts the open records only: its other counts were the working set's (about two days) where the
        other tabs count the whole ledger, so a chip read 有成交 1300 and, once tapped, 有成交 10160."""
        now, limit = self.engine.now(), max(1, min(limit, 2000))
        markets = self.known_markets()
        if tab not in ("all", "filled", "closed"):
            out = journal.orders(list(self.engine.ledger.rows.values()), tab, coin.lower().strip(), now, limit=limit)
            return {**out, "counts": {"open": out["counts"]["open"]}, "markets": markets}
        # worked out as a review is (computed): the same tab asked meanwhile waits for it, the working records are copied
        # once for all of them, the answer kept ORDERS_CACHE_S (audit f5e3843: each ask copied them on the event loop and
        # waited its turn at Engine.heavy holding the copy, ~45 MB at 22 000 records; two pages on a 120-day ledger asked
        # faster than the answers were made, none came before the page gave up, and the connections held grew toward
        # CONNECTIONS_MAX, where the operator's 🛑 is answered 503)
        coin = coin.lower().strip()
        return await self.computed(("orders", tab, coin, limit),
                                   lambda read: {**journal.orders(read(), tab, coin, now, limit), "markets": markets}, age=ORDERS_CACHE_S)

    def span(self, query: dict[str, str] | None) -> tuple[tuple[float, float] | None, dict[str, Any]]:
        """The review's time filter from the page: range=today|yesterday|7d|30d|all, custom with from/to, update (since
        the latest settings change or new version) or since with from (Beijing time, by the windows' start). ValueError
        for bounds that are not times."""
        q = query or {}
        return journal.span_from(str(q.get("range") or "all"), str(q.get("from") or ""), str(q.get("to") or ""), self.engine.now(),
                                 self.engine.update_points())

    @staticmethod
    def day_type(query: dict[str, str] | None) -> str:
        """The day filter: day=weekend (北京时间周六 0 点～周一 8 点, as PREOPEN_WEEKEND) or weekday; else all."""
        day = str((query or {}).get("day") or "all")
        return day if day in journal.DAY_TYPES else "all"

    def known_markets(self) -> list[dict[str, Any]]:
        """The markets quoted now and those with records (one turned off keeps its history: 11-29 audit, a market with
        fills could not be chosen once it was off): for the review's and the orders' filters, the quoted ones first.
        Each with its group (加密 / 商品 / 指数 / 美股) and length (5m / 15m / 1h), "" where config.ASSETS does not
        list it: the review's quick chips choose a group's or a length's markets at once (12-17 review: 59 chips)."""
        now = time.monotonic()
        if self._markets is None or now - self._markets[0] > MARKETS_CACHE_S:
            self._markets = (now, self.engine.ledger.markets_seen())
        quoted = list(self.engine.s.coins)
        rest = sorted((k for k in self._markets[1] if k not in quoted),
                      key=lambda k: (config.KNOWN_MARKETS.index(k) if k in config.KNOWN_MARKETS else len(config.KNOWN_MARKETS), k))

        def kinds(key: str) -> dict[str, str]:
            asset = config.ASSETS.get(mk.coin_of(key))
            return {"group": asset.group if asset else "", "kind": mk.kind_of(key) if asset and mk.kind_of(key) in asset.kinds else ""}
        return [{"key": k, "name": mk.name_of(k), "on": k in quoted, **kinds(k)} for k in quoted + rest]

    def coins(self, query: dict[str, str] | None) -> list[str]:
        """The coin filter: coins=btc,eth (none or unknown ones: every coin). Every known market, and any other traded."""
        known = set(config.KNOWN_MARKETS) | set(self.engine.s.coins) | {m["key"] for m in self.known_markets()}
        words = str((query or {}).get("coins") or "").lower().replace("，", ",").split(",")
        return sorted({k for k in (mk.parse_market(w) for w in words if w.strip()) if k and (k in known or mk.coin_of(k) in config.COINS)})

    async def cards(self, read: Callable[..., Any], held: bool = False) -> dict[str, dict[str, Any]]:
        """The cards' raw totals: the days before today kept (CARDS_CACHE_S, a new day, a grown archive), today's added
        afresh (today's windows are all in the working set: they are archived two days after). `held`: the caller has
        its turn at Engine.heavy already (the review's, computed): worked out in it."""
        turn = contextlib.nullcontext() if held else self.engine.heavy
        now = self.engine.now()
        today = journal.day_start(now)
        # the days before today change only by the working set's records of those days (a window of 23:55 settled after
        # midnight, a final fill read late) and by the archive: both in the key (audit 11-28: the cards stayed on the
        # earlier figures up to CARDS_CACHE_S while the tables below had the new ones)
        older_rows = hash(tuple(sorted((q["key"], q.get("phase"), q.get("pnl"), q.get("foreign"),
                                        tuple(str(o.get("filled")) for o in (q.get("orders") or {}).values()))
                                       for q in self.engine.ledger.rows.values() if q["start"] < today)))
        key = (today, self.engine.ledger.archive_count(), older_rows)

        def older() -> dict:
            with journal.quiet_gc():
                return journal.card_totals(read(float("-inf"), today), now)
        if self._older is None or self._older[0] != key or time.monotonic() - self._older[1] > CARDS_CACHE_S:
            async with turn:
                self._older = (key, time.monotonic(), await asyncio.to_thread(older))
        # this call's days before today, held here: another call across midnight may put its own in their place while
        # today's are added up, and they hold this call's today (audit 96203d7: that day counted twice)
        before = self._older[2]
        async with turn:
            fresh = await asyncio.to_thread(journal.card_totals, read(today, float("inf")), now)
        return journal.add_cards(before, fresh)

    def forget(self) -> None:
        """A settings write: the reviews kept are of the settings before it, and so are those being worked out."""
        self._writes_done += 1
        self._reviews.clear()

    async def computed(self, key: tuple, work: Callable[[Callable[..., Any]], Any], read: Any = None, keep: bool = True,
                       age: float = REVIEW_CACHE_S, first: Callable[[Callable[..., Any]], Any] | None = None) -> Any:
        """`work(read)` in a thread on the engine's reader (made here, on the event loop, when its turn at Engine.heavy
        comes: the working records copied then), the collector quiet meanwhile; its result kept `age` seconds for the
        same key (`keep`: a file is not kept, megabytes each). The same asked while it is worked out waits for it (audit
        96203d7: a page and a button asked side by side worked out two). One begun before a settings write is not kept
        after it (forget). The trading loops never wait for a review, nor does the process hold the archive in memory.
        `first(read)`: awaited in the same turn on the same records before `work` (the review's cards)."""
        hit = self._reviews.get(key)
        if hit and time.monotonic() - hit[0] < age:
            return hit[1]
        flight = (key, self._writes_done)
        task = self._flights.get(flight)
        if task is None:
            written = self._writes_done

            def run(reader: Callable[..., Any]) -> Any:
                with journal.quiet_gc():
                    return work(reader)

            async def make() -> Any:
                async with self.engine.heavy:   # two at once at most, the rest wait their turn (Engine.heavy)
                    # copied in its turn (12-17 audit 8d4d4fb: when asked, ~30 MB a copy, and each one waiting in line
                    # held its own, a review's even when it went on to wait for the same one being worked out)
                    reader = read or self.engine.review_reader()
                    if first is not None:
                        await first(reader)
                    result = await asyncio.to_thread(run, reader)
                if keep and written == self._writes_done:   # no settings write since it began
                    if len(self._reviews) > 32:
                        self._reviews.clear()
                    self._reviews[key] = (time.monotonic(), result)
                return result

            def done(t: asyncio.Task) -> None:
                if self._flights.get(flight) is t:
                    del self._flights[flight]
                if not t.cancelled():
                    t.exception()   # retrieved: a failure is the askers' (each got it), not an unread one
            task = self._flights[flight] = asyncio.ensure_future(make())
            task.add_done_callback(done)
        return await asyncio.shield(task)   # one asker gone (a page closed) leaves it to the others

    async def review(self, query: dict[str, str] | None = None) -> dict[str, Any]:
        """The review for the page: the whole ledger's today / yesterday / 7 days / all, the rest for the windows in the filter
        (time and coins); the markets sorted over all of them (sort=time|loss|gain) before the first 500 are sent; the
        settings changes with the windows before and after each."""
        try:
            span, info = self.span(query)
        except ValueError as error:
            return {"error": str(error)}
        coins = self.coins(query)
        day = self.day_type(query)
        how = str((query or {}).get("sort") or "time")
        how = how if how in ("time", "loss", "gain") else "time"
        key = ("review", info["range"], info["from"], info["to"], tuple(coins), how, day)   # 上次更新起 moves: its start is in the key
        hit = self._reviews.get(key)
        if hit and time.monotonic() - hit[0] < REVIEW_CACHE_S:
            return hit[1]
        now, cancel_s, times = self.engine.now(), self.engine.current_cancel(coins), self.engine.cancel_times()
        target = self.cancel_target(coins)
        refused = journal.cancel_check(self.engine.s, coins)   # the times its button could not apply, said, not offered
        log = list(self.engine.settings_log)
        # the settings changes' before-and-after do not depend on the time filter: worked out once for its markets and
        # days, kept CHANGES_CACHE_S (audit 96203d7: every review read the ledger once more per change, 3 s on 30 days)
        changes_key = (tuple(coins), day, len(log), float(log[-1]["at"]) if log else 0.0, self._writes_done)
        kept = self._changes[2] if self._changes and self._changes[0] == changes_key \
            and time.monotonic() - self._changes[1] < CHANGES_CACHE_S else None
        lo, hi = span or (float("-inf"), float("inf"))
        markets = self.known_markets()
        cards: dict[str, Any] = {}

        async def first(read: Callable[..., Any]) -> None:   # in the review's turn, on its records (12-17 audit 8d4d4fb:
            cards.update(await self.cards(read, held=True))   # copied and added up before it, the same review asked
                                                              # meanwhile did both again only to wait for the first)

        def work(read: Callable[..., Any]) -> dict[str, Any]:
            out = journal.journal(read(lo, hi), now, cancel_s, span, coins or None, cards=cards,
                                  market_limit=journal.MARKETS_SHOWN, market_sort=how, day_type=day, cancel_times=times,
                                  cancel_refused=refused)
            changes = kept if kept is not None else journal.change_effects(read, now, log, coins or None, day_type=day)
            changed = {c[0] for entry in changes for c in entry["changes"]}
            names = {k: label for k, label, _ in config.CONTROL_KEYS}
            out.update(span=info, sort=how, market_more=max(0, out["market_count"] - journal.MARKETS_SHOWN), changes=changes,
                       # the changed settings by the names the settings page gives them (the page showed PREOPEN_…)
                       labels={k: journal.change_name(k, names) for k in changed if k in names or "|" in k},
                       apply_to=target, apply_name=mk.name_of(target) if target else "", markets=markets,
                       telegram=self.send_file_cb is not None)
            return out
        out = await self.computed(key, work, first=first)
        if kept is None and isinstance(out, dict) and "changes" in out:
            self._changes = (changes_key, time.monotonic(), out["changes"])
        return out

    async def price_detail(self, query: dict[str, str] | None = None) -> dict[str, Any]:
        """One price opened up (the page's 按挂价 row): its quotes that filled, in the filter, the biggest loss first."""
        try:
            span, info = self.span(query)
            price = float(str((query or {}).get("price") or ""))
        except ValueError as error:
            return {"error": str(error) or "价格不对"}
        if not math.isfinite(price):   # nan: an answer of NaN (not JSON), and a cache key never found again (nan != nan)
            return {"error": "价格不对"}
        coins = self.coins(query)
        day = self.day_type(query)
        now = self.engine.now()
        lo, hi = span or (float("-inf"), float("inf"))
        return await self.computed(("price", info["range"], info["from"], info["to"], tuple(coins), price, day),
                                   lambda read: journal.price_markets(read(lo, hi), now, price, span, coins or None, day_type=day))

    def label(self, query: dict[str, str] | None) -> tuple[tuple[float, float] | None, str, list[str]]:
        """The filter for an export: its span, a label for the file name, the coins. ValueError on a bad custom filter
        (11-21 review: it fell back to everything without a word)."""
        span, info = self.span(query)
        coins = self.coins(query)
        day = self.day_type(query)
        return span, ((info.get("label") or "全部") + ("_" + export.markets_tag(coins) if coins else "")
                      + ("_" + journal.DAY_TYPES[day].removeprefix("仅") if day != "all" else "")), coins

    async def xlsx(self, query: dict[str, str] | None = None) -> tuple[str, bytes]:
        """The review as one Excel file, for the windows in the filter."""
        span, label, coins = self.label(query)
        day = self.day_type(query)

        def work(read: Callable[..., Any]) -> tuple[str, bytes]:
            name, data, _ = export.from_engine(self.engine, span, label, read, coins or None, day_type=day)
            return name, data
        return await self.computed(("xlsx", label, span, tuple(coins), day), work, keep=False)

    async def send_export(self, query: dict[str, str] | None = None) -> str:
        """The review's Excel file for the filter, sent into the Telegram chat (the page's 发到 Telegram: inside
        Telegram a page cannot save a file). ValueError where there is no bot, or on a filter that is not one."""
        if self.send_file_cb is None:
            raise ValueError("没配置 Telegram 机器人（TELEGRAM_BOT_TOKEN、TELEGRAM_CHAT_ID），发不了：用「导出 Excel」下载")
        if self._sending:   # one at a time (12-16: the gap was counted from the ask, so asks 5 s apart each made a
            raise ValueError("上一份还在生成，发出去以后再点")   # workbook while the ones before were still being made)
        now = time.monotonic()
        if now - self._sent_at < SEND_GAP_S:
            raise ValueError(f"刚发过一份，{max(1, round(SEND_GAP_S - (now - self._sent_at)))} 秒后再点")
        self._sending = True
        try:
            name, data = await self.xlsx(query)
            _, label, _ = self.label(query)
            if len(data) > FILE_MAX:   # Telegram would refuse it (audit f5e3843)
                raise ValueError(f"这份有 {len(data) / 2**20:.0f} MB，超过 Telegram 的 50 MB 上限：选短一点的时间段，或者点「导出 Excel（全部表）」下载")
            if self.send_file_cb(name, data, f"📤 网页复盘导出的 {label.replace('_', ' · ')}：第一张「总览」写着每张表看什么") is False:
                raise ValueError("Telegram 的发件队列满了，过一会儿再点")
            self._sent_at = time.monotonic()   # the gap from the hand-over; nothing went, no wait for the next try
        finally:
            self._sending = False
        return f"已交给机器人，几秒后在 Telegram 聊天里收到：{name}"

    async def csv(self, kind: str, query: dict[str, str] | None = None) -> tuple[str, str]:
        """A CSV of the windows in the filter, named after it (the quotes and the fills: all of them, the latest first)."""
        span, label, coins = self.label(query)
        day = self.day_type(query)
        now, cancel_s, times = self.engine.now(), self.engine.current_cancel(coins), self.engine.cancel_times()
        refused = journal.cancel_check(self.engine.s, coins)
        tag = export.clip_name("".join(ch for ch in label.replace("～", "至") if ch.isalnum() or ch in "-_"),   # as file_name;
                               export.NAME_BYTES - len("preopen-cancel-review-.csv"))      # the longest name's room
        every = kind == "punctual"   # 撤单准时 (12-17): every window cancelled at its time, the latest first
        lo, hi = span or (float("-inf"), float("inf"))

        def work(read: Callable[..., Any]) -> tuple[str, str]:
            def stream(newest: bool = False, days: bool = True) -> Any:
                return (q for q in read(lo, hi, newest) if (not coins or q["coin"] in coins)
                        and (not days or journal.day_ok(q["start"], day)))
            if kind == "quotes":
                return f"preopen-quotes-{tag}.csv", journal.quotes_csv(stream(True))
            if kind == "detail":
                return f"preopen-fills-{tag}.csv", journal.detail_csv(stream(True))
            review = journal.journal(stream(days=False), now, cancel_s, span, day_type=day, cancel_times=times,
                                     cancel_refused=refused, punctual_every=every)
            if every:
                return f"preopen-punctual-{tag}.csv", journal.punctual_csv(review["cancel"])
            if kind == "daily":
                return f"preopen-daily-{tag}.csv", journal.daily_csv(review)
            if kind == "markets":
                return f"preopen-markets-{tag}.csv", journal.markets_csv(review)
            return f"preopen-cancel-review-{tag}.csv", journal.cancel_csv(review["cancel"])
        return await self.computed(("csv", kind, label, span, tuple(coins), day), work, keep=False)

    async def set_cancel(self, seconds: int, via: str = "网页", market: str = "") -> tuple[bool, str]:
        async with self._writes:
            return await self._set_cancel(seconds, via, market)

    async def _set_cancel(self, seconds: int, via: str = "网页", market: str = "") -> tuple[bool, str]:
        """The review's recommendation applied (the page's button, Telegram's): the cancel time with the times tied to
        it, checked and saved together: no new order within 60 s more than it, and the orders' own expiry close behind
        it (as far behind as it is now, 1 to 5 s, where the rules allow), so an order whose cancel fails still dies soon
        after. A changed expiry is the one of the orders placed from now on: the resting ones keep their queue place
        and the expiry they were signed with (12-17: they were all withdrawn and placed again, at the back of the queue)."""
        if self.restarting():
            return False, self.restarting()
        if market:   # as written (btc15m, BTC 15分): its key, the times it trades by read under it (audit 12-09: the
            key = mk.parse_market(market)   # global ones were read for a spelling, and saved over the market's own)
            if not key:
                return False, f"没有这个市场：{market}"
            market = key
        s = self.engine.ms(market) if market else self.engine.s
        values = journal.cancel_values(s, seconds)   # as the review checked them (journal.cancel_refused)
        entry, expiry = int(values["PREOPEN_ENTRY_SECONDS"]), int(values["PREOPEN_EXPIRY_SECONDS"])
        whose = f"{mk.name_of(market)} " if market else ""
        if (s.cancel_s, s.entry_s, s.expiry_s) == (seconds, entry, expiry):
            return True, f"{whose}已经是开场前 {journal.secs_label(seconds)}撤单了"
        what = f"{whose}开场前 {journal.secs_label(seconds)}撤单"
        before = self.engine.s
        ok, text = await (self.change_market(market, values, what, via) if market else self.change_many(values, what, via))
        if not ok:
            return False, text
        notes = [f"距开场不足 {journal.secs_label(entry)}不再新挂"] if entry != s.entry_s else []
        if expiry != s.expiry_s:
            notes.append(f"新挂的单在开场前 {journal.secs_label(expiry)}到期（撤单万一失败也会失效）；" + kept_text(s.expiry_s, seconds))
        if self.engine.hedges_kept:
            notes.append(f"{self.engine.hedges_kept} 场有成交，另一边留着配对（到撤单时间照常撤）")
        self.forget()
        return True, (f"✅ {whose}已改成开场前 {journal.secs_label(seconds)}撤单" + (f"；{'；'.join(notes)}" if notes else "") + "。立即生效"
                      + crowd_text(before, self.engine.s))   # (audit 96203d7: the warning was only in the notice)

    # ------------------------------------------------------------------ writes
    def trial_settings(self, values: dict[str, str], mode_changed: bool = False) -> config.Settings:
        """The settings a change would give: the environment, the page's values and the change, in the mode this
        process trades in unless the change is to LIVE itself (or puts every value back). Audit 12-09: a start held
        live for the live orders a paper setting left had its changes checked in paper mode: a market's price made the
        live engine "paper" (its orders still real, LIVE=off then a change of nothing), and a risk limit switched it to
        paper unasked, withdrawing every order and restarting."""
        pin = {} if mode_changed else {"LIVE": "on" if self.engine.s.live else "off"}
        return config.from_env({**self.env, **values, **pin})

    def restarting(self) -> str:
        """Why no setting is written now ("" when one may be): the process is about to start again in another mode, and
        a write queued behind the switch would be saved over it (audit 96203d7: a queued 全部恢复 or LIVE=on saved
        LIVE=on after the switch to paper, and the restart came back live)."""
        e = self.engine
        return "没保存：程序正在重启（切换了交易模式），重启后再改" if e.restart or e.stop.is_set() else ""

    async def keep_mode(self) -> str:
        """A resume of a start held live for the live ledger's orders (the mode saved is paper): LIVE=on is saved, so
        the next start is live too (audit 96203d7: not saved, every deploy held the bot again and cancelled its orders,
        or, with none resting then, brought it back as paper without a word). Its note for the reply ("" if none)."""
        e = self.engine
        async with self._writes:
            if not e.s.live or self.restarting():
                return ""
            try:
                if config.effective(self.env, self.overrides)[0].live:
                    return ""
            except ConfigError:   # the saved values do not hold together even alone: the mode saved stays as it is
                return ""
            trial = {**self.overrides, "LIVE": "on"}
            try:
                config.save_overrides(self.path, trial)
            except OSError as error:
                return f"；但网页设置没存上 LIVE=on（{error}），下次启动会再按实盘暂停"
            self.overrides = trial
            return "；网页设置已存为 LIVE=on（这次启动是因为实盘还有挂单才按实盘的，以后启动也按实盘）"

    async def preview(self, body: dict[str, Any]) -> dict[str, Any]:
        """What a change from the page would do, nothing saved (12-17, POST /api/settings/preview: the page asks first
        when it matters): {"ok", "question": what to ask ("" when nothing calls for it, see question), "text": why it
        would be refused, in the change's own words}. The new settings come from the change's own path (_change,
        change_market, change_many) stopped just before anything is saved (self.previewing), so the two never drift: a
        new kind of change is previewed by going through change_many, or by returning stop_here() before it saves.
        Under the writes' lock, as the change: after a write in progress, never in its middle. A change that came back
        done without stopping changes nothing ("already so": nothing to ask); one that saved all the same is logged."""
        async with self._writes:
            self.previewing, self.previewed, before = True, None, dict(self.overrides)
            try:
                ok, said = await self._change(body)
            finally:
                self.previewing = False
            if self.overrides != before:   # a way of saving that does not stop for a preview: a bug, said loudly
                LOG.error("网页的预览把设置存下来了（%s）：这种修改在保存前要看 self.previewing", "、".join(sorted(body)))
        return {"ok": ok, "question": (self.previewed or "") if ok else "", "text": "" if ok else said}

    def stop_here(self, old: config.Settings, new: config.Settings) -> tuple[bool, str]:
        """Where a change is saved, when it is only previewed: what it would ask, and nothing saved."""
        self.previewed = self.question(old, new)
        return True, self.previewed

    def question(self, old: config.Settings, new: config.Settings) -> str:
        """What the page asks before a change from `old` to `new` ("" when nothing calls for it): in live trading, the
        resting windows it withdraws (quoted again under the new settings, their queue place lost; or not quoted again),
        the markets it starts quoting with real money, the most a quoted market's window takes more, PREOPEN_KEY_EXCLUSIVE
        turned on (exclusive_text); in either mode a risk limit loosened (loosened_text). A switch of the mode is asked by
        the page itself (LIVE, a reset's)."""
        live = []
        if old.live and new.live:
            w = self.engine.settings_preview(new)
            again, gone, why = len(w["requote"]), len(w["dropped"]), "、".join(w["reasons"])
            if again:
                live.append(f"会撤掉 {again} 场挂着的单、按新设置重挂（排队位置从头来）"
                            + (f"；另有 {gone} 场撤掉、不再挂（{why}）" if gone else ""))
            elif gone:
                live.append(f"会撤掉 {gone} 场挂着的单、不再挂（{why}）")
            on = [mk.name_of(k) for k in new.coins if k not in old.coins]
            if on:
                live.append(f"开始在 {'、'.join(on[:3])}{'…' if len(on) > 3 else ''}"
                            f"{f'（共 {len(on)} 个）' if len(on) > 1 else ' '}用真钱挂单")
            more = [(new.for_market(k).window_usd - old.for_market(k).window_usd, k) for k in new.coins if k in old.coins]
            more = [(d, k) for d, k in more if d > 0]
            if more:
                _, k = max(more, key=lambda m: m[0])   # the biggest (the first of them)
                live.append(f"{mk.name_of(k)} 每场占用 ${old.for_market(k).window_usd:.2f} → ${new.for_market(k).window_usd:.2f}"
                            + (f"（共 {len(more)} 个市场变多）" if len(more) > 1 else ""))
        asked = [t for t in (exclusive_text(old, new), loosened_text(old, new)) if t]   # each a question of its own
        parts = [f"实盘：{'；'.join(live)}。" + ("" if asked else "确定保存？")] if live else []
        return "\n\n".join(parts + asked)

    def notify(self, text: str) -> None:
        LOG.info(text)
        if self.notify_cb:
            try:
                self.notify_cb(text)
            except Exception as error:  # never stops a save
                LOG.warning("通知失败：%s", error)

    async def change(self, body: dict[str, Any]) -> tuple[bool, str]:
        """{"name": X, "value": V} saves X=V; {"reset": X} returns X to the environment; {"reset_all": true} clears all;
        {"ladder": T} the first level's price and shares and the deeper levels at once (a whole ladder pasted, 12-17).
        With "market": that market's own value of X ({"market": M, "name": X, "value": V}), back to the global one
        ({"market": M, "reset": X}), all of its own back ({"market": M, "reset_market": true}), or its own whole ladder
        ({"market": M, "ladder": T}). One write at a time."""
        async with self._writes:
            return await self._change(body)

    async def _change(self, body: dict[str, Any]) -> tuple[bool, str]:
        if self.restarting():
            return False, self.restarting()
        if "markets" in body and "ladder" in body:   # one ladder to several markets (12-17); never the global ladder
            return await self.change_markets_ladder(body["markets"], str(body.get("ladder") or ""))
        if body.get("market"):
            market, name = str(body["market"]), str(body.get("name") or body.get("reset") or "")
            label = next((lb for n, lb, _ in config.CONTROL_KEYS if n == name), name)
            if body.get("reset_market"):
                return await self.change_market(market, None, f"{mk.name_of(market)} 全部跟随全局设置", "网页", reset_all=True)
            if body.get("reset"):
                return await self.change_market(market, None, f"{mk.name_of(market)} 的{label}跟随全局", "网页", reset=[name])
            if "ladder" in body:   # the whole ladder pasted (12-17): the first level and the deeper ones at once
                try:
                    values, ladder, notes = config.ladder_values(str(body.get("ladder") or ""))
                except ConfigError as error:
                    return False, f"没保存：{mk.name_of(market)} 的档位：{error}"
                return await self.change_market(market, values, f"{mk.name_of(market)} 的全部档位={ladder}"
                                                + (f"（{'；'.join(notes)}）" if notes else ""), "网页")
            value = str(body.get("value") if body.get("value") is not None else "").strip()
            return await self.change_market(market, {name: value}, f"{mk.name_of(market)} 的{label}={value or '（空）'}", "网页")
        trial = dict(self.overrides)
        if body.get("reset_all"):
            what = "全部恢复环境变量"
            trial = {}
        elif body.get("reset"):
            name = str(body["reset"])
            if name not in config.CONTROL_KEY_SET:
                return False, f"不能在网页上改 {name}"
            what = f"{name} 恢复环境变量"
            trial.pop(name, None)
        elif "ladder" in body:   # the whole ladder pasted on 价格和份数 (12-17): the first level and the deeper ones at once
            try:
                values, ladder, notes = config.ladder_values(str(body.get("ladder") or ""))
            except ConfigError as error:
                return False, f"没保存：档位：{error}"
            what = f"全部档位={ladder}" + (f"（{'；'.join(notes)}）" if notes else "")
            trial.update(values)
        else:
            name, value = str(body.get("name") or ""), str(body.get("value") if body.get("value") is not None else "").strip()
            if name not in config.CONTROL_KEY_SET:
                return False, f"不能在网页上改 {name or '（空）'}"
            if name == "PREOPEN_MARKETS" and value == "":
                value = "none"
            what = f"{name}={value or '（空）'}"
            trial[name] = value
        try:
            new = self.trial_settings(trial, bool(body.get("reset_all")) or str(body.get("reset") or body.get("name") or "") == "LIVE")
        except ConfigError as error:
            why = str(error)
            if "ladder" in body and " 的单独设置：" in why:   # a market's own levels under the new global first level
                market = why.split(" 的单独设置：")[0]
                why += f"；{market} 单独设的值和新的全局档位合不上，先到「按市场单独设置」改 {market} 的"
            return False, f"没保存：{why}"
        old = self.engine.s
        diff = settings_diff(old, new)
        if new.live != old.live and not body.get("confirm_live"):
            # a change that would switch the mode is made only once the switch itself was confirmed: the page asks so
            # (LIVE's on / off; a reset's, the page's LIVE back to the environment's, says from what to what). 12-17
            # audit 8d4d4fb: only a reset was held to it, and a LIVE=on sent without it went to real money unasked
            reset = body.get("reset_all") or body.get("reset")
            return False, (f"没保存：这会把模式从「{old.mode()}」切到「{new.mode()}」" + ("（环境变量 LIVE）" if reset else "")
                           + "，要先确认：在网页上点" + ("「恢复」" if reset else "「真实交易」的 on / off ") + "时会问")
        if self.previewing:   # shown to the page before it asks (preview): nothing saved or switched
            return self.stop_here(old, new)
        if old.live and not new.live:
            # leaving live trading: LIVE=off is saved only once no live order may rest (switch_live). Saved first, a
            # restart in the middle (a deploy, a crash) came back in paper mode with live orders resting unwatched
            # (audit 12-07)
            return await self.switch_live(new, trial)
        previous = self.overrides
        try:
            config.save_overrides(self.path, trial)
        except OSError as error:   # the disk full, the volume gone: nothing saved, nothing applied, and said so
            return False, f"没保存：设置文件写不进去（{error}）"
        self.overrides = trial
        if new.live != old.live:
            ok, text = await self.switch_live(new)
            if not ok:  # the switch did not happen: LIVE stays what it was, saved so
                config.save_overrides(self.path, previous)
                self.overrides = previous
            return ok, text
        self.engine.apply_settings(new)
        self.forget()
        text = f"已保存：{what}" + (f"（{'；'.join(diff)}）" if diff else "（数值没变）") + self.withdrawn_text()
        if self.engine.hedges_kept:
            text += f"；{self.engine.hedges_kept} 场有成交，另一边留着配对（不按新设置重挂，到撤单时间照常撤）"
        text += crowd_text(old, new)
        self.notify("🛠 网页改了设置：" + text)
        return True, text

    LADDER_MARKETS_MAX = 100   # markets one ladder goes to at once: the page lists 59 (config.KNOWN_MARKETS) and those quoted

    async def change_markets_ladder(self, markets: Any, text: str, via: str = "网页") -> tuple[bool, str]:
        """One whole ladder as several markets' own levels at once (the page's 套用到其他市场…, 12-17: with 59 markets
        one card at a time was a long job): every key checked (one the page lists, written once, at most
        LADDER_MARKETS_MAX), the ladder read once (config.ladder_values), its price, shares and deeper levels written as
        each market's own values as change_market writes one market's, and all of it checked, saved and applied in ONE
        change_many: a market whose other own values do not hold with the rest refuses the whole change, named. Previewed
        (preview) as any change through change_many: it stops there, before anything is saved."""
        if self.restarting():
            return False, self.restarting()
        if not isinstance(markets, list):
            return False, "没保存：要套用的市场要写成列表（markets: [\"btc\", \"eth:15m\"]）"
        if not markets:
            return False, "没保存：没选要套用的市场"
        if len(markets) > self.LADDER_MARKETS_MAX:
            return False, f"没保存：一次最多套用到 {self.LADDER_MARKETS_MAX} 个市场（选了 {len(markets)} 个）"
        s = self.engine.s
        offered = {*config.KNOWN_MARKETS, *s.coins, *s.market_settings}   # the markets the page lists (markets_view)
        keys: list[str] = []
        for word in markets:
            # parsed as anywhere else (btc15m, BTC 15分), then one the page offers: parse_market takes any word for a coin
            key = mk.parse_market(word) if isinstance(word, str) and len(word) <= 40 else None
            if not key or key not in offered:
                return False, f"没保存：没有这个市场：{str(word)[:40] or '（空）'}"
            if key in keys:
                return False, f"没保存：{mk.name_of(key)} 写了两次"
            keys.append(key)
        try:
            values, ladder, notes = config.ladder_values(text)
        except ConfigError as error:
            return False, f"没保存：档位：{error}"
        own = {k: dict(v) for k, v in s.market_settings.items()}
        for key in keys:
            mine = dict(own.get(key, {}))
            for k, v in values.items():   # as change_market: empty is "follow the global one" but where empty is a value
                v = str(v).strip()
                if v == "" and k not in config.MARKET_EMPTY_OWN:
                    mine.pop(k, None)
                else:
                    mine[k] = v
            own[key] = mine
        names = [mk.name_of(k) for k in keys]
        what = ("、".join(names[:3]) + (f" 等 {len(keys)} 个市场的" if len(keys) > 3 else " 的") + f"全部档位={ladder}"
                + (f"（{'；'.join(notes)}）" if notes else ""))
        ok, reply = await self.change_many({"PREOPEN_MARKET_SETTINGS": json.dumps(own, ensure_ascii=False, sort_keys=True)},
                                           what, via)
        # the page's answer said by market, not value by value (9 markets: 27 lines, a toast over a phone's whole screen);
        # the notice and the settings log keep every value
        diff = settings_diff(s, self.engine.s) if ok and len(keys) > 1 else []
        listed = f"（{'；'.join(diff)}）"
        if diff and listed in reply:
            moved = [n for n in names if any(d.startswith(n + " PREOPEN_") for d in diff)]
            same = [n for n in names if n not in moved]
            said = f"{len(moved)} 个市场的档位改成了这串"
            if same:
                said += f"；{'、'.join(same[:3])}" + (f" 等 {len(same)} 个" if len(same) > 3 else "") + " 本来就是这串"
            reply = reply.replace(listed, f"（{said}）", 1)
        market = reply.removeprefix("没保存：").split(" 的单独设置：")[0] if not ok and " 的单独设置：" in reply else ""
        if market in names:   # one of them: its other own values do not hold with this ladder; none of them was changed
            reply += (f"；这 {len(keys)} 个市场都没改：{market} 单独设的其他值和这串档位合不上，"
                      f"先到「按市场单独设置」改 {market} 的，或者这次不选它" if len(keys) > 1
                      else f"；{market} 单独设的其他值和这串档位合不上，先改它的")
        return ok, reply

    def withdrawn_text(self) -> str:
        """What the settings change withdrew, by window (a window's levels together): quoted again under the new
        settings, or not (周末不挂, a market off, fewer levels, out of the range for now)."""
        w = getattr(self.engine, "withdrawn", None) or {}
        again, gone = len(w.get("requote") or ()), len(w.get("dropped") or ())
        text = f"；{again} 场和新设置不符，撤掉后按新设置重挂" if again else ""
        if gone:
            text += f"；{gone} 场撤掉、不再挂（{'、'.join(w['reasons'])}）"
        return text

    async def change_market(self, market: str, values: dict[str, str] | None, what: str, via: str = "网页",
                            reset: list[str] | None = None, reset_all: bool = False) -> tuple[bool, str]:
        """A market's own values (PREOPEN_MARKET_SETTINGS) set or returned to the global ones, checked and applied like
        any setting: the market's values over the global ones must pass the same rules."""
        key = mk.parse_market(market) or ""
        if not key or any(k not in config.MARKET_KEYS for k in [*(values or {}), *(reset or [])]):
            return False, "这个市场或这项设置不能单独设置"
        own = {k: dict(v) for k, v in self.engine.s.market_settings.items()}
        mine = {} if reset_all else dict(own.get(key, {}))
        for k in reset or []:
            mine.pop(k, None)
        for k, v in (values or {}).items():
            v = str(v).strip()
            if v == "" and k not in config.MARKET_EMPTY_OWN:
                # a field emptied is "follow the global one": kept as "", the market took the built-in default (cancel
                # 60 s, 48¢ …) while the global said otherwise (audit 12-07)
                mine.pop(k, None)
            else:
                mine[k] = v
        if mine:
            own[key] = mine
        else:
            own.pop(key, None)
        return await self.change_many({"PREOPEN_MARKET_SETTINGS": json.dumps(own, ensure_ascii=False, sort_keys=True) if own else ""},
                                      what, via)

    async def change_many(self, values: dict[str, str], what: str, via: str = "Telegram") -> tuple[bool, str]:
        """Several settings at once, checked together (the rules tie the cancel, expiry and no-new-order times: one at
        a time could pass through a combination they refuse), saved and applied in one step."""
        if self.restarting():
            return False, self.restarting()
        if not values or any(name not in config.CONTROL_KEY_SET or name == "LIVE" for name in values):
            return False, "这些设置不能这样改"
        trial = {**self.overrides, **{k: str(v) for k, v in values.items()}}
        try:
            new = self.trial_settings(trial)   # never a mode switch: LIVE is not among the values (audit 12-09)
        except ConfigError as error:
            return False, f"没保存：{error}"
        old = self.engine.s
        if self.previewing:   # shown to the page before it asks (preview): nothing saved
            return self.stop_here(old, new)
        diff = settings_diff(old, new)
        try:
            config.save_overrides(self.path, trial)
        except OSError as error:   # the disk full, the volume gone: nothing saved, nothing applied, and said so
            return False, f"没保存：设置文件写不进去（{error}）"
        self.overrides = trial
        self.engine.apply_settings(new, via=f"{via}：{what}")
        self.forget()
        text = f"已保存：{what}" + (f"（{'；'.join(diff)}）" if diff else "（数值没变）") + self.withdrawn_text()
        if self.engine.hedges_kept:
            text += f"；{self.engine.hedges_kept} 场有成交，另一边留着配对（到撤单时间照常撤）"
        text += crowd_text(old, new)
        self.notify("🛠 改了设置：" + text)
        return True, text

    async def switch_live(self, new: config.Settings, trial: dict[str, str] | None = None) -> tuple[bool, str]:
        """LIVE switched on the page; the process starts again in the new mode. Leaving live trading: nothing new is
        placed from the first moment (the stop is set before anything else, signed orders not sent yet are dropped,
        a request in flight is waited for), then the bot's orders are cancelled (by id, an unknown one by its hash; with
        PREOPEN_KEY_EXCLUSIVE=on every open order of the API key at once). The paper ledger knows nothing of live
        orders, so the switch is made only once none may rest: otherwise the bot stays live and paused, the cancels go
        on, and it says so (audit 11-27: it switched all the same, and orders up to a day ahead rested unwatched).
        The settings (trial, with LIVE=off) are saved only then; till then a pause is on record, so a restart in the
        middle comes back live and paused, its orders watched (audit 12-07)."""
        e = self.engine
        if e.blocked == STARTING:   # the account not checked yet: nothing would be withdrawn, and "all withdrawn" said
            return False, "没切换：程序正在启动，还没核对账户，过几秒再切"   # (audit f5e3843)
        if e.s.live and not new.live:
            was = (e.paused, dict(e.pause_note))
            e.stopping = "切换到模拟盘"
            e.drop_unsent("切换到模拟盘")
            e.pause(SWITCH_WHY, "撤完真实挂单才切；中途重启会以实盘、暂停的状态回来，挂单照常盯着", close=False)
            try:
                left = await self._withdraw_for_switch()
            except Exception as error:   # whatever it was: not switched, paused, the stop lifted (audit 12-08: it
                LOG.exception("切换到模拟盘出错")   # stayed set, and nothing was placed again till a restart)
                e.stopping = ""
                e.pause("切换到模拟盘没完成", f"撤单时出错（{error}）")
                text = f"没切换：撤单时出错（{error}）。已暂停新挂，撤单继续；过一两分钟在 🩺 体检里看挂单清零了再切"
                self.notify("⚠️ " + text)
                return False, text
            if left:
                e.stopping = ""
                e.pause("切换到模拟盘没完成", f"还有 {left} 张真实挂单没确认撤掉")
                eta = e.withdraw_eta(left)   # thousands resting: a withdrawal stops at its 30 s, the cancel loop goes on
                text = (f"没切换：还有 {left} 张真实挂单没确认撤掉。已暂停新挂，撤单继续{eta}；"
                        + ("撤完后" if eta else "过一两分钟") + "在 🩺 体检里看挂单清零了再切")
                self.notify("⚠️ " + text)
                return False, text
            if trial is not None:
                try:
                    config.save_overrides(self.path, trial)
                except OSError as error:
                    e.stopping = ""
                    e.pause("切换到模拟盘没完成", f"设置文件没存上（{error}）")
                    text = f"没切换：真实挂单都已撤掉，但设置文件没存上（{error}）。已暂停新挂，过一会再试"
                    self.notify("⚠️ " + text)
                    return False, text
                self.overrides = trial
            if e.paused and e.pause_note.get("why") == SWITCH_WHY:   # the live ledger as it was: a later switch back is
                e.restore_pause(*was)   # not found paused by this one. A pause (or resume) made meanwhile stays
                                        # (audit 12-08: the switch put the pause before it back over the operator's)
            text = "已切到模拟盘：真实挂单都已撤掉，程序正在重启"
        else:
            text = "已切到真实交易，程序正在重启（约半分钟后开始挂单）"
        self.notify("🛠 网页切换了交易模式：" + text)
        e.restart = True
        e.stop.set()
        return True, text

    async def _withdraw_for_switch(self) -> int:
        """Leaving live trading: the requests in flight waited for, the API key's orders cancelled at once where the
        key is the bot's own, then every order withdrawn; how many may still rest."""
        e = self.engine
        await e.let_placements_finish(15)
        if e.s.key_exclusive and not e.blocked:   # blocked: the key is another account's, its orders not the bot's
            try:                                   # (audit 96203d7)
                r = await e.x.cancel_all()
                e.mark_cancelled(r)
            except Exception as error:
                LOG.warning("切换到模拟盘：一次撤光失败：%s", error)
        return await e.withdraw_all("切换到模拟盘", deadline_s=30)

    async def action(self, body: dict[str, Any]) -> str:
        e = self.engine
        name = str(body.get("action") or "")
        if name == "pause":
            return f"已暂停：{e.pause('网页上点了 ⏸ 暂停')} 场在撤单，不再新挂"
        if name == "resume":
            # the pause the page showed when ▶️ was clicked: one made since (a 🛑 from elsewhere, the guard's pause for
            # orders cancelled elsewhere) is not lifted by it, as on Telegram (audit 12-09: the page's named none)
            mark = str(body.get("mark") or "")
            async with e.ops:   # after a 🛑 in progress, never in its middle (audit 12-08)
                if not e.paused:
                    return "现在没暂停，不用恢复"
                if e.stopping:   # a switch to paper or the exit under way: its pause stays (audit 96203d7: lifted
                    raise ValueError(f"没恢复：正在{e.stopping}")   # mid-switch, a restart then came back live, unpaused)
                if mark != e.pause_mark():
                    raise ValueError(f"没恢复：点了之后又暂停过（{e.pause_text()}），刷新后再决定" if mark
                                     else "没恢复：页面是旧的，刷新后再点 ▶️")
                e.resume()
            note = await self.keep_mode()
            self.notify("▶️ 网页上恢复了挂单" + note)
            return "已恢复挂单" + note
        if name == "emergency":
            return await e.emergency()
        if name == "withdraw":
            return e.withdraw(str(body.get("key") or ""))
        if name == "rebind":
            return e.rebind()
        if name == "set_cancel":  # the review's recommendation, applied from the page
            try:
                seconds = int(body.get("seconds"))
            except (TypeError, ValueError, OverflowError):   # Infinity (JSON allows it) too (audit 12-08: a 500)
                raise ValueError("撤单秒数不对") from None
            ok, text = await self.set_cancel(seconds, "网页复盘", str(body.get("market") or ""))
            if not ok:
                raise ValueError(text)
            return text
        if name == "send_export":  # the review's Excel file for the page's filter, into the Telegram chat
            query = body.get("query")
            return await self.send_export({str(k): str(v) for k, v in query.items()} if isinstance(query, dict) else None)
        raise ValueError(f"unknown action {name}")

    ACTIONS = ("pause", "resume", "emergency", "withdraw", "rebind", "set_cancel", "send_export")

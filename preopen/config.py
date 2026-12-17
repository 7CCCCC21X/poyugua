"""Settings, read once from the environment (Railway variables or a local .env).

Every value has a default that places nothing real: LIVE=off runs the whole pipeline against a paper exchange.
Prices are in cents (PREOPEN_PRICE_CENTS=49 = $0.49 a share), sizes in shares, times in seconds unless named minutes.
"""
from __future__ import annotations

import json
import os
import re
import stat
import unicodedata
from dataclasses import dataclass, field, replace
from decimal import Decimal as D, InvalidOperation
from pathlib import Path
from typing import Any

# The 5-minute up/down series quoted by default: the markets btc/eth/sol/xrp/doge/hype/bnb-updown-5m-<start>.
COINS = ("btc", "eth", "sol", "xrp", "doge", "hype", "bnb")


@dataclass(frozen=True)
class Asset:
    """One Up/Down family on Polymarket: its name here (no space: the page shows a market by the word before one), its
    group on the page, the lengths it is listed in, and whether it trades within trading hours (a commodity, an index,
    a stock) rather than around the clock (a coin)."""
    name: str
    group: str
    kinds: tuple[str, ...]
    hours: bool = False


# Every Up/Down family Polymarket lists on the coins' terms (read on Gamma 12-16: <asset>-updown-<length>-<start>,
# created ~24 h ahead as V2 markets, makers free, 1¢ ticks, 5 shares at least, "Up" when the end is at least the start),
# each quoted only when chosen (all stays the seven coins' 5-minute markets). A family with trading hours has windows
# only while its market trades (12-16: the US stocks and the three US indices 9:45-15:45 ET starts on weekdays, Japan 225
# and Korea 200 in their own sessions without the lunch break, gold, silver, WTI and natural gas all day but 17:00-18:15
# ET and the weekend): Polymarket lists no window for the rest, and the bot waits for none there (Engine.frontier).
# Brent's series has had no window since its test day (11-16): left out. Daily and 4-hour Up/Down markets are named and
# timed otherwise (usa500-up-or-down-on-december-16-2026; 4-hour windows on New York's clock): not these.
ASSET_GROUPS = (("加密", "全天"), ("商品", "有交易时段：美东每天 17:00 起停一个多小时，周末没有场次"),
                ("指数", "有交易时段：美国三个指数美东 9:45-16:00；日本 225 在东京交易时间（午休没有），韩国 200 在首尔交易时间"),
                ("美股", "美股交易时段（美东 9:45-16:00）才有场次"))
ASSETS: dict[str, Asset] = {
    **{c: Asset(c.upper(), "加密", ("5m", "15m", "1h")) for c in COINS},
    "zec": Asset("ZEC", "加密", ("5m", "15m")),
    "xau": Asset("黄金", "商品", ("15m", "1h"), True),
    "xag": Asset("白银", "商品", ("15m", "1h"), True),
    "wti": Asset("WTI原油", "商品", ("15m", "1h"), True),
    "natgas": Asset("天然气", "商品", ("15m", "1h"), True),
    "usa500": Asset("美国500", "指数", ("15m", "1h"), True),
    "usa30": Asset("工业30", "指数", ("15m", "1h"), True),
    "usa100": Asset("科技100", "指数", ("15m", "1h"), True),
    "japan225": Asset("日本225", "指数", ("15m", "1h"), True),
    "korea200": Asset("韩国200", "指数", ("15m", "1h"), True),
    **{c: Asset(c.upper(), "美股", ("15m", "1h"), True)
       for c in ("nvda", "googl", "tsla", "spcx", "mstr", "intc", "crcl", "mu", "ant")},
}
# every market the page offers, by group, length and family: btc, ..., btc:15m, ..., xau:15m, ...
KNOWN_MARKETS = tuple(c if k == "5m" else f"{c}:{k}" for g, _ in ASSET_GROUPS for k in ("5m", "15m", "1h")
                      for c, a in ASSETS.items() if a.group == g and k in a.kinds)


def known_market(key: str) -> bool:
    """A market of a known family in a length it is listed in (btc, btc:15m, xau:1h; not xau alone: gold has no
    5-minute market)."""
    return str(key) in KNOWN_MARKETS
MAX_LEVELS = 20          # the first level and at most 19 deeper ones: a window's 40 orders fit the default order burst
                         # (50) and go in three POST /orders of 14 (the first level alone at a market's opening)
CANCEL_GAP_MIN_S = 1     # the cancel at least this long before the orders' own expiry (the expiry: the backstop)
MIN_SHARES = D("5")      # Polymarket's orderMinSize on these markets; a market asking more is checked again when placing
# The versions of what the bot does with orders (not of how it shows or exports things), the latest last: when each
# went out (Beijing time) and what changed. The review's 上次更新起 starts at the latest one or at the latest settings
# change, whichever came last (Engine.update_points). Add a line whenever the trading itself changes;
# tests/test_version.py fails when the trading files change and asks which it was.
TRADING_VERSIONS: tuple[tuple[str, str], ...] = (
    ("2026-11-22 10:58", "支持 Polymarket V2 市场"),
    ("2026-11-25 15:08", "新市场开放后更快下单（0.2 秒问一次、签名提速）"),
    ("2026-11-25 16:17", "开放后等一下再发第一张单（旧市场 0.6 秒、V2 3 秒），被限流后按交易所给的秒数重试"),
    ("2026-11-25 16:59", "吃满的单（MATCHED）按成交算，另一边照常挂着，不再误暂停"),
    ("2026-11-27 12:00", "按审计修复：改参数时有成交的场次另一边留着配对；撤单没成功继续撤；只有 CANCELED 算被别处撤单；"
                         "一次拒单只算一次；手续费没写清楚的市场先不挂；50/50 结算；账本写不进去时暂停新挂"),
    ("2026-11-28 22:00", "按 11-28 审计修复：账本写不进去的单一张也不发；结算时按成交记录核实成交（漏记的补上、链上失败的去掉）；"
                         "判为没发出但其实成交了的单补进账本；改绑后旧账户的归档不再计入、不再领取"),
    ("2026-11-29 12:00", "加 15 分钟、1 小时市场（默认不挂，网页「挂哪些市场」点亮）；每个市场可以单独设价格、份数、档位、"
                         "提前多久挂、撤单/到期/新挂截止、周末挂不挂"),
    ("2026-12-05 19:00", "撤单更准时：到撤单时间当场就发（以前每秒查一次，平均晚 0.5 秒、最多晚 1 秒），撤单没成功的到点就重撤；"
                         "到点的撤单排在别的杂项前面发"),
    ("2026-12-06 16:20", "交易所整批不认代币（invalid token id）、快速重试完还被拒时：每秒看一次这一场的公开盘口，有人挂上就马上挂"
                         "（以前要等下一次 10 秒重试）；重读市场信息后多出来的那次重试去掉（以前约每 5 秒试一次，现在 10 秒）"),
    ("2026-12-06 16:46", "交易所回「the orderbook … does not exist」按不认代币处理：只重试那一场，不再暂停所有市场的新挂 30 秒"),
    ("2026-12-09 00:35", "按 12-07 安全审查修复：切模拟盘等真实挂单撤完才保存；单子离开盘口又查不到记录、没吃满的，整场撤掉；"
                         "迟到的单和判为没发出的单撤到交易所明确答复为止，退出和切换会等它们；一边挂上、另一边不认代币时直接慢重试并盯盘口；"
                         "暂停后已取出待发的单不再发出；单张超时按退避；超过 15 张时 14 张一批；设置文件坏了时暂停启动"),
    ("2026-12-09 00:36", "按 12-08 安全复查修复：单子离开盘口、成交记录没吃满的先隔 20 秒重读成交记录（最多 3 次）再撤这一场；"
                         "查单一直出错的过了到期按成交记录结束；迟到的单答复里没提到的算处理完、过了到期不再追；一个字节没发出的单不按哈希追撤；"
                         "单张超时只让它那一场等；设置有问题时两个模式都暂停启动，模拟盘启动时实盘账本还有挂单就先按实盘暂停撤掉。"
                         "深档最多再 19 档（可写 48-40x20）；到点撤单先撤第一档，有第一档的单先发；撤单最少比到期早 1 秒"),
    ("2026-12-09 01:55", "按 12-09 安全复查修复：挂单列表连续两次没有的单才算离开盘口（以前一次就算，到点可能不撤）；"
                         "判为没发出的单在后台读成交记录，不再拖慢到点撤单；启动时撤单先跑起来，不等第一次读完账户；"
                         "一场超过 15 张单时按档切批，同一档的涨跌一定在同一个请求里；为撤留下的真实挂单按实盘启动时，"
                         "网页和 Telegram 上改设置不再把它当成模拟盘或切到模拟盘"),
    ("2026-12-09 12:43", "按 96203d7 第三方审计修复：大批撤单分批发，到点的先撤；撤回时还在排队的单不再发出，"
                         "离到期太近的单不发；同一档一边签不了名，另一边也不发；判为没发出、撤单有答复的单读到成交为止；"
                         "读不到最终记录的单到期前不放弃；校对交易所时间时跨一秒连读几次；V2 市场按持仓领赢的一边，"
                         "领奖单独一个循环；「已在别处领取」要连续两次读不到；裁决后才结算；启动时先核对账户再撤单；"
                         "按实盘启动后恢复会存 LIVE=on"),
    ("2026-12-10 01:38", "适配新交易所 NEX（12-14）和 12-29 只认最大额度的 pUSD 授权：状态不明的单查不到时先看成交记录；"
                         "查不到记录、也没成交的单计入别处成批撤单；FAILED 成交结束后等 30 分钟再去掉；成交按编号加订单号去重；"
                         "认得 NEX 的拒单原话；交易所按整个账户核对余额时各场分着用余额；记下挂单数上限；"
                         "授权不是最大时每天提醒，因授权被拒时 V2 的只停 V2 市场"),
    ("2026-12-15 23:52", "网页上手动撤的那一档，撤的时候下单请求已经发出、又被交易所拒回（比如 429 限流）的，不再重挂；"
                         "判为没发出的单在这一场结算之后才找回成交的，这一场重新结算（盈亏补上这笔成交，没领的赢单照常领）"),
    ("2026-12-16 01:16", "第一张单在交易所广播新市场（new_market）的那一刻就发，不等满固定秒数（PREOPEN_OPEN_PUSH，默认开）；"
                         "广播前被拒 invalid token id 的，广播一到马上重发；交易所暂停收新单（503 / 425）时隔 2、4、8、16、30 秒再试，"
                         "不再一律 30 秒"),
    ("2026-12-16 08:44", "NEX 上：成交链上暂时失败（FAILED）的单按成交算，不再当成没成交、重挂这一场；因余额不足被交易所撤掉的单不再当成"
                         "别处成批撤单而暂停；同一场的单被网页单独撤掉，和旧交易所一样算一次失败（3 次后这一场不再挂）；没成交的场直接记 0。"
                         "交易所提前很久广播的场次照常等开放后的固定秒数，出错后的等待不被广播打断；判为没发出的单每轮最多撤 50 张；"
                         "补找回成交重新结算时，领过的奖不再领第二次"),
    ("2026-12-16 10:22", "NEX：链上暂时失败的成交在每种读法里都按成交算；结算时读不到成交记录就退避重读，3 次读不到标「未核实」；因余额不足被成批"
                         "撤掉的单一起判断，不再当成别处撤单而暂停；授权不足和余额不足分开；结果认 settled，没有裁决状态不按平局结算。"
                         "撤单：挂单列表里没了的单到点一直撤到交易所答复；退出、🛑、切模拟盘按限速分批撤，答复马上记；过期的单 2 分钟撤一次；"
                         "风控撤回不再撤掉买满那边的配对单。启动后核对账户之前不撤不关"),
    ("2026-12-16 11:29", "新市场可选（默认不挂）：ZEC 5 分钟、15 分钟，黄金、白银、WTI 原油、天然气、美国 500、工业 30、科技 100、"
                         "日本 225、韩国 200 和九只美股的 15 分钟、1 小时。有交易时段的市场只等昨天同一时刻有场次的那一场，休市的场 10 分钟才问一次；"
                         "交易所广播了、扫描还没找到的场马上读，读到就挂"),
    ("2026-12-17 14:30", "发出前再查一次撤单时间和风控：到点或风控触发时排队的单不再发出。快速轮询只问快上新的市场，其余 5 秒一次，"
                         "同时最多 8 个请求（59 个市场每 10 秒约 1180 次请求降到约 136 次）。余额不足的拒单按交易所报的余额判断是不是按整个账户核对。"
                         "下单超时的那一档等原单有答复再重挂。磁盘满时照常启动：暂停新挂、撤单照常，腾出空间后自动恢复"),
    ("2026-12-17 16:25", "改撤单时间（包括复盘的一键改）不再把挂着的单撤掉重挂，保住排队位置：照新时间撤，挂着的单按原来的到期时间兜底，"
                         "新挂的单用新的到期时间。刚开放、刚广播的市场第一档排在发送队列最前，下单的全忙时另开一个马上挂；"
                         "交易所还没确认的市场单独发一个请求，整批被拒时先重发已确认的"),
    ("2026-12-18 00:57", "改撤单时间后留着的单按原来的到期时间离开盘口时，算到期，不再当成在别处被撤（之前 3 场就会暂停并撤掉全部挂单），"
                         "也不再报本机时钟慢；撤单没确认的单在「待处理」里一直列到它自己的到期时间"),
    ("2026-12-18 01:37", "超时的下单读完成交才重挂这一档（以前撤单一答复就重挂，已成交的会再买一遍）；退出时先丢掉签好名没发的单；"
                         "暂停、退出时发单前再拦一次；余额拒单里的数字按数字本身判断单位；没挂上的单不算进余额需求；"
                         "交易所时间突然跳 10 秒以上要再对一次才采用；一个请求出错只算它自己的单"),
)
GTD_MIN_AHEAD_S = 180    # the CLOB rejects a GTD expiration less than 3 minutes away
GTD_THRESHOLD_S = 60     # ...and expires an order one minute before its stated expiration
ENTRY_MARGIN_S = 30      # extra room for latency and clock skew on the stated expiration of a late placement


class ConfigError(ValueError):
    """A setting that cannot be used; the message names the variable."""


class OverridesUnreadable(ConfigError):
    """The page's saved settings could not be read (a damaged file, not a {"env": {...}} one): the file is set aside
    and the bot starts paused, not on the environment's values in their place (audit 12-07: it started on them without
    a word, the page's markets, prices and risk limits gone)."""


@dataclass(frozen=True)
class Level:
    price: D   # dollars a share (0.49)
    shares: D

    @property
    def usd(self) -> D:
        return self.price * self.shares

    def label(self) -> str:
        return f"{cents(self.price)}¢×{fmt_num(self.shares)}"


@dataclass(frozen=True)
class Settings:
    live: bool = False
    coins: tuple[str, ...] = COINS
    levels: tuple[Level, ...] = (Level(D("0.49"), D("10")),)
    ahead_s: int = 1440 * 60           # quote the windows starting within this (24 h: every published window)
    deep_ahead_s: int = 0              # the deeper levels only within this of the start (0 = like the first)
    cancel_s: int = 60                 # cancel this long before the start
    expiry_s: int = 30                 # the orders expire (GTD) this long before the start: the backstop of the cancel
    entry_s: int = 300                 # no new order this close to the start
    open_delay_s: float | None = None  # a market just seen open: its first order this long after (None: by its version,
                                       # the engine's OPEN_SETTLE_V2_S / OPEN_SETTLE_S; PREOPEN_OPEN_DELAY_SECONDS)
    open_push: bool = True             # ...or the moment Polymarket announces the market on its public feed, if that
                                       # comes first (PREOPEN_OPEN_PUSH; off: the wait above alone)
    max_open_usd: D = D("0")           # the bot's own resting orders in all at most this (0 = no cap; markets don't share)
    max_exposure_usd: D = D("0")       # the worst case of the unsettled positions (one-sided fills) at most this (0 = off)
    max_daily_loss_usd: D = D("0")     # today's settled loss at most this, then no new quote until Beijing midnight (0 = off)
    key_exclusive: bool = False        # on: the API key is the bot's alone (market sweeps and cancel-all may be used)
    weekend: bool = True               # off = no window starting Sat 00:00 - Mon 08:00 Beijing time
    weekend_coins: tuple[str, ...] = ()  # weekend off but these coins' markets quoted all the same (PREOPEN_WEEKEND=btc)
    max_attempts: int = 3              # a window level quoted at most this often after failures of its own
    poll_s: float = 5.0                # discovery poll
    fast_poll_s: float = 0.5           # ...around an expected listing (each coin's next window by the direct path)
    snapshot_s: float = 10.0           # the account snapshot (open orders) at least this often
    order_rate: float = 30.0           # local order-token bucket (Standard tier: 40/s, burst 60)
    order_burst: int = 50
    cancel_rate: float = 60.0          # local cancel-token bucket (Standard tier: 80/s, burst 120)
    cancel_burst: int = 100
    workers: int = 8                   # placement workers (the seven coins list together: all placed at once)
    auto_redeem: bool = True
    cancel_on_exit: bool = False       # a stop leaves the orders resting (they expire on their own); on = withdraw them
    paper_balance: D = D("1000")
    db_path: str = "data/preopen.sqlite3"
    publish_lead_s: int = 86400 - 450  # a window is listed about this long before its start (learned from listings)
    private_key: str = field(default="", repr=False)
    wallet: str = ""
    relayer_key: str = field(default="", repr=False)
    relayer_address: str = ""
    clob_key: str = field(default="", repr=False)
    clob_secret: str = field(default="", repr=False)
    clob_passphrase: str = field(default="", repr=False)
    telegram_token: str = field(default="", repr=False)
    telegram_chat: str = ""
    telegram_admins: tuple[str, ...] = ()   # the Telegram user ids whose commands and buttons are obeyed
    web_key: str = field(default="", repr=False)                  # the web console's password (WEB_KEY); Telegram's Mini App signs in without it
    web_port: int = 0                  # the console listens here (Railway's PORT); 0 = no console
    web_url: str = ""                  # the console's public https address (WEB_URL, else Railway's RAILWAY_PUBLIC_DOMAIN)
    log_level: str = "INFO"
    notes: tuple[str, ...] = field(default=())  # warnings found while reading the settings
    market_settings: dict[str, dict[str, str]] = field(default_factory=dict, compare=False)   # PREOPEN_MARKET_SETTINGS
    per_market: dict[str, "Settings"] = field(default_factory=dict, repr=False, compare=False)  # each one's own, worked out

    def for_market(self, key: str) -> "Settings":
        """The settings a market trades by: its own strategy where it has one (PREOPEN_MARKET_SETTINGS), else these."""
        return self.per_market.get(key, self)

    def own_text(self, key: str) -> str:
        """A market's own strategy, as the operator reads it (what differs from these, the global settings)."""
        m, g = self.for_market(key), self
        parts = [f"每边 {m.levels_text()}" if m.levels != g.levels else "",
                 f"开场前 {m.ahead_s // 60} 分钟内" if m.ahead_s != g.ahead_s else "",
                 f"深档开场前 {m.deep_ahead_s // 60} 分钟内" if m.deep_ahead_s != g.deep_ahead_s else "",
                 f"开场前 {m.cancel_s} 秒撤单" if m.cancel_s != g.cancel_s else "",
                 f"{m.expiry_s} 秒到期" if m.expiry_s != g.expiry_s else "",
                 f"{m.entry_s} 秒内不新挂" if m.entry_s != g.entry_s else "",
                 m.open_delay_text() if m.open_delay_s != g.open_delay_s else "",
                 ("周末也挂" if m.quotes_weekend(key) else "周末不挂") if m.quotes_weekend(key) != g.quotes_weekend(key) else ""]
        return "，".join(x for x in parts if x) or "现在和全局一样（是单独设的：以后改全局，它不跟着变）"

    def open_delay_text(self) -> str:
        """When a market's first order goes after it opens, as the operator reads it."""
        return ("开放后自动等（" + OPEN_DELAY_AUTO + "）再发第一张单" if self.open_delay_s is None
                else f"开放后 {fmt_num(D(str(self.open_delay_s)))} 秒发第一张单")

    def quotes_weekend(self, key: str = "") -> bool:
        """Whether a market's windows starting on the weekend are quoted: the weekend on, or (PREOPEN_WEEKEND=btc) the
        market's coin one of those named. Asked of the market's settings (for_market), which carry the global rule
        unless the market set its own on/off."""
        return self.weekend or (bool(key) and key.split(":", 1)[0] in self.weekend_coins)

    def weekend_text(self) -> str:
        """The weekend rule as the status says it after the times ("" when the weekend is quoted)."""
        if self.weekend:
            return ""
        return f"；周末只挂 {'、'.join(c.upper() for c in self.weekend_coins)}" if self.weekend_coins else "；周末不挂"

    @property
    def first(self) -> Level:
        return self.levels[0]

    @property
    def window_usd(self) -> D:
        """A window's full reservation: every level, both sides."""
        return 2 * sum((lv.usd for lv in self.levels), D(0))

    def mode(self) -> str:
        return "实盘" if self.live else "模拟（不下真实单）"

    @property
    def ledger_path(self) -> str:
        """The paper mode keeps its records apart (…/preopen.paper.sqlite3): a live start never takes paper orders over."""
        if self.live or self.db_path == ":memory:":
            return self.db_path
        p = Path(self.db_path)
        return str(p.with_name(p.stem + ".paper" + (p.suffix or ".sqlite3")))

    def levels_text(self) -> str:
        """49¢×10、48～40¢×20（9 档）: a run of three or more levels 1¢ apart with the same shares said once."""
        out = []
        for run in level_runs(self.levels):
            if len(run) >= 3:
                out.append(f"{cents(run[0].price)}～{cents(run[-1].price)}¢×{fmt_num(run[0].shares)}（{len(run)} 档）")
            else:
                out += [lv.label() for lv in run]
        return "、".join(out)


def cents(price: D) -> str:
    return fmt_num(price * 100)


def fmt_num(value: D | float | int) -> str:
    d = D(str(value)).normalize()
    text = format(d, "f")
    return text


def parse_bool(name: str, raw: str | None, default: bool) -> bool:
    if raw is None or raw.strip() == "":
        return default
    value = raw.strip().lower()
    if value in {"1", "on", "true", "yes", "y"}:
        return True
    if value in {"0", "off", "false", "no", "n"}:
        return False
    raise ConfigError(f"{name}={raw!r}：只能是 on / off")


def parse_weekend(raw: str | None) -> tuple[bool, tuple[str, ...]]:
    """PREOPEN_WEEKEND: on (the weekend quoted), off (not), or coins (btc; btc,eth): on the weekend, those coins'
    markets alone (every length)."""
    if raw is None or not raw.strip():
        return True, ()
    value = raw.strip().lower()
    if value in {"1", "on", "true", "yes", "y"}:
        return True, ()
    if value in {"0", "off", "false", "no", "n"}:
        return False, ()
    coins = tuple(dict.fromkeys(c.strip() for c in value.replace("，", ",").split(",") if c.strip()))
    if not coins or any(c not in ASSETS for c in coins):
        raise ConfigError(f"PREOPEN_WEEKEND={raw!r}：只能是 on、off，或者周末只挂的币（如 btc，几个用逗号隔开）")
    return False, coins


def parse_decimal(name: str, raw: str | None, default: D, lo: D | None = None, hi: D | None = None) -> D:
    if raw is None or raw.strip() == "":
        return default
    try:
        value = D(raw.strip())
    except InvalidOperation as error:
        raise ConfigError(f"{name}={raw!r}：不是数字") from error
    # a number of any size refused before it is compared or rounded (audit 12-08: 1e999999 held the page up)
    if not value.is_finite() or not -40 <= value.adjusted() <= 40 \
            or (lo is not None and value < lo) or (hi is not None and value > hi):
        raise ConfigError(f"{name}={raw[:40]!r}：范围 {lo}～{hi}")
    return value


def parse_int(name: str, raw: str | None, default: int, lo: int, hi: int) -> int:
    value = parse_decimal(name, raw, D(default), D(lo), D(hi))
    if value != value.to_integral_value():
        raise ConfigError(f"{name}={raw!r}：要整数")
    return int(value)


KINDS = ("5m", "15m", "1h")   # the market lengths (markets.KINDS has their seconds)
KIND_CN = {"5m": "5分钟", "15m": "15分钟", "1h": "1小时"}


def market_key(part: str) -> str:
    """One market as written in PREOPEN_MARKETS -> its key: btc / btc:5m / btc-5m -> btc (5 minutes, as always);
    btc:15m / btc-15m / btc15m -> btc:15m; btc:1h / btc-1h / btc1h / btc:60m -> btc:1h."""
    m = re.fullmatch(r"([a-z0-9]{2,12}?)(?:[:\-_]?(5m|15m|1h|60m))?(?:-updown)?", part.strip().lower())
    if not m:
        raise ConfigError(f"PREOPEN_MARKETS 里的 {part!r} 不是市场（如 btc、btc:15m、eth:1h）")
    coin, kind = m.group(1), {"60m": "1h"}.get(m.group(2) or "", m.group(2) or "")
    kind = kind or bare_kind(coin)
    return coin if kind == "5m" else f"{coin}:{kind}"


def bare_kind(coin: str) -> str:
    """The length a family named alone means: 5 minutes (btc, as always), or the shortest it has when it has none of
    5 minutes (xau -> xau:15m: no 5-minute gold market is listed)."""
    asset = ASSETS.get(coin)
    return "5m" if asset is None or "5m" in asset.kinds else asset.kinds[0]


def market_label(key: str) -> str:
    coin, _, kind = key.partition(":")
    return (ASSETS[coin].name if coin in ASSETS else coin.upper()) + ("" if not kind else f" {KIND_CN.get(kind, kind)}")


def parse_coins(raw: str | None) -> tuple[str, ...]:
    """PREOPEN_MARKETS: all (the seven coins' 5-minute markets, as always), none, or a comma list of markets: btc (its
    5-minute market), btc:15m, btc:1h, zec, xau:15m, nvda:1h ... A market outside KNOWN_MARKETS is allowed (its
    <asset>-updown-<length>-<start> markets are looked for the same way) but noted."""
    if raw is None or raw.strip() == "" or raw.strip().lower() == "all":
        return COINS
    if raw.strip().lower() == "none":
        return ()
    coins: list[str] = []
    for part in re.split(r"[,\s]+", raw.strip().lower()):
        if not part:
            continue
        key = market_key(part)
        if key not in coins:
            coins.append(key)
    return tuple(coins)


# what each market may have of its own (PREOPEN_MARKET_SETTINGS): the strategy; the money, the limits and the rest
# stay the account's
MARKET_KEYS = ("PREOPEN_PRICE_CENTS", "PREOPEN_SHARES", "PREOPEN_LEVELS", "PREOPEN_AHEAD_MINUTES", "PREOPEN_DEEP_AHEAD_MINUTES",
               "PREOPEN_CANCEL_SECONDS", "PREOPEN_EXPIRY_SECONDS", "PREOPEN_ENTRY_SECONDS", "PREOPEN_WEEKEND",
               "PREOPEN_OPEN_DELAY_SECONDS")
# a market's own value that may be empty: only the first level; the wait by the market's version. Any other emptied is
# "follow the global one" (Console.change_market)
MARKET_EMPTY_OWN = ("PREOPEN_LEVELS", "PREOPEN_OPEN_DELAY_SECONDS")
OPEN_DELAY_AUTO = "V2 市场 3 秒、旧市场 0.6 秒"   # PREOPEN_OPEN_DELAY_SECONDS empty: the engine's OPEN_SETTLE_V2_S / OPEN_SETTLE_S
OPEN_DELAY_MAX_S = 10


def parse_market_settings(raw: str | None) -> dict[str, dict[str, str]]:
    """PREOPEN_MARKET_SETTINGS: {"btc:15m": {"PREOPEN_PRICE_CENTS": "45", "PREOPEN_CANCEL_SECONDS": "120"}, ...} — a
    market's own values of the strategy's settings (MARKET_KEYS); what a market does not set follows the global one."""
    if raw is None or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError as error:
        raise ConfigError(f"PREOPEN_MARKET_SETTINGS 不是 JSON：{error}") from None
    except RecursionError:   # nested past the parser's depth: a refusal too, not an exit (audit 12-09)
        raise ConfigError("PREOPEN_MARKET_SETTINGS 套得太深，不是 {市场: {变量: 值}}") from None
    if not isinstance(data, dict):
        raise ConfigError("PREOPEN_MARKET_SETTINGS 要是 {市场: {变量: 值}}")
    out: dict[str, dict[str, str]] = {}
    for market, values in data.items():
        key = market_key(str(market))
        if not isinstance(values, dict):
            raise ConfigError(f"PREOPEN_MARKET_SETTINGS 里 {market} 的值要是 {{变量: 值}}")
        bad = [k for k in values if k not in MARKET_KEYS]
        if bad:
            raise ConfigError(f"{market_label(key)} 不能单独设置 {','.join(bad)}（能单独设置的：价格、份数、深档、提前多久挂、撤单/到期/新挂截止、周末、开放后几秒发第一张单）")
        # empty is "follow the global one" (but where empty is a value of its own), wherever it was written so: the
        # page of 12-07 drops it, an older page, the variable or the generic setter kept it (audit 12-08: the market
        # then took the built-in default, not the global one)
        own = {k: str(v).strip() for k, v in values.items() if str(v).strip() or k in MARKET_EMPTY_OWN}
        if own:
            out[key] = own
    return out


def parse_strategy(g: Any) -> dict[str, Any]:
    """The strategy's settings (MARKET_KEYS) from the variables, with the rules that tie them: the global ones, and a
    market's own (its values over the global ones) checked by the same rules."""
    levels = parse_levels(g("PREOPEN_PRICE_CENTS"), g("PREOPEN_SHARES"), g("PREOPEN_LEVELS"))
    ahead_min = parse_int("PREOPEN_AHEAD_MINUTES", g("PREOPEN_AHEAD_MINUTES"), 1440, 10, 1500)
    deep_min = parse_int("PREOPEN_DEEP_AHEAD_MINUTES", g("PREOPEN_DEEP_AHEAD_MINUTES"), 0, 0, 1500)
    expiry_s = parse_int("PREOPEN_EXPIRY_SECONDS", g("PREOPEN_EXPIRY_SECONDS"), 30, 0, 3600)
    cancel_s = parse_int("PREOPEN_CANCEL_SECONDS", g("PREOPEN_CANCEL_SECONDS"), 60, 1, 3600)
    entry_s = parse_int("PREOPEN_ENTRY_SECONDS", g("PREOPEN_ENTRY_SECONDS"), 300, 60, 6 * 3600)
    if cancel_s < expiry_s + CANCEL_GAP_MIN_S:
        raise ConfigError(f"PREOPEN_CANCEL_SECONDS={cancel_s} 要比 PREOPEN_EXPIRY_SECONDS={expiry_s} 至少多 {CANCEL_GAP_MIN_S} 秒"
                          "（先撤单，到期兜底）")
    need = expiry_s + GTD_MIN_AHEAD_S - GTD_THRESHOLD_S + ENTRY_MARGIN_S
    if entry_s < need:
        raise ConfigError(f"PREOPEN_ENTRY_SECONDS={entry_s} 至少要 {need}：GTD 到期时间必须在下单 3 分钟以后（到期 {expiry_s} 秒 + 120 + 余量 30）")
    if entry_s < cancel_s + 60:
        raise ConfigError(f"PREOPEN_ENTRY_SECONDS={entry_s} 要比 PREOPEN_CANCEL_SECONDS={cancel_s} 至少多 60 秒")
    if ahead_min * 60 <= entry_s + 300:
        raise ConfigError(f"PREOPEN_AHEAD_MINUTES={ahead_min} 太小：要大于新单截止（{entry_s} 秒）再加 5 分钟")
    weekend, weekend_coins = parse_weekend(g("PREOPEN_WEEKEND"))
    return {"levels": levels, "ahead_s": ahead_min * 60, "deep_ahead_s": deep_min * 60, "cancel_s": cancel_s,
            "expiry_s": expiry_s, "entry_s": entry_s, "weekend": weekend, "weekend_coins": weekend_coins,
            "open_delay_s": parse_open_delay(g("PREOPEN_OPEN_DELAY_SECONDS"))}


def parse_open_delay(raw: str | None) -> float | None:
    """PREOPEN_OPEN_DELAY_SECONDS: how long after a market is seen open its first order goes. Empty (or auto): by the
    market's version (OPEN_DELAY_AUTO); else 0-10 seconds, to a tenth (the opening is asked about every 0.2 s)."""
    if raw is None or raw.strip().lower() in ("", "auto", "自动"):
        return None
    value = parse_decimal("PREOPEN_OPEN_DELAY_SECONDS", raw, D(0), D(0), D(OPEN_DELAY_MAX_S))
    if value != value.quantize(D("0.1")):
        raise ConfigError(f"PREOPEN_OPEN_DELAY_SECONDS={raw!r}：最多一位小数（如 0.3）")
    return float(value)


LEVEL_PART = re.compile(r"(\d+(?:\.\d+)?)(?:[-~～](\d+(?:\.\d+)?))?[x×*](\d+(?:\.\d+)?)")
LEVELS_MAX_CHARS = 1000   # PREOPEN_LEVELS as written: 19 deeper levels take far fewer (audit 12-09: no cap, and a long run of
                          # spaces took quadratic time at every parse, the trading loop waiting)


def level_parts(raw: str | None) -> list[tuple[D, D, str]]:
    """PREOPEN_LEVELS as written: each deeper level's (price in cents, shares, the part it came from), in order. A part
    is 价格x份数 (48x20) or a run of levels 1¢ apart, each the same shares (48-40x20: 48¢ down to 40¢, nine levels);
    parts are separated by commas (or ，、; or spaces)."""
    out: list[tuple[D, D, str]] = []
    text = (raw or "").strip().lower()
    if len(text) > LEVELS_MAX_CHARS:
        raise ConfigError(f"PREOPEN_LEVELS 太长（{len(text)} 个字符，最多 {LEVELS_MAX_CHARS}）")
    text = re.sub(r" ?([-~～x×*]) ?", r"\1", re.sub(r"\s+", " ", text))   # 48 - 40 x 20 as 48-40x20, in linear time
    for part in re.split(r"[,，、;；\s]+", text):
        if not part:
            continue
        m = LEVEL_PART.fullmatch(part)
        if not m:
            raise ConfigError(f"PREOPEN_LEVELS 里的 {part[:40]!r}：格式是 价格x份数，如 48x20；连续每 1¢ 一档可以写成 48-40x20")
        top = parse_decimal("PREOPEN_LEVELS", m.group(1), D(0), D("0.1"), D("50"))
        shares = parse_decimal("PREOPEN_LEVELS", m.group(3), D(0), MIN_SHARES, D("100000"))
        if m.group(2) is None:
            run = [top]
        else:
            low = parse_decimal("PREOPEN_LEVELS", m.group(2), D(0), D("0.1"), D("50"))
            top, low = max(top, low), min(top, low)
            if (top - low) != (top - low).to_integral_value():
                raise ConfigError(f"PREOPEN_LEVELS 里的 {part}：每 1¢ 一档，两头要差整数个 1¢（如 48-40、48.5-45.5）")
            run = [top - k for k in range(int(top - low) + 1)]
        if len(out) + len(run) > MAX_LEVELS - 1:
            raise ConfigError(f"PREOPEN_LEVELS：第一档外最多再 {MAX_LEVELS - 1} 档（写了 {len(out) + len(run)} 档以上）")
        out += [(price, shares, part) for price in run]
    return out


def level_runs(levels: tuple[Level, ...] | list[Level]) -> list[list[Level]]:
    """Levels in runs: consecutive ones 1¢ apart with the same shares together (how 48-40x20 was written)."""
    runs: list[list[Level]] = []
    for lv in levels:
        if runs and lv.shares == runs[-1][-1].shares and runs[-1][-1].price - lv.price == D("0.01"):
            runs[-1].append(lv)
        else:
            runs.append([lv])
    return runs


def levels_value(levels: tuple[Level, ...] | list[Level]) -> str:
    """Deeper levels as PREOPEN_LEVELS is written: three or more 1¢ apart with the same shares as one run (48-40x20)."""
    parts = []
    for run in level_runs(levels):
        if len(run) >= 3:
            parts.append(f"{fmt_num(run[0].price * 100)}-{fmt_num(run[-1].price * 100)}x{fmt_num(run[0].shares)}")
        else:
            parts += [f"{fmt_num(x.price * 100)}x{fmt_num(x.shares)}" for x in run]
    return ",".join(parts)


def same_value(name: str, a: str, b: str) -> bool:
    """Two values of a setting as written, the same setting: PREOPEN_LEVELS the same levels however written (48-46x20,
    48x20,47x20,46x20), so a change of how it is shown is not taken for a change of the setting; PREOPEN_MARKET_SETTINGS
    the same markets with the same values, each compared so (audit 12-09: compared as text, a market's own levels
    saved as the page shows them were a change, and the review's 上次更新起 began there)."""
    if a == b:
        return True
    if name == "PREOPEN_MARKET_SETTINGS":
        try:
            x, y = json.loads(a or "{}"), json.loads(b or "{}")
        except (ValueError, RecursionError):
            return False
        if not isinstance(x, dict) or not isinstance(y, dict) or x.keys() != y.keys():
            return False
        return all(isinstance(x[m], dict) and isinstance(y[m], dict) and x[m].keys() == y[m].keys()
                   and all(same_value(k, str(x[m][k]), str(y[m][k])) for k in x[m]) for m in x)
    if name != "PREOPEN_LEVELS":
        return False
    try:
        return [(p, n) for p, n, _ in level_parts(a)] == [(p, n) for p, n, _ in level_parts(b)]
    except ConfigError:
        return False


def parse_levels(price_raw: str | None, shares_raw: str | None, levels_raw: str | None) -> tuple[Level, ...]:
    """The first level (PREOPEN_PRICE_CENTS × PREOPEN_SHARES) and the deeper ones (PREOPEN_LEVELS=48x20,47x40, or a run
    48-40x20), the prices strictly falling, at most MAX_LEVELS in all. A price above 50¢ is refused: both sides filled
    would cost more than the $1 they pay."""
    price = parse_decimal("PREOPEN_PRICE_CENTS", price_raw, D("49"), D("0.1"), D("50")) / 100
    shares = parse_decimal("PREOPEN_SHARES", shares_raw, D("10"), MIN_SHARES, D("100000"))
    levels = [Level(price, shares)]
    for at, size, part in level_parts(levels_raw):
        lv = Level(at / 100, size)
        if lv.price >= levels[-1].price:
            raise ConfigError(f"PREOPEN_LEVELS：{part} 的价格要低于上一档（{cents(levels[-1].price)}¢）")
        levels.append(lv)
    for lv in levels:
        if lv.shares != lv.shares.quantize(D("0.01")):
            raise ConfigError(f"份数 {lv.shares} 最多两位小数")
        if lv.price != lv.price.quantize(D("0.0001")):
            raise ConfigError(f"价格 {cents(lv.price)}¢ 太细")
    return tuple(levels)


LADDER_MAX_CHARS = 2000   # a whole ladder pasted (a market's card, 价格和份数): 20 levels take a tenth of it, a spreadsheet's too
# the page's preview of a whole ladder reads it by these (ladder_levels' rules; on PREOPEN_LEVELS and on the markets' card)
LADDER_FORM = {"max": MAX_LEVELS, "min_shares": float(MIN_SHARES), "max_shares": 100000, "max_cents": 50, "min_cents": 0.1,
               "max_chars": LADDER_MAX_CHARS}


def ladder_number(text: str) -> D:
    value = D(text)
    if not value.is_finite() or not -40 <= value.adjusted() <= 40:   # a number of any size refused (as parse_decimal)
        raise ConfigError(f"「{text[:20]}」不是正常的数字")
    return value


def ladder_levels(raw: str | None) -> tuple[list[tuple[D, D]], list[str]]:
    """A whole ladder as the operator pastes it on a market's card or on 价格和份数 (12-17: "我输入 47x19,46x24,45x25,…
    就不用一个个输入第一个档，深档了"): (price in cents, shares) of every level, the highest price first (the first level, then the
    deeper ones), and what was read otherwise than written. A level is 价格x份数 (47x19; 47×19, 47*19, 47X19,
    47¢×19份, 47 x 19 alike) or a run 1¢ apart of the same shares (48-40x20); levels are separated by commas, 、, ; or
    new lines, and a line of two numbers alone is one level (a spreadsheet's price and shares columns: "47<tab>19").
    Prices all under 1 are dollars (0.47 = 47¢, as Polymarket shows them). In any order: sorted, a price twice
    refused. In linear time (spaces collapsed before any pattern that could backtrack over them: audit 12-09). The
    page's parseLadder reads it the same way for its preview; the levels' own rules are parse_levels' (ladder_values)."""
    text = unicodedata.normalize("NFKC", str(raw or "")).lower()   # full-width digits and signs as plain ones
    if len(text) > LADDER_MAX_CHARS:
        raise ConfigError(f"太长（{len(text)} 个字符，最多 {LADDER_MAX_CHARS}）")
    text = re.sub(r"(\d) ?(?:¢|c|美分)", r"\1", re.sub(r"[^\S\r\n]+", " ", text)).replace("份", "").replace("$", "")
    parts: list[tuple[str, str | None, str, str]] = []   # (price, the run's other end or None, shares, as written)
    for line in re.split(r"[\r\n]+", text):
        line = line.strip(",;、 ")
        if not line:
            continue
        two = re.fullmatch(r"(\d+(?:\.\d+)?) (\d+(?:\.\d+)?)", line)
        if two:
            parts.append((two.group(1), None, two.group(2), line))
            continue
        for part in re.split(r"[,;、 ]+", re.sub(r" ?([-~～x×*]) ?", r"\1", line)):
            if not part:
                continue
            m = LEVEL_PART.fullmatch(part)
            if not m:
                raise ConfigError(f"「{part[:20]}」认不出：每档写 价格x份数，如 47x19；连续每 1¢ 一档可以写成 48-40x20")
            parts.append((m.group(1), m.group(2), m.group(3), part))
    if not parts:
        raise ConfigError("没有档位：每档写 价格x份数，如 47x19,46x24")
    dollars = all(ladder_number(v) < 1 for top, low, _, _ in parts for v in (top, low) if v is not None)
    scale = D(100) if dollars else D(1)
    levels: list[tuple[D, D]] = []
    for top, low, shares_text, part in parts:
        hi, shares = ladder_number(top) * scale, ladder_number(shares_text)
        lo = hi if low is None else ladder_number(low) * scale
        hi, lo = max(hi, lo), min(hi, lo)
        if hi - lo != (hi - lo).to_integral_value():
            raise ConfigError(f"「{part}」：每 1¢ 一档，两头要差整数个 1¢（如 48-40x20）")
        if len(levels) + int(min(hi - lo, MAX_LEVELS)) + 1 > MAX_LEVELS:   # counted before a run is built
            raise ConfigError(f"最多 {MAX_LEVELS} 档（第一档加 {MAX_LEVELS - 1} 个深档），写了 {MAX_LEVELS} 档以上")
        levels += [(hi - k, shares) for k in range(int(hi - lo) + 1)]
    ordered = sorted(levels, key=lambda lv: -lv[0])
    notes = (["价格按美元读（0.47 = 47¢）"] if dollars else []) + (["已按价格从高到低排好"] if ordered != levels else [])
    for (price, shares), (before, _) in zip(ordered, [(None, None)] + ordered):
        if price == before:
            raise ConfigError(f"价格 {fmt_num(price)}¢ 写了两次")
        if price > 50:
            raise ConfigError(f"价格 {fmt_num(price)}¢ 超过 50¢（两边都成交就亏）")
        if price < D("0.1"):
            raise ConfigError(f"价格 {fmt_num(price)}¢ 太低（最低 0.1¢）")
        if not MIN_SHARES <= shares <= 100000:
            raise ConfigError(f"{fmt_num(price)}¢ 那档 {fmt_num(shares)} 份：每档 {fmt_num(MIN_SHARES)}～100000 份（Polymarket 最少 {fmt_num(MIN_SHARES)} 份）")
    return ordered, notes


def ladder_values(raw: str | None) -> tuple[dict[str, str], str, list[str]]:
    """A whole ladder (ladder_levels) as the three settings it sets: the first level's price and shares, the deeper
    levels (PREOPEN_LEVELS as written: runs of three or more as 48-46x20; none left = only the first level), checked by
    parse_levels; with the ladder as it reads now (47x19,46x24,...) and what was read otherwise than written."""
    levels, notes = ladder_levels(raw)
    lv = [Level(price / 100, shares) for price, shares in levels]
    values = {"PREOPEN_PRICE_CENTS": fmt_num(levels[0][0]), "PREOPEN_SHARES": fmt_num(levels[0][1]),
              "PREOPEN_LEVELS": levels_value(lv[1:])}
    parse_levels(values["PREOPEN_PRICE_CENTS"], values["PREOPEN_SHARES"], values["PREOPEN_LEVELS"])
    return values, levels_value(lv), notes


def parse_admins(raw: str | None, chat: str) -> tuple[str, ...]:
    """TELEGRAM_ADMIN_IDS: the user ids allowed to command the bot (comma or space separated). Unset, the private chat's
    id (TELEGRAM_CHAT_ID of a private chat is its user's id); a group's id (negative) names no user."""
    ids: list[str] = []
    for part in re.split(r"[,\s]+", (raw or "").strip()):
        if not part:
            continue
        if not re.fullmatch(r"[1-9]\d{0,15}", part):
            raise ConfigError(f"TELEGRAM_ADMIN_IDS 里的 {part!r} 不是 Telegram 用户 ID（正整数，可以问 @userinfobot）")
        if part not in ids:
            ids.append(part)
    if not ids and re.fullmatch(r"[1-9]\d{0,15}", chat or ""):
        ids.append(chat)
    return tuple(ids)


def load_dotenv(path: str = ".env") -> None:
    """A local .env (KEY=VALUE lines) for running outside Railway; real environment variables win."""
    p = Path(path)
    if not p.is_file():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if value[:1] in ("'", '"') and value.find(value[0], 1) > 0:  # quoted: the quotes' inside, whole (a " #" in it
            value = value[1:value.find(value[0], 1)]                   # is part of the value; audit 11-27)
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        os.environ.setdefault(key, value)


def from_env(env: dict[str, str] | None = None) -> Settings:
    e = dict(os.environ if env is None else env)
    g = e.get
    notes: list[str] = []
    live = parse_bool("LIVE", g("LIVE"), False)
    coins = parse_coins(g("PREOPEN_MARKETS"))
    unknown = [c for c in coins if not known_market(c)]
    if unknown:
        notes.append(f"PREOPEN_MARKETS 里的 {','.join(unknown)} 不在已知的市场里（网页「挂哪些市场」列出的那些）："
                     "照样按 <名称>-updown-<时长>-<开始秒> 去找，交易所没有这个市场就一场也找不到")
    strategy = parse_strategy(g)
    levels = strategy["levels"]
    market_settings = parse_market_settings(g("PREOPEN_MARKET_SETTINGS"))
    private_key = (g("POLY_PRIVATE_KEY") or "").strip()
    wallet = (g("POLY_WALLET") or "").strip()
    if live and not private_key:
        raise ConfigError("LIVE=on 需要 POLY_PRIVATE_KEY（签名私钥）")
    if wallet and not re.fullmatch(r"0x[0-9a-fA-F]{40}", wallet):
        raise ConfigError("POLY_WALLET 要是 0x 开头的 40 位地址（Polymarket 个人资料里的钱包地址）")
    if live and not wallet:
        notes.append("没设 POLY_WALLET：用这把私钥的默认 Deposit Wallet。网页账户的钱包地址请填进 POLY_WALLET")
    clob = [(g(k) or "").strip() for k in ("POLY_API_KEY", "POLY_API_SECRET", "POLY_API_PASSPHRASE")]
    if any(clob) and not all(clob):
        raise ConfigError("POLY_API_KEY / POLY_API_SECRET / POLY_API_PASSPHRASE 要么都填、要么都不填（不填就用私钥派生）")
    relayer = [(g(k) or "").strip() for k in ("POLY_RELAYER_API_KEY", "POLY_RELAYER_API_KEY_ADDRESS")]
    if any(relayer) and not all(relayer):
        raise ConfigError("POLY_RELAYER_API_KEY 和 POLY_RELAYER_API_KEY_ADDRESS 要一起填")
    max_open = parse_decimal("PREOPEN_MAX_OPEN_USD", g("PREOPEN_MAX_OPEN_USD"), D("0"), D("0"), D("10000000"))
    max_exposure = parse_decimal("PREOPEN_MAX_EXPOSURE_USD", g("PREOPEN_MAX_EXPOSURE_USD"), D("0"), D("0"), D("10000000"))
    max_daily_loss = parse_decimal("PREOPEN_MAX_DAILY_LOSS_USD", g("PREOPEN_MAX_DAILY_LOSS_USD"), D("0"), D("0"), D("10000000"))
    telegram_chat = (g("TELEGRAM_CHAT_ID") or "").strip()
    telegram_admins = parse_admins(g("TELEGRAM_ADMIN_IDS"), telegram_chat)
    if (g("TELEGRAM_BOT_TOKEN") or "").strip() and telegram_chat and not telegram_admins:
        notes.append("TELEGRAM_CHAT_ID 是群组：要在 TELEGRAM_ADMIN_IDS 里写上管理员的用户 ID，Telegram 的命令、按钮和网页免密登录才会生效")
    web_key = (g("WEB_KEY") or g("WEB_CONTROL_KEY") or "").strip()
    if web_key and len(web_key) < 12:
        raise ConfigError("WEB_KEY 太短：至少 12 个字符（网页能暂停机器人、能看到余额）")
    web_port = parse_int("PORT", g("PORT"), 8080 if web_key else 0, 0, 65535)
    domain = (g("RAILWAY_PUBLIC_DOMAIN") or "").strip().strip("/")
    web_url = (g("WEB_URL") or "").strip().rstrip("/") or (f"https://{domain}" if domain else "")
    if web_url and not web_url.startswith("https://"):
        notes.append(f"WEB_URL={web_url} 不是 https：Telegram 的菜单按钮只能打开 https 网页")
    settings = Settings(
        live=live,
        coins=coins,
        **strategy,
        max_open_usd=max_open,
        max_exposure_usd=max_exposure,
        max_daily_loss_usd=max_daily_loss,
        key_exclusive=parse_bool("PREOPEN_KEY_EXCLUSIVE", g("PREOPEN_KEY_EXCLUSIVE"), False),
        max_attempts=parse_int("PREOPEN_MAX_ATTEMPTS", g("PREOPEN_MAX_ATTEMPTS"), 3, 1, 20),
        poll_s=float(parse_decimal("PREOPEN_POLL_SECONDS", g("PREOPEN_POLL_SECONDS"), D("5"), D("1"), D("120"))),
        fast_poll_s=float(parse_decimal("PREOPEN_FAST_POLL_SECONDS", g("PREOPEN_FAST_POLL_SECONDS"), D("0.5"), D("0.2"), D("10"))),
        snapshot_s=float(parse_decimal("PREOPEN_SNAPSHOT_SECONDS", g("PREOPEN_SNAPSHOT_SECONDS"), D("10"), D("2"), D("300"))),
        order_rate=float(parse_decimal("PREOPEN_ORDER_RATE", g("PREOPEN_ORDER_RATE"), D("30"), D("1"), D("1000"))),
        order_burst=parse_int("PREOPEN_ORDER_BURST", g("PREOPEN_ORDER_BURST"), 50, 15, 2000),
        cancel_rate=float(parse_decimal("PREOPEN_CANCEL_RATE", g("PREOPEN_CANCEL_RATE"), D("60"), D("1"), D("2000"))),
        cancel_burst=parse_int("PREOPEN_CANCEL_BURST", g("PREOPEN_CANCEL_BURST"), 100, 10, 4000),
        workers=parse_int("PREOPEN_WORKERS", g("PREOPEN_WORKERS"), 8, 1, 16),
        auto_redeem=parse_bool("PREOPEN_AUTO_REDEEM", g("PREOPEN_AUTO_REDEEM"), True),
        cancel_on_exit=parse_bool("PREOPEN_CANCEL_ON_EXIT", g("PREOPEN_CANCEL_ON_EXIT"), False),
        open_push=parse_bool("PREOPEN_OPEN_PUSH", g("PREOPEN_OPEN_PUSH"), True),
        paper_balance=parse_decimal("PAPER_BALANCE_USD", g("PAPER_BALANCE_USD"), D("1000"), D("0"), D("100000000")),
        db_path=(g("PREOPEN_DB") or "data/preopen.sqlite3").strip(),
        private_key=private_key,
        wallet=wallet,
        relayer_key=relayer[0],
        relayer_address=relayer[1],
        clob_key=clob[0],
        clob_secret=clob[1],
        clob_passphrase=clob[2],
        telegram_token=(g("TELEGRAM_BOT_TOKEN") or "").strip(),
        telegram_chat=telegram_chat,
        telegram_admins=telegram_admins,
        web_key=web_key,
        web_port=web_port,
        web_url=web_url,
        log_level=(g("LOG_LEVEL") or "INFO").strip().upper(),
        notes=tuple(notes),
    )
    per_market: dict[str, Settings] = {}
    for key, values in market_settings.items():  # a market's own strategy: its values over the global ones, same rules
        try:
            if "PREOPEN_WEEKEND" in values and parse_weekend(values["PREOPEN_WEEKEND"])[1]:
                raise ConfigError("周末只能 on 或 off（只挂哪些币是全局设置）")
            own = parse_strategy({**e, **values}.get)
        except ConfigError as error:
            raise ConfigError(f"{market_label(key)} 的单独设置：{error}") from None
        per_market[key] = replace(settings, **own)
    settings = replace(settings, market_settings=market_settings, per_market=per_market)
    most = max(len(m.levels) for m in [settings, *per_market.values()])
    if settings.order_burst < 2 * most:
        raise ConfigError(f"PREOPEN_ORDER_BURST={settings.order_burst} 装不下一场的全部挂单（{most} 档 × 两边 = {2 * most} 张）："
                          f"调大 PREOPEN_ORDER_BURST，或少挂几档（现在最多 {settings.order_burst // 2} 档）")
    return settings


# ---------------------------------------------------------------------------------------------------------------------
# The web console's settings (控制台在线改参数): each is an environment variable the page may set. A value saved on the
# page beats the environment, survives restarts and is kept in <PREOPEN_DB stem>.control.json beside the ledger. Keys,
# tokens, wallets and paths are not here: those stay in the environment.

CONTROL_KEYS: tuple[tuple[str, str, str], ...] = (
    ("LIVE", "真实交易", "on = 真实下单（需要 POLY_PRIVATE_KEY），off = 模拟盘。切换后程序自动重启；从实盘切走前先撤掉账户里本程序 API Key 的全部挂单"),
    ("PREOPEN_MARKETS", "挂哪些市场", "按加密、商品、指数、美股分组，每组 5 分钟、15 分钟、1 小时各一排，点亮要挂的，可多选；"
                        "关掉的撤掉已挂的单，再点亮就恢复。all = 七个币的 5 分钟（别的要单独点亮）。"
                        "商品、指数、美股只在交易时段有场次，休市的时段交易所不开场，程序也不等"),
    ("PREOPEN_MARKET_SETTINGS", "按市场单独设置", "选一个市场，单独设它的价格、份数、深档、提前多久挂、撤单/到期/新挂截止、周末挂不挂；"
                                "没单独设的跟着上面的全局设置走。资金和风控（挂单上限、最坏亏损、日亏损）是全账户共用的。"
                                "开放后几秒发第一张单也能单独设：先在一个市场上试"),
    ("PREOPEN_PRICE_CENTS", "每边价格（¢）", "0.1～50：涨跌两边都按这个价挂买单（默认 49）。超过 50 两边都成交就亏"),
    ("PREOPEN_SHARES", "每边份数", "5～100000：每场每边挂这么多份（Polymarket 最少 5 份；≥50 份才可能拿流动性奖励）"),
    ("PREOPEN_LEVELS", "更深的价格档位", "第 2 档起，价格x份数、逗号分隔、价格逐档递减、最多再 19 档，如 48x20,47x40；"
                       "每 1¢ 一档、份数一样的可以连着写：48-40x20 = 48¢ 到 40¢ 共 9 档、每档 20 份；空 = 只挂第一档。"
                       "档位越多占用资金越多（每场每档两边都挂）；到撤单时间先撤第一档，同一时刻要撤的单很多时深档的撤单会晚几秒，"
                       "到期时间兜底"),
    ("PREOPEN_DEEP_AHEAD_MINUTES", "第 2 档起只挂几分钟内开始的场次", "0 = 和第一档一样；更深的档位离开场这么近才挂，少占资金"),
    ("PREOPEN_AHEAD_MINUTES", "只挂几分钟内开始的场次", "10～1500：1440 = 发布即挂（约开场前 24 小时）；资金不够就调小，但那样就不是发布那一刻挂上的"),
    ("PREOPEN_CANCEL_SECONDS", "开场前几秒撤单", "至少比到期多 1 秒；撤单发出后到开场每 2 秒催一次（默认 60）"),
    ("PREOPEN_EXPIRY_SECONDS", "开场前几秒订单自动失效", "0～3600，至少比撤单少 1 秒：撤单发不出去时的兜底；改了只管新挂的单，"
                                                       "挂着的不重挂（默认 30）"),
    ("PREOPEN_ENTRY_SECONDS", "距开场不足几秒不再新挂", "至少比撤单多 60 秒、比到期多 150 秒（GTD 订单要求到期在 3 分钟后；默认 300）"),
    ("PREOPEN_WEEKEND", "周末也挂", "off = 北京时间周六 00:00 到周一 08:00 开始的场次不挂；btc = 周末只挂 BTC（5 分钟、15 分钟、1 小时都算），别的币周末不挂"),
    ("PREOPEN_OPEN_DELAY_SECONDS", "开放后等几秒发第一张单",
     "0～10 秒：新市场开放（交易所说能下单）后，交易所的新市场推送还没到时，等满这么多秒就发第一张单；推送先到就按推送发"
     "（见下一项）。空 = 自动（" + OPEN_DELAY_AUTO + "）。"
     "发早了可能被拒成 invalid token id（交易所还没登记这一场的代币）：被拒后推送一到马上重发，没推送就 2 秒后重发。"
     "想排得更靠前，先在「按市场单独设置」里给一个市场试 0.3～2 秒，看 🩺 体检【最近开盘】按秒数分开的对比：几场被拒、几秒挂上、挂上时同价前面排了多少份"),
    ("PREOPEN_OPEN_PUSH", "新市场推送一到就发第一张单",
     "on = 交易所在公开行情里广播新市场（new_market）的那一刻就发第一张单，不等满上面的秒数。12-16 凌晨实测：广播比「能下单」晚 "
     "0.9～4 秒，别的机器人的单在广播后 4～7 毫秒就挂上；固定等 3 秒时，广播来得早的场次要比第一波晚 1 秒多。"
     "没收到广播（连接断了）时仍按上面的秒数发。off = 只按上面的秒数发"),
    ("PREOPEN_MAX_OPEN_USD", "挂单合计上限（$）", "0 = 不限。Polymarket 按市场分别核对余额：每一场的挂单合计不超过余额就能挂，"
     "同一笔余额每场都能用，所以余额够一场就能挂全部场次，挂单合计可以是余额的很多倍。设了这个数，本程序全部挂单合计最多这么多，开场最近的先挂"),
    ("PREOPEN_MAX_EXPOSURE_USD", "持仓最坏亏损上限（$）", "0 = 不限：还没结算的场次里，单边成交（没配对的份数）最坏会亏的钱到了这个数，就不再新挂，并撤掉会加大单边风险的挂单（成交少的那一边只留够配平的），结算后自动恢复"),
    ("PREOPEN_MAX_DAILY_LOSS_USD", "日亏损上限（$）", "0 = 不限：今天（北京时间）已结算的亏损到了这个数，就撤掉会加大单边风险的挂单、今天不再新挂，零点后自动恢复"),
    ("PREOPEN_MAX_ATTEMPTS", "一档最多重报几次", "1～20：因这一场自身原因失败（单边被拒、被别人撤掉）后最多重新报价几次"),
    ("PREOPEN_AUTO_REDEEM", "自动领取", "on = 结算后自动领取赢的一边（智能钱包需要 Relayer Key，EOA 需要 POL 付 gas）；off = 到网页上手动领取"),
    ("PREOPEN_CANCEL_ON_EXIT", "退出时撤单", "on = 程序停止时撤掉全部挂单；off = 留在簿上，到期自动失效，重启后接管（保住排队位置）"),
    ("PAPER_BALANCE_USD", "模拟盘余额（$）", "只在模拟盘用：假的 pUSD 余额"),
    ("PREOPEN_POLL_SECONDS", "平时扫描间隔（秒）", "1～120：两次发布之间多久看一次下一场"),
    ("PREOPEN_FAST_POLL_SECONDS", "发布前后扫描间隔（秒）", "0.2～10：预计发布时刻前后多久看一次"),
    ("PREOPEN_SNAPSHOT_SECONDS", "读账户挂单间隔（秒）", "2～300"),
    ("PREOPEN_ORDER_RATE", "本地下单限速（单/秒）", "Standard 档位 40/秒、突发 60；升档后可调高"),
    ("PREOPEN_CANCEL_RATE", "本地撤单限速（单/秒）", "Standard 档位 80/秒、突发 120"),
    ("PREOPEN_KEY_EXCLUSIVE", "API Key 只给本程序用", "off（默认）= 只撤本程序自己签的单（按订单号/哈希），同一个 Key 下别的策略、网页上的挂单都不碰；"
     "on = 确认这个 Key 只有本程序在用：到撤单时间再按市场整场扫一遍、紧急停止和切到模拟盘时一次撤光这个 Key 的全部挂单"),
)
CONTROL_KEY_SET = frozenset(k for k, _, _ in CONTROL_KEYS)
CONTROL_FORMS: dict[str, dict] = {
    "LIVE": {"kind": "choice", "group": "运行", "options": [["off", "off 模拟盘"], ["on", "on 真实下单"]], "restart": True},
    "PREOPEN_MARKETS": {"kind": "multi", "group": "预挂", "none": "none",
                        "options": [[key, market_label(key).split(" ")[0]] for key in KNOWN_MARKETS],
                        "kinds": [[k, KIND_CN[k]] for k in KINDS], "all": list(COINS),
                        "groups": [[g, note, [k for k in KNOWN_MARKETS if ASSETS[k.partition(":")[0]].group == g]]
                                   for g, note in ASSET_GROUPS]},
    "PREOPEN_MARKET_SETTINGS": {"kind": "markets", "group": "预挂", "keys": list(MARKET_KEYS), "ladder": LADDER_FORM},
    "PREOPEN_PRICE_CENTS": {"kind": "number", "group": "预挂", "presets": ["45", "47", "48", "49", "50"], "unit": "¢"},
    "PREOPEN_SHARES": {"kind": "number", "group": "预挂", "presets": ["5", "10", "20", "50", "100"], "unit": "份"},
    "PREOPEN_LEVELS": {"kind": "text", "group": "预挂", "presets": ["", "48x20", "48x20,47x40", "48x10,47x20,46x40", "48-44x20"], "empty": "只挂第一档",
                       "ladder": LADDER_FORM},   # 价格和份数' whole ladder at once (12-17)
    "PREOPEN_DEEP_AHEAD_MINUTES": {"kind": "number", "group": "预挂", "presets": ["0", "60", "120", "240", "720"], "unit": "分钟", "zero": "和第一档一样"},
    "PREOPEN_AHEAD_MINUTES": {"kind": "number", "group": "预挂", "presets": ["60", "120", "240", "720", "1440"], "unit": "分钟"},
    "PREOPEN_CANCEL_SECONDS": {"kind": "number", "group": "预挂", "presets": ["45", "60", "90", "120", "240"], "unit": "秒"},
    "PREOPEN_EXPIRY_SECONDS": {"kind": "number", "group": "预挂", "presets": ["10", "20", "30", "45"], "unit": "秒"},
    "PREOPEN_ENTRY_SECONDS": {"kind": "number", "group": "预挂", "presets": ["180", "240", "300", "600"], "unit": "秒"},
    "PREOPEN_WEEKEND": {"kind": "choice", "group": "预挂", "options": [["on", "on 周末照挂"], ["off", "off 周末不挂"], ["btc", "btc 周末只挂 BTC"]]},
    "PREOPEN_OPEN_DELAY_SECONDS": {"kind": "text", "group": "预挂", "presets": ["", "0.3", "1", "2", "3"], "unit": "秒",
                                   "empty": "自动（" + OPEN_DELAY_AUTO + "）", "placeholder": "秒数，如 0.3"},
    "PREOPEN_OPEN_PUSH": {"kind": "choice", "group": "预挂", "options": [["on", "on 推送一到就发"], ["off", "off 只按固定秒数"]]},
    "PREOPEN_MAX_OPEN_USD": {"kind": "number", "group": "资金", "presets": ["0", "50", "100", "500", "1000", "5000", "20000"], "unit": "$", "zero": "不限"},
    "PREOPEN_MAX_EXPOSURE_USD": {"kind": "number", "group": "资金", "presets": ["0", "20", "50", "100", "500"], "unit": "$", "zero": "不限"},
    "PREOPEN_MAX_DAILY_LOSS_USD": {"kind": "number", "group": "资金", "presets": ["0", "20", "50", "100", "500"], "unit": "$", "zero": "不限"},
    "PREOPEN_MAX_ATTEMPTS": {"kind": "number", "group": "资金", "presets": ["1", "2", "3", "5"], "unit": "次"},
    "PREOPEN_AUTO_REDEEM": {"kind": "choice", "group": "资金", "options": [["on", "on 自动领取"], ["off", "off 手动领取"]]},
    "PREOPEN_CANCEL_ON_EXIT": {"kind": "choice", "group": "资金", "options": [["off", "off 留在簿上"], ["on", "on 退出时撤单"]]},
    "PAPER_BALANCE_USD": {"kind": "number", "group": "高级", "presets": ["100", "1000", "10000", "100000"], "unit": "$"},
    "PREOPEN_POLL_SECONDS": {"kind": "number", "group": "高级", "presets": ["2", "5", "10"], "unit": "秒"},
    "PREOPEN_FAST_POLL_SECONDS": {"kind": "number", "group": "高级", "presets": ["0.3", "0.5", "1"], "unit": "秒"},
    "PREOPEN_SNAPSHOT_SECONDS": {"kind": "number", "group": "高级", "presets": ["5", "10", "20"], "unit": "秒"},
    "PREOPEN_ORDER_RATE": {"kind": "number", "group": "高级", "presets": ["20", "30", "60", "150"], "unit": "单/秒"},
    "PREOPEN_CANCEL_RATE": {"kind": "number", "group": "高级", "presets": ["40", "60", "120", "300"], "unit": "单/秒"},
    "PREOPEN_KEY_EXCLUSIVE": {"kind": "choice", "group": "高级", "options": [["off", "off 只撤本程序的单"], ["on", "on Key 只给本程序用"]]},
}


def control_path(db_path: str) -> Path:
    p = Path(db_path or "data/preopen.sqlite3")
    return p.with_name(p.stem + ".control.json")


CONTROL_MAX_BYTES = 1 << 20   # the page's saved settings are a few kB: a file larger is not read


def load_overrides(path: Path) -> dict[str, str]:
    """The page's saved settings; none when there is no file. Anything but a regular file of the shape save_overrides
    writes ({"env": {name: "text"}}) raises OverridesUnreadable: the running bot starts paused and sets it aside
    (set_aside). Audit 12-08: {"env": null}, values that were not text (true, null, NaN) and a file nested deep enough
    to stop the parser went through, or ended the start before the pause; a FIFO in its place blocked the start."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return {}
    except OSError as error:
        raise OverridesUnreadable(f"网页保存的设置读不出来（{error}）") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OverridesUnreadable("网页保存的设置文件不是普通文件")
        if info.st_size > CONTROL_MAX_BYTES:
            raise OverridesUnreadable(f"网页保存的设置文件太大（{info.st_size} 字节）")
        with os.fdopen(fd, "rb") as f:
            fd = -1
            raw = f.read(CONTROL_MAX_BYTES + 1)
    except OSError as error:
        raise OverridesUnreadable(f"网页保存的设置读不出来（{error}）") from None
    finally:
        if fd >= 0:
            os.close(fd)
    try:
        data = json.loads(raw.decode("utf-8"))
        env = data.get("env") if isinstance(data, dict) else None
        if not isinstance(env, dict):
            raise ValueError('不是 {"env": {...}}')
        bad = [str(k) for k, v in env.items() if not isinstance(v, str)]
        if bad:
            raise ValueError(f"{', '.join(bad[:3])} 的值不是文字")
    except (ValueError, RecursionError, MemoryError) as error:
        raise OverridesUnreadable(f"网页保存的设置文件坏了（{str(error)[:80] or type(error).__name__}）") from None
    return {k: v for k, v in env.items() if k in CONTROL_KEY_SET}


def set_aside(path: Path) -> str:
    """A saved-settings file that cannot be read, renamed to <name>.bad (kept to be looked at, not read again): the
    words that say so ("" when it could not be renamed)."""
    bad = path.with_name(path.name + ".bad")
    try:
        os.replace(path, bad)
    except OSError:
        return ""
    return f"，原文件改名为 {bad.name}"


def save_overrides(path: Path, overrides: dict[str, str]) -> None:
    """Written whole or not at all (a file beside it, flushed to the disk, put in its place), and the folder's entry
    flushed too: a crash or a power cut leaves the old file or the new one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps({"env": overrides}, ensure_ascii=False, indent=1))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    try:
        folder = os.open(path.parent, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(folder)
    except OSError:
        pass
    finally:
        os.close(folder)


def effective(env: dict[str, str], overrides: dict[str, str]) -> tuple[Settings, dict[str, str], list[str]]:
    """The settings from the environment and the page's saved values (the page wins): all of them when they hold
    together. Otherwise the one value that cannot be used is set aside with a note (a saved LIVE=on without a key
    cannot stop the bot from starting), the others kept together: the values the refusal names are tried first. Only
    when no single one is to blame are they taken one by one in the page's order. Audit 12-07: they were always taken
    one by one, so values that hold only together (撤单 300 秒 with 到期 210 秒 and 新挂截止 360 秒) were each refused
    alone and dropped for good with the bad one. The environment alone must hold."""
    try:
        return from_env({**env, **overrides}), dict(overrides), []
    except ConfigError as error:
        why = str(error)
    own = without_market(env, overrides, why)
    if own is not None:
        return own
    order = [k for k, _, _ in CONTROL_KEYS]
    ranked = sorted(overrides, key=lambda k: order.index(k) if k in order else len(order))
    for key in [k for k in ranked if k in why] + [k for k in reversed(ranked) if k not in why]:
        rest = {k: v for k, v in overrides.items() if k != key}
        try:
            settings = from_env({**env, **rest})
        except ConfigError:
            continue
        return settings, rest, [f"网页保存的 {key}={overrides[key]} 现在用不了（{why}），已忽略"]
    kept: dict[str, str] = {}
    notes: list[str] = []
    for key in ranked:
        trial = {**kept, key: overrides[key]}
        try:
            from_env({**env, **trial})
        except ConfigError as error:
            notes.append(f"网页保存的 {key}={overrides[key]} 现在用不了（{error}），已忽略")
            continue
        kept = trial
    return from_env({**env, **kept}), kept, notes


def without_market(env: dict[str, str], overrides: dict[str, str], why: str) \
        -> tuple[Settings, dict[str, str], list[str]] | None:
    """A refusal of one market's own values (from_env: "BTC 的单独设置：…"): that market's own entry set aside, every
    other value kept (audit 12-08: the global cancel time named in the refusal went, for every market). None when the
    refusal is not one market's, or that is not enough."""
    raw = overrides.get("PREOPEN_MARKET_SETTINGS") or ""
    if "的单独设置：" not in why or not raw:
        return None
    try:
        markets = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(markets, dict):
        return None
    for market, values in markets.items():
        try:
            label = market_label(market_key(str(market)))
        except ConfigError:
            continue
        if not why.startswith(label + " 的单独设置："):
            continue
        others = {k: v for k, v in markets.items() if k != market}
        rest = {k: v for k, v in overrides.items() if k != "PREOPEN_MARKET_SETTINGS"}
        if others:
            rest["PREOPEN_MARKET_SETTINGS"] = json.dumps(others, ensure_ascii=False, sort_keys=True)
        try:
            settings = from_env({**env, **rest})
        except ConfigError:
            return None
        return settings, rest, [f"网页保存的 {label} 单独设置 {json.dumps(values, ensure_ascii=False)} 现在用不了（{why}），已忽略"]
    return None


def cancel_crowd(s: Settings) -> tuple[int, float]:
    """The most orders due to be cancelled at one instant (every market quoted starting together, as at the top of an
    hour, those with the same cancel time), and about how long after it the last of them leaves the local cancel bucket
    (the first levels leave first; with many deeper levels the deepest go seconds late, the expiry behind them)."""
    by_time: dict[int, int] = {}
    for key in s.coins:
        m = s.for_market(key)
        by_time[m.cancel_s] = by_time.get(m.cancel_s, 0) + 2 * len(m.levels)
    # the times a second apart drain one bucket (audit 96203d7: 60 s and 61 s were taken apart, 152 orders where 266
    # were due within the second): each group's orders, less the burst and what the bucket refills over its spread
    crowd = late = 0.0
    for t in by_time:
        group = {c: n for c, n in by_time.items() if t <= c <= t + 1}
        n = sum(group.values())
        lag = max(0.0, (n - s.cancel_burst - s.cancel_rate * (max(group) - min(group))) / s.cancel_rate)
        if (lag, n) > (late, crowd):
            crowd, late = n, lag
    return int(crowd), late


def current_values(s: Settings) -> dict[str, str]:
    """The settings as the variables would be written (what the page shows as the value in force)."""
    lv = s.levels
    return {
        "LIVE": "on" if s.live else "off",
        "PREOPEN_MARKETS": "all" if s.coins == COINS else ("none" if not s.coins else ",".join(s.coins)),
        "PREOPEN_MARKET_SETTINGS": json.dumps(s.market_settings, ensure_ascii=False, sort_keys=True) if s.market_settings else "",
        "PREOPEN_PRICE_CENTS": fmt_num(lv[0].price * 100),
        "PREOPEN_SHARES": fmt_num(lv[0].shares),
        "PREOPEN_LEVELS": levels_value(lv[1:]),
        "PREOPEN_DEEP_AHEAD_MINUTES": str(s.deep_ahead_s // 60),
        "PREOPEN_AHEAD_MINUTES": str(s.ahead_s // 60),
        "PREOPEN_CANCEL_SECONDS": str(s.cancel_s),
        "PREOPEN_EXPIRY_SECONDS": str(s.expiry_s),
        "PREOPEN_ENTRY_SECONDS": str(s.entry_s),
        "PREOPEN_WEEKEND": "on" if s.weekend else (",".join(s.weekend_coins) or "off"),
        "PREOPEN_OPEN_DELAY_SECONDS": "" if s.open_delay_s is None else fmt_num(D(str(s.open_delay_s))),
        "PREOPEN_OPEN_PUSH": "on" if s.open_push else "off",
        "PREOPEN_MAX_OPEN_USD": fmt_num(s.max_open_usd),
        "PREOPEN_MAX_EXPOSURE_USD": fmt_num(s.max_exposure_usd),
        "PREOPEN_MAX_DAILY_LOSS_USD": fmt_num(s.max_daily_loss_usd),
        "PREOPEN_MAX_ATTEMPTS": str(s.max_attempts),
        "PREOPEN_AUTO_REDEEM": "on" if s.auto_redeem else "off",
        "PREOPEN_CANCEL_ON_EXIT": "on" if s.cancel_on_exit else "off",
        "PAPER_BALANCE_USD": fmt_num(s.paper_balance),
        "PREOPEN_POLL_SECONDS": fmt_num(D(str(s.poll_s))),
        "PREOPEN_FAST_POLL_SECONDS": fmt_num(D(str(s.fast_poll_s))),
        "PREOPEN_SNAPSHOT_SECONDS": fmt_num(D(str(s.snapshot_s))),
        "PREOPEN_ORDER_RATE": fmt_num(D(str(s.order_rate))),
        "PREOPEN_CANCEL_RATE": fmt_num(D(str(s.cancel_rate))),
        "PREOPEN_KEY_EXCLUSIVE": "on" if s.key_exclusive else "off",
    }

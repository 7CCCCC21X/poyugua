"""The 5-minute up/down windows: their slugs, which ones are in range, and what a Gamma listing must say to be quoted.

A window starting at epoch second t (a multiple of 300) is the market <coin>-updown-5m-<t>, e.g.
btc-updown-5m-1794536700 = "Bitcoin Up or Down - November 12, 9:25PM-9:30PM ET". Polymarket creates a CTF (v1) one
about 23 h 52.5 min before its start (all coins within the same second); it turns active, and the CLOB accepts orders,
some 70-92 s later (measured 11-13 and 11-25; the acceptingOrdersTimestamp field is backdated to ~6 s after the
creation). A Polymarket Protocol V2 one (SOL, XRP, DOGE, HYPE and BNB since 11-23) is created about 23 h 59 min before
its start and opens with the exchange's next ten-second batch 9.4 s or more later: after 9.4-10.2 s as a rule, the
coins of a round together, after 19.5 s when created a moment late (measured 11-25; its acceptingOrdersTimestamp is
the real moment).
"""
from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass
from decimal import Decimal as D, InvalidOperation
from typing import Any

from .config import ASSETS, Settings, bare_kind

PERIOD_S = 300   # the 5-minute markets' length (a market's own: period_of)
# The lengths of the Up/Down markets quoted, each a market of its own per coin (the same rules: listed ~24 h ahead, makers
# free, 1¢ ticks, 5 shares at least). A market's key: the coin alone for 5 minutes ("btc", as every ledger and setting
# always had it), coin:length for the others ("btc:15m", "btc:1h"); the same for the other families (config.ASSETS:
# "zec", "xau:15m", "nvda:1h").
KINDS: dict[str, int] = {"5m": 300, "15m": 900, "1h": 3600}
KIND_CN = {"5m": "5分钟", "15m": "15分钟", "1h": "1小时"}
SLUG_RE = re.compile(r"^(.+)-updown-(5m|15m|1h)-(\d+)$")
BEIJING = dt.timezone(dt.timedelta(hours=8))
NAMES = {coin: asset.name for coin, asset in ASSETS.items()}   # BTC ... ZEC, 黄金, 美国500, NVDA
# a family as the operator may write it by its name here (黄金, 黄金15分, 美国500 1小时 -> xau, xau:15m, usa500:1h)
ALIASES = sorted(((a.name.lower(), coin) for coin, a in ASSETS.items() if a.name.lower() != coin), key=lambda x: -len(x[0]))
SIDES = ("up", "down")
SIDES_CN = {"up": "涨", "down": "跌"}
SPLIT = "split"           # a market resolved 50/50 (cancelled: no result to be had): each share of either side pays 50¢
RESULT_CN = {**SIDES_CN, SPLIT: "五五"}


def paid(result: str | None, side: str) -> D:
    """What a share of `side` paid on a market resolved to `result`: $1 on the winning side, 50¢ on a 50/50 market."""
    return D(1) if side == result else D("0.5") if result == SPLIT else D(0)


def split_key(key: str) -> tuple[str, str]:
    """A market key's coin and length: "btc" -> ("btc", "5m"), "btc:15m" -> ("btc", "15m")."""
    coin, _, kind = str(key).partition(":")
    return coin, kind if kind in KINDS else "5m"


def market_key(coin: str, kind: str = "5m") -> str:
    return coin if kind == "5m" else f"{coin}:{kind}"


def coin_of(key: str) -> str:
    return split_key(key)[0]


def kind_of(key: str) -> str:
    return split_key(key)[1]


def period_of(key: str) -> int:
    """A market's length in seconds (a window of it starts on a multiple of it)."""
    return KINDS[kind_of(key)]


def parse_market(word: str) -> str | None:
    """A market as the operator writes it: btc, btc:15m, btc15m, btc-15m, btc 15分, btc:1h, btc1小时 ... -> its key."""
    w = str(word).strip().lower().replace("：", ":")
    for name, coin in ALIASES:
        if w.startswith(name):
            w = coin + w[len(name):]
            break
    w = w.replace("分钟", "m").replace("分", "m").replace("小时", "h").replace("时", "h")
    w = w.replace("60m", "1h").replace(" ", "")
    m = re.fullmatch(r"([a-z0-9]+?)[:\-_]?(5m|15m|1h)?", w)
    if not m:
        return None
    return market_key(m.group(1), m.group(2) or bare_kind(m.group(1)))


def slug_of(key: str, start: int) -> str:
    coin, kind = split_key(key)
    return f"{coin}-updown-{kind}-{start}"


def parse_slug(slug: str) -> tuple[str, int] | None:
    """(market key, start) of a <coin>-updown-<5m|15m|1h>-<start> slug; None for any other."""
    m = SLUG_RE.match(slug)
    if not m:
        return None
    key, start = market_key(m.group(1), m.group(2)), int(m.group(3))
    if start % period_of(key):
        return None
    return key, start


def has_hours(key: str) -> bool:
    """Whether a market's family trades within trading hours (a commodity, an index, a stock: config.ASSETS), its
    windows listed only while its market is open."""
    asset = ASSETS.get(coin_of(key))
    return bool(asset and asset.hours)


def name_of(key: str) -> str:
    """BTC (a 5-minute market), BTC 15分钟, BTC 1小时."""
    coin, kind = split_key(key)
    return NAMES.get(coin, coin.upper()) + ("" if kind == "5m" else f" {KIND_CN[kind]}")


def on_weekend(start: int) -> bool:
    """Saturday 00:00 to Monday 08:00, Beijing time (the thinnest stretch; PREOPEN_WEEKEND=off skips it)."""
    t = dt.datetime.fromtimestamp(start, BEIJING)
    return t.weekday() == 5 or t.weekday() == 6 or (t.weekday() == 0 and t.hour < 8)


def window_starts(now: float, settings: Settings, key: str = "") -> list[int]:
    """The starts of a market's windows to quote, soonest first: on its length's grid, after the new-order cutoff
    (entry_s), within the range (ahead_s), and off the weekend unless the market quotes it (PREOPEN_WEEKEND: on, or its coin
    named; `settings`: the market's own)."""
    period = period_of(key) if key else PERIOD_S
    first = (int(now + settings.entry_s) // period + 1) * period
    last = int(now + settings.ahead_s)
    out = []
    for t in range(first, last + 1, period):
        if not settings.quotes_weekend(key) and on_weekend(t):
            continue
        out.append(t)
    return out


def in_range(start: int, now: float, settings: Settings, key: str = "") -> bool:
    """Whether `start` is one of window_starts(now, settings, key), by the same rules without listing them (12-17 audit
    8d4d4fb: an announcement was checked against the list of its market's range, 288 times on_weekend for a 5-minute
    market: a frame of a thousand announcements held the loop 0.14 s)."""
    period = period_of(key) if key else PERIOD_S
    if start % period or not (int(now + settings.entry_s) // period + 1) * period <= start <= int(now + settings.ahead_s):
        return False
    return settings.quotes_weekend(key) or not on_weekend(start)


def iso_ts(value: Any) -> float | None:
    """Epoch seconds of an ISO time as Gamma writes it ('2026-11-13T02:25:00Z', '2026-11-13 02:31:19+00')."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip().replace(" ", "T")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    if text.endswith("+00"):
        text += ":00"
    try:
        t = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return t.timestamp()


def json_list(value: Any) -> list | None:
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.strip().startswith("["):
        try:
            parsed = json.loads(value)
        except ValueError:
            return None
        return parsed if isinstance(parsed, list) else None
    return None


def dec(value: Any) -> D | None:
    if value is None or value == "":
        return None
    try:
        d = D(str(value))
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


@dataclass
class Listing:
    """A listed window, as the discovery read it from Gamma (fields that do not change: the ids, the tokens)."""
    slug: str
    coin: str
    start: int
    condition_id: str
    market_id: str
    question: str
    up: str                  # the Up outcome's asset id (CTF token id; a position id on a Protocol V2 market)
    down: str
    tick: D
    min_size: D
    neg_risk: bool
    version: str
    created: float | None    # Gamma createdAt
    accepting: bool          # Gamma acceptingOrders when read
    maker_fee: bool          # the fee schedule charges makers too
    rewards_min: D | None    # liquidity rewards: the smallest qualifying size
    seen: float = 0.0        # when this process first read it listed
    fee_rate: D = D(0)       # the taker fee schedule (feeSchedule.rate / exponent), handed to the SDK's metadata cache
    fee_exponent: D = D(0)
    opened: float = 0.0      # when this process first saw the CLOB accept orders on it (0: accepting when read, or not yet)
    fee_unknown: bool = False   # fees on, and the schedule does not say whether makers pay: not quoted until it does

    @property
    def end(self) -> int:
        return self.start + period_of(self.coin)

    def asset(self, side: str) -> str:
        return self.up if side == "up" else self.down

    def side_of(self, asset: str) -> str | None:
        return "up" if asset == self.up else "down" if asset == self.down else None


def outcome_ids(m: dict) -> list | None:
    """A Gamma market's outcome ids to trade, by its protocol: positionIds (a plain array) on a Polymarket Protocol V2
    market, clobTokenIds (JSON text) on a CTF (v1) one; chosen by `version` even when both are there (the docs' rule)."""
    version = str(m.get("version") or "v1").lower()
    return json_list(m.get("positionIds")) if version == "v2" else json_list(m.get("clobTokenIds"))


def parse_listing(m: dict, coin: str, start: int, now: float = 0.0) -> tuple[Listing | None, str]:
    """The Listing of a Gamma market for window (coin, start), or (None, why not): the identity (slug, start and end
    times), the two outcomes Up and Down mapped to their tokens by name, and an order book that is on."""
    slug = slug_of(coin, start)
    if str(m.get("slug") or "") != slug:
        return None, f"链接不符（{m.get('slug')}）"
    begins = iso_ts(m.get("eventStartTime"))
    ends = iso_ts(m.get("endDate"))
    if begins is not None and int(begins) != start:
        return None, f"开始时间不符（{m.get('eventStartTime')}）"
    if ends is not None and int(ends) != start + period_of(coin):
        return None, f"结束时间不符（{m.get('endDate')}）"
    if begins is None and ends is None:
        return None, "缺开始/结束时间"
    outcomes = json_list(m.get("outcomes"))
    version = str(m.get("version") or "v1").lower()
    ids = outcome_ids(m)
    if not outcomes or not ids or len(outcomes) != 2 or len(ids) != 2:
        return None, "缺结果或代币"
    by_name = {str(o).strip().lower(): str(i).strip() for o, i in zip(outcomes, ids)}
    up, down = by_name.get("up", ""), by_name.get("down", "")
    if not up or not down or up == down or not up.isdigit() or not down.isdigit():
        return None, f"结果不是涨/跌（{outcomes}）"
    condition = str(m.get("conditionId") or "")
    if not (condition.startswith("0x") and len(condition) == 66):
        return None, "缺 conditionId"
    if not re.fullmatch(r"[0-9a-fA-F]{64}", condition[2:]):   # a bytes32: it goes into request paths and the cancels
        return None, "conditionId 格式不对"                       # by market (12-17 audit 8d4d4fb: not checked)
    if m.get("closed") is True or m.get("archived") is True:
        return None, "已关闭"
    # `active` is false and `acceptingOrders` null for the first seconds of a listing (measured 11-13 03:17:30): not a
    # reason to set it aside; whether orders are accepted is the CLOB's own flag, asked before placing (Engine.place_window)
    if m.get("enableOrderBook") is False:
        return None, "没开订单簿"
    tick = dec(m.get("orderPriceMinTickSize"))
    min_size = dec(m.get("orderMinSize"))
    if tick is None or tick <= 0 or min_size is None or min_size <= 0:
        return None, "缺最小价位/最小份数"
    schedule = m.get("feeSchedule") if isinstance(m.get("feeSchedule"), dict) else {}
    # Makers pay only where the schedule says so (takerOnly false); a schedule that does not say (the field missing,
    # not a true/false) is not quoted either: fail closed (audit 11-27). makerBaseFee is no sign: every market carries
    # makerBaseFee 1000 while its schedule is taker-only (11-25: BTC, SOL), and reading it would stop every market.
    taker_only = schedule.get("takerOnly")
    fees = bool(m.get("feesEnabled"))
    maker_fee = fees and taker_only is False
    fee_unknown = fees and not isinstance(taker_only, bool)
    return Listing(
        slug=slug, coin=coin, start=start, condition_id=condition, market_id=str(m.get("id") or ""),
        question=str(m.get("question") or ""), up=up, down=down, tick=tick, min_size=min_size,
        neg_risk=bool(m.get("negRisk")), version=version, created=iso_ts(m.get("createdAt")),
        accepting=bool(m.get("acceptingOrders")), maker_fee=maker_fee, rewards_min=dec(m.get("rewardsMinSize")),
        seen=now, fee_rate=dec(schedule.get("rate")) or D(0), fee_exponent=dec(schedule.get("exponent")) or D(0),
        fee_unknown=fee_unknown,
    ), ""


def level_problem(listing: Listing, price: D, shares: D) -> str:
    """Why a level cannot be quoted on this market: off the price grid, under its minimum size."""
    if (price / listing.tick) != (price / listing.tick).to_integral_value():
        return f"价格 {price} 不在最小价位 {listing.tick} 上"
    if shares < listing.min_size:
        return f"份数 {shares} 少于市场最小 {listing.min_size}"
    return ""


FINAL_STATUSES = ("resolved", "settled")   # a resolution status that says the result is final: "settled" is UMA's last
                                           # state, its price returned to the market (the SDK's UmaResolutionStatus has
                                           # it; audit f5e3843: refused, such a window was never settled nor claimed)


def resolution_statuses(m: dict) -> list[str]:
    """The resolution statuses Gamma gives for a market (umaResolutionStatus on a CTF market, resolutionStatus on a V2
    one), lower case; an empty one is none."""
    return [str(m.get(k)).strip().lower() for k in ("umaResolutionStatus", "resolutionStatus") if m.get(k)]


def resolved(m: dict) -> bool:
    """A closed market whose result is final: where Gamma gives a resolution status it says so (FINAL_STATUSES;
    "proposed", "active" while it is not). Closed at the end of its window, a market shows its last trades' prices until
    it is resolved (audit 96203d7: a last trade at 0.50 / 0.50 could have been settled 50/50)."""
    if not m.get("closed"):
        return False
    return all(s in FINAL_STATUSES for s in resolution_statuses(m))


def split(m: dict) -> bool:
    """A resolved market that paid each side half (outcomePrices 0.5 / 0.5): resolved 50/50, no winner. 11-27 audit:
    such a market was never settled, its fills counted as unsettled risk for good. Only on Gamma's word that it is
    resolved: 0.5 / 0.5 is also what a closed market's last trades can show before its result, with its status still
    empty (audit f5e3843: a closed market without a status was settled 50/50 on them). winner() needs no status: no
    trade is at 1 / 0."""
    if not resolved(m) or not resolution_statuses(m):
        return False
    prices = json_list(m.get("outcomePrices")) or []
    return len(prices) == 2 and all(dec(x) == D("0.5") for x in prices)


def winner(m: dict) -> str | None:
    """The winning side of a resolved market from its Gamma record ('up' / 'down'), None while unresolved: one side at
    1 and the other at 0 (audit 96203d7: one at 1 was enough)."""
    if not resolved(m):
        return None
    outcomes = json_list(m.get("outcomes")) or []
    prices = json_list(m.get("outcomePrices")) or []
    if len(outcomes) != 2 or len(prices) != 2 or any(dec(p) is None for p in prices) \
            or sorted(dec(p) for p in prices) != [0, 1]:   # a price that is no number: not a result (sorting it raised)
        return None
    for outcome, price in zip(outcomes, prices):
        if dec(price) == 1:
            name = str(outcome).strip().lower()
            if name in SIDES:
                return name
    return None


def hm(ts: float) -> str:
    """Beijing time, as the operator reads it: 11-14 10:45."""
    return dt.datetime.fromtimestamp(ts, BEIJING).strftime("%m-%d %H:%M")


def hms(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, BEIJING).strftime("%H:%M:%S")


def window_name(coin: str, start: int) -> str:
    return f"{name_of(coin)} {hm(start)}"


def fmt(value: Any) -> str:
    """A number without trailing zeros: 10, 0.5, 49."""
    d = dec(value)
    if d is None:
        return str(value)
    text = format(d.normalize(), "f")
    return text


def span(seconds: float) -> str:
    """A duration as the operator reads it: 45 秒, 12 分, 3 小时 5 分."""
    s = int(round(seconds))
    if s < 0:
        return f"-{span(-s)}"
    if s < 60:
        return f"{s} 秒"
    if s < 3600:
        return f"{s // 60} 分"
    h, m = divmod(s // 60, 60)
    return f"{h} 小时" + (f" {m} 分" if m else "")


def span_s(seconds: float) -> str:
    """A duration to the second: 47 秒, 2 分 47 秒, 1 小时 5 分 3 秒."""
    h, rest = divmod(int(round(abs(seconds))), 3600)
    m, s = divmod(rest, 60)
    return f"{h} 小时 {m} 分 {s} 秒" if h else f"{m} 分 {s} 秒" if m else f"{s} 秒"


def lead_text(ahead: float) -> str:
    """How long before the start (开场前 2 分 47 秒), or after it (开场后 5 秒: it read 开场前 -5 秒)."""
    return f"开场前 {span_s(ahead)}" if round(ahead) >= 0 else f"开场后 {span_s(ahead)}"

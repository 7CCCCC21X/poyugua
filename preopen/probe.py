"""Read-only probe (no key, no order): what the bot would find and do right now.

    python main.py probe [hours]

For every market quoted (each coin and length): whether the windows of the next hours are listed and pass the checks,
the newest listing (about a day ahead) and when the next one is expected, and the nearest window's book at the quoted
price on both sides. Each market on its own length's grid, by its own settings where it has them.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from decimal import Decimal as D

from . import markets as mk
from .config import Settings
from .gamma import PublicApi, best, depth_at


@dataclass
class Plan:
    """A market's part of the probe: the settings it trades by, its windows in range, those within the hours asked
    (near) and those about a day ahead (far: where its newest listing is)."""
    s: Settings
    starts: list[int]
    near: list[int]
    far: list[int]

    @property
    def every(self) -> list[int]:
        return sorted(set(self.near + self.far))


def plan(settings: Settings, key: str, now: float, hours: float) -> Plan:
    s, period = settings.for_market(key), mk.period_of(key)
    starts = mk.window_starts(now, s, key)
    base = int(now) - int(now) % period
    return Plan(s, starts, [t for t in starts if t <= now + hours * 3600][:24],
                [base + 86400 + period * k for k in range(-8, 3)])


async def probe(settings: Settings, pub: PublicApi, hours: float = 1.0, now: float | None = None) -> str:
    now = time.time() if now is None else now
    plans = {key: plan(settings, key, now, hours) for key in settings.coins}
    found = await pub.listings([mk.slug_of(key, t) for key, p in plans.items() for t in p.every])
    lines = [f"🔎 只读探测 {mk.hms(now)}（北京时间）· {settings.mode()} · 每边 {settings.levels_text()}",
             f"范围：开场前 {settings.ahead_s // 60} 分钟内；开场前 {settings.cancel_s} 秒撤单，{settings.expiry_s} 秒到期，{settings.entry_s} 秒内不新挂",
             *(f"单独设置：{mk.name_of(k)} {settings.own_text(k)}" for k in settings.coins if k in settings.per_market)]
    leads: dict[str, list[float]] = {}   # by length: how long before its start each listing came
    for key, p in plans.items():
        ok = problems = 0
        notes: list[str] = []
        latest = 0
        for t in p.every:
            m = found.get(mk.slug_of(key, t))
            if m is None:
                continue
            listing, why = mk.parse_listing(m, key, t, now)
            if listing is None:
                if t in p.near:
                    problems += 1
                    notes.append(f"{mk.hm(t)} 不挂：{why}")
                continue
            latest = max(latest, t)
            if listing.created:
                leads.setdefault(mk.kind_of(key), []).append(t - listing.created)
            if t in p.near:
                level_issues = [mk.level_problem(listing, lv.price, lv.shares) for lv in p.s.levels]
                level_issues = [x for x in level_issues if x]
                if level_issues or listing.maker_fee:
                    problems += 1
                    notes.append(f"{mk.hm(t)} 不挂：{'；'.join(level_issues) or '挂单方也收手续费'}")
                else:
                    ok += 1
        missing = [t for t in p.near if mk.slug_of(key, t) not in found]
        hours = mk.has_hours(key)   # a commodity, an index, a stock: no window while its market is shut
        head = f"{mk.name_of(key)}：接下来 {len(p.near)} 场里 {ok} 场可挂" + (f"，{problems} 场不挂" if problems else "") \
            + (f"，{len(missing)} 场在休市时段（交易所不开）" if missing and hours else f"，{len(missing)} 场没发布" if missing else "")
        head += (f"；已发布到 {mk.hm(latest)}" if latest else
                 "；接下来几小时和一天后这几场都在休市时段，没有场次" if hours else "；一场都没找到（链接对不上？）")
        lines.append(head)
        lines += [f"    {n}" for n in notes[:3]]
    for kind in (k for k in mk.KINDS if k in leads):
        got = sorted(leads[kind])
        lead = got[len(got) // 2]
        label = f"（{mk.KIND_CN[kind]}）" if len(leads) > 1 else ""
        line = f"发布规律{label}：开场前 {lead / 3600:.2f} 小时发布（中位）"
        newest = max((t for k, p in plans.items() if mk.kind_of(k) == kind for t in p.far if mk.slug_of(k, t) in found),
                     default=None)
        if newest is not None:
            nxt = newest + mk.KINDS[kind]
            line += f"；下一场 {mk.hm(nxt)} 预计 {mk.hms(nxt - lead)} 发布"
        lines.append(line)
    nearest = {key: p.near[0] for key, p in plans.items() if p.near}
    if nearest:
        same = len(set(nearest.values())) == 1   # the 5-minute markets alone: one window for all
        lines.append(f"最近一场（{mk.hm(next(iter(nearest.values())))}）的盘口：" if same else "最近一场的盘口：")
        for key, t in nearest.items():
            m = found.get(mk.slug_of(key, t))
            listing = mk.parse_listing(m, key, t, now)[0] if m else None
            if listing is None:
                continue
            price = plans[key].s.first.price
            books = await asyncio.gather(pub.book(listing.up), pub.book(listing.down), return_exceptions=True)
            parts = []
            for side, book in zip(mk.SIDES, books):
                if isinstance(book, BaseException) or book is None:
                    parts.append(f"{mk.SIDES_CN[side]} 读不到")
                    continue
                bid, ask = best(book, "bids"), best(book, "asks")
                ahead = depth_at(book, "bids", float(price))
                parts.append(f"{mk.SIDES_CN[side]} 买{bid[0] if bid else '-'}/卖{ask[0] if ask else '-'}，"
                             f"{mk.fmt(price * 100)}¢ 已有 {ahead:.0f} 份排队")
            lines.append(f"    {mk.name_of(key)}{'' if same else ' ' + mk.hm(t)}：" + "；".join(parts))
    windows = sum(len(p.starts) for p in plans.values())
    full = capital_note(plans)
    needs = sorted({p.s.window_usd for p in plans.values()})
    if not needs:   # PREOPEN_MARKETS=none: no market is quoted, so there is no window's need to speak of
        lines.append("资金：现在一个市场都不挂（PREOPEN_MARKETS=none），没有要挂的场次")
        return "\n".join(lines)
    each = f"${needs[0]:.2f}" if len(needs) == 1 else f"${needs[0]:.2f}～${needs[-1]:.2f}（看市场）"
    lines.append(f"资金：范围内 {windows} 场，每场挂满要 {each}。Polymarket 按市场分别核对余额、同一笔余额每场都能用，"
                 f"余额 ≥ ${needs[-1]:.2f} 就能把这 {windows} 场全挂上（挂单合计 ${full:,.2f}）；"
                 f"多出来的余额是成交的缓冲（成交花掉余额，余额低于一场的挂单合计时，交易所会撤掉那些场次的单）")
    if settings.max_open_usd:
        per = full / windows if windows else needs[-1]   # a window's need on average
        lines.append(f"PREOPEN_MAX_OPEN_USD=${settings.max_open_usd}（挂单合计上限）：约能同时挂 "
                     f"{int(settings.max_open_usd / per)} 场，开场最近的先挂")
    return "\n".join(lines)


def capital_note(plans: dict[str, Plan]) -> D:
    """Every window in range quoted at once, in all: the balance need only cover one (markets don't share funds)."""
    return sum((p.s.window_usd * len(p.starts) for p in plans.values()), D(0))

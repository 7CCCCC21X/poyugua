"""Polymarket's public market WebSocket, for one thing: the moment it announces a new market.

wss://ws-subscriptions-clob.polymarket.com/ws/market, subscribed with no asset and `custom_feature_enabled` (docs:
market channel): the `new_market` event of every market on Polymarket comes, a few a minute, and nothing else; no key,
no order. The server wants a text "PING" every 10 s and answers "PONG"; it closes a connection after a day.

What the announcement is worth (12-15 16:10-16:35 UTC, a listener beside a poll of the CLOB's `ao` over six rounds of
openings, BTC and ETH, 5 and 15 minute markets): it comes 0.9-4 s after `ao`, on a two-second beat of the exchange's own; the
first resting order of anyone lands 4-7 ms after it at nearly every opening (800-2,400 shares at 49¢ within 30 ms), a
ladder of 48-44¢ follows 0.4 s on. The bot, sending a fixed 3 s after it saw `ao`, rested 1.1-1.5 s behind that first
wave when the announcement came early, 60-170 shares at its own price ahead of it. An order sent before the
announcement is taken at some openings (0.1-0.9 s before it, nobody ahead) and refused at others. So the engine sends
at the announcement or at its fixed wait, whichever comes first (Engine.on_new_market); without the feed (not
connected, the library missing, PREOPEN_OPEN_PUSH=off) the fixed wait alone decides, as before.

Delivery here took 36-117 ms after the event's own time, 200-350 ms now and then.
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import logging
import statistics
import time
from typing import Any, Callable

from . import markets as mk

LOG = logging.getLogger(__name__)
URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
UA = "poyugua-preopen/1.0"
PING_S = 10.0          # the server's keep-alive: a text PING this often
SILENT_S = 25.0        # nothing heard this long, not even a PONG: the connection is dead, made again
RETRY_S = (1.0, 2.0, 5.0, 10.0, 30.0)   # between attempts to connect, each failure in a row the next one on...
STEADY_S = 60.0        # ...from the first again after a connection that lasted this long
OFF_CHECK_S = 5.0      # switched off (PREOPEN_OPEN_PUSH): looked at again this often
NO_LIBRARY_S = 600.0   # the websockets library is not installed: looked for again this often
MAX_FRAME = 1 << 20    # a frame larger than this is not read (the announcements are a few hundred bytes)


def dial(url: str) -> Any:
    """The connection to be made (an async context manager). The server's own PING/PONG is text, sent by the session:
    the library's protocol pings are off."""
    import websockets   # in the image (requirements.lock); without it the feed stays off and says so
    return websockets.connect(url, additional_headers={"User-Agent": UA}, open_timeout=10, close_timeout=1,
                              ping_interval=None, max_size=MAX_FRAME, max_queue=64)


class MarketFeed:
    """The connection kept up, and `on_new_market(slug, at)` called for each announcement (`at`: the event's own time,
    seconds; 0 when it carries none). `clock` is the trading clock (the exchange's time): delivery delays are told by
    it. `enabled` is asked before each connection and each few seconds on one: off, nothing is connected."""

    def __init__(self, on_new_market: Callable[[str, float], None], *, clock: Callable[[], float] = time.time,
                 enabled: Callable[[], bool] = lambda: True, url: str = URL, connect: Callable[[], Any] | None = None,
                 ping_s: float = PING_S, silent_s: float = SILENT_S, retry_s: tuple[float, ...] = RETRY_S,
                 monotonic: Callable[[], float] = time.monotonic):
        self.on_new_market = on_new_market
        self.clock, self.enabled, self.url = clock, enabled, url
        self._connect = connect
        self.ping_s, self.silent_s, self.retry_s = ping_s, silent_s, retry_s
        self.monotonic = monotonic
        self.connected = False
        self.connected_at = 0.0       # monotonic: when the connection in use was made
        self.heard_at = 0.0           # monotonic: when anything was last heard on it
        self.connects = 0
        self.failures = 0             # connections failed in a row (one that lasted STEADY_S starts the count again)
        self.pushes = 0               # announcements heard, of any market
        self.last_error = ""
        self.delays: collections.deque = collections.deque(maxlen=50)   # delivery: heard - the event's own time

    def healthy(self) -> bool:
        """Connected and heard from lately: an announcement would arrive."""
        return self.connected and self.monotonic() - self.heard_at < self.silent_s

    def state_text(self) -> str:
        """For 🩺: connected or not, what it has heard, how long delivery takes."""
        if not self.enabled():
            return "已关闭（PREOPEN_OPEN_PUSH=off），只按固定秒数发第一张单"
        if not self.healthy():
            return ("没连上" + (f"（{self.last_error}）" if self.last_error else "") + f"，连续失败 {self.failures} 次，自动重连；"
                    "这期间按固定秒数发第一张单")
        delay = f"，送达中位 {statistics.median(self.delays) * 1000:.0f} 毫秒" if self.delays else ""
        return f"已连接 {mk.span(self.monotonic() - self.connected_at)}，收到 {self.pushes} 条新市场推送{delay}"

    def take(self, raw: Any) -> None:
        """One frame: the announcements in it handed on. Anything else (a PONG, another event, words that are not
        JSON) is nothing. The slug is the exchange's text: the engine takes only one of its own markets' windows."""
        if isinstance(raw, (bytes, bytearray)):
            raw = bytes(raw).decode("utf-8", "replace")
        if not isinstance(raw, str) or raw in ("PONG", "PING") or len(raw) > MAX_FRAME:
            return
        try:
            data = json.loads(raw)
        except ValueError:
            return
        for event in data if isinstance(data, list) else [data]:
            if not isinstance(event, dict) or event.get("event_type") != "new_market":
                continue
            slug = event.get("slug")
            if not isinstance(slug, str) or not slug or len(slug) > 200:
                continue
            try:
                at = float(event.get("timestamp") or 0) / 1000
            except (TypeError, ValueError):
                at = 0.0
            self.pushes += 1
            if at > 0:
                delay = self.clock() - at
                if -5 < delay < 60:
                    self.delays.append(max(0.0, delay))
            try:
                self.on_new_market(slug, at)
            except Exception:   # the engine's own trouble with one announcement never ends the connection
                LOG.exception("新市场推送处理出错")

    def _open(self) -> Any:
        return self._connect() if self._connect is not None else dial(self.url)

    async def session(self, stop: asyncio.Event) -> None:
        """One connection, until it fails, goes silent, is switched off or the program stops."""
        async with self._open() as ws:
            await ws.send(json.dumps({"assets_ids": [], "type": "market", "custom_feature_enabled": True}))
            now = self.monotonic()
            self.connected, self.connected_at, self.heard_at = True, now, now
            self.connects += 1
            self.last_error = ""
            LOG.info("新市场推送：已连接")
            next_ping = now + self.ping_s
            while not stop.is_set() and self.enabled():
                now = self.monotonic()
                wait = max(0.01, min(next_ping, self.heard_at + self.silent_s) - now)
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=min(wait, OFF_CHECK_S))
                except asyncio.TimeoutError:
                    raw = None
                now = self.monotonic()
                if raw is not None:
                    self.heard_at = now
                    self.take(raw)
                elif now - self.heard_at >= self.silent_s:
                    raise ConnectionError(f"{self.silent_s:.0f} 秒没有任何消息")
                if now >= next_ping:
                    await ws.send("PING")
                    next_ping = now + self.ping_s

    async def run(self, stop: asyncio.Event) -> None:
        """Until the program stops: connected while switched on, made again after each failure (RETRY_S)."""
        while not stop.is_set():
            wait = OFF_CHECK_S
            if self.enabled():
                began, failed = self.monotonic(), True
                try:
                    await self.session(stop)
                    failed = False   # ended on purpose: the program stops, or it was switched off
                except asyncio.CancelledError:
                    raise
                except ImportError as error:   # no websockets library here: nothing to connect with
                    self.last_error, failed, wait = f"缺 websockets 库：{error}", False, NO_LIBRARY_S
                    self.failures += 1
                except Exception as error:
                    self.last_error = f"{type(error).__name__}: {error}"[:160]
                    LOG.info("新市场推送断开：%s", self.last_error)
                was, self.connected = self.connected, False
                if not failed and wait == OFF_CHECK_S:
                    self.failures = 0
                if failed:
                    self.failures = 1 if was and self.monotonic() - began >= STEADY_S else self.failures + 1
                    wait = self.retry_s[min(self.failures, len(self.retry_s)) - 1]
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=wait)

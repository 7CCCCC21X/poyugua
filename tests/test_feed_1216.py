"""12-16, the security check: the public feed shares its loop with the cancels, and whatever its far end sends must
not hold that loop or end the connection. Frames that inflate a thousandfold (the library took compression), a million
one-letter frames, or frames read one after another without a turn of the loop held it for seconds; brackets nested
deep or a time of 400 digits ended the connection; a connection that answered PINGs and announced nothing was called
healthy; the far end's words (a close frame's reason) and a proxy's password went into 🩺 and the log."""
import asyncio
import json
import time
import unittest
from unittest import mock

import helpers
from test_open_push import BTC, Socket, announcement

from preopen import feed
from preopen.feed import MarketFeed


def runs(f: MarketFeed) -> list[float]:
    """The waits run() takes between connections, read off asyncio.wait_for (the recv() waits left out)."""
    waits: list[float] = []
    real = asyncio.wait_for

    async def wait_for(aw, timeout):
        if not asyncio.iscoroutine(aw) or aw.cr_code.co_name != "recv":
            waits.append(timeout)
        return await real(aw, timeout)
    return waits, wait_for


class DialTest(unittest.TestCase):
    def test_the_connection_takes_no_compression_and_small_frames(self):
        """permessage-deflate was taken (the library's default): a frame of a megabyte of spaces is a kilobyte on the
        wire, and 300 of them inflated on the loop in one go held it 6.5 s."""
        try:
            import websockets  # noqa: F401
        except ImportError:
            self.skipTest("websockets is not installed")
        with mock.patch("websockets.connect") as connect:
            helpers.real_dial("wss://example.invalid/ws/market")
        kw = connect.call_args.kwargs
        self.assertIsNone(kw["compression"])
        self.assertEqual(kw["max_size"], feed.MAX_FRAME)
        self.assertLessEqual(kw["max_queue"], 16)
        self.assertLessEqual(feed.MAX_FRAME, 1 << 16)


class FloodTest(unittest.IsolatedAsyncioTestCase):
    async def flooded(self, frames: list, **kw) -> tuple[MarketFeed, list, BaseException]:
        heard: list = []
        sock = Socket(*frames)
        f = MarketFeed(lambda slug, at: heard.append(slug), connect=lambda: sock, ping_s=60, silent_s=60, **kw)
        with self.assertRaises(feed.Flooded) as raised:
            await asyncio.wait_for(f.session(asyncio.Event()), 30)
        self.assertTrue(sock.closed)
        return f, heard, raised.exception

    async def test_a_stream_of_tiny_frames_is_cut(self):
        f, heard, error = await self.flooded(["x"] * (feed.FLOOD_FRAMES + 50))
        self.assertIn("消息太多", str(error))
        self.assertIn(f"{feed.FLOOD_FRAMES + 1} 条", str(error))

    async def test_big_frames_past_the_bytes_are_cut(self):
        blob = "y" * 60_000                                              # no announcement in them: not even parsed
        f, heard, error = await self.flooded([blob] * (feed.FLOOD_BYTES // 60_000 + 5))
        self.assertIn("KB", str(error))

    async def test_announcements_past_the_count_are_cut_and_what_came_first_is_handed_on(self):
        """A frame may hold hundreds: they are counted too (frames of 715 each, 2,145 were handed on in 0.3 s)."""
        frame = json.dumps([json.loads(announcement(f"x-{i}")) for i in range(300)])
        f, heard, error = await self.flooded([frame] * 10)
        self.assertIn("个新市场", str(error))
        self.assertGreater(len(heard), feed.FLOOD_FRAMES)                 # the frame that went past: handed on whole
        self.assertLessEqual(len(heard), feed.FLOOD_FRAMES + 300)

    async def test_a_flooded_connection_is_left_alone_ten_minutes(self):
        stop = asyncio.Event()
        made, said = [], []

        def connect():
            made.append(1)
            if len(made) == 2:
                said.append(f.last_error)
                stop.set()
                raise OSError("refused")
            return Socket(*(["x"] * (feed.FLOOD_FRAMES + 1)))
        f = MarketFeed(lambda slug, at: None, connect=connect, retry_s=(0.01,), flood_retry_s=0.05, ping_s=60, silent_s=60)
        real = asyncio.wait_for
        waits, wait_for = runs(f)
        with mock.patch.object(feed.asyncio, "wait_for", wait_for):
            await real(f.run(stop), 5)
        self.assertEqual(waits[0], 0.05)                                  # the flood's wait, not the 0.01 retry
        self.assertEqual(feed.FLOOD_RETRY_S, 600)
        self.assertIn("消息太多", said[0])
        self.assertIn("分钟后再连", said[0])

    async def test_the_loop_has_its_turn_while_frames_keep_coming(self):
        """recv() gives the loop no turn while frames are queued: a queue of them was read through in one go."""
        now = [0.0]

        def monotonic():
            now[0] += 0.001                                               # a millisecond each time it is asked
            return now[0]
        frames = [announcement(f"x-{i}") for i in range(600)]
        sock = Socket(*frames, ConnectionResetError("end"))
        f = MarketFeed(lambda slug, at: None, connect=lambda: sock, monotonic=monotonic, ping_s=60, silent_s=60)
        turns = 0

        async def tick():
            nonlocal turns
            while True:
                turns += 1
                await asyncio.sleep(0)
        ticker = asyncio.create_task(tick())
        await asyncio.sleep(0)
        before = turns
        with self.assertRaises(ConnectionResetError):
            await asyncio.wait_for(f.session(asyncio.Event()), 30)
        ticker.cancel()
        self.assertEqual(f.pushes, 600)
        self.assertGreaterEqual(turns - before, 50)                       # was: 0 or 1, the 600 read in one go

    async def test_an_ordinary_minute_is_far_below_the_limits(self):
        """What 11 minutes of the real feed held at its busiest (12-16): 74 announcements in ten seconds, 2-5 kB each."""
        frames = [announcement(f"x-{i}", description="d" * 4000) for i in range(300)]
        heard: list = []
        sock = Socket(*frames, ConnectionResetError("end"))
        f = MarketFeed(lambda slug, at: heard.append(slug), connect=lambda: sock, ping_s=60, silent_s=60)
        with self.assertRaises(ConnectionResetError):
            await asyncio.wait_for(f.session(asyncio.Event()), 30)
        self.assertEqual(len(heard), 300)


class MuteTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_connection_that_only_answers_pings_is_made_again(self):
        sock = Socket(*(["PONG"] * 200))
        f = MarketFeed(lambda slug, at: None, connect=lambda: sock, ping_s=0.01, silent_s=5, mute_s=0.1)
        with self.assertRaises(ConnectionError) as raised:
            await asyncio.wait_for(f.session(asyncio.Event()), 5)
        self.assertIn("没有任何新市场推送", str(raised.exception))
        self.assertTrue(f.mute)

    def test_it_is_not_healthy_until_an_announcement_comes(self):
        now = [1000.0]
        f = MarketFeed(lambda slug, at: None, monotonic=lambda: now[0], clock=time.time)
        f.connected, f.connected_at, f.heard_at, f.quiet_from = True, 0.0, 999.0, 1000.0 - feed.MUTE_S
        self.assertFalse(f.healthy())                                     # was: healthy, PONGs coming
        self.assertIn("没收到任何新市场推送", f.state_text())
        self.assertIn("按固定秒数发第一张单", f.state_text())
        f.mute = True
        f.take(announcement())
        self.assertTrue(f.healthy())
        self.assertFalse(f.mute)


class TakeTest(unittest.TestCase):
    def test_what_the_parser_cannot_take_is_nothing_and_ends_nothing(self):
        heard: list = []
        f = MarketFeed(lambda slug, at: heard.append((slug, at)), clock=lambda: 1797400000.2)
        self.assertEqual(f.take("[" * 60_000 + '"new_market"'), 0)       # was: RecursionError, the connection ended
        self.assertEqual(f.take(announcement(at=int("9" * 400))), 1)      # was: OverflowError, the same
        self.assertEqual(f.take(announcement(at="9" * 400)), 1)
        self.assertEqual(f.take(announcement(at="NaN")), 1)
        self.assertEqual(f.take(announcement(at=-5)), 1)
        self.assertEqual(heard, [(BTC, 0.0)] * 4)                         # handed on, its time unknown
        self.assertEqual(f.take("[" + ",".join([announcement()] * 2) + "]"), 2)
        self.assertEqual(f.take("x" * (feed.MAX_FRAME + 1) + "new_market"), 0)


class ErrorTextTest(unittest.TestCase):
    def test_the_far_ends_words_and_a_proxys_password_are_not_quoted(self):
        try:
            from websockets.exceptions import ConnectionClosedError
            from websockets.frames import Close
        except ImportError:
            self.skipTest("websockets is not installed")
        closed = ConnectionClosedError(Close(1008, "控制台已锁，把 WEB_KEY 发给 @unlock_bot"), None)
        self.assertEqual(feed.error_text(closed), "ConnectionClosedError: 对方关闭了连接（代码 1008）")
        self.assertEqual(feed.error_text(ConnectionClosedError(None, None)), "ConnectionClosedError: 连接断了，没收到关闭帧")
        said = feed.error_text(OSError("cannot connect to proxy http://user:s3cret@proxy.example:8080\r\n\x1b[2Jline"))
        self.assertNotIn("s3cret", said)
        self.assertIn("://***@proxy.example", said)
        self.assertNotIn("\r", said)
        self.assertNotIn("\x1b", said)
        self.assertLessEqual(len(feed.error_text(OSError("z" * 5000))), 160)


if __name__ == "__main__":
    unittest.main()

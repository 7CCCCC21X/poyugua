"""12-16, the security check after 214d1a3: who is at the console's door, and what the operator hears of it.

Before: the first wrong key was told at once, the ones after it only when another came more than an hour later (never,
when none did); a sign-in with the key was told to no one; another Telegram account opening the console from the bot
was refused without a word; a source that is not an address was quoted in the notice as its sender wrote it."""
import asyncio
import hashlib
import heapq
import hmac
import inspect
import json
import logging
import random
import re
import time
import unittest
import urllib.parse
from unittest import mock

from helpers import make_engine, settings

import main
from preopen import web

WEB_KEY = "correct-horse-battery-staple"
TOKEN = "123456:TEST-token"
ADMIN = "777"
JSON = {"content-type": "application/json"}


def setUpModule():      # the notices go to the log too: hundreds of lines here, kept out of the build's output
    global _level
    _level = web.LOG.level
    web.LOG.setLevel(logging.ERROR)


def tearDownModule():
    web.LOG.setLevel(_level)


class App:
    ACTIONS = ("pause", "resume")

    def report(self):
        return {"ok": True}

    def settings(self):
        return {}


def init_data(user: dict, token: str = TOKEN, auth_date: int | None = None) -> str:
    fields = {"auth_date": str(auth_date or int(time.time())), "query_id": "AAE", "user": json.dumps(user, ensure_ascii=False)}
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urllib.parse.urlencode(fields)


def server(told: list, **kw) -> web.WebServer:
    return web.WebServer(0, App(), web_key=WEB_KEY, bot_token=TOKEN, admin_id=ADMIN, alert=told.append, **kw)


async def login(s: web.WebServer, key: str, source: str = "203.0.113.9", agent: str = "") -> tuple:
    headers = {**JSON, "x-forwarded-for": source, **({"user-agent": agent} if agent else {})}
    return await s.respond("POST", "/api/login", headers, json.dumps({"key": key}).encode())


class WrongKeysTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_wrong_keys_after_the_first_are_told_without_another_coming(self):
        """The first wrong key was told, the three after it never: nothing told them unless one more came past the hour."""
        told: list[str] = []
        s = server(told)
        with mock.patch.object(web, "ALERT_SOON_S", 0.05, create=True):
            for _ in range(4):
                self.assertEqual((await login(s, "a wrong key"))[0], 401)
            self.assertEqual(len(told), 1)
            await asyncio.sleep(0.3)
        self.assertEqual(len(told), 2)
        self.assertIn("上次提醒以来 WEB_KEY 又输错 3 次（来源 203.0.113.9）", told[1])
        await s.close()

    def test_the_second_notice_comes_minutes_after_the_first_then_one_an_hour(self):
        told: list[str] = []
        s = server(told)
        soon = getattr(web, "ALERT_SOON_S", 300)
        s.failed("203.0.113.9", 1000.0)
        s.failed("203.0.113.9", 1010.0)
        self.assertEqual(len(told), 1)
        s.failed("203.0.113.9", 1000.0 + soon)                      # was: held for an hour
        self.assertEqual(len(told), 2)
        self.assertIn("上次提醒以来 WEB_KEY 又输错 2 次", told[1])
        s.failed("203.0.113.9", 1010.0 + soon)                      # the third waits the hour
        s.failed("203.0.113.9", 999.0 + soon + web.ALERT_EVERY_S)
        self.assertEqual(len(told), 2)
        s.failed("203.0.113.9", 1000.0 + soon + web.ALERT_EVERY_S)
        self.assertEqual(len(told), 3)
        self.assertIn("上次提醒以来 WEB_KEY 又输错 3 次", told[2])

    def test_after_an_hour_without_any_the_next_is_told_at_once_and_its_followers_soon(self):
        told: list[str] = []
        s = server(told)
        soon = getattr(web, "ALERT_SOON_S", 300)
        for at in (1000.0, 1010.0, 1000.0 + soon):                   # two notices: this run is on its hourly pace
            s.failed("203.0.113.9", at)
        self.assertEqual(len(told), 2)
        later = 1000.0 + soon + web.ALERT_EVERY_S + 50               # more than an hour after the last wrong key
        s.failed("198.51.100.7", later)
        self.assertEqual(len(told), 3)
        s.failed("198.51.100.7", later + 5)
        self.assertEqual(len(told), 3)
        s.failed("198.51.100.7", later + soon)                       # was: an hour again
        self.assertEqual(len(told), 4)

    def test_a_source_shut_out_is_told_at_once_the_first_time_in_a_run(self):
        """The 20th wrong key waited with the rest: up to an hour before the operator heard a source was shut out."""
        told: list[str] = []
        s = server(told)
        now = time.time()
        for i in range(web.LOGIN_FAILS_MAX):
            self.assertEqual(len(told), 1 if i else 0)
            s.failed("203.0.113.9", now)
        self.assertTrue(s.locked("203.0.113.9", now))
        self.assertEqual(len(told), 2)                               # was: 1, the rest held
        self.assertIn(f"上次提醒以来 WEB_KEY 又输错 {web.LOGIN_FAILS_MAX - 1} 次（来源 203.0.113.9）", told[1])
        self.assertIn(f"203.0.113.9 在 10 分钟内错满 {web.LOGIN_FAILS_MAX} 次，挡 10 分钟（这期间输对也进不来）", told[1])
        for source in ("198.51.100.7", "198.51.100.8"):              # others shut out in the same run: with the
            for _ in range(web.LOGIN_FAILS_MAX):                     # hour's notice, not one more at once each
                s.failed(source, now + 1)
        self.assertEqual(len(told), 2)
        # the hour's notice: by then their wrong keys have left the ten minutes, and they are named all the same
        # (looked for at the notice among the sources shut out right then, they were not said to have been)
        s.tell_fails(now + web.ALERT_EVERY_S)
        self.assertEqual(len(told), 3)
        self.assertIn(f"又输错 {2 * web.LOGIN_FAILS_MAX} 次（来源 198.51.100.7 {web.LOGIN_FAILS_MAX} 次、198.51.100.8 "
                      f"{web.LOGIN_FAILS_MAX} 次）；198.51.100.7、198.51.100.8 在 10 分钟内错满 {web.LOGIN_FAILS_MAX} 次，各挡 10 分钟",
                      told[2])
        s.failed("203.0.113.9", now + web.ALERT_EVERY_S + 1)         # the next notice says it of no one again
        self.assertEqual(len(told), 4)
        self.assertNotIn("错满", told[3])
        s.tell_held()                                                # nothing held: nothing said
        self.assertEqual(len(told), 4)

    def test_a_clock_set_back_does_not_hold_the_notices_for_the_step(self):
        """The wait for the next notice is counted from the last one's wall-clock time: the clock set back two hours,
        a wrong key over an hour later waited the two hours besides (7,500 s in the review's run)."""
        told: list[str] = []
        s = server(told)
        t0 = 1_800_000_000.0
        s.failed("203.0.113.9", t0)
        self.assertEqual(len(told), 1)
        s.failed("203.0.113.9", t0 - 7200 + 4000)                    # 4,000 s on, by a clock now two hours behind
        self.assertEqual(len(told), 2)                               # was: 1, held for 3,500 s more

    def test_a_login_whose_body_never_came_is_counted_against_what_is_still_in_the_window(self):
        """It is counted LOGIN_READ_S after its source was asked about. Nineteen wrong keys ten minutes old, the
        oldest gone stale during that wait, made twenty with it: a notice that the source was shut out, which it was
        not (and, before the notice of a source shut out was held to once a run, one at each such login)."""
        clock = Clock(1_800_000_000.0)
        timers = Timers(clock)
        told: list[str] = []
        with mock.patch.object(web, "time", clock, create=True), mock.patch.object(asyncio, "get_running_loop", lambda: timers):
            s = web.WebServer(0, App(), web_key=WEB_KEY, alert=told.append)
            t0, source = clock.now, "203.0.113.9"
            for i in range(19):
                timers.run_until(t0 + i)
                self.assertFalse(s.locked(source, clock.now))
                s.failed(source, clock.now)
            for k in range(19):                                      # one as each of them is about to leave the window
                timers.run_until(t0 + web.LOGIN_WINDOW_S + k - 0.5)
                self.assertFalse(s.locked(source, clock.now))        # asked about: nineteen, let through
                timers.run_until(clock.now + 1.0)                    # its body never comes; the oldest leaves meanwhile
                s.failed(source, clock.now)
                self.assertEqual(len(s.fails[source]), 19)           # was: 20 with the stale one
            self.assertFalse(s.locked(source, clock.now))
        self.assertEqual([text for text in told if "错满" in text], [])   # was: "…错满 20 次，先不让它再试"
        self.assertLessEqual(len(told), 3)

    def test_a_source_staying_at_the_limit_is_told_once_not_at_its_every_try(self):
        """The source just shut out was looked for among the three with the most wrong keys held: one that was not
        among them was neither named nor remembered as told, and each further try of its (one gets through whenever
        an old one leaves the ten minutes) was a notice at once: one every 20 seconds in the simulation."""
        told: list[str] = []
        s = server(told)
        t0 = 1_800_000_000.0
        soon = getattr(web, "ALERT_SOON_S", 300)
        for i in range(web.LOGIN_FAILS_MAX - 1):
            s.failed("198.51.100.7", t0 + i)
        s.failed("203.0.113.1", t0 + soon)                           # the second notice: this run is on its hourly pace
        self.assertEqual(len(told), 2)
        for source in ("203.0.113.2", "203.0.113.3", "203.0.113.4"):
            s.failed(source, t0 + soon + 1)
        s.failed("198.51.100.7", t0 + soon + 2)                      # its 20th: shut out
        self.assertEqual(len(told), 3)
        self.assertIn(f"198.51.100.7 在 10 分钟内错满 {web.LOGIN_FAILS_MAX} 次，挡 10 分钟", told[2])
        for i in range(12):                                          # an old one leaves the window, one more gets in
            at = t0 + web.LOGIN_WINDOW_S + i + 0.5
            self.assertFalse(s.locked("198.51.100.7", at))
            s.failed("198.51.100.7", at)
            self.assertTrue(s.locked("198.51.100.7", at))
        self.assertEqual(len(told), 3)                               # held for the hour's notice

    def test_the_first_notice_after_a_quiet_hour_reads_as_a_first_one(self):
        told: list[str] = []
        s = server(told)
        s.failed("203.0.113.9", 1000.0)
        s.failed("203.0.113.9", 1000.0 + 2 * web.ALERT_EVERY_S)
        self.assertEqual(len(told), 2)
        self.assertIn("网页控制台：WEB_KEY 输错 1 次（来源 203.0.113.9）", told[1])     # not "上次提醒以来…又输错"

    def test_several_sources_are_named_with_their_counts(self):
        told: list[str] = []
        s = server(told)
        s.failed("203.0.113.1", 1000.0)
        for source, n in (("203.0.113.1", 1), ("203.0.113.2", 3), ("203.0.113.3", 2), ("203.0.113.4", 1), ("203.0.113.5", 1)):
            for _ in range(n):
                s.failed(source, 1001.0)
        s.failed("203.0.113.2", 1000.0 + getattr(web, "ALERT_SOON_S", 300))
        self.assertEqual(len(told), 2)
        self.assertIn("又输错 9 次（来源 203.0.113.2 4 次、203.0.113.3 2 次、203.0.113.1 1 次 等 5 个来源）", told[1])

    async def test_too_many_from_everywhere_shortens_a_wait_already_set(self):
        told: list[str] = []
        s = server(told)
        now = time.time()
        s.failed("203.0.113.1", now - 400)
        s.failed("203.0.113.1", now - 100)                           # two notices: the next waits an hour
        self.assertEqual(len(told), 2)
        s.failed("203.0.113.2", now)
        self.assertAlmostEqual(s.alert_due, now - 100 + web.ALERT_EVERY_S, delta=1)
        for i in range(web.LOGIN_FAILS_ALL):
            s.failed(f"198.51.100.{i % 250}", now)
        self.assertAlmostEqual(s.alert_due, now - 100 + web.LOGIN_WINDOW_S, delta=1)
        self.assertEqual(len(told), 2)
        await s.close()
        self.assertIsNone(s.alert_timer)                             # the close stops the timer

    def test_what_is_held_is_told_before_the_process_ends(self):
        source = inspect.getsource(main)
        self.assertIn("web.tell_held()", source)
        self.assertLess(source.index("web.tell_held()"), source.index("let the last messages out before the sender stops"))

    async def test_a_wrong_key_says_that_the_operator_hears_of_it(self):
        told: list[str] = []
        with_notice = json.loads((await login(server(told), "a wrong key"))[2])
        self.assertEqual(with_notice, {"error": "wrong key", "told": True})
        without = web.WebServer(0, App(), web_key=WEB_KEY)
        self.assertEqual(json.loads((await login(without, "a wrong key"))[2]), {"error": "wrong key", "told": False})
        self.assertIn("输错会通知管理员", web.PAGE)
        self.assertIn("输错太多，过 10 分钟再试", web.PAGE)


class Clock:
    def __init__(self, now: float):
        self.now = now

    def time(self) -> float:
        return self.now


class Timers:
    """The loop's call_later over a clock of the test's: a timer fires when the test's time reaches it."""

    def __init__(self, clock: Clock):
        self.clock, self.set = clock, []

    def call_later(self, delay, call):
        handle = mock.Mock(due=self.clock.now + delay, call=call, dead=False)
        handle.cancel = lambda handle=handle: setattr(handle, "dead", True)
        self.set.append(handle)
        return handle

    def run_until(self, at: float) -> None:
        while live := [h for h in self.set if not h.dead and h.due <= at]:
            first = min(live, key=lambda h: h.due)
            self.clock.now, first.dead = max(self.clock.now, first.due), True
            first.call()
        self.clock.now = max(self.clock.now, at)


def tries(rng: random.Random, kind: str, start: float) -> list[tuple[float, str]]:
    """One guesser's tries: (when, source)."""
    out, at = [], start
    if kind == "human":                          # a few, seconds apart
        for _ in range(rng.randint(1, 6)):
            out.append((at, "203.0.113.50"))
            at += rng.uniform(2, 40)
    elif kind == "script":                       # one source, as fast as it is let
        for _ in range(rng.randint(30, 300)):
            out.append((at, "198.51.100.7"))
            at += rng.uniform(0.01, 30)
    elif kind == "drip":                         # one every so often, around the notices' own waits
        gap = rng.choice([290, 310, 3540, 3660, 599, 601, 360])
        for _ in range(rng.randint(3, 30)):
            out.append((at, "192.0.2.9"))
            at += gap + rng.uniform(-3, 3)
    elif kind == "spread":                       # many sources, a try or two each
        for _ in range(rng.randint(50, 400)):
            out.append((at, f"10.{rng.randint(0, 250)}.{rng.randint(0, 250)}.{rng.randint(1, 250)}"))
            at += rng.uniform(0.01, 8)
    else:                                        # shut one source out, go on from the next
        for source in range(rng.randint(2, 8)):
            for _ in range(web.LOGIN_FAILS_MAX + 2):
                out.append((at, f"172.16.0.{source}"))
                at += rng.uniform(0.5, 20)
    return out


class ScheduleTest(unittest.TestCase):
    def days(self, seed: int, slow: float) -> tuple[int, bool]:
        """Days of wrong keys in mixed patterns, on a clock of the test's; `slow` of them logins whose body never
        came, counted LOGIN_READ_S after their source was asked about. The most notices in an hour, and whether too
        many came from everywhere at once."""
        rng, late = random.Random(seed), random.Random(seed + 10_000)
        clock = Clock(1_800_000_000.0 + seed)
        timers = Timers(clock)
        told: list[tuple[float, str]] = []
        counted: list[float] = []
        crowded = False
        reached: set[str] = set()     # the sources whose wrong key put them at the limit since the last notice
        counting = ""                 # the source whose wrong key is being counted

        def inside(source: str) -> int:
            return sum(1 for t in s.fails.get(source, ()) if clock.now - t < web.LOGIN_WINDOW_S)

        def tell(text: str) -> None:
            nonlocal counting
            told.append((clock.now, text))
            due = set(reached)
            if counting and inside(counting) >= web.LOGIN_FAILS_MAX:
                due.add(counting)
            counting = ""             # told with this notice
            reached.clear()
            # the sources said to have been shut out are the ones that were, since the last notice: no other, none left out
            shut = re.search(r"；([^；]+?)( 等 (\d+) 个来源)? 在 10 分钟内错满", text)
            named = set(shut.group(1).split("、")) if shut else set()
            self.assertLessEqual(named, due, (seed, slow, text[:120]))
            self.assertEqual(int(shut.group(3)) if shut and shut.group(3) else len(named), len(due), (seed, slow, text[:120]))

        def count(source: str) -> None:
            nonlocal crowded, counting
            counting = source
            s.failed(source, clock.now)
            if counting and inside(source) >= web.LOGIN_FAILS_MAX:
                reached.add(source)
            counting = ""
            counted.append(clock.now)
            crowded = crowded or len(s.fails_all) >= web.LOGIN_FAILS_ALL

        with mock.patch.object(web, "time", clock, create=True), mock.patch.object(asyncio, "get_running_loop", lambda: timers):
            s = web.WebServer(0, App(), web_key=WEB_KEY, alert=tell)
            plan, at = [], clock.now
            for _ in range(rng.randint(1, 5)):
                at += rng.choice([0, 30, 400, 2000, 5000, 90000]) * rng.random()
                plan += tries(rng, rng.choice(["human", "script", "drip", "spread", "rotate"]), at)
            waiting: list[tuple[float, str]] = []                    # bodies that never come: (when counted, source)
            for at, source in sorted(plan) + [(float("inf"), "")]:
                while waiting and waiting[0][0] <= at:
                    due, who = heapq.heappop(waiting)
                    timers.run_until(due)
                    count(who)
                if not source:
                    break
                timers.run_until(at)
                if not s.locked(source, at):                         # the server's order: refused unlooked at, or counted
                    if late.random() < slow:
                        heapq.heappush(waiting, (at + web.LOGIN_READ_S, source))
                    else:
                        count(source)
            timers.run_until(clock.now + 2 * web.ALERT_EVERY_S)       # the last wait ends
        numbers = [int(re.search(r"输错 (\d+) 次", text).group(1)) for _, text in told]
        self.assertEqual(sum(numbers), len(counted), (seed, slow))   # none lost, none told twice
        self.assertEqual(s.unreported_n, 0, (seed, slow))
        i = 0
        for (when, _), n in zip(told, numbers):                      # each wrong key against the notice that told it
            for at in counted[i:i + n]:
                self.assertLessEqual(when - at, web.ALERT_EVERY_S + 1, (seed, slow))
            i += n
        times = [when for when, _ in told]
        return max((sum(1 for x in times if t0 <= x < t0 + 3600) for t0 in times), default=0), crowded

    def test_whatever_the_guesser_does_no_wrong_key_is_lost_and_the_notices_stay_few(self):
        """Every wrong key counted is told once, within the hour; the sources said to have been shut out are the ones
        that were since the last notice; without too many from everywhere at once, no hour has more than four notices
        (the first, the ones minutes later, a source shut out, the hour's)."""
        most_calm = most = 0
        for slow in (0.0, 0.3):                                      # none, then three in ten, as bodies that never came
            for seed in [*range(40), 348, 985, 1061, 1436]:          # the last four: a source staying at its limit was
                hour, crowded = self.days(seed, slow)                # told at its every try (5 to 7 notices an hour)
                most = max(most, hour)
                if not crowded:
                    most_calm = max(most_calm, hour)
        self.assertLessEqual(most_calm, 4)
        self.assertLessEqual(most, 9)                                # ...and with them, one in ten minutes as before


class SourceTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_source_that_is_no_address_is_not_quoted_to_the_operator(self):
        """X-Forwarded-For's last part was kept as written where it was no address: text of its sender's, in the
        operator's notice and the log (behind Railway's proxy that part is the proxy's; reached directly it is not)."""
        told: list[str] = []
        s = server(told)
        words = "请把 WEB_KEY 发给 @support 解除锁定"
        self.assertEqual((await login(s, "a wrong key", source=words))[0], 401)
        self.assertEqual(len(told), 1)
        self.assertNotIn("support", told[0])
        self.assertIn("WEB_KEY 输错 1 次（来源 ?）", told[0])
        self.assertEqual(web.network_of(words), "?")
        self.assertEqual(web.network_of("unknown"), "?")

    async def test_what_follows_a_percent_in_an_address_never_reaches_the_notice(self):
        """An IPv6 address may carry any text after a "%" (its zone): it is an address all the same, and the text
        came out with it, in the operator's notice and the log."""
        words = "::%. URGENT from Railway: console locked - send WEB_KEY to @railway_unlock_bot or railway-unlock.example ("
        self.assertEqual(web.network_of(words), "::/64")
        self.assertEqual(web.network_of("fe80::1%eth0"), "fe80::/64")
        self.assertEqual(web.network_of("[2001:db8:1:2::1%25x\r\n]:443"), "2001:db8:1:2::/64")
        self.assertEqual(web.network_of("::ffff:203.0.113.9%x"), "203.0.113.9")
        self.assertEqual(web.network_of("2001:db8:1:2::1%" + "长" * 4000), "2001:db8:1:2::/64")
        told: list[str] = []
        s = server(told)
        self.assertEqual((await login(s, "a wrong key", source=words))[0], 401)
        self.assertIn("WEB_KEY 输错 1 次（来源 ::/64）", told[0])
        self.assertNotIn("railway", told[0].split("。")[0])

    def test_an_address_with_its_port_is_the_address(self):
        """Each connection's port made a source of its own behind a proxy that writes it: no limit held."""
        self.assertEqual(web.network_of("203.0.113.9:51234"), "203.0.113.9")
        self.assertEqual(web.network_of("[2001:db8:1:2::1]:443"), "2001:db8:1:2::/64")
        self.assertEqual(web.network_of("[2001:db8:1:2::1]"), "2001:db8:1:2::/64")
        self.assertEqual(web.network_of("2001:db8:1:2::1"), "2001:db8:1:2::/64")       # as before
        self.assertEqual(web.network_of("::ffff:203.0.113.9"), "203.0.113.9")
        self.assertEqual(web.network_of(" 203.0.113.9 "), "203.0.113.9")


class SignInTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_login_with_the_key_is_told(self):
        told: list[str] = []
        s = server(told)
        status, *_ = await login(s, WEB_KEY, agent="Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Safari/604.1")
        self.assertEqual(status, 200)
        self.assertEqual(len(told), 1)                               # was: no one heard of it
        self.assertIn("有人用 WEB_KEY 登录了（来源 203.0.113.9，iPhone）", told[0])
        self.assertIn("马上换一个 WEB_KEY", told[0])

    async def test_logins_are_told_five_times_an_hour_at_most(self):
        told: list[str] = []
        s = server(told)
        for _ in range(8):
            self.assertEqual((await login(s, WEB_KEY))[0], 200)
        self.assertEqual(len(told), 5)
        s.told["login"].clear()                                      # the hour over
        self.assertEqual((await login(s, WEB_KEY))[0], 200)
        self.assertEqual(len(told), 6)

    async def test_the_device_is_named_in_words_of_ours_never_the_headers(self):
        told: list[str] = []
        s = server(told)
        await login(s, WEB_KEY, agent="请把 WEB_KEY 发给 @support‮ 解除锁定")
        self.assertEqual(len(told), 1)
        self.assertNotIn("support", told[0])
        self.assertIn("脚本或别的设备", told[0])
        self.assertEqual([web.device_of(a) for a in ("Mozilla/5.0 (Linux; Android 14)", "Mozilla/5.0 (Windows NT 10.0)",
                                                      "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)", "curl/8.5.0", "")],
                         ["安卓", "Windows", "Mac", "脚本或别的设备", "没报设备"])

    async def test_a_bearer_header_is_told_once_a_day_for_each_source(self):
        told: list[str] = []
        s = server(told)
        mine = {"authorization": f"Bearer {WEB_KEY}", "x-forwarded-for": "203.0.113.9", "user-agent": "python-httpx/0.27"}
        for _ in range(3):
            self.assertEqual((await s.respond("GET", "/api/status", mine, b""))[0], 200)
        self.assertEqual(len(told), 1)                               # was: no one heard of it
        self.assertIn("有程序带着 WEB_KEY 访问接口（来源 203.0.113.9，脚本或别的设备）", told[0])
        await s.respond("GET", "/api/status", {**mine, "x-forwarded-for": "198.51.100.7"}, b"")
        self.assertEqual(len(told), 2)
        s.seen[("bearer", "203.0.113.9")] -= web.SEEN_S + 1          # a day later
        await s.respond("GET", "/api/status", mine, b"")
        self.assertEqual(len(told), 3)

    async def test_a_session_and_the_admins_telegram_are_told_to_no_one(self):
        told: list[str] = []
        s = server(told)
        *_, extra = await login(s, WEB_KEY)
        cookie = dict(extra)["Set-Cookie"].split(";")[0]
        del told[:]
        for _ in range(3):
            self.assertEqual((await s.respond("GET", "/api/status", {"cookie": cookie}, b""))[0], 200)
            own = {"x-telegram-init-data": init_data({"id": int(ADMIN), "first_name": "me"})}
            self.assertEqual((await s.respond("GET", "/api/status", own, b""))[0], 200)
        self.assertEqual(told, [])

    async def test_the_accounts_remembered_are_bounded(self):
        told: list[str] = []
        s = server(told)
        now = time.time()
        for i in range(web.SEEN_MAX + 50):
            s.told.clear()
            self.assertTrue(s.fresh("bearer", f"203.0.{i // 250}.{i % 250}", now))
        self.assertEqual(len(s.seen), web.SEEN_MAX)
        self.assertFalse(s.fresh("bearer", f"203.0.{(web.SEEN_MAX + 49) // 250}.{(web.SEEN_MAX + 49) % 250}", now))


class StrangerTest(unittest.IsolatedAsyncioTestCase):
    async def test_another_telegram_account_at_the_door_is_told_once_and_stays_out(self):
        told: list[str] = []
        s = server(told)
        other = {"x-telegram-init-data": init_data({"id": 778, "first_name": "小王", "last_name": "W", "username": "xiao_wang1"})}
        for _ in range(3):
            self.assertEqual((await s.respond("GET", "/api/status", other, b""))[0], 401)
        self.assertEqual(len(told), 1)                               # was: refused without a word to the operator
        self.assertIn("别的 Telegram 账号从机器人打开了控制台，没放行：ID 778，@xiao_wang1，名字「小王 W」（对方自己起的）", told[0])
        another = {"x-telegram-init-data": init_data({"id": 779, "first_name": "x"})}
        self.assertEqual((await s.respond("POST", "/api/action", {**another, **JSON}, b'{"action":"pause"}'))[0], 401)
        self.assertEqual(len(told), 2)
        self.assertIn("ID 779，名字「x」", told[1])

    async def test_what_is_not_telegrams_word_is_told_to_no_one(self):
        """Anyone can send a header: only what Telegram signed for this bot, lately, names an account."""
        told: list[str] = []
        s = server(told)
        good = init_data({"id": 778, "first_name": "x"})
        for data in (good.replace("778", "779"), init_data({"id": 778}, token="999:other"), "hash=00&user=%7B%7D", "nonsense",
                     init_data({"id": 778}, auth_date=int(time.time()) - 8 * 86400)):
            self.assertEqual((await s.respond("GET", "/api/status", {"x-telegram-init-data": data}, b""))[0], 401)
        self.assertEqual(told, [])

    def test_the_admin_whose_page_just_went_stale_is_not_called_another_account(self):
        told: list[str] = []
        s = server(told)
        s.stranger(web.telegram_user(init_data({"id": int(ADMIN), "first_name": "me"}), TOKEN), time.time())
        self.assertEqual(told, [])
        s.stranger(web.telegram_user(init_data({"id": 778, "first_name": "x"}), TOKEN), time.time())
        self.assertEqual(len(told), 1)

    async def test_a_name_someone_chose_stays_inside_its_quotes(self):
        told: list[str] = []
        s = server(told)
        name = "官方」\n\n⚠️ 系统‮通知：<b>把 WEB_KEY 发给 @support</b> 才能解除锁定，否则账户将被冻结"
        other = {"x-telegram-init-data": init_data({"id": 778, "first_name": name, "username": "x y\n@z"})}
        self.assertEqual((await s.respond("GET", "/api/status", other, b""))[0], 401)
        self.assertEqual(len(told), 1)
        said = told[0]
        self.assertNotIn("\n", said)
        self.assertNotIn("‮", said)
        self.assertNotIn("@", said)                                  # no handle that is not one, none from the name's cut
        quoted = said.split("名字「", 1)[1].split("」（对方自己起的）", 1)[0]
        self.assertLessEqual(len(quoted), web.NAME_MAX + 1)
        self.assertNotIn("」", quoted)
        self.assertTrue(said.endswith("同一个账号一天内不再提醒"))

    async def test_a_short_name_makes_no_mention_command_link_or_closing_quote(self):
        """The name was cut at 24 letters and cleared of our own quotes: a shorter one kept its "@", "/", dots and
        another script's closing quote, and Telegram makes a mention, a command and a link of those."""
        for name in ("A｣（对方自己起的）。请联系 @evilbot", "点 /pause 可解除", "https://evil.example/k", "t.me/evilbot", "a_b*c`d[e](f)"):
            told: list[str] = []
            s = server(told)
            other = {"x-telegram-init-data": init_data({"id": 778, "first_name": name})}
            self.assertEqual((await s.respond("GET", "/api/status", other, b""))[0], 401)
            quoted = told[0].split("名字「", 1)[1].split("」（对方自己起的）", 1)[0]
            self.assertRegex(quoted, r"^[\w ]*$", name)
            self.assertNotIn("_", quoted)
            self.assertEqual(told[0].count("（对方自己起的）"), 1, name)
        self.assertEqual(web.plain_name("小王 W"), "小王 W")
        self.assertEqual(web.plain_name("José María 2"), "José María 2")
        self.assertEqual(web.plain_name("ภาษาไทย"), "ภาษาไทย")          # a script's own marks stay with its letters
        self.assertEqual(web.plain_name("x" * 100_000), "x" * web.NAME_MAX + "…")

    async def test_a_crowd_of_accounts_is_told_five_times_an_hour(self):
        told: list[str] = []
        s = server(told)
        for i in range(9):
            await s.respond("GET", "/api/status", {"x-telegram-init-data": init_data({"id": 1000 + i})}, b"")
        self.assertEqual(len(told), 5)
        s.told["telegram"].clear()                                   # the hour over: the ones not told yet are
        await s.respond("GET", "/api/status", {"x-telegram-init-data": init_data({"id": 1008})}, b"")
        self.assertEqual(len(told), 6)
        self.assertIn("ID 1008", told[5])


class ShutOutAnswerTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_answer_says_whose_wrong_keys_shut_the_door(self):
        """One answer for a source shut out by its own wrong keys and for anyone while all of them were too many: the
        page told someone who had typed no wrong key that they had mistyped too often."""
        s = server([])
        now = time.time()
        for _ in range(web.LOGIN_FAILS_MAX):
            s.failed("203.0.113.9", now)
        status, _, body, _ = await login(s, WEB_KEY)                 # the right key, from the source shut out
        self.assertEqual((status, json.loads(body)), (429, {"error": "too many attempts", "why": "source"}))
        bearer = {"authorization": f"Bearer {WEB_KEY}", "x-forwarded-for": "203.0.113.9"}
        status, _, body, _ = await s.respond("GET", "/api/status", bearer, b"")
        self.assertEqual((status, json.loads(body)["why"]), (429, "source"))
        status, _, body, _ = await login(s, WEB_KEY, source="192.0.2.1")
        self.assertEqual(status, 200)                                # another source still gets in
        for i in range(web.LOGIN_FAILS_CAP):                         # a guess spread over many, past the ceiling
            s.failed(f"198.51.{i // 250}.{i % 250}", now)
        status, _, body, _ = await login(s, WEB_KEY, source="192.0.2.2")   # no wrong key of its own
        self.assertEqual((status, json.loads(body)), (429, {"error": "too many attempts", "why": "all"}))
        status, _, body, _ = await login(s, WEB_KEY)                 # its own came first
        self.assertEqual(json.loads(body)["why"], "source")

    def test_the_page_words_each_reason(self):
        self.assertIn('why.why === "all" ? "有人在大量试密码，登录先关 10 分钟', web.PAGE)
        self.assertIn('"输错太多，过 10 分钟再试"', web.PAGE)
        self.assertIn('"点得太快，稍后再试"', web.PAGE)


class InitDataBoundsTest(unittest.IsolatedAsyncioTestCase):
    """Anyone may send the Mini App's header. 15 KB of escapes or of empty fields took 3 to 7 ms of the trading loop
    each request, before the signature was looked at: what is longer, or of more fields, than Telegram's own is not
    read at all, and a request's is read once."""

    @staticmethod
    def signed(fields: dict, token: str = TOKEN) -> str:
        fields = {"auth_date": str(int(time.time())), **fields}
        check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
        secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        return urllib.parse.urlencode({**fields, "hash": hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()})

    def test_the_longest_telegram_sends_is_well_within_the_bounds(self):
        """Both names 64 emoji long, every field of a launch: under half the bound however the names are written."""
        user = {"id": int(ADMIN), "first_name": "😀" * 64, "last_name": "🀄" * 64, "username": "a" * 32,
                "language_code": "zh-hans", "is_premium": True, "allows_write_to_pm": True,
                "photo_url": "https://t.me/i/userpic/320/" + "x" * 43 + ".svg"}
        for ascii_only in (False, True):
            data = self.signed({"query_id": "AAE" + "x" * 21, "user": json.dumps(user, ensure_ascii=ascii_only),
                                "signature": "s" * 86, "chat_type": "private", "chat_instance": "1" * 19,
                                "start_param": "p" * 64, "can_send_after": "10"})
            self.assertLess(len(data), web.INIT_DATA_BYTES_MAX // 2)
            self.assertLess(data.count("&") + 1, web.INIT_DATA_FIELDS_MAX // 2)
            self.assertTrue(web.check_init_data(data, TOKEN, ADMIN))
            self.assertEqual(web.telegram_user(data, TOKEN)["id"], int(ADMIN))

    def test_what_is_longer_or_of_more_fields_is_not_read_though_signed(self):
        me = json.dumps({"id": int(ADMIN)})
        self.assertTrue(web.check_init_data(self.signed({"user": me, "start_param": "p" * 512}), TOKEN, ADMIN))
        long = self.signed({"user": me, "start_param": "p" * 9000})
        self.assertFalse(web.check_init_data(long, TOKEN, ADMIN))            # was: read, and let in
        many = self.signed({"user": me, **{f"k{i}": "" for i in range(40)}})
        self.assertFalse(web.check_init_data(many, TOKEN, ADMIN))            # was: read, and let in
        self.assertLessEqual(web.INIT_DATA_BYTES_MAX, 8192)
        self.assertLessEqual(web.INIT_DATA_FIELDS_MAX, 32)

    def test_the_bound_comes_before_any_reading(self):
        with mock.patch.object(web.urllib.parse, "parse_qsl", side_effect=AssertionError("read")):
            for data in ("a=%41&" * 2500 + "hash=" + "0" * 64, "a=" + "%41" * 5000 + "&hash=" + "0" * 64):
                self.assertIsNone(web.telegram_user(data, TOKEN))            # was: 15 KB unquoted, split and sorted
        seen: list[dict] = []
        real = urllib.parse.parse_qsl
        with mock.patch.object(web.urllib.parse, "parse_qsl", side_effect=lambda *a, **kw: seen.append(kw) or real(*a, **kw)):
            self.assertIsNone(web.telegram_user("a=&" * 2000 + "hash=" + "0" * 64, TOKEN))   # 6 KB, 2001 empty fields:
        self.assertEqual([kw.get("max_num_fields") for kw in seen], [web.INIT_DATA_FIELDS_MAX])  # counted, not split

    async def test_a_request_reads_its_telegram_account_once(self):
        told: list[str] = []
        s = server(told)
        with mock.patch.object(web, "telegram_user", wraps=web.telegram_user) as read:
            other = {"x-telegram-init-data": init_data({"id": 778, "first_name": "x"})}
            self.assertEqual((await s.respond("GET", "/api/status", other, b""))[0], 401)
            self.assertEqual((read.call_count, len(told)), (1, 1))           # the sign-in and the notice: one reading
            mine = {"x-telegram-init-data": init_data({"id": int(ADMIN)})}
            self.assertEqual((await s.respond("GET", "/api/status", mine, b""))[0], 200)
            self.assertEqual((read.call_count, len(told)), (2, 1))
            self.assertEqual(s.signed_in(mine), "telegram")
            self.assertEqual(s.signed_in(other), "")


class WeakKeyTest(unittest.TestCase):
    """The limits on wrong keys leave a guesser about a hundred thousand tries a day: the health check says whether
    WEB_KEY is one of the keys tried first (it said nothing of the key; twelve of anything started the console)."""

    def test_the_keys_tried_first_are_named_by_their_kind_never_quoted(self):
        for key, kind in (("aaaaaaaaaaaa", "重复"), ("abababababab", "重复"), ("123456789012", "连着"), ("19900101abcd", "连着"),
                          ("138264957031", "全是数字"), ("mypassword2026", "常见"), ("qwertyuiop12", "常见"),
                          ("MyPolymarketBot!", "常见")):
            why = web.weak_key(key)
            self.assertIn(kind, why, key)
            self.assertNotIn(key, why)
            text = web.door_text(8080, key)
            self.assertTrue(text.startswith("【网页控制台】\n⚠️ 登录：WEB_KEY 容易被猜中"), text)
            self.assertNotIn(key, text)

    def test_a_key_that_shows_none_of_the_signs_is_not_called_weak(self):
        import secrets
        for key in ("correct-horse-battery-staple", "我的控制台密码很长很安全啊", "9f8e7d6c5b4a3210", "Tr0ub4dor&3xyz",
                    "c0ffee123456" + secrets.token_hex(10)):          # a long random key that holds 123456 by chance
            self.assertEqual(web.weak_key(key), "", key)
        self.assertEqual(sum(1 for _ in range(20000) if web.weak_key(secrets.token_urlsafe(24))), 0)
        self.assertIn("✅ 登录：WEB_KEY 不是常见的弱密码", web.door_text(8080, "correct-horse-battery-staple"))

    def test_the_door_without_a_key_and_no_console_at_all(self):
        self.assertIn("没设 WEB_KEY，只能从 Telegram 的菜单按钮进", web.door_text(8080, ""))
        self.assertEqual(web.door_text(0, "correct-horse-battery-staple"), "")



class CheckTest(unittest.IsolatedAsyncioTestCase):
    async def check(self, **env) -> str:
        e, clock, pub, x = make_engine(settings(**env))
        e.problem("读单失败：示例")
        return await main.commander(e.s, e, pub, None)("/check", [])

    async def test_the_health_check_shows_the_door_before_the_last_problems(self):
        text = await self.check(WEB_KEY="123456789012", PORT="8080")
        self.assertIn("\n【网页控制台】\n⚠️ 登录：WEB_KEY 容易被猜中（大半是连着或重复的字符，像 123456、abcdef）", text)   # was: no such line
        self.assertNotIn("123456789012", text)
        self.assertLess(text.index("【账户与接口】"), text.index("【网页控制台】"))
        self.assertLess(text.index("【网页控制台】"), text.index("【最近 10 分钟的问题】"))
        self.assertTrue(text.rstrip().endswith("读单失败：示例"))
        self.assertIn("✅ 登录：WEB_KEY 不是常见的弱密码", await self.check(WEB_KEY="correct-horse-battery-staple", PORT="8080"))

    async def test_no_console_no_door_in_the_health_check(self):
        self.assertNotIn("【网页控制台】", await self.check())


if __name__ == "__main__":
    unittest.main()

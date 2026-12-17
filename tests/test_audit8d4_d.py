"""12-17 security audit of 8d4d4fb, group D (secrets in what is kept and shown, the exports, the interpreter's own
prints): each finding that held, with its case. Each case fails on 8d4d4fb, but the one marked "kept": what a fix must
not take away, true there too."""
import gzip
import io
import json
import logging
import os
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from helpers import T0, make_engine, real_dial, settings, tick

import main
from preopen import engine as eng
from preopen import export, feed, gamma, journal, redact, refusals, xlsx
from preopen import markets as mk
from preopen.exchange import Cancelled

KEY = "0x" + "5e" * 32   # a key as an error's words might quote it


def piece(text) -> bool:
    """Whether ten of the key's hex digits are in the text (a key cut in two is a leak too)."""
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    return "5e" * 5 in str(text).lower()


class Words(unittest.IsolatedAsyncioTestCase):
    """Each case registers its own secrets; the words registered before it are put back after it, or by rotate()."""

    def setUp(self):
        self.before = (set(redact._words), redact._state)
        redact.register(KEY)

    def tearDown(self):
        self.rotate()

    def rotate(self):
        """The key changed since (another account bound, the API key made anew): it is no longer registered, and what
        was kept with it in its words is no longer blotted out on its way out."""
        redact._words.clear()
        redact._words.update(self.before[0])
        redact._state = self.before[1]


# ---------------------------------------------------------------- P1-9 (1): a proxy's password
class ProxyPasswordTest(Words):
    async def test_a_proxy_written_without_its_scheme(self):
        """websockets quotes a proxy it cannot use whole (InvalidProxy); one written user:password@host:port, which
        httpx takes as it is, was neither registered nor caught by feed.error_text (://…@ alone): the password went to
        the log line and the feed's 🩺 line. The connection is refused before anything is sent (no network)."""
        try:
            import websockets  # noqa: F401
        except ImportError:
            self.skipTest("websockets is not installed")
        proxy = "alice:Pr0xy-Passw0rd@127.0.0.1:9"
        redact.register(*main.proxy_secrets({"WSS_PROXY": proxy, "PATH": "/usr/bin"}))
        env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
        with mock.patch.dict(os.environ, {**env, "WSS_PROXY": proxy}, clear=True):
            with self.assertRaises(Exception) as caught:
                async with real_dial(feed.URL):
                    pass
        self.assertIn("Pr0xy-Passw0rd", str(caught.exception))          # the library's own words
        said = feed.error_text(caught.exception)
        self.assertNotIn("Pr0xy-Passw0rd", said)                         # was: InvalidProxy: alice:Pr0xy-Passw0rd@…
        self.assertIn("127.0.0.1:9", said)

    def test_every_proxy_variable_and_form(self):
        words = main.proxy_secrets({"https_proxy": "http://bob:p%40ss-w0rd-2@proxy.example:8080",
                                    "ALL_PROXY": "socks5://T0ken-as-the-user@proxy.example:1080",
                                    "HTTP_PROXY": "http://proxy.example:8080", "NO_PROXY": "localhost,127.0.0.1",
                                    "PATH": "/usr/bin:/bin"})
        self.assertTrue({"bob:p%40ss-w0rd-2", "p%40ss-w0rd-2", "p@ss-w0rd-2", "T0ken-as-the-user"} <= set(words))
        self.assertEqual({w for w in words if w}, {"bob:p%40ss-w0rd-2", "p%40ss-w0rd-2", "p@ss-w0rd-2", "T0ken-as-the-user"})

    def test_main_registers_them(self):
        seen: list[str] = []
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("PREOPEN_", "POLY_", "LIVE", "WEB_", "TELEGRAM_"))}
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(os.environ, {**clean, "PREOPEN_DB": str(Path(d) / "preopen.sqlite3"), "PREOPEN_MARKETS": "btc",
                                             "HTTPS_PROXY": "http://carol:Th1rd-Passw0rd@proxy.example:8080"}, clear=True), \
                mock.patch.object(main, "setup_logging", lambda level, secrets=None: seen.extend(secrets or [])), \
                mock.patch("builtins.print"):
            self.assertEqual(main.main(["status"]), 0)
        self.assertIn("Th1rd-Passw0rd", seen)                              # was: not among the secrets


# ---------------------------------------------------------------- P1-9 (1): blotted out before it is cut
class GammaHealthTest(Words):
    def test_the_last_error_is_blotted_out_before_it_is_cut(self):
        """The public reads' latest error was cut at 120 characters for 🩺 before anything blotted it out: a key across
        the cut left a piece that no longer matched it."""
        api = gamma.PublicApi(client=mock.Mock())
        api.last_error = "gamma-api.polymarket.com ConnectError " + "y" * 70 + KEY
        self.assertFalse(piece(redact.redact(api.health())))           # was: 12 of its characters, the page and Telegram


# ---------------------------------------------------------------- P1-9 (1): the error texts kept in the ledger
class KeptTextsTest(Words):
    """The exchange's words and the errors the ledger keeps were blotted out only on their way out, by the keys
    registered then: kept as they were, a key changed since came out of the ledger file and its exports."""

    async def resting(self):
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"))
        self.addCleanup(e.ledger.close)
        pub.list_window("btc", T0 + 1800)
        await tick(e)
        (q,) = [q for q in e.ledger.rows.values() if q["start"] == T0 + 1800]
        return e, clock, x, q

    def assert_kept_blotted(self, e, q):
        self.rotate()
        stored = [r[0] for r in e.ledger.conn.execute("SELECT data FROM quotes")]
        stored += [r[0] for r in e.ledger.conn.execute("SELECT v FROM kv")]
        self.assertFalse(any(piece(s) for s in stored))                 # was: the whole key, in the ledger as stored
        parts, _, _ = export.jsonl_gz([q])
        self.assertFalse(piece(gzip.decompress(parts[0])))              # ...and in /export 账本

    async def test_a_cancels_answer_kept_as_the_orders_note(self):
        e, clock, x, q = await self.resting()
        e.mark_cancelled(Cancelled(set(), {q["orders"]["up"]["id"]: f"order already canceled; ref {KEY}"}))
        self.assertEqual(q["orders"]["up"]["state"], "gone")
        self.assert_kept_blotted(e, q)

    async def test_the_trades_error_of_an_unknown_order(self):
        e, clock, x, q = await self.resting()
        o = q["orders"]["up"]
        o.update(state="unknown", hash="0x" + "ab" * 32)
        e.id_is_hash = True

        async def trades_of(*a, **k):
            raise RuntimeError(f"Request to https://clob.polymarket.com/data/trades failed: {KEY}")
        e.trades_of = trades_of
        clock.t = float(q["expiration"]) + eng.UNVERIFIED_AFTER_S + 1
        await e.unknown_expired(q, "up")
        self.assertEqual(o["state"], "not_found")
        self.assertIn("成交记录一直读不到", o["note"])
        self.assert_kept_blotted(e, q)

    async def test_the_final_reads_error(self):
        e, clock, x, q = await self.resting()
        o = q["orders"]["up"]
        o.update(state="gone", gone=clock.t, read_tries=eng.FINAL_TRIES - 1)

        async def order(oid):
            raise RuntimeError(f"400 Bad Request: invalid signature {KEY}")
        x.order = order
        clock.t = max(float(q["expiration"]) + eng.EXPIRED_MARGIN_S, q["start"]) + 1
        await e.read_final(q, "up")
        self.assertEqual(o["state"], "final")
        self.assertIn("最终记录一直读不到", o["note"])
        self.assert_kept_blotted(e, q)

    async def test_a_pauses_detail(self):
        e, clock, x, q = await self.resting()
        e.pause("切换到模拟盘没完成", f"撤单时出错（invalid api key {KEY}）")
        self.assertIn("撤单时出错", json.loads(e.ledger.get("pause_note"))["detail"])
        self.assert_kept_blotted(e, q)


# ---------------------------------------------------------------- P1-9 (2): half a character in the exports
WORDS = json.loads('{"error": "invalid order \\ud83d"}')["error"]   # a JSON answer cut in the middle of an emoji


class LoneSurrogateTest(unittest.TestCase):
    """Half a character in the exchange's words (Python's json takes "\\ud83d" alone) failed the encoding of the whole
    export holding it: the workbook (its 拒单 sheet, its quotes), the CSVs, the ledger's raw records."""

    def test_the_workbook(self):
        log = [{"at": T0, "slug": mk.slug_of("btc", T0), "coin": "btc", "start": T0, "level": 0, "code": "invalid_order",
                "words": WORDS + " 😀", "http": 400, "status": "rejected"}]
        book = xlsx.workbook([xlsx.Sheet("拒单", refusals.table(log))])   # was: UnicodeEncodeError
        with zipfile.ZipFile(io.BytesIO(book)) as z:
            sheet = z.read("xl/worksheets/sheet1.xml").decode("utf-8")
        self.assertIn("invalid order  😀", sheet)                          # a whole character kept

    def test_the_csv(self):
        text = journal.to_csv([["结束原因"], ["交易所只拒这一场：涨 invalid_order " + WORDS + " 😀"]])
        self.assertIn("invalid order  😀", text.encode("utf-8").decode("utf-8"))   # was: UnicodeEncodeError

    def test_the_ledgers_raw_records(self):
        parts, _, _ = export.jsonl_gz([{"orders": {"up": {"error": WORDS}}}])   # was: UnicodeEncodeError
        self.assertEqual(json.loads(gzip.decompress(parts[0]))["orders"]["up"]["error"], WORDS)   # read back as kept
        files, _, _ = export.raw_ledger(lambda lo, hi: iter([]), None, "全部", T0, {"refusals": [{"words": WORDS}]})
        self.assertEqual(json.loads(files[-1][1])["refusals"][0]["words"], WORDS)

    def test_kept_a_text_that_begins_as_a_formula_stays_text(self):
        """Kept (the formula injection claimed for the workbook does not hold): text is written as an inline string,
        which no spreadsheet evaluates (a formula is an <f>); a ' put before it would be shown in the cell."""
        book = xlsx.workbook([xlsx.Sheet("拒单", [["原话"], ['=HYPERLINK("http://x.example","y")'], ["-5"], [-5.0]])])
        with zipfile.ZipFile(io.BytesIO(book)) as z:
            sheet = z.read("xl/worksheets/sheet1.xml").decode("utf-8")
        self.assertNotIn("<f>", sheet)
        self.assertIn('t="inlineStr"><is><t xml:space="preserve">=HYPERLINK(', sheet)
        self.assertIn("<v>-5</v>", sheet)                                   # a number stays a number


# ---------------------------------------------------------------- P3-4: what the interpreter prints by itself
class LoneSurrogateSaidTest(unittest.IsolatedAsyncioTestCase):
    """...and the page's answers (WebServer._json) and the messages to Telegram (Telegram._post): half a character
    failed the encoding of the whole answer, or of the message (dropped after its retries)."""

    def test_the_pages_answer(self):
        from preopen import web
        status, kind, body, _ = web.WebServer._json(200, {"error": WORDS})
        self.assertEqual(json.loads(body)["error"], "invalid order ?")      # was: UnicodeEncodeError

    async def test_a_message_to_telegram(self):
        from preopen import telegram
        sent = []

        class Http:
            async def post(self, url, json):
                json_text = __import__("json").dumps(json, ensure_ascii=False).encode("utf-8")   # as httpx encodes it
                sent.append(json_text)

                class R:
                    @staticmethod
                    def json():
                        return {"ok": True, "result": True}
                return R()
        tg = telegram.Telegram("1:x", "7", http=Http())
        await tg._post("sendMessage", chat_id="7", text=f"❌ {WORDS}")
        self.assertIn("invalid order ?", sent[0].decode())


class LoneSurrogateKeptTest(unittest.IsolatedAsyncioTestCase):
    """Half a character in a key-value note (a pause's detail, the refusal log), which SQLite does not take: Engine.put
    caught only sqlite3.Error and OSError, so the error went out of pause() after paused=1 and before its orders were
    cancelled. Written now with a ? for it (Ledger.put)."""

    async def test_a_pause_with_half_a_character_in_its_detail_still_cancels(self):
        e, clock, pub, x = make_engine(settings(PREOPEN_MARKETS="btc"))
        self.addCleanup(e.ledger.close)
        pub.list_window("btc", T0 + 1800)
        await tick(e)
        (q,) = [q for q in e.ledger.rows.values() if q["start"] == T0 + 1800]
        self.assertEqual(q["phase"], "active")
        e.pause("切换到模拟盘没完成", f"撤单时出错（{WORDS}）")              # was: UnicodeEncodeError, nothing cancelled
        self.assertTrue(e.paused)
        self.assertNotEqual(q["phase"], "active")
        self.assertIn("invalid order ?", json.loads(e.ledger.get("pause_note"))["detail"])


class UnraisableTest(Words):
    def test_an_exception_in_a_finalizer_goes_through_the_redacting_log_lines(self):
        """An exception no one could catch (raised in a __del__) was printed by the interpreter to stderr, past the
        redacting log lines, key and all."""
        class Leaky:
            def __del__(self):
                raise RuntimeError(f"closed with {KEY}")
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(main.Redacting("%(message)s", []))
        noisy = {name: logging.getLogger(name).level for name in ("httpx", "httpcore", "hpack", "polymarket")}
        try:
            with mock.patch.object(sys, "excepthook", sys.excepthook), \
                    mock.patch.object(threading, "excepthook", threading.excepthook), \
                    mock.patch.object(sys, "unraisablehook", sys.unraisablehook), \
                    mock.patch.object(logging, "basicConfig"), mock.patch.object(logging, "captureWarnings"), \
                    mock.patch.object(logging.getLogger(), "handlers", []), \
                    mock.patch.object(main.LOG, "propagate", False), \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                main.setup_logging("INFO", [])
                main.LOG.addHandler(handler)
                try:
                    Leaky()   # dropped at once: its __del__ raises
                finally:
                    main.LOG.removeHandler(handler)
        finally:
            for name, level in noisy.items():
                logging.getLogger(name).setLevel(level)
        self.assertFalse(piece(err.getvalue()))                            # was: "Exception ignored in: …" with the key
        self.assertIn("closed with ***", stream.getvalue())
        self.assertIn("被忽略的异常", stream.getvalue())


if __name__ == "__main__":
    unittest.main()

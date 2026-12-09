"""The secrets' own words blotted out of whatever leaves the process: the log lines (main.Redacting), everything sent to
Telegram (Telegram._post), every answer to the page (WebServer._json), the exports (CSV, workbook, raw ledger), and the
exchange's words as they are recorded. Audit 12-08: only the log lines were, an exit's notice to Telegram and the
interpreter's own traceback were not, and a key quoted in upper case got through. Audit 12-09: a tap's answer and the
page's texts were not, and a text cut before it was blotted out could keep half a secret (clip())."""
from __future__ import annotations

import json
import re
import threading
import urllib.parse
from typing import Any

MIN_LEN = 8   # a shorter word is not blotted out: it would blot out ordinary text
# the characters outside ASCII that re.IGNORECASE takes for an ASCII letter (İ ı for i, ſ for s, the Kelvin sign for k);
# a test checks this against the interpreter's own tables
ODD = "\u0130\u0131\u017f\u212a"
_lock = threading.Lock()
_words: set[str] = set()
# what redact() reads, replaced whole (a reader in another thread never sees half of it): the pattern, and the words in
# lower case when every one of them is ASCII (the quick look), else None
_state: tuple[re.Pattern[str], tuple[str, ...] | None] | None = None


URL_KEPT = ("", "/", "/:@!$&'()*+,;=")   # what a URL may leave as it is: nothing (a query's value), a path's slashes
                                        # (quote()'s default), a path's other delimiters too (RFC 3986)


def forms(word: str) -> set[str]:
    """A secret as it may be written: itself; in a JSON string (the page's answers), with or without its non-ASCII
    letters escaped (\\uXXXX); in a URL (percent-encoded, its / and other delimiters escaped or not); in a repr()
    (audit 96203d7: only the first two were; then a / kept as quote() keeps it by default was missed)."""
    return {word, json.dumps(word, ensure_ascii=False)[1:-1], json.dumps(word)[1:-1], repr(word)[1:-1],
            *(urllib.parse.quote(word, safe=kept) for kept in URL_KEPT), urllib.parse.quote_plus(word, safe="")}


def register(*secrets: str | None) -> None:
    """Secrets blotted out from now on (a key with and without its 0x), whatever their letters' case."""
    global _state
    with _lock:
        for secret in secrets:
            s = str(secret or "").strip()
            for word in (s, s[2:] if s[:2].lower() == "0x" else ""):
                if len(word) >= MIN_LEN:
                    _words.update(f for f in forms(word) if len(f) >= MIN_LEN)
        if _words:
            pattern = re.compile("|".join(re.escape(w) for w in sorted(_words, key=len, reverse=True)), re.IGNORECASE)
            quick = tuple(sorted({w.lower() for w in _words})) if all(w.isascii() for w in _words) else None
            _state = (pattern, quick)


def redact(text: str) -> str:
    """The text with every secret registered replaced by ***, in any letters' case. A quick look first: when every
    secret is ASCII and the text has none of ODD, a secret can be in it only as ASCII letters, so text.lower() has the
    secret's own lower case; when it has none of them the text comes back as it is, the pattern not run (the page's
    answers, several a second on the event loop: the pattern took about 35 ns a character, the quick look a few)."""
    state = _state
    if state is None or not text:
        return text
    pattern, quick = state
    if quick is not None and not any(c in text for c in ODD):
        low = text.lower()
        if not any(w in low for w in quick):
            return text
    return pattern.sub("***", text)


def clip(text: Any, n: int) -> str:
    """The first n characters of a text, its secrets blotted out first (audit 12-09: a text cut first could cut a
    secret in two, and the piece left no longer matched it)."""
    return redact(str(text))[:n]

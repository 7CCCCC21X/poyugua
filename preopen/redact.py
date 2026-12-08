"""The secrets' own words blotted out of whatever leaves the process: the log lines (main.Redacting), Telegram's messages
and the problems the page shows. Audit 12-08: only the log lines were, an exit's notice to Telegram and the interpreter's
own traceback were not, and a key quoted in upper case got through."""
from __future__ import annotations

import re
import threading

MIN_LEN = 8   # a shorter word is not blotted out: it would blot out ordinary text
_lock = threading.Lock()
_words: set[str] = set()
_pattern: re.Pattern[str] | None = None


def register(*secrets: str | None) -> None:
    """Secrets blotted out from now on (a key with and without its 0x), whatever their letters' case."""
    global _pattern
    with _lock:
        for secret in secrets:
            s = str(secret or "").strip()
            for word in (s, s[2:] if s[:2].lower() == "0x" else ""):
                if len(word) >= MIN_LEN:
                    _words.add(word)
        if _words:
            _pattern = re.compile("|".join(re.escape(w) for w in sorted(_words, key=len, reverse=True)), re.IGNORECASE)


def redact(text: str) -> str:
    pattern = _pattern
    if pattern is None or not text:
        return text
    return pattern.sub("***", text)

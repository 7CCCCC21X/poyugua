"""The quotes' records: one row per window level and attempt, written synchronously before anything is sent.

A record (a "quote") is a dict stored whole as JSON:

    key        <slug>#<level>@<attempt>        e.g. btc-updown-5m-1794624300#0@0
    slug, coin, start, level, attempt, price, shares, expiration, condition_id, up, down
    phase      active -> closing -> closed (every order ended, its fills read) -> settled (result and P&L known)
    orders     {"up": order, "down": order}
    order      {asset, state, id, hash, salt, filled, error, sent, gone, ...}
               state: prepared | placing | open | unknown | gone | final | rejected | not_sent | not_found

Settled records move to the table `archive` two days after their window (one with winnings once they were
redeemed), so the working set the loops walk stays a couple of days long.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Iterator

LOG = logging.getLogger("preopen")

MAY_REST = {"prepared", "placing", "open", "unknown"}   # an order that may be resting on the book, for all we know
ENDED = {"final", "rejected", "not_sent", "not_found"}   # nothing left to cancel or read
NEVER_PLACED = {"rejected", "not_sent", "not_found"}
ARCHIVE_AFTER_S = 2 * 86400
SHM_READ_ONLY = "mode=ro&readonly_shm=1"   # read with the -wal's index in this process's memory (open_read_only)
REOPEN_S = 10.0   # ...and opened for writing again at most this often (writable: the reader is closed to try)


def quote_key(slug: str, level: int, attempt: int) -> str:
    return f"{slug}#{level}@{attempt}"


def unclaimed(q: dict) -> bool:
    """Winnings this bot could not claim and means to (six failures; no Relayer key, which a restart may bring)."""
    return not q.get("foreign") and (q.get("redeem") == "failed" or (q.get("redeem") == "manual" and bool(q.get("redeem_error"))))


def balance_change(prev: dict, entry: dict) -> tuple[float, bool]:
    """A day's record (Engine.note_balance) against the one before it: the change of the total. Beside a record of an
    older version (no "unclaimed_basis": its 待领取 counted every win left for the website, though Polymarket had
    claimed it, 12-06) the change of the rest, the cash and what waits for its result, and True."""
    apart = "unclaimed_basis" not in prev and not str(prev.get("mode") or "").startswith("模拟") \
        and entry.get("unclaimed_basis") in ("account", "records")
    if apart:
        return round(float(entry["total"]) - float(entry.get("unclaimed") or 0)
                     - float(prev["total"]) + float(prev.get("unclaimed") or 0), 6), True
    return round(float(entry["total"]) - float(prev["total"]), 6), False


def balance_basis(entry: dict) -> str:
    """How a day's record counted the winnings owed, in words (the workbook's column; the check's note)."""
    basis = entry.get("unclaimed_basis")
    if basis is None and str(entry.get("mode") or "").startswith("模拟"):
        basis = "paper"
    if basis is None:
        return "旧版：按本程序记录（Polymarket 自动领取、网页上领的也算进去了，偏高）"
    return {"account": "账户里实际能领的", "paper": "按本程序记录（模拟盘）"}.get(basis, "按本程序记录（账户持仓没读到）")


def balance_basis_note(entry: dict) -> str:
    """The check's note on a day's record whose 待领取 is not the account's own ("" when it is, or on paper)."""
    words = balance_basis(entry)
    return "" if words in ("账户里实际能领的", "按本程序记录（模拟盘）") else f"；待领取是{words}"


def archivable(q: dict, before: float) -> bool:
    """Settled two days ago, every order ended, nothing left to redeem (a record with fills goes too once its
    winnings were redeemed, or there were none): the working set stays a couple of days long."""
    return (q.get("phase") == "settled" and int(q.get("start") or 0) + 300 < before
            and q.get("redeem") not in ("pending", "retry")
            and all(o.get("state") in ENDED for o in (q.get("orders") or {}).values()))


class Ledger:
    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.lock = threading.Lock()
        self.read_only = ""   # why the ledger is open for reading only ("": writable)
        self.ro_mode = ""     # ...and how it is read then (open_read_only)
        self.reopen_at = 0.0  # ...read so through SHM_READ_ONLY: no writer tried before this (time.monotonic)
        try:
            self.conn = self.open_writable()
        except sqlite3.OperationalError as error:
            self.conn = self.open_read_only(error)
        self.rows: dict[str, dict] = {}
        for key, data in self.conn.execute("SELECT key, data FROM quotes"):
            self.rows[key] = json.loads(data)

    def open_writable(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, check_same_thread=False)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA journal_size_limit=8388608")
            conn.execute("CREATE TABLE IF NOT EXISTS quotes (key TEXT PRIMARY KEY, slug TEXT, start INTEGER, phase TEXT, data TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS archive (key TEXT PRIMARY KEY, start INTEGER, data TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
            # archived records whose winnings are still to be claimed by this bot (restored when it can claim them)
            conn.execute("CREATE TABLE IF NOT EXISTS unclaimed (key TEXT PRIMARY KEY)")
            conn.execute("CREATE INDEX IF NOT EXISTS archive_start ON archive(start, key)")   # the review reads by time
            conn.commit()
        except BaseException:
            conn.close()
            raise
        return conn

    def open_read_only(self, error: sqlite3.OperationalError) -> sqlite3.Connection:
        """A ledger that cannot be opened for writing (12-17: a full disk, the WAL's shared-memory file not to be made,
        and every start ended here, the cancel loop never running): read as it is, every write refused (the engine
        holds new orders and goes on cancelling) till one finds room (writable). With its -wal left by a process that
        did not close it, read through it: mode=ro, its shared memory there already, else SHM_READ_ONLY, the -wal's
        index made in this process's memory (12-17 audit 8d4d4fb: the first connection after a process ended makes the
        -shm anew, which a full disk refuses, and the start ended here, again and again); else as the file is
        (immutable: closed whole, its -wal folded in; never with one, whose records it would not see). None: the error
        as it was."""
        if self.path == ":memory:" or not Path(self.path).exists():
            raise error
        wal = Path(self.path + "-wal")
        for mode in ("mode=ro",) + ((SHM_READ_ONLY,) if wal.exists() and wal.stat().st_size else ("immutable=1",)):
            try:
                conn = self.connect_read_only(mode)
            except sqlite3.Error:
                continue
            self.read_only, self.ro_mode = str(error) or type(error).__name__, mode
            LOG.error("账本只能读、写不进去（%s）：磁盘满了？暂停新挂，撤单照常；腾出空间后自动恢复", self.read_only)
            return conn
        raise error

    def connect_read_only(self, mode: str) -> sqlite3.Connection:
        """One way of open_read_only, closed again when it cannot read: left open, it kept this process's shared memory
        of the file as the failed try left it, and SHM_READ_ONLY failed beside it."""
        conn = sqlite3.connect(f"{Path(self.path).resolve().as_uri()}?{mode}", uri=True, check_same_thread=False)
        try:
            conn.execute("SELECT count(*) FROM quotes").fetchone()
        except BaseException:
            conn.close()
            raise
        return conn

    def writable(self) -> None:
        """Opened for reading only: opened afresh for writing (raises while it still cannot be; the engine's write probe
        every WRITE_RETRY_S tries, and its hold on new orders lifts once one works). Read through SHM_READ_ONLY, this
        process's shared memory of the file is read-only while that connection is open, and a writer opened beside it
        is refused every write for good: the reader is closed first, the writer's write lock tried, and the ledger read
        as before if either fails; at most every REOPEN_S (each try reads the -wal again)."""
        if not self.read_only:
            return
        if self.ro_mode == SHM_READ_ONLY and time.monotonic() < self.reopen_at:
            raise sqlite3.OperationalError(self.read_only)
        with self.lock:
            if not self.read_only:
                return
            if self.ro_mode != SHM_READ_ONLY:
                conn = self.open_writable()
                old, self.conn, self.read_only = self.conn, conn, ""
                old.close()
            else:
                self.reopen_at = time.monotonic() + REOPEN_S
                self.conn.close()
                try:
                    conn = self.open_writable()
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        conn.rollback()
                    except BaseException:
                        conn.close()
                        raise
                except sqlite3.Error as error:
                    try:
                        self.conn = self.connect_read_only(SHM_READ_ONLY)
                    except sqlite3.Error:   # its -wal folded in by the writer's close meanwhile: read as at a start
                        self.conn = self.open_read_only(error)
                    raise
                self.conn, self.read_only, self.ro_mode = conn, "", ""
        LOG.warning("账本又能写了")

    def save(self, q: dict) -> None:
        self.save_many([q])

    def save_many(self, quotes: list[dict]) -> None:
        if not quotes:
            return
        self.writable()
        with self.lock, self.conn:   # one transaction: committed whole, or rolled back (audit 11-27)
            self.conn.executemany(
                "INSERT INTO quotes(key, slug, start, phase, data) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET slug=excluded.slug, start=excluded.start, phase=excluded.phase, data=excluded.data",
                [(q["key"], q["slug"], int(q["start"]), q["phase"], json.dumps(q, separators=(",", ":"))) for q in quotes])
        for q in quotes:
            self.rows[q["key"]] = q

    def delete(self, key: str) -> None:
        self.writable()
        with self.lock, self.conn:
            self.conn.execute("DELETE FROM quotes WHERE key = ?", (key,))
        self.rows.pop(key, None)

    def archive_old(self, now: float) -> int:
        """Move the finished records to the archive, two days after their window. Winnings this bot still means to
        claim go too (the working set stays a couple of days long) and are listed in `unclaimed`: restored when the bot
        can claim them (restore_unclaimed; audit 11-27: they were archived and forgotten). One transaction: moved whole,
        or not at all (a failure half way left a record in both tables)."""
        old = [q for q in self.rows.values() if archivable(q, now - ARCHIVE_AFTER_S)]
        if not old:
            return 0
        self.writable()
        with self.lock, self.conn:
            self.conn.executemany("INSERT OR REPLACE INTO archive(key, start, data) VALUES (?, ?, ?)",
                                  [(q["key"], int(q["start"]), json.dumps(q, separators=(",", ":"))) for q in old])
            self.conn.executemany("INSERT OR IGNORE INTO unclaimed(key) VALUES (?)", [(q["key"],) for q in old if unclaimed(q)])
            self.conn.executemany("DELETE FROM quotes WHERE key = ?", [(q["key"],) for q in old])
        for q in old:
            self.rows.pop(q["key"], None)
        return len(old)

    def archived(self) -> Iterator[dict]:
        with self.lock:
            rows = self.conn.execute("SELECT data FROM archive").fetchall()
        for (data,) in rows:
            yield json.loads(data)

    def archived_between(self, lo: float, hi: float, newest_first: bool = False, batch: int = 2000) -> Iterator[dict]:
        """The archived records of the windows starting from `lo` to `hi`, in start order (or the newest first), read a
        batch at a time: the lock is held for a batch, not for the whole read (the loops keep writing meanwhile), and a
        long archive never sits in memory at once. Each batch goes on from where the last one ended: the (start, key)
        it ended at is a row value the index on (start, key) seeks to, the range's own end the only other term (audit
        12-07: "start > ? OR (start = ? AND key > ?)", or the range's other end beside the row value, had SQLite scan
        from the start of the range for every batch: 1.15 s against 0.13 s for 300 000 records)."""
        lo = -1e18 if lo == float("-inf") else lo
        hi = 1e18 if hi == float("inf") else hi
        at, key = (hi, "") if newest_first else (lo, "")   # (lo, "") < every row from lo; (hi, "") > every row before hi
        sql = ("SELECT key, start, data FROM archive WHERE (start, key) < (?, ?) AND start >= ? "
               "ORDER BY start DESC, key DESC LIMIT ?" if newest_first else
               "SELECT key, start, data FROM archive WHERE (start, key) > (?, ?) AND start < ? "
               "ORDER BY start, key LIMIT ?")
        end = lo if newest_first else hi
        own = self.reader()
        try:
            while True:
                if own is not None:
                    rows = own.execute(sql, (at, key, end, batch)).fetchall()
                else:
                    with self.lock:
                        rows = self.conn.execute(sql, (at, key, end, batch)).fetchall()
                for _, _, data in rows:
                    yield json.loads(data)
                if len(rows) < batch:
                    return
                key, at = rows[-1][0], rows[-1][1]
        finally:
            if own is not None:
                own.close()

    def reader(self) -> sqlite3.Connection | None:
        """A connection for one reading thread of its own, read-only: the file is in WAL mode, where readers and the
        writer do not wait for each other (12-16: the review threads read under the writer's lock, and the trading
        loop's saves waited for each batch: half a second with two exports at once, seconds with eight). None for a
        database in memory, or where it cannot be opened: read under the lock. None too while it is open for reading
        only (a full disk: open_read_only), the reviews read through that connection (12-17 audit 8d4d4fb: one of their
        own failed every read there, "disk I/O error", its shared memory not to be made; beside SHM_READ_ONLY it shares
        that one's, and one opened while writable() tries a writer would make it anew, which the disk refuses)."""
        if self.path == ":memory:" or self.read_only:
            return None
        try:
            return sqlite3.connect(Path(self.path).resolve().as_uri() + "?mode=ro", uri=True, check_same_thread=False)
        except sqlite3.Error:
            return None

    def mark_foreign(self) -> int:
        """改绑: every archived record is the other account's — counted nowhere in this one's review, claimed nowhere
        from here — and nothing archived is left to claim (audit 11-28: only the working set was marked; the archive
        kept counting, and an archived claim was restored and claimed by the new account). One transaction."""
        self.writable()
        with self.lock, self.conn:
            return self._foreign()

    def _foreign(self) -> int:
        n = self.conn.execute("UPDATE archive SET data = json_set(data, '$.foreign', json('true'))").rowcount
        self.conn.execute("UPDATE archive SET data = json_set(data, '$.redeem', 'none') "
                          "WHERE json_extract(data, '$.redeem') IN ('pending', 'retry', 'failed', 'manual')")
        self.conn.execute("DELETE FROM unclaimed")
        return int(n)

    def rebind(self, records: list[dict], put: dict[str, str], drop: tuple[str, ...] = ()) -> int:
        """改绑 in one transaction: the archive the other account's (mark_foreign), the working set's records written as
        given (the engine marked them so), key-value notes put and dropped; the records in memory only once written.
        12-17 audit 8d4d4fb: six transactions, and one failing after the first (a full disk) left the archive the other
        account's in a ledger still bound to it. How many archived records were marked."""
        self.writable()
        with self.lock, self.conn:
            n = self._foreign()
            self.conn.executemany(
                "INSERT INTO quotes(key, slug, start, phase, data) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET slug=excluded.slug, start=excluded.start, phase=excluded.phase, data=excluded.data",
                [(q["key"], q["slug"], int(q["start"]), q["phase"], json.dumps(q, separators=(",", ":"))) for q in records])
            self.conn.executemany("INSERT INTO kv(k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", list(put.items()))
            self.conn.executemany("DELETE FROM kv WHERE k = ?", [(k,) for k in drop])
        for q in records:
            self.rows[q["key"]] = q
        return n

    def mark_claimed(self, keys: list[str], note: str, at: float) -> int:
        """Archived wins found claimed elsewhere (the account no longer holds them: Engine.reconcile_claims): marked
        claimed in the archive and off the unclaimed list. One transaction."""
        if not keys:
            return 0
        self.writable()
        with self.lock, self.conn:
            n = self.conn.executemany(
                "UPDATE archive SET data = json_set(data, '$.redeem', 'done', '$.redeem_tx', ?, '$.redeemed_at', ?, "
                "'$.redeem_error', '') WHERE key = ?", [(note, at, k) for k in keys]).rowcount
            self.conn.executemany("DELETE FROM unclaimed WHERE key = ?", [(k,) for k in keys])
        return int(n)

    def unclaimed_count(self) -> int:
        with self.lock:
            return int(self.conn.execute("SELECT COUNT(*) FROM unclaimed").fetchone()[0])

    def unclaimed_records(self) -> list[dict]:
        """The archived records with winnings still to claim (left where they are)."""
        with self.lock:
            rows = self.conn.execute("SELECT a.data FROM unclaimed u JOIN archive a ON a.key = u.key").fetchall()
        return [json.loads(data) for (data,) in rows]

    def restore_unclaimed(self) -> list[dict]:
        """The archived records with winnings still to claim, back in the working set (the bot can claim them now)."""
        self.writable()
        with self.lock, self.conn:
            rows = self.conn.execute("SELECT a.key, a.data FROM unclaimed u JOIN archive a ON a.key = u.key").fetchall()
            back = [json.loads(data) for _, data in rows]
            self.conn.executemany(
                "INSERT INTO quotes(key, slug, start, phase, data) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET slug=excluded.slug, start=excluded.start, phase=excluded.phase, data=excluded.data",
                [(q["key"], q["slug"], int(q["start"]), q["phase"], json.dumps(q, separators=(",", ":"))) for q in back])
            self.conn.executemany("DELETE FROM archive WHERE key = ?", [(q["key"],) for q in back])
            self.conn.execute("DELETE FROM unclaimed")
        for q in back:
            self.rows[q["key"]] = q
        return back

    def size(self) -> tuple[int, int] | None:
        """The ledger's bytes on disk (with its write-ahead log) and the free bytes of its disk; None in memory."""
        if self.path == ":memory:":
            return None
        try:
            used = sum(os.path.getsize(self.path + ext) for ext in ("", "-wal") if os.path.exists(self.path + ext))
            st = os.statvfs(os.path.dirname(os.path.abspath(self.path)))
            return used, st.f_bavail * st.f_frsize
        except OSError:
            return None

    def markets_seen(self) -> list[str]:
        """The markets ("eth", "btc:15m") with a record, working or archived: a market no longer quoted keeps its
        history, and the review's and the export's filters offer it. The archive's keys begin with the window's slug,
        so its markets are found by skipping along the key index from one market's keys to the next: a lookup a market,
        whatever the archive's size."""
        seen = {str(q["coin"]) for q in list(self.rows.values()) if q.get("coin")}
        after = ""
        while True:
            with self.lock:
                row = self.conn.execute("SELECT key, data FROM archive WHERE key > ? ORDER BY key LIMIT 1", (after,)).fetchone()
            if row is None:
                return sorted(seen)
            try:
                coin = str(json.loads(row[1]).get("coin") or "")
            except ValueError:
                coin = ""
            if coin:
                seen.add(coin)
            prefix = row[0].split("#", 1)[0].rsplit("-", 1)[0]   # "eth-updown-5m" of "eth-updown-5m-<start>#0@0"
            after = prefix + "-\uffff"                          # past every key of this market

    def archive_count(self) -> int:
        with self.lock:
            return int(self.conn.execute("SELECT COUNT(*) FROM archive").fetchone()[0])

    def get(self, k: str, default: str = "") -> str:
        with self.lock:
            row = self.conn.execute("SELECT v FROM kv WHERE k = ?", (k,)).fetchone()
        return row[0] if row else default

    def put(self, k: str, v: str) -> None:
        self.writable()
        try:
            with self.lock, self.conn:
                self.conn.execute("INSERT INTO kv(k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))
        except UnicodeEncodeError:   # half a character (a lone surrogate: an answer's JSON cut in the middle of one), which
            # SQLite does not take: written with a ? for it (12-17 audit 8d4d4fb: the error went out of Engine.pause()
            # after paused=1 and before its orders were cancelled; the refusal log stopped being saved)
            with self.lock, self.conn:
                self.conn.execute("INSERT INTO kv(k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                                  (k, v.encode("utf-8", "replace").decode("utf-8")))

    def drop(self, k: str) -> None:
        self.writable()
        with self.lock, self.conn:
            self.conn.execute("DELETE FROM kv WHERE k=?", (k,))

    def close(self) -> None:
        with self.lock:
            self.conn.close()

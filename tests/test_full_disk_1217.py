"""12-17 (E): a full disk does not end every start. The lock file's text not written, the lock is held all the same;
a ledger that cannot be opened for writing (the WAL's shared-memory file not to be made) is read as it is, every write
refused: the engine holds new orders from the start and goes on cancelling, and once the disk has room its write probe
opens the ledger for writing again and the hold lifts. On 44801e9 the start ended at the lock (ENOSPC), then at the
ledger (disk I/O error), restarted, ended again: the cancel loop never ran."""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import make_engine

import main
from preopen import engine as eng
from preopen.ledger import Ledger

FULL = sqlite3.OperationalError("disk I/O error")


def record(key: str) -> dict:
    return {"key": key, "slug": "btc-updown-5m-1", "start": 1, "phase": "active", "coin": "btc", "orders": {}}


class ReadOnlyLedgerTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = str(Path(self.dir.name) / "preopen.sqlite3")

    def test_read_as_it_is_and_opened_for_writing_once_there_is_room(self):
        led = Ledger(self.path)
        led.save(record("a"))
        led.put("paused", "1")
        led.close()
        with mock.patch.object(Ledger, "open_writable", side_effect=FULL), self.assertLogs("preopen", "ERROR") as logs:
            led = Ledger(self.path)                                        # was: raised, the start ended
            self.assertEqual(led.read_only, "disk I/O error")
            self.assertEqual(list(led.rows), ["a"])
            self.assertEqual(led.get("paused"), "1")
            with self.assertRaises(sqlite3.OperationalError):
                led.put("write_probe", "1")
            with self.assertRaises(sqlite3.OperationalError):
                led.save(record("b"))
        self.assertIn("账本只能读、写不进去", logs.output[0])
        led.put("write_probe", "2")                                        # room again: opened for writing
        self.assertEqual(led.read_only, "")
        led.save(record("b"))
        led.close()
        again = Ledger(self.path)
        self.assertEqual(sorted(again.rows), ["a", "b"])
        self.assertEqual(again.get("write_probe"), "2")
        again.close()

    def test_its_wal_left_by_a_process_that_did_not_close_it_is_read_through(self):
        alive = Ledger(self.path)                                          # still open: its writes in the -wal
        alive.save(record("a"))
        alive.save(record("b"))
        self.assertGreater(os.path.getsize(self.path + "-wal"), 0)
        try:
            with mock.patch.object(Ledger, "open_writable", side_effect=FULL), self.assertLogs("preopen", "ERROR"):
                led = Ledger(self.path)
            self.assertEqual(sorted(led.rows), ["a", "b"])                 # not the main file's older state
            led.close()
        finally:
            alive.close()

    def test_no_ledger_yet_is_still_an_error(self):
        with mock.patch.object(Ledger, "open_writable", side_effect=FULL), self.assertRaises(sqlite3.OperationalError):
            Ledger(self.path)


class HeldFromTheStartTest(unittest.IsolatedAsyncioTestCase):
    async def test_new_orders_held_till_the_ledger_can_be_written(self):
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / "preopen.sqlite3")
            Ledger(path).close()
            with mock.patch.object(Ledger, "open_writable", side_effect=FULL), self.assertLogs("preopen", "ERROR"):
                led = Ledger(path)
                e, clock, pub, x = make_engine(ledger=led)
                await e.account_once()
                self.assertIn("账本写不进去（disk I/O error）", e.hold())   # from the start, before any write failed
                self.assertTrue(any("账本写不进去" in n for n in e.notes))
            clock.advance(eng.WRITE_RETRY_S)                               # room again: the next probe opens it
            await e.account_once()
            self.assertNotIn("账本写不进去", e.hold())
            self.assertEqual(led.read_only, "")
            led.close()


class LockOnAFullDiskTest(unittest.TestCase):
    def test_the_lock_is_held_though_its_text_cannot_be_written(self):
        with tempfile.TemporaryDirectory() as d:
            db = str(Path(d) / "preopen.sqlite3")
            with mock.patch.object(main.os, "write", side_effect=OSError(28, "No space left on device")), \
                    self.assertLogs("preopen", "ERROR") as logs:
                held = main.acquire_lock(db)                               # was: OSError, the start ended
            try:
                self.assertIsNotNone(held)
                self.assertIn("锁文件写不进去", logs.output[0])
                with self.assertRaises(main.InstanceLocked):               # still one process per ledger
                    main.acquire_lock(db)
            finally:
                held.close()

    def test_its_text_says_who_holds_it(self):
        with tempfile.TemporaryDirectory() as d:
            db = str(Path(d) / "preopen.sqlite3")
            held = main.acquire_lock(db)
            try:
                self.assertTrue(Path(db + ".lock").read_text(encoding="utf-8").startswith(f"pid {os.getpid()} @ "))
            finally:
                held.close()


if __name__ == "__main__":
    unittest.main()

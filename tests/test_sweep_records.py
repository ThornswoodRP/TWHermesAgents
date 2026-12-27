"""Bramble's sweep records end after their days (src/thornswood_guard/sweep_records.py): only automatic
sessions, a day's worth at a time, deleted by Hermes's own gateway, and never a person's chat."""

import copy
import sqlite3
import tempfile
import unittest
from pathlib import Path

from helpers import policy

from thornswood_brokers import backup
from thornswood_guard import sweep_records
from thornswood_guard.policy import Policy, PolicyError

DAY = sweep_records.DAY
NOW = 1_800_000_000.0


class Clear(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.rule = {"sweep_records": {"keep_days": 7, "sources": ["cron", "webhook"]}}
        self.asked = []

    def store(self, *rows):
        con = sqlite3.connect(self.home / "state.db")
        con.execute("CREATE TABLE sessions (id TEXT, source TEXT, started_at REAL)")
        con.executemany("INSERT INTO sessions VALUES (?, ?, ?)", rows)
        con.commit()
        con.close()

    def prune(self, home, source, before):
        self.asked.append((source, before))
        return 3

    def clear(self, now=NOW, prune=None):
        return sweep_records.clear(self.home, self.rule, now, prune=prune or self.prune)

    def test_a_day_at_a_time_from_the_oldest_until_only_the_kept_days_are_left(self):
        self.store(("a", "webhook", NOW - 9.5 * DAY), ("b", "cron", NOW - 9 * DAY), ("p", "desktop", NOW - 50 * DAY))
        self.assertIn("over 7 days old: 72 cron, 72 webhook deleted, 2 more day(s) of them to go", self.clear())
        # An hour's worth a call, from the oldest sweep and not from the older chat with a person.
        self.assertEqual(self.asked[:3], [("cron", NOW - 9.5 * DAY + 3600), ("webhook", NOW - 9.5 * DAY + 3600),
                                          ("cron", NOW - 9.5 * DAY + 7200)])
        self.assertEqual((len(self.asked), self.asked[-1]), (48, ("webhook", NOW - 8.5 * DAY)))
        self.clear()
        self.assertEqual(self.asked[-1], ("webhook", NOW - 7.5 * DAY))
        # Never past the kept days; the last half day goes once it is a whole one.
        self.assertIsNone(self.clear())
        self.assertIsNone(self.clear(NOW + 0.4 * DAY))
        self.clear(NOW + 0.5 * DAY)
        self.assertEqual(self.asked[-1], ("webhook", NOW - 6.5 * DAY))
        self.assertIsNone(self.clear(NOW + 0.6 * DAY))

    def test_nothing_old_asks_for_nothing(self):
        self.store(("a", "webhook", NOW - 3 * DAY), ("p", "desktop", NOW - 50 * DAY))
        self.assertIsNone(self.clear())
        self.assertEqual(self.asked, [])

    def test_a_refusal_leaves_the_same_day_for_the_next_check(self):
        self.store(("a", "webhook", NOW - 9.5 * DAY))

        def refused(home, source, before):
            raise RuntimeError("the gateway is inaccessible")
        with self.assertRaises(RuntimeError):
            self.clear(prune=refused)
        self.clear()
        self.assertEqual((self.asked[0], self.asked[-1]),
                         (("cron", NOW - 9.5 * DAY + 3600), ("webhook", NOW - 8.5 * DAY)))

    def test_the_policy_names_only_sources_no_person_writes_in(self):
        self.assertEqual(policy().data["sweep_records"]["sources"], ["cron", "webhook"])
        for change in ({"sources": ["cron", "desktop"]}, {"sources": []}, {"keep_days": 0}, {"keep_days": True},
                       {"keep_days": "7"}):
            with self.subTest(change=change), self.assertRaises(PolicyError):
                data = copy.deepcopy(policy().data)
                data["sweep_records"].update(change)
                Policy(data)


class CompactCopy(unittest.TestCase):
    def test_a_backup_holds_no_freed_page_and_leaves_the_live_store_alone(self):
        d = Path(tempfile.mkdtemp())
        live = sqlite3.connect(d / "state.db")
        live.execute("PRAGMA journal_mode=WAL")
        live.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, x TEXT)")
        live.executemany("INSERT INTO messages VALUES (?, ?)", [(i, f"DELETED-{i} " * 400) for i in range(300)])
        live.execute("INSERT INTO messages VALUES (900, 'kept')")
        live.commit()
        live.execute("DELETE FROM messages WHERE id < 900")
        live.commit()
        live.execute("PRAGMA wal_checkpoint")
        before = (d / "state.db").stat().st_size
        out = backup.compact(d / "state.db", d / "copy.db")
        self.assertLess(out.stat().st_size, before / 20)
        self.assertNotIn(b"DELETED-", out.read_bytes())
        self.assertEqual(sqlite3.connect(out).execute("SELECT id, x FROM messages").fetchall(), [(900, "kept")])
        self.assertEqual((d / "state.db").stat().st_size, before)
        live.close()


if __name__ == "__main__":
    unittest.main()

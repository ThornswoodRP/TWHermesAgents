"""Bramble's sweep records end after their days (src/thornswood_guard/sweep_records.py): only automatic
sessions, some at a time, deleted by Hermes's own gateway, and never a person's chat."""

import copy
import sqlite3
import tempfile
import unittest
from pathlib import Path

from helpers import policy

from thornswood_guard import sweep_records
from thornswood_guard.policy import Policy, PolicyError

DAY = sweep_records.DAY
NOW = 1_800_000_000.0


class Clear(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.rule = {"sweep_records": {"keep_days": 7, "sources": ["cron", "webhook"]}}
        self.asked, self.time = [], 0.0

    def store(self, *rows):
        """Sessions as (source, days old, messages)."""
        con = sqlite3.connect(self.home / "state.db")
        con.execute("CREATE TABLE sessions (id TEXT, source TEXT, started_at REAL)")
        con.execute("CREATE TABLE messages (session_id TEXT)")
        for i, (source, days, messages) in enumerate(rows):
            con.execute("INSERT INTO sessions VALUES (?, ?, ?)", (str(i), source, NOW - days * DAY))
            con.executemany("INSERT INTO messages VALUES (?)", [(str(i),)] * messages)
        con.commit()
        con.close()

    def prune(self, home, source, before):
        """Hermes's part: every session of the source from before a time goes. Each call takes 10 seconds."""
        self.asked.append((source, round((NOW - before) / DAY, 3)))
        self.time += 10
        con = sqlite3.connect(home / "state.db")
        n = con.execute("DELETE FROM sessions WHERE source = ? AND started_at < ?", (source, before)).rowcount
        con.commit()
        con.close()
        return n

    def clear(self, now=NOW, prune=None):
        return sweep_records.clear(self.home, self.rule, now, prune=prune or self.prune, clock=lambda: self.time)

    def test_a_call_holds_so_many_messages_and_a_quiet_stretch_is_not_a_call_of_its_own(self):
        self.store(("cron", 40, 10), ("cron", 12, 900), ("cron", 11, 600), ("cron", 10, 10), ("cron", 6, 10),
                   ("webhook", 9, 5000), ("webhook", 8, 10), ("webhook", 5, 10), ("desktop", 50, 10))
        self.assertEqual(self.clear(), "sweep records over 7 days old: 4 cron, 2 webhook deleted")
        self.assertEqual(self.asked, [("cron", 11), ("cron", 7), ("webhook", 8), ("webhook", 7)])

    def test_a_check_ends_after_a_minute_and_the_next_goes_on_from_there(self):
        self.store(*[("cron", 30 - i, 1000) for i in range(10)], ("webhook", 9, 10))
        self.assertEqual(self.clear(), "sweep records over 7 days old: 6 cron, 0 webhook deleted; "
                                       "more cron and webhook ones to go")
        self.assertEqual(self.asked[-1], ("cron", 24))
        self.assertEqual(self.clear(), "sweep records over 7 days old: 4 cron, 1 webhook deleted")

    def test_a_source_that_caught_up_is_looked_at_again_a_day_later(self):
        self.store(("webhook", 9.5, 10), ("webhook", 6.5, 10))
        self.clear()
        self.asked.clear()
        self.assertIsNone(self.clear(NOW + 0.9 * DAY))
        self.assertEqual(self.asked, [])
        self.assertIn("1 webhook deleted", self.clear(NOW + DAY))
        self.assertEqual(self.asked, [("cron", 6), ("webhook", 6)])

    def test_sessions_begun_in_one_instant_do_not_stop_it(self):
        self.store(("cron", 9, 1000), ("cron", 9, 1000), ("cron", 9, 1000), ("cron", 8, 1000))
        self.assertIn("4 cron", self.clear())

    def test_a_refusal_leaves_the_same_records_for_the_next_check(self):
        self.store(("cron", 9.5, 10))

        def refused(home, source, before):
            raise RuntimeError("the gateway is inaccessible")
        with self.assertRaises(RuntimeError):
            self.clear(prune=refused)
        self.assertIn("1 cron", self.clear())

    def test_the_policy_names_only_sources_no_person_writes_in(self):
        self.assertEqual(policy().data["sweep_records"]["sources"], ["cron", "webhook"])
        for change in ({"sources": ["cron", "desktop"]}, {"sources": []}, {"keep_days": 0}, {"keep_days": True},
                       {"keep_days": "7"}):
            with self.subTest(change=change), self.assertRaises(PolicyError):
                data = copy.deepcopy(policy().data)
                data["sweep_records"].update(change)
                Policy(data)


if __name__ == "__main__":
    unittest.main()

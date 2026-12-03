import unittest
from unittest.mock import Mock

from thornswood_brokers.next_issues import NextIssues


def row(number):
    return {"repo": "ThornswoodRP/Thornswood", "number": number}


class NextIssueTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000
        self.groups = {
            "wisp": {"issues": [row(1), row(2)]},
            "rift": {"issues": [row(1)]},
            "shared": {"issues": [row(3), row(4)]},
            "echo": {"issues": []},
        }
        self.read = Mock(return_value={"groups": self.groups})
        self.plan = NextIssues(self.read, ("wisp", "rift", "echo"), clock=lambda: self.now)

    def test_plans_unique_work_for_each_worker_before_a_handoff(self):
        self.plan.refresh()
        self.assertEqual(self.plan.for_worker("wisp"), row(2))
        self.assertEqual(self.plan.for_worker("rift"), row(1))
        self.assertEqual(self.plan.for_worker("echo"), row(3))
        self.assertEqual(self.read.call_count, 1)

    def test_claim_removes_issue_for_everyone_and_refills_from_snapshot(self):
        self.plan.refresh()
        self.plan.claimed("ThornswoodRP/Thornswood", 3)
        self.assertEqual(self.plan.for_worker("echo"), row(4))
        self.assertEqual(self.read.call_count, 1)

    def test_all_five_specialists_get_distinct_issues_with_overlapping_fields(self):
        workers = ("rift", "sprocket", "echo", "magpie", "wisp")
        groups = {worker: {"issues": [row(1)]} for worker in workers}
        groups["shared"] = {"issues": [row(n) for n in range(2, 6)]}
        read = Mock(return_value={"groups": groups})
        plan = NextIssues(read, workers)
        plan.refresh()
        self.assertEqual({plan.for_worker(worker)["number"] for worker in workers}, {1, 2, 3, 4, 5})

    def test_failed_refresh_does_not_replace_a_fresh_plan_or_keep_it_forever(self):
        self.plan.refresh()
        self.read.side_effect = OSError("board unavailable")
        with self.assertRaises(OSError):
            self.plan.refresh()
        self.assertEqual(self.plan.for_worker("wisp"), row(2))
        self.now += 1800
        self.assertIsNone(self.plan.for_worker("wisp"))

    def test_claim_during_a_refresh_cannot_be_put_back_by_that_refresh(self):
        def concurrent_read(args):
            self.plan.claimed("ThornswoodRP/Thornswood", 1)
            return {"groups": self.groups}

        self.read.side_effect = concurrent_read
        self.plan.refresh()
        self.assertEqual(self.plan.for_worker("rift"), row(3))
        self.assertEqual(self.plan.for_worker("wisp"), row(2))
        self.assertEqual(self.plan.for_worker("echo"), row(4))

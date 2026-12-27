"""Bramble's scheduled jobs on GitHub, for a cloud thread to read (13 Dec 2026).

Checks:

- the owed-wake check (owed_wake.publish_jobs) hands tw-git each job of the
  profile's cron/jobs.json, with no prompt, when what it would say changed, and
  only a record tw-git took moves what it keeps; a job that runs every few
  minutes moving its own run times is no change;
- tw-git's jobs_record (thornswood_brokers/jobs_report.py) keeps one comment
  per Bot on the record issue, edited in place, with Hermes's own error line
  on one line, no key or address in it, and refuses what is not Hermes's shape;
- the policy names a repository the App reaches.
"""

import json
import sys as _sys
import tempfile
import unittest as _unittest
from pathlib import Path

from helpers import SRC
from thornswood_guard import owed_wake
from thornswood_guard.brokers import BrokerRefused

BOARD = {"id": "bd1f0e2a3c4d", "name": "tw-weekly-board-review", "state": "scheduled", "enabled": True,
         "schedule": {"kind": "cron", "expr": "37 8 * * 0", "display": "37 8 * * 0"},
         "schedule_display": "37 8 * * 0", "next_run_at": "2026-12-20T08:37:00-07:00",
         "last_run_at": "2026-12-13T08:37:04-07:00", "last_status": "error",
         "last_error": "RuntimeError: HTTP 401: invalid x-api-key", "prompt": "a prompt that never leaves"}
WAKE = {"id": "0a0b0c0d0e0f", "name": "tw-owed-wake", "state": "scheduled", "enabled": True,
        "schedule": {"kind": "interval", "minutes": 2, "display": "every 2m"}, "schedule_display": "every 2m",
        "next_run_at": "2026-12-13T19:02:00+00:00", "last_run_at": "2026-12-13T19:00:00+00:00",
        "last_status": "ok", "last_error": None, "prompt": "another prompt"}


class Asked:
    def __init__(self, refuse=False):
        self.calls, self.refuse = [], refuse

    def __call__(self, broker, op, args):
        self.calls.append((broker, op, json.loads(json.dumps(args))))
        if self.refuse:
            raise BrokerRefused("tw-git did not answer")
        return {"comment": 1, "changed": True}


class Publish(_unittest.TestCase):
    def test_the_check_under_test_is_this_repositorys(self):
        self.assertEqual(Path(owed_wake.__file__).resolve().parents[1], SRC.resolve())

    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        (self.home / "cron").mkdir()

    def jobs(self, *jobs):
        (self.home / "cron" / "jobs.json").write_text(json.dumps({"jobs": list(jobs)}), encoding="utf-8")

    def test_each_job_goes_once_without_its_prompt_and_again_only_when_it_changed(self):
        self.jobs(BOARD, WAKE)
        ask = Asked()
        self.assertIsNone(owed_wake.publish_jobs(self.home, "bramble", ask, 1765652400.0))
        ((broker, op, args),) = ask.calls
        self.assertEqual((broker, op, args["bot"], args["at"]), ("git", "jobs_record", "bramble", "2025-12-13T19:00:00Z"))
        self.assertEqual(args["jobs"][0], {"id": "bd1f0e2a3c4d", "name": "tw-weekly-board-review",
                                           "state": "scheduled", "enabled": True, "schedule": "37 8 * * 0",
                                           "next": "2026-12-20T08:37:00-07:00", "last": "2026-12-13T08:37:04-07:00",
                                           "last_status": "error",
                                           "last_error": "RuntimeError: HTTP 401: invalid x-api-key"})
        self.assertNotIn("prompt", json.dumps(args))
        # The owed-wake job's own run times move every two minutes: no new record for that.
        moved = dict(WAKE, next_run_at="2026-12-13T19:04:00+00:00", last_run_at="2026-12-13T19:02:00+00:00")
        self.jobs(BOARD, moved)
        owed_wake.publish_jobs(self.home, "bramble", ask, 1765652520.0)
        self.assertEqual(len(ask.calls), 1)
        # A run of the review that went well is a change.
        self.jobs(dict(BOARD, last_status="ok", last_error=None), moved)
        owed_wake.publish_jobs(self.home, "bramble", ask, 1765652640.0)
        self.assertEqual(len(ask.calls), 2)
        self.assertEqual(ask.calls[1][2]["jobs"][0]["last_status"], "ok")

    def test_what_failed_in_the_checks_own_work_goes_on_its_line(self):
        self.jobs(BOARD, WAKE)
        ask = Asked()
        owed_wake.publish_jobs(self.home, "bramble", ask, 1765652400.0, "no sweep record was deleted (x)")
        board, wake = ask.calls[0][2]["jobs"]
        self.assertEqual((board["last_error"], wake["last_error"]),
                         ("RuntimeError: HTTP 401: invalid x-api-key", "no sweep record was deleted (x)"))
        owed_wake.publish_jobs(self.home, "bramble", ask, 1765652520.0)
        self.assertIsNone(ask.calls[1][2]["jobs"][1]["last_error"], "gone once it works")

    def test_a_record_tw_git_did_not_take_is_handed_again(self):
        self.jobs(BOARD)
        said = owed_wake.publish_jobs(self.home, "bramble", Asked(refuse=True), 1765652400.0)
        self.assertIn("the scheduled jobs record was not written (tw-git did not answer)", said)
        ask = Asked()
        self.assertIsNone(owed_wake.publish_jobs(self.home, "bramble", ask, 1765652520.0))
        self.assertEqual(len(ask.calls), 1)

    def test_an_unreadable_file_hands_nothing_and_no_file_is_no_jobs(self):
        (self.home / "cron" / "jobs.json").write_text("{half", encoding="utf-8")
        ask = Asked()
        self.assertIsNone(owed_wake.publish_jobs(self.home, "bramble", ask, 1765652400.0))
        self.assertEqual(ask.calls, [])
        (self.home / "cron" / "jobs.json").unlink()
        owed_wake.publish_jobs(self.home, "bramble", ask, 1765652400.0)
        self.assertEqual(ask.calls[0][2]["jobs"], [])


if not _sys.platform.startswith("linux"):
    raise _unittest.SkipTest("the brokers run only on the Oracle VM; their tests run there")

import copy  # noqa: E402

from test_git_service import OPS, World  # noqa: E402

from thornswood_brokers.jobs_report import clean_text  # noqa: E402
from thornswood_brokers.wire import Refused  # noqa: E402
from thornswood_guard.policy import Policy, PolicyError  # noqa: E402

ROW = {"id": "bd1f0e2a3c4d", "name": "tw-weekly-board-review", "state": "scheduled", "enabled": True,
       "schedule": "37 8 * * 0", "next": "2026-12-20T08:37:00-07:00", "last": "2026-12-13T08:37:04-07:00",
       "last_status": "error", "last_error": "RuntimeError: HTTP 401: invalid x-api-key"}


class Record(_unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.issue = int(self.w.git.policy.data["jobs_record"]["issue"])
        self.w.fake.add_issue(OPS, self.issue)
        self.op, self.callers = self.w.git.ops()["jobs_record"]

    def comments(self):
        return [c["body"] for c in self.w.fake.comments.get((OPS, self.issue), [])]

    def ask(self, bot="bramble", jobs=(ROW,), at="2026-12-13T19:00:00Z"):
        return self.op("hermes", {"bot": bot, "jobs": [dict(j) for j in jobs], "at": at})

    def test_only_the_gateway_user_and_never_a_bots_tool(self):
        from thornswood_guard.brokers import GIT_OPS
        self.assertEqual(self.callers, {"hermes"})
        self.assertNotIn("jobs_record", GIT_OPS)

    def test_one_comment_per_bot_edited_in_place(self):
        self.assertTrue(self.ask()["changed"])
        (body,) = self.comments()
        self.assertIn("**bramble**: 1 scheduled job as Hermes held them at 2026-12-13T19:00:00Z", body)
        self.assertIn("- `tw-weekly-board-review` (`bd1f0e2a3c4d`), scheduled, runs `37 8 * * 0`; next "
                      "2026-12-20T08:37:00-07:00; last ran 2026-12-13T08:37:04-07:00, error. Hermes recorded: "
                      "`RuntimeError: HTTP 401: invalid x-api-key`.", body)
        self.assertEqual(self.ask()["changed"], False, "the same record writes nothing")
        self.ask(jobs=(dict(ROW, last_status="ok", last_error=None),))
        (body,) = self.comments()
        self.assertIn("last ran 2026-12-13T08:37:04-07:00, ok.", body)
        self.ask(bot="rift", jobs=())
        self.assertEqual(len(self.comments()), 2)
        self.assertIn("No scheduled jobs.", self.comments()[1])

    def test_no_key_token_or_address_goes_out(self):
        self.assertEqual(clean_text("HTTP 401 for " + "sk" + "-ant-api03-abcdefghijklmnop at 10.0.0.4", 300),
                         "HTTP 401 for <hidden> at <address>")
        # Built here, so no file of the repository holds a string shaped like a token (test_apply).
        self.assertNotIn("ghp_", clean_text("token " + "ghp" + "_" + "abcdefghijklmnopqrstuvwxyz1234", 300))
        self.assertNotIn("secret", clean_text("Authorization: Bearer secret-value", 300))
        self.assertEqual(clean_text("one\nline   only", 300), "one line only")

    def test_what_is_not_hermess_shape_is_refused(self):
        for bot, jobs, at in (("Bramble!", [ROW], "2026-12-13T19:00:00Z"), ("bramble", "x", "2026-12-13T19:00:00Z"),
                              ("bramble", [dict(ROW, id="../x")], "2026-12-13T19:00:00Z"),
                              ("bramble", [dict(ROW, state="exploded")], "2026-12-13T19:00:00Z"),
                              ("bramble", [dict(ROW, next="soon")], "2026-12-13T19:00:00Z"),
                              ("bramble", [ROW] * 31, "2026-12-13T19:00:00Z"), ("bramble", [ROW], None)):
            with self.subTest(bot=bot, at=at), self.assertRaises(Refused):
                self.op("hermes", {"bot": bot, "jobs": jobs, "at": at})
        self.assertEqual(self.comments(), [])

    def test_the_policy_names_a_repository_the_app_reaches(self):
        data = copy.deepcopy(self.w.git.policy.data)
        data["jobs_record"]["repo"] = "nowhere"
        with self.assertRaises(PolicyError):
            Policy(data)

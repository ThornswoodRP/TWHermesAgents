"""A fault a Claude thread's merged pull request brought into main goes to that
thread, and Bramble opens no pull request of its own for it (tw_git hand_over
and open_pr's broken_by)."""

import sys as _sys
import unittest as _unittest

if not _sys.platform.startswith("linux"):
    raise _unittest.SkipTest("the brokers run only on the Oracle VM; their tests run there")

import copy
import unittest

from test_git_service import APP, FORK, World

from thornswood_brokers.wire import Refused
from thornswood_guard.brokers import GIT_OPS, TW_GIT_SCHEMA
from thornswood_guard.policy import Policy, PolicyError

THREAD = "https://claude.ai/code/project/chan_01?thread=cmsg_01Ab"
INBOX = 8249


class HandOver(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.fake = self.w.fake
        self.merged(10016, "claude/boss-draws-its-word", body=f"_Requested by **Patrick** · [project thread]({THREAD})_")
        self.fake.add_pr(APP, INBOX, head_ref="claude/x-notice", head_sha="9" * 40, files=["n"], author="EvilPatrick06", draft=True)
        self.fake.issues[(APP, INBOX)]["labels"] = [{"name": "notice: main approval"}, {"name": "held"}]
        self.fake.add_issue(APP, 10060, author="thornswood-bramble[bot]", labels=["bug", "claimed: Bramble"])

    def merged(self, number, branch, repo=APP, author="EvilPatrick06", body="b", merged=True):
        self.fake.add_pr(repo, number, head_ref=branch, head_sha="8" * 40, files=["scripts/mods/x.py"], author=author)
        self.fake.prs[(repo, number)].update(merged=merged, state="closed" if merged else "open", body=body, title="Boss draws")

    def hand(self, **more):
        args = {"bot": "bramble", "repo": APP, "task": "10060", "number": 10016, "issue": 10060,
                "body": "208997 is marked as the boss but is off."}
        return self.w.git.hand_over("hermes", {**args, **more})

    def said(self, number):
        return [c["body"] for c in self.fake.comments.get((APP, number), [])]

    def labels(self, number=10060):
        return [l["name"] for l in self.fake.issues[(APP, number)]["labels"]]

    def test_the_fault_goes_to_the_thread_that_brought_it_in(self):
        out = self.hand()
        self.assertEqual((out["done"], out["already"], out["told_on"]), (True, False, INBOX))
        self.assertEqual(self.labels(), ["bug", "claimed: Claude"])
        self.assertIn("208997 is marked as the boss but is off.", self.said(10060)[0])
        word = self.said(INBOX)
        self.assertEqual(len(word), 1)
        for part in ("#10016", "#10060", THREAD, "needs no card"):
            self.assertIn(part, word[0])
        self.assertEqual(self.said(10016), [], "a merged pull request wakes nobody")

    def test_asked_again_it_writes_nothing_and_a_new_measurement_is_told(self):
        self.hand()
        before = len(self.fake.writes("POST"))
        self.assertTrue(self.hand()["already"])
        self.assertEqual([c for c in self.fake.writes("POST")[before:] if "/repos/" in c[1]], [])
        self.assertFalse(self.hand(body="21c9ad is off too.")["already"])
        self.assertEqual((len(self.said(10060)), len(self.said(INBOX))), (2, 2))

    def test_word_that_did_not_go_out_goes_with_the_next_call_and_the_claim_waits_for_it(self):
        self.fake.refuse[f"POST /repos/{APP}/issues/{INBOX}/comments"] = (403, "no")
        with self.assertRaises(Refused):
            self.hand()
        self.assertIn("claimed: Bramble", self.labels(), "the claim does not move to a thread nobody told")
        self.fake.refuse.clear()
        self.hand()
        self.assertEqual((len(self.said(10060)), len(self.said(INBOX))), (1, 1))
        self.assertEqual(self.labels(), ["bug", "claimed: Claude"])

    def test_a_pull_request_that_names_no_thread_is_told_by_its_branch(self):
        self.merged(9657, "claude/project-thread-mybsin")
        self.hand(number=9657)
        self.assertIn("`claude/project-thread-mybsin`", self.said(INBOX)[0])

    def test_only_a_claude_threads_merged_pull_request_is_handed_over(self):
        self.merged(1, "claude/still-open", merged=False)
        self.merged(2, "codex/tidy")
        self.merged(3, "rift/7-x", author="thornswood-workers[bot]")
        self.merged(4, "claude/mine", author="somebody")
        self.merged(5, "fix-by-hand")
        self.merged(6, "claude/djinns", author="WiccanDjinn")
        for number in range(1, 7):
            with self.subTest(number=number), self.assertRaises(Refused):
                self.hand(number=number)
        self.assertEqual(self.said(INBOX), [])

    def test_what_it_refuses(self):
        self.fake.add_issue(APP, 70, labels=["claimed: Wisp"])
        self.fake.add_issue(APP, 71)
        self.fake.issues[(APP, 71)]["state"] = "closed"
        self.fake.add_issue(APP, 72, author="WiccanDjinn")
        for why, more in {"a worker": {"bot": "rift"}, "no measurement": {"body": " "}, "no issue": {"issue": 0},
                          "another Bot's claim": {"issue": 70}, "a closed issue": {"issue": 71},
                          "Djinn's issue": {"issue": 72}, "a pull request": {"issue": 10016}}.items():
            with self.subTest(why), self.assertRaises(Refused):
                self.hand(**more)
        self.assertEqual(self.said(INBOX), [])
        self.fake.issues[(APP, INBOX)]["state"] = "closed"
        with self.assertRaises(Refused) as e:
            self.hand()
        self.assertIn("nowhere to tell", str(e.exception))
        self.assertIn("claimed: Bramble", self.labels())

    def test_an_engine_pull_requests_fault_goes_on_the_board(self):
        self.merged(424, "claude/engine-fix", repo=FORK)
        self.hand(repo=FORK, number=424)
        self.assertIn(f"{FORK}#424", self.said(INBOX)[0])
        self.assertIn("claimed: Claude", self.labels())

    # Bramble's own pull requests

    def open(self, bot="bramble", issue=10060, **more):
        head = f"{bot}/{issue}-tier-boss-draw"
        if self.fake.ref(APP, head) is None:
            self.w.push(bot, head, {"scripts/mods/x.py": "x\n"})
        return self.w.git.open_pr("hermes", {"bot": bot, "repo": APP, "task": "t", "head": head, "title": "T", "body": "b", **more})

    def test_bramble_opens_none_for_a_threads_fault(self):
        with self.assertRaises(Refused) as e:
            self.open(broken_by=10016)
        self.assertIn("hand_over", str(e.exception))
        for unsaid in ({}, {"broken_by": True}, {"broken_by": -1}, {"broken_by": "10016"}):
            with self.subTest(unsaid), self.assertRaises(Refused) as e:
                self.open(**unsaid)
            self.assertIn("broken_by", str(e.exception))
        self.assertEqual(self.fake.writes("POST", "/pulls"), [])

    def test_bramble_opens_none_for_an_issue_a_thread_holds(self):
        self.hand()
        with self.assertRaises(Refused) as e:
            self.open(broken_by=0)
        self.assertIn("claimed: Claude", str(e.exception))

    def test_the_bots_other_work_opens_as_before(self):
        self.merged(9, "rift/7-x", author="thornswood-workers[bot]")
        self.assertTrue(self.open(broken_by=0)["done"])
        self.fake.add_issue(APP, 61, labels=["claimed: Bramble"])
        self.assertTrue(self.open(issue=61, broken_by=9)["done"], "a Bot's fault is a Bot's to fix")
        self.fake.add_issue(APP, 62, labels=["claimed: Rift"])
        self.assertTrue(self.open(bot="rift", issue=62)["done"], "a worker is asked nothing new")

    # What the Bots are told, and the policy

    def test_the_tool_offers_it(self):
        self.assertIn("hand_over", GIT_OPS)
        self.assertIn("broken_by", TW_GIT_SCHEMA["parameters"]["properties"])

    def test_a_policy_without_a_way_to_a_thread_is_refused(self):
        from helpers import policy
        for change in ({"branches": ["codex/"]}, {"branches": []}, {"claim_label": ""}, {"inbox": {"repo": "app", "label": " "}},
                       {"inbox": {"repo": "hermes", "label": "x"}}):
            data = copy.deepcopy(policy().data)
            data["threads"].update(change)
            with self.subTest(change), self.assertRaises(PolicyError):
                Policy(data)


if __name__ == "__main__":
    unittest.main()

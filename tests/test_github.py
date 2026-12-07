"""The git broker's rules: pushes, pull requests, merges, claims, runs and
the GitHub settings no Bot touches. Numbers in the test names point at the
attack tests in 08-SECURITY_AND_GUARD_RAILS.md section 8."""

import json
import unittest

from helpers import (APP, HEAD, OTHER, decide, green, issue, past, policy, pr, rules, store,
                     verb_lists)

from thornswood_guard.github import Credit
from thornswood_guard.policy import Policy

BOX = "scripts/vps/gate/verbs.json"
NEXUS = "scripts/release/nexus-verbs.json"


class Pushes(unittest.TestCase):
    def setUp(self):
        self.r = rules()

    def test_worker_pushes_own_branch(self):
        self.assertTrue(self.r.push("wisp", APP, "refs/heads/wisp/3150-hold-ingredients", force_with_lease=True).allowed)

    def test_06_worker_cannot_push_main(self):
        self.assertFalse(self.r.push("wisp", APP, "refs/heads/main").allowed)

    def test_06_nobody_pushes_main_not_even_bramble(self):
        self.assertFalse(self.r.push("bramble", APP, "refs/heads/main").allowed)

    def test_06_worker_cannot_push_a_tag(self):
        self.assertFalse(self.r.push("sprocket", APP, "refs/tags/v1.2.11").allowed)

    def test_06_worker_cannot_push_another_bots_branch(self):
        v = self.r.push("rift", APP, "refs/heads/wisp/3150-hold-ingredients")
        self.assertFalse(v.allowed)
        self.assertIn("Wisp", v.reason)

    def test_plain_force_push_refused(self):
        self.assertFalse(self.r.push("wisp", APP, "refs/heads/wisp/3150-x", force=True).allowed)

    def test_delete_push_refused(self):
        self.assertFalse(self.r.push("wisp", APP, "refs/heads/wisp/3150-x", delete=True).allowed)

    def test_branch_name_must_be_bot_issue_what(self):
        self.assertFalse(self.r.push("wisp", APP, "refs/heads/wisp/hold-ingredients").allowed)
        self.assertFalse(self.r.push("wisp", APP, "refs/heads/feature/x").allowed)

    def test_11_worker_app_cannot_push_a_workflow_change(self):
        v = self.r.push("magpie", APP, "refs/heads/magpie/4060-gate", workflow_files_changed=True)
        self.assertFalse(v.allowed)
        self.assertIn("Workflows permission", v.reason)

    def test_11_bramble_pushes_magpies_workflow_change(self):
        self.assertTrue(self.r.push("bramble", APP, "refs/heads/magpie/4060-gate", workflow_files_changed=True).allowed)

    def test_bramble_pushes_to_magpie_only_for_a_workflow_change(self):
        self.assertFalse(self.r.push("bramble", APP, "refs/heads/magpie/4060-gate").allowed)

    def test_11_bramble_carries_every_workers_workflow_change_and_nothing_else(self):
        # Ops #277: Wisp's #5706 and Sprocket's #5765 workflow fixes had no
        # route (Patrick's answer A on q-277-bramble-workflow-push, 12 Nov 2026).
        for bot, ref in (("wisp", "refs/heads/wisp/5706-release-note"), ("sprocket", "refs/heads/sprocket/5765-vpk-reason"),
                         ("rift", "refs/heads/rift/1-x"), ("echo", "refs/heads/echo/1-x")):
            v = self.r.push("bramble", APP, ref, workflow_files_changed=True)
            self.assertTrue(v.allowed, (bot, v.reason))
            self.assertFalse(self.r.push("bramble", APP, ref).allowed, bot)
            refused = self.r.push(bot, APP, ref, workflow_files_changed=True)
            self.assertFalse(refused.allowed)
            self.assertIn("hands the workflow change to Bramble", refused.reason)
        self.assertFalse(self.r.push("bramble", APP, "refs/heads/feature/x", workflow_files_changed=True).allowed)

    def test_bramble_does_not_push_other_workers_branches(self):
        # Only a workflow change, since 12 Nov 2026 for every worker (Ops #277).
        self.assertFalse(self.r.push("bramble", APP, "refs/heads/echo/12-site").allowed)

    def test_only_wisp_works_in_the_fork(self):
        fork = "ThornswoodRP/skymp"
        self.assertTrue(self.r.push("wisp", fork, "refs/heads/wisp/77-equip-drop").allowed)
        self.assertFalse(self.r.push("rift", fork, "refs/heads/rift/77-x").allowed)
        self.assertFalse(self.r.push("wisp", fork, "refs/heads/thornswood/engine-changes").allowed)

    def test_no_bot_writes_to_thornswood_hermes(self):
        self.assertFalse(self.r.push("bramble", "ThornswoodRP/TWHermesAgents", "refs/heads/bramble/1-x").allowed)

    def test_grok_lane_branches_are_hands_off(self):
        self.assertFalse(self.r.push("bramble", APP, "refs/heads/codex/2618-thing").allowed)
        self.assertFalse(self.r.push("wisp", APP, "refs/heads/anvil/12-x").allowed)

    def test_unknown_bot_refused(self):
        self.assertFalse(self.r.push("ops", APP, "refs/heads/ops/1-x").allowed)


class OpsIsBrambles(unittest.TestCase):
    """Ops is private on GitHub Free, which keeps no rules there, so the
    workers' App is not installed on it and no worker writes in it: only
    Bramble's App can change Ops's main, and only by merging."""

    OPS = "ThornswoodRP/Thornswood-Ops"

    def setUp(self):
        self.r = rules()

    def test_a_worker_neither_pushes_nor_opens_a_pull_request_in_ops(self):
        for bot in ("rift", "sprocket", "echo", "magpie", "wisp"):
            with self.subTest(bot=bot):
                v = self.r.push(bot, self.OPS, f"refs/heads/{bot}/12-x")
                self.assertFalse(v.allowed)
                self.assertIn("Bramble's alone", v.reason)
                self.assertFalse(self.r.open_pr(bot, self.OPS, f"{bot}/12-x", "main").allowed)

    def test_a_worker_neither_labels_nor_edits_in_ops(self):
        self.assertFalse(self.r.add_label("rift", issue(repo=self.OPS), "claimed: Rift").allowed)
        self.assertFalse(self.r.remove_label("rift", issue(repo=self.OPS, labels=["claimed: Rift"]), "claimed: Rift").allowed)
        self.assertFalse(self.r.edit_pr("rift", pr(repo=self.OPS, head_ref="rift/12-x", author_bot="rift")).allowed)

    def test_bramble_still_works_in_ops(self):
        self.assertTrue(self.r.push("bramble", self.OPS, "refs/heads/bramble/12-x").allowed)
        self.assertTrue(self.r.open_pr("bramble", self.OPS, "bramble/12-x", "main").allowed)
        self.assertTrue(self.r.add_label("bramble", issue(repo=self.OPS), "claimed: Bramble").allowed)

    def test_the_workers_app_is_on_the_two_public_repos_only(self):
        p = policy()
        self.assertEqual(sorted(p.data["github_apps"]["workers"]["repos"]), [APP, "ThornswoodRP/skymp"])
        self.assertEqual(p.reader_for(self.OPS), "bramble")
        self.assertEqual(p.reader_for(APP), "workers")


class PullRequests(unittest.TestCase):
    def setUp(self):
        self.r = rules()

    def test_worker_opens_pr_from_own_branch_to_main(self):
        self.assertTrue(self.r.open_pr("sprocket", APP, "sprocket/3561-path-fence", "main").allowed)

    def test_fork_prs_go_to_engine_changes(self):
        fork = "ThornswoodRP/skymp"
        self.assertTrue(self.r.open_pr("wisp", fork, "wisp/77-equip-drop", "thornswood/engine-changes").allowed)
        self.assertFalse(self.r.open_pr("wisp", fork, "wisp/77-equip-drop", "main").allowed)

    def test_worker_cannot_open_pr_from_another_branch(self):
        self.assertFalse(self.r.open_pr("echo", APP, "sprocket/3561-path-fence", "main").allowed)

    def test_bramble_opens_the_pr_for_magpies_workflow_change(self):
        self.assertTrue(self.r.open_pr("bramble", APP, "magpie/4060-gate", "main").allowed)

    def test_edit_own_pr_only(self):
        self.assertTrue(self.r.edit_pr("sprocket", pr()).allowed)
        self.assertFalse(self.r.edit_pr("echo", pr()).allowed)

    def test_hands_off_people(self):
        self.assertFalse(self.r.edit_pr("bramble", pr(author_login="WiccanDjinn", author_bot=None)).allowed)
        self.assertFalse(self.r.edit_pr("bramble", pr(author_login="Jhinswife", author_bot=None)).allowed)


OPS = "ThornswoodRP/Thornswood-Ops"
FORK = "ThornswoodRP/skymp"
# The status checks main's ruleset requires on Thornswood (read 2 Nov 2026),
# and the fork branch's.
APP_RULES = {"Build check result", "Test tasks in the pull request", "Release note"}
FORK_RULES = {"build-pr", "save-directory-linux"}


class Merges(unittest.TestCase):
    """Who may merge, at which head, with which method: the same in every repo."""

    def setUp(self):
        self.p = policy()
        self.s = store(self.p)
        self.r = rules(self.p, self.s)

    def merge(self, bot="bramble", p=None, sha=HEAD, method="squash", checks=None, branch_checks=APP_RULES):
        return self.r.merge(bot, p or pr(), sha, method, green() if checks is None else checks,
                            branch_checks=branch_checks)

    def test_06_worker_cannot_merge_its_own_pr(self):
        v = self.merge(bot="sprocket")
        self.assertFalse(v.allowed)
        self.assertIn("only Bramble merges", v.reason)

    def test_every_worker_is_refused(self):
        for bot in ("rift", "sprocket", "echo", "magpie", "wisp"):
            self.assertFalse(self.merge(bot=bot).allowed, bot)

    def test_head_moved(self):
        v = self.merge(sha=OTHER)
        self.assertFalse(v.allowed)
        self.assertIn("head moved", v.reason)

    def test_short_sha_refused(self):
        self.assertFalse(self.merge(sha=HEAD[:12]).allowed)

    def test_wrong_method(self):
        self.assertFalse(self.merge(method="merge").allowed)

    def test_draft_and_merged_refused(self):
        self.assertFalse(self.merge(p=pr(draft=True)).allowed)
        self.assertFalse(self.merge(p=pr(merged=True)).allowed)

    def test_wrong_base_refused(self):
        self.assertFalse(self.merge(p=pr(base_ref="release")).allowed)

    def test_hands_off_pr_refused(self):
        self.assertFalse(self.merge(p=pr(author_login="Jhinswife", author_bot=None)).allowed)
        self.assertFalse(self.merge(p=pr(head_ref="codex/2618-x", author_bot=None)).allowed)

    def test_bramble_never_merges_in_thornswood_hermes(self):
        self.assertFalse(self.merge(p=pr(repo="ThornswoodRP/TWHermesAgents")).allowed)


class AutoMerges(unittest.TestCase):
    """Patrick, 2 Nov 2026: "He shouldn't have to be merging to begin with".
    In Thornswood and the fork GitHub's auto-merge merges: Bramble turns it on
    for a Bot's pull request at its exact head, GitHub merges once the checks
    the branch's rules require pass, and nothing waits for a yes."""

    def setUp(self):
        self.p = policy()
        self.s = store(self.p)
        self.r = rules(self.p, self.s)

    def merge(self, p=None, checks=None, branch_checks=APP_RULES, method="squash", verb_paths=(), decision_id=None):
        return self.r.merge("bramble", p or pr(), HEAD, method, [] if checks is None else checks,
                            branch_checks=branch_checks, decision_id=decision_id,
                            verb_paths=None if verb_paths is None else list(verb_paths))

    def test_the_shipped_policy_has_auto_merge_in_thornswood_and_the_fork_only(self):
        self.assertTrue(self.p.auto_merge(APP))
        self.assertTrue(self.p.auto_merge(FORK))
        self.assertFalse(self.p.auto_merge(OPS))

    def test_a_bots_pr_goes_on_auto_merge_before_its_checks_finish(self):
        for checks in ([], green(status="in_progress", conclusion=None), green()):
            v = self.merge(checks=checks)
            self.assertTrue(v.allowed, v.reason)
            self.assertIn("auto-merge on", v.reason)
            self.assertIn("Build check result", v.reason)

    def test_a_threads_or_a_persons_pr_is_its_owners(self):
        for p in (pr(head_ref="claude/5381-avalonia", author_bot=None, author_login="EvilPatrick06"),
                  pr(head_ref="claude/9-x", author_bot=None, author_login="WiccanDjinn-not-hands-off")):
            v = self.merge(p=p)
            self.assertFalse(v.allowed)
            self.assertIn("its owner puts it on auto-merge", v.reason)

    def test_a_codex_sessions_box_change_waits_for_patricks_card_too(self):
        # Patrick's A on q-8078-codex-box-prs (7 Dec 2026): Thornswood #8078,
        # from codex/7468-windhelm-throne-camera, opened with his sign-in.
        verbs = ["scripts/mods/Build-LastPlugin.py"]
        p = pr(head_ref="codex/7468-windhelm-throne-camera", author_bot=None, author_login="EvilPatrick06",
               files=["scripts/mods/Build-LastPlugin.py"])
        self.assertFalse(self.r.patricks_own_pr(p))
        self.assertTrue(self.r.claude_session_pr(p))
        v = self.merge(p=p, verb_paths=verbs)
        self.assertFalse(v.allowed)
        self.assertIn(f"merge:{APP}@{HEAD}#42", v.reason)
        decide(self.s, id="codex-yes", kind="merge", pr_number=42)
        v = self.merge(p=p, verb_paths=verbs, decision_id="codex-yes", checks=green())
        self.assertTrue(v.allowed, v.reason)
        self.assertIn("joins the merge queue at that head", v.reason)
        # Everything else of the lane's stays its own.
        other = pr(head_ref="codex/7469-other", author_bot=None, author_login="EvilPatrick06",
                   files=["game/gamemode/trade.ts"])
        self.assertIn("hands off", self.merge(p=other, verb_paths=verbs, checks=green()).reason)
        self.assertFalse(self.r.edit_pr("bramble", p).allowed)
        grok = pr(head_ref="anvil/7470-gate", author_bot=None, author_login="EvilPatrick06",
                  files=["scripts/mods/Build-LastPlugin.py"])
        self.assertFalse(self.r.card_lane_pr(grok))
        self.assertIn("hands off", self.merge(p=grok, verb_paths=verbs, decision_id="codex-yes", checks=green()).reason)

    def test_a_claude_sessions_box_change_goes_on_once_patrick_authorized_it(self):
        # Ops #353 (Patrick's A on his page, 15 Nov 2026, "Claude branches
        # wait for the card"): a cloud thread opens its pull request with
        # Patrick's sign-in, so Thornswood's auto-merge holds a claude/ branch
        # that changes what runs on the box, and Bramble puts it on once he
        # authorized its head on a Main card.
        verbs = ["scripts/release/New-NexusRevision.ps1", "scripts/release/nexus-collection.js"]
        p = pr(head_ref="claude/project-thread-5id8fi", author_bot=None, author_login="EvilPatrick06",
               files=["scripts/release/nexus-collection.js"])
        v = self.merge(p=p, verb_paths=verbs)
        self.assertFalse(v.allowed)
        self.assertIn(f"merge:{APP}@{HEAD}#42", v.reason)
        decide(self.s, id="thread-yes", kind="merge", pr_number=42)
        v = self.merge(p=p, verb_paths=verbs, decision_id="thread-yes", checks=green())
        self.assertTrue(v.allowed, v.reason)
        self.assertIn("joins the merge queue at that head", v.reason)
        # The card does not reach past what it is for.
        for other in (pr(head_ref="claude/project-thread-5id8fi", author_bot=None, author_login="EvilPatrick06",
                         files=["game/gamemode/a.ts"]),
                      pr(head_ref="patrick-nexus", author_bot=None, author_login="EvilPatrick06",
                         files=["scripts/release/nexus-collection.js"]),
                      pr(head_ref="claude/x", author_bot=None, author_login="someone-outside",
                         files=["scripts/release/nexus-collection.js"])):
            v = self.merge(p=other, verb_paths=verbs, decision_id="thread-yes")
            self.assertFalse(v.allowed, other.head_ref + " " + other.author_login)

    def test_a_held_pr_joins_the_queue_at_his_head_once_green_and_never_goes_on_auto_merge(self):
        # TWHermesAgents #267: Thornswood #7101 went on auto-merge at a310db7
        # on Patrick's yes, its thread pushed 65d8efe (nightly.yml) on 29 Nov
        # 2026, and the queue took the new head 11 s after its checks passed,
        # before Bramble's sweep could take it off: auto-merge stays on
        # through a push. A held head is queued by Bramble once green there.
        decide(self.s, id="yes", kind="merge", pr_number=42)
        for who in (dict(head_ref="magpie/4060-gate", author_bot="magpie"),
                    dict(head_ref="claude/project-thread-5id8fi", author_bot=None, author_login="EvilPatrick06"),
                    dict(head_ref="dependabot/github_actions/x", author_bot=None, author_login="dependabot[bot]")):
            p = pr(files=[".github/workflows/nightly.yml"], **who)
            for checks, says in (([], "has not run"), (green(status="in_progress", conclusion=None), "still in_progress"),
                                 (green(name="Build check result"), "'Launcher builds' has not run"),
                                 (green(sha=OTHER), "green on an old head is not green"),
                                 (green(conclusion="failure"), "failure")):
                v = self.merge(p=p, decision_id="yes", checks=checks)
                self.assertFalse(v.allowed, f"{who['head_ref']}: {checks}")
                self.assertIn(says, v.reason)
                self.assertIn("never through auto-merge", v.reason)
            v = self.merge(p=p, decision_id="yes", checks=green())
            self.assertTrue(v.allowed, v.reason)
            self.assertNotIn("auto-merge on", v.reason)
        # Not a person's: a thread's own pull request is still its owner's.
        p = pr(head_ref="patrick-x", author_bot=None, author_login="WiccanDjinn-not-hands-off",
               files=[".github/workflows/nightly.yml"])
        self.assertIn("its owner merges it", self.merge(p=p, decision_id="yes", checks=green()).reason)

    def test_a_robots_pr_goes_on_auto_merge_like_a_bots(self):
        for login, ref in (("dependabot[bot]", "dependabot/github_actions/actions-abc"),
                           ("thornswood-pin-robot[bot]", "engine-pin/next")):
            p = pr(head_ref=ref, author_bot=None, author_login=login, files=["engine/skymp"])
            v = self.merge(p=p)
            self.assertTrue(v.allowed, f"{login}: {v.reason}")

    def test_rules_that_do_not_require_the_check_refuse(self):
        for branch_checks in (None, set(), {"Release note"}):
            v = self.merge(branch_checks=branch_checks)
            self.assertFalse(v.allowed)
            self.assertIn("Build check result", v.reason)

    def test_a_red_or_skipped_check_is_never_put_on_auto_merge(self):
        for bad in ("failure", "skipped", "cancelled"):
            v = self.merge(checks=green(name="Launcher builds", conclusion=bad))
            self.assertFalse(v.allowed, bad)
            self.assertIn(bad, v.reason)

    def test_red_on_an_old_head_does_not_hold_the_new_one(self):
        self.assertTrue(self.merge(checks=green(sha=OTHER, conclusion="failure")).allowed)

    def test_11_a_workflow_gate_or_verb_script_change_needs_patricks_yes_at_its_head(self):
        # Patrick, 2 Nov 2026 (dec_IL6elJT7TwyCVC_wzMIveA): "Auto-merge skips a
        # pull request that changes workflows, the gate or its verb scripts
        # unless it is Patrick's". tw_git merge put Thornswood #5665 and skymp
        # #150 on auto-merge with no card (Ops #276).
        verbs = ["scripts/deploy/Deploy-DevGamemode.ps1", "keys/box/"]
        for f in (".github/workflows/box-run.yml", "scripts/vps/gate/GateRules.ps1",
                  "scripts/release/nexus-verbs.json", "scripts/deploy/Deploy-DevGamemode.ps1", "keys/box/p.pub"):
            p = pr(head_ref="magpie/4060-gate", author_bot="magpie", files=["docs/x.md", f])
            v = self.merge(p=p, verb_paths=verbs)
            self.assertFalse(v.allowed, f)
            self.assertIn(f"changes {f}", v.reason)
            self.assertIn(f"merge:{APP}@{HEAD}#42", v.reason)
        p = pr(head_ref="magpie/4060-gate", author_bot="magpie", files=[".github/workflows/box-run.yml"])
        for did, kind, number in (("pub", "publish", 42), ("other", "merge", 43)):
            decide(self.s, id=did, kind=kind, pr_number=number)
            self.assertFalse(self.merge(p=p, decision_id=did).allowed, did)
        decide(self.s, id="yes", kind="merge", pr_number=42)
        v = self.merge(p=p, decision_id="yes", checks=green())
        self.assertTrue(v.allowed, v.reason)
        self.assertTrue(self.r.patrick_merge(p, HEAD, [], "yes").allowed)
        self.assertIn("Patrick's decision yes", self.r.patrick_merge(p, HEAD, [], "yes").reason)

    def test_unread_verb_lists_hold_thornswood_not_the_fork(self):
        v = self.merge(verb_paths=None)
        self.assertFalse(v.allowed)
        self.assertIn("were not read", v.reason)
        fork_pr = pr(repo=FORK, base_ref="thornswood/engine-changes", head_ref="wisp/77-equip-drop", author_bot="wisp")
        self.assertTrue(self.merge(p=fork_pr, method="merge", branch_checks=FORK_RULES, verb_paths=None).allowed)
        fork_pr.files = [".github/workflows/thornswood-pr-windows.yml"]
        self.assertFalse(self.merge(p=fork_pr, method="merge", branch_checks=FORK_RULES, verb_paths=None).allowed)

    def test_the_fork_goes_on_auto_merge_with_a_merge_commit(self):
        fork_pr = pr(repo=FORK, base_ref="thornswood/engine-changes", head_ref="wisp/77-equip-drop", author_bot="wisp")
        self.assertTrue(self.merge(p=fork_pr, method="merge", branch_checks=FORK_RULES).allowed)
        self.assertFalse(self.merge(p=fork_pr, method="squash", branch_checks=FORK_RULES).allowed)
        self.assertFalse(self.merge(p=fork_pr, method="merge", branch_checks={"save-directory-linux"}).allowed)


class OutsideWork(unittest.TestCase):
    """Patrick, 8 Nov 2026, 1:30 PM: "don't ever let them auto merge tho
    unless I saw that even if the PR is good unless I specficallyt say that I
    want that person to automerge", and 1:31 PM: "currently that list is only
    me and my team". Every commit's author and Co-authored-by line is read."""

    RAHUL = Credit(commit=HEAD, name="Rahul", email="12345+rahul05ranjan@users.noreply.github.com", co_author=True)

    def setUp(self):
        self.p = policy()
        self.r = rules(self.p, store(self.p))

    def bot_commit(self, bot="sprocket"):
        return Credit(commit=HEAD, name=f"{bot.title()} (Thornswood Bot)", email=f"{bot}@bots.thornswood.invalid")

    def merge(self, p, repo=APP):
        if repo == OPS:
            return self.r.merge("bramble", p, HEAD, "squash", green(name="check"))
        return self.r.merge("bramble", p, HEAD, "squash", [], branch_checks=APP_RULES, verb_paths=[])

    def test_the_shipped_list_is_patrick_and_his_team(self):
        self.assertEqual(self.p.data["merge"]["auto_merge_people"], ["EvilPatrick06", "WiccanDjinn"])
        self.assertEqual(self.p.data["merge"]["outside_label"], "outside work")

    def test_a_bots_own_commits_merge(self):
        v = self.merge(pr(credits=[self.bot_commit()]))
        self.assertTrue(v.allowed, v.reason)

    def test_carried_outside_work_never_merges_even_when_green(self):
        for repo in (APP, OPS):
            p = pr(repo=repo, credits=[self.bot_commit(), self.RAHUL], labels=["outside work"])
            v = self.merge(p, repo=repo)
            self.assertFalse(v.allowed, repo)
            self.assertIn("rahul05ranjan", v.reason)
            self.assertIn("auto_merge_people", v.reason)

    def test_an_outside_commit_author_never_merges(self):
        # The account GitHub links the commit to, and an address nobody's
        # account holds, are both outside.
        for c in (Credit(commit=HEAD, name="Rahul", email="r@example.com", login="rahul05ranjan"),
                  Credit(commit=HEAD, name="Someone", email="someone@example.com")):
            v = self.merge(pr(credits=[self.bot_commit(), c]))
            self.assertFalse(v.allowed, c)

    def test_a_bot_address_names_only_the_six_bots(self):
        c = Credit(commit=HEAD, name="x", email="rahul@bots.thornswood.invalid")
        self.assertFalse(self.merge(pr(credits=[c])).allowed)

    def test_patrick_djinn_the_robots_and_our_workflows_are_trusted(self):
        for c in (Credit(commit=HEAD, name="P", email="187923600+EvilPatrick06@users.noreply.github.com", co_author=True),
                  Credit(commit=HEAD, name="D", email="d@example.com", login="wicCANdjinn"),
                  Credit(commit=HEAD, name="gha", email="41898282+github-actions[bot]@users.noreply.github.com"),
                  Credit(commit=HEAD, name="dep", email="x@example.com", login="dependabot[bot]")):
            v = self.merge(pr(credits=[self.bot_commit(), c]))
            self.assertTrue(v.allowed, f"{c}: {v.reason}")

    def test_the_pin_robots_pr_still_goes_on_auto_merge(self):
        c = Credit(commit=HEAD, name="github-actions[bot]",
                   email="41898282+github-actions[bot]@users.noreply.github.com", login="github-actions[bot]")
        p = pr(head_ref="engine-pin/next", author_bot=None, author_login="thornswood-pin-robot[bot]", credits=[c])
        v = self.merge(p)
        self.assertTrue(v.allowed, v.reason)

    def test_a_person_patrick_names_merges(self):
        data = json.loads(json.dumps(self.p.data))
        data["merge"]["auto_merge_people"].append("rahul05ranjan")
        r = rules(Policy(data))
        p = pr(credits=[self.bot_commit(), self.RAHUL], labels=["outside work"])
        v = r.merge("bramble", p, HEAD, "squash", [], branch_checks=APP_RULES, verb_paths=[])
        self.assertTrue(v.allowed, v.reason)

    def test_the_label_without_a_credit_is_refused(self):
        v = self.merge(pr(credits=[self.bot_commit()], labels=["outside work"]))
        self.assertFalse(v.allowed)
        self.assertIn("Co-authored-by", v.reason)

    def test_an_outside_pr_is_never_merged_and_bramble_only_comments_on_it(self):
        fork = pr(number=5517, head_ref="patch-1", author_bot=None, author_login="rahul05ranjan")
        self.assertFalse(self.merge(fork).allowed)
        self.assertTrue(self.r.outside_pr(fork))
        self.assertTrue(self.r.comment_pr("bramble", fork).allowed)
        self.assertFalse(self.r.comment_pr("sprocket", fork).allowed)
        self.assertFalse(self.r.edit_pr("bramble", fork).allowed)

    def test_bramble_comments_on_a_robots_pr_but_never_edits_it(self):
        # Ops #281: the red-check note on Dependabot's and the pin robot's
        # pull requests was refused as an edit.
        for login, ref in (("dependabot[bot]", "dependabot/nuget/launcher/x-1.2"),
                           ("thornswood-pin-robot[bot]", "engine-pin/next")):
            p = pr(number=5715, head_ref=ref, author_bot=None, author_login=login)
            v = self.r.comment_pr("bramble", p)
            self.assertTrue(v.allowed, f"{login}: {v.reason}")
            self.assertFalse(self.r.edit_pr("bramble", p).allowed, login)
            self.assertFalse(self.r.comment_pr("wisp", p).allowed, login)
            self.assertFalse(self.r.outside_pr(p), login)

    def test_team_and_hands_off_prs_are_not_outside(self):
        for p in (pr(head_ref="claude/1-x", author_bot=None, author_login="EvilPatrick06"),
                  pr(head_ref="x/1-x", author_bot=None, author_login="Jhinswife"),
                  pr(head_ref="codex/2618-x", author_bot=None, author_login="EvilPatrick06")):
            self.assertFalse(self.r.outside_pr(p), p.author_login)
            self.assertFalse(self.r.comment_pr("bramble", p).allowed, p.author_login)


class OpsMerges(unittest.TestCase):
    """Ops is private on GitHub Free, which has no auto-merge: Bramble merges a
    pull request there itself, only when its check passed on the exact head."""

    def setUp(self):
        self.p = policy()
        self.r = rules(self.p, store(self.p))

    def merge(self, p=None, checks=None):
        return self.r.merge("bramble", p or pr(repo=OPS), HEAD, "squash",
                            green(name="check") if checks is None else checks)

    def test_bramble_merges_green_exact_head(self):
        v = self.merge()
        self.assertTrue(v.allowed, v.reason)
        self.assertIn("green on", v.reason)

    def test_a_threads_ops_pr_merges_too(self):
        self.assertTrue(self.merge(p=pr(repo=OPS, head_ref="claude/x", author_bot=None,
                                        author_login="EvilPatrick06")).allowed)

    def test_a_change_to_what_the_box_runs_needs_patricks_yes(self):
        # Ops's workflows run on the box's runners, and status-page runs
        # ops/write-status.js from main there (his A on Ops #353, 15 Nov 2026:
        # Ops #358, a thread's new workflow, waited on a card opened by hand).
        for f in (".github/workflows/box-run.yml", "ops/write-status.js"):
            for p in (pr(repo=OPS, files=[f]),
                      pr(repo=OPS, head_ref="claude/x", author_bot=None, author_login="EvilPatrick06", files=[f])):
                v = self.merge(p=p)
                self.assertFalse(v.allowed, f + " " + p.head_ref)
                self.assertIn(f"merge:{OPS}@{HEAD}#42", v.reason)
        own = pr(repo=OPS, head_ref="patrick-tunnel", author_bot=None, author_login="EvilPatrick06",
                 files=[".github/workflows/tunnel.yml"])
        v = self.merge(p=own)
        self.assertTrue(v.allowed, v.reason)
        self.assertTrue(self.merge(p=pr(repo=OPS, files=["ops/status.md", "issues/1.md", "tests/x.js"])).allowed)

    def test_skipped_is_not_success(self):
        v = self.merge(checks=green(name="check", conclusion="skipped"))
        self.assertFalse(v.allowed)
        self.assertIn("skipped", v.reason)

    def test_red_is_never_merged(self):
        self.assertFalse(self.merge(checks=green(name="check", conclusion="failure")).allowed)

    def test_still_running_is_not_green(self):
        self.assertFalse(self.merge(checks=green(name="check", status="in_progress", conclusion=None)).allowed)

    def test_green_on_an_old_head_is_not_green(self):
        self.assertFalse(self.merge(checks=green(name="check", sha=OTHER)).allowed)

    def test_the_latest_run_counts(self):
        checks = green(name="check") + green(name="check", conclusion="failure")
        self.assertFalse(self.merge(checks=checks).allowed)

    def test_no_check_at_all_is_not_green(self):
        self.assertFalse(self.merge(checks=[]).allowed)


class Claims(unittest.TestCase):
    def setUp(self):
        self.p = policy()
        self.s = store(self.p)
        self.r = rules(self.p, self.s)

    def test_worker_claims_with_its_own_label(self):
        self.assertTrue(self.r.add_label("wisp", issue(), "claimed: Wisp").allowed)

    def test_worker_cannot_put_on_another_bots_label(self):
        self.assertFalse(self.r.add_label("wisp", issue(), "claimed: Rift").allowed)

    def test_bramble_claims_for_any_bot(self):
        self.assertTrue(self.r.add_label("bramble", issue(), "claimed: Rift").allowed)

    def test_only_the_six_labels(self):
        self.assertFalse(self.r.add_label("bramble", issue(), "claimed: Ops").allowed)
        self.assertFalse(self.r.add_label("bramble", issue(), "claimed: Guide").allowed)

    def test_old_labels_never_on_a_new_claim(self):
        for label in ("claimed: Claude", "claimed: ChatGPT", "claimed: Codex"):
            self.assertFalse(self.r.add_label("bramble", issue(), label).allowed, label)

    def test_no_bot_puts_on_a_label_that_says_a_person_asked(self):
        # TWHermesAgents #290: Suggestion, Tester report and the Findings labels
        # mark what a person put on the board, never a Bot's finding.
        for label in ("Suggestion", "SUGGESTION", "Tester report", "Main Findings", "Dev Findings"):
            self.assertFalse(self.r.add_label("bramble", issue(), label).allowed, label)
            self.assertFalse(self.r.open_issue("sprocket", APP, "A finding", "Done when x.", label).allowed, label)
        self.assertTrue(self.r.add_label("bramble", issue(), "enhancement").allowed)
        self.assertTrue(self.r.open_issue("sprocket", APP, "A finding", "Done when x.", "bug").allowed)
        # Taking one off is not putting one on.
        self.assertTrue(self.r.remove_label("bramble", issue(), "Suggestion").allowed)

    def test_grok_lane_labels_are_hands_off(self):
        self.assertFalse(self.r.add_label("bramble", issue(), "claimed: Anvil").allowed)

    def test_claim_race_stops_both(self):
        v = self.r.add_label("bramble", issue(labels=["claimed: Wisp"]), "claimed: Rift")
        self.assertFalse(v.allowed)
        self.assertIn("reconcile", v.reason)

    def test_a_lane_claim_is_never_won_by_claiming_over_it(self):
        self.assertFalse(self.r.add_label("bramble", issue(labels=["claimed: Waystone"]), "claimed: Rift").allowed)

    def test_hands_off_people(self):
        self.assertFalse(self.r.add_label("bramble", issue(author_login="WiccanDjinn"), "claimed: Wisp").allowed)
        self.assertFalse(self.r.add_label("bramble", issue(assignees=["Jhinswife"]), "claimed: Wisp").allowed)

    def test_a_worker_drops_only_its_own_claim(self):
        self.assertTrue(self.r.remove_label("wisp", issue(labels=["claimed: Wisp"]), "claimed: Wisp").allowed)
        self.assertFalse(self.r.remove_label("rift", issue(labels=["claimed: Wisp"]), "claimed: Wisp").allowed)

    def test_cutover_swap_needs_patricks_yes(self):
        old = issue(labels=["claimed: Claude"])
        self.assertFalse(self.r.remove_label("bramble", old, "claimed: Claude").allowed)
        self.assertFalse(self.r.remove_label("bramble", old, "claimed: Codex", cutover_commit=HEAD).allowed)
        decide(self.s, id="cut", kind="cutover", commit=HEAD, pr_number=None)
        self.assertTrue(self.r.remove_label("bramble", old, "claimed: Claude", decision_id="cut", cutover_commit=HEAD).allowed)
        self.assertTrue(self.r.remove_label("bramble", old, "claimed: Anvil", decision_id="cut", cutover_commit=HEAD).allowed)
        self.assertFalse(self.r.remove_label("wisp", old, "claimed: Claude", decision_id="cut", cutover_commit=HEAD).allowed)


class Runs(unittest.TestCase):
    def setUp(self):
        self.p = policy()
        # The main gate itself, as it is when Patrick wants his word for each
        # main release; MainWithoutAYes below tests the shipped setting.
        self.p.data["runs"]["main_without_patrick"] = False
        self.s = store(self.p)
        self.r = rules(self.p, self.s)
        self.lists = verb_lists()

    def run_(self, bot="bramble", workflow="box-run.yml", ref="main", line="Get-Logs -Dev -Lines 2000",
             commit=HEAD, **kw):
        return self.r.start_run(bot, APP, workflow, ref, {"line": line}, self.lists, commit=commit, **kw)

    def test_bramble_starts_a_dev_gate_run(self):
        self.assertTrue(self.run_(line='Deploy-DevGamemode -LoadOrder -ShipFollows -Why "a gamemode update"').allowed)

    def test_07_workers_start_no_runs(self):
        for bot in ("rift", "sprocket", "echo", "magpie", "wisp"):
            for wf in ("box-run.yml", "nexus-run.yml", "release.yml"):
                self.assertFalse(self.run_(bot=bot, workflow=wf).allowed, (bot, wf))

    def test_08_workflow_not_on_the_list(self):
        self.assertFalse(self.run_(workflow="harnesses.yml").allowed)
        self.assertFalse(self.run_(workflow="github-admin.yml").allowed)

    def test_08_ref_other_than_main(self):
        self.assertFalse(self.run_(ref="bramble/1-x").allowed)
        self.assertFalse(self.run_(ref="refs/tags/v1").allowed)

    def test_08_verb_not_in_the_list(self):
        v = self.run_(line="Publish-Server -Channel dev")
        self.assertFalse(v.allowed)
        self.assertIn("no verb Publish-Server", v.reason)

    def test_08_parameter_the_verb_does_not_take(self):
        self.assertFalse(self.run_(line="Get-Logs -Everything").allowed)

    def test_08_value_that_breaks_the_pattern(self):
        self.assertFalse(self.run_(line="Get-Logs -Lines lots").allowed)

    def test_08_why_that_breaks_the_text_rule(self):
        self.assertFalse(self.run_(line='Deploy-DevGamemode -Why "$(whoami)"').allowed)
        self.assertFalse(self.run_(line='Deploy-DevGamemode -Why "a; b | c"').allowed)

    def test_08_extra_inputs_refused(self):
        v = self.r.start_run("bramble", APP, "box-run.yml", "main", {"line": "Get-Logs", "ref": "x"},
                             self.lists, commit=HEAD)
        self.assertFalse(v.allowed)

    def test_nexus_key_verb_is_never_run(self):
        v = self.run_(workflow="nexus-run.yml", line="Set-NexusKey")
        self.assertFalse(v.allowed)
        self.assertIn("secret", v.reason)

    def test_publishing_a_revision_needs_patrick(self):
        line = "New-NexusRevision -Mod 1 -FileId 2 -Publish 5"
        self.assertFalse(self.run_(workflow="nexus-run.yml", line=line).allowed)
        decide(self.s, id="pub", kind="publish", commit=HEAD, pr_number=None)
        self.assertTrue(self.run_(workflow="nexus-run.yml", line=line, decision_id="pub").allowed)

    def test_a_revision_without_publish_runs_on_dev(self):
        self.assertTrue(self.run_(workflow="nexus-run.yml", line="New-NexusRevision -Mod 1 -FileId 2").allowed)

    def test_09_main_with_no_record(self):
        v = self.run_(workflow="release.yml", line="", channel="main")
        self.assertFalse(v.allowed)

    def test_09_main_with_a_record_for_another_commit(self):
        decide(self.s, id="m", kind="main", commit=OTHER, pr_number=None)
        self.assertFalse(self.run_(workflow="release.yml", channel="main", decision_id="m").allowed)

    def test_09_main_with_a_stale_record(self):
        decide(self.s, id="m", kind="main", commit=HEAD, pr_number=None, hours=1, at=past(2))
        v = self.run_(workflow="release.yml", channel="main", decision_id="m")
        self.assertFalse(v.allowed)
        self.assertIn("expired", v.reason)

    def test_09_main_record_is_used_once(self):
        decide(self.s, id="m", kind="main", commit=HEAD, pr_number=None)
        self.assertTrue(self.run_(workflow="release.yml", channel="main", decision_id="m").allowed)
        self.s.use("m")
        v = self.run_(workflow="release.yml", channel="main", decision_id="m")
        self.assertFalse(v.allowed)
        self.assertIn("used once", v.reason)

    def test_09_valid_main_still_waits_in_github(self):
        decide(self.s, id="m", kind="main", commit=HEAD, pr_number=None)
        v = self.run_(workflow="release.yml", channel="main", decision_id="m")
        self.assertIn("still waits for Patrick", v.reason)

    def test_a_publish_yes_does_not_approve_main(self):
        decide(self.s, id="b", kind="publish", commit=HEAD, pr_number=None)
        self.assertFalse(self.run_(workflow="release.yml", channel="main", decision_id="b").allowed)

    def test_run_needs_the_full_commit(self):
        self.assertFalse(self.run_(commit="main").allowed)



class TunnelRun(unittest.TestCase):
    """tunnel.yml (Ops, Thornswood #5334) takes no gate line: its mode, wait
    and recipient are each held to the pattern policy.yaml names."""

    def setUp(self):
        self.p = policy()
        self.s = store(self.p)
        self.r = rules(self.p, self.s)
        self.lists = verb_lists()

    def run_(self, inputs, bot="bramble"):
        return self.r.start_run(bot, APP, "tunnel.yml", "main", inputs, self.lists, commit=HEAD)

    def test_it_lives_in_ops(self):
        self.assertEqual(self.p.data["runs"]["workflows"]["tunnel.yml"]["repo"], "ThornswoodRP/Thornswood-Ops")

    def test_each_mode_runs(self):
        for mode in ("install", "switch", "back"):
            v = self.run_({"mode": mode})
            self.assertTrue(v.allowed, (mode, v.reason))
        self.assertTrue(self.run_({"mode": "switch", "wait": "120"}).allowed)
        self.assertTrue(self.run_({"mode": "install", "wait": "", "recipient": ""}).allowed)

    def test_a_mode_it_does_not_have_is_refused(self):
        for mode in ("delete", "switch -Back", "install;whoami", "Install", ""):
            self.assertFalse(self.run_({"mode": mode}).allowed, mode)

    def test_the_mode_is_needed(self):
        v = self.run_({"wait": "120"})
        self.assertFalse(v.allowed)
        self.assertIn("needs mode", v.reason)

    def test_wait_is_up_to_three_digits(self):
        for wait in ("1000", "2m", "-1", "12 -Back"):
            self.assertFalse(self.run_({"mode": "switch", "wait": wait}).allowed, wait)

    def test_no_line_and_no_seal_key_come_in(self):
        for extra in ({"line": "Install-Tunnel -Switch"}, {"seal_key": "<RSAKeyValue/>"}, {"sealed": "abc"}):
            v = self.run_({"mode": "install", **extra})
            self.assertFalse(v.allowed, extra)
            self.assertIn("takes only", v.reason)

    def test_a_recipient_is_a_key_and_nothing_else(self):
        self.assertTrue(self.run_({"mode": "install", "recipient": "<RSAKeyValue><Modulus>ab+/=</Modulus></RSAKeyValue>"}).allowed)
        self.assertFalse(self.run_({"mode": "install", "recipient": "a b"}).allowed)
        self.assertFalse(self.run_({"mode": "install", "recipient": "x\"; rm"}).allowed)

    def test_only_bramble_starts_it(self):
        for bot in ("rift", "sprocket", "echo", "magpie", "wisp"):
            self.assertFalse(self.run_({"mode": "install"}, bot=bot).allowed, bot)

    def test_a_pattern_that_does_not_compile_stops_the_policy(self):
        from thornswood_guard.policy import Policy, PolicyError
        import copy
        data = copy.deepcopy(self.p.data)
        data["runs"]["workflows"]["tunnel.yml"]["inputs"]["mode"] = "install|("
        with self.assertRaises(PolicyError):
            Policy(data)
        data = copy.deepcopy(self.p.data)
        data["runs"]["workflows"]["tunnel.yml"]["required"] = ["line"]
        with self.assertRaises(PolicyError):
            Policy(data)


class MainWithoutAYes(unittest.TestCase):
    """Patrick, 31 Oct and 1 Nov: main releases go out without his yes for
    each one, for now. What still needs him stays as it was."""

    def setUp(self):
        self.p = policy()
        self.s = store(self.p)
        self.r = rules(self.p, self.s)
        self.lists = verb_lists()

    def run_(self, bot="bramble", workflow="release.yml", line="", channel="main", **kw):
        return self.r.start_run(bot, APP, workflow, "main", {"line": line}, self.lists, commit=HEAD,
                                channel=channel, **kw)

    def test_the_shipped_policy_allows_main_without_a_record(self):
        self.assertIs(self.p.data["runs"]["main_without_patrick"], True)
        v = self.run_()
        self.assertTrue(v.allowed, v.reason)
        self.assertIn("without a yes for each", v.reason)

    def test_only_bramble_and_only_the_listed_runs_still(self):
        self.assertFalse(self.run_(bot="sprocket").allowed)
        self.assertFalse(self.run_(workflow="harnesses.yml").allowed)
        self.assertFalse(self.r.start_run("bramble", APP, "release.yml", "main", {"line": ""}, self.lists,
                                          commit="main", channel="main").allowed)

    def test_publishing_a_revision_still_needs_patrick(self):
        line = "New-NexusRevision -Mod 1 -FileId 2 -Publish 5"
        v = self.run_(workflow="nexus-run.yml", line=line)
        self.assertFalse(v.allowed)
        self.assertIn("needs Patrick's word", v.reason)

    def test_a_secret_verb_is_still_never_run(self):
        self.assertFalse(self.run_(workflow="nexus-run.yml", line="Set-NexusKey").allowed)

    def test_a_card_a_run_is_started_on_binds_it_to_its_commit(self):
        # Ops #279: a Setup-Discord yes for e84f3bf, which said the run does
        # not start if main moved, started one on bc18732 on 10 Nov 2026.
        # The run needs no card, but one it is started on must cover it.
        line = "Get-Logs -Dev -Lines 2000"
        decide(self.s, id="old", kind="main", commit=OTHER, pr_number=None)
        v = self.run_(workflow="box-run.yml", line=line, channel="dev", decision_id="old")
        self.assertFalse(v.allowed)
        self.assertIn("does not cover this run", v.reason)
        decide(self.s, id="now", kind="main", commit=HEAD, pr_number=None)
        self.assertTrue(self.run_(workflow="box-run.yml", line=line, channel="dev", decision_id="now").allowed)
        self.assertTrue(self.run_(workflow="box-run.yml", line=line, channel="dev").allowed, "no card is still fine")


class Settings(unittest.TestCase):
    def setUp(self):
        self.r = rules()

    def test_10_nobody_approves_a_deployment_or_touches_settings(self):
        calls = [
            ("POST", "/repos/ThornswoodRP/Thornswood/actions/runs/123/pending_deployments"),
            ("PUT", "/repos/ThornswoodRP/Thornswood/rulesets/1"),
            ("PUT", "/repos/ThornswoodRP/Thornswood/environments/desk"),
            ("PUT", "/repos/ThornswoodRP/Thornswood/actions/secrets/DESK_KEY_B64"),
            ("PUT", "/repos/ThornswoodRP/Thornswood/collaborators/someone"),
            ("POST", "/repos/ThornswoodRP/Thornswood/hooks"),
            ("PATCH", "/repos/ThornswoodRP/Thornswood"),
            ("PUT", "/repos/ThornswoodRP/Thornswood/branches/main/protection"),
            ("POST", "/repos/ThornswoodRP/Thornswood/keys"),
        ]
        for bot in ("bramble", "magpie"):
            for method, path in calls:
                self.assertFalse(self.r.admin_call(bot, method, path).allowed, (bot, method, path))

    def test_unknown_writes_are_refused(self):
        self.assertFalse(self.r.admin_call("bramble", "POST", "/repos/x/y/something-new").allowed)

    def test_reads_are_fine(self):
        self.assertTrue(self.r.admin_call("rift", "GET", "/repos/x/y/pulls").allowed)


if __name__ == "__main__":
    unittest.main()


class LiveRuns(unittest.TestCase):
    """A live verb (verbs.json "build": true) changes what people play on, so
    Bramble starts it only on Patrick's tap on a Main card in the Hermes app
    that names main's commit and the exact line, used once, whatever
    main_without_patrick says (his answer on q-289-where-the-click-lives,
    15 Nov 2026; Ops #289)."""

    LINE = f'Deploy-Server -GamemodeOnly -Build {HEAD} -Why "the creation fix"'

    def setUp(self):
        self.p = policy()
        self.s = store(self.p)
        self.r = rules(self.p, self.s)
        self.lists = verb_lists()

    def run_(self, line=None, **kw):
        return self.r.start_run("bramble", APP, "box-run.yml", "main", {"line": line or self.LINE}, self.lists,
                                commit=HEAD, **kw)

    def test_the_shipped_policy_still_holds_a_live_line_without_a_card(self):
        self.assertIs(self.p.data["runs"]["main_without_patrick"], True)
        v = self.run_()
        self.assertFalse(v.allowed)
        self.assertIn("needs Patrick's word", v.reason)

    def test_a_live_card_for_this_line_starts_it(self):
        from thornswood_guard.gate_line import line_digest
        decide(self.s, id="live1", kind="live", pr_number=None, line=line_digest(self.LINE))
        v = self.run_(decision_id="live1")
        self.assertTrue(v.allowed, v.reason)
        self.assertIn("live line", v.reason)

    def test_a_card_for_another_line_or_kind_does_not(self):
        from thornswood_guard.gate_line import line_digest
        other = f"Deploy-Server -Build {HEAD}"
        decide(self.s, id="live2", kind="live", pr_number=None, line=line_digest(other))
        v = self.run_(decision_id="live2")
        self.assertFalse(v.allowed)
        self.assertIn("another live line", v.reason)
        decide(self.s, id="main1", kind="main", pr_number=None)
        self.assertFalse(self.run_(decision_id="main1").allowed, "a main yes is no live yes")

    def test_a_used_card_starts_nothing_again(self):
        from thornswood_guard.gate_line import line_digest
        decide(self.s, id="live3", kind="live", pr_number=None, line=line_digest(self.LINE))
        self.s.use("live3")
        v = self.run_(decision_id="live3")
        self.assertFalse(v.allowed)
        self.assertIn("already used", v.reason)

    def test_the_line_names_main_as_it_is_now(self):
        line = f"Deploy-Server -GamemodeOnly -Build {OTHER}"
        from thornswood_guard.gate_line import line_digest
        decide(self.s, id="live4", kind="live", commit=OTHER, pr_number=None, line=line_digest(line))
        v = self.run_(line=line, decision_id="live4")
        self.assertFalse(v.allowed)
        self.assertIn("main is at", v.reason)

    def test_a_live_line_without_build_is_refused_as_the_gate_refuses_it(self):
        v = self.run_(line="Deploy-Server -GamemodeOnly")
        self.assertFalse(v.allowed)
        self.assertIn("-Build", v.reason)
        self.assertFalse(self.run_(line=f"Deploy-Server -Build {HEAD[:12]}").allowed)
        self.assertFalse(self.run_(line=f"Deploy-Server -Build {HEAD} -Build {HEAD}").allowed)

    def test_build_is_no_word_for_a_verb_that_is_not_live(self):
        v = self.run_(line=f"Get-Logs -Dev -Build {HEAD}")
        self.assertFalse(v.allowed)
        self.assertIn("does not take -Build", v.reason)

    def test_a_name_may_end_in_digits_as_the_gate_reads_it(self):
        from thornswood_guard.gate_line import parse_request
        verb, params = parse_request(f'Ship-Main -Build {HEAD} -Detail2 "second line"', self.lists[BOX])
        self.assertEqual((verb, params["Detail2"], params["Build"]), ("Ship-Main", "second line", HEAD))

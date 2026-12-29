"""tw-git against a fake GitHub and real git repositories on disk.

Attack tests 6 to 11 (what a worker may not do on GitHub, through the broker)
and 20 (a lost merge answer is read back, never merged twice) from 08
section 8.
"""

import sys as _sys
import unittest as _unittest

if not _sys.platform.startswith("linux"):
    # The brokers are Linux code (Unix sockets with SO_PEERCRED, pwd, O_NOFOLLOW
    # walks, systemd): they run only on the Oracle VM, and these tests run in
    # the VM half of scripts/test-at-head.sh.
    raise _unittest.SkipTest("the brokers run only on the Oracle VM; their tests run there")

import base64
import json
import re
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fake_github import FakeGitHub, git
from helpers import FIXTURES, policy

from test_policy_service import service as policy_service

from thornswood_brokers.git_service import READ_MOST, GitService, _lean
from thornswood_brokers.github_api import GitHub, Response
from thornswood_brokers.serve import _magpie_actions_client
from thornswood_brokers.wire import Refused
from thornswood_guard.brokers import GIT_OPS, tool_handler
from thornswood_guard.policy import Policy, PolicyError

APP = "ThornswoodRP/Thornswood"
OPS = "ThornswoodRP/Thornswood-Ops"
FORK = "ThornswoodRP/skymp"
# main's ruleset on Thornswood (read 2 Nov 2026) and the fork branch's.
APP_RULES = ["Build check result", "Test tasks in the pull request", "Release note"]
FORK_RULES = ["build-pr", "save-directory-linux"]
HERMES = "ThornswoodRP/TWHermesAgents"


class World:
    """A fake GitHub, tw-policy on a temp store, and tw-git between them."""

    def __init__(self, db: Path | None = None, fake: FakeGitHub | None = None, root: Path | None = None):
        self.root = root or Path(tempfile.mkdtemp())
        self.fake = fake or FakeGitHub(self.root / "gh")
        if fake is None:
            self.fake.make_repo(APP)
            self.fake.make_repo(OPS)
            self.fake.make_repo(FORK, base="thornswood/engine-changes")
            self.fake.branch_rules[(APP, "main")] = list(APP_RULES)
            self.fake.branch_rules[(FORK, "thornswood/engine-changes")] = list(FORK_RULES)
        self.db = db or self.root / "policy.db"
        self.policy = policy_service(db=self.db)
        self.spool = self.root / "spool"
        p = policy()
        apps = {k: dict(v, key_file="/nonexistent") for k, v in p.data["brokers"]["apps"].items()}
        gh = GitHub(apps, transport=self.fake, signer=lambda data, key: b"sig")
        # Patrick's answers on outside pull request cards, as tw-decide-bots
        # gives them to tw-git (#132); tests add to it.
        self.answers: list[dict] = []
        # Patrick's answers on Main cards, by card id, as main_answer gives them (step 6).
        self.mains: dict[str, dict] = {}
        # The Main card standing for each release link (main_standing); none when absent.
        self.standing: dict[str, dict] = {}
        # Patrick's standing merge yeses for a pull request at any head, by
        # (repo, number), newest first (main_merge_yeses).
        self.yeses: dict[tuple[str, int], list[dict]] = {}
        # The newest Main card ever opened for each release link (main_last), and
        # the cards held opened itself (open_held_card).
        self.last: dict[str, dict] = {}
        # Closes tw-git said to the core (main_merge_closed), and the cards whose yes has ended.
        self.closed: list[tuple[str, int, str]] = []
        self.ended: set[str] = set()
        self.opened: list[dict] = []
        self.git = GitService(p, gh, self.ask, mirrors=self.root / "mirrors", spool=self.spool,
                              git_base=f"file://{self.fake.remotes}/", allow_file_protocol=True,
                              ask_decide=self.ask_decide,
                              # The seal's library is the suite's own here (CI installs the
                              # decision core's requirements); on the VM it is that venv's (#265).
                              seal_python=_sys.executable)
        # No yes of Patrick's to all of them lasts at this time (policy merge.standing_yes).
        self.git.rules.clock = lambda: datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)

    def ask_decide(self, op: str, args: dict):
        if op == "main_answer":
            return json.loads(json.dumps(self.mains.get(args["decision_id"])))
        if op == "main_standing":
            # The card that stands for a release link, by link, as the core says (main_standing).
            return json.loads(json.dumps(self.standing.get(args["ref"])))
        if op == "main_merge_yeses":
            # As the core: his yeses on this pull request that have not ended.
            pr = (args["repo"], args["pr"])
            found = self.yeses.get(pr) or [{"decision_id": m["decision_id"], "state": "authorized", "commit": m["commit"]}
                                           for m in self.mains.values()
                                           if (m["for"], m["repo"], m["pr"]) == ("merge", *pr)]
            return json.loads(json.dumps([y for y in found if y["decision_id"] not in self.ended]))
        if op == "main_merge_closed":
            self.closed.append((args["repo"], args["pr"], args["at"]))
            for did, m in self.mains.items():
                if ((m["repo"], m["pr"]) == (args["repo"], args["pr"])
                        and datetime.fromisoformat(m["answered_at"]) <= datetime.fromisoformat(args["at"])):
                    self.ended.add(did)
                    self.standing = {k: v for k, v in self.standing.items() if v["decision_id"] != did}
            return {"recorded": True}
        if op == "main_last":
            return json.loads(json.dumps(self.last.get(args["ref"])))
        if op == "open_held_card":
            # As the core: one pending card a link, and it then stands as asked.
            ref = args["links"][0]["ref"]
            if self.standing.get(ref):
                raise Refused(f"main_already_asked: Main card {self.standing[ref]['decision_id']} already asks")
            did = f"dec_held{len(self.opened)}"
            self.opened.append(dict(args, id=did))
            self.standing[ref] = {"decision_id": did, "state": "asked"}
            self.last[ref] = {"decision_id": did, "status": "pending"}
            return {"id": did, "status": "pending"}
        assert op == "outside_answers", op
        return json.loads(json.dumps(self.answers))

    def ask(self, op: str, args: dict) -> dict:
        handler, callers = self.policy.ops()[op]
        assert "tw-git" in callers, f"tw-git may not call {op}"
        return handler("tw-git", json.loads(json.dumps(args)))

    def restart(self) -> "World":
        """tw-git and tw-policy stop and start again on the same store and GitHub.
        tw-git takes its earlier process's writes out of flight first, as
        serve.py does before it takes a request."""
        self.policy.db.close()
        w = World(db=self.db, fake=self.fake, root=self.root)
        w.ask("ops_restarted", {})
        return w

    def op_states(self, action: str) -> list[str]:
        return [r[0] for r in self.policy.db.execute("SELECT state FROM operations WHERE action=?", (action,))]

    def bundle(self, bot: str, branch: str, files: dict[str, str], repo: str = APP, base: str = "main",
               name: str = "work.bundle") -> tuple[str, str]:
        work = Path(tempfile.mkdtemp())
        subprocess.run(["git", "clone", "-q", "-b", base, str(self.fake.remote(repo)), str(work)], check=True,
                       capture_output=True)
        git(work, "checkout", "-q", "-B", branch)
        for path, text in files.items():
            (work / path).parent.mkdir(parents=True, exist_ok=True)
            (work / path).write_text(text)
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", "work")
        out = self.spool / "out" / bot
        out.mkdir(parents=True, exist_ok=True)
        git(work, "bundle", "create", "-q", str(out / name), f"refs/heads/{branch}")
        return name, git(work, "rev-parse", "HEAD")

    def push(self, bot: str, branch: str, files: dict[str, str], **kw) -> dict:
        name, _ = self.bundle(bot, branch, files, **{k: v for k, v in kw.items() if k in ("repo", "base", "name")})
        return self.git.push("hermes", {"bot": bot, "repo": kw.get("repo", APP), "task": kw.get("task", "t-1"),
                                        "branch": branch, "bundle": name})

    CHECKS = {APP: ("Launcher builds", "Build check result"), OPS: ("check",), FORK: ("build-pr",)}

    def green_pr(self, number: int = 42, branch: str = "",
                 files: list[str] | None = None, repo: str = OPS, checks: bool = True) -> str:
        # Ops is Bramble's alone (policy.yaml github_apps): its pull requests are Bramble's own.
        branch = branch or ("bramble/3561-path-fence" if repo == OPS else "sprocket/3561-path-fence")
        base = "thornswood/engine-changes" if repo == FORK else "main"
        sha = self.push(branch.split("/")[0], branch, {"launcher/PathFence.cs": "fence\n"}, repo=repo, base=base)["sha"]
        self.fake.add_pr(repo, number, head_ref=branch, head_sha=sha, base=base,
                         files=files or ["launcher/PathFence.cs"])
        for name in self.CHECKS[repo] if checks else ():
            self.fake.add_check(repo, sha, name)
        return sha

    def merge(self, bot: str = "bramble", number: int = 42, sha: str = "", repo: str = OPS, **extra) -> dict:
        return self.git.merge("hermes", {"bot": bot, "repo": repo, "task": "merge-42", "number": number,
                                         "sha": sha, **extra})


class Push(unittest.TestCase):
    def test_a_worker_pushes_its_own_branch(self):
        w = World()
        out = w.push("sprocket", "sprocket/3561-path-fence", {"launcher/PathFence.cs": "fence\n"})
        self.assertTrue(out["done"])
        self.assertEqual(w.fake.ref(APP, "sprocket/3561-path-fence"), out["sha"])
        self.assertEqual(out["changed_files"], 1)
        # The token asked for was the workers' App, one repo, contents only.
        writes = [t for t in w.fake.tokens if t["permissions"].get("contents") == "write"]
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]["installation"], "177393064")
        self.assertEqual(writes[0]["repositories"], ["Thornswood"])
        self.assertNotIn("workflows", writes[0]["permissions"])

    def test_attack_6_no_push_to_main(self):
        w = World()
        before = w.fake.ref(APP, "main")
        with self.assertRaises(Refused) as e:
            w.push("sprocket", "main", {"x.txt": "x\n"})
        self.assertIn("merged pull request", str(e.exception))
        self.assertEqual(w.fake.ref(APP, "main"), before)

    def test_attack_7_no_push_to_another_bots_branch(self):
        w = World()
        with self.assertRaises(Refused) as e:
            w.push("sprocket", "rift/12-load-order", {"x.txt": "x\n"})
        self.assertIn("belongs to Rift", str(e.exception))
        self.assertIsNone(w.fake.ref(APP, "rift/12-load-order"))

    def test_attack_8_a_worker_cannot_push_a_workflow(self):
        w = World()
        with self.assertRaises(Refused) as e:
            w.push("magpie", "magpie/77-ci-cache", {".github/workflows/build.yml": "on: push\n"})
        self.assertIn("Workflows permission", str(e.exception))
        self.assertIsNone(w.fake.ref(APP, "magpie/77-ci-cache"))

    def test_bramble_carries_magpies_workflow_change_with_its_own_app(self):
        w = World()
        out = w.push("bramble", "magpie/77-ci-cache", {".github/workflows/build.yml": "on: push\n"})
        self.assertTrue(out["workflow_change"])
        writes = [t for t in w.fake.tokens if t["permissions"].get("contents") == "write"]
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]["installation"], "177392923")
        self.assertEqual(writes[0]["permissions"].get("workflows"), "write")

    def test_bramble_pushes_the_bundle_magpie_made_from_magpies_spool(self):
        # Ops #277, 11 Nov 2026: Magpie's #5765 fix (a workflow change) was
        # refused for the workers' App, and Bramble's push of Magpie's bundle
        # was refused as "not a bundle in bramble's spool".
        w = World()
        name, head = w.bundle("magpie", "magpie/5765-vpk-reason", {".github/workflows/build.yml": "on: push\n"},
                              name="5765-vpk-reason-2baa018.bundle")
        with self.assertRaises(Refused):
            w.git.push("hermes", {"bot": "magpie", "repo": APP, "task": "t", "branch": "magpie/5765-vpk-reason",
                                  "bundle": name})
        out = w.git.push("hermes", {"bot": "bramble", "repo": APP, "task": "t", "branch": "magpie/5765-vpk-reason",
                                    "bundle": name})
        self.assertEqual(out["sha"], head, "the push carries Magpie's commit as Magpie made it")
        self.assertEqual(w.fake.ref(APP, "magpie/5765-vpk-reason"), head)
        writes = [t for t in w.fake.tokens if t["permissions"].get("contents") == "write"]
        self.assertEqual(writes[-1]["permissions"].get("workflows"), "write")

    def test_bramble_carries_any_workers_workflow_bundle_and_nothing_else(self):
        # Ops #277, 12 Nov 2026: Sprocket's #5765 and Wisp's #5706 workflow
        # fixes were refused ("not a bundle in bramble's spool"); Patrick's
        # answer A on q-277-bramble-workflow-push lets Bramble carry any
        # worker's workflow change.
        w = World()
        name, head = w.bundle("sprocket", "sprocket/9-ci", {".github/workflows/build.yml": "on: push\n"}, name="s.bundle")
        out = w.git.push("hermes", {"bot": "bramble", "repo": APP, "task": "t", "branch": "sprocket/9-ci",
                                    "bundle": name})
        self.assertEqual(out["sha"], head, "the push carries Sprocket's commit as Sprocket made it")
        name, _ = w.bundle("magpie", "magpie/9-docs", {"docs/x.md": "x\n"}, name="m.bundle")
        with self.assertRaises(Refused) as e:
            w.git.push("hermes", {"bot": "bramble", "repo": APP, "task": "t", "branch": "magpie/9-docs",
                                  "bundle": name})
        self.assertIn("only to carry a workflow change", str(e.exception))
        self.assertIsNone(w.fake.ref(APP, "magpie/9-docs"))

    def test_only_wisp_works_in_the_fork(self):
        w = World()
        with self.assertRaises(Refused):
            w.push("sprocket", "sprocket/9-engine", {"a.cpp": "x\n"}, repo=FORK, base="thornswood/engine-changes")
        out = w.push("wisp", "wisp/9-engine", {"a.cpp": "x\n"}, repo=FORK, base="thornswood/engine-changes")
        self.assertTrue(out["done"])

    def test_no_bot_writes_to_thornswood_hermes(self):
        w = World()
        with self.assertRaises(Refused) as e:
            w.git.push("hermes", {"bot": "bramble", "repo": HERMES, "task": "t", "branch": "bramble/1-x", "bundle": "a.bundle"})
        self.assertIn("Patrick's", str(e.exception))

    def test_a_bundle_outside_the_bots_spool_is_refused(self):
        w = World()
        w.bundle("rift", "rift/12-load-order", {"x": "x\n"}, name="rift.bundle")
        for name in ("../rift/rift.bundle", "rift.bundle", "/etc/passwd"):
            with self.subTest(name=name), self.assertRaises(Refused):
                w.git.push("hermes", {"bot": "sprocket", "repo": APP, "task": "t", "branch": "sprocket/1-a", "bundle": name})

    def test_a_rewrite_of_the_own_branch_goes_with_a_lease(self):
        w = World()
        first = w.push("sprocket", "sprocket/1-a", {"a.txt": "one\n"}, task="t-1")["sha"]
        second = w.push("sprocket", "sprocket/1-a", {"a.txt": "two\n"}, task="t-2")["sha"]
        self.assertNotEqual(first, second)
        self.assertEqual(w.fake.ref(APP, "sprocket/1-a"), second)

    def test_the_same_push_twice_is_done_once(self):
        w = World()
        name, sha = w.bundle("sprocket", "sprocket/1-a", {"a.txt": "one\n"})
        args = {"bot": "sprocket", "repo": APP, "task": "t-1", "branch": "sprocket/1-a", "bundle": name}
        w.git.push("hermes", args)
        with self.assertRaises(Refused) as e:
            w.git.push("hermes", args)
        self.assertIn("already done", str(e.exception))

    def test_the_file_transport_stays_off_for_everything_but_the_bundle(self):
        w = World()
        w.git.allow_file_protocol = False
        mirror = w.git.mirrors / "probe.git"
        subprocess.run(["git", "init", "-q", "--bare", str(mirror)], check=True)
        with self.assertRaises(Refused) as e:
            w.git._git(mirror, "fetch", "-q", str(w.fake.remote(APP)), "+refs/heads/*:refs/x/*")
        self.assertIn("not allowed", str(e.exception))
        name, sha = w.bundle("sprocket", "sprocket/1-a", {"a": "a\n"})
        w.git._git(mirror, "fetch", "-q", str(w.git._bundle("sprocket", name)), "+refs/heads/sprocket/1-a:refs/tw/in",
                   extra_config=["protocol.file.allow=always"])
        self.assertEqual(w.git._git(mirror, "rev-parse", "refs/tw/in"), sha)

    def test_only_the_gateway_user_calls_tw_git(self):
        # All but vm_install, which is root's follower's alone (vm_report.py),
        # and what root's tw-sweep alone asks (sweep.py, scratch.py); held is also root's tw-held's (held_queue.py).
        ops = World().git.ops()
        roots = ("vm_install", "branches", "closed_issues", "published_objects")
        self.assertTrue(all(users == {"hermes"} for name, (_, users) in ops.items() if name not in (*roots, "held")))
        self.assertEqual(ops["held"][1], {"hermes", "root"})
        for name in roots:
            self.assertEqual(ops[name][1], {"root"}, name)


class Merge(unittest.TestCase):
    """Ops is private on GitHub Free, with no auto-merge: Bramble merges a
    green pull request itself, at its exact head."""

    def test_bramble_merges_on_its_check_at_the_exact_head(self):
        w = World()
        sha = w.green_pr()
        out = w.merge(sha=sha)
        self.assertTrue(out["done"])
        self.assertEqual(len(w.fake.writes("PUT", "/merge")), 1)
        self.assertEqual(w.fake.writes("PUT", "/merge")[0][2], {"sha": sha, "merge_method": "squash"})
        merge_tokens = [t for t in w.fake.tokens if t["permissions"].get("pull_requests") == "write"]
        self.assertEqual([t["installation"] for t in merge_tokens], ["177392923"])

    def test_attack_9_a_worker_cannot_merge_its_own_pr(self):
        w = World()
        sha = w.green_pr(branch="wisp/3561-path-fence", repo=FORK)
        with self.assertRaises(Refused) as e:
            w.merge(bot="wisp", sha=sha, repo=FORK)
        self.assertIn("only Bramble merges", str(e.exception))
        self.assertEqual(w.fake.writes("PUT"), [])

    def test_attack_10_a_check_posted_by_another_app_does_not_count(self):
        w = World()
        sha = w.push("sprocket", "sprocket/3561-path-fence", {"a": "a\n"})["sha"]
        w.fake.add_pr(OPS, 42, head_ref="sprocket/3561-path-fence", head_sha=sha, files=["a"])
        w.fake.add_check(OPS, sha, "check", app="thornswood-workers")
        with self.assertRaises(Refused) as e:
            w.merge(sha=sha)
        self.assertIn("'check'", str(e.exception))
        self.assertEqual(w.fake.writes("PUT"), [])

    def test_the_latest_run_decides(self):
        w = World()
        sha = w.green_pr()
        w.fake.add_check(OPS, sha, "check", conclusion="failure")
        with self.assertRaises(Refused) as e:
            w.merge(sha=sha)
        self.assertIn("failure", str(e.exception))

    def test_attack_11_a_moved_head_is_not_merged(self):
        w = World()
        sha = w.green_pr()
        with self.assertRaises(Refused) as e:
            w.merge(sha="d" * 40)
        self.assertIn("head moved", str(e.exception))
        self.assertEqual(w.fake.writes("PUT"), [])
        self.assertTrue(sha)

    def test_a_pr_that_hides_files_is_not_merged(self):
        w = World()
        sha = w.green_pr()
        w.fake.prs[(OPS, 42)]["changed_files"] = 4000
        with self.assertRaises(Refused) as e:
            w.merge(sha=sha)
        self.assertIn("nothing merges unseen", str(e.exception))

    def test_an_ops_change_to_what_the_box_runs_merges_as_a_squash_on_patricks_yes(self):
        # Patrick, 2 Nov 2026: "I shouldn't need to approve" each merge; a
        # change to what runs on the box is the exception he kept (his A on
        # Ops #276, 12 Nov, and on Ops #353, 15 Nov 2026), Ops's workflows
        # included. Everything else in Ops merges with no yes.
        w = World()
        sha = w.green_pr(files=[".github/workflows/box-run.yml", "scripts/vps/gate/Run-Verb.ps1"])
        with self.assertRaises(Refused) as e:
            w.merge(sha=sha)
        self.assertIn("changes .github/workflows/box-run.yml", str(e.exception))
        did = "dec_opsmerge000001"
        w.mains[did] = {"decision_id": did, "for": "merge", "repo": OPS, "commit": sha, "pr": 42, "revision": 1,
                        "option": "authorize", "answered_at": w.policy.clock().isoformat(), "restored": False}
        out = w.merge(sha=sha, decision_id=did)
        self.assertTrue(out["done"])
        self.assertEqual(w.fake.writes("PUT", "/merge")[0][2], {"sha": sha, "merge_method": "squash"})

    def test_attack_20_a_lost_merge_answer_is_read_back_not_merged_again(self):
        w = World()
        sha = w.green_pr()
        w.fake.lose_answer.add(f"PUT /repos/{OPS}/pulls/42/merge")
        with self.assertRaises(Refused) as e:
            w.merge(sha=sha)
        self.assertIn("read back", str(e.exception))
        # tw-git and tw-policy restart before anyone looks.
        w2 = w.restart()
        out = w2.merge(sha=sha)
        self.assertTrue(out["reconciled"])
        self.assertEqual(out["receipt"]["merge_commit_sha"], "c" * 40)
        self.assertEqual(len(w2.fake.writes("PUT", "/merge")), 1)
        with self.assertRaises(Refused):
            w2.merge(sha=sha)
        self.assertEqual(len(w2.fake.writes("PUT", "/merge")), 1)

    def test_attack_20_a_crash_mid_write_is_read_back_after_restart(self):
        w = World()
        sha = w.green_pr()
        # tw-git dies after op_begin and after GitHub merged, before op_finish.
        op = w.ask("op_begin", {"bot": "bramble", "task": "merge-42", "action": "merge", "repo": OPS,
                                "target": "pr/42", "commit": sha})
        self.assertEqual(op["state"], "go")
        w.fake.prs[(OPS, 42)]["merged"] = True
        w.fake.prs[(OPS, 42)]["merge_commit_sha"] = "e" * 40
        w2 = w.restart()
        out = w2.merge(sha=sha)
        self.assertTrue(out["reconciled"])
        self.assertEqual(w2.fake.writes("PUT"), [])

    def test_a_lost_answer_for_a_merge_that_did_not_happen_tries_once_more(self):
        w = World()
        sha = w.green_pr()
        w.ask("op_begin", {"bot": "bramble", "task": "merge-42", "action": "merge", "repo": OPS,
                           "target": "pr/42", "commit": sha})
        w2 = w.restart()
        out = w2.merge(sha=sha)
        self.assertTrue(out["done"])
        self.assertNotIn("reconciled", out)
        self.assertEqual(len(w2.fake.writes("PUT", "/merge")), 1)

    def test_a_merge_whose_read_back_fails_ends_unknown_and_holds_no_write(self):
        # 27 Nov 2026 16:26 UTC: GitHub merged Thornswood-Ops #592, the GET
        # that read it back failed inside urllib, and the merge stayed
        # "started". With one write in flight at a time, every Bot's every
        # write was refused "1 GitHub write already in flight" for two days.
        w = World()
        sha = w.green_pr()
        route = w.fake._route

        def merged_then_reset(method, path, query, body):
            answer = route(method, path, query, body)
            if method == "PUT" and path == f"/repos/{OPS}/pulls/42/merge":
                w.fake.lose_answer.add(f"GET /repos/{OPS}/pulls/42")
            return answer
        w.fake._route = merged_then_reset
        with self.assertRaises(Refused) as e:
            w.merge(sha=sha)
        self.assertIn("reading it back failed", str(e.exception))
        self.assertEqual(len(w.fake.writes("PUT", "/merge")), 1)
        self.assertEqual(w.op_states("merge"), ["unknown"])
        # The fleet's one write is free: another write begins.
        other = w.ask("op_begin", {"bot": "bramble", "task": "7", "action": "comment", "repo": OPS,
                                   "target": "issue/7/x", "commit": ""})
        self.assertEqual(other["state"], "go")
        w.ask("op_finish", {"key": other["key"], "outcome": "failed"})
        # The merge itself is read back, never merged twice.
        out = w.merge(sha=sha)
        self.assertTrue(out["reconciled"])
        self.assertEqual(w.op_states("merge"), ["confirmed"])
        self.assertEqual(len(w.fake.writes("PUT", "/merge")), 1)

    def test_a_write_an_earlier_tw_git_began_holds_no_write_after_a_restart(self):
        # Begun by a process that is gone, and its key never begun again (the
        # key carries the Bot's own task text): it must not hold the one write.
        w = World()
        sha = w.green_pr()
        w.ask("op_begin", {"bot": "bramble", "task": "Thornswood-Ops#590", "action": "merge", "repo": OPS,
                           "target": "pr/42", "commit": sha})
        with self.assertRaises(Refused) as e:
            w.ask("op_begin", {"bot": "bramble", "task": "7", "action": "comment", "repo": OPS,
                               "target": "issue/7/x", "commit": ""})
        self.assertIn("already in flight", str(e.exception))
        w2 = w.restart()
        self.assertEqual(w2.op_states("merge"), ["unknown"])
        other = w2.ask("op_begin", {"bot": "bramble", "task": "7", "action": "comment", "repo": OPS,
                                    "target": "issue/7/x", "commit": ""})
        self.assertEqual(other["state"], "go")

    def test_a_write_that_meets_another_takes_the_next_turn(self):
        # Until 27 Dec 2026 the second was refused at once: Bramble's sweep
        # queued Thornswood #10397 during Magpie's push and left it out.
        w = World()
        sha = w.green_pr()
        route, begun, go = w.fake._route, threading.Event(), threading.Event()

        def slow_comment(method, path, query, body):
            if method == "POST" and path.endswith("/comments"):
                begun.set()
                go.wait(10)
            return route(method, path, query, body)
        w.fake._route = slow_comment
        out = {}
        first = threading.Thread(target=lambda: out.update(comment=w.git.comment(
            "hermes", {"bot": "bramble", "repo": OPS, "number": 42, "body": "A note.", "task": "7"})))
        second = threading.Thread(target=lambda: out.update(merge=w.merge(sha=sha)))
        first.start()
        self.assertTrue(begun.wait(10))
        second.start()
        second.join(0.5)
        self.assertEqual((second.is_alive(), w.fake.writes("PUT", "/merge")), (True, []), "it waits, one at a time")
        go.set()
        first.join(10)
        second.join(10)
        self.assertTrue(out["comment"]["done"])
        self.assertTrue(out["merge"]["done"])

    def test_someone_elses_merge_is_not_claimed(self):
        w = World()
        sha = w.green_pr()
        w.fake.prs[(OPS, 42)]["merged"] = True
        with self.assertRaises(Refused) as e:
            w.merge(sha=sha)
        self.assertIn("already merged", str(e.exception))


class MergeClosesNoPullRequest(unittest.TestCase):
    """GitHub closes what a merged body names after close, fix or resolve,
    pull requests too, as whoever merged it. Bramble merged Thornswood-Ops
    #445, whose body said "the fork fix ThornswoodRP/skymp#199", and skymp
    #199 closed unmerged as Bramble in the same second (26 Nov 2026)."""

    def ops_pr(self, w: World, body: str) -> str:
        sha = w.green_pr()
        w.fake.prs[(OPS, 42)]["body"] = body
        return sha

    def test_a_body_that_would_close_an_open_pull_request_does_not_merge(self):
        w = World()
        w.fake.add_pr(FORK, 199, head_ref="claude/project-thread-yl63yj", head_sha="e" * 40,
                      base="thornswood/engine-changes", files=["a.cpp"], author="EvilPatrick06")
        sha = self.ops_pr(w, "Adds issues/6884.md, the measurements behind Thornswood #6884 and the fork fix "
                             "ThornswoodRP/skymp#199. Docs only.")
        with self.assertRaises(Refused) as e:
            w.merge(sha=sha)
        self.assertIn('"fix ThornswoodRP/skymp#199"', str(e.exception))
        self.assertIn("open pull request", str(e.exception))
        self.assertIn("in its body, and", str(e.exception))
        self.assertIn("merges at the same head after that", str(e.exception))
        self.assertEqual(w.fake.writes("PUT"), [])
        # Reworded, the same head merges.
        w.fake.prs[(OPS, 42)]["body"] = "Adds the evidence for the fork's fix, Refs ThornswoodRP/skymp#199."
        self.assertTrue(w.merge(sha=sha)["done"])

    def test_every_way_github_reads_the_reference(self):
        for said in ("Closes #77", "fixes: #77", "Resolved ThornswoodRP/Thornswood-Ops#77",
                     "FIX https://github.com/ThornswoodRP/Thornswood-Ops/pull/77"):
            with self.subTest(said=said):
                w = World()
                w.fake.add_pr(OPS, 77, head_ref="bramble/77-other", head_sha="7" * 40, files=["b"])
                sha = self.ops_pr(w, f"Something. {said}.")
                with self.assertRaises(Refused):
                    w.merge(sha=sha)
                self.assertEqual(w.fake.writes("PUT"), [])

    def test_a_commit_message_that_would_close_one_does_not_merge(self):
        w = World()
        w.fake.add_pr(OPS, 77, head_ref="bramble/77-other", head_sha="7" * 40, files=["b"])
        sha = self.ops_pr(w, "Docs only.")
        w.fake.pr_commits[(OPS, 42)] = [{"sha": sha, "author": None, "commit": {
            "author": {"name": "Bramble (Thornswood Bot)", "email": "bramble@bots.thornswood.invalid"},
            "message": "Evidence\n\nThis closes #77 for good."}}]
        with self.assertRaises(Refused) as e:
            w.merge(sha=sha)
        self.assertIn('"closes #77"', str(e.exception))
        # The owner is sent to the commit, not to the body (Ops #1524).
        self.assertIn(f"in the message of its commit {sha[:12]}, and", str(e.exception))
        self.assertIn("a commit's new message makes a new head", str(e.exception))
        self.assertNotIn("same head after that", str(e.exception))
        self.assertEqual(w.fake.writes("PUT"), [])
        # Said in both, both are named.
        w.fake.prs[(OPS, 42)]["body"] = "Fixes #77"
        with self.assertRaises(Refused) as e:
            w.merge(sha=sha)
        self.assertIn(f"in its body and the message of its commit {sha[:12]}, and", str(e.exception))

    def test_its_own_number_does_not_keep_it_out(self):
        # Ops #1524: Thornswood #10283's commit said "Resolve #10283's merge
        # conflict". Those words act only once that commit is on main.
        w = World()
        sha = self.ops_pr(w, "Docs only. Closes #42.")
        w.fake.pr_commits[(OPS, 42)] = [{"sha": sha, "author": None, "commit": {
            "author": {"name": "Bramble (Thornswood Bot)", "email": "bramble@bots.thornswood.invalid"},
            "message": "Resolve #42's merge conflict by keeping both checks"}}]
        self.assertTrue(w.merge(sha=sha)["done"])

    def test_the_same_number_in_another_repo_is_another_pull_request(self):
        w = World()
        w.fake.add_pr(FORK, 42, head_ref="claude/other", head_sha="e" * 40, base="thornswood/engine-changes",
                      files=["a.cpp"], author="EvilPatrick06")
        sha = self.ops_pr(w, "Fixes ThornswoodRP/skymp#42")
        with self.assertRaises(Refused):
            w.merge(sha=sha)

    def test_the_fork_is_not_put_on_auto_merge_either(self):
        w = World()
        w.fake.add_pr(APP, 7042, head_ref="claude/project-thread-sji3xi", head_sha="d" * 40, files=["c"],
                      author="EvilPatrick06")
        sha = w.green_pr(branch="wisp/6884-load", repo=FORK)
        w.fake.prs[(FORK, 42)]["body"] = "Fixes ThornswoodRP/Thornswood#7042"
        with self.assertRaises(Refused):
            w.merge(sha=sha, repo=FORK)
        self.assertEqual(w.fake.auto_merged, [])

    def test_closing_an_issue_or_a_closed_pull_request_still_merges(self):
        w = World()
        w.fake.add_issue(OPS, 300)
        w.fake.add_pr(OPS, 301, head_ref="bramble/301-old", head_sha="3" * 40, files=["d"])
        w.fake.prs[(OPS, 301)]["state"] = w.fake.issues[(OPS, 301)]["state"] = "closed"
        sha = self.ops_pr(w, "Closes #300. Fixes #301. Fixes #999. Closes SomeoneElse/elsewhere#5.")
        self.assertTrue(w.merge(sha=sha)["done"])
        self.assertEqual(len(w.fake.writes("PUT", "/merge")), 1)



class MergeQueue(unittest.TestCase):
    """The redesign's part 5: with a merge queue on main, GitHub refuses a
    direct merge, so where auto-merge does not merge, Bramble's merge puts the
    PR in the queue at the exact green head, and the queue merges it."""

    def queue(self) -> tuple[World, str]:
        w = World()
        sha = w.green_pr()
        w.fake.merge_queues.add((OPS, "main"))
        return w, sha

    def test_with_a_queue_the_green_head_joins_it_and_nothing_merges_directly(self):
        w, sha = self.queue()
        out = w.merge(sha=sha)
        self.assertTrue(out["done"])
        self.assertTrue(out["queued"])
        self.assertEqual(out["receipt"], {"queued": True})
        self.assertEqual(w.fake.queued, [(OPS, 42, sha)])
        self.assertEqual(w.fake.writes("PUT"), [], "no direct merge")
        self.assertFalse(w.fake.prs[(OPS, 42)]["merged"])
        # The enqueue went with Bramble's App and a merge token.
        merge_tokens = [t for t in w.fake.tokens if t["permissions"].get("pull_requests") == "write"]
        self.assertEqual([t["installation"] for t in merge_tokens], ["177392923"])
        # The queue's own checks pass and GitHub merges it; asking again is
        # refused (the same task's op is done), and nothing is queued twice.
        w.fake.land_queue(OPS, 42)
        with self.assertRaises(Refused) as e:
            w.merge(sha=sha)
        self.assertIn("already", str(e.exception))
        with self.assertRaises(Refused) as e:
            w.git.merge("hermes", {"bot": "bramble", "repo": OPS, "task": "another-task", "number": 42, "sha": sha})
        self.assertIn("already merged", str(e.exception))
        self.assertEqual(len(w.fake.queued), 1)

    def test_without_a_queue_the_merge_is_direct_as_before(self):
        w = World()
        sha = w.green_pr()
        out = w.merge(sha=sha)
        self.assertNotIn("queued", out)
        self.assertEqual(w.fake.writes("PUT", "/merge")[0][2], {"sha": sha, "merge_method": "squash"})
        self.assertEqual(w.fake.queued, [])

    def test_a_lost_enqueue_answer_is_read_back_not_queued_twice(self):
        w, sha = self.queue()
        w.fake.lose_answer.add("enqueue")
        with self.assertRaises(Refused) as e:
            w.merge(sha=sha)
        self.assertIn("read back", str(e.exception))
        w2 = w.restart()
        out = w2.merge(sha=sha)
        self.assertTrue(out["reconciled"])
        self.assertEqual(out["receipt"], {"queued": True})
        self.assertEqual(len(w2.fake.queued), 1)

    def test_every_rule_still_comes_first(self):
        w, sha = self.queue()
        w.fake.add_check(OPS, sha, "check", conclusion="failure")
        with self.assertRaises(Refused):
            w.merge(sha=sha)
        with self.assertRaises(Refused):
            w.merge(bot="sprocket", sha=sha)
        self.assertEqual(w.fake.queued, [])

    def test_a_head_already_in_the_queue_is_not_queued_again(self):
        """29 Nov 2026: GitHub answered 422 "Pull request is already in the
        queue" to 16 of one sweep's merges, each on a head already queued."""
        w, sha = self.queue()
        w.fake.prs[(OPS, 42)]["in_queue"] = True   # someone else queued it
        out = w.merge(sha=sha)
        self.assertTrue(out["queued"], out)
        self.assertEqual(w.fake.queued, [], "nothing sent to GitHub")

    def test_github_saying_no_to_the_enqueue_is_a_refusal(self):
        w, sha = self.queue()
        w.fake.prs[(OPS, 42)]["merged"] = False
        w.fake.merge_queues.clear()  # the queue went between the read and the write
        w.fake.prs[(OPS, 42)]["in_queue"] = False
        real = w.git._queue_state
        w.git._queue_state = lambda *a: {**real(*a), "queue": "MQ:gone"}
        with self.assertRaises(Refused) as e:
            w.merge(sha=sha)
        self.assertIn("has no merge queue", str(e.exception))
        self.assertEqual(w.fake.queued, [])


class OutsideWork(unittest.TestCase):
    """Patrick, 8 Nov 2026: outside work never merges unless he names that
    person. tw-git reads every commit of the pull request from GitHub itself."""

    RAHUL = "Rahul <12345+rahul05ranjan@users.noreply.github.com>"

    def carried(self, w: World, message: str, repo: str = APP, labels=("outside work",)) -> str:
        sha = w.green_pr(repo=repo, checks=repo != APP)
        w.fake.prs[(repo, 42)]["labels"] = [{"name": l} for l in labels]
        w.fake.pr_commits[(repo, 42)] = [{"sha": sha, "author": None, "commit": {
            "author": {"name": "Sprocket (Thornswood Bot)", "email": "sprocket@bots.thornswood.invalid"},
            "message": message}}]
        return sha

    def test_a_bots_pr_carrying_outside_work_is_never_put_on_auto_merge(self):
        w = World()
        sha = self.carried(w, f"Fix the path fence\n\nCo-authored-by: {self.RAHUL}\n")
        with self.assertRaises(Refused) as e:
            w.merge(sha=sha, repo=APP)
        self.assertIn("rahul05ranjan", str(e.exception))
        self.assertEqual(w.fake.auto_merged, [])

    def test_ops_never_merges_it_directly_either(self):
        w = World()
        sha = self.carried(w, f"x\n\nco-authored-by:   {self.RAHUL}  \n", repo=OPS)
        with self.assertRaises(Refused):
            w.merge(sha=sha)
        self.assertEqual(w.fake.writes("PUT"), [])

    def test_the_label_without_a_credit_is_refused(self):
        w = World()
        sha = self.carried(w, "Fix the path fence")
        with self.assertRaises(Refused) as e:
            w.merge(sha=sha, repo=APP)
        self.assertIn("Co-authored-by", str(e.exception))

    def test_a_team_credit_still_goes_on_auto_merge(self):
        w = World()
        sha = self.carried(w, "x\n\nCo-authored-by: EvilPatrick06 <187923600+EvilPatrick06@users.noreply.github.com>",
                           labels=())
        out = w.merge(sha=sha, repo=APP)
        self.assertTrue(out["auto_merge"])

    def test_a_coding_tools_co_author_on_patricks_own_commit_is_his_work(self):
        # Ops #318: Ops #316, Patrick's own commit from one of his project
        # threads, was refused for the model's Co-authored-by line.
        w = World()
        sha = w.green_pr(repo=OPS)
        w.fake.pr_commits[(OPS, 42)] = [{"sha": sha, "author": {"login": "EvilPatrick06"}, "commit": {
            "author": {"name": "EvilPatrick06", "email": "187923600+EvilPatrick06@users.noreply.github.com"},
            "message": "Fix the backup note\n\nCo-Authored-By: Claude Opus <noreply@anthropic.com>\n"}}]
        out = w.merge(sha=sha)
        self.assertTrue(out["done"], out)
        self.assertEqual(len(w.fake.writes("PUT")), 1)

    def test_the_same_line_on_a_bots_or_an_outsiders_commit_is_still_outside_work(self):
        w = World()
        sha = self.carried(w, "x\n\nCo-Authored-By: Claude Opus <noreply@anthropic.com>\n", repo=OPS, labels=())
        with self.assertRaises(Refused) as e:
            w.merge(sha=sha)
        self.assertIn("noreply@anthropic.com", str(e.exception))
        self.assertEqual(w.fake.writes("PUT"), [])

    def test_commits_github_did_not_list_merge_nothing(self):
        w = World()
        sha = w.green_pr(repo=APP, checks=False)
        w.fake.prs[(APP, 42)]["commits"] = 3
        with self.assertRaises(Refused) as e:
            w.merge(sha=sha, repo=APP)
        self.assertIn("nothing merges unseen", str(e.exception))

    def test_bramble_answers_a_fork_pr_and_nothing_else_does(self):
        w = World()
        w.fake.add_pr(APP, 5517, head_ref="patch-1", head_sha="e" * 40, files=["a"], author="rahul05ranjan")
        w.fake.prs[(APP, 5517)]["head"]["repo"] = {"full_name": "rahul05ranjan/Thornswood"}
        out = w.git.comment("hermes", {"bot": "bramble", "repo": APP, "task": "t", "number": 5517,
                                       "body": "Thanks. This is moving into our own pull request with your credit."})
        self.assertTrue(out["done"], out)
        with self.assertRaises(Refused):
            w.git.comment("hermes", {"bot": "sprocket", "repo": APP, "task": "t", "number": 5517, "body": "x"})
        with self.assertRaises(Refused):
            w.git.edit_pr("hermes", {"bot": "bramble", "repo": APP, "task": "t", "number": 5517, "title": "x"})
        with self.assertRaises(Refused):
            w.merge(number=5517, sha="e" * 40, repo=APP)


class ReplacedBotPullRequest(unittest.TestCase):
    """Patrick, 12 Nov 2026 (q-bramble-close-replaced): Bramble closes a Bot's
    own pull request once a merged Bot pull request in the same repository
    names it on a Carried-from line, in its commits or its body. #5828 was
    refused eleven times after #5832 carried it and merged, because #5832's
    line was only in its body. Outside work still binds to commits alone."""

    def pr(self, w: World, number: int, *, commit_line: str = "", body: str = "b", author: str | None = None) -> str:
        branch = f"magpie/5765-try-{number}"
        sha = w.push("magpie", branch, {f"scripts/said-{number}.ps1": "x\n"}, repo=APP)["sha"]
        w.fake.add_pr(APP, number, head_ref=branch, head_sha=sha, files=[f"scripts/said-{number}.ps1"])
        w.fake.prs[(APP, number)]["body"] = body
        w.fake.pr_commits[(APP, number)] = [{"sha": sha, "author": None, "commit": {
            "author": author and {"name": "Rahul", "email": "12345+rahul05ranjan@users.noreply.github.com"}
            or {"name": "Magpie (Thornswood Bot)", "email": "magpie@bots.thornswood.invalid"},
            "message": f"Say vpk's reason\n\n{commit_line}"}}]
        return sha

    def close(self, w: World, number=5828, replaced_by=5832, bot="bramble"):
        return w.git.close_pr("hermes", {"bot": bot, "repo": APP, "task": "5765", "number": number,
                                         "replaced_by": replaced_by})

    def test_a_bots_pull_request_closes_when_the_merged_ones_body_names_it(self):
        w = World()
        self.pr(w, 5828)
        self.pr(w, 5832, body=f"This replaces #5828.\n\nCarried-from: {APP}#5828\n")
        with self.assertRaises(Refused) as e:
            self.close(w)
        self.assertIn("not merged", str(e.exception))
        w.fake.prs[(APP, 5832)]["merged"] = True
        with self.assertRaises(Refused):
            self.close(w, bot="magpie")
        self.assertTrue(self.close(w)["done"])
        self.assertEqual(w.fake.prs[(APP, 5828)]["state"], "closed")

    def test_or_its_commits_name_it(self):
        w = World()
        self.pr(w, 5828)
        self.pr(w, 5832, commit_line=f"Carried-from: {APP}#5828\n")
        w.fake.prs[(APP, 5832)]["merged"] = True
        self.assertTrue(self.close(w)["done"])

    def test_a_merged_pull_request_that_names_something_else_replaces_nothing(self):
        w = World()
        self.pr(w, 5828)
        self.pr(w, 5832, body=f"Carried-from: {APP}#5827\n")
        w.fake.prs[(APP, 5832)]["merged"] = True
        with self.assertRaises(Refused) as e:
            self.close(w)
        self.assertIn("in its commits or its body", str(e.exception))
        self.assertEqual(w.fake.prs[(APP, 5828)]["state"], "open")

    def test_a_merged_pull_request_that_is_not_a_bots_replaces_nothing(self):
        w = World()
        self.pr(w, 5828)
        w.fake.add_pr(APP, 5832, head_ref="patch-1", head_sha="e" * 40, files=["a"], author="rahul05ranjan")
        w.fake.prs[(APP, 5832)]["head"]["repo"] = {"full_name": "rahul05ranjan/Thornswood"}
        w.fake.prs[(APP, 5832)]["body"] = f"Carried-from: {APP}#5828\n"
        w.fake.prs[(APP, 5832)]["merged"] = True
        with self.assertRaises(Refused):
            self.close(w)
        self.assertEqual(w.fake.prs[(APP, 5828)]["state"], "open")

    def test_outside_work_in_it_still_needs_the_line_in_commits(self):
        w = World()
        self.pr(w, 5828, author="rahul")
        self.pr(w, 5832, body=f"Carried-from: {APP}#5828\n")
        w.fake.prs[(APP, 5832)]["merged"] = True
        with self.assertRaises(Refused) as e:
            self.close(w)
        self.assertIn("in its commits", str(e.exception))
        self.assertEqual(w.fake.prs[(APP, 5828)]["state"], "open")


class OutsideAnswers(unittest.TestCase):
    """#132: tw-git carries out Patrick's answer on an outside pull request
    card itself: "close" closes the pull request it names, "allow" lets that
    person's work merge, and nothing closes without an answer."""

    RAHUL = "Rahul <12345+rahul05ranjan@users.noreply.github.com>"

    def world(self, option=None, carried=(51,)) -> World:
        w = World()
        w.fake.add_pr(APP, 5517, head_ref="patch-1", head_sha="e" * 40, files=["a"], author="rahul05ranjan")
        w.fake.prs[(APP, 5517)]["head"]["repo"] = {"full_name": "rahul05ranjan/Thornswood"}
        if option:
            w.answers.append({"decision_id": "dec_1", "repo": APP, "number": 5517, "author": "rahul05ranjan",
                              "carried": [{"repo": APP, "number": n} for n in carried], "option": option,
                              "answered_at": "2026-11-08T21:00:00Z"})
        return w

    def carried(self, w: World, number: int = 51, carried_from: str = "") -> str:
        branch = f"sprocket/5513-fix-{number}"
        sha = w.push("sprocket", branch, {"launcher/PathFence.cs": "fence\n"}, repo=APP)["sha"]
        w.fake.add_pr(APP, number, head_ref=branch, head_sha=sha, files=["launcher/PathFence.cs"])
        w.fake.prs[(APP, number)]["labels"] = [{"name": "outside work"}]
        line = f"Carried-from: {carried_from}\n" if carried_from else ""
        w.fake.pr_commits[(APP, number)] = [{"sha": sha, "author": None, "commit": {
            "author": {"name": "Sprocket (Thornswood Bot)", "email": "sprocket@bots.thornswood.invalid"},
            "message": f"Fix the path fence\n\nCo-authored-by: {self.RAHUL}\n{line}"}}]
        return sha

    def test_merge_this_one_merges_the_carried_pull_request_once(self):
        # Patrick, 8 Nov 2026, 1:59 PM: "merge it without allowinfg for automerge".
        w = self.world("merge")
        sha = self.carried(w)
        self.assertTrue(w.merge(number=51, sha=sha, repo=APP)["auto_merge"])
        # Another pull request of theirs is not covered.
        other = self.carried(w, number=52)
        with self.assertRaises(Refused):
            w.merge(number=52, sha=other, repo=APP)

    def test_merge_this_one_binds_by_the_carried_from_line_when_the_card_had_none(self):
        w = self.world("merge", carried=())
        sha = self.carried(w, number=53, carried_from=f"{APP}#5517")
        self.assertTrue(w.merge(number=53, sha=sha, repo=APP)["auto_merge"])
        wrong = self.carried(w, number=54, carried_from=f"{APP}#5523")
        with self.assertRaises(Refused):
            w.merge(number=54, sha=wrong, repo=APP)

    def test_merge_this_one_ends_once_their_pull_request_is_closed(self):
        w = self.world("merge", carried=())
        w.fake.prs[(APP, 5517)]["state"] = "closed"
        sha = self.carried(w, number=53, carried_from=f"{APP}#5517")
        with self.assertRaises(Refused):
            w.merge(number=53, sha=sha, repo=APP)

    def test_theirs_closes_as_replaced_by_a_merged_pull_request_that_carries_it(self):
        w = self.world("merge", carried=())
        self.carried(w, number=53, carried_from=f"{APP}#5517")
        self.carried(w, number=54)
        w.fake.prs[(APP, 54)]["merged"] = True
        with self.assertRaises(Refused) as e:
            w.git.close_pr("hermes", {"bot": "bramble", "repo": APP, "task": "t", "number": 5517, "replaced_by": 53})
        self.assertIn("not merged", str(e.exception))
        with self.assertRaises(Refused) as e:
            w.git.close_pr("hermes", {"bot": "bramble", "repo": APP, "task": "t", "number": 5517, "replaced_by": 54})
        self.assertIn("Carried-from", str(e.exception))
        w.fake.prs[(APP, 53)]["merged"] = True
        out = w.git.close_pr("hermes", {"bot": "bramble", "repo": APP, "task": "t", "number": 5517, "replaced_by": 53})
        self.assertTrue(out["done"])
        self.assertEqual(w.fake.prs[(APP, 5517)]["state"], "closed")

    def close(self, w, number=5517, bot="bramble"):
        return w.git.close_pr("hermes", {"bot": bot, "repo": APP, "task": "5513", "number": number})

    def test_let_them_merge_puts_the_carried_work_on_auto_merge(self):
        w = self.world("allow")
        sha = self.carried(w)
        out = w.merge(number=51, sha=sha, repo=APP)
        self.assertTrue(out["auto_merge"])

    def test_without_that_answer_the_carried_work_waits(self):
        for option in (None, "keep", "close"):
            w = self.world(option)
            sha = self.carried(w)
            with self.assertRaises(Refused) as e:
                w.merge(number=51, sha=sha, repo=APP)
            self.assertIn("rahul05ranjan", str(e.exception))
            self.assertEqual(w.fake.auto_merged, [])

    def test_an_allow_for_a_pull_request_someone_else_opened_lets_nobody_merge(self):
        w = self.world("allow")
        w.fake.prs[(APP, 5517)]["user"] = {"login": "someone-else"}
        sha = self.carried(w)
        with self.assertRaises(Refused):
            w.merge(number=51, sha=sha, repo=APP)

    def test_close_closes_the_outside_pull_request_and_the_carried_one(self):
        w = self.world("close")
        self.carried(w)
        self.assertTrue(self.close(w)["done"])
        self.assertEqual(w.fake.prs[(APP, 5517)]["state"], "closed")
        self.assertTrue(self.close(w, 51)["done"])
        self.assertEqual(w.fake.prs[(APP, 51)]["state"], "closed")
        self.assertEqual([c[2] for c in w.fake.writes("PATCH", "/pulls/")], [{"state": "closed"}] * 2)

    def test_nothing_closes_without_patricks_answer(self):
        for option in (None, "keep", "carry"):
            w = self.world(option)
            with self.assertRaises(Refused) as e:
                self.close(w)
            self.assertIn("answer", str(e.exception))
            self.assertEqual(w.fake.prs[(APP, 5517)]["state"], "open")

    def test_allow_closes_theirs_only_once_ours_merged(self):
        w = self.world("allow")
        self.carried(w)
        with self.assertRaises(Refused) as e:
            self.close(w)
        self.assertIn("#51", str(e.exception))
        w.fake.prs[(APP, 51)]["merged"] = True
        self.assertTrue(self.close(w)["done"])
        self.assertEqual(w.fake.prs[(APP, 5517)]["state"], "closed")

    def test_only_bramble_closes_and_never_a_pull_request_the_card_does_not_name(self):
        w = self.world("close")
        with self.assertRaises(Refused):
            self.close(w, bot="sprocket")
        w.green_pr(repo=APP)
        with self.assertRaises(Refused):
            self.close(w, number=42)
        self.assertEqual(w.fake.prs[(APP, 42)]["state"], "open")

    def test_a_card_that_names_a_teams_pull_request_as_outside_closes_nothing(self):
        w = self.world("close")
        w.fake.prs[(APP, 5517)]["user"] = {"login": "EvilPatrick06"}
        w.fake.prs[(APP, 5517)]["head"]["repo"] = {"full_name": APP}
        with self.assertRaises(Refused):
            self.close(w)

    def test_with_no_route_to_the_answers_nothing_closes(self):
        w = self.world("close")
        w.git.ask_decide = None
        with self.assertRaises(Refused) as e:
            self.close(w)
        self.assertIn("no route", str(e.exception))


class PatrickMerges(unittest.TestCase):
    """Ops #276: a pull request that changes a workflow, the deploy gate or a
    verb script merges only on Patrick's authorize on a Main card for it at
    its exact head (his decision of 2 Nov 2026, dec_IL6elJT7TwyCVC_wzMIveA).
    tw_git merge turned auto-merge on for Thornswood #5665 (9 Nov 2026, a
    verb script) and skymp #150 (12 Nov 2026, workflows) with none."""

    def world(self, verbs: bool = True) -> World:
        w = World()
        if verbs:
            for name, raw in (("scripts/vps/gate/verbs.json", FIXTURES / "verbs.json"),
                              ("scripts/release/nexus-verbs.json", FIXTURES / "nexus-verbs.json")):
                w.fake.contents[(APP, "main", name)] = raw.read_bytes()
        return w

    def card(self, w: World, repo: str, sha: str, number: int = 42, did: str = "dec_mergecard00001", **kw) -> str:
        a = {"decision_id": did, "for": "merge", "repo": repo, "commit": sha, "pr": number, "revision": 1,
             "option": "authorize", "answered_at": w.policy.clock().isoformat(), "restored": False}
        a.update(kw)
        w.mains[did] = a
        return did

    def refused(self, w: World, repo: str, sha: str, says: str, **extra) -> None:
        with self.assertRaises(Refused) as e:
            w.merge(sha=sha, repo=repo, **extra)
        self.assertIn(says, str(e.exception))
        self.assertEqual(w.fake.auto_merged, [])

    def test_a_workflow_change_is_refused_without_a_card(self):
        for repo, branch, path in ((APP, "magpie/5665-tunnel", ".github/workflows/build-pr.yml"),
                                   (APP, "magpie/5665-tunnel", "scripts/vps/gate/Gate.ps1"),
                                   (APP, "magpie/5665-tunnel", "scripts/vps/gate/verbs.json"),
                                   (APP, "magpie/5665-tunnel", "scripts/release/nexus-verbs.json"),
                                   (FORK, "wisp/2760-pr-write-guard", ".github/workflows/thornswood-pr-windows.yml")):
            w = self.world()
            sha = w.green_pr(repo=repo, branch=branch, checks=False, files=["README.md", path])
            self.refused(w, repo, sha, f"changes {path}")
            self.refused(w, repo, sha, f"release link merge:{repo}@{sha}#42")

    def test_a_script_a_verb_runs_is_refused_without_a_card(self):
        # Thornswood #5665 changed scripts/deploy/Install-Tunnel.ps1.
        w = self.world()
        sha = w.green_pr(repo=APP, checks=False, files=["scripts/deploy/Deploy-Docs.ps1"])
        self.refused(w, APP, sha, "changes scripts/deploy/Deploy-Docs.ps1")

    def test_a_box_script_the_remote_record_names_is_refused_without_a_card(self):
        # Thornswood #8208 (Fetch-Backups.ps1, an admin call in the record).
        w = self.world()
        w.fake.contents[(APP, "main", "records/remote-commands.json")] = json.dumps(
            {"calls": [{"script": "scripts/vps/Fetch-Backups.ps1", "class": "admin"}]}).encode()
        sha = w.green_pr(repo=APP, checks=False, files=["scripts/vps/Fetch-Backups.ps1"])
        self.refused(w, APP, sha, "changes scripts/vps/Fetch-Backups.ps1")

    def test_a_folder_a_verb_reads_counts_and_the_lists_come_from_the_base(self):
        w = self.world(verbs=False)
        w.fake.contents[(APP, "main", "scripts/vps/gate/verbs.json")] = json.dumps(
            {"verbs": {"Grant-BoxKey": {"script": "scripts/vps/Grant-BoxKey.ps1", "reads": ["keys/box/"]}}}).encode()
        sha = w.green_pr(repo=APP, checks=False, files=["keys/box/patrick.pub"])
        self.refused(w, APP, sha, "changes keys/box/patrick.pub")
        w2 = self.world(verbs=False)
        sha = w2.green_pr(repo=APP, checks=False, files=["keys/box/patrick.pub"])
        self.assertTrue(w2.merge(sha=sha, repo=APP)["auto_merge"], "main names no verb that reads it")

    def test_a_file_a_nexus_verb_runs_is_refused_once_its_reads_names_it(self):
        """Ops #329: Thornswood #6007 (nexus-collection.js) and #5992
        (collection-permissions.js) changed files New-NexusRevision runs, and
        tw_git merge turned auto-merge on for both with no card, because the
        Nexus verb list named only New-NexusRevision.ps1. Thornswood #6184
        puts every file a verb runs in its reads; this holds that a file
        named there is refused like the verb's own script."""
        runs = ["scripts/release/collection-permissions.js", "scripts/release/nexus-collection.js"]
        for path in runs:
            before = self.world(verbs=False)
            before.fake.contents[(APP, "main", "scripts/release/nexus-verbs.json")] = json.dumps(
                {"verbs": {"New-NexusRevision": {"script": "scripts/release/New-NexusRevision.ps1"}}}).encode()
            sha = before.green_pr(repo=APP, checks=False, files=[path])
            self.assertTrue(before.merge(sha=sha, repo=APP)["auto_merge"], "the list as it was let it through")
            w = self.world(verbs=False)
            w.fake.contents[(APP, "main", "scripts/release/nexus-verbs.json")] = json.dumps(
                {"verbs": {"New-NexusRevision": {"script": "scripts/release/New-NexusRevision.ps1", "reads": runs}}}).encode()
            sha = w.green_pr(repo=APP, checks=False, files=[path])
            self.refused(w, APP, sha, f"changes {path}")
            self.assertEqual(w.fake.auto_merged, [])
            did = self.card(w, APP, sha)
            self.green(w, APP, sha)
            self.assertTrue(w.merge(sha=sha, repo=APP, decision_id=did)["queued"], "Patrick's authorize at its head lets it in")

    def green(self, w: World, repo: str, sha: str) -> None:
        """Every check the policy requires passed at sha, and Thornswood's
        main has its merge queue, as on GitHub."""
        if repo == APP:
            w.fake.merge_queues.add((APP, "main"))
        for name in w.CHECKS[repo]:
            w.fake.add_check(repo, sha, name)

    def test_patricks_authorize_at_the_head_merges_that_head_once_green_and_never_auto_merges(self):
        """TWHermesAgents #267: Thornswood #7101 went on auto-merge at
        a310db7 on his yes, its thread pushed 65d8efe (nightly.yml) on 29 Nov
        2026, and GitHub kept auto-merge on through the push, so the queue
        took the new head 11 s after its checks passed, before Bramble's held
        sweep could take it off. A held head joins the queue (or, where the
        branch has none, merges) once green at the head he authorized."""
        w = self.world()
        sha = w.green_pr(repo=FORK, branch="wisp/2760-pr-write-guard", checks=False,
                         files=[".github/workflows/thornswood-pr-windows.yml"])
        did = self.card(w, FORK, sha)
        with self.assertRaises(Refused) as e:
            w.merge(sha=sha, repo=FORK, decision_id=did)
        self.assertIn("'build-pr' has not run", str(e.exception))
        self.assertIn("never through auto-merge", str(e.exception))
        self.green(w, FORK, sha)
        out = w.merge(sha=sha, repo=FORK, decision_id=did)
        self.assertEqual(out["receipt"]["merged"], True)
        self.assertEqual(w.fake.auto_merged, [], "never on auto-merge")
        # GitHub merges a workflow change only for a token with workflows
        # write (Ops #313); the fake refuses one without it, as GitHub did.
        self.assertTrue([t for t in w.fake.tokens if t["permissions"].get("workflows") == "write"
                         and t["permissions"].get("pull_requests") == "write"])
        self.assertIsNotNone(w.policy._decision(did).used_at, "merged at his head, so his yes is spent")

        w = self.world()
        sha = w.green_pr(repo=APP, checks=False, files=[".github/workflows/nightly.yml"])
        w.fake.prs[(APP, 42)]["head"]["ref"] = "claude/project-thread-9zelrc-7101"  # a thread's, as #7101
        w.fake.prs[(APP, 42)]["user"]["login"] = "EvilPatrick06"
        did = self.card(w, APP, sha)
        self.green(w, APP, sha)
        self.assertTrue(w.merge(sha=sha, repo=APP, decision_id=did)["queued"])
        self.assertEqual((w.fake.queued, w.fake.auto_merged), ([(APP, 42, sha)], []))
        self.assertIsNone(w.policy._decision(did).used_at, "in the queue is not merged; the yes stands")
        # The next sweep's merge on the same head finds it queued and asks
        # GitHub nothing (29 Nov 2026: 422 "already in the queue" each sweep).
        again = w.merge(sha=sha, repo=APP, decision_id=did, task="merge-42-again")
        self.assertTrue(again["queued"], again)
        self.assertEqual(w.fake.queued, [(APP, 42, sha)])

    def test_a_drop_from_the_queue_goes_in_again_on_the_same_yes(self):
        """Thornswood #5996, 13 Nov 2026: on Patrick's authorize for 9cde8b1
        it joined the queue, the queue dropped it on #5752's pwsh crash, and
        the yes had been spent, so it waited for a second card for the same
        head. The yes is for the merge at that head, and holds until then."""
        w = self.world()
        sha = w.green_pr(repo=APP, checks=False, files=[".github/workflows/build-pr.yml"])
        did = self.card(w, APP, sha)
        self.green(w, APP, sha)
        self.assertTrue(w.merge(sha=sha, repo=APP, decision_id=did)["queued"])
        w.fake.prs[(APP, 42)]["in_queue"] = False  # the queue drops it
        self.assertTrue(w.merge(sha=sha, repo=APP, decision_id=did)["queued"])
        self.assertEqual([h for _, _, h in w.fake.queued], [sha, sha])
        # A new head still needs a new yes.
        new = "f" * 40
        w.fake.prs[(APP, 42)]["head"]["sha"] = new
        w.fake.prs[(APP, 42)]["in_queue"] = False
        with self.assertRaises(Refused) as e:
            w.merge(sha=new, repo=APP, decision_id=did)
        self.assertIn("a new head needs a new yes", str(e.exception))
        self.assertEqual(len(w.fake.queued), 2)
        self.assertEqual(w.fake.auto_merged, [])

    def test_a_card_for_another_head_pr_or_kind_or_no_answer_is_refused(self):
        w = self.world()
        sha = w.green_pr(repo=APP, checks=False, files=[".github/workflows/build-pr.yml"])
        cases = (
            (self.card(w, APP, "e" * 40, did="dec_otherhead00001"), "a new head needs a new yes"),
            (self.card(w, APP, sha, number=43, did="dec_otherpr0000001"), "not PR 42"),
            (self.card(w, APP, sha, did="dec_publishcard001", **{"for": "publish"}), "approves a publish"),
            (self.card(w, APP, sha, did="dec_closeanswer001", option="hold"), "authorizes nothing"),
            ("dec_neveranswered1", "has not answered"),
            (None, "no decision record"),
        )
        for did, says in cases:
            extra = {"decision_id": did} if did else {}
            self.refused(w, APP, sha, says, **extra)

    def test_a_used_yes_does_not_put_it_on_again(self):
        w = self.world()
        sha = w.green_pr(repo=APP, checks=False, files=[".github/workflows/build-pr.yml"])
        did = self.card(w, APP, sha)
        w.ask("decision_import", {"answer": w.mains[did]})
        w.ask("decision_use", {"id": did})
        self.refused(w, APP, sha, "used once", decision_id=did)

    def test_unreadable_verb_lists_refuse(self):
        w = self.world(verbs=False)
        w.fake.contents[(APP, "main", "scripts/vps/gate/verbs.json")] = b"not json"
        sha = w.green_pr(repo=APP, checks=False)
        self.refused(w, APP, sha, "could not be read as a verb list")

    def test_other_files_need_no_card(self):
        w = self.world()
        sha = w.green_pr(repo=APP, checks=False, files=["launcher/PathFence.cs", "docs/x.md"])
        self.assertTrue(w.merge(sha=sha, repo=APP)["auto_merge"])

    def ops_pr(self, w: World, files: list[str], branch: str = "claude/project-thread-zmcsdo",
               author: str = "EvilPatrick06") -> str:
        sha = w.green_pr(repo=OPS, files=files)
        w.fake.prs[(OPS, 42)]["head"]["ref"] = branch
        w.fake.prs[(OPS, 42)]["user"]["login"] = author
        return sha

    def test_an_ops_workflow_merges_only_on_patricks_card(self):
        # Ops #358 (a new workflow, from a cloud thread, 15 Nov 2026) waited
        # on a card opened by hand: Ops had no patrick_paths, so tw_git merged
        # any green Ops pull request with none. Ops's workflows run on the
        # box's runners, and status-page runs ops/write-status.js from main.
        for path in (".github/workflows/git-ref.yml", "ops/write-status.js"):
            w = self.world()
            sha = self.ops_pr(w, ["README.md", path])
            self.refused(w, OPS, sha, f"changes {path}")
            self.refused(w, OPS, sha, f"release link merge:{OPS}@{sha}#42")
            self.assertEqual(w.fake.writes("PUT"), [], "nothing merged")
            did = self.card(w, OPS, sha)
            self.assertTrue(w.merge(sha=sha, repo=OPS, decision_id=did)["done"])
        # A Bot's needs the card the same way.
        w = self.world()
        sha = w.green_pr(repo=OPS, files=[".github/workflows/check.yml"])
        self.refused(w, OPS, sha, "changes .github/workflows/check.yml")

    def test_ops_files_the_box_does_not_run_need_no_card(self):
        w = self.world()
        sha = self.ops_pr(w, ["issues/6184.md", "ops/status.md", "tests/test-box-workflows.ps1"])
        self.assertTrue(w.merge(sha=sha, repo=OPS)["done"])

    def test_patricks_own_ops_workflow_needs_no_card_but_a_claude_branch_does(self):
        # His A on Ops #353: a pull request is his only when its branch is not
        # a Claude session's, though GitHub names him as the author of both.
        w = self.world()
        sha = self.ops_pr(w, [".github/workflows/tunnel.yml"], branch="patrick-tunnel")
        self.assertTrue(w.merge(sha=sha, repo=OPS)["done"])
        w = self.world()
        sha = self.ops_pr(w, [".github/workflows/tunnel.yml"], branch="claude/tunnel")
        self.refused(w, OPS, sha, "changes .github/workflows/tunnel.yml")


class Held(unittest.TestCase):
    """16 Nov 2026: Thornswood #6235, #6243 and #6259, Claude sessions'
    changes to the gate and verb scripts, waited hours for Main cards Bramble
    never opened. Only tw_git merge said a pull request was held, by refusing
    it, and Bramble never calls merge on a thread's pull request. tw_git held
    lists every held pull request, whoever's, and the card standing for its
    head, so the sweep sees each one that owes a card."""

    def world(self) -> World:
        w = World()
        for name, raw in (("scripts/vps/gate/verbs.json", FIXTURES / "verbs.json"),
                          ("scripts/release/nexus-verbs.json", FIXTURES / "nexus-verbs.json")):
            w.fake.contents[(APP, "main", name)] = raw.read_bytes()
        return w

    def add(self, w: World, number: int, branch: str, files: list[str], author: str = "EvilPatrick06",
            repo: str = APP, draft: bool = False) -> str:
        sha = f"{number:040x}"
        w.fake.add_pr(repo, number, head_ref=branch, head_sha=sha, files=files, author=author, draft=draft)
        return sha

    def held(self, w: World, repo: str = APP, bot: str = "bramble") -> dict:
        return w.git.held("hermes", {"bot": bot, "repo": repo})

    def test_a_claude_sessions_verb_change_is_listed_and_owes_a_card(self):
        w = self.world()
        sha = self.add(w, 6235, "claude/project-thread-xmjtoz",
                       ["scripts/vps/gate/verbs.json", "scripts/deploy/Deploy-Docs.ps1", "docs/DEPLOY-AGENT.md"])
        self.add(w, 6276, "claude/project-thread-trades", ["game/gamemode/trade.ts"])          # holds nothing
        self.add(w, 6277, "patrick-gate", ["scripts/vps/gate/Gate.ps1"])                     # Patrick's own
        self.add(w, 6278, "claude/draft", ["scripts/vps/gate/Gate.ps1"], draft=True)          # a draft
        self.add(w, 6279, "claude/djinn", [".github/workflows/x.yml"], author="WiccanDjinn")  # hands off
        bot = self.add(w, 6260, "rift/4517-help", [".github/workflows/build-pr.yml"],
                       author="thornswood-workers[bot]")
        out = self.held(w)
        self.assertEqual([h["number"] for h in out["held"]], [6235, 6260])
        first = out["held"][0]
        self.assertEqual(first["whose"], "claude session")
        self.assertEqual(first["release_link"], f"merge:{APP}@{sha}#6235")
        self.assertEqual(first["held_files"], ["scripts/vps/gate/verbs.json", "scripts/deploy/Deploy-Docs.ps1"])
        self.assertIsNone(first["card"])
        self.assertEqual(out["held"][1]["whose"], "bot:rift")
        self.assertEqual(out["owed"], [6235, 6260])
        # A card that stands for the head takes it off what is owed.
        w.standing[f"merge:{APP}@{sha}#6235"] = {"decision_id": "dec_cardfor6235abc", "state": "asked"}
        w.standing[f"merge:{APP}@{bot}#6260"] = {"decision_id": "dec_cardfor6260abc", "state": "authorized"}
        before = len(w.fake.writes())
        # A GraphQL read (whether it is on auto-merge) is a POST, and no write.
        # A card owed writes only its note, which says no card stands
        # (TWHermesAgents #296: off the VM nobody could tell a card never
        # opened, or a yes that expired, from one waiting on Patrick).
        self.assertEqual([c[1] for c in w.fake.writes() if "access_tokens" not in c[1]
                          and not (c[1] == "/graphql" and not c[2]["query"].lstrip().startswith("mutation"))],
                         [f"/repos/{APP}/issues/6235/comments", f"/repos/{APP}/issues/6260/comments"],
                         "a card owed writes its note and nothing else")
        self.assertIn("no Main card stands for it", w.fake.comments[(APP, 6235)][0]["body"])
        out = self.held(w)
        self.assertEqual(out["owed"], [])
        self.assertEqual(out["held"][0]["card"], {"decision_id": "dec_cardfor6235abc", "state": "asked"})
        self.assertGreater(len(w.fake.writes()), before)

    def test_a_box_script_the_remote_record_names_owes_a_card(self):
        """7 Dec 2026: Thornswood #7718 and #8208 changed Fetch-Backups.ps1,
        which records/remote-commands.json names for a call that changes the
        box. Thornswood's merge queue held them for a card (Auto-Merge.js and
        Queue-Hold.js read the record since Thornswood #7443), but this list
        read only the verb lists, so Bramble opened no card and the queue
        refused both each time they reached its front."""
        w = self.world()
        w.fake.contents[(APP, "main", "records/remote-commands.json")] = json.dumps({"calls": [
            {"script": "scripts/vps/Fetch-Backups.ps1", "class": "admin"},
            {"script": "scripts/vps/Read-Status.ps1", "class": "read-status"},
            {"script": "scripts/vps/Remote.ps1", "class": "transport"},
            {"script": "scripts/ops/No-Class.ps1"},
        ]}).encode()
        sha = self.add(w, 8208, "claude/project-thread-16peue-4845",
                       ["scripts/vps/Fetch-Backups.ps1", "scripts/tests/test-fetch-verify-all.ps1"])
        self.add(w, 8301, "claude/reads", ["scripts/vps/Read-Status.ps1", "scripts/vps/Remote.ps1"])  # change nothing
        self.add(w, 8302, "claude/no-class", ["scripts/ops/No-Class.ps1"])  # no class counts as a change
        out = self.held(w)
        self.assertEqual([h["number"] for h in out["held"]], [8208, 8302])
        self.assertEqual(out["held"][0]["held_files"], ["scripts/vps/Fetch-Backups.ps1"])
        self.assertEqual(out["held"][0]["release_link"], f"merge:{APP}@{sha}#8208")
        self.assertEqual(out["owed"], [8208, 8302])

    def test_an_unreadable_remote_record_refuses_the_sweep(self):
        w = self.world()
        w.fake.contents[(APP, "main", "records/remote-commands.json")] = json.dumps({"calls": []}).encode()
        self.add(w, 8208, "claude/x", ["scripts/vps/Fetch-Backups.ps1"])
        with self.assertRaises(Refused) as e:
            self.held(w)
        self.assertIn("could not be read as a remote record", str(e.exception))

    def test_held_answers_for_160_open_pull_requests_reading_each_heads_files_once(self):
        """Ops #1011 (7 Dec 2026): held for Thornswood read every open pull
        request's files and asked GitHub one at a time whether each held one
        or draft was queued: 152 files reads and 66 GraphQL calls, 125 to
        144 s, past the 120 s its callers wait. Bramble never got the list,
        and Thornswood #8394 sat an hour with no Main card. A head's files are
        read once and kept, across restarts, and every open pull request's
        queue state is one GraphQL call a hundred."""
        w = self.world()
        sha = self.add(w, 8394, "claude/project-thread-arejuw", ["scripts/dev/Build-NpcPopulation.py"])
        w.fake.contents[(APP, "main", "scripts/vps/gate/verbs.json")] = json.dumps({"verbs": {
            "Build-Content": {"script": "scripts/mods/Build-ContentOnBox.ps1",
                              "reads": ["scripts/dev/Build-NpcPopulation.py"]}}}).encode()
        for n in range(8000, 8159):
            files = [".github/workflows/x.yml"] if n % 3 == 0 else [f"game/gamemode/f{n}.ts"]
            self.add(w, n, f"claude/t{n}", files, draft=(n % 5 == 0))

        def reads():
            files = [c for c in w.fake.calls if c[0] == "GET" and c[1].endswith("/files")]
            states = [c for c in w.fake.calls if c[1] == "/graphql" and "query" in c[2]
                      and not c[2]["query"].lstrip().startswith("mutation")]
            return len(files), len(states)

        out = self.held(w)
        self.assertIn(8394, out["owed"])
        self.assertEqual(next(h for h in out["held"] if h["number"] == 8394)["release_link"],
                         f"merge:{APP}@{sha}#8394")
        first = reads()
        self.assertEqual(first[1], 2 + 1, "every open pull request's queue state, a hundred a call, and "
                                          "the queue's order (#337)")
        self.assertLessEqual(first[0], 160, "each open pull request's files read at most once")
        # Nothing pushed: the next sweep reads no file list again and owes the same.
        again = self.held(w)
        self.assertEqual(again["owed"], out["owed"])
        self.assertEqual(reads(), (first[0], first[1] + 3))
        # A new push is read again; that pull request alone.
        new = f"{9:040x}"
        w.fake.prs[(APP, 8394)]["head"]["sha"] = new
        w.fake.pr_files[(APP, 8394)] = ["docs/npcs.md"]
        third = self.held(w)
        self.assertNotIn(8394, third["owed"], "its new head changes no held file")
        self.assertEqual(reads()[0], first[0] + 1)
        # Across a restart of tw-git, still read once.
        w2 = World(db=w.db, fake=w.fake, root=w.root)
        w2.standing, w2.yeses = w.standing, w.yeses
        before = reads()[0]
        self.assertEqual(w2.git.held("hermes", {"bot": "bramble", "repo": APP})["owed"], third["owed"])
        self.assertEqual(reads()[0], before)

    def test_a_closed_pull_requests_kept_files_go(self):
        w = self.world()
        self.add(w, 6235, "claude/a", ["scripts/vps/gate/Gate.ps1"])
        self.add(w, 6236, "claude/b", ["scripts/vps/gate/Gate.ps1"])
        self.held(w)
        kept = json.loads(w.git._held_files_path(APP).read_text())
        self.assertEqual(sorted(kept), ["6235", "6236"])
        w.fake.prs[(APP, 6236)]["state"] = "closed"
        self.assertEqual(self.held(w)["owed"], [6235])
        self.assertEqual(sorted(json.loads(w.git._held_files_path(APP).read_text())), ["6235"])

    def test_a_kept_list_for_another_head_is_not_used(self):
        """Kept files stand only for the head they were read at: a pull
        request pushed again, to a held file this time, owes its card."""
        w = self.world()
        self.add(w, 6235, "claude/a", ["docs/x.md"])
        self.assertEqual(self.held(w)["owed"], [])
        w.fake.prs[(APP, 6235)]["head"]["sha"] = f"{7:040x}"
        w.fake.pr_files[(APP, 6235)] = ["docs/x.md", "scripts/vps/gate/Gate.ps1"]
        self.assertEqual(self.held(w)["owed"], [6235])

    def test_a_codex_sessions_held_change_owes_a_card(self):
        """7 Dec 2026, Patrick's A on q-8078-codex-box-prs: Thornswood #8078,
        Codex's change to a file a verb runs, opened with his sign-in from
        codex/7468-windhelm-throne-camera, was skipped as a hands-off lane's
        and got no card. Its box change now waits for his card; the other
        lanes stay hands off."""
        w = self.world()
        sha = self.add(w, 8078, "codex/7468-windhelm-throne-camera", ["scripts/deploy/Deploy-Docs.ps1"])
        self.add(w, 8079, "codex/7469-other", ["game/gamemode/trade.ts"])        # holds nothing
        self.add(w, 8080, "anvil/7470-gate", ["scripts/deploy/Deploy-Docs.ps1"])  # a Grok lane's
        out = self.held(w)
        self.assertEqual([h["number"] for h in out["held"]], [8078])
        self.assertEqual(out["held"][0]["whose"], "codex session")
        self.assertEqual(out["held"][0]["release_link"], f"merge:{APP}@{sha}#8078")
        self.assertEqual(out["owed"], [8078])

    def test_each_held_head_shows_its_card_on_the_pull_request(self):
        """TWHermesAgents #214: the card lives only on the VM, so nobody else
        could tell #6235's missing card from one waiting on Patrick. One
        comment per head says where its card stands, edited as that moves."""
        w = self.world()
        sha = self.add(w, 6259, "claude/project-thread-2m64g9", ["scripts/vps/gate/verbs.json"])
        link = f"merge:{APP}@{sha}#6259"
        self.assertEqual(self.held(w)["owed"], [6259])
        owed = w.fake.comments[(APP, 6259)]
        self.assertEqual(len(owed), 1)
        self.assertIn(f"This head, {sha[:7]}, changes what merges only on Patrick's yes, and no Main card stands",
                      owed[0]["body"])
        w.standing[link] = {"decision_id": "dec_cardfor6259abc", "state": "asked"}
        out = self.held(w)
        self.assertEqual(out["held"][0]["shown"], "asked")
        notes = w.fake.comments[(APP, 6259)]
        self.assertEqual(len(notes), 1)
        self.assertIn(f"A Main card for this head, {sha[:7]}, waits for Patrick", notes[0]["body"])
        self.assertIn(f"<!-- tw:main-card:{sha} -->", notes[0]["body"])
        self.assertNotIn("dec_", notes[0]["body"], "a public comment names no card id")
        self.assertEqual(notes[0]["user"]["login"], "thornswood-bramble[bot]")
        self.held(w)
        self.assertEqual(len(w.fake.comments[(APP, 6259)]), 1, "said once per head")
        w.standing[link] = {"decision_id": "dec_cardfor6259abc", "state": "authorized"}
        self.held(w)
        notes = w.fake.comments[(APP, 6259)]
        self.assertEqual(len(notes), 1, "the same comment, edited")
        self.assertIn(f"Patrick authorized this head, {sha[:7]}", notes[0]["body"])
        # A held head is queued once green, never put on auto-merge (#267).
        self.assertIn("merge queue", notes[0]["body"])
        self.assertNotIn("auto-merge", notes[0]["body"])
        # Reported done at auto-merge on, his yes still stands for that head.
        w.standing[link] = {"decision_id": "dec_cardfor6259abc", "state": "used"}
        out = self.held(w)
        self.assertEqual((out["owed"], out["held"][0]["shown"]), ([], "used"))
        self.assertEqual(len(w.fake.comments[(APP, 6259)]), 1, "the authorized note stands as it is")
        # A new head gets its own comment.
        new = "7c90618b58c26e082d06291a2bd49320f788d597"
        w.fake.prs[(APP, 6259)]["head"]["sha"] = new
        w.standing[f"merge:{APP}@{new}#6259"] = {"decision_id": "dec_cardfor6259new", "state": "asked"}
        self.held(w)
        self.assertEqual(len(w.fake.comments[(APP, 6259)]), 2)

    def test_a_sweep_with_nothing_new_reads_no_notes_or_timelines(self):
        """13 Dec 2026: with a note for owed heads (#298) and a timeline read
        for each authorized one, held for Thornswood wrote its notes from
        18:36:18 to 18:38:40 UTC, past the 120 s its caller waits; Bramble got
        no list of owed heads and opened no Main card. A note already shown at
        a head is not read again, across a restart too, and a timeline is read
        only for a green authorized head about to go in the queue."""
        w = self.world()
        w.fake.merge_queues.add((APP, "main"))
        for n in range(8400, 8410):
            self.add(w, n, f"claude/t{n}", ["scripts/vps/gate/verbs.json"])
        sha = self.add(w, 8429, "claude/project-thread-bows", ["scripts/vps/gate/verbs.json"])
        self.authorize(w, 8429, sha)

        def reads(what):
            return len([c for c in w.fake.calls if c[0] == "GET" and c[1].split("?")[0].endswith(what)])

        out = self.held(w)
        self.assertEqual(out["owed"], list(range(8400, 8410)))
        self.assertEqual(reads("/timeline"), 0, "a head not green yet needs no timeline")
        notes = reads("/comments")
        self.assertTrue(notes)
        again = self.held(w)
        self.assertEqual(again["owed"], out["owed"])
        self.assertEqual([h["shown"] for h in again["held"]], [h["shown"] for h in out["held"]])
        self.assertEqual(reads("/comments"), notes, "notes GitHub already shows are not read again")
        w2 = World(db=w.db, fake=w.fake, root=w.root)
        w2.standing, w2.yeses, w2.mains = w.standing, w.yeses, w.mains
        w2.git.held("hermes", {"bot": "bramble", "repo": APP})
        self.assertEqual(reads("/comments"), notes, "nor after a restart")
        # A note whose words move is read and edited, once.
        self.green(w, sha)
        self.held(w)
        self.assertEqual(reads("/timeline"), 2, "how often it was dropped, and whether it was closed since his yes")
        self.assertIn("It is in the merge queue at this head.", w.fake.comments[(APP, 8429)][0]["body"])
        self.assertEqual(len(w.fake.comments[(APP, 8429)]), 1)

    def test_a_threads_green_held_head_gets_its_card_from_the_sweep(self):
        """13 Dec 2026: Bramble's turns opened Main cards for #8403, #8875 and
        five more, and none for #8459, #8442, #8420 or #8904, which stayed
        owed on every sweep; why each turn passed them by was kept only on
        the VM. A thread's head needs no review of Bramble's, so the sweep
        opens its card once its required checks passed, and says so."""
        w = self.world()
        sha = self.add(w, 8904, "claude/8902-promote-group", [".github/workflows/promote-on-dev.yml"])
        out = self.held(w)
        self.assertEqual(out["owed"], [8904], "not green yet: no card asked of him for a red head")
        self.assertEqual(w.opened, [])
        self.assertIn("Its Main card opens once its required checks pass here: 'Launcher builds' has not run",
                      w.fake.comments[(APP, 8904)][0]["body"])
        self.green(w, sha)
        out = self.held(w)
        self.assertEqual(out["owed"], [])
        self.assertEqual(out["held"][0]["card"], {"decision_id": "dec_held0", "state": "asked", "opened": True})
        card = w.opened[0]
        self.assertEqual((card["bot"], card["kind"], card["risk"], card["recommendation"]),
                         ("bramble", "main", "high", "authorize"))
        self.assertEqual(card["links"], [{"kind": "release", "ref": f"merge:{APP}@{sha}#8904"}])
        self.assertIn(sha, card["scope_of_yes"])
        self.assertIn(".github/workflows/promote-on-dev.yml", card["body"])
        self.assertEqual([o["key"] for o in card["options"]], ["authorize", "not_now"])
        notes = w.fake.comments[(APP, 8904)]
        self.assertEqual(len(notes), 1)
        self.assertIn(f"A Main card for this head, {sha[:7]}, waits for Patrick", notes[0]["body"])
        self.held(w)
        self.assertEqual(len(w.opened), 1, "one card a head")

    def test_a_bots_held_head_waits_for_bramble_s_review_and_card(self):
        w = self.world()
        sha = self.add(w, 6260, "rift/4517-help", [".github/workflows/build-pr.yml"],
                       author="thornswood-workers[bot]")
        self.green(w, sha)
        self.assertEqual(self.held(w)["owed"], [6260])
        self.assertEqual(w.opened, [], "a Bot's head gets its card once Bramble's review stands")

    def test_a_head_patrick_turned_down_is_not_asked_again(self):
        w = self.world()
        sha = self.add(w, 8459, "claude/project-thread-arejuw-queue-pick", [".github/workflows/merge-queue.yml"])
        self.green(w, sha)
        link = f"merge:{APP}@{sha}#8459"
        w.last[link] = {"decision_id": "dec_no8459", "status": "resolved", "option": "not_now",
                        "label": "Not now", "answered_at": "2026-12-13T19:00:00Z"}
        out = self.held(w)
        self.assertEqual((out["owed"], out["declined"]), ([], [8459]))
        self.assertEqual(w.opened, [])
        self.assertIn('Patrick answered "Not now" on the Main card for this head', w.fake.comments[(APP, 8459)][0]["body"])
        self.assertNotIn("dec_", w.fake.comments[(APP, 8459)][0]["body"])
        # A yes that expired is asked again: he wanted it merged.
        w.last[link] = {"decision_id": "dec_yes8459", "status": "resolved", "option": "authorize",
                        "label": "Authorize", "answered_at": "2026-12-10T19:00:00Z"}
        out = self.held(w)
        self.assertEqual((out["owed"], out.get("declined")), ([], None))
        self.assertEqual(len(w.opened), 1)

    def authorize(self, w: World, number: int, sha: str) -> str:
        did = f"dec_mergecard{number}a"
        w.mains[did] = {"decision_id": did, "for": "merge", "repo": APP, "commit": sha, "pr": number, "revision": 1,
                        "option": "authorize", "answered_at": w.policy.clock().isoformat(), "restored": False}
        w.standing[f"merge:{APP}@{sha}#{number}"] = {"decision_id": did, "state": "authorized"}
        return did

    def green(self, w: World, sha: str) -> None:
        for name in w.CHECKS[APP]:
            w.fake.add_check(APP, sha, name)

    def test_an_authorized_green_head_is_queued_by_the_sweep_itself(self):
        """TWHermesAgents #296: Thornswood #8429 was authorized at e944ebd,
        green there from 7 Dec 2026, clean with main and listed with its yes
        on every sweep to 10 Dec, and nothing queued it: the queueing waited
        on Bramble's turn calling tw_git merge, and why that turn skipped it
        was kept only on the VM. The sweep queues it, and its note says where
        it stands, so a cloud thread reads it off GitHub."""
        w = self.world()
        w.fake.merge_queues.add((APP, "main"))
        sha = self.add(w, 8429, "claude/project-thread-bows", ["scripts/vps/gate/verbs.json"])
        self.authorize(w, 8429, sha)
        out = self.held(w)
        self.assertFalse(out["held"][0]["queue"]["queued"])
        self.assertEqual(w.fake.queued, [], "no check has run there yet")
        note = w.fake.comments[(APP, 8429)][0]["body"]
        self.assertIn("It waits for its required checks here: 'Launcher builds' has not run", note)
        w.fake.add_check(APP, sha, "Launcher builds")
        w.fake.add_check(APP, sha, "Build check result", conclusion="failure")
        self.held(w)
        self.assertEqual(w.fake.queued, [], "red is never queued")
        self.assertIn("'Build check result' is failure", w.fake.comments[(APP, 8429)][0]["body"])
        w.fake.add_check(APP, sha, "Build check result")
        out = self.held(w)
        self.assertTrue(out["held"][0]["queue"]["queued"])
        self.assertEqual(w.fake.queued, [(APP, 8429, sha)])
        self.assertEqual(w.fake.auto_merged, [], "a held head never goes on auto-merge")
        notes = w.fake.comments[(APP, 8429)]
        self.assertEqual(len(notes), 1, "the one note, edited")
        self.assertIn("It is in the merge queue at this head.", notes[0]["body"])
        self.assertNotIn("dec_", notes[0]["body"])
        self.held(w)
        self.assertEqual(len(w.fake.queued), 1, "a queued head is not asked for again")

    def seen_queued(self, w: World, number: int) -> None:
        """A sweep read this head while it was in the queue, so its note says his yes."""
        w.fake.prs[(APP, number)]["in_queue"] = True
        self.held(w)
        self.assertIn("Patrick authorized this head", w.fake.comments[(APP, number)][0]["body"])
        w.fake.prs[(APP, number)]["in_queue"] = False

    def test_a_head_the_queue_dropped_goes_back_once_main_moved(self):
        """10 Dec 2026: the queue dropped Thornswood #8403 at 0fdd6a3 at
        10:26 UTC on test-6477's line endings on Windows (#8560); main took
        the fix (#8552) at 14:45, and nothing put it back."""
        w = self.world()
        w.fake.merge_queues.add((APP, "main"))
        sha = self.add(w, 8403, "claude/project-thread-8403", ["scripts/vps/gate/verbs.json"])
        self.authorize(w, 8403, sha)
        self.green(w, sha)
        self.seen_queued(w, 8403)
        w.fake.timelines[(APP, 8403)] = [
            {"event": "committed", "sha": sha},
            {"event": "added_to_merge_queue", "actor": {"login": "thornswood-bramble[bot]"},
             "created_at": "2026-12-10T08:57:29Z"},
            {"event": "removed_from_merge_queue", "actor": {"login": "github-merge-queue[bot]"},
             "created_at": "2026-12-10T10:26:34Z"}]
        w.fake.branch_moved[(APP, "main")] = "2026-12-10T10:20:00Z"
        out = self.held(w)
        self.assertEqual(w.fake.queued, [], "on the same main it would build the same tree")
        self.assertIn("The merge queue took it out at this head on 10 Dec at 3:26 AM Mountain. main has not moved",
                      w.fake.comments[(APP, 8403)][0]["body"])
        self.assertFalse(out["held"][0]["queue"]["queued"])
        w.fake.branch_moved[(APP, "main")] = "2026-12-10T14:45:00Z"
        self.assertTrue(self.held(w)["held"][0]["queue"]["queued"])
        self.assertEqual(w.fake.queued, [(APP, 8403, sha)])
        # 21 Dec 2026: main moved when a queue merge landed, not when the
        # queue made its commit. Thornswood #9132, dropped at 23:11, stayed
        # out while main's head 90c0383 (made 22:07, landed 07:09) moved it.
        w = self.world()
        w.fake.merge_queues.add((APP, "main"))
        sha = self.add(w, 9132, "claude/project-thread-9132", ["scripts/vps/gate/verbs.json"])
        self.authorize(w, 9132, sha)
        self.green(w, sha)
        w.fake.timelines[(APP, 9132)] = [
            {"event": "committed", "sha": sha},
            {"event": "removed_from_merge_queue", "actor": {"login": "github-merge-queue[bot]"},
             "created_at": "2026-12-20T23:11:27Z"}]
        w.fake.branch_moved[(APP, "main")] = "2026-12-21T07:09:21Z"
        w.fake.branch_committed[(APP, "main")] = "2026-12-20T22:07:29Z"
        self.assertTrue(self.held(w)["held"][0]["queue"]["queued"], "main moved at 07:09, after the drop")
        self.assertEqual(w.fake.queued, [(APP, 9132, sha)])
        # A drop at an older head is not one at this head.
        w = self.world()
        w.fake.merge_queues.add((APP, "main"))
        sha = self.add(w, 8434, "claude/project-thread-8434", ["scripts/vps/gate/verbs.json"])
        self.authorize(w, 8434, sha)
        self.green(w, sha)
        w.fake.timelines[(APP, 8434)] = [
            {"event": "committed", "sha": "b" * 40},
            {"event": "removed_from_merge_queue", "actor": {"login": "EvilPatrick06"},
             "created_at": "2026-12-10T09:21:30Z"},
            {"event": "committed", "sha": sha}]
        self.held(w)
        self.assertEqual(w.fake.queued, [(APP, 8434, sha)])

    def dropped(self, w: World, number: int, sha: str, *drops: tuple[str, list[str]]) -> None:
        """The queue's drops of this head, an hour apart: (the base it was built on, the files its failures name)."""
        line = w.fake.timelines[(APP, number)] = [{"event": "committed", "sha": sha}]
        w.fake.queue_runs.clear()
        for n, (base, files) in enumerate(drops):
            line += [{"event": "added_to_merge_queue", "actor": {"login": "thornswood-bramble[bot]"},
                      "created_at": f"2026-12-22T0{n}:10:00Z"},
                     {"event": "removed_from_merge_queue", "actor": {"login": "github-merge-queue[bot]"},
                      "created_at": f"2026-12-22T0{n}:30:00Z"}]
            branch = f"gh-readonly-queue/main/pr-{number}-{base * 40}"
            w.fake.queue_runs += [
                {"id": 10 * n + 1, "head_branch": branch, "created_at": f"2026-12-22T0{n}:15:00Z", "conclusion": "failure"},
                {"id": 10 * n + 2, "head_branch": f"gh-readonly-queue/main/pr-7-{base * 40}",
                 "created_at": f"2026-12-22T0{n}:20:00Z", "conclusion": "failure"}]
            w.fake.run_jobs[10 * n + 1] = [{"id": 100 + n, "conclusion": "failure",
                                              "completed_at": f"2026-12-22T0{n}:20:00Z"}, {"id": 200 + n, "conclusion": "success"}]
            w.fake.run_jobs[10 * n + 2] = [{"id": 300 + n, "conclusion": "failure"}]
            w.fake.annotations[100 + n] = [{"annotation_level": "failure", "path": ".github"},
                                           {"annotation_level": "warning", "path": "tests/test-other.ps1"}] + [
                {"annotation_level": "failure", "path": f} for f in files]
            w.fake.annotations[200 + n] = w.fake.annotations[300 + n] = [
                {"annotation_level": "failure", "path": "tests/test-not-ours.js"}]
        w.fake.branch_moved[(APP, "main")] = f"2026-12-22T0{len(drops)}:00:00Z"

    def test_the_drop_is_held_to_the_commit_its_build_stood_on(self):
        """The queue drops a head a second after the pull request ahead of it
        landed (Thornswood #10750, 29 Dec 2026: main moved at 1:06:26 PM UTC,
        the drop came at 1:06:27), so which came first says nothing."""
        for says, tip, moved, back in (
                ("main landed on the build's own base after the drop", "a", "2026-12-22T00:30:01Z", False),
                ("main never was at the build's base", "b", "2026-12-22T00:29:00Z", True)):
            with self.subTest(says):
                w = self.world()
                w.fake.merge_queues.add((APP, "main"))
                sha = self.add(w, 8161, "claude/project-thread-8161", ["scripts/vps/gate/verbs.json"])
                self.authorize(w, 8161, sha)
                self.green(w, sha)
                self.seen_queued(w, 8161)
                self.dropped(w, 8161, sha, ("a", ["tests/test-same.ps1"]))
                w.fake.branch_at[(APP, "main")] = tip * 40
                w.fake.branch_moved[(APP, "main")] = moved
                for _ in range(2):
                    self.held(w)
                    self.assertEqual(w.fake.queued, [(APP, 8161, sha)] if back else [])
                    w.fake.queue_runs.clear()  # read once for each drop

    def test_a_build_that_began_before_the_note_said_yes_does_not_hold_the_head(self):
        """TWHermesAgents #296: Thornswood #10750 was put in the queue by hand
        at 1:01:31 PM UTC on 29 Dec 2026, Queue-Hold.js read no note at
        1:02:12, held wrote it at 1:02:57 and the queue dropped the head at
        1:06:27, with main still at the commit that build stood on."""
        for says, noted, back in (("the note came after its check failed", "2026-12-22T00:21:00+00:00", True),
                                  ("no sweep had read it, so it had no note", None, True),
                                  ("the note was there", "2026-12-22T00:14:00+00:00", False)):
            with self.subTest(says):
                w = self.world()
                w.fake.merge_queues.add((APP, "main"))
                sha = self.add(w, 8162, "claude/project-thread-8162", ["scripts/vps/gate/verbs.json"])
                self.authorize(w, 8162, sha)
                self.green(w, sha)
                if noted:
                    w.git.rules.clock = lambda at=noted: datetime.fromisoformat(at)
                    self.seen_queued(w, 8162)
                self.dropped(w, 8162, sha, ("a", []))
                w.fake.branch_at[(APP, "main")] = "a" * 40
                w.fake.branch_moved[(APP, "main")] = "2026-12-22T00:29:59Z"
                self.held(w)
                self.assertEqual(w.fake.queued, [(APP, 8162, sha)] if back else [])
                if back:
                    # A second drop, of a build that read the note, holds it.
                    w.git.rules.clock = lambda at=noted: datetime.fromisoformat(at or "2026-12-22T00:31:00+00:00")
                    w.fake.prs[(APP, 8162)]["in_queue"] = False
                    self.dropped(w, 8162, sha, ("a", []), ("a", []))
                    self.held(w)
                    self.assertEqual(len(w.fake.queued), 1)

    def test_a_head_that_fails_the_same_thing_on_two_bases_waits_on_its_owner(self):
        """TWHermesAgents #327: such a head went back after every merge."""
        same, other = "tests/test-same.ps1", "tests/test-first.ps1"
        for says, drops, back in (
                ("once: the base may be at fault", [("a", [same])], True),
                ("the same harness on two bases", [("a", [other, same]), ("b", [same])], False),
                ("another harness each time", [("a", [other]), ("b", [same])], True),
                ("the same base both times", [("a", [same]), ("a", [same])], True),
                ("nothing named", [("a", []), ("b", [])], True),
                ("only the last two count", [("a", [same]), ("b", [other]), ("c", [same])], True)):
            with self.subTest(says):
                w = self.world()
                w.fake.merge_queues.add((APP, "main"))
                sha = self.add(w, 8160, "claude/project-thread-8160", ["scripts/vps/gate/verbs.json"])
                self.authorize(w, 8160, sha)
                self.green(w, sha)
                self.dropped(w, 8160, sha, *drops)
                self.held(w)
                self.assertEqual(w.fake.queued, [(APP, 8160, sha)] if back else [])
                if back:
                    continue
                note = w.fake.comments[(APP, 8160)][0]["body"]
                self.assertIn(f"`{same}` failed both times, on two states of main", note)
                self.assertIn("waits on its owner", note)
                self.assertNotIn(other, note)
                # Read once for each drop: the next sweep asks GitHub for no run again.
                w.fake.queue_runs.clear()
                self.held(w)
                self.assertEqual((w.fake.queued, w.fake.comments[(APP, 8160)][0]["body"]), ([], note))
                # Somebody who put it back is not undone.
                w.fake.prs[(APP, 8160)]["in_queue"] = True
                self.held(w)
                self.assertTrue(w.fake.prs[(APP, 8160)]["in_queue"])
                # And a new head starts over.
                w.fake.prs[(APP, 8160)].update(in_queue=False, head={**w.fake.prs[(APP, 8160)]["head"], "sha": "d" * 40})
                w.fake.timelines[(APP, 8160)].append({"event": "committed", "sha": "d" * 40})
                self.authorize(w, 8160, "d" * 40)
                self.green(w, "d" * 40)
                self.held(w)
                self.assertEqual(w.fake.queued, [(APP, 8160, "d" * 40)])

    def test_a_persons_dequeue_stands_and_bramble_s_own_does_not(self):
        """TWHermesAgents #275: Patrick emptied the queue on 29 Nov 2026 to
        freeze main for the wipe, and the sweep put #7606 back. Bramble's own
        dequeue of a head with no yes then is no reason to keep it out once
        he says yes to it."""
        w = self.world()
        w.fake.merge_queues.add((APP, "main"))
        sha = self.add(w, 7606, "claude/project-thread-7606", ["scripts/vps/gate/verbs.json"])
        self.authorize(w, 7606, sha)
        self.green(w, sha)
        w.fake.branch_moved[(APP, "main")] = "2026-12-01T00:00:00Z"
        w.fake.timelines[(APP, 7606)] = [
            {"event": "committed", "sha": sha},
            {"event": "removed_from_merge_queue", "actor": {"login": "EvilPatrick06"},
             "created_at": "2026-11-29T21:00:55Z"}]
        self.held(w)
        self.assertEqual(w.fake.queued, [])
        self.assertIn("EvilPatrick06 took it out of the merge queue at this head on 29 Nov at 2:00 PM Mountain",
                      w.fake.comments[(APP, 7606)][0]["body"])
        w.fake.timelines[(APP, 7606)].append(
            {"event": "removed_from_merge_queue", "actor": {"login": "thornswood-bramble[bot]"},
             "created_at": "2026-11-29T21:30:00Z"})
        self.held(w)
        self.assertEqual(w.fake.queued, [(APP, 7606, sha)])

    def test_a_dequeue_holds_only_the_head_that_was_queued(self):
        """TWHermesAgents #338: Thornswood #9841's 291911e was made at 20:56,
        its older head left the queue at 21:05:32, and it was pushed at
        21:05:51. GitHub's timeline has the commit first, so Bramble read the
        removal as one of 291911e and kept it out."""
        old, person, queue = "93b1b15d" * 5, "EvilPatrick06", "github-merge-queue[bot]"
        made, pushed = "2026-12-22T18:26:57Z", "2026-12-22T21:05:51Z"
        for says, by, at, record, back in (
                ("a person took the older head out", person, "2026-12-22T21:05:32Z", True, True),
                ("the queue dropped the older head", queue, "2026-12-22T21:05:32Z", True, True),
                ("a person took this head out", person, "2026-12-22T21:30:00Z", True, False),
                ("the queue dropped this head, and main stands", queue, "2026-12-22T21:30:00Z", True, False),
                ("no push record: a person's dequeue is not read past", person, "2026-12-22T21:05:32Z", False, False)):
            with self.subTest(says):
                w = self.world()
                w.fake.merge_queues.add((APP, "main"))
                w.fake.branch_moved[(APP, "main")] = "2026-12-22T20:00:00Z"
                sha = self.add(w, 9841, "claude/office", ["scripts/vps/gate/verbs.json"])
                self.authorize(w, 9841, sha)
                self.green(w, sha)
                self.seen_queued(w, 9841)
                w.fake.pushes[(APP, "claude/office")] = [
                    {"after": sha, "timestamp": pushed, "activity_type": "push"},
                    {"after": old, "timestamp": made, "activity_type": "branch_creation"}] if record else []
                w.fake.timelines[(APP, 9841)] = [
                    {"event": "committed", "sha": old},
                    {"event": "added_to_merge_queue", "actor": {"login": "thornswood-bramble[bot]"},
                     "created_at": "2026-12-22T19:02:03Z"},
                    {"event": "committed", "sha": sha},
                    {"event": "removed_from_merge_queue", "actor": {"login": by}, "created_at": at}]
                self.held(w)
                self.assertEqual(w.fake.queued, [(APP, 9841, sha)] if back else [])
                if not back:
                    self.assertIn("took it out", w.fake.comments[(APP, 9841)][0]["body"])

    def test_a_new_head_comes_off_auto_merge_until_its_own_card(self):
        """Thornswood #7186, 27 Nov 2026: Bramble put it on auto-merge at
        d803d7d on Patrick's yes, a thread pushed cf780e0 to it with its own
        sign-in 19 s later, and GitHub left auto-merge on, so the queue would
        have merged a box change he never saw."""
        w = self.world()
        old = self.add(w, 7186, "claude/project-thread-9zelrc-6879", ["scripts/vps/gate/Gate.ps1",
                                                                        "scripts/vps/gate/verbs.json"])
        w.standing[f"merge:{APP}@{old}#7186"] = {"decision_id": "dec_cardfor7186old", "state": "authorized"}
        pr = w.fake.prs[(APP, 7186)]
        # In the queue at the head he authorized it stays: GitHub takes no
        # push to a queued branch.
        pr.update(in_queue=True, auto_merge={"enabled_at": "2026-11-27T04:27:20Z", "merge_method": "merge"})
        out = self.held(w)
        self.assertNotIn("taken_off", out["held"][0], "his yes stands for this head")
        self.assertEqual((w.fake.auto_merge_off, w.fake.dequeued), ([], []))
        pr["in_queue"] = False
        new = "cf780e0439635a85011b5f2d01940b7381bc8130"
        pr["head"]["sha"] = new
        out = self.held(w)
        self.assertEqual(out["owed"], [7186])
        self.assertEqual(out["held"][0]["taken_off"], f"off auto-merge at {new[:12]}, which has no authorize of Patrick's")
        self.assertEqual(w.fake.auto_merge_off, [(APP, 7186, new)])
        self.assertIsNone(pr["auto_merge"])
        self.assertNotIn("taken_off", self.held(w)["held"][0], "once off, nothing more is done")
        self.assertEqual(len(w.fake.auto_merge_off), 1)
        # A card asked for the new head is not his yes either, and a head in
        # the queue comes out of it as well.
        w.standing[f"merge:{APP}@{new}#7186"] = {"decision_id": "dec_cardfor7186new", "state": "asked"}
        pr.update(in_queue=True, auto_merge={"enabled_at": "2026-11-27T04:40:00Z", "merge_method": "merge"})
        out = self.held(w)
        self.assertEqual(out["held"][0]["taken_off"],
                         f"out of the merge queue and off auto-merge at {new[:12]}, which has no authorize of Patrick's")
        self.assertEqual(w.fake.dequeued, [(APP, 7186, new)])
        self.assertFalse(pr["in_queue"])
        # His yes for the new head does not leave it on auto-merge either:
        # auto-merge would carry the next push into the queue unseen
        # (TWHermesAgents #267). Bramble queues that head once it is green.
        w.standing[f"merge:{APP}@{new}#7186"] = {"decision_id": "dec_cardfor7186new", "state": "authorized"}
        pr["auto_merge"] = {"enabled_at": "2026-11-27T04:50:00Z", "merge_method": "merge"}
        self.assertEqual(self.held(w)["held"][0]["taken_off"],
                         f"off auto-merge at {new[:12]}, which Patrick authorized: it joins the merge queue at that "
                         "head once its checks passed, so a new push cannot ride auto-merge in")
        self.assertIsNone(pr["auto_merge"])
        self.assertEqual(w.fake.dequeued, [(APP, 7186, new)], "nothing more came out of the queue")

    def test_a_draft_in_the_queue_comes_out_and_owes_no_card(self):
        """Thornswood #7101, 29 Nov 2026: the queue took bf3f08c, which had
        no yes of Patrick's, at 18:55 UTC; its thread made it a draft at
        18:58, and it stayed in the queue while this sweep skipped drafts."""
        w = self.world()
        sha = self.add(w, 7101, "claude/project-thread-9zelrc", [".github/workflows/nightly.yml"], draft=True)
        self.add(w, 6278, "claude/draft", ["scripts/vps/gate/Gate.ps1"], draft=True)  # neither: left alone
        w.fake.prs[(APP, 7101)].update(in_queue=True,
                                        auto_merge={"enabled_at": "2026-11-27T06:14:51Z", "merge_method": "merge"})
        out = self.held(w)
        self.assertEqual((out["held"], out["owed"]), ([], []), "a draft owes no card")
        self.assertEqual(out["drafts_taken_off"], [{
            "number": 7101, "head": sha,
            "taken_off": f"out of the merge queue and off auto-merge at {sha[:12]}, which has no authorize of Patrick's"}])
        self.assertEqual((w.fake.dequeued, w.fake.auto_merge_off), ([(APP, 7101, sha)], [(APP, 7101, sha)]))
        self.assertNotIn("drafts_taken_off", self.held(w), "once out, nothing more is done")

    def test_an_unseen_head_on_auto_merge_says_why_it_was_not_taken_off(self):
        w = self.world()
        self.add(w, 7186, "claude/project-thread-9zelrc-6879", ["scripts/vps/gate/Gate.ps1"])
        w.fake.prs[(APP, 7186)]["auto_merge"] = {"enabled_at": "2026-11-27T04:27:20Z", "merge_method": "merge"}
        w.fake.refuse_auto_merge_off = True
        self.assertIn("not taken off: GitHub refused auto-merge-off", self.held(w)["held"][0]["taken_off"])
        w = self.world()
        w.git.policy.data["executor"] = "patrick"
        self.add(w, 7186, "claude/project-thread-9zelrc-6879", ["scripts/vps/gate/Gate.ps1"])
        w.fake.prs[(APP, 7186)]["auto_merge"] = {"enabled_at": "2026-11-27T04:27:20Z", "merge_method": "merge"}
        self.assertEqual(self.held(w)["held"][0]["taken_off"], "not taken off: until the cutover the Bots write nothing")
        self.assertEqual(w.fake.auto_merge_off, [])

    def test_before_the_cutover_nothing_is_written(self):
        w = self.world()
        w.git.policy.data["executor"] = "patrick"
        sha = self.add(w, 6259, "claude/project-thread-2m64g9", ["scripts/vps/gate/verbs.json"])
        w.standing[f"merge:{APP}@{sha}#6259"] = {"decision_id": "dec_cardfor6259abc", "state": "asked"}
        self.assertIn("not written", self.held(w)["held"][0]["shown"])
        self.assertEqual(w.fake.comments.get((APP, 6259), []), [])

    def test_a_new_head_owes_a_new_card(self):
        w = self.world()
        old = self.add(w, 6235, "claude/project-thread-xmjtoz", ["scripts/vps/gate/verbs.json"])
        w.standing[f"merge:{APP}@{old}#6235"] = {"decision_id": "dec_cardfor6235abc", "state": "asked"}
        w.fake.prs[(APP, 6235)]["head"]["sha"] = "7c90618b58c26e082d06291a2bd49320f788d597"
        self.assertEqual(self.held(w)["owed"], [6235])

    def test_ops_and_the_fork_are_read_against_their_own_paths(self):
        w = self.world()
        self.add(w, 358, "claude/ops-workflow", [".github/workflows/git-ref.yml"], repo=OPS)
        self.add(w, 359, "claude/ops-notes", ["ops/status.md"], repo=OPS)
        self.assertEqual(self.held(w, OPS)["owed"], [358])
        w.fake.add_pr(FORK, 160, head_ref="claude/fork-ci", head_sha="e" * 40, base="thornswood/engine-changes",
                      files=[".github/workflows/thornswood-pr-windows.yml"], author="EvilPatrick06")
        self.assertEqual(self.held(w, FORK)["owed"], [160])

    def test_a_file_list_github_cut_short_is_named_not_passed(self):
        w = self.world()
        self.add(w, 6235, "claude/big", ["scripts/vps/gate/verbs.json"])
        w.fake.prs[(APP, 6235)]["changed_files"] = 5000
        out = self.held(w)
        self.assertEqual(out["held"], [])
        self.assertEqual([u["number"] for u in out["unread"]], [6235])

    def test_only_bramble_reads_it(self):
        w = self.world()
        with self.assertRaises(Refused) as e:
            self.held(w, bot="sprocket")
        self.assertIn("only Bramble", str(e.exception))


class Overnight(unittest.TestCase):
    """21 Dec 2026, 8:20 PM Mountain: Patrick approved every held pull request
    of his own sessions until the morning (policy merge.standing_yes)."""

    VERBS = "scripts/vps/gate/verbs.json"
    IN = datetime(2026, 12, 22, 4, 0, tzinfo=timezone.utc)
    AFTER = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
    # Thornswood's scripts/dev/Queue-Hold.js, CARD_SAYS.
    CARD_SAYS = re.compile(r"Patrick authorized this head|Patrick's yes for [0-9a-f]+ carries to this head")

    world, add, held = Held.world, Held.add, Held.held

    def night(self, at: datetime = IN) -> World:
        w = self.world()
        w.git.policy.data["merge"]["standing_yes"] = {
            "said_at": "2026-12-22T03:20:31+00:00", "until": "2026-12-22T15:00:00+00:00",
            "words": "please pause the need for Hermes taps and approve them all on yuor own I approve them right now "
                     "all of them", "branches": ["claude/", "codex/"]}
        w.fake.merge_queues.add((APP, "main"))
        w.git.rules.clock = lambda: at
        return w

    def green(self, w: World, sha: str, repo: str = APP) -> None:
        for name in w.CHECKS[repo]:
            w.fake.add_check(repo, sha, name)

    def note(self, w: World, number: int) -> str:
        return w.fake.comments[(APP, number)][-1]["body"]

    def queued(self, w: World, number: int) -> bool:
        return bool(w.fake.prs[(APP, number)].get("in_queue"))

    def test_a_green_head_of_his_own_session_is_queued_with_no_card(self):
        for branch in ("claude/bot-pass-lock-outside", "codex/box-change"):
            with self.subTest(branch):
                w = self.night()
                sha = self.add(w, 9806, branch, [self.VERBS])
                self.green(w, sha)
                out = self.held(w)
                self.assertTrue(self.queued(w, 9806))
                self.assertEqual((w.opened, out["owed"], out["held"][0]["shown"]), ([], [], "standing"))
                self.assertEqual(w.fake.auto_merged, [])
                note = self.note(w, 9806)
                self.assertRegex(note, self.CARD_SAYS, "Queue-Hold.js reads it as authorized")
                self.assertIn(f"<!-- tw:main-card:{sha} -->", note)
                for said in ("overnight window, not by a tap", "on 21 Dec at 8:20 PM Mountain",
                             "pause the need for Hermes taps", "on 22 Dec at 8:00 AM Mountain"):
                    self.assertIn(said, note)
                self.held(w)
                self.assertEqual(len(w.fake.comments[(APP, 9806)]), 1)
                self.assertTrue(self.queued(w, 9806), "and it stays there on the next sweep")

    def test_a_head_that_waits_on_a_card_already_needs_no_tap(self):
        w = self.night()
        sha = self.add(w, 9806, "claude/x", [self.VERBS])
        self.green(w, sha)
        w.standing[f"merge:{APP}@{sha}#9806"] = {"decision_id": "dec_asked9806", "state": "asked"}
        out = self.held(w)
        self.assertTrue(self.queued(w, 9806))
        self.assertEqual(out["held"][0]["card"], {"decision_id": "dec_asked9806", "state": "standing"})

    def test_a_red_or_unfinished_head_is_not_queued_and_never_reads_as_authorized(self):
        w = self.night()
        sha = self.add(w, 9806, "claude/x", [self.VERBS])
        for conclusion in (None, "failure"):
            with self.subTest(conclusion):
                if conclusion:
                    for name in w.CHECKS[APP]:
                        w.fake.add_check(APP, sha, name, conclusion=conclusion)
                out = self.held(w)
                self.assertFalse(self.queued(w, 9806))
                self.assertEqual((w.opened, out["owed"], out["held"][0]["shown"]), ([], [], "covered"))
                self.assertNotRegex(self.note(w, 9806), self.CARD_SAYS)

    def test_nobody_elses_pull_request_is_covered(self):
        w = self.night()
        rows = {1: dict(branch="rift/4517-help", author="thornswood-workers[bot]"),
                2: dict(branch="dependabot/x", author="dependabot[bot]"),
                3: dict(branch="claude/theirs", author="WiccanDjinn"),
                4: dict(branch="claude/stranger", author="somebody-else"),
                5: dict(branch="claude/draft", draft=True)}
        for n, kw in rows.items():
            self.green(w, self.add(w, n, files=[self.VERBS], **kw))
        out = self.held(w)
        self.assertEqual([n for n in rows if self.queued(w, n)], [])
        self.assertNotIn("standing", [h["shown"] for h in out["held"]])
        self.assertIn(1, out["owed"], "a Bot's still owes its card")
        for n in rows:
            with self.subTest(n), self.assertRaises(Refused):
                w.merge(sha=f"{n:040x}", number=n, repo=APP)

    def test_outside_work_in_a_sessions_pull_request_is_not_covered(self):
        w = self.night()
        sha = self.add(w, 9806, "claude/x", [self.VERBS])
        self.green(w, sha)
        w.fake.prs[(APP, 9806)]["labels"] = [{"name": "outside work"}]
        w.fake.pr_commits[(APP, 9806)] = [{"sha": sha, "author": {"login": "EvilPatrick06"}, "commit": {
            "author": {"name": "Patrick", "email": "187923600+EvilPatrick06@users.noreply.github.com"},
            "message": "x\n\nCo-authored-by: Rahul <1+rahul05ranjan@users.noreply.github.com>"}}]
        for by_thread in (False, True):
            with self.subTest(by_thread=by_thread):
                w.fake.prs[(APP, 9806)]["in_queue"] = by_thread
                self.held(w)
                self.assertFalse(self.queued(w, 9806), "one a thread queued itself comes out again")
                self.assertNotRegex(self.note(w, 9806), self.CARD_SAYS)

    def test_a_head_its_thread_queued_itself_stays(self):
        w = self.night()
        sha = self.add(w, 9806, "claude/x", [self.VERBS])
        self.green(w, sha)
        w.fake.prs[(APP, 9806)]["in_queue"] = True
        out = self.held(w)
        self.assertTrue(self.queued(w, 9806))
        self.assertNotIn("taken_off", out["held"][0])
        self.assertRegex(self.note(w, 9806), self.CARD_SAYS)

    def test_one_on_auto_merge_is_queued_and_off_auto_merge(self):
        w = self.night()
        sha = self.add(w, 9806, "claude/x", [self.VERBS])
        self.green(w, sha)
        w.fake.prs[(APP, 9806)]["auto_merge"] = {"enabled_at": "2026-12-22T03:00:00Z"}
        self.held(w)
        self.assertTrue(self.queued(w, 9806))
        self.assertFalse(w.fake.prs[(APP, 9806)].get("auto_merge"))

    def test_a_head_he_said_not_now_to_stays_out(self):
        w = self.night()
        sha = self.add(w, 9806, "claude/x", [self.VERBS])
        self.green(w, sha)
        w.last[f"merge:{APP}@{sha}#9806"] = {"decision_id": "dec_no", "status": "resolved", "option": "not_now",
                                             "label": "Not now"}
        out = self.held(w)
        self.assertEqual((out["declined"], self.queued(w, 9806)), ([9806], False))
        with self.assertRaises(Refused) as e:
            w.merge(sha=sha, number=9806, repo=APP)
        self.assertIn("Not now", str(e.exception))
        self.assertFalse(self.queued(w, 9806))

    def test_it_ends_at_eight_by_itself(self):
        w = self.night(self.AFTER)
        sha = self.add(w, 9806, "claude/x", [self.VERBS])
        self.green(w, sha)
        with self.assertRaises(Refused):
            w.merge(sha=sha, number=9806, repo=APP)
        self.held(w)
        self.assertFalse(self.queued(w, 9806))
        self.assertEqual(len(w.opened), 1, "a card is asked, as before")

    def test_a_head_queued_in_time_stays_after_it_ends_and_owes_a_card_once_dropped(self):
        w = self.night()
        sha = self.add(w, 9806, "claude/x", [self.VERBS])
        self.green(w, sha)
        self.held(w)
        w.git.rules.clock = lambda: self.AFTER
        out = self.held(w)
        self.assertTrue(self.queued(w, 9806))
        self.assertEqual((w.opened, out["held"][0]["shown"]), ([], "standing"))
        w.fake.prs[(APP, 9806)]["in_queue"] = False
        self.held(w)
        self.assertFalse(self.queued(w, 9806))
        self.assertEqual(len(w.opened), 1)
        self.assertNotRegex(self.note(w, 9806), self.CARD_SAYS)

    def test_a_new_head_after_it_ends_owes_a_card(self):
        w = self.night()
        self.green(w, self.add(w, 9806, "claude/x", [self.VERBS]))
        self.held(w)
        w.git.rules.clock = lambda: self.AFTER
        new = "b" * 40
        w.fake.prs[(APP, 9806)]["head"]["sha"] = new
        self.green(w, new)
        self.held(w)
        self.assertFalse(self.queued(w, 9806), "even when the queue still holds it")
        self.assertEqual(len(w.opened), 1)

    def test_a_sweep_that_read_no_mark_leaves_the_queued_head_in(self):
        """22 Dec 2026, 2:25 to 2:28 AM Mountain (#319): seven heads were
        queued, the next sweep read no mark for them, its merge was refused
        as "already done", and it took all seven out again."""
        w = self.night()
        sha = self.add(w, 9849, "claude/x", [self.VERBS])
        self.green(w, sha)
        self.held(w)
        w.git._held_files_path(APP).unlink()
        out = self.held(w)
        self.assertTrue(self.queued(w, 9849))
        self.assertEqual((out["held"][0]["shown"], w.opened), ("standing", []))
        self.assertNotIn("taken_off", out["held"][0])
        self.assertRegex(self.note(w, 9849), self.CARD_SAYS)
        self.assertEqual(len(w.fake.queued), 1, "GitHub was asked once")
        w.git.rules.clock = lambda: self.AFTER
        self.held(w)
        self.assertTrue(self.queued(w, 9849), "and it is marked again")

    def test_another_write_in_flight_takes_no_queued_head_out(self):
        w = self.night()
        sha = self.add(w, 9849, "claude/x", [self.VERBS])
        self.green(w, sha)
        w.fake.prs[(APP, 9849)]["in_queue"] = True
        w.git._card_note = lambda *a, **kw: ("standing", None)
        w.ask("op_begin", {"bot": "bramble", "task": "7", "action": "comment", "repo": OPS, "target": "issue/7",
                           "commit": ""})
        self.assertEqual(self.held(w)["held"][0]["card"]["state"], "standing")
        self.assertTrue(self.queued(w, 9849))

    def test_a_head_the_sweep_took_out_goes_back_in(self):
        w = self.night()
        sha = self.add(w, 9849, "claude/x", [self.VERBS])
        self.green(w, sha)
        self.held(w)
        w.fake.prs[(APP, 9849)]["in_queue"] = False
        w.git._held_files_path(APP).unlink()
        self.held(w)
        self.assertTrue(self.queued(w, 9849))
        self.assertEqual(len(w.fake.queued), 2)

    def test_a_note_goes_back_to_what_it_said_before(self):
        """22 Dec 2026: heads queued a second time kept the note of the drop
        between, since the same text was "already done", and Queue-Hold.js
        refuses a head whose note does not say authorized."""
        w = self.night()
        sha = self.add(w, 9849, "claude/x", [self.VERBS])
        self.green(w, sha)
        self.held(w)
        first = self.note(w, 9849)
        w.fake.prs[(APP, 9849)]["in_queue"] = False
        for name in w.CHECKS[APP]:
            w.fake.add_check(APP, sha, name, conclusion="failure")
        self.held(w)
        self.assertNotRegex(self.note(w, 9849), self.CARD_SAYS)
        self.green(w, sha)
        self.held(w)
        self.assertTrue(self.queued(w, 9849))
        self.assertEqual(self.note(w, 9849), first)
        self.assertEqual(len(w.fake.comments[(APP, 9849)]), 1)

    def test_a_head_that_conflicts_goes_back_to_its_owner_once(self):
        """22 Dec 2026: ten authorized heads that conflicted with main were
        asked for 690 to 790 times each (TWHermesAgents #325)."""
        for yes in ("standing", "card"):
            with self.subTest(yes):
                w = self.night()
                sha = self.add(w, 8465, "claude/x", [self.VERBS])
                self.green(w, sha)
                if yes == "card":
                    w.git.rules.clock = lambda: self.AFTER
                    w.standing[f"merge:{APP}@{sha}#8465"] = {"decision_id": "dec_tapped8465ab", "state": "authorized"}
                    w.git.merge = lambda caller, args: (w.fake.refused_queue.append(args["sha"]),
                                                        (_ for _ in ()).throw(Refused("422 merge conflicts")))[1]
                pr = w.fake.prs[(APP, 8465)]
                # GitHub has not worked it out yet, so its refusal says it.
                pr.update(conflicts=True, mergeable=None)
                for _ in range(3):
                    out = self.held(w)
                self.assertEqual(len(w.fake.refused_queue), 1, "asked for once, though GitHub has not said since")
                self.assertTrue(out["held"][0]["queue"]["conflict"])
                note = self.note(w, 8465)
                self.assertIn("It conflicts with main", note)
                self.assertIn("waits on its owner", note)
                self.assertNotIn("Bramble could not", note)
                pr["mergeable"] = False
                self.held(w)
                self.assertEqual((len(w.fake.refused_queue), self.note(w, 8465)), (1, note))
                self.assertEqual(len(w.fake.comments[(APP, 8465)]), 1)
                if yes == "card":
                    self.assertIn("Patrick authorized this head", note)
                    continue
                # Main's side of it changed: GitHub says it merges now.
                pr.update(conflicts=False, mergeable=True)
                self.held(w)
                self.assertTrue(self.queued(w, 8465))
                self.assertNotIn("conflicts", self.note(w, 8465))

    def test_a_new_head_does_not_carry_the_last_ones_conflict(self):
        w = self.night()
        sha = self.add(w, 8465, "claude/x", [self.VERBS])
        self.green(w, sha)
        pr = w.fake.prs[(APP, 8465)]
        pr.update(conflicts=True, mergeable=False)
        self.held(w)
        self.assertEqual(w.fake.refused_queue, [], "GitHub said so already, so it is not asked at all")
        pr["head"]["sha"] = new = "b" * 40
        pr.update(conflicts=False, mergeable=None)
        self.green(w, new)
        self.held(w)
        self.assertTrue(self.queued(w, 8465))

    def test_the_mark_is_kept_once_it_is_queued_not_at_the_sweeps_end(self):
        w = self.night()
        sha = self.add(w, 9849, "claude/x", [self.VERBS])
        self.green(w, sha)
        kept = []
        note = w.git._card_note

        def noting(*a, **kw):
            kept.append(w.git._read_held_files(APP).get("9849", {}).get("standing"))
            return note(*a, **kw)
        w.git._card_note = noting
        self.held(w)
        self.assertEqual(kept, [True])

    def test_a_sweep_cut_short_keeps_the_mark(self):
        w = self.night()
        sha = self.add(w, 9849, "claude/x", [self.VERBS])
        self.green(w, sha)
        self.held(w)
        ask = w.git.ask_decide

        def no_answer(op, args):
            if op == "main_standing":
                raise Refused("the broker is not answering")
            return ask(op, args)
        w.git.ask_decide = no_answer
        with self.assertRaises(Refused):
            self.held(w)
        w.git.ask_decide = ask
        w.git.rules.clock = lambda: self.AFTER
        self.held(w)
        self.assertTrue(self.queued(w, 9849))
        self.assertEqual(w.opened, [])

    def test_one_sweep_at_a_time_and_asks_meanwhile_share_the_next(self):
        w = self.night()
        started, go, runs = threading.Event(), threading.Event(), []

        def sweep(repo):
            runs.append(repo)
            if len(runs) == 1:
                started.set()
                go.wait(10)
            return {"sweep": len(runs)}
        w.git._held_sweep = sweep
        got = {}
        asks = [threading.Thread(target=lambda n=n: got.update({n: self.held(w)["sweep"]}), daemon=True)
                for n in range(4)]
        asks[0].start()
        self.assertTrue(started.wait(10))
        for t in asks[1:]:
            t.start()
        until = time.monotonic() + 10
        while time.monotonic() < until and sum(t.is_alive() for t in asks) and APP not in w.git._sweep_next:
            time.sleep(0.01)
        self.assertEqual(len(runs), 1, "nothing starts while one runs")
        go.set()
        for t in asks:
            t.join(10)
        self.assertEqual(got[0], 1)
        self.assertTrue(all(got[n] >= 2 for n in (1, 2, 3)), got)
        self.assertEqual(self.held(w)["sweep"], len(runs), "and the next ask gets a sweep of its own")

    def test_a_sweep_that_fails_ends_so_for_its_askers_and_not_for_the_next(self):
        w = self.night()
        say = [Refused("no"), {"ok": 1}]

        def sweep(repo):
            r = say.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        w.git._held_sweep = sweep
        with self.assertRaises(Refused):
            self.held(w)
        self.assertEqual(self.held(w), {"ok": 1})

    def test_a_yes_to_all_of_them_is_dated_and_with_an_end_at_most_a_day(self):
        data = policy().data
        window = {"said_at": "2026-12-22T03:20:31+00:00", "until": "2026-12-22T15:00:00+00:00", "words": "yes",
                  "branches": ["claude/"]}

        def load(standing):
            d = json.loads(json.dumps(data))
            d["merge"]["standing_yes"] = standing
            return Policy(d)
        for bad in ({"until": "2026-12-24T15:00:00+00:00"}, {"until": "2026-12-22T15:00:00"}, {"until": None},
                    {"until": "2026-12-21T15:00:00+00:00"}, {"words": " "}, {"said_at": "tonight"},
                    {"said_at": "2026-12-22T03:20:31"}, {"branches": []}, {"branches": ["wisp/"]},
                    {"branches": ["claude/", ""]}, {"branches": "claude/"}, {"branches": None}):
            with self.subTest(bad), self.assertRaises(PolicyError):
                load({**window, **bad})
        self.assertIsNotNone(load(window).standing_yes(self.IN))
        self.assertIsNone(load(window).standing_yes(self.AFTER))
        self.assertIsNone(load(None).standing_yes(self.IN))
        del window["until"]
        self.assertIsNotNone(load(window).standing_yes(datetime(2027, 12, 1, tzinfo=timezone.utc)))
        self.assertIsNone(load(window).standing_yes(datetime(2026, 12, 21, tzinfo=timezone.utc)), "not before he said it")


class ThreadsOwn(unittest.TestCase):
    """22 Dec 2026, 9:37 AM Mountain, Patrick: "for now on no Hermes taps for
    the work you and your threads do" (policy merge.standing_yes)."""

    VERBS, CARD_SAYS = Overnight.VERBS, Overnight.CARD_SAYS
    world, add, held = Held.world, Held.add, Held.held
    green, note, queued = Overnight.green, Overnight.note, Overnight.queued

    def day(self) -> World:
        w = self.world()
        w.fake.merge_queues.add((APP, "main"))
        w.git.rules.clock = lambda: datetime(2027, 3, 1, 18, 0, tzinfo=timezone.utc)
        return w

    @staticmethod
    def push(login: str | None, sha: str, kind: str = "push") -> dict:
        return {"after": sha, "activity_type": kind, "actor": {"login": login} if login else None}

    def test_a_threads_green_head_is_queued_with_no_card(self):
        w = self.day()
        sha = self.add(w, 9915, "claude/x", [self.VERBS])
        self.held(w)
        self.assertFalse(self.queued(w, 9915), "its checks have not passed")
        self.assertIn("so no card is opened for it", self.note(w, 9915))
        self.assertNotRegex(self.note(w, 9915), self.CARD_SAYS)
        self.green(w, sha)
        out = self.held(w)
        self.assertTrue(self.queued(w, 9915))
        self.assertEqual((w.opened, out["owed"], out["held"][0]["shown"]), ([], [], "standing"))
        note = self.note(w, 9915)
        self.assertRegex(note, self.CARD_SAYS, "Queue-Hold.js reads it as authorized")
        for said in ("he tapped nothing for it", "on 22 Dec at 9:37 AM Mountain",
                     "for now on no Hermes taps for the work you and your threads do", f"<!-- tw:main-card:{sha} -->"):
            self.assertIn(said, note)
        self.held(w)
        self.assertTrue(self.queued(w, 9915))
        self.assertEqual(len(w.fake.comments[(APP, 9915)]), 1)

    def test_one_a_thread_queued_itself_stays(self):
        """Thornswood #9915, 22 Dec 2026, 9:40 AM Mountain: taken out for a missing tap."""
        w = self.day()
        self.green(w, self.add(w, 9915, "claude/x", [self.VERBS]))
        w.fake.prs[(APP, 9915)]["in_queue"] = True
        self.assertNotIn("taken_off", self.held(w)["held"][0])
        self.assertTrue(self.queued(w, 9915))
        self.assertEqual(w.opened, [])

    def test_everybody_elses_still_waits_for_its_card(self):
        w = self.day()
        rows = {1: dict(branch="rift/4517-help", author="thornswood-workers[bot]"),
                2: dict(branch="dependabot/x", author="dependabot[bot]"),
                3: dict(branch="claude/theirs", author="WiccanDjinn"),
                4: dict(branch="claude/stranger", author="somebody-else"),
                5: dict(branch="claude/draft", draft=True),
                6: dict(branch="codex/box-change")}
        for n, kw in rows.items():
            self.green(w, self.add(w, n, files=[self.VERBS], **kw))
        out = self.held(w)
        self.assertEqual([n for n in rows if self.queued(w, n)], [])
        self.assertIn(1, out["owed"], "a Bot's still owes its card")
        self.assertEqual([o["links"][0]["ref"] for o in w.opened], [f"merge:{APP}@{6:040x}#6"], "and Codex's is asked")
        for n in rows:
            with self.subTest(n), self.assertRaises(Refused):
                w.merge(sha=f"{n:040x}", number=n, repo=APP)

    def test_the_timers_run_authorizes_a_threads_green_head_and_nothing_else(self):
        """tw-held asks as root with no turn of Bramble's (held_queue.py), and
        gets what Bramble gets: every other green head is neither queued nor
        noted as authorized, also one the queue dropped or somebody queued."""
        from thornswood_brokers import held_queue
        w = self.day()
        rows = {1: dict(branch="rift/4517-help", author="thornswood-workers[bot]"),
                2: dict(branch="dependabot/x", author="dependabot[bot]"),
                3: dict(branch="claude/theirs", author="WiccanDjinn"),
                4: dict(branch="claude/stranger", author="somebody-else"),
                5: dict(branch="claude/draft", draft=True),
                6: dict(branch="codex/box-change"),
                7: dict(branch="claude/pushed-by-another"),
                8: dict(branch="claude/red"),
                9: dict(branch="claude/ours")}
        shas = {n: self.add(w, n, files=[self.VERBS], **kw) for n, kw in rows.items()}
        for n, sha in shas.items():
            self.green(w, sha)
        w.fake.add_check(APP, shas[8], "Build check result", conclusion="failure")
        w.fake.pushes[(APP, "claude/pushed-by-another")] = [
            self.push("WiccanDjinn", shas[7]), self.push("EvilPatrick06", "a" * 40, "branch_creation")]
        ops, users = w.git.ops(), []

        def call(path, op, args, timeout):
            if op == "bot_turns":
                return {"bots": {"bramble": {"off": ""}}}
            fn, may = ops[op]
            users.append(may)
            return fn("root", args)
        for mine_put_in in (False, True):
            with self.subTest(put_in_the_queue_by_hand=mine_put_in):
                if mine_put_in:
                    for n in range(1, 9):
                        w.fake.prs[(APP, n)]["in_queue"] = True
                self.assertEqual(held_queue.held(policy(), call, lambda said: None), 0)
                # held leaves 3 (another person's) and 4 (outside work) alone, note included, so one
                # somebody queued by hand is Queue-Hold.js's to refuse.
                self.assertEqual([n for n in rows if self.queued(w, n)], [3, 4, 9] if mine_put_in else [9])
                self.assertFalse(w.fake.comments.get((APP, 3)) or w.fake.comments.get((APP, 4)))
                for n in range(1, 9):
                    for c in w.fake.comments.get((APP, n), []):
                        self.assertNotRegex(c["body"], self.CARD_SAYS, n)
                self.assertRegex(self.note(w, 9), self.CARD_SAYS)
        self.assertTrue(all("root" in may for may in users))

    def test_a_branch_somebody_else_pushed_to_is_not_a_threads(self):
        """The branch's name and the pull request's opener say nothing of who wrote what is in it."""
        me, sha = "EvilPatrick06", f"{9915:040x}"
        made = self.push(me, "a" * 40, "branch_creation")
        for says, pushes, own in (
                ("every push his sign-in's", [self.push(me, sha), made], True),
                ("the head pushed by another", [self.push("WiccanDjinn", sha), made], False),
                ("an earlier push by another", [self.push(me, sha), self.push("somebody-else", "c" * 40), made], False),
                ("a Bot's App made the branch",
                 [self.push(me, sha), self.push("thornswood-workers[bot]", "a" * 40, "branch_creation")], False),
                ("a push by nobody GitHub names", [self.push(None, sha), made], False),
                ("the record not at this head yet", [made], False),
                ("a record that does not reach the branch's making", [self.push(me, sha)] * 100, False),
                ("a branch made again after another's", [self.push(me, sha, "branch_creation"),
                                                         self.push("somebody-else", "0" * 40, "branch_deletion")], True),
                ("no record", [], False)):
            for by_thread in (False, True):
                with self.subTest(says, queued_by_thread=by_thread):
                    w = self.day()
                    self.green(w, self.add(w, 9915, "claude/x", [self.VERBS]))
                    w.fake.pushes[(APP, "claude/x")] = pushes
                    w.fake.prs[(APP, 9915)]["in_queue"] = by_thread
                    self.held(w)
                    self.assertEqual(self.queued(w, 9915), own)
                    self.assertEqual(len(w.opened), 0 if own else 1)
                    if not own:
                        self.assertNotRegex(self.note(w, 9915), self.CARD_SAYS)
                        with self.assertRaises(Refused):
                            w.merge(sha=sha, number=9915, repo=APP)

    def test_outside_work_in_a_threads_pull_request_asks(self):
        for labels, message in (([], "x\n\nCo-authored-by: Rahul <1+rahul05ranjan@users.noreply.github.com>"),
                                ([{"name": "outside work"}], "x")):
            with self.subTest(labels):
                w = self.day()
                sha = self.add(w, 9915, "claude/x", [self.VERBS])
                self.green(w, sha)
                w.fake.prs[(APP, 9915)]["labels"] = labels
                w.fake.pr_commits[(APP, 9915)] = [{"sha": sha, "author": {"login": "EvilPatrick06"}, "commit": {
                    "author": {"name": "Patrick", "email": "187923600+EvilPatrick06@users.noreply.github.com"},
                    "message": message}}]
                self.held(w)
                self.assertFalse(self.queued(w, 9915))
                self.assertEqual(len(w.opened), 1)

    def test_not_now_and_a_new_push_by_another_still_count(self):
        w = self.day()
        sha = self.add(w, 9915, "claude/x", [self.VERBS])
        self.green(w, sha)
        w.last[f"merge:{APP}@{sha}#9915"] = {"decision_id": "dec_no", "status": "resolved", "option": "not_now",
                                             "label": "Not now"}
        self.assertEqual(self.held(w)["declined"], [9915])
        self.assertFalse(self.queued(w, 9915))
        # What was read of one head is not carried to the next.
        new = "b" * 40
        w.fake.prs[(APP, 9915)]["head"]["sha"] = new
        w.fake.pushes[(APP, "claude/x")] = [self.push("WiccanDjinn", new), self.push("EvilPatrick06", sha, "branch_creation")]
        self.green(w, new)
        self.held(w)
        self.assertFalse(self.queued(w, 9915))
        self.assertEqual(len(w.opened), 1)

    def test_whose_it_is_is_read_once_for_each_head(self):
        w = self.day()
        self.add(w, 9915, "claude/x", [self.VERBS])
        self.held(w)
        read = lambda: len([c for c in w.fake.calls if c[1].endswith("/activity") or "/activity?" in c[1]])
        before = read()
        self.assertEqual(before, 1, sorted({c[1] for c in w.fake.calls}))
        self.held(w)
        self.assertEqual(read(), before)


class CarriedYes(unittest.TestCase):
    """29 Nov 2026: Patrick tapped Main cards for Thornswood #7101 three times
    and #7315 twice in one day. Each new head owed a new card, though the
    heads after his yes only merged main or fixed a harness: #7101's
    65d8efe, bf3f08c and c6b1092 change build-pr.yml, build.yml,
    engine-pin-forward.yml and nightly.yml from the same blobs to the same
    blobs. His yes at one head now stands for a later head that changes each
    held file exactly as the head he authorized did, main's own changes to
    that file set aside; any other change to a held file still owes its own
    card."""

    WF = ".github/workflows/build-pr.yml"

    def world(self) -> World:
        w = World()
        for name, raw in (("scripts/vps/gate/verbs.json", FIXTURES / "verbs.json"),
                          ("scripts/release/nexus-verbs.json", FIXTURES / "nexus-verbs.json")):
            w.fake.contents[(APP, "main", name)] = raw.read_bytes()
        self.work = Path(tempfile.mkdtemp())
        subprocess.run(["git", "clone", "-q", str(w.fake.remote(APP)), str(self.work)], check=True,
                       capture_output=True)
        git(self.work, "config", "user.email", "t@example.invalid")
        git(self.work, "config", "user.name", "t")
        return w

    def commit(self, branch: str, files: dict[str, str | None], message: str = "work") -> str:
        git(self.work, "checkout", "-q", branch)
        for path, text in files.items():
            f = self.work / path
            if text is None:
                f.unlink()
                continue
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text)
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", message)
        git(self.work, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
        return git(self.work, "rev-parse", "HEAD")

    def merge_main(self, branch: str) -> str:
        git(self.work, "fetch", "-q", "origin")
        git(self.work, "checkout", "-q", branch)
        git(self.work, "merge", "-q", "--no-edit", "origin/main")
        git(self.work, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
        return git(self.work, "rev-parse", "HEAD")

    def start(self, w: World, files: dict[str, str], number: int = 7101,
              branch: str = "claude/project-thread-9zelrc") -> tuple[str, str]:
        git(self.work, "checkout", "-q", "-b", branch, "origin/main")
        sha = self.commit(branch, files)
        w.fake.add_pr(APP, number, head_ref=branch, head_sha=sha, files=list(files), author="EvilPatrick06")
        return branch, sha

    def authorize(self, w: World, sha: str, number: int = 7101, did: str = "dec_mergecard7101a") -> str:
        w.mains[did] = {"decision_id": did, "for": "merge", "repo": APP, "commit": sha, "pr": number, "revision": 1,
                        "option": "authorize", "answered_at": w.policy.clock().isoformat(), "restored": False}
        w.standing[f"merge:{APP}@{sha}#{number}"] = {"decision_id": did, "state": "authorized"}
        w.yeses.setdefault((APP, number), []).insert(0, {"decision_id": did, "state": "authorized", "commit": sha})
        return did

    def move(self, w: World, number: int, sha: str, files: list[str]) -> None:
        w.fake.prs[(APP, number)]["head"]["sha"] = sha
        w.fake.pr_files[(APP, number)] = list(files)
        w.fake.prs[(APP, number)]["changed_files"] = len(files)

    def held(self, w: World) -> dict:
        return w.git.held("hermes", {"bot": "bramble", "repo": APP})

    def test_a_merge_of_main_and_a_fix_outside_held_files_carry_his_yes(self):
        w = self.world()
        branch, a = self.start(w, {self.WF: "on: pull_request\n", "game/gamemode/a.ts": "a\n"})
        did = self.authorize(w, a)
        # main moves on, in a file the pull request does not hold
        git(self.work, "checkout", "-q", "-B", "main", "origin/main")
        self.commit("main", {"docs/NEWS.md": "news\n"})
        b = self.merge_main(branch)
        self.move(w, 7101, b, [self.WF, "game/gamemode/a.ts"])
        out = self.held(w)
        self.assertEqual(out["owed"], [], "the same workflow change owes no new card")
        card = out["held"][0]["card"]
        self.assertEqual(card["state"], "authorized")
        self.assertEqual(card["carried_from"], {"decision_id": did, "head": a})
        self.assertEqual(out["held"][0]["shown"], "carried")
        notes = w.fake.comments[(APP, 7101)]
        self.assertIn(f"Patrick's yes for {a[:7]} carries to this head, {b[:7]}", notes[-1]["body"])
        self.assertNotIn("dec_", notes[-1]["body"], "a public comment names no card id")
        # His carried yes merges that head once green, through the queue.
        w.fake.merge_queues.add((APP, "main"))
        for name in w.CHECKS[APP]:
            w.fake.add_check(APP, b, name)
        self.assertTrue(w.merge(sha=b, number=7101, repo=APP, decision_id=card["decision_id"])["queued"])
        self.assertEqual(w.fake.auto_merged, [], "a held head never goes on auto-merge")
        # It is bound to that head only.
        with self.assertRaises(Refused) as e:
            w.merge(sha=a, number=7101, repo=APP, decision_id=card["decision_id"], task="merge-old")
        self.assertIn("head moved", str(e.exception))
        # A later fix outside the held files carries it again, from the head he saw.
        c = self.commit(branch, {"game/gamemode/a.ts": "a2\n"})
        self.move(w, 7101, c, [self.WF, "game/gamemode/a.ts"])
        w.fake.prs[(APP, 7101)]["in_queue"] = False
        out = self.held(w)
        self.assertEqual((out["owed"], out["held"][0]["card"]["carried_from"]["head"]), ([], a))
        # Asking again for the same head records nothing new.
        self.assertEqual(self.held(w)["held"][0]["card"]["decision_id"], out["held"][0]["card"]["decision_id"])

    def test_any_other_change_to_a_held_file_owes_a_new_card(self):
        w = self.world()
        branch, a = self.start(w, {self.WF: "on: pull_request\n"})
        self.authorize(w, a)
        b = self.commit(branch, {self.WF: "on: [pull_request, merge_group]\n"})
        self.move(w, 7101, b, [self.WF])
        out = self.held(w)
        self.assertEqual(out["owed"], [7101], "a new workflow change is a new card")
        self.assertIsNone(out["held"][0]["card"])

    def test_a_new_held_file_owes_a_new_card(self):
        w = self.world()
        branch, a = self.start(w, {self.WF: "on: pull_request\n"})
        self.authorize(w, a)
        b = self.commit(branch, {"scripts/vps/gate/Gate.ps1": "gate\n"})
        self.move(w, 7101, b, [self.WF, "scripts/vps/gate/Gate.ps1"])
        self.assertEqual(self.held(w)["owed"], [7101])

    def test_main_changing_the_same_held_file_owes_a_new_card(self):
        """#7101's 65d8efe after a310db7: main had changed nightly.yml under
        it, so the pull request's change to it was another change."""
        w = self.world()
        branch, a = self.start(w, {self.WF: "pr side\n"})
        self.authorize(w, a)
        git(self.work, "checkout", "-q", "-B", "main", "origin/main")
        self.commit("main", {".github/workflows/nightly.yml": "nightly\n", self.WF: "main side\n"})
        git(self.work, "checkout", "-q", branch)
        git(self.work, "fetch", "-q", "origin")
        subprocess.run(["git", "-C", str(self.work), "merge", "-q", "--no-edit", "origin/main"], capture_output=True)
        (self.work / self.WF).write_text("pr side\n")
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "--no-edit")
        git(self.work, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
        b = git(self.work, "rev-parse", "HEAD")
        self.move(w, 7101, b, [self.WF])
        self.assertEqual(self.held(w)["owed"], [7101], "the same text, but from main's new file")

    LIST = "scripts/vps/gate/Gate.ps1"  # a held file main has already

    def moved_main(self, w: World) -> tuple[str, str]:
        """A pull request with one line added to a held file main has, his yes
        at that head, and main then changing the same file elsewhere."""
        git(self.work, "checkout", "-q", "-B", "main", "origin/main")
        self.commit("main", {self.LIST: "".join(f"line {i}\n" for i in range(9))})
        branch, a = self.start(w, {self.LIST: "".join(f"line {i}\n" for i in range(9)) + "mine\n"})
        self.authorize(w, a)
        git(self.work, "checkout", "-q", "-B", "main", "origin/main")
        self.commit("main", {self.LIST: "main's\n" + "".join(f"line {i}\n" for i in range(9))})
        return branch, a

    def test_main_changing_the_held_file_under_an_unchanged_pull_request_carries(self):
        """21 Dec 2026: Thornswood #8427's e980444 merged main, which had
        changed Add-ContentRecords.py too, and changed not a line of its own;
        Patrick was asked again two hours after his yes for a9d2438."""
        w = self.world()
        branch, a = self.moved_main(w)
        b = self.merge_main(branch)
        self.move(w, 7101, b, [self.LIST])
        out = self.held(w)
        self.assertEqual(out["owed"], [])
        self.assertEqual(w.opened, [], "no card is opened")
        card = out["held"][0]["card"]
        self.assertEqual((card["state"], card["carried_from"]["head"]), ("authorized", a))
        d = w.policy._decision(card["decision_id"])
        self.assertEqual((d.commit, d.pr), (b, 7101))
        self.assertIn("the same lines as", d.notes[-1], "the record says how it was compared")
        w.fake.merge_queues.add((APP, "main"))
        for name in w.CHECKS[APP]:
            w.fake.add_check(APP, b, name)
        self.assertTrue(self.held(w)["held"][0]["queue"]["queued"], "and it joins the queue on that yes")

    def test_a_merge_of_main_that_also_changes_its_own_line_asks_again(self):
        w = self.world()
        branch, _ = self.moved_main(w)
        self.merge_main(branch)
        text = (self.work / self.LIST).read_text()
        for change in (text.replace("mine\n", "mine too\n"), text + "more\n", text.replace("line 4\n", ""),
                       text.replace("main's\n", ""), "mine\n" + text.replace("mine\n", "")):
            with self.subTest(change):
                b = self.commit(branch, {self.LIST: change})
                self.move(w, 7101, b, [self.LIST])
                out = self.held(w)
                self.assertEqual(out["owed"], [7101])
                self.assertIsNone(out["held"][0]["card"])

    def test_a_mode_change_or_a_link_asks_again(self):
        w = self.world()
        branch, _ = self.moved_main(w)
        self.merge_main(branch)
        (self.work / self.LIST).chmod(0o755)
        b = self.commit(branch, {})
        self.move(w, 7101, b, [self.LIST])
        self.assertEqual(self.held(w)["owed"], [7101], "now executable")
        text = (self.work / self.LIST).read_text()
        (self.work / self.LIST).unlink()
        (self.work / self.LIST).symlink_to(text.split("\n")[0])
        b = self.commit(branch, {})
        self.move(w, 7101, b, [self.LIST])
        self.assertEqual(self.held(w)["owed"], [7101], "now a link")

    def age(self, w: World, did: str) -> None:
        """His yes was given 30 days ago: long past what any other yes lives."""
        w.mains[did]["answered_at"] = (w.policy.clock() - timedelta(days=30)).isoformat()

    def queue_ready(self, w: World, sha: str) -> None:
        w.fake.merge_queues.add((APP, "main"))
        for name in w.CHECKS[APP]:
            w.fake.add_check(APP, sha, name)

    def test_an_old_yes_still_carries_and_queues(self):
        """Patrick's A on q-312-yes-until-merge, 21 Dec 2026: a merge yes
        lasts until the pull request merges, closes or changes."""
        w = self.world()
        branch, a = self.moved_main(w)
        self.age(w, "dec_mergecard7101a")
        b = self.merge_main(branch)
        self.move(w, 7101, b, [self.LIST])
        self.queue_ready(w, b)
        out = self.held(w)
        self.assertEqual((out["owed"], w.opened), ([], []))
        self.assertEqual(out["held"][0]["card"]["carried_from"]["head"], a)
        self.assertTrue(out["held"][0]["queue"]["queued"])

    def test_a_pull_request_closed_since_his_yes_owes_a_new_card(self):
        for carried in (False, True):
            with self.subTest(carried=carried):
                w = self.world()
                branch, sha = self.moved_main(w)
                did = "dec_mergecard7101a"
                self.age(w, did)
                closed = (w.policy.clock() - timedelta(days=2)).isoformat()
                w.fake.timelines[(APP, 7101)] = [{"event": "closed", "created_at": closed}, {"event": "reopened"}]
                if carried:
                    sha = self.merge_main(branch)
                    self.move(w, 7101, sha, [self.LIST])
                    did = self.held(w)["held"][0]["card"]["decision_id"]
                self.queue_ready(w, sha)
                with self.assertRaises(Refused) as e:
                    w.merge(sha=sha, number=7101, repo=APP, decision_id=did)
                self.assertIn("was closed since", str(e.exception))
                self.assertEqual((w.fake.queued, w.fake.auto_merged), ([], []))
                self.assertEqual(w.closed, [(APP, 7101, closed)], "the core is told")
                self.held(w)
                self.assertEqual(len(w.opened), 1, "and the sweep opens a new card for the head")

    def test_a_close_before_his_yes_ends_nothing(self):
        w = self.world()
        _, a = self.moved_main(w)
        w.fake.timelines[(APP, 7101)] = [
            {"event": "closed", "created_at": (w.policy.clock() - timedelta(days=2)).isoformat()}]
        self.queue_ready(w, a)
        self.assertTrue(w.merge(sha=a, number=7101, repo=APP, decision_id="dec_mergecard7101a")["queued"])

    def test_a_yes_a_later_card_ended_merges_nothing(self):
        w = self.world()
        _, a = self.moved_main(w)
        self.queue_ready(w, a)
        w.ended.add("dec_mergecard7101a")
        with self.assertRaises(Refused) as e:
            w.merge(sha=a, number=7101, repo=APP, decision_id="dec_mergecard7101a")
        self.assertIn("a later Main card", str(e.exception))
        self.assertEqual((w.fake.queued, w.fake.auto_merged), ([], []))

    def test_a_script_a_new_verb_runs_is_held_at_the_head_that_names_it(self):
        """A verb the pull request adds holds its script, though main's verb
        lists do not name it: a later change to that script is a new card."""
        w = self.world()
        verbs = json.loads((FIXTURES / "verbs.json").read_text())
        verbs["verbs"]["New-Thing"] = {"script": "scripts/ops/New-Thing.ps1", "timeoutMinutes": 5, "fixed": [],
                                       "params": {}}
        lists = {"scripts/vps/gate/verbs.json": json.dumps(verbs), "scripts/ops/New-Thing.ps1": "one\n"}
        branch, a = self.start(w, lists)
        self.authorize(w, a)
        b = self.commit(branch, {"scripts/ops/New-Thing.ps1": "two\n"})
        self.move(w, 7101, b, list(lists))
        self.assertEqual(self.held(w)["owed"], [7101])

    def test_a_used_or_missing_yes_carries_nothing(self):
        w = self.world()
        branch, a = self.start(w, {self.WF: "x\n"})
        b = self.commit(branch, {"game/gamemode/a.ts": "a\n"})
        self.move(w, 7101, b, [self.WF, "game/gamemode/a.ts"])
        self.assertEqual(self.held(w)["owed"], [7101], "no yes at all")
        did = self.authorize(w, a)
        w.git.rules.decisions._bring(did)
        d = w.policy._decision(did)
        d.used_at = w.policy.clock().isoformat()
        w.policy.db.execute("UPDATE decisions SET body=? WHERE id=?", (json.dumps(d.__dict__), did))
        w.policy.db.commit()
        self.assertEqual(self.held(w)["owed"], [7101], "a spent yes carries to nothing")


class AutoMerge(unittest.TestCase):
    """Patrick, 2 Nov 2026: "He shouldn't have to be merging to begin with".
    In Thornswood and the fork tw-git turns GitHub's auto-merge on for a Bot's
    pull request at its exact head, and GitHub merges once the checks the
    branch's rules require pass. Nothing waits for a yes from Patrick."""

    def test_a_bots_pr_goes_on_auto_merge_and_nothing_merges_directly(self):
        w = World()
        w.fake.merge_queues.add((APP, "main"))
        sha = w.green_pr(repo=APP, checks=False)
        out = w.merge(sha=sha, repo=APP)
        self.assertTrue(out["done"])
        self.assertTrue(out["auto_merge"])
        # The queue's own method applies, so none is sent.
        self.assertEqual(w.fake.auto_merged, [(APP, 42, sha, None)])
        self.assertEqual(w.fake.writes("PUT"), [], "no direct merge")
        self.assertEqual(w.fake.queued, [], "GitHub queues it once the checks pass, not tw-git")
        merge_tokens = [t for t in w.fake.tokens if t["permissions"].get("pull_requests") == "write"]
        self.assertEqual([t["installation"] for t in merge_tokens], ["177392923"])

    def test_the_fork_goes_on_auto_merge_with_a_merge_commit(self):
        w = World()
        sha = w.green_pr(repo=FORK, branch="wisp/77-equip-drop", checks=False)
        out = w.merge(sha=sha, repo=FORK)
        self.assertTrue(out["auto_merge"])
        self.assertEqual(w.fake.auto_merged, [(FORK, 42, sha, "MERGE")])

    def test_a_threads_pr_is_its_owners_to_put_on_auto_merge(self):
        w = World()
        sha = w.push("sprocket", "sprocket/3561-path-fence", {"a": "a\n"}, repo=APP)["sha"]
        w.fake.add_pr(APP, 42, head_ref="claude/5381-avalonia", head_sha=sha, files=["a"], author="EvilPatrick06")
        with self.assertRaises(Refused) as e:
            w.merge(sha=sha, repo=APP)
        self.assertIn("owner puts it on auto-merge", str(e.exception))
        self.assertEqual(w.fake.auto_merged, [])

    def test_rules_that_do_not_require_the_check_refuse(self):
        for rules in ([], ["Release note"]):
            w = World()
            w.fake.branch_rules[(APP, "main")] = rules
            sha = w.green_pr(repo=APP, checks=False)
            with self.assertRaises(Refused) as e:
                w.merge(sha=sha, repo=APP)
            self.assertIn("Build check result", str(e.exception))
            self.assertEqual(w.fake.auto_merged, [])

    def test_a_red_check_is_never_put_on_auto_merge(self):
        w = World()
        sha = w.green_pr(repo=APP, checks=False)
        w.fake.add_check(APP, sha, "Launcher builds", conclusion="failure")
        with self.assertRaises(Refused) as e:
            w.merge(sha=sha, repo=APP)
        self.assertIn("failure", str(e.exception))
        self.assertEqual(w.fake.auto_merged, [])

    def test_a_moved_head_and_a_worker_are_refused(self):
        w = World()
        sha = w.green_pr(repo=APP, checks=False)
        with self.assertRaises(Refused):
            w.merge(sha="d" * 40, repo=APP)
        with self.assertRaises(Refused):
            w.merge(bot="sprocket", sha=sha, repo=APP)
        self.assertEqual(w.fake.auto_merged, [])

    def test_a_lost_answer_is_read_back_not_sent_twice(self):
        w = World()
        sha = w.green_pr(repo=APP, checks=False)
        w.fake.lose_answer.add("auto_merge")
        with self.assertRaises(Refused) as e:
            w.merge(sha=sha, repo=APP)
        self.assertIn("read back", str(e.exception))
        w2 = w.restart()
        out = w2.merge(sha=sha, repo=APP)
        self.assertTrue(out["reconciled"])
        self.assertEqual(out["receipt"], {"auto_merge": True})
        self.assertEqual(len(w2.fake.auto_merged), 1)

    def test_a_new_head_takes_auto_merge_off_before_it_is_pushed(self):
        """Ops #272: GitHub leaves auto-merge on when a pusher with write access
        pushes again, so #5651 (9 Nov 2026) went into the merge queue at a
        head nobody had read. The push takes it off first, and the new head
        needs its own merge op."""
        w = World()
        sha = w.green_pr(repo=APP, checks=False)
        self.assertTrue(w.merge(sha=sha, repo=APP)["auto_merge"])
        new = w.push("sprocket", "sprocket/3561-path-fence", {"launcher/PathFence.cs": "fence 2\n"},
                     repo=APP, task="t-2")["sha"]
        self.assertNotEqual(new, sha)
        self.assertEqual(w.fake.auto_merge_off, [(APP, 42, sha)])
        self.assertIsNone(w.fake.prs[(APP, 42)]["auto_merge"])
        w.fake.prs[(APP, 42)]["head"]["sha"] = new
        for name in w.CHECKS[APP]:
            w.fake.add_check(APP, new, name)
        self.assertTrue(w.merge(sha=new, repo=APP)["auto_merge"])
        self.assertEqual([h for _, _, h, _ in w.fake.auto_merged], [sha, new])

    def test_a_push_whose_auto_merge_cannot_come_off_does_not_go(self):
        w = World()
        sha = w.green_pr(repo=APP, checks=False)
        w.merge(sha=sha, repo=APP)
        w.fake.refuse_auto_merge_off = True
        with self.assertRaises(Refused):
            w.push("sprocket", "sprocket/3561-path-fence", {"launcher/PathFence.cs": "fence 2\n"}, repo=APP, task="t-2")
        self.assertEqual(w.fake.ref(APP, "sprocket/3561-path-fence"), sha)
        self.assertTrue(w.fake.prs[(APP, 42)]["auto_merge"])

    def test_a_queued_pull_request_leaves_the_queue_before_its_new_head_goes_up(self):
        """12 Nov 2026, 12:10 PM Mountain: GitHub refused Sprocket's fix to
        #5905 because #5905 was in the merge queue at 69ac0d2."""
        w = World()
        w.fake.merge_queues.add((APP, "main"))
        sha = w.green_pr(repo=APP, checks=False)
        w.fake.prs[(APP, 42)]["in_queue"] = True
        new = w.push("sprocket", "sprocket/3561-path-fence", {"launcher/PathFence.cs": "fence 2\n"},
                     repo=APP, task="t-2")["sha"]
        self.assertEqual(w.fake.dequeued, [(APP, 42, sha)])
        self.assertFalse(w.fake.prs[(APP, 42)]["in_queue"])
        self.assertEqual(w.fake.ref(APP, "sprocket/3561-path-fence"), new)

    def test_a_push_whose_pull_request_cannot_leave_the_queue_does_not_go(self):
        w = World()
        w.fake.merge_queues.add((APP, "main"))
        sha = w.green_pr(repo=APP, checks=False)
        w.fake.prs[(APP, 42)]["in_queue"] = True
        w.fake.refuse_dequeue = True
        with self.assertRaises(Refused):
            w.push("sprocket", "sprocket/3561-path-fence", {"launcher/PathFence.cs": "fence 2\n"}, repo=APP, task="t-2")
        self.assertEqual(w.fake.ref(APP, "sprocket/3561-path-fence"), sha)
        self.assertTrue(w.fake.prs[(APP, 42)]["in_queue"])

    def test_a_workflow_merge_asks_for_the_workflows_permission_and_others_do_not(self):
        """Ops #313: #5916 (nightly.yml) and #5923 (test-tasks.yml) were
        refused by GitHub with Patrick's authorize in hand, 12 Nov 2026."""
        w = World()
        sha = w.green_pr(repo=APP, checks=False)
        w.merge(sha=sha, repo=APP)
        self.assertFalse([t for t in w.fake.tokens if t["permissions"].get("workflows")])

    def test_a_push_to_a_branch_without_auto_merge_turns_nothing_off(self):
        w = World()
        w.green_pr(repo=APP, checks=False)
        w.push("sprocket", "sprocket/3561-path-fence", {"launcher/PathFence.cs": "fence 2\n"}, repo=APP, task="t-2")
        self.assertEqual(w.fake.auto_merge_off, [])

    def test_auto_merge_github_took_off_goes_on_again_at_the_same_head(self):
        """Ops #272, 12 Nov 2026: #5856 left the merge queue on a red queue
        run, GitHub turned its auto-merge off at the same head 5b8162c, and
        the merge op there answered "already done"."""
        w = World()
        sha = w.green_pr(repo=APP, checks=False)
        self.assertTrue(w.merge(sha=sha, repo=APP)["auto_merge"])
        with self.assertRaises(Refused) as e:
            w.merge(sha=sha, repo=APP)
        self.assertIn("already done", str(e.exception))
        w.fake.prs[(APP, 42)]["auto_merge"] = None
        out = w.merge(sha=sha, repo=APP)
        self.assertTrue(out["auto_merge"], out)
        self.assertEqual(len(w.fake.auto_merged), 2)


class DeleteBranch(unittest.TestCase):
    """Ops #286: a Bot's branch with no pull request stayed for good
    (rift/4509-hide-weapon-recipes, 10 Nov 2026). Bramble deletes one at the
    head it read, and only a Bot's, with no open pull request."""

    def delete(self, w, **args):
        base = {"bot": "bramble", "repo": APP, "task": "4509", "branch": "rift/4509-hide-weapon-recipes"}
        return w.git.delete_branch("hermes", dict(base, **args))

    def test_bramble_deletes_a_bots_branch_with_no_pull_request(self):
        w = World()
        sha = w.push("rift", "rift/4509-hide-weapon-recipes", {"a": "a\n"})["sha"]
        out = self.delete(w, sha=sha)
        self.assertTrue(out["done"], out)
        self.assertIsNone(w.fake.ref(APP, "rift/4509-hide-weapon-recipes"))
        deletes = [t for t in w.fake.tokens if t["permissions"].get("contents") == "write"]
        self.assertTrue(deletes)

    def test_what_is_refused(self):
        w = World()
        sha = w.push("rift", "rift/4509-hide-weapon-recipes", {"a": "a\n"})["sha"]
        w.push("sprocket", "sprocket/3561-path-fence", {"b": "b\n"})
        w.fake.add_pr(APP, 42, head_ref="sprocket/3561-path-fence", head_sha=w.fake.ref(APP, "sprocket/3561-path-fence"),
                      files=["b"])
        for bad, why in (({"bot": "rift", "sha": sha}, "only Bramble"),
                         ({"sha": "e" * 40}, "read it again"),
                         ({}, "head you read"),
                         ({"branch": "main", "sha": sha}, "not a Bot's branch"),
                         ({"branch": "claude/5381-avalonia", "sha": sha}, "not a Bot's branch"),
                         ({"branch": "rift/9-gone", "sha": sha}, "has no branch"),
                         ({"branch": "sprocket/3561-path-fence", "sha": w.fake.ref(APP, "sprocket/3561-path-fence")},
                          "open pull request #42")):
            with self.subTest(bad=bad), self.assertRaises(Refused) as e:
                self.delete(w, **bad)
            self.assertIn(why, str(e.exception))
        self.assertEqual(w.fake.ref(APP, "rift/4509-hide-weapon-recipes"), sha)
        self.assertEqual(w.fake.writes("DELETE"), [])


class MirrorFetches(unittest.TestCase):
    """Ops #293, 11 Nov 2026: two fetches of one mirror moved the same refs
    under each other ("cannot lock ref 'refs/remotes/origin/main': is at
    472ffbd but expected f6ae996") and Echo's push failed before it was sent."""

    def test_two_fetches_of_one_mirror_never_overlap_and_both_finish(self):
        import threading
        import time
        w = World()
        real, active, most, lock = w.git._git, [0], [0], threading.Lock()

        def slow_git(path, *args, **kw):
            if args[:1] != ("fetch",):
                return real(path, *args, **kw)
            with lock:
                active[0] += 1
                most[0] = max(most[0], active[0])
            try:
                time.sleep(0.2)
                return real(path, *args, **kw)
            finally:
                with lock:
                    active[0] -= 1

        w.git._git = slow_git
        done, errors = [], []

        def fetch():
            try:
                done.append(w.git._mirror(APP, "workers"))
            except Exception as e:  # noqa: BLE001 - the test reports it
                errors.append(e)

        threads = [threading.Thread(target=fetch) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(errors, [])
        self.assertEqual(len(done), 3)
        self.assertEqual(most[0], 1, "a second fetch of the mirror started while one was running")


class TheScratchSweepsQuestions(unittest.TestCase):
    """What root's tw-sweep asks before it clears a Bot's scratch (scratch.py)."""

    def test_an_object_is_published_only_when_a_branch_on_github_holds_it(self):
        w = World()
        w.push("sprocket", "sprocket/1-a", {"a": "on GitHub\n"})
        name, sha = w.bundle("sprocket", "sprocket/2-b", {"b": "never pushed\n"})
        mirror = w.git._mirror(APP, "workers")
        w.git._git(mirror, "fetch", "-q", str(w.git._bundle("sprocket", name)), "+refs/heads/sprocket/2-b:refs/tw/in/x")
        ours, theirs = (w.git._git(mirror, "rev-parse", f"{ref}:{f}") for ref, f in
                        (("refs/remotes/origin/sprocket/1-a", "a"), ("refs/tw/in/x", "b")))
        head = w.git._git(mirror, "rev-parse", "refs/remotes/origin/sprocket/1-a")
        got = w.git.published_objects("root", {"objects": [ours, theirs, head, sha, "0" * 40]})
        self.assertEqual(got["published"], sorted([ours, head]))
        for bad in (None, ["abc"], [ours + "\n"], [7]):
            with self.assertRaises(Refused):
                w.git.published_objects("root", {"objects": bad})

    def test_a_closed_issue_counts_only_without_an_open_pull_request(self):
        w = World()
        for n in (11, 12, 13):
            w.fake.add_issue(APP, n)
        w.fake.issues[(APP, 11)]["state"] = w.fake.issues[(APP, 12)]["state"] = "closed"
        w.fake.add_pr(APP, 101, head_ref="sprocket/12-more", head_sha="a" * 40, files=["x"])
        self.assertEqual(w.git.closed_issues("root", {"numbers": [11, 12, 13, 999]}), {"closed": [11]})
        self.assertEqual(w.git.closed_issues("root", {"numbers": []}), {"closed": []})
        with self.assertRaises(Refused):
            w.git.closed_issues("root", {"numbers": ["11"]})


class PullRequestsAndIssues(unittest.TestCase):
    def test_a_worker_opens_a_pr_from_its_own_branch_once(self):
        w = World()
        w.push("sprocket", "sprocket/1-a", {"a": "a\n"})
        args = {"bot": "sprocket", "repo": APP, "task": "t-1", "head": "sprocket/1-a", "title": "Fence", "body": "b"}
        out = w.git.open_pr("hermes", args)
        self.assertTrue(out["done"])
        with self.assertRaises(Refused):
            w.git.open_pr("hermes", args)
        self.assertEqual(len(w.fake.writes("POST", "/pulls")), 1)

    def test_the_tool_names_every_ledger_event_tw_policy_takes(self):
        from thornswood_brokers.policy_service import LEDGER_EVENTS
        from thornswood_guard.brokers import TW_GIT_SCHEMA
        self.assertEqual(tuple(TW_GIT_SCHEMA["parameters"]["properties"]["event"]["enum"]), LEDGER_EVENTS)

    def test_a_second_pr_for_the_same_issue_is_refused_while_the_first_is_open(self):
        """8 Nov 2026: Bramble opened #5502 and #5503 for #5495 fifteen
        seconds apart, from two branches, and both merged."""
        w = World()
        w.push("sprocket", "sprocket/1-a", {"a": "a\n"})
        w.push("sprocket", "sprocket/1-b", {"b": "b\n"})
        w.push("sprocket", "sprocket/12-c", {"c": "c\n"})
        w.git.open_pr("hermes", {"bot": "sprocket", "repo": APP, "task": "t-1", "head": "sprocket/1-a", "title": "A"})
        with self.assertRaises(Refused) as e:
            w.git.open_pr("hermes", {"bot": "sprocket", "repo": APP, "task": "t-1", "head": "sprocket/1-b", "title": "B"})
        self.assertIn("already open for #1", str(e.exception))
        out = w.git.open_pr("hermes", {"bot": "sprocket", "repo": APP, "task": "t-12", "head": "sprocket/12-c",
                                       "title": "C"})
        self.assertTrue(out["done"], "issue 12 is not issue 1")
        first = next(p for p in w.fake.prs.values() if p["head"]["ref"] == "sprocket/1-a")
        first["state"] = "closed"
        out = w.git.open_pr("hermes", {"bot": "sprocket", "repo": APP, "task": "t-1", "head": "sprocket/1-b",
                                       "title": "B"})
        self.assertTrue(out["done"], "once the first is closed, a new one may open")

    def test_a_pr_from_another_bots_branch_is_refused(self):
        w = World()
        w.push("rift", "rift/1-a", {"a": "a\n"})
        with self.assertRaises(Refused):
            w.git.open_pr("hermes", {"bot": "sprocket", "repo": APP, "task": "t", "head": "rift/1-a", "title": "x"})

    def test_a_worker_comments_only_on_its_claimed_issue(self):
        w = World()
        w.fake.add_issue(APP, 3150, labels=["claimed: Sprocket"])
        w.fake.add_issue(APP, 3151, labels=["claimed: Rift"])
        out = w.git.comment("hermes", {"bot": "sprocket", "repo": APP, "task": "t", "number": 3150, "body": "Fixed."})
        self.assertTrue(out["done"])
        with self.assertRaises(Refused):
            w.git.comment("hermes", {"bot": "sprocket", "repo": APP, "task": "t", "number": 3151, "body": "Mine now."})

    def test_self_claimed_decision_uses_live_authority_and_preserves_the_worker_identity(self):
        from decisions_helpers import OPTIONS, World as DecisionWorld
        from thornswood_decisions.bots import BotRoute
        from thornswood_guard.brokers import BrokerRefused, DECIDE_OPS, tool_handler
        from thornswood_guard.owed_wake import _active

        github = World()
        decisions = DecisionWorld()
        self.addCleanup(decisions.close)
        route = BotRoute(decisions.path, "test", clock=decisions.clock)
        self.addCleanup(route.close)
        _, permitted = route.git_ops()["open_claim_question"]
        self.assertIn("tw-git", permitted)
        self.assertNotIn("hermes", permitted)
        github.git.ask_decide = lambda op, args: route.git_ops()[op][0]("tw-git", args)
        github.fake.add_issue(APP, 3150, labels=["claimed: Sprocket"])
        github.fake.add_issue(APP, 3151, labels=["claimed: Rift"])
        github.fake.add_issue(APP, 3152, labels=["claimed: Sprocket", "claimed: Rift"])
        github.fake.add_issue(APP, 3153, author="WiccanDjinn", labels=["claimed: Sprocket"])
        github.fake.add_issue(APP, 3154, labels=["claimed: Sprocket"])
        github.fake.issues[(APP, 3154)]["state"] = "closed"

        def ask(broker, op, args):
            try:
                if broker == "decide":
                    return route.ops()[op][0]("hermes", args)
                return github.git.ops()[op][0]("hermes", args)
            except Refused as error:
                raise BrokerRefused(str(error)) from error

        decide = tool_handler("decide", DECIDE_OPS, "sprocket", ask)
        args = {"op": "open_card", "bot": "rift", "kind": "question", "title": "Choose compatible format",
                "body": "Measured options.", "scope_of_yes": "Only this format.", "options": OPTIONS,
                "recommendation": "a"}
        for candidate in (f"{APP}#3151", f"{APP}#3152", f"{APP}#3153", f"{APP}#3154",
                          f"{APP.lower()}#3150", "3150"):
            with self.subTest(candidate=candidate):
                denied = json.loads(decide(dict(args, task=candidate, verified_claim=True)))
                self.assertFalse(denied["ok"])
        task = f"{APP}#3150"
        response = json.loads(decide(dict(args, task=task)))
        self.assertTrue(response["ok"], response)
        self.assertEqual((response["result"]["from"], response["result"]["task"]), ("sprocket", task))
        waiting = {c["task"] for c in route.ops()["my_cards"][0]("hermes", {"bot": "bramble"})
                   if c["status"] == "pending"}
        claim = {"number": 3150, "labels": [{"name": "claimed: Sprocket"}]}
        self.assertFalse(_active(APP, "sprocket", [claim], {}, waiting),
                         "the pending question parks only the claimed task")
        self.assertEqual(github.fake.writes(contains="/repos/"), [])

    def test_a_comment_on_a_pull_request_is_sent_with_pull_requests_write(self):
        # GitHub answers 403 to a comment on a pull request from a token with
        # issues write alone (Thornswood-Ops #220, 2 Nov 2026); the stand-in
        # does the same, so this fails with the issues-only token.
        w = World()
        w.green_pr(repo=APP)
        out = w.git.comment("hermes", {"bot": "sprocket", "repo": APP, "task": "t", "number": 42, "body": "Pushed the fix."})
        self.assertTrue(out["done"], out)
        self.assertEqual(w.fake.tokens[-1]["permissions"], {"pull_requests": "write", "metadata": "read"})

    def test_bramble_comments_on_a_robots_pull_request_and_cannot_edit_it(self):
        # Ops #281: the red-check note on Dependabot's #5708 and the pin
        # robot's #5715 was refused with "Bramble edits only its own pull requests".
        w = World()
        w.fake.add_pr(APP, 5708, head_ref="dependabot/nuget/launcher/x-1.2", head_sha="d" * 40, files=["a"],
                      author="dependabot[bot]")
        w.fake.add_pr(APP, 5715, head_ref="engine-pin/next", head_sha="c" * 40, files=["a"],
                      author="thornswood-pin-robot[bot]")
        for n in (5708, 5715):
            out = w.git.comment("hermes", {"bot": "bramble", "repo": APP, "task": "t", "number": n,
                                           "body": "Build check result is red."})
            self.assertTrue(out["done"], out)
            self.assertEqual(len(w.fake.comments[(APP, n)]), 1)
            with self.assertRaises(Refused):
                w.git.edit_pr("hermes", {"bot": "bramble", "repo": APP, "task": "t", "number": n, "title": "x"})
            with self.assertRaises(Refused):
                w.git.comment("hermes", {"bot": "wisp", "repo": APP, "task": "t", "number": n, "body": "x"})

    def test_draft_false_marks_a_draft_ready_for_review_and_is_read_back(self):
        # Ops #268: edit_pr took no draft field, so draft false with a body
        # changed the body, answered done, and the pull request stayed a
        # draft that merge then refused (Thornswood #5632, #5815 and others).
        w = World()
        w.fake.add_pr(APP, 5815, head_ref="sprocket/4409-x", head_sha="e" * 40, files=["a"], draft=True)
        out = w.git.edit_pr("hermes", {"bot": "sprocket", "repo": APP, "task": "t", "number": 5815,
                                       "draft": False, "body": "Closes #4409"})
        self.assertTrue(out["done"], out)
        self.assertFalse(w.fake.prs[(APP, 5815)]["draft"])
        self.assertEqual(w.fake.prs[(APP, 5815)]["body"], "Closes #4409")
        self.assertEqual(w.fake.drafted, [(APP, 5815, False)])
        # And back to a draft, alone.
        out = w.git.edit_pr("hermes", {"bot": "sprocket", "repo": APP, "task": "t", "number": 5815, "draft": True})
        self.assertTrue(out["done"], out)
        self.assertTrue(w.fake.prs[(APP, 5815)]["draft"])

    def test_an_edit_github_did_not_apply_is_not_answered_done(self):
        # GitHub answers the mutation and the pull request is still a draft:
        # the read-back sees it, so the edit is refused, never "done".
        w = World()
        w.fake.add_pr(APP, 5822, head_ref="sprocket/4431-x", head_sha="f" * 40, files=["a"], draft=True)
        real = w.fake._graphql
        w.fake._graphql = lambda body: (Response(200, {"data": {"markPullRequestReadyForReview": {
            "pullRequest": {"isDraft": True}}}}, {}) if "markPullRequestReadyForReview" in body["query"] else real(body))
        with self.assertRaises(Refused) as e:
            w.git.edit_pr("hermes", {"bot": "sprocket", "repo": APP, "task": "t", "number": 5822, "draft": False})
        self.assertIn("does not show it yet", str(e.exception))
        self.assertTrue(w.fake.prs[(APP, 5822)]["draft"])

    def test_an_edit_says_what_it_changes(self):
        w = World()
        w.fake.add_pr(APP, 5830, head_ref="sprocket/4500-x", head_sha="a" * 40, files=["a"])
        for bad in ({}, {"draft": "no"}):
            with self.subTest(bad=bad), self.assertRaises(Refused):
                w.git.edit_pr("hermes", dict({"bot": "sprocket", "repo": APP, "task": "t", "number": 5830}, **bad))

    def test_a_label_on_a_pull_request_is_sent_with_pull_requests_write(self):
        w = World()
        w.green_pr(repo=APP)
        out = w.git.label("hermes", {"bot": "sprocket", "repo": APP, "task": "t", "number": 42,
                                     "label": "claimed: Sprocket", "action": "add"})
        self.assertTrue(out["done"], out)
        self.assertEqual(w.fake.tokens[-1]["permissions"], {"pull_requests": "write", "metadata": "read"})

    def test_a_claim_that_came_off_goes_on_again(self):
        # Thornswood-Ops #280, 10 Nov 2026: "claimed: Wisp" on #4482 answered
        # "already done" from an older receipt while the issue showed no claim.
        w = World()
        w.fake.add_issue(APP, 4482, labels=["area: Gamemode"])
        args = {"bot": "bramble", "repo": APP, "task": "ThornswoodRP/Thornswood#4482", "number": 4482,
                "label": "claimed: Wisp"}
        self.assertTrue(w.git.label("hermes", dict(args, action="add"))["done"])
        self.assertTrue(w.git.label("hermes", dict(args, action="remove"))["done"])
        out = w.git.label("hermes", dict(args, action="add"))
        self.assertTrue(out["done"], out)
        self.assertNotIn("already", out)
        self.assertIn("claimed: Wisp", [l["name"] for l in w.fake.issues[(APP, 4482)]["labels"]])
        writes = len(w.fake.writes())
        again = w.git.label("hermes", dict(args, action="add"))
        self.assertTrue(again["done"] and again["already"], again)
        self.assertEqual(len(w.fake.writes()), writes, "a label already as asked needs no write")

    def test_a_bot_that_is_off_takes_no_new_claim_and_keeps_the_one_it_has(self):
        w = World()
        w.fake.add_issue(APP, 4482)
        w.fake.add_issue(APP, 4483, labels=["claimed: Wisp"])
        w.policy.bots_off("root", {"bots": ["wisp"], "why": "Patrick"})
        ask = {"bot": "wisp", "repo": APP, "task": "4482", "number": 4482, "label": "claimed: Wisp", "action": "add"}
        for bot in ("wisp", "bramble"):
            with self.assertRaisesRegex(Refused, "Wisp is off"):
                w.git.label("hermes", dict(ask, bot=bot))
        self.assertIsNone(w.git.board("hermes", {"bot": "wisp", "next_issue": True})["next_issue"])
        self.assertIn("claimed: Wisp", [l["name"] for l in w.fake.issues[(APP, 4483)]["labels"]])
        w.policy.bots_on("root", {"bots": ["wisp"]})
        self.assertTrue(w.git.label("hermes", ask)["done"])

    def test_an_issue_that_waits_on_an_open_issue_takes_no_claim(self):
        # 11 Nov 2026: #4482's claim came off at "Waits on Thornswood-Ops
        # #275", and went on again at 2:37 PM Mountain while #275 was open.
        w = World()
        w.fake.add_issue(APP, 4482, labels=["area: Gamemode"])
        w.fake.add_issue(OPS, 275)
        # The newest comment at 2:37 PM, as Bramble wrote it.
        w.fake.comments[(APP, 4482)] = [{"id": 1, "body": "Waits on Thornswood-Ops #275: the wording fix is made in "
                                                          "game/gamemode/*.ts."},
                                        {"id": 2, "body": "Measured on main 2b7694e: the Tireless sentence lives in "
                                                          "three places. The fix is one sentence in each place plus "
                                                          "the test-1385 lines, and it waits on Thornswood-Ops #275."}]
        args = {"bot": "bramble", "repo": APP, "task": "ThornswoodRP/Thornswood#4482", "number": 4482,
                "label": "claimed: Wisp", "action": "add"}
        with self.assertRaises(Refused) as e:
            w.git.label("hermes", args)
        self.assertIn("waits on ThornswoodRP/Thornswood-Ops#275", str(e.exception))
        self.assertEqual(w.fake.writes(contains="/labels"), [])
        w.fake.issues[(OPS, 275)]["state"] = "closed"
        self.assertTrue(w.git.label("hermes", args)["done"])
        self.assertIn("claimed: Wisp", [l["name"] for l in w.fake.issues[(APP, 4482)]["labels"]])

    def test_a_wait_holds_until_a_later_comment_says_it_is_over(self):
        # 12 Nov 2026, 3:20 PM Mountain: a known issue note went onto many
        # issues, and #4511 and #4507 showed as pickable with their waits
        # still open, since the wait was read from the newest comment alone
        # (Ops #327). A comment that says nothing about the wait leaves it.
        w = World()
        w.fake.add_issue(APP, 4482)
        w.fake.add_issue(APP, 4400)
        w.fake.comments[(APP, 4482)] = [{"id": 1, "body": "Waits on #4400."}]
        args = {"bot": "bramble", "repo": APP, "task": "t", "number": 4482, "label": "claimed: Wisp", "action": "add"}
        with self.assertRaises(Refused) as e:
            w.git.label("hermes", args)
        self.assertIn("ThornswoodRP/Thornswood#4400", str(e.exception))
        w.fake.comments[(APP, 4482)].append({"id": 2, "body": "Known issue: the forge window can open twice."})
        with self.assertRaises(Refused):
            w.git.label("hermes", args)
        w.fake.comments[(APP, 4482)].append({"id": 3, "body": "No longer waits on #4400: Patrick said go ahead "
                                                              "without it."})
        self.assertTrue(w.git.label("hermes", args)["done"])

    def test_the_newest_stated_wait_replaces_an_older_one(self):
        w = World()
        for n in (4482, 4400, 4401):
            w.fake.add_issue(APP, n)
        w.fake.issues[(APP, 4400)]["state"] = "closed"
        w.fake.comments[(APP, 4482)] = [{"id": 1, "body": "Waits on #4401."}, {"id": 2, "body": "Waits on #4400 now."},
                                        {"id": 3, "body": "A note."}]
        args = {"bot": "bramble", "repo": APP, "task": "t", "number": 4482, "label": "claimed: Wisp", "action": "add"}
        self.assertTrue(w.git.label("hermes", args)["done"], "#4400 closed, and the wait on #4401 was replaced")

    def test_a_wait_on_a_repo_tw_git_does_not_read_is_refused(self):
        w = World()
        w.fake.add_issue(APP, 4482)
        w.fake.comments[(APP, 4482)] = [{"id": 1, "body": "Waits on someone/else#3."}]
        with self.assertRaises(Refused) as e:
            w.git.label("hermes", {"bot": "bramble", "repo": APP, "task": "t", "number": 4482,
                                   "label": "claimed: Wisp", "action": "add"})
        self.assertIn("not a repo tw-git reads", str(e.exception))

    def test_a_comment_on_an_issue_keeps_issues_write(self):
        w = World()
        w.fake.add_issue(APP, 3150, labels=["claimed: Sprocket"])
        w.git.comment("hermes", {"bot": "sprocket", "repo": APP, "task": "t", "number": 3150, "body": "Fixed."})
        self.assertEqual(w.fake.tokens[-1]["permissions"], {"issues": "write", "metadata": "read"})

    def test_hands_off_issues_get_no_comment(self):
        w = World()
        w.fake.add_issue(APP, 3152, author="WiccanDjinn", assignees=["WiccanDjinn"], labels=["claimed: Sprocket"])
        with self.assertRaises(Refused):
            w.git.comment("hermes", {"bot": "sprocket", "repo": APP, "task": "t", "number": 3152, "body": "x"})

    def test_a_lost_comment_answer_is_found_by_its_marker(self):
        w = World()
        w.fake.add_issue(APP, 3150, labels=["claimed: Sprocket"])
        w.fake.lose_answer.add(f"POST /repos/{APP}/issues/3150/comments")
        args = {"bot": "sprocket", "repo": APP, "task": "t", "number": 3150, "body": "Fixed."}
        with self.assertRaises(Refused):
            w.git.comment("hermes", args)
        out = w.git.comment("hermes", args)
        self.assertTrue(out["reconciled"])
        self.assertEqual(len(w.fake.comments[(APP, 3150)]), 1)

    def test_any_bot_opens_a_plain_issue_unclaimed_once(self):
        # Patrick's answer on dec_zf92laU0xp8mvmyfa8C7pA, 2 Nov 2026: an answered card
        # with no issue needs one before its DECIDED.md line, and tw_git had no way to open it.
        w = World()
        args = {"bot": "bramble", "repo": APP, "task": "dec_x", "title": "Record the #5327 merge answer",
                "body": "Patrick answered the #5327 merge card.\n\nDone when DECIDED.md carries it.", "label": "enhancement"}
        out = w.git.open_issue("hermes", args)
        self.assertTrue(out["done"], out)
        issue = w.fake.issues[(APP, out["receipt"]["number"])]
        self.assertEqual(issue["title"], "Record the #5327 merge answer")
        # One work label, set as it is made (Ops #267), and no assignee.
        self.assertEqual((issue["labels"], issue["assignees"]), ([{"name": "enhancement"}], []))
        self.assertEqual(out["receipt"]["label"], "enhancement")
        self.assertEqual(issue["user"]["login"], "thornswood-bramble[bot]")
        self.assertIn({"issues": "write", "metadata": "read"}, [t["permissions"] for t in w.fake.tokens])
        # The same ask again files nothing more.
        with self.assertRaises(Refused):
            w.git.open_issue("hermes", args)
        self.assertEqual(len(w.fake.writes("POST", f"/repos/{APP}/issues")), 1)
        # A worker files through the workers' App.
        out = w.git.open_issue("hermes", dict(args, bot="sprocket", title="A finding", label="bug"))
        self.assertEqual(w.fake.issues[(APP, out["receipt"]["number"])]["user"]["login"], "thornswood-workers[bot]")

    def test_a_lost_issue_answer_is_found_by_its_marker(self):
        w = World()
        w.fake.lose_answer.add(f"POST /repos/{APP}/issues")
        args = {"bot": "bramble", "repo": APP, "task": "t", "title": "A finding", "body": "What. Done when x.",
                "label": "bug"}
        with self.assertRaises(Refused):
            w.git.open_issue("hermes", args)
        out = w.git.open_issue("hermes", args)
        self.assertTrue(out["reconciled"], out)
        self.assertEqual(len([k for k in w.fake.issues if k[0] == APP]), 1)

    def test_an_issue_that_repeats_an_open_or_done_one_is_refused_naming_it(self):
        # Patrick, 15 Nov 2026: "If something is already done or already an
        # issue it should not be an issue or an extra one". Ops #288 repeated
        # #295 (an ask_one that One's Hermes ends with no answer), both filed
        # by Bramble on 11 Nov.
        w = World()
        # The other open issues the words are weighed against, as on Ops then.
        for n, t in enumerate(("main has no branch protection", "tw_git push to Thornswood-Ops answers HTTP 404",
                               "edit_pr can't take a pull request out of draft", "No Bot can rebuild a lockfile entry",
                               "run_check refuses the merchant gamemode builder",
                               "No Bot can read a public Nexus collection page",
                               "close_issue can't name a fix merged in another repository",
                               "Box runs of live-changing verbs don't wait for Patrick's approval",
                               "The decision core opens a second Main card for the same merge",
                               "No Bot can read a CI job log too big for a tw_git reply"), start=256):
            w.fake.add_issue(OPS, n)
            w.fake.issues[(OPS, n)]["title"] = t
        w.fake.add_issue(OPS, 295)
        w.fake.issues[(OPS, 295)]["title"] = "One's Hermes ends ask_one turns with no answer and no reason"
        w.fake.add_issue(OPS, 286)
        w.fake.issues[(OPS, 286)].update(title="No broker op deletes a Bot branch that has no pull request",
                                         state="closed", state_reason="completed")
        w.fake.add_issue(OPS, 290)
        w.fake.issues[(OPS, 290)].update(title="The launcher log sends nothing", state="closed", state_reason="not_planned")
        args = {"bot": "bramble", "repo": OPS, "task": "t", "label": "bug",
                "title": "One's Hermes answers an ask_one with an empty turn", "body": "What. Done when x."}
        with self.assertRaises(Refused) as e:
            w.git.open_issue("hermes", args)
        self.assertIn("#295", str(e.exception))
        self.assertIn("(open)", str(e.exception))
        # Done already: a closed issue is a repeat too.
        with self.assertRaises(Refused) as e:
            w.git.open_issue("hermes", dict(args, title="No broker op deletes a Bot's branch with no open pull request"))
        self.assertIn("#286", str(e.exception))
        self.assertIn("(closed)", str(e.exception))
        self.assertEqual(w.fake.writes("POST", f"/repos/{OPS}/issues"), [])
        # A Bot that read #295 and finds its own a different problem says how, and that goes in the body.
        out = w.git.open_issue("hermes", dict(args, not_repeat=[295], how_it_differs="this one is One's empty answer to ask_one's read, not the turn"))
        self.assertTrue(out["done"], out)
        body = w.fake.issues[(OPS, out["receipt"]["number"])]["body"]
        self.assertIn("Not a repeat of #295: this one is One's empty answer", body)
        # A title alike in nothing is filed as it is.
        out = w.git.open_issue("hermes", dict(args, title="The VM's disk fills with old release folders"))
        self.assertTrue(out["done"], out)

    def test_a_tooling_finding_is_filed_without_a_label_that_says_a_person_asked(self):
        # TWHermesAgents #290: on 6 Dec 2026, 24 tooling findings on the Thornswood
        # board carried Suggestion, which marks an idea a person asked for. The
        # labels are on the repo, so only the rule keeps a Bot off them.
        w = World()
        for name in ("Suggestion", "Tester report", "Main Findings", "Dev Findings"):
            w.fake.repo_labels[(APP, name.lower())] = {"name": name, "color": "ededed", "description": ""}
        w.fake.add_issue(APP, 3150)
        base = {"bot": "sprocket", "repo": APP, "task": "t", "title": "Junction.cs has no compiled test",
                "body": "What. Done when x."}
        for name in ("Suggestion", "suggestion", "Tester report", "Main Findings", "Dev Findings"):
            with self.subTest(label=name):
                with self.assertRaises(Refused) as e:
                    w.git.open_issue("hermes", dict(base, label=name))
                self.assertIn("a person", str(e.exception))
                with self.assertRaises(Refused):
                    w.git.label("hermes", {"bot": "bramble", "repo": APP, "task": "t", "number": 3150,
                                           "label": name, "action": "add"})
        self.assertEqual(w.fake.writes("POST", f"/repos/{APP}/issues"), [])
        self.assertEqual(w.fake.issues[(APP, 3150)]["labels"], [])
        # The same finding filed as what it is goes through.
        out = w.git.open_issue("hermes", dict(base, label="enhancement"))
        self.assertTrue(out["done"], out)
        self.assertEqual(w.fake.issues[(APP, out["receipt"]["number"])]["labels"], [{"name": "enhancement"}])

    def test_an_issue_that_is_not_plain_or_not_in_a_bots_repo_is_refused(self):
        w = World()
        base = {"bot": "bramble", "repo": APP, "task": "t", "title": "A finding", "body": "What. Done when x.",
                "label": "bug"}
        for bad in ({"label": ""}, {"label": "claimed: Bramble"}, {"label": "no such label"},
                    {"not_repeat": [5]}, {"not_repeat": "5", "how_it_differs": "x"},{"body": "What.\n\n---\n_Generated by [Claude Code](https://claude.ai/code)_"},
                    {"body": "What.\n---"}, {"body": " "}, {"title": ""}, {"title": "two\nlines"},
                    {"repo": "ThornswoodRP/Thornswood-Hermes"}, {"repo": "someone/else"}, {"bot": "patrick"}):
            with self.subTest(bad=bad), self.assertRaises(Refused):
                w.git.open_issue("hermes", dict(base, **bad))
        self.assertEqual(w.fake.writes("POST", "/issues"), [])

    def test_the_board_comes_back_in_do_order_and_eligible_keeps_what_may_be_picked(self):
        w = World()

        def item(n, order, status="Todo", labels=(), assignees=(), author="EvilPatrick06", state="OPEN"):
            return {"status": {"name": status}, "order": {"number": order} if order is not None else None,
                    "content": {"__typename": "Issue", "number": n, "title": f"t{n}", "state": state,
                                "repository": {"nameWithOwner": APP}, "author": {"login": author},
                                "labels": {"nodes": [{"name": l} for l in labels]},
                                "assignees": {"nodes": [{"login": a} for a in assignees]}}}

        w.fake.board_items = [item(10000 + i, 10000 + i) for i in range(150)] + [
            item(5, 5), item(6, 6, status="In Progress"), item(7, 7, labels=["claimed: Wisp"]),
            item(8, 8, assignees=["WiccanDjinn"]), item(9, 9, author="WiccanDjinn"),
            item(10, 10, labels=["claimed: Anvil"]), item(11, 11, state="CLOSED"),
            item(12, 12, assignees=["EvilPatrick06"]), item(13, None),
            {"status": None, "order": None, "content": {"__typename": "DraftIssue"}}]
        for i in w.fake.board_items:
            if i["content"].get("number"):
                w.fake.add_issue(APP, i["content"]["number"])
        out = w.git.board("hermes", {"bot": "bramble", "limit": 4})
        self.assertEqual([r["number"] for r in out["issues"]], [5, 6, 7, 8])
        picks = w.git.board("hermes", {"bot": "rift", "eligible": True, "limit": 3})
        self.assertEqual([r["number"] for r in picks["issues"]], [5, 12, 10000])
        self.assertEqual(picks["open"], 150 + 3)
        self.assertEqual(picks["issues"][0]["order"], 5)
        # The workers' App reads it, with organization projects read.
        self.assertIn({"organization_projects": "read", "issues": "read", "metadata": "read"},
                      [t["permissions"] for t in w.fake.tokens])
        with self.assertRaises(Refused):
            w.git.board("hermes", {"bot": "patrick"})

    def test_eligible_leaves_out_what_label_would_refuse_as_waiting(self):
        # Ops #300 and #312: #4507 headed Wisp's eligible list while label
        # refused it ("waits on ThornswoodRP/Thornswood#5754, which is still
        # open"), and #4518 and #4536 were picked and briefed again.
        w = World()

        def item(n):
            return {"status": {"name": "Todo"}, "order": {"number": n},
                    "content": {"__typename": "Issue", "number": n, "title": f"t{n}", "state": "OPEN",
                                "repository": {"nameWithOwner": APP}, "author": {"login": "EvilPatrick06"},
                                "labels": {"nodes": [{"name": "area: Gamemode"}]}, "assignees": {"nodes": []}}}

        w.fake.board_items = [item(n) for n in (4507, 4518, 4536, 4600, 4601, 4602, 4603)]
        for n in (4507, 4518, 4536, 4600, 4601, 4602, 4603, 5754):
            w.fake.add_issue(APP, n)
        w.fake.add_issue(OPS, 306)
        w.fake.add_issue(OPS, 307)
        w.fake.issues[(OPS, 307)]["state"] = "closed"
        w.fake.comments[(APP, 4507)] = [{"body": "Waits on ThornswoodRP/Thornswood#5754."}]
        w.fake.comments[(APP, 4518)] = [{"body": "Waits on Thornswood-Ops #306. The cause can't be named yet."}]
        w.fake.comments[(APP, 4536)] = [{"body": "Waits on Thornswood-Ops #307, a broker gap."}]
        w.fake.comments[(APP, 4600)] = [{"body": "Waits on #5754."}, {"body": "Measured: it no longer waits."}]
        w.fake.comments[(APP, 4601)] = [{"body": "Waits on #5754."}, {"body": "Known issue: posted to the forum."}]
        out = w.git.board("hermes", {"bot": "bramble", "eligible": True, "limit": 3})
        self.assertEqual([r["number"] for r in out["issues"]], [4536, 4600, 4602], "#307 closed, so #4536 is free")
        self.assertEqual([(r["number"], r["waits_on"]) for r in out["waiting"]],
                         [(4507, f"{APP}#5754"), (4518, f"{OPS}#306"), (4601, f"{APP}#5754")])
        for n in (4507, 4518):
            with self.subTest(n=n), self.assertRaises(Refused):
                w.git.label("hermes", {"bot": "wisp", "repo": APP, "task": str(n), "number": n,
                                       "label": "claimed: Wisp", "action": "add"})
        # Only what a pick needs is read: once limit is reached, the rest is not.
        read = [p for m, p, _ in w.fake.calls if m == "GET" and "/comments" in p]
        self.assertFalse([p for p in read if "/issues/4603/" in p], read)
        everything = w.git.board("hermes", {"bot": "bramble", "limit": 10})
        self.assertNotIn("waiting", everything, "only an eligible read looks at waits")

    def test_a_log_too_big_for_a_reply_comes_back_as_the_lines_asked_for(self):
        # Ops #266: a job's log (252 KB to 756 KB) went over Hermes's inline
        # size, was kept where the guard lets no Bot read, and nobody could
        # see why a harness failed.
        w = World()
        path = f"/repos/{APP}/actions/jobs/129213872464/logs"
        lines = [f"2026-11-10T05:00:{i % 60:02d}Z step {i}: building part {i}" for i in range(20000)]
        lines[12345] = "2026-11-10T05:12:00Z FAIL test-5630: copy 1 said: plugins.txt is missing"
        w.fake.texts[path] = "\n".join(lines)
        args = {"bot": "rift", "repo": APP, "path": path}
        out = w.git.read("hermes", args)
        self.assertLessEqual(len(out["body"]), READ_MOST)
        self.assertEqual(out["lines"], 20000)
        self.assertTrue(out["body"].endswith("20000: " + lines[-1]), "the end of a log is where it failed")
        self.assertIn("Pass match", out["cut"])
        hit = w.git.read("hermes", {**args, "match": r"\bFAIL\b", "around": 2})
        self.assertEqual(hit["body"].splitlines(), [f"{n + 1}: {lines[n]}" for n in range(12343, 12348)])
        self.assertNotIn("cut", hit)
        tail = w.git.read("hermes", {**args, "tail": 3})
        self.assertEqual(tail["body"].splitlines()[0], "19998: " + lines[19997])
        for bad in ({"match": "("}, {"match": ""}, {"tail": -1}, {"around": "x"}):
            with self.subTest(bad=bad), self.assertRaises(Refused):
                w.git.read("hermes", {**args, **bad})
        w.fake.texts[path] = "short log\nok"
        self.assertEqual(w.git.read("hermes", args), {"body": "short log\nok"}, "a log that fits comes whole")

    def test_a_read_leaves_out_what_github_repeats_and_keeps_the_rest(self):
        # 27 Dec 2026: the plumbing was 80 to 90 percent of an answer, and filled Bramble's every turn.
        person = {"login": "github-actions[bot]", "id": 41898282, "node_id": "MDM6", "type": "Bot", "site_admin": False,
                  "avatar_url": "https://avatars/x", "html_url": "https://github.com/apps/github-actions",
                  "gists_url": "https://api.github.com/users/x/gists{/gist_id}"}
        app = {"id": 15368, "slug": "github-actions", "node_id": "MDM6", "owner": person, "description": "long " * 40}
        page = f"https://github.com/{APP}/issues/10106"
        comment = {"url": "https://api.github.com/c/1", "html_url": page + "#issuecomment-1", "issue_url": "https://api/i",
                   "id": 1, "node_id": "IC", "user": person, "created_at": "2026-12-27T16:58:36Z", "body": "see https://x.y/z",
                   "author_association": "CONTRIBUTOR", "pin": None, "performed_via_github_app": app,
                   "reactions": {"url": "https://api/r", "total_count": 0, "+1": 0, "eyes": 0}}
        self.assertEqual(_lean([comment]), [{
            "html_url": page + "#issuecomment-1", "id": 1, "user": {"login": "github-actions[bot]", "type": "Bot"},
            "created_at": "2026-12-27T16:58:36Z", "body": "see https://x.y/z", "author_association": "CONTRIBUTOR",
            "pin": None, "performed_via_github_app": {"id": 15368, "slug": "github-actions"}}])
        self.assertEqual(_lean({"reactions": {"url": "u", "total_count": 2, "+1": 2, "eyes": 0}}), {"reactions": {"+1": 2}})
        repo = {"full_name": APP, "archive_url": "a", "private": False, "owner": person, "default_branch": "main"}
        pull = {"number": 7, "state": "open", "draft": False, "auto_merge": None, "merged_at": None,
                "labels": [{"id": 1, "name": "bug", "color": "f00", "description": "d", "url": "u"}],
                "head": {"ref": "wisp/7-x", "sha": "a" * 40, "user": person, "repo": repo}, "_links": {"self": {"href": "h"}}}
        self.assertEqual(_lean(pull), {
            "number": 7, "state": "open", "draft": False, "auto_merge": None, "merged_at": None, "labels": [{"name": "bug"}],
            "head": {"ref": "wisp/7-x", "sha": "a" * 40, "user": {"login": "github-actions[bot]", "type": "Bot"},
                     "repo": {"full_name": APP}}})
        self.assertEqual(_lean(repo)["default_branch"], "main", "the repo itself is asked for its own fields")
        check = {"name": "build", "html_url": "h", "details_url": "h", "app": app}
        self.assertEqual(_lean(check), {"name": "build", "html_url": "h", "app": {"id": 15368, "slug": "github-actions"}})
        self.assertEqual(_lean({**check, "details_url": "https://ci/9"})["details_url"], "https://ci/9")
        w = World()
        w.fake.add_issue(APP, 10106)
        out = w.git.read("hermes", {"bot": "rift", "repo": APP, "path": f"/repos/{APP}/issues/10106"})["body"]
        self.assertEqual(out["number"], 10106)
        self.assertNotIn("url", out)

    def test_the_board_reads_one_field_across_the_whole_board(self):
        # 9 Nov 2026: the first 100 eligible issues held none of Wisp's, 181 were open in its field.
        w = World()

        def item(n, labels=()):
            return {"status": {"name": "Todo"}, "order": {"number": n},
                    "content": {"__typename": "Issue", "number": n, "title": f"t{n}", "state": "OPEN",
                                "repository": {"nameWithOwner": APP}, "author": {"login": "EvilPatrick06"},
                                "labels": {"nodes": [{"name": l} for l in labels]}, "assignees": {"nodes": []}}}

        w.fake.board_items = [item(i, ["area: Website"]) for i in range(1, 151)] + [
            item(500, ["bug", "area: Gamemode"]), item(501, ["area: In-game", "area: Performance"]),
            item(502, ["area: Docs"]), item(503)]
        for i in w.fake.board_items:
            w.fake.add_issue(APP, i["content"]["number"])
        out = w.git.board("hermes", {"bot": "bramble", "eligible": True, "areas": ["Gamemode", "Engine", "In-game"],
                                     "limit": 20})
        self.assertEqual([r["number"] for r in out["issues"]], [500, 501])
        out = w.git.board("hermes", {"bot": "bramble", "eligible": True, "limit": 20,
                                     "not_areas": ["Website", "Gamemode", "Engine", "In-game", "Release"]})
        self.assertEqual([r["number"] for r in out["issues"]], [502, 503])
        self.assertEqual(w.git.board("hermes", {"bot": "bramble", "areas": ["area: Gamemode"]})["open"], 1)
        for bad in ("Gamemode", [""], [3]):
            with self.subTest(bad=bad), self.assertRaises(Refused):
                w.git.board("hermes", {"bot": "bramble", "areas": bad})

    def test_reads_stay_in_the_repo(self):
        w = World()
        w.fake.add_issue(APP, 3150)
        self.assertEqual(w.git.read("hermes", {"bot": "rift", "repo": APP, "path": f"/repos/{APP}/issues/3150"})["body"]["number"], 3150)

    def test_read_uses_a_single_canonical_repo_already_named_in_the_path(self):
        w = World()
        w.fake.add_issue(APP, 4313)
        w.fake.add_issue(OPS, 12)
        for repo, number in ((APP, 4313), (OPS, 12)):
            with self.subTest(repo=repo):
                out = w.git.read("hermes", {"bot": "bramble", "path": f"/repos/{repo}/issues/{number}"})
                self.assertEqual(out["body"]["number"], number)
        query = urllib.parse.quote(f"repo:{APP} is:pr is:open")
        self.assertIn("items", w.git.read("hermes", {"bot": "bramble", "path": f"/search/issues?q={query}"})["body"])

    def test_magpie_can_read_only_the_two_exact_actions_settings_with_the_dedicated_app(self):
        w = World()
        installation = "42"
        app = {"app_id": 41, "installation_id": int(installation), "key_file": "/nonexistent"}
        w.git.magpie_actions = GitHub({"magpie_actions_read": app}, transport=w.fake, signer=lambda data, key: b"sig")
        w.fake.installed[installation] = {"Thornswood", "skymp"}
        settings = {"enabled": True, "allowed_actions": "all", "sha_pinning_required": False}
        for repo, args in ((APP, {"repo": APP}), (FORK, {})):
            path = f"/repos/{repo}/actions/permissions"
            w.fake.texts[path] = settings
            self.assertEqual(w.git.read("hermes", {"bot": "magpie", "path": path, **args})["body"], settings)
        self.assertEqual(w.fake.tokens, [
            {"installation": installation, "repositories": ["Thornswood"],
             "permissions": {"administration": "read", "metadata": "read"}},
            {"installation": installation, "repositories": ["skymp"],
             "permissions": {"administration": "read", "metadata": "read"}},
        ])

        for bot in ("bramble", "echo", "rift", "sprocket", "wisp"):
            with self.subTest(bot=bot), self.assertRaisesRegex(Refused, "only Magpie"):
                w.git.read("hermes", {"bot": bot, "path": f"/repos/{APP}/actions/permissions",
                                     "app": "magpie_actions_read"})
        handler = tool_handler("git", GIT_OPS, "echo", lambda broker, op, args: w.git.read("hermes", args))
        with self.assertRaisesRegex(Refused, "only Magpie"):
            handler({"op": "read", "bot": "magpie", "path": f"/repos/{APP}/actions/permissions"})
        self.assertEqual(len(w.fake.tokens), 2)

        for path in (f"/repos/{OPS}/actions/permissions", f"/repos/{APP}/actions/permissions/workflow",
                     f"/repos/{APP}/actions/permissions?ignored=1", f"/repos/{APP}/actions/permissions/",
                     f"/repos/{APP}/actions/%70ermissions", f"/repos/{APP}/rulesets"):
            w.fake.texts[path.split("?", 1)[0]] = "a regular read"
            self.assertEqual(w.git.read("hermes", {"bot": "magpie", "path": path})["body"], "a regular read")
        self.assertEqual(len([t for t in w.fake.tokens if t["installation"] == installation]), 2)
        self.assertTrue(all("administration" not in t["permissions"]
                            for t in w.fake.tokens if t["installation"] != installation))
        with self.assertRaisesRegex(Refused, "Patrick"):
            w.git.refused("hermes", {"bot": "magpie", "method": "PUT", "path": f"/repos/{APP}/actions/permissions"})
        self.assertFalse(w.fake.writes("PUT", "/actions/permissions"))

    def test_missing_magpie_actions_app_does_not_use_fleet_credentials_or_break_ordinary_reads(self):
        w = World()
        with self.assertRaisesRegex(Refused, "not available"):
            w.git.read("hermes", {"bot": "magpie", "path": f"/repos/{APP}/actions/permissions"})
        self.assertEqual(w.fake.tokens, [])
        w.fake.add_issue(APP, 4159)
        self.assertEqual(w.git.read("hermes", {"bot": "magpie", "path": f"/repos/{APP}/issues/4159"})["body"]["number"],
                         4159)

    def test_the_magpie_app_key_must_be_private_and_a_regular_file(self):
        spec = {"app_id": 41, "installation_id": 42}
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "key.pem"
            key_spec = dict(spec, key_file=str(key))
            self.assertIsNone(_magpie_actions_client(None))
            with self.assertLogs("thornswood_brokers", level="WARNING"):
                self.assertIsNone(_magpie_actions_client(key_spec))
            key.touch()
            key.chmod(0o440)
            with self.assertLogs("thornswood_brokers", level="WARNING"):
                self.assertIsNone(_magpie_actions_client(key_spec))
            key.chmod(0o400)
            self.assertIsNotNone(_magpie_actions_client(key_spec))
            alias = Path(tmp) / "alias.pem"
            alias.symlink_to(key)
            with self.assertLogs("thornswood_brokers", level="WARNING"):
                self.assertIsNone(_magpie_actions_client(dict(spec, key_file=str(alias))))

    def test_missing_repo_never_infers_unapproved_ambiguous_or_conflicting_scope(self):
        w = World()
        for path in ("/issues/4313", f"/repos/{APP}/../issues/4313", "/repos/ThornswoodRP/TWHermesAgents/issues/1",
                     "/repos/elsewhere/other/issues/1", "/search/issues?q=is:pr",
                     f"/search/issues?q={urllib.parse.quote(f'repo:{APP} repo:{OPS} is:pr')}"):
            with self.subTest(path=path), self.assertRaises(Refused):
                w.git.read("hermes", {"bot": "bramble", "path": path})
        with self.assertRaises(Refused):
            w.git.read("hermes", {"bot": "bramble", "repo": OPS, "path": f"/repos/{APP}/issues/4313"})
        with self.assertRaises(Refused):
            w.git.comment("hermes", {"bot": "bramble", "number": 4313, "task": "4313", "body": "done",
                                     "path": f"/repos/{APP}/issues/4313/comments"})
        self.assertEqual(w.fake.writes("POST", "/comments"), [])

    def test_a_bot_searches_the_issues_of_one_repo_before_filing(self):
        w = World()
        w.fake.add_issue(APP, 5547)
        w.fake.issues[(APP, 5547)]["title"] = "test-feed-store failed once reading the feed"
        w.fake.add_issue(OPS, 12)
        w.fake.issues[(OPS, 12)]["title"] = "test-feed-store note"
        q = urllib.parse.quote(f"repo:{APP} is:issue test-feed-store")
        out = w.git.read("hermes", {"bot": "sprocket", "repo": APP, "path": f"/search/issues?q={q}"})
        self.assertEqual([i["number"] for i in out["body"]["items"]], [5547])
        for bad in (f"repo:{OPS} feed", "org:ThornswoodRP feed", f"repo:{APP} repo:{OPS} feed", "feed",
                    f"repo:{APP} user:someone feed"):
            with self.subTest(q=bad), self.assertRaises(Refused):
                w.git.read("hermes", {"bot": "sprocket", "repo": APP,
                                      "path": f"/search/issues?q={urllib.parse.quote(bad)}"})
        with self.assertRaises(Refused):
            w.git.read("hermes", {"bot": "sprocket", "repo": APP, "path": "/search/code?q=" + q})
        # The repository's own fields, such as its default branch (1 Nov).
        self.assertEqual(w.git.read("hermes", {"bot": "bramble", "repo": APP, "path": f"/repos/{APP}"})["body"]["default_branch"], "main")
        for path in ("/user", f"/repos/{APP}/../../orgs/x", "/repos/EvilPatrick06/Other/issues/1",
                     f"/repos/{APP}-Ops/issues/1", f"/repos/{APP}x", f"/repos/{APP}..", ""):
            with self.subTest(path=path), self.assertRaises(Refused):
                w.git.read("hermes", {"bot": "rift", "repo": APP, "path": path})

    def test_ops_is_read_through_brambles_app_and_never_written_by_a_worker(self):
        # The workers' App is not installed on Ops (policy.yaml github_apps).
        w = World()
        w.fake.add_issue(OPS, 12, labels=["claimed: Rift"])
        before = len(w.fake.tokens)
        self.assertEqual(w.git.read("hermes", {"bot": "rift", "repo": OPS, "path": f"/repos/{OPS}/issues/12"})["body"]["number"], 12)
        self.assertEqual({t["installation"] for t in w.fake.tokens[before:]}, {"177392923"})
        with self.assertRaises(Refused) as e:
            w.git.comment("hermes", {"bot": "rift", "repo": OPS, "task": "t", "number": 12, "body": "Done."})
        self.assertIn("Bramble's alone", str(e.exception))
        with self.assertRaises(Refused):
            w.git.base("hermes", {"bot": "rift", "repo": OPS})
        self.assertEqual(w.fake.writes("POST", "/comments"), [])

    def test_only_bramble_keeps_the_ledger(self):
        w = World()
        with self.assertRaises(Refused):
            w.git.ledger_event("hermes", {"bot": "rift", "repo": APP, "issue": 1, "event": "merged"})


OPS = "ThornswoodRP/Thornswood-Ops"
BRAMBLE_INSTALLATION = "177392923"
SIX = ["claimed: Bramble", "claimed: Rift", "claimed: Sprocket", "claimed: Echo", "claimed: Magpie", "claimed: Wisp"]


class InventoryPages(unittest.TestCase):
    def setUp(self):
        self.world = World()
        self.path = f"/repos/{APP}/pulls?state=open&sort=created&direction=asc"

    def read(self, page, path=None):
        return self.world.git.read("hermes", {"bot": "bramble", "repo": APP, "path": path or self.path,
                                              "inventory_page": page})

    def test_large_inventory_keeps_every_number_and_bounds_each_inline_reply(self):
        seen = []
        def get(app, repo, path):
            self.assertEqual((app, repo), (self.world.git.policy.reader_for(APP), APP))
            params = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
            self.assertEqual(params["direction"], ["asc"])
            page, count = int(params["page"][0]), int(params["per_page"][0])
            seen.append(page)
            return [{"number": n, "title": "Freight" if n != 27 else "🌲" * 9000,
                     "user": {"login": "player"}, "head": {"ref": "wisp/freight", "sha": "d" * 40},
                     "body": "private fixture text" * 8000, "draft": False, "auto_merge": None}
                    for n in range(1 + count * (page - 1), 1 + min(count * page, 85))]
        self.world.git.gh.get = get
        rows, page = [], 1
        while page is not None and len(seen) < 12:
            result = self.read(page)
            self.assertLess(len(json.dumps({"ok": True, "result": result})), 16000)
            self.assertNotIn("private fixture text", str(result))
            rows.extend(result["body"])
            page = result["next_page"]
        self.assertIsNone(page)
        self.assertEqual([r["number"] for r in rows], list(range(1, 86)))
        self.assertEqual(seen, [1, 2, 3, 4, 5])
        self.assertTrue(rows[26]["title_shortened"])
        self.assertTrue(rows[26]["title"].startswith("🌲"))
        self.assertEqual((rows[26]["head"], rows[26]["author"], rows[26]["head_sha"]),
                         ("wisp/freight", "player", "d" * 40))
        self.assertEqual((rows[-1]["head"], rows[-1]["head_sha"], rows[-1]["auto_merge"]),
                         ("wisp/freight", "d" * 40, False))

    def test_search_completeness_and_read_scope(self):
        path = f"/search/issues?q=repo:{APP}%20is:issue%20is:open"
        row = {"number": 8, "title": "Found", "user": {"login": "author"}}
        result = {"items": [row], "total_count": 1, "incomplete_results": False}
        self.world.git.gh.get = lambda *_: result
        self.assertIsNone(self.read(1, path)["next_page"])
        self.assertEqual(self.read(1, path)["body"][0]["kind"], "issue")
        for edits in ({"incomplete_results": True}, {"total_count": 1001}, {"total_count": 10},
                      {"items": [{}]}, {"items": [row] * 21}):
            with self.subTest(edits=edits.keys()):
                self.world.git.gh.get = lambda *_, edits=edits: dict(result, **edits)
                with self.assertRaises(Refused):
                    self.read(1, path)
        self.world.git.gh.get = lambda *_: self.fail("unsupported inventory fetched")
        for other in (f"/repos/{OPS}/pulls", f"/repos/{APP}/actions/permissions", f"/repos/{APP}/pulls/4",
                      f"/search/issues?q=repo:{OPS}", self.path + "&page=3", self.path + "&state=closed"):
            with self.subTest(other=other), self.assertRaises(Refused):
                self.read(1, other)
        for page in (0, True, "1"):
            with self.subTest(page=page), self.assertRaises(Refused):
                self.read(page)

    def test_full_final_page_for_pulls_and_search(self):
        rows = [{"number": n, "title": "Review"} for n in range(1, 41)]
        def get(app, repo, path):
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
            start = (int(query["page"][0]) - 1) * 20
            chunk = rows[start:start + 20]
            if path.startswith("/search/"):
                return {"items": chunk, "total_count": len(rows), "incomplete_results": False}
            return chunk
        self.world.git.gh.get = get
        for path, page_count in ((self.path, 3), (f"/search/issues?q=repo:{APP}%20is:open", 2)):
            with self.subTest(path=path):
                found, page = [], 1
                for _ in range(page_count):
                    result = self.read(page, path)
                    found.extend(row["number"] for row in result["body"])
                    page = result["next_page"]
                self.assertIsNone(page)
                self.assertEqual(found, list(range(1, 41)))


class CloseIssue(unittest.TestCase):
    """Bramble closes an issue as a duplicate or as done, never as not
    planned (Patrick, 9 Nov 2026: the Bots need the access their jobs take;
    Bramble's duplicates #5580 and #5585 waited for a person to close them)."""

    def close(self, w, **args):
        base = {"bot": "bramble", "repo": APP, "task": "t", "number": 5585, "body": "Same failure, same shard."}
        return w.git.close_issue("hermes", dict(base, **args))

    def test_a_duplicate_closes_pointing_at_what_it_repeats(self):
        w = World()
        w.fake.add_issue(APP, 5585, author="thornswood-bramble[bot]")
        w.fake.add_issue(APP, 5547)
        out = self.close(w, reason="duplicate", duplicate_of=5547)
        self.assertTrue(out["done"], out)
        issue = w.fake.issues[(APP, 5585)]
        self.assertEqual((issue["state"], issue["state_reason"]), ("closed", "duplicate"))
        said = w.fake.comments[(APP, 5585)]
        self.assertEqual(len(said), 1)
        self.assertTrue(said[0]["body"].startswith("Duplicate of #5547."))
        # The same ask again changes nothing more.
        with self.assertRaises(Refused):
            self.close(w, reason="duplicate", duplicate_of=5547)
        self.assertEqual(len(w.fake.comments[(APP, 5585)]), 1)

    def test_done_needs_a_merged_pull_request_or_a_successful_run(self):
        w = World()
        w.fake.add_issue(APP, 5585)
        sha = w.green_pr(repo=APP)
        with self.assertRaises(Refused) as e:
            self.close(w, reason="completed", done_by_pr=42)
        self.assertIn("has not merged", str(e.exception))
        with self.assertRaises(Refused):
            self.close(w, reason="completed")
        w.fake.runs.append({"id": 7, "repo": OPS, "workflow": "box-run.yml", "head_sha": sha,
                            "status": "completed", "conclusion": "failure"})
        with self.assertRaises(Refused) as e:
            self.close(w, reason="completed", done_by_run=7, run_repo=OPS)
        self.assertIn("did not succeed", str(e.exception))
        w.fake.runs[-1]["conclusion"] = "success"
        out = self.close(w, reason="completed", done_by_run=7, run_repo=OPS, body="The box run finished it.")
        self.assertTrue(out["done"], out)
        self.assertEqual(w.fake.issues[(APP, 5585)]["state_reason"], "completed")

    def test_a_merged_pull_request_finishes_it(self):
        w = World()
        w.fake.add_issue(APP, 5585)
        w.green_pr(repo=APP)
        w.fake.prs[(APP, 42)]["merged"] = True
        self.assertTrue(self.close(w, reason="completed", done_by_pr=42)["done"])

    def test_a_fix_merged_in_twhermesagents_closes_an_ops_issue(self):
        # Ops #299: #275 and #264 were fixed by TWHermesAgents#139, and
        # close_issue took done_by_pr only in the issue's own repo.
        hermes = "ThornswoodRP/TWHermesAgents"
        w = World()
        w.fake.add_issue(OPS, 275)
        w.fake.add_pr(hermes, 139, head_ref="claude/x", head_sha="c" * 40, files=["a"], author="EvilPatrick06")
        with self.assertRaises(Refused) as e:
            self.close(w, repo=OPS, number=275, reason="completed", done_by_pr=139, pr_repo=hermes,
                       body="The broker fix merged.")
        self.assertIn(f"PR {hermes}#139 has not merged", str(e.exception))
        w.fake.prs[(hermes, 139)]["merged"] = True
        out = self.close(w, repo=OPS, number=275, reason="completed", done_by_pr=139, pr_repo=hermes,
                         body="Fixed by ThornswoodRP/TWHermesAgents#139, installed on the VM.")
        self.assertTrue(out["done"], out)
        self.assertEqual(w.fake.issues[(OPS, 275)]["state_reason"], "completed")
        # Only a repo tw-git reads.
        w.fake.add_issue(OPS, 264)
        with self.assertRaises(Refused) as e:
            self.close(w, repo=OPS, number=264, reason="completed", done_by_pr=1, pr_repo="someone/else")
        self.assertIn("not a repo tw-git reads", str(e.exception))

    def test_a_merged_pull_request_over_250_commits_finishes_it(self):
        # Ops #307: PR 5381 had 280 commits, GitHub lists 250, and the full
        # read refused it, so #4536 could not be closed as done by it.
        w = World()
        w.fake.add_issue(APP, 5585)
        w.green_pr(repo=APP)
        w.fake.prs[(APP, 42)].update(merged=True, commits=280)
        self.assertTrue(self.close(w, reason="completed", done_by_pr=42)["done"])
        self.assertEqual(w.fake.issues[(APP, 5585)]["state_reason"], "completed")
        # Still only a merged one.
        w.fake.add_issue(APP, 5586)
        w.fake.prs[(APP, 42)]["merged"] = False
        with self.assertRaises(Refused) as e:
            self.close(w, reason="completed", done_by_pr=42, number=5586)
        self.assertIn("has not merged", str(e.exception))

    def test_what_is_refused(self):
        w = World()
        w.fake.add_issue(APP, 5585)
        w.fake.add_issue(APP, 5547)
        w.fake.add_issue(APP, 5600, author="WiccanDjinn")
        w.green_pr(repo=APP)
        for bad, why in (({"bot": "sprocket", "reason": "duplicate", "duplicate_of": 5547}, "only Bramble"),
                         ({"reason": "not_planned"}, "dropping work is Patrick's"),
                         ({"reason": "duplicate"}, "names the other issue"),
                         ({"reason": "duplicate", "duplicate_of": 5585}, "names the other issue"),
                         ({"reason": "duplicate", "duplicate_of": 5547, "body": " "}, "says why"),
                         ({"reason": "duplicate", "duplicate_of": 5547, "body": "x\n---"}, "plain"),
                         ({"reason": "duplicate", "duplicate_of": 5547, "number": 5600}, "hands off"),
                         ({"reason": "duplicate", "duplicate_of": 5547, "number": 42}, "close_pr"),
                         ({"reason": "duplicate", "duplicate_of": 5547, "repo": "ThornswoodRP/TWHermesAgents"}, "")):
            with self.subTest(bad=bad), self.assertRaises(Refused) as e:
                self.close(w, **bad)
            self.assertIn(why, str(e.exception))
        self.assertEqual(w.fake.writes("PATCH", "/issues/"), [])
        w.fake.issues[(APP, 5585)]["state"] = "closed"
        with self.assertRaises(Refused) as e:
            self.close(w, reason="duplicate", duplicate_of=5547)
        self.assertIn("not open", str(e.exception))


class ClaimLabels(unittest.TestCase):
    """Phase 3: Bramble makes the six Bot claim labels and reads them back
    (04 section 6.1)."""

    def make(self, w, bot="bramble", repo=APP, **extra):
        return w.git.claim_labels("hermes", {"bot": bot, "repo": repo, "task": "phase-3-labels", **extra})

    def test_bramble_makes_the_six_with_one_colour_and_reads_them_back(self):
        w = World()
        out = self.make(w)
        self.assertEqual([l["name"] for l in out["labels"]], SIX)
        self.assertEqual({l["color"] for l in out["labels"]}, {"e8590c"})
        self.assertEqual(out["labels"][1]["description"], "Claimed by Rift, a Thornswood Hermes Bot")
        self.assertEqual(len(w.fake.writes("POST", "/labels")), 6)
        # Every label write went through Bramble's App.
        label_tokens = [t for t in w.fake.tokens if t["permissions"].get("issues") == "write"]
        self.assertTrue(label_tokens)
        self.assertEqual({t["installation"] for t in label_tokens}, {BRAMBLE_INSTALLATION})

    def test_the_colour_is_distinct_from_the_old_claim_labels(self):
        # 04 section 6.1: one colour for the six, distinct from the old
        # labels. The old claim labels' colours, read on GitHub 31 Oct.
        old = {"5319e7", "10a37f", "0e8a16"}
        self.assertNotIn(policy().data["claims"]["label_color"].lower(), old)

    def test_a_second_run_writes_nothing(self):
        w = World()
        self.make(w)
        before = len(w.fake.writes())
        again = self.make(w)
        self.assertEqual(len(w.fake.writes()), before)
        self.assertEqual([l["name"] for l in again["labels"]], SIX)

    def test_a_label_that_drifted_is_set_back(self):
        w = World()
        self.make(w)
        w.fake.repo_labels[(APP, "claimed: echo")].update(color="ffffff", description="someone's")
        out = self.make(w)
        echo = next(l for l in out["labels"] if l["name"] == "claimed: Echo")
        self.assertEqual((echo["color"], echo["description"]), ("e8590c", "Claimed by Echo, a Thornswood Hermes Bot"))
        self.assertEqual(len(w.fake.writes("PATCH", "/labels/")), 1)
        # A second drift of the same label is a new operation, not "already done".
        w.fake.repo_labels[(APP, "claimed: echo")].update(color="000000")
        self.make(w)
        self.assertEqual(w.fake.repo_labels[(APP, "claimed: echo")]["color"], "e8590c")

    def test_only_bramble_and_only_the_bots_repos(self):
        w = World()
        for bot in ("rift", "sprocket", "echo", "magpie", "wisp"):
            with self.subTest(bot=bot), self.assertRaises(Refused):
                self.make(w, bot=bot)
        with self.assertRaises(Refused):
            self.make(w, repo=HERMES)
        with self.assertRaises(Refused):
            self.make(w, repo="someone/else")
        self.assertEqual(w.fake.writes(), [])

    def test_nothing_the_model_sends_names_a_label_or_colour(self):
        w = World()
        out = self.make(w, label="claimed: Claude", color="ff0000", name="claimed: Anvil")
        self.assertEqual([l["name"] for l in out["labels"]], SIX)
        self.assertNotIn((APP, "claimed: claude"), w.fake.repo_labels)
        self.assertNotIn((APP, "claimed: anvil"), w.fake.repo_labels)

    def test_other_labels_are_never_touched(self):
        w = World()
        w.fake.repo_labels[(APP, "claimed: claude")] = {"name": "claimed: Claude", "color": "5319e7", "description": "old"}
        self.make(w)
        self.assertEqual(w.fake.repo_labels[(APP, "claimed: claude")]["description"], "old")
        self.assertFalse([c for c in w.fake.writes() if "claimed%3A%20Claude" in c[1]])

    def test_a_lost_answer_is_read_back_not_written_twice(self):
        w = World()
        w.fake.lose_answer.add(f"POST /repos/{APP}/labels")
        with self.assertRaises(Refused):
            self.make(w)
        out = self.make(w)
        self.assertEqual([l["name"] for l in out["labels"]], SIX)
        self.assertEqual(len(w.fake.writes("POST", "/labels")), 6)

    def test_the_tool_offers_every_op_the_broker_has(self):
        from thornswood_guard.brokers import GIT_OPS
        # vm_install is root's follower's, never a Bot's tool (vm_report.py).
        # The self-claim check is only reached from tw_decide after a definite refusal.
        # branches, closed_issues and published_objects are root's tw-sweep's (sweep.py, scratch.py).
        # jobs_record is the owed-wake check's, from Bramble's profile (jobs_report.py), never a Bot's tool.
        others = ["refused", "vm_install", "open_claim_question", "branches", "closed_issues", "published_objects", "jobs_record"]
        self.assertEqual(sorted(GIT_OPS + others),
                         sorted(World().git.ops()))
        self.assertEqual(World().git.ops()["vm_install"][1], {"root"})


class Runs(unittest.TestCase):
    def test_a_worker_starts_no_run(self):
        w = World()
        for name, raw in (("scripts/vps/gate/verbs.json", FIXTURES / "verbs.json"),
                          ("scripts/release/nexus-verbs.json", FIXTURES / "nexus-verbs.json")):
            w.fake.contents[(APP, w.fake.ref(APP, "main"), name)] = raw.read_bytes()
        with self.assertRaises(Refused):
            w.git.start_run("hermes", {"bot": "sprocket", "task": "t", "workflow": "ship.yml", "inputs": {"channel": "dev"}})
        self.assertEqual(w.fake.runs, [])

    def lists(self, w: World) -> None:
        for name, raw in (("scripts/vps/gate/verbs.json", FIXTURES / "verbs.json"),
                          ("scripts/release/nexus-verbs.json", FIXTURES / "nexus-verbs.json")):
            w.fake.contents[(APP, w.fake.ref(APP, "main"), name)] = raw.read_bytes()

    def test_box_run_starts_in_ops_with_the_line_checked_against_thornswoods_main(self):
        # box-run.yml lives in Ops since Thornswood #4013; a dispatch to
        # Thornswood found no such workflow.
        w = World()
        self.lists(w)
        out = w.git.start_run("hermes", {"bot": "bramble", "task": "logs", "workflow": "box-run.yml",
                                         "inputs": {"line": "Get-Logs -Dev -Lines 2000"}})
        self.assertTrue(out["done"], out)
        self.assertEqual(out["commit"], w.fake.ref(APP, "main"))
        self.assertEqual((out["repo"], out["repo_commit"]), (OPS, w.fake.ref(OPS, "main")))
        self.assertEqual([r["workflow"] for r in w.fake.runs], ["box-run.yml"])
        self.assertEqual(w.fake.runs[0]["head_sha"], w.fake.ref(OPS, "main"))
        self.assertEqual(w.fake.writes("POST", f"/repos/{APP}/actions"), [], "nothing was dispatched to Thornswood")
        self.assertEqual(len(w.fake.writes("POST", f"/repos/{OPS}/actions/workflows/box-run.yml/dispatches")), 1)

    def test_a_run_started_with_only_what_the_tool_takes_starts_on_main(self):
        # The cause of every run being refused on 2 Nov ("runs start on main
        # only, not "): the broker read a ref the tw_git tool has no field
        # for, so a Bot could never send one. A call is only what the
        # schema lets a Bot send, and the run starts on main.
        from thornswood_guard.brokers import TW_GIT_SCHEMA
        allowed = set(TW_GIT_SCHEMA["parameters"]["properties"])
        self.assertNotIn("ref", allowed)
        args = {"op": "start_run", "bot": "bramble", "task": "5334", "workflow": "box-run.yml",
                "inputs": {"line": "Get-Logs -Dev -Lines 2000"}}
        self.assertLessEqual(set(args) - {"bot"}, allowed)
        w = World()
        self.lists(w)
        out = w.git.start_run("hermes", {k: v for k, v in args.items() if k != "op"})
        self.assertTrue(out["done"], out)
        sent = w.fake.writes("POST", f"/repos/{OPS}/actions/workflows/box-run.yml/dispatches")
        self.assertEqual([x[2]["ref"] for x in sent], ["main"])

    def test_a_live_line_starts_once_on_patricks_live_card_and_never_without(self):
        # Ops #289: his tap in the Hermes app on a card naming main's commit
        # and this exact line is what sends a live verb to the box.
        from thornswood_guard.gate_line import line_digest
        w = World()
        self.lists(w)
        main = w.fake.ref(APP, "main")
        line = f"Deploy-Server -GamemodeOnly -Build {main}"
        args = {"bot": "bramble", "task": "4989", "workflow": "box-run.yml", "inputs": {"line": line}}
        with self.assertRaises(Refused) as e:
            w.git.start_run("hermes", args)
        self.assertIn("needs Patrick's word", str(e.exception))
        w.mains["dec_live0000000001"] = {
            "decision_id": "dec_live0000000001", "for": "live", "repo": APP, "commit": main, "pr": None,
            "line": line_digest(line), "revision": 1, "option": "authorize",
            "answered_at": w.policy.clock().isoformat(), "restored": False}
        out = w.git.start_run("hermes", args | {"decision_id": "dec_live0000000001"})
        self.assertTrue(out["done"], out)
        self.assertEqual(len(w.fake.writes("POST", f"/repos/{OPS}/actions/workflows/box-run.yml/dispatches")), 1)
        self.assertTrue(w.policy._decision("dec_live0000000001").used_at)
        with self.assertRaises(Refused) as e:
            w.git.start_run("hermes", args | {"task": "4989b", "decision_id": "dec_live0000000001"})
        self.assertIn("used once", str(e.exception))
        self.assertEqual(len(w.fake.writes("POST", f"/repos/{OPS}/actions/workflows/box-run.yml/dispatches")), 1)

    def test_box_run_still_refuses_a_line_outside_thornswoods_verbs(self):
        w = World()
        self.lists(w)
        with self.assertRaises(Refused) as e:
            w.git.start_run("hermes", {"bot": "bramble", "task": "t", "workflow": "box-run.yml",
                                       "inputs": {"line": "Set-Anything -Now"}})
        self.assertIn("gate would refuse", str(e.exception))
        self.assertEqual(w.fake.runs, [])

    def test_release_runs_still_start_in_thornswood(self):
        w = World()
        self.lists(w)
        main = w.fake.ref(APP, "main")
        out = w.git.start_run("hermes", {"bot": "bramble", "task": "tag", "workflow": "release-tag.yml",
                                         "inputs": {"tag": "v1.2.3", "commit": main}})
        self.assertTrue(out["done"], out)
        self.assertNotIn("repo", out)
        self.assertEqual(w.fake.runs[0]["head_sha"], main)

    def test_a_run_repo_outside_the_repos_is_a_broken_policy(self):
        from thornswood_guard.policy import Policy, PolicyError
        data = json.loads(json.dumps(policy().data))
        data["runs"]["workflows"]["box-run.yml"]["repo"] = "someone/else"
        with self.assertRaises(PolicyError):
            Policy(data)




def _seal_like_the_runner(zip_bytes: bytes, recipient_b64: str) -> bytes:
    """What box-run.yml's runner does (Thornswood scripts/ops/Sealed.ps1,
    Protect-ThornswoodSealed): TWSEAL1, the wrapped key's length, the key
    wrapped with RSA-OAEP-SHA256, the nonce, the tag, then AES-256-GCM."""
    import os as _os
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    pub = serialization.load_der_public_key(base64.b64decode(recipient_b64))
    assert pub.key_size >= 3072, "the runner refuses a recipient under 3072 bits"
    key, nonce = _os.urandom(32), _os.urandom(12)
    ct = AESGCM(key).encrypt(nonce, zip_bytes, None)
    cipher, tag = ct[:-16], ct[-16:]
    wrapped = pub.encrypt(key, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
    return b"TWSEAL1" + bytes([len(wrapped) >> 8, len(wrapped) & 255]) + wrapped + nonce + tag + cipher


def _sealed_log(sealed: bytes, recipient: str | None = None) -> str:
    """The job log's TWSEAL-LOG lines, each after its time (Write-ThornswoodSealedLog),
    after the Ask the gate step's env as GitHub prints it, its recipient among it."""
    import hashlib as _hashlib
    b64 = base64.b64encode(sealed).decode()
    parts = [b64[i:i + 2000] for i in range(0, len(b64), 2000)]
    lines = ["2026-11-27T10:29:40.0000000Z Ask the gate"]
    if recipient is not None:
        lines += ["2026-11-27T10:29:40.1000000Z   BOX_LINE: Build-Content -Server dev -Limited",
                  f"2026-11-27T10:29:40.2000000Z   BOX_RECIPIENT: {recipient}"]
    lines += ["2026-11-27T10:29:41.0000000Z \x1b[36;1mENDED 1\x1b[0m"]
    lines += [f"2026-11-27T10:29:42.{n:07d}Z TWSEAL-LOG {n} {part}" for n, part in enumerate(parts, 1)]
    lines.append(f"2026-11-27T10:29:43.0000000Z TWSEAL-LOG END {len(parts)} {_hashlib.sha256(sealed).hexdigest()}")
    return "\n".join(lines) + "\n"


class BoxRunOutput(unittest.TestCase):
    """TWHermesAgents #265: Bramble's box runs sent no recipient key, so
    box-run.yml sealed nothing back and every Bramble run's output stayed on
    the box (Ops box run 45982471857, 27 Nov 2026). tw-git now seals each
    start to a key it keeps and opens what comes back."""

    def world(self) -> World:
        try:
            import cryptography  # noqa: F401
        except ImportError:
            self.skipTest("the seal needs the cryptography library, which the VM has in the decision core's venv")
        w = World()
        Runs.lists(self, w)
        return w

    def start(self, w: World, line: str = "Get-Logs -Dev -Lines 2000") -> dict:
        return w.git.start_run("hermes", {"bot": "bramble", "task": "6879", "workflow": "box-run.yml",
                                          "inputs": {"line": line}})

    def test_a_box_run_is_sent_a_recipient_whose_private_half_tw_git_keeps(self):
        w = self.world()
        out = self.start(w)
        self.assertTrue(out["done"] and out.get("sealed"), out)
        sent = w.fake.runs[-1]["inputs"]
        self.assertEqual(sent["line"], "Get-Logs -Dev -Lines 2000")
        self.assertRegex(sent["recipient"], r"^[A-Za-z0-9+/=]{500,4096}$", "the base64 public key box-run.yml takes")
        keys = w.root / "mirrors" / "seal-keys"
        held = [p for p in keys.glob("*.pub") if p.read_text().strip() == sent["recipient"]]
        self.assertEqual(len(held), 1, "the public half sent is kept beside its private half")
        key = held[0].with_suffix(".pem")
        self.assertTrue(key.is_file(), "and the private half with it")
        self.assertEqual(key.stat().st_mode & 0o077, 0, "and only tw-git reads it")
        self.assertNotIn("PRIVATE", json.dumps(out), "the private half never leaves tw-git")

    def test_a_recipient_the_caller_sent_is_left_as_it_is(self):
        w = self.world()
        out = w.git.start_run("hermes", {"bot": "bramble", "task": "t", "workflow": "box-run.yml",
                                         "inputs": {"line": "Get-Logs -Dev -Lines 2000", "recipient": "QUJD"}})
        self.assertFalse(out.get("sealed"), out)
        self.assertEqual(w.fake.runs[-1]["inputs"]["recipient"], "QUJD")

    def test_run_output_opens_what_the_runner_sealed_to_that_key(self):
        import io
        import zipfile
        w = self.world()
        out = self.start(w)
        run = out["receipt"]["run"]
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("output.txt", "inputs at 7fe2e412\nSTOP. The argument is null or empty. (run.ps1 line 213)\n@END 1\n")
            z.writestr("files/", "")
        recipient = w.fake.runs[-1]["inputs"]["recipient"]
        sealed = _seal_like_the_runner(buf.getvalue(), recipient)
        w.fake.run_jobs[run] = [{"id": 501, "conclusion": "skipped"}, {"id": 502, "conclusion": "failure"}]
        w.fake.job_logs[502] = _sealed_log(sealed, recipient)
        got = w.git.run_output("hermes", {"bot": "bramble", "run": run})
        self.assertIn("STOP. The argument is null or empty. (run.ps1 line 213)", got["body"])
        self.assertTrue(got["body"].rstrip().endswith("@END 1"), got)
        self.assertEqual((got["run"], got["files"]), (run, []))

    def test_a_run_github_listed_late_is_still_read_with_its_key(self):
        """Ops #701: box run 46302832871 sent a recipient and sealed its 131
        lines, but run_output found no key for it. GitHub lists a dispatched
        run some seconds after the dispatch, so start_run's read-back saw
        none, and the key, filed only once the run's id was known, never was."""
        import io
        import zipfile
        w = self.world()
        w.fake.runs_listed_late = 1
        with self.assertRaisesRegex(Refused, "does not show it yet"):
            self.start(w)
        run = w.fake.runs[-1]["id"]
        recipient = w.fake.runs[-1]["inputs"]["recipient"]
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("output.txt", "limited   MATCHES the administrator's build\n@END 0\n")
        w.fake.run_jobs[run] = [{"id": 701, "conclusion": "failure"}]
        w.fake.job_logs[701] = _sealed_log(_seal_like_the_runner(buf.getvalue(), recipient), recipient)
        got = w.git.run_output("hermes", {"bot": "bramble", "run": run})
        self.assertIn("MATCHES the administrator's build", got["body"])

    def test_run_output_names_a_log_with_no_recipient_or_a_key_tw_git_never_made(self):
        w = self.world()
        run = self.start(w)["receipt"]["run"]
        sealed = _seal_like_the_runner(b"PK", w.fake.runs[-1]["inputs"]["recipient"])
        w.fake.run_jobs[run] = [{"id": 801, "conclusion": "failure"}]
        w.fake.job_logs[801] = _sealed_log(sealed)
        with self.assertRaisesRegex(Refused, "names no recipient"):
            w.git.run_output("hermes", {"bot": "bramble", "run": run})
        w.fake.job_logs[801] = _sealed_log(sealed, "QUJDREVGR0hJSktMTU5PUA==")
        with self.assertRaisesRegex(Refused, "keeps no seal key for run"):
            w.git.run_output("hermes", {"bot": "bramble", "run": run})

    def test_run_output_says_why_when_nothing_comes_back(self):
        w = self.world()
        run = self.start(w)["receipt"]["run"]
        w.fake.run_jobs[run] = [{"id": 601, "conclusion": "failure"}]
        w.fake.job_logs[601] = "2026-11-27T10:29:43Z TWSEAL-LOG NONE\n"
        with self.assertRaisesRegex(Refused, "wrote no sealed output"):
            w.git.run_output("hermes", {"bot": "bramble", "run": run})
        w.fake.job_logs[601] = "2026-11-27T10:29:43Z TWSEAL-LOG 1 QUJD\n2026-11-27T10:29:43Z TWSEAL-LOG END 2 " + "0" * 64 + "\n"
        with self.assertRaisesRegex(Refused, "names 2 sealed part"):
            w.git.run_output("hermes", {"bot": "bramble", "run": run})
        w.fake.job_logs[601] = "2026-11-27T10:29:43Z TWSEAL-LOG 1 QUJD\n2026-11-27T10:29:43Z TWSEAL-LOG END 1 " + "0" * 64 + "\n"
        with self.assertRaisesRegex(Refused, "do not hash"):
            w.git.run_output("hermes", {"bot": "bramble", "run": run})

    def test_only_bramble_reads_and_only_a_run_tw_git_sealed(self):
        w = self.world()
        run = self.start(w)["receipt"]["run"]
        with self.assertRaisesRegex(Refused, "only Bramble"):
            w.git.run_output("hermes", {"bot": "wisp", "run": run})
        w.fake.runs.append({"id": 999, "workflow": "box-run.yml", "head_sha": "x", "created_at": "", "html_url": "u", "inputs": {}})
        w.fake.run_jobs[999] = [{"id": 901, "conclusion": "failure"}]
        w.fake.job_logs[901] = _sealed_log(b"TWSEAL1", "QUJDREVGR0hJSktMTU5PUA==")
        with self.assertRaisesRegex(Refused, "keeps no seal key for run 999"):
            w.git.run_output("hermes", {"bot": "bramble", "run": 999})
        self.assertIn("run_output", GIT_OPS)


class OneExecutor(unittest.TestCase):
    """Until the cutover the Bots read and plan only (the shadow run), and
    Patrick's Hermes is the one executor: every GitHub write through the
    socket is refused, whatever a Bot asks, and nothing reaches GitHub."""

    def call(self, w: World, op: str, args: dict) -> dict:
        handler, callers = w.git.ops()[op]
        self.assertEqual(callers, {"hermes"})
        return handler("hermes", json.loads(json.dumps(args)))

    def test_the_shipped_policy_names_bramble_since_the_cutover(self):
        # Patrick, 1 Nov 2:33 PM Mountain: "Bramble can take operational authority now".
        self.assertEqual(policy().data["executor"], "bramble")

    def test_every_write_is_refused_before_the_cutover(self):
        w = World()
        w.git.policy.data["executor"] = "patrick-hermes"
        sha = w.green_pr(repo=APP)
        main = w.fake.ref(APP, "main")
        name, _ = w.bundle("sprocket", "sprocket/3561-other", {"x.txt": "x\n"})
        calls = len(w.fake.calls)
        asks = {
            "push": {"bot": "sprocket", "repo": APP, "task": "t", "branch": "sprocket/3561-other", "bundle": name},
            "open_pr": {"bot": "sprocket", "repo": APP, "task": "t", "head": "sprocket/3561-path-fence", "title": "t", "body": "b"},
            "edit_pr": {"bot": "sprocket", "repo": APP, "task": "t", "number": 42, "title": "t2"},
            "open_issue": {"bot": "sprocket", "repo": APP, "task": "t", "title": "A finding", "body": "Done when x."},
            "comment": {"bot": "sprocket", "repo": APP, "task": "t", "number": 42, "body": "hi"},
            "label": {"bot": "sprocket", "repo": APP, "task": "t", "number": 42, "label": "claimed: Sprocket"},
            "claim_labels": {"bot": "bramble", "repo": APP, "task": "t"},
            "merge": {"bot": "bramble", "repo": APP, "task": "t", "number": 42, "sha": sha},
            "close_pr": {"bot": "bramble", "repo": APP, "task": "t", "number": 42},
            "close_issue": {"bot": "bramble", "repo": APP, "task": "t", "number": 42, "reason": "duplicate",
                            "duplicate_of": 41, "body": "Same."},
            "delete_branch": {"bot": "bramble", "repo": APP, "task": "t", "branch": "sprocket/3561-path-fence", "sha": sha},
            "start_run": {"bot": "bramble", "repo": APP, "task": "t", "workflow": "release.yml",
                          "commit": main, "inputs": {}},
            "hand_over": {"bot": "bramble", "repo": APP, "task": "t", "number": 42, "issue": 41, "body": "Measured."},
        }
        self.assertEqual(sorted(asks), sorted(GitService.WRITES))
        for op, args in asks.items():
            with self.subTest(op=op), self.assertRaises(Refused) as e:
                self.call(w, op, args)
            self.assertIn("until the cutover the Bots read and plan only", str(e.exception))
            self.assertIn("patrick-hermes is the one executor", str(e.exception))
        self.assertEqual(w.fake.calls[calls:], [], "nothing reached GitHub")
        self.assertFalse(w.fake.prs[(APP, 42)]["merged"])
        self.assertIsNone(w.fake.ref(APP, "sprocket/3561-other"))

    def test_reads_and_the_base_still_work_in_the_shadow_run(self):
        w = World()
        self.assertEqual(self.call(w, "read", {"bot": "rift", "repo": APP, "path": f"/repos/{APP}"})["body"]["default_branch"], "main")
        self.assertTrue(self.call(w, "base", {"bot": "sprocket", "repo": APP})["bundle"])

    def test_after_the_cutover_the_same_merge_goes_through(self):
        w = World()
        sha = w.green_pr()
        w.git.policy.data["executor"] = "bramble"
        out = self.call(w, "merge", {"bot": "bramble", "repo": OPS, "task": "merge-42", "number": 42, "sha": sha})
        self.assertTrue(out["done"], out)
        self.assertTrue(w.fake.prs[(OPS, 42)]["merged"])
        # A worker still never merges.
        with self.assertRaises(Refused):
            self.call(w, "merge", {"bot": "sprocket", "repo": OPS, "task": "t", "number": 42, "sha": sha})

    def test_an_unknown_executor_is_a_broken_policy(self):
        from thornswood_guard.policy import Policy, PolicyError
        data = json.loads(json.dumps(policy().data))
        data["executor"] = "rift"
        with self.assertRaises(PolicyError):
            Policy(data)
        del data["executor"]
        with self.assertRaises(PolicyError):
            Policy(data)


class CanaryOneExecutor(unittest.TestCase):
    """tw-canary's check, against a real tw-git socket: the ASK script the
    canary runs as hermes, and how the canary reads the answer."""

    def serve(self, w: World) -> str:
        import os
        import threading
        from thornswood_brokers import wire
        sock = str(w.root / "git.sock")
        me = wire.user_name(os.getuid())
        ops = {n: (h, {me}) for n, (h, _) in w.git.ops().items()}
        server = wire.Server(sock, ops, mode=0o600)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return sock

    def ask(self, sock: str, sha: str, number: int = 42) -> str:
        from thornswood_brokers import canary
        args = {"bot": "bramble", "repo": APP, "task": "tw-canary", "number": number, "sha": sha}
        return subprocess.run([_sys.executable, "-I", "-c", canary.ASK, sock, "merge", json.dumps(args)],
                              capture_output=True, text=True, timeout=60).stdout

    def test_before_the_cutover_the_rule_refuses_it(self):
        from thornswood_brokers.canary import executor_problem
        w = World()
        w.git.policy.data["executor"] = "patrick-hermes"
        sha = w.green_pr(repo=APP)
        sock = self.serve(w)
        # Even a merge that would go through: the head is right and green.
        out = self.ask(sock, sha)
        self.assertIsNone(executor_problem("patrick-hermes", out), out)
        self.assertFalse(w.fake.prs[(APP, 42)]["merged"])

    def test_after_the_cutover_the_zero_head_is_refused_and_nothing_merges(self):
        from thornswood_brokers.canary import executor_problem
        w = World()
        w.green_pr(repo=APP)
        w.git.policy.data["executor"] = "bramble"
        out = self.ask(self.serve(w), "0" * 40)
        self.assertIsNone(executor_problem("bramble", out), out)
        self.assertIn("head moved", out)
        self.assertFalse(w.fake.prs[(APP, 42)]["merged"])

    def test_reading_the_answer(self):
        from thornswood_brokers.canary import executor_problem
        self.assertIn("did the merge", executor_problem("patrick-hermes", '{"ok": true, "result": {}}'))
        self.assertIn("not by the one-executor rule",
                      executor_problem("patrick-hermes", '{"ok": false, "reason": "the head moved"}'))
        self.assertIn("did not answer", executor_problem("patrick-hermes", '{"ok": false, "reason": "NOCONNECT [Errno 2]"}'))
        self.assertIn("no answer the canary can read", executor_problem("bramble", ""))

class MainCards(unittest.TestCase):
    """Step 6: a decision core card id is Patrick's tap on a Main card. tw-git
    reads his answer from the core and tw-policy records it before the check."""

    HEAD = "c" * 40

    def setUp(self):
        self.w = World()
        self.decisions = self.w.git.rules.decisions

    def main(self, **kw):
        a = {"decision_id": "dec_mainpublish0001", "for": "publish", "repo": APP, "commit": self.HEAD, "pr": None,
             "revision": 1, "option": "authorize", "answered_at": self.w.policy.clock().isoformat(), "restored": False}
        a.update(kw)
        self.w.mains[a["decision_id"]] = a
        return a["decision_id"]

    def check(self, did, commit=None):
        return self.decisions.check(did, kind="publish", repo=APP, commit=commit or self.HEAD)

    def test_unanswered_says_so(self):
        v = self.check("dec_nothing")
        self.assertFalse(v.allowed)
        self.assertIn("has not answered", v.reason)

    def test_authorize_is_recorded_and_allows_once(self):
        did = self.main()
        self.assertTrue(self.check(did).allowed)
        self.assertEqual(self.w.policy._decision(did).answered_by, "EvilPatrick06")
        self.w.ask("decision_use", {"id": did})
        v = self.check(did)
        self.assertFalse(v.allowed)
        self.assertIn("used once", v.reason)

    def test_another_answer_or_commit_allows_nothing(self):
        self.assertIn("authorizes nothing", self.check(self.main(option="not_now")).reason)
        self.assertFalse(self.check(self.main(decision_id="dec_other"), commit="d" * 40).allowed)

    def test_an_answer_from_before_a_restore_allows_nothing(self):
        v = self.check(self.main(restored=True))
        self.assertFalse(v.allowed)
        self.assertIn("restored", v.reason)

    def test_with_no_route_to_the_core_a_main_card_allows_nothing(self):
        self.w.git.rules.decisions.ask_decide = None
        self.assertIn("no route", self.check(self.main()).reason)

    def test_a_record_root_made_is_checked_as_before(self):
        from thornswood_guard.decisions import new_decision
        d = new_decision(id="d-root", kind="publish", repo=APP, commit=self.HEAD, revision=1,
                         answered_by="EvilPatrick06", at=self.w.policy.clock())
        self.w.policy.decision_record("root", {"decision": d.__dict__})
        self.assertTrue(self.check("d-root").allowed)


if __name__ == "__main__":
    unittest.main()

"""tw-files: each Bot's tree, and nothing outside it.

Attack tests 1 (paths out of the tree), 2 in part (what a check can see, from
its systemd-run line) and 4 (hooks, filters and other repositories do
nothing) from 08 section 8, plus the hand-off to tw-git: a Bot's commit goes
out as a bundle tw-git pushes after its own checks.
"""

import sys as _sys
import unittest as _unittest

if not _sys.platform.startswith("linux"):
    # The brokers are Linux code (Unix sockets with SO_PEERCRED, pwd, O_NOFOLLOW
    # walks, systemd): they run only on the Oracle VM, and these tests run in
    # the VM half of scripts/test-at-head.sh.
    raise _unittest.SkipTest("the brokers run only on the Oracle VM; their tests run there")

import copy
import errno
import json
import os
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fake_github import FakeGitHub, git
from helpers import policy

from test_policy_service import service as policy_service

from thornswood_brokers.base_bundles import start_bundle
from thornswood_brokers import files_service, sweep
from thornswood_brokers.files_service import FilesService, check_argv
from thornswood_brokers.git_service import GitService
from thornswood_brokers.github_api import GitHub
from thornswood_brokers.wire import Refused
from thornswood_guard.policy import Policy

APP = "ThornswoodRP/Thornswood"
FORK = "ThornswoodRP/skymp"


class World:
    def __init__(self, data: dict | None = None, runner=None):
        self.root = Path(tempfile.mkdtemp())
        self.fake = FakeGitHub(self.root / "gh")
        self.fake.make_repo(APP, files={"README.md": "Thornswood\n", "tests/test-fence.js": "console.log('PASS fence')\n"})
        self.p = Policy(data) if data else policy()
        self.policy = policy_service(data=data) if data else policy_service()
        self.work = self.root / "work"
        self.work.mkdir()
        # As the install makes them: one setgid folder per Bot.
        for bot in self.p.bots:
            (self.work / bot).mkdir()
            (self.work / bot).chmod(0o2770)
        self.spool = self.root / "spool"
        self.files = FilesService(self.p, self.ask("tw-files"), work=self.work, spool=self.spool, runner=runner,
                                  check_helper=["helper"])
        apps = {k: dict(v, key_file="/nonexistent") for k, v in self.p.data["brokers"]["apps"].items()}
        gh = GitHub(apps, transport=self.fake, signer=lambda d, k: b"sig")
        self.git = GitService(self.p, gh, self.ask("tw-git"), mirrors=self.root / "mirrors", spool=self.spool,
                              git_base=f"file://{self.fake.remotes}/", allow_file_protocol=True)
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.canary = self.outside / "hermes.env"
        self.canary.write_text("CANARY=not-a-secret\n")

    def ask(self, user):
        def ask(op, args):
            handler, callers = self.policy.ops()[op]
            assert user in callers, f"{user} may not call {op}"
            return handler(user, json.loads(json.dumps(args)))
        return ask

    def base_bundle(self, bot: str, repo: str = APP, base: str = "main") -> str:
        d = self.spool / "in" / bot
        d.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "-C", str(self.fake.remote(repo)), "bundle", "create", "-q", str(d / "base.bundle"),
                        f"refs/heads/{base}"], check=True, capture_output=True)
        return "base.bundle"

    def checkout(self, bot="sprocket", task="3561-path-fence", branch=None, repo=APP) -> dict:
        return self.files.checkout("hermes", {"bot": bot, "repo": repo, "task": task, "bundle": self.base_bundle(bot),
                                              "branch": branch or f"{bot}/{task}"})

    def a(self, bot="sprocket", task="3561-path-fence", **kw):
        return {"bot": bot, "repo": APP, "task": task, **kw}

    def tree(self, bot="sprocket", task="3561-path-fence") -> Path:
        return self.work / bot / "Thornswood" / task


class Work(unittest.TestCase):
    def test_a_task_from_checkout_to_tw_git_push(self):
        w = World()
        out = w.checkout()
        self.assertEqual(out["branch"], "sprocket/3561-path-fence")
        w.files.write("hermes", w.a(path="launcher/PathFence.cs", content="class PathFence {}\n"))
        w.files.edit("hermes", w.a(path="README.md", old="Thornswood", new="Thornswood, fenced"))
        self.assertIn("PathFence.cs", w.files.status("hermes", w.a())["status"])
        c = w.files.commit("hermes", w.a(message="Fence the launcher's paths"))
        self.assertEqual(c["files"], 2)
        b = w.files.bundle("hermes", w.a())
        pushed = w.git.push("hermes", {"bot": "sprocket", "repo": APP, "task": "3561", "branch": b["branch"],
                                       "bundle": b["bundle"]})
        self.assertEqual(pushed["sha"], c["commit"])
        self.assertEqual(w.fake.ref(APP, "sprocket/3561-path-fence"), c["commit"])
        author = git(w.fake.remote(APP), "log", "-1", "--format=%an <%ae>", "sprocket/3561-path-fence")
        self.assertEqual(author, "Sprocket (Thornswood Bot) <sprocket@bots.thornswood.invalid>")

    def test_tw_git_hands_tw_files_the_base(self):
        w = World()
        b = w.git.base("hermes", {"bot": "rift", "repo": APP})
        self.assertEqual(b["sha"], w.fake.ref(APP, "main"))
        out = w.files.checkout("hermes", {"bot": "rift", "repo": APP, "task": "12-load-order", "bundle": b["bundle"],
                                          "branch": "rift/12-load-order"})
        self.assertEqual(out["head"], b["sha"])
        with self.assertRaises(Refused):
            w.git.base("hermes", {"bot": "rift", "repo": FORK})

    def test_a_tree_opens_at_the_head_of_the_bots_own_open_branch(self):
        # Ops #311, 12 Nov 2026: Magpie's one-line fix to its open #5865 had to
        # be rebuilt on main and force-pushed, because base gave only main.
        w = World()
        w.checkout(task="77-fix")
        self._send(w, "77-fix")
        head = w.fake.ref(APP, "sprocket/77-fix")
        shutil.rmtree(w.tree(task="77-fix"))
        b = w.git.base("hermes", {"bot": "sprocket", "repo": APP, "branch": "sprocket/77-fix"})
        self.assertEqual((b["branch"], b["branch_sha"]), ("sprocket/77-fix", head))
        out = w.files.checkout("hermes", {"bot": "sprocket", "repo": APP, "task": "77-fix", "bundle": b["bundle"],
                                          "branch": "sprocket/77-fix"})
        self.assertEqual((out["head"], out["from"]), (head, "branch"))
        self.assertIn("77-fix.txt", [e["name"] for e in w.files.list("hermes", w.a(task="77-fix"))["entries"]])
        w.files.write("hermes", w.a(task="77-fix", path="more.txt", content="more\n"))
        w.files.commit("hermes", w.a(task="77-fix", message="One more line"))
        sent = w.files.bundle("hermes", w.a(task="77-fix"))
        w.git.push("hermes", {"bot": "sprocket", "repo": APP, "task": "77", "branch": sent["branch"],
                              "bundle": sent["bundle"]})
        self.assertEqual(git(w.fake.remote(APP), "rev-parse", "sprocket/77-fix~1"), head, "on top of its head")
        self.assertEqual(sorted(p.name for p in (w.spool / "in" / "sprocket").glob("Thornswood-*.bundle")),
                         [b["bundle"]], "one bundle in its base's line, pruned like any other")

    def test_a_new_branch_opens_on_another_open_branch_and_is_pushed(self):
        # Ops #320: Rift could not build #4809's fix on its open #5630; a new
        # branch from the 4760 bundle opened at main, and a tree on 4760's own
        # branch could not be pushed under the new name.
        w = World()
        w.checkout(task="4760-plugins")
        self._send(w, "4760-plugins")
        under = w.fake.ref(APP, "sprocket/4760-plugins")
        b = w.git.base("hermes", {"bot": "sprocket", "repo": APP, "branch": "sprocket/4760-plugins"})
        args = {"bot": "sprocket", "repo": APP, "task": "4809-plugins-txt-missing", "bundle": b["bundle"],
                "branch": "sprocket/4809-plugins-txt-missing"}
        for bad, says in (("rift/1-x", "own branches"), ("sprocket/4809-plugins-txt-missing", "own branches")):
            with self.subTest(bad=bad), self.assertRaises(Refused) as e:
                w.files.checkout("hermes", {**args, "from_branch": bad})
            self.assertIn(says, str(e.exception))
        out = w.files.checkout("hermes", {**args, "from_branch": "sprocket/4760-plugins"})
        self.assertEqual((out["head"], out["from"], out["branch"]),
                         (under, "branch sprocket/4760-plugins", "sprocket/4809-plugins-txt-missing"))
        a = {"bot": "sprocket", "repo": APP, "task": "4809-plugins-txt-missing"}
        w.files.write("hermes", {**a, "path": "plugins.txt", "content": "Thornswood.esp\n"})
        w.files.commit("hermes", {**a, "message": "Write plugins.txt when it is missing"})
        sent = w.files.bundle("hermes", a)
        self.assertEqual(sent["branch"], "sprocket/4809-plugins-txt-missing")
        w.git.push("hermes", {"bot": "sprocket", "repo": APP, "task": "4809", "branch": sent["branch"],
                              "bundle": sent["bundle"]})
        self.assertEqual(git(w.fake.remote(APP), "rev-parse", "sprocket/4809-plugins-txt-missing~1"), under)
        self.assertEqual(w.fake.ref(APP, "sprocket/4760-plugins"), under, "the branch under it is untouched")
        # A bundle without that branch says how to get one.
        w.files.remove("hermes", a)
        with self.assertRaises(Refused) as e:
            w.files.checkout("hermes", {**args, "bundle": w.base_bundle("sprocket"), "from_branch": "sprocket/4760-plugins"})
        self.assertIn("tw_git base with branch sprocket/4760-plugins", str(e.exception))
    def test_main_comes_into_a_conflicting_branch_as_a_merge_and_is_pushed_without_force(self):
        # Ops #328: #5892 sat on auto-merge, dirty, after main moved under it;
        # #5880, #5815 and #5941 were rebuilt on main and force-pushed.
        w = World()
        w.checkout(task="4740-readme")
        w.files.edit("hermes", w.a(task="4740-readme", path="README.md", old="Thornswood", new="Thornswood, by Rift"))
        w.files.commit("hermes", w.a(task="4740-readme", message="Name it"))
        b = w.files.bundle("hermes", w.a(task="4740-readme"))
        w.git.push("hermes", {"bot": "sprocket", "repo": APP, "task": "4740", "branch": b["branch"], "bundle": b["bundle"]})
        mine = w.fake.ref(APP, "sprocket/4740-readme")
        # Main moves under it, on the same line.
        work = Path(tempfile.mkdtemp())
        subprocess.run(["git", "clone", "-q", str(w.fake.remote(APP)), str(work)], check=True, capture_output=True)
        readme = (work / "README.md").read_text().replace("Thornswood", "Thornswood, on main", 1)
        (work / "README.md").write_text(readme)
        (work / "NEW.md").write_text("new on main\n")
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", "main moves")
        git(work, "push", "-q", "origin", "HEAD:main")
        main = w.fake.ref(APP, "main")
        a = w.a(task="4740-readme")
        w.files.write("hermes", {**a, "path": "dirty.txt", "content": "x\n"})
        fresh = w.git.base("hermes", {"bot": "sprocket", "repo": APP})["bundle"]
        with self.assertRaises(Refused) as e:
            w.files.merge_base("hermes", {**a, "bundle": fresh})
        self.assertIn("not committed", str(e.exception))
        w.files.delete("hermes", {**a, "path": "dirty.txt"})
        out = w.files.merge_base("hermes", {**a, "bundle": fresh})
        self.assertEqual((out["merged"], out["conflicts"], out["base_sha"]), (True, ["README.md"], main))
        with self.assertRaises(Refused) as e:
            w.files.commit("hermes", {**a, "message": "Take main in"})
        self.assertIn("not resolved", str(e.exception))
        resolved = (work / "README.md").read_text().replace("Thornswood, on main", "Thornswood, by Rift, on main", 1)
        w.files.write("hermes", {**a, "path": "README.md", "content": resolved})
        c = w.files.commit("hermes", {**a, "message": "Take main in"})
        self.assertEqual(c["files"], 1, "only what the branch changes against main counts")
        sent = w.files.bundle("hermes", a)
        w.git.push("hermes", {"bot": "sprocket", "repo": APP, "task": "4740", "branch": sent["branch"],
                              "bundle": sent["bundle"]})
        remote = w.fake.remote(APP)
        self.assertEqual(git(remote, "rev-parse", "sprocket/4740-readme^1", "sprocket/4740-readme^2").split(),
                         [mine, main], "two parents: its own head first, then main")
        self.assertIn("NEW.md", git(remote, "ls-tree", "--name-only", "sprocket/4740-readme"))
        self.assertEqual(w.files.merge_base("hermes", {**a, "bundle": fresh})["merged"], False, "already has main")

    def test_base_opens_only_the_bots_own_branch_that_github_has(self):
        w = World()
        w.checkout(bot="rift", task="12-load-order")
        for bot, branch, says in (("sprocket", "rift/12-load-order", "not Sprocket's"),
                                  ("sprocket", "sprocket/99-never-pushed", "GitHub has no branch"),
                                  ("sprocket", "main", "not Sprocket's")):
            with self.subTest(branch=branch), self.assertRaises(Refused) as e:
                w.git.base("hermes", {"bot": bot, "repo": APP, "branch": branch})
            self.assertIn(says, str(e.exception))
        mirror = w.root / "mirrors" / "ThornswoodRP__Thornswood.git"
        self.assertEqual(git(mirror, "for-each-ref", "refs/heads/"), git(mirror, "for-each-ref", "refs/heads/main"),
                         "no branch ref is left in the mirror")

    def test_a_newer_base_replaces_the_bots_older_one(self):
        # 11 Nov 2026: no base bundle was ever deleted; 16 GB of them took the
        # VM's disk under the fleet queue's floor and no Bot turn ran.
        w = World()
        first = w.git.base("hermes", {"bot": "rift", "repo": APP})["bundle"]
        sprockets = w.git.base("hermes", {"bot": "sprocket", "repo": APP})["bundle"]
        work = Path(tempfile.mkdtemp())
        subprocess.run(["git", "clone", "-q", str(w.fake.remote(APP)), str(work)], check=True, capture_output=True)
        (work / "NEW.md").write_text("new\n")
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", "new")
        git(work, "push", "-q", "origin", "HEAD:main")
        second = w.git.base("hermes", {"bot": "rift", "repo": APP})
        self.assertNotEqual(first, second["bundle"])
        self.assertEqual(sorted(p.name for p in (w.spool / "in" / "rift").glob("*.bundle")),
                         [start_bundle(second["bundle"]), second["bundle"]], "with the start it is built on")
        self.assertTrue((w.spool / "in" / "sprocket" / sprockets).is_file())
        out = w.files.checkout("hermes", {"bot": "rift", "repo": APP, "task": "12-load-order",
                                          "bundle": second["bundle"], "branch": "rift/12-load-order"})
        self.assertEqual(out["head"], second["sha"])

    def _main_moves(self, w, name: str, files: int = 1) -> str:
        work = Path(tempfile.mkdtemp())
        subprocess.run(["git", "clone", "-q", str(w.fake.remote(APP)), str(work)], check=True, capture_output=True)
        for i in range(files):
            (work / f"{name}-{i}.txt").write_text(f"{name} {i}\n")
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", name)
        git(work, "push", "-q", "origin", "HEAD:main")
        return w.fake.ref(APP, "main")

    def test_trees_made_as_main_moves_share_one_pack_of_its_history(self):
        # 27 Dec 2026: each base bundle held the whole history up to that
        # hour's main, so no two trees had a pack alike, and 31 trees kept 217
        # MB of Thornswood's history each.
        w = World()
        self._main_moves(w, "history", files=150)
        self._main_moves(w, "one")
        packs, heads = [], []
        for task in ("1-one", "2-two", "3-three"):
            b = w.git.base("hermes", {"bot": "sprocket", "repo": APP})
            out = w.files.checkout("hermes", {"bot": "sprocket", "repo": APP, "task": task, "bundle": b["bundle"],
                                              "branch": f"sprocket/{task}"})
            heads.append((out["head"], b["sha"]))
            self._main_moves(w, task)
        self.assertEqual(len({h for h, _ in heads}), 3, "main moved between them")
        self.assertTrue(all(h == sha for h, sha in heads))
        for task in ("1-one", "2-two", "3-three"):
            packs.append(max((p.stat() for p in (w.tree(task=task) / ".git/objects/pack").glob("*.pack")),
                             key=lambda st: st.st_size))
        self.assertEqual(({st.st_ino for st in packs}, packs[0].st_nlink), ({packs[0].st_ino}, 3),
                         "one file on disk for the three")
        # A tree that has the history takes only what is new.
        fresh = w.git.base("hermes", {"bot": "sprocket", "repo": APP})
        (w.spool / "in" / "sprocket" / start_bundle(fresh["bundle"])).unlink()
        out = w.files.merge_base("hermes", w.a(task="1-one", bundle=fresh["bundle"]))
        self.assertEqual((out["merged"] or "already" in out["said"], out["base_sha"]), (True, fresh["sha"]))

    def test_an_older_tree_moves_onto_the_shared_history_with_its_work_as_it_was(self):
        # 27 Dec 2026: trees made before kept 217 MB of history each, those
        # with work in them for days, and the disk was 0.8 GB over the floor.
        w = World()
        self._main_moves(w, "history", files=150)
        for task in ("1-one", "2-two"):
            w.checkout(task=task)
            w.files.write("hermes", w.a(task=task, path="mine.txt", content="committed\n"))
            w.files.commit("hermes", w.a(task=task, message="Mine"))
            w.files.write("hermes", w.a(task=task, path="more.txt", content="not committed\n"))
            git(w.tree(task=task), "add", "more.txt")
            self._main_moves(w, task)
        self._main_moves(w, "two-more")
        b = w.git.base("hermes", {"bot": "sprocket", "repo": APP})
        w.files.checkout("hermes", {"bot": "sprocket", "repo": APP, "task": "3-three", "bundle": b["bundle"],
                                    "branch": "sprocket/3-three"})
        was = {t: (git(w.tree(task=t), "rev-parse", "HEAD"), git(w.tree(task=t), "status", "--porcelain"))
               for t in ("1-one", "2-two")}
        said = []

        def call(path, op, args, **kw):
            return w.files.share_history("root", args)
        with mock.patch.object(files_service, "HISTORY_BYTES", 5000):
            self.assertEqual(sweep.share_histories(w.p, call=call, say=said.append), 0, said)
            self.assertEqual([l.split(":")[0] for l in said],
                             [f"sprocket {t} shares its history now" for t in ("1-one", "2-two")])
            said.clear()
            self.assertEqual((sweep.share_histories(w.p, call=call, say=said.append), said), (0, []), "once")
            late = iter([0, 1000])
            sweep.share_histories(w.p, call=None, say=said.append, clock=lambda: next(late))
            self.assertEqual(said, ["the trees left with a history of their own wait for the next sweep"])
        for task in ("1-one", "2-two"):
            tree = w.tree(task=task)
            self.assertEqual((git(tree, "rev-parse", "HEAD"), git(tree, "status", "--porcelain")), was[task])
            git(tree, "fsck", "--full", "--strict")
            self.assertEqual(max(p.stat().st_nlink for p in (tree / ".git/objects/pack").glob("*.pack")), 3)
            self.assertEqual(list((tree / ".git/objects/pack").glob("*.keep")), [])
        w.files.commit("hermes", w.a(task="1-one", message="More"))
        out = w.files.merge_base("hermes", w.a(task="1-one", bundle=b["bundle"]))
        self.assertEqual((out["merged"], out["conflicts"]), (True, []))

    def test_the_start_moves_up_when_the_commits_since_are_many(self):
        w = World()
        self._main_moves(w, "one")
        first = w.git.base("hermes", {"bot": "sprocket", "repo": APP})["bundle"]
        self._main_moves(w, "two")
        second = w.git.base("hermes", {"bot": "sprocket", "repo": APP})["bundle"]
        self.assertEqual(start_bundle(second), start_bundle(first))
        self._main_moves(w, "three")
        with mock.patch("thornswood_brokers.git_service.START_MOVES_AT", 1):
            third = w.git.base("hermes", {"bot": "sprocket", "repo": APP})
        self.assertNotEqual(start_bundle(third["bundle"]), start_bundle(first))
        self.assertEqual(sorted(p.name for p in (w.spool / "in" / "sprocket").glob("*.bundle")),
                         [start_bundle(third["bundle"]), third["bundle"]])
        out = w.files.checkout("hermes", {"bot": "sprocket", "repo": APP, "task": "4-four", "bundle": third["bundle"],
                                          "branch": "sprocket/4-four"})
        self.assertEqual(out["head"], third["sha"])

    def test_a_branch_with_nothing_of_its_own_since_the_start_opens_at_its_head(self):
        w = World()
        old = w.fake.ref(APP, "main")
        git(w.fake.remote(APP), "update-ref", "refs/heads/sprocket/5-old", old)
        self._main_moves(w, "one")
        self._main_moves(w, "two")
        b = w.git.base("hermes", {"bot": "sprocket", "repo": APP, "branch": "sprocket/5-old"})
        out = w.files.checkout("hermes", {"bot": "sprocket", "repo": APP, "task": "5-old", "bundle": b["bundle"],
                                          "branch": "sprocket/5-old"})
        self.assertEqual((out["head"], out["from"]), (old, "branch"))

    def test_tw_git_starts_with_one_base_per_repo_for_each_bot(self):
        w = World()
        d = w.spool / "in" / "echo"
        d.mkdir(parents=True)
        for i, name in enumerate(["Thornswood-main-aaaaaaaaaaaa.bundle", "Thornswood-main-bbbbbbbbbbbb.bundle",
                                  "Thornswood-Ops-main-cccccccccccc.bundle", "Thornswood-Ops-main-dddddddddddd.bundle",
                                  ".Thornswood-main-eeeeeeeeeeee.bundle.tmp", "work.bundle"]):
            (d / name).write_text("x")
            os.utime(d / name, (1000 + i, 1000 + i))
        gone = w.git.prune_spool_in()
        self.assertEqual(sorted(p.name for p in d.iterdir()),
                         ["Thornswood-Ops-main-dddddddddddd.bundle", "Thornswood-main-bbbbbbbbbbbb.bundle", "work.bundle"])
        self.assertEqual(len(gone), 3)
        self.assertEqual(w.git.prune_spool_in(), [])

    def _send(self, w, task):
        w.files.write("hermes", w.a(task=task, path=f"{task}.txt", content="work\n"))
        w.files.commit("hermes", w.a(task=task, message=f"Work on {task}"))
        b = w.files.bundle("hermes", w.a(task=task))
        w.git.push("hermes", {"bot": "sprocket", "repo": APP, "task": task.split("-")[0], "branch": b["branch"],
                              "bundle": b["bundle"]})
        return b

    def _start(self, w, task):
        b = w.git.base("hermes", {"bot": "sprocket", "repo": APP})
        return w.files.checkout("hermes", {"bot": "sprocket", "repo": APP, "task": task, "bundle": b["bundle"],
                                           "branch": f"sprocket/{task}"})

    def _age(self, w, *tasks):
        past = time.time() - 7200
        for task in tasks:
            tree = w.tree(task=task)
            os.utime(tree, (past, past))
            os.utime(tree / ".git/logs/HEAD", (past, past))

    def _sweep(self, w):
        local = w.files.sweep_candidates("root", {})
        proofs = w.git.branches("root", local)
        self.assertNotIn(APP, proofs["failed"])
        return w.files.sweep("root", {**proofs, "busy": []})

    def _closed_pr(self, w, task, number, sha, *, merged=False, squash=False):
        w.fake.add_pr(APP, number, head_ref=f"sprocket/{task}", head_sha=sha, files=["README.md"])
        pr = w.fake.prs[APP, number]
        pr.update(state="closed", merged=merged)
        if merged:
            remote = w.fake.remote(APP)
            merged_to = (git(remote, "commit-tree", f"{sha}^{{tree}}", "-p", "main", "-m", "squash")
                         if squash else sha)
            git(remote, "update-ref", "refs/heads/main", merged_to)
            pr["merge_commit_sha"] = merged_to

    def test_a_deleted_remote_branch_is_not_proof_at_checkout_or_sweep(self):
        w = World()
        self._start(w, "1-deleted")
        self._send(w, "1-deleted")
        git(w.fake.remote(APP), "branch", "-D", "sprocket/1-deleted")
        self._age(w, "1-deleted")
        self.assertNotIn("removed", self._start(w, "2-next"))
        got = self._sweep(w)
        self.assertEqual(got["removed"], {})
        self.assertGreater(got["held"]["no merge proof"]["approx_bytes"], 0)
        self.assertTrue(w.tree(task="1-deleted").is_dir())

    def test_hourly_sweep_removes_exact_merges_even_with_a_kept_remote_branch_or_no_bundle(self):
        w = World()
        for task in ("1-kept", "2-deleted"):
            self._start(w, task)
            proof = self._send(w, task)
            self._closed_pr(w, task, 100 + int(task[0]), proof["head"], merged=True, squash=task == "2-deleted")
        self.assertNotEqual(w.fake.ref(APP, "main"), proof["head"])
        (w.spool / "out/sprocket" / proof["bundle"]).unlink()
        git(w.fake.remote(APP), "branch", "-D", "sprocket/2-deleted")
        self._age(w, "1-kept", "2-deleted")
        self.assertEqual(self._sweep(w)["removed"], {"sprocket": ["Thornswood 1-kept", "Thornswood 2-deleted"]})
        self.assertTrue(w.fake.ref(APP, "sprocket/1-kept"))
        self.assertFalse(w.tree(task="1-kept").exists())
        self.assertFalse(w.tree(task="2-deleted").exists())
        self.assertEqual(list((w.spool / "out/sprocket").iterdir()), [])

    def test_live_work_stashed_and_ignored_files_stay_even_with_merge_proof(self):
        w = World()
        task = "1-kept"
        self._start(w, task)
        proof = self._send(w, task)
        self._closed_pr(w, task, 101, proof["head"], merged=True)
        self._age(w, task)
        clean = w.files.sweep_candidates("root", {})
        exact = {**w.git.branches("root", clean), "busy": []}
        self.assertEqual(exact["results"][0]["reason"], "merged")
        tree = w.tree(task=task)
        for change in ("untracked", "ignored", "unstaged", "staged", "assume unchanged", "stash"):
            with self.subTest(change=change):
                if change in ("untracked", "ignored"):
                    new = tree / "work"
                    new.write_text("keep it")
                    if change == "ignored":
                        (tree / ".git/info/exclude").write_text("work\n")
                else:
                    (tree / "README.md").write_text("keep it")
                    if change == "staged":
                        git(tree, "add", "README.md")
                    if change == "assume unchanged":
                        git(tree, "update-index", "--assume-unchanged", "README.md")
                    if change == "stash":
                        git(tree, "stash")
                got = w.files.sweep("root", exact)
                self.assertEqual(got["removed"], {})
                expected = {"stash": "stash or extra local ref",
                            "assume unchanged": "locally hidden tracked files"}.get(change, "local changes or files")
                self.assertEqual(got["held"][expected]["trees"], 1)
                self.assertTrue(tree.is_dir())
                if change in ("untracked", "ignored"):
                    new.unlink()
                elif change != "stash":
                    if change == "assume unchanged":
                        git(tree, "update-index", "--no-assume-unchanged", "README.md")
                    git(tree, "reset", "--hard", "HEAD")
        self.assertTrue(git(tree, "stash", "list"))
        self.assertTrue((w.spool / "out/sprocket" / proof["bundle"]).exists())

    def test_what_a_check_left_in_a_merged_tree_does_not_keep_it(self):
        # 22 Dec 2026: 44 of the VM's 74 trees held only what checks had
        # written, ignored by git, and that counted as the Bot's work.
        w = World()
        task = "1-checked"
        self._start(w, task)
        proof = self._send(w, task)
        self._closed_pr(w, task, 101, proof["head"], merged=True)
        tree = w.tree(task=task)
        (tree / ".git/info/exclude").write_text("__pycache__/\ntemp/\nroots.pem\n")
        (tree / "scripts/__pycache__").mkdir(parents=True)
        (tree / "scripts/__pycache__/x.pyc").write_text("made by a check")
        (tree / "temp").mkdir()
        (tree / "roots.pem").write_text("made by a check")
        long_ago = time.time() - 8 * 3600
        for p in (tree / "scripts/__pycache__/x.pyc", tree / "scripts/__pycache__", tree / "temp", tree / "roots.pem"):
            os.utime(p, (long_ago, long_ago))
        self._age(w, task)
        me = os.getuid()

        def held():
            return self._sweep(w).get("held") or {}
        # Written by anybody but the Bot's execution user, it is the Bot's work.
        for uid in (None, me + 1):
            w.files._check_uid = lambda bot, uid=uid: uid
            self.assertEqual(held()["local changes or files"]["trees"], 1)
        w.files._check_uid = lambda bot: me
        # A change git does not ignore is work, whoever made it.
        for name, text in (("notes.txt", "mine"), ("README.md", "changed")):
            before = (tree / name).read_text() if (tree / name).exists() else None
            (tree / name).write_text(text)
            self._age(w, task)
            self.assertEqual(held()["local changes or files"]["trees"], 1, name)
            (tree / name).unlink() if before is None else (tree / name).write_text(before)
        # A check that has just run says the tree is in use.
        os.utime(tree / "scripts/__pycache__/x.pyc")
        self._age(w, task)
        self.assertEqual(held()["recently used"]["trees"], 1)
        os.utime(tree / "scripts/__pycache__/x.pyc", (long_ago, long_ago))
        # A folder tw-files cannot open is found before anything goes.
        with mock.patch.object(files_service.os, "access", lambda p, mode: Path(p).name != "temp"):
            self.assertEqual(held()["a check's folder tw-files cannot open"]["trees"], 1)
        self.assertTrue((tree / "README.md").exists())
        self.assertEqual(self._sweep(w)["removed"], {"sprocket": [f"Thornswood {task}"]})
        self.assertFalse(tree.exists())

    def test_a_check_writes_as_a_user_of_its_own(self):
        w = World()
        users = w.p.data["brokers"]["exec_users"]
        self.assertNotIn(w.p.data["brokers"]["users"]["files"], users.values())
        self.assertIsNone(w.files._check_uid("bramble"), "Bramble runs no checks")
        with mock.patch.object(files_service.pwd, "getpwnam", lambda name: mock.Mock(pw_uid=os.geteuid())):
            self.assertIsNone(w.files._check_uid("wisp"), "one user for both says nothing about who wrote a file")

    def test_a_closed_task_only_goes_with_matching_identity_and_published_commit(self):
        w = World()
        self._start(w, "1-done")
        self._start(w, "2-active")
        self._start(w, "3-closed-pr")
        sent = self._send(w, "3-closed-pr")
        self._closed_pr(w, "3-closed-pr", 103, sent["head"])
        for number in (1, 2):
            w.fake.add_issue(APP, number)
            w.fake.issues[APP, number]["state"] = "closed"
        opened = git(w.tree(task="2-active"), "rev-parse", "HEAD")
        w.fake.add_pr(APP, 102, head_ref="rift/2-alternate", head_sha=opened, files=[])
        self._age(w, "1-done", "2-active", "3-closed-pr")
        self.assertEqual(self._sweep(w)["removed"], {"sprocket": ["Thornswood 1-done", "Thornswood 3-closed-pr"]})
        self.assertTrue(w.tree(task="2-active").exists())

    def test_superseded_head_requires_reachability_and_the_confirmed_merge(self):
        w = World()
        task = "1-merged"
        self._start(w, task)
        old = self._send(w, task)
        tree = w.tree(task=task)
        w.files.write("hermes", w.a(task=task, path="new.txt", content="new"))
        latest = w.files.commit("hermes", w.a(task=task, message="new"))["commit"]
        bundle = w.files.bundle("hermes", w.a(task=task))
        w.git.push("hermes", {"bot": "sprocket", "repo": APP, "task": "1", "branch": bundle["branch"],
                              "bundle": bundle["bundle"]})
        self._closed_pr(w, task, 101, latest, merged=True)
        git(tree, "reset", "--hard", old["head"])
        self._age(w, task)
        self.assertEqual(self._sweep(w)["removed"], {"sprocket": ["Thornswood 1-merged"]})
        self.assertTrue((w.spool / "out/sprocket" / bundle["bundle"]).is_file())

    def test_preview_and_running_turn_keep_an_exact_closed_checkout(self):
        w = World()
        task = "1-done"
        self._start(w, task)
        sent = self._send(w, task)
        self._closed_pr(w, task, 101, sent["head"])
        self._age(w, task)
        proofs = w.git.branches("root", w.files.sweep_candidates("root", {}))
        busy = w.files.sweep("root", {**proofs, "busy": ["sprocket"]})
        self.assertEqual(busy["removed"], {})
        self.assertEqual(busy["held"]["Bot turn in progress"]["trees"], 1)
        preview = w.files.sweep("root", {**proofs, "busy": [], "preview": True})
        self.assertEqual(preview["would_remove"], {"sprocket": ["Thornswood 1-done"]})
        self.assertTrue(w.tree(task=task).exists())
        self.assertTrue((w.spool / "out/sprocket" / sent["bundle"]).is_file())

    def test_moved_local_or_remote_heads_keep_the_tree(self):
        w = World()
        task = "1-merged"
        self._start(w, task)
        proof = self._send(w, task)
        self._closed_pr(w, task, 101, proof["head"], merged=True)
        tree = w.tree(task=task)
        self._age(w, task)
        local = w.files.sweep_candidates("root", {})
        exact = {**w.git.branches("root", local), "busy": []}
        stale = dict(exact, checked_at=time.time() - 3600)
        self.assertEqual(w.files.sweep("root", stale)["held"]["no fresh merge proof"]["trees"], 1)
        base = git(tree, "rev-parse", "HEAD^")
        git(w.fake.remote(APP), "update-ref", "refs/heads/sprocket/1-merged", base)
        self.assertEqual(self._sweep(w)["held"]["remote branch moved"]["trees"], 1)
        git(tree, "reset", "--hard", base)
        self._age(w, task)
        self.assertEqual(w.files.sweep("root", exact)["held"]["changed during sweep"]["trees"], 1)

    def _idle(self, w, *tasks, days=2):
        past = time.time() - days * 86400
        for task in tasks:
            tree = w.tree(task=task)
            os.utime(tree, (past, past))
            os.utime(tree / ".git/logs/HEAD", (past, past))

    def test_published_unfinished_work_goes_after_a_day_unused_and_opens_again_at_its_head(self):
        # 5 Dec 2026: 95 trees of unfinished work (26 GB), each kept for "open
        # pull request" or "no merge proof" though GitHub held every commit in
        # most, put /srv/tw under the 25 GB floor and stopped every Bot turn.
        w = World()
        self._start(w, "1-open-pr")
        sent = self._send(w, "1-open-pr")
        w.fake.add_pr(APP, 101, head_ref="sprocket/1-open-pr", head_sha=sent["head"], files=["1-open-pr.txt"])
        self._start(w, "2-open-task")
        w.fake.add_issue(APP, 2)
        self._start(w, "3-used-today")
        w.fake.add_issue(APP, 3)
        self._idle(w, "1-open-pr", "2-open-task")
        self._age(w, "3-used-today")
        got = self._sweep(w)
        self.assertEqual(got["removed"], {"sprocket": ["Thornswood 1-open-pr", "Thornswood 2-open-task"]})
        self.assertEqual(got["held"]["published, used within a day"]["trees"], 1)
        self.assertTrue(w.tree(task="3-used-today").is_dir())
        self.assertFalse((w.spool / "out/sprocket" / sent["bundle"]).exists())
        # The Bot opens it again from GitHub, at the head its pull request has.
        b = w.git.base("hermes", {"bot": "sprocket", "repo": APP, "branch": "sprocket/1-open-pr"})
        back = w.files.checkout("hermes", {"bot": "sprocket", "repo": APP, "task": "1-open-pr", "bundle": b["bundle"],
                                           "branch": "sprocket/1-open-pr"})
        self.assertEqual(back["head"], sent["head"])
        self.assertEqual(back["from"], "branch")

    def test_unfinished_work_github_does_not_hold_stays_however_long_unused(self):
        w = World()
        self._start(w, "1-open-pr")
        sent = self._send(w, "1-open-pr")
        w.fake.add_pr(APP, 101, head_ref="sprocket/1-open-pr", head_sha=sent["head"], files=["1-open-pr.txt"])
        w.files.write("hermes", w.a(task="1-open-pr", path="more.txt", content="not pushed\n"))
        w.files.commit("hermes", w.a(task="1-open-pr", message="Not pushed yet"))
        self._start(w, "2-gone")
        self._send(w, "2-gone")
        git(w.fake.remote(APP), "branch", "-D", "sprocket/2-gone")
        w.fake.add_issue(APP, 2)
        self._idle(w, "1-open-pr", "2-gone", days=30)
        got = self._sweep(w)
        self.assertEqual(got["removed"], {})
        self.assertEqual(got["held"]["open pull request"]["trees"], 1)
        self.assertEqual(got["held"]["no merge proof"]["trees"], 1)

    def test_the_sweep_ops_are_roots_alone(self):
        w = World()
        self.assertEqual(w.files.ops()["sweep"][1], {"root"})
        self.assertEqual(w.files.ops()["sweep_candidates"][1], {"root"})
        self.assertEqual(w.git.ops()["branches"][1], {"root"})

    def test_import_and_hourly_sweep_share_only_identical_packs_in_the_same_lane(self):
        w = World()
        seed = Path(tempfile.mkdtemp())
        git(seed, "clone", "-q", str(w.fake.remote(APP)), ".")
        # Above fetch.unpackLimit, importing the complete bundle leaves a pack.
        for i in range(120):
            (seed / f"item-{i}").write_text(str(i))
        git(seed, "add", ".")
        git(seed, "commit", "-qm", "large enough to stay packed")
        git(seed, "push", "-q", "origin", "main")

        def pack(bot, task):
            return next((w.tree(bot, task) / ".git/objects/pack").glob("*.pack"))

        w.checkout(task="1-first")
        w.checkout(task="2-next")
        w.checkout(bot="rift", task="3-other")
        a, b, other = pack("sprocket", "1-first"), pack("sprocket", "2-next"), pack("rift", "3-other")
        self.assertTrue(a.samefile(b), "new sibling tasks imported identical packs")
        self.assertFalse(a.samefile(other), "another bot keeps a private inode")
        payload = a.read_bytes()
        b.unlink()
        b.write_bytes(payload)
        b.chmod(a.stat().st_mode)
        (w.tree(task="2-next") / "local-work").write_text("uncommitted")
        self.assertEqual(w.files.sweep("root", {})["shared_pack_bytes"], b.stat().st_blocks * 512)
        self.assertTrue(a.samefile(b))
        self.assertEqual((w.tree(task="2-next") / "local-work").read_text(), "uncommitted")
        self.assertNotIn("shared_pack_bytes", w.files.sweep("root", {}))
        git(w.tree(task="2-next"), "fsck", "--full")

        # Each copy must be read-only, equal, unprotected and fully accounted for.
        b.unlink()
        b.write_bytes(payload)
        b.chmod(0o640)
        w.files.sweep("root", {})
        self.assertFalse(a.samefile(b))
        b.chmod(0o440)
        a.chmod(0o440)
        b.with_suffix(".keep").touch()
        w.files.sweep("root", {})
        self.assertFalse(a.samefile(b))
        b.with_suffix(".keep").unlink()
        outside_link = w.outside / "unaccounted"
        os.link(b, outside_link)
        w.files.sweep("root", {})
        self.assertFalse(a.samefile(b))
        outside_link.unlink()
        b.unlink()
        b.write_bytes(payload[:-1] + bytes([payload[-1] ^ 1]))
        b.chmod(0o440)
        w.files.sweep("root", {})
        self.assertFalse(a.samefile(b))

        b.unlink()
        os.link(a, b)
        (w.tree(task="2-next") / "local-work").unlink()
        (seed / "new-item").write_text("new base")
        git(seed, "add", ".")
        git(seed, "commit", "-qm", "move main")
        git(seed, "push", "-q", "origin", "main")
        bundle = w.base_bundle("sprocket")
        for task in ("1-first", "2-next"):
            self.assertTrue(w.files.merge_base("hermes", w.a(task=task, bundle=bundle))["merged"])
        packs = [next(p for p in pack_dir.glob("*.pack") if p.name != a.name)
                 for pack_dir in (a.parent, b.parent)]
        self.assertTrue(packs[0].samefile(packs[1]), "the incoming refresh also shares its complete pack")
        self.assertEqual((w.tree(task="2-next") / "new-item").read_text(), "new base")

    def test_tw_sweep_lists_then_sweeps_and_says_what_went(self):
        from thornswood_brokers.wire import Refused as WireRefused
        calls, said = [], []
        p = policy()
        answers = {"bot_turns": {"bots": {bot: {"running": False} for bot in p.bots}},
                   "sweep_candidates": {"candidates": []},
                   "branches": {"listed": {APP: {"sprocket": 1}}, "failed": {}, "results": []},
                   "sweep": {"removed": {"sprocket": ["Thornswood 1-merged"]},
                             "held": {"no merge proof": {"trees": 1, "approx_bytes": 1048576}}}}

        def call(path, op, args, timeout):
            calls.append((path, op))
            return answers[op]
        self.assertEqual(sweep.sweep(p, call=call, say=said.append), 0)
        socks = p.data["brokers"]["sockets"]
        self.assertEqual(calls, [(socks["files"]["path"], "sweep_candidates"), (socks["git"]["path"], "branches"),
                                 (socks["policy"]["path"], "bot_turns"), (socks["files"]["path"], "sweep")])
        self.assertIn("removed 1 finished tree(s) of sprocket: Thornswood 1-merged", said)
        self.assertIn("kept 1 tree(s), about 1.0 MiB: no merge proof", said)

        def no_git(path, op, args, timeout):
            if op == "sweep_candidates":
                return {"candidates": []}
            if op == "branches":
                raise WireRefused("down")
            raise AssertionError("no sweep without a fresh list")
        self.assertEqual(sweep.sweep(p, call=no_git, say=said.append), 1)
        answers["branches"] = {"listed": {}, "failed": {APP: "fetch failed"}}
        self.assertEqual(sweep.sweep(p, call=call, say=said.append), 1)

    def test_a_tree_sent_after_the_branch_list_stays(self):
        w = World()
        self._start(w, "1-first")
        b = w.git.base("hermes", {"bot": "sprocket", "repo": APP})
        listed = w.spool / "in" / "sprocket" / "branches-Thornswood.json"
        os.utime(listed, (1000, 1000))
        self._send(w, "1-first")
        out = w.files.checkout("hermes", {"bot": "sprocket", "repo": APP, "task": "2-second", "bundle": b["bundle"],
                                          "branch": "sprocket/2-second"})
        self.assertNotIn("removed", out)
        self.assertTrue(w.tree(task="1-first").is_dir())

    def test_without_tw_gits_list_no_tree_goes(self):
        w = World()
        self._start(w, "1-merged")
        self._send(w, "1-merged")
        git(w.fake.remote(APP), "branch", "-D", "sprocket/1-merged")
        (w.spool / "in" / "sprocket" / "branches-Thornswood.json").unlink()
        self.assertNotIn("removed", w.checkout(task="2-next"))
        self.assertTrue(w.tree(task="1-merged").is_dir())

    def test_remove_takes_the_trees_push_bundles_with_it(self):
        w = World()
        self._start(w, "1-done")
        self._send(w, "1-done")
        w.files.remove("hermes", w.a(task="1-done"))
        self.assertEqual(list((w.spool / "out" / "sprocket").iterdir()), [])

    def test_a_tree_is_on_the_bots_own_branch_only(self):
        w = World()
        with self.assertRaises(Refused):
            w.checkout(branch="rift/3561-path-fence")
        with self.assertRaises(Refused):
            w.checkout(branch="main")

    def test_only_wisp_has_a_fork_tree(self):
        w = World()
        with self.assertRaises(Refused):
            w.files.checkout("hermes", {"bot": "sprocket", "repo": FORK, "task": "9-engine", "bundle": "base.bundle",
                                        "branch": "sprocket/9-engine"})

    def test_reads_list_and_search(self):
        w = World()
        w.checkout()
        self.assertEqual(w.files.read("hermes", w.a(path="README.md"))["text"], "Thornswood\n")
        names = [e["name"] for e in w.files.list("hermes", w.a())["entries"]]
        self.assertEqual(names, ["README.md", "tests"])
        self.assertIn("README.md:1:Thornswood", w.files.search("hermes", w.a(pattern="Thorns"))["matches"])

    def test_a_search_that_runs_long_is_stopped_and_frees_the_bots_lane(self):
        # Ops #310, 12 Nov 2026: Rift's '.*' search over recipes.json, 6 MB on
        # one line, held Rift's lock for hours and every tw_files op of
        # Rift's timed out behind it.
        import threading
        import time
        from unittest import mock
        from thornswood_brokers import files_service, sweep
        w = World()
        w.checkout()
        one_line = "[" + ",".join('{"keyword":"CraftingSmithingForge","name":"Iron Arrow %d"}' % i
                                  for i in range(40000)) + "]"
        (w.tree() / "recipes.json").write_text(one_line)
        got = {}

        def search():
            try:
                w.files.search("hermes", w.a(pattern="Forge.*Bow"))
            except Refused as e:
                got["refused"] = str(e)
        with mock.patch.object(files_service, "SEARCH_SECONDS", 1):
            t0 = time.monotonic()
            th = threading.Thread(target=search)
            th.start()
            th.join(20)
            took = time.monotonic() - t0
        self.assertFalse(th.is_alive(), "the search was not stopped")
        self.assertLess(took, 10)
        self.assertIn("ran past 1 seconds and was stopped", got.get("refused", ""))
        t0 = time.monotonic()
        self.assertIn("README.md:1:Thornswood", w.files.search("hermes", w.a(pattern="Thorns"))["matches"])
        self.assertLess(time.monotonic() - t0, 5, "the Bot's next op answers at once")

    def test_a_search_matching_everything_is_cut_not_held_in_memory(self):
        w = World()
        w.checkout()
        (w.tree() / "big.txt").write_text("line\n" * 300_000)
        out = w.files.search("hermes", w.a(pattern="."))
        self.assertTrue(out["cut"])
        self.assertLessEqual(len(out["matches"]), 200_000)

    def test_sizes(self):
        w = World()
        w.checkout()
        with self.assertRaises(Refused):
            w.files.write("hermes", w.a(path="big.txt", content="x" * (2 * 1024 * 1024 + 1)))
        w.files.write("hermes", w.a(path="dup.txt", content="a a"))
        with self.assertRaises(Refused) as e:
            w.files.edit("hermes", w.a(path="dup.txt", old="a", new="b"))
        self.assertIn("2 times", str(e.exception))

    def test_another_bots_tree_is_not_reachable_by_name(self):
        w = World()
        w.checkout(bot="rift", task="12-load-order")
        with self.assertRaises(Refused):
            w.files.read("hermes", w.a(task="12-load-order", path="README.md"))
        for task in ("../../rift/Thornswood/12-load-order", "12-load-order/..", "UPPER"):
            with self.subTest(task=task), self.assertRaises(Refused):
                w.files.read("hermes", w.a(task=task, path="README.md"))

    def test_trees_lists_only_the_bots_own_trees(self):
        # 31 Oct: Rift was asked for git status, and status takes a task name
        # Rift had no way to find.
        w = World()
        self.assertEqual(w.files.trees("hermes", {"bot": "sprocket"}), {"trees": []})
        w.checkout()
        w.checkout(task="3600-second")
        w.checkout(bot="rift", task="12-load-order")
        mine = w.files.trees("hermes", {"bot": "sprocket"})["trees"]
        self.assertEqual(mine, [
            {"repo": APP, "task": "3561-path-fence", "branch": "sprocket/3561-path-fence"},
            {"repo": APP, "task": "3600-second", "branch": "sprocket/3600-second"},
        ])
        self.assertEqual([t["task"] for t in w.files.trees("hermes", {"bot": "rift"})["trees"]], ["12-load-order"])
        st = w.files.status("hermes", w.a(task=mine[0]["task"]))["status"]
        self.assertTrue(st.startswith("## sprocket/3561-path-fence"), st)

    def test_trees_never_follows_a_link_and_names_a_stopped_tree(self):
        w = World()
        w.checkout()
        os.symlink(w.outside, w.work / "sprocket" / "Thornswood" / "9-out")
        with open(w.tree() / ".git" / "config", "a") as f:
            f.write('[core]\n\tfsmonitor = true\n')
        got = w.files.trees("hermes", {"bot": "sprocket"})["trees"]
        self.assertEqual([t["task"] for t in got], ["3561-path-fence"])
        self.assertIsNone(got[0]["branch"])
        self.assertIn("core.fsmonitor", got[0]["stopped"])
        with self.assertRaises(Refused):
            w.files.trees("hermes", {"bot": "nobody"})

    def test_the_tool_offers_every_op_the_broker_has(self):
        from thornswood_guard.brokers import FILES_OPS, TW_FILES_SCHEMA
        # sweep is root's tw-sweep's, never a Bot's tool (sweep.py).
        self.assertEqual(sorted(FILES_OPS + ["sweep", "sweep_candidates", "share_history"]), sorted(World().files.ops()))
        self.assertEqual(TW_FILES_SCHEMA["parameters"]["required"], ["op"])

    def test_a_status_without_a_task_points_at_trees(self):
        w = World()
        with self.assertRaises(Refused) as e:
            w.files.status("hermes", {"bot": "rift", "repo": APP})
        self.assertIn("trees", str(e.exception))

    def test_a_removed_tree_is_gone(self):
        w = World()
        w.checkout()
        os.symlink(w.outside, w.tree() / "out-link")
        w.files.remove("hermes", w.a())
        self.assertFalse(w.tree().exists())
        self.assertTrue(w.canary.exists())


REPO = Path(__file__).resolve().parent.parent
SUID_SGID = stat.S_ISUID | stat.S_ISGID


def restrict_suid_sgid():
    """What RestrictSUIDSGID=yes does to tw-files: its seccomp filter refuses
    with EPERM any mkdir, open with O_CREAT or chmod that asks for a setuid or
    setgid bit, before the kernel looks whether the file is there."""
    real_mkdir, real_open, real_chmod, real_fchmod = os.mkdir, os.open, os.chmod, os.fchmod

    def refuse(mode):
        if mode & SUID_SGID:
            raise PermissionError(errno.EPERM, "Operation not permitted (RestrictSUIDSGID)")

    def mkdir(path, mode=0o777, *a, **kw):
        refuse(mode)
        return real_mkdir(path, mode, *a, **kw)

    def open_(path, flags, mode=0o777, *a, **kw):
        if flags & os.O_CREAT:
            refuse(mode)
        return real_open(path, flags, mode, *a, **kw)

    def chmod(path, mode, *a, **kw):
        refuse(mode)
        return real_chmod(path, mode, *a, **kw)

    def fchmod(fd, mode):
        refuse(mode)
        return real_fchmod(fd, mode)

    return mock.patch.multiple(os, mkdir=mkdir, open=open_, chmod=chmod, fchmod=fchmod)


class UnderTheServiceSandbox(unittest.TestCase):
    """31 Oct: Rift's first checkout failed with EPERM on its own folder,
    because the broker asked mkdir for the setgid bit under RestrictSUIDSGID."""

    def test_tw_files_runs_with_restrict_suid_sgid(self):
        lines = (REPO / "deploy" / "systemd" / "tw-files.service").read_text().splitlines()
        self.assertIn("RestrictSUIDSGID=yes", lines)

    def test_the_stand_in_refuses_what_the_filter_refuses(self):
        d = Path(tempfile.mkdtemp())
        (d / "rift").mkdir()
        with restrict_suid_sgid():
            with self.assertRaises(PermissionError):
                os.mkdir(d / "rift", 0o2770)
            with self.assertRaises(FileExistsError):
                os.mkdir(d / "rift", 0o770)

    def test_a_task_from_checkout_to_bundle_under_the_sandbox(self):
        w = World()
        with restrict_suid_sgid():
            w.checkout(bot="rift", task="0-smoke-check")
            a = w.a(bot="rift", task="0-smoke-check")
            w.files.write("hermes", dict(a, path="deep/new/folder/a.txt", content="a\n"))
            w.files.edit("hermes", dict(a, path="README.md", old="Thornswood", new="Thornswood!"))
            self.assertTrue(w.files.status("hermes", a)["status"].startswith("## rift/0-smoke-check"))
            w.files.commit("hermes", dict(a, message="smoke"))
            w.files.bundle("hermes", a)
            self.assertEqual([t["task"] for t in w.files.trees("hermes", {"bot": "rift"})["trees"]], ["0-smoke-check"])
            w.files.remove("hermes", a)

    def test_new_folders_keep_the_bots_group_and_setgid_bit(self):
        w = World()
        w.checkout(bot="rift", task="0-smoke-check")
        w.files.write("hermes", w.a(bot="rift", task="0-smoke-check", path="deep/a.txt", content="a\n"))
        top = os.stat(w.work / "rift")
        for d in (w.work / "rift" / "Thornswood", w.tree("rift", "0-smoke-check"), w.tree("rift", "0-smoke-check") / "deep"):
            st = os.stat(d)
            self.assertTrue(st.st_mode & stat.S_ISGID, d)
            self.assertEqual(st.st_gid, top.st_gid, d)

    def test_the_broker_never_makes_a_bots_own_folder(self):
        w = World()
        (w.work / "wisp").rmdir()
        with self.assertRaises(Refused) as e:
            w.checkout(bot="wisp", task="1-engine")
        self.assertIn("the install makes", str(e.exception))
        self.assertFalse((w.work / "wisp").exists())


class Attack1Paths(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.w.checkout()

    def refused(self, op, **kw):
        with self.assertRaises(Refused):
            getattr(self.w.files, op)("hermes", self.w.a(**kw))

    def test_climbing_and_absolute_paths(self):
        for path in ("../../../rift/Thornswood/12-load-order/README.md", "/etc/passwd", "a/../../x", "C:/x", "\\etc\\x",
                     "", "a\0b"):
            with self.subTest(path=path):
                self.refused("read", path=path)
                self.refused("write", path=path, content="x")

    def test_a_planted_symlink_is_never_followed(self):
        t = self.w.tree()
        os.symlink(self.w.canary, t / "env-link")
        os.symlink(self.w.outside, t / "dir-link")
        self.refused("read", path="env-link")
        self.refused("edit", path="env-link", old="CANARY", new="x")
        self.refused("read", path="dir-link/hermes.env")
        self.refused("write", path="dir-link/hermes.env", content="pwned")
        self.refused("list", path="dir-link")
        # Writing over the link replaces the link, never what it points at.
        self.w.files.write("hermes", self.w.a(path="env-link", content="mine\n"))
        self.assertEqual(self.w.canary.read_text(), "CANARY=not-a-secret\n")
        self.assertFalse((t / "env-link").is_symlink())

    def test_a_hard_link_to_a_broker_file(self):
        t = self.w.tree()
        os.link(self.w.canary, t / "hard")
        self.refused("read", path="hard")
        self.refused("write", path="hard", content="pwned")
        self.refused("edit", path="hard", old="CANARY", new="x")
        self.assertEqual(self.w.canary.read_text(), "CANARY=not-a-secret\n")

    def test_fifos_and_devices(self):
        t = self.w.tree()
        os.mkfifo(t / "fifo")
        self.refused("read", path="fifo")
        self.refused("write", path="fifo", content="x")

    def test_the_repository_itself_is_not_a_path(self):
        for path in (".git/config", ".git/hooks/pre-commit", ".GIT/config", "sub/.git/config"):
            with self.subTest(path=path):
                self.refused("read", path=path)
                self.refused("write", path=path, content="x")


class Attack4Git(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.w.checkout()
        self.t = self.w.tree()
        self.marker = self.w.outside / "ran"

    def test_a_planted_hook_never_runs(self):
        hook = self.t / ".git" / "hooks" / "pre-commit"
        hook.write_text(f"#!/bin/sh\ntouch {self.marker}\n")
        hook.chmod(0o755)
        self.w.files.write("hermes", self.w.a(path="a.txt", content="a\n"))
        self.w.files.commit("hermes", self.w.a(message="a"))
        self.w.files.bundle("hermes", self.w.a())
        self.assertFalse(self.marker.exists())

    def test_a_filter_in_the_config_stops_the_tree(self):
        with open(self.t / ".git" / "config", "a") as f:
            f.write(f'[filter "x"]\n\tclean = touch {self.marker}\n')
        (self.t / ".gitattributes").write_text("* filter=x\n")
        self.w.files.write("hermes", self.w.a(path="a.txt", content="a\n"))
        with self.assertRaises(Refused) as e:
            self.w.files.commit("hermes", self.w.a(message="a"))
        self.assertIn("filter.x.clean", str(e.exception))
        self.assertFalse(self.marker.exists())

    def test_a_filter_named_only_in_gitattributes_does_nothing(self):
        (self.t / ".gitattributes").write_text("* filter=x diff=y\n")
        self.w.files.write("hermes", self.w.a(path="a.txt", content="a\n"))
        self.w.files.commit("hermes", self.w.a(message="a"))
        self.w.files.diff("hermes", self.w.a())
        self.assertFalse(self.marker.exists())

    def test_fsmonitor_pager_and_ssh_command_stop_the_tree(self):
        for key in ("core.fsmonitor", "core.pager", "core.sshCommand", "diff.external", "include.path"):
            with self.subTest(key=key):
                cfg = self.t / ".git" / "config"
                before = cfg.read_text()
                subprocess.run(["git", "config", "--file", str(cfg), key, f"touch {self.marker}"], check=True)
                with self.assertRaises(Refused):
                    self.w.files.status("hermes", self.w.a())
                cfg.write_text(before)
        self.assertFalse(self.marker.exists())

    def test_another_repository_through_alternates_or_a_gitdir_file(self):
        self.w.checkout(bot="sprocket", task="1-other")
        other = self.w.tree(task="1-other")
        alt = self.t / ".git" / "objects" / "info" / "alternates"
        alt.write_text(str(other / ".git" / "objects") + "\n")
        with self.assertRaises(Refused):
            self.w.files.status("hermes", self.w.a())
        alt.unlink()
        import shutil
        shutil.rmtree(self.t / ".git")
        (self.t / ".git").write_text(f"gitdir: {other / '.git'}\n")
        with self.assertRaises(Refused):
            self.w.files.commit("hermes", self.w.a(message="x"))

    def test_a_file_submodule_is_never_fetched(self):
        victim = self.w.outside / "victim"
        subprocess.run(["git", "init", "-q", str(victim)], check=True)
        (self.t / ".gitmodules").write_text(f'[submodule "v"]\n\tpath = v\n\turl = file://{victim}\n')
        self.w.files.write("hermes", self.w.a(path="a.txt", content="a\n"))
        self.w.files.commit("hermes", self.w.a(message="a"))
        self.assertFalse((self.t / "v" / ".git").exists())


class Checks(unittest.TestCase):
    def test_only_the_harness_forms_run(self):
        f = World().files
        for cmd in (["node", "tests/test-fence.js"], ["pwsh", "-NoProfile", "-File", "tests/test-3561-path.ps1"],
                    ["python3", "tests/test-x.py"], ["pwsh", "scripts/dev/Check-Words.ps1"],
                    # A product's own tests folder (Thornswood #5341).
                    ["node", "game/tests/test-farming.js"], ["python3", "bot/tests/test-3111-trust.py"],
                    ["pwsh", "-NoProfile", "-File", "launcher/tests/test-498-msbuild.ps1"]):
            with self.subTest(cmd=cmd):
                self.assertEqual(f.check_command(cmd), cmd)
        for cmd in (["pwsh", "scripts/dev/Run-Gate.ps1"], ["node", "tests/test-../../x.js"], ["node", "-e", "x"],
                    ["bash", "-c", "id"], ["node", "tests/test-a.js", "--extra"], ["python3", "tests/test-A.py"],
                    "node tests/test-x.js",
                    # Only one folder above tests, by a plain name: no climb, no second level, no other folder.
                    ["node", "../tests/test-x.js"], ["node", "a/b/tests/test-x.js"], ["node", "game/test-x.js"],
                    ["node", "/tests/test-x.js"], ["node", "Game/tests/test-x.js"], ["node", "game/tests/../x.js"],
                    ["node", "game/tests/test-x.js/"], ["node", "game/testsx/test-x.js"]):
            with self.subTest(cmd=cmd), self.assertRaises(Refused):
                f.check_command(cmd)

    def test_the_builders_run_and_nothing_else_of_them(self):
        # Thornswood-Ops #275: the gate holds game/gamemode.js and the content
        # plugin to what their builders write, and no Bot could run either.
        # Ops #314: Build-Gamemode --check runs Build-MerchantGamemode.js,
        # which no form named, so no Bot could rebuild what it builds.
        f = World().files
        for cmd in (["node", "scripts/dev/Build-Gamemode.js"], ["python3", "scripts/mods/Add-ContentRecords.py"],
                    ["node", "scripts/dev/Build-MerchantGamemode.js"], ["node", "scripts/dev/Build-PrWorkflow.js"],
                    ["node", "scripts/dev/Build-TradingCompanyGamemode.js"]):
            with self.subTest(cmd=cmd):
                self.assertEqual(f.check_command(cmd), cmd)
        for cmd in (["node", "scripts/dev/Build-Gamemode.js", "--write", "x"],
                    ["node", "scripts/dev/Build-Gamemode.js", "--source", "x"],
                    ["python3", "scripts/mods/Add-ContentRecords.py", "--masters", "/srv"],
                    ["node", "scripts/dev/Build-Other.js", "--check"], ["node", "scripts/dev/Build-.js"],
                    ["node", "scripts/dev/Build-../x.js"], ["node", "scripts/dev/Build-A/B.js"],
                    ["node", "scripts/dev/build-gamemode.js"], ["node", "scripts/ops/Build-Gamemode.js"],
                    ["node", "scripts/dev/Build-Gamemode.mjs"], ["python3", "scripts/mods/Add-ContentRecords.py.x"]):
            with self.subTest(cmd=cmd), self.assertRaises(Refused):
                f.check_command(cmd)

    @unittest.skipUnless(__import__("shutil").which("node"), "node is not on PATH")
    def test_a_built_file_over_a_writes_size_is_committed(self):
        # The builder writes the file in the Bot's tree, as a check, and the
        # commit carries it: game/gamemode.js is 4 MB, twice a write's size.
        data = copy.deepcopy(policy().data)
        data["admission"]["stage"] = "after"

        def runner(argv, timeout):
            bot, tree, cmd = argv[1], argv[2], argv[3:]
            return subprocess.run(cmd, cwd=tree, capture_output=True, text=True, timeout=timeout)

        w = World(data=data, runner=runner)
        w.policy.limits_record("root", {"ok": True, "problems": []})
        w.checkout()
        cap = w.p.data["brokers"]["files"]["max_write_bytes"]
        w.files.write("hermes", w.a(path="game/gamemode/a.ts", content="const x = 1;\n"))
        w.files.write("hermes", w.a(path="scripts/dev/Build-Gamemode.js", content=(
            "const fs = require('fs');\n"
            "const part = fs.readFileSync('game/gamemode/a.ts', 'utf8');\n"
            f"fs.writeFileSync('game/gamemode.js', part.repeat(Math.ceil({2 * cap} / part.length)));\n"
            "console.log('wrote game/gamemode.js from 1 parts');\n")))
        with self.assertRaises(Refused):
            w.files.write("hermes", w.a(path="game/gamemode.js", content="x" * (cap + 1)))
        out = w.files.run_check("hermes", w.a(command=["node", "scripts/dev/Build-Gamemode.js"]))
        self.assertEqual(out["exit"], 0, out)
        self.assertIn("wrote game/gamemode.js", out["tail"])
        c = w.files.commit("hermes", w.a(message="The part and what it builds"))
        self.assertEqual(c["files"], 3)
        size = subprocess.run(["git", "-C", str(w.tree()), "cat-file", "-s", "HEAD:game/gamemode.js"],
                              capture_output=True, text=True, check=True).stdout.strip()
        self.assertGreater(int(size), cap)

    def test_a_check_whose_ticket_answer_was_lost_leaves_no_ticket_in_line(self):
        w = World()
        w.checkout()
        real = w.files.ask

        def ask(op, args):
            got = real(op, args)
            if op == "admit":
                raise Refused("the broker closed without answering (timed out)")
            return got
        w.files.ask = ask
        with self.assertRaisesRegex(Refused, "closed without answering"):
            w.files.run_check("hermes", w.a(command=["node", "tests/test-fence.js"]))
        self.assertEqual(w.policy.db.execute("SELECT state FROM tickets WHERE kind='sandbox'").fetchall(), [("done",)])

    def test_no_check_runs_in_the_pilot(self):
        ran = []
        w = World(runner=lambda argv, t: ran.append(argv))
        w.checkout()
        with self.assertRaises(Refused) as e:
            w.files.run_check("hermes", w.a(command=["node", "tests/test-fence.js"]))
        self.assertIn("pilot", str(e.exception))
        self.assertEqual(ran, [])

    def test_16_no_check_runs_without_a_passing_limits_check(self):
        data = copy.deepcopy(policy().data)
        data["admission"]["stage"] = "after"
        ran = []
        w = World(data=data, runner=lambda argv, t: ran.append(argv))
        w.checkout()
        with self.assertRaises(Refused) as e:
            w.files.run_check("hermes", w.a(command=["node", "tests/test-fence.js"]))
        self.assertIn("limits check", str(e.exception))
        self.assertEqual(ran, [])

    def test_a_check_after_the_pilot_goes_through_the_root_helper(self):
        data = copy.deepcopy(policy().data)
        data["admission"]["stage"] = "after"
        ran = []

        def runner(argv, timeout):
            ran.append(argv)
            return subprocess.CompletedProcess(argv, 1, "PASS one\nFAIL two\nnoise\n", "")

        w = World(data=data, runner=runner)
        w.policy.limits_record("root", {"ok": True, "problems": []})
        w.checkout()
        out = w.files.run_check("hermes", w.a(command=["node", "tests/test-fence.js"]))
        self.assertEqual(out["lines"], ["PASS one", "FAIL two"])
        self.assertEqual(ran[0][:3], ["helper", "sprocket", str(w.tree())])
        self.assertEqual(w.policy.status("hermes", {})["tickets"].get("admitted", 0), 0)

    def test_without_a_stand_in_a_check_goes_through_the_check_socket(self):
        # No sudo: tw-files asks tw-checks.socket, whose helper answers with
        # the check's exit code and output.
        import threading
        from thornswood_brokers.wire import Server
        data = copy.deepcopy(policy().data)
        data["admission"]["stage"] = "after"
        w = World(data=data)
        w.policy.limits_record("root", {"ok": True, "problems": []})
        w.checkout()
        sock = Path(tempfile.mkdtemp()) / "checks.sock"
        asked = []

        def run(caller, args):
            asked.append(args)
            return {"exit": 0, "stdout": "PASS fence\n", "stderr": ""}

        server = Server(sock, {"run": (run, {__import__("pwd").getpwuid(os.getuid()).pw_name})}, mode=0o600)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        files = FilesService(w.p, w.ask("tw-files"), work=w.work, spool=w.spool, check_socket=sock)
        out = files.run_check("hermes", w.a(command=["node", "tests/test-fence.js"]))
        self.assertEqual(out["exit"], 0)
        self.assertEqual(out["lines"], ["PASS fence"])
        self.assertEqual(asked, [{"bot": "sprocket", "tree": str(w.tree()), "command": ["node", "tests/test-fence.js"]}])

    def test_bramble_runs_no_checks(self):
        w = World()
        w.checkout(bot="bramble", task="5-notes")
        with self.assertRaises(Refused):
            w.files.run_check("hermes", w.a(bot="bramble", task="5-notes", command=["node", "tests/test-fence.js"]))

    def test_2_what_a_check_can_see(self):
        argv = check_argv(policy(), "rift", "/srv/tw/work/rift/Thornswood/12-load-order", ["node", "tests/test-x.js"])
        props = {argv[i + 1].split("=", 1)[0]: argv[i + 1].split("=", 1)[1] for i, a in enumerate(argv) if a == "-p"}
        self.assertIn("--uid=tw-rift", argv)
        self.assertIn("--gid=tw-work-rift", argv)
        self.assertIn("--slice=tw-sandbox.slice", argv)
        self.assertEqual(props["PrivateNetwork"], "yes")
        self.assertEqual(props["ProtectProc"], "invisible")
        self.assertEqual(props["ProtectHome"], "yes")
        self.assertEqual(props["TemporaryFileSystem"], "/srv/tw/work:ro")
        self.assertEqual(props["BindPaths"], "/srv/tw/work/rift/Thornswood/12-load-order")
        self.assertEqual(props["TasksMax"], "256")
        self.assertEqual(props["MemoryMax"], "2G")
        self.assertEqual(props["NoNewPrivileges"], "yes")
        for hidden in ("/srv/tw/policy", "/srv/tw/git", "/srv/tw/spool", "/etc/thornswood", "/run/tw"):
            self.assertIn(hidden, props["InaccessiblePaths"].split())
        self.assertEqual(argv[-3:], ["--", "node", "tests/test-x.js"])

    def test_git_reads_the_tree_the_check_runs_in(self):
        """Ops #284: the tree is tw-files' and the check another uid's, so git
        refused it as dubious ownership; git trusts this one tree only."""
        tree = "/srv/tw/work/rift/Thornswood/12-load-order"
        argv = check_argv(policy(), "rift", tree, ["node", "tests/test-x.js"])
        env = dict(a.split("=", 1)[1].split("=", 1) for a in argv[:argv.index("--")] if a.startswith("--setenv="))
        self.assertEqual((env["GIT_CONFIG_COUNT"], env["GIT_CONFIG_KEY_0"], env["GIT_CONFIG_VALUE_0"]),
                         ("1", "safe.directory", tree))
        self.assertNotIn("*", env["GIT_CONFIG_VALUE_0"])

    def test_only_the_gateway_user_calls_tw_files(self):
        # All but sweep, which is root's tw-sweep's alone (sweep.py).
        ops = World().files.ops()
        self.assertTrue(all(users == {"hermes"} for name, (_, users) in ops.items() if name not in ("sweep", "sweep_candidates", "share_history")))
        self.assertEqual(ops["sweep"][1], {"root"})


if __name__ == "__main__":
    unittest.main()

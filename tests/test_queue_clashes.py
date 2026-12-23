"""Which entries of a merge queue clash with one ahead of them, and what
Bramble's sweep says about it (#337), on real git repositories."""

import sys as _sys
import unittest as _unittest

if not _sys.platform.startswith("linux"):
    raise _unittest.SkipTest("the brokers run only on the Oracle VM; their tests run there")

import subprocess
import tempfile
import unittest
from pathlib import Path

from fake_github import git
from test_git_service import APP, OPS, World

from thornswood_brokers.queue_clashes import ClashError, clashes

LINES = "".join(f"line {i}\n" for i in range(1, 21))


class Queue(unittest.TestCase):
    """A queue of pull requests with real commits behind them."""

    def setUp(self):
        self.w = World()
        self.remote = self.w.fake.remote(APP)
        self.w.fake.merge_queues.add((APP, "main"))
        self.work = Path(tempfile.mkdtemp()) / "work"
        subprocess.run(["git", "clone", "-q", str(self.remote), str(self.work)], check=True)
        for name in ("a.txt", "b.txt", "c.txt"):
            (self.work / name).write_text(LINES)
        git(self.work, "add", "-A")
        self.start = self.commit("HEAD", {}, "refs/heads/main")

    def out(self, *args: str) -> str:
        return subprocess.run(["git", "-C", str(self.work), *args], check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, onto: str, change: dict[str, dict[int, str]], ref: str) -> str:
        git(self.work, "checkout", "-q", "--detach", onto)
        for name, lines in change.items():
            text = (self.work / name).read_text().splitlines()
            for at, said in lines.items():
                text[at - 1] = said
            (self.work / name).write_text("\n".join(text) + "\n")
        git(self.work, "commit", "-q", "-am", "change")
        git(self.work, "push", "-q", "--force", str(self.remote), f"HEAD:{ref}")
        return self.out("rev-parse", "HEAD")

    def pr(self, number: int, change: dict[str, dict[int, str]], branch: str | None = None, onto: str | None = None,
           ref: str | None = None) -> str:
        branch = branch or f"claude/pr-{number}"
        sha = self.commit(onto or self.start, change, ref or f"refs/heads/{branch}")
        self.w.fake.add_pr(APP, number, head_ref=branch, head_sha=sha, files=list(change), author="EvilPatrick06")
        self.w.fake.prs[(APP, number)]["in_queue"] = True
        return sha

    def main(self, change: dict[str, dict[int, str]]) -> str:
        return self.commit(self.w.fake.ref(APP, "main"), change, "refs/heads/main")

    def held(self, repo: str = APP) -> dict:
        return self.w.git.held("hermes", {"bot": "bramble", "repo": repo})

    def found(self, out: dict) -> dict:
        return {c["number"]: (c["with"], c["files"]) for c in out.get("queue_clashes", [])}

    def said(self, number: int) -> list[str]:
        return [c["body"] for c in self.w.fake.comments.get((APP, number), [])]


class Clashes(Queue):
    def read(self, entries, **kw):
        return clashes(self.remote, "refs/heads/main", entries, **kw)

    def test_an_entry_that_clashes_with_one_ahead_is_named_with_it_and_the_files(self):
        entries = [(1, self.pr(1, {"a.txt": {3: "one"}})), (2, self.pr(2, {"b.txt": {3: "two"}})),
                   (3, self.pr(3, {"a.txt": {3: "three"}, "c.txt": {1: "three"}}))]
        got = self.read(entries)
        self.assertEqual({n: (c["with"], c["files"]) for n, c in got.items()}, {3: ([1], ["a.txt"])})

    def test_one_left_out_is_not_in_the_way_of_the_next(self):
        entries = [(1, self.pr(1, {"a.txt": {3: "one"}})),
                   (2, self.pr(2, {"a.txt": {3: "two"}, "b.txt": {3: "two"}})),
                   (3, self.pr(3, {"b.txt": {3: "three"}}))]
        self.assertEqual(list(self.read(entries)), [2])

    def test_one_that_touches_the_same_file_elsewhere_is_not_named(self):
        entries = [(1, self.pr(1, {"a.txt": {18: "one"}})), (2, self.pr(2, {"a.txt": {3: "two"}})),
                   (3, self.pr(3, {"a.txt": {3: "three"}}))]
        self.assertEqual(self.read(entries)[3]["with"], [2])

    def test_a_clash_with_the_base_branch_names_nobody(self):
        entries = [(1, self.pr(1, {"a.txt": {3: "one"}})), (2, self.pr(2, {"b.txt": {3: "two"}}))]
        self.main({"b.txt": {3: "main"}})
        self.assertEqual({n: (c["with"], c["files"]) for n, c in self.read(entries).items()}, {2: ([], ["b.txt"])})

    def test_a_branch_made_on_one_ahead_clashes_once_that_one_is_squashed(self):
        # Thornswood #9938 on #9923: clean on main, clean on #9923's own
        # commits, and in conflict with the one commit the queue makes of it.
        first = self.pr(1, {"a.txt": {3: "one"}})
        first = self.pr(1, {"a.txt": {3: "one again"}}, onto=first)
        on = self.pr(2, {"a.txt": {3: "two"}}, onto=first)
        self.assertEqual(self.read([(1, first), (2, on)])[2]["with"], [1])
        self.assertEqual(self.read([(1, first), (2, on)], method="MERGE"), {})

    def test_nothing_is_written_to_the_mirror(self):
        entries = [(1, self.pr(1, {"a.txt": {3: "one"}})), (2, self.pr(2, {"b.txt": {3: "two"}}))]
        def objects():
            return sorted(str(f) for f in (self.remote / "objects").rglob("*"))
        before = objects()
        self.read(entries)
        self.assertEqual(objects(), before)

    def test_a_head_the_mirror_does_not_hold_is_an_error_not_an_answer(self):
        with self.assertRaises(ClashError):
            self.read([(1, "1" * 40)])


class Told(Queue):
    def test_the_owner_is_told_on_the_pull_request_once(self):
        self.pr(1, {"a.txt": {3: "one"}})
        sha = self.pr(2, {"a.txt": {3: "two"}}, branch="rift/9-two")
        out = self.held()
        self.assertEqual(out["queue_clashes"], [{"number": 2, "head": sha, "bot": "rift", "with": [1],
                                                 "files": ["a.txt"], "told": "now"}])
        self.assertEqual(self.said(1), [])
        [note] = self.said(2)
        for part in ("clashes with #1, ahead of it", "- `a.txt`", "nothing to push until #1 merged",
                     f"<!-- tw:queue-clash:{sha}:ahead -->"):
            self.assertIn(part, note)
        writes = len(self.w.fake.writes())
        again = self.held()
        self.assertEqual(again["queue_clashes"][0]["told"], "before")
        self.assertEqual(self.said(2), [note])
        self.assertFalse([c for c in self.w.fake.writes()[writes:] if "/comments" in c[1]])

    def test_the_order_is_the_queues_not_the_numbers(self):
        self.pr(1, {"a.txt": {3: "one"}})
        self.pr(2, {"a.txt": {3: "two"}})
        self.w.fake.prs[(APP, 1)]["position"], self.w.fake.prs[(APP, 2)]["position"] = 9, 4
        self.assertEqual(self.found(self.held()), {1: ([2], ["a.txt"])})

    def test_once_the_one_ahead_merged_its_owner_gets_a_new_comment(self):
        self.pr(1, {"a.txt": {3: "one"}})
        self.pr(2, {"a.txt": {3: "two"}})
        self.held()
        self.w.fake.land_queue(APP, 1)
        self.main({"a.txt": {3: "one"}})
        out = self.held()
        self.assertEqual((self.found(out), out["queue_clashes"][0]["told"]), ({2: ([], ["a.txt"])}, "now"))
        self.assertEqual(len(self.said(2)), 2)
        self.assertIn("clashes with `main` as it is now", self.said(2)[1])

    def test_a_clash_that_went_away_is_taken_back_in_the_same_comment(self):
        self.pr(1, {"a.txt": {3: "one"}})
        self.pr(2, {"a.txt": {3: "two"}})
        self.held()
        self.w.fake.prs[(APP, 1)]["in_queue"] = False
        self.assertNotIn("queue_clashes", self.held())
        [note] = self.said(2)
        self.assertIn("no longer clashes", note)
        self.held()
        self.assertEqual(self.said(2), [note])

    def test_git_reads_the_queue_only_when_it_moved(self):
        self.pr(1, {"a.txt": {3: "one"}})
        self.pr(2, {"a.txt": {3: "two"}})
        self.held()
        real, reads = self.w.git._read_clashes, []
        self.w.git._read_clashes = lambda *a: reads.append(1) or real(*a)
        self.held()
        self.assertEqual(reads, [])
        self.pr(3, {"b.txt": {3: "three"}})
        self.held()
        self.assertEqual(reads, [1])

    def test_an_outside_head_on_no_branch_here_is_fetched(self):
        self.pr(1, {"a.txt": {3: "one"}})
        self.pr(2, {"a.txt": {3: "two"}}, ref="refs/pull/2/head")
        self.assertEqual(self.found(self.held()), {2: ([1], ["a.txt"])})

    def test_a_queue_that_cannot_be_read_never_costs_the_held_list(self):
        self.w.fake.add_pr(APP, 7, head_ref="claude/x", head_sha="7" * 40, files=[".github/workflows/x.yml"],
                           author="EvilPatrick06")
        self.w.fake.refuse_queue_order = True
        out = self.held()
        self.assertEqual([h["number"] for h in out["held"]], [7])
        self.assertIn("Resource not accessible", out["queue_unread"])
        self.w.fake.refuse_queue_order = False
        self.pr(8, {"a.txt": {3: "x"}})
        self.w.fake.prs[(APP, 8)]["head"]["sha"] = "8" * 40
        self.assertIn("queue_unread", self.held())

    def test_how_the_queue_merges_is_read_from_the_branchs_rules(self):
        # The fork's queue merges, so a branch made on one ahead stays clean there.
        first = self.pr(1, {"a.txt": {3: "one"}})
        first = self.pr(1, {"a.txt": {3: "one again"}}, onto=first)
        self.pr(2, {"a.txt": {3: "two"}}, onto=first)
        self.w.fake.queue_method[APP] = "MERGE"
        self.assertFalse({"queue_clashes", "queue_unread"} & set(self.held()))
        self.w.fake.queue_method[APP] = ""
        self.pr(3, {"b.txt": {3: "three"}})
        self.assertIn("do not say how its merge queue merges", self.held()["queue_unread"])

    def test_a_repo_with_no_merge_queue_says_nothing_of_one(self):
        out = self.held(OPS)
        self.assertFalse({"queue_clashes", "queue_unread"} & set(out))

    def test_before_the_cutover_it_says_so_and_writes_nothing(self):
        self.pr(1, {"a.txt": {3: "one"}})
        self.pr(2, {"a.txt": {3: "two"}})
        self.w.git.policy.data["executor"] = "none"
        self.assertIn("not written", self.held()["queue_clashes"][0]["told"])
        self.assertEqual(self.said(2), [])


if __name__ == "__main__":
    unittest.main()

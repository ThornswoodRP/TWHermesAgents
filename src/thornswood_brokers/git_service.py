"""tw-git: the only GitHub writer on the VM (08 section 4).

Runs as tw-git, the only user that can read the Apps' private keys. The
gateway asks it over /run/tw/git.sock; the Bot is the profile the call came
from (the gateway plugin sends it, never the model), and the socket checks the
caller is the gateway's user.

For every write tw-git reads the facts itself, just before the write: the
PR's head, base, author, files and check runs, main's verb lists, the
branch's real changed files. The rules are thornswood_guard.github's, the same
code the guard's tests hold. Then it asks tw-policy for the operation
(op_begin), makes the one write, reads it back, and reports the outcome. A
write whose answer was lost is "unknown", and the next ask for it reads
GitHub before anything else (attack test 20): a lost answer is never a reason
to write again.
"""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import logging
import os
import re
import subprocess
import threading
import time
import urllib.parse
from concurrent.futures import Future
from pathlib import Path
from typing import Callable

from thornswood_guard.github import SHA, CheckRun, Credit, GitHubRules, Issue, PullRequest, body_closes
from thornswood_guard.policy import Policy, Verdict

from .base_bundles import START_MOVES_AT, prune_base_bundles
from .github_api import GitHub, GitHubError, MAGPIE_ACTIONS_APP, quote
from .next_issues import NextIssues
from .own_change import same_change
from .queue_clashes import ClashError, clashes
from .repeats import likely_repeats
from . import seal
from .wire import Refused

# The board through the workers' App (policy.yaml board).
BOARD_READ = {"organization_projects": "read", "issues": "read", "metadata": "read"}
BOARD_QUERY = """
query($org: String!, $number: Int!, $after: String, $status: String!, $order: String!) {
  organization(login: $org) { projectV2(number: $number) { items(first: 100, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes {
      type
      status: fieldValueByName(name: $status) { ... on ProjectV2ItemFieldSingleSelectValue { name } }
      order: fieldValueByName(name: $order) { ... on ProjectV2ItemFieldNumberValue { number } }
      content { __typename ... on Issue { number title state repository { nameWithOwner } author { login }
        labels(first: 30) { nodes { name } } assignees(first: 10) { nodes { login } } } }
    } } } }
}"""

logger = logging.getLogger(__name__)

# The most text a read answers inline. A Hermes tool answer over its own limit
# is written to the profile's cache, which the guard keeps every Bot out of, so
# a CI job's log (250 KB to 760 KB) could not be read at all: Thornswood-Ops
# #266 (Thornswood #5630, #5752, #5882, skymp #148).
READ_MOST = 40_000
# A sweep page stays inline even when GitHub returns long PR bodies and nested repos.
INVENTORY_SIZE = 20
INVENTORY_ROW_CHARS = 650
# The workflows whose output comes back sealed in the job's log, to a key
# tw-git makes for each start (#265).
SEALED_WORKFLOWS = ("box-run.yml",)


def _lines_wanted(args: dict) -> tuple[str | None, int, int]:
    """A text read's selection: match (a regular expression, case ignored)
    with around lines either side of each hit, or tail (the last lines)."""
    match = args.get("match")
    if match is not None:
        if not isinstance(match, str) or not match.strip() or len(match) > 200:
            raise Refused("match is a regular expression of at most 200 characters")
        try:
            re.compile(match)
        except re.error as e:
            raise Refused(f"match is not a regular expression: {e}") from None
    around, tail = args.get("around", 3), args.get("tail", 0)
    for name, v in (("around", around), ("tail", tail)):
        if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= 100_000:
            raise Refused(f"{name} is a whole number of lines")
    return match, min(around, 50), tail


# What GitHub repeats in every object of an answer and no Bot reads. Addresses
# of the same thing in its API, and pictures: html_url, the page itself, stays.
_PLUMBING = frozenset(("url", "node_id", "gravatar_id", "_links"))


def _lean(value, inner: bool = False):
    """GitHub's answer without its plumbing: every number, name, state, time,
    text and page address stays, under GitHub's own field names. What a Bot
    reads fills its context for the rest of the turn, and most of an answer
    was this: a comment of 396 characters came as 4,669 (Thornswood #10106,
    27 Dec 2026), and reads through here were 87 percent of all that
    Bramble's turns took in from 22 to 24 Dec 2026."""
    if isinstance(value, list):
        return [_lean(v, inner) for v in value]
    if not isinstance(value, dict):
        return value
    if "avatar_url" in value and isinstance(value.get("login"), str):
        return {k: value[k] for k in ("login", "type") if k in value}
    if inner and "archive_url" in value and isinstance(value.get("full_name"), str):
        return {"full_name": value["full_name"]}
    out = {}
    for k, v in value.items():
        if k in _PLUMBING:
            continue
        if k.endswith("_url") and k != "html_url":
            # A check of another service has its own page here.
            if k not in ("details_url", "target_url") or v == value.get("html_url"):
                continue
        if k == "reactions" and isinstance(v, dict):
            v = {name: n for name, n in v.items() if name not in ("url", "total_count") and n}
            if not v:
                continue
        elif k == "verification" and isinstance(v, dict):
            v = {name: v[name] for name in ("verified", "reason") if name in v}
        elif k in ("app", "performed_via_github_app") and isinstance(v, dict) and "slug" in v:
            v = {name: v[name] for name in ("id", "slug") if name in v}
        elif k == "labels" and isinstance(v, list):
            v = [{"name": lb["name"]} if isinstance(lb, dict) and "name" in lb else lb for lb in v]
        out[k] = _lean(v, True)
    return out


def _text_reply(text: str, match: str | None, around: int, tail: int) -> dict:
    """A text body as a read answers it: whole when it fits, else the lines
    asked for (match and around, or tail), each prefixed with its number, cut
    to READ_MOST from the end, where a log says what failed. cut says what
    was left out and how to read the rest."""
    lines = text.splitlines()
    if match is None and not tail and len(text) <= READ_MOST:
        return {"body": text}
    if match is not None:
        hit = re.compile(match, re.IGNORECASE)
        keep: list[int] = []
        hits = 0
        for i, line in enumerate(lines):
            if hit.search(line):
                hits += 1
                keep.extend(range(max(0, i - around), min(len(lines), i + around + 1)))
        keep = sorted(set(keep))
        what = f"{hits} lines match {match!r}"
    else:
        keep = list(range(max(0, len(lines) - tail), len(lines))) if tail else list(range(len(lines)))
        what = f"the last {tail} lines" if tail else "the whole text"
    out, size, shown = [], 0, []
    for i in reversed(keep):
        row = f"{i + 1}: {lines[i]}"
        if size + len(row) + 1 > READ_MOST:
            break
        out.append(row)
        shown.append(i)
        size += len(row) + 1
    out.reverse()
    reply = {"body": "\n".join(out), "lines": len(lines)}
    if len(shown) < len(keep):
        reply["cut"] = (f"{what}: {len(keep)} lines with context, of {len(lines)}; shown are the last {len(shown)}, "
                        f"from line {min(shown) + 1 if shown else '-'} (at most {READ_MOST} characters). Pass match "
                        "(a regular expression) with around, or tail, to read other lines")
    return reply


# What an issue's comment says it waits on, as Bramble writes it when a claim
# comes off (bramble-duties, section 6, item 5): "Waits on #N", "waits on
# Thornswood-Ops #N", "Waits on ThornswoodRP/skymp#N", anywhere in it.
WAITS_ON = re.compile(r"\bwaits on\s+(?:([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?)\s*)?#(\d+)", re.I)
# A comment that says the wait is over: "No longer waits", "no longer waits
# on #N", "Waits on nothing". Read before WAITS_ON, so the issue it names is
# not taken as a wait.
WAIT_LIFTED = re.compile(r"\bno longer waits(?:\s+on\s+(?:[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?\s*)?#\d+)?"
                         r"|\bwaits on nothing\b", re.I)

WRITE = {
    "push": {"contents": "write", "metadata": "read"},
    "push_workflows": {"contents": "write", "workflows": "write", "metadata": "read"},
    "pulls": {"pull_requests": "write", "contents": "read", "metadata": "read"},
    "merge": {"contents": "write", "pull_requests": "write", "metadata": "read"},
    "merge_workflows": {"contents": "write", "pull_requests": "write", "workflows": "write", "metadata": "read"},
    "issues": {"issues": "write", "metadata": "read"},
    # A label or a comment on a pull request goes through the issues API but
    # GitHub holds it to pull_requests write: issues write alone is a 403
    # (measured on Thornswood-Ops #220, 2 Nov 2026).
    "pr_conversation": {"pull_requests": "write", "metadata": "read"},
    "actions": {"actions": "write", "contents": "read", "metadata": "read"},
}
READ = {"contents": "read", "pull_requests": "read", "issues": "read", "actions": "read", "checks": "read", "metadata": "read"}
ACTION_SETTINGS_READ = {"administration": "read", "metadata": "read"}
CHECKS_APP = "github-actions"
# Each App's own login, as GitHub names the author of what it writes
# (Thornswood records/github-apps.json, the slugs).
APP_LOGIN = {"bramble": "thornswood-bramble[bot]", "workers": "thornswood-workers[bot]"}
# Who GitHub names when the merge queue itself drops a pull request.
QUEUE_LOGIN = "github-merge-queue[bot]"
# The one answer on a Main card that authorizes (thornswood_decisions.core.AUTHORIZE).
AUTHORIZE = "authorize"
# A Claude thread, as the pull request it opened names it.
THREAD_LINK = re.compile(r"https://claude\.ai/code/project/[A-Za-z0-9_-]+\?thread=[A-Za-z0-9_-]+")
# The hash of a held head's note that held keeps between sweeps (_card_note).
NOTE_HASH = re.compile(r"[0-9a-f]{12}")
QUEUE_STATE = """query($owner: String!, $name: String!, $number: Int!, $branch: String!) {
  repository(owner: $owner, name: $name) {
    mergeQueue(branch: $branch) { id }
    pullRequest(number: $number) { id headRefOid isInMergeQueue merged autoMergeRequest { enabledAt } }
  }
}"""
# Every open pull request on one base branch at once, for tw_git held
# (Ops #1011): one call a hundred pull requests instead of one each.
OPEN_QUEUE_STATES = """query($owner: String!, $name: String!, $branch: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    mergeQueue(branch: $branch) { id }
    pullRequests(states: OPEN, baseRefName: $branch, first: 100, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes { number id headRefOid isInMergeQueue merged autoMergeRequest { enabledAt } }
    }
  }
}"""
# The merge queue in its own order, with the base commit it stood on in the
# same answer, for tw_git held (#337). Not mergeQueue.configuration: GitHub
# refuses that one field to Bramble's App, and the whole answer with it
# (measured on 22 Dec 2026). How the queue merges is in the branch's rules.
QUEUE_ORDER = """query($owner: String!, $name: String!, $branch: String!, $ref: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    ref(qualifiedName: $ref) { target { oid } }
    mergeQueue(branch: $branch) {
      entries(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes { position pullRequest { number headRefOid headRefName } }
      }
    }
  }
}"""
ENQUEUE = """mutation($pr: ID!, $head: GitObjectID!) {
  enqueuePullRequest(input: {pullRequestId: $pr, expectedHeadOid: $head}) { mergeQueueEntry { id position } }
}"""
# GitHub's auto-merge at one exact head (policy merge.auto_merge): GitHub
# merges once the checks the base branch's rules require pass, through the
# merge queue where the branch has one, whose own method then applies.
AUTO_MERGE = """mutation($pr: ID!, $head: GitObjectID!, $method: PullRequestMergeMethod) {
  enablePullRequestAutoMerge(input: {pullRequestId: $pr, expectedHeadOid: $head, mergeMethod: $method}) {
    pullRequest { autoMergeRequest { enabledAt } }
  }
}"""
# Auto-merge off again (Ops #272): before a new head goes on a branch whose
# pull request has it on, since GitHub leaves it on for a pusher with write.
AUTO_MERGE_OFF = """mutation($pr: ID!) {
  disablePullRequestAutoMerge(input: {pullRequestId: $pr}) { pullRequest { autoMergeRequest { enabledAt } } }
}"""
# Out of the merge queue again, before a new head goes on its branch (GitHub
# refuses a push to a queued branch).
DEQUEUE = """mutation($pr: ID!) {
  dequeuePullRequest(input: {id: $pr}) { mergeQueueEntry { id } }
}"""
# Ready for review, or back to a draft (Ops #268). GitHub's REST update of a
# pull request takes no draft field: it answers 200 and leaves the draft as
# it was, so only these two mutations change it.
READY_FOR_REVIEW = """mutation($pr: ID!) {
  markPullRequestReadyForReview(input: {pullRequestId: $pr}) { pullRequest { isDraft } }
}"""
TO_DRAFT = """mutation($pr: ID!) {
  convertPullRequestToDraft(input: {pullRequestId: $pr}) { pullRequest { isDraft } }
}"""
WORKFLOW_DIR = ".github/workflows/"
# A Co-authored-by line in a commit message: the credit for someone else's work.
CO_AUTHOR = re.compile(r"^co-authored-by:[ \t]*(.*?)[ \t]*<([^>\n]+)>[ \t]*$", re.IGNORECASE | re.MULTILINE)
# A Carried-from line: the outside pull request whose work a commit carries
# (bramble-duties section 3), what a "merge this one" answer is bound to.
CARRIED_FROM = re.compile(r"^carried-from:[ \t]*([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([1-9][0-9]*)[ \t]*$",
                          re.IGNORECASE | re.MULTILINE)


class RemoteDecisions:
    """GitHubRules' decision store, answered by tw-policy.

    A decision core card id (dec_...) is a Main card (thornswood_decisions/core.py):
    tw-git reads Patrick's answer on it from the core, on its own socket, and
    has tw-policy record an "authorize" (decision_import) before the check, so
    his tap in the app is the record. Any other id is one root recorded."""

    def __init__(self, ask: Callable[[str, dict], dict], ask_decide: Callable[[str, dict], object] | None = None):
        self.ask = ask
        self.ask_decide = ask_decide

    def check(self, decision_id, *, kind, repo, commit, revision=None, pr=None, at=None, line=None) -> Verdict:
        if isinstance(decision_id, str) and decision_id.startswith("dec_"):
            no = self._bring(decision_id)
            if no:
                return Verdict.no(no)
        r = self.ask("decision_check", {"id": decision_id, "kind": kind, "repo": repo, "commit": commit,
                                        "revision": revision, "pr": pr, "line": line})
        return Verdict(bool(r["allowed"]), r["reason"])

    def _bring(self, decision_id: str) -> str | None:
        """Patrick's answer on a Main card, recorded in tw-policy; or why not."""
        if self.ask_decide is None:
            return (f"{decision_id} is a Main card, and tw-git has no route to the decision core to read "
                    "Patrick's answer on it")
        try:
            a = self.ask_decide("main_answer", {"decision_id": decision_id})
        except Refused as e:
            return f"the decision core did not answer for card {decision_id}: {e}"
        if a is None:
            return f"Patrick has not answered Main card {decision_id} on its current revision"
        if not isinstance(a, dict) or a.get("decision_id") != decision_id:
            return f"the decision core's answer for card {decision_id} is not one tw-git reads"
        if a.get("option") != "authorize":
            return f"Patrick answered {a.get('option')!r} on Main card {decision_id}, which authorizes nothing"
        try:
            self.ask("decision_import", {"answer": a})
        except Refused as e:
            return str(e)
        return None


def verb_names(verb_list: dict) -> list[str]:
    """Each script and 'reads' entry a verb list's verbs name."""
    out = []
    for v in (verb_list.get("verbs") or {}).values():
        if not isinstance(v, dict):
            continue
        if isinstance(v.get("script"), str) and v["script"]:
            out.append(v["script"])
        out.extend(r for r in v.get("reads") or [] if isinstance(r, str) and r)
    return out


def remote_names(record: dict, free: list[str]) -> list[str]:
    """Each script a remote record names for a call that changes the box:
    every call whose class is not one of free (a call with no class counts),
    as Thornswood's Auto-Merge.js remoteScripts reads records/remote-commands.json."""
    calls = record.get("calls") if isinstance(record, dict) else None
    if not isinstance(calls, list) or not calls:
        raise ValueError("it lists no calls")
    out = []
    for c in calls:
        if not isinstance(c, dict) or not isinstance(c.get("script"), str) or not c["script"]:
            raise ValueError("a call has no script")
        if c.get("class") not in free and c["script"] not in out:
            out.append(c["script"])
    return out


# Sweep results that keep a tree only because the work is not finished. When
# GitHub holds the tree's commit, the tree is "published" instead (tw-files).
# A remote branch that moved still keeps it: something is changing there.
UNFINISHED = {"open pull request", "no merge proof"}


def branches_file(repo: str) -> str:
    """The file in spool/in/<bot> naming the Bot's branches on GitHub in repo."""
    return f"branches-{repo.split('/')[1]}.json"


def _listed(files: list[str]) -> str:
    """Up to three file names as a pull request's note says them."""
    named = [f"`{f}`" for f in files[:3]] + ([f"{len(files) - 3} more"] if len(files) > 3 else [])
    return named[0] if len(named) == 1 else ", ".join(named[:-1]) + " and " + named[-1]


class GitService:
    def __init__(self, policy: Policy, github: GitHub, ask_policy: Callable[[str, dict], dict], *,
                 mirrors: Path, spool: Path, git_base: str = "https://github.com/",
                 git_env: dict | None = None, allow_file_protocol: bool = False,
                 ask_decide: Callable[[str, dict], object] | None = None,
                 magpie_actions: GitHub | None = None, seal_python: str = seal.VENV_PYTHON):
        self.policy = policy
        # The python with the cryptography library the seal needs (seal.py).
        self.seal_python = seal_python
        self.gh = github
        self.magpie_actions = magpie_actions
        self.ask = ask_policy
        # tw-git's read of Patrick's answers on outside pull request cards
        # (#132) and Main cards (step 6): tw-decide-bots' socket for tw-git alone.
        self.ask_decide = ask_decide
        self.rules = GitHubRules(policy, RemoteDecisions(ask_policy, ask_decide))
        self.mirrors = Path(mirrors)
        self.spool = Path(spool)
        self.git_base = git_base
        self.git_env = git_env or {}
        self.allow_file_protocol = allow_file_protocol
        # The fleet's GitHub writes take turns here (_guarded_write).
        self._write_turn = threading.BoundedSemaphore(policy.data["admission"]["mutating_ops"])
        # One base bundle is made at a time: a mirror's refs name what goes in.
        self._bundling = threading.Lock()
        # tw_git held, one sweep of a repo at a time (_one_sweep).
        self._sweeps_lock = threading.Lock()
        self._sweep_running: dict[str, threading.Lock] = {}
        self._sweep_next: dict[str, Future] = {}
        self.next_issues = NextIssues(lambda args: self.board("scheduler", args),
                                     (bot for bot in policy.bots if not policy.is_router(bot)))

    # Helpers

    def _repo(self, args: dict) -> str:
        repo = args.get("repo")
        repos = self.policy.data["repos"]
        if repo == repos["hermes"]:
            raise Refused("no Bot writes to TWHermesAgents; every change there is Patrick's")
        if repo not in (repos["app"], repos["fork"], repos["ops"]):
            raise Refused(f"{repo} is not a repo the Bots work in")
        return repo

    def _bot(self, args: dict) -> str:
        bot = args.get("bot")
        if not isinstance(bot, str) or not self.policy.is_bot(bot):
            raise Refused(f"{bot!r} is not one of the six Bots")
        return bot

    def _task(self, args: dict) -> str:
        task = str(args.get("task") or "")
        if not task:
            raise Refused("every write names the task it is for")
        return task

    def _app(self, bot: str) -> str:
        return self.policy.app_of(bot)

    def _git(self, repo_dir: Path, *args: str, check: bool = True, extra_config: list[str] | None = None) -> str:
        safe = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "credential.helper=",
                "-c", "submodule.recurse=false", "-c", "transfer.fsckObjects=true",
                "-c", f"protocol.file.allow={'always' if self.allow_file_protocol else 'never'}"]
        for c in extra_config or []:
            safe += ["-c", c]
        r = subprocess.run(["git", "-C", str(repo_dir), *safe, *args], capture_output=True, text=True, env=self._git_env())
        if check and r.returncode != 0:
            raise Refused(f"git {args[0]} failed: {(r.stderr or r.stdout).strip()[-400:]}")
        return r.stdout.strip()

    def _git_env(self) -> dict:
        return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.mirrors), "GIT_TERMINAL_PROMPT": "0",
                "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", **self.git_env}

    def _fetch_auth(self, repo: str, app: str) -> list[str]:
        if self.git_base.startswith("file:"):
            return []
        return [f"http.extraHeader={self.gh.git_auth_header(app, repo, {'contents': 'read', 'metadata': 'read'})}"]

    def _mirror(self, repo: str, app: str, also: Callable[[Path], list[str]] | None = None) -> Path:
        """The mirror of a repo, with its branches as GitHub has them now.
        also: names more refs to fetch, once the branches are in."""
        path = self.mirrors / (repo.replace("/", "__") + ".git")
        path.parent.mkdir(parents=True, exist_ok=True)
        auth = self._fetch_auth(repo, app)
        # One fetch of a mirror at a time. tw-git answers each call on its own
        # thread, and two fetches of the same mirror moved the same refs under
        # each other: a push of echo/4394-hub-signout-target failed on 11 Nov
        # 2026 with "cannot lock ref 'refs/remotes/origin/main': is at 472ffbd
        # but expected f6ae996" (Ops #293). The second waits for the first.
        with open(path.parent / (path.name + ".fetching"), "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            if not path.exists():
                subprocess.run(["git", "init", "-q", "--bare", str(path)], check=True, capture_output=True)
            self._git(path, "fetch", "-q", "--prune", self._url(repo), "+refs/heads/*:refs/remotes/origin/*",
                      extra_config=auth)
            more = also(path) if also else []
            if more:
                self._git(path, "fetch", "-q", self._url(repo), *more, extra_config=auth)
        return path

    def _url(self, repo: str) -> str:
        return f"{self.git_base}{repo}" + ("" if self.git_base.startswith("file:") else ".git")

    def _begin(self, bot, task, action, repo, target, commit, undone: bool = False, stands: bool = False) -> dict:
        args = {"bot": bot, "task": task, "action": action, "repo": repo, "target": target, "commit": commit}
        if undone:
            args["undone"] = True
        if stands:
            args["stands"] = True
        return self.ask("op_begin", args)

    def _finish(self, key: str, outcome: str, receipt=None, reason: str | None = None) -> None:
        self.ask("op_finish", {"key": key, "outcome": outcome, "receipt": receipt, "reason": reason})

    def _guarded_write(self, bot, task, action, repo, target, commit, *, write: Callable[[], object],
                       read_back: Callable[[], object | None], undone: bool = False,
                       stands: dict | None = None) -> dict:
        """op_begin, the one write, read back, report. read_back returns a
        receipt when the write is visible on GitHub, None when it is not.
        undone: the caller read GitHub just now and the write's effect is not
        there, so a receipt for the same write is of a past state.
        stands: the receipt of this write's effect, which the caller read on
        GitHub just now. There is nothing to write, and this is the answer.

        A write that meets another one waits for its turn. tw-git answers each
        call on its own thread and is the only one that writes, and until 27
        Dec 2026 the second write was refused at once ("1 GitHub write already
        in flight"): Bramble's sweep put Thornswood #10397 in the merge queue
        in the four seconds Magpie's push took, was refused, went on to the
        next, and the pull request stayed out until another whole sweep."""
        if stands is not None:
            return self._one_write(bot, task, action, repo, target, commit, write, read_back, undone, stands)
        with self._write_turn:
            return self._one_write(bot, task, action, repo, target, commit, write, read_back, undone, None)

    def _one_write(self, bot, task, action, repo, target, commit, write, read_back, undone, stands) -> dict:
        op = self._begin(bot, task, action, repo, target, commit, undone, stands is not None)
        if op["state"] == "reconcile":
            found = read_back()
            self.ask("op_reconcile", {"key": op["key"], "found": found is not None, "receipt": found})
            if found is not None:
                return {"done": True, "reconciled": True, "receipt": found}
            op = self._begin(bot, task, action, repo, target, commit, undone, stands is not None)
        if op["state"] == "stands":
            return {"done": True, "stands": True, "receipt": stands}
        try:
            answer = write()
        except GitHubError as e:
            if e.status and 400 <= e.status < 500:
                self._finish(op["key"], "failed", reason=str(e))
                raise Refused(f"GitHub refused {action}: {e}") from e
            self._finish(op["key"], "unknown", reason=str(e))
            raise Refused(f"{action} on {target}: GitHub's answer was lost ({e}); it will be read back before anything else") from e
        except Refused as e:
            self._finish(op["key"], "failed", reason=str(e))
            raise
        except Exception as e:
            self._finish(op["key"], "unknown", reason=f"{type(e).__name__}: {e}")
            raise Refused(f"{action} on {target}: the outcome is unknown ({type(e).__name__}); it will be read back before anything else") from e
        # GitHub took the write; reading it back can still fail (a reset
        # connection, a rate limit). The write then ends unknown like a lost
        # answer, never stays begun: 27 Nov 2026 16:26 UTC, Thornswood-Ops
        # #592 merged, the GET that reads it back failed inside urllib, the
        # operation stayed "started", and with one write in flight at a time
        # every Bot's every GitHub write was refused for two days.
        try:
            receipt = read_back()
        except Exception as e:
            self._finish(op["key"], "unknown", {"answer": answer},
                         f"the write was sent; reading it back failed: {type(e).__name__}: {e}")
            raise Refused(f"{action} on {target} was sent, but reading it back failed ({type(e).__name__}); "
                          "it will be read back before anything else") from e
        if receipt is None:
            self._finish(op["key"], "unknown", {"answer": answer}, "the write was sent but is not visible on GitHub yet")
            raise Refused(f"{action} on {target} was sent but GitHub does not show it yet; it will be read back before anything else")
        self._finish(op["key"], "confirmed", receipt)
        return {"done": True, "receipt": receipt}

    def _check(self, v: Verdict) -> None:
        if not v.allowed:
            raise Refused(v.reason)

    # Reads GitHub itself

    def _pr(self, repo: str, number: int) -> PullRequest:
        raw = self.gh.get("bramble", repo, f"/repos/{repo}/pulls/{int(number)}")
        head_repo = ((raw.get("head") or {}).get("repo") or {}).get("full_name")
        head_ref = raw["head"]["ref"]
        author_bot = self.policy.branch_owner(head_ref) if head_repo == repo else None
        files = []
        for f in self.gh.get_all("bramble", repo, f"/repos/{repo}/pulls/{int(number)}/files"):
            files.append(f["filename"])
            if f.get("previous_filename"):
                files.append(f["previous_filename"])
        if raw.get("changed_files", 0) > len({f for f in files}):
            raise Refused(f"PR {number} changes {raw['changed_files']} files and GitHub listed {len(files)}; nothing merges unseen")
        # Whose work it holds: every commit's author and each Co-authored-by
        # line (Patrick, 8 Nov 2026: outside work merges only on his word).
        commits = self.gh.get_all("bramble", repo, f"/repos/{repo}/pulls/{int(number)}/commits")
        if raw.get("commits", 0) > len(commits):
            raise Refused(f"PR {number} has {raw['commits']} commits and GitHub listed {len(commits)}; nothing merges unseen")
        credits, carried_from = [], []
        for c in commits:
            sha, body = c.get("sha", ""), c.get("commit") or {}
            author = body.get("author") or {}
            credits.append(Credit(commit=sha, name=author.get("name") or "", email=author.get("email") or "",
                                  login=(c.get("author") or {}).get("login")))
            for name, email in CO_AUTHOR.findall(body.get("message") or ""):
                credits.append(Credit(commit=sha, name=name, email=email, co_author=True))
            for r, n in CARRIED_FROM.findall(body.get("message") or ""):
                if (r, int(n)) not in carried_from:
                    carried_from.append((r, int(n)))
        # What it closes on merge: GitHub reads the closing words in its body
        # and in each commit's message that reaches the default branch.
        # Each keeps where the words are, so a refusal sends its owner there.
        closes = []
        for place, text in [("its body", raw.get("body") or "")] + [
                (f"the message of its commit {c.get('sha', '')[:12]}", (c.get("commit") or {}).get("message") or "")
                for c in commits]:
            closes += [(*found, place) for found in body_closes(repo, text)]
        body_carried = []
        for r, n in CARRIED_FROM.findall(raw.get("body") or ""):
            if (r, int(n)) not in body_carried:
                body_carried.append((r, int(n)))
        return PullRequest(repo=repo, number=int(number), head_sha=raw["head"]["sha"], head_ref=head_ref,
                           base_ref=raw["base"]["ref"], author_bot=author_bot, author_login=raw["user"]["login"],
                           files=files, labels=[l["name"] for l in raw.get("labels", [])],
                           draft=bool(raw.get("draft")), merged=bool(raw.get("merged")), credits=credits,
                           carried_from=carried_from, body_carried_from=body_carried,
                           body_closes=closes)

    def _open_prs_named(self, pr: PullRequest) -> list[tuple[str, int, str, str]]:
        """The other open pull requests pr's body or a commit message names
        with a closing keyword, and where. Its own number is no harm: the
        words act only once its commit is on the base branch, so its work is
        in by then (27 Dec 2026, Ops #1524: Thornswood #10283's commit
        "Resolve #10283's merge conflict" kept it out of the queue).
        GitHub closes only where the one merging may write, so a repo
        Bramble's App is not on cannot lose one this way and is not read."""
        reach = {r.lower(): r for r in self.policy.data["github_apps"]["bramble"]["repos"]}
        out = []
        for where, number, said, place in pr.body_closes:
            repo = reach.get(where.lower())
            if repo is None or (repo.lower() == pr.repo.lower() and number == pr.number):
                continue
            try:
                raw = self.gh.get(self.policy.reader_for(repo), repo, f"/repos/{repo}/issues/{int(number)}")
            except GitHubError as e:
                if e.status == 404:
                    continue  # nothing there to close
                raise Refused(f"{repo}#{number}, which {place} (PR {pr.number}) closes, cannot be read ({e}); "
                              "nothing merges unseen") from e
            if raw.get("pull_request") and raw.get("state") == "open":
                out.append((repo, int(number), said, place))
        return out

    def _merged_pr(self, repo: str, number: int) -> PullRequest:
        """A pull request as it stands, without its files and commits: all
        that closing an issue as done by it asks is whether it merged. _pr
        reads every file and commit so that nothing merges unseen, and it
        refused a merged pull request over 250 commits, so its issue could
        not be closed (Ops #307, 12 Nov 2026: Thornswood #4536 and PR 5381,
        280 commits)."""
        # TWHermesAgents has no Bot App installed; it is public, so a token
        # for any repo Bramble's App is on reads its pull requests.
        via = repo if self.policy.app_reaches("bramble", repo) else self.policy.data["repos"]["ops"]
        raw = self.gh.get("bramble", via, f"/repos/{repo}/pulls/{int(number)}")
        return PullRequest(repo=repo, number=int(number), head_sha=raw["head"]["sha"], head_ref=raw["head"]["ref"],
                           base_ref=raw["base"]["ref"], author_bot=None, author_login=raw["user"]["login"],
                           merged=bool(raw.get("merged")))

    def _checks(self, repo: str, sha: str) -> list[CheckRun]:
        runs = self.gh.get_all("bramble", repo, f"/repos/{repo}/commits/{sha}/check-runs?filter=all", key="check_runs")
        # Only GitHub Actions' own runs count: an App that can post checks
        # cannot post a green one by name.
        runs = [r for r in runs if ((r.get("app") or {}).get("slug") == CHECKS_APP)]
        runs.sort(key=lambda r: r["id"])
        return [CheckRun(name=r["name"], head_sha=r["head_sha"], status=r["status"], conclusion=r.get("conclusion")) for r in runs]

    def _queue_state(self, repo: str, number: int, base: str) -> dict:
        """The base branch's merge queue (None when it has none), and the PR's
        node id, head and whether it is in the queue, from GraphQL."""
        owner, name = repo.split("/", 1)
        data = self.gh.graphql("bramble", repo, READ, QUEUE_STATE,
                               {"owner": owner, "name": name, "number": int(number), "branch": base})
        r = data.get("repository") or {}
        p = r.get("pullRequest") or {}
        return {"queue": (r.get("mergeQueue") or {}).get("id"), "id": p.get("id"), "head": p.get("headRefOid"),
                "queued": bool(p.get("isInMergeQueue")), "merged": bool(p.get("merged")),
                "auto": bool(p.get("autoMergeRequest"))}

    def _open_queue_states(self, repo: str, base: str) -> dict[int, dict]:
        """_queue_state for every open pull request on base, read in one
        GraphQL call for each hundred of them, by number."""
        owner, name = repo.split("/", 1)
        out: dict[int, dict] = {}
        after = None
        while True:
            data = self.gh.graphql("bramble", repo, READ, OPEN_QUEUE_STATES,
                                   {"owner": owner, "name": name, "branch": base, "after": after})
            r = data.get("repository") or {}
            queue = (r.get("mergeQueue") or {}).get("id")
            prs = r.get("pullRequests") or {}
            for p in prs.get("nodes") or []:
                out[int(p["number"])] = {"queue": queue, "id": p.get("id"), "head": p.get("headRefOid"),
                                         "queued": bool(p.get("isInMergeQueue")), "merged": bool(p.get("merged")),
                                         "auto": bool(p.get("autoMergeRequest"))}
            page = prs.get("pageInfo") or {}
            if not page.get("hasNextPage") or not page.get("endCursor"):
                return out
            after = page["endCursor"]

    def _held_files_path(self, repo: str) -> Path:
        return self.mirrors / "held-files" / (repo.replace("/", "__") + ".json")

    def _read_held_files(self, repo: str) -> dict:
        """The files tw_git held read for each open pull request's head, kept
        between calls and across restarts: {number: {"head", "files"}}, and
        "note", the hash of the note on its pull request that GitHub showed
        at that head (_card_note), and "standing", that this head was put in
        the merge queue on Patrick's yes to all of them (_on_standing_yes), and
        "conflict", that this head conflicts with its base (_conflicts), and
        "own", whether all of it came through Patrick's sign-in
        (_sessions_own), and "again", what failed both of the last two times the merge queue
        dropped this head, and when the last was (_failed_again), and "drop",
        the last build the queue dropped this head on (_dropped_on), and
        "yes", since when the note says his yes ("" while it never did), and
        whether it still does."""
        try:
            raw = json.loads(self._held_files_path(repo).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        out = {}
        for k, v in (raw.items() if isinstance(raw, dict) else ()):
            if (isinstance(v, dict) and SHA.fullmatch(str(v.get("head") or ""))
                    and isinstance(v.get("files"), list) and all(isinstance(f, str) for f in v["files"])):
                out[str(k)] = {"head": v["head"], "files": list(v["files"])}
                if isinstance(v.get("note"), str) and NOTE_HASH.fullmatch(v["note"]):
                    out[str(k)]["note"] = v["note"]
                for mark in ("standing", "conflict"):
                    if v.get(mark) is True:
                        out[str(k)][mark] = True
                if isinstance(v.get("own"), bool):
                    out[str(k)]["own"] = v["own"]
                again = v.get("again")
                if (isinstance(again, dict) and isinstance(again.get("at"), str) and isinstance(again.get("files"), list)
                        and all(isinstance(f, str) for f in again["files"])):
                    out[str(k)]["again"] = {"at": again["at"], "files": list(again["files"])}
                drop, yes = v.get("drop"), v.get("yes")
                if isinstance(drop, dict) and all(isinstance(drop.get(f), str) for f in ("at", "base", "failed")):
                    out[str(k)]["drop"] = {f: drop[f] for f in ("at", "base", "failed")}
                if isinstance(yes, dict) and isinstance(yes.get("at"), str) and isinstance(yes.get("now"), bool):
                    out[str(k)]["yes"] = {"at": yes["at"], "now": yes["now"]}
        return out

    def _write_held_files(self, repo: str, kept: dict) -> None:
        path = self._held_files_path(repo)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(kept, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)

    def _branch_rules(self, repo: str, branch: str) -> list[dict]:
        return self.gh.get_all("bramble", repo, f"/repos/{repo}/rules/branches/{quote(branch)}")

    def _branch_checks(self, repo: str, branch: str) -> set[str]:
        """The status checks GitHub's rules require on this branch, read from
        GitHub itself, so auto-merge waits for what the policy names."""
        return {c.get("context") for r in self._branch_rules(repo, branch) if r.get("type") == "required_status_checks"
                for c in ((r.get("parameters") or {}).get("required_status_checks") or []) if c.get("context")}

    def _verb_lists(self, repo: str, ref: str) -> dict[str, dict]:
        out = {}
        for path in self.policy.data["runs"]["verb_lists"]:
            try:
                raw = self.gh.get("bramble", repo, f"/repos/{repo}/contents/{path}?ref={quote(ref)}")
            except GitHubError as e:
                if e.status == 404:
                    continue
                raise
            out[path] = json.loads(base64.b64decode(raw["content"]))
        return out

    def _verb_paths(self, repo: str, ref: str) -> list[str]:
        """Each script and 'reads' entry the verbs of this repo's verb lists
        name on ref, and each script its remote records name for a call that
        changes the box (merge.patrick_paths), as Thornswood's Auto-Merge.js
        reads them from main. A list ref does not have names nothing."""
        out = []
        for path in self.policy.patrick_verb_lists(repo):
            try:
                raw = self.gh.get("bramble", repo, f"/repos/{repo}/contents/{path}?ref={quote(ref)}")
            except GitHubError as e:
                if e.status == 404:
                    continue
                raise
            try:
                out.extend(verb_names(json.loads(base64.b64decode(raw["content"]))))
            except (KeyError, ValueError, AttributeError) as e:
                raise Refused(f"{path} on {ref} in {repo} could not be read as a verb list ({e}); nothing merges unseen") from e
        free = self.policy.patrick_remote_free(repo)
        for path in self.policy.patrick_remote_records(repo):
            try:
                raw = self.gh.get("bramble", repo, f"/repos/{repo}/contents/{path}?ref={quote(ref)}")
            except GitHubError as e:
                if e.status == 404:
                    continue
                raise
            try:
                out.extend(remote_names(json.loads(base64.b64decode(raw["content"])), free))
            except (KeyError, ValueError, AttributeError) as e:
                raise Refused(f"{path} on {ref} in {repo} could not be read as a remote record ({e}); nothing merges unseen") from e
        return out

    def _git_bytes(self, repo_dir: Path, *args: str) -> bytes:
        """What a git read of a mirror prints, byte for byte: _git's answer is
        text with its ends trimmed, which two different files can share."""
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.mirrors), "GIT_TERMINAL_PROMPT": "0",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", **self.git_env}
        r = subprocess.run(["git", "-C", str(repo_dir), *args], capture_output=True, env=env)
        if r.returncode != 0:
            raise Refused(f"git {args[0]} failed: {r.stderr.decode('utf-8', 'replace').strip()[-400:]}")
        return r.stdout

    def _same_held(self, mirror: Path, then: str | None, now: str) -> bool:
        """Whether one held file's change at a new head (now, as _held_change
        gives it) is the change Patrick passed at an earlier one (then): the
        same blob to the same blob, or, once main has changed the file under
        the pull request, the pull request's own lines unchanged and in their
        place in main's new file (own_change.same_change). A file added or
        deleted, a mode that differs, and anything but a plain file are the
        same only blob for blob."""
        if then is None:
            return False
        if then == now:
            return True
        old, new = then.split(" "), now.split(" ")
        if old[:2] != new[:2] or not set(old[:2]) <= {"100644", "100755"}:
            return False
        texts = {b: self._git_bytes(mirror, "cat-file", "blob", b) for b in {*old[2:], *new[2:]}}
        ids = {t: b for b, t in texts.items()}

        def diff(a: bytes, b: bytes) -> bytes:
            return self._git_bytes(mirror, "diff", "-U0", "--inter-hunk-context=0", "--text", "--no-color",
                                   "--no-ext-diff", "--no-textconv", ids[a], ids[b])
        return same_change(texts[old[2]], texts[old[3]], texts[new[2]], texts[new[3]], diff)

    def _held_change(self, mirror: Path, repo: str, base: str, head: str, verb_paths: list[str]) -> dict | None:
        """What head changes in held files (merge.patrick_paths), against its
        merge base with base: {path: "<old mode> <new mode> <old blob> <new
        blob>"}, read from git, or None when the mirror does not hold head.
        The held files are those under the base's verb lists (verb_paths)
        and under the head's own, so a verb the pull request adds holds its
        script here too. Two heads whose maps agree make the same change to
        each held file, from the same file to the same file; where they do
        not, _same_held reads the lines."""
        if not SHA.fullmatch(head or "") or subprocess.run(
                ["git", "-C", str(mirror), "cat-file", "-e", f"{head}^{{commit}}"], capture_output=True).returncode:
            return None
        mb = self._git(mirror, "merge-base", head, f"refs/remotes/origin/{base}", check=False)
        if not SHA.fullmatch(mb or ""):
            return None
        names = list(verb_paths)
        for path in self.policy.patrick_verb_lists(repo):
            if self._git(mirror, "cat-file", "-t", f"{head}:{path}", check=False) != "blob":
                continue
            try:
                names.extend(verb_names(json.loads(self._git(mirror, "cat-file", "blob", f"{head}:{path}"))))
            except (ValueError, AttributeError) as e:
                raise Refused(f"{path} at {head[:12]} in {repo} could not be read as a verb list ({e}); "
                              "nothing is carried unseen") from e
        for path in self.policy.patrick_remote_records(repo):
            if self._git(mirror, "cat-file", "-t", f"{head}:{path}", check=False) != "blob":
                continue
            try:
                names.extend(remote_names(json.loads(self._git(mirror, "cat-file", "blob", f"{head}:{path}")),
                                          self.policy.patrick_remote_free(repo)))
            except (ValueError, AttributeError) as e:
                raise Refused(f"{path} at {head[:12]} in {repo} could not be read as a remote record ({e}); "
                              "nothing is carried unseen") from e
        # --no-abbrev: --raw cuts its blob ids short, and --full-index is for patches.
        raw = self._git(mirror, "diff", "--raw", "-z", "--no-abbrev", "--no-renames",
                        "--no-ext-diff", "--no-textconv", mb, head)
        parts = raw.split("\0")
        out = {}
        for meta, path in zip(parts[0::2], parts[1::2]):
            if not meta.startswith(":"):
                continue
            if self.policy.patrick_files(repo, [path], names):
                old_mode, new_mode, old_blob, new_blob, _status = meta[1:].split(" ")
                out[path] = f"{old_mode} {new_mode} {old_blob} {new_blob}"
        return out

    def _carried_yes(self, repo: str, number: int, head: str, base: str, verb_paths: list[str],
                     mirror: Callable[[], Path]) -> dict | None:
        """Patrick's merge yes at an earlier head of this pull request, carried
        to head when head changes no held file in a way that yes did not pass:
        its own change to each held file is the one it made at the head he
        authorized (_same_held; a held change dropped since is main's file,
        which main's own merge passed). A merge of main or a fix outside the
        held files carries his yes; any other change to a held file, a new
        one included, owes a new card.

        Until 22 Dec 2026 a held file carried only when main had not touched
        it, blob for blob. Thornswood's most changed held files are the ones
        most pull requests change (Add-ContentRecords.py, Build-LastPlugin.py,
        verbs.json, build.yml), so a merge of main owed a new card with not a
        line of the pull request's own changed. Of the 78 cards that asked
        again about a new head from 29 Nov to 21 Dec, 37 were that.
        The card that stands for the new head, as main_standing would give
        it, or None."""
        try:
            yeses = self.ask_decide("main_merge_yeses", {"repo": repo, "pr": number})
        except Refused:
            return None
        if not yeses:
            return None
        try:
            where = mirror()
            now = self._held_change(where, repo, base, head, verb_paths)
        except Refused:
            # Not read, so not carried: the head owes its card.
            return None
        if not now:
            return None
        for y in yeses:
            if y.get("commit") == head:
                continue
            try:
                then = self._held_change(where, repo, base, y["commit"], verb_paths)
            except Refused:
                continue
            try:
                if then is None or not all(self._same_held(where, then.get(p), v) for p, v in now.items()):
                    continue
            except Refused:
                continue
            if self.rules.decisions._bring(y["decision_id"]):
                continue
            try:
                r = self.ask("decision_carry", {"from": y["decision_id"], "commit": head, "pr": number, "repo": repo,
                                                "evidence": [
                                                    f"{p} {v}" + ("" if then[p] == v else f", the same lines as {then[p]}")
                                                    for p, v in sorted(now.items())]})
            except Refused:
                # Spent or dead here: it stands for no head, so the head owes its card.
                continue
            return {"decision_id": r["id"], "state": "authorized",
                    "carried_from": {"decision_id": y["decision_id"], "head": y["commit"]}}
        return None

    def _issue(self, repo: str, number: int) -> Issue:
        raw = self.gh.get(self.policy.reader_for(repo), repo, f"/repos/{repo}/issues/{int(number)}")
        return Issue(repo=repo, number=int(number), author_login=raw["user"]["login"],
                     assignees=[a["login"] for a in raw.get("assignees", [])],
                     labels=[l["name"] for l in raw.get("labels", [])], open=raw.get("state") == "open",
                     pull_request=bool(raw.get("pull_request")))

    def _ref_sha(self, repo: str, branch: str) -> str | None:
        try:
            raw = self.gh.get(self.policy.reader_for(repo), repo, f"/repos/{repo}/git/ref/heads/{quote(branch)}")
        except GitHubError as e:
            if e.status == 404:
                return None
            raise
        return raw["object"]["sha"]

    # Ops

    def push(self, caller: str, args: dict) -> dict:
        bot, repo, task = self._bot(args), self._repo(args), self._task(args)
        branch = str(args.get("branch") or "")
        bundle = self._carried_bundle(bot, branch, str(args.get("bundle") or ""))
        app = self._app(bot)
        mirror = self._mirror(repo, app)
        incoming = f"refs/tw/in/{bot}/{branch}"
        self._git(mirror, "bundle", "verify", "-q", str(bundle))
        # Git reads a bundle through its file transport, which is off for
        # every other fetch here; it is on for this one path, which _bundle
        # checked is a plain file in this Bot's spool.
        self._git(mirror, "fetch", "-q", str(bundle), f"+refs/heads/{branch}:{incoming}",
                  extra_config=["protocol.file.allow=always"])
        new = self._git(mirror, "rev-parse", incoming)
        base_branch = self.policy.data["merge"]["base"][repo]
        base = self._git(mirror, "merge-base", new, f"refs/remotes/origin/{base_branch}", check=False)
        if not SHA.fullmatch(base or ""):
            raise Refused(f"{branch} shares no history with {base_branch}")
        names = self._git(mirror, "log", "--format=", "--name-only", f"{base}..{new}").splitlines()
        changed = sorted({n for n in names if n})
        limit = self.policy.data["brokers"]["files"]["max_changed_files"]
        if len(changed) > limit:
            raise Refused(f"{branch} changes {len(changed)} files; a task changes at most {limit}")
        workflows = any(n.startswith(WORKFLOW_DIR) for n in changed)
        remote = self._git(mirror, "rev-parse", "-q", "--verify", f"refs/remotes/origin/{branch}", check=False) or None
        rewrites = bool(remote) and subprocess.run(
            ["git", "-C", str(mirror), "merge-base", "--is-ancestor", remote, new]).returncode != 0
        self._check(self.rules.push(bot, repo, f"refs/heads/{branch}", force_with_lease=rewrites,
                                    workflow_files_changed=workflows))
        push_app = "bramble" if (workflows and bot == "bramble") else app
        perms = WRITE["push_workflows"] if push_app == "bramble" and workflows else WRITE["push"]

        def write():
            spec = [f"{new}:refs/heads/{branch}"]
            lease = [f"--force-with-lease=refs/heads/{branch}:{remote or ''}"] if rewrites or remote is None else []
            # The token is minted for the push App even in the tests' file://
            # world, so the App and permissions a push uses are what is tested.
            header = self.gh.git_auth_header(push_app, repo, perms)
            auth = [] if self.git_base.startswith("file:") else [f"http.extraHeader={header}"]
            self._git(mirror, "push", "-q", *lease, self._url(repo), *spec, extra_config=auth)
            return {"pushed": new}

        def read_back():
            return {"ref": f"refs/heads/{branch}", "sha": new} if self._ref_sha(repo, branch) == new else None

        if remote and remote != new:
            self._auto_merge_off(bot, task, repo, branch, remote)
        out = self._guarded_write(bot, task, "push", repo, f"refs/heads/{branch}", new, write=write, read_back=read_back)
        out.update({"sha": new, "changed_files": len(changed), "workflow_change": workflows})
        return out

    def _auto_merge_off(self, bot: str, task: str, repo: str, branch: str, head: str) -> None:
        """Before a new head goes on a branch, its open pull request comes out
        of the merge queue and off auto-merge, so nothing merges at a head
        Bramble did not merge, and the push is not refused.
        Bramble turns auto-merge on at one exact head, but GitHub leaves it on
        when someone with write access pushes again, and the workers' App has
        contents write: Thornswood #5651 (9 Nov 2026) went into the merge
        queue at a new head before anyone read it, and #5744 (11 Nov) merged
        at a head Bramble had said it was holding (Ops #272). And GitHub
        refuses a push to a branch whose pull request is in the merge queue:
        Sprocket's fix to #5905, queued at 69ac0d2, could not go up (12 Nov
        2026, 12:10 PM Mountain). A merge at the new head is a new merge op.
        When either cannot be done, the push does not go."""
        owner = repo.split("/", 1)[0]
        for raw in self.gh.get_all("bramble", repo, f"/repos/{repo}/pulls?state=open&head={quote(owner + ':' + branch)}"):
            if raw.get("state") != "open" or (raw.get("head") or {}).get("ref") != branch:
                continue
            number = int(raw["number"])
            base = raw["base"]["ref"]
            state = self._queue_state(repo, number, base)
            if state["queued"]:
                def write(node=state["id"]):
                    data = self.gh.graphql("bramble", repo, WRITE["merge"], DEQUEUE, {"pr": node})
                    return {"dequeued": bool((data.get("dequeuePullRequest") or {}).get("mergeQueueEntry"))}

                def read_back(number=number):
                    return {"queued": False} if not self._queue_state(repo, number, base)["queued"] else None

                self._guarded_write(bot, task, "dequeue", repo, f"pr/{number}", head,
                                    write=write, read_back=read_back, undone=True)
                state = self._queue_state(repo, number, base)
            if not state["auto"]:
                continue

            def write(node=state["id"]):
                data = self.gh.graphql("bramble", repo, WRITE["merge"], AUTO_MERGE_OFF, {"pr": node})
                return {"auto_merge": bool((((data.get("disablePullRequestAutoMerge") or {}).get("pullRequest") or {})
                                            .get("autoMergeRequest")))}

            def read_back(number=number):
                now = self.gh.get("bramble", repo, f"/repos/{repo}/pulls/{number}")
                return {"auto_merge": False} if not now.get("auto_merge") else None

            # undone: it was read on just now, so an earlier "off" at this
            # head is of a past state (Bramble turned it on again since).
            self._guarded_write(bot, task, "auto-merge-off", repo, f"pr/{number}", head,
                                write=write, read_back=read_back, undone=True)

    def _carried_bundle(self, bot: str, branch: str, name: str) -> Path:
        """The bundle a push sends: from the Bot's own spool, or, when Bramble
        carries a workflow change for a Bot it may push for (policy branches
        bramble_may_push_for), from that Bot's spool, where its tw-files made
        it. Bramble cannot make it: its own tree is not the worker's, and the
        push must carry the worker's commit as it is. Until 12 Nov 2026 only
        Bramble's spool was read, so every such push was refused ("is not a
        bundle in bramble's spool", Ops #277), and the workers' workflow fixes
        (#4135, #5765, #2760, #5706 and more) could never reach GitHub. Whether the push
        may go at all is still the push rule's (github.py push): Bramble pushes
        to that branch only a change to a workflow file."""
        owner = self.policy.branch_owner(branch)
        if bot == "bramble" and owner in self.policy.data["branches"]["bramble_may_push_for"]:
            try:
                return self._bundle(owner, name)
            except Refused:
                pass
        return self._bundle(bot, name)

    def _bundle(self, bot: str, name: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}\.bundle", name):
            raise Refused("name the bundle tw-files made, by its file name")
        root = (self.spool / "out" / bot).resolve()
        path = (root / name).resolve()
        if path.parent != root or not path.is_file() or path.is_symlink():
            raise Refused(f"{name} is not a bundle in {bot}'s spool")
        return path

    def base(self, caller: str, args: dict) -> dict:
        """The base branch as a bundle in spool/in/<bot>, for tw-files to
        start a task's tree from. Read only.

        With branch, one of the Bot's own branches that GitHub has, the
        bundle carries that branch's head too, and tw-files opens the tree
        there: a fix to an open pull request goes on top of its head instead
        of being rebuilt on today's base and force-pushed, which made its
        review start over (Ops #311, 12 Nov 2026: Magpie's #5865)."""
        bot, repo = self._bot(args), self._repo(args)
        branch = str(args.get("branch") or "")
        if branch and not self.policy.own_branch(bot, branch):
            raise Refused(f"{branch} is not {self.policy.bot_name(bot)}'s; a tree opens only on a branch of its own")
        if repo == self.policy.data["repos"]["fork"] and not self.policy.bots[bot].get("fork_branches"):
            raise Refused(f"only Wisp works in the engine fork, not {self.policy.bot_name(bot)}")
        if not self.policy.app_reaches(self._app(bot), repo):
            raise Refused(f"{self.policy.bot_name(bot)} does not work in {repo}; it is Bramble's alone")
        base = self.policy.data["merge"]["base"][repo]
        mirror = self._mirror(repo, self._app(bot))
        out = self.spool / "in" / bot
        out.mkdir(parents=True, exist_ok=True)
        with self._bundling:
            sha = self._git(mirror, "rev-parse", f"refs/remotes/origin/{base}")
            tip = None
            if branch:
                tip = self._git(mirror, "rev-parse", "-q", "--verify", f"refs/remotes/origin/{branch}^{{commit}}",
                                check=False)
                if not SHA.fullmatch(tip or ""):
                    raise Refused(f"GitHub has no branch {branch} in {repo}; leave branch out to start from {base}")
            name = self._base_bundle(mirror, out, repo, base, sha, branch if tip and tip != sha else "", tip)
            self._git(mirror, "update-ref", f"refs/heads/{base}", sha)
        prune_base_bundles(out, current=name)
        self._list_branches(bot, repo, mirror)
        got = {"bundle": name, "base": base, "sha": sha}
        if branch:
            got.update(branch=branch, branch_sha=tip)
        return got

    def _start(self, mirror: Path, base: str, sha: str, *, move: bool = False) -> str | None:
        """The commit of the base branch whose history every tree gets as one and the same pack: kept in the
        mirror, and moved only once the commits since are many (START_MOVES_AT). It is a parent of the base's
        head, never the head, so what comes after it always names the base branch. None for a base of one
        commit, whose bundle is whole."""
        ref = f"refs/tw/start/{base}"
        have = self._git(mirror, "rev-parse", "-q", "--verify", ref, check=False)
        if SHA.fullmatch(have or "") and have != sha and not move and self._holds(mirror, sha, have):
            return have
        parent = self._git(mirror, "rev-parse", "-q", "--verify", f"{sha}~1", check=False)
        if not SHA.fullmatch(parent or ""):
            return None
        self._git(mirror, "update-ref", ref, parent)
        return parent

    def _holds(self, mirror: Path, tip: str, commit: str) -> bool:
        return subprocess.run(["git", "-C", str(mirror), "merge-base", "--is-ancestor", commit, tip],
                              capture_output=True).returncode == 0

    def _base_bundle(self, mirror: Path, out: Path, repo: str, base: str, sha: str, branch: str,
                     tip: str | None) -> str:
        """The base bundle's name in out, made when it is not there. It holds the commits since the repo's
        start, and the start's own bundle, the history before it, lies beside it for a tree that lacks it.

        Until 27 Dec 2026 each base bundle held the whole history. Main moves with every merge, so no two were
        alike, tw-files could share no pack between two trees (worktree_packs.py), and each tree kept 217 MB of
        Thornswood's history of its own: 31 trees took the VM's disk to 1.8 GB over the fleet queue's floor."""
        def make(name: str, refs: dict[str, str], *without: str) -> int:
            path = out / name
            if not path.exists():
                tmp = out / f".{name}.tmp"
                for ref, commit in refs.items():
                    self._git(mirror, "update-ref", ref, commit)
                try:
                    self._git(mirror, "bundle", "create", "-q", str(tmp), *refs, *without)
                finally:
                    for ref in refs:
                        if ref != f"refs/heads/{base}":
                            self._git(mirror, "update-ref", "-d", ref, check=False)
                os.replace(tmp, path)
            return path.stat().st_size

        # One line per repo and base, so a bundle with a branch in it is the
        # newest of its line and the next base call prunes it like any other.
        line, head = f"{repo.split('/')[1]}-{base.replace('/', '-')}", f"refs/heads/{base}"
        refs, last = {head: sha, **({f"refs/heads/{branch}": tip} if branch else {})}, (tip if branch else sha)[:12]
        start = self._start(mirror, base, sha)
        if start is None or (branch and self._holds(mirror, start, tip)):
            # A branch with nothing after the start is in no bundle built on
            # it: git leaves out a ref it has nothing to say about.
            make(f"{line}-{last}.bundle", refs)
            return f"{line}-{last}.bundle"
        make(f"{line}-{start[:12]}.bundle", {head: start})
        name = f"{line}-on-{start[:12]}-{last}.bundle"
        if make(name, refs, f"^{start}") > START_MOVES_AT and not branch:
            moved = self._start(mirror, base, sha, move=True)
            if moved != start:
                make(f"{line}-{moved[:12]}.bundle", {head: moved})
                name = f"{line}-on-{moved[:12]}-{last}.bundle"
                make(name, refs, f"^{moved}")
        return name

    def _list_branches(self, bot: str, repo: str, mirror: Path) -> int:
        """Record the Bot's branches GitHub has now, read from its pruned mirror."""
        on_github = sorted(b for b in self._git(mirror, "for-each-ref", "--format=%(refname:lstrip=3)",
                                                "refs/remotes/origin/").split("\n")
                           if b and self.policy.own_branch(bot, b))
        out = self.spool / "in" / bot
        out.mkdir(parents=True, exist_ok=True)
        listed = out / branches_file(repo)
        tmp = out / f".{listed.name}.tmp"
        tmp.write_text(json.dumps({"repo": repo, "branches": on_github}))
        os.replace(tmp, listed)
        return len(on_github)

    def _sweep_branch_proof(self, repo: str, reader: str, mirror: Path, branch: str,
                            remote_head: str | None) -> tuple[str, str]:
        """Resolve the latest same-repository PR and prove its merge is still on the base."""
        owner = repo.split("/", 1)[0]
        rows = self.gh.get_all(reader, repo, f"/repos/{repo}/pulls?state=all&head={quote(owner + ':' + branch)}")
        if len(rows) >= 3000:
            raise Refused("the branch's pull request history was incomplete")
        records = [p for p in rows if (p.get("head") or {}).get("ref") == branch]
        if any(p.get("state") == "open" for p in records):
            return "open pull request", ""
        ours = [p for p in records if ((p["head"].get("repo") or {}).get("full_name") or "").lower() == repo.lower()]
        if not ours:
            return "no pull request", ""
        number = max(int(p["number"]) for p in ours)
        pr = self.gh.get(reader, repo, f"/repos/{repo}/pulls/{number}")
        head = pr.get("head") or {}
        base = self.policy.data["merge"]["base"][repo]
        merged_head, merge = head.get("sha") or "", pr.get("merge_commit_sha") or ""
        base_ref = f"refs/remotes/origin/{base}"
        if (pr.get("state") != "closed" or head.get("ref") != branch or
                (pr.get("base") or {}).get("ref") != base or
                ((head.get("repo") or {}).get("full_name") or "").lower() != repo.lower() or
                not SHA.fullmatch(merged_head)):
            return "no merge proof", ""
        if remote_head and remote_head != merged_head:
            return "remote branch moved", ""
        if pr.get("merged") is False:
            return "closed pull request", merged_head
        if (pr.get("merged") is not True or not SHA.fullmatch(merge) or
                not self._sweep_ancestor(mirror, merge, base_ref)):
            return "no merge proof", ""
        return "merged", merged_head

    def _sweep_published(self, mirror: Path, sha: str, branch_tip: str | None, base_ref: str) -> bool:
        """GitHub holds this commit: it is the branch's head there or behind
        it, or it is on the base. A clean tree at such a commit can be opened
        again from GitHub, so unfinished work need not keep it (tw-files waits
        a day of disuse first)."""
        if branch_tip and (branch_tip == sha or self._sweep_ancestor(mirror, sha, branch_tip)):
            return True
        return self._sweep_ancestor(mirror, sha, base_ref)

    def _sweep_ancestor(self, mirror: Path, commit: str, tip: str) -> bool:
        # With replace refs disabled, this tests the actual published objects.
        return self._git(mirror, "--no-replace-objects", "merge-base", commit, tip, check=False) == commit

    def _sweep_open_tasks(self, repo: str, reader: str) -> set[int]:
        open_prs = self.gh.get_all(reader, repo, f"/repos/{repo}/pulls?state=open")
        if len(open_prs) >= 3000:
            raise Refused("the repository's open pull request list was incomplete")
        active = set()
        for pr in open_prs:
            branch = re.match(r"[^/]+/(\d+)-", (pr.get("head") or {}).get("ref") or "")
            if branch:
                active.add(int(branch[1]))
            body = pr.get("body") or ""
            active.update(int(n) for n in re.findall(r"(?im)\brefs?:?[ \t]+#(\d+)\b", body))
            active.update(n for where, n, _ in body_closes(repo, body) if where.lower() == repo.lower())
        return active

    def branches(self, caller: str, args: dict) -> dict:
        """Refresh mirrors, then make a read-only merge decision for each root sweep candidate."""
        repos = self.policy.data["repos"]
        listed: dict[str, dict[str, int]] = {}
        failed: dict[str, str] = {}
        results: list[dict] = []
        candidates = args.get("candidates", [])
        checked_at = time.time()
        for repo in (repos["app"], repos["fork"], repos["ops"]):
            bots = [b for b in self.policy.bots if self.policy.app_reaches(self._app(b), repo)
                    and (repo != repos["fork"] or self.policy.bots[b].get("fork_branches"))]
            if not bots:
                continue
            reader = self.policy.reader_for(repo)
            local = [c for c in candidates if c["repo"] == repo and c["bot"] in bots
                     and self.policy.own_branch(c["bot"], c["branch"]) and SHA.fullmatch(c["head"])]
            try:
                mirror = self._mirror(repo, reader)
                listed[repo] = {b: self._list_branches(b, repo, mirror) for b in bots}
                open_tasks = self._sweep_open_tasks(repo, reader) if local else set()
            except (Refused, GitHubError, OSError, subprocess.SubprocessError, TypeError, ValueError) as e:
                failed[repo] = str(e)[-300:]
                results.extend({"candidate": c, "reason": "GitHub unavailable"} for c in local)
                continue
            base_ref = f'refs/remotes/origin/{self.policy.data["merge"]["base"][repo]}'
            heads = dict(row.split("\t", 1) for row in self._git(
                mirror, "for-each-ref", "--format=%(refname:lstrip=3)%09%(objectname)",
                "refs/remotes/origin/").splitlines()) if local else {}
            published = set(heads.values())
            proofs, issues = {}, {}
            for c in local:
                branch, sha = c["branch"], c["head"]
                branch_issue = re.match(r"[^/]+/(\d+)-", branch)
                task_issue = re.match(r"(\d+)-", c["task"])
                if any(int(match[1]) in open_tasks for match in (branch_issue, task_issue) if match):
                    published_here = self._sweep_published(mirror, sha, heads.get(branch), base_ref)
                    results.append({"candidate": c, "reason": "published" if published_here else "open pull request"})
                    continue
                if branch not in proofs:
                    try:
                        proofs[branch] = self._sweep_branch_proof(repo, reader, mirror, branch, heads.get(branch))
                    except (Refused, GitHubError, OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError) as e:
                        failed.setdefault(repo, str(e)[-300:])
                        proofs[branch] = ("GitHub unavailable", "")
                reason, merged_head = proofs[branch]
                if reason == "merged" and sha != merged_head:
                    reason = ("superseded and merged" if self._sweep_ancestor(mirror, sha, merged_head)
                              or self._sweep_ancestor(mirror, sha, base_ref) else "no merge proof")
                elif reason == "closed pull request":
                    durable = sha == merged_head and (sha in published or self._sweep_ancestor(mirror, sha, base_ref))
                    reason = "closed and published" if durable else "no merge proof"
                elif reason == "no pull request" and heads.get(branch, sha) != sha:
                    reason = "remote branch moved"
                elif reason == "no pull request":
                    reason = "no merge proof"
                    if (branch_issue and task_issue and branch_issue[1] == task_issue[1] and
                            (sha in published or self._sweep_ancestor(mirror, sha, base_ref))):
                        number = int(task_issue[1])
                        try:
                            if number not in issues:
                                issue = self.gh.get(reader, repo, f"/repos/{repo}/issues/{number}")
                                issues[number] = (issue.get("number") == number and issue.get("state") == "closed"
                                                  and not issue.get("pull_request"))
                            if issues[number]:
                                reason = "closed task and published"
                        except (GitHubError, Refused, TypeError, ValueError, AttributeError) as e:
                            if not isinstance(e, GitHubError) or e.status != 404:
                                failed.setdefault(repo, str(e)[-300:])
                                reason = "GitHub unavailable"
                if reason in UNFINISHED and self._sweep_published(mirror, sha, heads.get(branch), base_ref):
                    reason = "published"
                results.append({"candidate": c, "reason": reason})
        return {"listed": listed, "failed": failed, "results": results, "checked_at": checked_at}

    def closed_issues(self, caller: str, args: dict) -> dict:
        """Which of these Thornswood issues are closed, with no open pull request on them. The hourly sweep
        asks before it clears a Bot's scratch for one (scratch.py)."""
        repo = self.policy.data["repos"]["app"]
        reader = self.policy.reader_for(repo)
        numbers = args.get("numbers")
        if not isinstance(numbers, list) or not all(type(n) is int and 0 < n < 10 ** 6 for n in numbers):
            raise Refused("name the issues by their numbers")
        active, closed = self._sweep_open_tasks(repo, reader) if numbers else set(), []
        for n in sorted(set(numbers) - active):
            try:
                issue = self.gh.get(reader, repo, f"/repos/{repo}/issues/{n}")
            except GitHubError as e:
                if e.status in (404, 410):
                    continue
                raise
            if issue.get("number") == n and issue.get("state") == "closed":
                closed.append(n)
        return {"closed": closed}

    def published_objects(self, caller: str, args: dict) -> dict:
        """Which of these git objects a branch on GitHub holds. Being in the mirror is not enough: a push puts
        a Bot's bundle there before GitHub has taken it."""
        wanted = args.get("objects")
        if not isinstance(wanted, list) or not all(isinstance(o, str) and SHA.fullmatch(o) for o in wanted):
            raise Refused("name the objects by their full ids")
        left, found, repos = set(wanted), set(), self.policy.data["repos"]
        for repo in (repos["app"], repos["fork"], repos["ops"]):
            if not left:
                break
            mirror = self._mirror(repo, self.policy.reader_for(repo))
            with subprocess.Popen(["git", "-C", str(mirror), "--no-replace-objects", "rev-list", "--objects",
                                   "--no-object-names", "--remotes=origin"], stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True, env=self._git_env()) as p:
                found |= {line for line in (row.rstrip("\n") for row in p.stdout) if line in left}
            if p.returncode:
                raise Refused(f"the history of {repo} could not be read")
            left -= found
        return {"published": sorted(found)}

    def prune_spool_in(self) -> list[str]:
        """At start, each Bot's spool/in back to its newest base per repo."""
        root = self.spool / "in"
        gone: list[str] = []
        if root.is_dir():
            for d in sorted(root.iterdir()):
                if d.is_dir() and not d.is_symlink():
                    gone += prune_base_bundles(d, half_made=True)
        return gone

    def open_pr(self, caller: str, args: dict) -> dict:
        bot, repo, task = self._bot(args), self._repo(args), self._task(args)
        head, base = str(args.get("head") or ""), str(args.get("base") or self.policy.data["merge"]["base"][repo])
        title, body = str(args.get("title") or ""), str(args.get("body") or "")
        if not title:
            raise Refused("a pull request has a title")
        self._check(self.rules.open_pr(bot, repo, head, base))
        if self.policy.is_router(bot) and self.policy.own_branch(bot, head) and repo != self.policy.data["repos"]["ops"]:
            self._not_a_threads(repo, head, args.get("broken_by"))
        sha = self._ref_sha(repo, head)
        if sha is None:
            raise Refused(f"{head} is not on GitHub; push it first")
        owner = repo.split("/")[0]
        app = "bramble" if bot == "bramble" else self._app(bot)
        # One open pull request per issue per Bot. 8 Nov 2026, 6:12 PM UTC:
        # Bramble opened #5502 and #5503 for #5495 fifteen seconds apart from
        # two branches, and at 6:39 PM #5508 and #5509, so both of the first
        # merged and the second pair was needed to take a line out again.
        issue = re.match(rf"^{re.escape(bot)}/(\d+)-", head)
        if issue:
            mine = re.compile(rf"^{re.escape(bot)}/{issue.group(1)}-")
            for other in self.gh.get(app, repo, f"/repos/{repo}/pulls?state=open&per_page=100") or []:
                ref = (other.get("head") or {}).get("ref") or ""
                if ref != head and mine.match(ref):
                    raise Refused(f"PR {other.get('number')} from {ref} is already open for #{issue.group(1)}; "
                                  "push to its branch instead of opening a second one")

        def find():
            prs = self.gh.get(app, repo, f"/repos/{repo}/pulls?state=all&head={quote(owner + ':' + head)}")
            return {"number": prs[0]["number"], "url": prs[0]["html_url"]} if prs else None

        def write():
            r = self.gh.call(app, repo, WRITE["pulls"], "POST", f"/repos/{repo}/pulls",
                             {"title": title, "body": body, "head": head, "base": base, "draft": bool(args.get("draft"))})
            if r.status != 201:
                raise GitHubError(r.status, str((r.body or {}).get("message") if isinstance(r.body, dict) else r.body))
            return {"number": r.body["number"]}

        return self._guarded_write(bot, task, "open_pr", repo, f"pr-open/{head}", sha, write=write, read_back=find)

    def _not_a_threads(self, repo: str, head: str, broken_by) -> None:
        """Bramble opens no pull request of its own for a fault a Claude
        thread's merged one brought in, or for an issue a thread holds: that
        fix is the thread's (hand_over). So it says each time which merged
        pull request broke what it fixes, 0 for none."""
        if not isinstance(broken_by, int) or isinstance(broken_by, bool) or broken_by < 0:
            raise Refused("say broken_by: the number of the merged pull request that brought in the fault this fixes, "
                          "or 0 when none did. One a Claude thread's brought in is that thread's to fix (hand_over)")
        if broken_by and self._thread_behind(repo, broken_by) is not None:
            raise Refused(f"PR {broken_by} came from a Claude thread, so that thread writes the fix and it needs no card "
                          "from Patrick. Hand it over with tw_git hand_over: the pull request, the issue that holds the "
                          "fault and what you measured, the fix you found included. Open no pull request for it")
        n = re.match(r"[^/]+/(\d+)-", head)
        claim = self.policy.data["threads"]["claim_label"]
        if n and repo == self.policy.data["repos"]["app"]:
            try:
                labels = self._issue(repo, int(n.group(1))).labels
            except GitHubError as e:
                if e.status != 404:
                    raise
                labels = []
            if claim in labels:
                raise Refused(f"#{n.group(1)} carries '{claim}': a Claude thread writes that fix. Open no pull request for it")

    def edit_pr(self, caller: str, args: dict) -> dict:
        """The title, the body, and whether it is a draft (draft false marks it
        ready for review). Done only when GitHub reads back every field asked
        for: until 15 Nov 2026 draft was not taken at all, so an edit with
        draft false and a body changed the body, answered done, and left the
        pull request a draft that merge then refused (Ops #268: Thornswood
        #5632, #5642, #5630, #5815, #5822, #5836 and #5839)."""
        bot, repo, task = self._bot(args), self._repo(args), self._task(args)
        pr = self._pr(repo, args.get("number"))
        self._check(self.rules.edit_pr(bot, pr))
        fields = {k: args[k] for k in ("title", "body") if isinstance(args.get(k), str)}
        draft = args.get("draft")
        if draft is not None and not isinstance(draft, bool):
            raise Refused("draft is true or false")
        if not fields and draft is None:
            raise Refused("an edit changes the title, the body or draft")
        app = "bramble" if bot == "bramble" else self._app(bot)
        want = dict(fields, **({} if draft is None else {"draft": draft}))
        digest = hashlib.sha256(json.dumps(want, sort_keys=True).encode()).hexdigest()[:16]

        def write():
            if fields:
                r = self.gh.call(app, repo, WRITE["pulls"], "PATCH", f"/repos/{repo}/pulls/{pr.number}", fields)
                if r.status != 200:
                    raise GitHubError(r.status, str(r.body))
            if draft is not None and bool(self.gh.get(app, repo, f"/repos/{repo}/pulls/{pr.number}").get("draft")) != draft:
                node = self._queue_state(repo, pr.number, pr.base_ref)["id"]
                self.gh.graphql(app, repo, WRITE["pulls"], TO_DRAFT if draft else READY_FOR_REVIEW, {"pr": node})
            return {"number": pr.number}

        def read_back():
            raw = self.gh.get(app, repo, f"/repos/{repo}/pulls/{pr.number}")
            same = all(raw.get(k) == v for k, v in fields.items())
            return {"number": pr.number} if same and (draft is None or bool(raw.get("draft")) == draft) else None

        return self._guarded_write(bot, task, "edit_pr", repo, f"pr/{pr.number}/{digest}", pr.head_sha, write=write, read_back=read_back)

    def comment(self, caller: str, args: dict) -> dict:
        bot, repo, task = self._bot(args), self._repo(args), self._task(args)
        number, body = int(args.get("number")), str(args.get("body") or "")
        if not body.strip():
            raise Refused("a comment says something")
        if (no := self.rules._outside_app(bot, repo)) is not None:
            raise Refused(no.reason)
        issue_raw = self.gh.get(self.policy.reader_for(repo), repo, f"/repos/{repo}/issues/{number}")
        if issue_raw.get("pull_request"):
            self._check(self.rules.comment_pr(bot, self._pr(repo, number)))
        else:
            issue = self._issue(repo, number)
            if self.rules._hands_off_issue(issue):
                raise Refused("Djinn's and Jhinswife's work is hands off")
            own = self.policy.bots[bot]["claim_label"] in issue.labels
            if not (own or self.policy.is_router(bot)):
                raise Refused(f"{self.policy.bot_name(bot)} comments only on issues it has claimed")
        app = "bramble" if bot == "bramble" else self._app(bot)
        perms = WRITE["pr_conversation"] if issue_raw.get("pull_request") else WRITE["issues"]
        digest = hashlib.sha256(body.encode()).hexdigest()[:16]
        marker = f"<!-- tw:{digest} -->"

        def find():
            for c in self.gh.get_all(app, repo, f"/repos/{repo}/issues/{number}/comments"):
                if marker in (c.get("body") or ""):
                    return {"comment": c["id"]}
            return None

        def write():
            r = self.gh.call(app, repo, perms, "POST", f"/repos/{repo}/issues/{number}/comments", {"body": f"{body}\n\n{marker}"})
            if r.status != 201:
                raise GitHubError(r.status, str(r.body))
            return {"comment": r.body["id"]}

        return self._guarded_write(bot, task, "comment", repo, f"issue/{number}/{digest}", "", write=write, read_back=find)

    def open_issue(self, caller: str, args: dict) -> dict:
        """A new issue, unclaimed, through the Bot's own App. Any Bot files what it
        finds; an answered card's DECIDED.md line needs one when the card has no issue
        (src/thornswood_decisions/chat.py _decided_text). Patrick's answer on
        dec_zf92laU0xp8mvmyfa8C7pA, 2 Nov 2026: five of his answers waited on it.

        It carries one label, a work label the repo already has (bug, enhancement),
        set as it is made: until 15 Nov 2026 open_issue took none, so every issue a
        Bot filed in Ops arrived unlabeled and was labeled by hand after (Ops #267,
        #259). Never a claim label: a finding is filed unclaimed. Never a label
        that says a person put it there, such as Suggestion (#290).

        It is refused when its title repeats an open issue, or one closed lately
        (repeats.py says how they are matched), naming each: Patrick, 15 Nov 2026,
        "If something is already done or already an issue it should not be an
        issue or an extra one". Whatever it adds goes on that issue as a comment.
        A Bot that read them and finds its own a different problem names each in
        not_repeat, with how_it_differs, which goes into the body.

        The body ends with the write's marker, so a lost answer is found by it and
        never filed twice. No assignee: Todo, unclaimed."""
        bot, repo, task = self._bot(args), self._repo(args), self._task(args)
        title, body = str(args.get("title") or ""), str(args.get("body") or "")
        name = str(args.get("label") or "").strip()
        self._check(self.rules.open_issue(bot, repo, title, body, name))
        if not name:
            raise Refused("an issue carries one work label as it is filed, e.g. bug or enhancement")
        if name in self.policy.claim_labels() or name.lower().startswith("claimed:"):
            raise Refused("a new issue is filed unclaimed: give it a work label such as bug or enhancement, not a claim")
        label = self._repo_label(repo, name)
        if label is None:
            raise Refused(f"{repo} has no label {name!r}; use one it has, such as bug or enhancement")
        not_repeat = args.get("not_repeat") or []
        if not isinstance(not_repeat, list) or not all(isinstance(n, int) and not isinstance(n, bool) for n in not_repeat):
            raise Refused("not_repeat is a list of issue numbers")
        differs = str(args.get("how_it_differs") or "").strip()
        if not_repeat and not differs:
            raise Refused("not_repeat needs how_it_differs: one line saying how this differs from each issue it names")
        if not_repeat:
            body = f"{body}\n\nNot a repeat of {', '.join(f'#{n}' for n in not_repeat)}: {differs}"
        app = "bramble" if bot == "bramble" else self._app(bot)
        digest = hashlib.sha256(json.dumps([repo, title, body]).encode()).hexdigest()[:16]
        marker = f"<!-- tw:{digest} -->"

        def find():
            path = (f"/repos/{repo}/issues?state=all&creator={quote(APP_LOGIN[app])}"
                    "&sort=created&direction=desc&per_page=100")
            for i in self.gh.get(app, repo, path):
                if not i.get("pull_request") and marker in (i.get("body") or ""):
                    return {"number": i["number"], "url": i.get("html_url")}
            return None

        # The issue this same ask filed (its marker) is not a repeat of it: a
        # lost answer is read back by its marker below.
        reader = self.policy.reader_for(repo)
        others = [i for i in self.gh.get_all(reader, repo, f"/repos/{repo}/issues?state=open&per_page=100")
                  if not i.get("pull_request")]
        others += [i for i in self.gh.get(reader, repo, f"/repos/{repo}/issues?state=closed&sort=updated"
                                                       "&direction=desc&per_page=100") or []
                   if not i.get("pull_request") and i.get("state_reason") != "not_planned"]
        others = [i for i in others if marker not in (i.get("body") or "")]
        repeats = [r for r in likely_repeats(title, others) if r["number"] not in not_repeat]
        if repeats:
            named = "; ".join(f"#{r['number']} {r['title']!r} ({'open' if r.get('state', 'open') == 'open' else 'closed'})"
                              for r in repeats)
            raise Refused(f"this may repeat {named}. Read it: if it is the same problem, or already done, comment there "
                          "instead of filing. If yours is a different problem, open it again with not_repeat naming each "
                          "of those numbers and how_it_differs saying how")

        def write():
            r = self.gh.call(app, repo, WRITE["issues"], "POST", f"/repos/{repo}/issues",
                             {"title": title, "body": f"{body}\n\n{marker}", "labels": [label["name"]]})
            if r.status != 201:
                raise GitHubError(r.status, str((r.body or {}).get("message") if isinstance(r.body, dict) else r.body))
            return {"number": r.body["number"]}

        def read_back():
            got = find()
            if got is None:
                return None
            labels = [l.get("name") for l in self.gh.get(app, repo, f"/repos/{repo}/issues/{got['number']}").get("labels") or []]
            return dict(got, label=label["name"]) if label["name"] in labels else None

        return self._guarded_write(bot, task, "open_issue", repo, f"issue-new/{digest}", "", write=write, read_back=read_back)

    def label(self, caller: str, args: dict) -> dict:
        bot, repo, task = self._bot(args), self._repo(args), self._task(args)
        number, label, action = int(args.get("number")), str(args.get("label") or ""), args.get("action")
        issue = self._issue(repo, number)
        if action == "add":
            v = self.rules.add_label(bot, issue, label, decision_id=args.get("decision_id"))
        elif action == "remove":
            v = self.rules.remove_label(bot, issue, label, decision_id=args.get("decision_id"),
                                        cutover_commit=str(args.get("cutover_commit") or ""))
        else:
            raise Refused("a label is added or removed")
        self._check(v)
        # A label is a state on the issue, read just now: one already as asked
        # needs no write, and one that is not is a write to make now, whatever
        # an older receipt for the same label says (Thornswood-Ops #280).
        claim = action == "add" and label in self.policy.claim_labels() and not issue.pull_request
        if (label in issue.labels) == (action == "add"):
            if claim:
                self.next_issues.claimed(repo, number)
            return {"done": True, "already": True, "receipt": {"label": label, "on": action == "add"}}
        if claim:
            # A Bot that is off takes no new issue: its running turn finishes
            # what it has (tw-policy bots_off, 22 Dec 2026).
            owner = self.ask("bots_switched", {})["bots"][self.policy.claim_labels()[label]]
            if owner["off"]:
                raise Refused(f"{owner['says']}, so it takes no new issue until then")
            waits = self._waits_on(repo, number)
            if waits:
                raise Refused(f"#{number} waits on {waits}, which is still open (the issue's newest comment about its wait "
                              "says so), "
                              f"so it is not eligible and takes no claim until that closes: pick the next issue")
        result = self._set_label(bot, task, issue, label, action)
        if claim and result.get("done"):
            self.next_issues.claimed(repo, number)
        return result

    def _set_label(self, bot: str, task: str, issue: Issue, label: str, action: str) -> dict:
        """The one write that puts a label on or takes it off, read back."""
        repo, number = issue.repo, issue.number
        app = "bramble" if bot == "bramble" else self._app(bot)
        perms = WRITE["pr_conversation"] if issue.pull_request else WRITE["issues"]

        def write():
            if action == "add":
                r = self.gh.call(app, repo, perms, "POST", f"/repos/{repo}/issues/{number}/labels", {"labels": [label]})
            else:
                r = self.gh.call(app, repo, perms, "DELETE", f"/repos/{repo}/issues/{number}/labels/{quote(label)}")
            if r.status not in (200, 204):
                raise GitHubError(r.status, str(r.body))
            return {"status": r.status}

        def read_back():
            has = label in self._issue(repo, number).labels
            return {"label": label, "on": has} if has == (action == "add") else None

        return self._guarded_write(bot, task, f"label-{action}", repo, f"issue/{number}/{label}", "", write=write,
                                   read_back=read_back, undone=True)

    def _thread_behind(self, repo: str, number: int) -> dict | None:
        """The merged pull request, as GitHub gives it, when one of Patrick's
        own Claude threads made it, else None. One that is still open has an
        owner who hears about it on the pull request itself."""
        raw = self.gh.get("bramble", repo, f"/repos/{repo}/pulls/{int(number)}")
        head = raw.get("head") or {}
        ours = ((head.get("repo") or {}).get("full_name") or "") == repo
        pr = PullRequest(repo=repo, number=int(number), head_sha=head.get("sha") or "", head_ref=head.get("ref") or "",
                         base_ref=(raw.get("base") or {}).get("ref") or "",
                         author_bot=self.policy.branch_owner(head.get("ref") or "") if ours else None,
                         author_login=(raw.get("user") or {}).get("login") or "")
        return raw if raw.get("merged") and self.rules.threads_pr(pr) else None

    def _threads_inbox(self) -> tuple[str, int]:
        """The standing draft pull request whose comments wake the Desk, which
        passes them to the thread they are for (policy threads.inbox)."""
        box = self.policy.data["threads"]["inbox"]
        repo = self.policy.data["repos"][box["repo"]]
        found = [int(i["number"]) for i in self.gh.get_all(
                     "bramble", repo, f"/repos/{repo}/issues?labels={quote(box['label'])}&state=open&per_page=100")
                 if i.get("pull_request")]
        if not found:
            raise Refused(f"no open pull request in {repo} is labelled '{box['label']}', so there is nowhere to tell "
                          "a Claude thread about a fault; nothing was handed over")
        return repo, min(found)

    def hand_over(self, caller: str, args: dict) -> dict:
        """A fault main has from a Claude thread's merged pull request goes to
        that thread, which writes the fix. number: the merged pull request;
        issue: the open issue on the board that holds the fault; body: what
        was measured.

        On 23 Dec 2026 Bramble fixed two such faults itself, Thornswood #10060
        (from #10016) and #10081 (from #9657). A Bot's fix of a held file
        needs Patrick's Main card, so the Dev release waited overnight for two
        taps he had said he would not be asked for. Nothing here let Bramble
        tell a thread anything: it may not comment on a thread's pull request,
        and GitHub wakes no thread about one that merged.

        The issue gets the measurement and goes from Bramble's claim to a
        thread's, so nobody else picks it up. The word goes on the inbox pull
        request. Asked again with the same body, it writes only what is
        missing; a new body is told as well."""
        bot, repo, task = self._bot(args), self._repo(args), self._task(args)
        if not self.policy.is_router(bot):
            raise Refused("only Bramble hands a fault to a Claude thread; say in your hand-back which pull request "
                          "brought it and what you measured")
        number, n, body = int(args.get("number") or 0), int(args.get("issue") or 0), str(args.get("body") or "").strip()
        if number < 1 or n < 1 or not body:
            raise Refused("a hand-over names number (the merged pull request that brought the fault), issue (the open "
                          "issue that holds it) and body (what was measured)")
        raw = self._thread_behind(repo, number)
        if raw is None:
            raise Refused(f"PR {number} is not a merged pull request of one of Patrick's Claude threads (a claude/ "
                          "branch opened with his sign-in), so there is no thread to hand its fault to")
        box_repo, box = self._threads_inbox()
        issue = self._issue(box_repo, n)
        if issue.pull_request or not issue.open:
            raise Refused(f"#{n} is not an open issue in {box_repo}; name the one that holds the fault")
        if self.rules._hands_off_issue(issue):
            raise Refused("Djinn's and Jhinswife's work is hands off")
        claim, mine = self.policy.data["threads"]["claim_label"], self.policy.bots[bot]["claim_label"]
        others = [l for l in issue.labels if l.startswith(self.policy.data["claims"]["prefix"]) and l not in (claim, mine)]
        if others:
            raise Refused(f"#{n} carries '{others[0]}': whoever claimed it is on it. Nothing was handed over")
        ref = f"#{number}" if repo == box_repo else f"{repo}#{number}"
        key = hashlib.sha256(body.encode("utf-8")).hexdigest()[:12]
        marker = f"<!-- tw:hand-over:{number}:{n}:{key} -->"
        told = self._keep_comment(box_repo, n, "", marker,
                                  f"{ref} brought this in, so the fix is written where {ref} was.\n\n{body}\n\n{marker}",
                                  task, f"issue/{n}/hand-over/{number}/{key}", WRITE["issues"])
        link = THREAD_LINK.search(raw.get("body") or "")
        who = f"its thread is {link.group(0)}" if link else f"its branch was `{raw['head']['ref']}`"
        woke = self._keep_comment(box_repo, box, "", marker,
                                  f"For the thread behind {ref} ({raw.get('title') or 'untitled'}): {who}.\n\n"
                                  f"Main has a fault that pull request brought in. #{n} says what was measured. Its thread "
                                  "writes the fix in a pull request of its own, which needs no card.\n\n"
                                  f"{marker}", task, f"pr/{box}/hand-over/{number}/{n}/{key}")
        # Last, so a claim never moves to a thread nobody told.
        if claim not in issue.labels:
            self._set_label(bot, task, issue, claim, "add")
        if mine in issue.labels:
            self._set_label(bot, task, issue, mine, "remove")
        return {"done": True, "issue": n, "told_on": box, "already": not (told or woke),
                "next": f"Write no fix for #{n} yourself: it is that thread's. What waits on it names #{n}."}

    def open_claim_question(self, caller: str, args: dict) -> dict:
        """Verify current claim ownership before forwarding a question to the core."""
        bot = self._bot(args)
        if self.policy.is_router(bot) or args.get("kind") != "question":
            raise Refused("only a specialist question can use a verified claim")
        ref = re.fullmatch(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([1-9][0-9]{0,9})",
                           args.get("task") if isinstance(args.get("task"), str) else "")
        if not ref:
            raise Refused("a self-claimed task uses the exact owner/repo#number")
        repo = self._repo({"repo": ref[1]})
        issue = self._issue(repo, int(ref[2]))
        label = self.policy.bots[bot]["claim_label"]
        if not issue.open or issue.pull_request or label not in issue.labels:
            raise Refused(f"{args['task']} is not currently an open issue claimed by {bot}")
        self._check(self.rules.add_label(bot, issue, label))
        if self.ask_decide is None:
            raise Refused("the decision core is unavailable")
        return self.ask_decide("open_claim_question", dict(args, task=f"{repo}#{issue.number}"))

    def _waits_on(self, repo: str, number: int) -> str | None:
        """The open issue this issue waits on, by the newest comment that says
        what it waits on, or None. An issue whose wait names an open issue is
        not eligible until that issue closes, or until a later comment says
        "No longer waits" or "Waits on nothing" (bramble-duties, section 6,
        item 5).
        Until 11 Nov 2026 only the skill said so, and the board's eligible
        read cannot see a comment: Thornswood #4482's claim came off at
        "Waits on Thornswood-Ops #275", went on again at 2:37 PM Mountain
        while #275 was open (the newest comment then ended "it waits on
        Thornswood-Ops #275"), and came off again. So a claim is refused
        here, where it is made."""
        comments = self.gh.get_all(self.policy.reader_for(repo), repo, f"/repos/{repo}/issues/{int(number)}/comments")
        # The newest comment that says anything about the wait is the wait.
        # Until 15 Nov 2026 it was the newest comment of all, so any later
        # comment cleared it: on 12 Nov a known issue note went onto many
        # issues, and #4511 and #4507 showed as pickable with their waits
        # still open (Ops #327).
        said = ""
        for c in reversed(comments):
            body = c.get("body") or ""
            if WAIT_LIFTED.search(body) or WAITS_ON.search(body):
                said = WAIT_LIFTED.sub("", body)
                break
        for m in WAITS_ON.finditer(said):
            name, n = m.group(1), int(m.group(2))
            # A word that names no repo ("waits on PR #5797") is this repo's;
            # an owner/repo that tw-git does not read is refused.
            where = repo if not name else next(
                (r for r in self.policy.data["repos"].values() if name.lower() in (r.lower(), r.split("/")[1].lower())),
                None if "/" in name else repo)
            if where is None:
                raise Refused(f"#{number}'s newest comment about its wait says it waits on {name} #{n}, which is not "
                              "a repo tw-git reads; say on the issue what it waits on, as owner/repo#N")
            raw = self.gh.get(self.policy.reader_for(where), where, f"/repos/{where}/issues/{n}")
            if raw.get("state") == "open":
                return f"{where}#{n}"
        return None

    def _repo_label(self, repo: str, name: str) -> dict | None:
        try:
            raw = self.gh.get("bramble", repo, f"/repos/{repo}/labels/{quote(name)}")
        except GitHubError as e:
            if e.status == 404:
                return None
            raise
        return {"name": raw["name"], "color": str(raw.get("color") or "").lower(),
                "description": raw.get("description") or ""}

    def claim_labels(self, caller: str, args: dict) -> dict:
        """The six Bot claim labels in one repo, exactly as the policy names
        them (Phase 3, 04 section 6.1): made when missing, set back to the
        policy's colour and description when they differ, then read back from
        GitHub. Bramble only, through Bramble's App. Nothing the model sends
        names a label, a colour or a description, and no other label is made,
        changed or deleted."""
        bot, repo, task = self._bot(args), self._repo(args), self._task(args)
        if not self.policy.is_router(bot):
            raise Refused("only Bramble makes the claim labels")
        claims = self.policy.data["claims"]
        held = []
        for owner in self.policy.bots:
            name = self.policy.bots[owner]["claim_label"]
            want = {"name": name, "color": str(claims["label_color"]).lower(),
                    "description": claims["label_description"].format(name=self.policy.bot_name(owner))}
            have = self._repo_label(repo, name)
            if have != want:
                def write(have=have, want=want, name=name):
                    if have is None:
                        r = self.gh.call("bramble", repo, WRITE["issues"], "POST", f"/repos/{repo}/labels", want)
                        ok = r.status == 201
                    else:
                        r = self.gh.call("bramble", repo, WRITE["issues"], "PATCH", f"/repos/{repo}/labels/{quote(name)}",
                                         {"new_name": name, "color": want["color"], "description": want["description"]})
                        ok = r.status == 200
                    if not ok:
                        raise GitHubError(r.status, str(r.body))
                    return {"status": r.status}

                def read_back(want=want, name=name):
                    got = self._repo_label(repo, name)
                    return got if got == want else None

                # The target names the state it changes from, so a label that
                # drifts again later is a new operation, not "already done".
                was = hashlib.sha256(json.dumps(have, sort_keys=True).encode()).hexdigest()[:12]
                self._guarded_write(bot, task, "claim-label", repo, f"label/{name}/from/{was}", "",
                                    write=write, read_back=read_back)
            held.append(self._repo_label(repo, name))
        return {"repo": repo, "labels": held}

    def merge(self, caller: str, args: dict) -> dict:
        bot, repo, task = self._bot(args), self._repo(args), self._task(args)
        if not self.policy.is_router(bot):
            raise Refused(f"only Bramble merges; {self.policy.bot_name(bot)} never does, its own work included")
        number, sha = int(args.get("number")), str(args.get("sha") or "")
        method = str(args.get("method") or self.policy.data["merge"]["method"][repo])
        pr = self._pr(repo, number)
        queue = None  # the base branch's merge queue, read once the merge is allowed
        auto = self.policy.auto_merge(repo)

        def read_back():
            raw = self.gh.get("bramble", repo, f"/repos/{repo}/pulls/{number}")
            if raw.get("merged") and raw.get("head", {}).get("sha") == sha:
                return {"merged": True, "merge_commit_sha": raw.get("merge_commit_sha")}
            if auto or queue is not None:
                now = self._queue_state(repo, number, pr.base_ref)
                if now["head"] == sha and now["queued"]:
                    return {"queued": True}
                if now["head"] == sha and now["auto"]:
                    return {"auto_merge": True}
            return None

        if pr.merged:
            # Merged already: either our own lost answer (reconcile it) or someone else's merge.
            with self._write_turn:
                op = self._begin(bot, task, "merge", repo, f"pr/{number}", sha) if pr.head_sha == sha else None
                if op and op["state"] == "reconcile":
                    found = read_back()
                    self.ask("op_reconcile", {"key": op["key"], "found": found is not None, "receipt": found})
                    return {"done": True, "reconciled": True, "receipt": found}
                if op:
                    self._finish(op["key"], "failed", reason="already merged when read")
            raise Refused(f"PR {number} is already merged")
        checks = self._checks(repo, pr.head_sha)
        # A workflow, the gate or a verb script merges only on Patrick's yes
        # for this head (Ops #276); what the verbs run is read from the base.
        verb_paths = self._verb_paths(repo, pr.base_ref) if self.policy.patrick_named(repo) else []
        # Such a pull request (Patrick's own aside) never goes on auto-merge,
        # which GitHub keeps on through a new push: it joins the queue at the
        # head he authorized once its checks passed there (rules._held_merge,
        # TWHermesAgents #267).
        if auto and self.policy.patrick_files(repo, pr.files, verb_paths) and not self.rules.patricks_own_pr(pr):
            auto = False
        branch_checks = self._branch_checks(repo, pr.base_ref) if auto else None
        if args.get("decision_id") is None and self.rules.standing_lane(pr) and self.policy.patrick_files(
                repo, pr.files, verb_paths):
            pr.pushed_by = self._pushed_by(repo, pr.head_ref, pr.head_sha)
        # Work by someone off Patrick's list merges only once he answered
        # "let them merge" for that person (#132); read only when it is needed.
        allowed = self._allowed_people(pr) if self.rules.outside_credits(pr) else None
        decision_id = args.get("decision_id")
        # What the body closes on merge, read only when it names something.
        closes_prs = self._open_prs_named(pr) if pr.body_closes else None
        self._check(self.rules.merge(bot, pr, sha, method, checks, branch_checks=branch_checks,
                                     allowed_people=allowed, verb_paths=verb_paths, decision_id=decision_id,
                                     closes_prs=closes_prs))
        # Patrick's own pull request needs no yes (rules.patricks_own_pr), so it spends none.
        uses = bool(self.policy.patrick_files(repo, pr.files, verb_paths)) and not self.rules.patricks_own_pr(pr)
        if uses and decision_id is None:
            # Only his yes to all of them let it by (policy merge.standing_yes): there is no record to
            # spend, and what he said about this very head comes first.
            uses = False
            no = self._declined(f"merge:{repo}@{sha}#{number}")
            if no:
                raise Refused(f"Patrick answered \"{no['label']}\" on the Main card for this head, {sha[:12]}, so his "
                              "yes to all of them does not cover it")

        if uses:
            self._yes_stands(repo, number, str(decision_id))

        # Where GitHub's auto-merge merges (policy merge.auto_merge), this turns
        # it on at this exact head, and GitHub merges once the checks the
        # branch's rules require pass. With a merge queue on the base branch
        # (the redesign's part 5) GitHub refuses a direct merge, so a merge
        # that is not auto-merge joins the queue at this exact head. Read each
        # time, so the queue can come and go in either order with this code.
        state = self._queue_state(repo, number, pr.base_ref)
        queue = state["queue"]
        # GitHub took it off since our receipt (out of the merge queue on a
        # red queue run turns auto-merge off at the same head), so "already
        # done" would describe the past: Thornswood #5856, 12 Nov 2026, read
        # auto_merge null at 5b8162c and the merge op there answered done
        # (Ops #272).
        undone = state["head"] == sha and not (state["merged"] or state["queued"] or state["auto"])
        # In the queue at this head already, whoever put it there: nothing is
        # left to write, so the answer is that it is queued. Until 22 Dec 2026
        # it was refused as "already done", tw_git held read the refusal as
        # "not queued", and seven heads queued on Patrick's yes came out
        # again (TWHermesAgents #319).
        in_queue = bool(state["head"] == sha and state["queued"])

        # GitHub refuses to merge a change to a workflow file for an App whose
        # token lacks workflows permission, auto-merge and queue included:
        # #5916 (nightly.yml) and #5923 (test-tasks.yml) were refused with
        # Patrick's authorize in hand, 12 Nov 2026 (Ops #313). Bramble's App
        # holds it; the token asks for it only for such a pull request.
        perms = WRITE["merge_workflows"] if any(f.startswith(WORKFLOW_DIR) for f in pr.files) else WRITE["merge"]

        def write():
            # In the queue at this head already (or on auto-merge at it, where
            # that is the way in): the merge stands as asked, and asking GitHub
            # again is only refused. Since a held head is queued rather than
            # put on auto-merge (TWHermesAgents #267), each sweep's merge on an
            # authorized head already in the queue was answered 422 "Pull
            # request is already in the queue" (29 Nov 2026, 19:10 UTC, 16 in
            # one sweep).
            if state["head"] == sha and state["queued"]:
                return {"queued": True}
            if auto and state["head"] == sha and state["auto"]:
                return {"auto_merge": True}
            if auto:
                variables = {"pr": state["id"], "head": sha, "method": None if queue else method.upper()}
                data = self.gh.graphql("bramble", repo, perms, AUTO_MERGE, variables)
                pr_now = ((data.get("enablePullRequestAutoMerge") or {}).get("pullRequest") or {})
                return {"auto_merge": bool(pr_now.get("autoMergeRequest"))}
            if queue is not None:
                data = self.gh.graphql("bramble", repo, perms, ENQUEUE,
                                       {"pr": state["id"], "head": sha})
                return {"queued": bool((data.get("enqueuePullRequest") or {}).get("mergeQueueEntry"))}
            r = self.gh.call("bramble", repo, perms, "PUT", f"/repos/{repo}/pulls/{number}/merge",
                             {"sha": sha, "merge_method": method})
            if r.status != 200:
                raise GitHubError(r.status, str((r.body or {}).get("message") if isinstance(r.body, dict) else r.body))
            return {"merged": True}

        out = self._guarded_write(bot, task, "merge", repo, f"pr/{number}", sha, write=write, read_back=read_back,
                                  undone=undone, stands={"queued": True} if in_queue else None)
        # Patrick's yes is for this pull request merging at this exact head,
        # so it is spent when that merge is done here. Auto-merge on, or a
        # place in the queue, is not the merge: GitHub turns auto-merge off
        # when the queue drops the pull request unmerged, and the same head
        # then goes on again on the same yes until it ends. A merged pull
        # request (pr.merged) and a new head (the record's commit) are refused
        # by themselves. Until 15 Nov 2026 the yes was spent at auto-merge
        # on: Thornswood #5996 went into the queue on his authorize for
        # 9cde8b1 on 13 Nov, the queue dropped it on #5752's pwsh crash in a
        # harness it does not reach, and it waited for a second card for the
        # same head.
        merged_here = bool(out.get("merged") or (out.get("receipt") or {}).get("merged"))
        if uses and merged_here and not out.get("reconciled"):
            self.ask("decision_use", {"id": decision_id})
        receipt = out.get("receipt") or {}
        if receipt.get("queued"):
            out["queued"] = True
        if receipt.get("auto_merge"):
            out["auto_merge"] = True
        return out

    def held(self, caller: str, args: dict) -> dict:
        """Bramble's list of the open pull requests in one repo that merge only
        on Patrick's authorize on a Main card (merge.patrick_paths), each with
        the release link its card names and the card that stands for it: none
        (a card is owed), "asked" (pending) or "authorized" (his yes, unused).

        Until 16 Nov 2026 only tw_git merge said a pull request was held, by
        refusing it. Bramble calls merge on the Bots' and the robots' pull
        requests, so those got their cards; a Claude session's pull request
        is its thread's, Bramble never calls merge on it, and nothing else
        told it which of them change a workflow, the gate or a verb script.
        Thornswood #6235, #6243 and #6259 sat for hours with no card, and
        Patrick waited on one he could not see. This reads the same files and
        the same base verb lists merge does, for every open pull request."""
        bot, repo = self._bot(args), self._repo(args)
        if not self.policy.is_router(bot):
            raise Refused("only Bramble opens Main cards, so only Bramble reads which pull requests wait on one")
        if self.ask_decide is None:
            raise Refused("tw-git has no route to the decision core, so which Main cards stand cannot be read")
        return self._one_sweep(repo, lambda: {**self._held_sweep(repo), **self._queue_clashes(repo)})

    def _one_sweep(self, repo: str, sweep: Callable[[], dict]) -> dict:
        """One held sweep of a repo at a time. A sweep reads what the one
        before it kept (_read_held_files), so it starts once that one ended.
        Every finished check suite can ask for one, and each ask is answered
        on a thread of its own: on 22 Dec 2026 a sweep began while the one
        that had just queued seven heads on Patrick's yes to all of them
        still ran, read none of its marks, and took all seven out of the
        queue two minutes after they went in (TWHermesAgents #319).

        Asks that come while a sweep runs share the next one. It starts
        after each of them asked, so none is answered from an older read."""
        with self._sweeps_lock:
            coming = self._sweep_next.get(repo)
            mine = coming is None
            if mine:
                coming = self._sweep_next[repo] = Future()
            running = self._sweep_running.setdefault(repo, threading.Lock())
        if not mine:
            return coming.result()
        with running:
            with self._sweeps_lock:
                del self._sweep_next[repo]
            try:
                coming.set_result(sweep())
            except BaseException as e:
                coming.set_exception(e)
        return coming.result()

    def _held_sweep(self, repo: str) -> dict:
        base = self.policy.data["merge"]["base"].get(repo)
        verb_paths = self._verb_paths(repo, base) if self.policy.patrick_named(repo) else []
        out, unread, drafts = [], [], []
        fetched: list[Path] = []
        # WHY HELD READS SO LITTLE (Ops #1011, 7 Dec 2026). It read every open
        # pull request's files and asked GitHub one at a time whether each
        # held one or draft was queued or on auto-merge: for Thornswood's
        # 152 open pull requests 152 files reads and 66 GraphQL calls, 125 to
        # 144 s, past the 120 s every caller of this socket waits. Each call
        # ended unanswered, Bramble never saw what was owed, and Thornswood
        # #8394 waited an hour for a card nobody opened. A pull request's
        # files are what its head changes since its merge base with the base
        # branch, and a squash merge never puts a head's own commits on its
        # base, so they stay the same for one head while the base moves on
        # (should a merge commit move the merge base, the list only gets
        # shorter, so the kept one holds at least as much). They are read
        # once for each head and kept beside the mirrors, across restarts;
        # whether each is queued or on auto-merge is one GraphQL call a
        # hundred.
        states = self._open_queue_states(repo, base)
        kept = self._read_held_files(repo)
        seen: dict[str, dict] = {}

        moved: list[tuple[str, str]] = []

        def base_now() -> tuple[str, str]:
            # The base branch's commit and when it last moved, read once a
            # sweep, and only for a head the merge queue dropped: its newest
            # activity (a push or a merge queue merge), never its head
            # commit's date. A queue merge keeps the date the queue made the
            # group's commit, hours before it lands: on 21 Dec 2026 main's
            # head 90c0383 landed at 07:09 UTC with a committer date of 22:07
            # the day before, so Thornswood #9132, dropped at 23:11, read as
            # "main has not moved" all night while 66 pull requests merged.
            if not moved:
                raw = self.gh.get("bramble", repo,
                                  f"/repos/{repo}/activity?ref={urllib.parse.quote('refs/heads/' + base, safe='')}&per_page=1")
                newest = raw[0] if isinstance(raw, list) and raw else {}
                moved.append((str(newest.get("after") or ""), str(newest.get("timestamp") or "")))
            return moved[0]

        def mirror() -> Path:
            # Fetched once a sweep, and only when a head owes a card.
            if not fetched:
                fetched.append(self._mirror(repo, "bramble"))
            return fetched[0]

        done = False
        try:
            for raw in self.gh.get_all("bramble", repo, f"/repos/{repo}/pulls?state=open&base={quote(base)}&per_page=100"):
                number = int(raw["number"])
                # A draft owes no card, but it can still be in the merge queue or
                # on auto-merge: making a pull request a draft does neither undo.
                # Thornswood #7101 went into the queue at bf3f08c, which had no
                # yes of Patrick's, on 29 Nov 2026 at 18:55 UTC; its thread made
                # it a draft at 18:58 and it stayed in the queue, unseen by this
                # sweep, while its group's checks ran (TWHermesAgents #267).
                draft = bool(raw.get("draft"))
                head_repo = ((raw.get("head") or {}).get("repo") or {}).get("full_name")
                head_ref, head = raw["head"]["ref"], raw["head"]["sha"]
                state = states.get(number)
                if state is None or state["head"] != head:
                    # Pushed between the two reads: asked for itself.
                    state = self._queue_state(repo, number, base)
                if draft and not (state["auto"] or state["queued"]):
                    continue
                had = kept.get(str(number))
                if had and had["head"] == head:
                    files = had["files"]
                else:
                    files = []
                    for f in self.gh.get_all("bramble", repo, f"/repos/{repo}/pulls/{number}/files"):
                        files.append(f["filename"])
                        if f.get("previous_filename"):
                            files.append(f["previous_filename"])
                    listed = len(set(files))
                    if raw.get("changed_files", listed) > listed:
                        # Nothing merges unseen, so nothing is called free of a card unseen.
                        unread.append({"number": number, "head": head,
                                       "why": f"it changes {raw['changed_files']} files and GitHub listed {listed}"})
                        continue
                # In seen only once its card was read: a sweep cut short before
                # that leaves what the last one kept for it, its mark included.
                mine = {"head": head, "files": files}
                pr = PullRequest(repo=repo, number=number, head_sha=head, head_ref=head_ref, base_ref=base,
                                 author_bot=self.policy.branch_owner(head_ref) if head_repo == repo else None,
                                 author_login=(raw.get("user") or {}).get("login") or "", files=files)
                held = self.policy.patrick_files(repo, files, verb_paths)
                hands_off = self.rules._hands_off_pr(pr) and not self.rules.card_lane_pr(pr)
                if not held or self.rules.patricks_own_pr(pr) or hands_off or self.rules.outside_pr(pr):
                    seen[str(number)] = mine
                    continue
                if draft:
                    seen[str(number)] = mine
                    # Not ready, so not at a head Patrick said yes to merging now.
                    off = self._held_unseen_off(repo, number, base, head_ref, head, state=state)
                    if off:
                        drafts.append({"number": number, "head": head, "taken_off": off})
                    continue
                if pr.author_bot:
                    whose = f"bot:{pr.author_bot}"
                elif self.policy.robot_author(pr.author_login):
                    whose = "robot"
                elif self.rules.claude_session_pr(pr):
                    whose = "codex session" if head_ref.startswith("codex/") else "claude session"
                else:
                    whose = "person"
                link = f"merge:{repo}@{head}#{number}"
                try:
                    card = self.ask_decide("main_standing", {"ref": link})
                except Refused as e:
                    raise Refused(f"the decision core did not say which Main card stands for {link}: {e}") from None
                if not card:
                    # His yes at an earlier head stands for this one when this head
                    # makes the same change to each held file (_carried_yes).
                    card = self._carried_yes(repo, number, head, base, verb_paths, mirror)
                entry = {"number": number, "head": head, "branch": head_ref, "whose": whose,
                         "held_files": held[:10], "held_count": len(held), "release_link": link, "card": card}
                yes = bool(card and card.get("state") in ("authorized", "used"))
                off = ""
                queued_so = bool(had and had["head"] == head and had.get("standing") and state["queued"])
                state["conflict"] = bool(had and had["head"] == head and had.get("conflict"))
                for kept_mark in ("again", "drop", "yes"):
                    state[kept_mark] = had.get(kept_mark) if had and had["head"] == head else None
                if not (had and had["head"] == head):
                    state["yes"] = {"at": "", "now": False}
                seen[str(number)] = mine
                if queued_so:
                    mine["standing"] = True
                pr.labels = [l["name"] for l in raw.get("labels") or []]
                if not yes and (queued_so or (self.rules.standing_lane(pr) and self._sessions_own(pr, had, mine))):
                    off = self._on_standing_yes(entry, pr, state, base_now, queued_so)
                    card = entry["card"]
                    if card and card["state"] == "standing":
                        mine["standing"] = True
                        if not queued_so:
                            # Kept now, not at the sweep's end: a restart in
                            # between would leave it in the queue unmarked.
                            self._write_held_files(repo, {**kept, **seen})
                elif not card:
                    self._held_card(entry, pr, str(raw.get("title") or ""), held)
                    card = entry["card"]
                if not entry.get("queue"):
                    off = off or self._held_unseen_off(repo, number, base, head_ref, head, state=state, authorized=yes)
                if off:
                    entry["taken_off"] = off
                if yes:
                    entry["queue"] = self._held_queue(pr, card["decision_id"], state, base_now)
                if (entry.get("queue") or {}).get("conflict"):
                    mine["conflict"] = True
                for kept_mark in ("again", "drop", "yes"):
                    if state[kept_mark]:
                        mine[kept_mark] = state[kept_mark]
                entry["shown"], note = self._card_note(repo, number, head,
                                                       ("carried" if card.get("carried_from") else card["state"])
                                                       if card and not entry.get("covered") else
                                                       ("declined" if entry.get("declined") else
                                                        "covered" if entry.get("covered") else "owed"),
                                                       carried_from=((card or {}).get("carried_from") or {}).get("head"),
                                                       queue=(entry.get("queue") or {}).get("said", "")
                                                       or entry.get("waits", ""),
                                                       noted=had.get("note") if had and had["head"] == head else None,
                                                       label=(entry.get("declined") or {}).get("label", ""))
                if note:
                    mine["note"] = note
                    says_yes = entry["shown"] in self.YES_NOTES
                    if says_yes and not (mine.get("yes") or {}).get("now") and note != (had or {}).get("note"):
                        mine["yes"] = {"at": self.rules.clock().isoformat(), "now": True}
                    elif mine.get("yes"):
                        mine["yes"] = {**mine["yes"], "now": says_yes}
                out.append(entry)
            done = True
        finally:
            # A full sweep keeps only the open pull requests' heads, so a
            # closed one's go; one cut short keeps what it read as well.
            now = seen if done else {**kept, **seen}
            if now != kept:
                self._write_held_files(repo, now)
        return {"repo": repo, "base": base, "held": out,
                # A thread's head gets its card from held itself once green; one
                # Patrick turned down is never asked again at that head.
                "owed": [h["number"] for h in out if not h["card"] and not h.get("declined") and not h.get("covered")],
                **({"declined": [h["number"] for h in out if h.get("declined")]}
                   if any(h.get("declined") for h in out) else {}),
                **({"unread": unread} if unread else {}),
                **({"drafts_taken_off": drafts} if drafts else {})}

    # What the note of a pull request that cannot merge in its turn says.
    CLASH_NOTE = {
        "ahead": "This pull request is in the merge queue and clashes with {who}, ahead of it, in:\n\n{files}\n\n"
                 "It merges with `{base}` alone, so GitHub shows no conflict here, but the queue gives it no build "
                 "and drops it in the end. There is nothing to push until {who} merged. Then take this out of the "
                 "queue, merge `{base}` in, settle those files, push once and put it back.",
        "base": "This pull request is in the merge queue and clashes with `{base}` as it is now, in:\n\n{files}\n\n"
                "The queue gives it no build and drops it in the end. Take it out of the queue, merge `{base}` in, "
                "settle those files, push once and put it back.",
        "clear": "At this head it no longer clashes with anything ahead of it in the merge queue. There is nothing to do."}

    def _queue_clashes(self, repo: str) -> dict:
        """The entries of the merge queue that cannot merge in their turn, each
        told on its own pull request (#337). GitHub gives such an entry no
        build and says nothing: it merges with the base alone, so its page
        shows no conflict, and its owner found out hours later, when GitHub
        dropped it.

        {"queue_clashes": [{number, head, bot, with, files, told}]}: with is
        the pull requests ahead of it that it clashes with, [] for the base
        branch itself, and told is "now" when this sweep wrote its note.
        Where the queue could not be read, {"queue_unread": why}; what held
        found stands either way."""
        base = self.policy.data["merge"]["base"].get(repo)
        path = self.mirrors / "held-files" / (repo.replace("/", "__") + ".queue.json")
        try:
            kept = json.loads(path.read_text(encoding="utf-8"))
            told, found = dict(kept["told"]), dict(kept["found"])
        except (OSError, ValueError, KeyError, TypeError):
            kept, told, found = {}, {}, {}
        try:
            queue = self._queue_order(repo, base)
            if queue is None:
                return {}
            # The answer moves only when the base branch, the order or a head does.
            stands = [queue["at"], [[n, h] for n, h, _ in queue["entries"]]]
            if kept.get("stands") != stands:
                found = self._read_clashes(repo, base, queue)
        except (GitHubError, Refused, ClashError) as e:
            return {"queue_unread": str(e)}
        out, now = [], {}
        for number, head, branch in queue["entries"]:
            key = str(number)
            had = told.get(key) if (told.get(key) or {}).get("head") == head else None
            c = found.get(key)
            if not c and not had:
                continue
            kind = ("ahead" if c["with"] else "base") if c else "clear"
            # The note that said it clashes is the one that then says it is
            # over. From "ahead" to "base" is a new comment: an edit sends
            # nobody a notice, and that is when its owner has work to do.
            of = kind if c else had["of"]
            files = [f"- `{f}`" for f in (c or {}).get("files", [])]
            who = [f"#{n}" for n in (c or {}).get("with", [])]
            marker = f"<!-- tw:queue-clash:{head}:{of} -->"
            body = self.CLASH_NOTE[kind].format(
                base=base, who=" and ".join(filter(None, [", ".join(who[:-1]), *who[-1:]])),
                files="\n".join(files[:10] + ([f"- and {len(files) - 10} more"] if len(files) > 10 else []))) + f"\n\n{marker}"
            said = hashlib.sha256(body.encode("utf-8")).hexdigest()[:12]
            says = "before"
            if had and had["said"] == said:
                now[key] = had
            elif self.policy.data["executor"] != "bramble":
                says = "not written: until the cutover the Bots write nothing"
            else:
                try:
                    wrote = self._keep_comment(repo, number, head, marker, body, f"queue-clash-{number}",
                                               f"pr/{number}/queue-clash/{head[:12]}/{of}/{said}")
                    says = "now" if wrote else "before"
                    now[key] = {"head": head, "of": of, "said": said}
                except (Refused, GitHubError) as e:
                    says = f"not written: {e}"
                    if had:
                        now[key] = had
            if c:
                out.append({"number": number, "head": head, "bot": self.policy.branch_owner(branch),
                            "with": c["with"], "files": c["files"][:10], "told": says})
        new = {"stands": stands, "found": found, "told": now}
        if new != kept:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(new, sort_keys=True), encoding="utf-8")
            os.replace(tmp, path)
        return {"queue_clashes": out} if out else {}

    def _queue_order(self, repo: str, base: str) -> dict | None:
        """{"at": the base branch's commit, "entries": [(number, head,
        branch)] in the queue's order}, or None with no queue."""
        owner, name = repo.split("/", 1)
        nodes, after, at = [], None, None
        while True:
            data = self.gh.graphql("bramble", repo, READ, QUEUE_ORDER, {
                "owner": owner, "name": name, "branch": base, "ref": f"refs/heads/{base}", "after": after})
            r = data.get("repository") or {}
            queue = r.get("mergeQueue")
            if not queue:
                return None
            here = ((r.get("ref") or {}).get("target") or {}).get("oid")
            if not here or (at and here != at):
                raise Refused(f"{base} moved while the merge queue was read")
            at = here
            entries = queue.get("entries") or {}
            nodes += [n for n in entries.get("nodes") or [] if n and n.get("pullRequest")]
            page = entries.get("pageInfo") or {}
            if not page.get("hasNextPage") or not page.get("endCursor"):
                break
            after = page["endCursor"]
        nodes.sort(key=lambda n: n["position"])
        return {"at": at,
                "entries": [(int(p["number"]), p["headRefOid"], p.get("headRefName") or "")
                            for p in (n["pullRequest"] for n in nodes)]}

    def _read_clashes(self, repo: str, base: str, queue: dict) -> dict:
        """What clashes in this queue, by number, as the file keeps it."""
        entries = [(n, h) for n, h, _ in queue["entries"]]
        if not entries:
            return {}

        def missing(path: Path) -> list[str]:
            # An outside pull request's head is on no branch here.
            r = [n for n, h in entries if self._git(path, "cat-file", "-t", h, check=False) != "commit"]
            return [f"refs/pull/{n}/head" for n in r]

        method = next((str((r.get("parameters") or {}).get("merge_method") or "") for r in self._branch_rules(repo, base)
                       if r.get("type") == "merge_queue"), "")
        if not method:
            raise Refused(f"the rules of {base} do not say how its merge queue merges")
        mirror = self._mirror(repo, "bramble", missing)
        return {str(n): {"with": c["with"], "files": c["files"]}
                for n, c in clashes(mirror, queue["at"], entries, method, self.git_env).items()}

    def _sessions_own(self, pr: PullRequest, had: dict | None, mine: dict) -> bool:
        """rules.sessions_own for a held head, read from GitHub once for each
        head: its commits and the pushes to its branch. mine keeps it."""
        if had and had["head"] == pr.head_sha and "own" in had:
            mine["own"] = had["own"]
            return had["own"]
        try:
            whole = self._pr(pr.repo, pr.number)
        except Refused:
            return False  # GitHub listed it only in part: it asks for its card
        whole.pushed_by = self._pushed_by(pr.repo, pr.head_ref, pr.head_sha)
        own = whole.head_sha == pr.head_sha and self.rules.sessions_own(whole)
        if whole.pushed_by:
            mine["own"] = own  # a record GitHub did not give whole is read again
        return own

    def _pushed_by(self, repo: str, branch: str, head: str) -> list[str]:
        """The sign-in behind each push to this branch since it was made, from
        GitHub's own record of the repository (its activity), newest first.
        Empty unless the record's newest push is this head and it goes back to
        the branch's making, so a push nobody saw never counts as Patrick's."""
        by = []
        for p in self._pushes(repo, branch, head):
            by.append(str((p.get("actor") or {}).get("login") or "unknown"))
            if p.get("activity_type") == "branch_creation":
                return by
        return []

    def _pushes(self, repo: str, branch: str, head: str) -> list[dict]:
        """The newest 100 pushes to this branch, newest first, or [] when the
        newest is not this head: GitHub's record lags, or the branch is
        another repository's."""
        pushes = self.gh.get("bramble", repo, f"/repos/{repo}/activity?ref={quote('refs/heads/' + branch)}&per_page=100")
        return pushes if isinstance(pushes, list) and pushes and pushes[0].get("after") == head else []

    # Whose held heads held opens the Main card for itself: a thread's, which
    # gets its card with no review of Bramble's (bramble-duties step 5).
    CARD_OPENS_FOR = ("claude session", "codex session")

    def _declined(self, link: str) -> dict | None:
        """Patrick's answer on the newest Main card for this exact head, when
        it was anything but authorize."""
        try:
            last = self.ask_decide("main_last", {"ref": link})
        except Refused as e:
            raise Refused(f"the decision core did not say which Main card was last opened for {link}: {e}") from None
        if last and last.get("status") == "resolved" and last.get("option") not in (None, AUTHORIZE):
            return {"decision_id": last["decision_id"], "label": str(last.get("label") or last["option"]),
                    "answered_at": last.get("answered_at")}
        return None

    def _on_standing_yes(self, entry: dict, pr: PullRequest, state: dict, base_now: Callable[[], tuple[str, str]], queued_so: bool) -> str:
        """A held head of a session of Patrick's own that his standing yes
        covers (policy merge.standing_yes, rules.standing_yes): it joins the merge queue
        with no card once tw_git merge lets it, which checks all it checks for
        a carded head, and no card is opened for it meanwhile. Its card's
        state is then "standing". One he answered "Not now" on keeps that.
        Says what was taken off, as _held_unseen_off does.

        queued_so: an earlier sweep queued this very head so, and it is there
        still. It stays when his yes to all of them has ended since, as a head
        he tapped does; once the queue lets it go, it owes a card."""
        repo, number, head = pr.repo, pr.number, pr.head_sha
        asked = entry["card"]
        if queued_so:
            entry["queue"] = {"queued": True, "said": "It is in the merge queue at this head."}
        else:
            no = self._declined(entry["release_link"])
            if no:
                entry["declined"], entry["card"] = no, None
                return self._held_unseen_off(repo, number, pr.base_ref, pr.head_ref, head, state=state)
            # Off auto-merge first: taking it off once it is queued takes it out of the queue as well.
            off = self._held_unseen_off(repo, number, pr.base_ref, pr.head_ref, head, state=state, authorized=True)
            entry["queue"] = self._held_queue(pr, None, state, base_now)
            if not entry["queue"]["queued"]:
                entry["covered"] = True
                if state["queued"]:
                    off = self._held_unseen_off(repo, number, pr.base_ref, pr.head_ref, head, state=state)
                return off
        entry["card"] = {"decision_id": (asked or {}).get("decision_id"), "state": "standing"}
        return "" if queued_so else off

    def _held_card(self, entry: dict, pr: PullRequest, title: str, held: list[str]) -> None:
        """For a held head no Main card stands for: what Patrick last said on
        a card for this exact head, and for a thread's head, its card.

        Until 13 Dec 2026 every card was opened by Bramble's turn, from the
        owed list. That day its turns opened cards for #8403, #8875 and five
        more, and none for #8459, #8442, #8420 or #8904, which sat owed on
        every sweep; why each turn passed them by was kept only on the VM.
        A thread's head needs no review of Bramble's, so its card is opened
        here, in the sweep that first finds it owed and green, and the
        pull request's note says so. A card he answered with anything but
        authorize stands: that head is not asked about again (a new push gets
        a new card). A yes that ended (_yes_stands) or an unanswered expired
        card is asked again."""
        link = entry["release_link"]
        no = self._declined(link)
        if no:
            entry["declined"] = no
            return
        if entry["whose"] not in self.CARD_OPENS_FOR or self.policy.data["executor"] != "bramble":
            return
        repo, number, head = pr.repo, pr.number, pr.head_sha
        green = self.rules.check_green(pr, self._checks(repo, head))
        if not green.allowed:
            entry["waits"] = (f"Its Main card opens once its required checks pass here: "
                              f"{green.reason.split(';')[0]}.")
            return
        files = "\n".join(f"- `{f}`" for f in held[:10]) + (f"\n- and {len(held) - 10} more" if len(held) > 10 else "")
        body = (f"Pull request #{number} in {repo}, {title or 'untitled'}, from the thread branch `{entry['branch']}`.\n\n"
                f"https://github.com/{repo}/pull/{number}\n\n"
                f"At head `{head}` it changes files that merge only on your yes:\n\n{files}\n\n"
                "Its required checks passed at this head. The thread that opened it owns its code, so Bramble "
                "did not review it. On authorize it joins the merge queue at this exact head; a new push needs "
                "a new card unless what it changes in these files stays the same.")
        args = {"bot": "bramble", "kind": "main", "title": f"Merge #{number}: {title}"[:120] if title else f"Merge #{number}",
                "body": body, "risk": "high", "recommendation": AUTHORIZE,
                "options": [{"key": AUTHORIZE, "label": "Authorize",
                             "consequence": f"#{number} joins the merge queue at {head[:7]} and merges once its checks pass."},
                            {"key": "not_now", "label": "Not now",
                             "consequence": f"#{number} does not merge at {head[:7]}; it is not asked again at this head."}],
                "scope_of_yes": f"Pull request #{number} in {repo} merges at exactly {head}.",
                "links": [{"kind": "release", "ref": link}]}
        try:
            got = self.ask_decide("open_held_card", args)
        except Refused as e:
            # Another sweep or Bramble's turn opened it first: the core names it.
            standing = self.ask_decide("main_standing", {"ref": link})
            if standing:
                entry["card"] = standing
                return
            entry["card_refused"] = re.sub(r"\bdec_[A-Za-z0-9_-]+", "a Main card", str(e)).split("\n")[0]
            return
        entry["card"] = {"decision_id": got["id"], "state": "asked", "opened": True}

    def _yes_stands(self, repo: str, number: int, decision_id: str) -> None:
        """Refuses a merge on a Main card yes that has ended. Time does not end
        one (Patrick's A on q-312-yes-until-merge, 21 Dec 2026), so what does
        is read here, just before the merge: the pull request was closed since
        he answered, which its timeline says though it is open again, or a
        later Main card stands for another change of it. The decision core is
        told of the close, so the head then owes a new card. A record root
        makes by hand is no card, and still ends at its own time."""
        card = decision_id.removeprefix("carried:").split("@")[0]
        if not card.startswith("dec_"):
            return
        closes = [str(i.get("created_at") or "") for i in
                  self.gh.get_all("bramble", repo, f"/repos/{repo}/issues/{number}/timeline") if i.get("event") == "closed"]
        if closes:
            self.ask_decide("main_merge_closed", {"repo": repo, "pr": number, "at": max(closes)})
        if card not in [y["decision_id"] for y in self.ask_decide("main_merge_yeses", {"repo": repo, "pr": number})]:
            raise Refused(f"Patrick's yes on {card} has ended: PR {number} was closed since, or a later Main card is for "
                          "another change of it; it needs a new card")

    def _held_queue(self, pr: PullRequest, decision_id: str | None, state: dict, base_now: Callable[[], tuple[str, str]]) -> dict:
        """An authorized held head goes into the merge queue here, in the
        sweep that reads his yes, once its required checks passed at it:
        {"queued": bool, "said": the line its pull request's note carries}.

        Until 13 Dec 2026 tw_git held only listed the yes, and the queueing
        waited for Bramble's turn to call tw_git merge with it. Thornswood
        #8429 was authorized at e944ebd, green there from 7 Dec 1:04 PM UTC,
        clean with main, and listed with its yes on every sweep through
        10 Dec, yet nothing queued it; #8444 went in the same morning. Why
        that turn skipped it was kept only on the VM, so nobody off the VM
        could tell (TWHermesAgents #296). The queueing is now done here, and
        what happened is written on the pull request itself.

        A head a person took out of the queue stays out until somebody puts
        it back (TWHermesAgents #275: Patrick emptied the queue to freeze main
        for the 29 Nov wipe, and the sweep put #7606, #7557 and #7620 back).
        A head the queue itself dropped goes back once the base branch is at
        another commit than the one that build stood on, so the queue builds
        it on a base it has not failed on yet; on the same base it would build
        the same tree again. One whose build failed before its note said his
        yes goes back at once: Queue-Hold.js fails a head whose note does not
        say it, so that build failed for want of the note and not on the tree.
        On 29 Dec 2026 Thornswood #10750 went in at 1:01:31 PM UTC, its check
        read no note at 1:02:12, the note was written at 1:02:57, and the drop
        at 1:06:27 then kept it out (TWHermesAgents #296).
        One that failed the same thing on two bases waits on its owner
        (_failed_again).
        On 10 Dec 2026 the queue dropped Thornswood #8403, #8420, #8434,
        #8459 and #8469 on test-6477's line endings on Windows (#8560), main
        took the fix (#8552) at 2:45 PM UTC, and nothing put them back.
        Bramble's own dequeue of a head that had no yes then does not count,
        since his yes came after it.

        With no decision_id his yes to all of them is the yes (_on_standing_yes),
        and a head somebody else queued is put through tw_git merge too, so
        what that refuses does not stay in the queue on it."""
        repo, number, head = pr.repo, pr.number, pr.head_sha
        if state.get("merged"):
            return {"queued": False, "said": ""}
        there = bool(state.get("head") == head and state.get("queued"))
        if there and decision_id is not None:
            return {"queued": True, "said": "It is in the merge queue at this head."}
        if self.policy.data["executor"] != "bramble":
            return {"queued": False, "said": "", "why": "not queued: until the cutover the Bots write nothing"}
        green = self.rules.check_green(pr, self._checks(repo, head))
        if not green.allowed:
            why = green.reason.split(";")[0]
            return {"queued": False, "said": f"It waits for its required checks here: {why}."}
        waits_on_owner = {"queued": False, "conflict": True,
                          "said": f"It conflicts with {pr.base_ref}, so it cannot merge at this head. It waits on its "
                                  f"owner to bring {pr.base_ref} in, settle the conflict and push."}
        if not there and self._conflicts(repo, number, bool(state.get("conflict"))):
            return waits_on_owner
        # The timeline is read only for a green head about to go in: on
        # 8160 and the like it is pages long, and read for every authorized
        # head on every sweep it pushed held past its caller's 120 s.
        took = None if there else self._queue_removal(pr)
        if took and took["by"] != QUEUE_LOGIN:
            return {"queued": False, "said": f"{took['by']} took it out of the merge queue at this head "
                                             f"{self._mountain(took['at'])}, so it stays out until somebody puts it "
                                             "back."}
        if took:
            if (state.get("drop") or {}).get("at") != took["at"]:
                state["drop"] = self._dropped_on(repo, number, pr.base_ref, took)
            drop, yes = state["drop"], state.get("yes")
            # None for a head read before "yes" was kept: then the drop counts.
            unsaid = yes is not None and (not yes["at"] or self._later(yes["at"], drop["failed"] or took["at"]))
            tip, moved_at = base_now()
            same = drop["base"] == tip if drop["base"] and tip else not self._later(moved_at, took["at"])
            if same and not unsaid:
                return {"queued": False, "said": f"The merge queue took it out at this head {self._mountain(took['at'])}. "
                                                 f"{pr.base_ref} has not moved since that build, so the queue would "
                                                 f"build the same tree again; it goes back in once {pr.base_ref} moves."}
        if took and took.get("before"):
            if (state.get("again") or {}).get("at") != took["at"]:
                state["again"] = {"at": took["at"], "files": self._failed_again(repo, number, pr.base_ref, took)}
            if state["again"]["files"]:
                return {"queued": False, "again": True,
                        "said": f"The merge queue took it out at this head twice, the last time {self._mountain(took['at'])}, "
                                f"and {_listed(state['again']['files'])} failed both times, on two states of "
                                f"{pr.base_ref}. It waits on its owner to find why and push the fix, or to put it back "
                                "in the queue once the cause is fixed elsewhere."}
        try:
            got = self.merge("hermes", {"bot": "bramble", "repo": repo, "number": number, "sha": head,
                                        "decision_id": decision_id, "task": f"held-queue-{number}-{head[:12]}"})
        except Refused as e:
            if "merge conflict" in str(e).lower():
                return dict(waits_on_owner, why=str(e))
            # Public: the card's id is the decision core's, not the board's.
            why = re.sub(r"\bdec_[A-Za-z0-9_-]+", "its Main card", str(e)).split("\n")[0]
            return {"queued": False, "said": f"Bramble could not put it in the merge queue: {why}", "why": str(e)}
        if got.get("queued") or got.get("merged") or (got.get("receipt") or {}).get("merged"):
            return {"queued": True, "said": "It is in the merge queue at this head.", "merge": got}
        return {"queued": False, "said": "Bramble asked GitHub to queue it at this head, and GitHub did not.",
                "merge": got}

    def _conflicts(self, repo: str, number: int, before: bool) -> bool:
        """Whether GitHub says this pull request conflicts with its base.
        GitHub works it out anew when the head or the base moves and answers
        null until it has; until then what it said last of this head (before)
        stands.

        Until 22 Dec 2026 the sweep asked GitHub to queue every authorized
        green head and only GitHub's refusal knew of a conflict, so ten pull
        requests (Thornswood #8465, #9050 and eight more) were asked for 690
        to 790 times each, and their notes said Bramble could not queue them,
        not that their owners had something to do (TWHermesAgents #325)."""
        can = self.gh.get("bramble", repo, f"/repos/{repo}/pulls/{int(number)}").get("mergeable")
        return before if can is None else not can

    def _queue_removal(self, pr: PullRequest) -> dict | None:
        """The latest time somebody other than Bramble took this pull request
        out of the merge queue at this head, from its timeline: {"by", "at",
        "added", when it had gone in, and "before", the queue's own drop
        before this one in the same shape}, or None.

        A removal is of the head that was on the branch when it happened, by
        GitHub's record of the pushes. One before the timeline's entry for the
        head commit is of an older head too, but one after it need not be of
        this head: the timeline places a commit when it was made, and GitHub
        takes no push to a queued branch, so an owner makes the commit, takes
        the old head out and then pushes. Until 22 Dec 2026 only the timeline
        was read, and Thornswood #9841's green 291911e stayed out for the
        removal of 93b1b15, 19 s before it was pushed (TWHermesAgents #338).
        Where the push record does not say, the removal counts, so a person's
        dequeue is never read past."""
        repo, head = pr.repo, pr.head_sha
        items = self.gh.get_all("bramble", repo, f"/repos/{repo}/issues/{int(pr.number)}/timeline")
        start = 0
        for i, it in enumerate(items):
            if ((it.get("event") == "committed" and it.get("sha") == head)
                    or (it.get("event") == "head_ref_force_pushed" and it.get("commit_id") == head)):
                start = i
        items = items[start:]
        pushes = (self._pushes(repo, pr.head_ref, head)
                  if any(it.get("event") == "removed_from_merge_queue" for it in items) else [])
        found, added, dropped = None, "", None
        for it in items:
            at = str(it.get("created_at") or "")
            if it.get("event") == "added_to_merge_queue":
                added = at
            if it.get("event") != "removed_from_merge_queue":
                continue
            on = next((p.get("after") for p in pushes if self._later(at, str(p.get("timestamp") or ""))), head)
            if on != head:
                continue
            by = (it.get("actor") or {}).get("login") or "somebody"
            found = None if by == APP_LOGIN["bramble"] else {"by": by, "at": at, "added": added, "before": dropped}
            if by == QUEUE_LOGIN:
                dropped = {"at": at, "added": added}
        return found

    def _failed_again(self, repo: str, number: int, base: str, took: dict) -> list[str]:
        """The files whose checks failed both of the last two times the merge
        queue dropped this head, when it built it on two states of the base.

        A first drop can be the base's fault, so the head goes back once the
        base moved. The base moves by merges, and each of those passed the
        same checks in the queue, so what fails there a second time comes with
        this head, or comes and goes, and queueing it after every merge finds
        that out no better: each try builds for about ten minutes and sends
        the groups behind it to build again. Until 22 Dec 2026 nothing told
        such a head from one the base broke (TWHermesAgents #327).

        The names are the files GitHub's failure annotations carry: a harness,
        or the file a check points at. A drop that names none says nothing, so
        the head goes back."""
        builds = [self._dropped_build(repo, number, base, d) for d in (took["before"], took)]
        if builds[0]["base"] == builds[1]["base"]:
            return []
        return sorted(builds[0]["files"] & builds[1]["files"])

    def _dropped_runs(self, repo: str, number: int, base: str, drop: dict) -> tuple[str, list[dict]]:
        """The merge queue's last failed build of this pull request in the
        stay that ended at drop: the base commit it stood on, and its runs.
        ("", []) where GitHub names none."""
        if not drop["added"]:
            return "", []
        ours = f"gh-readonly-queue/{base}/pr-{int(number)}-"
        when = quote(f"{drop['added']}..{drop['at']}")
        runs = [r for r in self.gh.get_all("bramble", repo, f"/repos/{repo}/actions/runs?event=merge_group&status=failure"
                                                            f"&created={when}", key="workflow_runs")
                if str(r.get("head_branch") or "").startswith(ours)]
        if not runs:
            return "", []
        last = max(runs, key=lambda r: str(r.get("created_at") or ""))["head_branch"]
        return last.removeprefix(ours), [r for r in runs if r["head_branch"] == last]

    def _dropped_on(self, repo: str, number: int, base: str, took: dict) -> dict:
        """What held keeps of the build a head was dropped on: {"at", when it
        was dropped, "base", the commit it was built on, "failed", when its
        first job failed}, the last two "" where GitHub names none."""
        on, runs = self._dropped_runs(repo, number, base, took)
        ended = [str(j.get("completed_at") or "") for j in self._failed_jobs(repo, runs)]
        return {"at": took["at"], "base": on, "failed": min(filter(None, ended), default="")}

    def _failed_jobs(self, repo: str, runs: list[dict]) -> list[dict]:
        return [j for run in runs
                for j in self.gh.get_all("bramble", repo, f"/repos/{repo}/actions/runs/{int(run['id'])}/jobs", key="jobs")
                if j.get("conclusion") == "failure"]

    def _dropped_build(self, repo: str, number: int, base: str, drop: dict) -> dict:
        """That build's base commit, and the files its failures name."""
        on, runs = self._dropped_runs(repo, number, base, drop)
        files = set()
        for job in self._failed_jobs(repo, runs):
            for a in self.gh.get_all("bramble", repo, f"/repos/{repo}/check-runs/{int(job['id'])}/annotations"):
                # ".github" is what GitHub writes for the step's own exit code.
                if a.get("annotation_level") == "failure" and a.get("path") not in (None, "", ".github"):
                    files.add(a["path"])
        return {"base": on, "files": files}

    @staticmethod
    def _later(a: str, b: str) -> bool:
        """Whether GitHub time a is after GitHub time b."""
        from datetime import datetime
        try:
            return datetime.fromisoformat(a.replace("Z", "+00:00")) > datetime.fromisoformat(b.replace("Z", "+00:00"))
        except ValueError:
            return False

    @staticmethod
    def _mountain(at: str) -> str:
        """A GitHub time as Patrick reads it: "on 10 Dec at 7:18 AM Mountain"."""
        from datetime import datetime
        from zoneinfo import ZoneInfo
        try:
            t = datetime.fromisoformat(at.replace("Z", "+00:00")).astimezone(ZoneInfo("America/Denver"))
        except ValueError:
            return f"at {at}"
        return f"on {t.day} {t.strftime('%b')} at {t.hour % 12 or 12}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'} Mountain"

    def _held_unseen_off(self, repo: str, number: int, base: str, branch: str, head: str,
                         authorized: bool = False, state: dict | None = None) -> str:
        """A held pull request on auto-merge or in the merge queue at a head
        Patrick has not authorized comes off both. Bramble turns auto-merge on
        at the head his yes names, but GitHub leaves it on when anybody pushes
        again, and only a push through tw_git took it off (_auto_merge_off).
        A Claude session pushes with its own sign-in: Thornswood #7186 went
        on auto-merge at d803d7d on his yes on 27 Nov 2026, the thread pushed
        cf780e0 (a change to the limited run on the box) 19 s later, and the
        queue would have merged that head unseen once its checks passed.
        Bramble reads this list on every finished check suite, so the new
        head waits for its own card.

        That read comes too late to be the guard: the queue takes a head
        seconds after its checks pass, and Bramble's wake gathers check
        suites for two minutes first (Thornswood #7101, 29 Nov 2026, queued
        at 65d8efe 11 s after Build check result passed, TWHermesAgents
        #267). So a held pull request never goes on auto-merge at all
        (rules._held_merge): Bramble queues the authorized head once it is
        green. One on auto-merge at a head he authorized (put there before
        that, or by hand) comes off too, since auto-merge would carry the
        next push into the queue; it stays in the queue if it is there, where
        GitHub takes no push. Says what it did, or nothing when there was
        nothing to do."""
        if state is None:
            state = self._queue_state(repo, number, base)
        if state["head"] != head or not (state["auto"] or state["queued"]):
            return ""
        if authorized and (state["queued"] or not state["auto"]):
            return ""
        if self.policy.data["executor"] != "bramble":
            return "not taken off: until the cutover the Bots write nothing"
        try:
            self._auto_merge_off("bramble", f"held-head-{number}", repo, branch, head)
        except Refused as e:
            return f"not taken off: {e}"
        if authorized:
            return (f"off auto-merge at {head[:12]}, which Patrick authorized: it joins the merge queue at that "
                    "head once its checks passed, so a new push cannot ride auto-merge in")
        return ("out of the merge queue and off auto-merge" if state["queued"] else "off auto-merge") + \
            f" at {head[:12]}, which has no authorize of Patrick's"

    # One comment per held head, which says where its Main card stands
    # (TWHermesAgents #214). The card itself lives only in the decision core
    # on the VM, so until 16 Nov 2026 nobody off the VM could tell a card
    # waiting on Patrick from one never opened: Thornswood #6235 waited hours
    # on a card that did not exist, and #6259's could not be read back.
    CARD_NOTE = {
        # Said from 13 Dec 2026, so a head whose card was never opened, or
        # whose yes expired, reads as that from GitHub (TWHermesAgents #296).
        "owed": "This head, {short}, changes what merges only on Patrick's yes, and no Main card stands for it: "
                "none was opened for it, or his yes for it ended. It merges only once he authorizes a card for it.",
        # Patrick answered the card for this head with anything but authorize
        # (_held_card): it is not asked about again at this head.
        "declined": "Patrick answered \"{label}\" on the Main card for this head, {short}, so it does not merge "
                    "at this head. A new push gets a new card.",
        "asked": "A Main card for this head, {short}, waits for Patrick in the Hermes Agents app. "
                 "This pull request merges only once he authorizes it there.",
        # Never "on auto-merge": a held head joins the merge queue at the head he
        # authorized, and only once the required checks passed there
        # (rules._held_merge, #267). Until 13 Dec 2026 this said "Bramble puts
        # it on auto-merge", so Thornswood #8260 read as a green head waiting
        # on Bramble when its Build check result was red at f027342.
        "authorized": "Patrick authorized this head, {short}, on its Main card. Bramble puts it in the merge queue "
                      "at this head once its required checks pass here; a red check goes back to its owner.",
        # A merge of main or a change outside the held files moved the head;
        # his yes carries (_carried_yes), so no new card is asked of him.
        "carried": "Patrick's yes for {was} carries to this head, {short}: it changes the workflows, the deploy gate "
                   "and the verb scripts with the same lines as the head he authorized did, so no new card is asked. "
                   "Bramble puts it in the merge queue once it is green.",
    }
    CARD_NOTE["used"] = CARD_NOTE["authorized"]
    # The notes Thornswood's Queue-Hold.js reads as his yes for the head.
    YES_NOTES = ("authorized", "used", "carried", "standing")
    # Patrick's yes to all of them (_on_standing_yes). The first says "authorized
    # this head", which Thornswood's Queue-Hold.js reads, only once tw_git
    # merge let the head into the queue; the second never says it.
    CARD_NOTE["standing"] = ("Patrick authorized this head, {short}, under the overnight window, not by a tap on a card "
                              "for this pull request. His message {said_at}: \"{words}\" It covers green pull "
                              "requests of his own Claude and Codex sessions that join the merge queue before the "
                              "window ends {until}.")
    # The same with no end (his rule of 22 Dec 2026).
    CARD_NOTE["standing_rule"] = (
        "Patrick authorized this head, {short}, by his standing rule for his own Claude threads. No Main card was opened "
        "and he tapped nothing for it. His rule {said_at}: \"{words}\" It covers this pull request because his sign-in "
        "opened it and made every push to its branch; its required checks passed here.")
    CARD_NOTE["covered_rule"] = (
        "This head, {short}, changes what merges only on Patrick's yes. His standing rule {said_at} covers the pull "
        "requests of his own Claude threads, so no card is opened for it, and Bramble queues it once it is ready.")
    CARD_NOTE["covered"] = ("This head, {short}, changes what merges only on Patrick's yes. His message {said_at} "
                            "covers the pull requests of his own Claude and Codex sessions until {until}, so no "
                            "card is opened for it meanwhile, and Bramble queues it if it is ready before then.")

    def _card_note(self, repo: str, number: int, head: str, state: str, carried_from: str | None = None,
                   queue: str = "", noted: str | None = None, label: str = "") -> tuple[str, str | None]:
        """Keeps the one comment for this head saying its card's state:
        written when the card is first seen, edited when the state moves
        (an edit sends nobody a notice). Says what it did, or why not, and
        the hash of the note GitHub shows, which held keeps for the head.

        noted is the hash kept from the last sweep at this head: when the
        note would say the same, GitHub is not read again. Reading every held
        pull request's comments on every sweep, with the notes #298 added
        for owed heads and the timeline reads for authorized ones, made held
        for Thornswood take about 2.5 minutes on 13 Dec 2026 (its notes on
        15 pull requests written from 18:36:18 to 18:38:40 UTC), past the
        120 s its caller waits. Bramble got no answer, so no list of owed
        heads, and opened no Main card for #8403, #8875 and eight more."""
        if self.policy.data["executor"] != "bramble":
            return "not written: until the cutover the Bots write nothing", None
        marker = f"<!-- tw:main-card:{head} -->"
        window = self.policy.data["merge"].get("standing_yes") or {}
        body = self.CARD_NOTE[state + "_rule" if state in ("standing", "covered") and "until" not in window else state].format(
            short=head[:7], was=(carried_from or "")[:7], label=label, words=window.get("words", ""),
            **{k: self._mountain(window.get(k, "")) for k in ("said_at", "until")}) + "\n\n" + \
            (queue + "\n\n" if queue else "") + marker
        said = hashlib.sha256(body.encode("utf-8")).hexdigest()[:12]
        if noted == said:
            return state, said
        try:
            # One write for each text the note takes: its queue line can move
            # while the card's state stays the same. undone: the note was read
            # just now and does not say this, so a receipt for the same text is
            # of an earlier turn of it. Without it a note could not go back to
            # what it once said: on 22 Dec 2026 heads queued a second time kept
            # "could not put it in the merge queue", which Thornswood's
            # Queue-Hold.js refuses (TWHermesAgents #319).
            self._keep_comment(repo, number, head, marker, body, f"main-card-{number}",
                               f"pr/{number}/main-card/{head[:12]}/{state}/{said}")
        except Refused as e:
            return f"not written: {e}", None
        return state, said

    def _keep_comment(self, repo: str, number: int, head: str, marker: str, body: str, task: str, target: str,
                      perms: dict = WRITE["pr_conversation"]) -> bool:
        """Bramble's one comment on a pull request or issue that holds this marker says
        body: written when there is none, edited when it says something else.
        Whether it wrote."""

        def mine():
            for c in self.gh.get_all("bramble", repo, f"/repos/{repo}/issues/{number}/comments"):
                if marker in (c.get("body") or "") and (c.get("user") or {}).get("login") == APP_LOGIN["bramble"]:
                    return c
            return None

        have = mine()
        if have and (have.get("body") or "") == body:
            return False

        def read_back():
            c = mine()
            return {"comment": c["id"]} if c and (c.get("body") or "") == body else None

        def write():
            if have:
                r = self.gh.call("bramble", repo, perms, "PATCH", f"/repos/{repo}/issues/comments/{have['id']}",
                                 {"body": body})
                ok = 200
            else:
                r = self.gh.call("bramble", repo, perms, "POST", f"/repos/{repo}/issues/{number}/comments",
                                 {"body": body})
                ok = 201
            if r.status != ok:
                raise GitHubError(r.status, str(r.body))
            return {"comment": r.body["id"]}

        self._guarded_write("bramble", task, "comment", repo, target, head, write=write, read_back=read_back, undone=True)
        return True

    # Patrick's answers on outside pull request cards (#132)

    def _outside_answers(self) -> list[dict]:
        if self.ask_decide is None:
            raise Refused("tw-git has no route to Patrick's answers on outside pull request cards; "
                          "nothing waits on one until it has")
        got = self.ask_decide("outside_answers", {})
        if not isinstance(got, list):
            raise Refused("the decision core's outside answers are not a list; nothing is done on them")
        known = set(self.policy.data["merge"]["base"])
        out = []
        for a in got:
            if not (isinstance(a, dict) and a.get("repo") in known and isinstance(a.get("number"), int)
                    and isinstance(a.get("author"), str) and isinstance(a.get("option"), str)):
                raise Refused(f"an outside answer from the decision core is not one tw-git reads: {a!r:.200}")
            out.append(a)
        return out

    def _allowed_people(self, pr: PullRequest) -> set[str]:
        """Whose work may merge in this pull request on Patrick's word, once
        GitHub says they opened the outside pull request the card names: each
        person he answered "Auto-Merge" for, and the author of an
        outside pull request he answered "merge this one" for, when this pull
        request carries it (a carried link on the card, or a Carried-from line
        in its commits) and theirs is still open, so that yes merges it once."""
        people = set()
        here = (pr.repo, pr.number)
        for a in self._outside_answers():
            if a["option"] == "merge":
                carries = here in [(c["repo"], c["number"]) for c in a.get("carried") or []] or (
                    (a["repo"], a["number"]) in pr.carried_from)
                if not carries:
                    continue
            elif a["option"] != "allow":
                continue
            try:
                raw = self.gh.get("bramble", a["repo"], f"/repos/{a['repo']}/pulls/{int(a['number'])}")
            except GitHubError as e:
                if e.status == 404:
                    continue  # the pull request the card names is gone, so whose it was cannot be read: not allowed
                raise Refused(f"{a['repo']}#{a['number']}, which card {a['decision_id']} names, cannot be read ({e})") from e
            if a["option"] == "merge" and raw.get("state") != "open":
                continue  # its yes was for the one pull request carrying it, which already went
            if ((raw.get("user") or {}).get("login") or "").lower() == a["author"].lower():
                people.add(a["author"].lower())
        return people

    def close_pr(self, caller: str, args: dict) -> dict:
        """Close a pull request on Patrick's answer on its outside card (#132)."""
        bot, repo, task = self._bot(args), self._repo(args), self._task(args)
        number = int(args.get("number"))
        pr = self._pr(repo, number)
        raw = self.gh.get("bramble", repo, f"/repos/{repo}/pulls/{number}")
        answers = self._outside_answers()
        # Whether the work an "allow" answer for this pull request carried has
        # merged, which is what replaces it.
        merged = {}
        for a in answers:
            if (a["repo"], a["number"]) != (repo, number) or a["option"] not in ("allow", "merge"):
                continue
            for c in a.get("carried") or []:
                key = (c["repo"], int(c["number"]))
                if key in merged or c["repo"] not in self.policy.data["merge"]["base"]:
                    continue
                try:
                    got = self.gh.get("bramble", c["repo"], f"/repos/{c['repo']}/pulls/{int(c['number'])}")
                except GitHubError as e:
                    raise Refused(f"the carried {c['repo']}#{c['number']} cannot be read ({e}); nothing is closed") from e
                merged[key] = bool(got.get("merged"))
        # A merged pull request named as what replaced it counts only when its
        # own commits say, in a Carried-from line, that they carry this one.
        # A Bot's own pull request, with no outside work in it, may be named in
        # the merged one's body too (GitHubRules.close_pr says when).
        replaced, other = False, None
        if args.get("replaced_by") is not None:
            other = self._pr(repo, int(args["replaced_by"]))
            if not other.merged:
                raise Refused(f"#{other.number} has not merged, so it has not replaced PR {number}")
            team = pr.author_bot is not None and other.author_bot is not None and not self.rules.outside_credits(pr)
            if (repo, number) in other.carried_from:
                replaced = True
            elif not (team and (repo, number) in other.body_carried_from):
                where = "its commits or its body" if team else "its commits"
                raise Refused(f"#{other.number} has no Carried-from line naming {repo}#{number} in {where}")
        self._check(self.rules.close_pr(bot, pr, answers, merged, raw.get("state") == "open", replaced,
                                        replaced_by=other))

        def write():
            r = self.gh.call("bramble", repo, WRITE["pulls"], "PATCH", f"/repos/{repo}/pulls/{number}",
                             {"state": "closed"})
            if r.status != 200:
                raise GitHubError(r.status, str(r.body))
            return {"closed": True}

        def read_back():
            now = self.gh.get("bramble", repo, f"/repos/{repo}/pulls/{number}")
            return {"closed": True} if now.get("state") == "closed" else None

        return self._guarded_write(bot, task, "close_pr", repo, f"pr/{number}", pr.head_sha,
                                   write=write, read_back=read_back)

    def close_issue(self, caller: str, args: dict) -> dict:
        """Bramble closes an issue as a duplicate (duplicate_of) or as done
        (done_by_pr, or done_by_run in run_repo), with one plain comment saying
        why. GitHub reads "Duplicate of #N" in that comment and links the two."""
        bot, repo, task = self._bot(args), self._repo(args), self._task(args)
        number, reason = int(args.get("number")), str(args.get("reason") or "")
        body = str(args.get("body") or "")
        if (no := self.rules._outside_app(bot, repo)) is not None:
            raise Refused(no.reason)
        issue = self._issue(repo, number)
        duplicate = done_pr = done_run = None
        if args.get("duplicate_of") is not None:
            duplicate = self._issue(repo, int(args["duplicate_of"]))
        if args.get("done_by_pr") is not None:
            # The fix may be in another of the repos tw-git reads: an Ops issue
            # whose broker fix merged in TWHermesAgents (Ops #299: #275 and #264,
            # fixed by TWHermesAgents#139, could not be closed on it).
            pr_repo = str(args.get("pr_repo") or repo)
            if pr_repo not in self.policy.data["repos"].values():
                raise Refused(f"{pr_repo} is not a repo tw-git reads; pr_repo is one of "
                              + ", ".join(sorted(self.policy.data["repos"].values())))
            done_pr = self._merged_pr(pr_repo, int(args["done_by_pr"]))
        if args.get("done_by_run") is not None:
            run_repo = str(args.get("run_repo") or repo)
            if self.policy.data["merge"]["base"].get(run_repo) is None:
                raise Refused(f"{run_repo} is not a repo the Bots work in")
            done_run = self.gh.get(self.policy.reader_for(run_repo), run_repo,
                                   f"/repos/{run_repo}/actions/runs/{int(args['done_by_run'])}")
        self._check(self.rules.close_issue(bot, issue, reason, body, duplicate=duplicate,
                                           done_pr=done_pr, done_run=done_run))
        app = "bramble"
        text = f"Duplicate of #{duplicate.number}.\n\n{body}" if reason == "duplicate" else body
        digest = hashlib.sha256(text.encode()).hexdigest()[:16]
        marker = f"<!-- tw:{digest} -->"

        def write():
            said = any(marker in (c.get("body") or "")
                       for c in self.gh.get_all(app, repo, f"/repos/{repo}/issues/{number}/comments"))
            if not said:
                r = self.gh.call(app, repo, WRITE["issues"], "POST", f"/repos/{repo}/issues/{number}/comments",
                                 {"body": f"{text}\n\n{marker}"})
                if r.status != 201:
                    raise GitHubError(r.status, str(r.body))
            r = self.gh.call(app, repo, WRITE["issues"], "PATCH", f"/repos/{repo}/issues/{number}",
                             {"state": "closed", "state_reason": reason})
            if r.status != 200:
                raise GitHubError(r.status, str(r.body))
            return {"closed": True}

        def read_back():
            now = self.gh.get(self.policy.reader_for(repo), repo, f"/repos/{repo}/issues/{number}")
            return {"closed": True, "state_reason": now.get("state_reason")} if now.get("state") == "closed" else None

        return self._guarded_write(bot, task, "close_issue", repo, f"issue/{number}/close", "",
                                   write=write, read_back=read_back)

    def delete_branch(self, caller: str, args: dict) -> dict:
        """Bramble deletes a Bot's branch that has no open pull request, at the
        head it read (sha), so a branch someone pushed to since stays. GitHub
        deletes a pull request's branch when it merges, but a branch that never
        got one, or whose work went into another pull request, stayed for good:
        rift/4509-hide-weapon-recipes, whose test went onto #5731's branch
        (Ops #286, 10 Nov 2026)."""
        bot, repo, task = self._bot(args), self._repo(args), self._task(args)
        branch, sha = str(args.get("branch") or ""), str(args.get("sha") or "")
        if not self.policy.is_router(bot):
            raise Refused(f"only Bramble deletes a branch; {self.policy.bot_name(bot)} never does")
        if (no := self.rules._outside_app(bot, repo)) is not None:
            raise Refused(no.reason)
        owner = self.policy.branch_owner(branch)
        if owner is None:
            raise Refused(f"{branch or 'that'} is not a Bot's branch (<bot>/...); only a Bot's branch is deleted")
        if not SHA.fullmatch(sha):
            raise Refused("name the head you read (sha), so a branch that moved since is not deleted")
        now = self._ref_sha(repo, branch)
        if now is None:
            raise Refused(f"GitHub has no branch {branch} in {repo}")
        if now != sha:
            raise Refused(f"{branch} is at {now[:12]}, not {sha[:12]}; read it again")
        org = repo.split("/", 1)[0]
        open_prs = [p["number"] for p in self.gh.get_all("bramble", repo, f"/repos/{repo}/pulls?state=open&head={quote(org + ':' + branch)}")
                    if p.get("state") == "open" and (p.get("head") or {}).get("ref") == branch]
        if open_prs:
            raise Refused(f"{branch} is the head of open pull request #{open_prs[0]}; that pull request closes or merges first")

        def write():
            r = self.gh.call("bramble", repo, WRITE["push"], "DELETE", f"/repos/{repo}/git/refs/heads/{quote(branch)}")
            if r.status != 204:
                raise GitHubError(r.status, str(r.body))
            return {"deleted": True}

        def read_back():
            return {"deleted": True} if self._ref_sha(repo, branch) is None else None

        return self._guarded_write(bot, task, "delete_branch", repo, f"refs/heads/{branch}", sha,
                                   write=write, read_back=read_back)

    def start_run(self, caller: str, args: dict) -> dict:
        bot, task = self._bot(args), self._task(args)
        repo = self.policy.data["runs"]["repo"]
        # Every run starts on the policy's branch (main). tw_git takes no ref
        # from the caller, so it is the policy's: reading it from the call
        # left it empty, and every run was refused as "not on main" (2 Nov,
        # #5334's tunnel run).
        ref = self.policy.data["runs"]["ref"]
        workflow = str(args.get("workflow") or "")
        inputs = args.get("inputs") or {}
        if not isinstance(inputs, dict) or not all(isinstance(v, str) for v in inputs.values()):
            raise Refused("a run's inputs are named strings")
        commit = self._ref_sha(repo, ref)
        lists = self._verb_lists(repo, commit)
        channel = str(args.get("channel") or "dev")
        decision_id = args.get("decision_id")
        self._check(self.rules.start_run(bot, repo, workflow, ref, inputs, lists,
                                         commit=commit, channel=channel, decision_id=decision_id))
        # Where the workflow itself lives: Thornswood, or Ops for box-run.yml
        # (policy runs.workflows.<name>.repo). The line was checked against
        # Thornswood's main above; the run starts on main of its own repo.
        where = (self.policy.data["runs"]["workflows"][workflow] or {}).get("repo", repo)
        at = commit if where == repo else self._ref_sha(where, ref)
        digest = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()[:16]
        # THE OUTPUT COMES BACK (TWHermesAgents #265). box-run.yml seals the
        # verb's output to the recipient it is sent and writes it into the
        # job's log; with none it writes nothing, and until #265 no Bramble
        # run sent one, so no Bramble run could say what it printed. tw-git
        # makes the key, by the line's digest so a retry of the same start
        # sends the same one, and run_output opens what comes back with the
        # key whose public half the run names as its recipient. The key is
        # never filed under the run's id: GitHub lists a dispatched run some
        # seconds after the dispatch, so the read-back here often finds none
        # yet, and a key that waited for the id stayed unfound (Ops #701, box
        # run 46302832871, 29 Nov 2026).
        key_file = None
        if workflow in SEALED_WORKFLOWS and not inputs.get("recipient"):
            key_file = self._seal_keys() / f"start-{digest}.pem"
            public = self._seal_public(key_file)
            inputs = dict(inputs, recipient=public)
        started: dict = {}

        def find():
            runs = self.gh.get("bramble", where, f"/repos/{where}/actions/workflows/{quote(workflow)}/runs?event=workflow_dispatch&branch={quote(ref)}&head_sha={at}&per_page=20")
            for run in runs.get("workflow_runs", []):
                if run.get("head_sha") == at and (not started or run.get("created_at", "") >= started.get("at", "")):
                    return {"run": run["id"], "url": run.get("html_url")}
            return None

        def write():
            from datetime import datetime, timezone
            started["at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            r = self.gh.call("bramble", where, WRITE["actions"], "POST", f"/repos/{where}/actions/workflows/{quote(workflow)}/dispatches",
                             {"ref": ref, "inputs": inputs})
            if r.status != 204:
                raise GitHubError(r.status, str(r.body))
            return {"dispatched": True}

        out = self._guarded_write(bot, task, f"run-{workflow}", where, f"{workflow}/{digest}", at, write=write, read_back=find)
        if key_file is not None:
            out["sealed"] = True
        if decision_id and not out.get("reconciled"):
            self.ask("decision_use", {"id": decision_id})
        out["commit"] = commit
        if where != repo:
            out["repo"], out["repo_commit"] = where, at
        return out

    # Where tw-git keeps the private halves of the seal keys it sent with box
    # runs (#265), in its own folder, which only tw-git reads. A key goes 30
    # days after it was made: a run's log is kept 90, and its output is read
    # the hour it ends.
    SEAL_KEEP_DAYS = 30

    def _seal_keys(self) -> Path:
        d = self.mirrors / "seal-keys"
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        return d

    def _seal_public(self, key_file: Path) -> str:
        """The public half to send for key_file, made now unless a start of
        the same line left one."""
        import time
        cutoff = time.time() - self.SEAL_KEEP_DAYS * 86400
        for old in [*key_file.parent.glob("*.pem"), *key_file.parent.glob("*.pub")]:
            if old.stat().st_mtime < cutoff:
                old.unlink(missing_ok=True)
        pub_file = key_file.with_suffix(".pub")
        if key_file.is_file() and pub_file.is_file():
            return pub_file.read_text().strip()
        try:
            public, private = seal.new_key(self.seal_python)
        except seal.SealError as e:
            raise Refused(f"no seal key for the run, so its output could not come back: {e}") from e
        fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(private)
        pub_file.write_text(public + "\n")
        return public

    def _seal_key_for(self, run: int, recipient: str | None) -> Path:
        """The private half of the key a run was sealed to: the one whose
        public half is the recipient the run's log names (box-run.yml's
        BOX_RECIPIENT). A key #266 filed under its run's id is read by it."""
        keys = self._seal_keys()
        filed = keys / f"run-{run}.pem"
        if filed.is_file():
            return filed
        if not recipient:
            raise Refused(f"run {run}'s log names no recipient (BOX_RECIPIENT), so tw-git cannot tell which key it was sealed to")
        for pub in sorted(keys.glob("*.pub")):
            pem = pub.with_suffix(".pem")
            if pub.read_text().strip() == recipient and pem.is_file():
                return pem
        raise Refused(f"tw-git keeps no seal key for run {run}: the recipient its log names is not one tw-git made "
                      f"(a run started before #265 sent none), or the key is over {self.SEAL_KEEP_DAYS} days old")

    def run_output(self, caller: str, args: dict) -> dict:
        """Bramble only: what a box run tw-git started printed, opened from the
        sealed lines box-run.yml wrote into its job's log (#265)."""
        bot = self._bot(args)
        if not self.policy.is_router(bot):
            raise Refused("only Bramble reads a box run's output")
        run = args.get("run")
        if not isinstance(run, int) or isinstance(run, bool) or run <= 0:
            raise Refused("run_output needs run, the run's id")
        runs = self.policy.data["runs"]
        repo = (runs["workflows"].get("box-run.yml") or {}).get("repo", runs["repo"])
        info = self.gh.get("bramble", repo, f"/repos/{repo}/actions/runs/{run}")
        if not isinstance(info, dict) or info.get("status") not in (None, "completed"):
            raise Refused(f"run {run} has not ended yet ({(info or {}).get('status')}); read it once it has")
        jobs = self.gh.get("bramble", repo, f"/repos/{repo}/actions/runs/{run}/jobs?per_page=100")
        why = "no job of the run has TWSEAL-LOG lines"
        sealed_bytes = None
        recipient = None
        for job in (jobs or {}).get("jobs", []):
            # A skipped job never ran and GitHub keeps no log for it
            # (Sealed.ps1, Read-ThornswoodSealedLog).
            if job.get("conclusion") == "skipped":
                continue
            log = self.gh.get("bramble", repo, f"/repos/{repo}/actions/jobs/{job['id']}/logs")
            got, said = seal.sealed_from_log(log if isinstance(log, str) else "")
            if got is not None:
                sealed_bytes = got
                recipient = seal.recipient_from_log(log)
                break
            if said:
                why = said
                break
        if sealed_bytes is None:
            raise Refused(f"run {run}'s output could not be read: {why}")
        key_file = self._seal_key_for(run, recipient)
        try:
            plain = seal.unseal(sealed_bytes, key_file.read_bytes(), self.seal_python)
        except seal.SealError as e:
            raise Refused(f"run {run}'s sealed output did not open: {e}") from e
        import io
        import zipfile
        with zipfile.ZipFile(io.BytesIO(plain)) as z:
            names = [n for n in z.namelist() if not n.endswith("/")]
            text = z.read("output.txt").decode("utf-8", errors="replace") if "output.txt" in names else ""
        reply = _text_reply(text, *_lines_wanted(args))
        reply.update({"run": run, "conclusion": info.get("conclusion"),
                      "files": [n for n in names if n != "output.txt"]})
        return reply

    def read(self, caller: str, args: dict) -> dict:
        """A GET within a work repo, normally through its shared reader. What
        GitHub answers as data comes back without its plumbing (_lean)."""
        bot = self._bot(args)
        path = str(args.get("path") or "")
        if "repo" not in args:
            repos = self.policy.data["repos"]
            matches = {repos[name] for name in ("app", "fork", "ops") if self._read_within(repos[name], path)}
            if len(matches) != 1:
                raise Refused("read needs the exact repo field or a path naming one allowed repo")
            args = dict(args, repo=matches.pop())
        repo = self._repo(args)
        root = f"/repos/{repo}"
        if not self._read_within(repo, path):
            raise Refused(f"reads stay inside {root}, or search its issues with repo:{repo} in the query")
        self._check(self.rules.admin_call(bot, "GET", path))
        if "inventory_page" in args:
            return self._inventory(repo, path, args["inventory_page"])
        repos = self.policy.data["repos"]
        if repo in (repos["app"], repos["fork"]) and path == f"{root}/actions/permissions":
            if bot != "magpie":
                raise Refused("only Magpie may read the repository Actions settings")
            if self.magpie_actions is None:
                raise Refused("Magpie's read-only GitHub Actions settings App is not available")
            body = self.magpie_actions.get(MAGPIE_ACTIONS_APP, repo, path, permissions=ACTION_SETTINGS_READ)
            return {"body": body}
        body = self.gh.get(self.policy.reader_for(repo), repo, path)
        pick = _lines_wanted(args)
        if isinstance(body, str):
            return _text_reply(body, *pick)
        if isinstance(body, dict) and isinstance(body.get("files"), dict):
            # An artifact's zip, as its files: each text file is cut the same way.
            files = {name: (_text_reply(text, *pick) if isinstance(text, str) and not text.startswith("(binary, ")
                            else {"body": text}) for name, text in body["files"].items()}
            return {"body": {"files": {n: f["body"] for n, f in files.items()}},
                    "cut": {n: f["cut"] for n, f in files.items() if f.get("cut")}}
        return {"body": _lean(body)}

    def _inventory(self, repo: str, path: str, page: int) -> dict:
        """One page of the ordinary repo reader's PR list or issue search."""
        if type(page) is not int or not 1 <= page <= 2**31 - 1:
            raise Refused("inventory_page is a positive whole page number")
        parts = urllib.parse.urlsplit(path)
        params = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
        search = parts.path == "/search/issues"
        if not search and (parts.path != f"/repos/{repo}/pulls" or params.get("state", ["open"]) != ["open"]):
            raise Refused("inventory_page is for the open pull request list or a repo-qualified issue search")
        if "page" in params or "per_page" in params:
            raise Refused("inventory_page supplies page and per_page; omit them from the path")
        params.update(page=[page], per_page=[INVENTORY_SIZE])
        request = parts.path + "?" + urllib.parse.urlencode(params, doseq=True)
        raw = self.gh.get(self.policy.reader_for(repo), repo, request)
        rows = raw.get("items") if search and isinstance(raw, dict) else raw
        if not isinstance(rows, list) or len(rows) > INVENTORY_SIZE:
            raise Refused("GitHub returned an unreadable inventory page")
        more = len(rows) == INVENTORY_SIZE
        if search:
            total = raw.get("total_count") if isinstance(raw, dict) else None
            if type(total) is not int or not 0 <= total <= 1000 or raw.get("incomplete_results") is not False:
                raise Refused("GitHub could not certify the complete search; narrow the search and retry")
            remaining = max(0, total - (page - 1) * INVENTORY_SIZE)
            if len(rows) != min(remaining, INVENTORY_SIZE):
                raise Refused("the search count and page disagree; restart the inventory")
            more = remaining > len(rows)
        items = []
        for row in rows:
            if not isinstance(row, dict) or type(row.get("number")) is not int or not 0 < row["number"] <= 2**53 - 1:
                raise Refused("GitHub returned an inventory row without a valid issue or pull request number")
            number = row["number"]
            item = {"number": number, "kind": "pr" if not search or "pull_request" in row else "issue",
                    "title": row.get("title"), "author": (row.get("user") or {}).get("login")}
            if not search:
                head = row.get("head") or {}
                item.update(head=head.get("ref"), head_sha=head.get("sha"), draft=row.get("draft"),
                            auto_merge=row["auto_merge"] is not None if "auto_merge" in row else None)
            if len(json.dumps(item)) > INVENTORY_ROW_CHARS:
                # Keep the fields that identify a worker's PR when just its display title is long.
                item["title"] = (item["title"] or "")[:24]
                item["title_shortened"] = True
                if len(json.dumps(item)) > INVENTORY_ROW_CHARS:
                    del item["title"]
                    if len(json.dumps(item)) > INVENTORY_ROW_CHARS:
                        item = {"number": number, "kind": item["kind"], "detail_required": True}
            items.append(item)
        return {"body": items, "next_page": page + 1 if more else None}

    def _read_within(self, repo: str, path: str) -> bool:
        root = f"/repos/{repo}"
        return ".." not in path and (path == root or path.startswith((root + "/", root + "?"))
                                     or (path.startswith("/search/issues?") and self._search_in(repo, path)))

    def board(self, caller: str, args: dict) -> dict:
        """The board's open issues in do-order, for any Bot: each one's repo,
        number, title, Status, Order, labels and assignees, read from the org
        project through the workers' App (organization projects read).
        eligible keeps only what a Bot may pick (the guide, section 3): Todo,
        no claim label, assigned to nobody or to Patrick, not hands off, and
        not waiting on an open issue by its newest comment (waiting lists the
        ones passed over for that).
        limit (at most 100) bounds what comes back; the read itself is whole,
        so the order is the board's. areas keeps only issues with one of
        those `area:` labels, and not_areas leaves out any with one, so a
        worker's field is read across the whole board: until 9 Nov 2026 a
        pick read the first 100 eligible issues of every field, found none
        of Wisp's (Gamemode, Engine, In-game) there, and Wisp sat idle with
        181 open in its field. Bramble's private grouped wake read shares
        one complete snapshot across at most six selectors, failing closed
        on incomplete source data. Exact receipt tasks may be excluded from
        that read for outcome review; legacy reads are unchanged."""
        bot = self._bot(args)
        if args.get("next_issue") is True:
            if self.policy.is_router(bot):
                raise Refused("only specialists have a preselected next issue")
            off = self.ask("bots_switched", {})["bots"][bot]
            if off["off"]:
                return {"next_issue": None, "why": f"{off['says']}: finish and hand back what you have, and take no new issue"}
            return {"next_issue": self.next_issues.for_worker(bot)}
        cfg = self.policy.data["board"]
        limit = max(1, min(int(args.get("limit") or 20), 100))
        eligible = bool(args.get("eligible"))
        areas, not_areas = (self._areas(args, k) for k in ("areas", "not_areas"))
        groups = args.get("groups")
        excluded_issues = args.get("excluded_issues", [])
        excluded_refs = set()
        recent = {}
        allowed_repos = {self.policy.data["repos"]["app"], self.policy.data["repos"]["fork"]}

        def valid_refs(refs):
            return isinstance(refs, list) and all(
                isinstance(i, dict) and set(i) == {"repo", "number"}
                and isinstance(i["repo"], str) and i["repo"] in allowed_repos
                and type(i["number"]) is int and 0 < i["number"] <= 9999999999 for i in refs)

        if "excluded_issues" in args:
            if groups is None or not valid_refs(excluded_issues):
                raise Refused("excluded_issues contains exact receipt task references for a grouped read")
            excluded_refs = {(i["repo"], i["number"]) for i in excluded_issues}
        if groups is not None:
            if not self.policy.is_router(bot) or not eligible:
                raise Refused("only Bramble's wake check groups eligible board reads")
            if not isinstance(groups, dict) or not 1 <= len(groups) <= 6:
                raise Refused("groups names at most six area selectors")
            for name, selector in groups.items():
                if (not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z_]{0,31}", name)
                        or not isinstance(selector, dict) or set(selector) - {"areas", "not_areas", "recent_candidates"}):
                    raise Refused("each group names its areas or not_areas")
                refs = selector.get("recent_candidates", [])
                if not valid_refs(refs) or len(refs) > 24:
                    raise Refused("recent_candidates contains at most 24 exact issues for this group")
                recent[name] = {(i["repo"], i["number"]) for i in refs}
            selectors = {name: (self._areas(g, "areas"), self._areas(g, "not_areas")) for name, g in groups.items()}
        else:
            selectors = {"": (areas, not_areas)}
        repo = self.policy.data["repos"]["app"]
        items, after, cursors = [], None, set()
        while True:
            if groups is not None and len(cursors) >= 200:
                raise Refused("the grouped board snapshot exceeded its bounded page count")
            data = self.gh.graphql("workers", repo, BOARD_READ, BOARD_QUERY,
                                   {"org": cfg["org"], "number": int(cfg["number"]), "after": after,
                                    "status": cfg["status_field"], "order": cfg["order_field"]})
            if groups is not None:
                organization = data.get("organization") if isinstance(data, dict) else None
                project = organization.get("projectV2") if isinstance(organization, dict) else None
                page = project.get("items") if isinstance(project, dict) else None
                info = page.get("pageInfo") if isinstance(page, dict) else None
                nodes = page.get("nodes") if isinstance(page, dict) else None
                if (not isinstance(nodes, list) or len(nodes) > 100 or any(not isinstance(n, dict) for n in nodes)
                        or not isinstance(info, dict) or not isinstance(info.get("hasNextPage"), bool)):
                    raise Refused("the grouped board snapshot is unavailable or malformed")
                nodes = [n for n in nodes if n.get("type") != "REDACTED"]
                if any(not isinstance(n.get("content"), dict) or not isinstance(n["content"].get("__typename"), str)
                       for n in nodes):
                    raise Refused("a grouped board node is unavailable or malformed")
                if info["hasNextPage"]:
                    cursor = info.get("endCursor")
                    if (not page["nodes"] or not isinstance(cursor, str) or not cursor or cursor == after
                            or cursor in cursors or len(cursors) >= 200):
                        raise Refused("the grouped board snapshot did not advance")
                    cursors.add(cursor)
                page = dict(page, nodes=nodes)
            else:
                page = ((data.get("organization") or {}).get("projectV2") or {}).get("items") or {}
            items.extend(page.get("nodes") or [])
            more = (page.get("pageInfo") or {}).get("hasNextPage")
            if groups is not None and more and len(items) >= 20000:
                raise Refused("the bounded board snapshot is incomplete; no no-work conclusion was made")
            if not more or len(items) >= 20000:
                break
            after = page["pageInfo"]["endCursor"]
        prefix = self.policy.data["claims"]["prefix"]
        people = set(self.policy.data["hands_off"]["people"])
        lane_labels = set(self.policy.data["hands_off"]["lanes"]["labels"])
        patrick = self.policy.data["decisions"]["answered_by"]
        out, area_sets, closed_exclusions = [], {}, set()
        for node in items:
            c = node.get("content") or {}
            if groups is not None and c.get("__typename") == "Issue":
                repository = c.get("repository")
                if not isinstance(repository, dict) or not isinstance(repository.get("nameWithOwner"), str):
                    raise Refused("the grouped board repository metadata is incomplete")
                if repository["nameWithOwner"] not in {repo, self.policy.data["repos"]["fork"]}:
                    continue
                if c.get("state") not in ("OPEN", "CLOSED"):
                    raise Refused("the grouped board issue state is unavailable")
                number = c.get("number")
                if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
                    raise Refused("the grouped board issue number is unavailable")
                if c["state"] == "CLOSED" and (repository["nameWithOwner"], number) in excluded_refs:
                    closed_exclusions.add((repository["nameWithOwner"], number))
            if c.get("__typename") != "Issue" or c.get("state") != "OPEN":
                continue
            if groups is not None:
                repository = c.get("repository")
                if not isinstance(repository, dict) or not isinstance(repository.get("nameWithOwner"), str):
                    raise Refused("the grouped board repository metadata is incomplete")
                if repository["nameWithOwner"] not in {repo, self.policy.data["repos"]["fork"]}:
                    continue
                if "status" not in node:
                    raise Refused("the grouped board status field is missing")
                status = node["status"]
                # GitHub's nullable fieldValueByName is unset on some
                # legitimate items. They are not Todo, rather than an outage.
                if status is not None and (not isinstance(status, dict) or not isinstance(status.get("name"), str)):
                    raise Refused("the grouped board status metadata is malformed")
                if status is None or status["name"] != "Todo":
                    continue
                if ("author" not in c or (c["author"] is not None
                        and (not isinstance(c["author"], dict)
                             or not isinstance(c["author"].get("login"), str) or not c["author"]["login"]))):
                    raise Refused("the grouped board author metadata is incomplete")
                for container, field in (("labels", "name"), ("assignees", "login")):
                    raw = c.get(container)
                    values = raw.get("nodes") if isinstance(raw, dict) else None
                    if (not isinstance(values, list) or any(not isinstance(v, dict)
                            or not isinstance(v.get(field), str) for v in values)):
                        raise Refused("the grouped board eligibility metadata is incomplete")
                if (not isinstance(c.get("repository"), dict)
                        or not isinstance(c["repository"].get("nameWithOwner"), str)
                        or not isinstance(c.get("number"), int) or isinstance(c["number"], bool)
                        or c["number"] <= 0):
                    raise Refused("the grouped board issue metadata is incomplete")
            labels = [l["name"] for l in (c.get("labels") or {}).get("nodes") or []]
            assignees = [a["login"] for a in (c.get("assignees") or {}).get("nodes") or []]
            row = {"repo": (c.get("repository") or {}).get("nameWithOwner"), "number": c.get("number"),
                   "title": c.get("title"), "author": (c.get("author") or {}).get("login"),
                   "status": (node.get("status") or {}).get("name"),
                   "order": (node.get("order") or {}).get("number"),
                   "labels": labels, "assignees": assignees}
            if groups is not None and row["repo"] not in {repo, self.policy.data["repos"]["fork"]}:
                continue
            if (row["repo"], row["number"]) in excluded_refs:
                continue
            if eligible and (row["status"] != "Todo" or any(l.startswith(prefix) for l in labels)
                             or set(labels) & lane_labels or row["author"] in people
                             or set(assignees) & people or set(assignees) - {patrick}):
                continue
            out.append(row)
            area_sets[(row["repo"], row["number"])] = {l[6:] for l in labels if l.startswith("area: ")}
        out.sort(key=lambda r: (r["order"] is None, r["order"] or 0, r["number"]))
        # An issue whose wait names an open issue is not
        # eligible, read as label reads it when a claim is asked for (Ops
        # #300, #312: on 11 and 12 Nov 2026 #4507, #4518, #4536 and Magpie's
        # field headed eligible while label refused every claim, and each was
        # picked, briefed and re-measured again). Read in do-order until limit
        # are found, so a pick costs one comments read per issue it passes.
        reads = set(self.policy.data["repos"].values())
        dependencies, results = {}, {}
        for name, (mine, excluded) in selectors.items():
            selected = [row for row in out if (not mine or mine & area_sets[(row["repo"], row["number"])])
                        and not excluded & area_sets[(row["repo"], row["number"])]]
            previously_checked = recent.get(name, set())
            if previously_checked:
                selected.sort(key=lambda row: (row["repo"], row["number"]) in previously_checked)
            if not eligible:
                results[name] = {"open": len(selected), "issues": selected[:limit]}
                continue
            picks, waiting = [], []
            for row in selected:
                if len(picks) >= limit:
                    break
                if picks and previously_checked and (row["repo"], row["number"]) in previously_checked:
                    # A partially filled fresh batch still gets its own pass.
                    if (picks[0]["repo"], picks[0]["number"]) not in previously_checked:
                        break
                if row["repo"] in reads:
                    key = (row["repo"], row["number"])
                    if key not in dependencies:
                        try:
                            dependencies[key] = self._waits_on(*key)
                        except Refused as e:
                            if groups is not None:
                                raise  # refusal is not verified no-work
                            dependencies[key] = str(e)
                    if dependencies[key]:
                        waiting.append({"repo": row["repo"], "number": row["number"], "waits_on": dependencies[key]})
                        continue
                picks.append(row)
            results[name] = {"open": len(selected) - len(waiting), "issues": picks, "waiting": waiting}
        return {"groups": results, "closed_exclusions": [{"repo": r, "number": n}
                                                         for r, n in sorted(closed_exclusions)]} \
            if groups is not None else results[""]

    @staticmethod
    def _areas(args: dict, key: str) -> set[str]:
        """An areas list: area names as the `area:` labels carry them, without the prefix."""
        got = args.get(key) or []
        if isinstance(got, str) or not isinstance(got, list) or not all(isinstance(a, str) and a.strip() for a in got):
            raise Refused(f"{key} is a list of area names, e.g. [\"Gamemode\", \"Engine\"]")
        return {a.strip().removeprefix("area: ") for a in got}

    @staticmethod
    def _search_in(repo: str, path: str) -> bool:
        """A search of issues and pull requests in this one repo: the query
        names repo:<repo> and no other repo, owner or org. Before filing, a Bot
        looks for the same problem in open and closed issues (the guide,
        sections 2 and 4); until 9 Nov 2026 only a repo's own paths could be
        read, so the one way to look was paging through a thousand open
        issues, and Bramble filed #5580 and #5585 for a failure #5547 held."""
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query).get("q", [])
        if len(query) != 1:
            return False
        scopes = [t.lower() for t in query[0].split() if re.match(r"(?i)-?(repo|org|user|owner):", t)]
        return scopes == [f"repo:{repo}".lower()]

    def refused(self, caller: str, args: dict) -> dict:
        """Any other write a Bot asks for: named, and refused with the rule's reason."""
        bot = self._bot(args)
        v = self.rules.admin_call(bot, str(args.get("method") or "POST"), str(args.get("path") or ""))
        raise Refused(v.reason)

    def ledger_event(self, caller: str, args: dict) -> dict:
        bot = self._bot(args)
        if not self.policy.is_router(bot):
            raise Refused("only Bramble keeps the Dev ledger")
        return self.ask("ledger_event", {k: args.get(k) for k in ("repo", "issue", "event", "release", "note")})

    # Every op that changes something on GitHub.
    WRITES = ("push", "open_pr", "edit_pr", "open_issue", "comment", "label", "claim_labels", "merge", "close_pr",
              "close_issue", "delete_branch", "start_run", "hand_over")

    def _executor_only(self, name: str, op: Callable[[str, dict], dict]) -> Callable[[str, dict], dict]:
        """One executor at a time (plan phases 4 and 5): until the cutover the
        Bots read and plan only, and Patrick's Hermes is the one executor.
        Read from the policy at each call, so nothing a Bot asks can change it."""
        def guarded(caller: str, args: dict) -> dict:
            who = self.policy.data["executor"]
            if who != "bramble":
                raise Refused(f"{name} is refused: until the cutover the Bots read and plan only, and {who} "
                              f"is the one executor (policy.yaml executor; Patrick sets it to bramble at the cutover)")
            return op(caller, args)
        return guarded

    def ops(self) -> dict:
        gw = self.policy.data["brokers"]["users"]["gateway"]
        names = ("base", "push", "open_pr", "edit_pr", "open_issue", "comment", "label", "claim_labels", "merge", "close_pr",
                 "close_issue", "delete_branch", "start_run", "hand_over", "read", "run_output", "board", "refused", "ledger_event")
        ops = {n: (self._executor_only(n, getattr(self, n)) if n in self.WRITES else getattr(self, n), {gw}) for n in names}
        ops["open_claim_question"] = (self.open_claim_question, {gw})
        # Bramble's sweep asks for it, and so does root's tw-held every two minutes (held_queue.py).
        ops["held"] = (self.held, {gw, "root"})
        # The VM's own install results (vm_report.py, ThornswoodRP/Thornswood#5564):
        # root's follower alone, never a Bot.
        from .vm_report import VmReport
        ops["vm_install"] = (VmReport(self.policy, self.gh).install, {"root"})
        # Each Bot's scheduled jobs, from the owed-wake check in Bramble's profile (jobs_report.py): the
        # gateway user's, never a Bot's tool.
        from .jobs_report import JobsRecord
        ops["jobs_record"] = (JobsRecord(self.policy, self.gh).record, {gw})
        # The hourly sweep's questions (tw-sweep): root's alone.
        for name in ("branches", "closed_issues", "published_objects"):
            ops[name] = (getattr(self, name), {"root"})
        return ops

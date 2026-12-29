"""A GitHub for tw-git's tests: REST answers from memory, branches from real
bare repositories on disk (reached as file:// remotes). Nothing here talks to
the network, and no key is read: tokens are made up and the JWT signer is a
stub.
"""

from __future__ import annotations

import base64
import json
import re
import subprocess
import tempfile
import urllib.parse
from pathlib import Path

from thornswood_brokers.github_api import API, Response

GIT_ENV_CONFIG = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "init.defaultBranch=main",
                  "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null"]


def git(cwd, *args) -> str:
    r = subprocess.run(["git", *GIT_ENV_CONFIG, "-C", str(cwd), *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr}")
    return r.stdout.strip()


class Lost(Exception):
    """The connection dropped after GitHub did the write."""


DEFAULT_LABELS = ("bug", "documentation", "duplicate", "enhancement", "good first issue", "help wanted",
                  "invalid", "question", "wontfix")


class FakeGitHub:
    def __init__(self, root: Path | None = None):
        self.root = Path(root or tempfile.mkdtemp())
        self.remotes = self.root / "remotes"
        self.prs: dict[tuple[str, int], dict] = {}
        self.pr_files: dict[tuple[str, int], list[str]] = {}
        self.pr_commits: dict[tuple[str, int], list[dict]] = {}
        self.check_runs: dict[tuple[str, str], list[dict]] = {}
        self.issues: dict[tuple[str, int], dict] = {}
        self.comments: dict[tuple[str, int], list[dict]] = {}
        self.contents: dict[tuple[str, str, str], bytes] = {}
        self.runs: list[dict] = []
        # How many reads of a workflow's runs leave out the newest dispatch:
        # GitHub lists a dispatched run some seconds after the dispatch.
        self.runs_listed_late = 0
        # A run's jobs by run id, and a job's log by job id (#265).
        self.run_jobs: dict[int, list[dict]] = {}
        self.job_logs: dict[int, str] = {}
        self.texts: dict[str, object] = {}   # path -> a text answer, as a job's log
        self.board_items: list[dict] = []   # the org project's items, as GraphQL gives them
        self.repo_labels: dict[tuple[str, str], dict] = {}   # (repo, lower-case name) -> label
        self.calls: list[tuple[str, str, dict | None]] = []
        self.tokens: list[dict] = []
        self.token_permissions: dict[str, dict] = {}   # token -> the permissions it was minted with
        self.lose_answer: set[str] = set()   # "METHOD path" whose answer is lost after the write
        self.refuse: dict[str, tuple[int, str]] = {}
        self.merge_queues: set[tuple[str, str]] = set()   # (repo, branch) with a merge queue
        self.open_state_reads: list[tuple[str, str]] = []   # tw_git held's one read of every open PR's queue state
        self.queued: list[tuple[str, int, str]] = []       # (repo, number, head) put in a queue
        self.timelines: dict[tuple[str, int], list[dict]] = {}   # an issue's or pull request's timeline events
        self.branch_moved: dict[tuple[str, str], str] = {}       # (repo, branch) -> when it last moved (its activity)
        self.branch_at: dict[tuple[str, str], str] = {}          # (repo, branch) -> the commit it is at
        self.branch_committed: dict[tuple[str, str], str] = {}   # (repo, branch) -> its head commit's own date, if not that
        # (repo, branch) -> the status checks the branch's rules require
        self.branch_rules: dict[tuple[str, str], list[str]] = {}
        self.auto_merged: list[tuple[str, int, str, str | None]] = []  # (repo, number, head, method) put on auto-merge
        self.auto_merge_off: list[tuple[str, int, str]] = []  # (repo, number, head) taken off auto-merge
        self.refuse_auto_merge_off = False
        self.dequeued: list[tuple[str, int, str]] = []  # (repo, number, head) taken out of the merge queue
        self.drafted: list[tuple[str, int, bool]] = []  # (repo, number, draft) after a ready or draft mutation
        self.refuse_dequeue = False
        self.refuse_queue_order = False
        self.queue_method: dict[str, str] = {}
        self.pushes: dict[tuple[str, str], list[dict]] = {}  # a branch's pushes, newest first
        self.queue_runs: list[dict] = []             # the merge queue's workflow runs
        self.annotations: dict[int, list[dict]] = {}  # a check run's annotations
        # Each enqueue GitHub refused because the pull request conflicts with its base.
        self.refused_queue: list[tuple[str, int, str]] = []
        # Where each App's installation is, as on GitHub (policy github_apps.<app>.repos):
        # a token asked for any other repository gets GitHub's 422, as the VM's install
        # reports did after the workers' App came off Ops (8 Nov 2026).
        self.installed: dict[str, set[str]] = {
            "177392923": {"Thornswood", "skymp", "Thornswood-Ops"},
            "177393064": {"Thornswood", "skymp"},
        }
        self._next_id = 1000

    # Repositories on disk

    def remote(self, repo: str) -> Path:
        return self.remotes / repo

    def make_repo(self, repo: str, base: str = "main", files: dict[str, str] | None = None) -> Path:
        path = self.remote(repo)
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", "--bare", "-b", base, str(path)], check=True)
        work = Path(tempfile.mkdtemp())
        subprocess.run(["git", "init", "-q", "-b", base, str(work)], check=True)
        for name, text in (files or {"README.md": "Thornswood\n"}).items():
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_text(text)
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", "start")
        git(work, "push", "-q", str(path), f"HEAD:refs/heads/{base}")
        return path

    def ref(self, repo: str, branch: str) -> str | None:
        r = subprocess.run(["git", "-C", str(self.remote(repo)), "rev-parse", "-q", "--verify", f"refs/heads/{branch}"],
                           capture_output=True, text=True)
        return r.stdout.strip() if r.returncode == 0 else None

    # State helpers for tests

    def add_pr(self, repo: str, number: int, *, head_ref: str, head_sha: str, base: str = "main",
               files: list[str], author: str = "thornswood-workers[bot]", draft: bool = False) -> None:
        self.prs[(repo, number)] = {
            "number": number, "html_url": f"https://github.com/{repo}/pull/{number}",
            "head": {"ref": head_ref, "sha": head_sha, "repo": {"full_name": repo}},
            "base": {"ref": base}, "user": {"login": author}, "labels": [], "draft": draft,
            "merged": False, "merge_commit_sha": None, "changed_files": len(files), "state": "open",
            "title": "t", "body": "b"}
        self.pr_files[(repo, number)] = list(files)
        self.issues[(repo, number)] = {"number": number, "user": {"login": author}, "assignees": [], "labels": [],
                                       "state": "open", "pull_request": {"url": "x"}}

    def add_check(self, repo: str, sha: str, name: str, conclusion: str = "success",
                  status: str = "completed", app: str = "github-actions") -> None:
        self._next_id += 1
        self.check_runs.setdefault((repo, sha), []).append(
            {"id": self._next_id, "name": name, "head_sha": sha, "status": status,
             "conclusion": conclusion if status == "completed" else None, "app": {"slug": app}})

    def add_issue(self, repo: str, number: int, *, author: str = "EvilPatrick06", labels: list[str] = (),
                  assignees: list[str] = ()) -> None:
        self.issues[(repo, number)] = {"number": number, "user": {"login": author},
                                       "assignees": [{"login": a} for a in assignees],
                                       "labels": [{"name": l} for l in labels], "state": "open"}

    def writes(self, method: str | None = None, contains: str = "") -> list:
        return [c for c in self.calls if c[0] != "GET" and (method is None or c[0] == method) and contains in c[1]]

    # The transport

    def __call__(self, method: str, url: str, headers: dict, data: bytes | None) -> Response:
        assert url.startswith(API), url
        parsed = urllib.parse.urlsplit(url[len(API):])
        path = parsed.path
        query = dict(urllib.parse.parse_qsl(parsed.query))
        body = json.loads(data) if data else None
        self.calls.append((method, path, body))
        key = f"{method} {path}"
        if key in self.refuse:
            status, msg = self.refuse[key]
            return Response(status, {"message": msg}, {})
        if path.startswith("/app/installations/"):
            assert headers["Authorization"].startswith("Bearer ")
            reach = self.installed.get(path.split("/")[3])
            if reach is not None and not set((body or {}).get("repositories") or []) <= reach:
                return Response(422, {"message": "There is at least one repository that does not exist or is "
                                                 "not accessible to the parent installation."}, {})
            self.tokens.append({"installation": path.split("/")[3], **body})
            self.token_permissions[f"tok-{len(self.tokens)}"] = dict(body.get("permissions") or {})
            return Response(201, {"token": f"tok-{len(self.tokens)}", "expires_at": "x"}, {})
        assert headers["Authorization"].startswith("token tok-"), headers
        token = headers["Authorization"][len("token "):]
        # Who writes: the App whose installation the token was minted for.
        self.app_login = {"177392923": "thornswood-bramble[bot]", "177393064": "thornswood-workers[bot]"}.get(
            self.tokens[int(token.split("-")[1]) - 1]["installation"], "someone")
        refused = self._pr_write_refused(method, path, token) or self._workflow_merge_refused(method, path, body, token)
        if refused:
            return refused
        if method == "GET" and path in self.texts:  # a job's log, read as text
            return Response(200, self.texts[path], {})
        if path == "/search/issues":
            resp = self._search(query.get("q", ""))
        else:
            resp = self._graphql(body) if path == "/graphql" else self._route(method, path, query, body)
        if key in self.lose_answer:
            self.lose_answer.discard(key)
            raise Lost(f"connection reset after {key}")
        return resp

    def _search(self, q: str) -> Response:
        """Issues whose repo the query names and whose title holds every plain word."""
        terms = q.split()
        repos = [t.split(":", 1)[1] for t in terms if t.lower().startswith("repo:")]
        words = [t.lower() for t in terms if ":" not in t]
        items = [dict(i, repository_url=f"{API}/repos/{r}") for (r, _), i in self.issues.items()
                 if r in repos and all(w in str(i.get("title", "")).lower() for w in words)]
        return Response(200, {"total_count": len(items), "items": items}, {})

    def _workflow_merge_refused(self, method: str, path: str, body, token: str) -> Response | None:
        """GitHub's rule for merging a change to a workflow file, measured on
        Thornswood #5916 and #5923 (12 Nov 2026, Ops #313): an App token
        without workflows write is refused, for auto-merge, the queue and a
        direct merge alike."""
        if self.token_permissions.get(token, {}).get("workflows") == "write":
            return None
        repo = number = None
        if path == "/graphql" and isinstance(body, dict) and any(
                m in body.get("query", "") for m in ("enablePullRequestAutoMerge", "enqueuePullRequest(")):
            repo, number = body["variables"]["pr"].split("#")
        else:
            m = re.match(r"^/repos/([^/]+/[^/]+)/pulls/(\d+)/merge$", path)
            if method == "PUT" and m:
                repo, number = m.group(1), m.group(2)
        if repo is None:
            return None
        files = self.pr_files.get((repo, int(number)), [])
        wf = next((f for f in files if f.startswith(".github/workflows/")), None)
        if wf is None:
            return None
        msg = f"refusing to allow a GitHub App to create or update workflow `{wf}` without `workflows` permission"
        if path == "/graphql":
            return Response(200, {"errors": [{"message": msg}]}, {})
        return Response(422, {"message": msg}, {})

    def _pr_write_refused(self, method: str, path: str, token: str) -> Response | None:
        """GitHub's rule for a label or a comment on a pull request through the
        issues API: the token needs pull_requests write, and issues write alone
        is answered 403 (measured with Actions tokens on Thornswood-Ops #220,
        2 Nov 2026: issues write labelled an issue, 200, and was refused on a
        pull request, 403, for a label and a comment alike; pull_requests write
        labelled the pull request, 200)."""
        m = re.match(r"^/repos/([^/]+/[^/]+)/issues/(\d+)/(labels|comments)(/|$)", path)
        if method not in ("POST", "DELETE", "PUT") or not m:
            return None
        issue = self.issues.get((m.group(1), int(m.group(2))))
        if not issue or not issue.get("pull_request"):
            return None
        if self.token_permissions.get(token, {}).get("pull_requests") != "write":
            return Response(403, {"message": "Resource not accessible by integration"}, {})
        return None

    def _graphql(self, body) -> Response:
        """The GraphQL shapes tw-git sends: the queue state, the enqueue and auto-merge."""
        q, v = body["query"], body["variables"]
        if "projectV2" in q:
            start = int(v.get("after") or 0)
            page = self.board_items[start:start + 100]
            more = start + 100 < len(self.board_items)
            return Response(200, {"data": {"organization": {"projectV2": {"items": {
                "pageInfo": {"hasNextPage": more, "endCursor": str(start + 100) if more else None},
                "nodes": page}}}}}, {})
        if "enablePullRequestAutoMerge" in q:
            repo, number = v["pr"].split("#")
            pr = self.prs[(repo, int(number))]
            if pr["head"]["sha"] != v["head"]:
                return Response(200, {"errors": [{"message": "Expected head oid does not match"}]}, {})
            if pr["merged"]:
                return Response(200, {"errors": [{"message": "Pull request is already merged"}]}, {})
            pr["auto_merge"] = {"enabled_at": "2099-01-01T00:00:00Z", "merge_method": v.get("method")}
            self.auto_merged.append((repo, int(number), v["head"], v.get("method")))
            if "auto_merge" in self.lose_answer:
                self.lose_answer.discard("auto_merge")
                raise Lost("connection reset after auto-merge was turned on")
            return Response(200, {"data": {"enablePullRequestAutoMerge": {"pullRequest": {
                "autoMergeRequest": {"enabledAt": "2099-01-01T00:00:00Z"}}}}}, {})
        if "dequeuePullRequest" in q:
            repo, number = v["pr"].split("#")
            pr = self.prs[(repo, int(number))]
            if not pr.get("in_queue"):
                return Response(200, {"errors": [{"message": "Pull request is not in the merge queue"}]}, {})
            if self.refuse_dequeue:
                return Response(200, {"errors": [{"message": "Resource not accessible by integration"}]}, {})
            pr["in_queue"] = False
            self.dequeued.append((repo, int(number), pr["head"]["sha"]))
            return Response(200, {"data": {"dequeuePullRequest": {"mergeQueueEntry": {"id": "MQE"}}}}, {})
        if "markPullRequestReadyForReview" in q or "convertPullRequestToDraft" in q:
            repo, number = v["pr"].split("#")
            pr = self.prs[(repo, int(number))]
            pr["draft"] = "convertPullRequestToDraft" in q
            self.drafted.append((repo, int(number), pr["draft"]))
            name = "convertPullRequestToDraft" if pr["draft"] else "markPullRequestReadyForReview"
            return Response(200, {"data": {name: {"pullRequest": {"isDraft": pr["draft"]}}}}, {})
        if "disablePullRequestAutoMerge" in q:
            repo, number = v["pr"].split("#")
            pr = self.prs[(repo, int(number))]
            if self.refuse_auto_merge_off:
                return Response(200, {"errors": [{"message": "Resource not accessible by integration"}]}, {})
            pr["auto_merge"] = None
            self.auto_merge_off.append((repo, int(number), pr["head"]["sha"]))
            return Response(200, {"data": {"disablePullRequestAutoMerge": {"pullRequest": {"autoMergeRequest": None}}}}, {})
        if "enqueuePullRequest" in q:
            repo, number = v["pr"].split("#")
            pr = self.prs[(repo, int(number))]
            if not any(r == repo and b == pr["base"]["ref"] for r, b in self.merge_queues):
                return Response(200, {"errors": [{"message": "Pull request's base branch has no merge queue"}]}, {})
            if pr["head"]["sha"] != v["head"]:
                return Response(200, {"errors": [{"message": "Expected head oid does not match"}]}, {})
            if pr.get("in_queue") or pr["merged"]:
                return Response(200, {"errors": [{"message": "Pull request is already queued or merged"}]}, {})
            if pr.get("conflicts"):
                self.refused_queue.append((repo, int(number), v["head"]))
                return Response(200, {"errors": [{"message": "Pull request Pull request has merge conflicts"}]}, {})
            pr["in_queue"] = True
            self.queued.append((repo, int(number), v["head"]))
            if "enqueue" in self.lose_answer:
                self.lose_answer.discard("enqueue")
                raise Lost("connection reset after the enqueue")
            return Response(200, {"data": {"enqueuePullRequest": {"mergeQueueEntry": {"id": "MQE", "position": 1}}}}, {})
        if "entries(" in q:
            # The merge queue in its own order.
            repo = f"{v['owner']}/{v['name']}"
            if (repo, v["branch"]) not in self.merge_queues:
                return Response(200, {"data": {"repository": {"ref": None, "mergeQueue": None}}}, {})
            if self.refuse_queue_order or "configuration" in q:
                # GitHub refuses mergeQueue.configuration to Bramble's App with
                # its read permissions and gives it the entries (22 Dec 2026).
                return Response(200, {"errors": [{"message": "Resource not accessible by integration"}]}, {})
            line = [p for (r, _), p in self.prs.items() if r == repo and p.get("in_queue") and p["base"]["ref"] == v["branch"]]
            line.sort(key=lambda p: (p.get("position", p["number"])))
            return Response(200, {"data": {"repository": {
                "ref": {"target": {"oid": self.ref(repo, v["branch"])}},
                "mergeQueue": {"entries": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [{"position": i, "pullRequest": {"number": p["number"], "headRefOid": p["head"]["sha"],
                                                              "headRefName": p["head"]["ref"]}}
                              for i, p in enumerate(line, 1)][::-1]}}}}}, {})
        if "pullRequests(" in q:
            # Every open pull request on one base, a hundred a page.
            repo = f"{v['owner']}/{v['name']}"
            self.open_state_reads.append((repo, v["branch"]))
            open_prs = sorted((p for (r, _), p in self.prs.items() if r == repo and p["state"] == "open"
                               and not p["merged"] and p["base"]["ref"] == v["branch"]), key=lambda p: p["number"])
            start = int(v.get("after") or 0)
            page = open_prs[start:start + 100]
            more = start + 100 < len(open_prs)
            return Response(200, {"data": {"repository": {
                "mergeQueue": {"id": f"MQ:{repo}"} if (repo, v["branch"]) in self.merge_queues else None,
                "pullRequests": {"pageInfo": {"hasNextPage": more, "endCursor": str(start + 100) if more else None},
                                 "nodes": [{"number": p["number"], "id": f"{repo}#{p['number']}",
                                            "headRefOid": p["head"]["sha"], "isInMergeQueue": bool(p.get("in_queue")),
                                            "merged": p["merged"],
                                            "autoMergeRequest": ({"enabledAt": p["auto_merge"]["enabled_at"]}
                                                                 if p.get("auto_merge") else None)}
                                           for p in page]}}}}, {})
        repo = f"{v['owner']}/{v['name']}"
        pr = self.prs.get((repo, v["number"]))
        return Response(200, {"data": {"repository": {
            "mergeQueue": {"id": f"MQ:{repo}"} if (repo, v["branch"]) in self.merge_queues else None,
            "pullRequest": None if pr is None else {"id": f"{repo}#{v['number']}", "headRefOid": pr["head"]["sha"],
                                                    "isInMergeQueue": bool(pr.get("in_queue")), "merged": pr["merged"],
                                                    "autoMergeRequest": ({"enabledAt": pr["auto_merge"]["enabled_at"]}
                                                                         if pr.get("auto_merge") else None)}}}}, {})

    def land_queue(self, repo: str, number: int) -> None:
        """The queue's own checks passed: GitHub merges the PR."""
        pr = self.prs[(repo, number)]
        pr.update(in_queue=False, merged=True, state="closed", merge_commit_sha="d" * 40)

    def _route(self, method, path, query, body) -> Response:
        parts = path.strip("/").split("/")
        assert parts[0] == "repos", path
        repo = f"{parts[1]}/{parts[2]}"
        rest = parts[3:]
        page = int(query.get("page", "1"))
        if not rest and method == "GET":
            return Response(200, {"full_name": repo, "default_branch": "main"}, {})
        if rest[:2] == ["rules", "branches"]:
            branch = urllib.parse.unquote("/".join(rest[2:]))
            names = self.branch_rules.get((repo, branch))
            rules = [] if not names or page > 1 else [{"type": "required_status_checks", "parameters": {
                "required_status_checks": [{"context": n, "integration_id": 15368} for n in names]}}]
            if (repo, branch) in self.merge_queues and page == 1:
                rules.append({"type": "merge_queue", "parameters": {
                    "merge_method": self.queue_method.get(repo, "SQUASH")}})
            return Response(200, rules, {})
        if rest[:3] == ["git", "refs", "heads"] and method == "DELETE":
            branch = urllib.parse.unquote("/".join(rest[3:]))
            if not self.ref(repo, branch):
                return Response(422, {"message": "Reference does not exist"}, {})
            subprocess.run(["git", "-C", str(self.remote(repo)), "update-ref", "-d", f"refs/heads/{branch}"], check=True)
            return Response(204, None, {})
        if rest[:3] == ["git", "ref", "heads"]:
            branch = urllib.parse.unquote("/".join(rest[3:]))
            sha = self.ref(repo, branch)
            return Response(200, {"object": {"sha": sha}}, {}) if sha else Response(404, {"message": "Not Found"}, {})
        if rest[0] == "pulls" and len(rest) == 1:
            if method == "GET":
                if "head" not in query:
                    state = query.get("state", "open")
                    listed = [p for (r, _), p in self.prs.items() if r == repo and state in ("all", p["state"])]
                    # A hundred a page, as GitHub answers a list.
                    return Response(200, listed[(page - 1) * 100: page * 100], {})
                head = query.get("head", "").split(":", 1)[-1]
                found = [p for (r, _), p in self.prs.items() if r == repo and p["head"]["ref"] == head]
                return Response(200, found, {})
            n = max([k[1] for k in self.prs if k[0] == repo] + [99]) + 1
            self.add_pr(repo, n, head_ref=body["head"], head_sha=self.ref(repo, body["head"]), base=body["base"], files=[])
            self.prs[(repo, n)].update(title=body["title"], body=body["body"])
            return Response(201, {"number": n}, {})
        if rest[0] == "pulls":
            n = int(rest[1])
            pr = self.prs.get((repo, n))
            if pr is None:
                return Response(404, {"message": "Not Found"}, {})
            if len(rest) == 2 and method == "GET":
                return Response(200, json.loads(json.dumps(pr)), {})
            if len(rest) == 2 and method == "PATCH":
                # GitHub's REST update takes no draft field: it answers 200
                # and the pull request stays as it was (Ops #268).
                pr.update({k: v for k, v in body.items() if k != "draft"})
                return Response(200, pr, {})
            if rest[2] == "commits":
                commits = self.pr_commits.get((repo, n))
                if commits is None:
                    # By default the head commit, made by the Bot whose branch it is
                    # (the files broker's identity), or by the PR's author.
                    bot = pr["head"]["ref"].split("/")[0]
                    login = pr["user"]["login"]
                    if bot in ("bramble", "rift", "sprocket", "echo", "magpie", "wisp"):
                        who, author = {"name": bot, "email": f"{bot}@bots.thornswood.invalid"}, None
                    else:
                        who, author = {"name": login, "email": f"1+{login}@users.noreply.github.com"}, {"login": login}
                    commits = [{"sha": pr["head"]["sha"], "author": author,
                                "commit": {"author": who, "message": "a change"}}]
                return Response(200, commits[(page - 1) * 100: page * 100], {})
            if rest[2] == "files":
                files = self.pr_files[(repo, n)][(page - 1) * 100: page * 100]
                return Response(200, [{"filename": f} for f in files], {})
            if rest[2] == "merge" and method == "PUT":
                if pr["merged"]:
                    return Response(405, {"message": "Pull Request is not mergeable"}, {})
                if body.get("sha") != pr["head"]["sha"]:
                    return Response(409, {"message": "Head branch was modified"}, {})
                pr["merged"] = True
                pr["state"] = "closed"
                pr["merge_commit_sha"] = "c" * 40
                return Response(200, {"merged": True, "sha": "c" * 40}, {})
        if rest[0] == "commits" and len(rest) == 2:
            at = self.branch_moved.get((repo, urllib.parse.unquote(rest[1])))
            if at is None:
                return Response(404, {"message": "Not Found"}, {})
            # A queue merge's commit keeps the time the queue made it, before it landed.
            made = self.branch_committed.get((repo, urllib.parse.unquote(rest[1])), at)
            return Response(200, {"sha": "b" * 40, "commit": {"committer": {"date": made}}}, {})
        if rest[0] == "activity" and len(rest) == 1:
            ref = query.get("ref", "")
            branch = ref.removeprefix("refs/heads/")
            if (repo, branch) in self.pushes:
                return Response(200, self.pushes[(repo, branch)], {})
            for (r, _), pr in self.prs.items():
                if r == repo and pr["head"]["ref"] == branch:
                    # Its opener made the branch at this head, unless the test says otherwise.
                    return Response(200, [{"ref": ref, "after": pr["head"]["sha"], "activity_type": "branch_creation",
                                           "actor": {"login": pr["user"]["login"]}}], {})
            at = self.branch_moved.get((repo, ref.removeprefix("refs/heads/")))
            return Response(200, [] if at is None else [{"ref": ref, "timestamp": at,
                                                          "after": self.branch_at.get((repo, branch), "f" * 40),
                                                          "activity_type": "merge_queue_merge"}], {})
        if rest[0] == "commits" and rest[2] == "check-runs":
            runs = self.check_runs.get((repo, rest[1]), [])
            return Response(200, {"total_count": len(runs), "check_runs": runs[(page - 1) * 100: page * 100]}, {})
        if rest[0] == "contents":
            name = "/".join(rest[1:])
            raw = self.contents.get((repo, query.get("ref", "main"), name))
            if raw is None:
                return Response(404, {"message": "Not Found"}, {})
            return Response(200, {"content": base64.b64encode(raw).decode()}, {})
        if rest[0] == "issues" and len(rest) == 1:
            # The repository's issues: listed by state (open unless asked) and
            # creator, or a new one, opened as the App the token is for.
            if method == "GET":
                state = query.get("state", "open")
                found = [i for (r, _), i in sorted(self.issues.items(), key=lambda kv: -kv[0][1]) if r == repo
                         and (state == "all" or i.get("state", "open") == state)
                         and (not query.get("creator") or i["user"]["login"] == query["creator"])
                         and (not query.get("labels") or query["labels"] in [l["name"] for l in i["labels"]])]
                return Response(200, json.loads(json.dumps(found[(page - 1) * 100: page * 100])), {})
            n = max([k[1] for k in self.issues if k[0] == repo] + [k[1] for k in self.prs if k[0] == repo] + [99]) + 1
            self.issues[(repo, n)] = {"number": n, "user": {"login": self.app_login}, "assignees": [],
                                      "labels": [{"name": l} for l in body.get("labels") or []],
                                      "state": "open", "title": body["title"], "body": body.get("body"),
                                      "html_url": f"https://github.com/{repo}/issues/{n}"}
            return Response(201, json.loads(json.dumps(self.issues[(repo, n)])), {})
        if rest[:2] == ["issues", "comments"] and len(rest) == 3 and method == "PATCH":
            # An edit of a comment, by its id; GitHub lets only its author edit it this way.
            for cs in self.comments.values():
                for c in cs:
                    if c["id"] == int(rest[2]):
                        if (c.get("user") or {}).get("login") not in (None, self.app_login):
                            return Response(403, {"message": "Resource not accessible by integration"}, {})
                        c["body"] = body["body"]
                        return Response(200, c, {})
            return Response(404, {"message": "Not Found"}, {})
        if rest[0] == "issues":
            n = int(rest[1])
            issue = self.issues.get((repo, n))
            if issue is None:
                return Response(404, {"message": "Not Found"}, {})
            if len(rest) == 2:
                if method == "PATCH":
                    issue.update({k: v for k, v in body.items() if k in ("state", "state_reason", "title", "body")})
                return Response(200, issue, {})
            if rest[2] == "timeline":
                return Response(200, self.timelines.get((repo, n), [])[(page - 1) * 100: page * 100], {})
            if rest[2] == "comments":
                if method == "GET":
                    return Response(200, self.comments.get((repo, n), [])[(page - 1) * 100: page * 100], {})
                self._next_id += 1
                c = {"id": self._next_id, "body": body["body"], "user": {"login": self.app_login}}
                self.comments.setdefault((repo, n), []).append(c)
                return Response(201, c, {})
            if rest[2] == "labels":
                if method == "POST":
                    for l in body["labels"]:
                        if l not in [x["name"] for x in issue["labels"]]:
                            issue["labels"].append({"name": l})
                    return Response(200, issue["labels"], {})
                name = urllib.parse.unquote(rest[3])
                issue["labels"] = [x for x in issue["labels"] if x["name"] != name]
                return Response(200, issue["labels"], {})
        if rest[0] == "labels":
            if len(rest) == 1 and method == "POST":
                k = (repo, body["name"].lower())
                if k in self.repo_labels:
                    return Response(422, {"message": "Validation Failed", "errors": [{"code": "already_exists"}]}, {})
                self.repo_labels[k] = {"name": body["name"], "color": body["color"], "description": body.get("description")}
                return Response(201, self.repo_labels[k], {})
            k = (repo, urllib.parse.unquote(rest[1]).lower())
            if k not in self.repo_labels and k[1] in DEFAULT_LABELS:
                # Every GitHub repository starts with these.
                self.repo_labels[k] = {"name": k[1], "color": "ededed", "description": ""}
            label = self.repo_labels.get(k)
            if label is None:
                return Response(404, {"message": "Not Found"}, {})
            if method == "GET":
                return Response(200, dict(label), {})
            if method == "PATCH":
                label.update({"name": body.get("new_name", label["name"]), "color": body.get("color", label["color"]),
                              "description": body.get("description", label["description"])})
                return Response(200, dict(label), {})
        if rest[0] == "actions" and rest[1] == "workflows":
            wf = urllib.parse.unquote(rest[2])
            if rest[3] == "dispatches":
                self._next_id += 1
                self.runs.append({"id": self._next_id, "workflow": wf, "head_sha": self.ref(repo, "main"),
                                  "created_at": "2099-01-01T00:00:00Z", "html_url": "u", "inputs": body["inputs"]})
                return Response(204, None, {})
            listed = self.runs
            if self.runs_listed_late > 0:
                self.runs_listed_late -= 1
                listed = self.runs[:-1]
            return Response(200, {"workflow_runs": [r for r in listed if r["workflow"] == wf
                                                    and r["head_sha"] == query.get("head_sha")]}, {})
        if rest == ["actions", "runs"] and method == "GET":
            since, until = query["created"].split("..")
            return Response(200, {"workflow_runs": [r for r in self.queue_runs if since <= r["created_at"] <= until
                                                    and r["conclusion"] == query["status"]]}, {})
        if rest[0] == "check-runs" and len(rest) == 3 and rest[2] == "annotations" and method == "GET":
            return Response(200, self.annotations.get(int(rest[1]), []), {})
        if rest[0] == "actions" and rest[1] == "runs" and len(rest) == 4 and rest[3] == "jobs" and method == "GET":
            return Response(200, {"jobs": self.run_jobs.get(int(rest[2]), [])}, {})
        if rest[0] == "actions" and rest[1] == "jobs" and len(rest) == 4 and rest[3] == "logs" and method == "GET":
            log = self.job_logs.get(int(rest[2]))
            return Response(200, log, {}) if log is not None else Response(404, {"message": "Not Found"}, {})
        if rest[0] == "actions" and rest[1] == "runs" and len(rest) == 3 and method == "GET":
            run = next((r for r in self.runs if r["id"] == int(rest[2]) and r.get("repo", repo) == repo), None)
            return Response(200, run, {}) if run else Response(404, {"message": "Not Found"}, {})
        return Response(404, {"message": f"the fake has no {method} {path}"}, {})

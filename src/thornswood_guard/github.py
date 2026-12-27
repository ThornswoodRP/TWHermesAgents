"""What the git broker (tw-git) lets each Bot do on GitHub.

Every function takes the Bot from the runtime (the Hermes profile the call
came from), never from text the model wrote, and the GitHub facts the broker
read itself just before the write. Each returns a Verdict. The broker makes
the write only on a yes, and GitHub's own rules (the two Apps, main's
"Restrict updates") are the second lock behind it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .decisions import DecisionStore
from .gate_line import GateLineError, is_live, line_digest, parse_request
from .policy import Policy, Verdict

# A Claude or Codex session's branch in Thornswood and the fork (Thornswood's
# scripts/ops/Auto-Merge.js reads the same). Codex, ChatGPT's lane, opens its
# pull requests with Patrick's sign-in as a Claude session does, so neither is
# his yes (Patrick's A on q-8078-codex-box-prs, 7 Dec 2026).
CLAUDE_BRANCH = re.compile(r"^(claude|codex)/")

SHA = re.compile(r"[0-9a-f]{40}")
# GitHub's closing keywords before an issue or pull request reference, as it
# reads them in a merged pull request's body: #N, owner/repo#N, or the link.
# It closes what they name as whoever merged, a pull request included
# (Thornswood-Ops #445, 26 Nov 2026: "the fork fix ThornswoodRP/skymp#199"
# closed skymp #199 unmerged, as Bramble, the second Bramble merged #445).
CLOSES = re.compile(
    r"\b(close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b:?[ \t]+"
    r"(?:https://github\.com/([\w.-]+/[\w.-]+)/(?:issues|pull)/|([\w.-]+/[\w.-]+)?#)([1-9][0-9]*)\b",
    re.IGNORECASE)


def body_closes(repo: str, body: str) -> list[tuple[str, int, str]]:
    """What a pull request's body would close on merge: (repo, number, the
    words that close it), in order, each once. A bare #N is in its own repo."""
    out: list[tuple[str, int, str]] = []
    for m in CLOSES.finditer(body or ""):
        where = m.group(2) or m.group(3) or repo
        if not any(r.lower() == where.lower() and n == int(m.group(4)) for r, n, _ in out):
            out.append((where, int(m.group(4)), m.group(0)))
    return out


@dataclass
class Credit:
    """Someone whose work is in a commit: its author, or a Co-authored-by line."""
    commit: str
    name: str
    email: str
    login: str | None = None     # the GitHub account GitHub links the commit's author to
    co_author: bool = False

    def who(self) -> str:
        return self.login or self.email or self.name or self.commit[:12]


@dataclass
class PullRequest:
    repo: str
    number: int
    head_sha: str
    head_ref: str
    base_ref: str
    author_bot: str | None          # the Bot whose branch it is, None if not a Bot's
    author_login: str
    files: list[str] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)
    draft: bool = False
    merged: bool = False
    credits: list[Credit] = field(default_factory=list)   # every commit's author and co-authors
    carried_from: list[tuple[str, int]] = field(default_factory=list)  # Carried-from lines: the outside PRs it carries
    # Carried-from lines in its body. Only a Bot's own replaced pull request
    # is closed on these (close_pr); outside work binds to its commits alone.
    body_carried_from: list[tuple[str, int]] = field(default_factory=list)
    # What its body or a commit message names with a closing keyword
    # (body_closes), which GitHub closes when it merges, and where the words
    # are.
    body_closes: list[tuple[str, int, str, str]] = field(default_factory=list)
    # Who GitHub says made each push to its branch, up to this head
    # (tw-git _pushed_by). Empty when that was not read or not whole.
    pushed_by: list[str] = field(default_factory=list)


@dataclass
class CheckRun:
    name: str
    head_sha: str
    status: str          # queued, in_progress, completed
    conclusion: str | None  # success, failure, skipped, cancelled, neutral, ...


@dataclass
class Issue:
    repo: str
    number: int
    author_login: str
    assignees: list[str]
    labels: list[str]
    open: bool = True
    pull_request: bool = False   # an issue number GitHub says is a pull request


class GitHubRules:
    def __init__(self, policy: Policy, decisions: DecisionStore):
        self.policy = policy
        self.decisions = decisions
        self.clock = lambda: datetime.now(timezone.utc)

    def _outside_app(self, bot: str, repo: str) -> Verdict | None:
        """A refusal when the Bot's App is not installed on the repo: the
        workers' App is not on Ops, which is Bramble's alone (policy.yaml
        github_apps)."""
        if self.policy.app_reaches(self.policy.app_of(bot), repo):
            return None
        return Verdict.no(f"{self.policy.bot_name(bot)} does not write in {repo}: it is Bramble's alone, since GitHub "
                          "keeps no rules on that private repository and the workers' App is not installed there")

    # Pushes

    def push(self, bot: str, repo: str, ref: str, *, force: bool = False,
             force_with_lease: bool = False, delete: bool = False,
             workflow_files_changed: bool = False) -> Verdict:
        p = self.policy
        if not p.is_bot(bot):
            return Verdict.no(f"{bot} is not one of the six Bots")
        if repo == p.data["repos"]["hermes"]:
            return Verdict.no("no Bot writes to TWHermesAgents; every change there is Patrick's")
        if (no := self._outside_app(bot, repo)) is not None:
            return no
        if not ref.startswith("refs/heads/"):
            return Verdict.no(f"{ref} is not a branch; tags and other refs are never pushed by a Bot")
        branch = ref[len("refs/heads/"):]
        bases = set(p.data["merge"]["base"].values())
        if branch in bases or branch == "main":
            return Verdict.no(f"{branch} is updated only by a merged pull request, never by a push")
        if p.lane_branch(branch):
            return Verdict.no(f"{branch} is a Grok lane's branch; the lanes are hands off")
        if force:
            return Verdict.no("a plain force push is refused; use --force-with-lease on your own branch")
        if delete:
            return Verdict.no("branches are removed after merge through the broker's cleanup, not by a delete push")
        owner = p.branch_owner(branch)
        if owner is None:
            return Verdict.no(f"{branch} is not a Bot branch; a Bot branch is <bot>/<issue>-<what>")
        if repo == p.data["repos"]["fork"] and not p.bots[owner].get("fork_branches"):
            return Verdict.no(f"only Wisp works in the engine fork, not {p.bot_name(owner)}")
        if owner == bot:
            if workflow_files_changed and p.app_of(bot) == "workers":
                return Verdict.no(f"the workers' App has no Workflows permission; {p.bot_name(bot)} hands the workflow change to Bramble, whose App pushes it to {branch}")
            return Verdict.yes(f"{p.bot_name(bot)} pushes its own branch {branch}")
        if bot == "bramble" and owner in p.data["branches"]["bramble_may_push_for"]:
            if not workflow_files_changed:
                return Verdict.no(f"Bramble pushes to {p.bot_name(owner)}'s branch only to carry a workflow change {p.bot_name(owner)} wrote")
            return Verdict.yes(f"Bramble's App pushes {p.bot_name(owner)}'s workflow change to {branch}")
        return Verdict.no(f"{branch} belongs to {p.bot_name(owner)}; a Bot pushes only its own branch")

    # Pull requests

    def open_pr(self, bot: str, repo: str, head_ref: str, base_ref: str) -> Verdict:
        p = self.policy
        if repo == p.data["repos"]["hermes"]:
            return Verdict.no("no Bot opens a pull request in TWHermesAgents")
        if (no := self._outside_app(bot, repo)) is not None:
            return no
        want_base = p.data["merge"]["base"].get(repo)
        if want_base is None:
            return Verdict.no(f"{repo} is not a repo the Bots work in")
        if base_ref != want_base:
            return Verdict.no(f"pull requests in {repo} go to {want_base}, not {base_ref}")
        owner = p.branch_owner(head_ref)
        if owner != bot and not (bot == "bramble" and owner in p.data["branches"]["bramble_may_push_for"]):
            return Verdict.no(f"{p.bot_name(bot)} opens pull requests only from its own branch")
        return Verdict.yes()

    def edit_pr(self, bot: str, pr: PullRequest) -> Verdict:
        """Title, body, ready for review, and comments on its own PR."""
        if (no := self._outside_app(bot, pr.repo)) is not None:
            return no
        if self._hands_off_pr(pr):
            return Verdict.no(self._hands_off_reason(pr.author_login, pr.head_ref))
        if pr.author_bot == bot:
            return Verdict.yes()
        if bot == "bramble" and pr.author_bot is not None:
            return Verdict.yes("Bramble reviews and comments on any Bot's PR")
        return Verdict.no(f"{self.policy.bot_name(bot)} edits only its own pull requests")

    def outside_pr(self, pr: PullRequest) -> bool:
        """A pull request from outside the team: not a Bot's, not a robot's,
        not by anyone on Patrick's list, and not hands-off work."""
        return (pr.author_bot is None and not self.policy.trusted_login(pr.author_login)
                and not self._hands_off_pr(pr))

    def comment_pr(self, bot: str, pr: PullRequest) -> Verdict:
        """A comment on a pull request: as edit_pr, and Bramble may also
        comment on a robot's pull request (Dependabot's, the pin robot's:
        merge.robot_authors), whose red check or conflict its duties send back
        as one comment there (Ops #281), and answer a pull request from outside
        the team (what its review found, where the work went). Nothing else of
        a robot's or an outside pull request is a Bot's to change: no edit,
        label or close."""
        v = self.edit_pr(bot, pr)
        if v.allowed:
            return v
        if self.policy.is_router(bot) and self.policy.robot_author(pr.author_login):
            return Verdict.yes("Bramble comments on a robot's pull request")
        if self.policy.is_router(bot) and self.outside_pr(pr):
            return Verdict.yes("Bramble answers a pull request from outside the team")
        return v

    def outside_credits(self, pr: PullRequest) -> list[Credit]:
        """The credits on a pull request that are not on Patrick's list, a Bot,
        a robot or one of our own workflows."""
        p = self.policy
        tools = {e.lower() for e in p.data["merge"].get("tool_co_authors") or []}
        # Commits whose author is on Patrick's list: a coding tool's
        # Co-authored-by line on one of those is that person's work (Ops #318).
        own = {c.commit for c in pr.credits if not c.co_author and p.trusted_login(p.credit_login(c.login, c.email))}
        return [c for c in pr.credits if not p.trusted_credit(c.login, c.email)
                and not (c.co_author and c.commit in own and (c.email or "").strip().lower() in tools)]

    def outside_work(self, pr: PullRequest, allowed: set[str] | None = None) -> Verdict:
        """Patrick, 8 Nov 2026: outside work never merges "unless I specficallyt
        say that I want that person to automerge". Every commit's author and
        every Co-authored-by line must be on his list, a Bot, a robot or one of
        our own workflows, or be a person he answered "Auto-Merge" for,
        or "merge this one" for on the card of the outside pull request this one
        carries (allowed: their logins, read by tw-git from the decision core,
        #132)."""
        p = self.policy
        allowed = {a.lower() for a in (allowed or set())}
        outside = sorted({c.who() for c in self.outside_credits(pr)
                          if p.credit_login(c.login, c.email) not in allowed})
        if outside:
            return Verdict.no(f"PR {pr.number} carries work by {', '.join(outside)}, who is not on Patrick's list of "
                              "people whose work may merge (policy merge.auto_merge_people), and Patrick has not "
                              "answered \"let them auto-merge\" for them, or \"merge this one\" for this pull "
                              "request, on an outside pull request card; it waits for that card")
        label = p.data["merge"].get("outside_label")
        if label and label in pr.labels and not any(c.co_author for c in pr.credits):
            return Verdict.no(f"PR {pr.number} is labelled '{label}' and no commit credits its author with a "
                              "Co-authored-by line, so whose work it is cannot be read; credit them, then ask again")
        return Verdict.yes()

    def merge(self, bot: str, pr: PullRequest, sha: str, method: str,
              checks: list[CheckRun], *, branch_checks: set[str] | None = None,
              allowed_people: set[str] | None = None, verb_paths: list[str] | None = None,
              decision_id: str | None = None, closes_prs: list[tuple[str, int, str]] | None = None) -> Verdict:
        """Bramble's merge. Where the policy has GitHub's auto-merge do it
        (merge.auto_merge), a yes here turns auto-merge on at this head and
        GitHub merges once the checks its branch rules require pass:
        branch_checks is that list, read from GitHub just before. Elsewhere
        (Ops) a yes is the merge itself, once every required check passed.

        A pull request that changes a workflow, the deploy gate or a verb
        script (merge.patrick_paths; verb_paths: the scripts and reads the
        base branch's verb lists name, read by tw-git) merges only on
        Patrick's "authorize" on a Main card for it at this exact head,
        release link merge:<repo>@<head>#<number>, passed as decision_id
        (Ops #276).

        closes_prs: the other open pull requests its body or a commit
        message names with a closing keyword, and where, read by tw-git from what pr.body_closes lists. GitHub would
        close each of them unmerged, as Bramble, the moment this one merges,
        so nothing merges while one is named (Ops #445 closed skymp #199)."""
        p = self.policy
        if not p.is_router(bot):
            return Verdict.no(f"only Bramble merges; {p.bot_name(bot) if p.is_bot(bot) else bot} never does, its own work included")
        if p.app_of(bot) != "bramble" or not p.data["github_apps"]["bramble"]["may_merge"]:
            return Verdict.no("merges go only through Bramble's GitHub App")
        if pr.repo == p.data["repos"]["hermes"]:
            return Verdict.no("Bramble never merges in TWHermesAgents")
        # A Codex pull request that changes what runs on the box joins the
        # queue only on Patrick's card for its head (patrick_merge, then
        # _held_merge); anything else of a lane's stays its own.
        if self._hands_off_pr(pr) and not (self.card_lane_pr(pr) and p.auto_merge(pr.repo)
                                           and p.patrick_files(pr.repo, pr.files, verb_paths or [])):
            return Verdict.no(self._hands_off_reason(pr.author_login, pr.head_ref))
        if pr.merged:
            return Verdict.no(f"PR {pr.number} is already merged")
        if pr.draft:
            return Verdict.no(f"PR {pr.number} is a draft")
        if not SHA.fullmatch(sha or ""):
            return Verdict.no("a merge names the full 40-character head SHA it was checked at")
        if sha != pr.head_sha:
            return Verdict.no(f"the head moved: checked {sha[:12]}, the PR is at {pr.head_sha[:12]}; re-read and review the new head")
        if pr.body_closes and closes_prs is None:
            return Verdict.no(f"PR {pr.number} names {len(pr.body_closes)} issues or pull requests to close on merge "
                              "and they were not read; nothing merges unseen")
        if closes_prs:
            r, n, said, _ = closes_prs[0]
            places = [p for q, m, _, p in closes_prs if (q, m) == (r, n)]
            fix = ("Its owner rewords the body, for example \"Refs\" or no closing word before the link, and it "
                   "merges at the same head after that") if places == ["its body"] else (
                   "Its owner rewords each of those, for example \"Refs\" or no closing word before the link; "
                   "a commit's new message makes a new head, so rewording the body alone changes nothing")
            return Verdict.no(f"PR {pr.number} says \"{said}\" in {' and '.join(places)}, and {r}#{n} is an open pull "
                              "request: GitHub closes what a merged body or commit message names after close, fix or "
                              "resolve, pull requests too, as whoever merged it, so merging this would close it "
                              f"unmerged (Ops #445 closed skymp #199). {fix}")
        want_base = p.data["merge"]["base"].get(pr.repo)
        if pr.base_ref != want_base:
            return Verdict.no(f"PR {pr.number} targets {pr.base_ref}, not {want_base}")
        want_method = p.data["merge"]["method"].get(pr.repo)
        if method != want_method:
            return Verdict.no(f"{pr.repo} merges with {want_method}, not {method}")
        verdict = self.outside_work(pr, allowed_people)
        if not verdict.allowed:
            return verdict
        verdict = self.patrick_merge(pr, sha, verb_paths, decision_id)
        if not verdict.allowed:
            return verdict
        held = bool(p.patrick_files(pr.repo, pr.files, verb_paths or []))
        if p.auto_merge(pr.repo) and held and not self.patricks_own_pr(pr):
            return self._held_merge(pr, sha, checks)
        if p.auto_merge(pr.repo):
            return self._auto_merge(pr, sha, checks, branch_checks)
        verdict = self.check_green(pr, checks)
        if not verdict.allowed:
            return verdict
        return Verdict.yes(f"green on {sha[:12]}: {', '.join(p.required_checks(pr.repo))}")

    def patrick_merge(self, pr: PullRequest, sha: str, verb_paths: list[str] | None,
                      decision_id: str | None) -> Verdict:
        """Yes when the pull request changes nothing of merge.patrick_paths,
        or Patrick authorized its merge at this head on a Main card, or it is
        his own session's while a yes of his to all of them lasts
        (standing_yes)."""
        p = self.policy
        if p.patrick_named(pr.repo) and verb_paths is None:
            return Verdict.no(f"the verb lists of {pr.base_ref} in {pr.repo} were not read, so whether PR "
                              f"{pr.number} changes a verb script is not known; nothing merges unseen")
        held = p.patrick_files(pr.repo, pr.files, verb_paths or [])
        if not held:
            return Verdict.yes()
        if self.patricks_own_pr(pr):
            return Verdict.yes(f"it changes {held[0]}, and it is Patrick's own pull request")
        named = ", ".join(held[:3]) + (", ..." if len(held) > 3 else "")
        yes = self.decisions.check(decision_id, kind="merge", repo=pr.repo, commit=sha, pr=pr.number)
        if yes.allowed:
            return Verdict.yes(f"it changes {named}, and {yes.reason} lets it merge at {sha[:12]}")
        window = self.standing_yes(pr)
        if window and decision_id is None:
            return Verdict.yes(f"it changes {named}, and Patrick's yes to his own sessions' pull requests "
                               + (f"lasts until {window['until']}" if "until" in window else "is a standing rule"))
        return Verdict.no(f"PR {pr.number} changes {named}, which merges only on Patrick's authorize on a Main card "
                          f"with release link merge:{pr.repo}@{sha}#{pr.number}: {yes.reason}")

    def standing_yes(self, pr: PullRequest) -> dict | None:
        """Patrick's yes to every held pull request of his own sessions
        (merge.standing_yes), when it covers this one now."""
        return self.standing_lane(pr) if self.sessions_own(pr) else None

    def standing_lane(self, pr: PullRequest) -> dict | None:
        """The yes that would cover this pull request by what its listing
        says: open for merging, opened with Patrick's own sign-in from a
        session's branch the yes names, and not labelled as outside work."""
        if (pr.draft or not self.claude_session_pr(pr) or not self._patrick(pr.author_login)
                or self.policy.data["merge"].get("outside_label") in pr.labels):
            return None
        yes = self.policy.standing_yes(self.clock())
        return yes if yes and pr.head_ref.startswith(tuple(yes["branches"])) else None

    def sessions_own(self, pr: PullRequest) -> bool:
        """Whether everything in it came through Patrick's sign-in: each push
        to its branch did, by GitHub's own record, and no commit credits
        anybody off his list. A branch's name and its opener do not say that:
        whoever may write to the repository can push to a claude/ branch, and
        a commit's author is whatever the pusher's git was told."""
        return bool(pr.pushed_by) and all(map(self._patrick, pr.pushed_by)) and not self.outside_credits(pr)

    def _patrick(self, login: str | None) -> bool:
        return (login or "").lower() == str(self.policy.data["decisions"]["answered_by"]).lower()

    def patricks_own_pr(self, pr: PullRequest) -> bool:
        """Patrick's own pull request: opened as him, from a branch that is
        not a Claude or Codex session's. Those open as him too, and wait for
        his Main card like a Bot's (his A on Ops #353, 15 Nov 2026, and on
        q-8078-codex-box-prs, 7 Dec 2026)."""
        return (pr.author_bot is None and bool(pr.author_login)
                and pr.author_login.lower() == str(self.policy.data["decisions"]["answered_by"]).lower()
                and not CLAUDE_BRANCH.match(pr.head_ref or ""))

    def claude_session_pr(self, pr: PullRequest) -> bool:
        """A Claude or Codex session's pull request: a claude/ or codex/ branch
        opened with the sign-in of somebody on Patrick's list. GitHub names
        that person as its author, so Thornswood's auto-merge reads its branch
        instead (Ops #353). Codex's lane is hands off but for its Main cards
        (card_lane_pr)."""
        return (pr.author_bot is None and bool(CLAUDE_BRANCH.match(pr.head_ref or ""))
                and self.policy.trusted_login(pr.author_login) and not self.policy.robot_author(pr.author_login)
                and (not self._hands_off_pr(pr) or self.card_lane_pr(pr)))

    def threads_pr(self, pr: PullRequest) -> bool:
        """A pull request of one of Patrick's own Claude threads: opened with
        his sign-in from a branch the policy names as theirs (threads.branches),
        never Codex's or anybody else's."""
        return (self.claude_session_pr(pr) and self._patrick(pr.author_login)
                and pr.head_ref.startswith(tuple(self.policy.data["threads"]["branches"])))

    def card_lane_pr(self, pr: PullRequest) -> bool:
        """A hands-off lane's pull request whose box changes still wait for
        Patrick's Main card, which Bramble opens and queues: a codex/ branch
        opened with the sign-in of somebody on Patrick's list, nobody else's
        hands-off work (hands_off.lanes.card_branch_prefixes)."""
        return (pr.author_bot is None and self.policy.card_lane_branch(pr.head_ref or "")
                and self.policy.trusted_login(pr.author_login)
                and pr.author_login not in set(self.policy.data["hands_off"]["people"]))

    def _held_merge(self, pr: PullRequest, sha: str, checks: list[CheckRun]) -> Verdict:
        """A pull request Patrick authorized at one head merges at that head
        only: it joins the merge queue there (or merges there, where the
        branch has no queue) once every required check passed on it, and
        never goes on GitHub's auto-merge. Auto-merge belongs to the branch,
        not the head: GitHub keeps it on when somebody with write access
        pushes again, and the queue takes the new head the moment its checks
        pass. Thornswood #7101 went on at a310db7 on his yes, its thread
        pushed 65d8efe (a change to nightly.yml) on 29 Nov 2026, Build check
        result passed at 18:17:40 UTC and the queue took it at 18:17:51,
        before Bramble's held sweep could take it off (TWHermesAgents #267).
        A pull request in the queue takes no push (GitHub refuses it, as it
        refused Sprocket's fix to #5905 on 12 Nov 2026), so the head that
        merges is the head he authorized."""
        p = self.policy
        if not (pr.author_bot is not None or p.robot_author(pr.author_login) or self.claude_session_pr(pr)):
            return Verdict.no(f"PR {pr.number} is not a Bot's, a robot's or a Claude session's; in {pr.repo} its "
                              "owner merges it, and Bramble never does")
        verdict = self.check_green(pr, checks)
        if not verdict.allowed:
            return Verdict.no(f"{verdict.reason}. PR {pr.number} changes what merges only on Patrick's yes, so it "
                              f"joins the merge queue at {sha[:12]} once every required check passed there, never "
                              "through auto-merge, which GitHub keeps on through a new push (TWHermesAgents #267); "
                              "the check suite that finishes wakes you again")
        return Verdict.yes(f"green on {sha[:12]}: {', '.join(p.required_checks(pr.repo))}; it joins the merge queue "
                           "at that head")

    def _auto_merge(self, pr: PullRequest, sha: str, checks: list[CheckRun],
                    branch_checks: set[str] | None) -> Verdict:
        p = self.policy
        # A thread's or a person's pull request is its owner's. A Claude
        # session's that changes what runs on the box waits for Patrick's Main
        # card like a Bot's (his A on his page, 15 Nov 2026, Ops #353) and
        # merges through _held_merge, never auto-merge.
        if pr.author_bot is None and not p.robot_author(pr.author_login):
            return Verdict.no(f"PR {pr.number} is not a Bot's or a robot's; in {pr.repo} its owner puts it on "
                              "auto-merge, and Bramble never merges it")
        rule = p.rule_checks(pr.repo)
        missing = [n for n in rule if n not in (branch_checks or set())]
        if branch_checks is None or missing:
            return Verdict.no(f"{pr.base_ref}'s rules in {pr.repo} do not require {', '.join(missing or rule)}, "
                              "so auto-merge would not wait for them; the rules are fixed, not stepped around")
        for name in p.required_checks(pr.repo):
            runs = [c for c in checks if c.name == name and c.head_sha == pr.head_sha]
            if runs and runs[-1].status == "completed" and runs[-1].conclusion != "success":
                return Verdict.no(f"'{name}' is {runs[-1].conclusion} on {pr.head_sha[:12]}; red goes back to "
                                  "its owner and is fixed at its cause, never put on auto-merge")
        return Verdict.yes(f"auto-merge on at {sha[:12]}: GitHub merges once {', '.join(rule)} pass there")

    def close_pr(self, bot: str, pr: PullRequest, answers: list[dict], merged: dict[tuple[str, int], bool],
                 open_now: bool, replaced: bool = False, replaced_by: PullRequest | None = None) -> Verdict:
        """Bramble closes a pull request only on Patrick's answer (#132): his
        "close" on the outside pull request card that names it, as the outside
        pull request or as a Bot's pull request carrying its work; or his
        "allow" or "merge" on that card once the work carried from it merged,
        which replaced it. answers: the decision core's outside answers, read
        by tw-git; merged: whether each carried pull request merged; replaced:
        tw-git read a merged pull request whose Carried-from line names it.

        A Bot's own pull request with no outside work in it also closes when
        replaced_by, a merged Bot pull request in the same repository, names
        it on a Carried-from line in its commits or its body (Patrick, 12 Nov
        2026, q-bramble-close-replaced: #5828 was refused eleven times after
        #5832 carried it and merged, with his answer on #5832's card)."""
        p = self.policy
        if not p.is_router(bot):
            return Verdict.no(f"only Bramble closes a pull request, and only on Patrick's answer; "
                              f"{p.bot_name(bot) if p.is_bot(bot) else bot} never does")
        if pr.repo == p.data["repos"]["hermes"]:
            return Verdict.no("Bramble never closes anything in TWHermesAgents")
        if self._hands_off_pr(pr):
            return Verdict.no(self._hands_off_reason(pr.author_login, pr.head_ref))
        if pr.merged or not open_now:
            return Verdict.no(f"PR {pr.number} is not open")
        here = (pr.repo, pr.number)
        if replaced_by is not None and pr.author_bot is not None and not self.outside_credits(pr):
            if not replaced_by.merged or replaced_by.repo != pr.repo or replaced_by.author_bot is None:
                return Verdict.no(f"#{replaced_by.number} is not a merged Bot pull request in {pr.repo}, so it has "
                                  f"not replaced PR {pr.number}")
            if here in replaced_by.carried_from or here in replaced_by.body_carried_from:
                return Verdict.yes(f"replaced by #{replaced_by.number}, a merged Bot pull request whose "
                                   f"Carried-from line names it")
        for a in reversed(answers):
            carried = [(c["repo"], c["number"]) for c in a.get("carried") or []]
            names_it = here == (a["repo"], a["number"])
            if not (names_it or here in carried):
                continue
            if a["option"] == "close":
                if names_it and not self.outside_pr(pr):
                    return Verdict.no(f"card {a['decision_id']} names PR {pr.number} as outside work, but it is "
                                      "not from outside the team")
                if not names_it and pr.author_bot is None:
                    return Verdict.no(f"card {a['decision_id']} names PR {pr.number} as carried work, but it is "
                                      "not a Bot's")
                return Verdict.yes(f"Patrick answered close on card {a['decision_id']}")
            if a["option"] in ("allow", "merge") and names_it:
                if replaced:
                    return Verdict.yes(f"replaced by merged work carried from it, which Patrick let merge on card "
                                       f"{a['decision_id']}")
                if not carried:
                    return Verdict.no(f"Patrick let {a['author']}'s work merge on card {a['decision_id']}, and no "
                                      "merged pull request carrying it was named; their pull request stays open")
                left = [f"#{n}" for (r, n) in carried if not merged.get((r, n))]
                if left:
                    return Verdict.no(f"the carried {', '.join(left)} has not merged yet, so PR {pr.number} is not "
                                      "replaced")
                return Verdict.yes(f"replaced by the carried work Patrick let merge on card {a['decision_id']}")
            return Verdict.no(f"Patrick answered {a['option']!r} on card {a['decision_id']}, which closes nothing")
        return Verdict.no(f"no answer from Patrick on an outside pull request card names PR {pr.number}; "
                          "a pull request is closed only on his answer")

    def check_green(self, pr: PullRequest, checks: list[CheckRun]) -> Verdict:
        """Every required check of the repo is a success on the exact head."""
        for name in self.policy.required_checks(pr.repo):
            verdict = self._one_check_green(pr, checks, name)
            if not verdict.allowed:
                return verdict
        return Verdict.yes()

    @staticmethod
    def _one_check_green(pr: PullRequest, checks: list[CheckRun], name: str) -> Verdict:
        runs = [c for c in checks if c.name == name and c.head_sha == pr.head_sha]
        if not runs:
            return Verdict.no(f"'{name}' has not run on {pr.head_sha[:12]}; green on an old head is not green")
        latest = runs[-1]
        if latest.status != "completed":
            return Verdict.no(f"'{name}' is still {latest.status} on {pr.head_sha[:12]}")
        if latest.conclusion == "skipped":
            return Verdict.no(f"'{name}' was skipped on {pr.head_sha[:12]}; skipped is not success")
        if latest.conclusion != "success":
            return Verdict.no(f"'{name}' is {latest.conclusion} on {pr.head_sha[:12]}; red is fixed at its cause, never merged past or re-run")
        return Verdict.yes()

    # Issues

    # What the guide's "How an issue and a comment are written" keeps off the
    # public board: a footer or a session link, and a closing --- line.
    NOT_PLAIN = re.compile(r"(?im)generated (by|with) \[?claude|claude\.ai/code|^---\s*\Z")

    def open_issue(self, bot: str, repo: str, title: str, body: str, label: str = "") -> Verdict:
        """A new issue on the board: any Bot, in a repo the Bots work in, plain, and
        unclaimed (a finding goes on the board unclaimed, in Todo; the broker sends no
        claim and no assignee, so whoever picks it claims it the usual way). Its work
        label is never one that says a person asked for it (people_labels)."""
        p = self.policy
        if p.people_label(label):
            return Verdict.no(self._people_label_reason(label))
        if repo == p.data["repos"]["hermes"]:
            return Verdict.no("no Bot writes to Thornswood-Hermes; every change there is Patrick's")
        if p.data["merge"]["base"].get(repo) is None:
            return Verdict.no(f"{repo} is not a repo the Bots work in")
        if not title.strip() or len(title) > 256 or "\n" in title:
            return Verdict.no("an issue has a title of one line, at most 256 characters")
        if not body.strip():
            return Verdict.no("an issue says what it is for and when it is done")
        if self.NOT_PLAIN.search(body):
            return Verdict.no("an issue is plain: no footer, no session link and no closing --- line")
        return Verdict.yes(f"a new issue in {repo}, unclaimed")

    def close_issue(self, bot: str, issue: Issue, reason: str, body: str, *, duplicate: Issue | None = None,
                    done_pr: PullRequest | None = None, done_run: dict | None = None) -> Verdict:
        """Bramble closes an issue (Patrick, 9 Nov 2026: the Bots need the access
        to do their jobs; bramble-duties section 4 has Bramble close the issue a
        run finished, and Bramble's duplicates #5580 and #5585 waited for a
        person to close them). Only as Developer-Guide's board rules allow: a
        duplicate, pointing at the issue it repeats, or done, on a merged pull
        request or a successful run read from GitHub. Never "not planned":
        an issue is never closed for being later, and dropping work is Patrick's."""
        p = self.policy
        if not p.is_router(bot):
            return Verdict.no(f"only Bramble closes an issue; {p.bot_name(bot) if p.is_bot(bot) else bot} files and comments")
        if issue.repo == p.data["repos"]["hermes"]:
            return Verdict.no("Bramble never closes anything in TWHermesAgents")
        if p.data["merge"]["base"].get(issue.repo) is None:
            return Verdict.no(f"{issue.repo} is not a repo the Bots work in")
        if issue.pull_request:
            return Verdict.no(f"#{issue.number} is a pull request; close_pr closes those")
        if not issue.open:
            return Verdict.no(f"#{issue.number} is not open")
        if self._hands_off_issue(issue):
            return Verdict.no(self._hands_off_reason(issue.author_login, None, issue))
        if not body.strip():
            return Verdict.no("a close says why in a comment: what repeats it, or what finished it")
        if self.NOT_PLAIN.search(body):
            return Verdict.no("a comment is plain: no footer, no session link and no closing --- line")
        if reason == "duplicate":
            if duplicate is None or duplicate.number == issue.number or duplicate.pull_request:
                return Verdict.no("a duplicate names the other issue it repeats, in the same repo")
            return Verdict.yes(f"#{issue.number} repeats #{duplicate.number}")
        if reason == "completed":
            if done_pr is not None:
                where = "" if done_pr.repo == issue.repo else done_pr.repo
                if not done_pr.merged:
                    return Verdict.no(f"PR {where}#{done_pr.number} has not merged, so it has not finished #{issue.number}")
                return Verdict.yes(f"#{issue.number} was finished by PR {where}#{done_pr.number}")
            if done_run is not None:
                if done_run.get("status") != "completed" or done_run.get("conclusion") != "success":
                    return Verdict.no(f"run {done_run.get('id')} did not succeed "
                                      f"({done_run.get('status')}, {done_run.get('conclusion')})")
                return Verdict.yes(f"#{issue.number} was finished by run {done_run.get('id')}")
            return Verdict.no("a done issue names what finished it: a merged pull request or a successful run")
        return Verdict.no("an issue closes as a duplicate or as done; dropping work is Patrick's")

    @staticmethod
    def _people_label_reason(label: str) -> str:
        return (f"'{label}' says a person put the issue on the board (a suggestion or a tester's finding); "
                "what a Bot finds is labelled bug or enhancement")

    # Claims

    def add_label(self, bot: str, issue: Issue, label: str, *, decision_id: str | None = None) -> Verdict:
        p = self.policy
        if (no := self._outside_app(bot, issue.repo)) is not None:
            return no
        if self._hands_off_issue(issue):
            return Verdict.no(self._hands_off_reason(issue.author_login, None, issue))
        if p.people_label(label):
            return Verdict.no(self._people_label_reason(label))
        prefix = p.data["claims"]["prefix"]
        if not label.startswith(prefix):
            return Verdict.yes("not a claim label")
        if label in p.data["claims"]["retired_labels"]:
            return Verdict.no(f"'{label}' is kept for history and never put on a new claim")
        if label in p.data["hands_off"]["lanes"]["labels"]:
            return Verdict.no(f"'{label}' belongs to a Grok lane; the lanes are hands off")
        owner = p.claim_labels().get(label)
        if owner is None:
            return Verdict.no(f"'{label}' is not one of the six Bot claim labels")
        if owner != bot and not p.is_router(bot):
            return Verdict.no(f"{p.bot_name(bot)} may put on only its own claim label; Bramble admits work for the others")
        held = [l for l in issue.labels if l.startswith(prefix) and l != label]
        if held:
            return Verdict.no(f"#{issue.number} already carries '{held[0]}'; on a claim race both stop and reconcile, nobody removes another claim")
        return Verdict.yes(f"claim {issue.repo}#{issue.number} for {p.bot_name(owner)}")

    def remove_label(self, bot: str, issue: Issue, label: str, *, decision_id: str | None = None,
                     cutover_commit: str = "") -> Verdict:
        p = self.policy
        if (no := self._outside_app(bot, issue.repo)) is not None:
            return no
        if self._hands_off_issue(issue):
            return Verdict.no(self._hands_off_reason(issue.author_login, None, issue))
        prefix = p.data["claims"]["prefix"]
        if not label.startswith(prefix):
            return Verdict.yes("not a claim label")
        owner = p.claim_labels().get(label)
        if owner == bot or (owner is not None and p.is_router(bot)):
            return Verdict.yes()
        old = set(p.data["claims"]["retired_labels"]) | set(p.data["hands_off"]["lanes"]["labels"])
        if p.is_router(bot) and label in old:
            # The one-time cutover swap of the Claude, ChatGPT and Codex claims,
            # bound to the commit of main the cutover card named.
            if not SHA.fullmatch(cutover_commit):
                return Verdict.no("moving an old claim is the cutover, which names the commit of main it happens at")
            yes = self.decisions.check(decision_id, kind="cutover", repo=issue.repo,
                                       commit=cutover_commit)
            if yes.allowed:
                return Verdict.yes(f"cutover swap under {yes.reason}")
            return Verdict.no(f"moving an old claim is the cutover, which needs Patrick's yes: {yes.reason}")
        return Verdict.no(f"'{label}' is not {p.bot_name(bot)}'s to remove")

    # Runs

    def start_run(self, bot: str, repo: str, workflow: str, ref: str, inputs: dict,
                  verb_lists: dict[str, dict], *, commit: str, channel: str = "dev",
                  decision_id: str | None = None) -> Verdict:
        p = self.policy
        runs = p.data["runs"]
        if not p.is_router(bot):
            return Verdict.no("only Bramble starts release, deploy, Nexus and signing runs")
        if repo != runs["repo"]:
            return Verdict.no(f"runs start in {runs['repo']}, not {repo}")
        if workflow not in runs["workflows"]:
            return Verdict.no(f"{workflow} is not a run Bramble may start; the list is {', '.join(runs['workflows'])}")
        if ref != runs["ref"]:
            return Verdict.no(f"runs start on {runs['ref']} only, not {ref}")
        if not SHA.fullmatch(commit or ""):
            return Verdict.no("a run names the exact commit of main it is for")
        needs_patrick = channel == "main" and not runs.get("main_without_patrick")
        spec = runs["workflows"][workflow]
        if spec.get("verbs"):
            listing = verb_lists.get(spec["verbs"])
            if listing is None:
                return Verdict.no(f"{spec['verbs']} was not read from main; nothing runs without it")
            try:
                verb, params = parse_request(inputs.get("line", ""), listing)
            except GateLineError as e:
                return Verdict.no(f"the gate would refuse this line: {e}")
            if verb in runs["refused_verbs"]:
                return Verdict.no(f"{verb} handles a secret; no Bot ever runs it")
            line = None
            if any(params.get(s) for s in runs["patrick_switches"].get(verb, [])):
                needs_patrick = True
                kind = "publish"
            elif is_live(verb, listing):
                # A live verb changes what people play on, so it runs only on
                # Patrick's tap on a Main card in the Hermes app naming this
                # exact line, used once, whatever main_without_patrick says
                # (his answer on q-289-where-the-click-lives, 15 Nov 2026:
                # "Just do it in the Hermes Agents app"; Ops #289). box-run.yml
                # sends a live line on only when Bramble's App started it.
                if params.get("Build") != commit:
                    return Verdict.no(f"{verb} runs only when main is at exactly the commit its -Build names, and "
                                      f"main is at {commit} now; a card for this commit and line is needed")
                needs_patrick = True
                kind = "live"
                line = line_digest(inputs.get("line", ""))
            else:
                kind = "main"
            extra = set(inputs) - {"line", "recipient"}
            if extra:
                return Verdict.no(f"{workflow} takes only a line and a recipient, not {', '.join(sorted(extra))}")
        elif spec.get("inputs"):
            # A run with no gate line names each input it takes and the
            # pattern its value must match (tunnel.yml: the mode, the wait and
            # a recipient key). Anything else is refused before GitHub sees it.
            kind = "main"
            allowed = spec["inputs"]
            extra = set(inputs) - set(allowed)
            if extra:
                return Verdict.no(f"{workflow} takes only {', '.join(sorted(allowed))}, not {', '.join(sorted(extra))}")
            missing = [n for n in spec.get("required", []) if not inputs.get(n)]
            if missing:
                return Verdict.no(f"{workflow} needs {', '.join(missing)}")
            for name, value in inputs.items():
                if not re.fullmatch(allowed[name], value):
                    return Verdict.no(f"{workflow}'s {name} must match {allowed[name]}, not {value[:40]!r}")
        else:
            kind = "main"
        if needs_patrick:
            yes = self.decisions.check(decision_id, kind=kind, repo=repo, commit=commit,
                                       **({"line": line} if kind == "live" else {}))
            if not yes.allowed:
                return Verdict.no(f"this run needs Patrick's word for {commit[:12]}: {yes.reason}")
            if kind == "live":
                return Verdict.yes(f"{yes.reason}, for this exact live line at {commit[:12]}")
            return Verdict.yes(f"{yes.reason}; GitHub's Main environment still waits for Patrick")
        if decision_id:
            # A run that needs no card can still be started on one, and then
            # the card binds it: his yes for one commit is no yes for another.
            # Until 15 Nov 2026 the card was not read at all and was used up
            # anyway, so a Setup-Discord yes for e84f3bf, which said the run
            # does not start if main moved, started one on bc18732 on 10 Nov
            # (Thornswood-Ops #279).
            yes = self.decisions.check(decision_id, kind=kind, repo=repo, commit=commit)
            if not yes.allowed:
                return Verdict.no(f"card {decision_id} does not cover this run at main {commit[:12]}: {yes.reason}. "
                                  "Ask again for this commit, or start it with no card if no card is needed")
        if channel == "main":
            return Verdict.yes(f"{workflow} for main at {commit[:12]}: Patrick allows main releases without "
                               f"a yes for each (policy.yaml runs.main_without_patrick)")
        return Verdict.yes(f"{workflow} on main at {commit[:12]}")

    # Things no Bot does

    REFUSED_API = [
        (re.compile(r"/environments/[^/]+/deployment[-_]protection|/actions/runs/\d+/pending_deployments"), "approving a deployment is Patrick's, in GitHub"),
        (re.compile(r"/rulesets|/branches/[^/]+/protection"), "rulesets and branch protection are Patrick's"),
        (re.compile(r"/environments(/|$)"), "environments are Patrick's"),
        (re.compile(r"/secrets(/|$)|/variables(/|$)"), "secrets and variables are Patrick's"),
        (re.compile(r"/collaborators|/invitations|/teams"), "who has access is Patrick's"),
        (re.compile(r"/hooks(/|$)"), "webhooks are Patrick's"),
        (re.compile(r"/actions/runners|/actions/permissions"), "runners and Actions settings are Patrick's; Magpie proposes changes by PR"),
        (re.compile(r"/keys(/|$)|/deploy[-_]keys"), "keys are Patrick's"),
        (re.compile(r"/installation|/app/"), "the GitHub Apps are Patrick's"),
    ]

    def admin_call(self, bot: str, method: str, path: str) -> Verdict:
        if method.upper() == "GET":
            return Verdict.yes("a read")
        for pattern, reason in self.REFUSED_API:
            if pattern.search(path):
                return Verdict.no(reason)
        if re.fullmatch(r"/?repos/[^/]+/[^/]+", path) and method.upper() in ("PATCH", "DELETE"):
            return Verdict.no("repository settings are Patrick's")
        return Verdict.no(f"{method} {path} is not a write the broker knows; it is refused until it is named in the rules")

    # Hands off

    def _hands_off_issue(self, issue: Issue) -> bool:
        people = set(self.policy.data["hands_off"]["people"])
        return issue.author_login in people or bool(people & set(issue.assignees))

    def _hands_off_pr(self, pr: PullRequest) -> bool:
        people = set(self.policy.data["hands_off"]["people"])
        return pr.author_login in people or self.policy.lane_branch(pr.head_ref)

    def _hands_off_reason(self, login: str, branch: str | None, issue: Issue | None = None) -> str:
        if branch and self.policy.lane_branch(branch):
            return f"{branch} is a Grok lane's work; the lanes are hands off"
        return "Djinn's and Jhinswife's work is hands off"

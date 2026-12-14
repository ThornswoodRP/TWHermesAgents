"""The VM's install results, written to GitHub by tw-git (ThornswoodRP/Thornswood#5564).

The follower (follow_main.py) installs each new main by itself, as root. Until
8 Nov 2026 what it did was only in /var/lib/thornswood/follow-main.json, root's
alone, so an install that stopped went unseen from 4 Nov to 8 Nov. The VM's
own deploy key only reads, and no App is on this repository, so the follower
hands each result to tw-git, the one GitHub writer here, over its socket (op
vm_install, which only root may ask for), and tw-git writes it as Bramble's
App, the one App on the ops repository (policy follow_main.report):

  - one comment per install on the ledger issue in the ops repository: the
    commit, the result, the step it stopped at, the reason, what was put back;
  - on the board, one open issue while the VM is not installing main: opened
    by the first stop, a comment for each stop after it, and closed by the next
    good install.

An installed result also carries, when the install wrote it, Patrick's own
Hermes's way into the box (deploy/install.sh 6b): the public half of its key,
its bridge token's SHA-256 and a login check, all public, each held to its form,
and what Anthropic said of route 2's credits key (accepted, or refused and its
words), never the key.
Only those fields go out, each held to its form, and the reason is one line
with any address taken out: every step's output stays in the VM's own log,
except a red suite's count and the names of its failed tests (follow_main).
Every write is found before it is made (a marker in its text), so a report the
follower sends again after a lost answer writes nothing twice.
"""

from __future__ import annotations

import re
import urllib.parse

from .github_api import GitHub, GitHubError
from .wire import Refused

SHA = re.compile(r"^[0-9a-f]{40}$")
# Patrick's own Hermes's way into the box (deploy/install.sh 6b): only public
# things, each in its one form. Its private half and token never leave the VM.
BOX_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
BOX_PUBLIC = re.compile(r"^ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI[A-Za-z0-9+/]{43}$")
BOX_SHA = re.compile(r"^[0-9a-f]{64}$")
GROK_VERSION = re.compile(r"^[0-9][0-9A-Za-z.+~-]{0,39}$")
# A hand-made backup job for Patrick's own Hermes (deploy/install.sh 5e, Thornswood #9086):
# where it is, never what it runs.
OWN_RETIRED = re.compile(r"^crontab of [a-z_][a-z0-9_-]{0,31} line \d{1,5}$")
OWN_LEFT = re.compile(r"^(?:/[A-Za-z0-9._/-]{1,200} line \d{1,5}|timer [A-Za-z0-9@._-]{1,100}|Hermes job [0-9a-f]{6,40})$")
# Anthropic's answer to route 2's key (follow_main.credits_key): what it said, never the key.
CREDITS = re.compile(r"^(?:accepted|(?:not set|not checked|refused|answered \d{3}) \(.*\))$")
RESULTS = {
    "installed": "installed",
    "not installed": "not installed: the tests or the release stopped it before anything changed",
    "failed": "failed after it was installed",
    "fetch failed": "could not fetch main",
    "fetched": "fetches main again",
    # Nothing new to install; what Anthropic says of route 2's key changed (follow_main.watch_credits_key).
    "checked": "is still installed, checked again",
}
STOPS = ("not installed", "failed", "fetch failed")
STEPS = ("fetch", "release", "tests", "install", "apply", "reload", "canary", "put back")
# An IPv4 address, or an IPv6 one (a "::" in it, or four or more groups), so a
# time of day such as 12:55:00 is left alone.
ADDRESS = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"
                     r"|(?<![\w:])(?=[0-9a-f:]*::|(?:[0-9a-f]{1,4}:){4})[0-9a-f:]{2,39}(?![\w:])", re.IGNORECASE)
BOARD_MARK = "<!-- tw:vm-install-stop -->"
ISSUES = {"issues": "write", "metadata": "read"}


def one_line(text, cap: int = 300) -> str:
    """A reason as it may go out: one line, no address, at most `cap` characters."""
    s = " ".join(str(text or "").split())
    s = ADDRESS.sub("<address>", s)
    return s if len(s) <= cap else s[: cap - 3] + "..."


class VmReport:
    def __init__(self, policy, github: GitHub):
        self.policy = policy
        self.gh = github
        r = policy.data["follow_main"]["report"]
        repos = policy.data["repos"]
        self.app = r["app"]
        self.login = r["app_login"]
        self.ledger_repo = repos[r["ledger_repo"]]
        self.ledger_issue = int(r["ledger_issue"])
        self.board_repo = repos[r["board_repo"]]

    # -- what the follower may say
    @staticmethod
    def _commit(v, name: str, *, required: bool = False) -> str | None:
        if v in (None, ""):
            if required:
                raise Refused(f"{name} is a full commit")
            return None
        if not isinstance(v, str) or not SHA.match(v):
            raise Refused(f"{name} is a full commit, 40 hex characters")
        return v

    def _read(self, args: dict) -> dict:
        result = args.get("result")
        if result not in RESULTS:
            raise Refused(f"result is one of {', '.join(RESULTS)}")
        step = args.get("step")
        if step not in (None, *STEPS):
            raise Refused(f"step is one of {', '.join(STEPS)}")
        at = str(args.get("at") or "")
        if not re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$", at):
            raise Refused("at is a UTC time, YYYY-MM-DDTHH:MM:SSZ")
        out = {
            "result": result,
            "commit": self._commit(args.get("commit"), "commit", required=result not in ("fetch failed", "fetched")),
            "installed": self._commit(args.get("installed"), "installed"),
            "before": self._commit(args.get("before"), "before"),
            "step": step,
            "reason": one_line(args.get("reason")),
            "put_back": one_line(args.get("put_back"), 200),
            "at": at,
        }
        if result in STOPS and not out["reason"]:
            raise Refused("a stop says why")
        out["box"] = self._box(args.get("box"))
        out["grok"] = self._grok(args.get("grok"))
        out["credits"] = self._credits(args.get("credits"))
        out["own_backup"] = self._own_backup(args.get("own_backup"))
        return out

    @staticmethod
    def _own_backup(v) -> dict | None:
        """Hand-made backup jobs for Patrick's own Hermes the install turned off or found:
        each one's place, in one of a few forms, never a command."""
        if v in (None, {}):
            return None
        if not isinstance(v, dict):
            raise Refused("own_backup is the jobs turned off (retired) and the ones only found (left)")
        out = {}
        for key, form in (("retired", OWN_RETIRED), ("left", OWN_LEFT)):
            items = v.get(key) or []
            if not isinstance(items, list) or len(items) > 10:
                raise Refused(f"own_backup {key} is a list of at most 10 places")
            for item in items:
                if not (isinstance(item, str) and form.match(item)):
                    raise Refused(f"own_backup {key} names a place (a crontab line, a cron file line, a timer or a Hermes job), never what it runs")
            out[key] = list(items)
        return out if (out["retired"] or out["left"]) else None

    @staticmethod
    def _credits(v) -> str | None:
        """Whether Anthropic takes route 2's key (13 Dec 2026): one of its few forms, never a key."""
        if v in (None, ""):
            return None
        if not isinstance(v, str) or not CREDITS.match(v) or "sk-ant" in v:
            raise Refused("credits is accepted, refused (...), answered NNN (...), not set (...) or not checked (...), never a key")
        return one_line(v, 200)

    @staticmethod
    def _grok(v) -> dict | None:
        """The Grok lanes' computer (deploy/install.sh 8a): never an address or a link."""
        if v in (None, {}):
            return None
        if not isinstance(v, dict):
            raise Refused("grok is whether the lanes' computer is ready, its screen, its version and any problem")
        ready, screen, version = v.get("ready"), v.get("screen"), v.get("version")
        if not isinstance(ready, bool):
            raise Refused("grok ready is true or false")
        if screen not in ("open", "closed"):
            raise Refused("grok screen is open or closed")
        if version not in (None, "") and not (isinstance(version, str) and GROK_VERSION.match(version)):
            raise Refused("grok version is a package version")
        problem = v.get("problem")
        if problem is not None and not isinstance(problem, str):
            raise Refused("grok problem is one line")
        return {"ready": ready, "screen": screen, "version": version or None, "problem": one_line(problem, 200)}

    @staticmethod
    def _box(v) -> dict | None:
        if v in (None, {}):
            return None
        if not isinstance(v, dict):
            raise Refused("box is the public half of a box key, its token's sha256 and a login check")
        name, public, sha = v.get("name"), v.get("public"), v.get("token_sha256")
        if not (isinstance(name, str) and BOX_NAME.match(name)):
            raise Refused("box name is one lower case word")
        if not (isinstance(public, str) and BOX_PUBLIC.match(public)):
            raise Refused("box public is an ed25519 public key line with no comment")
        if not (isinstance(sha, str) and BOX_SHA.match(sha)):
            raise Refused("box token_sha256 is 64 lower case hex characters, never the token")
        return {"name": name, "public": public, "token_sha256": sha, "login": one_line(v.get("login"), 200)}

    # -- the words
    @staticmethod
    def _short(c: str | None) -> str:
        return c[:12] if c else "nothing"

    def _line(self, r: dict) -> str:
        what = f"`{self._short(r['commit'])}`" if r["commit"] else "main"
        line = f"{r['at']}: {what} {RESULTS[r['result']]}"
        if r["step"]:
            line += f", at the {r['step']} step"
        line += "."
        if r["reason"]:
            line += f" {r['reason']}."
        if r["put_back"]:
            line += f" {r['put_back'][0].upper()}{r['put_back'][1:]}."
        line += f" The VM runs `{self._short(r['installed'])}`."
        if r.get("box"):
            b = r["box"]
            line += (f" Box key for {b['name']}: `{b['public']}`, token sha256 `{b['token_sha256']}`;"
                     f" login: {b['login'] or 'not tried'}.")
        if r.get("grok"):
            g = r["grok"]
            line += (f" Grok lanes' computer: Grok Bot {g['version'] or 'not installed'},"
                     f" local computer {'registered' if g['ready'] else 'not registered yet'}, screen {g['screen']}")
            line += f"; {g['problem']}." if g["problem"] else "."
        if r.get("own_backup"):
            o = r["own_backup"]
            if o["retired"]:
                line += f" Turned off the hand-made backup job for Patrick's own Hermes in the {', the '.join(o['retired'])}."
            if o["left"]:
                line += f" Still names a backup of Patrick's own Hermes, left for a person: {', '.join(o['left'])}."
        if r.get("credits"):
            line += f" Route 2's credits key: {r['credits']}."
        return line

    def _marker(self, r: dict) -> str:
        return f"<!-- tw:vm-install:{r['commit'] or 'main'}:{r['result'].replace(' ', '-')}:{r['at']} -->"

    # -- the writes, each found first
    def _comment(self, repo: str, number: int, body: str, marker: str) -> int:
        for c in self.gh.get_all(self.app, repo, f"/repos/{repo}/issues/{number}/comments"):
            if marker in (c.get("body") or ""):
                return int(c["id"])
        r = self.gh.call(self.app, repo, ISSUES, "POST", f"/repos/{repo}/issues/{number}/comments",
                         {"body": f"{body}\n\n{marker}"})
        if r.status != 201:
            raise GitHubError(r.status, str(r.body))
        return int(r.body["id"])

    def _open_stop(self) -> int | None:
        q = urllib.parse.quote(self.login, safe="")
        for i in self.gh.get_all(self.app, self.board_repo, f"/repos/{self.board_repo}/issues?state=open&creator={q}"):
            if not i.get("pull_request") and BOARD_MARK in (i.get("body") or "") and (i.get("user") or {}).get("login") == self.login:
                return int(i["number"])
        return None

    def install(self, caller: str, args: dict) -> dict:
        r = self._read(args)
        line = self._line(r)
        marker = self._marker(r)
        out = {"ledger": self._comment(self.ledger_repo, self.ledger_issue, line, marker), "board": None}
        board = self._open_stop()
        if r["result"] in STOPS:
            if board is None:
                body = (f"The Hermes VM's follower is not installing main of TWHermesAgents. {line}\n"
                        f"Every step's output is on the VM, in its follow-main log for that commit.\n"
                        f"Done when: the VM installs main again; its follower closes this issue then.\n\n"
                        f"{BOARD_MARK}\n{marker}")
                made = self.gh.call(self.app, self.board_repo, ISSUES, "POST", f"/repos/{self.board_repo}/issues",
                                    {"title": "The Hermes VM stopped installing TWHermesAgents main", "body": body})
                if made.status != 201:
                    raise GitHubError(made.status, str(made.body))
                out["board"] = int(made.body["number"])
            else:
                # The issue's own text may already carry this stop (a lost answer).
                issue = self.gh.get(self.app, self.board_repo, f"/repos/{self.board_repo}/issues/{board}")
                if marker not in (issue.get("body") or ""):
                    self._comment(self.board_repo, board, line, marker)
                out["board"] = board
        elif board is not None and r["result"] != "checked":
            self._comment(self.board_repo, board, line + " So the VM runs main again.", marker)
            shut = self.gh.call(self.app, self.board_repo, ISSUES, "PATCH", f"/repos/{self.board_repo}/issues/{board}",
                                {"state": "closed", "state_reason": "completed"})
            if shut.status != 200:
                raise GitHubError(shut.status, str(shut.body))
            out["closed"] = board
        return out

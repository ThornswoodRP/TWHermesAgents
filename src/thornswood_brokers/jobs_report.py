"""Bramble's scheduled jobs as Hermes holds them, written to GitHub by tw-git so a cloud thread can read them.

13 Dec 2026: Bramble's tw-weekly-board-review showed "Last run failed: RuntimeError: HTTP 401: invalid
x-api-key" in Patrick's app, the weekly project review had left no record on three Sundays (Thornswood-Ops
#1138), and a paused one-time dry run from 1 Nov was still listed. What Hermes records about each job and
its last run (<profile>/cron/jobs.json) could be read only on the VM: Bramble's turns have no cronjob tool
and the guard keeps its file tools out of Hermes's home (Thornswood-Ops #336, where Bramble rechecked
for a month that it could not read them), and no cloud thread reaches the VM. So every fault in a
scheduled job waited for somebody on a machine with the VM's key.

The owed-wake check (thornswood_guard/owed_wake.py), which runs in Bramble's profile every two minutes and
already reads that file, hands tw-git the jobs whenever what it would say has changed (op jobs_record,
the gateway user's alone, never a Bot's tool). tw-git keeps one comment per Bot on the record issue in the
ops repository (policy jobs_record), edited in place: each job's name and id, its state, when it runs,
its next and last run, how the last run went and Hermes's own error line. Every text goes out on one line,
with any address and anything shaped like a key or token taken out. No prompt is sent.
"""

from __future__ import annotations

import re

from .github_api import GitHubError
from .vm_report import ISSUES, one_line
from .wire import Refused

BOT = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
JOB_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
STATES = {"scheduled", "paused", "completed", "error", "running", "disabled", None}
TIME = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d(\.\d+)?)?([+-]\d\d:\d\d|Z)?$")
STATUS = re.compile(r"^[a-z_]{1,30}$")
MAX_JOBS = 30
# A key or token in an error line is never written: Anthropic's and OpenAI's keys, GitHub's tokens, a bearer
# header, and any long unbroken run of key-like characters.
SECRET = re.compile(r"(sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9_]{8,}|github_pat_[A-Za-z0-9_]{8,}"
                    r"|(?i:bearer)\s+\S+|[A-Za-z0-9_+/=-]{40,})")


def clean_text(text, cap: int) -> str:
    """One line, no address, no key or token, at most `cap` characters."""
    return one_line(SECRET.sub("<hidden>", " ".join(str(text or "").split())), cap)


def _time(v, name: str) -> str | None:
    if v in (None, ""):
        return None
    if not isinstance(v, str) or not TIME.match(v):
        raise Refused(f"{name} is an ISO time")
    return v


class JobsRecord:
    def __init__(self, policy, github):
        r = policy.data["jobs_record"]
        self.gh = github
        self.app = r["app"]
        self.repo = policy.data["repos"][r["repo"]]
        self.issue = int(r["issue"])

    @staticmethod
    def _read(args: dict) -> tuple[str, list[dict]]:
        bot = args.get("bot")
        if not isinstance(bot, str) or not BOT.match(bot):
            raise Refused("bot is a Bot's profile name")
        jobs = args.get("jobs")
        if not isinstance(jobs, list) or len(jobs) > MAX_JOBS or not all(isinstance(j, dict) for j in jobs):
            raise Refused(f"jobs is a list of at most {MAX_JOBS} jobs")
        out = []
        for j in jobs:
            if not isinstance(j.get("id"), str) or not JOB_ID.match(j["id"]):
                raise Refused("each job names its id")
            state = j.get("state")
            if state not in STATES:
                raise Refused(f"a job's state is one of Hermes's: {', '.join(sorted(s for s in STATES if s))}")
            status = j.get("last_status")
            if status not in (None, "") and not (isinstance(status, str) and STATUS.match(status)):
                raise Refused("a job's last status is Hermes's word for it")
            enabled = j.get("enabled")
            if enabled is not None and not isinstance(enabled, bool):
                raise Refused("enabled is true or false")
            out.append({"id": j["id"], "name": clean_text(j.get("name"), 120) or "(no name)",
                        "state": state or "scheduled", "enabled": enabled is not False,
                        "schedule": clean_text(j.get("schedule"), 80) or "?",
                        "next": _time(j.get("next"), "next"), "last": _time(j.get("last"), "last"),
                        "last_status": status or None, "last_error": clean_text(j.get("last_error"), 300) or None})
        return bot, out

    @staticmethod
    def text(bot: str, jobs: list[dict], at: str) -> str:
        """The comment for one Bot: what Hermes held at `at`, one job a line."""
        lines = [f"**{bot}**: {len(jobs)} scheduled job{'' if len(jobs) == 1 else 's'} as Hermes held them at {at} "
                 "(UTC times, from the Bot's cron/jobs.json)."]
        if not jobs:
            lines.append("")
            lines.append("No scheduled jobs.")
        for j in jobs:
            state = j["state"] if j["enabled"] else f"{j['state']}, disabled"
            line = f"- `{j['name']}` (`{j['id']}`), {state}, runs `{j['schedule']}`"
            line += f"; next {j['next']}" if j["next"] else "; no next run"
            if j["last"]:
                line += f"; last ran {j['last']}, {j['last_status'] or 'no status'}"
            else:
                line += "; never ran"
            if j["last_error"]:
                line += f". Hermes recorded: `{j['last_error'].replace('`', chr(39))}`"
            lines.append(line + ".")
        return "\n".join(lines)

    def record(self, caller: str, args: dict) -> dict:
        bot, jobs = self._read(args)
        at = _time(args.get("at"), "at")
        if at is None:
            raise Refused("at is when the jobs were read, an ISO time")
        marker = f"<!-- tw:jobs:{bot} -->"
        body = f"{self.text(bot, jobs, at)}\n\n{marker}"
        path = f"/repos/{self.repo}/issues/{self.issue}/comments"
        for c in self.gh.get_all(self.app, self.repo, path):
            if marker in (c.get("body") or ""):
                if c.get("body") == body:
                    return {"comment": int(c["id"]), "changed": False}
                r = self.gh.call(self.app, self.repo, ISSUES, "PATCH",
                                 f"/repos/{self.repo}/issues/comments/{int(c['id'])}", {"body": body})
                if r.status != 200:
                    raise GitHubError(r.status, str(r.body))
                return {"comment": int(c["id"]), "changed": True}
        r = self.gh.call(self.app, self.repo, ISSUES, "POST", path, {"body": body})
        if r.status != 201:
            raise GitHubError(r.status, str(r.body))
        return {"comment": int(r.body["id"]), "changed": True}

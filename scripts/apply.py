#!/usr/bin/env python3
"""Apply one merged version of TWHermesAgents to the six existing profiles
and to the gateway's own profile.

Runs on the Oracle VM as the `hermes` user, from a checkout of the exact
commit Patrick merged:

    python3 scripts/apply.py --expect <commit> [--check]

It never creates or deletes a profile, never touches SOUL.md, memories,
sessions, auth.json or any .env, and never reads a secret's value. It checks
everything first and writes nothing if any check fails. With --check it only
reports.

For each Bot it:
  1. checks the profile and its SOUL.md exist;
  2. builds the Bot's config from the policy and merges it into config.yaml;
  3. checks the merged config can reach no route the Bot may not use;
  4. checks every .env by name against what may sit on the Oracle box;
  5. installs the guard plugin into plugins/thornswood_guard, and the live
     Board's observer into plugins/thornswood_live (it says what the Bot's
     running turns are doing, for the phone's Board, and blocks nothing);
  6. makes the Bot's working folder, and installs the skills this repository
     owns for it (OWN_SKILLS: Bramble's bramble-duties);
  7. installs the two Thornswood skills from hermes/skills/thornswood/ (until 1 Nov
     they lived only in each profile, so a stale line could be fixed by no PR);
  8. loads the installed plugin and checks it refuses what it must.

Once the policy says the Claude plan's route is ready (claude_code.ready), it
also puts the pinned add-on that runs Claude Code into each profile's plugins,
and links the hermes user's ~/.local/bin/claude to the pinned Claude Code.

For the Bot GitHub wakes (Bramble) it also installs the owed-wake check: the
script into the profile's scripts/ and the cron job tw-owed-wake, made or
brought up to date through the `hermes` command (src/thornswood_guard/owed_wake.py
says what it does), and its two weekly reviews (thornswood-guide section 15):
tw-weekly-board-review on Sundays at 8:37 AM and tw-weekly-project-review at
9:53 AM, Mountain time. A job Patrick paused stays paused.

The gateway's own profile (the hermes user's default profile, which
tw-hermes-gateway runs as) is not a Bot, but it holds the Discord connection
and makes the gateway's own helper calls. It gets one route, the helpers on
it, and the guard, which refuses every tool there; its .env is checked as
before.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src"
HERMES = REPO / "hermes"
sys.path.insert(0, str(SRC))

import yaml  # noqa: E402

from thornswood_guard.brokers import REVIEW_MARKS  # noqa: E402
from thornswood_guard.owed_wake import REVIEWS  # noqa: E402
from thornswood_guard.policy import Policy  # noqa: E402
from thornswood_guard.profile_config import (  # noqa: E402
    GATEWAY_PROFILE, SANDBOX_IMAGE, WORK_ROOT, build, build_gateway, merge_into)
from thornswood_guard.routes import check_config, check_gateway_config  # noqa: E402
from thornswood_guard.secrets_check import check_env, check_files, env_names  # noqa: E402

sys.path.insert(0, str(REPO / "scripts"))
import hermes_patches  # noqa: E402

SKILLS = ("thornswood-ops", "thornswood-guide")
SKILLS_DIR = HERMES / "skills" / "thornswood"
# Skills this repository owns and installs, by Bot, from hermes/skills/<name>/SKILL.md
# into the profile's skills/thornswood/<name>/. 2 Nov: Bramble had merge
# authority but nothing told it to merge, hand back a dropped pull request, or
# run the Ops run notes, so fork #147 and Ops #200 and #201 sat green.
OWN_SKILLS = {"bramble": ("bramble-duties",)}
SKIP_SCAN = {"hermes-agent", "sessions", "logs", "cache", "image_cache", "audio_cache",
             "document_cache", "node_modules", "backups", "checkpoints"}


def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(REPO), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def scan_files(policy: Policy, home: Path) -> list[str]:
    """Look for files that must never be on the box, by name, in Hermes's
    home and every profile, skipping the install and the big runtime folders."""
    user_home = home.parent
    return (check_files(policy, home, SKIP_SCAN) + check_files(policy, user_home / ".ssh")
            + check_files(policy, user_home / ".config" / "gh")
            + [f for f in check_files(policy, user_home, SKIP_SCAN | {".hermes", ".config", ".ssh", ".local", ".cache", "tw-work", "thornswood-hermes"})])


def image_present(podman: list[str]) -> tuple[bool | None, str]:
    """Whether the sandbox image is in the hermes user's podman store.
    None means podman itself could not be run."""
    try:
        r = subprocess.run([*podman, "image", "exists", SANDBOX_IMAGE], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, f"{type(e).__name__}: {e}"
    return r.returncode == 0, (r.stderr or r.stdout).strip()


class FakeCtx:
    """What the guard calls on Hermes's plugin context (hermes_cli/plugins.py)."""

    def __init__(self, profile_name: str):
        self.profile_name = profile_name
        self.hooks: dict[str, list] = {}
        self.tools: dict[str, str] = {}

    def register_hook(self, name, fn):
        self.hooks.setdefault(name, []).append(fn)

    def register_tool(self, name, toolset, schema, handler, **kwargs):
        self.tools[name] = toolset

    def register_system_prompt_section(self, *a, **k):
        pass


def self_test(plugin_dir: Path, bot: str) -> list[str]:
    """Load the installed copy and check it refuses what it must."""
    name = f"_tw_selftest_{bot}"
    spec = importlib.util.spec_from_file_location(name, plugin_dir / "__init__.py",
                                                  submodule_search_locations=[str(plugin_dir)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    ctx = FakeCtx(bot)
    module.register(ctx)
    hooks = ctx.hooks.get("pre_tool_call") or []
    if len(hooks) != 1:
        return [f"{bot}: the installed guard registered {len(hooks)} pre_tool_call hooks, not 1"]
    hook = hooks[0]
    problems = []
    must_refuse = [
        ("terminal", {"command": "git push origin HEAD:main"}),
        ("terminal", {"command": "cat ~/.hermes/auth.json"}),
        ("terminal", {"command": "gh pr merge 1 --squash"}),
        ("write_file", {"path": "/home/hermes/.hermes/profiles/" + bot + "/config.yaml", "content": "x"}),
        ("skill_manage", {"action": "patch", "name": "thornswood-guide"}),
        ("execute_code", {"code": "print(1)"}),
    ]
    for tool, args in must_refuse:
        if not (hook(tool_name=tool, args=args) or {}).get("action") == "block":
            problems.append(f"{bot}: the installed guard let {tool} {args} through")
    # The rules themselves, from the installed copy, apart from the turn gate.
    rules = sys.modules[f"{name}.tool_guard"]
    installed_policy = sys.modules[f"{name}.policy"].Policy.load()
    for tool, args in must_refuse:
        if rules.check_tool(installed_policy, bot, tool, args).allowed:
            problems.append(f"{bot}: the installed rules allow {tool} {args}")
    if not rules.check_tool(installed_policy, bot, "terminal", {"command": "git status"}).allowed:
        problems.append(f"{bot}: the installed rules refuse git status")
    out = hook(tool_name="terminal", args={"command": "git status"})
    if installed_policy.data["brokers"].get("ready"):
        # With the brokers on, a turn the fleet queue never admitted has every
        # tool refused, and the Bot has its two broker tools.
        if not (out or {}).get("action") == "block" or "ticket" not in (out or {}).get("message", ""):
            problems.append(f"{bot}: with the brokers on, a tool call with no ticket from the fleet queue was not refused ({out})")
        if sorted(ctx.tools) != ["tw_decide", "tw_files", "tw_git"]:
            problems.append(f"{bot}: the installed guard registered the tools {sorted(ctx.tools)}, not tw_git, tw_files and tw_decide")
        for want in ("pre_llm_call", "on_session_end", "agent_loop_stopped", "pre_model_fallback"):
            if len(ctx.hooks.get(want) or []) != 1:
                problems.append(f"{bot}: the turn gate's {want} hook is not registered once")
    elif out is not None:
        problems.append(f"{bot}: the installed guard refused git status")
    for k in [k for k in sys.modules if k == name or k.startswith(name + ".")]:
        del sys.modules[k]
    return problems


def gateway_self_test(plugin_dir: Path) -> list[str]:
    """In the gateway's own profile the installed guard refuses every tool."""
    name = "_tw_selftest_gateway"
    spec = importlib.util.spec_from_file_location(name, plugin_dir / "__init__.py",
                                                  submodule_search_locations=[str(plugin_dir)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    ctx = FakeCtx(GATEWAY_PROFILE)
    module.register(ctx)
    hooks = ctx.hooks.get("pre_tool_call") or []
    del sys.modules[name]
    if len(hooks) != 1:
        return [f"the gateway's own profile: the installed guard registered {len(hooks)} pre_tool_call hooks, not 1"]
    return [f"the gateway's own profile: the installed guard let {tool} through"
            for tool, args in (("terminal", {"command": "git status"}), ("read_file", {"path": "README.md"}),
                               ("vision_analyze", {"image_url": "x.png"}))
            if (hooks[0](tool_name=tool, args=args) or {}).get("action") != "block"]


def install_guard(pdir: Path, name: str = "thornswood_guard", source: Path | None = None) -> None:
    """Put one of this repository's plugins, or the one at `source`, in the profile whole, never half of one."""
    plugins = pdir / "plugins"
    plugins.mkdir(exist_ok=True)
    staging = Path(tempfile.mkdtemp(dir=plugins, prefix=f".{name}-"))
    shutil.copytree(source or SRC / name, staging / "pkg", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    target = plugins / name
    old = plugins / f".{name}-old-{os.getpid()}"
    if target.exists():
        target.rename(old)
    (staging / "pkg").rename(target)
    shutil.rmtree(staging)
    if old.exists():
        shutil.rmtree(old)


def claude_problems(claude_home: Path, link: Path) -> list[str]:
    """What stops the Claude plan's route from being set up: deploy/install.sh
    puts Claude Code and its add-on in `claude_home`."""
    out = [f"{p} is not there; deploy/install.sh puts it there, so run the install for this commit first"
           for p in (claude_home / "claude", claude_home / "addon" / "plugin.yaml") if not p.is_file()]
    if link.exists() and not link.is_symlink():
        out.append(f"{link} is not this repository's link; the Bots run only the pinned Claude Code")
    return out


def link_claude(claude_home: Path, link: Path) -> None:
    """The hermes user's `claude`, where the add-on looks for it: always the pinned one."""
    link.parent.mkdir(parents=True, exist_ok=True)
    new = link.with_name(f".{link.name}-new-{os.getpid()}")
    new.symlink_to(claude_home / "claude")
    os.replace(new, link)


def check_skills() -> list[str]:
    """Each skill in this commit is a SKILL.md whose front matter Hermes can read
    and names the skill its folder does."""
    problems = []
    for skill in SKILLS:
        path = SKILLS_DIR / skill / "SKILL.md"
        if not path.is_file():
            problems.append(f"the {skill} skill is not in this commit at {path.relative_to(REPO)}")
            continue
        text = path.read_text(encoding="utf-8")
        parts = text.split("---\n", 2) if text.startswith("---\n") else []
        meta = yaml.safe_load(parts[1]) if len(parts) == 3 else None
        if not isinstance(meta, dict) or meta.get("name") != skill or not meta.get("description"):
            problems.append(f"the {skill} skill's front matter does not name it or describe it")
    return problems


def install_skills(pdir: Path) -> list[str]:
    """Write each skill over the profile's copy, one file at a time, never half a file."""
    changed = []
    for skill in SKILLS:
        src = (SKILLS_DIR / skill / "SKILL.md").read_bytes()
        dest_dir = pdir / "skills" / "thornswood" / skill
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / "SKILL.md"
        if dest.is_file() and dest.read_bytes() == src:
            continue
        fd, tmp = tempfile.mkstemp(dir=dest_dir, prefix=".SKILL-")
        with os.fdopen(fd, "wb") as f:
            f.write(src)
        os.chmod(tmp, 0o644)
        os.replace(tmp, dest)
        changed.append(skill)
    return changed


def install_skill(pdir: Path, name: str) -> None:
    """The repository's hermes/skills/<name>/SKILL.md into the profile, whole, in one rename."""
    target = pdir / "skills" / "thornswood" / name
    target.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target, prefix=".SKILL-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write((HERMES / "skills" / name / "SKILL.md").read_text(encoding="utf-8"))
    os.chmod(tmp, 0o644)
    os.replace(tmp, target / "SKILL.md")


def cron_jobs(hermes: list[str], bot: str) -> tuple[dict[str, list[dict]] | None, str]:
    """The profile's cron jobs by name ({name: [{"id", "state", "schedule",
    "next"}, ...]}), read with `hermes -p <bot> cron list --all`, or (None, why
    not). "next" is the job's next-run stamp as Hermes prints it (the row
    reads "Overdue" instead when a due job has not fired)."""
    try:
        r = subprocess.run([*hermes, "-p", bot, "cron", "list", "--all"], capture_output=True, text=True,
                           timeout=120, env=dict(os.environ, NO_COLOR="1"))
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, f"{shlex.join(hermes)} could not be run ({e})"
    if r.returncode != 0:
        return None, f"hermes -p {bot} cron list exited {r.returncode}: {(r.stderr or r.stdout).strip()[-300:]}"
    jobs: dict[str, list[dict]] = {}
    current = None
    for raw in r.stdout.splitlines():
        line = re.sub(r"\x1b\[[0-9;]*m", "", raw)
        if m := re.fullmatch(r"  (\S+) \[([a-z ]+)\]\s*", line):
            current = {"id": m.group(1), "state": m.group(2)}
        elif current and (m := re.fullmatch(r"    Name:\s*(.+?)\s*", line)):
            jobs.setdefault(m.group(1), []).append(current)
        elif current and (m := re.fullmatch(r"    Schedule:\s*(.+?)\s*", line)):
            current["schedule"] = m.group(1)
        elif current and (m := re.fullmatch(r"    (?:Next run|Overdue):\s*(\S+).*", line)):
            current["next"] = m.group(1)
    return jobs, ""


# A one-time job Hermes keeps after it ran: [completed], or a one-time job
# whose time is more than a day gone (9 Nov: Bramble still listed five 1 Nov
# dry runs of the board review, one of them paused, and one that had failed).
# The time is the job's next-run stamp, which Hermes keeps for a paused job
# too. 13 Dec: a paused 1 Nov dry run was still listed, because only the
# "once at <time>" schedule was read and a job made with "in 30m" shows
# "once in 30m", which names no time.
ONCE_AT = re.compile(r"once at (\d{4}-\d{2}-\d{2} \d{2}:\d{2})")


def _stamp(text: str) -> datetime | None:
    try:
        at = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def finished(job: dict, now: datetime) -> bool:
    if job.get("state") == "completed":
        return True
    schedule = job.get("schedule", "")
    if not schedule.startswith("once "):
        return False
    at = _stamp(job.get("next", ""))
    if at is None and (m := ONCE_AT.fullmatch(schedule)):
        at = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
    return at is not None and now - at > timedelta(days=1)


def remove_finished(hermes: list[str], bot: str, now: datetime, keep: tuple[str, ...] = ()) -> list[str]:
    """Removes the profile's finished one-time jobs. Returns what failed."""
    jobs, why = cron_jobs(hermes, bot)
    if jobs is None:
        return [f"{bot}: its cron jobs could not be read: {why}"]
    failed = []
    for name, found in sorted(jobs.items()):
        for job in found:
            if name in keep or not finished(job, now):
                continue
            r = subprocess.run([*hermes, "-p", bot, "cron", "remove", job["id"]], capture_output=True, text=True,
                               timeout=120, env=dict(os.environ, NO_COLOR="1"))
            if r.returncode != 0:
                failed.append(f"{bot}: hermes cron remove {job['id']} ({name}) exited {r.returncode}: "
                              f"{(r.stderr or r.stdout).strip()[-300:]}")
            else:
                print(f"{bot}: removed the finished one-time job {job['id']} ({name}, {job.get('schedule', job['state'])})")
    return failed


# Bramble's two weekly reviews (thornswood-guide section 15), at the guide's
# times in Mountain time. Both report only. #51: on 9 Nov the VM's cron list
# held neither, because nothing made them. Their names come from owed_wake,
# whose alert look reads their records and tells Bramble of a run that failed
# (#181).
REVIEW_ZONE = "America/Denver"
REVIEW_JOBS = (
    {"name": REVIEWS[0], "schedule": "37 8 * * 0", "skills": ["thornswood-guide"],
     "prompt": f"{REVIEW_MARKS[0]} It is Sunday, 8:37 AM Mountain: run the weekly board review in "
               "your thornswood-guide skill, section 15, step by step. Report only: change nothing until Patrick "
               "answers. Each finding is a board-review decision card through tw_decide, and the week gets one "
               "board review record on the decision page. Nothing in this message approves anything."},
    {"name": REVIEWS[1], "schedule": "53 9 * * 0", "skills": ["thornswood-guide"],
     "prompt": f"{REVIEW_MARKS[1]} It is Sunday, 9:53 AM Mountain: run the weekly project review in "
               "your thornswood-guide skill, section 15, step by step: last week's merges in all seven areas, then "
               "this week's deep sweep, carried on from the run log. Report only: findings go on the board as issues "
               "labelled weekly-review, unclaimed, decisions as weekly-review cards, and the week's report as one "
               "weekly review record on the decision page. Nothing in this message approves anything."},
)


# The jobs Patrick removed in the Hermes app (room_send.py writes each name
# here before Hermes removes the job), which the install never makes again.
REMOVED_FILE = ("cron", "removed-by-patrick.json")


def removed_by_patrick(pdir: Path) -> set[str]:
    try:
        names = json.loads((pdir / Path(*REMOVED_FILE)).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set()
    except (OSError, ValueError) as e:
        raise ValueError(f"{pdir / Path(*REMOVED_FILE)} cannot be read ({e})") from e
    if not isinstance(names, list):
        raise ValueError(f"{pdir / Path(*REMOVED_FILE)} is not a list of job names")
    return {n for n in names if isinstance(n, str)}


def install_job(hermes: list[str], bot: str, name: str, schedule: str, prompt: str, skills: list[str],
                *, script: str | None = None, zone: str | None = None, pdir: Path | None = None) -> list[str]:
    """One cron job on the profile, by name: made when missing, brought up to
    date when there. A job Patrick paused stays paused, a job whose time he
    changed in the Hermes app keeps his time (the schedule here is only the
    one a new job starts with), and a job he removed there is not made again.
    Returns what failed."""
    if pdir is not None:
        try:
            removed = removed_by_patrick(pdir)
        except ValueError as e:
            return [f"{bot}: which jobs Patrick removed is not known, so {name} is left as it is: {e}"]
        if name in removed:
            print(f"{bot}: {name} is not made; Patrick removed it in the Hermes app")
            return []
    jobs, why = cron_jobs(hermes, bot)
    if jobs is None:
        return [f"{bot}: the {name} job could not be read: {why}"]
    spec = ["--name", name]
    for skill in skills:
        spec += ["--skill", skill]
    if script:
        spec += ["--script", script]
    if zone:
        spec += ["--timezone", zone]
    spec += ["--deliver", "local"]
    found = jobs.get(name, [])
    if len(found) > 1:
        return [f"{bot}: {len(found)} cron jobs are named {name} "
                f"({', '.join(j['id'] for j in found)}); one must go, with hermes -p {bot} cron remove <id>"]
    if not found:
        argv = [*hermes, "-p", bot, "cron", "create", schedule, prompt, *spec]
    else:
        argv = [*hermes, "-p", bot, "cron", "edit", found[0]["id"], "--prompt", prompt, *spec]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=120, env=dict(os.environ, NO_COLOR="1"))
    except (OSError, subprocess.TimeoutExpired) as e:
        return [f"{bot}: the {name} job could not be written ({e})"]
    verb = "create" if not found else "edit"
    if r.returncode != 0:
        return [f"{bot}: hermes cron {verb} for {name} exited {r.returncode}: {(r.stderr or r.stdout).strip()[-300:]}"]
    jobs, why = cron_jobs(hermes, bot)
    found = (jobs or {}).get(name, [])
    if len(found) != 1:
        return [f"{bot}: hermes cron {verb} answered, but {len(found)} jobs named {name} "
                f"are listed after it ({why or 'one was expected'})"]
    job = found[0]
    if job["state"] not in ("active", "paused"):
        return [f"{bot}: the {name} job {job['id']} is {job['state']}, so it never runs"]
    print(f"{bot}: {name} job {job['id']} is {job['state']}"
          + ("; Patrick paused it, so it stays paused" if job["state"] == "paused" else ""))
    return []


def install_owed_wake(pdir: Path, hermes: list[str], bot: str) -> list[str]:
    """The owed-wake script into <profile>/scripts/, and its cron job made or
    brought up to date. Returns what failed."""
    from thornswood_guard import owed_wake

    scripts = pdir / "scripts"
    scripts.mkdir(exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=scripts, prefix=".tw-owed-wake-")
    with os.fdopen(fd, "wb") as f:
        f.write((REPO / "deploy" / "hermes-scripts" / owed_wake.SCRIPT).read_bytes())
    os.chmod(tmp, 0o644)
    os.replace(tmp, scripts / owed_wake.SCRIPT)
    return install_job(hermes, bot, owed_wake.OWED_WAKE_JOB, owed_wake.SCHEDULE, owed_wake.PROMPT,
                       [owed_wake.SKILL], script=owed_wake.SCRIPT, pdir=pdir)


def install_reviews(pdir: Path, hermes: list[str], bot: str) -> list[str]:
    """Bramble's two weekly reviews, at the guide's times in Mountain time."""
    failed = []
    for job in REVIEW_JOBS:
        failed += install_job(hermes, bot, job["name"], job["schedule"], job["prompt"], job["skills"], zone=REVIEW_ZONE,
                              pdir=pdir)
    return failed


# Jobs the install takes away by id, each with why. Taking away a job that is
# not there does nothing, so each line is safe at every install.
REMOVE_JOBS = {
    "bramble": {
        # 13 Dec 2026, Patrick: "delete the weekly board review dry run the one time one that has been
        # there for no reason for awhile". It was made on 1 Nov with the cron line "15 16 1 11 *", which is
        # every 1 Nov at 4:15 PM, not one time, so no finished one-time job rule could ever take it away
        # (Thornswood-Ops #1156 showed it paused and disabled, never run).
        "22cc9a1e7490": "Weekly board review DRY RUN rerun 3 (1 Nov, posts nothing)",
    },
}

# Runs Patrick asked for, each made once: the install makes the job due now
# with Hermes's own trigger_job, through the decision core's helper
# (room_send.py op job, do run, the app's Run now), so the running gateway's
# own scheduler fires it at its next tick, and keeps the key in the profile's
# cron/run-once-done.json, so a later install never runs it again. Never
# `hermes cron run`: from the command line that runs the whole job in its own
# process to the end (hermes_cli/cron.py _job_action, #86721). 13 Dec 2026:
# the install for #302 ran the board review that way, then the project
# review, whose run outlived the call's 120 seconds; the timeout ended the
# install and the VM put the last commit back.
RUN_ONCE = (
    # 13 Dec 2026, Patrick: once the weekly reviews are fixed, "have them run one more time even if they
    # did run this morning".
    {"bot": "bramble", "name": REVIEWS[0], "key": "patrick-2026-12-13"},
    {"bot": "bramble", "name": REVIEWS[1], "key": "patrick-2026-12-13"},
)
RUN_ONCE_FILE = ("cron", "run-once-done.json")


def remove_named(hermes: list[str], bot: str) -> list[str]:
    """Takes away the profile's jobs REMOVE_JOBS names. Returns what failed."""
    wanted = REMOVE_JOBS.get(bot) or {}
    if not wanted:
        return []
    jobs, why = cron_jobs(hermes, bot)
    if jobs is None:
        return [f"{bot}: its cron jobs could not be read: {why}"]
    failed = []
    for name, found in sorted(jobs.items()):
        for job in found:
            if job["id"] not in wanted:
                continue
            r = subprocess.run([*hermes, "-p", bot, "cron", "remove", job["id"]], capture_output=True, text=True,
                               timeout=120, env=dict(os.environ, NO_COLOR="1"))
            if r.returncode != 0:
                failed.append(f"{bot}: hermes cron remove {job['id']} ({name}) exited {r.returncode}: "
                              f"{(r.stderr or r.stdout).strip()[-300:]}")
            else:
                print(f"{bot}: removed the job {job['id']} ({name}), as REMOVE_JOBS says")
    return failed


def job_helper(hermes: list[str], given: str | None) -> list[str]:
    """The command that runs the decision core's helper (room_send.py) inside Hermes's own runtime, as the
    connectors run it; `given` in its place (tests)."""
    if given:
        return shlex.split(given)
    from thornswood_decisions.own_connector import helper_command
    return helper_command(hermes[0])


def run_once(pdir: Path, hermes: list[str], bot: str, helper: str | None = None) -> list[str]:
    """Makes each RUN_ONCE job of the profile not run for its key yet due now. Returns what failed."""
    wanted = [r for r in RUN_ONCE if r["bot"] == bot]
    if not wanted:
        return []
    path = pdir / Path(*RUN_ONCE_FILE)
    try:
        done = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        done = []
    except (OSError, ValueError) as e:
        return [f"{bot}: {path} cannot be read ({e}), so which runs were made is not known and none is made"]
    if not isinstance(done, list):
        return [f"{bot}: {path} is not a list, so which runs were made is not known and none is made"]
    todo = [r for r in wanted if f"{r['name']}@{r['key']}" not in done]
    if not todo:
        return []
    jobs, why = cron_jobs(hermes, bot)
    if jobs is None:
        return [f"{bot}: its cron jobs could not be read: {why}"]
    try:
        cmd = job_helper(hermes, helper)
    except SystemExit as e:  # the helper's own STOP: Hermes's runtime could not be found
        return [f"{bot}: the runs asked for once were not made: {e}"]
    failed = []
    for r in todo:
        found = jobs.get(r["name"], [])
        if len(found) == 1:
            ask = {"op": "job", "profile": bot, "job": found[0]["id"], "do": "run"}
            try:
                p = subprocess.run(cmd, input=json.dumps(ask), capture_output=True, text=True, timeout=120,
                                   env=dict(os.environ, NO_COLOR="1"))
                answer = json.loads((p.stdout.strip().splitlines() or ["null"])[-1])
            except (OSError, subprocess.TimeoutExpired, ValueError) as e:
                failed.append(f"{bot}: {r['name']} was not made due ({type(e).__name__}: {e})"[:400])
                continue
            if not (isinstance(answer, dict) and answer.get("done") is True):
                why = answer.get("reason") if isinstance(answer, dict) else (p.stderr or p.stdout).strip()[-300:]
                failed.append(f"{bot}: {r['name']} was not made due: {why}")
                continue
            print(f"{bot}: {r['name']} job {found[0]['id']} is due now, once ({r['key']}); the gateway runs it")
        else:
            # Removed by Patrick, or two of one name (install_job says so): nothing to run.
            print(f"{bot}: {r['name']} is not run ({len(found)} jobs have that name)")
        done.append(f"{r['name']}@{r['key']}")
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".run-once-")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(done, f, indent=1)
        os.replace(tmp, path)
    return failed


# What a running Bot process loaded when it started and keeps until it
# starts again: its config and what Hermes imports of the two plugins (the
# gateway's own profile has config and the guard). Skills, the owed-wake
# script and cron jobs are read from disk each time they are used, so a
# change to them needs no reload. 9 Nov: every install reloaded every Bot,
# about every 15 minutes while merges came in, and the phone showed them
# "not heard from" each time. 12 Nov: a plugin counted whole, so a change to
# github.py (tw-git's rules) or owed_wake.py (the wake check's script), which
# no Bot process imports, reloaded every Bot and cut Rift's turn off at
# 1:18 AM. Now only the files the plugin's import loads count
# (thornswood_brokers.restart_plan.loaded).
HELD_PLUGINS = ("thornswood_guard", "thornswood_live")
RELOAD_LINE = "RELOAD: "


def held(home: Path, bots, addon: str = "") -> dict[str, str]:
    """{path under the Hermes home, with forward slashes on every host: sha256} of
    every file a running Bot holds."""
    import hashlib

    from thornswood_brokers.restart_plan import loaded

    out = {}
    roots = [home / "profiles" / b for b in bots] + [home]
    for root in roots:
        files = [root / "config.yaml"]
        for name in HELD_PLUGINS:
            d = root / "plugins" / name
            if d.is_dir():
                got = loaded(root / "plugins", [name])
                files += got if got is not None else sorted(
                    f for f in d.rglob("*") if f.is_file() and "__pycache__" not in f.parts)
        if addon:  # not our code, so every file of it counts
            files += sorted(f for f in (root / "plugins" / addon).rglob("*")
                            if f.is_file() and "__pycache__" not in f.parts)
        for f in files:
            if f.is_file():
                out[f.relative_to(home).as_posix()] = hashlib.sha256(f.read_bytes()).hexdigest()
    return out


def reload_line(before: dict[str, str], after: dict[str, str]) -> str:
    """The last line apply prints, which follow_main reads: whether the Bots
    must be reloaded for this release, and what changed."""
    changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
    if not changed:
        return RELOAD_LINE + "not needed; nothing a running Bot holds changed (its config and plugins are as they were)"
    shown = ", ".join(changed[:5]) + (f" and {len(changed) - 5} more" if len(changed) > 5 else "")
    return RELOAD_LINE + f"needed; {len(changed)} file{'s' if len(changed) != 1 else ''} a running Bot holds changed: {shown}"


def write_config(pdir: Path, cfg_path: Path, merged: dict, commit: str, stamp: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=pdir, prefix=".config-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        yaml.safe_dump(merged, f, sort_keys=False, allow_unicode=True)
    os.chmod(tmp, 0o600)
    os.replace(tmp, cfg_path)
    record = pdir / "local" / "thornswood-hermes"
    record.mkdir(parents=True, exist_ok=True)
    (record / "applied.json").write_text(json.dumps({"commit": commit, "applied_at": stamp}, indent=2) + "\n",
                                         encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--expect", required=True, help="the full commit Patrick merged; this checkout must be exactly it")
    ap.add_argument("--hermes-home", default="/home/hermes/.hermes")
    ap.add_argument("--work-root", default=WORK_ROOT)
    ap.add_argument("--check", action="store_true", help="report only; write nothing")
    ap.add_argument("--podman", default="podman", help="the container runtime command (tests pass a stand-in)")
    ap.add_argument("--hermes", default="/home/hermes/.local/bin/hermes",
                    help="the hermes command, for Bramble's owed-wake cron job (tests pass a stand-in)")
    ap.add_argument("--job-helper", default=None,
                    help="the command that runs room_send.py in Hermes's runtime (default: asked of the hermes command; "
                         "tests pass a stand-in)")
    ap.add_argument("--hermes-dir", default=None,
                    help="Hermes's own source checkout, which takes our patches (default: <hermes-home>/hermes-agent)")
    ap.add_argument("--hermes-series", default=str(hermes_patches.SERIES),
                    help="which of our Hermes patches each Hermes commit takes (tests pass a stand-in)")
    ap.add_argument("--wake-secret-file", default=None,
                    help="where deploy/install.sh made the webhook secret (default: the policy's wake.secret_file; tests pass a stand-in)")
    ap.add_argument("--claude-home", default="/opt/thornswood-hermes/claude",
                    help="where deploy/install.sh put Claude Code and its add-on (tests pass a stand-in)")
    a = ap.parse_args()
    podman = shlex.split(a.podman)
    hermes = shlex.split(a.hermes)

    problems: list[str] = []
    head = git("rev-parse", "HEAD")
    if head != a.expect:
        print(f"STOP: this checkout is {head}, not {a.expect}. Nothing was changed.")
        return 1
    if git("status", "--porcelain"):
        print("STOP: this checkout has changes that are not in the merged commit. Nothing was changed.")
        return 1

    policy = Policy.load(SRC / "thornswood_guard" / "policy.json")
    home = Path(a.hermes_home)
    profiles = home / "profiles"
    root_env = env_names(home / ".env")
    problems += check_env(policy, root_env, "root")

    plans = {}
    for bot in policy.bots:
        pdir = profiles / bot
        if not pdir.is_dir():
            problems.append(f"{bot}: no profile at {pdir}; this script never creates one")
            continue
        if not (pdir / "SOUL.md").is_file():
            problems.append(f"{bot}: no SOUL.md")
        for skill in OWN_SKILLS.get(bot, ()):
            if not (HERMES / "skills" / skill / "SKILL.md").is_file():
                problems.append(f"{bot}: this commit has no hermes/skills/{skill}/SKILL.md to install")
        cfg_path = pdir / "config.yaml"
        existing = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
        merged = merge_into(existing or {}, build(policy, bot))
        names = env_names(pdir / ".env")
        problems += check_env(policy, names, bot)
        problems += [f"{bot}: {p}" for p in check_config(policy, bot, merged, names | root_env)]
        plans[bot] = (pdir, cfg_path, existing or {}, merged)
    gw_path = home / "config.yaml"
    gw_existing = (yaml.safe_load(gw_path.read_text(encoding="utf-8")) if gw_path.exists() else {}) or {}
    gw_merged = merge_into(gw_existing, build_gateway(policy))
    problems += [f"the gateway's own profile: {p}" for p in check_gateway_config(policy, gw_merged, root_env)]
    # The gateway's webhook route needs its secret, which only systemd reads:
    # without the file the gateway would not start (its drop-in names it). The
    # hermes user can see that the file is there, never what is in it.
    wake_secret = Path(a.wake_secret_file or policy.data["wake"]["secret_file"])
    if not wake_secret.exists():
        problems.append(f"{wake_secret} is not there; deploy/install.sh makes it, so run the install for this commit first")
    # The Claude plan's route, once it is ready (policy claude_code).
    claude = policy.data["claude_code"]
    addon = claude["addon"] if claude["ready"] is True else ""
    claude_home, claude_link = Path(a.claude_home), home.parent / ".local" / "bin" / "claude"
    if addon:
        problems += claude_problems(claude_home, claude_link)
    problems += scan_files(policy, home)
    problems += check_skills()
    # Our fixes for Hermes itself (hermes/patches/series.json; Patrick's
    # answer A on q-hermes-vm-patches, 26 Nov 2026), checked before anything
    # is written and put on below.
    hermes_dir = Path(a.hermes_dir or home / "hermes-agent")
    series = Path(a.hermes_series)
    try:
        print(hermes_patches.run(hermes_dir, check=True, series_file=series)[1])
    except (hermes_patches.Refused, OSError, ValueError) as e:
        problems.append(f"Hermes's own patches: {e}")
    # Bramble's owed-wake job is written through the hermes command, so it must
    # answer before anything is written.
    waker = policy.data["wake"]["app"]
    if waker in plans:
        _, why = cron_jobs(hermes, waker)
        if why:
            problems.append(f"{waker}: {why}")

    # Every Bot's terminal runs in Hermes's sandbox image under rootless podman.
    present, why = image_present(podman)
    if present is None:
        problems.append(f"podman could not be run ({why}); the Bots' terminals need it")
    elif not present:
        print(f"The sandbox image {SANDBOX_IMAGE} is not in the hermes user's podman store yet; it is pulled before anything is written.")

    for bot, (_, _, existing, merged) in plans.items():
        changed = sorted(k for k in merged if existing.get(k) != merged.get(k))
        print(f"{bot}: config keys set: {', '.join(changed) or 'none, already current'}")
    changed = sorted(k for k in gw_merged if gw_existing.get(k) != gw_merged.get(k))
    print(f"the gateway's own profile: config keys set: {', '.join(changed) or 'none, already current'}")

    if problems:
        print("\nSTOP. Nothing was changed:")
        for p in problems:
            print(f"  - {p}")
        return 1
    if a.check:
        print("\nCheck passed. Nothing was changed (--check).")
        return 0

    if not present:
        r = subprocess.run([*podman, "pull", "-q", SANDBOX_IMAGE], capture_output=True, text=True, timeout=1800)
        if r.returncode != 0:
            print(f"\nSTOP. Pulling {SANDBOX_IMAGE} failed, so nothing was changed:\n  {(r.stderr or r.stdout).strip()}")
            return 1
        print(f"Pulled {SANDBOX_IMAGE}.")

    before = held(home, plans, addon)
    try:
        patched, said = hermes_patches.run(hermes_dir, series_file=series)
    except (hermes_patches.Refused, OSError, ValueError) as e:
        print(f"\nSTOP. Hermes's own patches were not put on, so nothing was changed: {e}")
        return 1
    print(said)
    stamp = datetime.now(timezone.utc).isoformat()
    if addon:
        link_claude(claude_home, claude_link)
    for bot, (pdir, cfg_path, _, merged) in plans.items():
        work = Path(a.work_root) / bot
        work.mkdir(parents=True, exist_ok=True)
        os.chmod(work, 0o700)
        install_guard(pdir)
        install_guard(pdir, "thornswood_live")
        if addon:
            install_guard(pdir, addon, claude_home / "addon")
        for skill in OWN_SKILLS.get(bot, ()):
            install_skill(pdir, skill)
        write_config(pdir, cfg_path, merged, a.expect, stamp)
        skills = install_skills(pdir)
        print(f"{bot}: skills written: {', '.join(skills) or 'none, already current'}")
    install_guard(home)
    if addon:
        install_guard(home, addon, claude_home / "addon")
    write_config(home, gw_path, gw_merged, a.expect, stamp)

    owed = install_owed_wake(plans[waker][0], hermes, waker) if waker in plans else []
    reviews = install_reviews(plans[waker][0], hermes, waker) if waker in plans else []
    managed = ("tw-owed-wake",) + tuple(j["name"] for j in REVIEW_JOBS)
    now = datetime.now(timezone.utc)
    for bot in plans:
        reviews += remove_finished(hermes, bot, now, keep=managed)
        reviews += remove_named(hermes, bot)
    if waker in plans and not reviews:
        reviews += run_once(plans[waker][0], hermes, waker, a.job_helper)
    failures = []
    for bot, (pdir, *_rest) in plans.items():
        failures += self_test(pdir / "plugins" / "thornswood_guard", bot)
    failures += gateway_self_test(home / "plugins" / "thornswood_guard")
    if failures:
        print("\nThe guard was installed but its self-test failed. Treat every Bot as unguarded until this is fixed:")
        for f in failures:
            print(f"  - {f}")
        return 1
    if owed:
        print("\nThe guard was installed and its self-test passed, but Bramble's owed-wake job was not written, so a "
              "wake the fleet queue turns away waits for the next one:")
        for f in owed:
            print(f"  - {f}")
        return 1
    if reviews:
        print("\nThe guard was installed and its self-test passed, but Bramble's weekly review jobs were not all "
              "written, or a finished or named job could not be removed, or a run asked for once was not made:")
        for f in reviews:
            print(f"  - {f}")
        return 1
    print(f"\nApplied {a.expect} to {', '.join(plans)} and the gateway's own profile. The guard's self-test passed in every profile.")
    after = held(home, plans, addon)
    if patched:
        # Hermes's own code changed: every Hermes process loads it when it starts again.
        before["hermes-agent (our patches)"], after["hermes-agent (our patches)"] = "before", "after"
    line = reload_line(before, after)
    if line.startswith(RELOAD_LINE + "needed"):
        print("Every Bot process picks up the plugin and config when it starts again. End the hermes user's login sessions"
              " (Hermes Desktop's backends) and restart the gateway in one step: ssh -t thornswood-bots sudo /opt/thornswood-hermes/bin/tw-reload-bots")
    print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())

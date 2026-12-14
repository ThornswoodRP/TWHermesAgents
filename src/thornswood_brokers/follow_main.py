"""The VM follows main by itself (Patrick's answer A on q-retire-hermes-one,
31 Oct, #2862): no other machine sends it a commit.

Runs as root from tw-follow-main.timer. Each run:

  1. fetches main of TWHermesAgents over ssh with the VM's own read-only
     deploy key (/etc/thornswood/hermes-read-key, root's alone; GitHub lets a
     deploy key read one repository and, without "Allow write access", never
     write), against GitHub's published host keys only;
  2. stops there when main is the commit already installed, or is a commit
     that already failed here (a failure is said once and fixed by a new
     merge, never tried again in the hope it passes);
  3. puts main's commit in a root-owned release folder, as
     install-on-oracle.sh did;
  4. runs the whole test suite at that commit, as the tw-ci user, with no
     network, and installs nothing if one test fails; of a red suite only
     its count and the names of the tests that failed leave the VM;
  5. runs that release's deploy/install.sh and, once the decision core is
     installed here (its /etc/thornswood/tw-decide.env is there), that
     release's deploy/decisions/install.sh too, so the core's process, venv,
     units and store move with the code under /opt/thornswood-hermes/current
     (1 Nov: without it the feeds and the connector ran the new release
     while the core kept the old one); then apply.py as hermes (its own
     checks first, as send-to-oracle.sh did), reloads every Bot process with
     tw-reload-bots (the hermes user's login sessions end and the gateway
     restarts, since a gateway restart alone left Desktop's turns on the old
     tool list on 31 Oct) when apply.py says a file a running Bot holds
     changed or the install changed the gateway's unit, and runs the canary.
     Before the install, new turns are held and running ones end (#52); the
     hold ends after the reload, or straight away when none is needed (9 Nov:
     every install reloaded every Bot, about every 15 minutes while merges
     came in);
  6. if any of 5 fails, installs and applies the release that was running
     before, the same way, and says both. When the failed release migrated
     the core's store past what the earlier release knows, the core's units
     stop and the failed release's own `tw-decide downgrade` puts the store
     back first, as tw-decide; when it refuses (the store holds what the
     older schema cannot), nothing is put back and the core starts again on
     the newer release. Units of the core that the earlier release does not
     ship are stopped and disabled before it goes back in.

What it did is in /var/lib/thornswood/follow-main.json and the journal, and
everything each step printed, whether it passed or not, is in
/var/lib/thornswood/follow-main/<commit>.log (root's alone; the newest
LOGS_KEPT stay). 2 Nov, #68: the install passed, the follower kept only its
summary line, and the card asking for three of the install's PASS lines
could not be answered from the VM.

Each result also goes to GitHub (ThornswoodRP/Thornswood#5564: a failed
install went unseen from 4 Nov to 8 Nov, because the file above is root's
alone). The follower hands it to tw-git, the VM's one GitHub writer, as
vm_install (vm_report.py), which writes it on the ops repository's ledger
issue and keeps a board issue open while the VM is not installing main. A
result is held in follow-main.json's report_pending until tw-git has taken
it, and goes first at the next run when tw-git did not answer: the result
is a message that has to arrive, so it waits in an outbox the way a letter
does, and tw-git finds each write before it makes it, so a result sent again
after a lost answer is written once. Only a new result is sent: a commit
that already failed, or a fetch that fails the same way again, sends nothing.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath
from typing import Callable

from thornswood_guard.policy import Policy

from . import release_retention, reload, restart_plan, wire
from .proxy import load_env

Run = Callable[..., subprocess.CompletedProcess]
LOGS_KEPT = 20
CONNECTOR = "tw-decide-connector.service"
# The line in the connector's unit that leaves its Bot Chat turns running
# when it stops (TWHermesAgents #163, deploy/decisions/tw-decide-connector.service).
TURNS_OUTLIVE = "KillMode=process"
# The line scripts/apply.py ends with (apply.RELOAD_LINE).
RELOAD_LINE = "RELOAD: "
# What Anthropic says of route 2's key, asked with the one call that costs
# nothing: its models list (8 Nov, policy admission_proxy.ready).
ANTHROPIC_VERSION = "2023-06-01"
KEY_SHAPE = re.compile(r"sk-ant-[A-Za-z0-9_-]+")


def _text(b) -> str:
    return b.decode("utf-8", "replace") if isinstance(b, (bytes, bytearray)) else (b or "")


# A failed test as unittest names it, and nothing else of the output: its
# method and where it is, which are names in this repository and no secret.
# Written with no ": ", since Stop.reason cuts the sentence at the first one.
FAILED_TEST = re.compile(r"^(?:FAIL|ERROR): ([A-Za-z_]\w*) \(([A-Za-z_][\w.]*)\)$")


def failed_tests(out: str, most: int = 3) -> str:
    """The tests a red suite names, for the sentence that leaves the VM:
    each as module.Class.method, at most `most` and how many more. Every
    other line of the output stays on the VM."""
    names = []
    for line in out.splitlines():
        m = FAILED_TEST.match(line.strip())
        if m:
            where, name = m.group(2), m.group(1)
            full = where if where.endswith("." + name) else f"{where}.{name}"
            if full not in names:
                names.append(full)
    if not names:
        return ""
    more = f" and {len(names) - most} more" if len(names) > most else ""
    return ", ".join(names[:most]) + more


class Stop(Exception):
    """A step failed: its sentence, and the step's name."""

    def __init__(self, step: str, why: str):
        super().__init__(why)
        self.step = step

    @property
    def reason(self) -> str:
        """The sentence without the output a command printed (everything after
        its first ": "), which is what may leave the VM."""
        return str(self).split(": ", 1)[0]


def packages_in(release: Path) -> Path:
    """Where a release keeps its Python packages, as its own deploy/layout.json says,
    so this copy reads another release's code wherever that release keeps it. A
    release made before the file existed keeps them at its root."""
    try:
        packages = json.loads((release / "deploy" / "layout.json").read_text(encoding="utf-8"))["packages"]
    except FileNotFoundError:
        return release
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise Stop("put back", f"{release.name[:12]}'s deploy/layout.json does not say where its packages are ({exc})")
    rel = PurePosixPath(packages) if isinstance(packages, str) else None
    if rel is None or rel.is_absolute() or ".." in rel.parts:
        raise Stop("put back", f"{release.name[:12]}'s deploy/layout.json names {packages!r}, not a folder inside it")
    return release / rel


class Follower:
    def __init__(self, policy: Policy, *, run: Run = subprocess.run, root: Path = Path("/"),
                 say: Callable[[str], None] = print, report: Callable[[dict], object] | None = None,
                 drain: Callable[[], object] | None = None, end_hold: Callable[[], object] | None = None,
                 ask_key: Callable[[str, str], tuple[int, str]] | None = None):
        self.p = policy
        # Anthropic's answer to route 2's key (credits_key), or a test's stand-in.
        self.ask_key_ = ask_key or ask_anthropic
        # Before the install restarts the brokers and the reload the gateway,
        # new turns are held and running ones end (#52; tw-reload-bots ends
        # the hold). A test's stand-in, or tw-policy as root.
        self.drain_ = drain or (lambda: reload.drain(self._ask_policy, time.sleep, self.say))
        self.end_hold_ = end_hold or self._end_hold
        # tw-git's vm_install, or a test's stand-in.
        self.report_ = report or (lambda args: wire.call(self.socket("git"), "vm_install", args))
        self.r = policy.data["follow_main"]
        self.run_ = run
        self.root = root
        self.say = say
        self.opt = self._at(policy.data["brokers"]["install_root"])
        self.mirror = self._at(self.r["mirror"])
        self.state_file = self._at(self.r["state_file"])
        self.hermes_releases = self._at(self.r["hermes_releases"])
        self.logs = self.state_file.parent / "follow-main"
        self.log: Path | None = None
        # Whether this run holds new turns (its drain), so the reload need not.
        self.held = False

    def socket(self, name: str) -> str:
        """A broker's socket as the installed release names it, read when it is
        used: an install can move it. 12 Nov 2026: #164 moved the brokers'
        sockets to /run/tw-brokers, and this run, started on the release
        before, asked the old path to end its hold on new turns, so no Bot
        started a turn until the hold ran out 24 minutes later. The policy
        this run started with names it only when the installed one cannot
        be read."""
        try:
            data = json.loads((packages_in((self.opt / "current").resolve()) / "thornswood_guard" / "policy.json")
                              .read_text(encoding="utf-8"))
            return str(data["brokers"]["sockets"][name]["path"])
        except (Stop, OSError, ValueError, KeyError, TypeError):
            return self.p.data["brokers"]["sockets"][name]["path"]

    def _ask_policy(self, op: str, args: dict) -> dict:
        """Ask tw-policy, as root, where the installed release says it is."""
        return wire.call(self.socket("policy"), op, args, timeout=30)

    def _end_hold(self) -> None:
        try:
            self._ask_policy("end_hold", {})
        except Exception as e:  # noqa: BLE001  the hold ends by itself at HOLD_MAX
            self.say(f"FAIL: tw-policy did not end the hold on new turns ({e}); it ends by itself within 40 minutes")

    def _at(self, path: str) -> Path:
        return self.root / path.lstrip("/")

    def sh(self, step: str, args: list[str], **kw) -> subprocess.CompletedProcess:
        if isinstance(kw.get("input"), bytes):
            c = self.run_(args, capture_output=True, **kw)
            c.stdout, c.stderr = (_text(c.stdout), _text(c.stderr))
        else:
            c = self.run_(args, capture_output=True, text=True, **kw)
        self.keep(step, args, c)
        if c.returncode != 0:
            tail = ((c.stdout or "") + (c.stderr or "")).strip()[-600:]
            raise Stop(step, f"{' '.join(args[:3])} ... exited {c.returncode}: {tail}")
        return c

    # -- the run's whole output
    def start_log(self, commit: str) -> None:
        """A log of this run's steps, at <state dir>/follow-main/<commit>.log;
        the newest LOGS_KEPT stay."""
        self.logs.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.logs, 0o700)
        self.log = self.logs / f"{commit}.log"
        fd = os.open(self.log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(f"=== {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} follow-main run for {commit}\n")
        old = sorted(self.logs.glob("*.log"), key=lambda q: q.stat().st_mtime, reverse=True)[LOGS_KEPT:]
        for q in old:
            q.unlink(missing_ok=True)

    def keep(self, step: str, args: list[str], c: subprocess.CompletedProcess) -> None:
        if self.log is None:
            return
        out, err = _text(c.stdout), _text(c.stderr)
        with open(self.log, "a", encoding="utf-8") as f:
            f.write(f"--- {step}: {' '.join(str(a) for a in args[:4])} (exit {c.returncode})\n")
            if out:
                f.write(out if out.endswith("\n") else out + "\n")
            if err:
                f.write(err if err.endswith("\n") else err + "\n")

    # -- state
    def state(self) -> dict:
        try:
            return json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return {}

    def record(self, **fields) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        data = {**self.state(), **fields, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n")
        os.replace(tmp, self.state_file)

    # -- the result, on GitHub
    def report(self, result: str, *, commit: str | None, step: str | None = None, reason: str | None = None,
               put_back: str | None = None, before: str | None = None, credits: str | None = None) -> None:
        """Hands one new result to tw-git, or holds it for the next run."""
        pending = {
            "result": result, "commit": commit, "step": step, "reason": reason, "put_back": put_back,
            "installed": self.installed(), "before": before,
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        box = self.box_access() if result == "installed" else None
        if box:
            pending["box"] = box
        grok = self.grok_lanes() if result == "installed" else None
        if grok:
            pending["grok"] = grok
        own = self.own_backup() if result == "installed" else None
        if own:
            pending["own_backup"] = own
        credits = credits if credits is not None else (self.credits_key() if result == "installed" else None)
        if credits:
            pending["credits"] = credits
        self.record(report_pending=pending, **({"credits_said": credits} if credits else {}))
        self.send_report()

    def box_access(self) -> dict | None:
        """What this install wrote of Patrick's own Hermes's way into the box (deploy/install.sh 6b):
        the public half of its key, its bridge token's SHA-256 and a login check, all public. None
        when the file is not there or not JSON; tw-git holds each field to its form."""
        try:
            data = json.loads(self._at(self.r["box_file"]).read_text())
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def own_backup(self) -> dict | None:
        """What this install turned off or found of a hand-made backup job for Patrick's own
        Hermes (deploy/install.sh 5e, Thornswood #9086): where each is, never what it runs.
        None when the file is not there, not JSON, or names nothing; tw-git holds each entry to
        its form."""
        where = self.r.get("own_backup_file")
        if not where:
            return None
        try:
            data = json.loads(self._at(where).read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or not (data.get("retired") or data.get("left")):
            return None
        return {k: data.get(k) or [] for k in ("retired", "left")}

    def grok_lanes(self) -> dict | None:
        """What this install wrote of the Grok lanes' computer (deploy/install.sh 6c, 8a; Thornswood
        #5933): whether its local computer is registered, whether its screen is open, the app's
        version and any problem. None when the file is not there or not JSON; tw-git holds each
        field to its form, and only those fields go out."""
        where = (self.p.data.get("grok_lanes") or {}).get("status_file")
        if not where:
            return None
        try:
            data = json.loads(self._at(where).read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        return {k: data.get(k) for k in ("ready", "screen", "version", "problem")}

    def credits_key(self) -> str | None:
        """Whether Anthropic takes route 2's key (13 Dec 2026: its first key went dead, every
        weekly review that fell to route 2 ended with "401 invalid x-api-key", and nothing the
        cloud reads said so). Root reads the key from the proxy's own file and asks Anthropic's
        models list, which costs nothing; only what Anthropic said goes out, never the key. None
        while policy has route 2 off."""
        ap = self.p.data.get("admission_proxy") or {}
        up = (ap.get("upstreams") or {}).get("credits") or {}
        if not (ap.get("ready") or {}).get("credits") or not up.get("url") or not up.get("key_env"):
            return None
        try:
            key = load_env(self._at(ap["env_file"])).get(up["key_env"], "")
        except OSError as e:
            return f"not checked ({ap['env_file']} could not be read: {e.strerror or e})"
        if not key:
            return f"not set ({ap['env_file']} has no {up['key_env']})"
        try:
            status, words = self.ask_key_(up["url"], key)
        except (OSError, ValueError) as e:
            return f"not checked (Anthropic did not answer: {e})"
        words = KEY_SHAPE.sub("<key>", " ".join(str(words or "").replace(key, "<key>").split()))[:160]
        if status == 200:
            return "accepted"
        if status == 401:
            return f"refused (401: {words or 'no words'})"
        return f"answered {status} ({words or 'no words'})"

    def watch_credits_key(self, installed: str, st: dict) -> None:
        """Between installs, says what Anthropic answers of route 2's key whenever that answer
        changes (13 Dec 2026: Patrick put a new key in at 2:17 PM, between two installs, and a
        check made only at an install would not have said whether it was taken until the next
        merge; a key that goes dead between merges would again go unseen)."""
        now = self.credits_key()
        if now and now != st.get("credits_said"):
            self.say(f"route 2's credits key: {now}")
            self.report("checked", commit=installed, credits=now)

    def send_report(self) -> None:
        pending = self.state().get("report_pending")
        if not pending:
            return
        try:
            self.report_(pending)
        except (wire.Refused, OSError, ValueError) as e:
            self.say(f"REPORT NOT SENT: tw-git did not take the {pending['result']} result of "
                     f"{(pending.get('commit') or 'main')[:12]} ({e}); it is held and goes first at the next run")
            return
        self.record(report_pending=None, reported=pending)
        self.say(f"reported: {pending['result']} for {(pending.get('commit') or 'main')[:12]} is on GitHub")

    def installed(self) -> str | None:
        cur = self.opt / "current"
        if not cur.is_symlink():
            return None
        name = Path(os.readlink(cur)).name
        return name if len(name) == 40 else None

    # -- steps
    def git(self, *args: str) -> list[str]:
        return ["git", "-c", "core.hooksPath=/dev/null", "-c", "protocol.file.allow=always",
                "-c", "safe.directory=*", "-c", "transfer.fsckObjects=true", *args]

    def fetch(self) -> str:
        if not self.mirror.exists():
            self.mirror.parent.mkdir(parents=True, exist_ok=True)
            self.sh("fetch", self.git("init", "-q", "--bare", str(self.mirror)))
        ssh = (f"ssh -i {self._at(self.r['read_key'])} -o IdentitiesOnly=yes -o BatchMode=yes "
               f"-o StrictHostKeyChecking=yes -o UserKnownHostsFile={self._at(self.r['known_hosts'])}")
        try:
            self.sh("fetch", self.git("-C", str(self.mirror), "fetch", "-q", self.r["url"], "+refs/heads/main:refs/heads/main"),
                    env={**os.environ, "GIT_SSH_COMMAND": ssh, "GIT_TERMINAL_PROMPT": "0"})
        except Stop as e:
            if "Permission denied" in str(e) or "publickey" in str(e):
                pub = self._at(self.r["read_key"] + ".pub")
                raise Stop("fetch", "GitHub refused the VM's read key. Add it to TWHermesAgents as a deploy key, "
                                    "with Allow write access left off: " + (pub.read_text().strip() if pub.exists() else str(pub)))
            raise
        return self.sh("fetch", self.git("-C", str(self.mirror), "rev-parse", "refs/heads/main")).stdout.strip()

    def release(self, commit: str) -> Path:
        dest = self.opt / "releases" / commit
        if dest.exists() and dest.stat().st_uid != 0 and self.root == Path("/"):
            raise Stop("release", f"{dest} exists and is not root's; look at it before anything runs from it")
        if not (dest / ".git").exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            self.sh("release", self.git("init", "-q", str(dest)))
        self.sh("release", self.git("-C", str(dest), "fetch", "-q", str(self.mirror), f"+{commit}:refs/remotes/origin/main"))
        self.sh("release", self.git("-C", str(dest), "-c", "advice.detachedHead=false", "checkout", "-q", "--force", "--detach", commit))
        self.sh("release", self.git("-C", str(dest), "clean", "-qfdx"))
        self.sh("release", ["chown", "-R", "root:root", str(dest)])
        self.sh("release", ["chmod", "-R", "go-w", str(dest)])
        return dest

    def tests(self, dest: Path, commit: str) -> str:
        # Not under /tmp or /var/tmp: PrivateTmp gives the run its own of both.
        base = self._at(self.r["ci_dir"])
        base.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix="run-", dir=str(base)))
        try:
            tree = work / "tree"
            self.sh("tests", self.git("clone", "-q", "--no-hardlinks", str(dest), str(tree)))
            self.sh("tests", ["chown", "-R", f"{self.r['ci_user']}:{self.r['ci_user']}", str(work)])
            c = self.run_(["systemd-run", "--quiet", "--wait", "--pipe", "--collect",
                           "-p", f"User={self.r['ci_user']}", "-p", "PrivateNetwork=yes", "-p", "PrivateTmp=yes",
                           "-p", "NoNewPrivileges=yes", "-p", f"WorkingDirectory={tree}",
                           "-p", f"Environment=HOME={work} PYTHONDONTWRITEBYTECODE=1",
                           "-p", f"RuntimeMaxSec={self.r['tests_minutes'] * 60}",
                           "python3", "-m", "unittest", "discover", "-s", "tests"],
                          capture_output=True, text=True)
            self.keep("tests", ["python3", "-m", "unittest", "discover"], c)
            out = (c.stdout or "") + (c.stderr or "")
            ran = [line for line in out.splitlines() if line.startswith("Ran ")]
            if c.returncode != 0:
                failed = failed_tests(out)
                which = f"; failed {failed}" if failed else ""
                raise Stop("tests", f"the suite fails at {commit[:12]} on the VM ({ran[-1] if ran else 'no count'}{which}): {out.strip()[-800:]}")
            return ran[-1] if ran else "Ran ? tests"
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def keeps(self, before: str | None, dest: Path) -> dict[str, bool]:
        """What the install may leave running (restart_plan): the brokers when
        nothing they load changed, and the connector when nothing it loads
        changed, the core's store does not migrate (a migration stops every
        worker of the core, 1 Nov), and the brokers either keep running or
        start again behind sockets systemd holds. And "turns": whether every
        running turn goes on through the install, so new ones need not be
        held: the brokers keep answering, the store does not migrate, and the
        connector either keeps running or, under a unit that stops only the
        connector itself (TURNS_OUTLIVE), leaves its Bot Chat turns running
        for the connector that starts next to pick up (#163).
        A release that cannot be read keeps nothing."""
        try:
            old = self.opt / "releases" / before if before else None
            changed = restart_plan.changed((old, packages_in(old)) if old else None, (dest, packages_in(dest)))
        except (Stop, OSError, SyntaxError, ValueError) as e:
            self.say(f"NOTE what this release changes could not be read ({e}); every process starts again")
            return {"brokers": False, "connector": False, "turns": False}
        migrates = self.migrates(dest)
        # A broker that made its own socket refused calls for a second or two
        # while it started again, and a turn whose ticket check (tw-policy's
        # touch) is refused is refused for the rest of the turn
        # (thornswood_guard.brokers.TurnGate). With systemd holding the
        # brokers' sockets in both releases, unchanged, a call waits for the
        # broker instead (#162), so the connector's turns go on through it.
        held = self.sockets_held(old, dest)
        brokers_answer = not changed["brokers"] or held
        keep = {"brokers": not changed["brokers"],
                "connector": not changed["connector"] and not migrates and brokers_answer}
        keep["turns"] = brokers_answer and not migrates and (keep["connector"] or self.turns_outlive_connector())
        why = [w for w, yes in (("what it loads changed", changed["connector"]),
                                ("the brokers start again without systemd holding their sockets",
                                 changed["brokers"] and not held),
                                ("the core's store migrates", migrates)) if yes]
        self.say("the brokers " + ("keep running: nothing they load changed" if keep["brokers"] else "start again")
                 + "; the connector " + (f"starts again: {', '.join(why)}" if why else
                                         "keeps running: nothing it or the brokers load changed and the store does not migrate")
                 + ("; its Bot Chat turns go on, and the connector that starts next picks them up"
                    if why and keep["turns"] else ""))
        return keep

    def turns_outlive_connector(self) -> bool:
        """Whether the connector's unit systemd runs now stops only the
        connector (TURNS_OUTLIVE), so its Bot Chat turns go on when it stops.
        Read from the unit installed, which the running connector was started
        under: the first install of #163 still stops a connector whose turns
        write into its pipes, and so holds new turns and waits as before."""
        unit = self._at("/etc/systemd/system") / CONNECTOR
        try:
            lines = unit.read_text(encoding="utf-8").splitlines()
        except OSError:
            return False
        return TURNS_OUTLIVE in (line.strip() for line in lines)

    def sockets_held(self, old: Path | None, dest: Path) -> bool:
        """Whether systemd holds every broker's socket across this install:
        both releases ship the same socket units, so none is started again."""
        if old is None:
            return False
        for name in self.BROKER_SOCKETS:
            a, b = old / "deploy" / "systemd" / name, dest / "deploy" / "systemd" / name
            if not (a.is_file() and b.is_file() and a.read_bytes() == b.read_bytes()):
                return False
        return True

    def migrates(self, dest: Path) -> bool:
        """Whether the core's store moves to another schema at this release; a
        store that cannot be read counts as moving."""
        try:
            have = self.store_schema()
            return have is not None and self.known_schema(dest) != have
        except (Stop, OSError, sqlite3.Error) as e:
            self.say(f"NOTE the core's store schema could not be compared ({e}); it counts as migrating")
            return True

    def install(self, dest: Path, commit: str, *, keep_brokers: bool = False, keep_connector: bool = False) -> None:
        # A flag goes only to an install script that reads it; a put-back's
        # older release gets none and starts everything again, as it did.
        script = dest / "deploy" / "install.sh"
        text = script.read_text(encoding="utf-8", errors="replace") if script.is_file() else ""
        flags = ["--keep-brokers"] if keep_brokers and "--keep-brokers)" in text else []
        self.sh("install", ["bash", str(script), commit, *flags])
        # deploy/install.sh has just pointed current at this release, which the
        # decision core's install checks before it does anything.
        if not self._at(self.r["decide_env"]).exists():
            return  # the decision core is not installed on this VM
        core = dest / "deploy" / "decisions" / "install.sh"
        if not core.exists():
            raise Stop("install", f"the decision core is installed here ({self.r['decide_env']}), "
                                  f"but {commit[:12]} has no deploy/decisions/install.sh to keep it at this release")
        # A release whose core install can leave the connector stopped gets it stopped until every Bot
        # runs this release (start_connector, after the reload and the canary): a message handed to a Bot
        # still on the release before would meet its old tools. 2 Nov 2026: Patrick's answers that waited
        # on tw_git's open_issue are put back in the queue by a migration, and the core's install runs
        # that migration before apply.py and tw-reload-bots give the Bots the op.
        text = core.read_text(encoding="utf-8", errors="replace")
        if keep_connector and "--keep-connector)" in text:
            # 12 Nov 2026: each install stopped the connector, and with it every
            # Bot turn it was running, though nothing it runs had changed.
            self.connector_later = False
            self.sh("install", ["bash", str(core), commit, "--keep-connector"])
            return
        self.connector_later = "--connector-later" in text
        self.sh("install", ["bash", str(core), commit] + (["--connector-later"] if self.connector_later else []))

    def start_connector(self) -> None:
        """The connector the core's install left stopped, started now every Bot runs this release."""
        if not getattr(self, "connector_later", False):
            return
        self.connector_later = False
        self.sh("connector", ["systemctl", "reset-failed", CONNECTOR])
        self.sh("connector", ["systemctl", "start", CONNECTOR])
        self.sh("connector", ["systemctl", "is-active", "--quiet", CONNECTOR])

    def apply(self, dest: Path, commit: str) -> bool:
        # hermes never runs git against the root-owned release: git refuses a
        # repository another user owns ("dubious ownership"), and a -c
        # safe.directory does not reach the upload-pack a local fetch starts
        # (1 Nov, f02c3193). Root bundles the commit and hands the bytes over
        # on stdin, and hermes writes them into a file of its own, under its own
        # folder: no folder of root's has to be open to hermes, and root never
        # writes where hermes could plant a link. (1 Nov, 5d92dda8: a bundle
        # left in /srv/tw/follow, which is 0700, could not be read.)
        user = self.r["hermes_user"]
        hdest = self.hermes_releases / commit
        # A bundle carries refs, not bare commits: name this one first, in the
        # release root owns, so it is this commit and nothing else.
        self.sh("apply", self.git("-C", str(dest), "update-ref", "refs/remotes/origin/main", commit))
        made = self.run_(self.git("-C", str(dest), "bundle", "create", "--quiet", "-", "refs/remotes/origin/main"),
                         capture_output=True)
        if made.returncode != 0 or not made.stdout:
            raise Stop("apply", f"git bundle create in {dest} exited {made.returncode}: {_text(made.stderr).strip()[-300:]}")
        bundle = made.stdout if isinstance(made.stdout, bytes) else made.stdout.encode()
        script = (
            "set -euo pipefail\n"
            "umask 077\n"
            f"dest='{hdest}'\n"
            f"mkdir -p '{self.hermes_releases}'\n"
            f"bundle=\"$(mktemp '{self.hermes_releases}/.incoming-XXXXXX.bundle')\"\n"
            "trap 'rm -f \"$bundle\"' EXIT\n"
            "cat > \"$bundle\"\n"
            "[[ -d \"$dest/.git\" ]] || git init --quiet \"$dest\"\n"
            "git -C \"$dest\" fetch --quiet \"$bundle\" '+refs/remotes/origin/main:refs/remotes/origin/main'\n"
            f"git -C \"$dest\" -c advice.detachedHead=false checkout --quiet --force --detach '{commit}'\n"
            "cd \"$dest\"\n"
            f"python3 scripts/apply.py --expect '{commit}' --check\n"
            f"python3 scripts/apply.py --expect '{commit}'\n"
            f"ln -sfn \"$dest\" '{self.hermes_releases.parent / 'current'}'\n"
        )
        c = self.sh("apply", ["runuser", "-u", user, "--", "bash", "-c", script], input=bundle)
        # apply.py's last RELOAD line says whether anything a running Bot
        # holds changed; a release from before it said nothing, so it reloads.
        said = [l for l in (c.stdout or "").splitlines() if l.startswith(RELOAD_LINE)]
        return not said or not said[-1].startswith(RELOAD_LINE + "not needed")

    def gateway_unit(self) -> str:
        """What the gateway's unit and its drop-ins say, as one digest: an
        install that changes them needs the gateway started again."""
        h = hashlib.sha256()
        unit = self._at("/etc/systemd/system/" + reload.GATEWAY)
        for f in [unit] + sorted(unit.with_name(unit.name + ".d").glob("*.conf")):
            if f.is_file():
                h.update(f.name.encode() + b"\0" + f.read_bytes() + b"\0")
        return h.hexdigest()

    def restart(self) -> None:
        # The installed release's own tw-reload-bots (src/thornswood_brokers/reload.py),
        # the step every apply ends with: it ends the hermes user's login
        # sessions, restarts the gateway and says STOP unless it is active.
        # When this run's drain holds new turns, the reload is told so and does
        # not hold and wait a second time (12 Nov 2026: two 20-minute waits for
        # one running turn kept every Bot from starting a turn for 40 minutes).
        self.sh("reload", [str(self.opt / "bin" / "tw-reload-bots"), *([reload.HELD_FLAG] if self.held else [])])

    def store_schema(self) -> int | None:
        """The schema number the core's store is at, read only; None with no core."""
        if not self._at(self.r["decide_env"]).exists():
            return None
        db = self._at(self.r["decide_db"])
        if not db.exists():
            return None
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        finally:
            con.close()
        return int(row[0]) if row else 0

    def known_schema(self, dest: Path) -> int:
        """How many store migrations a release's own code knows."""
        c = self.sh("put back", ["python3", "-I", "-c",
                                 "import sys; sys.path.insert(0, sys.argv[1]); "
                                 "from thornswood_decisions.schema import MIGRATIONS; print(len(MIGRATIONS))",
                                 str(packages_in(dest))])
        try:
            return int(c.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise Stop("put back", f"could not read how many store migrations {dest.name[:12]} knows: {c.stdout.strip()[-200:]}")

    def core_units(self) -> list[str]:
        """The core's units installed on this VM, by their unit files. The phone
        test's own (tw-decide-test, tw-decide-push-test) keep their own store
        and are left alone."""
        d = self._at("/etc/systemd/system")
        return sorted(p.name for p in d.glob("tw-decide*")
                      if p.suffix in (".service", ".timer") and p.is_file() and "-test." not in p.name)

    def stop_core(self) -> list[str]:
        """Stops every unit of the core and says which were running. A
        connection made while the core runs migrates the store forward again,
        so nothing of it may run while the store is put back."""
        units = self.core_units()
        if not units:
            return []
        c = self.run_(["systemctl", "is-active", *units], capture_output=True, text=True)
        states = (c.stdout or "").split()
        active = [u for u, st in zip(units, states) if st == "active"]
        # Timers first, so none starts a service again while the rest stop.
        self.sh("put back", ["systemctl", "stop", *[u for u in units if u.endswith(".timer")],
                             *[u for u in units if not u.endswith(".timer")]])
        return active

    def downgrade(self, failed: Path, to: int) -> None:
        """The failed release's own code puts the store back to schema `to`
        (thornswood_decisions.cli downgrade): only it knows the way back, and it
        changes nothing and exits 1 when that would lose what the store holds.
        As tw-decide, whose store it is, with the core's own venv."""
        self.sh("put back", ["runuser", "-u", self.r["decide_user"], "--", str(self._at(self.r["decide_python"])), "-I", "-c",
                             "import sys; sys.path.insert(0, sys.argv[1]); "
                             "from thornswood_decisions.cli import main; sys.exit(main(sys.argv[2:]))",
                             str(packages_in(failed)), "--db", str(self._at(self.r["decide_db"])), "downgrade", "--to", str(to)])

    def drop_units_not_in(self, dest: Path) -> list[str]:
        """Stops and disables the core's units that the release going back in
        does not ship (1 Nov: tw-decide-own from #33 would stay running on code
        the older release does not have). Its install puts back the rest."""
        ships = {p.name for p in (dest / "deploy" / "decisions").glob("tw-decide*")}
        extra = [u for u in self.core_units() if u not in ships]
        if extra:
            self.sh("put back", ["systemctl", "disable", "--quiet", "--now", *extra])
        return extra

    BROKER_SOCKETS = ("tw-policy.socket", "tw-git.socket", "tw-files.socket", "tw-proxy.socket")

    def drop_sockets_not_in(self, dest: Path) -> list[str]:
        """Stops and disables the brokers' socket units (#162) that the release
        going back in does not ship: its brokers bind their own sockets, and
        tw-proxy's own bind on the port systemd holds would fail."""
        ships = {p.name for p in (dest / "deploy" / "systemd").glob("tw-*.socket")}
        units = self._at("/etc/systemd/system")
        extra = [u for u in self.BROKER_SOCKETS if u not in ships and (units / u).exists()]
        if extra:
            self.sh("put back", ["systemctl", "disable", "--quiet", "--now", *extra])
        return extra

    def canary(self) -> None:
        self.sh("canary", [str(self.opt / "bin" / "tw-canary")])

    def retain_releases(self, installed: str, state: dict, now: float) -> None:
        """Run retention in the same unit as installs, after both copies agree."""
        if state.get("result") != "installed" or state.get("installed") != installed:
            return
        checked = state.get("retention_checked", 0)
        if isinstance(checked, (int, float)) and 0 <= now - checked < 86400:
            return
        roots = (self.opt / "releases", self.hermes_releases)
        try:
            if any(root.resolve(strict=True) != root
                   or (root.parent / "current").resolve(strict=True) != root / installed for root in roots):
                return
            protected = release_retention.protected_paths(roots)
            removed = 0
            for root, user in zip(roots, (None, self.r["hermes_user"]), strict=True):
                rollback = root / str(state.get("failed") or "")
                for path in release_retention.candidates(root, root / installed, protected | {rollback}, now):
                    old = path.lstat()
                    if (path / ".git").is_symlink() or not (path / ".git").is_dir():
                        continue
                    prefix = ["runuser", "-u", user, "--"] if user else []

                    def git(*args):
                        return self.run_([*prefix, "git", "--no-optional-locks", "--no-replace-objects",
                                          "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                                          "-C", str(path), *args], capture_output=True, text=True, timeout=30)

                    def mirror(*args):
                        return self.run_(self.git("--no-replace-objects", "-C", str(self.mirror), *args),
                                         capture_output=True, text=True, timeout=30)

                    if not release_retention.pristine_checkout(git, path.name, path):
                        self.say(f"retention kept {path}: checkout has local state or could not be verified")
                        continue
                    if not release_retention.retain_commit(mirror, path.name):
                        self.say(f"retention kept {path}: the Git mirror could not verify its recovery ref")
                        continue
                    if path in release_retention.protected_paths(roots):
                        continue
                    command = [*prefix, "python3", "-IB", "-c", release_retention.REMOVE,
                               str(root), path.name, str(old.st_dev), str(old.st_ino)]
                    if self.run_(command, capture_output=True, text=True, timeout=60).returncode:
                        self.say(f"retention kept {path}: the owner could not remove the verified copy")
                        continue
                    removed += 1
            self.record(retention_checked=now)
            self.say(f"release retention checked both trees; removed {removed} verified copies")
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            self.say(f"release retention paused ({type(exc).__name__}); it will retry")

    # -- the run
    def follow(self) -> int:
        pause = self._at(self.r["pause_file"])
        if pause.exists():
            # An install starts the timer again, so a pause is this file (1 Nov:
            # a hand install turned the stopped timer back on).
            self.say(f"paused: {self.r['pause_file']} is there, so nothing is fetched or installed")
            return 0
        # A result tw-git did not take last time goes before anything new.
        self.send_report()
        st = self.state()
        try:
            tip = self.fetch()
        except Stop as e:
            self.say(f"STOP {e}")
            self.record(result="fetch failed", why=str(e))
            if not (st.get("result") == "fetch failed" and st.get("why") == str(e)):
                self.report("fetch failed", commit=None, step="fetch", reason=e.reason)
            return 1
        if st.get("result") == "fetch failed":
            self.record(result="fetched", why=None)
            self.report("fetched", commit=tip)
        before = self.installed()
        st = self.state()
        done = st.get("installed")
        if before and done and done != before and st.get("failed") != before:
            # deploy/install.sh points current at the release early, and this
            # run records it as installed only once the apply, the reload, the
            # canary and the connector are done. A run stopped in between left
            # current at a release nothing finished. 26 Nov 2026: the run for
            # 6ac15c24 was stopped at 13:40:03 UTC, during its apply (apt's
            # needrestart restarted the unit after an unattended upgrade), and
            # every run after it read current, took the release as installed
            # and did nothing, so the apply, reload and canary never ran and
            # follow-main.json kept saying d797677e from 19 Nov. The release
            # before is the one the last finished run installed, for what the
            # install keeps running and for a put-back.
            self.say(f"{before[:12]} is current but no run finished installing it; "
                     f"{done[:12]} is the last release a run finished"
                     + (f"; installing {tip[:12]} again" if tip == before else ""))
            before = done
        elif tip == before:
            self.retain_releases(tip, st, time.time())
            self.watch_credits_key(tip, st)
            return 0
        if st.get("failed") == tip:
            # Said once, when it failed; a new merge on main is the fix.
            return 1
        self.start_log(tip)
        self.say(f"main is at {tip}; installed is {before or 'nothing'}; every step's output goes to {self.log}")
        try:
            dest = self.release(tip)
            ran = self.tests(dest, tip)
            self.say(f"PASS {ran} at {tip[:12]} on the VM")
        except Stop as e:
            self.say(f"STOP {tip[:12]} is not installed: {e}")
            self.record(result="not installed", failed=tip, step=e.step, why=str(e), installed=before, put_back=None,
                        log=str(self.log))
            self.report("not installed", commit=tip, step=e.step, reason=e.reason, before=before)
            return 1
        try:
            keep = self.keeps(before, dest)
            if keep["turns"]:
                # Nothing a turn runs in stops for the install: a connector
                # started again leaves its Bot Chat turns running for the next
                # one (#163). A reload, when apply says one is needed, holds
                # and waits itself, only for the turns in the gateway and
                # Desktop's sessions it stops.
                self.held = False
                self.say("new turns are not held: the install stops nothing a running turn needs")
            else:
                # reload.drain says False when tw-policy did not hold new turns;
                # then the reload holds and waits itself.
                self.held = self.drain_() is not False
            unit = self.gateway_unit()
            self.install(dest, tip, keep_brokers=keep["brokers"], keep_connector=keep["connector"])
            needed = self.apply(dest, tip)
            if needed or self.gateway_unit() != unit:
                self.restart()
                reloaded = "every Bot process reloaded"
            else:
                # 9 Nov: every install reloaded every Bot, about every 15
                # minutes while merges came in. Only what they hold needs it.
                self.say("no Bot process holds anything this release changed, so the Bots keep running")
                reloaded = "the Bots kept running (nothing they hold changed)"
            self.canary()
            self.start_connector()
        except Stop as e:
            self.say(f"STOP {tip[:12]} failed at {e.step}: {e}")
            back = self.put_back(before, dest)
            self.record(result="failed", failed=tip, step=e.step, why=str(e), installed=self.installed(), put_back=back,
                        log=str(self.log))
            self.report("failed", commit=tip, step=e.step, reason=e.reason, put_back=back.split(": ", 1)[0], before=before)
            return 1
        finally:
            # The drain's hold on new turns ends here whatever happened; a
            # reload has ended it already, and ending it again changes nothing.
            if self.held:
                self.end_hold_()
        self.say(f"PASS {tip[:12]} is installed, applied, {reloaded} and the canary passed")
        self.record(result="installed", installed=tip, failed=None, step=None, why=None, put_back=None,
                    log=str(self.log))
        self.report("installed", commit=tip, before=before)
        return 0

    def put_back(self, before: str | None, failed: Path) -> str:
        if not before:
            return "nothing was installed before, so nothing was put back"
        dest = self.opt / "releases" / before
        try:
            have = self.store_schema()
            if have is not None:
                knows = self.known_schema(dest)
                if have > knows:
                    # The older code refuses a newer store (1 Nov: 5d92dda8's
                    # schema 6, and 507dfdbf's put-back stopped at the core's
                    # install, half done), so the store goes back first, by the
                    # failed release's own downgrade, or nothing is put back.
                    refused = self.store_back(failed, have, knows)
                    if refused:
                        msg = (f"not put back: the core's store is at schema {have}, {before[:12]} knows only {knows}, "
                               f"and {failed.name[:12]}'s downgrade refused: {refused}. The newer release stays installed; "
                               f"fix it forward with a merge")
                        self.say(f"FAIL {msg}")
                        return msg
                dropped = self.drop_units_not_in(dest)
                if dropped:
                    self.say(f"stopped and disabled {', '.join(dropped)}, which {before[:12]} does not ship")
            dropped = self.drop_sockets_not_in(dest)
            if dropped:
                self.say(f"stopped and disabled {', '.join(dropped)}, which {before[:12]} does not ship; "
                         "its brokers make their own sockets")
            self.install(dest, before)
            self.apply(dest, before)
            self.restart()
            self.canary()
            self.start_connector()
        except Stop as e:
            self.say(f"FAIL putting back {before[:12]} failed too, at {e.step}: {e}")
            return f"putting back {before} failed at {e.step}: {e}"
        self.say(f"PASS put back {before[:12]}, which runs as it did")
        return f"put back {before}"

    def store_back(self, failed: Path, have: int, knows: int) -> str | None:
        """Stops the core, has the failed release put its store back to schema
        `knows`, and says why not when it refuses (the core then starts again as
        it ran, on the newer release)."""
        active = self.stop_core()
        try:
            self.downgrade(failed, knows)
        except Stop as e:
            if active:
                try:
                    self.sh("put back", ["systemctl", "start", *active])
                except Stop as again:
                    return f"{e}; and starting {', '.join(active)} again failed: {again}"
            return str(e)
        self.say(f"PASS the core's store is back at schema {knows} from {have}, by {failed.name[:12]}'s downgrade")
        return None


def ask_anthropic(url: str, key: str) -> tuple[int, str]:
    """Anthropic's answer to a key: its models list, which costs nothing. The status, and the
    error's own message when it refused."""
    req = urllib.request.Request(url.rstrip("/") + "/v1/models?limit=1",
                                 headers={"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, ""
    except urllib.error.HTTPError as e:
        try:
            said = json.loads(e.read() or b"{}")
            words = (said.get("error") or {}).get("message") or ""
        except (ValueError, AttributeError, OSError):
            words = ""
        return e.code, str(words)


def main(argv: list[str]) -> int:
    if os.geteuid() != 0:
        print("tw-follow-main runs as root from tw-follow-main.timer")
        return 2
    return Follower(Policy.load()).follow()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

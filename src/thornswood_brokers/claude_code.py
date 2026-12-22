"""Patrick's sign-in to Claude Code on the VM, and the check that it works.

    sudo /opt/thornswood-hermes/bin/tw-claude-login
    sudo /opt/thornswood-hermes/bin/tw-claude-check [--turn]

The Bots' Claude route is Anthropic's own Claude Code, run by a Hermes add-on
(policy claude_code; Patrick's answer A on q-bots-claude-plan, 22 Dec 2026).
deploy/claude-code.sh pins both and deploy/install.sh 6a2 puts them in place.

tw-claude-login runs Claude Code's own `claude auth login` as the hermes user.
It shows Anthropic's address, Patrick signs in there in his own browser and
pastes the code it gives him back. Claude Code keeps the sign-in in the
policy's folder; nothing here reads it, copies it or prints it.

tw-claude-check says, one PASS or FAIL a line, whether the installed Claude
Code is the pinned one, whether it is signed in to a Claude plan, and whether
the plan's limits can be read, which the add-on needs before every call to
stop short of paid extra usage. None of that asks the model anything. With
--turn it then sends one short question through the add-on, the way a Bot's
turn goes, and that is one call on the plan.

Both start as root and do everything as the hermes user, in an environment of
their own: no key or token of the caller's reaches Claude Code, so the only
sign-in it can use is the one in that folder.
"""

from __future__ import annotations

import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

HOME = Path("/opt/thornswood-hermes/claude")
LOGIN = "/opt/thornswood-hermes/bin/tw-claude-login"
USER = "hermes"
HELPER = Path(__file__).with_name("claude_turn.py")
MOUNTAIN = ZoneInfo("America/Denver")
# A sign-in that ends this soon is said before it does, so the Bots do not stop on it.
SOON = timedelta(days=5)

Runner = Callable[..., subprocess.CompletedProcess]


def spec() -> dict:
    policy = Path(__file__).resolve().parent.parent / "thornswood_guard" / "policy.json"
    return json.loads(policy.read_text(encoding="utf-8"))["claude_code"]


def child_env(login: str, home: str, user: str = USER) -> dict[str, str]:
    """Everything Claude Code is given. Nothing is taken from the caller but the
    terminal's kind, so no other sign-in or key can stand in for Patrick's."""
    return {"HOME": home, "USER": user, "LOGNAME": user, "PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
            "TERM": os.environ.get("TERM") or "dumb", "CLAUDE_CONFIG_DIR": login, "DISABLE_AUTOUPDATER": "1",
            "DISABLE_TELEMETRY": "1", "DISABLE_ERROR_REPORTING": "1"}


def as_user(argv: list[str], env: dict[str, str]) -> list[str]:
    return ["runuser", "-u", env["USER"], "--", "env", "-i", *(f"{k}={v}" for k, v in env.items()), *argv]


def signed_in(answer: str) -> tuple[bool, str]:
    """What `claude auth status --json` says, without the account's address."""
    try:
        auth = json.loads(answer)
    except ValueError:
        return False, "Claude Code did not say whether it is signed in"
    if not isinstance(auth, dict) or auth.get("loggedIn") is not True:
        return False, f"Claude Code is not signed in. Patrick signs in with: sudo {LOGIN}"
    if auth.get("authMethod") in ("api_key", "api_key_helper", "third_party") or \
            auth.get("apiProvider") not in (None, "firstParty"):
        return False, "Claude Code is signed in with something that bills by use, not with a Claude plan"
    plan = str(auth.get("subscriptionType") or "")
    said = "Claude Code is signed in to a Claude plan" + (f" ({plan})" if plan else "")
    ends = _when(auth.get("loginExpiresAt"))
    if ends is None:
        return True, said
    now = datetime.now(timezone.utc)
    if ends <= now:
        return False, f"the sign-in to Claude Code ended {_say(ends)}. Patrick signs in again with: sudo {LOGIN}"
    said += f"; the sign-in ends {_say(ends)}"
    if ends - now < SOON:
        said += f", soon, so sign in again before that with: sudo {LOGIN}"
    return True, said


def _when(value) -> datetime | None:
    if isinstance(value, bool) or not value:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, timezone.utc)
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _say(at: datetime) -> str:
    at = at.astimezone(MOUNTAIN)
    return f"{at.day} {at:%b %Y}, {at.hour % 12 or 12}:{at:%M %p} Mountain"


def login(s: dict, env: dict[str, str], program: Path, run: Runner = subprocess.run) -> int:
    print("Claude Code shows an address below. Open it in your own browser, sign in to Claude, and paste the code\n"
          "it gives you back here.\n", flush=True)
    r = run(as_user([str(program), "auth", "login", "--claudeai"], env), cwd=env["HOME"])
    if r.returncode != 0:
        print(f"\nSTOP: Claude Code did not sign in (exit {r.returncode}). Nothing else was changed.")
        return 1
    ok, said = signed_in(_status(env, program, run))
    print(f"\n{'DONE' if ok else 'STOP'}: {said}.")
    return 0 if ok else 1


def _status(env: dict[str, str], program: Path, run: Runner) -> str:
    r = run(as_user([str(program), "auth", "status", "--json"], env), cwd=env["HOME"], capture_output=True, text=True,
            timeout=60, stdin=subprocess.DEVNULL)
    return r.stdout


def scratch_home(s: dict, addon: Path, folder: Path) -> Path:
    """A Hermes home for the one check: the add-on and the settings a Bot's
    profile gets, and nothing of any Bot's."""
    home = folder / "hermes"
    shutil.copytree(addon, home / "plugins" / s["addon"])
    # JSON is YAML, so this needs no library.
    (home / "config.yaml").write_text(json.dumps({
        "model": {"provider": s["addon"], "default": s["model"]},
        "fallback_providers": [],
        "plugins": {"entries": {s["addon"]: {"settings": {**s["settings"], "claude_config_dir": s["login"]}}}},
    }, indent=2) + "\n", encoding="utf-8")
    return home


def check(s: dict, env: dict[str, str], home: Path, turn: bool, helper: Callable[[], list[str]],
          run: Runner = subprocess.run, chown: Callable[[Path], None] | None = None) -> int:
    failed = False

    def say(ok: bool, what: str) -> bool:
        nonlocal failed
        failed = failed or not ok
        print(("PASS " if ok else "FAIL ") + what, flush=True)
        return ok

    program, addon = home / "claude", home / "addon"
    if not program.exists() or not (addon / "plugin.yaml").exists():
        say(False, f"Claude Code or its add-on is not in {home}; the install puts them there")
        return 1
    r = run(as_user([str(program), "--version"], env), cwd=env["HOME"], capture_output=True, text=True, timeout=60,
            stdin=subprocess.DEVNULL)
    pinned = program.resolve().parent.name.split("-")[1]
    say(r.returncode == 0 and r.stdout.split()[:1] == [pinned], f"Claude Code {r.stdout.strip() or r.stderr.strip()[-200:]}"
        f" at {program} (pinned: {pinned})")
    if not say(*signed_in(_status(env, program, run))):
        return 1
    folder = Path(tempfile.mkdtemp(prefix="tw-claude-check-"))
    try:
        hermes_home = scratch_home(s, addon, folder)
        if chown:
            chown(folder)
        own = {**env, "HERMES_HOME": str(hermes_home), "CLAUDE_SUBSCRIPTION_DIRECTSDK_COMMAND": str(program)}
        ask = json.dumps({"provider": s["addon"], "model": s["model"], "turn": turn})
        r = run(as_user(helper(), own), cwd=str(folder), input=ask, capture_output=True, text=True, timeout=300)
        try:
            got = json.loads((r.stdout.strip().splitlines() or [""])[-1])
        except ValueError:
            say(False, f"the add-on did not answer in Hermes's own Python (exit {r.returncode}): {r.stderr.strip()[-600:]}")
            return 1
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    if got.get("usage_error") is None:
        say(True, "the plan's limits can be read, so the add-on stops before paid extra usage: "
            + ("; ".join(got.get("usage") or []) or "no window is named"))
    else:
        say(False, f"the plan's limits cannot be read, so the add-on sends nothing: {got['usage_error']}")
    if turn:
        reply = got.get("reply")
        if reply:
            say(got.get("model") == s["model"], f"one turn through the add-on, asked of {s['model']}: "
                f"{got.get('model')} answered {reply!r}")
        else:
            say(False, f"one turn through the add-on, asked of {s['model']}: {got.get('turn_error') or 'no answer'}")
    return 1 if failed else 0


def main(which: str, argv: list[str]) -> int:
    if (which == "login" and argv) or (which == "check" and argv not in ([], ["--turn"])):
        print(__doc__)
        return 2
    if os.geteuid() != 0:
        print(f"STOP: run it as root: sudo /opt/thornswood-hermes/bin/tw-claude-{which}")
        return 1
    s = spec()
    pw = pwd.getpwnam(USER)
    env = child_env(s["login"], pw.pw_dir)
    if which == "login":
        if not sys.stdin.isatty():
            print("STOP: the sign-in needs a terminal to paste the code into; over ssh, use ssh -t.")
            return 1
        return login(s, env, HOME / "claude")

    def helper() -> list[str]:
        """The helper in Hermes's own runtime, found as the hermes user, as apply.py finds it."""
        src = Path(__file__).resolve().parent.parent
        code = ("import json,sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
                "from thornswood_decisions.own_connector import helper_command; "
                "print(json.dumps(helper_command(sys.argv[2], helper=Path(sys.argv[3]))))")
        r = subprocess.run(as_user(["/usr/bin/python3", "-I", "-c", code, str(src), f"{pw.pw_dir}/.local/bin/hermes",
                                    str(HELPER)], env), capture_output=True, text=True, timeout=120, cwd=pw.pw_dir)
        if r.returncode != 0:
            raise SystemExit(f"FAIL Hermes's own Python was not found: {(r.stderr or r.stdout).strip()[-400:]}")
        return json.loads(r.stdout.strip().splitlines()[-1])

    def chown(folder: Path) -> None:
        for p in (folder, *folder.rglob("*")):
            os.chown(p, pw.pw_uid, pw.pw_gid, follow_symlinks=False)

    return check(s, env, HOME, argv == ["--turn"], helper, chown=chown)

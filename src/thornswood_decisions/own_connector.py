"""Carries Patrick's chat from the phone into his own Hermes: my-hermes on the VM, or his Hermes on One.

One file, standard library only, so the same copy runs on the VM and on One
(Windows). It imports nothing from this repository. It runs as that Hermes's
own user and reaches out to the decision core; nothing listens on any port.

    python3 -I own_connector.py --gateway me  --hermes /home/patrick-hermes/.local/bin/hermes
    py -3 -I own_connector.py   --gateway one --hermes C:\\...\\hermes.exe --core https://hermes.<tailnet>.ts.net/api/v1

The moment the core has new work for it (a message, a Stop or an answer, a page or a chat's model the
phone asked for), and every few seconds whatever happens, it:

1. checks that Hermes's gateway is running, without starting one (room_send.py's
   readiness check, with Hermes's own Python), and tells the core whether it is
   while it leases the oldest waiting message of each chat that has nothing in
   flight (`POST /own/<gateway>/claim`, with its token in
   ~/.config/thornswood/own-<gateway>.token on the VM, or
   %APPDATA%\\Thornswood\\own-one.token on One);
2. runs each message as a turn in that Hermes, the way Hermes runs a turn with
   no one at the keyboard (contracts.json "own_chat"):

       a new chat:      hermes chat -Q --format stream-json --query-file <file> --yolo --source cli --in <home>
                        (or --in the folder of one of Hermes's projects he picked, #110)
       an existing one: hermes chat -Q --format stream-json --query-file <file> --resume <session id>

   through room_send.py `attended-chat`, a turn Patrick is there to answer: Hermes asks
   its questions and approvals instead of guessing, the turn says each one, and his
   answers and Stop go to the turn's stdin (own_turns.py, 9 Nov). room_send.py runs that same `hermes chat` in Hermes's own
   runtime and hands a message to a chat whose turn is already running the way
   Desktop's box does, by the chat's busy-input setting (steer, interrupt or
   queue; Patrick's answer A on q-one-busy-chat, 2 Nov; contracts.json "busy");

   A new chat is made with `--yolo`, Patrick's "full power behind the passkey"
   (the core takes a message only from a passkey sign-in of the last 30
   minutes), and listed like any chat he starts (`--source cli`); Hermes names
   it as it names any chat, and the turn's last line says its id. Hermes keeps
   a chat's launch settings for good and refuses a resume that would change
   them (gateway_chat.py check_resume_policy), so a chat started elsewhere runs
   the phone's turn with its own approvals: a step that needs an approval is
   asked of Patrick in the app, unless that chat has /yolo on. Nothing here turns /yolo on. The
   text goes in a file only this user can read, never on a command line, and
   the file is gone when the turn ends;
3. tells the core what came of it (`POST /own/<gateway>/result`): confirmed
   only when Hermes finished the turn and said so, failed only when nothing
   was sent, and uncertain for everything else. An uncertain message is never
   sent again by itself;
4. every 20 seconds, and after each turn, sends the core the chat list, the
   way Hermes's own pickers list it, with the last messages of the five most
   recent chats and of any the phone asked for (`POST /own/<gateway>/feed`).
5. every 20 seconds, in a thread of its own, sends what this Hermes has going
   besides its chats, for the app's Tasks tab (`POST /own/<gateway>/tasks`):
   its subagents, background commands and scheduled jobs, read by room_send.py
   op `tasks` the way Hermes Desktop reads them (contracts.json "tasks");
6. pauses, resumes, runs now, edits or removes one of this Hermes's scheduled jobs
   when Patrick asks in the Tasks tab (own_jobs.py), with Hermes's own cron
   calls (room_send.py op `job`), says whether it was done
   (`POST /own/<gateway>/job_done`), and reads the jobs again at once.
7. reads a subagent's transcript while Patrick has it open on the Tasks tab
   (own_tails.py), with Hermes's own subagent.tail (room_send.py op `tail`), and
   posts it (`POST /own/<gateway>/tail`).

While own_chat_write is off the core answers 423 to all of it; this waits and
copies nothing. It logs no message text, no chat title and no token.

It learns of new work by holding a wait open on the core (`POST /own/<gateway>/wait`, wakes.py), answered
the moment there is some; a turn that ends or that Hermes takes wakes it too, so a result and the chat's
next message go at once, not on the next round.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

LOCAL_CORE = "http://127.0.0.1:9135/api/v1"
GATEWAYS = {"me": "my-hermes", "one": "One's Hermes"}
POLL_SECONDS = 5
BOT_REPLY = 8000       # the newest characters of One's answer to a Bot that go back to it
WAIT_SECONDS = 15  # one wait on the core for new work, held open (under the posts' 20-second timeout)
LIVE_SECONDS = 0.25  # while turns run, what each shows goes to the core this often when it changed
TOOL_NAME = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
FEED_SECONDS = 20
JOB_DO = ("pause", "resume", "run", "remove", "edit")  # what Patrick can ask of a scheduled job (own_jobs.py DO)
TASKS_SECONDS = 20      # how often its subagents, background commands and scheduled jobs go to the core
READY_SECONDS = 60       # how often a running gateway is checked again
NOT_READY_SECONDS = 15   # and one that was not running
TURN_SECONDS = 15 * 60
PARALLEL = 3
CHATS = 50
OPEN_RECENT = 5
MESSAGES = 30
TEXT = 2000
FEED_BYTES = 480 * 1024  # under the core's 512 KB
PAGE_CHATS = 50
PAGE_MESSAGES = 50
PAGE_TEXT = 8000
PAGE_KINDS = ("chats", "archived", "messages")
# Sessions Hermes's own pickers leave out (hermes_state_sessions.py INTERNAL_LISTING_SOURCES), and sub-agent runs.
NOT_LISTED = ("kanban", "tool", "oneshot", "subagent")
WINDOWS = os.name == "nt"
# One's task runs the connector with pythonw, which has no console. Windows gives every console program it
# starts (Hermes's python.exe for the readiness check each minute, hermes.exe for a turn, git for an
# update) a console window of its own, which showed on Patrick's screen for as long as each one ran (2 Nov,
# windows flashing open and shut). CREATE_NO_WINDOW starts it with none. Every child goes through quiet().
CREATE_NO_WINDOW = 0x08000000


def quiet() -> dict:
    """What every child process of the connector is started with: on Windows, no console window."""
    return {"creationflags": CREATE_NO_WINDOW} if WINDOWS else {}


# The helper's quick ops (readiness, reactions, chats) only read Hermes's state, so they run with Hermes's own
# switch that keeps a start of Hermes from installing anything or finishing a source update first
# (HERMES_DISABLE_LAZY_INSTALLS: hermes_cli/venv_sync.py:343 prepare_launch, :374; pm/install.py
# lazy_installs_allowed), the way Hermes's own probes run (doctor_platform.py:541, "so the probe never mutates
# the environment it is diagnosing"; cron's scripts; PM's worker). The bootstrap the helper runs in
# (hermes_bootstrap.py, `hermes --print-runtime-command`) otherwise finishes an owed source update before
# anything else: its dependency sync, launchers and product builds, which take minutes (venv_sync.py:371,
# why Hermes's own `gateway status` is spared it). A check started then would be stopped at its minute,
# every minute, mid-update, and say "the readiness check did not answer in a minute" (One's bar, 2 Nov
# 5:06 PM). The update is finished by Hermes's own next start or `hermes update`, never by a check. A turn
# (`hermes chat`) is not a check and starts as Hermes does.
PROBE_ENV = {"HERMES_DISABLE_LAZY_INSTALLS": "1"}
CHECK_SECONDS = 60  # how long a quick op of the helper may take


def probe_env() -> dict:
    return {**os.environ, **PROBE_ENV}


def printed(data: bytes | None, n: int = 120) -> str:
    """The tail of what a child printed, on one line."""
    text = " ".join((data or b"").decode("utf-8", "replace").split())
    return text[-n:] if text else "nothing"


# The core's own rule for a chat id (own.py), checked again before it goes after --resume.
SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
SUBAGENT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")  # own.py SUBAGENT_ID


LOG = "connector.log"     # One's record, beside this file, for a connector that has no stdout
LOG_BYTES = 1_000_000    # kept to about this size, with the one before it as connector.log.1


# Under pythonw (One's task, with no window) nothing reads this process's output. The supervisor has none,
# and before 9 Nov it started the connector with only stdin set, so Python's subprocess gave the connector a
# stdout of its own: a pipe whose reading end it closed at once (subprocess.py _get_handles, for a parent
# with no standard handle). The connector took that for a console. Its first line went into the dead pipe,
# and the write failed and stopped it; at exit the flush failed too, so Python ended it with code 120
# (One's reinstall, 9 Nov 12:06 AM: the update's own stop came out as 120, and its lines were nowhere).
# So under pythonw the lines go to connector.log, and the standard streams go to the null device.
NO_CONSOLE = sys.stdout is None or (WINDOWS and Path(sys.executable).name.lower() == "pythonw.exe")
if NO_CONSOLE:
    sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115 (for the life of the process)


def say(line: str) -> None:
    """One line to the journal now. Under pythonw there is no output anybody reads (NO_CONSOLE), so the line
    goes to connector.log beside this file, with the time: on 7 Nov One's connector stopped at 7:17 PM and
    nothing on One said why."""
    if not NO_CONSOLE and sys.stdout is not None:
        print(line, flush=True)
        return
    path = Path(__file__).resolve().parent / LOG
    if path.is_file() and path.stat().st_size > LOG_BYTES:
        os.replace(path, path.with_name(LOG + ".1"))
    with path.open("a", encoding="utf-8") as f:
        f.write(f"{datetime.now().astimezone().isoformat(timespec='seconds')} {line}\n")


def read_token(path: Path) -> str:
    if not WINDOWS and stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise SystemExit(f"STOP: {path} is readable by others; it must be 0600")
    return path.read_text(encoding="utf-8").strip()


def hermes_home() -> Path:
    """Where Hermes keeps its state for this user (hermes_constants.py get_default_hermes_root)."""
    if os.environ.get("HERMES_HOME"):
        return Path(os.environ["HERMES_HOME"])
    if WINDOWS:
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "hermes"
    return Path.home() / ".hermes"


# The entry that ends the command Hermes's launcher prints for --print-runtime-command (pinned
# Hermes, hermes_cli/_launchers.py runtime_command and print_runtime_command; contracts.json own_chat).
RUNTIME_ENTRY = "runpy.run_module('hermes_cli.main', run_name='__main__', alter_sys=True)"
HELPER = Path(__file__).with_name("room_send.py")


def helper_command(hermes_bin: str, helper: Path = HELPER, python: str | None = None,
                   root: str | None = None) -> list[str]:
    """How to run the helper (room_send.py) inside this Hermes's own runtime: its real Python, with Hermes's
    source on the path.

    Hermes's launcher says how it starts its runtime (`hermes --print-runtime-command`): a Python kept in
    Hermes's own store, started with a bootstrap that puts Hermes's source folder on its path (on One, and
    on the VM since its launcher became a /bin/sh wrapper on 30 Oct). The helper runs in that same
    bootstrap, with the helper's file in place of Hermes's own entry. A launcher too old to answer is
    followed by hand (hermes_runtime): a venv's hermes.exe or #! script, or a /bin/sh wrapper that execs
    Hermes's Python. A given --hermes-python (and --hermes-root) is used as it is, never a shell."""
    if python:
        if is_shell(python):
            raise SystemExit(f"STOP: --hermes-python {python} is a shell, not a Python; give Hermes's own Python")
        return _direct(python, root, helper)
    try:
        out = subprocess.run([hermes_bin, "--print-runtime-command"], capture_output=True, timeout=60, **quiet(),
                             check=False, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SystemExit(f"STOP: {hermes_bin} --print-runtime-command did not run ({type(exc).__name__})")
    if out.returncode != 0:
        exe, found_root = hermes_runtime(hermes_bin)
        return _direct(exe, root or found_root, helper)
    try:
        cmd = json.loads(out.stdout.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        cmd = None
    if (not isinstance(cmd, list) or len(cmd) != 4 or not all(isinstance(c, str) for c in cmd)
            or cmd[1:3] != ["-I", "-c"] or not cmd[3].endswith(RUNTIME_ENTRY)
            or not os.path.isabs(cmd[0]) or not os.path.isfile(cmd[0]) or is_shell(cmd[0])):
        raise SystemExit(f"STOP: {hermes_bin} --print-runtime-command answered a command this connector does "
                         "not know; check contracts.json own_chat against this Hermes")
    run_helper = f"runpy.run_path({json.dumps(str(helper))}, run_name='__main__')"
    return [cmd[0], "-I", "-c", cmd[3][:-len(RUNTIME_ENTRY)] + run_helper]


def _direct(python: str, root: str | None, helper: Path) -> list[str]:
    """The helper run straight with a Python; with Hermes's source folder, when Hermes is not installed
    into that Python, given to the helper, which puts it first on its path (room_send.py --hermes-root)."""
    return [python, "-I", str(helper), *(["--hermes-root", root] if root else [])]


# The shells a launcher may be written for. A shell is never Hermes's Python: run as `<shell> -I
# room_send.py` it fails at the first parenthesis (30 Oct to 2 Nov, every readiness check of the Bots'
# connector, read as "could not check the Bots' gateway").
SHELLS = {"sh", "bash", "dash", "ash", "ksh", "mksh", "zsh", "busybox", "fish", "csh", "tcsh"}
_PYTHON = re.compile(r"^(python|pypy)(\d+(\.\d+)*)?(\.exe)?$", re.I)
_EXEC = re.compile(r"^[ \t]*exec[ \t]+(?=\S)", re.M)
_ROOT = re.compile(r"""sys\.path\.insert\(\s*0\s*,\s*(['"])([^'"]+)\1\s*\)""")


def is_shell(exe: str) -> bool:
    name = re.split(r"[\\/]", exe)[-1].lower()
    return name.removesuffix(".exe") in SHELLS


def hermes_python(hermes_bin: str) -> str:
    """The real Python an older `hermes` command runs with (hermes_runtime), never a shell."""
    return hermes_runtime(hermes_bin)[0]


def hermes_runtime(hermes_bin: str, _depth: int = 0) -> tuple[str, str | None]:
    """(Python, Hermes's source folder or None) the `hermes` command runs Hermes with, read from the files.

    python.exe beside a venv's hermes.exe; a #! script's interpreter (Hermes installed into it, so no
    folder); or, for a #! shell wrapper, the command its `exec` line runs: another wrapper is followed in
    turn, and a Python's bootstrap names the folder it puts first on the path
    (`sys.path.insert(0, '<folder>')`, the shape Hermes's launcher writes). A shell is never the answer."""
    path = Path(hermes_bin)
    if path.suffix.lower() == ".exe":
        py = path.with_name("python.exe")
        if not py.exists():
            raise SystemExit(f"STOP: no python.exe beside {hermes_bin}; pass --hermes-python")
        return str(py), None
    text = path.read_bytes()[:256 * 1024].decode("utf-8", "replace")
    first = text.split("\n", 1)[0]
    if not first.startswith("#!"):
        raise SystemExit(f"STOP: {hermes_bin} does not start with #!; pass --hermes-python and --hermes-root")
    exe = first[2:].strip().split()[0] if first[2:].strip() else ""
    if not exe.startswith("/") or exe.rsplit("/", 1)[-1] == "env":
        raise SystemExit(f"STOP: {hermes_bin} does not name its Python by path; pass --hermes-python")
    if not is_shell(exe):
        return exe, None
    if _depth >= 5:
        raise SystemExit(f"STOP: {hermes_bin} is one shell wrapper too many deep; pass --hermes-python and "
                         "--hermes-root")
    import shlex
    m = _EXEC.search(text)
    try:
        argv = shlex.split(text[m.end():], comments=False, posix=True) if m else []
    except ValueError:
        argv = []
    target = argv[0] if argv else ""
    if not target.startswith("/"):
        raise SystemExit(f"STOP: {hermes_bin} is a {exe} script, not a Python, and this connector cannot "
                         "follow its exec line; pass --hermes-python and --hermes-root")
    name = target.rsplit("/", 1)[-1]
    if _PYTHON.match(name):
        found = next((_ROOT.search(a) for a in argv[1:] if _ROOT.search(a)), None)
        return target, (found.group(2) if found else None)
    if is_shell(target):
        raise SystemExit(f"STOP: {hermes_bin} runs a shell ({target}), not Hermes's Python; pass --hermes-python "
                         "and --hermes-root")
    return hermes_runtime(target, _depth + 1)


def _iso(epoch) -> str:
    if epoch is None:
        return ""
    return datetime.fromtimestamp(float(epoch), timezone.utc).isoformat()


def _text(content) -> str:
    """A message's content as plain text: a string, or the text parts of a list of parts, with a skill's
    loaded instructions shown as Patrick typed them (as_typed)."""
    if isinstance(content, str):
        try:
            parts = json.loads(content) if content.startswith("[") else None
        except json.JSONDecodeError:
            parts = None
        if not isinstance(parts, list):
            return as_typed(content)
        content = parts
    if isinstance(content, list):
        return as_typed("\n".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"))
    return ""


# A /skill message, as Hermes keeps it, opens with the skill's whole text ahead of what Patrick typed. Hermes
# shows it as typed in its own titles, previews and transcripts (agent/skill_commands.py
# describe_skill_invocation with separator " ", at the pinned commit); untitled,
# the phone named a chat by the raw text instead (Patrick's screenshot, 2 Nov 3:13 PM: "[IMPORTANT: The user
# has invoked the ..."). The markers are Hermes's own, byte for byte (skill_commands.py:49-81 and :336-338);
# test_decisions_lines.py SkillMessages holds the answers Hermes's own describer gave on the same messages.
_SKILL_PREFIX = "[IMPORTANT: The user has invoked the "
_SKILL_NAME = re.compile(re.escape(_SKILL_PREFIX) + r'"([^"]*)"')
_SKILL_MARKER = "The full skill content is loaded below.]"
_SKILL_INSTRUCTION = "The user has provided the following instruction alongside the skill invocation: "
_SKILL_RUNTIME_NOTE = "\n\n[Runtime note:"
_BUNDLE_MARKER = " skill bundle,"
_BUNDLE_INSTRUCTION = "\nUser instruction: "
_BUNDLE_FIRST_BLOCK = "\n\n[Loaded as part of the "
_AUTO_PREFIX = '[IMPORTANT: The "'
_AUTO_DIR_NOTE_END = "then run them with the terminal tool using the absolute path."
_AUTO_TRAILING = (("[Skill config (", "\n]"), ("[Skill setup note: ", "]\n\n"),
                  ("[This skill has supporting files", "/scripts/foo.js`)."))
_EXCERPT_JOINT = "\x1e"


def _cut_after(text: str, marker: str, stop: str, find) -> str | None:
    at = find(marker)
    return (text[at + len(marker):].split(stop, 1)[0].strip() or None) if at >= 0 else None


def as_typed(text: str) -> str:
    """A /skill message as Patrick typed it ("/work fix the title"), or the text unchanged."""
    if text.startswith(_AUTO_PREFIX):
        name = (re.match(re.escape(_AUTO_PREFIX) + r'([^"]*)"', text) or [None, ""])[1]
        end = text.rfind(_AUTO_DIR_NOTE_END)
        if end == -1:
            return f"/{name}" if name else text
        tail = text[end + len(_AUTO_DIR_NOTE_END):].lstrip()
        while stop := next((e for b, e in _AUTO_TRAILING if tail.startswith(b)), None):
            cut = tail.find(stop)
            tail = tail[cut + len(stop):].lstrip() if cut >= 0 else ""
        return " ".join(tail.split()) or (f"/{name}" if name else text)
    if not text.startswith(_SKILL_PREFIX):
        return text
    m = _SKILL_NAME.match(text)
    name = (m.group(1) if m else "").strip()
    label = name if name.startswith("/") else f"/{name}"
    if _BUNDLE_MARKER in text:
        said = _cut_after(text, _BUNDLE_INSTRUCTION, _BUNDLE_FIRST_BLOCK, text.find)
    elif _SKILL_MARKER in text:
        said = _cut_after(text, _SKILL_INSTRUCTION, _SKILL_RUNTIME_NOTE, text.rfind)
    else:
        said = None
    if said:
        said = " ".join(said.split(_EXCERPT_JOINT)[0].split())
    if said:
        return f"{label} {said}" if name else said
    return label if name else text


# What Patrick wrote, apart from what Hermes attached to it: Hermes keeps an @file: reference where it was
# typed and puts the file's text under "--- Attached Context ---" (agent/context_references.py); a long
# paste in Hermes Desktop is such a file, composer-pastes/pasted_content_<stamp>.txt. A list line shows the
# words, or "Pasted text" or the file's name, never the reference or the attached text (Hermes Desktop's
# own rule, chat-messages/hydration.ts). The phone shows the whole message the same way (app.js authored).
_ATTACHED = re.compile(r"(?:^|\n)--- Attached Context ---[ \t]*\n")
_WARNINGS = re.compile(r"(?:^|\n)--- Context Warnings ---.*\Z", re.S)
_REF = re.compile(r"""@(file|folder|url|image|tool|terminal):("[^"\n]+"|'[^'\n]+'|`[^`\n]+`|\S+)""")
_PASTE = re.compile(r"(?:^|[\\/])pasted_content_[\w-]+\.txt$")


def _ref_label(kind: str, target: str) -> str:
    target = target[1:-1] if target[:1] in "\"'`" and target[-1:] == target[:1] else target
    if kind == "file" and _PASTE.search(target):
        return "Pasted text"
    return [p for p in re.split(r"[\\/]", target) if p][-1] if target.strip("\\/") else target


def line_of(text: str) -> str:
    """One line for a list: what was written, else what was attached."""
    cut = _ATTACHED.search(text)
    words = _WARNINGS.sub("", text[:cut.start()] if cut else text)
    labels = [_ref_label(m.group(1), m.group(2)) for m in _REF.finditer(words)]
    words = _REF.sub("", words)
    # Its line breaks stay: the phone reads Markdown's marks (a list item, a heading) at the start of a
    # line, so it can show plain words. Flattened first, "- **Why:**" showed as it is (2 Nov).
    line = "\n".join(" ".join(part.split()) for part in words.splitlines() if part.strip())
    return line or ", ".join(dict.fromkeys(labels))


# ── reading Hermes's chats ────────────────────────────────────────────────

LIST_SQL = f"""
SELECT s.id, s.title, coalesce(s.last_activity_at, s.started_at) AS last_at, s.pinned AS pinned,
  s.last_read_at AS last_read FROM sessions s
WHERE s.archived = 0 AND s.hidden = 0
  AND s.source NOT IN ({",".join("?" * len(NOT_LISTED))})
  AND coalesce(s.end_reason, '') != 'compression'
  AND (s.model_config IS NULL OR NOT json_valid(s.model_config)
       OR (json_extract(s.model_config, '$._delegate_from') IS NULL))
ORDER BY last_at DESC LIMIT ?
"""
# A compressed chat goes on in a new session whose parent ended with 'compression'; only the newest
# is listed, as Hermes's pickers show one row for it (hermes_state_sessions.py _expand_compression_lineage_ids).
# A pinned chat heads the list, newest first, however old it is, as Desktop lists it (#101; Hermes's list
# endpoints back-fill pins past their limit, hermes_cli/web_routers/sessions.py include_pinned).
# The chats Hermes hides (archived), as the Hidden chats page lists them (chats_page with archived).
HIDDEN_SQL = LIST_SQL.replace("WHERE s.archived = 0", "WHERE s.archived = 1")
HIDDEN_MAX = 1_000_000


def _pins(con: sqlite3.Connection) -> bool:
    """Whether this Hermes's store keeps pins (sessions.pinned): one from before it pins nothing."""
    return "pinned" in _columns(con, "sessions")


def _listing(con: sqlite3.Connection, sql: str) -> str:
    """LIST_SQL as this Hermes's store can run it: one from before pins pins nothing, and one from before
    read marks (sessions.last_read_at) has none."""
    have = _columns(con, "sessions")
    if "pinned" not in have:
        sql = sql.replace("s.pinned", "0")
    if "last_read_at" not in have:
        sql = sql.replace("s.last_read_at", "NULL")
    return sql


def _read(row: dict, last_at, last_read, have: bool) -> dict:
    """A chat's read mark, as Hermes's own SessionDB.session_unread tells it (#103): unread when it was active
    after the mark. A chat with no mark (NULL) is read, and `read_mark` false says so, so opening it here
    sets one, as Desktop's does once it is marked; a store without read marks says nothing."""
    if not have:
        return row
    if last_read is None:
        return row | {"read_mark": False}
    return row | ({"unread": True} if float(last_at or 0) > float(last_read) else {})


# His Bot Chat, the chat Bot Mode and every Bot's message to him land in. Hermes keeps it hidden from
# its pickers, and its name is its identity: the canonical one is the hidden, unarchived row titled
# exactly "Bot Chat" (hermes_state_titles.py CANONICAL_BOT_CHAT_TITLE; gateway/session_bot.py finds it
# by that title, then goes on to its compression tip). The phone lists it first, by the id it goes on as.
BOT_CHAT = "Bot Chat"
BOT_CHAT_SQL = "SELECT id FROM sessions WHERE title = ? AND hidden = 1 AND archived = 0 ORDER BY started_at DESC LIMIT 1"
# A list line comes from the newest message that has words: a turn whose newest row is a tool call or
# an image alone once left his Hermes's Bot Chat with an empty line (2 Nov).
LINE_LOOK = 20
FIRST_SQL = ("SELECT m.content, {marks} FROM messages m WHERE m.session_id = ? AND m.active = 1 AND m.role = 'user' "
             "AND m.content IS NOT NULL AND m.content != '' {shown}ORDER BY m.id LIMIT ?")
MESSAGES_SQL = ("SELECT m.role, m.content, m.timestamp, {marks} FROM messages m WHERE m.session_id = ? AND m.active = 1 "
                "AND m.role IN ('user', 'assistant') AND m.content IS NOT NULL AND m.content != '' {shown}"
                "ORDER BY m.id DESC LIMIT ?")

# The rows of role user that nobody wrote (Patrick's screenshot, 11 Nov 8:25 PM: Magpie's line in the Bots
# list read "You: [IMPORTANT: Background process proc_..."). Hermes puts a turn it starts by itself (a
# background command's notice, a delegation's result, a heartbeat) in the chat as a user row and marks it
# with display_kind (Hermes v0.23.0 gateway/run_turn_prepare.py display_kind_for_event, the kinds of
# gateway/response_filters.py MACHINERY_DISPLAY_KINDS); Desktop draws those as notices, never as his. A row
# marked "hidden" is one Hermes never draws at all (hermes_state_common.py _PREVIEW_ELIGIBLE_SQL). The phone
# does the same: such a row is role "notice", in Hermes's own short words when it kept them (display_text),
# and is never a chat's line or name; a hidden row is not read.
NOTICE_KINDS = ("internal_notification", "process_complete", "async_delegation_complete")
HIDDEN_KIND = "hidden"


def with_marks(con: sqlite3.Connection, sql: str) -> str:
    """FIRST_SQL or MESSAGES_SQL as this store can run it: its rows' display_kind and display_metadata as
    `kind` and `meta`, and no hidden row. A store from before Hermes kept them marks nothing."""
    cols = _columns(con, "messages")
    kind = "m.display_kind" if "display_kind" in cols else "NULL"
    meta = "m.display_metadata" if "display_metadata" in cols else "NULL"
    shown = f"AND coalesce(m.display_kind, '') != '{HIDDEN_KIND}' " if "display_kind" in cols else ""
    return sql.format(marks=f"{kind} AS kind, {meta} AS meta", shown=shown)


def role_of(row) -> str:
    """A row's role as the phone shows it: "notice" for a user row Hermes put in itself."""
    return "notice" if row["role"] == "user" and row["kind"] in NOTICE_KINDS else row["role"]


def said_text(row) -> str:
    """What a row says: a notice in the words Hermes keeps for showing it, when it kept them."""
    if role_of(row) == "notice":
        try:
            meta = json.loads(row["meta"]) if isinstance(row["meta"], str) else None
        except json.JSONDecodeError:
            meta = None
        shown = meta.get("display_text") if isinstance(meta, dict) else None
        if isinstance(shown, str) and shown.strip():
            return shown.strip()
    return _text(row["content"])


def _ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    return con


# Hermes's projects (hermes_cli/projects_db.py, $HERMES_HOME/projects.db): each folder of a project not archived,
# its main folder first, as Desktop offers them to start a new chat in (#110).
PROJECTS = 30
PROJECTS_SQL = ("SELECT p.name, f.path, f.label FROM projects p JOIN project_folders f ON f.project_id = p.id "
                "WHERE p.archived = 0 ORDER BY p.created_at, p.id, f.is_primary DESC, f.added_at, f.path LIMIT ?")
FOLDER_MAX = 300


def projects(home: Path) -> list[dict]:
    """The folders of Hermes's projects, read only: [{name, path}], none when Hermes has no projects."""
    db = home / "projects.db"
    if not db.is_file():
        return []
    try:
        con = _ro(db)
    except sqlite3.Error:
        return []
    try:
        rows = con.execute(PROJECTS_SQL, (PROJECTS,)).fetchall()
    except sqlite3.Error:
        return []  # a projects.db without its tables yet: Hermes made none
    finally:
        con.close()
    out = []
    for r in rows:
        path = r["path"]
        if not isinstance(path, str) or not 1 <= len(path) <= FOLDER_MAX or any(ch < " " for ch in path):
            continue
        name = " ".join(str(r["name"] or "").split())[:80]
        label = " ".join(str(r["label"] or "").split())[:80]
        out.append({"name": f"{name} ({label})" if label and label != name else name or path, "path": path})
    return out


def snapshot(state_db: Path, wanted: list[str], now: datetime, messages: int = MESSAGES) -> dict:
    """The chat list and the open chats' last messages, from Hermes's state.db, read only, and the folders of
    its projects."""
    con = _ro(state_db)
    try:
        bot = bot_chat(con)
        rows = [r for r in con.execute(_listing(con, LIST_SQL.replace("ORDER BY last_at", "ORDER BY pinned DESC, last_at")),
                                       (*NOT_LISTED, CHATS)).fetchall() if not bot or r["id"] != bot["id"]]
        chats = [bot] if bot else []
        chats += [_row(con, r) for r in rows[:CHATS - len(chats)]]
        # How many chats the Hidden chats page lists, for the chat list's "Hidden chats (3)" (#102).
        hidden = con.execute(f"SELECT count(*) FROM ({_listing(con, HIDDEN_SQL)})", (*NOT_LISTED, HIDDEN_MAX)).fetchone()[0]
        open_ids = [c["id"] for c in chats[:OPEN_RECENT]]
        open_ids += [w for w in wanted if w not in open_ids]
        opened = []
        for sid in open_ids:
            msgs = con.execute(with_marks(con, MESSAGES_SQL), (sid, messages)).fetchall()
            opened.append({"id": sid, "messages": [{"role": role_of(m), "text": said_text(m)[:TEXT],
                                                    "at": _iso(m["timestamp"])} for m in reversed(msgs)]})
    finally:
        con.close()
    return {"source_time": now.isoformat(), "chats": chats, "open": opened, "hidden": hidden,
            "projects": projects(state_db.parent)}


# A chat's compression lineage, as Hermes's own hermes_state_sessions.py _LINEAGE_CTE_SQL walks it: the
# chats it went on from (each ended with 'compression') and the chats it goes on as.
LINEAGE_SQL = """
WITH RECURSIVE
  ancestors(id) AS (
    SELECT ?
    UNION
    SELECT parent.id FROM ancestors a JOIN sessions child ON child.id = a.id
    JOIN sessions parent ON parent.id = child.parent_session_id WHERE parent.end_reason = 'compression'),
  descendants(id, depth) AS (
    SELECT ?, 0
    UNION
    SELECT child.id, d.depth + 1 FROM descendants d JOIN sessions parent ON parent.id = d.id
    JOIN sessions child ON child.parent_session_id = parent.id WHERE parent.end_reason = 'compression')
"""


def _columns(con: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}


def bot_chat(con: sqlite3.Connection) -> dict | None:
    """His Bot Chat as the phone lists it: the id it goes on as now, or None when this Hermes has none."""
    row = con.execute(BOT_CHAT_SQL, (BOT_CHAT,)).fetchone()
    if row is None:
        return None
    tip = con.execute(LINEAGE_SQL + _listing(con, "SELECT s.id, coalesce(s.last_activity_at, s.started_at) AS last_at, "
                      "s.last_read_at AS last_read FROM descendants d JOIN sessions s ON s.id = d.id "
                      "ORDER BY d.depth DESC, s.started_at DESC LIMIT 1"), (row["id"], row["id"])).fetchone()
    # Its line comes from its whole lineage: the chat it goes on as now may hold no message with words yet.
    lineage = [r["id"] for r in con.execute(LINEAGE_SQL + "SELECT id FROM ancestors UNION SELECT id FROM descendants",
                                            (row["id"], row["id"])).fetchall()]
    return _read({"id": tip["id"], "title": BOT_CHAT, "last_at": _iso(tip["last_at"]), "preview": _line(con, lineage),
                  "bot_chat": True}, tip["last_at"], tip["last_read"], "last_read_at" in _columns(con, "sessions"))


def _line(con: sqlite3.Connection, ids: list[str]) -> str:
    """A chat's list line: the newest of its last LINE_LOOK messages that has words (line_of), and was said by
    him or Hermes: a notice is never the line."""
    marks = ",".join("?" * len(ids))
    sql = with_marks(con, MESSAGES_SQL).replace("m.session_id = ?", f"m.session_id IN ({marks})")
    for m in con.execute(sql, (*ids, LINE_LOOK)):
        if role_of(m) == "notice":
            continue
        line = line_of(_text(m["content"]))
        if line:
            return line[:200]
    return ""


def _row(con: sqlite3.Connection, r: sqlite3.Row) -> dict:
    """One chat of the list. A chat Hermes has not titled is named by its first message, as Hermes Desktop
    names it (chat-runtime.ts sessionTitle: the title, else the preview, the first message Patrick wrote);
    `first` goes only with an untitled chat, so a rename still starts from Hermes's own title."""
    row = {"id": r["id"], "title": r["title"] or "", "last_at": _iso(r["last_at"]), "preview": _line(con, [r["id"]])}
    if "pinned" in r.keys() and r["pinned"]:
        row["pinned"] = True
    if "last_read" in r.keys():
        row = _read(row, r["last_at"], r["last_read"], "last_read_at" in _columns(con, "sessions"))
    if not row["title"]:
        for m in con.execute(with_marks(con, FIRST_SQL), (r["id"], 5)):
            first = "" if role_of({"role": "user", "kind": m["kind"]}) == "notice" else line_of(_text(m["content"]))
            if first:
                row["first"] = first[:120]
                break
    return row


def chat_exists(state_db: Path, session_id: str) -> bool:
    con = _ro(state_db)
    try:
        return con.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone() is not None
    finally:
        con.close()


def _fork_child(row) -> bool:
    """Hermes's _is_explicit_fork_child_row with include_reset (hermes_state_messages.py:1878): a branch,
    delegate, tool or reset child of its parent is a conversation of its own."""
    if row["source"] == "tool":
        return True
    try:
        cfg = json.loads(row["model_config"]) if isinstance(row["model_config"], str) else row["model_config"]
    except json.JSONDecodeError:
        return False
    if not isinstance(cfg, dict):
        return False
    markers = (cfg.get("_branched_from"), cfg.get("_delegate_from"), cfg.get("_reset_from"))
    parent = row["parent_session_id"]
    return parent in markers if parent else any(m is not None for m in markers)


# How Hermes itself ended a turn (hermes_state_common.py session_admissions; gateway/session_results.py keeps
# each finished admission's result in state_meta under this key, hermes_state_terminal.py RESULT_PREFIX).
RESULT_PREFIX = "gateway.admission.result.v1."
SETTLE_SECONDS = 60       # how often one message left uncertain is looked up again while its turn has not ended
SETTLE_ADMISSIONS = 200   # the newest admissions of its chat looked through for it
CLOCKS_APART = 60.0       # Hermes's store and the core stamp their rows apart, by less than this
# How Hermes marks a message it put into a turn already running (its agent/prompt_builder.py STEER_MARKER_OPEN).
STEERED_ROW = "[OUT-OF-BAND USER MESSAGE"


def hermes_verdict(state_db: Path, session_id: str, text: str) -> tuple[str, str, str] | None:
    """How Hermes ended the turn of a message this connector could only call uncertain (it stopped watching
    the turn, or the turn's process went before it said), read from Hermes's own record: (outcome, reason,
    reply), or None while that is not known yet.

    The message's turn is the newest admission of its chat whose text is the message's. Once Hermes has ended
    it: "confirmed" when Hermes completed it (reply: its answer); "failed" when it failed or was interrupted
    before any tool ran, which is when Hermes itself closes the turn with "Your request was not processed"
    (agent/turn_failure_copy.py failed_turn_notice), so nothing of it ran; "uncertain" when a tool ran first
    (Hermes says "Some actions may already have run"), which stays Patrick's to look at. Read only; any error
    is "not known yet", never a guess."""
    if not SESSION_ID.match(session_id or "") or not isinstance(text, str) or not text.strip():
        return None
    try:
        con = _ro(state_db)
    except (sqlite3.Error, OSError):
        return None
    try:
        found = None
        for row in con.execute("SELECT admission_id, payload_json, status, outcome FROM session_admissions "
                               "WHERE target_session_id = ? ORDER BY seq DESC LIMIT ?",
                               (session_id, SETTLE_ADMISSIONS)):
            try:
                payload = json.loads(row["payload_json"])
            except (TypeError, ValueError):
                continue
            if isinstance(payload, dict) and str(payload.get("text") or "").strip() == text.strip():
                found = row
                break
        if found is None or found["status"] != "terminal":
            return None
        end = _turn_end(con, found["admission_id"], found["outcome"])
    except sqlite3.Error:
        return None
    finally:
        con.close()
    if end is None:
        return None
    if end["completed"]:
        return "confirmed", "Hermes finished the turn", end["said"]
    if not end["ran"]:
        return "failed", f"Hermes ended the turn before anything ran ({end['why']})", ""
    return "uncertain", f"Hermes ended the turn after a tool ran ({end['why']})", ""


def _turn_end(con, admission_id: str, outcome: str | None) -> dict | None:
    """How Hermes ended one admission, from the result it keeps: whether it completed, whether a tool ran,
    why it stopped and what it said. None when no result was kept."""
    saved = con.execute("SELECT value FROM state_meta WHERE key = ?", (RESULT_PREFIX + admission_id,)).fetchone()
    try:
        value = (json.loads(saved["value"]) if saved else {}).get("result")
    except (TypeError, ValueError, AttributeError):
        value = None
    if not isinstance(value, dict):
        return None
    said = str(value.get("final_response") or "")
    messages = value.get("messages") if isinstance(value.get("messages"), list) else []
    return {"completed": outcome == "completed" and not value.get("failed") and not value.get("interrupted"),
            "ran": any(isinstance(m, dict) and (m.get("role") == "tool"
                                                or (m.get("role") == "assistant" and m.get("tool_calls")))
                       for m in messages),
            "why": " ".join(str(value.get("error") or said or outcome or "it ended").split())[:150], "said": said}


def hermes_took(state_db: Path, begins: str, since: float, until: float) -> tuple[str, str] | None:
    """Whether a Bot's Hermes took a message its connector could only call uncertain, read from Hermes's own
    record: (outcome, reason), or None while the turn has not ended or the record cannot be read. Only for
    the decision core's own messages to a Bot (connector_outbox), whose words name their card, task or
    message, so they are one message's alone; `begins` is how the message starts, up to where its closing
    words may differ from one release to the next, `since` is when the core wrote it and `until` the last
    moment it could have reached the chat.

    What is settled is the delivery ("sent" is "Hermes took it"), never that the work was done:
    - "confirmed" when Hermes ended the turn and the Bot had worked in it, finished or not. A Bot that
      stopped part way is seen as stopped by the owed-wake check, as after any turn;
    - "failed" when Hermes ended the turn before the Bot did anything (no sign-in, a usage limit);
    - "uncertain" when Hermes has nothing on the message, or not how it ended.
    The newest admission that starts so is the message's. One with no admission of its own, put into a turn
    already running or from before Hermes kept admissions, is read from the chat: the message is there, and
    the Bot spoke after it. Read only; any error is None."""
    if not isinstance(begins, str) or not begins.strip():
        return None
    begins = begins.strip()
    try:
        con = _ro(state_db)
    except (sqlite3.Error, OSError):
        return None
    try:
        row = con.execute(
            "SELECT admission_id, status, outcome FROM session_admissions WHERE substr(ltrim(CASE WHEN "
            "json_valid(payload_json) THEN json_extract(payload_json, '$.text') END, ?), 1, ?) = ? "
            "ORDER BY seq DESC LIMIT 1",
            (" \t\r\n", len(begins), begins)).fetchone()
        if row is not None:
            if row["status"] != "terminal":
                return None
            end = _turn_end(con, row["admission_id"], row["outcome"])
            if end is None:
                return "uncertain", "it took the message and kept no word of how the turn ended"
            if end["completed"]:
                return "confirmed", "Hermes finished the turn"
            if end["ran"]:
                return "confirmed", f"Hermes took it; the turn stopped part way ({end['why']})"
            return "failed", f"Hermes ended the turn before anything ran ({end['why']})"
        # Chat by chat and by time, as the store's index has them: a Bot's store is gigabytes of rows.
        said = con.execute(
            "SELECT m.id, m.session_id FROM (SELECT DISTINCT session_id FROM messages) s CROSS JOIN messages m "
            "WHERE m.session_id = s.session_id AND m.timestamp BETWEEN ? AND ? AND m.role = 'user' "
            "AND (substr(ltrim(m.content, ?), 1, ?) = ? OR (instr(m.content, ?) = 1 AND instr(m.content, ?) > 0)) "
            "ORDER BY m.id DESC LIMIT 1",
            (since - CLOCKS_APART, until, " \t\r\n", len(begins), begins, STEERED_ROW, begins)).fetchone()
        after = said and con.execute(
            "SELECT role FROM messages WHERE session_id = ? AND id > ? AND (role = 'assistant' OR (role = 'user' "
            "AND instr(content, ?) != 1)) ORDER BY id LIMIT 1", (said["session_id"], said["id"], STEERED_ROW)).fetchone()
        if after and after["role"] == "assistant":
            return "confirmed", "Hermes took it; the Bot answered in its chat"
        return "uncertain", ("the message is in the chat with no answer after it" if said else
                             "nothing on this message")
    except sqlite3.Error:
        return None
    finally:
        con.close()


def turn_held(state_db: Path, session_id: str, since: float) -> bool:
    """Whether another Hermes process holds this chat's turn, taken before `since` (when this connector's
    own turn started), so the turn waits for it. Hermes runs one turn at a time in a conversation: a new
    one waits for the turn lease (agent/turn_facade_lease.py:297, up to 30 minutes), keyed by the chat's
    first compression ancestor (hermes_state_compression.py:683, mirrored here) in session_turn_leases.
    Read only; any error is "not known to wait", never a guess."""
    try:
        con = _ro(state_db)
    except (sqlite3.Error, OSError):
        return False
    try:
        def row(sid):
            return con.execute("SELECT id, parent_session_id, source, model_config, end_reason FROM sessions "
                               "WHERE id = ?", (sid,)).fetchone()
        current, seen = row(session_id), {session_id}
        while current:
            parent_id = current["parent_session_id"]
            if not parent_id or parent_id in seen or _fork_child(current):
                break
            parent = row(parent_id)
            if not parent or parent["end_reason"] != "compression":
                break
            seen.add(parent_id)
            current = parent
        key = current["id"] if current else session_id
        held = con.execute("SELECT acquired_at, expires_at FROM session_turn_leases WHERE conversation_id = ?",
                           (key,)).fetchone()
        return bool(held) and held["acquired_at"] < since and held["expires_at"] > time.time()
    except sqlite3.Error:
        return False
    finally:
        con.close()


def chats_page(state_db: Path, before: str | None, q: str, n: int = PAGE_CHATS, archived: bool = False,
               found: list[dict] | None = None) -> dict:
    """Chats Hermes's own pickers list, newest first, older than `before`; with `archived`, the ones Hermes
    hides instead (to bring one back). A search for `q` is `found`, what Hermes's own search found for it
    (Hermes.search): found_page."""
    if q:
        return found_page(state_db, found or [], q, n)
    sql = LIST_SQL.replace("ORDER BY last_at DESC LIMIT ?", "")
    if archived:
        sql = sql.replace("WHERE s.archived = 0", "WHERE s.archived = 1")
    where, args = [], [*NOT_LISTED]
    if before:
        where.append("coalesce(s.last_activity_at, s.started_at) < ?")
        args.append(datetime.fromisoformat(before).timestamp())
    # The chat list's pinned chats head its first page, after his Bot Chat, and are left out of every page,
    # so paging by time never lists one twice. A hidden chat is listed by time, pinned or not.
    pins = None if archived else sql.rstrip() + "\n  AND s.pinned = 1\nORDER BY last_at DESC, s.id LIMIT ?"
    if not archived:
        where.append("s.pinned = 0")
    sql = sql.rstrip() + "".join(f"\n  AND {w}" for w in where) + "\nORDER BY last_at DESC, s.id LIMIT ?"
    con = _ro(state_db)
    try:
        # It heads the first page of the chat list. It is never archived (BOT_CHAT_SQL takes only the
        # unarchived one), so a page of hidden chats never lists it.
        bot = None if archived else bot_chat(con)
        chats = [bot] if bot and not before else []
        if pins and not before and _pins(con):
            chats += [_row(con, r) for r in con.execute(_listing(con, pins), (*NOT_LISTED, n - len(chats))).fetchall()
                      if not bot or r["id"] != bot["id"]]
        room = n - len(chats)
        rows = [r for r in con.execute(_listing(con, sql), (*args, room + 1)).fetchall()
                if not bot or r["id"] != bot["id"]]
        chats += [_row(con, r) for r in rows[:room]]
    finally:
        con.close()
    return {"chats": chats, "more": len(rows) > room}


def found_page(state_db: Path, found: list[dict], q: str, n: int = PAGE_CHATS) -> dict:
    """The chats Hermes's search found for `q` that its pickers list (as LIST_SQL lists them), newest first,
    at most `n`. His Bot Chat is listed when the search found it or any chat it was compressed from, or `q`
    is in its name. A chat's line is the words the search matched, else its newest line."""
    snippets = {f["id"]: str(f.get("snippet") or "") for f in found
                if isinstance(f, dict) and isinstance(f.get("id"), str)}
    sql = LIST_SQL.replace("ORDER BY last_at DESC LIMIT ?", "").rstrip()
    con = _ro(state_db)
    try:
        bot = bot_chat(con)
        lineage = set()
        if bot:
            lineage = {r["id"] for r in con.execute(LINEAGE_SQL + "SELECT id FROM ancestors UNION SELECT id FROM "
                                                    "descendants", (bot["id"], bot["id"])).fetchall()}
        ids = [i for i in snippets if i not in lineage][:PAGE_CHATS]
        rows = con.execute(_listing(con, sql) + f"\n  AND s.id IN ({','.join('?' * len(ids))})",
                           (*NOT_LISTED, *ids)).fetchall()
        chats = []
        hit = next((snippets[i] for i in snippets if i in lineage), "" if q.lower() in BOT_CHAT.lower() else None)
        if bot and hit is not None:
            chats.append(bot | ({"preview": hit} if hit else {}))
        for r in rows:
            row = _row(con, r)
            if snippets[r["id"]]:
                row["preview"] = snippets[r["id"]]
            chats.append(row)
    finally:
        con.close()
    # Newest first, his Bot Chat among the rest: a search pins nothing.
    chats.sort(key=lambda c: (c["last_at"], c["id"]), reverse=True)
    return {"chats": chats[:n], "more": False}


def messages_page(state_db: Path, session_id: str, before: int | None, n: int = PAGE_MESSAGES) -> dict:
    """One page of a chat's messages, the newest `n` older than Hermes's message id `before`, oldest
    first, across its whole compression lineage, by Hermes's own message ids. `gone` when Hermes no
    longer has the chat; `continued_as` the chat it goes on as when Hermes compressed it."""
    con = _ro(state_db)
    try:
        if con.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone() is None:
            return {"messages": [], "more": False, "gone": True, "continued_as": None}
        tip = con.execute(LINEAGE_SQL + "SELECT d.id FROM descendants d JOIN sessions s ON s.id = d.id "
                          "ORDER BY d.depth DESC, s.started_at DESC LIMIT 1", (session_id, session_id)).fetchone()[0]
        cols = _columns(con, "messages")
        summary = "AND m._compressed_summary = 0 " if "_compressed_summary" in cols else ""
        rows = con.execute(
            LINEAGE_SQL + with_marks(con, "SELECT m.id, m.role, m.content, m.timestamp, {marks} FROM messages m "
            "WHERE m.session_id IN (SELECT id FROM ancestors UNION SELECT id FROM descendants) AND m.active = 1 "
            "AND m.role IN ('user', 'assistant') AND m.content IS NOT NULL AND m.content != '' {shown}") + summary +
            "AND (? IS NULL OR m.id < ?) ORDER BY m.id DESC LIMIT ?",
            (session_id, session_id, before, before, n + 1)).fetchall()
        shown = list(reversed(rows[:n]))
        ran = turn_tools(con, session_id, rows[n]["id"] if len(rows) > n else 0, shown, cols) if shown else {}
    finally:
        con.close()
    msgs = []
    for r in shown:
        m = {"mid": r["id"], "role": role_of(r), "text": said_text(r)[:PAGE_TEXT], "at": _iso(r["timestamp"]),
             "reactions": reactions(r["meta"])}
        if r["id"] in ran:
            m["tools"], more = ran[r["id"]][-TOOLS_SHOWN:], len(ran[r["id"]]) - TOOLS_SHOWN
            if more > 0:
                m["tools_more"] = more
        msgs.append(m)
    return {"messages": msgs, "more": len(rows) > n, "gone": False,
            "continued_as": tip if tip != session_id else None, "read_at": datetime.now(timezone.utc).isoformat()}


# The tools a reply ran, kept in the reply as Desktop keeps them (TWHermesAgents #106): one line each, and
# Show opens what the tool was given and what it returned. Hermes keeps a turn's tool calls on its
# assistant rows (tool_calls, OpenAI's shape: [{id, function: {name, arguments}}]) and each result on a
# row of role tool (tool_call_id, tool_name, content), between his message and the reply's words.
TOOLS_SHOWN = 24          # the newest of one reply's tools; the rest are counted
TOOL_ARGS = 600           # characters of what a tool was given
TOOL_RESULT = 1500        # characters of what it returned
TOOL_PREVIEW = 160
TOOL_ROWS = 2000          # tool rows read for one page at most
PREVIEW_KEYS = ("command", "cmd", "path", "file_path", "query", "url", "pattern", "goal", "name", "prompt")


def _tool_args(raw) -> tuple[str, str]:
    """What a tool was given, as its arguments read (pretty JSON when they are JSON), and a one-line preview."""
    try:
        args = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError:
        args = raw
    if isinstance(args, dict):
        first = next((args[k] for k in PREVIEW_KEYS if isinstance(args.get(k), str) and args[k].strip()),
                     next((v for v in args.values() if isinstance(v, str) and v.strip()), ""))
        given = json.dumps(args, ensure_ascii=False, indent=1)
    else:
        first = given = "" if args is None else str(args)
    return given[:TOOL_ARGS], " ".join(str(first).split())[:TOOL_PREVIEW]


def _tool_failed(content) -> bool:
    """A result Hermes wrote as failing: a JSON object with an error, success false, or a non-zero exit code."""
    try:
        out = json.loads(content) if isinstance(content, str) and content.startswith("{") else None
    except json.JSONDecodeError:
        return False
    if not isinstance(out, dict):
        return False
    code = out.get("exit_code", out.get("returncode"))
    return bool(out.get("error")) or out.get("success") is False or (
        isinstance(code, int) and not isinstance(code, bool) and code != 0)


def turn_tools(con: sqlite3.Connection, session_id: str, lo: int, shown, cols: set[str]) -> dict[int, list[dict]]:
    """The tools each reply on a page ran, by its row id. A tool called after one shown message belongs to the
    next shown message when that is a reply; a turn that ran tools and wrote no words shows none (its own
    message says what came of it). `lo` is the shown message before this page (0 for none), so a reply at
    the top of a page finds the tools it ran before it."""
    if not {"tool_calls", "tool_call_id"} <= cols:
        return {}
    hi = shown[-1]["id"]
    rows = con.execute(
        LINEAGE_SQL + "SELECT m.id, m.role, m.tool_calls, m.tool_call_id, substr(m.content, 1, ?) AS content "
        "FROM messages m WHERE m.session_id IN (SELECT id FROM ancestors UNION SELECT id FROM descendants) "
        "AND m.active = 1 AND m.id >= ? AND m.id < ? AND ((m.role = 'assistant' AND m.tool_calls IS NOT NULL "
        "AND m.tool_calls NOT IN ('', '[]', 'null')) OR m.role = 'tool') ORDER BY m.id LIMIT ?",
        (session_id, session_id, TOOL_RESULT + 1, lo, hi, TOOL_ROWS)).fetchall()
    calls: dict[str, dict] = {}
    order: list[tuple[int, dict]] = []
    for r in rows:
        if r["role"] == "assistant":
            try:
                listed = json.loads(r["tool_calls"])
            except (json.JSONDecodeError, TypeError):
                continue
            for c in listed if isinstance(listed, list) else []:
                fn = c.get("function") if isinstance(c, dict) else None
                name = fn.get("name") if isinstance(fn, dict) else None
                if not isinstance(name, str) or not TOOL_NAME.match(name):
                    continue
                given, preview = _tool_args(fn.get("arguments"))
                tool = {"name": name, "preview": preview, "args": given, "result": None, "error": False}
                if isinstance(c.get("id"), str):
                    calls[c["id"]] = tool
                order.append((r["id"], tool))
        elif isinstance(r["tool_call_id"], str) and r["tool_call_id"] in calls:
            tool = calls[r["tool_call_id"]]
            tool["result"] = (r["content"] or "")[:TOOL_RESULT]
            tool["error"] = _tool_failed(r["content"])
    out: dict[int, list[dict]] = {}
    for at, tool in order:
        nxt = next((m for m in shown if m["id"] > at), None)
        if nxt is not None and nxt["role"] == "assistant":
            out.setdefault(nxt["id"], []).append(tool)
    return out


REACTION_BY = {"user": "patrick", "agent": "hermes"}


def reactions(raw) -> list[dict]:
    """The reactions Hermes keeps on a message row, under display_metadata's "reactions": one per
    person, {emoji, author} with author "user" (Patrick) or "agent" (Hermes). Older rows carry the
    JSON as a string inside a string (hermes_state_messages.py _decode_display_metadata)."""
    meta = raw
    for _ in range(2):
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except json.JSONDecodeError:
                return []
    out = []
    for r in (meta.get("reactions") if isinstance(meta, dict) else None) or []:
        if isinstance(r, dict) and r.get("author") in REACTION_BY and isinstance(r.get("emoji"), str) and r["emoji"]:
            out.append({"emoji": r["emoji"][:16], "by": REACTION_BY[r["author"]]})
    return out[:8]


def fitted_page(state_db: Path, req: dict, found: list[dict] | None = None) -> bytes:
    """A page as the core takes it: under its size, with fewer rows if need be. The cursor is the oldest row
    sent, so a shorter page leaves no gap."""
    n = PAGE_CHATS if req["kind"] in ("chats", "archived") else PAGE_MESSAGES
    while True:
        if req["kind"] in ("chats", "archived"):
            page = chats_page(state_db, req.get("before"), req.get("q") or "", n, archived=req["kind"] == "archived",
                              found=found)
        else:
            page = messages_page(state_db, req["chat"], req.get("before"), n)
        body = json.dumps({"id": req["id"], "page": page}, ensure_ascii=False).encode("utf-8")
        if len(body) <= FEED_BYTES or n <= 1:
            return body
        n //= 2


def fitted(state_db: Path, wanted: list[str], now: datetime) -> bytes:
    """The feed as the core takes it: under its size, with fewer messages in each open chat if need be."""
    n = MESSAGES
    while True:
        body = json.dumps(snapshot(state_db, wanted, now, n), ensure_ascii=False).encode("utf-8")
        if len(body) <= FEED_BYTES or n <= 1:
            return body
        n //= 2


# ── running a turn ────────────────────────────────────────────────────────

# How room_send.py's turn says Hermes took a message, and the live line's state for it.
ADMISSIONS = {"started": "thinking", "queued": "queued", "steered": "steered", "redirected": "redirected"}
ASK_KEYS = ("prompt_id", "kind", "question", "description", "command", "choices", "multi_select")
MAX_ASKS = 3


class Waker:
    """Wakes a connector's loops the moment the core has new work for it (wakes.py): a thread holding one
    wait open on the core at a time, which sets each of `events` when the core's number changes, and once
    at its first answer (for whatever was queued before it). A core that does not answer the wait (one
    older than it, or the network) is asked again in half a minute, and the loops claim every POLL_SECONDS
    meanwhile, as they always did: a retry for a failure outside the connector, never a guess at timing."""

    def __init__(self, ask, events: list, seconds: float):
        self.ask, self.events, self.seconds = ask, events, seconds

    def start(self) -> threading.Thread:
        t = threading.Thread(target=self.follow, name="wakes", daemon=True)
        t.start()
        return t

    def follow(self, sleep=time.sleep, rounds: int | None = None) -> None:
        after = None
        while rounds is None or rounds > 0:
            if rounds is not None:
                rounds -= 1
            status, body = self.ask({"seconds": 0} if after is None else {"after": after, "seconds": self.seconds})
            n = body.get("n") if status == 200 and isinstance(body, dict) else None
            if type(n) is not int:
                after = None
                sleep(POLL_SECONDS * 6)
                continue
            if n != after:
                for e in self.events:
                    e.set()
            after = n


class LiveTurn:
    """What one turn shows while it runs, in order, as Hermes Desktop draws it (Patrick, 9 Nov: "I want it all
    to be live"): its thinking, the reply's text as it is written (and any words between its tools), each tool
    with the preview Hermes makes of it and whether it is done, its subagents, and the status lines Hermes
    says (a background command finishing, a goal, a loop). In this connector's memory only; the core holds
    what it is sent in memory only too (live_turns.py). `v` goes up with each change, so the sender posts a
    turn only when it changed."""

    PARTS = 60          # the newest parts of a turn kept; a text or thinking part keeps its newest TEXT characters
    TEXT = 12000

    def __init__(self):
        self.lock = threading.Lock()
        self.v = 0
        self.parts: list[dict] = []
        self.reply: str | None = None  # the whole reply, as Hermes's result line says it (a Bot's message to One)

    def _add(self, part: dict) -> None:
        self.parts.append(part)
        del self.parts[:-self.PARTS]

    def _words(self, kind: str, text) -> None:
        if not isinstance(text, str) or not text:
            return
        last = self.parts[-1] if self.parts else None
        if last and last["k"] == kind:
            last["text"] = (last["text"] + text)[-self.TEXT:]
        else:
            self._add({"k": kind, "text": text[-self.TEXT:]})

    def _step(self, sid) -> dict | None:
        return next((x for x in reversed(self.parts) if x["k"] == "step" and sid and x["id"] == sid), None)

    def hear(self, ev: dict) -> None:
        kind = ev.get("type")
        with self.lock:
            v = self.v
            if kind == "result":
                self.reply = ev.get("text") if isinstance(ev.get("text"), str) else ""
                return
            if kind == "text":
                self._words("text", ev.get("text"))
            elif kind == "thinking":
                self._words("think", ev.get("text"))
            elif kind == "step":
                self._add({"k": "step", "id": str(ev.get("id") or "")[:128], "name": str(ev.get("name") or "")[:64],
                           "preview": str(ev.get("preview") or "")[:200], "done": False, "error": False})
            elif kind == "step_progress" and (step := self._step(ev.get("id"))):
                step["progress"] = {"percent": ev.get("percent"), "message": str(ev.get("message") or "")[:200]}
            elif kind == "step_done" and (step := self._step(ev.get("id"))):
                step.update(done=True, error=ev.get("error") is True)
                step.pop("progress", None)
            elif kind == "subagent":
                sid = str(ev.get("id") or "")[:64]
                sub = next((x for x in self.parts if x["k"] == "sub" and x["id"] == sid), None)
                if sub is None:
                    sub = {"k": "sub", "id": sid, "goal": "", "status": "running", "tool": "", "preview": "",
                           "tools": 0, "summary": ""}
                    self._add(sub)
                for k in ("goal", "tool", "preview", "summary"):
                    if ev.get(k):
                        sub[k] = str(ev[k])[:600]
                if isinstance(ev.get("tools"), int):
                    sub["tools"] = ev["tools"]
                elif ev.get("event") == "tool":
                    sub["tools"] += 1
                if ev.get("event") == "complete":
                    sub["status"] = str(ev.get("status") or "completed")[:16]
                    sub["tool"] = sub["preview"] = ""
            elif kind in ("status", "background") and ev.get("text"):
                self._add({"k": "note", "text": str(ev["text"])[:300]})
            else:
                return
            self.v = v + 1

    def seen(self) -> tuple[int, list]:
        with self.lock:
            return self.v, [dict(x) for x in self.parts]


def follow_turn(stream, seen: dict, tell, live: LiveTurn | None = None) -> None:
    """Hermes's stream-json events of one turn, read as they come (hermes_cli/stream_json.py). The start and
    the end are kept in `seen` without their text (the session id and the exit code are all that is read
    from them), and `tell(state, tool)` hears each change of what the turn is doing, once: "thinking" (the
    start, its thinking, and after each tool's result), "writing" (the reply's text), or "tool" with the
    tool's name when it is a plain name (else None); `tell` never hears the words, a tool's input or its
    output. The Bots' connector reads its Bot Chat turns with this too (connector.py).

    A retry or an edit (room_send.py --tw-rewind) says first how taking the chat back went ({"type": "rewind"}),
    kept in `seen["rewind"]`: when Hermes refused it, nothing was sent.

    room_send.py's turn adds one line saying how Hermes took the message ({"type": "admission"}): "queued" (behind
    the turn already running, in Hermes's own queue), "steered" or "redirected" (into the running turn), or
    "started" (also said when a queued one leaves the queue to run). From then on `seen["admitted"]` is true:
    Hermes has the message; `seen["taken"]` keeps a steer or redirect for the rest of the turn.

    An attended turn (room_send.py `attended-chat`) also says each question or approval Hermes opens and
    settles ({"type": "ask"} and {"type": "ask_settled"}), kept in `seen["asks"]` by prompt id, and how an
    order went ({"type": "order"}), kept in `seen["order"]`; each is told again with the turn's state.

    With `live`, the turn is also kept as Desktop draws it, words and all (LiveTurn): the reply as it is
    written, the thinking, each tool with its preview, the subagents and the status lines, which room_send.py
    says from the gateway's own events (live_line)."""
    now = None
    for line in stream:
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        kind = ev.get("type")
        seen["events"] = seen.get("events", 0) + 1
        if kind in ("system", "result"):
            ev.pop("text", None)
            seen[kind] = ev
        if live is not None:
            live.hear(ev)
        state = {"system": ("thinking", None), "tool_result": ("thinking", None), "thinking": ("thinking", None),
                 "text": ("writing", None)}.get(kind)
        if kind == "rewind" and ev.get("status") in ("done", "refused"):
            # A retry or an edit took the chat back first (room_send.py --tw-rewind), or Hermes refused that.
            seen["rewind"] = {"status": ev["status"], "reason": str(ev.get("reason") or "")[:200]}
            continue
        if kind == "admission" and ev.get("status") in ADMISSIONS:
            seen["admitted"] = True
            sid = ev.get("session_id")
            if isinstance(sid, str) and SESSION_ID.match(sid):
                seen["session"] = sid  # the chat's id, a new chat's too, while its first turn runs
            aid = ev.get("admission_id")
            if (ev["status"] in ("queued", "started") and isinstance(sid, str) and SESSION_ID.fullmatch(sid)
                    and isinstance(aid, str) and SESSION_ID.fullmatch(aid)):
                receipt = {"session": sid, "admission": aid}
                before = seen.get("delivery_receipt")
                if before is not None and before != receipt:
                    seen.pop("delivery_receipt", None)
                    seen["delivery_receipt_conflict"] = True
                elif not seen.get("delivery_receipt_conflict"):
                    seen["delivery_receipt"] = receipt
            if ev["status"] in ("steered", "redirected"):
                seen["taken"] = ev["status"]
            state = (ADMISSIONS[ev["status"]], None)
        if kind == "tool_use":
            name = ev.get("name")
            state = ("tool", name if isinstance(name, str) and TOOL_NAME.match(name) else None)
        if kind in ("ask", "ask_settled", "order"):
            asks = seen.setdefault("asks", {})
            pid = ev.get("prompt_id")
            if kind == "ask" and isinstance(pid, str) and len(asks) < MAX_ASKS:
                asks[pid] = {k: ev[k] for k in ASK_KEYS if k in ev}
            elif kind == "ask_settled" and isinstance(pid, str):
                asks.pop(pid, None)
            elif kind == "order":
                seen["order"] = {k: ev[k] for k in ("op", "prompt_id", "status", "reason") if isinstance(ev.get(k), str)}
            tell(*(state or now or ("thinking", None)))
            now = state or now or ("thinking", None)
            continue
        if state and state != now:
            now = state
            tell(*state)


def _close(stream) -> None:
    try:
        stream.close()
    except OSError:  # the turn had already gone, and its end of the pipe with it
        pass


class Hermes:
    def __init__(self, hermes_cmd: list[str], ready_cmd: list[str], home_dir: Path, name: str,
                 state_db: Path | None = None, turn_cmd: list[str] | None = None):
        self.cmd, self.ready_cmd, self.home_dir, self.name = list(hermes_cmd), list(ready_cmd), home_dir, name
        # room_send.py in Hermes's runtime (helper_command), which takes `hermes chat`'s own arguments.
        self.turn_cmd = list(turn_cmd) if turn_cmd else list(hermes_cmd)
        self.state_db = state_db  # Hermes's own state.db, read only, to see a turn wait for the chat's turn

    def ready(self) -> tuple[str, str]:
        """(state, why): is this Hermes's gateway running? Asked without starting one.

        "ready", "gateway_down" (the check ran and found no gateway running) or "check_failed"
        (the check itself could not run), which the phone tells apart (plan Part 1)."""
        req = json.dumps({"op": "ready", "profile": "", "name": self.name}).encode("utf-8")
        try:
            out = subprocess.run(self.ready_cmd, input=req, capture_output=True, **quiet(),
                                 timeout=CHECK_SECONDS, cwd=str(self.home_dir), check=False, env=probe_env())
        except subprocess.TimeoutExpired as exc:
            return "check_failed", f"the readiness check did not answer in a minute; it printed: {printed(exc.stderr)}"[:200]
        except OSError:
            return "check_failed", "could not run the readiness check with Hermes's Python"
        try:
            got = json.loads(out.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
        except (IndexError, json.JSONDecodeError):
            got = None
        if not isinstance(got, dict):
            # The helper itself failed (a shell for a Python, Hermes not on its path): never "gateway down".
            return "check_failed", f"the readiness helper failed (exit {out.returncode}): {printed(out.stderr, 160)}"[:200]
        if got.get("ready") is True:
            return "ready", ""
        return "gateway_down", str(got.get("reason") or f"{self.name} is not ready")[:200]

    def search(self, q: str) -> tuple[list[dict] | None, str]:
        """(found, reason): the chats Hermes's own full-text search finds for `q` (room_send.py op `search`),
        through the same helper and Python as the readiness check; None with the reason when it could not."""
        req = json.dumps({"op": "search", "profile": "", "q": q, "limit": PAGE_CHATS,
                          "exclude": list(NOT_LISTED)}).encode("utf-8")
        try:
            out = subprocess.run(self.ready_cmd, input=req, capture_output=True, **quiet(),
                                 timeout=CHECK_SECONDS, cwd=str(self.home_dir), check=False, env=probe_env())
            got = json.loads(out.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
        except subprocess.TimeoutExpired:
            return None, "Hermes's search did not answer in a minute"
        except (OSError, IndexError, json.JSONDecodeError):
            return None, "could not run Hermes's search with Hermes's Python"
        if isinstance(got, dict) and isinstance(got.get("found"), list):
            return got["found"], ""
        reason = got.get("reason") if isinstance(got, dict) else None
        return None, str(reason or "Hermes's search did not answer")[:200]

    def react(self, session_id: str, message_id: int, emoji: str | None) -> tuple[str, str]:
        """(outcome, reason): set Patrick's reaction on one message to exactly `emoji` (None takes it off),
        with Hermes's own store, through the same helper and Python as the readiness check."""
        req = json.dumps({"op": "react", "profile": "", "session_id": session_id, "message_id": message_id,
                          "emoji": emoji}).encode("utf-8")
        try:
            out = subprocess.run(self.ready_cmd, input=req, capture_output=True, **quiet(),
                                 timeout=CHECK_SECONDS, cwd=str(self.home_dir), check=False, env=probe_env())
            got = json.loads(out.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
        except subprocess.TimeoutExpired:
            return "failed", "Hermes's store did not answer in a minute"
        except (OSError, IndexError, json.JSONDecodeError):
            return "failed", "could not run the helper with Hermes's Python"
        if isinstance(got, dict) and got.get("set") is True:
            return "set", ""
        reason = got.get("reason") if isinstance(got, dict) else None
        return "failed", str(reason or "not set")[:200]

    def session(self, action: str, session_id: str, title: str | None) -> tuple[str, str]:
        """(outcome, reason): rename, hide, bring back or delete one chat with Hermes's own store, through
        the same helper and Python as the readiness check. The title goes on stdin, never a command line."""
        req = json.dumps({"op": "session", "profile": "", "action": action, "session_id": session_id,
                          "title": title}).encode("utf-8")
        try:
            out = subprocess.run(self.ready_cmd, input=req, capture_output=True, **quiet(),
                                 timeout=CHECK_SECONDS, cwd=str(self.home_dir), check=False, env=probe_env())
            got = json.loads(out.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
        except subprocess.TimeoutExpired:
            return "failed", "Hermes's store did not answer in a minute"
        except (OSError, IndexError, json.JSONDecodeError):
            return "failed", "could not run the helper with Hermes's Python"
        if isinstance(got, dict) and got.get("done") is True:
            return "done", ""
        reason = got.get("reason") if isinstance(got, dict) else None
        return "failed", str(reason or "not done")[:200]

    def rewind(self, action: str, session_id: str, message_id: int) -> tuple[str, str, str | None]:
        """(outcome, reason, new chat) for an undo or a branch (room_send.py op `rewind`), with Hermes's own
        session.mutate on this Hermes's running gateway, through the same helper and Python as the readiness
        check. The outcome is done, failed, uncertain (Hermes did not answer; it may be done) or not_ready
        (the gateway is not running; nothing was done)."""
        req = json.dumps({"op": "rewind", "profile": "", "action": action, "session_id": session_id,
                          "message_id": message_id}).encode("utf-8")
        try:
            out = subprocess.run(self.ready_cmd, input=req, capture_output=True, **quiet(),
                                 timeout=CHECK_SECONDS + 30, cwd=str(self.home_dir), check=False, env=probe_env())
            got = json.loads(out.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
        except subprocess.TimeoutExpired:
            return "uncertain", "Hermes did not answer in 90 seconds; it may be done", None
        except (OSError, IndexError, json.JSONDecodeError):
            return "not_ready", "could not run the helper with Hermes's Python", None
        if not isinstance(got, dict):
            return "not_ready", "the helper did not answer in JSON", None
        reason = str(got.get("reason") or "")[:200]
        if got.get("done") is True:
            child = got.get("session_id")
            return "done", "", child if isinstance(child, str) and SESSION_ID.match(child) else None
        if got.get("done") is None and "done" in got:
            return "uncertain", reason, None
        return ("not_ready" if got.get("ready") is False else "failed"), reason or "not done", None

    def tasks(self) -> dict:
        """This Hermes's subagents, background commands and scheduled jobs (room_send.py op `tasks`), as the
        helper read them; {"why": ...} when the helper itself could not say."""
        req = json.dumps({"op": "tasks", "profiles": [""]}).encode("utf-8")
        try:
            out = subprocess.run(self.ready_cmd, input=req, capture_output=True, **quiet(),
                                 timeout=CHECK_SECONDS, cwd=str(self.home_dir), check=False, env=probe_env())
        except subprocess.TimeoutExpired as exc:
            return {"why": f"the tasks helper did not answer in a minute; it printed: {printed(exc.stderr)}"[:200]}
        except OSError:
            return {"why": "could not run the tasks helper with Hermes's Python"}
        try:
            got = json.loads(out.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
        except (IndexError, json.JSONDecodeError):
            got = None
        mine = got.get("tasks", {}).get("") if isinstance(got, dict) and isinstance(got.get("tasks"), dict) else None
        if not isinstance(mine, dict):
            return {"why": f"the tasks helper failed (exit {out.returncode}): {printed(out.stderr, 160)}"[:200]}
        return mine

    def control(self, session_id: str, want: dict | None) -> tuple[dict | None, bool, str]:
        """(what Hermes holds for the chat, whether a change was made, why not): one chat's model, thinking
        level, approvals and busy setting, and the models one of his sign-ins, a free model or a local one
        covers, through the same helper and Python as the readiness check (room_send.py "control"). With
        `want`, the helper changes that chat's model or thinking level first, with Hermes's own calls."""
        req = json.dumps({"op": "control", "profile": "", "name": self.name, "session_id": session_id,
                          **({"set": want} if want else {})}).encode("utf-8")
        try:
            out = subprocess.run(self.ready_cmd, input=req, capture_output=True, **quiet(),
                                 timeout=90, cwd=str(self.home_dir), check=False, env=probe_env())
            got = json.loads(out.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
        except subprocess.TimeoutExpired:
            return None, False, "Hermes did not answer in 90 seconds"
        except (OSError, IndexError, json.JSONDecodeError):
            return None, False, "could not run the helper with Hermes's Python"
        if not isinstance(got, dict):
            return None, False, "the helper said nothing"
        state = got.get("state") if isinstance(got.get("state"), dict) else None
        return state, got.get("applied") is True, str(got.get("reason") or "")[:200]

    def tail(self, session_id: str, subagent_id: str) -> dict:
        """One subagent's transcript so far, with Hermes's own subagent.tail, as Desktop's status stack reads
        it, through the same helper and Python as the readiness check (room_send.py "tail")."""
        req = json.dumps({"op": "tail", "profile": "", "session_id": session_id,
                          "subagent_id": subagent_id}).encode("utf-8")
        try:
            out = subprocess.run(self.ready_cmd, input=req, capture_output=True, **quiet(),
                                 timeout=CHECK_SECONDS, cwd=str(self.home_dir), check=False, env=probe_env())
            got = json.loads(out.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
        except subprocess.TimeoutExpired:
            return {"available": False, "reason": f"Hermes did not answer in {CHECK_SECONDS} seconds"}
        except (OSError, IndexError, json.JSONDecodeError):
            return {"available": False, "reason": "could not run the helper with Hermes's Python"}
        return got if isinstance(got, dict) else {"available": False, "reason": "the helper said nothing"}

    def job(self, job_id: str, do: str, schedule: str | None = None) -> tuple[bool, str]:
        """(done, why not): pause, resume, run now, edit (its new schedule) or remove one of this Hermes's
        scheduled jobs, with Hermes's own cron calls, through the same helper and Python as the readiness check
        (room_send.py "job")."""
        req = json.dumps({"op": "job", "profile": "", "job": job_id, "do": do}
                         | ({"schedule": schedule} if do == "edit" else {})).encode("utf-8")
        try:
            out = subprocess.run(self.ready_cmd, input=req, capture_output=True, **quiet(),
                                 timeout=CHECK_SECONDS, cwd=str(self.home_dir), check=False, env=probe_env())
            got = json.loads(out.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
        except subprocess.TimeoutExpired:
            return False, f"Hermes did not answer in {CHECK_SECONDS} seconds"
        except (OSError, IndexError, json.JSONDecodeError):
            return False, "could not run the helper with Hermes's Python"
        if not isinstance(got, dict):
            return False, "the helper said nothing"
        return got.get("done") is True, str(got.get("reason") or "")[:200]

    def turn(self, session_id: str | None, text: str, doing=None, files: list[str] | None = None,
             started=None, live: LiveTurn | None = None, bot_chat: bool = False,
             rewind: tuple[str, int] | None = None, folder: str | None = None) -> tuple[str, str, str, str | None]:
        """(outcome, ref, reason, session id) for one message. `files` are the arguments that hand the turn
        the photos Patrick attached and say it carries files (hand_over), if any.
        `rewind` ("retry" or "edit", and his turn's id): the turn first takes the chat back to before that
        turn (room_send.py --tw-rewind); when Hermes refuses that, nothing is sent and the outcome is failed.
        `doing(state, tool)` hears what the turn is doing as Hermes's stream says it: thinking, writing, or a
        tool by its name, and the questions and approvals it has open. `started(proc)` hears the turn's process,
        whose stdin takes Patrick's orders for it (room_send.py `attended-chat`: Stop, and his answers).
        `folder`: a new chat starts there (`--in`, #110), when it is still a folder of one of Hermes's projects."""
        if session_id is not None and not SESSION_ID.match(session_id):
            return "failed", "", "that is not a chat id Hermes gives", None
        start_in = self.home_dir
        if folder is not None:
            # The core took only a folder Hermes listed; Hermes's projects are read again here, so one taken off
            # since, or a folder gone from the disk, starts nothing anywhere else.
            if session_id or bot_chat or self.state_db is None:
                return "failed", "", "only a new chat starts in a folder", None
            if not any(p["path"] == folder for p in projects(self.state_db.parent)):
                return "failed", "", "that folder is no longer one of Hermes's projects", None
            if not Path(folder).is_dir():
                return "failed", "", "that project's folder is not on this computer any more", None
            start_in = Path(folder)
        with tempfile.TemporaryDirectory(prefix="tw-own-") as scratch:
            if not WINDOWS:
                os.chmod(scratch, 0o700)
            path = Path(scratch) / "message.txt"
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            argv = [*self.turn_cmd, "attended-chat",
                    *(["--tw-rewind", rewind[0], str(rewind[1])] if rewind else []),
                    "-Q", "--format", "stream-json", "--query-file", str(path), *(files or [])]
            if bot_chat:
                # A Bot's message (Patrick, 9 Nov, q-86): into this Hermes's own Bot Chat, found by its name and
                # made when missing, as Hermes's own message_agent delivers one (tools/bot_mode_dm.py). Never
                # --yolo: an approval Hermes asks for goes to Patrick's phone, as in any of his chats.
                argv += ["--in", str(self.home_dir), "-c", BOT_CHAT, "--create-if-missing"]
            elif session_id:
                argv += ["--resume", session_id]
            else:
                argv += ["--yolo", "--source", "cli", "--in", str(start_in)]
            return self._run(argv, session_id, doing, started, live)

    def _run(self, argv: list[str], session_id: str | None, doing=None,
             started=None, live: LiveTurn | None = None) -> tuple[str, str, str, str | None]:
        seen: dict = {}
        tell = doing or (lambda *said, **more: None)
        began = time.time()
        moved = threading.Event()  # the turn said more than its start: it has the chat's turn

        def heard(state, tool):
            if seen.get("events", 0) > 1:
                moved.set()
            asks, order = list((seen.get("asks") or {}).values()), seen.get("order")
            tell(state, tool, bool(seen.get("admitted")), seen.get("taken"), *((asks, order) if asks or order else ()),
                 **({"session": seen["session"]} if seen.get("session") else {}))

        def read(stream):
            follow_turn(stream, seen, heard, live)

        def held():
            # While the turn has said nothing past its start, it may be waiting for the chat's turn lease,
            # held by another Hermes process running a turn in the same chat: then it is in a queue too.
            waiting = False
            while not moved.wait(2) and proc.poll() is None:
                now = turn_held(self.state_db, session_id, began)
                if now != waiting and not moved.is_set():
                    waiting = now
                    tell("queued" if now else "thinking", None, bool(seen.get("admitted")), seen.get("taken"))

        try:
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, **quiet(),
                                    stderr=subprocess.DEVNULL, cwd=str(self.home_dir), text=True,
                                    encoding="utf-8", errors="replace")
        except OSError:
            return "failed", "", "could not start the hermes command", None
        if started is not None:
            started(proc)
        reader = threading.Thread(target=read, args=(proc.stdout,), daemon=True)
        reader.start()
        if session_id and self.state_db is not None:
            threading.Thread(target=held, daemon=True).start()
        try:
            code = proc.wait(timeout=TURN_SECONDS)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            reader.join(5)
            proc.stdout.close()
            _close(proc.stdin)
            return "uncertain", "", "no end to the turn in 15 minutes; Hermes may have the message", \
                self._sid(seen, session_id)
        reader.join(30)
        proc.stdout.close()
        _close(proc.stdin)
        result = seen.get("result")
        sid = self._sid(seen, session_id)
        if (seen.get("rewind") or {}).get("status") == "refused":
            # Hermes kept the chat as it was, and the message never went in.
            return "failed", "", seen["rewind"]["reason"] or "Hermes did not take the chat back", sid
        if code == 0 and result and result.get("exit_code") == 0:
            return "confirmed", "turn finished", "", sid
        why = (result or {}).get("error") or f"hermes stopped with exit code {code}"
        return "uncertain", "", f"{str(why)[:150]}; Hermes may have the message", sid

    @staticmethod
    def _sid(seen: dict, session_id: str | None) -> str | None:
        for kind in ("result", "system"):
            sid = (seen.get(kind) or {}).get("session_id")
            if isinstance(sid, str) and sid:
                return sid
        return session_id


# ── keeping One's copy current ────────────────────────────────────────────

# The release the VM runs: a commit of main that passed the whole suite there before it was installed
# (src/thornswood_brokers/follow_main.py). The core names it in every claim answer.
RELEASE = re.compile(r"^[0-9a-f]{40}$")
UPDATE_FILES = ("own_connector.py", "room_send.py")
UPDATE_EXIT = 75         # "updated, start me again at once", for --supervise
RESTART_SECONDS = 60     # how long --supervise waits after any other stop


def own_commit(here: Path | None = None) -> str | None:
    """The commit this copy came from: COMMIT beside it (One: written by its installer and by each update
    since), or the release folder it runs from (the VM: /opt/thornswood-hermes/releases/<commit>/src/thornswood_decisions)."""
    here = here or Path(__file__).resolve().parent
    try:
        commit = (here / "COMMIT").read_text(encoding="ascii").strip()
    except OSError:
        commit = here.parents[1].name  # <release>/src/thornswood_decisions
    return commit if RELEASE.match(commit) else None


class Updater:
    """Moves One's copy to the release the VM runs, the way the VM follows main by itself (#2862).

    The VM names the commit; the code comes from GitHub, never from the VM: Patrick's own clone of
    TWHermesAgents on One fetches main, the commit has to be on main, and its two files are taken
    from that commit with `git show`, each checked to compile before either is put in place, then
    COMMIT. The connector then finishes the turns it is running, takes no new one, and stops with
    UPDATE_EXIT, which --supervise answers by starting the new copy at once. A failed update changes
    nothing, is told to the core in words, and is tried again only for a newer release (or at the next
    sign-in): never in a loop."""

    def __init__(self, clone: Path, git: str, folder: Path, run=subprocess.run):
        self.clone, self.git_bin, self.folder, self.run = clone, git, folder, run

    def _git(self, *args: str) -> subprocess.CompletedProcess:
        # Never a prompt: nobody is there under Task Scheduler. The clone signs in with gh, set by
        # Install-OwnConnector.ps1 in its own config; credential.interactive=never stops Git
        # Credential Manager's own windows too. A fetch that cannot sign in fails, and says so.
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
        return self.run([self.git_bin, "-c", "credential.interactive=never", "-C", str(self.clone), *args],
                        capture_output=True, timeout=120, check=False, stdin=subprocess.DEVNULL, env=env, **quiet())

    def _folder(self, release: str) -> str | None:
        """The folder of the release that holds this package, from that release's own
        deploy/layout.json (a release made before the file existed keeps it at its root);
        None when git cannot read it, or it does not name a folder inside the release."""
        listed = self._git("ls-tree", "--name-only", release, "deploy/layout.json")
        if listed.returncode != 0:
            return None
        if not listed.stdout.strip():
            return "thornswood_decisions"
        got = self._git("show", f"{release}:deploy/layout.json")
        if got.returncode != 0:
            return None
        try:
            packages = json.loads(got.stdout)["packages"]
        except (ValueError, KeyError, TypeError):
            return None
        rel = PurePosixPath(packages) if isinstance(packages, str) else None
        if rel is None or rel.is_absolute() or ".." in rel.parts:
            return None
        return str(rel / "thornswood_decisions")

    def to(self, release: str) -> tuple[bool, str]:
        """(done, why not)."""
        if not RELEASE.match(release):
            return False, "that is not a commit"
        try:
            got = self._git("fetch", "--quiet", "origin", "main")
            if got.returncode != 0:
                return False, f"git fetch in {self.clone.name} failed (exit {got.returncode})"
            if self._git("merge-base", "--is-ancestor", release, "origin/main").returncode != 0:
                return False, f"{release[:12]} is not on main"
            folder = self._folder(release)
            if folder is None:
                return False, f"could not read where {release[:12]} keeps its packages (deploy/layout.json)"
            files = {}
            for name in UPDATE_FILES:
                got = self._git("show", f"{release}:{folder}/{name}")
                if got.returncode != 0:
                    return False, f"{name} is not in {release[:12]}"
                compile(got.stdout, name, "exec")
                files[name] = got.stdout
        except subprocess.TimeoutExpired:
            return False, "git did not answer in two minutes"
        except (OSError, SyntaxError, ValueError) as exc:
            return False, f"the update stopped ({type(exc).__name__})"
        for name, data in files.items():
            part = self.folder / f"{name}.part"
            part.write_bytes(data)
            os.replace(part, self.folder / name)
        part = self.folder / "COMMIT.part"
        part.write_text(release, encoding="ascii")
        os.replace(part, self.folder / "COMMIT")
        return True, ""


def supervise(argv: list[str], run=subprocess.Popen, sleep=time.sleep, rounds: int | None = None,
              contain: bool = True) -> int:
    """--supervise, as One's task runs it: the connector in a process of its own, started again at once
    when it stops to load an update, and a minute after any other stop. On Windows the connector is in
    a job object that ends with this process, so stopping the task never leaves a connector behind."""
    child = [sys.executable, "-I", str(Path(__file__).resolve()), *[a for a in argv if a != "--supervise"]]
    try:
        job = _job() if WINDOWS and contain else None
        n = 0
        while rounds is None or n < rounds:
            n += 1
            # Every stream given, so none is a dead pipe (NO_CONSOLE): the connector says its lines in its log.
            proc = run(child, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       **quiet())
            if job is not None:
                _in_job(job, proc)
            code = proc.wait()
            if code == UPDATE_EXIT:
                say("NOTE the connector stopped to load an update; starting the new copy")
            else:
                say(f"NOTE the connector stopped with exit code {code}; starting it again in {RESTART_SECONDS}s")
                sleep(RESTART_SECONDS)
    except BaseException as exc:
        say(f"STOP the supervisor: {_why(exc)}")
        raise
    return 0


def _why(exc: BaseException) -> str:
    """What stopped it, on one line: a SystemExit's own words, else the exception and where it was raised."""
    if isinstance(exc, SystemExit):
        return str(exc.code)
    return " | ".join(" ".join(part.split()) for part in traceback.format_exception(exc)[-3:])


def _job():
    """A job object whose processes end when its last handle closes (this process ending)."""
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", ctypes.c_uint64 * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    job = k32.CreateJobObjectW(None, None)
    info = Extended()
    # KILL_ON_JOB_CLOSE, and BREAKAWAY_OK so a process Hermes starts to outlive its caller still can.
    info.BasicLimitInformation.LimitFlags = 0x2000 | 0x800
    if not job or not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
        raise SystemExit(f"STOP: could not make the connector's job object ({ctypes.get_last_error()})")
    return (k32, job)


def _in_job(job, proc) -> None:
    k32, handle = job
    if not k32.AssignProcessToJobObject(handle, int(proc._handle)):
        proc.kill()
        raise SystemExit("STOP: could not put the connector in its job object")


# ── the core ──────────────────────────────────────────────────────────────

class Core:
    def __init__(self, base: str, gateway: str, token: str):
        self.base, self.gateway, self.token = base.rstrip("/"), gateway, token
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def post(self, op: str, body: dict | bytes) -> tuple[int, dict]:
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(f"{self.base}/own/{self.gateway}/{op}", data=data, method="POST",
                                     headers={"Content-Type": "application/json",
                                              "Authorization": f"Bearer {self.token}"})
        try:
            with self.opener.open(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            try:
                out = json.loads(exc.read() or b"{}")
            except json.JSONDecodeError:
                out = {}
            exc.close()
            return exc.code, out
        except (urllib.error.URLError, OSError, ValueError):
            return 0, {}

    def fetch(self, op: str, body: dict) -> tuple[int, bytes]:
        """An answer that is bytes (a file Patrick attached), not JSON."""
        req = urllib.request.Request(f"{self.base}/own/{self.gateway}/{op}", data=json.dumps(body).encode("utf-8"),
                                     method="POST", headers={"Content-Type": "application/json",
                                                             "Authorization": f"Bearer {self.token}"})
        try:
            with self.opener.open(req, timeout=120) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            exc.close()
            return exc.code, b""
        except (urllib.error.URLError, OSError, ValueError):
            return 0, b""


# Files and photos Patrick attached on the phone go where Hermes Desktop puts what is dropped or pasted into
# its box: images in Hermes's own images folder, every other file in its attachments folder (the staging
# folders Hermes's file and vision tools are given, tools/credential_files.py _CACHE_DIRS), each message's
# in a folder of its own. Each photo Hermes takes as a turn's image (PNG, JPEG, GIF or WebP by its bytes,
# gateway/session_ingress_media.py _ATTACHMENT_MIMES and sniff_image_mime) goes as one, the way Desktop sends
# a photo: room_send.py `--tw-image`, which puts it in Hermes's image staging folder and names it on the turn's
# prompt.submit (`attachments`). Every other file goes as an @file: reference in the message, as Desktop
# attaches a file. Until 10 Nov the first photo went as `hermes chat --image`, which Hermes's gateway chat
# refuses ("Unsupported gateway CLI options: --image", hermes_cli/gateway_chat.py _UNSUPPORTED, in 0.22.5 and
# 0.23.0), so a message with a photo came back unclear and Hermes never saw it (#81).
IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp"}
REF_NEEDS_QUOTES = re.compile(r"""[\s()\[\]{}<>"'`]""")
MESSAGE_ID = re.compile(r"^(own|msg)_[A-Za-z0-9_-]{4,64}$")
BAD_NAME = re.compile(r'[\\/\x00-\x1f\x7f<>:"|?*]')


def photo_type(body: bytes) -> str | None:
    """The type of a photo Hermes takes as a turn's image, by its bytes, else None (Hermes 0.23.0
    gateway/session_ingress_media.py sniff_image_mime, the same four)."""
    if body.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if body.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if body[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return "image/webp"
    return None


def hand_over(text: str, saved: list) -> tuple[str, list[str]]:
    """What a message with files becomes for a turn: (the words Hermes gets, the extra arguments for
    room_send.py's turn that hand it each photo). `saved` is (file, path, photo type or None) for each
    file, in order. A message of photos alone says so in words, as Hermes Desktop says one."""
    photos = [pth for _, pth, kind in saved if kind]
    refs = [file_ref(pth) for _, pth, kind in saved if not kind]
    words = "\n\n".join(x for x in (text, " ".join(refs)) if x)
    if not words and photos:
        words = "[Patrick attached " + ", ".join(pth.name for pth in photos) + "]"
    extra = (["--tw-files"] if saved else []) + [a for pth in photos for a in ("--tw-image", str(pth))]
    return words, extra


def file_ref(path: Path) -> str:
    """A path as Hermes reads an @file: reference back whole (agent/context_references.py quote_value)."""
    value = str(path)
    return "@file:" + (f'"{value}"' if REF_NEEDS_QUOTES.search(value) else value)


def save_attachment(root: Path, message_id: str, f: dict, body: bytes) -> Path:
    """Writes one attached file under root/<images or attachments>/phone/<message id>/<its name>, readable
    by this user only. The name is the core's (own.file_name): one part, no path, nothing Windows refuses."""
    kind = "images" if f.get("mime") in IMAGE_TYPES else "attachments"
    name = str(f.get("name") or "")
    if not MESSAGE_ID.match(message_id) or not name or name in (".", "..") or BAD_NAME.search(name):
        raise ValueError("an attachment's name or message is not one the core gives")
    folder = root / kind / "phone" / message_id
    folder.mkdir(parents=True, exist_ok=True)
    if not WINDOWS:
        os.chmod(folder, 0o700)
    path = folder / name
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(body)
    return path


def fetch_files(core, root: Path, message_id: str, files: list) -> list[tuple[dict, Path, str | None]]:
    """Each file attached to one message, fetched from the core (`core.fetch("attachment", {"id"})`), checked
    against its size and SHA-256, and saved under `root`, that Hermes's own home (save_attachment): (the file,
    where it is, its photo type or None). The same for his own Hermes and for a Bot (connector.py). A file that
    does not come whole, or cannot be saved, raises ValueError before anything reaches Hermes."""
    out = []
    for f in files[:10]:
        if not isinstance(f, dict) or not isinstance(f.get("id"), str):
            raise ValueError("an attachment the core named is not well formed")
        status, body = core.fetch("attachment", {"id": f["id"]})
        if status != 200:
            raise ValueError(f"could not fetch {f.get('name')} from the core (it answered {status or 'nothing'})")
        if len(body) != f.get("size") or hashlib.sha256(body).hexdigest() != f.get("sha256"):
            raise ValueError(f"{f.get('name')} came from the core changed or cut short")
        try:
            out.append((f, save_attachment(root, message_id, f, body), photo_type(body)))
        except OSError as exc:
            raise ValueError(f"could not save {f.get('name')} into Hermes's folder ({type(exc).__name__})") from None
    return out


class OwnConnector:
    def __init__(self, core: Core, hermes: Hermes, state_db: Path, say=say, clock=time.monotonic,
                 commit: str | None = None, updater: Updater | None = None):
        self.core, self.hermes, self.state_db, self.say, self.clock = core, hermes, state_db, say, clock
        self.commit, self.updater = commit, updater
        self.tried: str | None = None       # the release an update was last tried for
        self.update_why = ""                # why that update did not happen
        self.leaving: str | None = None     # the release this copy was replaced with: finish, then stop
        self.unsaid: list[dict] = []
        self.running: list[threading.Thread] = []
        self.doing: dict[str, dict] = {}    # message id -> what its turn is doing now (state, tool)
        self.procs: dict[str, subprocess.Popen] = {}  # message id -> its turn's process, which takes his orders
        self.lives: dict[str, LiveTurn] = {}  # message id -> what its turn shows, as Desktop draws it
        self.lives_said: dict[str, int] = {}  # and the change of it the core has
        self.ended: set[str] = set()          # turns over, dropped once their last change is said
        self._live_on = False                 # a thread is saying what the turns show
        self.wakeup = threading.Event()       # the core has new work (wakes.py), a turn ended, or Hermes took one
        self.wanted: list[str] = []
        self._lock = threading.Lock()
        self._ready = ("check_failed", "not checked yet")
        self._ready_at = None
        self._fed_at = None
        self.feed_now = True
        self._tasks_at = None
        self._tasks_run: threading.Thread | None = None
        self._tasks_due = False
        self.last_claim = None
        self.settle_at: dict[str, float] = {}  # message id left uncertain -> when Hermes's record was last read
        self.settled: set[str] = set()         # and those Hermes's record has said all it will about

    def ready(self) -> tuple[str, str]:
        now = self.clock()
        every = READY_SECONDS if self._ready[0] == "ready" else NOT_READY_SECONDS
        if self._ready_at is None or now - self._ready_at >= every:
            self._ready, self._ready_at = self.hermes.ready(), now
        return self._ready

    def _deliver_live(self, item: dict) -> None:
        try:
            self._deliver(item)
        finally:
            with self._lock:
                self.ended.add(item["id"])
            self.wakeup.set()  # its result goes now, not on the next round

    def say_live(self) -> None:
        """Each turn that changed since the core last had it, as Desktop draws it (LiveTurn), said once per
        change whatever the answer; a turn that is over goes once its last change is said."""
        with self._lock:
            lives = list(self.lives.items())
            over = set(self.ended)
        changed = []
        for mid, live in lives:
            v, parts = live.seen()
            if v and self.lives_said.get(mid) != v:
                changed.append((mid, v, parts))
        for i in range(0, len(changed), 10):
            self.core.post("turns", {"turns": [{"id": mid, "parts": parts} for mid, _, parts in changed[i:i + 10]]})
        with self._lock:
            self.lives_said.update({mid: v for mid, v, _ in changed})
            for mid in over:
                self.lives.pop(mid, None)
                self.lives_said.pop(mid, None)
            self.ended -= over

    def _say_live_while_running(self) -> None:
        """While any turn runs: what each shows, to the core every LIVE_SECONDS when it changed. One such
        thread at a time, ending when no turn is held (decided under the lock a round adds its turns under, so
        a turn never starts without one)."""
        with self._lock:
            if self._live_on:
                return
            self._live_on = True

        def loop():
            while True:
                with self._lock:
                    if not self.lives:
                        self._live_on = False
                        return
                self.say_live()
                time.sleep(LIVE_SECONDS)
        threading.Thread(target=loop, name="live", daemon=True).start()

    def _report(self) -> None:
        self.say_live()  # a turn's last change before its result, so the phone has the whole reply
        with self._lock:
            pending, self.unsaid = self.unsaid, []
        keep = []
        for r in pending:
            if "op_id" in r:
                # A rename, hide or delete: the core changes nothing for one it already has an answer to.
                status, _ = self.core.post("session_done", {"id": r["op_id"], "outcome": r["outcome"],
                                                            "reason": r["reason"]})
                if status in (200, 404):
                    self.say(f"{'PASS' if r['outcome'] == 'done' else 'NOTE'} chat {r['action']}: {r['outcome']}")
                else:
                    keep.append(r)
                continue
            if "rewind_id" in r:
                # An undo or a branch: the core changes nothing for one it already has an answer to.
                status, _ = self.core.post("rewound", {"id": r["rewind_id"], "outcome": r["outcome"],
                                                       "reason": r["reason"],
                                                       **({"session_id": r["session_id"]} if "session_id" in r else {})})
                if status in (200, 404):
                    self.say(f"{'PASS' if r['outcome'] == 'done' else 'NOTE'} chat {r['op']}: {r['outcome']}")
                else:
                    keep.append(r)
                continue
            if "version" in r:
                # A reaction: the core drops an answer about an older wish by itself.
                status, _ = self.core.post("reacted", r)
                if status in (200, 404):
                    self.say(f"{'PASS' if r['outcome'] == 'set' else 'NOTE'} reaction: {r['outcome']}")
                else:
                    keep.append(r)
                continue
            status, body = self.core.post("result", r)
            if status == 200 or (status == 409 and body.get("error") == "not_leased"):
                self.say(f"{'PASS' if r['outcome'] == 'confirmed' else 'NOTE'} {r['id']}: {r['outcome']}")
            else:
                keep.append(r)
        with self._lock:
            self.unsaid = keep + self.unsaid

    def _deliver(self, item: dict) -> None:
        sid = item.get("session_id")
        try:
            # No silent new chats: a chat Hermes no longer has is refused here, and nothing starts in its place.
            gone = bool(sid) and SESSION_ID.match(sid) is not None and not chat_exists(self.state_db, sid)
        except (sqlite3.Error, OSError):
            gone = False  # Hermes's own resume refuses a missing chat too
        if gone:
            with self._lock:
                self.unsaid.append({"id": item["id"], "outcome": "failed", "ref": "", "reason": "that chat is gone"})
                self.feed_now = True
            return
        def doing(state, tool, admitted=False, taken=None, asks=None, order=None, session=None):
            # `admitted`: Hermes has the message (room_send.py's turn said how it took it). The core hands this
            # connector the chat's next message only once each before it is in Hermes, so they keep order.
            # `taken`: steered or redirected into the turn already running, kept while that turn goes on.
            # `asks`: the questions and approvals the turn has open; `order`: how his last order for it went.
            with self._lock:
                was = self.doing.get(item["id"], {})
                self.doing[item["id"]] = now = {
                    "id": item["id"], "state": state, "tool": tool, "admitted": admitted,
                    **({"taken": taken} if taken else {}), **({"asks": asks} if asks else {}),
                    **({"order": order} if order else {}),
                    # A new chat's id, said as soon as Hermes made it: the app goes into the chat while its first
                    # turn runs (10 Nov: a long first turn sat on "Sending" with no chat to open).
                    **({"session": session} if session and not item.get("session_id") else {})}
            if any(was.get(k) != now.get(k) for k in ("admitted", "taken", "asks", "order", "session")):
                # Hermes took the message (the chat's next one can go), or a question, an approval or how
                # an order went: the core has it now, by the claim this wakes, not on the next round.
                self.wakeup.set()

        def started(proc):
            with self._lock:
                self.procs[item["id"]] = proc
        with self._lock:
            live = self.lives.get(item["id"])
        text, extra = item["text"], []
        files = item.get("attachments") or []
        if files:
            try:
                text, extra = hand_over(text, fetch_files(self.core, self.state_db.parent, item["id"], files))
            except ValueError as exc:
                # Nothing was handed to Hermes, so the message did not go: Patrick sees why and can send again.
                with self._lock:
                    self.unsaid.append({"id": item["id"], "outcome": "failed", "ref": "", "reason": str(exc)[:200]})
                    self.feed_now = True
                return
        try:
            rewind = ((item["rewind"], item["rewind_to"]) if item.get("rewind") in ("retry", "edit")
                      and type(item.get("rewind_to")) is int else None)
            outcome, ref, reason, sid = self.hermes.turn(item.get("session_id"), text, doing, extra, started, live,
                                                         **({"bot_chat": True} if item.get("bot_chat") else {}),
                                                         **({"rewind": rewind} if rewind else {}),
                                                         **({"folder": item["folder"]} if isinstance(item.get("folder"), str)
                                                            and not item.get("session_id") else {}))
        except Exception as exc:  # whatever it was, the message may have gone: say so, never resend
            outcome, ref, reason, sid = ("uncertain", "", f"the connector hit {type(exc).__name__} during the turn",
                                         item.get("session_id"))
        finally:
            with self._lock:
                self.doing.pop(item["id"], None)
                self.procs.pop(item["id"], None)
        r = {"id": item["id"], "outcome": outcome, "ref": ref, "reason": reason}
        if not item.get("session_id") and sid:
            r["session_id"] = sid
        if item.get("bot_chat") and live is not None and live.reply:
            r["reply"] = live.reply[-BOT_REPLY:]  # a Bot asked: its answer goes back to it (own.py ask_one)
        with self._lock:
            self.unsaid.append(r)
            self.feed_now = True

    def settle(self, handed: list) -> int:
        """The messages the core holds as uncertain (own.py _uncertain), each settled from how Hermes itself
        ended its turn (hermes_verdict) once it has: confirmed or failed goes to the core as a settled result;
        a turn where a tool ran stays uncertain. Each is read at most once a SETTLE_SECONDS while its turn has
        not ended. Returns how many the core took."""
        now, took = self.clock(), 0
        ids = set()
        for u in handed[:10]:
            if not (isinstance(u, dict) and isinstance(u.get("id"), str) and isinstance(u.get("session_id"), str)
                    and isinstance(u.get("text"), str)):
                continue
            ids.add(u["id"])
            if u["id"] in self.settled or now - self.settle_at.get(u["id"], now - SETTLE_SECONDS) < SETTLE_SECONDS:
                continue
            self.settle_at[u["id"]] = now
            verdict = hermes_verdict(self.state_db, u["session_id"], u["text"])
            if verdict is None:
                continue
            outcome, reason, reply = verdict
            if outcome == "uncertain":
                self.settled.add(u["id"])
                self.say(f"NOTE {u['id']}: stays uncertain; {reason}")
                continue
            status, body = self.core.post("result", {"id": u["id"], "outcome": outcome, "ref": "hermes",
                                                     "reason": reason, "settled": True,
                                                     **({"reply": reply[-BOT_REPLY:]} if reply else {})})
            if status == 200 or (status == 409 and body.get("error") == "not_uncertain"):
                self.settled.add(u["id"])
                took += status == 200
                self.say(f"{'PASS' if outcome == 'confirmed' else 'NOTE'} {u['id']}: settled {outcome} from Hermes's record")
        for gone in set(self.settle_at) - ids:
            self.settle_at.pop(gone, None)
        self.settled &= ids
        return took

    def react(self, wanted: list) -> int:
        """The reactions the core handed over, each set in Hermes one after another (each is one quick
        write), and what came of each told to the core with the next round. Returns how many were set."""
        done = tried = 0
        for r in wanted[:10]:
            if not (isinstance(r, dict) and isinstance(r.get("session_id"), str) and SESSION_ID.match(r["session_id"])
                    and type(r.get("message_id")) is int and type(r.get("version")) is int
                    and (r.get("emoji") is None or isinstance(r.get("emoji"), str))):
                continue
            outcome, reason = self.hermes.react(r["session_id"], r["message_id"], r.get("emoji"))
            done += outcome == "set"
            tried += 1
            with self._lock:
                self.unsaid.append({"session_id": r["session_id"], "message_id": r["message_id"],
                                    "version": r["version"], "outcome": outcome, "reason": reason})
        if tried:
            self._report()
        return done

    def sessions(self, wanted: list) -> int:
        """The renames, hides and deletes the core handed over, done one after another, and what came of
        each told to the core. A delete that cannot be done says Hermes's reason. Returns how many were done."""
        done = tried = 0
        for r in wanted[:5]:
            if not (isinstance(r, dict) and isinstance(r.get("id"), str)
                    and r.get("op") in ("rename", "archive", "unarchive", "delete")
                    and isinstance(r.get("session_id"), str) and SESSION_ID.match(r["session_id"])
                    and (r.get("title") is None or isinstance(r.get("title"), str))):
                continue
            outcome, reason = self.hermes.session(r["op"], r["session_id"], r.get("title"))
            done += outcome == "done"
            tried += 1
            if outcome == "done":
                self.feed_now = True  # the chat list shows the new title, or loses the chat, at once
            with self._lock:
                self.unsaid.append({"op_id": r["id"], "action": r["op"], "outcome": outcome, "reason": reason})
        if tried:
            self._report()
        return done

    def rewinds(self, wanted: list) -> int:
        """The undos and branches the core handed over (rewinds.py), done one after another with Hermes's own
        session.mutate, and what came of each told to the core. Returns how many were done."""
        done = tried = 0
        for r in wanted[:5]:
            if not (isinstance(r, dict) and isinstance(r.get("id"), str) and r.get("op") in ("undo", "branch")
                    and isinstance(r.get("session_id"), str) and SESSION_ID.match(r["session_id"])
                    and type(r.get("message_id")) is int):
                continue
            outcome, reason, child = self.hermes.rewind(r["op"], r["session_id"], r["message_id"])
            done += outcome == "done"
            tried += 1
            if outcome == "done":
                self.feed_now = True  # the chat list shows the chat as it is now, and a branch's new chat
            with self._lock:
                self.unsaid.append({"rewind_id": r["id"], "op": r["op"], "outcome": outcome, "reason": reason,
                                    **({"session_id": child} if child else {})})
        if tried:
            self._report()
        return done

    def controls(self, wanted: list) -> int:
        """The chats whose model and thinking the core asked about, read (and changed, when asked) one after
        another, and posted. Returns how many were posted."""
        sent = 0
        for r in wanted[:3]:
            if not (isinstance(r, dict) and isinstance(r.get("id"), str) and isinstance(r.get("session_id"), str)
                    and SESSION_ID.match(r["session_id"]) and (r.get("set") is None or isinstance(r["set"], dict))):
                continue
            state, applied, reason = self.hermes.control(r["session_id"], r.get("set"))
            if r.get("set"):
                self.say(f"{'PASS' if applied else 'NOTE'} chat settings: {'changed' if applied else reason}")
            status, _ = self.core.post("control", {"id": r["id"], "state": state, "applied": applied,
                                                   "reason": reason})
            if status == 200:
                sent += 1
            elif status not in (409, 423):
                self.say(f"FAIL control: the core answered {status}")
        return sent

    def tails(self, wanted: list) -> int:
        """The subagent transcripts Patrick has open on the Tasks tab (own_tails.py), each read and posted.
        Returns how many were posted."""
        sent = 0
        for r in wanted[:3]:
            if not (isinstance(r, dict) and isinstance(r.get("id"), str) and isinstance(r.get("session_id"), str)
                    and SESSION_ID.match(r["session_id"]) and isinstance(r.get("subagent_id"), str)
                    and SUBAGENT_ID.match(r["subagent_id"])):
                continue
            got = self.hermes.tail(r["session_id"], r["subagent_id"])
            status, _ = self.core.post("tail", {"id": r["id"], "available": got.get("available") is True,
                                                "text": got.get("text") if isinstance(got.get("text"), str) else "",
                                                "truncated": got.get("truncated") is True,
                                                "reason": str(got.get("reason") or "")[:200]})
            if status == 200:
                sent += 1
            elif status not in (409, 423):
                self.say(f"FAIL tail: the core answered {status}")
        return sent

    def jobs(self, wanted: list) -> int:
        """Patrick's changes to this Hermes's scheduled jobs (own_jobs.py), made one after another and
        answered, then the jobs read again at once so the Tasks tab shows what Hermes now holds. Returns how
        many were answered."""
        sent = 0
        for r in wanted[:10]:
            if not (isinstance(r, dict) and isinstance(r.get("id"), str) and isinstance(r.get("job"), str)
                    and r.get("do") in JOB_DO and (r["do"] != "edit" or isinstance(r.get("schedule"), str))):
                continue
            done, reason = (self.hermes.job(r["job"], r["do"], r["schedule"]) if r["do"] == "edit"
                            else self.hermes.job(r["job"], r["do"]))
            self.say(f"{'PASS' if done else 'NOTE'} job {r['do']}: {'done' if done else reason}")
            status, _ = self.core.post("job_done", {"id": r["id"], "done": done, "reason": reason})
            if status == 200:
                sent += 1
            elif status not in (409, 423):
                self.say(f"FAIL job: the core answered {status}")
            self._tasks_due = True
        return sent

    def orders(self, wanted: list) -> int:
        """Patrick's orders for running turns (Stop, and his answers to Hermes's questions and approvals),
        each written to its turn's stdin as one line; room_send.py's attended turn carries it out and says
        how it went. An order for a turn that has ended goes nowhere: nothing is left to stop or answer."""
        n = 0
        for o in wanted[:10]:
            if not isinstance(o, dict) or o.get("op") not in ("stop", "answer"):
                continue
            with self._lock:
                proc = self.procs.get(o.get("message_id"))
            if proc is None or proc.poll() is not None:
                self.say(f"NOTE order {o.get('op')}: that turn has ended")
                continue
            line = {"op": o["op"], **({"prompt_id": o.get("prompt_id"), "value": o.get("value")}
                                      if o["op"] == "answer" else {})}
            try:
                proc.stdin.write(json.dumps(line) + "\n")
                proc.stdin.flush()
                n += 1
                self.say(f"PASS order {o['op']}: handed to its turn")
            except (OSError, ValueError):  # the turn ended as this was written
                self.say(f"NOTE order {o['op']}: that turn has ended")
        return n

    def pages(self, wanted: list) -> int:
        """The pages the core handed over: each read from state.db, read only, and posted. Returns how many."""
        sent = 0
        for req in wanted[:3]:
            if not (isinstance(req, dict) and req.get("kind") in PAGE_KINDS and isinstance(req.get("id"), str)):
                continue
            if req["kind"] == "messages" and not (isinstance(req.get("chat"), str) and SESSION_ID.match(req["chat"])):
                continue
            found = None
            if req["kind"] == "chats" and str(req.get("q") or "").strip():
                # A search finds chats by the words of their messages, with Hermes's own search, as Desktop's does.
                found, why = self.hermes.search(str(req["q"]).strip())
                if found is None:
                    self.say(f"FAIL page: {why}")
                    status, _ = self.core.post("page", json.dumps(
                        {"id": req["id"], "page": {"chats": [], "more": False, "why": why}}).encode("utf-8"))
                    sent += status == 200
                    continue
            try:
                body = fitted_page(self.state_db, req, found)
            except (sqlite3.Error, OSError, ValueError) as exc:
                self.say(f"FAIL page: could not read Hermes's chats ({type(exc).__name__})")
                continue
            status, _ = self.core.post("page", body)
            if status == 200:
                sent += 1
            elif status not in (409, 423):
                self.say(f"FAIL page: the core answered {status}")
        return sent

    def feed(self) -> int:
        try:
            body = fitted(self.state_db, self.wanted, datetime.now(timezone.utc))
        except (sqlite3.Error, OSError) as exc:
            self.say(f"FAIL feed: could not read Hermes's chats ({type(exc).__name__})")
            return 0
        status, out = self.core.post("feed", body)
        if status == 200:
            self.wanted = [w for w in out.get("wanted", []) if isinstance(w, str)]
        elif status not in (423,):
            self.say(f"FAIL feed: the core answered {status}")
        return status

    def tasks(self) -> bool:
        """Every TASKS_SECONDS, in a thread of its own so a slow read holds up no message: what this Hermes
        has going besides its chats, read by the helper and posted (`POST /own/<gateway>/tasks`). Returns
        whether a round started."""
        now = self.clock()
        if (self._tasks_run is not None and self._tasks_run.is_alive()) or (
                not self._tasks_due and self._tasks_at is not None and now - self._tasks_at < TASKS_SECONDS):
            return False
        # A job just changed: read at once, not at the next TASKS_SECONDS (a read already running may have
        # started before the change, so this one waits for it and goes next).
        self._tasks_at, self._tasks_due = now, False

        def report():
            got = self.hermes.tasks()
            status, _ = self.core.post("tasks", {"why": got["why"]} if set(got) == {"why"} else {"tasks": got})
            if set(got) == {"why"}:
                self.say(f"FAIL tasks: {got['why']}")
            elif status not in (200, 423):
                self.say(f"FAIL tasks: the core answered {status}")

        self._tasks_run = threading.Thread(target=report, daemon=True)
        self._tasks_run.start()
        return True

    def busy(self) -> dict:
        """What it is doing, for the phone's words about a message that waits: how many turns are running,
        of how many at once, since when the oldest runs, its commit, and an update it is on or could not do."""
        now = self.clock()
        started = [getattr(t, "started_at", now) for t in self.running]
        with self._lock:
            turns = list(self.doing.values())[:PARALLEL]
        return {"commit": self.commit, "busy": len(self.running), "parallel": PARALLEL,
                "busy_for": int(now - min(started)) if started else 0,
                "updating": self.leaving, "update_why": self.update_why, "turns": turns}

    def _update(self, release) -> None:
        if (self.updater is None or self.leaving or not isinstance(release, str) or not RELEASE.match(release)
                or release == self.commit or release == self.tried):
            return
        self.tried = release
        done, why = self.updater.to(release)
        if done:
            self.leaving, self.update_why = release, ""
            self.say(f"PASS updated to {release[:12]}; stopping once the running turns end")
        else:
            self.update_why = f"could not update to {release[:12]}: {why}"[:200]
            self.say(f"FAIL {self.update_why}")

    def once(self) -> int:
        """One round. Returns how many turns it started, or -1 when the core said to wait."""
        self._report()
        self.running = [t for t in self.running if t.is_alive()]
        if self.leaving and not self.running:
            raise SystemExit(UPDATE_EXIT)
        state, why = self.ready()
        ready = state == "ready"
        free = 0 if self.leaving else PARALLEL - len(self.running)
        status, body = self.core.post("claim", {"limit": free if ready else 0, "ready": ready, "why": why,
                                                "state": state, **self.busy()})
        self.last_claim = status
        if status == 401:
            raise SystemExit("STOP: the core refused this connector's token")
        if status == 423:
            return -1
        if status != 200:
            return 0
        self._update(body.get("release"))
        wanted = [w for w in body.get("wanted", []) if isinstance(w, str)]
        if wanted != self.wanted:
            self.wanted, self.feed_now = wanted, True
        pages = body.get("pages", [])
        if isinstance(pages, list) and pages:
            self.pages(pages)
        reacts = body.get("reactions", [])
        if isinstance(reacts, list):
            self.react(reacts)
        ops = body.get("sessions", [])
        if isinstance(ops, list):
            self.sessions(ops)
        rewinds = body.get("rewinds", [])
        if isinstance(rewinds, list) and rewinds:
            self.rewinds(rewinds)
        controls = body.get("controls", [])
        if isinstance(controls, list) and controls:
            self.controls(controls)
        orders = body.get("orders", [])
        if isinstance(orders, list) and orders:
            self.orders(orders)
        jobs = body.get("jobs", [])
        if isinstance(jobs, list) and jobs:
            self.jobs(jobs)
        tails = body.get("tails", [])
        if isinstance(tails, list) and tails:
            self.tails(tails)
        uncertain = body.get("uncertain", [])
        if isinstance(uncertain, list):
            self.settle(uncertain)
        items = body.get("items", [])
        for item in items:
            with self._lock:
                self.lives[item["id"]] = LiveTurn()  # held from the start, so the sender runs for it
            t = threading.Thread(target=self._deliver_live, args=(item,), daemon=True)
            t.started_at = self.clock()
            t.start()
            self.running.append(t)
        if items:
            self._say_live_while_running()
        now = self.clock()
        if self.feed_now or self._fed_at is None or now - self._fed_at >= FEED_SECONDS:
            self.feed_now = False
            self._fed_at = now
            self.feed()
        self.tasks()
        return len(items)

    def forever(self) -> None:
        """A round the moment the core has new work for it (wakes.py), a turn ended or Hermes took a message,
        and every few seconds whatever happens; every half minute while the core says to wait."""
        Waker(lambda body: self.core.post("wait", body), [self.wakeup], WAIT_SECONDS).start()
        while True:
            n = self.once()
            if n < 0:
                time.sleep(POLL_SECONDS * 6)
                continue
            self.wakeup.wait(POLL_SECONDS)
            self.wakeup.clear()


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="own_connector")
    ap.add_argument("--gateway", required=True, choices=sorted(GATEWAYS))
    ap.add_argument("--hermes", required=True, help="the hermes command this user runs")
    ap.add_argument("--hermes-python", help="a Python with Hermes's packages, in place of asking the hermes command")
    ap.add_argument("--hermes-root", help="with --hermes-python: Hermes's source folder, when it is not installed "
                                          "into that Python")
    ap.add_argument("--hermes-home", help="Hermes's state folder for this user (default: as Hermes finds it)")
    ap.add_argument("--token", help="this connector's token file")
    ap.add_argument("--core", default=LOCAL_CORE, help="the core's API: loopback on the VM, the VM's ts.net on One")
    ap.add_argument("--once", action="store_true", help="one round, then stop")
    ap.add_argument("--clone", help="One: Patrick's clone of TWHermesAgents, which this copy updates itself from")
    ap.add_argument("--git", default="git", help="the git command for --clone")
    ap.add_argument("--supervise", action="store_true",
                    help="One's task: run the connector in its own process and start it again after an update")
    args = ap.parse_args(argv)
    if args.supervise:
        return supervise(argv)
    if not (args.core.startswith("https://") or args.core.startswith("http://127.0.0.1:")):
        raise SystemExit("STOP: the core is reached over https, or on 127.0.0.1 on the VM itself")
    if args.token:
        token = Path(args.token)
    elif WINDOWS:
        token = Path(os.environ["APPDATA"]) / "Thornswood" / f"own-{args.gateway}.token"
    else:
        token = Path.home() / ".config" / "thornswood" / f"own-{args.gateway}.token"
    home = Path(args.hermes_home) if args.hermes_home else hermes_home()
    ready = helper_command(args.hermes, python=args.hermes_python, root=args.hermes_root)
    hermes = Hermes([args.hermes], ready, Path.home(),
                    GATEWAYS[args.gateway], state_db=home / "state.db", turn_cmd=ready)
    here = Path(__file__).resolve().parent
    updater = Updater(Path(args.clone), args.git, here) if args.clone else None
    conn = OwnConnector(Core(args.core, args.gateway, read_token(token)), hermes, home / "state.db",
                        commit=own_commit(here), updater=updater)
    if args.once:
        n = conn.once()
        for t in conn.running:
            t.join()
        conn._report()
        if conn.last_claim not in (200, 423):
            print(f"FAIL the core at {args.core} answered {conn.last_claim or 'nothing'}")
            return 1
        state, why = conn._ready
        said = {"gateway_down": f" (its gateway is not running: {why})",
                "check_failed": f" (its readiness check failed: {why})"}
        print(("WAIT own_chat_write is off" if n < 0 else f"PASS {n} handed to {GATEWAYS[args.gateway]}")
              + said.get(state, ""))
        return 1 if conn.unsaid else 0
    try:
        conn.forever()
    except SystemExit as exc:
        if exc.code != UPDATE_EXIT:
            say(f"STOP the connector: {_why(exc)}")
        raise
    except BaseException as exc:
        say(f"STOP the connector: {_why(exc)}")
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

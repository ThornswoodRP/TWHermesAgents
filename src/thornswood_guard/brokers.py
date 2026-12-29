"""The Bots' side of the brokers: the turn gate and the two broker tools.

Off until Patrick sets brokers.ready in the policy by a PR, after the install
and the canary attack tests pass on the VM. Before that the sockets do not
exist, and nothing here is registered.

The turn gate (08 section 7). Each model turn asks tw-policy for a ticket in
pre_llm_call. Hermes bounds that hook (30 seconds by default) and goes on
when it runs out, so the hook cannot hold a turn for long. What it can do is
fail closed: a turn without an admitted ticket has every tool refused in
pre_tool_call, and its one model answer is told to say the work is queued
and stop. Routes 2 and 4 need the ticket at the proxy as well. The ticket
goes back at the turn's end (on_session_end, which Hermes fires per turn) or
when the turn is stopped; a turn that dies silently gives it back after ten
minutes.

The tools. tw_git, tw_files and tw_decide (the decision core, #49) send one op to the broker's socket with the
Bot set from this profile's name, never from the model's arguments. The
broker checks everything again; these are only the way in.
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import worker_slot
from .policy import Policy
from .routes import proxy_url

logger = logging.getLogger(__name__)

MAX_LINE = 4 * 1024 * 1024


class BrokerRefused(Exception):
    pass


def call(path: str, op: str, args: dict | None = None, *, timeout: float = 120.0):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        try:
            s.connect(path)
        except OSError as e:
            raise BrokerRefused(f"the broker at {path} is not answering ({e.strerror or e}); nothing was done") from e
        buf = b""
        try:
            s.sendall((json.dumps({"op": op, "args": args or {}}) + "\n").encode("utf-8"))
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > MAX_LINE:
                    raise BrokerRefused("the broker's answer is larger than 4 MB")
        except OSError as e:
            # 12 Nov 2026, 12:40 AM Mountain: tw-policy restarting for an
            # install reset the connector's turn_room call mid-answer, and the
            # ConnectionResetError, not a refusal, ended the connector. A call
            # dropped after it was sent has not been answered, the same as a
            # broker that closes without a word.
            raise BrokerRefused(f"the broker at {path} closed without answering ({e.strerror or e}); the outcome "
                                "is unknown until it is read back") from e
    if not buf:
        raise BrokerRefused("the broker closed without answering; the outcome is unknown until it is read back")
    answer = json.loads(buf)
    if not answer.get("ok"):
        raise BrokerRefused(answer.get("reason") or "refused")
    return answer.get("result")


Caller = Callable[[str, str, dict], object]


def socket_caller(policy: Policy, *, timeout: float = 120.0) -> Caller:
    sockets = policy.data["brokers"]["sockets"]

    def ask(broker: str, op: str, args: dict):
        return call(sockets[broker]["path"], op, args, timeout=timeout)
    return ask


# Every turn waits in pre_llm_call for its ticket, asking again so its place
# stays fresh, up to this long, and runs as soon as it is let through. A turn
# that answered "queued" and ended was never run again: nothing starts a
# Hermes turn but a new message or a schedule. 1 Nov, 3:43 PM: the board
# review rerun (a cron turn) was refused at once and never ran; 3:49 PM:
# Bramble's pick in the Workbench room answered "Queued, not started", the
# queue cleared at about 3:59 PM, and the pick waited until Patrick asked
# again at 4:00 PM. HOOK_TIMEOUT (profile_config) is above this, so Hermes
# does not skip the hook first.
TURN_WAIT = 540.0
# A scheduled turn (Hermes's cron) has no next turn: its session is made for
# that one run, so a ticket it never used goes back when it ends.
SCHEDULED = ("cron",)
# Bramble's sweeps. A wake (its only webhook route is GitHub's) and its
# owed-wake check (a cron job whose prompt carries OWED_WAKE_MARK) each do
# the whole bramble-duties sweep. One the queue turns away is owed in
# tw-policy instead of dropped; one that runs pays what was owed when it
# started. One sweep runs at a time: tw-policy turns away a sweep while
# another is running, and that wake is owed too (2 Nov, two overlapping
# sweeps revised one card twice). When tw-policy itself does not answer, the debt waits in OWED_FILE in the
# profile until the owed-wake check can hand it over.
SWEEP_PLATFORMS = ("webhook",)
OWED_WAKE_MARK = "[Thornswood owed wake]"
# Bramble's two weekly reviews (scripts/apply.py REVIEW_JOBS) report only and
# change nothing, so their turns are low-risk work, which Patrick's route order
# (29 Oct) lets Claude's included API credits take when the subscription is
# limited. Every task the queue has no risk class for is high risk, and
# nothing set one, so on 15 Nov 2026 the 8:37 AM board review met a spent
# Claude limit with route 2 closed to it and was lost for the week (#181). A
# cron turn carries its job's prompt, and only Patrick and apply.py make
# Bramble's cron jobs, as for OWED_WAKE_MARK.
REVIEW_MARKS = ("[Thornswood weekly board review]", "[Thornswood weekly project review]")
# The same two jobs by the names Hermes has them under, in the same order.
REVIEWS = ("tw-weekly-board-review", "tw-weekly-project-review")
OWED_FILE = ("local", "thornswood-hermes", "owed-wake")
# A review the queue turned away is owed as well, one file per job here
# (<job>.json: since when, and why), until a turn of that job is let through;
# the owed-wake check has Hermes run the job again once the queue has room.
# Hermes counts a turned-away run as a good one, so nothing else runs it
# before the next Sunday (27 Dec 2026: the disk was under its floor at 8:37
# and 9:53 AM, both reviews were turned away, and both read "ok").
OWED_REVIEWS_DIR = ("local", "thornswood-hermes", "owed-reviews")
# Every other turn the queue turns away leaves a note here, one file per
# session (<session id>.json: when, and why), so whoever handed the turn its
# message can tell it never ran. The decision core's connector reads the note
# for a Bot Chat turn it started and puts that message back in its queue
# instead of calling it delivered (2 Nov 2026: Patrick's answer on the #5327
# ad18c2c card reached Bramble while the queue was turning turns away; the
# turn said it had not started, the connector saw it end and called it
# sent, and nothing ever ran it).
TURNED_AWAY_DIR = ("local", "thornswood-hermes", "turned-away")
# A Bot Chat turn (platform "cli") the queue turns away has its message kept
# in the decision core (tw-decide keep_turned_away), and the connector delivers
# it once the queue has room. Before 9 Nov 2026 only the connector's own
# messages went back in its queue; a message another Bot sent with Hermes's
# message_agent was gone (Rift's asks to Sprocket on #5650 and Magpie on #5645
# were turned away under the old fleet hour cap, and nothing sent them again).
# The note says it was kept, so the connector does not put its own copy back
# as well: one owner for each message.
# A Bot Chat made in Desktop keeps Desktop's platform when a message is
# resumed into it, so its turns come as "desktop": every Bot's message to
# Bramble lands in Bramble's Bot Chat, a desktop session since 1 Nov 2026.
# Until 12 Nov 2026 only "cli" was kept, and on 11 Nov Magpie's hand-back of
# #5765 (22:58 UTC) and Rift's of #4980 (23:07 UTC), turned away while the
# Bots reloaded after an install, were told "send it again" after their
# senders' turns had ended, so nobody did, and both workers sat with no next
# issue.
LOCAL_CHAT = ("cli", "desktop")
SESSION_FILE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


class TurnGate:
    """One per profile. Keyed by Hermes's session id, one turn at a time per session."""

    def __init__(self, policy: Policy, bot: str, ask: Caller, *, wait_seconds: float = TURN_WAIT,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
                 owed_file: Path | None = None, turned_away_dir: Path | None = None):
        self.policy = policy
        self.bot = bot
        self.ask = ask
        self.owed_file = owed_file
        self.turned_away_dir = turned_away_dir
        self.wait_seconds = wait_seconds
        self.sleep = sleep
        self.clock = clock
        self.turns: dict[str, dict] = {}
        self.lock = threading.Lock()

    @staticmethod
    def _key(kwargs: dict) -> str:
        return str(kwargs.get("session_id") or kwargs.get("session_key") or kwargs.get("task_id") or "")

    def _sweep(self, kwargs: dict) -> bool:
        """Whether this turn is one of Bramble's whole sweeps."""
        if not self.policy.is_router(self.bot):
            return False
        platform = str(kwargs.get("platform") or "")
        if platform in SWEEP_PLATFORMS:
            return True
        # Hermes puts its cron hint and the script's output before the job's
        # prompt (cron/scheduler_prompt.py _build_job_prompt), so the mark is
        # looked for anywhere in a cron turn's message. Only Patrick and
        # apply.py make Bramble's cron jobs.
        return platform in SCHEDULED and OWED_WAKE_MARK in str(kwargs.get("user_message") or "")

    def _review(self, kwargs: dict) -> str | None:
        """The job's name when this turn is one of Bramble's weekly reviews (REVIEW_MARKS)."""
        if not self.policy.is_router(self.bot) or str(kwargs.get("platform") or "") not in SCHEDULED:
            return None
        message = str(kwargs.get("user_message") or "")
        return next((name for name, mark in zip(REVIEWS, REVIEW_MARKS) if mark in message), None)

    def _review_file(self, job: str) -> Path | None:
        return None if self.owed_file is None else \
            self.owed_file.parents[len(OWED_FILE) - 1].joinpath(*OWED_REVIEWS_DIR, f"{job}.json")

    def _owe_review(self, job: str, why: str) -> bool:
        """Owe a turned-away review. Never raises: False when it could not be written, and the turn says it
        needs asking again, as before."""
        path = self._review_file(job)
        if path is None:
            return False
        now = datetime.now(timezone.utc).isoformat()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                since = json.loads(path.read_text(encoding="utf-8")).get("since")
            except (OSError, ValueError, AttributeError):
                since = None
            tmp = path.with_name(f".{job}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps({"since": since or now, "at": now, "reason": why[:300]}), encoding="utf-8")
            os.replace(tmp, path)
            return True
        except OSError as e:
            logger.error("the weekly job %s was turned away and could not be owed (%s)", job, e)
            return False

    def _review_let_through(self, job: str) -> None:
        path = self._review_file(job)
        try:
            if path is not None:
                path.unlink(missing_ok=True)
        except OSError as e:
            logger.error("the weekly job %s runs, but what was owed of it could not be cleared (%s)", job, e)

    def _low_risk(self, task: str) -> None:
        """Give the queue the review's risk class before its ticket is asked for,
        so the ticket is low risk. Never raises: a refusal leaves the turn high
        risk, as every turn was before, and says so in the log."""
        try:
            self.ask("policy", "set_task_risk", {"bot": self.bot, "task": task, "risk": "low"})
        except BrokerRefused as e:
            logger.error("a weekly review's turn could not be classed low risk (%s); it runs as high risk, "
                         "so Claude's included credits cannot take it while the subscription is limited", e)

    def _owe(self, why: str) -> None:
        try:
            self.ask("policy", "owe_wake", {"bot": self.bot, "reason": why})
            return
        except BrokerRefused as e:
            failed = str(e)
        if self.owed_file is None:
            logger.error("a wake was turned away and could not be owed (%s); the next wake does its sweep", failed)
            return
        try:
            self.owed_file.parent.mkdir(parents=True, exist_ok=True)
            self.owed_file.write_text(why[:300] + "\n", encoding="utf-8")
        except OSError as e:
            logger.error("a wake was turned away and could not be owed (%s, then %s); the next wake does its sweep",
                         failed, e)

    def _note_turned_away(self, kwargs: dict, why: str, kept: bool = False) -> None:
        """Leave the note TURNED_AWAY_DIR describes for this session. Never raises: the turn still says it
        was not admitted, as before."""
        sid = str(kwargs.get("session_id") or "")
        if self.turned_away_dir is None or not SESSION_FILE.match(sid):
            return
        try:
            self.turned_away_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.turned_away_dir / f".{sid}.{os.getpid()}.tmp"
            tmp.write_text(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "reason": why[:300], "kept": kept}),
                           encoding="utf-8")
            os.replace(tmp, self.turned_away_dir / f"{sid}.json")
        except OSError as e:
            logger.error("a turn was turned away and its note could not be left (%s)", e)

    def before_fallback(self, base_url: str = "", **kwargs):
        """Pass over a route behind the admission proxy that would refuse this
        Bot's turn, so Hermes goes straight to the next one (#318). Any other
        route is Hermes's to try, and when tw-policy gives no answer the proxy
        still decides, as it does for every request."""
        route = next((r["id"] for r in self.policy.data["routes"]
                      if r.get("via") == "admission-proxy" and proxy_url(self.policy, r) == base_url), None)
        if route is None:
            return None
        try:
            got = self.ask("policy", "route_takes", {"bot": self.bot, "route": route})
        except BrokerRefused as e:
            logger.warning("tw-policy did not say whether route %s takes this turn (%s); the proxy decides", route, e)
            return None
        if got.get("takes") is False:
            return {"action": "skip", "reason": str(got.get("reason") or f"route {route} does not take this turn")}
        return None

    def before_llm(self, **kwargs):
        key = self._key(kwargs)
        task = str(kwargs.get("task_id") or key or "chat")
        with self.lock:
            held = self.turns.get(key)
        ticket = held["ticket"] if held and held.get("state") == "waiting" else None
        platform = str(kwargs.get("platform") or "")
        scheduled = platform in SCHEDULED
        sweep = self._sweep(kwargs)
        sweep_home = self.owed_file.parents[2] if sweep and self.owed_file is not None else None
        if not held and sweep_home is not None and platform in SWEEP_PLATFORMS:
            if worker_slot.active(sweep_home, self.policy.data, time.time()):
                why = "the scheduled worker check has the next routing slot"
                self._owe(why)
                return {"context": self._owed(why)}
        review = self._review(kwargs)
        if ticket is None and review:
            self._low_risk(task)
        # The turn names its own ticket, so it can give it back when tw-policy
        # made it and the answer never came. 22 Dec 2026, 3:56 to 4:13 AM
        # Mountain: tw-policy, starved of memory, answered five of Bramble's
        # sweeps after they had hung up; none knew its ticket, and each held
        # every Bot's turn in line for ten minutes (TICKET_SEEN_TIMEOUT).
        new = uuid.uuid4().hex
        deadline = self.clock() + self.wait_seconds
        pause = 1.0
        try:
            while True:
                args = {"bot": self.bot, "ticket": ticket} if ticket else \
                    {"bot": self.bot, "task": task, "source": platform or "chat", "sweep": sweep, "new": new}
                got = self.ask("policy", "admit", args)
                ticket = got["ticket"]
                if got["state"] == "admitted":
                    with self.lock:
                        self.turns[key] = {"ticket": ticket, "state": "admitted", "sweep": sweep,
                                           "calls": set(), "sending": threading.Lock()}
                    if scheduled and sweep_home is not None:
                        worker_slot.consume(sweep_home)
                    if review:
                        self._review_let_through(review)
                    return None
                # New turns are held for a reload, which ends this process and
                # every turn still waiting in it. 12 Nov 2026, 10:09 PM Mountain:
                # Magpie's message to Sprocket about #5830 waited in Sprocket's
                # Bot Chat, the 10:11 PM reload ended it unkept, and Magpie had
                # been told not to send it again. A message that can be kept,
                # and a sweep or a review that can be owed, stop waiting now.
                held = bool(got.get("held")) and (sweep or bool(review) or self._keepable(kwargs))
                if held or self.clock() + pause > deadline:
                    # A sweep's session has no next turn either: its ticket
                    # goes back at the end, and the wake is owed instead.
                    with self.lock:
                        self.turns[key] = {"ticket": ticket, "state": "waiting", "reason": got.get("reason"),
                                           "scheduled": scheduled or sweep}
                    why = (got.get("reason") or "the fleet is busy") + \
                        ("" if held else f" (this turn waited {int(self.wait_seconds)} seconds for it)")
                    if sweep:
                        self._owe(why)
                        return {"context": self._owed(why)}
                    if review and self._owe_review(review, why):
                        return {"context": self._owed_review(why)}
                    kept = self._keep(kwargs, why)
                    if kept:
                        # The decision core brings the message back as a new
                        # turn, which asks for a ticket of its own, so this
                        # one goes back at the turn's end. 12 Nov 2026: kept
                        # turns of Bramble's Bot Chat left their tickets
                        # waiting, nothing asked with them again, and each one
                        # held every Bot's turn in line for ten minutes
                        # (TICKET_SEEN_TIMEOUT); the core's own deliveries
                        # waited behind them too, and every Bot sat idle from
                        # 9:15 PM Mountain on.
                        with self.lock:
                            self.turns[key] = {"ticket": ticket, "state": "kept", "reason": got.get("reason")}
                    self._note_turned_away(kwargs, why, kept)
                    return {"context": self._kept(why) if kept else self._queued(why)}
                self.sleep(pause)
                pause = min(pause * 2, 5.0)
        except BrokerRefused as e:
            # The ticket this turn was waiting on stays known, so the turn's
            # end gives it back. 12 Nov 2026: the install restarted tw-policy
            # at 9:14 PM Mountain while two of Bramble's turns waited out the
            # hold; each was refused, forgot its ticket and gave nothing back,
            # and the two waiting tickets held every Bot's turn in line for
            # ten minutes after the hold ended (TICKET_SEEN_TIMEOUT).
            with self.lock:
                self.turns[key] = {"ticket": ticket or new, "state": "refused", "reason": str(e)}
            if sweep:
                self._owe(str(e))
                return {"context": self._owed(str(e))}
            if review and self._owe_review(review, str(e)):
                return {"context": self._owed_review(str(e))}
            kept = self._keep(kwargs, str(e))
            self._note_turned_away(kwargs, str(e), kept)
            return {"context": self._kept(str(e)) if kept else self._queued(str(e))}

    @staticmethod
    def _keepable(kwargs: dict) -> bool:
        """Whether _keep would take this turn's message: a Bot Chat message with text."""
        return str(kwargs.get("platform") or "") in LOCAL_CHAT and bool(str(kwargs.get("user_message") or "").strip())

    def _keep(self, kwargs: dict, reason: str) -> bool:
        """Keep a turned-away Bot Chat message in the decision core. Never raises: False when it is not one,
        or could not be kept, and the turn says it needs asking again, as before."""
        text = str(kwargs.get("user_message") or "").strip()
        if not self._keepable(kwargs):
            return False
        try:
            self.ask("decide", "keep_turned_away", {"bot": self.bot, "text": text, "reason": reason,
                                                     "session": self._key(kwargs)})
            return True
        except BrokerRefused as e:
            logger.error("a Bot Chat message was turned away and could not be kept (%s)", e)
            return False

    def _kept(self, reason: str) -> str:
        return ("[Thornswood queue] This turn was not admitted by the fleet queue: " + reason +
                ". Every tool is refused for this turn. The message is kept, and the decision core delivers it to "
                "you once the queue has room, so nobody needs to send it again. Reply in one short line that it "
                "did not start yet, why, and that it is kept and comes to you once the fleet is free, then stop.")

    def _queued(self, reason: str) -> str:
        return ("[Thornswood queue] This turn was not admitted by the fleet queue: " + reason +
                ". Every tool is refused for this turn, and nothing starts it again by itself. Reply in one short line "
                "that the work did not start and why, and that it needs asking again once the fleet is free, then stop.")

    def _owed(self, reason: str) -> str:
        return ("[Thornswood queue] This sweep was not admitted by the fleet queue: " + reason +
                ". Every tool is refused for this turn. The wake is owed, and your owed-wake check wakes you for "
                "the whole sweep once the queue has room. Reply in one short line that the sweep is owed and why, "
                "then stop.")

    def _owed_review(self, reason: str) -> str:
        return ("[Thornswood queue] This review was not admitted by the fleet queue: " + reason +
                ". Every tool is refused for this turn. The review is owed, and Hermes runs this job again once the "
                "queue has room. Reply in one short line that the review is owed and why, then stop.")

    def before_tool(self, tool_name: str, **kwargs) -> str | None:
        """A block message, or None to let the guard's other checks run."""
        key = self._key(kwargs)
        with self.lock:
            turn = self.turns.get(key)
        if not turn or turn.get("state") != "admitted":
            why = (turn or {}).get("reason") or "this turn has no ticket from the fleet queue"
            return f"Refused by the Thornswood queue: {why}; the work waits for its turn."
        try:
            self._touch(turn, started=str(kwargs.get("tool_call_id") or ""))
        except BrokerRefused as e:
            with self.lock:
                self.turns[key] = {"ticket": turn["ticket"], "state": "refused", "reason": str(e)}
            return f"Refused by the Thornswood queue: {e}"
        return None

    def after_tool(self, **kwargs) -> None:
        """Tell tw-policy a tool call ended. Hermes calls this once for each call before_tool saw, a blocked one
        too. While one runs the turn has no other way to say it is alive, so tw-policy keeps its ticket: 29 Dec
        2026, one ten-minute command of Wisp's lost its turn the ticket, and its next command was refused."""
        call = str(kwargs.get("tool_call_id") or "")
        with self.lock:
            turn = self.turns.get(self._key(kwargs))
        if not turn or turn.get("state") != "admitted" or call not in turn["calls"]:
            return
        try:
            self._touch(turn, ended=call)
        except BrokerRefused as e:
            logger.warning("could not say that a tool call ended (%s); the turn's next one says it", e)

    def _touch(self, turn: dict, started: str = "", ended: str = "") -> None:
        # One word at a time, so the last count tw-policy hears is the true one.
        with turn["sending"]:
            if started:
                turn["calls"].add(started)
            turn["calls"].discard(ended)
            self.ask("policy", "touch", {"bot": self.bot, "ticket": turn["ticket"], "calling": len(turn["calls"])})

    def after_turn(self, **kwargs):
        key = self._key(kwargs)
        with self.lock:
            turn = self.turns.get(key)
            # A waiting ticket keeps its place for the next turn of this
            # session; an admitted one goes back now. A scheduled turn's
            # session has no next turn, so its waiting ticket goes back too
            # (1 Nov: each refused rerun left one in the line). A turn tw-policy
            # refused gives back the ticket it held: nothing asks with it again.
            # So does a kept turn's: the decision core brings its message back
            # as a new turn, which asks for its own.
            give_back = turn and (turn.get("state") in ("admitted", "refused", "kept") or turn.get("scheduled"))
            if turn and (turn.get("state") != "waiting" or turn.get("scheduled")):
                self.turns.pop(key, None)
        if give_back and turn.get("ticket"):
            try:
                self.ask("policy", "finish", {"bot": self.bot, "ticket": turn["ticket"]})
            except BrokerRefused:
                logger.warning("could not give back ticket %s; it goes back by itself in ten minutes", turn["ticket"])
        # A sweep that ran to its end did what every owed wake asked for.
        # One that was stopped (agent_loop_stopped) pays nothing.
        if turn and turn.get("state") == "admitted" and turn.get("sweep"):
            try:
                self.ask("policy", "wake_paid", {"bot": self.bot, "ticket": turn.get("ticket")})
            except BrokerRefused as e:
                logger.warning("a sweep ran but the owed wake could not be marked paid (%s); the next check sweeps again", e)

    def stopped(self, **kwargs):
        key = self._key(kwargs)
        with self.lock:
            turn = self.turns.pop(key, None)
        if turn and turn.get("ticket"):
            try:
                self.ask("policy", "finish", {"bot": self.bot, "ticket": turn["ticket"]})
            except BrokerRefused:
                pass


GIT_OPS = ["base", "push", "open_pr", "edit_pr", "open_issue", "comment", "label", "claim_labels", "merge", "close_pr",
           "close_issue", "delete_branch", "start_run", "hand_over", "read", "run_output", "board", "held", "ledger_event"]
FILES_OPS = ["trees", "checkout", "read", "write", "edit", "delete", "list", "status", "diff", "search", "commit",
             "merge_base", "bundle", "remove", "run_check"]

TW_GIT_SCHEMA = {
    "name": "tw_git",
    "description": (
        "The only way to write to GitHub: one op through the git broker, which reads GitHub itself and checks the "
        "guard rails before the write. Ops: base (get the base branch for a new tree; with branch, one of your own branches GitHub has, the tree tw_files checkout opens with that bundle starts at that branch's head, to add a fix on top of an open pull request), push (push your branch from "
        "the bundle tw_files made; Bramble carrying a worker's workflow change names that worker's branch and the "
        "bundle the worker's tw_files made, by its file name; a push to a branch whose pull request is in the merge queue or on auto-merge takes it out and off first, so the new head needs its own merge), open_pr (Bramble for its own branch in Thornswood or the fork also says broken_by, the merged pull request that brought in the fault this fixes, 0 when none did; one from a Claude thread is refused, because hand_over is the way there), edit_pr (title, body, or draft: false marks a draft ready for review, true makes it a draft again; done only once GitHub shows every field), open_issue (a new issue, unclaimed, with a plain title and "
        "body: no footer, no session link, no closing --- line, and label, one work label the repo has such as bug or "
        "enhancement, never Suggestion, Tester report or a Findings label, which mark what a person reported; refused when its title may repeat an open or lately closed issue, naming each: comment there "
        "instead, or, when yours is a different problem, open it again with not_repeat naming those numbers and "
        "how_it_differs saying how), comment, label (add or remove), claim_labels (Bramble only: "
        "make the six Bot claim labels in one repo as the policy names them, and read them back), merge (Bramble only: "
        "in Thornswood and the fork it turns GitHub's auto-merge on for a Bot's pull request at its exact head, and "
        "GitHub merges once the required checks pass; in Ops, where GitHub has no auto-merge, it merges a green one; "
        "one that changes a workflow, the deploy gate or a verb script also needs decision_id, a Main card for it "
        "at that head that Patrick answered authorize), "
        "close_pr (Bramble only: closes a pull request only on Patrick's answer on the outside pull request card "
        "that names it; replaced_by names the merged pull request that carried it), close_issue (Bramble only: closes an "
        "issue with reason duplicate and duplicate_of, or reason completed and done_by_pr (merged, in pr_repo when "
        "the fix is in another repo, e.g. ThornswoodRP/TWHermesAgents for an Ops issue) or done_by_run "
        "(succeeded, in run_repo), with body saying why; never as not planned), delete_branch (Bramble only: deletes a Bot's branch with no open pull request, at the head sha you read), start_run (Bramble only; a decision_id given must cover main's exact head, even for a run that needs none; a box-run.yml start is sealed to a key tw-git keeps, and sealed true says so), hand_over (Bramble only: main has a fault that a Claude thread's merged pull request brought in, so that thread writes the fix and Patrick gets no card; number is that pull request, issue the open Thornswood issue that holds the fault, body what you measured and the fix you would make; it moves the claim to the thread, puts the body on the issue and sends the thread word), run_output (Bramble only: run, the id of a box run tw-git started, once it has ended: what its gate verb printed, opened from the sealed lines in its log, cut as read cuts a log, with its conclusion and the names of the files it sent back; put its last line on the issue), read (a GET inside one repo, or /search/issues with repo:<that repo> in q; GitHub's own field names, without the API addresses, ids and pictures it repeats in every object; a text answer such as /actions/jobs/<id>/logs over 40,000 characters comes back as its last lines, numbered, with cut saying so: pass match and around, or tail, for the lines you want), board (the board's open issues in do-order; eligible true keeps only what may be picked, and lists under waiting the ones whose newest comment about a wait says they wait on an open issue (a later comment that says nothing about the wait leaves it; \"No longer waits\" or \"Waits on nothing\" ends it); areas keeps only issues with one of those area labels and not_areas leaves out any with one, e.g. areas Gamemode, Engine and In-game for Wisp's field, as a list; limit, at most 100), held (Bramble only: every open pull request in the repo that merges only on Patrick's authorize on a Main card, because it changes a workflow, the deploy gate, a verb list or a file a verb of the base branch's lists runs or reads, whoever's it is (a Bot's, a robot's, a Claude session's), with its head, the release_link its card names, and card: null when no card stands for that head and one is owed, else the card's decision_id and state: asked, authorized, or used (his yes already acted on, which holds until that head merges); owed lists the numbers with none; for a head with a card it keeps one comment on the pull request saying that state, shown; queue_clashes lists the pull requests in the merge queue that cannot merge in their turn, with the ones ahead each clashes with, [] for the base branch, and each is told so on its pull request), ledger_event (Bramble only). Every write names "
        "its task. A refusal is a stop: say what was refused and why."),
    "parameters": {
        "type": "object",
        "properties": {
            "op": {"type": "string", "enum": GIT_OPS},
            "repo": {"type": "string", "description": "owner/name, e.g. ThornswoodRP/Thornswood"},
            "task": {"type": "string", "description": "The task this write is for, e.g. the issue number"},
            "branch": {"type": "string"}, "bundle": {"type": "string"},
            "head": {"type": "string"}, "base": {"type": "string"},
            "number": {"type": "integer"}, "sha": {"type": "string"}, "replaced_by": {"type": "integer"},
            "reason": {"type": "string", "enum": ["duplicate", "completed"]}, "duplicate_of": {"type": "integer"},
            "done_by_pr": {"type": "integer"}, "pr_repo": {"type": "string"},
            "done_by_run": {"type": "integer"}, "run_repo": {"type": "string"},
            "title": {"type": "string"}, "body": {"type": "string"}, "draft": {"type": "boolean"},
            "label": {"type": "string"}, "action": {"type": "string", "enum": ["add", "remove"]},
            "not_repeat": {"type": "array", "items": {"type": "integer"}}, "how_it_differs": {"type": "string"},
            "decision_id": {"type": "string"},
            "workflow": {"type": "string"}, "inputs": {"type": "object"}, "channel": {"type": "string"},
            "path": {"type": "string"}, "issue": {"type": "integer"},
            "broken_by": {"type": "integer", "minimum": 0, "description": "open_pr, Bramble's own: the merged pull "
                "request that brought in the fault this fixes, or 0 when none did"},
            "inventory_page": {"type": "integer", "minimum": 1, "description": "read: for an open PR list or "
                "repo-qualified issue search, start at 1 and follow next_page until null. The broker adds page "
                "and per_page. body holds at most 20 numbered summaries; read detail_required rows individually."},
            "run": {"type": "integer", "description": "run_output: the box run's id"},
            "match": {"type": "string", "description": "read of a text answer (a job's log): only the lines "
                                                       "this regular expression finds, case ignored, numbered"},
            "around": {"type": "integer", "description": "with match: lines either side of each hit (default 3)"},
            "tail": {"type": "integer", "description": "read of a text answer: only its last lines"},
            # ledger_event's events (tw-policy LEDGER_EVENTS). 11 refusals by
            # 9 Nov 2026 were "merged", "merge" and "merge_release": the tool
            # never named them.
            "event": {"type": "string", "enum": ["eligible", "reserved_for_candidate", "Dev_verified",
                                                 "Main_verified", "reverted", "superseded", "counter_consumed",
                                                 "candidate_failed"]},
            "release": {"type": "string"}, "note": {"type": "string"},
            "eligible": {"type": "boolean"}, "limit": {"type": "integer"},
            "next_issue": {"type": "boolean", "description": "board for a specialist: return your preselected "
                "next issue reference, or null. Read the issue and renew eligibility checks before claiming it."},
            "areas": {"type": "array", "items": {"type": "string"}},
            "not_areas": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["op"],
        "additionalProperties": False,
    },
}

TW_FILES_SCHEMA = {
    "name": "tw_files",
    "description": (
        "Your work trees, through the file broker: one tree per task under your own name, nothing outside it. "
        "Ops: trees (your trees: each one's repo, task name and branch; needs no repo or task), checkout (a new tree on your branch from the base bundle tw_git gave you; from_branch, another of your branches that bundle carries, opens the new branch at its head), read, write, edit (replace "
        "text found exactly once), delete, list, status, diff, search (git grep; stopped after 30 seconds, so '.*' over a big one-line JSON file is refused, not waited on), commit, merge_base (brings the base from a new tw_git base bundle into your branch as a merge, when your pull request conflicts with it or is behind: resolve any conflicts it names, then commit; never a rebuild and a force push), bundle (your branch, for tw_git push), "
        "remove (after the PR merged or closed), run_check (one test harness, or a builder that writes a generated "
        "file into your tree: node scripts/dev/Build-Gamemode.js after a change to game/gamemode/*.ts, any other "
        "node scripts/dev/Build-<Name>.js with no arguments for the file it builds, python3 "
        "scripts/mods/Add-ContentRecords.py after a change to that builder; commit what it wrote with the change). "
        "Paths are inside the tree; links "
        "are never followed and .git is never a path."),
    "parameters": {
        "type": "object",
        "properties": {
            "op": {"type": "string", "enum": FILES_OPS},
            "repo": {"type": "string"}, "task": {"type": "string", "description": "<issue>-<what>, lower case"},
            "branch": {"type": "string"}, "bundle": {"type": "string"}, "from_branch": {"type": "string"},
            "path": {"type": "string"}, "content": {"type": "string"},
            "old": {"type": "string"}, "new": {"type": "string"},
            "offset": {"type": "integer"}, "limit": {"type": "integer"},
            "pattern": {"type": "string"}, "message": {"type": "string"},
            "command": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["op"],
        "additionalProperties": False,
    },
}


DECIDE_OPS = ["open_card", "revise_card", "close_card", "assign_task", "get_card", "my_cards", "project_cards", "report_work_done",
              "ask_one", "one_answer"]

TW_DECIDE_SCHEMA = {
    "name": "tw_decide",
    "description": (
        "Patrick's decisions, through the decision core: the only place his answer is recorded. Ops: open_card "
        "(Bramble: any kind; a specialist: a question on an assigned or currently claimed issue, with its exact "
        "owner/repo#number under task), revise_card (a new revision; "
        "an answer to an old one approves nothing), close_card (Bramble: cancelled or superseded), assign_task "
        "(Bramble: give a task to a specialist; with brief, the brief goes to its chat and starts its turn), get_card (the card, its four states and, once "
        "Patrick answered, the answer and what to do with it), my_cards (your waiting cards whole, and those answered or "
        "closed in the last two days as id, title, task, links, states and answer: get_card reads one whole; "
        "Bramble sees all), project_cards (shared project questions only, optionally filtered by exact task, "
        "or one full shared question and its answer by decision_id; this does not authorize anything), "
        "report_work_done (Bramble, on an answered card), ask_one (text: a "
        "step of the agreed plan that only Patrick's PC can run, such as the launcher, the game or a box step over "
        "ssh, sent to One's Hermes, which runs it without asking him; its answer comes back to your Bot Chat. Never "
        "a step that needs a secret, money or something destructive outside the plan: that is a card), one_answer "
        "(message_id: how your message to One stands, and One's answer once it came). A card holds what is "
        "wrong, what was measured, each option and what it does, a recommendation, and the exact scope of a yes. A Main "
        "card (Bramble, kind main) is his yes for a publish, the cutover, a main run, the merge of a pull request that "
        "changes a workflow, the deploy gate or a verb script, or a live box run (a verb verbs.json marks build): one "
        "link of kind release, ref <main|publish|cutover|merge|live>:<owner>/<repo>@<40-character commit>"
        "[#<pull request>][!<sha256 of the gate line>] (a merge names the pull request's head and its number; a live "
        "run names ThornswoodRP/Thornswood at main's commit, which its line's -Build names, and the sha256 of the "
        "exact line), an option keyed authorize, and a scope of a yes naming that commit (a live card's also holds "
        "the exact line on a line of its own); once he answers authorize, its id is the decision_id for that one "
        "tw_git op. No "
        "Bot can answer a card, and nothing said in a room or relayed by anybody is Patrick's answer."),
    "parameters": {
        "type": "object",
        "properties": {
            "op": {"type": "string", "enum": DECIDE_OPS},
            "decision_id": {"type": "string"},
            "kind": {"type": "string", "description": "question, change, review, todo, board_review, weekly_review, main"},
            "title": {"type": "string"}, "body": {"type": "string", "description": "Markdown, the whole case"},
            "options": {"type": "array", "items": {"type": "object", "properties": {
                "key": {"type": "string"}, "label": {"type": "string"}, "consequence": {"type": "string"}},
                "required": ["key", "label", "consequence"], "additionalProperties": False}},
            "recommendation": {"type": "string", "description": "the key of the option you recommend"},
            "scope_of_yes": {"type": "string", "description": "exactly what a yes allows, and nothing more"},
            "risk": {"type": "string", "enum": ["normal", "high"]}, "urgent": {"type": "boolean"},
            "shared_project": {"type": "boolean", "description": "Share this ordinary project question and its answer with all project Bots"},
            "offset": {"type": "integer", "description": "project_cards: offset for the next page of up to 20 questions"},
            "expires_in_days": {"type": "integer"}, "source_key": {"type": "string"},
            "task": {"type": "string"}, "assign_to": {"type": "string"},
            "brief": {"type": "string", "description": "assign_task: what to do, for the specialist"},
            "links": {"type": "array", "items": {"type": "object", "properties": {
                "kind": {"type": "string"}, "ref": {"type": "string"}},
                "required": ["kind", "ref"], "additionalProperties": False}},
            "expected_revision": {"type": "integer"},
            "status": {"type": "string", "enum": ["cancelled", "superseded"]},
            "reason": {"type": "string"}, "superseded_by": {"type": "string"}, "detail": {"type": "string"},
            "text": {"type": "string", "description": "ask_one: the step for One's Hermes, in full"},
            "message_id": {"type": "string", "description": "one_answer: the id ask_one gave"},
        },
        "required": ["op"],
        "additionalProperties": False,
    },
}


def _off(ask: Caller, worker) -> str:
    """That this Bot is off and until when (tw-policy bots_off), or "". With
    no answer the brief goes: it waits, since an off Bot starts no turn."""
    try:
        return str(((ask("policy", "bots_switched", {}).get("bots") or {}).get(worker) or {}).get("says") or "")
    except BrokerRefused:
        return ""


def tool_handler(broker: str, ops: list[str], bot: str, ask: Caller):
    def handle(args=None, **kwargs):
        args = dict(args or {})
        op = args.pop("op", None)
        if op not in ops:
            return json.dumps({"ok": False, "reason": f"{op!r} is not one of {broker}'s ops"})
        args["bot"] = bot  # from this profile, never from the model
        if broker == "decide" and op == "assign_task":
            off = _off(ask, args.get("assign_to"))
            if off:
                return json.dumps({"ok": False, "reason": f"{off}, so nothing is assigned to it until then"})
        try:
            return json.dumps({"ok": True, "result": ask(broker, op, args)})
        except BrokerRefused as e:
            # This refusal is before the core writes the card. A lost or
            # unknown result is never retried through the other route.
            if broker == "decide" and op == "open_card" and str(e).startswith("not_your_task:"):
                try:
                    return json.dumps({"ok": True, "result": ask("git", "open_claim_question", args)})
                except BrokerRefused as claim_error:
                    return json.dumps({"ok": False, "reason": str(claim_error)})
            return json.dumps({"ok": False, "reason": str(e)})
    return handle


def register(ctx, policy: Policy, bot: str, ask: Caller | None = None) -> TurnGate | None:
    """Wire the turn gate and the broker tools into this profile. Returns the
    gate so the guard's pre_tool_call can ask it first."""
    if not policy.data["brokers"].get("ready") or not policy.is_bot(bot):
        return None
    ask = ask or socket_caller(policy)
    # Installed at <profile>/plugins/thornswood_guard/brokers.py.
    profile = Path(__file__).resolve().parents[2]
    owed = profile.joinpath(*OWED_FILE) if policy.is_router(bot) else None
    gate = TurnGate(policy, bot, ask, owed_file=owed, turned_away_dir=profile.joinpath(*TURNED_AWAY_DIR))
    ctx.register_hook("pre_llm_call", gate.before_llm)
    ctx.register_hook("on_session_end", gate.after_turn)
    ctx.register_hook("agent_loop_stopped", gate.stopped)
    ctx.register_hook("post_tool_call", gate.after_tool)
    # Hermes patch 0018 asks it; without the patch nothing does, and the proxy
    # refuses the request as before.
    ctx.register_hook("pre_model_fallback", gate.before_fallback)
    ctx.register_tool("tw_git", "thornswood", TW_GIT_SCHEMA, tool_handler("git", GIT_OPS, bot, ask),
                      description="GitHub writes through the git broker")
    ctx.register_tool("tw_files", "thornswood", TW_FILES_SCHEMA, tool_handler("files", FILES_OPS, bot, ask),
                      description="Work trees through the file broker")
    ctx.register_tool("tw_decide", "thornswood", TW_DECIDE_SCHEMA, tool_handler("decide", DECIDE_OPS, bot, ask),
                      description="Patrick's decision cards through the decision core")
    return gate

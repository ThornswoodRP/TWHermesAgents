"""tw-policy: the fleet admission queue, receipts, decisions, routes, leases
and the Dev ledger, in one SQLite store (08 section 7; 04 sections 5 and 6).

It holds no credential and runs no model or shell. Every other service asks
it before acting:

- the gateway (as hermes) asks for a ticket before each model turn, and gives
  it back after; a turn with no ticket waits, and new work past the queue's
  limits is refused at the gateway's door;
- tw-git asks before every GitHub write (op_begin) and reports what GitHub
  said (op_finish), so a write is done at most once: after a crash the next
  ask says "reconcile", and tw-git reads GitHub before anything else;
- the admission proxy asks whether a Bot's current turn may use route 2 or 4;
- the limits check at boot (as root) records whether the slices hold; with no
  passing check, no sandbox job is admitted.

Nothing here trusts a Bot's word for who it is: the gateway plugin sends the
profile the call runs in, and the socket tells tw-policy which user sent it.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import uuid
import weakref
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from thornswood_guard.decisions import Decision
from thornswood_guard.policy import Policy, Verdict
from thornswood_guard.routes import chain_for, credits_open, proxy_ready_in, route_allowed

from . import host as hostmod
from .wire import Refused, peer_pid

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tickets (
  id TEXT PRIMARY KEY, bot TEXT NOT NULL, kind TEXT NOT NULL, risk TEXT NOT NULL,
  task TEXT NOT NULL, source TEXT NOT NULL, state TEXT NOT NULL,
  created_at TEXT NOT NULL, admitted_at TEXT, seen_at TEXT, finished_at TEXT, reason TEXT,
  sweep INTEGER NOT NULL DEFAULT 0, process TEXT NOT NULL DEFAULT '', unit TEXT NOT NULL DEFAULT '',
  calling INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS tickets_state ON tickets(state, created_at);
CREATE TABLE IF NOT EXISTS task_risk (task TEXT PRIMARY KEY, risk TEXT NOT NULL, set_by TEXT NOT NULL, set_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS operations (
  key TEXT PRIMARY KEY, bot TEXT NOT NULL, action TEXT NOT NULL, repo TEXT NOT NULL,
  target TEXT NOT NULL, commit_sha TEXT NOT NULL, task TEXT NOT NULL, state TEXT NOT NULL,
  attempt INTEGER NOT NULL, started_at TEXT NOT NULL, finished_at TEXT, receipt TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS decisions (id TEXT PRIMARY KEY, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS routes (id TEXT PRIMARY KEY, windows TEXT NOT NULL, spent_usd REAL NOT NULL, cycle TEXT NOT NULL, refused_until TEXT);
CREATE TABLE IF NOT EXISTS leases (name TEXT PRIMARY KEY, holder TEXT NOT NULL, generation INTEGER NOT NULL, acquired_at TEXT NOT NULL, expires_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS lease_generations (name TEXT PRIMARY KEY, generation INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS ledger (
  id INTEGER PRIMARY KEY AUTOINCREMENT, repo TEXT NOT NULL, issue INTEGER NOT NULL, event TEXT NOT NULL,
  release TEXT NOT NULL DEFAULT '', at TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
  UNIQUE(repo, issue, event, release));
CREATE TABLE IF NOT EXISTS audit (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, caller TEXT NOT NULL, op TEXT NOT NULL, detail TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS owed_wakes (
  bot TEXT PRIMARY KEY, since TEXT NOT NULL, last_at TEXT NOT NULL, refused INTEGER NOT NULL, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bots_off (bot TEXT PRIMARY KEY, until TEXT, why TEXT NOT NULL, set_by TEXT NOT NULL, at TEXT NOT NULL);
"""

TICKET_SEEN_TIMEOUT = timedelta(minutes=10)
TICKET_ID = re.compile(r"[0-9a-f]{32}")
# The platform a scheduled job's turn comes from (thornswood_guard.brokers.SCHEDULED).
SCHEDULED_SOURCES = ("cron",)
WAITING_TIMEOUT = timedelta(hours=24)
# The longest tw-reload-bots may hold new turns while running ones end
# (hold_turns). It ends sooner when the reload says so; a reload that died
# holding leaves nothing held past this.
HOLD_MAX = timedelta(minutes=40)
# How a Bot's end of being off is said (bots_off).
MOUNTAIN = ZoneInfo("America/Denver")
# The unit a reload of the Bots leaves running: the connector, whose Bot Chat
# turns are `hermes chat` processes of its own (tw-decide-connector.service).
# A reload stops the gateway and ends Desktop's sessions, never these, so it
# neither holds nor waits for them, and never gives back their tickets while
# they run (12 Nov 2026).
SPARED_UNIT = "tw-decide-connector.service"


def holder(pid: int | None, proc: Path = Path("/proc")) -> tuple[str, str]:
    """Who holds a turn's ticket: the process, as "<pid>:<start time>" so a
    pid used again later is never taken for it, and the systemd unit its
    cgroup is in. ("", "") when it cannot be read; such a ticket is treated
    as before, held and given back by every reload."""
    if not pid:
        return "", ""
    try:
        start = (proc / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()[19]
        cgroup = (proc / str(pid) / "cgroup").read_text()
    except (OSError, IndexError):
        return "", ""
    for line in cgroup.splitlines():
        for part in reversed(line.split(":", 2)[-1].split("/")):
            if part.endswith((".service", ".scope")):
                return f"{pid}:{start}", part
    return f"{pid}:{start}", ""


def alive(process: str, proc: Path = Path("/proc")) -> bool:
    """Whether the process a ticket names ("<pid>:<start time>") still runs."""
    pid, _, start = process.partition(":")
    try:
        return (proc / pid / "stat").read_text().rsplit(")", 1)[1].split()[19] == start
    except (OSError, IndexError):
        return False
RISKS = ("low", "high")
OUTCOMES = ("confirmed", "failed", "unknown")
LEDGER_EVENTS = ("eligible", "reserved_for_candidate", "Dev_verified", "Main_verified",
                 "reverted", "superseded", "counter_consumed", "candidate_failed")


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat()


def parse(s: str) -> datetime:
    return datetime.fromisoformat(s)


class PolicyService:
    def __init__(self, db_path: Path | str, policy: Policy, *,
                 host_reader: Callable[[], hostmod.HostState] | None = None,
                 clock: Callable[[], datetime] = now_utc,
                 holder: Callable[[int | None], tuple[str, str]] = holder,
                 alive: Callable[[str], bool] = alive):
        self.policy = policy
        self.holder, self.alive = holder, alive
        self.rules = policy.data["admission"]
        self.clock = clock
        self.host_reader = host_reader or (lambda: hostmod.read("/", srv=policy.data["brokers"]["state"]["work"].rsplit("/", 1)[0]))
        self.db = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)
        self._migrate()
        self.lock = threading.RLock()
        weakref.finalize(self, self.db.close)
        self._recover()

    # Plumbing

    def _tx(self):
        return _Tx(self)

    def _meta(self, key: str, default: str | None = None) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def _set_meta(self, key: str, value: str) -> None:
        self.db.execute("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def _audit(self, caller: str, op: str, detail: dict) -> None:
        self.db.execute("INSERT INTO audit(at, caller, op, detail) VALUES(?,?,?,?)",
                        (iso(self.clock()), caller, op, json.dumps(detail, sort_keys=True)))

    def _migrate(self) -> None:
        """Columns added after a store was made. tickets.sweep (2 Nov): whether
        the ticket is one of the router's whole sweeps. tickets.process and
        tickets.unit (12 Nov): the process that asked for it and its unit.
        tickets.calling (29 Dec): how many tool calls the turn has running."""
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(tickets)")}
        for col in ("sweep", "calling"):
            if col not in cols:
                self.db.execute(f"ALTER TABLE tickets ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
        for col in ("process", "unit"):
            if col not in cols:
                self.db.execute(f"ALTER TABLE tickets ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")

    def _recover(self) -> None:
        """At start: a write that was in flight when the service stopped has an
        unknown outcome. It is never assumed done or not done: the next ask for
        it gets "reconcile", and tw-git reads GitHub first."""
        with self._tx():
            n = self.db.execute("UPDATE operations SET state='unknown', reason='tw-policy restarted while it was in flight' WHERE state='started'").rowcount
            if n:
                self._audit("tw-policy", "recover", {"unknown_ops": n})

    # Limits check (root only)

    def limits_record(self, caller: str, args: dict) -> dict:
        ok = bool(args.get("ok"))
        details = args.get("details") or []
        with self._tx():
            self._set_meta("limits_ok", "1" if ok else "0")
            self._set_meta("limits_at", iso(self.clock()))
            self._set_meta("limits_details", json.dumps(details))
            self._audit(caller, "limits_record", {"ok": ok, "details": details})
        return {"ok": ok}

    def limits_ok(self) -> bool:
        return self._meta("limits_ok") == "1"

    def _limits_failed(self) -> str:
        """Why sandbox jobs wait on the limits check, naming each limit it
        found off. Until 15 Nov 2026 it said only that the check did not pass,
        so nobody on a worker's side could tell which limit to look at
        (Thornswood-Ops #292: every run_check was refused on 11 Nov)."""
        at = self._meta("limits_at")
        if not at:
            return "no limits check has been recorded since tw-policy started; no sandbox job runs until one passes"
        try:
            details = [str(d) for d in json.loads(self._meta("limits_details") or "[]")]
        except ValueError:
            details = []
        what = "; ".join(details[:5]) + (f"; and {len(details) - 5} more" if len(details) > 5 else "")
        return (f"the limits check at boot ({at}) did not pass: {what or 'it named no limit'}. "
                "No sandbox job runs until one passes (tw-limits-check.service runs it)")

    # The queue

    def _stage_limit(self, name: str) -> int:
        return int(self.rules[name][self.rules["stage"]])

    def _expire_silent(self) -> None:
        """An admitted ticket nobody has touched for ten minutes is given back,
        so a crashed turn never holds the fleet's one slot. It frees a slot for a
        model turn; it never lets a second writer in (writes are fenced by the
        operations table, not by tickets).

        A turn with a tool call running cannot say anything until the call
        ends, and a Bot's command may take the full ten minutes. Its ticket
        stands while the process it runs in does. 29 Dec 2026: Wisp's turn
        lost its ticket this way in the middle of a ten-minute command."""
        cutoff = iso(self.clock() - TICKET_SEEN_TIMEOUT)
        silent = self.db.execute("SELECT id, process, calling FROM tickets WHERE state='admitted' AND seen_at < ?",
                                 (cutoff,)).fetchall()
        self.db.executemany("UPDATE tickets SET state='expired', finished_at=?, reason='no word from the turn for ten minutes' "
                            "WHERE id=?", [(iso(self.clock()), t) for t, process, calling in silent
                                           if not (calling and process and self.alive(process))])
        # A waiting ticket keeps its place for a day; after that it is gone.
        self.db.execute("UPDATE tickets SET state='expired', finished_at=?, reason='waited a day with no word' "
                        "WHERE state='waiting' AND COALESCE(seen_at, created_at) < ?",
                        (iso(self.clock()), iso(self.clock() - WAITING_TIMEOUT)))

    def admit(self, caller: str, args: dict) -> dict:
        """Ask for a ticket, or ask again for one already waiting. Returns
        {"ticket", "state": "admitted"|"waiting", "reason"}; raises Refused when
        the queue will not take it at all. The one who asks may name the new
        ticket ("new"), so it can give it back when this answer never reaches
        it."""
        bot = _bot(self.policy, args)
        kind = args.get("kind", "turn")
        if kind not in ("turn", "sandbox"):
            raise Refused(f"{kind} is not a kind of work the queue admits")
        ticket = args.get("ticket")
        new = args.get("new")
        if new is not None and not (isinstance(new, str) and TICKET_ID.fullmatch(new)):
            raise Refused("a new ticket's name is 32 hex digits")
        sweep = bool(args.get("sweep"))
        if sweep and not self.policy.is_router(bot):
            raise Refused(f"only the router sweeps; {bot} asked for a sweep ticket")
        with self.lock:
            if not ticket and new and self.db.execute("SELECT 1 FROM tickets WHERE id=?", (new,)).fetchone():
                ticket = new  # made by an ask whose answer was lost
            if ticket:
                self._turn_away_waiting_sweep(bot, ticket)
                self._turn_away_waiting_off(bot, ticket)
            return self._admit(caller, bot, kind, ticket, sweep, args)

    def _turn_away_waiting_sweep(self, bot: str, ticket: str) -> None:
        """A sweep's ticket that waited while another sweep got in is done, and
        refused: it holds no place in the line, and its wake is owed."""
        running = ""
        with self._tx():
            self._expire_silent()
            row = self.db.execute("SELECT state, sweep FROM tickets WHERE id=? AND bot=?", (ticket, bot)).fetchone()
            if row and row[0] == "waiting" and row[1]:
                running = self._sweep_running(bot)
                if running:
                    self.db.execute("UPDATE tickets SET state='done', finished_at=?, reason=? WHERE id=?",
                                    (iso(self.clock()), running, ticket))
        if running:
            raise Refused(running)

    def _turn_away_waiting_off(self, bot: str, ticket: str) -> None:
        """A turn still in line when its Bot is turned off is done, and
        refused: it leaves the line, so it holds no other Bot's turn."""
        with self._tx():
            off = self._off(bot)
            gone = off and self.db.execute(
                "UPDATE tickets SET state='done', finished_at=?, reason=? WHERE id=? AND bot=? AND kind='turn' "
                "AND state='waiting'", (iso(self.clock()), off, ticket, bot)).rowcount
        if gone:
            raise Refused(off)

    def _admit(self, caller: str, bot: str, kind: str, ticket, sweep: bool, args: dict) -> dict:
        with self._tx():
            self._expire_silent()
            if ticket:
                row = self.db.execute("SELECT bot, kind, state, created_at, unit FROM tickets WHERE id=?", (ticket,)).fetchone()
                if row is None:
                    raise Refused(f"ticket {ticket} is not in the queue")
                if row[0] != bot:
                    raise Refused(f"ticket {ticket} is {row[0]}'s, not {bot}'s")
                if row[2] == "admitted":
                    return {"ticket": ticket, "state": "admitted", "reason": "already admitted"}
                if row[2] != "waiting":
                    raise Refused(f"ticket {ticket} is {row[2]}; ask for a new one")
                kind, created, unit = row[1], row[3], row[4]
                self.db.execute("UPDATE tickets SET seen_at=? WHERE id=?", (iso(self.clock()), ticket))
            else:
                task = str(args.get("task") or "")
                if not task:
                    raise Refused("a ticket names the task it is for")
                running = self._sweep_running(bot) if sweep else ""
                if running:
                    raise Refused(running)
                full = self._queue_full(bot, kind)
                if full:
                    raise Refused(full)
                risk_row = self.db.execute("SELECT risk FROM task_risk WHERE task=?", (task,)).fetchone()
                risk = risk_row[0] if risk_row else "high"
                ticket = args.get("new") or uuid.uuid4().hex
                created = iso(self.clock())
                process, unit = self.holder(peer_pid())
                self.db.execute("INSERT INTO tickets(id, bot, kind, risk, task, source, state, created_at, sweep, process, unit) "
                                "VALUES(?,?,?,?,?,?, 'waiting', ?, ?, ?, ?)",
                                (ticket, bot, kind, risk, task, str(args.get("source") or "chat"), created, int(sweep),
                                 process, unit))
            reason = self._why_not_now(kind, ticket, unit)
            if reason:
                self.db.execute("UPDATE tickets SET reason=? WHERE id=?", (reason, ticket))
                # held: new turns wait for a reload, which ends every turn still
                # waiting in the Bots' processes; the gate keeps such a turn's
                # message at once instead of waiting with it (brokers.TurnGate).
                return {"ticket": ticket, "state": "waiting", "reason": reason,
                        "held": kind == "turn" and bool(self._held(unit))}
            t = iso(self.clock())
            self.db.execute("UPDATE tickets SET state='admitted', admitted_at=?, seen_at=?, reason=NULL WHERE id=?", (t, t, ticket))
            self._audit(caller, "admit", {"ticket": ticket, "bot": bot, "kind": kind})
            return {"ticket": ticket, "state": "admitted", "reason": ""}

    def _sweep_running(self, bot: str) -> str:
        """Why the router's sweep may not start now, or "" when it may. One
        sweep at a time (2 Nov): two webhook turns of Bramble's started at 3:57:55
        and 3:58:00 PM, each did the whole sweep over the same state, and both
        revised #5458's card, so it went to revision 3 in three minutes and any
        answer Patrick gave to the revision on his screen was stale. A wake that
        comes while a sweep runs is owed instead: the running sweep may have read
        the state before that wake's event, so the next sweep runs after it ends."""
        row = self.db.execute("SELECT admitted_at FROM tickets WHERE bot=? AND kind='turn' AND sweep=1 "
                              "AND state='admitted' ORDER BY admitted_at LIMIT 1", (bot,)).fetchone()
        return f"another sweep of {bot}'s is running (admitted {row[0]}); one sweep runs at a time" if row else ""

    def _queue_full(self, bot: str, kind: str = "turn") -> str:
        """Why the queue takes no new ticket of kind for bot now, or "" when it
        would. The line holds at most queue_max_waiting tickets; a Bot starts at
        most queue_turns_per_bot_hour model turns an hour (Patrick, 9 Nov 2026),
        and a check counts toward neither, having its own slots. A Bot that is
        off starts no turn (bots_off)."""
        off = self._off(bot) if kind == "turn" else ""
        if off:
            return off
        waiting = self.db.execute("SELECT COUNT(*) FROM tickets WHERE state='waiting'").fetchone()[0]
        if waiting >= self.rules["queue_max_waiting"]:
            return f"{waiting} tickets are already waiting; the queue holds at most {self.rules['queue_max_waiting']}"
        if kind != "turn":
            return ""
        limit = self.rules["queue_turns_per_bot_hour"]
        hour_ago = iso(self.clock() - timedelta(hours=1))
        new = self.db.execute("SELECT COUNT(*) FROM tickets WHERE bot=? AND kind='turn' AND created_at >= ?",
                              (bot, hour_ago)).fetchone()[0]
        if new >= limit:
            return f"{bot} started {new} turns in the last hour; each Bot starts at most {limit} an hour"
        return ""

    def _why_not_now(self, kind: str, ticket: str | None, unit: str = "", *, join_queue: bool = False) -> str:
        if kind == "sandbox":
            limit = self._stage_limit("sandbox_jobs")
            if limit == 0:
                return f"no sandbox job runs in the {self.rules['stage']} stage"
            if not self.limits_ok():
                return self._limits_failed()
        else:
            limit = self._stage_limit("model_turns")
            held = self._held(unit)
            if held:
                return f"{held}; a new turn starts once the running ones have ended and the Bots are back"
        # A direct chat can hand its text to the gateway while other tickets wait. The
        # gateway itself must still obtain its real FIFO ticket through admit().
        if join_queue and limit > 0:
            return self._host_wait(kind)
        # Only tickets still asking hold the line: one whose turn went away
        # without a word (no ask for ten minutes) keeps its place in the count
        # but lets the next one by, so a lost turn never stalls the fleet.
        # With no ticket, the question is for a new one, at the back of the line.
        fresh = iso(self.clock() - TICKET_SEEN_TIMEOUT)
        if ticket is None:
            ahead = self.db.execute("SELECT COUNT(*) FROM tickets WHERE state='waiting' AND kind=? "
                                    "AND COALESCE(seen_at, created_at) >= ?", (kind, fresh)).fetchone()[0]
        else:
            ahead = self.db.execute("SELECT COUNT(*) FROM tickets WHERE state='waiting' AND kind=? "
                                    "AND COALESCE(seen_at, created_at) >= ? "
                                    "AND rowid < (SELECT rowid FROM tickets WHERE id=?)", (kind, fresh, ticket)).fetchone()[0]
        if ahead:
            return f"{ahead} earlier {kind} tickets are waiting first"
        active = self.db.execute("SELECT COUNT(*) FROM tickets WHERE state='admitted' AND kind=?", (kind,)).fetchone()[0]
        if active >= limit:
            return f"{active} {kind} already running; the fleet runs at most {limit} at once"
        return self._host_wait(kind)

    def _host_wait(self, kind: str) -> str:
        state = self.host_reader()
        drain = hostmod.drain_problems(state, self.rules)
        if drain:
            return "the host is draining: " + "; ".join(drain)
        problems = hostmod.admit_problems(state, self.rules, sandbox=(kind == "sandbox"))
        if problems:
            return "; ".join(problems)
        return ""

    def touch(self, caller: str, args: dict) -> dict:
        """A word from a running turn, with how many tool calls it has running
        ("calling"; none for one that does not count them)."""
        bot = _bot(self.policy, args)
        calling = args.get("calling", 0)
        if type(calling) is not int or calling < 0:
            raise Refused("calling is how many tool calls run now")
        with self._tx():
            n = self.db.execute("UPDATE tickets SET seen_at=?, calling=? WHERE id=? AND bot=? AND state='admitted'",
                                (iso(self.clock()), calling, args.get("ticket"), bot)).rowcount
        if not n:
            raise Refused(f"ticket {args.get('ticket')} is not running for {bot}")
        return {"ok": True}

    def finish(self, caller: str, args: dict) -> dict:
        bot = _bot(self.policy, args)
        with self._tx():
            n = self.db.execute("UPDATE tickets SET state='done', finished_at=? WHERE id=? AND bot=? AND state IN ('admitted','waiting')",
                                (iso(self.clock()), args.get("ticket"), bot)).rowcount
        return {"finished": bool(n)}

    def release_turns(self, caller: str, args: dict) -> dict:
        """tw-reload-bots, as root, once it has ended the Bot processes it
        reloads: each model turn's ticket whose process is gone goes back,
        admitted or waiting. 1 Nov, 3:42 PM: the #47/#48 install reloaded the
        Bots mid-turn, and Bramble's killed turn kept the fleet's one slot for
        ten minutes. A turn whose process still runs (the connector's, which a
        reload leaves alone, 12 Nov) keeps its ticket; one whose process was
        not recorded goes back as before. Sandbox tickets are tw-files's and stay."""
        with self._tx():
            rows = self.db.execute("SELECT id, process FROM tickets WHERE kind='turn' "
                                   "AND state IN ('admitted','waiting')").fetchall()
            gone = [r[0] for r in rows if not r[1] or not self.alive(r[1])]
            self.db.executemany("UPDATE tickets SET state='done', finished_at=?, reason=? WHERE id=?",
                                [(iso(self.clock()), str(args.get("why") or "the Bots were reloaded"), t) for t in gone])
            self._audit(caller, "release_turns", {"released": len(gone), "kept": len(rows) - len(gone)})
        return {"released": len(gone), "kept": len(rows) - len(gone)}

    # Holding new turns for a reload (TWHermesAgents #52). From 1 Nov to 9 Nov
    # 2026 the gateway was stopped 64 times, mostly by follow-main's reload
    # after an install, and 14 of its drains timed out with turns cut off
    # mid-work. tw-reload-bots now holds new turns, waits for the running
    # ones to end, and only then stops the gateway.

    def _held(self, unit: str = "") -> str:
        """Why a new turn in `unit` is held now, or "". A hold that spares the
        connector (a reload's) holds no turn the connector runs."""
        until = self._meta("hold_until")
        if until and parse(until) > self.clock():
            spared = self._meta("hold_spares") or ""
            if spared and unit == spared:
                return ""
            return self._meta("hold_why") or "the Bots are being reloaded"
        return ""

    def _turns_running(self) -> int:
        """The running turns the hold waits for: every one, or with a hold
        that spares the connector, those outside it."""
        spared = self._meta("hold_spares") or ""
        return self.db.execute("SELECT COUNT(*) FROM tickets WHERE state='admitted' AND kind='turn' AND unit != ?",
                               (spared or "\0",)).fetchone()[0]

    def hold_turns(self, caller: str, args: dict) -> dict:
        """tw-reload-bots, as root: no new model turn is admitted (it waits in
        line) until end_hold, or for `seconds` at most (HOLD_MAX). Returns how
        many turns are running now, and whether new turns were held already:
        a hold still on was made by an earlier drain of the same install, whose
        wait the running turns have had (12 Nov 2026: a release's reload, run
        by the follow-main before it, held and waited 20 minutes a second time,
        and the run went past its 45 minutes and was killed half done)."""
        seconds = int(args.get("seconds") or HOLD_MAX.total_seconds())
        seconds = max(60, min(seconds, int(HOLD_MAX.total_seconds())))
        why = str(args.get("why") or "the Bots are being reloaded")[:200]
        # spare_connector: tw-reload-bots, which stops the gateway and ends
        # Desktop's sessions but leaves the connector and its turns running.
        spares = SPARED_UNIT if args.get("spare_connector") else ""
        with self._tx():
            self._expire_silent()
            already = bool(self._held())
            if already and not (self._meta("hold_spares") or ""):
                spares = ""  # a hold on every turn already stands; a narrower one never loosens it
            until = iso(self.clock() + timedelta(seconds=seconds))
            self._set_meta("hold_until", until)
            self._set_meta("hold_why", why)
            self._set_meta("hold_spares", spares)
            self._audit(caller, "hold_turns", {"until": until, "why": why, "spares": spares})
            return {"running": self._turns_running(), "until": until, "held_already": already}

    def turns_running(self, caller: str, args: dict) -> dict:
        with self._tx():
            self._expire_silent()
            return {"running": self._turns_running(), "held": bool(self._held())}

    def end_hold(self, caller: str, args: dict) -> dict:
        with self._tx():
            n = self.db.execute("DELETE FROM meta WHERE key IN ('hold_until', 'hold_why', 'hold_spares')").rowcount
            if n:
                self._audit(caller, "end_hold", {})
        return {"ended": bool(n)}

    # Turning a Bot off (Patrick, 22 Dec 2026: "pause their work except for
    # Bramble ... have them start again tomorrow at noon"). A Bot that is off
    # starts no model turn, whatever asks for one: a chat, a brief, another
    # Bot's message, a scheduled job. Its running turn goes on to its end, its
    # checks too, so nothing it did is lost, and a message sent to it is kept
    # for when it is on. The row is here and not in the policy file, so it can
    # change without an install and an install or a restart changes nothing.
    # Every read compares until with the clock, so a Bot is on again at that
    # minute with nothing having to run.

    def _off_row(self, bot: str) -> dict | None:
        row = self.db.execute("SELECT until, why, set_by, at FROM bots_off WHERE bot=?", (bot,)).fetchone()
        if row is None or (row[0] and parse(row[0]) <= self.clock()):
            return None
        return {"until": row[0], "why": row[1], "set_by": row[2], "at": row[3]}

    def _off(self, bot: str) -> str:
        """That the Bot is off and until when, as a sentence Patrick can read
        under a message he sent it, or "" while it is on."""
        row = self._off_row(bot)
        if row is None:
            return ""
        if not row["until"]:
            return f"{bot.capitalize()} is off until it is turned on again"
        t = parse(row["until"]).astimezone(MOUNTAIN)
        return (f"{bot.capitalize()} is off until {t.strftime('%I:%M %p').lstrip('0')} Mountain on "
                f"{t.strftime('%A')} {t.day} {t.strftime('%B')}")

    def _bots(self, args: dict) -> list[str]:
        bots = args.get("bots")
        if not isinstance(bots, list) or not bots:
            raise Refused("bots names the Bots, as a list")
        return [_bot(self.policy, {"bot": b}) for b in bots]

    def bots_off(self, caller: str, args: dict) -> dict:
        """Turn these Bots off until a time (with its zone), or until they are
        turned on when none is given. Turning one off again replaces its row."""
        bots, until = self._bots(args), args.get("until")
        why = str(args.get("why") or "").strip()[:300]
        if not why:
            raise Refused("say why the Bots are turned off")
        if until is not None:
            try:
                t = parse(until)
            except (TypeError, ValueError):
                raise Refused("until is a date and time with its zone") from None
            if t.tzinfo is None:
                raise Refused("until is a date and time with its zone")
            if t <= self.clock():
                raise Refused("until is already past")
            until = iso(t)
        with self._tx():
            for bot in bots:
                self.db.execute("INSERT INTO bots_off(bot, until, why, set_by, at) VALUES(?,?,?,?,?) ON CONFLICT(bot) DO "
                                "UPDATE SET until=excluded.until, why=excluded.why, set_by=excluded.set_by, at=excluded.at",
                                (bot, until, why, caller, iso(self.clock())))
            self._audit(caller, "bots_off", {"bots": bots, "until": until, "why": why})
        return self.bots_switched(caller, {})

    def bots_on(self, caller: str, args: dict) -> dict:
        bots = self._bots(args)
        with self._tx():
            for bot in bots:
                self.db.execute("DELETE FROM bots_off WHERE bot=?", (bot,))
            self._audit(caller, "bots_on", {"bots": bots})
        return self.bots_switched(caller, {})

    def bots_switched(self, caller: str, args: dict) -> dict:
        """Every Bot: whether it is off, until when, why, since when, the
        sentence that says so, and whether a turn of it still runs. One whose
        time has come reads as on."""
        out = {}
        with self._tx():
            for bot in self.policy.data["bots"]:
                row = self._off_row(bot)
                out[bot] = ({"off": True, "says": self._off(bot), "running": self.active(bot) is not None, **row}
                            if row else {"off": False})
        return {"bots": out}

    # Owed wakes. A wake is GitHub telling Bramble that something finished;
    # its work is a sweep of every repository's state, so any later sweep does
    # it. 1 Nov, 10:02 PM on: every wake the queue turned away was dropped, and
    # nothing woke Bramble again until the next event, so Ops #205 and #206
    # sat green and unswept. Now a turned-away wake is owed here, where it
    # outlives a gateway restart, and Bramble's owed-wake check (a Hermes cron
    # script that spends no model turn) wakes it once the queue has room. Any
    # whole sweep that runs pays it.

    def _router(self, args: dict) -> str:
        bot = _bot(self.policy, args)
        if not self.policy.is_router(bot):
            raise Refused(f"only the router is woken by GitHub; {bot} owes no wake")
        return bot

    def owe_wake(self, caller: str, args: dict) -> dict:
        bot = self._router(args)
        reason = str(args.get("reason") or "not admitted")[:300]
        t = iso(self.clock())
        with self._tx():
            self.db.execute("INSERT INTO owed_wakes(bot, since, last_at, refused, reason) VALUES(?,?,?,1,?) "
                            "ON CONFLICT(bot) DO UPDATE SET last_at=excluded.last_at, refused=refused+1, reason=excluded.reason",
                            (bot, t, t, reason))
            self._audit(caller, "owe_wake", {"bot": bot, "reason": reason})
            row = self.db.execute("SELECT since, refused FROM owed_wakes WHERE bot=?", (bot,)).fetchone()
        return {"owed": True, "since": row[0], "refused": row[1]}

    def wake_due(self, caller: str, args: dict) -> dict:
        """Whether an owed wake should run now: one is owed and a new ticket
        would be admitted at once. Asks nothing of the queue and spends nothing."""
        bot = self._router(args)
        with self._tx():
            self._expire_silent()
            row = self.db.execute("SELECT since, last_at, refused, reason FROM owed_wakes WHERE bot=?", (bot,)).fetchone()
            if row is None:
                return {"owed": False, "due": False}
            why_not = self._sweep_running(bot) or self._queue_full(bot) or self._why_not_now("turn", None)
        return {"owed": True, "due": not why_not, "why_not": why_not, "since": row[0], "last_at": row[1],
                "refused": row[2], "reason": row[3]}

    def turn_room(self, caller: str, args: dict) -> dict:
        """Check immediate admission, or whether a direct chat may join an occupied queue.
        Neither check creates a ticket. Only the real gateway turn can acquire and service one."""
        bot = _bot(self.policy, args)
        with self._tx():
            self._expire_silent()
            # sweep: Bramble's wake check asks for a whole sweep, which also
            # waits while another sweep runs (wake_due).
            join_queue = args.get("join_queue") is True and not args.get("sweep")
            why_not = ((args.get("sweep") and self.policy.is_router(bot) and self._sweep_running(bot))
                       or self._queue_full(bot) or self._why_not_now("turn", None, join_queue=join_queue))
        return {"room": not why_not, "why_not": why_not}

    def wake_paid(self, caller: str, args: dict) -> dict:
        """A sweep that ran to its end pays what was owed when it started. A
        wake owed after that (one turned away because this sweep was running)
        stays owed: the sweep may have read the state before its event."""
        bot = self._router(args)
        with self._tx():
            row = self.db.execute("SELECT since, refused, last_at FROM owed_wakes WHERE bot=?", (bot,)).fetchone()
            if row is None:
                return {"paid": False}
            started = None
            if args.get("ticket"):
                t = self.db.execute("SELECT admitted_at FROM tickets WHERE id=? AND bot=?",
                                    (args["ticket"], bot)).fetchone()
                started = t[0] if t else None
            if started and parse(row[2]) > parse(started):
                return {"paid": False, "owed_since_it_started": row[2]}
            self.db.execute("DELETE FROM owed_wakes WHERE bot=?", (bot,))
            self._audit(caller, "wake_paid", {"bot": bot, "since": row[0], "refused": row[1]})
        return {"paid": True, "since": row[0], "refused": row[1]}

    def active(self, bot: str) -> dict | None:
        self._expire_silent()
        row = self.db.execute("SELECT id, kind, risk, task FROM tickets WHERE bot=? AND state='admitted' AND kind='turn' ORDER BY admitted_at DESC LIMIT 1", (bot,)).fetchone()
        if row is None:
            return None
        return {"ticket": row[0], "kind": row[1], "risk": row[2], "task": row[3]}

    def bot_turns(self, caller: str, args: dict) -> dict:
        """For each Bot: whether a model turn of its is running, and when its
        last admitted turn was last heard from (finished, touched or admitted).
        Asks nothing of the queue and spends nothing. Bramble's wake check reads
        it to find a worker that holds an active issue but has stopped: on 9 Nov
        2026 Sprocket's turn was turned away at 9:23 AM mid-issue, its claim
        still read as active work, and nothing woke it again.

        waiting says a turn of the Bot's is in line and still asking (seen in
        the last TICKET_SEEN_TIMEOUT): it starts once the queue has room, so
        the Bot is not stopped, and a message it was sent is being answered.

        sweep_done is when the newest of the Bot's scheduled sweeps that ran
        to its end was admitted: a wake check's sweep, which carries the
        check's lines. One turned away, cut off by a reload or gone silent
        is not done. The wake check reads it to tell whether the sweep it
        woke for its free worker look ever ran (11 Nov 2026: the 6:31 PM
        look's sweep was turned away, the wake it owed was paid by a GitHub
        sweep that never saw the look's lines, and no worker got work).

        off is the sentence that says the Bot is off (bots_off), or ""."""
        with self._tx():
            self._expire_silent()
            fresh = iso(self.clock() - TICKET_SEEN_TIMEOUT)
            out = {}
            for bot in self.policy.data["bots"]:
                row = self.db.execute(
                    "SELECT MAX(COALESCE(finished_at, seen_at, admitted_at)), SUM(state='admitted') FROM tickets "
                    "WHERE bot=? AND kind='turn' AND admitted_at IS NOT NULL", (bot,)).fetchone()
                waiting = self.db.execute(
                    "SELECT COUNT(*) FROM tickets WHERE bot=? AND kind='turn' AND state='waiting' "
                    "AND COALESCE(seen_at, created_at) >= ?", (bot, fresh)).fetchone()[0]
                swept = self.db.execute(
                    "SELECT MAX(admitted_at) FROM tickets WHERE bot=? AND kind='turn' AND sweep=1 AND source IN "
                    f"({','.join('?' * len(SCHEDULED_SOURCES))}) AND state='done' AND reason IS NULL "
                    "AND admitted_at IS NOT NULL", (bot, *SCHEDULED_SOURCES)).fetchone()[0]
                out[bot] = {"running": bool(row[1]), "waiting": bool(waiting), "last": row[0], "sweep_done": swept,
                            "off": self._off(bot)}
        return {"bots": out}

    def bot_models(self, caller: str, args: dict) -> dict:
        """[provider, model] of each route in the Bot's own list (policy.yaml
        routes, in its order) that it reaches with its own sign-in: not one
        behind the admission proxy, which spends credits or needs One. These
        are the only models the app may move its chat to. Asks nothing of the
        queue and spends nothing.

        The connector asks this here rather than reading the policy itself
        (15 Nov 2026): a process holds the code and data it loaded when it
        started, so while the connector imported the guard, every change to
        policy.json or to the guard's code restarted it at the install, and a
        connector restart ends every Bot Chat turn, so tw-follow-main held all
        new turns for up to 20 minutes first. 20 of the 23 installs from 11 to
        15 Nov that held the Bots changed nothing the connector itself runs."""
        bot = args.get("bot")
        if not isinstance(bot, str) or not self.policy.is_bot(bot):
            return {"models": []}
        return {"models": [[r["provider"], r["model"]] for r in chain_for(self.policy, bot, proxy_ready=False)
                           if r.get("via") != "admission-proxy"]}

    def set_task_risk(self, caller: str, args: dict) -> dict:
        """Bramble sets a task's risk class when it admits it; nobody else does.
        A task with no class is high risk, so it never reaches routes 2 or 4."""
        bot = _bot(self.policy, args)
        if not self.policy.is_router(bot):
            raise Refused("only Bramble sets a task's risk class")
        risk = args.get("risk")
        if risk not in RISKS:
            raise Refused(f"a risk class is low or high, not {risk}")
        task = str(args.get("task") or "")
        if not task:
            raise Refused("name the task")
        with self._tx():
            self.db.execute("INSERT INTO task_risk(task, risk, set_by, set_at) VALUES(?,?,?,?) "
                            "ON CONFLICT(task) DO UPDATE SET risk=excluded.risk, set_by=excluded.set_by, set_at=excluded.set_at",
                            (task, risk, bot, iso(self.clock())))
        return {"task": task, "risk": risk}

    def status(self, caller: str, args: dict) -> dict:
        self._expire_silent()
        counts = dict(self.db.execute("SELECT state, COUNT(*) FROM tickets GROUP BY state").fetchall())
        return {"stage": self.rules["stage"], "limits_ok": self.limits_ok(), "limits_at": self._meta("limits_at"),
                "tickets": counts, "routes": {r["id"]: self.route_state(r["id"]) for r in self.policy.data["routes"]}}

    # Operations: exactly once (08 section 7; attack test 20)

    @staticmethod
    def op_key(task: str, action: str, repo: str, target: str, commit: str) -> str:
        return hashlib.sha256("|".join((task, action, repo, target, commit)).encode()).hexdigest()

    def op_begin(self, caller: str, args: dict) -> dict:
        bot = _bot(self.policy, args)
        fields = {k: str(args.get(k) or "") for k in ("task", "action", "repo", "target", "commit")}
        for k in ("action", "repo", "target"):
            if not fields[k]:
                raise Refused(f"an operation names its {k}")
        key = self.op_key(fields["task"], fields["action"], fields["repo"], fields["target"], fields["commit"])
        with self._tx():
            row = self.db.execute("SELECT state, attempt, receipt FROM operations WHERE key=?", (key,)).fetchone()
            # stands: tw-git read GitHub just now and the write's effect is
            # there, so nothing is to be written: neither an earlier receipt
            # nor another write in flight refuses it. One whose outcome is
            # unknown is still read back first, below.
            if args.get("stands") and not (row and row[0] in ("started", "unknown")):
                return {"key": key, "state": "stands"}
            if row and row[0] == "confirmed":
                # undone: tw-git read GitHub just now and the confirmed write's
                # effect is not there any more (a label taken off since), so
                # the receipt describes the past and the write is a new one.
                # Until 10 Nov 2026 the receipt was final, so a claim that
                # came off could never go on again (Thornswood-Ops #280:
                # "claimed: Wisp" on #4482 answered "already done" while the
                # issue showed no claim).
                if not args.get("undone"):
                    raise Refused(f"{fields['action']} on {fields['target']} was already done; receipt {row[2]}")
                self._audit(caller, "op_reopen", {"key": key, "receipt": row[2]})
            if row and row[0] in ("started", "unknown"):
                return {"key": key, "state": "reconcile",
                        "reason": "an earlier attempt's outcome is unknown; read GitHub and report it with op_reconcile before anything else"}
            in_flight = self.db.execute("SELECT COUNT(*) FROM operations WHERE state='started'").fetchone()[0]
            if in_flight >= self.rules["mutating_ops"]:
                raise Refused(f"{in_flight} GitHub write already in flight; the fleet makes {self.rules['mutating_ops']} at a time")
            attempt = (row[1] + 1) if row else 1
            self.db.execute("INSERT INTO operations(key, bot, action, repo, target, commit_sha, task, state, attempt, started_at) "
                            "VALUES(?,?,?,?,?,?,?, 'started', ?, ?) ON CONFLICT(key) DO UPDATE SET state='started', attempt=excluded.attempt, "
                            "started_at=excluded.started_at, finished_at=NULL, reason=NULL",
                            (key, bot, fields["action"], fields["repo"], fields["target"], fields["commit"], fields["task"],
                             attempt, iso(self.clock())))
            self._audit(caller, "op_begin", {"key": key, "bot": bot, **fields})
        return {"key": key, "state": "go", "attempt": attempt}

    def op_finish(self, caller: str, args: dict) -> dict:
        outcome = args.get("outcome")
        if outcome not in OUTCOMES:
            raise Refused(f"an outcome is one of {', '.join(OUTCOMES)}")
        with self._tx():
            n = self.db.execute("UPDATE operations SET state=?, finished_at=?, receipt=?, reason=? WHERE key=? AND state='started'",
                                (outcome, iso(self.clock()), json.dumps(args.get("receipt")), args.get("reason"), args.get("key"))).rowcount
            if not n:
                raise Refused(f"operation {args.get('key')} is not in flight")
            self._audit(caller, "op_finish", {"key": args.get("key"), "outcome": outcome})
        return {"state": outcome}

    def op_reconcile(self, caller: str, args: dict) -> dict:
        """After reading GitHub: found means it happened (confirmed); not found
        means it did not (failed, so a new attempt may begin)."""
        found = bool(args.get("found"))
        state = "confirmed" if found else "failed"
        with self._tx():
            n = self.db.execute("UPDATE operations SET state=?, finished_at=?, receipt=?, reason=? WHERE key=? AND state IN ('started','unknown')",
                                (state, iso(self.clock()), json.dumps(args.get("receipt")),
                                 "reconciled from GitHub", args.get("key"))).rowcount
            if not n:
                raise Refused(f"operation {args.get('key')} has nothing to reconcile")
            self._audit(caller, "op_reconcile", {"key": args.get("key"), "found": found})
        return {"state": state}

    def ops_restarted(self, caller: str, args: dict) -> dict:
        """tw-git, as it starts and before it takes a request: no write of its
        earlier process is in flight any more, so none of them holds the fleet's
        one write. Each is left unknown, which reads it back from GitHub the
        next time it is begun, as a lost answer is.

        tw-git is the only caller of op_begin, so a row still "started" when it
        starts was begun by a process that is gone. Until 29 Nov 2026 such a
        row stayed "started" for good and, with mutating_ops at 1, every Bot's
        every GitHub write was refused with "1 GitHub write already in flight".
        The same key begun again was the only way out, and a key carries the
        Bot's own task text, so nothing ever began it again."""
        now = iso(self.clock())
        why = "tw-git started again; this write's process is gone, so it is read back before it is begun again"
        with self._tx():
            keys = [r[0] for r in self.db.execute("SELECT key FROM operations WHERE state='started'")]
            self.db.execute("UPDATE operations SET state='unknown', finished_at=?, reason=? WHERE state='started'",
                            (now, why))
            if keys:
                self._audit(caller, "ops_restarted", {"keys": keys})
        return {"left_unknown": len(keys)}

    def op_get(self, key: str) -> dict | None:
        row = self.db.execute("SELECT state, attempt, receipt, reason FROM operations WHERE key=?", (key,)).fetchone()
        if not row:
            return None
        return {"state": row[0], "attempt": row[1], "receipt": json.loads(row[2]) if row[2] else None, "reason": row[3]}

    # Decisions (08 section 7): only Patrick's. Root records one on the VM;
    # tw-git brings one from a Main card he answered in the decision core.

    def decision_record(self, caller: str, args: dict) -> dict:
        d = Decision(**args["decision"])
        owner = self.policy.data["decisions"]["answered_by"]
        if d.answered_by != owner:
            raise Refused(f"only {owner} answers decisions; this one names {d.answered_by}")
        with self._tx():
            if self.db.execute("SELECT 1 FROM decisions WHERE id=?", (d.id,)).fetchone():
                raise Refused(f"decision {d.id} already exists")
            self.db.execute("INSERT INTO decisions(id, body) VALUES(?, ?)", (d.id, json.dumps(d.__dict__)))
            self._audit(caller, "decision_record", {"id": d.id, "kind": d.kind, "commit": d.commit})
        return {"id": d.id}

    def decision_import(self, caller: str, args: dict) -> dict:
        """Patrick's "authorize" on a Main card (thornswood_decisions/core.py
        main_answer, read by tw-git on its own socket) as a decision record:
        bound to what the card names, his answer's revision and time, the
        policy's expiry, and used once like any other. The core answers only
        his responses, so answered_by is the policy's owner. Asking again for
        the same card changes nothing; a different binding under the same id,
        or an answer from before this store was restored, is refused."""
        a = args.get("answer")
        if not isinstance(a, dict):
            raise Refused("decision_import carries the decision core's answer on one Main card")
        did = a.get("decision_id")
        if not (isinstance(did, str) and did.startswith("dec_") and 5 <= len(did) <= 64):
            raise Refused(f"{did!r} is not a decision core card id")
        if a.get("option") != "authorize":
            raise Refused(f"Patrick answered {a.get('option')!r} on card {did}, which authorizes nothing")
        if a.get("restored"):
            raise Refused(f"Patrick's answer on card {did} was given before the decision core was restored from a "
                          "backup; it authorizes nothing, so a new card is needed")
        kind, repo, commit, pr, rev = a.get("for"), a.get("repo"), a.get("commit"), a.get("pr"), a.get("revision")
        line = a.get("line")
        if kind not in ("main", "publish", "cutover", "merge", "live") or not isinstance(repo, str) or "/" not in repo:
            raise Refused(f"card {did} does not name a main, publish, cutover, merge or live run for a repository")
        if kind == "merge" and pr is None:
            raise Refused(f"card {did} is a merge and names no pull request")
        if (kind == "live") != (line is not None):
            raise Refused(f"card {did} names a line only when it is a live run, and a live run always names one")
        if line is not None and not (isinstance(line, str) and len(line) == 64
                                     and all(c in "0123456789abcdef" for c in line)):
            raise Refused(f"card {did} does not name its live line by its sha256")
        if not (isinstance(commit, str) and len(commit) == 40 and all(c in "0123456789abcdef" for c in commit)):
            raise Refused(f"card {did} does not name a 40-character commit")
        if not (pr is None or (isinstance(pr, int) and not isinstance(pr, bool) and pr > 0)):
            raise Refused(f"card {did} names no pull request a record can carry")
        if not (isinstance(rev, int) and not isinstance(rev, bool) and rev >= 1):
            raise Refused(f"card {did} carries no revision")
        try:
            at = parse(a["answered_at"])
        except (KeyError, TypeError, ValueError):
            raise Refused(f"card {did} carries no time Patrick answered it") from None
        restored = self._meta("restored_at")
        if restored and at < parse(restored):
            raise Refused(f"Patrick's answer on card {did} is from before this store was restored from a backup")
        hours = self.policy.data["decisions"]["default_expiry_hours"]
        d = Decision(id=did, kind=kind, repo=repo, commit=commit, revision=rev,
                     answered_by=self.policy.data["decisions"]["answered_by"], answered_at=iso(at),
                     expires_at=iso(at + timedelta(hours=hours)), pr=pr, scope=f"Main card {did}", line=line)
        with self._tx():
            have = self._decision(did)
            if have is not None:
                if (have.kind, have.repo, have.commit, have.revision, have.pr, have.line) != (
                        kind, repo, commit, rev, pr, line):
                    raise Refused(f"decision {did} is already recorded for something else")
                return {"id": did, "recorded": False}
            self.db.execute("INSERT INTO decisions(id, body) VALUES(?, ?)", (did, json.dumps(d.__dict__)))
            self._audit(caller, "decision_import", {"id": did, "kind": kind, "commit": commit})
        return {"id": did, "recorded": True}

    def decision_carry(self, caller: str, args: dict) -> dict:
        """Patrick's merge yes for a pull request at one head, carried to its
        new head: tw-git read both heads and the new one makes no change to a
        held file (merge.patrick_paths) that his yes did not pass, line for
        line (git_service._same_held). The carried record
        is bound to the new head and the same pull request, ends when the yes
        does and is used once like any other; the yes it came from must
        be recorded here and unused. Asking again for the same
        head changes nothing.

        Until 29 Nov 2026 every new head owed a new Main card, so a thread's
        merge of main, or a fix to a harness, put the same workflow change in
        front of Patrick again: Thornswood #7101 three times and #7315 twice
        that day."""
        src = self._decision(args.get("from"))
        commit, pr, repo = args.get("commit"), args.get("pr"), args.get("repo")
        evidence = args.get("evidence")
        if src is None:
            raise Refused(f"decision {args.get('from')!r} is not recorded here, so there is no yes to carry")
        if src.kind != "merge":
            raise Refused(f"decision {src.id} approves a {src.kind}; only a merge yes carries to a new head")
        if not (isinstance(commit, str) and len(commit) == 40 and all(c in "0123456789abcdef" for c in commit)):
            raise Refused("a carried yes names the new head's 40-character commit")
        if (src.repo, src.pr) != (repo, pr):
            raise Refused(f"decision {src.id} is for {src.repo} PR {src.pr}, not {repo} PR {pr}")
        if commit == src.commit:
            raise Refused(f"decision {src.id} is already for {commit[:12]}")
        if not (isinstance(evidence, list) and evidence and all(isinstance(x, str) and x for x in evidence)):
            raise Refused("a carried yes says which held files the new head changes, as tw-git compared them")
        now = self.clock()
        if src.dead or src.used_at or src.expired(now):
            raise Refused(f"decision {src.id} is used, dead or expired, so it carries to nothing")
        # Not a dec_ id: tw-git reads a dec_ id from the decision core, which
        # holds only the card he answered, so a carried one is read here alone.
        cid = f"carried:{src.id}@{commit[:12]}"
        d = Decision(id=cid, kind="merge", repo=repo, commit=commit, revision=src.revision,
                     answered_by=src.answered_by, answered_at=src.answered_at, expires_at=src.expires_at,
                     pr=pr, scope=f"{src.scope}, carried from {src.commit[:12]} to {commit[:12]}",
                     notes=[f"carried from {src.id} at {src.commit}: the held changes are the same"] + evidence[:50])
        with self._tx():
            have = self._decision(cid)
            if have is not None:
                if (have.kind, have.repo, have.commit, have.pr) != ("merge", repo, commit, pr):
                    raise Refused(f"decision {cid} is already recorded for something else")
                return {"id": cid, "recorded": False, "used": bool(have.used_at)}
            self.db.execute("INSERT INTO decisions(id, body) VALUES(?, ?)", (cid, json.dumps(d.__dict__)))
            self._audit(caller, "decision_carry", {"id": cid, "from": src.id, "commit": commit, "pr": pr})
        return {"id": cid, "recorded": True, "used": False}

    def _decision(self, decision_id: str) -> Decision | None:
        row = self.db.execute("SELECT body FROM decisions WHERE id=?", (decision_id,)).fetchone()
        return Decision(**json.loads(row[0])) if row else None

    def decision_check(self, caller: str, args: dict) -> dict:
        v = self.check_decision(args.get("id"), kind=args["kind"], repo=args["repo"], commit=args["commit"],
                                revision=args.get("revision"), pr=args.get("pr"), line=args.get("line"))
        return {"allowed": v.allowed, "reason": v.reason}

    def check_decision(self, decision_id, *, kind, repo, commit, revision=None, pr=None, line=None) -> Verdict:
        # The same rules as thornswood_guard.decisions.DecisionStore.check, on
        # the SQLite copy.
        from thornswood_guard.decisions import DecisionStore
        d = self._decision(decision_id) if decision_id else None
        tmp = DecisionStore.__new__(DecisionStore)
        tmp.policy = self.policy
        tmp._records = {d.id: d} if d else {}
        return tmp.check(decision_id, kind=kind, repo=repo, commit=commit, revision=revision, pr=pr, at=self.clock(),
                         line=line)

    def decision_use(self, caller: str, args: dict) -> dict:
        with self._tx():
            d = self._decision(args.get("id"))
            if d is None or d.used_at or d.dead:
                raise Refused(f"decision {args.get('id')} cannot be used")
            d.used_at = iso(self.clock())
            self.db.execute("UPDATE decisions SET body=? WHERE id=?", (json.dumps(d.__dict__), d.id))
            self._audit(caller, "decision_use", {"id": d.id})
        return {"used_at": d.used_at}

    def mark_restored(self, caller: str, args: dict) -> dict:
        """Run once after the store is restored from a backup: every Main,
        publish and cutover record dies, and every in-flight write is unknown."""
        killed = 0
        with self._tx():
            for (body,) in self.db.execute("SELECT body FROM decisions").fetchall():
                d = Decision(**json.loads(body))
                if d.kind in ("main", "publish", "cutover", "merge", "live") and not d.dead:
                    d.dead = True
                    d.notes.append("dead: store restored from a backup")
                    self.db.execute("UPDATE decisions SET body=? WHERE id=?", (json.dumps(d.__dict__), d.id))
                    killed += 1
            self.db.execute("UPDATE operations SET state='unknown', reason='restored from a backup' WHERE state='started'")
            self._set_meta("restored_at", iso(self.clock()))
            self._audit(caller, "mark_restored", {"killed": killed})
        return {"killed": killed}

    # Routes (06 section 4)

    def _route_row(self, route: str):
        cycle = self._credit_cycle()
        row = self.db.execute("SELECT windows, spent_usd, cycle, refused_until FROM routes WHERE id=?", (route,)).fetchone()
        if row is None:
            self.db.execute("INSERT INTO routes(id, windows, spent_usd, cycle) VALUES(?, '{}', 0, ?)", (route, cycle))
            return {}, 0.0, cycle, None
        windows, spent, rcycle, refused = json.loads(row[0]), row[1], row[2], row[3]
        if route == "credits" and rcycle != cycle:
            spent, refused = 0.0, None
            self.db.execute("UPDATE routes SET spent_usd=0, cycle=?, refused_until=NULL WHERE id=?", (cycle, route))
        return windows, spent, cycle, refused

    def _credit_cycle(self) -> str:
        """The date the current credit month began: the most recent refresh day."""
        day = min(next(r for r in self.policy.data["routes"] if r["id"] == "credits")["refresh_day"], 28)
        t = self.clock()
        if t.day >= day:
            start = t.replace(day=day)
        else:
            year, month = (t.year, t.month - 1) if t.month > 1 else (t.year - 1, 12)
            start = t.replace(year=year, month=month, day=day)
        return start.date().isoformat()

    def _next_credit_date(self) -> datetime:
        start = datetime.fromisoformat(self._credit_cycle()).replace(tzinfo=timezone.utc)
        year, month = (start.year, start.month + 1) if start.month < 12 else (start.year + 1, 1)
        return start.replace(year=year, month=month)

    def route_state(self, route: str) -> dict:
        with self._tx():
            windows, spent, cycle, refused = self._route_row(route)
        t = self.clock()
        closed = {name: until for name, until in windows.items()
                  if not name.startswith("backoff:") and parse(until) > t}
        if refused and parse(refused) > t:
            closed["credit"] = refused
        out = {"open": not closed, "closed": closed}
        if route == "credits":
            v = credits_open(self.policy, spent)
            out.update({"spent_usd": round(spent, 4), "cycle": cycle, "credit_margin_ok": v.allowed})
            if not v.allowed:
                out["open"] = False
        return out

    def route_limit(self, caller: str, args: dict) -> dict:
        """A limit error: close that window until its reset. With no reset
        reported, back off 60 seconds doubling to 4 hours. The route opens only
        when every closed window has reset (06 section 4.1)."""
        route = args.get("route")
        if route not in {r["id"] for r in self.policy.data["routes"]}:
            raise Refused(f"{route} is not one of the four routes")
        window = str(args.get("window") or "default")
        if window.startswith("backoff:"):
            raise Refused("that is not a window name")
        with self._tx():
            windows, _, _, _ = self._route_row(route)
            reset = args.get("reset_at")
            if reset:
                until = parse(reset)
            else:
                b = self.rules["route_backoff_seconds"]
                prev = windows.get(f"backoff:{window}")
                step = min(int(prev) * 2, b["max"]) if prev else b["first"]
                windows[f"backoff:{window}"] = str(step)
                until = self.clock() + timedelta(seconds=step)
            windows[window] = iso(until)
            self.db.execute("UPDATE routes SET windows=? WHERE id=?", (json.dumps(windows), route))
            self._audit(caller, "route_limit", {"route": route, "window": window, "until": iso(until)})
        return self.route_state(route)

    def route_ok(self, caller: str, args: dict) -> dict:
        """A turn on this route answered: its backoff starts over."""
        route = args.get("route")
        with self._tx():
            windows, _, _, _ = self._route_row(route)
            windows = {k: v for k, v in windows.items() if not k.startswith("backoff:")}
            self.db.execute("UPDATE routes SET windows=? WHERE id=?", (json.dumps(windows), route))
        return self.route_state(route)

    def credit_spend(self, caller: str, args: dict) -> dict:
        usd = float(args.get("usd") or 0)
        if usd < 0:
            raise Refused("spend is never negative")
        with self._tx():
            self._route_row("credits")
            self.db.execute("UPDATE routes SET spent_usd = spent_usd + ? WHERE id='credits'", (usd,))
        return self.route_state("credits")

    def credit_refused(self, caller: str, args: dict) -> dict:
        """Anthropic refused for lack of credit: route 2 shuts until the next
        credit date. Route 1 is untouched (the two limits never share a counter)."""
        with self._tx():
            self._route_row("credits")
            nxt = self._next_credit_date()
            self.db.execute("UPDATE routes SET refused_until=? WHERE id='credits'", (iso(nxt),))
        return self.route_state("credits")

    def route_admit(self, caller: str, args: dict) -> dict:
        """The admission proxy's question: may this Bot's current turn use this
        route now? Bot from the proxy's token map, never from the request body."""
        bot = _bot(self.policy, args)
        route = args.get("route")
        if route not in ("credits", "qwen"):
            raise Refused(f"the proxy carries routes 2 and 4 only, not {route}")
        if route not in proxy_ready_in(self.policy):
            raise Refused(f"route {route} is not ready (policy.yaml admission_proxy.ready); a PR sets it once "
                          "its key is in the proxy's file and the proxy's tests passed on the VM")
        turn = self.active(bot)
        if turn is None:
            raise Refused(f"{bot} has no admitted turn; a turn with no ticket never reaches a route")
        v = route_allowed(self.policy, bot, route, turn["risk"])
        if not v.allowed:
            raise Refused(v.reason)
        state = self.route_state(route)
        if not state["open"]:
            # Closed is a wait, not a refusal: the proxy answers it as a limit
            # with the time the route opens again (every window reset).
            until = max(state["closed"].values()) if state["closed"] else None
            if until is None and route == "credits":
                until = iso(self._next_credit_date())
            return {"admitted": False, "wait": True, "until": until,
                    "reason": f"route {route} is closed until {until}"}
        return {"admitted": True, "ticket": turn["ticket"], "risk": turn["risk"]}

    def route_takes(self, caller: str, args: dict) -> dict:
        """What route_admit would answer this Bot now, as a yes or no. The
        turn gate asks before Hermes switches to a route behind the proxy: a
        Bot's chain is the same for every turn, and the credits take only its
        low-risk ones. 20 to 22 Dec 2026: Bramble's turns switched to the
        credits and were refused 148 times, all of them high risk (#318)."""
        try:
            got = self.route_admit(caller, args)
        except Refused as e:
            return {"takes": False, "reason": str(e)}
        return {"takes": bool(got["admitted"]), "reason": got.get("reason") or ""}

    # Leases, with fencing generations

    def lease_acquire(self, caller: str, args: dict) -> dict:
        name, holder = str(args.get("name") or ""), str(args.get("holder") or "")
        ttl = int(args.get("ttl_seconds") or 600)
        if not name or not holder:
            raise Refused("a lease names itself and its holder")
        with self._tx():
            t = self.clock()
            row = self.db.execute("SELECT holder, expires_at FROM leases WHERE name=?", (name,)).fetchone()
            if row and parse(row[1]) > t and row[0] != holder:
                raise Refused(f"{name} is held by {row[0]} until {row[1]}")
            gen_row = self.db.execute("SELECT generation FROM lease_generations WHERE name=?", (name,)).fetchone()
            gen = (gen_row[0] if gen_row else 0) + 1
            self.db.execute("INSERT INTO lease_generations(name, generation) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET generation=excluded.generation", (name, gen))
            self.db.execute("INSERT INTO leases(name, holder, generation, acquired_at, expires_at) VALUES(?,?,?,?,?) "
                            "ON CONFLICT(name) DO UPDATE SET holder=excluded.holder, generation=excluded.generation, "
                            "acquired_at=excluded.acquired_at, expires_at=excluded.expires_at",
                            (name, holder, gen, iso(t), iso(t + timedelta(seconds=ttl))))
        return {"name": name, "generation": gen}

    def lease_release(self, caller: str, args: dict) -> dict:
        with self._tx():
            n = self.db.execute("DELETE FROM leases WHERE name=? AND holder=? AND generation=?",
                                (args.get("name"), args.get("holder"), args.get("generation"))).rowcount
        return {"released": bool(n)}

    # The Dev ledger (04 section 6.6)

    def ledger_event(self, caller: str, args: dict) -> dict:
        repo, issue, event = args.get("repo"), args.get("issue"), args.get("event")
        if event not in LEDGER_EVENTS:
            raise Refused(f"{event} is not a ledger event")
        if not isinstance(issue, int) or issue <= 0 or not repo:
            raise Refused("a ledger event names the repo and the issue number")
        with self._tx():
            try:
                self.db.execute("INSERT INTO ledger(repo, issue, event, release, at, note) VALUES(?,?,?,?,?,?)",
                                (repo, issue, event, str(args.get("release") or ""), iso(self.clock()), str(args.get("note") or "")))
                added = True
            except sqlite3.IntegrityError:
                added = False  # a duplicate webhook or a follow-up PR never counts twice
            self._audit(caller, "ledger_event", {"repo": repo, "issue": issue, "event": event, "added": added})
        return {"added": added, "pending": self.ledger_pending()}

    def ledger_pending(self) -> list[dict]:
        """Distinct issues eligible and not yet used by a verified Dev release,
        reverted or superseded."""
        rows = self.db.execute("SELECT repo, issue, event FROM ledger ORDER BY id").fetchall()
        state: dict[tuple, set] = {}
        for repo, issue, event in rows:
            state.setdefault((repo, issue), set()).add(event)
        out = []
        for (repo, issue), events in state.items():
            if "eligible" in events and not events & {"Dev_verified", "counter_consumed", "reverted", "superseded"}:
                out.append({"repo": repo, "issue": issue})
        return out

    # The socket's ops: (handler, who may call it)

    def ops(self) -> dict:
        u = self.policy.data["brokers"]["users"]
        gw, git, files, proxy, core = u["gateway"], u["git"], u["files"], u["proxy"], u["decide"]
        table = {
            "admit": (self.admit, {gw, files}),
            "touch": (self.touch, {gw, files}),
            "finish": (self.finish, {gw, files}),
            "release_turns": (self.release_turns, {"root"}),
            "hold_turns": (self.hold_turns, {"root"}),
            "turns_running": (self.turns_running, {"root"}),
            "end_hold": (self.end_hold, {"root"}),
            # The decision core asks for Patrick's switches in the app, only on his own signed-in
            # tap (thornswood_decisions/bot_switch.py). The gateway's user, every Bot's, never may.
            "bots_off": (self.bots_off, {core, "root"}),
            "bots_on": (self.bots_on, {core, "root"}),
            "bots_switched": (self.bots_switched, {gw, git, core, "root"}),
            "set_task_risk": (self.set_task_risk, {gw}),
            "status": (self.status, {gw, git, files, proxy, "root"}),
            "op_begin": (self.op_begin, {git}),
            "op_finish": (self.op_finish, {git}),
            "op_reconcile": (self.op_reconcile, {git}),
            "ops_restarted": (self.ops_restarted, {git}),
            "decision_check": (self.decision_check, {git}),
            "decision_use": (self.decision_use, {git}),
            "decision_record": (self.decision_record, {"root"}),
            "decision_import": (self.decision_import, {git}),
            "decision_carry": (self.decision_carry, {git}),
            "mark_restored": (self.mark_restored, {"root"}),
            "limits_record": (self.limits_record, {"root"}),
            "route_limit": (self.route_limit, {gw, proxy}),
            "route_ok": (self.route_ok, {gw, proxy}),
            "route_admit": (self.route_admit, {proxy}),
            "route_takes": (self.route_takes, {gw}),
            "credit_spend": (self.credit_spend, {proxy}),
            "credit_refused": (self.credit_refused, {proxy}),
            "lease_acquire": (self.lease_acquire, {proxy, git, files}),
            "lease_release": (self.lease_release, {proxy, git, files}),
            "ledger_event": (self.ledger_event, {git}),
            "ledger_pending": (lambda c, a: self.ledger_pending(), {gw, git, "root"}),
            "owe_wake": (self.owe_wake, {gw}),
            "wake_due": (self.wake_due, {gw}),
            "wake_paid": (self.wake_paid, {gw}),
            "turn_room": (self.turn_room, {gw}),
            "bot_turns": (self.bot_turns, {gw, "root"}),
            "bot_models": (self.bot_models, {gw}),
        }
        return {name: (self._one_at_a_time(handler), users) for name, (handler, users) in table.items()}

    def _one_at_a_time(self, handler):
        """Every op holds the store's lock, reads as well as writes. The socket
        answers each caller on a thread of its own, and they share one SQLite
        connection: two threads running the same statement on one connection
        share sqlite3's cached statement and misread rows (1 Nov: a flag read
        as off 1 time in 40,000, with "bad parameter or other API misuse").
        Every op is a few quick statements, so one at a time costs nothing."""
        def run(caller, args):
            with self.lock:
                return handler(caller, args)
        return run


class _Tx:
    def __init__(self, svc: PolicyService):
        self.svc = svc

    def __enter__(self):
        self.svc.lock.acquire()
        self.svc.db.execute("BEGIN IMMEDIATE")
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            self.svc.db.execute("ROLLBACK" if exc_type else "COMMIT")
        finally:
            self.svc.lock.release()
        return False


def _bot(policy: Policy, args: dict) -> str:
    bot = args.get("bot")
    if not isinstance(bot, str) or not policy.is_bot(bot):
        raise Refused(f"{bot!r} is not one of the six Bots")
    return bot

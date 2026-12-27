"""Bramble's records of its own automatic sweeps end after a number of days.

Every GitHub wake and every run of a scheduled job makes a Hermes session of
its own: the prompt, each tool answer and Bramble's words, kept in the
profile's state.db for ever. By 27 Dec 2026 they were 3.7 GB of its 4.9, no
person had written in one, and each nightly backup copied all of it again,
which is what filled the VM's disk towards the floor that stops every Bot
(TWHermesAgents #324). policy.yaml `sweep_records` names the sources and the
days.

The owed-wake check calls clear() when it has nothing to wake Bramble for.
Hermes does the deleting: its running gateway owns the store and carries out
`session.prune`, what `hermes sessions prune` asks for, which leaves a session
that is pinned, unended or still working. A chat with a person is never one of
these sources. The records go oldest first, one source at a time, and a check
starts no further call once SECONDS have passed. Hermes deletes what one call
names in a single transaction, and no turn can write its messages while that
runs, so a call holds about MESSAGES of them, 4 ms each. A call costs 6 to 12
seconds before it deletes anything (it reads every stored policy and, for
pictures, every message), so a quiet stretch goes with the next records and
not in a call of its own. Once a source has caught up it is looked at again a
day later.

The freed pages are used again by new records, so the file stops growing; it
does not shrink. The nightly backup copies no freed page (backup.compact).
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Callable

from .worker_slot import load, save

STATE_FILE = ("local", "thornswood-hermes", "sweep-records.json")
DAY = 86400.0
MESSAGES = 1500
SECONDS = 60


def _next(home: Path, source: str, after: float, end: float) -> float:
    """Where the next call's records end: the sessions begun from a time on that hold MESSAGES between them, or
    every one up to `end`. One still in use past that point stays for a later call, which has no start of its own."""
    con = sqlite3.connect(f"file:{home / 'state.db'}?mode=ro", uri=True, timeout=5)
    try:
        held = 0
        for begun, count in con.execute(
                "SELECT s.started_at, (SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id) FROM sessions s "
                "WHERE s.source = ? AND s.started_at >= ? AND s.started_at < ? ORDER BY s.started_at",
                (source, after, end)):
            if held and held + count > MESSAGES and begun > after:
                return begun
            held += count
        return end
    finally:
        con.close()


def _prune(home: Path, source: str, before: float) -> int:
    """Have the running gateway delete the profile's ended sessions of one source last active before a time."""
    from hermes_cli.gateway_runtime import discover_gateway_endpoint
    from hermes_cli.sessions_owner import owner_prune
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    token = set_hermes_home_override(str(home))
    try:
        found = discover_gateway_endpoint(home.resolve())
        if found.state != "ready":
            raise RuntimeError(f"the gateway is {found.state}")
        return int(owner_prune(found.endpoint, filters={"source": source, "last_active_before": before,
                                                        "archived": None, "include_pinned": False})["deleted"])
    finally:
        reset_hermes_home_override(token)


def clear(home: Path, policy: dict, now: float, prune: Callable[[Path, str, float], int] = _prune,
          clock: Callable[[], float] = time.monotonic) -> str | None:
    """Delete records past their days for about SECONDS. A line for the log, or None when nothing is due.
    Raises what Hermes raised; the same records are asked for again at the next check."""
    rule = policy["sweep_records"]
    end, until = now - rule["keep_days"] * DAY, clock() + SECONDS
    path = home.joinpath(*STATE_FILE)
    done = load(path).get("done") or {}
    due = [s for s in rule["sources"] if end - done.get(s, 0.0) >= DAY]
    gone = dict.fromkeys(due, 0)
    for source in due:
        while done.get(source, 0.0) < end and clock() < until:
            to = _next(home, source, done.get(source, 0.0), end)
            gone[source] += prune(home, source, to)
            done[source] = to
            save(path, {"done": done, "at": now})
    if not due:
        return None
    left = [s for s in due if done.get(s, 0.0) < end]
    return (f"sweep records over {rule['keep_days']} days old: {', '.join(f'{n} {s}' for s, n in gone.items())} deleted"
            + (f"; more {' and '.join(left)} ones to go" if left else ""))

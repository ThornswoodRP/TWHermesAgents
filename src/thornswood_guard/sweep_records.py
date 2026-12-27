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
these sources. One day's records go at each check, oldest first, an hour's
worth at a time: Hermes deletes what one call names in a single transaction,
and no turn can write its messages while that runs. Once it has caught up it
looks again a day later.

The freed pages are used again by new records, so the file stops growing; it
does not shrink. The nightly backup copies no freed page (backup.compact).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Callable

from .worker_slot import load, save

STATE_FILE = ("local", "thornswood-hermes", "sweep-records.json")
DAY = 86400.0
HOURS = 24  # one call for each hour of the day's records


def _oldest(home: Path, sources: list[str]) -> float | None:
    con = sqlite3.connect(f"file:{home / 'state.db'}?mode=ro", uri=True, timeout=5)
    try:
        marks = ",".join("?" * len(sources))
        return con.execute(f"SELECT MIN(started_at) FROM sessions WHERE source IN ({marks})", sources).fetchone()[0]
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


def clear(home: Path, policy: dict, now: float, prune: Callable[[Path, str, float], int] = _prune) -> str | None:
    """Delete the next day's worth of records past their days. A line for the log, or None when nothing is due.
    Raises what Hermes raised; the same day is asked for again at the next check."""
    rule = policy["sweep_records"]
    sources, end = list(rule["sources"]), now - rule["keep_days"] * DAY
    path = home.joinpath(*STATE_FILE)
    state = load(path)
    done = state.get("to")
    if done is None:
        done = _oldest(home, sources)
        if done is None:
            return None
    to = min(end, float(done) + DAY)
    # Caught up: the next look is once another whole day is past its days.
    if to <= float(done) or (to == end and state.get("to") is not None and end - float(done) < DAY):
        return None
    gone, step = dict.fromkeys(sources, 0), (to - float(done)) / HOURS
    for hour in range(1, HOURS + 1):
        upto = to if hour == HOURS else float(done) + hour * step
        for source in sources:
            gone[source] += prune(home, source, upto)
    save(path, {"to": to, "at": now})
    left = max(0.0, end - to) / DAY
    return (f"sweep records over {rule['keep_days']} days old: "
            f"{', '.join(f'{n} {s}' for s, n in gone.items())} deleted"
            + (f", {left:.0f} more day(s) of them to go" if left >= 1 else ""))

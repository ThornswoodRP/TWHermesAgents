"""tw-held: every two minutes, as root from tw-held.timer, tw-git reads each
repo's held pull requests and queues the green ones Patrick said yes to,
without waiting for a turn of Bramble's.

tw_git held needs no model: it reads GitHub and the decision core, writes the
note on each pull request and puts an authorized green head in the merge
queue. Until 29 Dec 2026 only Bramble's own sweeps called it, and a sweep is
a model turn: one at a time, and none while the VM is over its swap or load
limit. That day a compile held the VM over both from 18:46:32 UTC, so
Thornswood #11057, green at 18:45:32, 42 seconds after the last read, sat out
of the queue until somebody put it in by hand at 19:07 (TWHermesAgents #296).

Every rule stays in tw-git: this only asks. A repo's reads run one at a time
there, so one of Bramble's sweeps that asks meanwhile gets the next one.
Nothing runs while Patrick has Bramble turned off.
"""

from __future__ import annotations

import sys

from thornswood_guard.policy import Policy

from . import wire

REPOS = ("app", "fork", "ops")


def held(policy: Policy, call=wire.call, say=print) -> int:
    socks = policy.data["brokers"]["sockets"]
    router = policy.data["wake"]["app"]
    try:
        off = call(socks["policy"]["path"], "bot_turns", {}, timeout=15)["bots"][router].get("off")
    except (wire.Refused, OSError, KeyError) as e:
        say(f"FAIL could not read whether {router} is on ({e}); nothing was queued")
        return 1
    if off:
        say(f"{off}, so nothing is queued")
        return 0
    status = 0
    for repo in (policy.data["repos"][r] for r in REPOS):
        try:
            got = call(socks["git"]["path"], "held", {"bot": router, "repo": repo}, timeout=600)
        except (wire.Refused, OSError) as e:
            say(f"FAIL {repo}: its held pull requests were not read ({e})")
            status = 1
            continue
        for h in got["held"]:
            queue = h.get("queue") or {}
            if queue.get("merge") and queue["queued"]:
                say(f"{repo}#{h['number']} is in the merge queue at {h['head'][:7]}")
            elif queue.get("why"):
                say(f"{repo}#{h['number']} at {h['head'][:7]} was not queued: {queue['why']}")
            if (h.get("card") or {}).get("opened"):
                say(f"{repo}#{h['number']} has a new Main card at {h['head'][:7]}")
            if h.get("taken_off"):
                say(f"{repo}#{h['number']}: {h['taken_off']}")
        for d in got.get("drafts_taken_off", []):
            say(f"{repo}#{d['number']}, a draft: {d['taken_off']}")
    return status


def main(argv: list[str]) -> int:
    return held(Policy.load())


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

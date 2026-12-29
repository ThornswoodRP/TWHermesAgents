"""tw-sweep: every hour, as root from tw-sweep.timer, the Bots' finished
trees go without waiting for a Bot turn.

tw-files identifies quiet, clean task trees. tw-git fetches each repo's
mirror and looks for current merge proof. tw-files checks the same tree and
head again before removal. The Bots' scratch, outside those trees, is
scratch.py's. This runs even when the disk floor stops Bot turns.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys
import time

from thornswood_guard.policy import Policy

from . import host, scratch, wire


APT_LISTS = Path("/var/lib/apt/lists")
APT_LOCKS = (str(APT_LISTS / "lock"), "/var/lib/dpkg/lock", "/var/lib/dpkg/lock-frontend",
             "/var/cache/apt/archives/lock")
# Clear regenerable package lists once the free margin is smaller than 256 MiB.
# Admission's floor is read from the policy and never changed here.
APT_MARGIN_GIB = 0.25
SHARE_SECONDS = 600


def apt_headroom(disk: Path, floor: float, say=print, *, preview=False) -> None:
    def measure() -> float:
        free = host.disk_free_gib(disk)
        relation = "above" if free >= floor else "below"
        say(f"fleet disk {disk}: {free:.2f} GiB free, {abs(free - floor):.2f} GiB {relation} the admission floor")
        return free

    free = measure()
    if preview or free >= floor + APT_MARGIN_GIB:
        return
    try:
        if APT_LISTS.resolve(strict=True) != APT_LISTS or APT_LISTS.stat().st_dev != disk.stat().st_dev:
            say("APT metadata cleanup skipped: the standard package lists are not on the fleet filesystem")
            return
        locks = subprocess.run(["/usr/bin/fuser", "-s", *APT_LOCKS], timeout=10, check=False)
        if locks.returncode != 1:
            say("APT metadata cleanup deferred: a package operation may own an APT or dpkg lock")
            return
        # APT holds the lists lock while cleaning. Suppress its separate
        # cache-file cleanup so the service writes only the package lists and
        # the downloaded packages.
        result = subprocess.run(["/usr/bin/apt-get", "-o", f"Dir::State::lists={APT_LISTS}/",
                                 "-o", "Dir::Cache::pkgcache=", "-o", "Dir::Cache::srcpkgcache=", "distclean"],
                                timeout=60, check=False)
        if result.returncode:
            say(f"APT metadata cleanup returned exit {result.returncode}")
    except (OSError, subprocess.TimeoutExpired) as e:
        say(f"APT metadata cleanup unavailable ({type(e).__name__})")
    measure()


def sweep(policy: Policy, call=wire.call, say=print, *, preview=False) -> int:
    socks = policy.data["brokers"]["sockets"]
    try:
        local = call(socks["files"]["path"], "sweep_candidates", {}, timeout=600)
        lists = call(socks["git"]["path"], "branches", {"candidates": local["candidates"]}, timeout=600)
    except (wire.Refused, OSError, KeyError) as e:
        say(f"FAIL did not verify finished worktrees ({e}); no trees removed")
        return 1
    for repo, why in sorted((lists.get("failed") or {}).items()):
        say(f"FAIL {repo}: could not check some remote worktree evidence ({why})")
    try:
        turns = call(socks["policy"]["path"], "bot_turns", {}, timeout=15)["bots"]
        if set(turns) != set(policy.bots):
            raise wire.Refused("the policy broker did not report on every Bot lane")
        busy = sorted(bot for bot, row in turns.items() if row["running"])
        args = {"results": lists.get("results", []), "checked_at": lists.get("checked_at"),
                "busy": busy, "preview": preview}
        done = call(socks["files"]["path"], "sweep", args, timeout=600)
    except (wire.Refused, OSError, KeyError) as e:
        say(f"FAIL tw-files did not sweep ({e})")
        return 1
    removed = done.get("would_remove" if preview else "removed") or {}
    verb = "would remove" if preview else "removed"
    for bot, trees in sorted(removed.items()):
        say(f"{verb} {len(trees)} finished tree(s) of {bot}: {', '.join(trees)}")
    if not removed:
        say("no finished tree to remove")
    for reason, item in sorted((done.get("held") or {}).items()):
        say(f"kept {item['trees']} tree(s), about {item['approx_bytes'] / 2**20:.1f} MiB: {reason}")
    if done.get("shared_pack_bytes"):
        say(f"shared identical Git packs, reclaimed {done['shared_pack_bytes']} bytes")
    return 1 if lists.get("failed") else 0


def share_histories(policy: Policy, call=wire.call, say=print, clock=time.monotonic) -> int:
    """Put each tree that keeps a history of its own onto the pack its Bot's trees share, one tree a call.

    One takes about half a minute and the unit has twenty, so none is started after SHARE_SECONDS: the rest
    are the next hour's."""
    path, status, until = policy.data["brokers"]["sockets"]["files"]["path"], 0, clock() + SHARE_SECONDS
    for bot in policy.bots:
        for repo in ("app", "fork", "ops"):
            repo, skip = policy.data["repos"][repo], []
            while True:
                if clock() > until:
                    say("the trees left with a history of their own wait for the next sweep")
                    return status
                try:
                    done = call(path, "share_history", {"bot": bot, "repo": repo, "skip": skip}, timeout=600)
                except wire.Refused:
                    break  # this Bot has no trees of it
                except OSError as e:
                    say(f"FAIL tw-files did not share the histories ({e})")
                    return 1
                if not done.get("task"):
                    break
                skip.append(done["task"])
                if done.get("failed"):
                    say(f"FAIL {bot} {done['task']} keeps its own history ({done['failed']})")
                    status = 1
                else:
                    say(f"{bot} {done['task']} shares its history now: {done['before'] / 2**20:.0f} MiB of its own, "
                        f"now {done['after'] / 2**20:.0f}")
    return status


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Clean up finished Bot worktrees and check disk headroom.")
    parser.add_argument("--preview", action="store_true", help="Report worktree eligibility and disk headroom without cleaning.")
    preview = parser.parse_args(argv).preview
    policy = Policy.load()
    status = sweep(policy, preview=preview)
    status = scratch.sweep(policy, preview=preview) or status
    if not preview:
        status = share_histories(policy) or status
    disk = Path(policy.data["brokers"]["state"]["work"]).parent
    apt_headroom(disk, policy.data["admission"]["admit"]["srv_free_gb"], preview=preview)
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""tw-sweep: every hour, as root from tw-sweep.timer, the Bots' finished
trees go without waiting for a Bot turn.

tw-files identifies quiet, clean task trees. tw-git fetches each repo's
mirror and looks for current merge proof. tw-files checks the same tree and
head again before removal. This runs even when the disk floor stops Bot turns.
"""

from __future__ import annotations

import argparse
import sys

from thornswood_guard.policy import Policy

from . import wire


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


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Clean up finished Bot worktrees.")
    parser.add_argument("--preview", action="store_true", help="Report eligibility without deleting trees or sharing packs.")
    return sweep(Policy.load(), preview=parser.parse_args(argv).preview)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

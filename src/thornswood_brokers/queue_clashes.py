"""Which pull requests in a merge queue clash with one ahead of them.

GitHub says nothing about such an entry: it merges with the base branch on
its own, so its page shows no conflict, and the queue gives it no build until
GitHub drops it. On 22 Dec 2026 Thornswood #9841 sat that way behind #9021, and
#9934, #9969 and #9938 behind others, and none of their owners knew
(TWHermesAgents #337).

This applies the entries in the queue's order in a mirror, each as the queue
merges it, and names what an entry clashes with and in which files. An entry
that clashes is left out, as the queue leaves it out, and the next goes on
without it. Nothing is written to the mirror: what git makes on the way goes
to a folder of its own that is gone afterwards.
"""

from __future__ import annotations

import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

WHO = {f"GIT_{who}_{what}": value for who in ("AUTHOR", "COMMITTER")
       for what, value in (("NAME", "tw-git"), ("EMAIL", "tw-git@localhost"), ("DATE", "2026-01-01T00:00:00Z"))}


class ClashError(Exception):
    pass


def _merge(git: Callable[..., str], onto: str, head: str) -> tuple[str, list[str]]:
    """(the merged tree, the files that conflict) of head merged onto a commit."""
    lines = git("merge-tree", "--write-tree", "--name-only", "--no-messages", onto, head, ok=(0, 1)).splitlines()
    if not lines:
        raise ClashError(f"git merge-tree said nothing for {head[:12]}")
    return lines[0], sorted(set(lines[1:]))


def clashes(mirror: Path, base: str, entries: list[tuple[int, str]], method: str = "SQUASH",
            env: dict | None = None) -> dict[int, dict]:
    """{number: {"head", "files", "with"}} for each entry that cannot merge in
    its turn. entries are (number, head) in the queue's order. "with" is the
    numbers ahead of it that it clashes with, or [] when it clashes with the
    base branch as it is now."""
    with tempfile.TemporaryDirectory(prefix="tw-queue-") as made:
        run_env = {"PATH": "/usr/bin:/bin", **(env or {}), **WHO, "HOME": made, "GIT_CONFIG_NOSYSTEM": "1",
                   "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_OBJECT_DIRECTORY": made,
                   "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(mirror / "objects")}

        def git(*args: str, ok: tuple[int, ...] = (0,)) -> str:
            r = subprocess.run(["git", "-C", str(mirror), "-c", "core.quotePath=false", *args], capture_output=True,
                               text=True, encoding="utf-8", env=run_env)
            if r.returncode not in ok:
                raise ClashError(f"git {args[0]} failed: {(r.stderr or r.stdout).strip()[-300:]}")
            return r.stdout.strip()

        def land(onto: str, tree: str, head: str) -> str:
            parents = ["-p", onto] + (["-p", head] if method == "MERGE" else [])
            return git("commit-tree", tree, *parents, "-m", "queued")

        start = tip = git("rev-parse", "--verify", f"{base}^{{commit}}")
        ahead: list[tuple[int, str, set[str]]] = []
        out: dict[int, dict] = {}
        for number, head in entries:
            tree, files = _merge(git, tip, head)
            if not files:
                now = land(tip, tree, head)
                ahead.append((number, head, set(git("diff", "--name-only", "--no-renames", tip, now).splitlines())))
                tip = now
                continue
            alone, on_base = _merge(git, start, head)
            if on_base:
                out[number] = {"head": head, "files": on_base, "with": []}
                continue
            # Only those that touched a file it clashes in can be at fault, and
            # of those the ones it clashes with when they alone went first.
            near = [(n, h) for n, h, touched in ahead if touched & set(files)]
            fault = [n for n, h in near if _merge(git, land(start, _merge(git, start, h)[0], h), head)[1]]
            out[number] = {"head": head, "files": files, "with": fault or [n for n, _ in near] or [n for n, _, _ in ahead]}
        return out

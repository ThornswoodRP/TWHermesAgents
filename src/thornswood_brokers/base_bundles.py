"""The bundles that carry a repo's base branch from tw-git to tw-files, in
spool/in/<bot>: their names, and which of them stay. tw-git makes them
(git_service.py _base_bundle), tw-files reads them (files_service.py
_take_base)."""

from __future__ import annotations

import os
import re
from pathlib import Path

BASE_BUNDLE = re.compile(r"(?P<line>[A-Za-z0-9._-]+?)-(?:on-(?P<start>[0-9a-f]{12})-)?[0-9a-f]{12}\.bundle")

# The commits since a repo's start (GitService._start) may take this much in a
# base bundle; past it the start moves up to today.
START_MOVES_AT = 50 * 1024 * 1024


def start_bundle(name: str) -> str | None:
    """The bundle that must be in a tree before this base bundle: the history up to the start it is built
    on, its commit's first 12 characters in both names. None for a bundle that is whole by itself."""
    m = BASE_BUNDLE.fullmatch(name)
    return f"{m['line']}-{m['start']}.bundle" if m and m["start"] else None


def prune_base_bundles(folder: Path, *, current: str | None = None, half_made: bool = False) -> list[str]:
    """A Bot's spool/in keeps only its newest base bundle for each repo and
    base, with the start it is built on, and no bundle a crash left half made. A base bundle is read once,
    by the checkout that starts a tree from it, and a newer base replaces
    it; until 11 Nov 2026 none was ever deleted, 16 GB of them filled the
    VM's disk past the fleet queue's floor and no Bot turn was admitted.
    current is the bundle just handed out, which is its line's newest;
    without it the newest file of each line stays. half_made is for tw-git's
    start only, when no bundle is being written."""
    newest: dict[str, tuple[float, str]] = {}
    gone: list[str] = []
    with os.scandir(folder) as it:
        entries = [e for e in it if e.is_file(follow_symlinks=False)]
    for e in entries:
        if e.name.startswith(".") and e.name.endswith(".bundle.tmp"):
            continue
        m = BASE_BUNDLE.fullmatch(e.name)
        if not m:
            continue
        when = e.stat(follow_symlinks=False).st_mtime
        if m["line"] not in newest or (when, e.name) > newest[m["line"]]:
            newest[m["line"]] = (when, e.name)
    if current and BASE_BUNDLE.fullmatch(current):
        newest[BASE_BUNDLE.fullmatch(current)["line"]] = (float("inf"), current)
    keep = {name for _, name in newest.values()}
    keep |= {start_bundle(name) for name in keep}
    for e in entries:
        stale_tmp = half_made and e.name.startswith(".") and e.name.endswith(".bundle.tmp")
        if stale_tmp or (BASE_BUNDLE.fullmatch(e.name) and e.name not in keep):
            os.unlink(folder / e.name)
            gone.append(e.name)
    return gone

"""Whether a pull request still makes the change to a file that Patrick passed.

Patrick's yes is for what a pull request changes, not for what main changed in
the same file meanwhile. Two blobs tell a file's whole text apart, so once
main touches a file the pull request changes too, both the text it starts from
and the text it ends at are new, though not a line of the pull request's own
is. This compares the pull request's own lines instead.

same_change(a0, a1, b0, b1): a0 is the file at the merge base Patrick's yes was
given on, a1 at the head he authorized, b0 at the new merge base and b1 at the
new head. It is True only when b1 is, byte for byte, b0 with the same edits
a0 -> a1 made to it: the same lines out, the same lines in, in the same order,
each at the place it had. Every byte of b1 is accounted for as main's or as one
he passed, so nothing else can ride along. The one freedom is where main and
the pull request both put lines at the same spot: git calls that a conflict,
and keeping both is the same change whichever comes first.

Anything else is another change and owes its own card: a line of the pull
request's edited, dropped or added, a line it takes out that main has edited
or taken out too, or text that is not where it was.
"""

from __future__ import annotations

import re
from collections.abc import Callable

# (first old line, end, first new line, end), counted from 0, end not included.
Edit = tuple[int, int, int, int]

HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


def lines(text: bytes) -> list[bytes]:
    """The text cut after each newline and nowhere else, so joining the pieces
    gives it back (bytes.splitlines also cuts at a lone carriage return)."""
    out = text.split(b"\n")
    return [x + b"\n" for x in out[:-1]] + ([out[-1]] if out[-1] else [])


def edits(diff: bytes, old: list[bytes], new: list[bytes]) -> list[Edit] | None:
    """The edits of a git diff with no context lines, or None when they do not
    turn old into new exactly, which is never taken on trust."""
    out = []
    for m in HUNK.finditer(diff):
        o, on, n, nn = (int(x) if x is not None else 1 for x in m.groups())
        # git counts lines from 1, and names the line before an empty side.
        o, n = (o - 1 if on else o), (n - 1 if nn else n)
        out.append((o, o + on, n, n + nn))
    made, at = [], 0
    for o, oe, n, ne in out:
        if o < at:
            return None
        made += old[at:o] + new[n:ne]
        at = oe
    return out if made + old[at:] == new else None


def same_change(a0: bytes, a1: bytes, b0: bytes, b1: bytes,
                diff: Callable[[bytes, bytes], bytes]) -> bool:
    """diff(old, new) is git's own diff of two texts with no context lines."""
    was, passed, base, head = lines(a0), lines(a1), lines(b0), lines(b1)
    own = edits(diff(a0, a1), was, passed)
    mains = edits(diff(a0, b0), was, base)
    if own is None or mains is None:
        return False
    # Walk the old base once, taking each side's edits in order, and read the
    # text they make off the new head as it goes.
    at = here = 0  # the next line of the old base, and of the new head
    i = j = 0

    def take(want: list[bytes]) -> bool:
        nonlocal here
        if head[here:here + len(want)] != want:
            return False
        here += len(want)
        return True

    while i < len(own) or j < len(mains):
        mine = own[i] if i < len(own) else None
        theirs = mains[j] if j < len(mains) else None
        start = min(e[0] for e in (mine, theirs) if e)
        if not take(was[at:start]):
            return False
        at = start
        if mine and theirs and mine[0] == theirs[0] == start:
            ours, main = passed[mine[2]:mine[3]], base[theirs[2]:theirs[3]]
            if mine[1] > start and theirs[1] > start:
                return False  # both change the same line
            if mine[1] == theirs[1]:
                # Both only add lines here: side by side, in either order.
                kept = take(main + ours) or take(ours + main)
            else:
                # One adds lines before a line the other changes.
                kept = take(main + ours) if mine[1] > start else take(ours + main)
            if not kept:
                return False
            at = max(mine[1], theirs[1])
            i, j = i + 1, j + 1
        elif mine and mine[0] == start:
            if not take(passed[mine[2]:mine[3]]):
                return False
            at, i = mine[1], i + 1
        else:
            if not take(base[theirs[2]:theirs[3]]):
                return False
            at, j = theirs[1], j + 1
        # An edit that starts before the last one ended touches the same lines.
        if (i < len(own) and own[i][0] < at) or (j < len(mains) and mains[j][0] < at):
            return False
    return take(was[at:]) and here == len(head)

"""The Bots' scratch: what tw-sweep clears from the /workspace of a Bot's own container, every hour.

A Bot clones, unpacks and compiles there, in a folder it names for the issue (w8190, review-10859). Its real
work goes through tw-files, so nothing there is needed once the issue is done, and until 29 Dec 2026 nothing
ever cleared it: Hermes refuses a Bot's own `rm -r` in a turn no person watches (19 of 20 in two weeks), and
the sweep read only /srv/tw/work. The six folders held 20.5 GB that day, 5.4 of it a day old, and the disk was
1.9 GB over the floor that stops every Bot's turn (TWHermesAgents #363).

Two things go, both only when no process has them open and nothing read or wrote them for `unused_days`:

- a folder whose every issue number is closed with no open pull request, when GitHub holds the exact content of
  each file in it (or the file is compiled code) and each commit its git clones made. One note, change or commit
  GitHub does not have keeps the whole folder.
- compiled objects in any other folder, which the next compile makes again. None inside a git clone.

The sweep says how much stays, and why. A Bot with a running turn is left alone until the next hour.

The files are a Bot's, so nothing in them is trusted: root opens each by its folder's descriptor and follows
no link, runs no git on them (a clone's config can name programs to run) and reads refs as plain text. A file
is deleted only while it is still the one that was read.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from thornswood_guard.policy import Policy

from . import wire

DAY = 86400.0
# An issue or pull request of Thornswood in a folder's name. A longer run of digits is a run's id.
NUMBER = re.compile(r"(?<!\d)\d{4,5}(?!\d)")
SHA = re.compile(rb"(?<![0-9a-f])[0-9a-f]{40}(?![0-9a-f])")
ZERO = "0" * 40
OBJECTS = (".o", ".a", ".obj", ".lib", ".gch", ".pch")
# One request to tw-git stays well under wire.MAX_LINE.
ASK_AT_ONCE = 50_000
# The files of a git folder that name commits of the clone's own, not what it fetched.
OWN_REFS = re.compile(r"^(worktrees/[^/]+/)?(HEAD|ORIG_HEAD|MERGE_HEAD|CHERRY_PICK_HEAD|REVERT_HEAD"
                      r"|refs/(?!remotes/|tags/).+|logs/(HEAD|refs/(?!remotes/|tags/).+))$")


@dataclass
class File:
    path: str
    st: os.stat_result

    @property
    def used(self) -> float:
        """When it was last read, written or put there. An unpacked file keeps its archive's date as mtime."""
        return max(self.st.st_atime, self.st.st_mtime, self.st.st_ctime)

    @property
    def size(self) -> int:
        return self.st.st_blocks * 512

    def same(self, st: os.stat_result) -> bool:
        return (self.st.st_dev, self.st.st_ino, self.st.st_size, self.st.st_mtime_ns, self.st.st_ctime_ns) == \
               (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


@dataclass
class Folder:
    bot: str
    name: str
    files: list[File]
    dirs: list[str]
    numbers: list[int]
    used: float
    go: list[File] = field(default_factory=list)


def compiled(head: bytes, name: str) -> str | None:
    """"object" for a compiler's output that a link reads, "program" for other compiled code, else None."""
    if head[:4] == b"\x7fELF":
        order = "big" if head[5:6] == b"\x02" else "little"
        return "object" if int.from_bytes(head[16:18], order) == 1 else "program"
    if head[:8] in (b"!<arch>\n", b"!<thin>\n") and name.endswith((".a", ".lib")):
        return "object"
    if name.endswith(".obj") and head[:2] in (b"\x64\x86", b"\x4c\x01"):
        return "object"
    if head[:4] in (b"gpch", b"CPCH") and name.endswith((".gch", ".pch")):
        return "object"
    if head[:2] == b"MZ" or head[:4] == b"\0asm":
        return "program"
    return "program" if name.endswith(".pyc") and head[2:4] == b"\r\n" else None


class Box:
    """One Bot's /workspace on the host, read and cleared by descriptor."""

    def __init__(self, bot: str, root: Path):
        self.bot, self.root = bot, root
        self.fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.dev = os.fstat(self.fd).st_dev

    def close(self) -> None:
        os.close(self.fd)

    def _dir(self, parts: list[str]) -> int:
        fd = os.dup(self.fd)
        for part in parts:
            try:
                deeper = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            finally:
                os.close(fd)
            fd = deeper
        return fd

    def _open(self, path: str) -> int:
        """A plain file by its path from /workspace, no part of it a link, its read left off its record."""
        *parts, name = path.split("/")
        folder = self._dir(parts)
        try:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            try:
                fd = os.open(name, flags | os.O_NOATIME, dir_fd=folder)
            except PermissionError:  # not its owner and not root: only in the tests
                fd = os.open(name, flags, dir_fd=folder)
        finally:
            os.close(folder)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise OSError(f"{path} is not a file")
        return fd

    def text(self, path: str) -> bytes:
        with os.fdopen(self._open(path), "rb") as f:
            return f.read(16 * 2 ** 20)

    def exists(self, path: str) -> bool:
        *parts, name = path.split("/")
        try:
            folder = self._dir(parts)
        except OSError:
            return False
        try:
            os.stat(name, dir_fd=folder, follow_symlinks=False)
            return True
        except OSError:
            return False
        finally:
            os.close(folder)

    def folders(self) -> list[Folder]:
        out = []
        for name in sorted(os.listdir(self.fd)):
            if name == "lost+found":
                continue
            st = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
            files, dirs = [], []
            if stat.S_ISDIR(st.st_mode):
                for at, _, names, fd in os.fwalk(name, dir_fd=self.fd, follow_symlinks=False):
                    if os.fstat(fd).st_dev != self.dev:
                        raise OSError(f"{at} is on another filesystem")
                    dirs.append(at)
                    files += [File(f"{at}/{n}", os.stat(n, dir_fd=fd, follow_symlinks=False)) for n in names]
            else:
                files.append(File(name, st))
            used = max((f.used for f in files), default=st.st_mtime)
            out.append(Folder(self.bot, name, files, dirs, sorted({int(n) for n in NUMBER.findall(name)}), used))
        return out

    def blobs(self, path: str) -> tuple[set[str], str | None]:
        """The git blob ids a file's content may have on GitHub, as it is and with the line ends git stores, and
        whether it is compiled code."""
        with os.fdopen(self._open(path), "rb") as f:
            head = f.read(64)
            f.seek(0)
            h = hashlib.sha1(b"blob %d\0" % os.fstat(f.fileno()).st_size, usedforsecurity=False)
            crlf = False
            for chunk in iter(lambda: f.read(2 ** 20), b""):
                h.update(chunk)
                crlf = crlf or b"\r" in chunk
            ids = {h.hexdigest()}
            if crlf and os.fstat(f.fileno()).st_size <= 16 * 2 ** 20:
                f.seek(0)
                text = f.read().replace(b"\r\n", b"\n")
                ids.add(hashlib.sha1(b"blob %d\0" % len(text) + text, usedforsecurity=False).hexdigest())
        return ids, compiled(head, path)

    def remove(self, folder: Folder) -> int:
        """Delete the files the folder gives up, each only while it is the one that was read, and the folders
        that leaves empty. Returns the bytes given back."""
        go, freed = {f.path: f for f in folder.go}, 0
        if not folder.dirs:
            for f in folder.go:
                if f.same(os.stat(f.path, dir_fd=self.fd, follow_symlinks=False)):
                    os.unlink(f.path, dir_fd=self.fd)
                    freed += f.size
            return freed
        for at, dirs, names, fd in os.fwalk(folder.name, topdown=False, dir_fd=self.fd, follow_symlinks=False):
            for n in names:
                f = go.get(f"{at}/{n}")
                if f and f.same(os.stat(n, dir_fd=fd, follow_symlinks=False)):
                    os.unlink(n, dir_fd=fd)
                    freed += f.size
            if go:
                for n in dirs:
                    try:
                        os.rmdir(n, dir_fd=fd)
                    except OSError:
                        pass  # it still holds something, or is a link
        if go:
            try:
                os.rmdir(folder.name, dir_fd=self.fd)
            except OSError:
                pass
        return freed


def open_names(boxes: dict[str, Box], proc: Path = Path("/proc")) -> dict[str, set[str] | None]:
    """The top-level names of each Bot's /workspace that a process works in or holds open; None when one holds
    something there that this cannot name, so nothing of that Bot's goes."""
    by_dev = {b.dev: bot for bot, b in boxes.items()}
    out: dict[str, set[str] | None] = {bot: set() for bot in boxes}

    def note(dev: int, path: str) -> None:
        bot = by_dev.get(dev)
        if bot is None or out[bot] is None:
            return
        for root in ("/workspace", str(boxes[bot].root)):
            if path == root:
                return  # the container's own shell, waiting at the top
            if path.startswith(root + "/"):
                out[bot].add(path[len(root) + 1:].split("/")[0].removesuffix(" (deleted)"))
                return
        out[bot] = None

    for pid in (p for p in proc.iterdir() if p.name.isdigit()):
        links = [pid / "cwd", pid / "root", pid / "exe"]
        try:
            links += list((pid / "fd").iterdir())
        except OSError:
            pass
        for link in links:
            try:
                note(os.stat(link).st_dev, os.readlink(link))
            except OSError:
                continue  # it ended, or is a kernel thread
        try:
            maps = (pid / "maps").read_text(errors="surrogateescape")
        except OSError:
            continue
        for line in maps.splitlines():
            f = line.split(None, 5)
            if len(f) == 6 and f[5].startswith("/"):
                major, minor = (int(x, 16) for x in f[3].split(":"))
                note(os.makedev(major, minor), f[5])
    return out


def _git_folders(folder: Folder) -> list[str]:
    """Each git folder in it: a clone's .git, or a bare repository."""
    paths, dirs = {f.path for f in folder.files}, set(folder.dirs)
    return sorted(d for d in dirs if f"{d}/HEAD" in paths and {f"{d}/objects", f"{d}/refs"} <= dirs)


def _under(path: str, parents: list[str]) -> str | None:
    return next((p for p in parents if path == p or path.startswith(p + "/")), None)


def _published(call, path: str, ids: set[str]) -> set[str]:
    """Which of these objects GitHub holds, as tw-git's mirrors say, asked in lots."""
    lot, known = sorted(ids), set()
    for i in range(0, len(lot), ASK_AT_ONCE):
        known |= set(call(path, "published_objects", {"objects": lot[i:i + ASK_AT_ONCE]}, timeout=600)["published"])
    return known


def _own_commits(box: Box, folder: Folder, clone: str, git: list[str]) -> set[str] | None:
    """The commits a clone's own refs and logs name; None when another tree hangs on it, or one cannot be read."""
    found: set[str] = set()

    def read(path: str) -> None:
        found.update(s.decode() for s in SHA.findall(box.text(path)))

    def place(target: str) -> str | None:
        parts = target.split("/")
        return target[len("/workspace/"):] if target.startswith("/workspace/") and ".." not in parts else None

    try:
        for f in folder.files:
            if not f.path.startswith(clone + "/") or not stat.S_ISREG(f.st.st_mode):
                continue
            at = _under(f.path, git)
            if at is None:
                if f.path.endswith("/.git"):  # a linked tree, or a submodule, names its git folder here
                    line = box.text(f.path).decode(errors="replace").strip()
                    if not line.startswith("gitdir: /"):
                        continue  # a submodule's, inside this clone and read below
                    home = place(line.removeprefix("gitdir: "))
                    if home is None:
                        return None
                    read(f"{home}/HEAD")
                    if box.exists(f"{home}/logs/HEAD"):
                        read(f"{home}/logs/HEAD")
                continue
            inside = f.path[len(at) + 1:]
            if inside == "packed-refs":
                for line in box.text(f.path).splitlines():
                    if b" refs/" in line and b" refs/remotes/" not in line and b" refs/tags/" not in line:
                        found.update(s.decode() for s in SHA.findall(line))
            elif re.fullmatch(r"worktrees/[^/]+/gitdir", inside):
                tree = place(box.text(f.path).decode(errors="replace").strip())
                if tree is None or (box.exists(tree) and not tree.startswith(clone + "/")):
                    return None
            elif OWN_REFS.match(inside):
                read(f.path)
    except OSError:
        return None
    found.discard(ZERO)
    return found


def _finished(box: Box, folder: Folder, borrowed: set[str], published) -> str:
    """Put the whole folder in folder.go when GitHub holds all of it. Else returns what it holds that GitHub
    does not."""
    if folder.name in borrowed:
        return "a clone that another tree hangs on"
    git = _git_folders(folder)
    linked = {f.path for f in folder.files if f.path.endswith("/.git")}
    clones: list[str] = []
    for d in sorted({d if os.path.basename(d) != ".git" else os.path.dirname(d) for d in git}
                    | {os.path.dirname(p) for p in linked}):
        if _under(d, clones) is None:
            clones.append(d)
    commits: set[str] = set()
    for clone in clones:
        own = _own_commits(box, folder, clone, git)
        if own is None:
            return "a clone that another tree hangs on"
        commits |= own
    if commits and not commits <= published(commits):
        return "a commit GitHub does not have"
    ids = []
    for f in folder.files:
        if stat.S_ISREG(f.st.st_mode) and f.path not in linked and _under(f.path, git) is None:
            blobs, built = box.blobs(f.path)
            if not built:
                ids.append(blobs)
    known = published(set().union(*ids)) if ids else set()
    if not all(any_of & known for any_of in ids):
        return "a file GitHub does not have"
    folder.go = list(folder.files)
    return ""


def _compiled_objects(box: Box, folder: Folder, before: float) -> None:
    """Put in folder.go the compiled objects nothing used since `before`, outside any clone."""
    git = [os.path.dirname(f.path) for f in folder.files if f.path.endswith("/.git")] \
        + [os.path.dirname(d) if os.path.basename(d) == ".git" else d for d in _git_folders(folder)]
    for f in folder.files:
        if f.used < before and stat.S_ISREG(f.st.st_mode) and f.path.endswith(OBJECTS) and _under(f.path, git) is None:
            with os.fdopen(box._open(f.path), "rb") as opened:
                if compiled(opened.read(64), f.path) == "object":
                    folder.go.append(f)


def _borrowed(box: Box, folders: list[Folder]) -> set[str]:
    """The folders whose git objects a clone in another folder reads (git clone --shared or --reference)."""
    out = set()
    for folder in folders:
        for f in folder.files:
            if f.path.endswith("/objects/info/alternates"):
                for line in box.text(f.path).decode(errors="replace").splitlines():
                    top = line.removeprefix("/workspace/").split("/")[0] if line.startswith("/workspace/") else ""
                    if top != folder.name:
                        out.add(top)
    return out


def _reads_unrecorded(boxes: dict[str, Box], proc: Path) -> set[str]:
    """The Bots whose folder some process sees through a mount that does not record reads (noatime). A container
    keeps the mount options its folder had when it started."""
    by_dev = {f"{os.major(b.dev)}:{os.minor(b.dev)}": bot for bot, b in boxes.items()}
    out, seen = set(), set()
    for pid in (p for p in proc.iterdir() if p.name.isdigit()):
        try:
            space = os.readlink(pid / "ns" / "mnt")
            if space in seen:
                continue
            lines = (pid / "mountinfo").read_text(errors="surrogateescape").splitlines()
        except OSError:
            continue
        seen.add(space)
        out |= {by_dev[f[2]] for f in (line.split() for line in lines) if f[2] in by_dev and "noatime" in f[5].split(",")}
    return out


class Record:
    """What the sweep remembers beside the Bots' images: since when each Bot's reads are on record, and the
    finished folders it has read and must keep, so an unchanged one is not read again every hour."""

    def __init__(self, path: Path, preview: bool):
        self.path, self.preview = path, preview
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        self.since: dict[str, float] = data.get("reads_since", {})
        self.kept: dict[str, list] = data.get("kept", {})

    def save(self) -> None:
        if not self.preview:
            new = self.path.with_suffix(".new")
            new.write_text(json.dumps({"reads_since": self.since, "kept": self.kept}, indent=1), encoding="utf-8")
            new.replace(self.path)


def _mib(n: int) -> str:
    return f"{n / 2 ** 20:.1f} MiB"


def sweep(policy: Policy, call=wire.call, say=print, *, preview: bool = False, proc: Path = Path("/proc"),
          clock=time.time, mounted=os.path.ismount) -> int:
    """Clear each idle Bot's finished scratch and old compiled objects. 1 when something could not be read."""
    rule, socks = policy.data["tier_a_disk"], policy.data["brokers"]["sockets"]
    git, now = socks["git"]["path"], clock()
    before, status, boxes = now - rule["scratch_unused_days"] * DAY, 0, {}
    try:
        turns = call(socks["policy"]["path"], "bot_turns", {}, timeout=15)["bots"]
    except (wire.Refused, OSError, KeyError) as e:
        say(f"FAIL no Bot's scratch was read: whether its turn is running is not known ({e})")
        return 1

    def published(ids: set[str]) -> set[str]:
        return _published(call, git, ids)

    try:
        for bot in policy.bots:
            root = Path(rule["work_root"]) / bot
            if mounted(root):
                boxes[bot] = Box(bot, root)
            else:
                say(f"FAIL {root} is not mounted; {bot}'s scratch was not read")
                status = 1
        record = Record(Path(rule["images"]) / "scratch.json", preview)
        unrecorded = _reads_unrecorded(boxes, proc)
        for bot in boxes:
            if bot in unrecorded or bot not in record.since:
                record.since[bot] = now
        held = open_names(boxes, proc)
        found: dict[str, list[Folder]] = {}
        borrowed: dict[str, set[str]] = {}
        for bot, box in boxes.items():
            if turns.get(bot, {"running": True})["running"]:
                say(f"{bot}'s scratch waits: its turn is running")
            elif held[bot] is None:
                say(f"{bot}'s scratch waits: a process holds something there that has no name")
            elif record.since[bot] >= before:
                say(f"{bot}'s scratch waits: its reads are on record only since "
                    f"{time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(record.since[bot]))}")
            else:
                try:
                    every = box.folders()
                    borrowed[bot] = _borrowed(box, every)
                    found[bot] = [f for f in every if f.name not in held[bot]]
                except OSError as e:
                    say(f"FAIL {bot}'s scratch was not read ({e})")
                    status = 1
        numbers = sorted({n for fs in found.values() for f in fs if f.used < before for n in f.numbers})
        closed: set[int] = set()
        try:
            if numbers:
                closed = set(call(git, "closed_issues", {"numbers": numbers}, timeout=600)["closed"])
        except (wire.Refused, OSError, KeyError) as e:
            say(f"FAIL which issues are closed was not read ({e}); no finished scratch goes")
            status = 1
        kept: dict[str, list] = {k: v for k, v in record.kept.items() if k.split("/")[0] not in found}
        for bot, folders in found.items():
            gone, left, freed = [], defaultdict(list), 0
            for folder in folders:
                key, size = f"{bot}/{folder.name}", sum(f.size for f in folder.files)
                why = "in use in the last days" if folder.used >= before else \
                    "its issue is open" if folder.numbers else "names no issue"
                try:
                    if folder.used < before and folder.numbers and set(folder.numbers) <= closed:
                        was = record.kept.get(key)
                        same = bool(was) and was[:2] == [folder.used, len(folder.files)]
                        why = was[2] if same else _finished(boxes[bot], folder, borrowed[bot], published)
                        if why:
                            kept[key] = [folder.used, len(folder.files), why]
                    if not folder.go:
                        _compiled_objects(boxes[bot], folder, before)
                    give = sum(f.size for f in folder.go) if preview else boxes[bot].remove(folder)
                except (wire.Refused, OSError, KeyError) as e:
                    say(f"FAIL {bot}'s {folder.name} was not cleared ({e})")
                    status = 1
                    continue
                if folder.go:
                    gone.append(f"{folder.name} {_mib(give)}")
                    freed += give
                if size > give:
                    left[why or "changed while it was read"].append((size - give, folder.name))
            if gone:
                say(f"{'would clear' if preview else 'cleared'} {_mib(freed)} of {bot}'s scratch: {', '.join(gone)}")
            for why, items in sorted(left.items()):
                items.sort(reverse=True)
                names = ", ".join(f"{name} {_mib(size)}" for size, name in items[:8])
                more = f" and {len(items) - 8} more" if len(items) > 8 else ""
                say(f"kept {_mib(sum(s for s, _ in items))} of {bot}'s scratch, {why}: {names}{more}")
        record.kept = kept
        record.save()
    finally:
        for box in boxes.values():
            box.close()
    return status

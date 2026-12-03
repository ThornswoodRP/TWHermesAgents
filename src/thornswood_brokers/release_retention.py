"""Retire reproducible deployment checkouts after keeping their Git objects."""

import os
import re
import stat
from pathlib import Path, PurePosixPath

COMMIT = re.compile(r"[0-9a-f]{40}")
BYTECODE = re.compile(r"(.+)\.cpython-\d+(?:\.opt-[12])?\.pyc")
KEEP_SECONDS = 14 * 86400
KEEP_ROLLBACKS = 10


def candidates(root, current, protected, now):
    entries = []
    for path in root.iterdir():
        if COMMIT.fullmatch(path.name) and path != current:
            meta = path.lstat()
            if stat.S_ISDIR(meta.st_mode):
                entries.append((meta.st_mtime, path))
    entries.sort(reverse=True)
    return [path for modified, path in entries[KEEP_ROLLBACKS:]
            if path not in protected and modified < now - KEEP_SECONDS]


def _git_text(git, *args):
    result = git(*args)
    return result.stdout if result.returncode == 0 else None


def pristine_checkout(git, commit, root):
    """A generated copy has its exact detached head and no local changes."""
    if _git_text(git, "rev-parse", "HEAD") != commit + "\n":
        return False
    if git("symbolic-ref", "--quiet", "HEAD").returncode != 1:
        return False
    refs = _git_text(git, "for-each-ref", "--format=%(objectname) %(refname)")
    if refs != f"{commit} refs/remotes/origin/main\n":
        return False
    tracked = _git_text(git, "ls-files", "-v", "-z")
    if not tracked or any(not entry.startswith("H ") for entry in tracked.rstrip("\0").split("\0")):
        return False
    if _git_text(git, "status", "--porcelain=v1", "-z", "--untracked-files=no") != "":
        return False
    other = _git_text(git, "ls-files", "--others", "-z")
    if other is None:
        return False
    tracked_names = {entry[2:] for entry in tracked.rstrip("\0").split("\0")}
    for name in other.rstrip("\0").split("\0") if other else ():
        path = PurePosixPath(name)
        match = BYTECODE.fullmatch(path.name)
        cache = root / Path(name)
        if (path.parent.name != "__pycache__" or not match or not cache.is_file()
                or cache.is_symlink() or cache.parent.is_symlink()
                or (path.parent.parent / (match[1] + ".py")).as_posix() not in tracked_names):
            return False
    return True


def retain_commit(git, commit):
    """Check the mirror has the release and pin it independently of main."""
    if not COMMIT.fullmatch(commit) or git("merge-base", "--is-ancestor", commit, "refs/heads/main").returncode:
        return False
    ref = f"refs/thornswood/retained-releases/{commit}"
    if git("fsck", "--connectivity-only", "--no-dangling", "--no-reflogs", commit).returncode:
        return False
    return (git("update-ref", "--no-deref", ref, commit).returncode == 0
            and _git_text(git, "rev-parse", "--verify", ref) == commit + "\n")


def protected_paths(roots):
    """Protect mounted trees and old versions still referenced by a process."""
    prefixes = "|".join(re.escape(str(root)) for root in roots)
    pattern = re.compile(rf"({prefixes})/([0-9a-f]{{40}})(?=/|\s|\0|$)")
    protected = set()

    def include(value):
        for match in pattern.finditer(value):
            protected.add(Path(match[1]) / match[2])

    mount_table = Path("/proc/self/mountinfo").read_text()
    for line in mount_table.splitlines():
        include(line.split()[4])
    for process in Path("/proc").iterdir():
        if not process.name.isdecimal():
            continue
        try:
            links = [process / name for name in ("cwd", "root", "exe")] + list((process / "fd").iterdir())
            for link in links:
                try:
                    include(os.readlink(link))
                except OSError:
                    continue
            for name in ("cmdline", "maps"):
                try:
                    include((process / name).read_text(errors="replace"))
                except OSError:
                    continue
        except FileNotFoundError:
            continue
    return protected


# Run with each checkout owner's privileges, with the release root pinned.
REMOVE = """
import os, re, shutil, stat, sys
from pathlib import Path

root, commit, device, inode = sys.argv[1:]
root = Path(root)
if not re.fullmatch(r"[0-9a-f]{40}", commit) or not shutil.rmtree.avoids_symlink_attacks:
    sys.exit(1)
if root.resolve(strict=True) != root or (root.parent / "current").resolve(strict=True) == root / commit:
    sys.exit(1)
fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
try:
    base = os.fstat(fd)
    tree = os.stat(commit, dir_fd=fd, follow_symlinks=False)
    if (base.st_uid != os.geteuid() or tree.st_uid != os.geteuid() or not stat.S_ISDIR(tree.st_mode)
            or tree.st_dev != base.st_dev or (tree.st_dev, tree.st_ino) != (int(device), int(inode))):
        sys.exit(1)
    shutil.rmtree(commit, dir_fd=fd)
finally:
    os.close(fd)
"""

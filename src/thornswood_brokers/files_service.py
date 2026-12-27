"""tw-files: the only way a Bot reads, writes or runs anything in a work tree
(08 section 3).

Runs as tw-files. Each Bot's tree is /srv/tw/work/<bot>/<repo>/<task>/,
group tw-work-<bot>, setgid directories, mode 2770: tw-files and that Bot's
execution user (tw-<bot>, Tier B checks) are the only members, so no other
Bot's checks can read it. The Bot is the profile the gateway plugin names on
the call, and the socket checks the caller is the gateway's user.

Paths are walked one component at a time with O_NOFOLLOW from the tree's own
directory descriptor, so "..", absolute paths, a symlink anywhere on the way,
a hard link, a device, a FIFO or a socket never leads out of the tree. No path
may name .git: the repository's own files change only through the git ops
here, which run with hooks, filters, fsmonitor, pagers and file:// off, and
refuse a tree whose .git/config holds anything outside the short list in the
policy (a check runs as tw-<bot> and could have planted one).

Work comes in and goes out as git bundles: tw-git writes the base into
spool/in/<bot>, tw-files writes the Bot's branch into spool/out/<bot>, and
tw-git pushes it after its own checks. The root sweep hands candidate heads
to tw-git and passes back current proof of merge to tw-files. Neither broker
reads the other's state.
"""

from __future__ import annotations

import contextlib
import errno
import fnmatch
import json
import os
import pwd
import re
import secrets
import shutil
import stat
import subprocess
import sys
import threading
import time
import uuid
from contextlib import ExitStack
from pathlib import Path
from typing import Callable

from thornswood_guard.github import SHA
from thornswood_guard.policy import Policy

from .base_bundles import BASE_BUNDLE, start_bundle
from .wire import Refused, call
from .worktree_packs import PACK, share_packs

TASK = re.compile(r"[a-z0-9][a-z0-9-]{0,60}")
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
# A builder's name in Thornswood's scripts/dev: Build-Gamemode,
# Build-MerchantGamemode, Build-PrWorkflow.
BUILDER = re.compile(r"Build-[A-Z][A-Za-z0-9]{0,40}")


def _word(want: str) -> re.Pattern:
    """One word of a check form as a pattern: {name} is a harness's name
    (NAME), {tests} is the shared tests folder or a product's own one below
    the top (game/tests, launcher/tests), where Thornswood keeps a product's
    harnesses beside its code (Thornswood #5341). Neither takes a dot or a
    second slash, so a form never reaches outside the tree; the rest of the
    word is matched as written. {builder} is a builder's file name without
    its extension (BUILDER), with no dot or slash either."""
    out = []
    for part in re.split(r"(\{name\}|\{tests\}|\{builder\})", want):
        if part == "{name}":
            out.append(NAME.pattern)
        elif part == "{builder}":
            out.append(BUILDER.pattern)
        elif part == "{tests}":
            out.append("(?:" + NAME.pattern + "/)?tests")
        else:
            out.append(re.escape(part))
    return re.compile("".join(out))


OUT_CAP = 200_000
# How long one search may run. A search holds its Bot's lock, so every other
# op of that Bot waits behind it. 12 Nov 2026 (Ops #310): Rift's search with
# '.*' over game/data/recipes.json, a 6 MB file on one line, ran git grep's
# regex for hours (a 6 MB line and 'Forge.*Bow' took past 60 seconds of CPU
# here without finishing), and every tw_files op of Rift's timed out
# behind it while Bramble's answered.
SEARCH_SECONDS = 30
SWEEP_QUIET_SECONDS = 3600
SWEEP_GIT_SECONDS = 15
# A pack this big is a repository's history: tw-git's start moves up before the commits since it pass 50 MB.
HISTORY_BYTES = 100 * 1024 * 1024
SWEEP_PROOF_SECONDS = 600
SWEEP_FINISHED = {"merged", "superseded and merged", "closed and published", "closed task and published"}
# A clean tree whose commit GitHub already holds (its branch's head there, an
# ancestor of that head, or an ancestor of the base) holds nothing GitHub
# cannot give back: tw_git base with the branch and tw_files checkout open it
# again at that head (Ops #311). Unfinished work kept every such tree, and on
# 5 Dec 2026 95 of them (26 GB) put /srv/tw under the 25 GB floor, which
# stopped every Bot turn. One goes once nobody has used it for a day.
SWEEP_PUBLISHED = "published"
SWEEP_PUBLISHED_QUIET_SECONDS = 86400
# No setgid bit in the mode: tw-files runs with RestrictSUIDSGID=yes, whose
# filter refuses a mkdir that asks for one with EPERM, before it even looks
# whether the folder is there (31 Oct, Rift's first checkout). The install
# makes each Bot's folder tw-files:tw-work-<bot> 2770, and Linux gives every
# folder made under a setgid folder the same group and the setgid bit, so the
# trees keep the Bot's group without asking.
DIR_MODE = 0o770
FILE_MODE = 0o660

# tw-checks.socket: the root helper a check starts through (run_check.py).
CHECK_SOCKET = "/run/tw-checks/checks.sock"


class FilesService:
    def __init__(self, policy: Policy, ask_policy: Callable[[str, dict], dict], *, work: Path, spool: Path,
                 runner: Callable[[list[str], int], subprocess.CompletedProcess] | None = None,
                 check_helper: list[str] | None = None, check_socket: str | Path = CHECK_SOCKET):
        self.policy = policy
        self.ask = ask_policy
        self.work = Path(work)
        self.spool_in = Path(spool) / "in"
        self.spool_out = Path(spool) / "out"
        self.cfg = policy.data["brokers"]["files"]
        self.runner = runner or _run
        # Checks start through tw-checks.socket (run_check.py), never sudo, so
        # tw-files keeps NoNewPrivileges. check_helper is the tests' stand-in.
        self.check_helper = check_helper
        self.check_socket = Path(check_socket)
        self._locks: dict[str, threading.Lock] = {}
        self._locks_lock = threading.Lock()

    # Who and where

    def _bot(self, args: dict) -> str:
        bot = args.get("bot")
        if not isinstance(bot, str) or not self.policy.is_bot(bot):
            raise Refused(f"{bot!r} is not one of the six Bots")
        return bot

    def _repo_dir(self, bot: str, repo: str) -> str:
        repos = self.policy.data["repos"]
        if repo in (repos["app"], repos["ops"]):
            return repo.split("/")[1]
        if repo == repos["fork"]:
            if not self.policy.bots[bot].get("fork_branches"):
                raise Refused(f"only Wisp works in the engine fork, not {self.policy.bot_name(bot)}")
            return repo.split("/")[1]
        raise Refused(f"{repo} is not a repo the Bots work in")

    def _task(self, args: dict) -> str:
        task = str(args.get("task") or "")
        if not TASK.fullmatch(task):
            raise Refused("a task's tree is named like <issue>-<what>, lower case; the trees op lists yours")
        return task

    def _tree(self, args: dict, *, must_exist: bool = True) -> tuple[str, str, Path]:
        bot = self._bot(args)
        repo = str(args.get("repo") or "")
        tree = self.work / bot / self._repo_dir(bot, repo) / self._task(args)
        if must_exist:
            try:
                st = os.lstat(tree)
            except FileNotFoundError:
                raise Refused(f"{bot} has no tree for {repo} task {args.get('task')}; check it out first") from None
            if not stat.S_ISDIR(st.st_mode):
                raise Refused("that tree is not a directory")
            if os.path.realpath(tree) != str(tree):
                raise Refused("that tree's path leads through a link")
        return bot, repo, tree

    def _lock(self, bot: str) -> threading.Lock:
        with self._locks_lock:
            return self._locks.setdefault(bot, threading.Lock())

    # Safe paths

    @staticmethod
    def _parts(path: str) -> list[str]:
        if not isinstance(path, str) or not path or "\0" in path or len(path) > 1024:
            raise Refused("name a path inside the tree")
        if path.startswith("/") or path.startswith("\\") or re.match(r"^[A-Za-z]:", path):
            raise Refused(f"{path} is absolute; paths are inside the tree")
        parts = [p for p in path.replace("\\", "/").split("/") if p not in ("", ".")]
        if not parts:
            raise Refused("name a path inside the tree")
        for p in parts:
            if p == "..":
                raise Refused(f"{path} climbs out of the tree")
            if p.lower() == ".git" or p.lower().startswith(".git/"):
                raise Refused("the repository's own files change only through the git ops")
        return parts

    def _dir_fd(self, tree: Path, parts: list[str], *, create: bool = False) -> int:
        fd = os.open(tree, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for p in parts:
                if create:
                    try:
                        os.mkdir(p, DIR_MODE, dir_fd=fd)
                    except FileExistsError:
                        pass
                try:
                    nfd = os.open(p, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                except OSError as e:
                    if e.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise Refused(f"{p} is a link or not a folder; paths never follow links") from None
                    if e.errno == errno.ENOENT:
                        raise Refused(f"{p} does not exist") from None
                    raise
                os.close(fd)
                fd = nfd
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _open_file(self, dir_fd: int, name: str, flags: int) -> int:
        try:
            fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, FILE_MODE, dir_fd=dir_fd)
        except OSError as e:
            if e.errno == errno.ELOOP:
                raise Refused(f"{name} is a link; paths never follow links") from None
            if e.errno == errno.ENOENT:
                raise Refused(f"{name} does not exist") from None
            if e.errno == errno.EISDIR:
                raise Refused(f"{name} is a folder") from None
            raise
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            raise Refused(f"{name} is not a plain file")
        if st.st_nlink > 1:
            os.close(fd)
            raise Refused(f"{name} has another name somewhere (a hard link); it is not read or written")
        return fd

    # File ops

    def read(self, caller: str, args: dict) -> dict:
        bot, _, tree = self._tree(args)
        parts = self._parts(args.get("path"))
        offset = max(0, int(args.get("offset") or 0))
        limit = min(int(args.get("limit") or self.cfg["max_write_bytes"]), self.cfg["max_write_bytes"])
        with self._lock(bot):
            dfd = self._dir_fd(tree, parts[:-1])
            try:
                fd = self._open_file(dfd, parts[-1], os.O_RDONLY)
            finally:
                os.close(dfd)
            try:
                size = os.fstat(fd).st_size
                os.lseek(fd, offset, os.SEEK_SET)
                data = os.read(fd, limit)
            finally:
                os.close(fd)
        return {"text": data.decode("utf-8", "replace"), "size": size, "offset": offset, "read": len(data),
                "more": offset + len(data) < size}

    def write(self, caller: str, args: dict) -> dict:
        bot, _, tree = self._tree(args)
        parts = self._parts(args.get("path"))
        content = args.get("content")
        if not isinstance(content, str):
            raise Refused("write takes the file's text")
        data = content.encode("utf-8")
        if len(data) > self.cfg["max_write_bytes"]:
            raise Refused(f"one write is at most {self.cfg['max_write_bytes']} bytes")
        with self._lock(bot):
            self._write(tree, parts, data)
        return {"path": "/".join(parts), "bytes": len(data)}

    def _write(self, tree: Path, parts: list[str], data: bytes) -> None:
        dfd = self._dir_fd(tree, parts[:-1], create=True)
        try:
            try:
                st = os.lstat(parts[-1], dir_fd=dfd)
                if stat.S_ISDIR(st.st_mode):
                    raise Refused(f"{parts[-1]} is a folder")
                if not (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)):
                    raise Refused(f"{parts[-1]} is not a plain file")
                if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
                    raise Refused(f"{parts[-1]} has another name somewhere (a hard link); it is not written")
            except FileNotFoundError:
                pass
            tmp = f".tw-write-{secrets.token_hex(6)}"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, FILE_MODE, dir_fd=dfd)
            try:
                os.write(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, parts[-1], src_dir_fd=dfd, dst_dir_fd=dfd)
        finally:
            os.close(dfd)

    def edit(self, caller: str, args: dict) -> dict:
        """Replace one exact piece of text, found exactly once."""
        bot, _, tree = self._tree(args)
        parts = self._parts(args.get("path"))
        old, new = args.get("old"), args.get("new")
        if not isinstance(old, str) or not isinstance(new, str) or not old:
            raise Refused("edit takes the old text and the new text")
        if len(new.encode()) > self.cfg["max_patch_bytes"]:
            raise Refused(f"one edit is at most {self.cfg['max_patch_bytes']} bytes")
        with self._lock(bot):
            dfd = self._dir_fd(tree, parts[:-1])
            try:
                fd = self._open_file(dfd, parts[-1], os.O_RDONLY)
            finally:
                os.close(dfd)
            try:
                if os.fstat(fd).st_size > self.cfg["max_write_bytes"]:
                    raise Refused(f"{parts[-1]} is larger than a write may be")
                text = os.read(fd, self.cfg["max_write_bytes"] + 1).decode("utf-8")
            finally:
                os.close(fd)
            n = text.count(old)
            if n != 1:
                raise Refused(f"the old text is found {n} times; it must be found exactly once")
            data = text.replace(old, new).encode("utf-8")
            if len(data) > self.cfg["max_write_bytes"]:
                raise Refused(f"the file would be over {self.cfg['max_write_bytes']} bytes")
            self._write(tree, parts, data)
        return {"path": "/".join(parts), "bytes": len(data)}

    def delete(self, caller: str, args: dict) -> dict:
        bot, _, tree = self._tree(args)
        parts = self._parts(args.get("path"))
        with self._lock(bot):
            dfd = self._dir_fd(tree, parts[:-1])
            try:
                st = os.lstat(parts[-1], dir_fd=dfd)
                if stat.S_ISDIR(st.st_mode):
                    raise Refused("delete takes a file, not a folder")
                os.unlink(parts[-1], dir_fd=dfd)
            except FileNotFoundError:
                raise Refused(f"{parts[-1]} does not exist") from None
            finally:
                os.close(dfd)
        return {"deleted": "/".join(parts)}

    def list(self, caller: str, args: dict) -> dict:
        bot, _, tree = self._tree(args)
        path = args.get("path") or "."
        parts = [] if path in (".", "") else self._parts(path)
        with self._lock(bot):
            dfd = self._dir_fd(tree, parts)
            try:
                out = []
                with os.scandir(dfd) as it:
                    for e in it:
                        if e.name == ".git" and not parts:
                            continue
                        st = e.stat(follow_symlinks=False)
                        kind = "dir" if stat.S_ISDIR(st.st_mode) else "file" if stat.S_ISREG(st.st_mode) else \
                            "link" if stat.S_ISLNK(st.st_mode) else "other"
                        out.append({"name": e.name, "type": kind, "size": st.st_size if kind == "file" else None})
                        if len(out) >= 5000:
                            break
            finally:
                os.close(dfd)
        return {"entries": sorted(out, key=lambda x: x["name"])}

    def trees(self, caller: str, args: dict) -> dict:
        """The Bot's own trees, so it can find a task's name before it asks
        for anything in one (31 Oct: Rift was asked for git status and had no
        way to learn its task names). Only this Bot's folder is read, links
        are never followed, and a tree the git ops would stop says why."""
        bot = self._bot(args)
        repos = self.policy.data["repos"]
        names = [repos["app"], repos["ops"]] + ([repos["fork"]] if self.policy.bots[bot].get("fork_branches") else [])
        out = []
        with self._lock(bot):
            try:
                bfd = self._dir_fd(self.work, [bot])
            except Refused:
                return {"trees": []}
            try:
                for repo in names:
                    try:
                        rfd = os.open(self._repo_dir(bot, repo), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=bfd)
                    except OSError:
                        continue
                    try:
                        with os.scandir(rfd) as it:
                            entries = sorted(e.name for e in it
                                             if TASK.fullmatch(e.name) and stat.S_ISDIR(e.stat(follow_symlinks=False).st_mode))
                    finally:
                        os.close(rfd)
                    for task in entries:
                        tree = self.work / bot / self._repo_dir(bot, repo) / task
                        entry = {"repo": repo, "task": task, "branch": None}
                        try:
                            r = self._git(tree, "symbolic-ref", "--short", "-q", "HEAD", check=False)
                            entry["branch"] = r.stdout.strip() or None
                        except Refused as e:
                            entry["stopped"] = str(e)
                        out.append(entry)
                        if len(out) >= 200:
                            return {"trees": out, "cut": True}
            finally:
                os.close(bfd)
        return {"trees": out}

    # Git in the tree

    def _git_ok(self, tree: Path) -> Path:
        gd = tree / ".git"
        try:
            st = os.lstat(gd)
        except FileNotFoundError:
            raise Refused("this tree has no repository") from None
        if not stat.S_ISDIR(st.st_mode):
            raise Refused(".git is not a folder here; this tree is stopped until it is cleaned up")
        for bad in ("commondir", "objects/info/alternates", "objects/info/http-alternates"):
            if os.path.lexists(gd / bad):
                raise Refused(f".git/{bad} points this tree at another repository; it is stopped until cleaned up")
        cfg = gd / "config"
        if os.path.lexists(cfg):
            cst = os.lstat(cfg)
            if not stat.S_ISREG(cst.st_mode):
                raise Refused(".git/config is not a plain file; this tree is stopped until it is cleaned up")
            r = subprocess.run(["git", "config", "--file", str(cfg), "--list", "--name-only"],
                               capture_output=True, text=True, env=_git_env(tree))
            if r.returncode != 0:
                raise Refused(".git/config cannot be read as git config; this tree is stopped")
            allowed = self.cfg["git_config_keys"]
            for key in r.stdout.split():
                if not any(fnmatch.fnmatchcase(key.lower(), a.lower()) for a in allowed):
                    raise Refused(f".git/config holds {key}, which no work tree may hold; this tree is stopped until it is cleaned up")
        return gd

    def _git(self, tree: Path, *args: str, check: bool = True, allow_file: bool = False,
             identity: tuple[str, str] | None = None, timeout: float | None = None,
             cap: int | None = None) -> subprocess.CompletedProcess:
        gd = self._git_ok(tree)
        safe = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "credential.helper=",
                "-c", "submodule.recurse=false", "-c", f"protocol.file.allow={'always' if allow_file else 'never'}",
                "-c", "core.pager=cat", "-c", "core.editor=false", "-c", "core.symlinks=true",
                "-c", "gc.auto=0", "-c", "maintenance.auto=false", "-c", "commit.gpgsign=false",
                "-c", "core.untrackedCache=false", "-c", "transfer.fsckObjects=true"]
        if identity:
            safe += ["-c", f"user.name={identity[0]}", "-c", f"user.email={identity[1]}"]
        argv = ["git", f"--git-dir={gd}", f"--work-tree={tree}", *safe, *args]
        if timeout is not None:
            r = _bounded(argv, env=_git_env(tree), cwd=tree, timeout=timeout, cap=cap or OUT_CAP)
        else:
            r = subprocess.run(argv, capture_output=True, text=True, env=_git_env(tree), cwd=tree)
        if check and r.returncode != 0:
            raise Refused(f"git {args[0]} failed: {(r.stderr or r.stdout).strip()[-400:]}")
        return r

    def _take_base(self, tree: Path, bot: str, bundle: Path, base: str) -> None:
        """origin/<base> as the base bundle has it. One built on a start (tw-git's _base_bundle) needs that
        start's history first; a tree that holds it already takes only the commits since, and one that does
        not takes the start's bundle, which is the same file for each of the Bot's trees, so its pack is one
        file on disk for all of them (_share_packs)."""
        first = start_bundle(bundle.name)
        takes = [bundle]
        if first:
            start = BASE_BUNDLE.fullmatch(bundle.name)["start"]
            if self._git(tree, "cat-file", "-e", f"{start}^{{commit}}", check=False).returncode != 0:
                takes.insert(0, self._spool(self.spool_in, bot, first))
        for b in takes:
            self._git(tree, "fetch", "-q", str(b), f"+refs/heads/{base}:refs/remotes/origin/{base}", allow_file=True)

    def checkout(self, caller: str, args: dict) -> dict:
        """A new tree for a task, from the base bundle tw-git put in spool/in."""
        bot, repo, tree = self._tree(args, must_exist=False)
        branch = str(args.get("branch") or "")
        if not self.policy.own_branch(bot, branch):
            raise Refused(f"{branch} is not {self.policy.bot_name(bot)}'s; a Bot branch is <bot>/<issue>-<what>")
        from_branch = str(args.get("from_branch") or "")
        if from_branch and (not self.policy.own_branch(bot, from_branch) or from_branch == branch):
            raise Refused(f"from_branch is another of {self.policy.bot_name(bot)}'s own branches, not {from_branch!r}")
        base = self.policy.data["merge"]["base"][repo]
        bundle = self._spool(self.spool_in, bot, str(args.get("bundle") or ""))
        with self._lock(bot):
            if os.path.lexists(tree):
                raise Refused(f"the tree for task {args.get('task')} already exists")
            # The Bot's own folder is the install's (its group and setgid bit
            # are what keep the tree the Bot's); the broker never makes it.
            if not os.path.lexists(self.work / bot):
                raise Refused(f"{self.work / bot} is missing; the install makes each Bot's folder")
            os.close(self._dir_fd(self.work, [bot]))
            os.close(self._dir_fd(self.work / bot, [tree.parent.name, tree.name], create=True))
            r = subprocess.run(["git", "init", "-q", "-b", base, str(tree)], capture_output=True, text=True, env=_git_env(tree))
            if r.returncode != 0:
                raise Refused(f"git init failed: {r.stderr.strip()[-300:]}")
            self._take_base(tree, bot, bundle, base)
            # A bundle tw-git made with this branch in it (tw_git base with
            # branch) opens the tree at that branch's head (Ops #311). With
            # from_branch, a new branch opens at the head of another of the
            # Bot's branches, so one pull request can be built on another
            # still open: until 15 Nov 2026 a new branch always opened at the
            # base, and Rift could not build #4809's fix on #5630 (Ops #320).
            heads = self._git(tree, "bundle", "list-heads", str(bundle), allow_file=True).stdout.split()
            start = f"refs/remotes/origin/{base}"
            source = from_branch or branch
            if f"refs/heads/{source}" in heads:
                self._git(tree, "fetch", "-q", str(bundle), f"+refs/heads/{source}:refs/remotes/origin/{source}",
                          allow_file=True)
                start = f"refs/remotes/origin/{source}"
            elif from_branch:
                raise Refused(f"the bundle {bundle.name} does not carry {from_branch}: call tw_git base with branch "
                              f"{from_branch}, then check out with that bundle")
            self._git(tree, "checkout", "-q", "-b", branch, start)
            if from_branch:
                # The new branch is not the one it came from: nothing is set to
                # track it, and push sends the new name.
                self._git(tree, "update-ref", "-d", f"refs/remotes/origin/{from_branch}")
            head = self._git(tree, "rev-parse", "HEAD").stdout.strip()
            self._share_packs(bot, repo)
        out = {"tree": f"{repo} {tree.name}", "branch": branch, "base": base, "head": head,
               "from": f"branch {from_branch}" if from_branch else
               ("branch" if start != f"refs/remotes/origin/{base}" else "base")}
        return out

    def _sweep_repos(self):
        repos = self.policy.data["repos"]
        for bot in self.policy.bots:
            for repo in (repos["app"], repos["fork"], repos["ops"]):
                if repo != repos["fork"] or self.policy.bots[bot].get("fork_branches"):
                    yield bot, repo

    def _sweep_snapshot(self, bot: str, repo: str, task: str, tree: Path, meta) -> tuple[dict | None, str]:
        """Identify a quiet, clean task without trusting its Git config."""
        try:
            gd = self._git_ok(tree)
            if any(os.path.lexists(gd / name) for name in (
                "index.lock", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
                "rebase-merge", "rebase-apply", "sequencer", "BISECT_START",
            )):
                return None, "operation in progress"
            branch = self._git(tree, "symbolic-ref", "--short", "HEAD", timeout=SWEEP_GIT_SECONDS).stdout.strip()
            head = self._git(tree, "rev-parse", "--verify", "HEAD^{commit}", timeout=SWEEP_GIT_SECONDS).stdout.strip()
            if not self.policy.own_branch(bot, branch) or not SHA.fullmatch(head):
                return None, "unrecognised branch"
            refs = self._git(tree, "for-each-ref", "--format=%(refname)", "refs", timeout=SWEEP_GIT_SECONDS).stdout.splitlines()
            if any(ref != f"refs/heads/{branch}" and not ref.startswith("refs/remotes/origin/") for ref in refs):
                return None, "stash or extra local ref"
            index = self._git(tree, "ls-files", "-v", "-z", timeout=SWEEP_GIT_SECONDS, cap=2_000_000, check=False)
            if index.cut or index.returncode:
                return None, "incomplete index scan"
            if any(entry and (entry[0] == "S" or entry[0].islower()) for entry in index.stdout.split("\x00")):
                return None, "locally hidden tracked files"
            status = self._git(tree, "--no-optional-locks", "status", "--porcelain=v1", "-z", "--untracked-files=all",
                               "--ignored=matching", "--ignore-submodules=none", timeout=SWEEP_GIT_SECONDS, check=False)
            if status.returncode or status.cut:
                return None, "local changes or files" if status.stdout else "unreadable checkout"
            left, ran = self._check_left(bot, tree, status.stdout)
            if left:
                return None, left
            try:
                checked_out = (gd / "logs" / "HEAD").lstat().st_mtime
            except FileNotFoundError:
                checked_out = meta.st_mtime
            used = max(meta.st_mtime, checked_out, ran)
            if used > time.time() - SWEEP_QUIET_SECONDS:
                return None, "recently used"
        except (OSError, Refused, subprocess.SubprocessError, UnicodeError):
            return None, "unreadable checkout"
        return {"bot": bot, "repo": repo, "task": task, "branch": branch, "head": head,
                "identity": [meta.st_dev, meta.st_ino, meta.st_ctime_ns], "used": int(used)}, ""

    def _check_uid(self, bot: str) -> int | None:
        """The user this Bot's checks run as (check_argv), or None when it runs none or shares tw-files' own."""
        try:
            uid = pwd.getpwnam(self.policy.data["brokers"]["exec_users"][bot]).pw_uid
        except KeyError:
            return None
        return None if uid == os.geteuid() else uid

    def _check_left(self, bot: str, tree: Path, status: str) -> tuple[str, float]:
        """Why what git status lists is somebody's work, or "" when it is
        only what a check left behind, and when a check last wrote.

        A check runs in the tree, so its __pycache__, temp and built files
        stay in it, ignored by git. Until 22 Dec 2026 each counted as local
        work: 44 of the 59 trees kept as holding changes held nothing else,
        most of them long merged, and the VM's disk came within 1.2 GB of the
        floor where no Bot works. A check writes as the Bot's execution user
        and tw_files as tw-files, so the owner says whose a file is: an
        ignored file the Bot wrote is still its work, and so is every change
        git does not ignore, whoever made it."""
        uid, ran = self._check_uid(bot), 0.0
        work = "local changes or files"
        for entry in filter(None, status.split("\0")):
            if uid is None or not entry.startswith("!! "):
                return work, ran
            todo = [tree / entry[3:].rstrip("/")]
            while todo:
                path = todo.pop()
                meta = os.lstat(path)
                if meta.st_uid != uid:
                    return work, ran
                ran = max(ran, meta.st_mtime)
                if stat.S_ISDIR(meta.st_mode):
                    # Looked at before anything is removed, so no tree is left half gone.
                    if not os.access(path, os.R_OK | os.W_OK | os.X_OK):
                        return "a check's folder tw-files cannot open", ran
                    todo.extend(Path(e.path) for e in os.scandir(path))
        return "", ran

    @staticmethod
    def _held_bytes(tree: Path) -> int:
        """Approximate allocated space. Shared packs can count in more than one tree."""
        try:
            r = subprocess.run(["du", "-skx", "--", str(tree)], capture_output=True, text=True, timeout=10)
            return int(r.stdout.split(maxsplit=1)[0]) * 1024 if r.returncode == 0 and r.stdout else 0
        except (OSError, ValueError, subprocess.SubprocessError):
            return 0

    def _sweep_tree(self, bot, repo, task, lane_fd, candidates, results, removed, held, busy, preview):
        folder = self.work / bot / self._repo_dir(bot, repo)
        tree = folder / task
        try:
            meta = os.stat(task, dir_fd=lane_fd, follow_symlinks=False)
            if not stat.S_ISDIR(meta.st_mode):
                return
            if not shutil.rmtree.avoids_symlink_attacks or os.path.realpath(tree) != str(tree):
                return
        except OSError:
            return
        snapshot, reason = self._sweep_snapshot(bot, repo, task, tree, meta)
        if candidates is not None:
            if snapshot:
                candidates.append(snapshot)
            return

        row = results.get((bot, repo, task))
        if snapshot and busy:
            reason = "Bot turn in progress"
        if snapshot and not reason and (not row or row.get("candidate") != snapshot):
            reason = "changed during sweep" if row else "no fresh merge proof"
        if snapshot and not reason:
            if time.time() - row["checked_at"] > SWEEP_PROOF_SECONDS:
                reason = "no fresh merge proof"
            elif row["reason"] == SWEEP_PUBLISHED:
                if snapshot["used"] > time.time() - SWEEP_PUBLISHED_QUIET_SECONDS:
                    reason = "published, used within a day"
            elif row["reason"] not in SWEEP_FINISHED:
                reason = row["reason"]
        if not reason:
            try:
                current = os.stat(task, dir_fd=lane_fd, follow_symlinks=False)
                if not os.path.samestat(meta, current) or current.st_ctime_ns != meta.st_ctime_ns:
                    reason = "changed during sweep"
                elif preview:
                    removed.setdefault(bot, []).append(f"{repo.split('/')[1]} {task}")
                    return
                else:
                    # Only the bundle for the proven head is redundant. Other
                    # bundles may contain earlier work this proof did not cover.
                    sent = []
                    for p in self._sent(bot, task):
                        if p.name != f"{task}-{snapshot['head'][:12]}.bundle":
                            continue
                        try:
                            bundle = self._git(tree, "bundle", "list-heads", str(p), timeout=SWEEP_GIT_SECONDS)
                            if bundle.stdout.split() == [snapshot["head"], f"refs/heads/{snapshot['branch']}"]:
                                sent.append(p)
                        except (OSError, Refused, subprocess.SubprocessError, UnicodeError):
                            continue
                    shutil.rmtree(task, dir_fd=lane_fd)
                    removed.setdefault(bot, []).append(f"{repo.split('/')[1]} {task}")
                    for p in sent:
                        try:
                            p.unlink()
                        except OSError:
                            print(f"could not remove the swept bundle {p.name}", file=sys.stderr)
                    return
            except OSError:
                reason = "remove failed"
        stats = held.setdefault(reason, {"trees": 0, "approx_bytes": 0})
        stats["trees"] += 1
        stats["approx_bytes"] += self._held_bytes(tree)

    def _scan_sweep(self, candidates, results, busy=frozenset(), preview=False):
        removed, held = {}, {}
        shared = 0
        for bot, repo in self._sweep_repos():
            with self._lock(bot), ExitStack() as stack:
                try:
                    lane = self._dir_fd(self.work, [bot, self._repo_dir(bot, repo)])
                    stack.callback(os.close, lane)
                    names = sorted(n for n in os.listdir(lane) if TASK.fullmatch(n))
                except (OSError, Refused):
                    continue
                for task in names:
                    self._sweep_tree(bot, repo, task, lane, candidates, results, removed, held, bot in busy, preview)
                if candidates is None and not preview:
                    shared += self._share_packs(bot, repo)
        return {"would_remove" if preview else "removed": removed, **({"held": held} if held else {}),
                **({"shared_pack_bytes": shared} if shared else {})}

    def sweep_candidates(self, caller: str, args: dict) -> dict:
        """Root's sweep asks for local, quiet candidates before it contacts tw-git."""
        candidates = []
        self._scan_sweep(candidates, {})
        return {"candidates": candidates}

    def sweep(self, caller: str, args: dict) -> dict:
        """Recheck local state under the Bot's lock and consume this run's GitHub proof."""
        results = {}
        allowed = SWEEP_FINISHED | {SWEEP_PUBLISHED, "open pull request", "remote branch moved", "no merge proof",
                                    "GitHub unavailable"}
        checked_at = args.get("checked_at")
        busy = args.get("busy")
        if isinstance(busy, list) and type(checked_at) in (int, float) and 0 <= time.time() - checked_at <= SWEEP_PROOF_SECONDS:
            for item in args.get("results", []):
                row = item["candidate"]
                if item["reason"] in allowed:
                    results[row["bot"], row["repo"], row["task"]] = {**item, "checked_at": checked_at}
        return self._scan_sweep(None, results, set(busy or []), preview=args.get("preview") is True)

    def share_history(self, caller: str, args: dict) -> dict:
        """Root's hourly sweep: put one tree that keeps a whole copy of its repo's history onto the start's
        pack, the one file the Bot's trees share (_take_base), and say whether another is left to do.

        Trees made before 27 Dec 2026 each hold about 217 MB of Thornswood's history in a pack of their own,
        and one with work in it stays for days. The start's bundle goes in as its own pack, git packs again
        only what is not in it, and then drops the old packs. Every ref, reflog and file stays as it was."""
        bot, repo = str(args.get("bot") or ""), str(args.get("repo") or "")
        if not any(lane == (bot, repo) for lane in self._sweep_repos()):
            raise Refused(f"{bot} has no trees of {repo}")
        skip = {str(t) for t in args.get("skip") or []}
        folder = self.work / bot / self._repo_dir(bot, repo)
        with self._lock(bot):
            start = self._newest_start(bot, repo)
            if start is None:
                return {"task": None}
            # Git names a pack by its checksum, which ends the pack and so the bundle.
            with open(start, "rb") as f:
                f.seek(-20, os.SEEK_END)
                pack = f"pack-{f.read().hex()}.pack"
            try:
                os.close(self._dir_fd(self.work, [bot, folder.name]))
                names = sorted(n for n in os.listdir(folder) if TASK.fullmatch(n) and n not in skip)
            except (OSError, Refused):
                return {"task": None}
            for task in names:
                tree = folder / task
                try:
                    own = self._own_history(tree, pack)
                    # A .keep on the start's pack is a run that was stopped (_onto_start).
                    if own or (self._git_ok(tree) / "objects" / "pack" / (pack[:-5] + ".keep")).exists():
                        self._onto_start(tree, start, pack)
                        self._share_packs(bot, repo)
                        return {"task": task, "before": own, "after": self._own_history(tree, pack)}
                except (OSError, Refused) as e:
                    return {"task": task, "failed": str(e)}
        return {"task": None}

    def _newest_start(self, bot: str, repo: str) -> Path | None:
        """The bundle of the start that the Bot's newest base bundle of this repo is built on."""
        line = f"{repo.split('/')[1]}-{self.policy.data['merge']['base'][repo].replace('/', '-')}"
        found = []
        try:
            for e in os.scandir(self.spool_in / bot):
                m = BASE_BUNDLE.fullmatch(e.name)
                if m and m["line"] == line and m["start"] and e.is_file(follow_symlinks=False):
                    found.append((e.stat(follow_symlinks=False).st_mtime, start_bundle(e.name)))
            return self._spool(self.spool_in, bot, max(found)[1]) if found else None
        except (OSError, Refused):
            return None

    def _packs(self, tree: Path) -> dict[str, os.stat_result]:
        return {e.name: e.stat(follow_symlinks=False) for e in os.scandir(self._git_ok(tree) / "objects" / "pack")
                if PACK.fullmatch(e.name)}

    def _own_history(self, tree: Path, start: str) -> int:
        """The bytes of this tree's packs, big enough to be a history, that are neither the start's nor shared."""
        with os.scandir(self._git_ok(tree) / "objects" / "pack") as it:
            packs = [(e.name, e.stat(follow_symlinks=False)) for e in it if PACK.fullmatch(e.name)]
        return sum(st.st_size for name, st in packs
                   if name != start and st.st_nlink == 1 and st.st_size >= HISTORY_BYTES)

    def _onto_start(self, tree: Path, start: Path, pack: str) -> None:
        folder = self._git_ok(tree) / "objects" / "pack"
        self._git(tree, "bundle", "unbundle", str(start), allow_file=True)
        if not (folder / pack).is_file():
            raise Refused("git did not store the start's pack under its checksum")
        # Kept, so git packs again only what it does not hold, then drops the old packs.
        keep = folder / (pack[:-5] + ".keep")
        keep.write_text("tw-files share_history\n")
        try:
            self._git(tree, "-c", "pack.threads=1", "repack", "-A", "-d", "-q")
        finally:
            keep.unlink()

    def _share_packs(self, bot: str, repo: str) -> int:
        """Share identical pack data after import and for trees from earlier installs.

        Called with the bot lock, also held while a check can write in its tree.
        Opening each component from the broker's work directory binds every
        candidate to this same bot and repository even if a tree contains links.
        """
        parts = [bot, self._repo_dir(bot, repo)]
        with ExitStack() as stack:
            try:
                lane = self._dir_fd(self.work, [bot])
                stack.callback(os.close, lane)
                parent = self._dir_fd(self.work, parts)
            except (OSError, Refused):
                return 0
            stack.callback(os.close, parent)
            group = os.fstat(lane).st_gid
            meta = os.fstat(parent)
            if meta.st_gid != group or meta.st_uid != os.geteuid():
                return 0
            dirs = []
            seen = set()
            for task in os.listdir(parent):
                if not TASK.fullmatch(task):
                    continue
                try:
                    fd = self._dir_fd(self.work, [*parts, task, ".git", "objects", "pack"])
                except (OSError, Refused):
                    continue
                stack.callback(os.close, fd)
                meta = os.fstat(fd)
                key = (meta.st_dev, meta.st_ino)
                if meta.st_gid == group and meta.st_uid == os.geteuid() and key not in seen:
                    seen.add(key)
                    dirs.append(fd)
            try:
                return share_packs(dirs, group)
            except OSError as e:
                # Maintenance never turns a completed checkout into a failed
                # one. A later sweep rechecks every candidate from disk.
                print(f"could not share Git packs for {bot}/{parts[-1]}: {e}", file=sys.stderr)
                return 0

    def _sent(self, bot: str, task: str) -> list[Path]:
        """The bundles tw-files made of this tree for tw-git to push."""
        d = self.spool_out / bot
        pattern = re.compile(re.escape(task) + r"-[0-9a-f]{12}\.bundle")
        try:
            return [d / e.name for e in os.scandir(d) if pattern.fullmatch(e.name) and e.is_file(follow_symlinks=False)]
        except OSError:
            return []

    def status(self, caller: str, args: dict) -> dict:
        bot, _, tree = self._tree(args)
        with self._lock(bot):
            out = self._git(tree, "status", "--porcelain=v1", "--branch", "--untracked-files=all").stdout
        return {"status": out[:OUT_CAP]}

    def diff(self, caller: str, args: dict) -> dict:
        bot, _, tree = self._tree(args)
        with self._lock(bot):
            r = self._git(tree, "diff", "--no-color", "--no-ext-diff", "--no-textconv", "HEAD")
        return {"diff": r.stdout[:OUT_CAP], "cut": len(r.stdout) > OUT_CAP}

    def search(self, caller: str, args: dict) -> dict:
        bot, _, tree = self._tree(args)
        pattern = str(args.get("pattern") or "")
        if not pattern or len(pattern) > 500:
            raise Refused("search takes a pattern of up to 500 characters")
        with self._lock(bot):
            try:
                r = self._git(tree, "grep", "-n", "-I", "--no-color", "--untracked", "-e", pattern, "--", check=False,
                              timeout=SEARCH_SECONDS, cap=OUT_CAP)
            except subprocess.TimeoutExpired:
                raise Refused(f"search ran past {SEARCH_SECONDS} seconds and was stopped, so nothing else of yours "
                              "waits behind it: a pattern like '.*' on a file that is one long line (a big JSON "
                              "file) takes far longer than that; narrow the pattern, or read that file in parts "
                              "with read's offset and limit") from None
        if r.returncode not in (0, 1) and not r.cut:
            raise Refused(f"search failed: {r.stderr.strip()[-300:]}")
        return {"matches": r.stdout[:OUT_CAP], "cut": r.cut or len(r.stdout) > OUT_CAP}

    def commit(self, caller: str, args: dict) -> dict:
        bot, repo, tree = self._tree(args)
        message = str(args.get("message") or "").strip()
        if not message or len(message) > 5000:
            raise Refused("a commit has a message of up to 5,000 characters")
        identity = (f"{self.policy.bot_name(bot)} (Thornswood Bot)", self.cfg["commit_email"].format(bot=bot))
        with self._lock(bot):
            branch = self._git(tree, "symbolic-ref", "--short", "HEAD").stdout.strip()
            if not self.policy.own_branch(bot, branch):
                raise Refused(f"the tree is on {branch}, not one of {self.policy.bot_name(bot)}'s branches")
            self._git(tree, "add", "-A")
            merging = self._merging(tree)
            if merging:
                # A merge of the base: what the branch changes is measured
                # against the base it takes in, and no conflict is left in it.
                left = [line for line in self._git(tree, "diff", "--cached", "--check", merging,
                                                    check=False).stdout.splitlines() if "conflict marker" in line]
                if left:
                    raise Refused("a conflict is not resolved yet: " + "; ".join(left[:5]))
                names = self._git(tree, "diff", "--cached", "--name-only", merging).stdout.split("\n")
            else:
                names = self._git(tree, "diff", "--cached", "--name-only").stdout.split("\n")
            names = [n for n in names if n]
            if not names and not merging:
                raise Refused("nothing to commit")
            if len(names) > self.cfg["max_changed_files"]:
                raise Refused(f"{len(names)} files changed; a task changes at most {self.cfg['max_changed_files']}")
            self._git(tree, "commit", "-q", "--no-verify", "-m", message, identity=identity)
            head = self._git(tree, "rev-parse", "HEAD").stdout.strip()
        return {"commit": head, "files": len(names), "branch": branch}

    def _merging(self, tree: Path) -> str:
        """The base commit a merge in this tree is taking in, or ""."""
        r = self._git(tree, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False)
        return r.stdout.strip() if r.returncode == 0 else ""

    def merge_base(self, caller: str, args: dict) -> dict:
        """Brings the repo's current base, from a base bundle tw-git put in
        spool/in, into the Bot's branch as a merge: the branch keeps its
        history, so its pull request takes it without a force. Conflicts are
        left in the files, marked, for the Bot to resolve and then commit,
        which makes the two-parent commit. Until 15 Nov 2026 no op did this,
        and a Bot whose pull request conflicted with main rebuilt it on main
        and force-pushed, or left it stuck (Thornswood-Ops #328: #5892 on
        auto-merge and dirty, #5880, #5815 and #5941 force-pushed)."""
        bot, repo, tree = self._tree(args)
        base = self.policy.data["merge"]["base"][repo]
        bundle = self._spool(self.spool_in, bot, str(args.get("bundle") or ""))
        with self._lock(bot):
            branch = self._git(tree, "symbolic-ref", "--short", "HEAD").stdout.strip()
            if not self.policy.own_branch(bot, branch):
                raise Refused(f"the tree is on {branch}, not one of {self.policy.bot_name(bot)}'s branches")
            if self._merging(tree):
                raise Refused("a merge of the base is already under way here: resolve its conflicts, then commit")
            if self._git(tree, "status", "--porcelain").stdout.strip():
                raise Refused("the tree has changes not committed: commit them first, then bring the base in")
            self._take_base(tree, bot, bundle, base)
            self._share_packs(bot, repo)
            sha = self._git(tree, "rev-parse", f"refs/remotes/origin/{base}").stdout.strip()
            if self._git(tree, "merge-base", "--is-ancestor", sha, "HEAD", check=False).returncode == 0:
                return {"merged": False, "base": base, "base_sha": sha, "said": f"{branch} already has {base}"}
            # git asks who is merging even when it does not commit yet.
            identity = (f"{self.policy.bot_name(bot)} (Thornswood Bot)", self.cfg["commit_email"].format(bot=bot))
            r = self._git(tree, "merge", "--no-ff", "--no-commit", "--no-edit", f"refs/remotes/origin/{base}",
                          check=False, identity=identity)
            conflicts = [n for n in self._git(tree, "diff", "--name-only", "--diff-filter=U").stdout.split("\n") if n]
            if r.returncode != 0 and not conflicts:
                self._git(tree, "merge", "--abort", check=False)
                raise Refused(f"git could not merge {base} in: {(r.stderr or r.stdout).strip()[-300:]}")
        return {"merged": True, "base": base, "base_sha": sha, "conflicts": conflicts,
                "next": ("resolve each conflict (the files hold <<<<<<< markers), then commit"
                         if conflicts else "commit to make the merge")}

    def bundle(self, caller: str, args: dict) -> dict:
        """The Bot's branch as a bundle in spool/out, for tw-git to push."""
        bot, repo, tree = self._tree(args)
        base = self.policy.data["merge"]["base"][repo]
        with self._lock(bot):
            branch = self._git(tree, "symbolic-ref", "--short", "HEAD").stdout.strip()
            if not self.policy.own_branch(bot, branch):
                raise Refused(f"the tree is on {branch}, not one of {self.policy.bot_name(bot)}'s branches")
            head = self._git(tree, "rev-parse", "HEAD").stdout.strip()
            out = self.spool_out / bot
            out.mkdir(parents=True, exist_ok=True)
            name = f"{tree.name}-{head[:12]}.bundle"
            self._git(tree, "bundle", "create", "-q", str(out / name), f"refs/heads/{branch}",
                      f"^refs/remotes/origin/{base}")
        return {"bundle": name, "branch": branch, "head": head}

    def remove(self, caller: str, args: dict) -> dict:
        """The tree goes once its pull request merged or closed."""
        bot, repo, tree = self._tree(args)
        with self._lock(bot):
            shutil.rmtree(tree)
            for p in self._sent(bot, tree.name):
                os.unlink(p)
        return {"removed": f"{repo} {tree.name}"}

    def _spool(self, root: Path, bot: str, name: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}\.bundle", name):
            raise Refused("name the bundle by its file name")
        d = (root / bot).resolve()
        p = (d / name)
        if not p.is_file() or p.is_symlink() or p.resolve().parent != d:
            raise Refused(f"{name} is not a bundle in {bot}'s spool")
        return p

    # Checks (Tier B)

    def check_command(self, cmd) -> list[str]:
        if not isinstance(cmd, list) or not all(isinstance(c, str) for c in cmd):
            raise Refused("a check is a list of words")
        for form in self.cfg["check_commands"]:
            if len(form) != len(cmd):
                continue
            if all(_word(want).fullmatch(got) for want, got in zip(form, cmd)):
                return cmd
        raise Refused("a check runs one harness in the forms CLAUDE.md names, from tests or a product's own tests "
                      "folder (game/tests), Check-Words.ps1, or a builder with no arguments "
                      "(node scripts/dev/Build-<Name>.js, such as Build-Gamemode.js or Build-MerchantGamemode.js, "
                      "or python3 scripts/mods/Add-ContentRecords.py); nothing else")

    def run_check(self, caller: str, args: dict) -> dict:
        bot, repo, tree = self._tree(args)
        if bot not in self.policy.data["brokers"]["exec_users"]:
            raise Refused("Bramble runs no checks; it acts only through the brokers")
        cmd = self.check_command(args.get("command"))
        self._git_ok(tree)
        # Named here, so it goes back when tw-policy made it and its answer was lost.
        new = uuid.uuid4().hex
        try:
            ticket = self.ask("admit", {"bot": bot, "kind": "sandbox", "task": f"check {repo} {tree.name}", "new": new})
        except Exception:
            with contextlib.suppress(Exception):
                self.ask("finish", {"bot": bot, "ticket": new})
            raise
        if ticket["state"] != "admitted":
            self.ask("finish", {"bot": bot, "ticket": ticket["ticket"]})
            raise Refused(f"the check waits: {ticket['reason']}")
        try:
            with self._lock(bot):
                r = self._start_check(bot, tree, cmd, self.cfg["check_minutes"] * 60 + 30)
        finally:
            self.ask("finish", {"bot": bot, "ticket": ticket["ticket"]})
        lines = [l for l in (r.stdout or "").splitlines() if re.match(r"^\s*(PASS|FAIL|SKIP)\b", l)]
        return {"exit": r.returncode, "lines": lines[:2000], "tail": (r.stdout or "")[-4000:],
                "stderr": (r.stderr or "")[-2000:]}

    def _start_check(self, bot: str, tree: Path, cmd: list[str], timeout: int) -> subprocess.CompletedProcess:
        if self.check_helper is not None:
            return self.runner([*self.check_helper, bot, str(tree), *cmd], timeout)
        r = call(self.check_socket, "run", {"bot": bot, "tree": str(tree), "command": cmd}, timeout=timeout + 30)
        return subprocess.CompletedProcess(cmd, int(r["exit"]), r.get("stdout") or "", r.get("stderr") or "")

    def ops(self) -> dict:
        gw = self.policy.data["brokers"]["users"]["gateway"]
        names = ("trees", "read", "write", "edit", "delete", "list", "checkout", "status", "diff", "search", "commit",
                 "merge_base", "bundle", "remove", "run_check")
        ops = {n: (getattr(self, n), {gw}) for n in names}
        # The hourly sweep of finished trees (tw-sweep): root's alone.
        ops["sweep_candidates"] = (self.sweep_candidates, {"root"})
        ops["sweep"] = (self.sweep, {"root"})
        ops["share_history"] = (self.share_history, {"root"})
        return ops


def check_argv(policy: Policy, bot: str, tree: str, cmd: list[str]) -> list[str]:
    """The systemd-run line the root helper starts a check with (08 section 3).
    The helper calls this itself after checking bot, tree and command again."""
    b = policy.data["brokers"]
    user = b["exec_users"][bot]
    group = b["files"]["work_group_prefix"] + bot
    lim = b["files"]["check_limits"]
    state = b["state"]
    hidden = " ".join([state["policy_db"].rsplit("/", 1)[0], state["git_mirrors"], state["spool"], state["backups"],
                       state["snapshots"], "/etc/thornswood", "/run/tw"])
    props = {
        "MemoryMax": lim["MemoryMax"], "MemorySwapMax": "0", "CPUQuota": lim["CPUQuota"], "TasksMax": str(lim["TasksMax"]),
        "RuntimeMaxSec": str(b["files"]["check_minutes"] * 60),
        "ProtectSystem": "strict", "ProtectHome": "yes", "PrivateTmp": "yes", "PrivateDevices": "yes",
        "NoNewPrivileges": "yes", "PrivateNetwork": "yes", "ProtectProc": "invisible", "ProcSubset": "pid",
        "CapabilityBoundingSet": "", "RestrictSUIDSGID": "yes", "LockPersonality": "yes",
        "ProtectKernelTunables": "yes", "ProtectKernelModules": "yes", "ProtectControlGroups": "yes",
        "RestrictNamespaces": "yes", "UMask": "0007",
        # Only this tree is visible under /srv/tw/work; the other Bots' trees
        # and every broker's state are not there at all.
        "TemporaryFileSystem": f"{state['work']}:ro",
        "BindPaths": tree,
        "ReadWritePaths": tree,
        "InaccessiblePaths": hidden,
    }
    argv = ["systemd-run", "--quiet", "--wait", "--pipe", "--collect", "--service-type=exec",
            f"--uid={user}", f"--gid={group}", "--slice=tw-sandbox.slice", f"--working-directory={tree}",
            "--setenv=HOME=/tmp", "--setenv=PATH=/usr/local/bin:/usr/bin:/bin",
            # The tree is tw-files', the check runs as the Bot's execution
            # user, and git refuses a repository another uid owns ("dubious
            # ownership"), so no harness that reads the tree through git got a
            # result (Ops #284, 10 Nov 2026: test-4161-package-notices.ps1's
            # git ls-files). This one tree, by its own path, as command-line
            # config, the only scope git reads safe.directory from besides
            # the system and global files. It grants nothing the check does
            # not have already: it runs this tree's own code as that user.
            "--setenv=GIT_CONFIG_COUNT=1", "--setenv=GIT_CONFIG_KEY_0=safe.directory",
            f"--setenv=GIT_CONFIG_VALUE_0={tree}"]
    for k, v in props.items():
        argv += ["-p", f"{k}={v}"]
    return argv + ["--", *cmd]


def _git_env(tree: Path) -> dict:
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tree), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_ATTR_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
            "LC_ALL": "C.UTF-8"}


def _bounded(argv: list[str], *, env: dict, cwd: Path, timeout: float, cap: int) -> subprocess.CompletedProcess:
    """Run argv for at most timeout seconds, keeping at most cap bytes of its
    output. Past either, it is killed: TimeoutExpired past the time; past the
    cap, what was read comes back with cut set (a search for '.*' would
    otherwise copy every line of the tree into the broker's memory)."""
    import selectors
    import time
    p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         env=env, cwd=cwd)
    out, err, cut = bytearray(), bytearray(), False
    deadline = time.monotonic() + timeout
    sel = selectors.DefaultSelector()
    sel.register(p.stdout, selectors.EVENT_READ, out)
    sel.register(p.stderr, selectors.EVENT_READ, err)
    try:
        while sel.get_map():
            left = deadline - time.monotonic()
            if left <= 0:
                raise subprocess.TimeoutExpired(argv, timeout)
            for key, _ in sel.select(left):
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    sel.unregister(key.fileobj)
                    continue
                key.data.extend(chunk)
            if len(out) > cap:
                cut = True
                break
        if cut:
            p.kill()
        p.wait(timeout=max(deadline - time.monotonic(), 1))
    except BaseException:
        p.kill()
        p.wait()
        raise
    finally:
        sel.close()
        p.stdout.close()
        p.stderr.close()
    r = subprocess.CompletedProcess(argv, p.returncode, out[:cap + 1].decode(errors="replace"),
                                    err[-4000:].decode(errors="replace"))
    r.cut = cut
    return r


def _run(argv: list[str], timeout: int) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        return subprocess.CompletedProcess(argv, 124, (e.stdout or b"").decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or ""),
                                           "the check ran past its time and was stopped")

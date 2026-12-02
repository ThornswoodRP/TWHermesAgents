"""Share immutable Git pack data only inside one broker-locked bot/repository."""

from __future__ import annotations

import ctypes
import hashlib
import os
import re
import secrets
import stat
from collections import Counter, defaultdict
from contextlib import ExitStack


PACK = re.compile(r"pack-([0-9a-f]{40})\.pack")


def _unchanged(st, other):
    return (os.path.samestat(st, other) and st.st_uid == other.st_uid and st.st_gid == other.st_gid
            and st.st_mode == other.st_mode and st.st_size == other.st_size and st.st_mtime_ns == other.st_mtime_ns)


def _same_pack(src, dst, name, size):
    """Compare every byte, including Git's SHA-1 trailer, before replacing a copy."""
    if size < 32 or os.pread(src, 4, 0) != b"PACK":
        return False
    digest = hashlib.sha1()
    offset = 0
    while offset < size - 20:
        left = os.pread(src, min(1024 * 1024, size - 20 - offset), offset)
        if not left or left != os.pread(dst, len(left), offset):
            return False
        digest.update(left)
        offset += len(left)
    return (digest.hexdigest() == name[5:-5] and
            digest.digest() == os.pread(src, 20, offset) == os.pread(dst, 20, offset))


def _replace_copy(src, directory, name, before):
    # Link the pinned descriptor, then exchange names atomically. The old
    # inode remains under our temporary name until we verify which one moved.
    exchange = ctypes.CDLL(None, use_errno=True).renameat2
    exchange.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    tmp = ".tw-share-" + secrets.token_hex(12)
    os.link(f"/proc/self/fd/{src}", tmp, dst_dir_fd=directory, follow_symlinks=True)
    tmp_bytes, name_bytes = os.fsencode(tmp), os.fsencode(name)

    def swap():
        if exchange(directory, tmp_bytes, directory, name_bytes, 2) != 0:  # RENAME_EXCHANGE
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))

    safe_to_unlink = True
    try:
        swap()
        safe_to_unlink = False
        old = os.stat(tmp, dir_fd=directory, follow_symlinks=False)
        if not _unchanged(before, old):
            swap()
            safe_to_unlink = True
            return 0
        safe_to_unlink = True
        return old.st_blocks * 512 if old.st_nlink == 1 else 0
    finally:
        if safe_to_unlink:
            os.unlink(tmp, dir_fd=directory)


def share_packs(directories, group):
    """Each directory is pinned beneath this bot/repo and all its writers are locked."""
    copies = defaultdict(list)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    for directory in directories:
        names = set(os.listdir(directory))
        if any(n.endswith(".lock") for n in names):
            continue
        for name in names:
            if not PACK.fullmatch(name) or name[:-5] + ".keep" in names:
                continue
            try:
                index = os.stat(name[:-5] + ".idx", dir_fd=directory, follow_symlinks=False)
                st = os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if (stat.S_ISREG(index.st_mode) and stat.S_ISREG(st.st_mode) and not st.st_mode & 0o222
                    and st.st_uid == os.geteuid() and st.st_gid == group):
                copies[name, st.st_dev, st.st_mode, st.st_size].append((directory, st))

    recovered = 0
    for (name, _, _, size), entries in copies.items():
        counts = Counter(st.st_ino for _, st in entries)
        # An inode with a link outside this inspected set is never used, even
        # when its other name belongs to an unrecognised or protected tree.
        entries = [(d, st) for d, st in entries if counts[st.st_ino] == st.st_nlink]
        if len({st.st_ino for _, st in entries}) < 2:
            continue
        entries.sort(key=lambda pair: (pair[1].st_nlink, pair[1].st_mtime_ns), reverse=True)
        first, expected = entries[0]
        with ExitStack() as stack:
            src = os.open(name, flags, dir_fd=first)
            stack.callback(os.close, src)
            if not _unchanged(expected, os.fstat(src)):
                continue
            for directory, old in entries[1:]:
                if old.st_ino == expected.st_ino:
                    continue
                with os.fdopen(os.open(name, flags, dir_fd=directory), "rb") as dst:
                    if not _unchanged(old, os.fstat(dst.fileno())) or not _same_pack(src, dst.fileno(), name, size):
                        continue
                    current = os.fstat(src)
                    if not _unchanged(expected, current) or not _unchanged(old, os.fstat(dst.fileno())):
                        continue
                    # Git uses object age for expiry. A newly imported copy
                    # must keep the shared pack at least as recent as itself.
                    if old.st_mtime_ns > current.st_mtime_ns:
                        os.utime(src, ns=(current.st_atime_ns, old.st_mtime_ns))
                        expected = os.fstat(src)
                    recovered += _replace_copy(src, directory, name, old)
    return recovered

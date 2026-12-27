"""Backups (02 section 7; attack test 21).

On the VM, as root from tw-backup.timer:
  snapshot   tw-policy's store, copied with SQLite's backup API (a consistent
             copy while it runs), hourly, kept by the policy's counts.
  archive    the nightly tar of what the policy includes, minus every
             sign-in, .env, key and cache it names, with a fresh snapshot of
             the store in place of the live file, encrypted to Patrick's age
             public key: hermes-YYYYMMDD-HHMMSS.tar.gz.age. In the same run,
             Patrick's own Hermes on the VM (backups.own, the patrick-hermes
             user) under the same rules, in an archive of its own:
             patrick-hermes-YYYYMMDD-HHMMSS.tar.gz.age. Only the encrypted
             files are written to disk, owned by tw-backup, which tw-offsite
             reads to copy them to Google Drive (offsite.py). Nothing pulls
             them to One (Thornswood #9086). The tar goes through age to the
             disk as it is made and is never held in memory: this job shares
             tw-brokers.slice's memory with tw-policy, and on 22 Dec 2026 an
             archive held whole filled the VM's swap, so tw-policy let no Bot
             start a turn while it ran.

Restore, on the VM as root after the machine that holds the age key decrypted
an archive from Drive and copied the tar over: restore puts the files back and
the store's mark_restored runs before tw-policy serves again, so every Main,
publish and cutover record is dead and every write that was in flight is
unknown.
"""

from __future__ import annotations

import contextlib
import fnmatch
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, Callable

from thornswood_guard.policy import Policy

STORE_IN_ARCHIVE = "srv/tw/policy/policy.db"


def excluded(rel: str, is_dir: bool, rules: dict) -> bool:
    name = rel.rsplit("/", 1)[-1]
    if is_dir:
        return name in rules["exclude_dirs"]
    if any(fnmatch.fnmatchcase(name, p) for p in rules["exclude_names"]):
        return True
    # The live store is never copied file by file; the snapshot stands in.
    return rel == STORE_IN_ARCHIVE or rel.startswith(STORE_IN_ARCHIVE + "-")


def _is_sqlite(p: Path) -> bool:
    with open(p, "rb") as f:
        return f.read(16) == b"SQLite format 3\x00"


def snapshot(db: Path, out: Path) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    src = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    dst = sqlite3.connect(str(tmp))
    try:
        src.backup(dst)
        dst.execute("PRAGMA journal_mode=DELETE")
    finally:
        dst.close()
        src.close()
    os.replace(tmp, out)
    return out


def prune_snapshots(folder: Path, keep_hourly: int, keep_daily: int, now: float | None = None) -> list[Path]:
    """Keep the newest keep_hourly, plus the newest of each of the last
    keep_daily days. Returns what was removed."""
    snaps = sorted(folder.glob("policy-*.db"), key=lambda p: p.name, reverse=True)
    keep = set(snaps[:keep_hourly])
    days = {}
    for p in snaps:
        day = p.name[len("policy-"):len("policy-") + 8]
        days.setdefault(day, p)
    for day in sorted(days, reverse=True)[:keep_daily]:
        keep.add(days[day])
    removed = [p for p in snaps if p not in keep]
    for p in removed:
        p.unlink()
    return removed


def build_tar(policy: Policy, to: BinaryIO, *, root: Path = Path("/"), store_snapshot: Path | None = None,
              include: list[str] | None = None) -> None:
    """Writes the tar of `include` (the Bots' include by default) under the
    policy's rules to `to`, front to back, so `to` can be a pipe and no more
    than a block of it is in memory. The store's snapshot goes in only when
    one is given."""
    rules = policy.data["backups"]
    include = rules["include"] if include is None else include
    with tarfile.open(fileobj=to, mode="w|gz") as tar:
        for inc in include:
            base = root / inc.lstrip("/")
            if not base.exists():
                continue
            for dirpath, dirnames, filenames in os.walk(base):
                d = Path(dirpath)
                drel = d.relative_to(root).as_posix()
                dirnames[:] = sorted(n for n in dirnames if not excluded(f"{drel}/{n}", True, rules)
                                     and not (d / n).is_symlink())
                for n in sorted(filenames):
                    p = d / n
                    rel = f"{drel}/{n}"
                    if excluded(rel, False, rules) or p.is_symlink() or not p.is_file():
                        continue
                    if _is_sqlite(p):
                        # A live SQLite file is copied by SQLite itself, so
                        # the archive holds a consistent store. One that
                        # cannot be read that way fails the backup.
                        with tempfile.TemporaryDirectory() as t:
                            _add_copy(tar, p, compact(p, Path(t) / "copy.db"), rel)
                        continue
                    tar.add(p, arcname=rel, recursive=False)
        if store_snapshot is not None:
            live = root / policy.data["brokers"]["state"]["policy_db"].lstrip("/")
            _add_copy(tar, live if live.exists() else store_snapshot, store_snapshot, STORE_IN_ARCHIVE)
        manifest = json.dumps({"made": datetime.now(timezone.utc).isoformat(), "include": include}).encode()
        info = tarfile.TarInfo("MANIFEST.json")
        info.size = len(manifest)
        tar.addfile(info, io.BytesIO(manifest))


def compact(db: Path, out: Path) -> Path:
    """A consistent copy of a live SQLite file with no freed page in it. SQLite's backup API copies those
    too, with what was deleted still in them, so a store whose old records went would be backed up as big as
    before (27 Dec 2026, #324). The live file is only read."""
    src = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        src.execute("VACUUM INTO ?", (str(out),))
    finally:
        src.close()
    return out


def _add_copy(tar: tarfile.TarFile, live: Path, copy: Path, rel: str) -> None:
    """Add a consistent copy under the live file's name, owner and mode."""
    info = tar.gettarinfo(str(live), arcname=rel)
    info.size = copy.stat().st_size
    with open(copy, "rb") as f:
        tar.addfile(info, f)


def _age(recipient_file: Path) -> list[str]:
    return ["age", "--encrypt", "-R", str(recipient_file)]


# An archive is born owner- and group-readable only (0440): tw-offsite, in
# tw-backup's group, reads it to copy it to Drive, and nobody else may. The
# mask covers the archive's own write and nothing else: around the whole run
# it also made the snapshot's temp folder and the backups folder 0500/0550,
# which nobody but root can write into (CI, 14 Dec: "unable to open database
# file"). No chmod follows the write, so no archive is ever readable by
# others, not even for a moment.
ARCHIVE_UMASK = 0o227


def encrypt(write: Callable[[BinaryIO], None], recipient_file: Path, out: Path,
            age: Callable[[Path], list[str]] | None = None) -> Path:
    """Runs age with what `write` writes as its input and the archive as its
    output. The archive takes its name only once both ended well, so a run
    that failed leaves none."""
    tmp = out.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    before = os.umask(ARCHIVE_UMASK)
    try:
        sealed = open(tmp, "wb")
    finally:
        os.umask(before)
    try:
        with sealed, tempfile.TemporaryFile() as said:
            proc = subprocess.Popen((age or _age)(recipient_file), stdin=subprocess.PIPE, stdout=sealed, stderr=said)
            whole = False
            try:
                write(proc.stdin)
                proc.stdin.close()
                whole = True
            except BrokenPipeError:
                pass  # age ended before its input did; its exit code and its own words say why
            finally:
                if not whole:
                    # Half a tar is never sealed as if it were all of it.
                    proc.kill()
                    with contextlib.suppress(BrokenPipeError):
                        proc.stdin.close()
                code = proc.wait()
            if code != 0 or not whole:
                said.seek(0)
                raise RuntimeError(f"age failed (exit {code}): {said.read().decode(errors='replace').strip()}")
        os.replace(tmp, out)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return out


def archive(policy: Policy, *, root: Path = Path("/"), out_dir: Path | None = None, age=None,
            now: datetime | None = None) -> Path:
    rules = policy.data["backups"]
    state = policy.data["brokers"]["state"]
    out_dir = out_dir or Path(state["backups"])
    out_dir.mkdir(parents=True, exist_ok=True)
    now = now or datetime.now(timezone.utc)
    with tempfile.TemporaryDirectory() as tmp:
        snap = None
        db = root / state["policy_db"].lstrip("/")
        if db.exists():
            snap = snapshot(db, Path(tmp) / "policy.db")
        out = out_dir / f"hermes-{now.strftime('%Y%m%d-%H%M%S')}.tar.gz.age"
        encrypt(lambda to: build_tar(policy, to, root=root, store_snapshot=snap),
                root / rules["age_recipient_file"].lstrip("/"), out, age)
    _prune(out_dir, "hermes-*.tar.gz.age", rules["archive_keep_days"])
    return out


def archive_own(policy: Policy, *, root: Path = Path("/"), out_dir: Path | None = None, age=None,
                now: datetime | None = None) -> Path | None:
    """Patrick's own Hermes on the VM (backups.own), in an archive of its own
    beside the Bots'. None when no folder it names is on this VM."""
    rules = policy.data["backups"]
    own = rules["own"]
    if not any((root / inc.lstrip("/")).is_dir() for inc in own["include"]):
        return None
    out_dir = out_dir or Path(policy.data["brokers"]["state"]["backups"])
    out_dir.mkdir(parents=True, exist_ok=True)
    now = now or datetime.now(timezone.utc)
    out = out_dir / f"{own['name']}-{now.strftime('%Y%m%d-%H%M%S')}.tar.gz.age"
    encrypt(lambda to: build_tar(policy, to, root=root, include=own["include"]),
            root / rules["age_recipient_file"].lstrip("/"), out, age)
    _prune(out_dir, f"{own['name']}-*.tar.gz.age", rules["archive_keep_days"])
    return out


def _prune(out_dir: Path, glob: str, keep_days: int) -> None:
    cutoff = time.time() - keep_days * 86400
    for old in out_dir.glob(glob):
        if old.stat().st_mtime < cutoff:
            old.unlink()


def nightly(policy: Policy, owner: tuple[int, int], *, root: Path = Path("/"), out_dir: Path | None = None,
            age=None, chown: Callable[[Path, int, int], None] = os.chown) -> list[Path | None]:
    """The 3:30 AM run: the Bots' archive, then Patrick's own Hermes's (None
    when it is not on this VM), each born 0440 (encrypt) and given to
    tw-backup."""
    # What a run that was killed had written so far: it is never a backup, and
    # this unit runs one at a time, so nothing is still writing one.
    for part in (out_dir or Path(policy.data["brokers"]["state"]["backups"])).glob("*.tar.gz.tmp"):
        part.unlink()
    made = [archive(policy, root=root, out_dir=out_dir, age=age),
            archive_own(policy, root=root, out_dir=out_dir, age=age)]
    for out in made:
        if out is not None:
            chown(out, *owner)
    return made


# Whose files a restore may put back. Anything else is refused.
RESTORE_OWNERS = ("hermes", "tw-policy", "patrick-hermes")


def _owner(m: tarfile.TarInfo) -> tuple[int, int]:
    import grp
    import pwd
    if m.uname not in RESTORE_OWNERS:
        raise ValueError(f"{m.name} belongs to {m.uname or m.uid}; a restore puts back only {', '.join(RESTORE_OWNERS)}'s files")
    return pwd.getpwnam(m.uname).pw_uid, grp.getgrnam(m.gname or m.uname).gr_gid


def restore(policy: Policy, tar_path: Path, *, root: Path = Path("/"),
            mark_restored: Callable[[Path], dict] | None = None,
            owner: Callable[[tarfile.TarInfo], tuple[int, int]] = _owner,
            chown: Callable[[Path, int, int], None] = os.chown) -> dict:
    """Put a decrypted archive back, each file under its own owner. Refuses
    members that climb out, links, other owners, and anything the archive
    should never have held; a refusal comes before any file is written."""
    rules = policy.data["backups"]
    allowed = [inc.lstrip("/") for inc in (*rules["include"], *rules["own"]["include"])] + ["srv/tw/policy"]
    restored = 0
    with tarfile.open(tar_path, "r:gz") as tar:
        members = []
        for m in tar.getmembers():
            if m.name == "MANIFEST.json":
                continue
            if m.name.startswith("/") or ".." in Path(m.name).parts:
                raise ValueError(f"{m.name} climbs out; this archive is not restored")
            if not m.isfile():
                raise ValueError(f"{m.name} is not a plain file; this archive is not restored")
            if not any(m.name == a or m.name.startswith(a + "/") for a in allowed):
                raise ValueError(f"{m.name} is outside what a backup holds; this archive is not restored")
            if excluded(m.name, False, rules) and m.name != STORE_IN_ARCHIVE:
                raise ValueError(f"{m.name} should never be in a backup; this archive is not restored")
            if any(excluded("/".join(Path(m.name).parts[:i]), True, rules) for i in range(1, len(Path(m.name).parts))):
                raise ValueError(f"{m.name} is in a folder a backup leaves out; this archive is not restored")
            members.append((m, owner(m)))
        for m, (uid, gid) in members:
            dest = root / m.name
            missing = []
            d = dest.parent
            while not d.exists():
                missing.append(d)
                d = d.parent
            for d in reversed(missing):
                d.mkdir(mode=0o700)
                chown(d, uid, gid)
            tmp = dest.with_name(dest.name + ".restoring")
            with tar.extractfile(m) as src, open(tmp, "wb") as f:
                shutil.copyfileobj(src, f)
            chown(tmp, uid, gid)
            os.chmod(tmp, m.mode & 0o777)
            os.replace(tmp, dest)
            restored += 1
    db = root / policy.data["brokers"]["state"]["policy_db"].lstrip("/")
    for side in (db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm")):
        if side.exists():
            side.unlink()
    marked = (mark_restored or _mark_restored)(db) if db.exists() else {"killed": 0}
    return {"restored": restored, **marked}


def _mark_restored(db: Path) -> dict:
    from .policy_service import PolicyService
    svc = PolicyService(db, Policy.load())
    try:
        return svc.mark_restored("root", {})
    finally:
        svc.db.close()


def main(argv: list[str]) -> int:
    if os.geteuid() != 0:
        print("backups run as root from tw-backup.timer, and restores by Patrick with sudo")
        return 2
    policy = Policy.load()
    state = policy.data["brokers"]["state"]
    rules = policy.data["backups"]
    if argv[:1] == ["snapshot"]:
        name = datetime.now(timezone.utc).strftime("policy-%Y%m%d-%H%M.db")
        out = snapshot(Path(state["policy_db"]), Path(state["snapshots"]) / name)
        prune_snapshots(Path(state["snapshots"]), rules["snapshot_keep_hourly"], rules["snapshot_keep_daily"])
        print(f"PASS snapshot {out}")
    elif argv[:1] == ["archive"]:
        import grp
        import pwd
        owner = (pwd.getpwnam("tw-backup").pw_uid, grp.getgrnam("tw-backup").gr_gid)
        for out in nightly(policy, owner):
            if out is None:
                print(f"SKIP Patrick's own Hermes: none of {', '.join(rules['own']['include'])} is on this VM")
                continue
            print(f"PASS archive {out} ({out.stat().st_size} bytes)")
    elif argv[:1] == ["restore"] and len(argv) == 2:
        running = [u for u in ("tw-policy", "tw-git", "tw-files", "tw-proxy", "tw-hermes-gateway")
                   if subprocess.run(["systemctl", "is-active", "--quiet", f"{u}.service"]).returncode == 0]
        for user in ("hermes", rules["own"]["user"]):
            user_unit = ["systemctl", f"--machine={user}@.host", "--user", "is-active", "--quiet", "hermes-gateway.service"]
            if subprocess.run(user_unit, capture_output=True).returncode == 0:
                running.append(f"the {user} user's own hermes-gateway unit")
        if running:
            print(f"STOP: {', '.join(running)} still running; stop them first so nothing writes while files go back")
            return 2
        try:
            out = restore(policy, Path(argv[1]))
        except ValueError as e:
            print(f"FAIL {e}")
            return 1
        print(f"PASS restored {out['restored']} files; {out['killed']} Main, publish or cutover records are dead")
    else:
        print("usage: python3 -I -m thornswood_brokers.backup snapshot|archive|restore <decrypted.tar.gz>")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

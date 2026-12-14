"""Turns off the hand-made backup job for Patrick's own Hermes (Thornswood #9086).

Since 14 Dec 2026 tw-backup writes Patrick's own Hermes's nightly archive
(backups.own in the policy, backup.archive_own) and tw-offsite sends it to
Drive. Before that, a job made by hand on the VM, written down in no
repository, wrote one at 3:10 AM, and a task on One pulled it down and sent
it to Drive. That task failed from 2 Dec 2026 and flashed a window at every
sign-in on One, and nothing Hermes runs on One now.

deploy/install.sh runs this as root after the backups are in place:

    python3 -I own_backup_jobs.py <user> <report file>

  - In the user's crontab, a line that runs something and names a backup or
    an age archive is turned into a comment that starts with MARK, so it runs
    no more and can be read and put back by hand. Every other line is kept
    as it was.
  - Any other job that names a backup of that user (a line in the system's
    cron files, a timer, a Hermes cron job of that user's) is only named:
    turning it off is for a person who reads it first.

The report file says where each one is, never what it runs: the follower
puts it on the ledger with the install's result (vm_report.own_backup).
Exit 0 when the report was written, 2 on a bad call.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable

MARK = "# off since TWHermesAgents' own backup (Thornswood #9086): "
NAMES_A_BACKUP = re.compile(r"backup|\.tar\.gz\.age\b|\bage\s+(?:-e\b|--encrypt\b|-r\b|-R\b)", re.IGNORECASE)
# A crontab line that sets a variable runs nothing.
SETS_A_VARIABLE = re.compile(r"^\s*[A-Za-z_][A-Za-z0-9_]*\s*=")
JOB_ID = re.compile(r"^[0-9a-f]{6,40}$")
# The VM's own jobs, from this repository, which are never named here.
OURS = ("tw-backup", "tw-offsite", "tw-snapshot")


def retire_crontab(text: str) -> tuple[str, list[int]]:
    """The crontab with each line that runs a backup turned into a MARK
    comment, and the numbers (from 1) of those lines."""
    out, retired = [], []
    for n, line in enumerate(text.splitlines(), 1):
        bare = line.strip()
        if bare and not bare.startswith("#") and not SETS_A_VARIABLE.match(bare) and NAMES_A_BACKUP.search(bare):
            out.append(MARK + line)
            retired.append(n)
        else:
            out.append(line)
    return ("\n".join(out) + "\n") if out else "", retired


def cron_files(root: Path, user: str) -> list[str]:
    """Lines of the system's cron files that name a backup and the user."""
    found = []
    files = [root / "etc/crontab", *sorted((root / "etc/cron.d").glob("*"))]
    files += [p for p in sorted((root / "var/spool/cron/crontabs").glob("*")) if p.name != user]
    for f in files:
        if not f.is_file():
            continue
        try:
            lines = f.read_text(errors="replace").splitlines()
        except OSError:
            continue
        for n, line in enumerate(lines, 1):
            bare = line.strip()
            if bare and not bare.startswith("#") and user in bare and NAMES_A_BACKUP.search(bare) \
                    and not any(o in bare for o in OURS):
                found.append(f"/{f.relative_to(root).as_posix()} line {n}")
    return found


def timers(root: Path, home: Path) -> list[str]:
    """Timers, the system's and the user's own, whose name names a backup, other than ours."""
    found = []
    for d in (root / "etc/systemd/system", home / ".config/systemd/user"):
        for t in sorted(d.rglob("*.timer")) if d.is_dir() else []:
            if "backup" in t.name.lower() and t.stem not in OURS:
                found.append(f"timer {t.name}")
    return sorted(set(found))


def hermes_jobs(home: Path) -> list[str]:
    """The user's Hermes cron jobs, in any profile, that name a backup: by id only."""
    found = []
    hermes = home / ".hermes"
    for jobs in [hermes / "cron/jobs.json", *sorted(hermes.glob("profiles/*/cron/jobs.json"))]:
        try:
            data = json.loads(jobs.read_text())
        except (OSError, ValueError):
            continue
        listed = data.get("jobs") if isinstance(data, dict) else data
        for job in listed if isinstance(listed, list) else []:
            if not isinstance(job, dict):
                continue
            jid = str(job.get("id") or "")
            if JOB_ID.match(jid) and NAMES_A_BACKUP.search(json.dumps(job)):
                found.append(f"Hermes job {jid}")
    return found


def run(user: str, report: Path, *, root: Path = Path("/"), home: Path | None = None,
        read_crontab: Callable[[str], str | None] | None = None,
        write_crontab: Callable[[str, str], None] | None = None) -> dict:
    read_crontab = read_crontab or _read_crontab
    write_crontab = write_crontab or _write_crontab
    retired = []
    text = read_crontab(user)
    if text is not None:
        new, lines = retire_crontab(text)
        if lines:
            write_crontab(user, new)
            retired = [f"crontab of {user} line {n}" for n in lines]
    home = home or root / "home" / user
    left = cron_files(root, user) + timers(root, home) + hermes_jobs(home)
    out = {"retired": retired, "left": left}
    # Root's alone: the follower, which runs as root, reads it.
    tmp = report.with_name(report.name + ".new")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(out) + "\n")
    os.replace(tmp, report)
    return out


def _read_crontab(user: str) -> str | None:
    """The user's crontab, or None when it has none or this VM has no cron."""
    try:
        r = subprocess.run(["crontab", "-l", "-u", user], capture_output=True, text=True)
    except FileNotFoundError:
        return None
    return r.stdout if r.returncode == 0 else None


def _write_crontab(user: str, text: str) -> None:
    subprocess.run(["crontab", "-u", user, "-"], input=text, text=True, check=True, capture_output=True)


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: python3 -I own_backup_jobs.py <user> <report file>")
        return 2
    user, report = argv
    if not re.match(r"^[a-z_][a-z0-9_-]{0,31}$", user):
        print(f"{user!r} is not a user name")
        return 2
    import pwd
    try:
        home = Path(pwd.getpwnam(user).pw_dir)
    except KeyError:
        Path(report).write_text(json.dumps({"retired": [], "left": []}) + "\n")
        print(f"SKIP no {user} user, so no job of its to turn off")
        return 0
    out = run(user, Path(report), home=home)
    for r in out["retired"]:
        print(f"PASS turned off the hand-made backup job in the {r}; tw-backup makes this archive now")
    for r in out["left"]:
        print(f"LEFT {r} names a backup of {user}; read it and turn it off by hand")
    if not out["retired"] and not out["left"]:
        print(f"PASS no hand-made backup job of {user} is left; tw-backup makes its archive")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

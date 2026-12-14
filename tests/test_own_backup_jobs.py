"""The install turns off the hand-made backup job for Patrick's own Hermes
(Thornswood #9086): tw-backup makes that archive now and tw-offsite sends it
to Drive, so the job made by hand on the VM for a task on One to pull is
turned into a marked comment, and any other job that names a backup is only
named. Only where each is goes out, never what it runs.
"""

from __future__ import annotations

import sys as _sys
import unittest as _unittest

if not _sys.platform.startswith("linux"):
    raise _unittest.SkipTest("the install runs only on the Oracle VM; its tests run there")

import json
import os
import tempfile
import unittest
from pathlib import Path

from helpers import REPO, policy

from thornswood_brokers import own_backup_jobs as jobs

CRONTAB = """# m h  dom mon dow   command
PATH=/usr/local/bin:/usr/bin:/bin
BACKUP_DIR=/home/patrick-hermes/backups
10 3 * * * /home/patrick-hermes/bin/hermes-backup.sh >> /home/patrick-hermes/backups/log 2>&1
*/5 * * * * /home/patrick-hermes/bin/check-mail.sh
0 4 * * * tar czf - .hermes | age -r age1qqqq > /home/patrick-hermes/x.tar.gz.age
# 0 5 * * * an old backup line, already a comment
"""


class Crontab(unittest.TestCase):
    def test_only_lines_that_run_a_backup_are_turned_off(self):
        new, lines = jobs.retire_crontab(CRONTAB)
        self.assertEqual(lines, [4, 6])
        out = new.splitlines()
        self.assertTrue(out[3].startswith(jobs.MARK + "10 3 * * *"))
        self.assertTrue(out[5].startswith(jobs.MARK + "0 4 * * *"))
        # Everything else is kept as it was: the variable, the mail check, the comments.
        for n in (0, 1, 2, 4, 6):
            self.assertEqual(out[n], CRONTAB.splitlines()[n])

    def test_a_crontab_with_nothing_to_turn_off_is_not_written(self):
        written = []
        t = Path(tempfile.mkdtemp())
        out = jobs.run("patrick-hermes", t / "own.json", root=t, home=t / "home",
                       read_crontab=lambda u: "*/5 * * * * /bin/true\n",
                       write_crontab=lambda u, text: written.append(text))
        self.assertEqual(written, [])
        self.assertEqual(out, {"retired": [], "left": []})
        self.assertEqual(json.loads((t / "own.json").read_text()), {"retired": [], "left": []})
        if os.name == "posix":  # Windows keeps no such mode; the report is written on the VM
            self.assertEqual((t / "own.json").stat().st_mode & 0o777, 0o600, "root's alone; the follower reads it")

    def test_the_users_crontab_is_written_back_and_named_by_line(self):
        written = []
        t = Path(tempfile.mkdtemp())
        out = jobs.run("patrick-hermes", t / "own.json", root=t, home=t / "home",
                       read_crontab=lambda u: CRONTAB, write_crontab=lambda u, text: written.append((u, text)))
        self.assertEqual(out["retired"], ["crontab of patrick-hermes line 4", "crontab of patrick-hermes line 6"])
        self.assertEqual(written[0][0], "patrick-hermes")
        self.assertEqual(written[0][1].count(jobs.MARK), 2)
        # Run again on what was written: nothing more is turned off.
        again = jobs.run("patrick-hermes", t / "own.json", root=t, home=t / "home",
                         read_crontab=lambda u: written[0][1], write_crontab=lambda u, text: written.append((u, text)))
        self.assertEqual(again["retired"], [])
        self.assertEqual(len(written), 1)

    def test_no_crontab_or_no_cron_is_nothing_to_turn_off(self):
        t = Path(tempfile.mkdtemp())
        out = jobs.run("patrick-hermes", t / "own.json", root=t, home=t / "home",
                       read_crontab=lambda u: None, write_crontab=lambda u, text: self.fail("nothing to write"))
        self.assertEqual(out, {"retired": [], "left": []})


class OtherJobs(unittest.TestCase):
    def setUp(self):
        self.t = Path(tempfile.mkdtemp())
        self.home = self.t / "home/patrick-hermes"

    def run_(self):
        return jobs.run("patrick-hermes", self.t / "own.json", root=self.t, home=self.home,
                        read_crontab=lambda u: None, write_crontab=lambda u, text: None)

    def test_a_system_cron_line_a_timer_and_a_hermes_job_are_only_named(self):
        crond = self.t / "etc/cron.d"
        crond.mkdir(parents=True)
        (crond / "own-hermes").write_text("SHELL=/bin/sh\n10 3 * * * patrick-hermes /usr/local/bin/backup-own.sh\n")
        (crond / "tw").write_text("30 3 * * * root /opt/thornswood-hermes/bin/tw-backup archive\n")
        timers = self.home / ".config/systemd/user"
        timers.mkdir(parents=True)
        (timers / "hermes-backup.timer").write_text("[Timer]\n")
        (self.t / "etc/systemd/system").mkdir(parents=True)
        (self.t / "etc/systemd/system/tw-backup.timer").write_text("[Timer]\n")
        cron = self.home / ".hermes/cron"
        cron.mkdir(parents=True)
        (cron / "jobs.json").write_text(json.dumps({"jobs": [
            {"id": "0a1b2c3d4e5f", "name": "nightly backup", "prompt": "make the backup"},
            {"id": "ffeeddccbbaa", "name": "morning brief", "prompt": "say hello"},
            {"id": "not an id; rm -rf /", "name": "backup"}]}))
        out = self.run_()
        self.assertEqual(out["retired"], [])
        self.assertEqual(out["left"], ["/etc/cron.d/own-hermes line 2", "timer hermes-backup.timer",
                                       "Hermes job 0a1b2c3d4e5f"])
        # The report holds places only: never a command, a path in a command, or a prompt.
        text = (self.t / "own.json").read_text()
        for never in ("backup-own.sh", "make the backup", "rm -rf"):
            self.assertNotIn(never, text)

    def test_what_it_names_is_in_the_form_tw_git_takes(self):
        from thornswood_brokers.vm_report import OWN_LEFT, OWN_RETIRED
        self.assertTrue(OWN_RETIRED.match("crontab of patrick-hermes line 4"))
        for place in ("/etc/cron.d/own-hermes line 2", "/var/spool/cron/crontabs/root line 7",
                      "timer hermes-backup.timer", "Hermes job 0a1b2c3d4e5f"):
            self.assertTrue(OWN_LEFT.match(place), place)


class TheInstall(unittest.TestCase):
    def test_the_install_runs_it_for_the_user_the_policy_names(self):
        text = (REPO / "deploy/install.sh").read_text()
        self.assertIn('own_user="$(pol backups.own.user)"', text)
        self.assertIn('python3 -I "$here/src/thornswood_brokers/own_backup_jobs.py" "$own_user" "$own_file"', text)
        p = policy().data
        self.assertEqual(p["backups"]["own"]["user"], "patrick-hermes")
        self.assertEqual(p["follow_main"]["own_backup_file"], "/var/lib/thornswood/own-backup.json")

    def test_it_runs_as_a_script_with_nothing_but_the_standard_library(self):
        import ast
        tree = ast.parse((REPO / "src/thornswood_brokers/own_backup_jobs.py").read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                self.assertNotIn(node.module, ("thornswood_brokers", "thornswood_guard"), "python3 -I finds no package")
                self.assertEqual(node.level, 0)


if __name__ == "__main__":
    unittest.main()

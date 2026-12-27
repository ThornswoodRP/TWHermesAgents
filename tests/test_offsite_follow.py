"""The VM on its own (#2862, Patrick's answers on 31 Oct): it follows main by
itself, copies every backup to Google Drive, and takes the game box's
nightly through a drop the box can only add to.
"""

from __future__ import annotations

import sys as _sys
import unittest as _unittest

if not _sys.platform.startswith("linux"):
    raise _unittest.SkipTest("the VM's services run only on the Oracle VM; their tests run there")

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from helpers import REPO, policy

from thornswood_brokers import follow_main, offsite

UNITS = REPO / "deploy" / "systemd"


def unit(name: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for line in (UNITS / name).read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            k, _, v = line.partition("=")
            out.setdefault(k, []).append(v)
    return out


def drop(folder: Path, name: str, data: bytes, sha: str | None = None, size: int | None = None) -> Path:
    """The marker the box sends since #6895: empty, its sha256 and size in its name."""
    (folder / name).write_bytes(data)
    sha = hashlib.sha256(data).hexdigest() if sha is None else sha
    mark = folder / f"{name}.{sha}.{len(data) if size is None else size}.done"
    mark.write_bytes(b"")
    return mark


class Intake(unittest.TestCase):
    def setUp(self):
        t = Path(tempfile.mkdtemp())
        self.drop, self.store, self.rejected = t / "in", t / "store", t / "rejected"
        self.drop.mkdir()
        self.store.mkdir()

    def test_a_whole_drop_is_taken_and_leaves_the_jail(self):
        drop(self.drop, "thornswood-20261101-031500.zip.enc", b"encrypted bytes")
        taken, problems = offsite.intake(self.drop, self.store, self.rejected)
        self.assertEqual((taken, problems), (["thornswood-20261101-031500.zip.enc"], []))
        self.assertEqual(list(self.drop.iterdir()), [])
        f = self.store / "thornswood-20261101-031500.zip.enc"
        self.assertEqual(f.read_bytes(), b"encrypted bytes")
        self.assertEqual(f.stat().st_mode & 0o777, 0o440)

    def test_a_marker_that_says_it_in_its_name_is_taken_with_its_body_empty(self):
        # 26 Nov 2026 (#6895): the intake read a marker the box was still
        # writing, found no "<sha256> <size>" in it and set a whole backup
        # aside. A marker whose name says it is complete the moment it exists.
        drop(self.drop, "thornswood-20261120-011502.zip.enc", b"encrypted bytes")
        taken, problems = offsite.intake(self.drop, self.store, self.rejected)
        self.assertEqual((taken, problems), (["thornswood-20261120-011502.zip.enc"], []))
        self.assertEqual(list(self.drop.iterdir()), [])
        self.assertEqual((self.store / "thornswood-20261120-011502.zip.enc").read_bytes(), b"encrypted bytes")

    def test_a_named_marker_that_does_not_match_its_file_sets_both_aside(self):
        drop(self.drop, "thornswood-20261120-011502.zip.enc", b"cut short", size=999)
        drop(self.drop, "thornswood-20261121-011502.zip.enc", b"other", sha="0" * 64)
        taken, problems = offsite.intake(self.drop, self.store, self.rejected)
        self.assertEqual(taken, [])
        self.assertEqual(len(problems), 2)
        self.assertTrue(all("is not the file its marker names" in p for p in problems))
        self.assertEqual(list(self.store.iterdir()), [])
        self.assertEqual(len(list(self.rejected.iterdir())), 4)

    def test_a_named_marker_for_a_name_the_box_never_gives_is_set_aside(self):
        (self.drop / ("x.zip.enc." + "a" * 64 + ".5.done")).write_bytes(b"")
        taken, problems = offsite.intake(self.drop, self.store, self.rejected)
        self.assertEqual(taken, [])
        self.assertEqual(len(problems), 1)
        self.assertEqual(list(self.store.iterdir()), [])

    def test_a_file_still_arriving_waits_for_its_marker(self):
        (self.drop / "thornswood-20261101-031500.zip.enc").write_bytes(b"half")
        self.assertEqual(offsite.intake(self.drop, self.store, self.rejected), ([], []))
        self.assertTrue((self.drop / "thornswood-20261101-031500.zip.enc").exists())

    def test_a_file_that_is_not_what_its_marker_says_is_set_aside(self):
        drop(self.drop, "thornswood-20261101-031500.zip.enc", b"cut short", sha="0" * 64, size=999)
        taken, problems = offsite.intake(self.drop, self.store, self.rejected)
        self.assertEqual(taken, [])
        self.assertIn("is not the file its marker names", problems[0])
        self.assertEqual(list(self.store.iterdir()), [])
        self.assertEqual(len(list(self.rejected.iterdir())), 2)

    def test_only_a_name_the_box_gives_a_backup_is_taken(self):
        for bad in ("thornswood-20261101-031500.zip", "../x.zip.enc", "notes.txt"):
            (self.drop / (Path(bad).name + ".done")).write_text("x")
        taken, problems = offsite.intake(self.drop, self.store, self.rejected)
        self.assertEqual(taken, [])
        self.assertEqual(len(problems), 3)
        self.assertEqual(list(self.store.iterdir()), [])

    def test_a_marker_that_names_nothing_in_its_name_is_set_aside_with_its_file(self):
        # The "<sha256> <size>" body the box sent before 26 Nov 2026 is
        # never read: a marker being written can be read half done (#6895).
        name = "thornswood-20261101-031500.zip.enc"
        (self.drop / name).write_bytes(b"encrypted bytes")
        (self.drop / (name + ".done")).write_text(hashlib.sha256(b"encrypted bytes").hexdigest() + " 15\n")
        taken, problems = offsite.intake(self.drop, self.store, self.rejected)
        self.assertEqual(taken, [])
        self.assertIn("is not a marker the box sends", problems[0])
        self.assertEqual(list(self.drop.iterdir()), [])
        self.assertEqual(len(list(self.rejected.iterdir())), 2)

    def test_a_marker_whose_file_is_not_there_is_set_aside(self):
        (self.drop / ("thornswood-20261101-031500.zip.enc." + "a" * 64 + ".5.done")).write_bytes(b"")
        taken, problems = offsite.intake(self.drop, self.store, self.rejected)
        self.assertEqual(taken, [])
        self.assertIn("the file is not", problems[0])
        self.assertEqual(list(self.drop.iterdir()), [])

    def test_the_same_backup_sent_twice_keeps_the_first(self):
        drop(self.drop, "thornswood-20261101-031500.zip.enc", b"first")
        offsite.intake(self.drop, self.store, self.rejected)
        drop(self.drop, "thornswood-20261101-031500.zip.enc", b"other bytes")
        taken, problems = offsite.intake(self.drop, self.store, self.rejected)
        self.assertEqual(taken, [])
        self.assertIn("the first is kept", problems[0])
        self.assertEqual((self.store / "thornswood-20261101-031500.zip.enc").read_bytes(), b"first")


class Copy(unittest.TestCase):
    def setUp(self):
        self.t = Path(tempfile.mkdtemp())
        self.p = policy()
        self.p.data["brokers"]["state"]["backups"] = str(self.t / "backups")
        r = self.p.data["backups"]["offsite"]
        r["box_store"] = str(self.t / "boxbackups")
        r["rclone_config"] = str(self.t / "rclone.conf")
        for d in ("backups", "boxbackups"):
            (self.t / d).mkdir()
        self.calls = []

    def run_(self, args, **kw):
        self.calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    def own(self, name="patrick-hermes-20261101-093000.tar.gz.age"):
        (self.t / "backups" / name).write_bytes(b"p")

    def test_every_kind_goes_to_drive_and_old_drive_copies_go(self):
        (self.t / "rclone.conf").write_text("[thornswood-gdrive]\ntype = drive\n")
        (self.t / "backups" / "hermes-20261101-093000.tar.gz.age").write_bytes(b"a")
        self.own()
        (self.t / "boxbackups" / "thornswood-20261101-031500.zip.enc").write_bytes(b"b")
        lines, problems = offsite.copy(self.p, run=self.run_)
        self.assertEqual(problems, [])
        copies = [c for c in self.calls if c[1] == "copy"]
        # Patrick's own Hermes goes to the Drive folder One's task used until 14 Dec (Thornswood #9086).
        self.assertEqual([c[3] for c in copies], ["thornswood-gdrive:Thornswood-Hermes-Backups",
                                                  "thornswood-gdrive:Thornswood-Hermes-Backups/patrick-hermes",
                                                  "thornswood-gdrive:Thornswood-Box-Backups"])
        self.assertEqual([c[2] for c in copies[:2]], [str(self.t / "backups")] * 2)
        self.assertTrue(all("--config" in c and str(self.t / "rclone.conf") in c for c in self.calls))
        deletes = [c for c in self.calls if c[1] == "delete"]
        # The VM's own 90 days; the box's 30, as the public privacy page promises.
        self.assertEqual([c[c.index("--min-age") + 1] for c in deletes], ["90d", "90d", "30d"])
        # Only names the backups have are ever copied or deleted.
        self.assertEqual([c[c.index("--include") + 1] for c in self.calls],
                         ["hermes-*.tar.gz.age", "hermes-*.tar.gz.age",
                          "patrick-hermes-*.tar.gz.age", "patrick-hermes-*.tar.gz.age",
                          "thornswood-*.zip.enc", "thornswood-*.zip.enc"])
        self.assertIn(f"PASS Patrick's own Hermes's newest backup arrived in {self.t / 'backups'} 0 hours ago", lines)

    def test_the_bots_include_never_takes_patricks_archives_or_the_other_way(self):
        # rclone and Path.glob both match a pattern against the whole name.
        import fnmatch
        self.assertFalse(fnmatch.fnmatchcase("patrick-hermes-20261101-093000.tar.gz.age", "hermes-*.tar.gz.age"))
        self.assertFalse(offsite.HERMES_NAME.match("patrick-hermes-20261101-093000.tar.gz.age"))
        self.assertFalse(offsite.own_name(self.p).match("hermes-20261101-093000.tar.gz.age"))
        self.assertTrue(offsite.own_name(self.p).match("patrick-hermes-20261101-093000.tar.gz.age"))

    def test_a_drive_folder_no_copy_has_made_yet_is_not_a_failure(self):
        # 1 Nov on the VM: the box had sent nothing yet, so the copy made no
        # Drive folder and rclone delete said exit 3, directory not found.
        (self.t / "rclone.conf").write_text("x")
        (self.t / "backups" / "hermes-20261101-093000.tar.gz.age").write_bytes(b"a")

        def run(args, **kw):
            self.calls.append(args)
            missing = args[1] == "delete" and args[2].endswith("Thornswood-Box-Backups")
            return subprocess.CompletedProcess(args, 3 if missing else 0, "", "directory not found" if missing else "")

        self.own()
        lines, problems = offsite.copy(self.p, run=run)
        self.assertFalse([p for p in problems if "rclone" in p], problems)
        self.assertIn("PASS nothing of the box's is on Drive in thornswood-gdrive:Thornswood-Box-Backups yet, "
                      "so nothing there is older than 30 days", lines)
        # The box's missing nightly is still a failure of its own.
        self.assertEqual(problems, [f"the box's backups: there is none in {self.t / 'boxbackups'}"])

    def test_any_other_rclone_delete_failure_still_fails(self):
        (self.t / "rclone.conf").write_text("x")

        def run(args, **kw):
            self.calls.append(args)
            return subprocess.CompletedProcess(args, 1 if args[1] == "delete" else 0, "", "")

        lines, problems = offsite.copy(self.p, run=run)
        self.assertEqual(len([p for p in problems if "could not delete" in p]), 3, problems)

    # What rclone 1.60.1 writes when Google refuses a piece of a file (#342).
    REFUSED = ("2026/12/23 04:34:40 ERROR : hermes-20261223-103014.tar.gz.age: Failed to copy: googleapi: got HTTP "
               "response code 429 with body: <html><head><title>Sorry...</title><style> body { font-family: verdana; }"
               "</style></head><body><h1>We're sorry...</h1><p>... but your computer or network may be sending "
               "automated queries. To protect our users, we can't process your request right now.</p>"
               '<div style="margin-left: 4em;">See <a href="https://support.google.com/websearch/answer/86640">Google '
               "Help</a> for more information.<br/><br/></div></body></html>\n"
               "2026/12/23 04:34:40 ERROR : Attempt 1/3 failed with 1 errors\n")

    def test_each_file_goes_to_drive_in_one_request(self):
        (self.t / "rclone.conf").write_text("x")
        offsite.copy(self.p, run=self.run_)
        copies = [c for c in self.calls if c[1] == "copy"]
        self.assertEqual([c[c.index("--drive-upload-cutoff") + 1] for c in copies], ["6T"] * 3)

    def test_a_refusal_is_said_whole_without_its_page(self):
        (self.t / "rclone.conf").write_text("x")
        run = lambda args, **kw: subprocess.CompletedProcess(args, 1 if args[1] == "copy" else 0, "", self.REFUSED * 3)
        _, problems = offsite.copy(self.p, run=run)
        p = next(p for p in problems if "could not copy the VM's" in p)
        for part in ("(exit 1)", "HTTP response code 429", "may be sending automated queries", "Attempt 1/3 failed"):
            self.assertIn(part, p)
        self.assertNotIn("<", p)
        self.assertNotIn("verdana", p)

    def test_a_copy_that_worked_only_on_a_later_go_says_so(self):
        (self.t / "rclone.conf").write_text("x")
        run = lambda args, **kw: subprocess.CompletedProcess(args, 0, "", self.REFUSED if args[1] == "copy" else "")
        lines, problems = offsite.copy(self.p, run=run)
        self.assertFalse([p for p in problems if "rclone" in p])
        self.assertEqual(len([l for l in lines if l.startswith("NOTE") and "429" in l]), 3)

    def test_no_sign_in_yet_is_a_failure_that_says_so(self):
        (self.t / "backups" / "hermes-20261101-093000.tar.gz.age").write_bytes(b"a")
        (self.t / "boxbackups" / "thornswood-20261101-031500.zip.enc").write_bytes(b"b")
        lines, problems = offsite.copy(self.p, run=self.run_)
        self.assertEqual(self.calls, [])
        self.assertIn("no Drive sign-in", problems[0])

    def test_a_missed_night_of_either_kind_fails(self):
        (self.t / "rclone.conf").write_text("x")
        old = self.t / "boxbackups" / "thornswood-20261029-031500.zip.enc"
        old.write_bytes(b"b")
        os.utime(old, (time.time() - 30 * 3600,) * 2)
        lines, problems = offsite.copy(self.p, run=self.run_)
        self.assertTrue(any("the VM's backups: there is none" in p for p in problems), problems)
        self.assertTrue(any("Patrick's own Hermes's backups: there is none" in p for p in problems), problems)
        self.assertTrue(any("the box's newest backup arrived 30 hours ago" in p for p in problems), problems)

    def test_the_box_copies_here_are_pruned_but_the_newest_seven_stay(self):
        (self.t / "rclone.conf").write_text("x")
        for day in range(1, 11):
            f = self.t / "boxbackups" / f"thornswood-202609{day:02d}-031500.zip.enc"
            f.write_bytes(b"b")
            os.utime(f, (time.time() - 60 * 86400,) * 2)
        offsite.copy(self.p, run=self.run_)
        self.assertEqual(len(list((self.t / "boxbackups").iterdir())), 7)


class TheDropJail(unittest.TestCase):
    def test_the_box_can_only_add(self):
        text = (REPO / "deploy" / "sshd" / "51-tw-boxdrop.conf").read_text()
        self.assertIn("Match User tw-boxdrop", text)
        self.assertIn("ChrootDirectory /srv/tw/boxdrop", text)
        force = [l.strip() for l in text.splitlines() if l.strip().startswith("ForceCommand")][0]
        self.assertIn("-u 0777", force)
        denied = force.split("-P ", 1)[1].split()[0].split(",")
        for req in ("read", "readdir", "opendir", "remove", "rename", "posix-rename", "setstat", "fsetstat",
                    "hardlink", "symlink", "copy-data"):
            self.assertIn(req, denied)
        for no in ("AllowTcpForwarding no", "X11Forwarding no", "PermitTTY no", "PasswordAuthentication no"):
            self.assertIn(no, text)

    def test_its_key_works_only_from_the_box(self):
        text = (REPO / "deploy" / "install.sh").read_text()
        self.assertIn("printf 'from=\"%s\",restrict %s\\n' \"$box_addr\"", text)
        self.assertIn("install -d -m 0730 -o root -g tw-boxdrop /srv/tw/boxdrop/in", text)
        self.assertEqual(policy().data["backups"]["offsite"]["box_address"], "165.217.135.167")

    def test_drive_and_the_units(self):
        self.assertEqual(unit("tw-offsite.service")["User"], ["tw-offsite"])
        # rclone saves the renewed sign-in beside its settings, so it can write
        # there. Until 27 Dec 2026 it could not, and said so in every copy.
        self.assertIn(str(Path(policy().data["backups"]["offsite"]["rclone_config"]).parent),
                      unit("tw-offsite.service")["ReadWritePaths"])
        self.assertEqual(unit("tw-offsite.service")["ExecStartPre"], ["+/opt/thornswood-hermes/bin/tw-offsite intake"])
        # Markers, not the folder: a PathChanged during a run is dropped
        # (12 Nov: 4 of 7 drops waited), a glob is looked at again after it.
        self.assertEqual(unit("tw-offsite.path")["PathExistsGlob"], ["/srv/tw/boxdrop/in/*.done"])
        self.assertNotIn("PathChanged", unit("tw-offsite.path"))
        self.assertEqual(unit("tw-offsite.timer")["OnCalendar"], ["*-*-* 04:30:00 America/Denver"])
        self.assertEqual(unit("tw-follow-main.timer")["OnUnitInactiveSec"], ["10min"])


class FakeVM:
    """Records each command the follower runs and answers it."""

    def __init__(self, tip: str, fail: dict[str, int] | None = None, apply_says: str = "",
                 on_install=None):
        self.tip = tip
        self.fail = fail or {}
        self.apply_says = apply_says  # what apply.py prints as hermes (its RELOAD line)
        self.on_install = on_install  # what deploy/install.sh does besides answering
        self.calls: list[list[str]] = []
        self.inputs: dict[int, bytes] = {}

    def __call__(self, args, **kw):
        self.calls.append(list(args))
        if "input" in kw:
            self.inputs[len(self.calls) - 1] = kw["input"]
        joined = " ".join(args)
        for needle, code in self.fail.items():
            if needle in joined:
                return subprocess.CompletedProcess(args, code, "", f"{needle} failed")
        out = ""
        if "rev-parse" in args:
            out = self.tip + "\n"
        if args[0] == "systemd-run":
            out = "Ran 412 tests in 30s\n\nOK\n"
        if "bundle" in args and "create" in args:
            return subprocess.CompletedProcess(args, 0, b"# v2 git bundle\n" + joined.encode(), b"")
        if args[0] == "runuser" and "apply.py" in joined:
            out = self.apply_says
            if isinstance(kw.get("input"), bytes):
                return subprocess.CompletedProcess(args, 0, out.encode(), b"")
        if self.on_install and joined.endswith(("deploy/install.sh " + self.tip)):
            self.on_install()
        return subprocess.CompletedProcess(args, 0, out, "")

    def ran(self, needle: str) -> list[str]:
        return [" ".join(c) for c in self.calls if needle in " ".join(c)]


OLD = "a" * 40
NEW = "b" * 40


class FollowMain(unittest.TestCase):
    def follower(self, vm: FakeVM, installed: str | None = OLD) -> follow_main.Follower:
        self.root = Path(tempfile.mkdtemp())
        self.said: list[str] = []
        # What tw-git is handed (vm_install); a test sets self.refuse_report to
        # have it not answer.
        self.reports: list[dict] = []
        self.refuse_report = False

        def report(args):
            if self.refuse_report:
                raise follow_main.wire.Refused("the broker at /run/tw/git/git.sock is not answering")
            self.reports.append(json.loads(json.dumps(args)))
            return {"ledger": 1, "board": None}
        self.drained = 0
        self.holds_ended = 0

        def drain():
            self.drained += 1

        def end_hold():
            self.holds_ended += 1
        f = follow_main.Follower(policy(), run=vm, root=self.root, say=self.said.append, report=report, drain=drain,
                                 end_hold=end_hold)
        if installed:
            (f.opt / "releases" / installed).mkdir(parents=True)
            (f.opt / "current").symlink_to(f.opt / "releases" / installed)
        return f

    def test_main_already_installed_does_nothing(self):
        vm = FakeVM(OLD)
        self.assertEqual(self.follower(vm).follow(), 0)
        self.assertEqual(vm.ran("install.sh"), [])
        self.assertEqual(vm.ran("systemd-run"), [])

    def test_a_release_its_run_recorded_as_installed_is_left_alone(self):
        vm = FakeVM(OLD)
        f = self.follower(vm)
        f.record(result="installed", installed=OLD, failed=None)
        self.assertEqual(f.follow(), 0)
        self.assertEqual(vm.ran("install.sh"), [])

    # 26 Nov 2026: the run for 6ac15c24 was stopped during its apply, after
    # deploy/install.sh had pointed current at it; every run after it read
    # current, did nothing, and the apply, reload and canary never ran.
    def test_a_release_current_points_at_that_no_run_finished_is_installed_again(self):
        vm = FakeVM(NEW)
        f = self.follower(vm, installed=NEW)
        (f.opt / "releases" / OLD).mkdir(parents=True)
        f.record(result="installed", installed=OLD, failed=None)
        self.assertEqual(f.follow(), 0, self.said)
        for step in ("systemd-run", "install.sh", "apply.py", "tw-reload-bots", "tw-canary"):
            self.assertTrue(vm.ran(step), f"{step} did not run: {vm.calls}")
        self.assertTrue(any("no run finished installing it" in s for s in self.said), self.said)
        self.assertEqual(json.loads(f.state_file.read_text())["installed"], NEW)
        self.assertEqual(self.reports[-1]["before"], OLD)

    def test_a_cut_short_release_that_fails_again_goes_back_to_the_last_finished_one(self):
        vm = FakeVM(NEW, fail={"tw-canary": 1})
        f = self.follower(vm, installed=NEW)
        (f.opt / "releases" / OLD).mkdir(parents=True)
        f.record(result="installed", installed=OLD, failed=None)
        self.assertEqual(f.follow(), 1, self.said)
        self.assertTrue(any(f"releases/{OLD}/deploy/install.sh {OLD}" in c for c in vm.ran("install.sh")), vm.calls)
        self.assertEqual(json.loads(f.state_file.read_text())["failed"], NEW)

    def test_a_new_merge_after_a_cut_short_release_starts_from_the_last_finished_one(self):
        # What the install keeps running and a put-back go by the release a
        # run last finished, never by one current points at half done.
        cut = "c" * 40
        vm = FakeVM(NEW, fail={"tw-canary": 1})
        f = self.follower(vm, installed=cut)
        (f.opt / "releases" / OLD).mkdir(parents=True)
        f.record(result="installed", installed=OLD, failed=None)
        self.assertEqual(f.follow(), 1, self.said)
        self.assertTrue(any(f"{cut[:12]} is current but no run finished installing it" in s
                            and "installing" not in s.split(";")[-1] for s in self.said), self.said)
        self.assertTrue(any(f"releases/{OLD}/deploy/install.sh {OLD}" in c for c in vm.ran("install.sh")), vm.calls)
        self.assertEqual(self.reports[-1]["before"], OLD)

    def test_a_new_commit_is_tested_installed_applied_restarted_and_checked_in_that_order(self):
        vm = FakeVM(NEW)
        f = self.follower(vm)
        self.assertEqual(f.follow(), 0, self.said)
        order = [i for i, c in enumerate(vm.calls) for k in ("systemd-run", "install.sh", "runuser", "tw-reload-bots", "tw-canary")
                 if k in " ".join(c)]
        self.assertEqual(len(order), 5, vm.calls)
        self.assertEqual(order, sorted(order))
        self.assertEqual(len(vm.ran("install.sh")), 1)
        self.assertIn(f"releases/{NEW}/deploy/install.sh {NEW}", vm.ran("install.sh")[0])
        apply = vm.ran("runuser")[0]
        self.assertIn(f"apply.py --expect '{NEW}' --check", apply)
        self.assertLess(apply.index("--check"), apply.rindex(f"apply.py --expect '{NEW}'\n"))
        # The tests run as tw-ci with no network.
        tests = vm.ran("systemd-run")[0]
        self.assertIn("User=tw-ci", tests)
        self.assertIn("PrivateNetwork=yes", tests)
        self.assertEqual(json.loads(f.state_file.read_text())["installed"], NEW)
        # #52: running turns end before the install restarts the brokers and the gateway.
        self.assertEqual(self.drained, 1)

    # 9 Nov: every install reloaded every Bot, about every 15 minutes while
    # merges came in, and the phone showed them "not heard from" each time.
    def test_a_release_that_changes_nothing_a_bot_holds_reloads_no_bot(self):
        vm = FakeVM(NEW, apply_says="Applied.\nRELOAD: not needed; nothing a running Bot holds changed\n")
        f = self.follower(vm)
        self.assertEqual(f.follow(), 0, self.said)
        self.assertEqual(vm.ran("tw-reload-bots"), [])
        self.assertEqual(len(vm.ran("tw-canary")), 1, "the canary still runs")
        self.assertIn("no Bot process holds anything this release changed, so the Bots keep running", self.said)
        self.assertTrue([l for l in self.said if l.startswith("PASS") and "the Bots kept running" in l], self.said)
        self.assertEqual((self.drained, self.holds_ended), (1, 1), "the hold on new turns ends without a reload")

    def test_a_release_that_changes_what_a_bot_holds_reloads_them(self):
        vm = FakeVM(NEW, apply_says="RELOAD: needed; 1 file a running Bot holds changed: profiles/rift/config.yaml\n")
        f = self.follower(vm)
        self.assertEqual(f.follow(), 0, self.said)
        self.assertEqual(len(vm.ran("tw-reload-bots")), 1)
        self.assertTrue([l for l in self.said if l.startswith("PASS") and "every Bot process reloaded" in l], self.said)
        self.assertEqual(self.holds_ended, 1)

    def test_the_reload_does_not_hold_and_wait_a_second_time(self):
        # 12 Nov 2026: the install held new turns at 7:40 PM Mountain and
        # waited 20 minutes for Sprocket's turn, then the reload held them
        # again at 8:01 PM and waited 20 more for the same turn.
        vm = FakeVM(NEW, apply_says="RELOAD: needed; 1 file a running Bot holds changed: profiles/rift/config.yaml\n")
        f = self.follower(vm)
        self.assertEqual(f.follow(), 0, self.said)
        self.assertEqual(self.drained, 1)
        self.assertTrue(vm.ran("tw-reload-bots")[0].endswith("tw-reload-bots --held"), vm.ran("tw-reload-bots"))
        self.assertEqual(self.holds_ended, 1, "follow-main, which held them, ends the hold")

    def test_when_tw_policy_held_nothing_the_reload_holds_and_waits_itself(self):
        vm = FakeVM(NEW, apply_says="RELOAD: needed; 1 file a running Bot holds changed: profiles/rift/config.yaml\n")
        f = self.follower(vm)
        f.drain_ = lambda: False  # reload.drain: tw-policy did not answer
        self.assertEqual(f.follow(), 0, self.said)
        self.assertTrue(vm.ran("tw-reload-bots")[0].endswith("tw-reload-bots"), vm.ran("tw-reload-bots"))

    def test_a_changed_gateway_unit_reloads_them_even_when_apply_changed_nothing(self):
        vm = FakeVM(NEW, apply_says="RELOAD: not needed; nothing a running Bot holds changed\n")
        f = self.follower(vm)
        unit = f.root / "etc" / "systemd" / "system" / "tw-hermes-gateway.service"
        unit.parent.mkdir(parents=True)
        unit.write_text("[Service]\nMemoryMax=2G\n")

        def install():
            (unit.parent / "tw-hermes-gateway.service.d").mkdir(exist_ok=True)
            (unit.parent / "tw-hermes-gateway.service.d" / "50-github-webhook.conf").write_text("[Service]\nX=1\n")
        vm.on_install = install
        self.assertEqual(f.follow(), 0, self.said)
        self.assertEqual(len(vm.ran("tw-reload-bots")), 1)

    def test_an_apply_that_does_not_say_reloads_them_as_before(self):
        vm = FakeVM(NEW, apply_says="Applied, from a release before the RELOAD line.\n")
        self.assertEqual(self.follower(vm).follow(), 0, self.said)
        self.assertEqual(len(vm.ran("tw-reload-bots")), 1)

    # 12 Nov 2026: every install held new turns for up to 20 minutes, stopped
    # the connector (and every Bot Chat turn it ran) and restarted all four
    # brokers, whatever the release changed.
    def releases(self, f, change: dict[str, str] | None = None, drop: str = ""):
        """OLD and NEW as real releases of this repository's code, NEW with
        `change` (path: text appended) and without the line `drop` in its
        install scripts; the decision core installed, its store not moving."""
        for commit in (OLD, NEW):
            d = f.opt / "releases" / commit
            if d.exists():
                shutil.rmtree(d)
            shutil.copytree(REPO / "src", d / "src", ignore=shutil.ignore_patterns("__pycache__", "app"))
            shutil.copytree(REPO / "deploy", d / "deploy")
        for rel, text in (change or {}).items():
            f_ = f.opt / "releases" / NEW / rel
            f_.write_text(f_.read_text() + text)
        if drop:
            for rel in ("deploy/install.sh", "deploy/decisions/install.sh"):
                f_ = f.opt / "releases" / NEW / rel
                f_.write_text(f_.read_text().replace(drop, ""))
        env = f.root / "etc" / "thornswood" / "tw-decide.env"
        env.parent.mkdir(parents=True, exist_ok=True)
        env.write_text("")

    def test_a_release_that_changes_nothing_the_brokers_or_connector_load_stops_neither_and_holds_nothing(self):
        vm = FakeVM(NEW, apply_says="RELOAD: not needed; nothing a running Bot holds changed\n")
        f = self.follower(vm)
        self.releases(f, {"src/thornswood_decisions/api.py": "\n# changed\n"})
        self.assertEqual(f.follow(), 0, self.said)
        self.assertEqual((self.drained, self.holds_ended), (0, 0), self.said)
        self.assertTrue(vm.ran("deploy/install.sh")[0].endswith(f"deploy/install.sh {NEW} --keep-brokers"), vm.calls)
        self.assertTrue(vm.ran("decisions/install.sh")[0].endswith(f"{NEW} --keep-connector"), vm.calls)
        self.assertEqual(vm.ran(f"start {follow_main.CONNECTOR}"), [], "the connector was never stopped")
        self.assertIn("new turns are not held: the install stops nothing a running turn needs", self.said)

    def test_brokers_starting_again_behind_systemds_sockets_leave_the_connector_running(self):
        # #162: a call made while a broker starts again waits in its socket.
        vm = FakeVM(NEW, apply_says="RELOAD: not needed; nothing a running Bot holds changed\n")
        f = self.follower(vm)
        self.releases(f, {"src/thornswood_brokers/git_service.py": "\n# changed\n"})
        self.assertEqual(f.follow(), 0, self.said)
        self.assertEqual((self.drained, self.holds_ended), (0, 0), self.said)
        self.assertTrue(vm.ran("deploy/install.sh")[0].endswith(f"deploy/install.sh {NEW}"), vm.calls)
        self.assertTrue(vm.ran("decisions/install.sh")[0].endswith("--keep-connector"), vm.calls)

    def test_brokers_that_make_their_own_sockets_start_the_connector_again(self):
        vm = FakeVM(NEW, apply_says="RELOAD: not needed; nothing a running Bot holds changed\n")
        f = self.follower(vm)
        self.releases(f, {"src/thornswood_brokers/git_service.py": "\n# changed\n"})
        for name in follow_main.Follower.BROKER_SOCKETS:
            (f.opt / "releases" / OLD / "deploy" / "systemd" / name).unlink()
        self.assertEqual(f.follow(), 0, self.said)
        self.assertEqual((self.drained, self.holds_ended), (1, 1))
        self.assertNotIn("--keep-connector", vm.ran("decisions/install.sh")[0])
        self.assertTrue(any("the connector starts again: the brokers start again without systemd holding their sockets"
                            in l for l in self.said), self.said)

    def test_a_changed_socket_unit_starts_the_connector_again(self):
        vm = FakeVM(NEW, apply_says="RELOAD: not needed; nothing a running Bot holds changed\n")
        f = self.follower(vm)
        self.releases(f, {"deploy/systemd/tw-policy.socket": "\n"})
        self.assertEqual(f.follow(), 0, self.said)
        self.assertEqual(self.drained, 1)

    def test_a_release_that_changes_a_helper_the_connector_runs_starts_it_again(self):
        # room_send.py is run by path, never imported.
        vm = FakeVM(NEW, apply_says="RELOAD: not needed; nothing a running Bot holds changed\n")
        f = self.follower(vm)
        self.releases(f, {"src/thornswood_decisions/room_send.py": "\n# changed\n"})
        self.assertEqual(f.follow(), 0, self.said)
        self.assertEqual(self.drained, 1)
        self.assertTrue(vm.ran("deploy/install.sh")[0].endswith("--keep-brokers"), vm.calls)
        self.assertNotIn("--keep-connector", vm.ran("decisions/install.sh")[0])

    # #163: a change to the connector's own code started it again, and its
    # Bot Chat turns were children writing into its pipes, so the install
    # held new turns, waited up to 20 minutes and cut off the rest.
    def installed_connector_unit(self, f, text: str) -> None:
        unit = f.root / "etc" / "systemd" / "system" / follow_main.CONNECTOR
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text(text)

    def test_a_connector_whose_unit_stops_only_itself_starts_again_and_holds_no_turn(self):
        vm = FakeVM(NEW, apply_says="RELOAD: not needed; nothing a running Bot holds changed\n")
        f = self.follower(vm)
        self.releases(f, {"src/thornswood_decisions/connector.py": "\n# changed\n"})
        self.installed_connector_unit(f, (REPO / "deploy" / "decisions" / "tw-decide-connector.service").read_text())
        self.assertEqual(f.follow(), 0, self.said)
        self.assertEqual((self.drained, self.holds_ended), (0, 0), self.said)
        self.assertNotIn("--keep-connector", vm.ran("decisions/install.sh")[0])
        self.assertTrue(any("the connector starts again: what it loads changed; its Bot Chat turns go on, and the "
                            "connector that starts next picks them up" in l for l in self.said), self.said)
        self.assertIn("new turns are not held: the install stops nothing a running turn needs", self.said)

    def test_the_first_install_under_a_unit_that_still_ends_the_turns_holds_them_as_before(self):
        vm = FakeVM(NEW, apply_says="RELOAD: not needed; nothing a running Bot holds changed\n")
        f = self.follower(vm)
        self.releases(f, {"src/thornswood_decisions/connector.py": "\n# changed\n"})
        old_unit = (REPO / "deploy" / "decisions" / "tw-decide-connector.service").read_text()
        self.installed_connector_unit(f, old_unit.replace(follow_main.TURNS_OUTLIVE + "\n", ""))
        self.assertEqual(f.follow(), 0, self.said)
        self.assertEqual((self.drained, self.holds_ended), (1, 1), self.said)

    def test_a_store_that_migrates_still_holds_new_turns(self):
        vm = FakeVM(NEW, apply_says="RELOAD: not needed; nothing a running Bot holds changed\n")
        f = self.follower(vm)
        self.releases(f, {"src/thornswood_decisions/connector.py": "\n# changed\n"})
        self.installed_connector_unit(f, (REPO / "deploy" / "decisions" / "tw-decide-connector.service").read_text())
        f.migrates = lambda dest: True
        self.assertEqual(f.follow(), 0, self.said)
        self.assertEqual(self.drained, 1, self.said)

    def test_the_connectors_unit_stops_only_the_connector(self):
        unit = (REPO / "deploy" / "decisions" / "tw-decide-connector.service").read_text().splitlines()
        self.assertIn(follow_main.TURNS_OUTLIVE, unit)

    def test_install_scripts_that_do_not_read_the_options_are_not_given_them(self):
        vm = FakeVM(NEW, apply_says="RELOAD: not needed; nothing a running Bot holds changed\n")
        f = self.follower(vm)
        self.releases(f, {"src/thornswood_decisions/api.py": "\n# changed\n"}, drop="--keep-brokers)")
        f2 = f.opt / "releases" / NEW / "deploy" / "decisions" / "install.sh"
        f2.write_text(f2.read_text().replace("--keep-connector)", ""))
        self.assertEqual(f.follow(), 0, self.said)
        self.assertTrue(vm.ran("deploy/install.sh")[0].endswith(f"deploy/install.sh {NEW}"), vm.calls)
        self.assertNotIn("--keep-connector", vm.ran("decisions/install.sh")[0])
        self.assertEqual(self.drained, 0, "the connector is kept as it is; only the script did not say so")

    def test_a_put_back_to_a_release_without_socket_units_stops_them_first(self):
        # The release after this one has systemd hold the brokers' sockets
        # (#162); this follower is what puts it back if it fails, and the
        # older tw-proxy binds the port tw-proxy.socket holds.
        vm = FakeVM(NEW)
        f = self.follower(vm)
        self.releases(f)
        for name in follow_main.Follower.BROKER_SOCKETS:
            unit = f.root / "etc" / "systemd" / "system" / name
            unit.parent.mkdir(parents=True, exist_ok=True)
            unit.write_text("[Socket]\n")
            (f.opt / "releases" / OLD / "deploy" / "systemd" / name).unlink(missing_ok=True)
        self.assertEqual(f.drop_sockets_not_in(f.opt / "releases" / OLD), list(follow_main.Follower.BROKER_SOCKETS))
        self.assertEqual(vm.ran("disable --quiet --now tw-policy.socket"),
                         ["systemctl disable --quiet --now " + " ".join(follow_main.Follower.BROKER_SOCKETS)])
        self.assertEqual(f.drop_sockets_not_in(f.opt / "releases" / NEW), [])

    def test_the_brokers_are_asked_where_the_installed_release_says_they_are(self):
        # 12 Nov 2026: #164 moved the sockets, and the run that installed it,
        # started on the release before, ended its hold on the old path.
        vm = FakeVM(NEW)
        f = self.follower(vm)
        self.releases(f)
        moved = f.opt / "releases" / NEW / "src" / "thornswood_guard" / "policy.json"
        data = json.loads(moved.read_text())
        data["brokers"]["sockets"]["policy"]["path"] = "/run/tw-moved/policy.sock"
        moved.write_text(json.dumps(data))
        self.assertEqual(f.socket("policy"), policy().data["brokers"]["sockets"]["policy"]["path"])
        (f.opt / "current").unlink()
        (f.opt / "current").symlink_to(f.opt / "releases" / NEW)
        self.assertEqual(f.socket("policy"), "/run/tw-moved/policy.sock")
        asked = []
        plain = follow_main.Follower(policy(), run=vm, root=f.root, say=self.said.append)
        with mock.patch.object(follow_main.wire, "call", lambda path, op, args, **kw: asked.append((path, op))):
            plain.end_hold_()
            plain.report_({"result": "installed"})
        self.assertEqual(asked, [("/run/tw-moved/policy.sock", "end_hold"),
                                 (policy().data["brokers"]["sockets"]["git"]["path"], "vm_install")])

    def test_a_release_that_cannot_be_read_keeps_nothing(self):
        vm = FakeVM(NEW)
        f = self.follower(vm)
        self.assertEqual(f.keeps(OLD, f.opt / "releases" / NEW), {"brokers": False, "connector": False, "turns": False})

    def test_the_hold_ends_when_the_install_fails_too(self):
        vm = FakeVM(NEW, fail={"tw-canary": 1})
        self.follower(vm).follow()
        self.assertEqual(self.holds_ended, 1)

    # 2 Nov, #68: the install passed and only the follower's summary line was
    # kept, so a card asking for the install's own lines could not be answered.
    def test_every_steps_output_is_kept_when_the_install_passes(self):
        vm = FakeVM(NEW)
        f = self.follower(vm)

        def run(args, **kw):
            if "install.sh" in " ".join(args):
                return subprocess.CompletedProcess(args, 0, "PASS the App's webhook is on\n", "")
            return vm(args, **kw)

        f.run_ = run
        self.assertEqual(f.follow(), 0, self.said)
        st = json.loads(f.state_file.read_text())
        log = Path(st["log"])
        self.assertEqual(log, self.root / "var/lib/thornswood/follow-main" / f"{NEW}.log")
        text = log.read_text()
        self.assertIn("PASS the App's webhook is on", text)
        self.assertIn("Ran 412 tests", text)
        self.assertIn("--- install: bash", text)
        self.assertIn("--- canary:", text)
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(log.parent.stat().st_mode), 0o700)
        self.assertIn(str(log), self.said[0])

    def test_a_failed_run_keeps_its_output_and_the_put_back_in_the_same_log(self):
        vm = FakeVM(NEW)
        f = self.follower(vm)
        canaries = []

        def run(args, **kw):
            if args[0].endswith("tw-canary"):
                canaries.append(1)
                if len(canaries) == 1:
                    return subprocess.CompletedProcess(args, 1, "FAIL attack 3", "")
            return vm(args, **kw)

        f.run_ = run
        self.assertEqual(f.follow(), 1)
        text = Path(json.loads(f.state_file.read_text())["log"]).read_text()
        self.assertIn("FAIL attack 3", text)
        self.assertIn(f"releases/{OLD}/deploy/install.sh", text)

    def test_only_the_newest_logs_are_kept(self):
        vm = FakeVM(NEW)
        f = self.follower(vm)
        f.logs.mkdir(parents=True)
        for i in range(follow_main.LOGS_KEPT + 5):
            q = f.logs / f"{i:040d}.log"
            q.write_text("old\n")
            os.utime(q, (1_000_000 + i, 1_000_000 + i))
        self.assertEqual(f.follow(), 0, self.said)
        logs = sorted(p.name for p in f.logs.glob("*.log"))
        self.assertEqual(len(logs), follow_main.LOGS_KEPT)
        self.assertIn(f"{NEW}.log", logs)
        self.assertNotIn(f"{0:040d}.log", logs)

    def test_the_fetch_uses_only_the_read_key_and_githubs_host_keys(self):
        vm = FakeVM(OLD)
        seen = {}

        def run(args, **kw):
            if "fetch" in args and "env" in kw:
                seen["ssh"] = kw["env"]["GIT_SSH_COMMAND"]
            return vm(args, **kw)

        f = self.follower(vm)
        f.run_ = run
        f.follow()
        self.assertIn("-i " + str(self.root / "etc/thornswood/hermes-read-key"), seen["ssh"])
        self.assertIn("StrictHostKeyChecking=yes", seen["ssh"])
        self.assertIn("UserKnownHostsFile=" + str(self.root / "etc/thornswood/github_known_hosts"), seen["ssh"])
        known = (REPO / "deploy" / "ssh" / "github_known_hosts").read_text()
        self.assertIn("github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl", known)

    def test_a_refused_read_key_says_how_to_add_it(self):
        vm = FakeVM(NEW)
        f = self.follower(vm)

        def run(args, **kw):
            if "fetch" in args and "git@github.com:ThornswoodRP/TWHermesAgents.git" in args:
                return subprocess.CompletedProcess(args, 128, "", "Permission denied (publickey).")
            return vm(args, **kw)

        f.run_ = run
        self.assertEqual(f.follow(), 1)
        stop = [line for line in self.said if line.startswith("STOP")][-1]
        self.assertIn("deploy key", stop)
        self.assertIn("Allow write access left off", stop)
        # GitHub hears the sentence, never the key itself.
        self.assertEqual([(r["result"], r["step"]) for r in self.reports], [("fetch failed", "fetch")])
        self.assertIn("Allow write access left off", self.reports[0]["reason"])
        self.assertNotIn("ssh-", self.reports[0]["reason"])

    def test_a_red_suite_installs_nothing_and_is_not_tried_again(self):
        vm = FakeVM(NEW, fail={"systemd-run": 1})
        f = self.follower(vm)
        self.assertEqual(f.follow(), 1)
        self.assertEqual(vm.ran("install.sh"), [])
        self.assertEqual(self.drained, 0, "a release that is not installed holds no turn")
        self.assertEqual(json.loads(f.state_file.read_text())["failed"], NEW)
        vm.calls.clear()
        self.assertEqual(f.follow(), 1)
        self.assertEqual(vm.ran("systemd-run"), [], "a commit that failed is never run again")

    def test_a_failed_canary_puts_the_earlier_release_back(self):
        vm = FakeVM(NEW)
        f = self.follower(vm)
        canaries = []

        def run(args, **kw):
            if args[0].endswith("tw-canary"):
                canaries.append(1)
                if len(canaries) == 1:
                    return subprocess.CompletedProcess(args, 1, "FAIL attack 3", "")
            return vm(args, **kw)

        f.run_ = run
        self.assertEqual(f.follow(), 1)
        installs = vm.ran("install.sh")
        self.assertEqual(len(installs), 2)
        self.assertIn(f"releases/{NEW}/", installs[0])
        self.assertIn(f"releases/{OLD}/deploy/install.sh {OLD}", installs[1])
        st = json.loads(f.state_file.read_text())
        self.assertEqual((st["failed"], st["step"], st["put_back"]), (NEW, "canary", f"put back {OLD}"))


    # 1 Nov: once the decision core is installed, each merge moves current, and
    # its feeds and connector run the new code at once; the core itself has to
    # be installed again at that commit or it keeps running the old one.
    def core_installed(self, f: follow_main.Follower, *releases: str) -> None:
        env = f._at(f.r["decide_env"])
        env.parent.mkdir(parents=True, exist_ok=True)
        env.write_text("TW_DECIDE_ROOM=54b3ad46-3419-4adb-b60d-c79cb347fcee\nTW_DECIDE_ORIGIN=\nTW_HERMES_BIN=/usr/local/bin/hermes\n")
        for c in releases:
            core = f.opt / "releases" / c / "deploy" / "decisions" / "install.sh"
            core.parent.mkdir(parents=True, exist_ok=True)
            core.write_text("#!/usr/bin/env bash\n")

    def test_the_decision_core_is_installed_again_right_after_each_install(self):
        vm = FakeVM(NEW)
        f = self.follower(vm)
        self.core_installed(f, NEW)
        self.assertEqual(f.follow(), 0, self.said)
        installs = vm.ran("install.sh")
        self.assertEqual(installs, [f"bash {f.opt}/releases/{NEW}/deploy/install.sh {NEW}",
                                    f"bash {f.opt}/releases/{NEW}/deploy/decisions/install.sh {NEW}"])
        # No --room or --origin: the core's install keeps them from its env file.
        order = [i for i, c in enumerate(vm.calls) for k in ("decisions/install.sh", "runuser", "tw-reload-bots", "tw-canary")
                 if k in " ".join(c)]
        self.assertEqual(len(order), 4, vm.calls)
        self.assertEqual(order, sorted(order))

    def test_the_connector_starts_only_once_every_bot_runs_the_release(self):
        # 2 Nov: answers put back in the queue by a migration of the core's install would reach a Bot
        # still on the release before, without tw_git's open_issue, until apply.py and the reload.
        vm = FakeVM(NEW)
        f = self.follower(vm)
        self.core_installed(f, NEW)
        core = f.opt / "releases" / NEW / "deploy" / "decisions" / "install.sh"
        core.write_text("#!/usr/bin/env bash\n# --connector-later\n")
        self.assertEqual(f.follow(), 0, self.said)
        self.assertEqual(vm.ran("decisions/install.sh"),
                         [f"bash {f.opt}/releases/{NEW}/deploy/decisions/install.sh {NEW} --connector-later"])
        order = [i for i, c in enumerate(vm.calls) for k in ("decisions/install.sh", "runuser", "tw-reload-bots",
                                                              "tw-canary", "systemctl start tw-decide-connector")
                 if k in " ".join(c)]
        self.assertEqual(len(order), 5, vm.calls)
        self.assertEqual(order, sorted(order))
        self.assertEqual(len(vm.ran("is-active --quiet tw-decide-connector.service")), 1)

    def test_a_release_whose_core_install_starts_the_connector_itself_gets_no_flag(self):
        vm = FakeVM(NEW)
        f = self.follower(vm)
        self.core_installed(f, NEW)
        self.assertEqual(f.follow(), 0, self.said)
        self.assertNotIn("--connector-later", " ".join(vm.ran("decisions/install.sh")))
        self.assertEqual(vm.ran("tw-decide-connector"), [])

    def test_the_cores_install_leaves_the_connector_stopped_when_asked(self):
        text = (follow_main.Path(follow_main.__file__).resolve().parents[2] / "deploy" / "decisions" /
                "install.sh").read_text(encoding="utf-8")
        self.assertIn("--connector-later) connector_later=1; shift ;;", text)
        step = text[text.index("# 10. The connector."):text.index("# 11.")]
        self.assertIn('if [[ -n "$connector_later" ]]; then', step)
        self.assertLess(step.index("connector_later"), step.index("systemctl restart tw-decide-connector.service"))

    def test_no_decision_core_on_the_vm_means_no_core_install(self):
        vm = FakeVM(NEW)
        f = self.follower(vm)
        core = f.opt / "releases" / NEW / "deploy" / "decisions" / "install.sh"
        core.parent.mkdir(parents=True, exist_ok=True)
        core.write_text("#!/usr/bin/env bash\n")
        self.assertEqual(f.follow(), 0, self.said)
        self.assertEqual(vm.ran("decisions/install.sh"), [])

    def test_a_failed_core_install_puts_the_earlier_release_back_core_and_all(self):
        vm = FakeVM(NEW, fail={f"decisions/install.sh {NEW}": 1})
        f = self.follower(vm)
        self.core_installed(f, NEW, OLD)
        self.assertEqual(f.follow(), 1)
        self.assertEqual(vm.ran("tw-canary"), [f"{f.opt}/bin/tw-canary"], "only the put-back release's canary ran")
        self.assertEqual(vm.ran("install.sh"), [
            f"bash {f.opt}/releases/{NEW}/deploy/install.sh {NEW}",
            f"bash {f.opt}/releases/{NEW}/deploy/decisions/install.sh {NEW}",
            f"bash {f.opt}/releases/{OLD}/deploy/install.sh {OLD}",
            f"bash {f.opt}/releases/{OLD}/deploy/decisions/install.sh {OLD}"])
        st = json.loads(f.state_file.read_text())
        self.assertEqual((st["failed"], st["step"], st["put_back"]), (NEW, "install", f"put back {OLD}"))

    def test_a_release_without_the_core_install_stops_rather_than_leave_the_core_behind(self):
        vm = FakeVM(NEW)
        f = self.follower(vm)
        self.core_installed(f)  # the env file, and no deploy/decisions/install.sh in either release
        self.assertEqual(f.follow(), 1)
        self.assertEqual(vm.ran("tw-reload-bots"), [])
        self.assertIn("has no deploy/decisions/install.sh", self.said[-2])
        self.assertIn("putting back", json.loads(f.state_file.read_text())["put_back"])

    def test_the_policy_names_the_cores_env_file_as_its_install_writes_it(self):
        self.assertEqual(policy().data["follow_main"]["decide_env"], "/etc/thornswood/tw-decide.env")
        self.assertIn("envfile=/etc/thornswood/tw-decide.env",
                      (REPO / "deploy" / "decisions" / "install.sh").read_text())


    # 1 Nov on the VM: git refused the root-owned release to hermes as
    # "dubious ownership", so the apply and its put-back both stopped.
    def test_hermes_gets_a_bundle_and_never_the_root_owned_release(self):
        vm = FakeVM(NEW)
        canaries = []

        def run(args, **kw):
            if args[0].endswith("tw-canary"):
                canaries.append(1)
                if len(canaries) == 1:
                    return subprocess.CompletedProcess(args, 1, "FAIL attack 3", "")
            return vm(args, **kw)

        f = self.follower(vm)
        f.run_ = run
        self.assertEqual(f.follow(), 1)
        applies = vm.ran("runuser")
        self.assertEqual(len(applies), 2, "the apply and the put-back's apply")
        for commit, script in zip((NEW, OLD), applies):
            self.assertNotIn(str(f.opt), script, "hermes never runs git in a folder under /opt")
            self.assertNotIn("/srv/tw", script, "and needs no folder of root's open to it (1 Nov: /srv/tw/follow is 0700)")
            self.assertIn(f"mktemp '{f.hermes_releases}/.incoming-XXXXXX.bundle'", script)
            self.assertIn('cat > "$bundle"', script)
            self.assertIn('fetch --quiet "$bundle" \'+refs/remotes/origin/main:refs/remotes/origin/main\'', script)
            made = [c for c in vm.calls if "bundle" in c and "create" in c and f"releases/{commit}" in " ".join(c)]
            self.assertEqual(len(made), 1, f"root bundles {commit[:4]} from its own release")
            self.assertEqual(made[0][-2:], ["-", "refs/remotes/origin/main"], "to stdout, never to a file")
            named = [c for c in vm.calls if "update-ref" in c and f"releases/{commit}" in " ".join(c)]
            self.assertEqual(named[0][-2:], ["refs/remotes/origin/main", commit])
        handed = [vm.inputs[i] for i, c in enumerate(vm.calls) if c[0] == "runuser"]
        self.assertEqual(len(handed), 2)
        self.assertTrue(all(b.startswith(b"# v2 git bundle") for b in handed), "the bundle's bytes go in on stdin")
        self.assertIn(f"releases/{NEW}".encode(), handed[0])
        self.assertIn(f"releases/{OLD}".encode(), handed[1])
        self.assertEqual(json.loads(f.state_file.read_text())["put_back"], f"put back {OLD}")

    def store_at(self, f: follow_main.Follower, schema: int) -> None:
        env = f._at(f.r["decide_env"])
        env.parent.mkdir(parents=True, exist_ok=True)
        env.write_text("TW_DECIDE_ROOM=\n")
        db = f._at(f.r["decide_db"])
        db.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)")
        con.execute("INSERT INTO meta VALUES('schema_version', ?)", (str(schema),))
        con.commit()
        con.close()
        for c in (NEW, OLD):
            core = f.opt / "releases" / c / "deploy" / "decisions" / "install.sh"
            core.parent.mkdir(parents=True, exist_ok=True)
            core.write_text("#!/usr/bin/env bash\n")

    def knows(self, vm: FakeVM, old: int, *, downgrade: int = 0, active: str = ""):
        canaries = []

        def run(args, **kw):
            if args[:2] == ["python3", "-I"] and "MIGRATIONS" in args[3]:
                vm.calls.append(list(args))
                return subprocess.CompletedProcess(args, 0, f"{old}\n", "")
            if args[0].endswith("tw-canary") and not canaries:
                canaries.append(1)
                vm.calls.append(list(args))
                return subprocess.CompletedProcess(args, 1, "FAIL attack 3", "")
            if "downgrade" in args:
                vm.calls.append(list(args))
                if downgrade:
                    return subprocess.CompletedProcess(args, downgrade, "", (
                        "STOP store_written: the store holds what the older schema cannot "
                        "(schema 6: 2 phone alerts that keep their address's SHA-256); fix forward"))
                return subprocess.CompletedProcess(args, 0, '{"from": 6, "to": 5}', "")
            if args[:2] == ["systemctl", "is-active"]:
                vm.calls.append(list(args))
                return subprocess.CompletedProcess(args, 3, active, "")
            return vm(args, **kw)
        return run

    # What tw-decide's installs leave in /etc/systemd/system, the phone test's included.
    UNITS = ["tw-decide.service", "tw-decide-connector.service", "tw-decide-feed.service", "tw-decide-feed.timer",
             "tw-decide-push.service", "tw-decide-test.service", "tw-decide-push-test.service"]

    def units(self, f: follow_main.Follower, installed: list[str], old_ships: list[str]) -> None:
        etc = f._at("/etc/systemd/system")
        etc.mkdir(parents=True, exist_ok=True)
        (etc / "tw-decide-connector.service.d").mkdir(exist_ok=True)
        for u in installed:
            (etc / u).write_text("[Service]\n")
        ships = f.opt / "releases" / OLD / "deploy" / "decisions"
        ships.mkdir(parents=True, exist_ok=True)
        for u in old_ships:
            (ships / u).write_text("[Service]\n")

    def at(self, vm: FakeVM, needle: str) -> int:
        hits = [i for i, c in enumerate(vm.calls) if needle in " ".join(c)]
        self.assertTrue(hits, f"nothing ran with {needle!r}: {vm.calls}")
        return hits[0]

    # 1 Nov: 5d92dda8 migrated the store to schema 6, then its apply failed,
    # and putting back 507dfdbf stopped half way: its code refuses schema 6.
    # The failed release's own downgrade (#36) puts the store back first.
    def test_the_failed_release_puts_the_store_back_before_the_older_release_goes_in(self):
        vm = FakeVM(NEW)
        f = self.follower(vm)
        self.store_at(f, 6)
        self.units(f, self.UNITS + ["tw-decide-own.service"], self.UNITS)
        f.run_ = self.knows(vm, 5)
        self.assertEqual(f.follow(), 1)
        stop = vm.calls[self.at(vm, "systemctl stop")]
        # Every unit of the core, timers first; never the phone test's own.
        self.assertEqual(stop[2], "tw-decide-feed.timer")
        self.assertEqual(sorted(stop[2:]), sorted(["tw-decide.service", "tw-decide-connector.service", "tw-decide-feed.service",
                                                   "tw-decide-feed.timer", "tw-decide-push.service", "tw-decide-own.service"]))
        down = vm.calls[self.at(vm, "downgrade")]
        self.assertEqual(down[:4], ["runuser", "-u", "tw-decide", "--"])
        self.assertTrue(down[4].endswith("/opt/thornswood-hermes/decisions-venv/bin/python3"), down)
        self.assertTrue(down[8].endswith(f"releases/{NEW}"), "the failed release's code, which knows the way back")
        self.assertEqual(down[-5:], ["--db", str(f._at("/srv/tw/decide/core.db")), "downgrade", "--to", "5"])
        disable = vm.calls[self.at(vm, "systemctl disable")]
        self.assertEqual(disable[-1:], ["tw-decide-own.service"], "only what the older release does not ship")
        order = [self.at(vm, "systemctl stop"), self.at(vm, "downgrade"), self.at(vm, "systemctl disable"),
                 self.at(vm, f"releases/{OLD}/deploy/install.sh")]
        self.assertEqual(order, sorted(order))
        self.assertEqual(json.loads(f.state_file.read_text())["put_back"], f"put back {OLD}")
        self.assertTrue(any("back at schema 5 from 6" in s for s in self.said), self.said)

    def test_no_put_back_when_the_downgrade_refuses_and_the_core_starts_again(self):
        vm = FakeVM(NEW)
        f = self.follower(vm)
        self.store_at(f, 6)
        self.units(f, self.UNITS + ["tw-decide-own.service"], self.UNITS)
        units = f.core_units()  # is-active answers in this order
        active = "\n".join("inactive" if u == "tw-decide-feed.service" else "active" for u in units) + "\n"
        f.run_ = self.knows(vm, 5, downgrade=1, active=active)
        self.assertEqual(f.follow(), 1)
        self.assertEqual(vm.ran(f"releases/{OLD}/deploy"), [], "nothing of the older release is installed")
        self.assertEqual(vm.ran("systemctl disable"), [], "the newer release keeps every unit")
        start = vm.calls[self.at(vm, "systemctl start")]
        self.assertEqual(sorted(start[2:]), sorted(u for u in units if u != "tw-decide-feed.service"))
        self.assertGreater(self.at(vm, "systemctl start"), self.at(vm, "downgrade"))
        st = json.loads(f.state_file.read_text())
        self.assertEqual((st["result"], st["failed"], st["step"]), ("failed", NEW, "canary"))
        self.assertIn("not put back: the core's store is at schema 6, aaaaaaaaaaaa knows only 5", st["put_back"])
        self.assertIn("store_written", st["put_back"])
        self.assertIn("fix it forward", st["put_back"])

    def test_the_put_back_runs_when_the_older_release_knows_the_store(self):
        vm = FakeVM(NEW)
        f = self.follower(vm)
        self.store_at(f, 5)
        self.units(f, self.UNITS + ["tw-decide-own.service"], self.UNITS)
        f.run_ = self.knows(vm, 5)
        self.assertEqual(f.follow(), 1)
        self.assertEqual(vm.ran("downgrade"), [])
        self.assertEqual(vm.ran("systemctl stop"), [])
        self.assertEqual(vm.calls[self.at(vm, "systemctl disable")][-1:], ["tw-decide-own.service"])
        self.assertEqual(len(vm.ran(f"releases/{OLD}/deploy")), 2, "its install and its core's install")
        self.assertEqual(json.loads(f.state_file.read_text())["put_back"], f"put back {OLD}")

    def test_the_downgrade_line_reaches_the_cli_with_its_own_arguments(self):
        # The -c line, run for real against a stand-in release: that release's
        # code is what runs, and its CLI gets exactly --db ... downgrade --to N.
        f = self.follower(FakeVM(NEW))
        rel = Path(tempfile.mkdtemp())
        (rel / "thornswood_decisions").mkdir()
        (rel / "thornswood_decisions" / "__init__.py").write_text("")
        (rel / "thornswood_decisions" / "cli.py").write_text(
            "import json, sys\ndef main(argv):\n    print(json.dumps({'from': sys.path[0], 'argv': argv}))\n    return 3\n")
        # Everything after runuser -u tw-decide -- <venv python>, with this python.
        f.run_ = lambda args, **kw: subprocess.run([_sys.executable, *args[5:]], **kw)
        with self.assertRaises(follow_main.Stop) as e:
            f.downgrade(rel, 5)
        self.assertIn("exited 3", str(e.exception))
        out = json.loads(str(e.exception).split(": ", 1)[1])
        self.assertEqual(out["from"], str(rel))
        self.assertEqual(out["argv"], ["--db", str(f._at("/srv/tw/decide/core.db")), "downgrade", "--to", "5"])

    def release_keeping_packages_in(self, packages: str) -> Path:
        rel = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, rel, True)
        pkg = rel / packages / "thornswood_decisions"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text("")
        (pkg / "schema.py").write_text("MIGRATIONS = [1, 2, 3]\n")
        (pkg / "cli.py").write_text("import sys\ndef main(argv):\n    print(sys.path[0])\n    return 3\n")
        (rel / "deploy").mkdir()
        (rel / "deploy" / "layout.json").write_text(json.dumps({"packages": packages}))
        return rel

    def test_another_releases_code_is_read_where_its_layout_keeps_it(self):
        # The copy of the follower that runs is the installed one; a release it
        # puts back or downgrades from may keep its packages somewhere else.
        f = self.follower(FakeVM(NEW))
        rel = self.release_keeping_packages_in("src")
        f.run_ = lambda args, **kw: subprocess.run([_sys.executable, *args[1:]], **kw)
        self.assertEqual(f.known_schema(rel), 3)
        f.run_ = lambda args, **kw: subprocess.run([_sys.executable, *args[5:]], **kw)
        with self.assertRaises(follow_main.Stop) as e:
            f.downgrade(rel, 2)
        self.assertIn(str(rel / "src"), str(e.exception))

    def test_a_release_made_before_the_layout_file_keeps_its_packages_at_its_root(self):
        rel = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, rel, True)
        self.assertEqual(follow_main.packages_in(rel), rel)

    def test_a_layout_naming_no_folder_inside_the_release_stops(self):
        for packages in ("../elsewhere", "/opt", 7):
            rel = self.release_keeping_packages_in("src")
            (rel / "deploy" / "layout.json").write_text(json.dumps({"packages": packages}))
            with self.assertRaises(follow_main.Stop):
                follow_main.packages_in(rel)
        rel = self.release_keeping_packages_in("src")
        (rel / "deploy" / "layout.json").write_text("{")
        with self.assertRaises(follow_main.Stop):
            follow_main.packages_in(rel)

    def test_this_repositorys_layout_names_where_its_packages_are(self):
        packages = follow_main.packages_in(REPO)
        for name in ("thornswood_guard", "thornswood_brokers", "thornswood_decisions", "thornswood_live"):
            self.assertTrue((packages / name / "__init__.py").is_file(), name)

    def test_a_pause_file_stops_everything_and_survives_an_install(self):
        vm = FakeVM(NEW)
        f = self.follower(vm)
        pause = f._at(f.r["pause_file"])
        pause.parent.mkdir(parents=True, exist_ok=True)
        pause.write_text("")
        self.assertEqual(f.follow(), 0)
        self.assertEqual(vm.calls, [], "not even a fetch")
        self.assertIn("paused", self.said[-1])
        # The install starts the timer again; the pause is the file, which it leaves alone.
        self.assertNotIn(f.r["pause_file"], (REPO / "deploy" / "install.sh").read_text())

class Reports(unittest.TestCase):
    """Each new result goes to tw-git (ThornswoodRP/Thornswood#5564)."""

    follower = FollowMain.follower

    def test_an_install_is_reported_with_its_commit_and_what_ran_before(self):
        f = self.follower(FakeVM(NEW))
        self.assertEqual(f.follow(), 0, self.said)
        self.assertEqual(len(self.reports), 1)
        r = self.reports[0]
        self.assertEqual((r["result"], r["commit"], r["before"], r["step"]), ("installed", NEW, OLD, None))
        self.assertEqual(r["installed"], f.installed())
        self.assertRegex(r["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        st = json.loads(f.state_file.read_text())
        self.assertIsNone(st["report_pending"])
        self.assertEqual(st["reported"]["commit"], NEW)

    def test_an_install_puts_the_box_keys_public_half_and_its_login_check_in_its_report(self):
        # deploy/install.sh 6b writes box_file; the report carries it as it is,
        # and tw-git holds each field to its form (test_vm_report).
        f = self.follower(FakeVM(NEW))
        box = {"name": "oracle-hermes", "user": "patrick-hermes", "public": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI" + "A" * 43,
               "token_sha256": "0" * 64, "login": "refused: box bridge: the bridge refused this token (401)"}
        at = f._at(f.r["box_file"])
        at.parent.mkdir(parents=True, exist_ok=True)
        at.write_text(json.dumps(box))
        self.assertEqual(f.follow(), 0, self.said)
        self.assertEqual(self.reports[0]["box"], box)

    def test_an_install_puts_the_grok_lanes_computer_in_its_report_and_nothing_more(self):
        # deploy/install.sh 8a writes grok_lanes.status_file; only its four public fields go out
        # (Thornswood #5933), never what the install keeps to know when to restart the app.
        f = self.follower(FakeVM(NEW))
        at = f._at(f.p.data["grok_lanes"]["status_file"])
        at.parent.mkdir(parents=True, exist_ok=True)
        at.write_text(json.dumps({"ready": False, "screen": "open", "version": "1.0.1", "runs": "ab" * 32, "problem": None}))
        self.assertEqual(f.follow(), 0, self.said)
        self.assertEqual(self.reports[0]["grok"], {"ready": False, "screen": "open", "version": "1.0.1", "problem": None})

    def test_an_install_puts_any_hand_made_backup_job_it_turned_off_in_its_report(self):
        # deploy/install.sh 5e writes follow_main.own_backup_file (Thornswood #9086).
        f = self.follower(FakeVM(NEW))
        at = f._at(f.r["own_backup_file"])
        at.parent.mkdir(parents=True, exist_ok=True)
        at.write_text(json.dumps({"retired": ["crontab of patrick-hermes line 1"], "left": []}))
        self.assertEqual(f.follow(), 0, self.said)
        self.assertEqual(self.reports[0]["own_backup"], {"retired": ["crontab of patrick-hermes line 1"], "left": []})

    def test_a_report_with_no_hand_made_backup_job_carries_none(self):
        f = self.follower(FakeVM(NEW))
        at = f._at(f.r["own_backup_file"])
        at.parent.mkdir(parents=True, exist_ok=True)
        at.write_text(json.dumps({"retired": [], "left": []}))
        self.assertEqual(f.follow(), 0, self.said)
        self.assertNotIn("own_backup", self.reports[0])

    def test_a_report_with_no_grok_status_or_a_broken_one_carries_none(self):
        f = self.follower(FakeVM(NEW))
        self.assertEqual(f.follow(), 0, self.said)
        self.assertNotIn("grok", self.reports[0])
        at = f._at(f.p.data["grok_lanes"]["status_file"])
        at.parent.mkdir(parents=True, exist_ok=True)
        at.write_text("[1, 2]")
        self.assertIsNone(f.grok_lanes())

    def credits_env(self, f, text):
        ap = f.p.data["admission_proxy"]
        at = f._at(ap["env_file"])
        at.parent.mkdir(parents=True, exist_ok=True)
        at.write_text(text)

    def test_an_install_says_whether_anthropic_takes_route_2s_key_and_never_the_key(self):
        # 13 Dec 2026: route 2's first key went dead and nothing the cloud reads said so.
        asked = []
        key = "sk-ant-api03-" + "x" * 20

        def ask(url, k):
            asked.append((url, k))
            return 401, f"invalid x-api-key {k}"
        f = self.follower(FakeVM(NEW))
        f.ask_key_ = ask
        self.credits_env(f, f"QWEN_API_KEY=q\nexport TW_CLAUDE_CREDITS_KEY='{key}'\n")
        self.assertEqual(f.follow(), 0, self.said)
        self.assertEqual(asked, [("https://api.anthropic.com", key)])
        self.assertEqual(self.reports[0]["credits"], "refused (401: invalid x-api-key <key>)")
        self.assertNotIn("sk-ant", json.dumps(self.reports))

    def test_a_key_anthropic_takes_is_said_accepted(self):
        f = self.follower(FakeVM(NEW))
        f.ask_key_ = lambda url, k: (200, "")
        self.credits_env(f, "TW_CLAUDE_CREDITS_KEY=sk-ant-api03-abc\n")
        self.assertEqual(f.follow(), 0, self.said)
        self.assertEqual(self.reports[0]["credits"], "accepted")

    def test_no_key_an_unread_file_or_no_answer_is_said_as_such(self):
        f = self.follower(FakeVM(NEW))
        f.ask_key_ = lambda url, k: (_ for _ in ()).throw(OSError("timed out"))
        self.assertRegex(f.credits_key(), r"^not checked \(/etc/thornswood/proxy.env could not be read: ")
        self.credits_env(f, "QWEN_API_KEY=q\n")
        self.assertEqual(f.credits_key(), "not set (/etc/thornswood/proxy.env has no TW_CLAUDE_CREDITS_KEY)")
        self.credits_env(f, "TW_CLAUDE_CREDITS_KEY=sk-ant-api03-abc\n")
        self.assertEqual(f.credits_key(), "not checked (Anthropic did not answer: timed out)")
        f.ask_key_ = lambda url, k: (529, "Overloaded")
        self.assertEqual(f.credits_key(), "answered 529 (Overloaded)")

    def test_with_route_2_off_nothing_is_asked(self):
        f = self.follower(FakeVM(NEW))
        f.p.data["admission_proxy"]["ready"]["credits"] = False
        f.ask_key_ = lambda url, k: self.fail("asked Anthropic with route 2 off")
        self.credits_env(f, "TW_CLAUDE_CREDITS_KEY=sk-ant-api03-abc\n")
        self.assertIsNone(f.credits_key())

    def test_a_report_with_no_box_file_or_a_broken_one_carries_no_box(self):
        f = self.follower(FakeVM(NEW))
        self.assertEqual(f.follow(), 0, self.said)
        self.assertNotIn("box", self.reports[0])
        at = f._at(f.r["box_file"])
        at.parent.mkdir(parents=True, exist_ok=True)
        at.write_text("{not json")
        self.assertIsNone(f.box_access())

    def test_install_makes_the_box_key_on_the_vm_and_sends_only_its_public_half(self):
        src = (REPO / "deploy" / "install.sh").read_text()
        block = src[src.index("# 6b. "):src.index("# 7. ")]
        # Made as patrick-hermes, in its own ~/.ssh, 0600, and never printed.
        self.assertIn('runuser -u "$box_user" -- ssh-keygen -q -t ed25519', block)
        self.assertIn("umask 077; cat > \"$1\"' _ \"$bh/.ssh/thornswood-box-token\"", block)
        self.assertIn('chmod 600 "$bh/.ssh/thornswood_ed25519" "$bh/.ssh/thornswood-box-token"', block)
        self.assertNotIn("cat \"$bh/.ssh/thornswood_ed25519\"", block)
        self.assertNotIn("thornswood_ed25519 >", block)
        # What goes out is the public line and the token's SHA-256.
        self.assertIn('pub="$(cut -d\' \' -f1,2 "$bh/.ssh/thornswood_ed25519.pub")"', block)
        self.assertIn('sha="$(tr -d \'\\n\' < "$bh/.ssh/thornswood-box-token" | sha256sum | cut -d\' \' -f1)"', block)
        # The box's host key comes from the pins alone, through the bridge.
        self.assertIn("StrictHostKeyChecking yes", block)
        self.assertIn("UserKnownHostsFile /dev/null", block)
        self.assertIn("KnownHostsCommand $opt/current/deploy/box/known-host %H %t %K", block)
        self.assertIn("ProxyCommand env THORNSWOOD_BOX_TOKEN_FILE=$bh/.ssh/thornswood-box-token node $opt/current/deploy/box/connect.js", block)
        # After current points at this release, whose files the config names.
        self.assertGreater(src.index("# 6b. "), src.index('ok "$opt/current is $commit"'))

    def test_the_box_host_key_is_taken_only_when_pinned(self):
        import shutil
        import subprocess
        if not shutil.which("ssh-keygen"):
            self.skipTest("no ssh-keygen here")
        d = Path(tempfile.mkdtemp())
        shutil.copy(REPO / "deploy" / "box" / "known-host", d / "known-host")
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(d / "k")], check=True)
        t, k = (d / "k.pub").read_text().split()[:2]
        fp = subprocess.run(["ssh-keygen", "-l", "-E", "sha256", "-f", str(d / "k.pub")], capture_output=True, text=True).stdout.split()[1]
        (d / "host-keys").write_text("# pins\nSHA256:notthisone\n")
        run = lambda: subprocess.run(["bash", str(d / "known-host"), "play.thornswood.net", t, k], capture_output=True, text=True)
        self.assertEqual(run().stdout, "")
        (d / "host-keys").write_text(f"# pins\n{fp}\n")
        self.assertEqual(run().stdout, f"play.thornswood.net {t} {k}\n")
        # The pins here are the ones Thornswood's scripts/vps/vps.json holds.
        pins = [l for l in (REPO / "deploy" / "box" / "host-keys").read_text().splitlines() if l.startswith("SHA256:")]
        self.assertEqual(len(pins), 3)

    def key_said(self, f, answer=(200, "")):
        """Route 2's key is in proxy.env, Anthropic answers it so, and that answer is already said."""
        self.credits_env(f, "TW_CLAUDE_CREDITS_KEY=sk-ant-api03-abc\n")
        f.ask_key_ = lambda url, k: answer
        f.record(credits_said=f.credits_key())

    def test_nothing_new_reports_nothing(self):
        f = self.follower(FakeVM(OLD))
        self.key_said(f)
        self.assertEqual(f.follow(), 0)
        self.assertEqual(self.reports, [])

    def test_between_installs_a_new_answer_for_route_2s_key_is_said_once(self):
        # 13 Dec 2026: Patrick put a new key in at 2:17 PM, between two installs.
        f = self.follower(FakeVM(OLD))
        self.key_said(f, (401, "invalid x-api-key"))
        self.assertEqual(f.follow(), 0)
        self.assertEqual(self.reports, [])
        f.ask_key_ = lambda url, k: (200, "")
        self.assertEqual(f.follow(), 0)
        self.assertEqual(f.follow(), 0)
        self.assertEqual([(r["result"], r["commit"], r["credits"]) for r in self.reports], [("checked", OLD, "accepted")])
        self.assertIn("route 2's credits key: accepted", self.said)

    def test_an_install_says_the_keys_answer_so_the_next_run_does_not_say_it_again(self):
        f = self.follower(FakeVM(NEW))
        self.credits_env(f, "TW_CLAUDE_CREDITS_KEY=sk-ant-api03-abc\n")
        f.ask_key_ = lambda url, k: (200, "")
        self.assertEqual(f.follow(), 0, self.said)
        # deploy/install.sh points current at the release; the stand-in VM does not.
        (f.opt / "releases" / NEW).mkdir(parents=True, exist_ok=True)
        (f.opt / "current").unlink()
        (f.opt / "current").symlink_to(f.opt / "releases" / NEW)
        self.assertEqual(f.follow(), 0)
        self.assertEqual([(r["result"], r.get("credits")) for r in self.reports], [("installed", "accepted")])

    def test_a_red_suite_reports_its_step_and_count_but_none_of_the_output(self):
        vm = FakeVM(NEW)

        def run(args, **kw):
            if args[0] == "systemd-run":
                return subprocess.CompletedProcess(args, 1, "Ran 412 tests\nFAILED (failures=1)\nsecret line from 10.0.0.7\n", "")
            return vm(args, **kw)
        f = self.follower(vm)
        f.run_ = run
        self.assertEqual(f.follow(), 1)
        r = self.reports[0]
        self.assertEqual((r["result"], r["commit"], r["step"], r["installed"]), ("not installed", NEW, "tests", OLD))
        self.assertIn("the suite fails at", r["reason"])
        self.assertIn("Ran 412 tests", r["reason"])
        self.assertNotIn("secret line", r["reason"])
        # Not tried again, and not said again.
        self.assertEqual(f.follow(), 1)
        self.assertEqual(len(self.reports), 1)

    def test_a_red_suite_names_its_failed_tests_and_nothing_else(self):
        vm = FakeVM(NEW)
        out = ("....F.E\n"
               "======================================================================\n"
               "FAIL: test_waits (tests.test_x.Waits.test_waits)\n"
               "----------------------------------------------------------------------\n"
               "AssertionError: token abc123 from 10.0.0.7\n"
               "ERROR: setUpClass (tests.test_y.Slow)\n"
               "FAIL: test_waits (tests.test_x.Waits.test_waits)\n"
               "FAIL: not a test name (because; of spaces)\n"
               "Ran 412 tests in 333.8s\n\nFAILED (failures=1, errors=1)\n")

        def run(args, **kw):
            if args[0] == "systemd-run":
                return subprocess.CompletedProcess(args, 1, out, "")
            return vm(args, **kw)
        f = self.follower(vm)
        f.run_ = run
        self.assertEqual(f.follow(), 1)
        reason = self.reports[0]["reason"]
        self.assertIn("Ran 412 tests in 333.8s; failed tests.test_x.Waits.test_waits, tests.test_y.Slow.setUpClass", reason)
        for leak in ("abc123", "10.0.0.7", "AssertionError", "spaces"):
            self.assertNotIn(leak, reason)

    def test_failed_tests_keeps_three_and_counts_the_rest(self):
        out = "\n".join(f"FAIL: test_{i} (tests.test_m.C.test_{i})" for i in range(5))
        self.assertEqual(follow_main.failed_tests(out),
                         "tests.test_m.C.test_0, tests.test_m.C.test_1, tests.test_m.C.test_2 and 2 more")
        self.assertEqual(follow_main.failed_tests("Ran 3 tests\nOK\n"), "")

    def test_a_failed_canary_reports_the_put_back(self):
        f = self.follower(FakeVM(NEW, fail={"tw-canary": 1}))
        self.assertEqual(f.follow(), 1)
        r = self.reports[0]
        self.assertEqual((r["result"], r["step"]), ("failed", "canary"))
        self.assertTrue(r["put_back"])

    def test_a_result_tw_git_did_not_take_goes_first_at_the_next_run(self):
        f = self.follower(FakeVM(NEW))
        self.refuse_report = True
        self.assertEqual(f.follow(), 0)
        self.assertEqual(self.reports, [])
        self.assertTrue(any(line.startswith("REPORT NOT SENT") for line in self.said))
        self.assertEqual(json.loads(f.state_file.read_text())["report_pending"]["commit"], NEW)
        # The install moved current, as deploy/install.sh does on the VM.
        (f.opt / "releases" / NEW).mkdir(parents=True, exist_ok=True)
        (f.opt / "current").unlink()
        (f.opt / "current").symlink_to(f.opt / "releases" / NEW)
        self.refuse_report = False
        self.assertEqual(f.follow(), 0)
        self.assertEqual([r["commit"] for r in self.reports], [NEW])
        self.assertIsNone(json.loads(f.state_file.read_text())["report_pending"])
        # And once taken, nothing goes again.
        self.assertEqual(f.follow(), 0)
        self.assertEqual(len(self.reports), 1)

    def test_a_fetch_that_fails_the_same_way_is_reported_once_and_its_end_too(self):
        vm = FakeVM(OLD)
        f = self.follower(vm)
        self.key_said(f)

        def broken(args, **kw):
            if "fetch" in args and args[-1].startswith("+refs/heads/main"):
                return subprocess.CompletedProcess(args, 128, "", "Could not resolve host")
            return vm(args, **kw)
        f.run_ = broken
        self.assertEqual(f.follow(), 1)
        self.assertEqual(f.follow(), 1)
        self.assertEqual([r["result"] for r in self.reports], ["fetch failed"])
        f.run_ = vm
        self.assertEqual(f.follow(), 0)
        self.assertEqual([r["result"] for r in self.reports], ["fetch failed", "fetched"])


@unittest.skipUnless(os.geteuid() == 0 and shutil.which("runuser"), "needs root, to hand the release to another user as the VM does")
class ApplyAsAnotherUser(unittest.TestCase):
    """The real git, a release root owns and a hermes that is not root: the
    apply, then the put-back's apply of the earlier release."""

    def setUp(self):
        self.user = "nobody"
        self.root = Path(tempfile.mkdtemp())
        os.chmod(self.root, 0o755)
        self.f = follow_main.Follower(policy(), root=self.root, say=lambda s: None)
        self.f.r = {**self.f.r, "hermes_user": self.user}
        rel = self.root / "src"
        g = ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-C", str(rel)]
        subprocess.run(["git", "init", "-q", str(rel)], check=True)
        (rel / "scripts").mkdir()
        self.commits = []
        for n in (1, 2):
            (rel / "scripts" / "apply.py").write_text(f"import sys; print('apply {n}', sys.argv[1:])\n")
            subprocess.run([*g, "add", "-A"], check=True)
            subprocess.run([*g, "commit", "-q", "-m", str(n)], check=True)
            self.commits.append(subprocess.run([*g, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip())
        for c in self.commits:
            dest = self.f.opt / "releases" / c
            subprocess.run(["git", "clone", "-q", "--no-checkout", str(rel), str(dest)], check=True)
            subprocess.run(["git", "-C", str(dest), "-c", "advice.detachedHead=false", "checkout", "-q", "--detach", c], check=True)
        # Root's folders stay closed to hermes, as on the VM (1 Nov:
        # /srv/tw/follow is 0700): the apply must not need any of them.
        for d in (self.f.opt, self.f.opt.parent):
            os.chmod(d, 0o700)
        self.f.mirror.parent.mkdir(parents=True)
        for d in (self.f.mirror.parent, self.f.mirror.parent.parent, self.f.mirror.parent.parent.parent):
            os.chmod(d, 0o700)
        home = self.f.hermes_releases.parent
        home.mkdir(parents=True)
        for d in (home.parent, home.parent.parent):
            os.chmod(d, 0o755)
        shutil.chown(home, self.user)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_the_apply_and_the_put_back_both_work_as_hermes(self):
        new, old = self.commits[1], self.commits[0]
        for c in (new, old):
            self.f.apply(self.f.opt / "releases" / c, c)
            mine = self.f.hermes_releases / c
            self.assertEqual(mine.stat().st_uid, pwd_uid(self.user))
            head = subprocess.run(["git", "-c", f"safe.directory={mine}", "-C", str(mine), "rev-parse", "HEAD"],
                                  capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(head, c)
            self.assertEqual(os.readlink(self.f.hermes_releases.parent / "current"), str(mine))


def pwd_uid(name: str) -> int:
    import pwd
    return pwd.getpwnam(name).pw_uid


if __name__ == "__main__":
    unittest.main()

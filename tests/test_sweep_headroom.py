"""The existing hourly sweep may reclaim only regenerable APT metadata."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

if not sys.platform.startswith("linux"):
    raise unittest.SkipTest("the hourly APT maintenance runs only on the Oracle VM")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from thornswood_brokers import sweep


class SweepHeadroom(unittest.TestCase):
    def run_check(self, free, *, preview=False, locked=False, apt_exit=0, disk_match=True):
        values = list(free)
        read_free = Mock(side_effect=values)
        commands = []
        said = []

        def run(args, **kwargs):
            commands.append(args)
            if args[0] == "/usr/bin/fuser":
                return Mock(returncode=0 if locked else 1)
            return Mock(returncode=apt_exit)

        def stat(path):
            return SimpleNamespace(st_dev=1 if disk_match or path == sweep.APT_LISTS else 2)

        with (patch.object(sweep.host, "disk_free_gib", read_free), patch.object(sweep.subprocess, "run", run),
              patch.object(Path, "resolve", lambda path, **_: path), patch.object(Path, "stat", stat)):
            sweep.apt_headroom(Path("/srv/tw"), 25, said.append, preview=preview)
        self.assertEqual(read_free.call_count, len(values))
        return commands, said

    def test_it_cleans_the_package_index_before_the_admission_floor(self):
        commands, said = self.run_check([25.125, 25.5])
        self.assertEqual(commands[0][0], "/usr/bin/fuser")
        self.assertIn("/var/lib/dpkg/lock-frontend", commands[0])
        self.assertEqual(commands[1], ["/usr/bin/apt-get", "-o", "Dir::State::lists=/var/lib/apt/lists/",
                                       "-o", "Dir::Cache::pkgcache=", "-o", "Dir::Cache::srcpkgcache=", "distclean"])
        self.assertIn("25.50 GiB free", said[-1])
        self.assertIn("0.50 GiB above", said[-1])

    def test_healthy_and_preview_never_run_apt_or_lock_checks(self):
        for free, preview in ((25.25, False), (24.75, True)):
            with self.subTest(free=free, preview=preview):
                commands, said = self.run_check([free], preview=preview)
                self.assertEqual(commands, [])
                self.assertTrue(said)

    def test_a_busy_package_lock_defers_without_touching_the_index(self):
        commands, said = self.run_check([24.875], locked=True)
        self.assertEqual(len(commands), 1)
        self.assertIn("package operation", said[-1])

    def test_another_filesystem_cannot_recover_the_fleet_headroom(self):
        commands, said = self.run_check([24.875], disk_match=False)
        self.assertEqual(commands, [])
        self.assertIn("not on the fleet filesystem", said[-1])

    def test_a_failed_cleanup_still_reports_measured_shortfall(self):
        _, said = self.run_check([24.875, 24.875], apt_exit=100)
        self.assertTrue(any("exit 100" in line for line in said))
        self.assertIn("0.12 GiB below", said[-1])

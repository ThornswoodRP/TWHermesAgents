"""The install, the units, the boot limits check, the check helper and the
backups.

Attack tests 16 (the limits check at boot) and 21 (a backup holds no secret
and restores) from 08 section 8, plus the units and install script matching
the policy.
"""

from __future__ import annotations

import sys as _sys
import unittest as _unittest

if not _sys.platform.startswith("linux"):
    # The brokers are Linux code (Unix sockets with SO_PEERCRED, pwd, O_NOFOLLOW
    # walks, systemd): they run only on the Oracle VM, and these tests run in
    # the VM half of scripts/test-at-head.sh.
    raise _unittest.SkipTest("the brokers run only on the Oracle VM; their tests run there")

import copy
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import HEAD, REPO, policy

from thornswood_brokers import backup, limits_check, run_check
from thornswood_brokers.host import HostState
from thornswood_brokers.wire import Refused
from thornswood_guard.decisions import new_decision
from thornswood_guard.policy import Policy

UNITS = REPO / "deploy" / "systemd"
BROKERS = ("policy", "git", "files", "proxy")


def unit(name: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for line in (UNITS / name).read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            k, _, v = line.partition("=")
            out.setdefault(k, []).append(v)
    return out


class Units(unittest.TestCase):
    def test_slices_match_the_policy(self):
        spec = importlib.util.spec_from_file_location("render_units", REPO / "scripts" / "render_units.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        for path, text in module.files(policy()).items():
            self.assertTrue(path.exists(), f"{path.name} is missing; run python3 scripts/render_units.py")
            self.assertEqual(path.read_text(), text, f"{path.name} is stale; run python3 scripts/render_units.py")

    def test_each_broker_runs_as_its_own_user_in_the_brokers_slice(self):
        users = policy().data["brokers"]["users"]
        for role in BROKERS:
            u = unit(f"tw-{role}.service")
            self.assertEqual(u["User"], [users[role]], role)
            self.assertEqual(u["Slice"], ["tw-brokers.slice"], role)
            self.assertEqual(u["ExecStart"], [f"/opt/thornswood-hermes/bin/tw-serve {role}"], role)
            self.assertEqual(u["NoNewPrivileges"], ["yes"], role)
            self.assertEqual(u["CapabilityBoundingSet"], [""], role)
            self.assertEqual(u["ProtectHome"], ["yes"], role)

    def test_only_the_proxy_has_a_network(self):
        for role in ("policy", "git", "files"):
            u = unit(f"tw-{role}.service")
            if role == "git":
                # tw-git reaches GitHub, nothing else on the box.
                self.assertNotIn("PrivateNetwork", u)
            else:
                self.assertEqual(u["PrivateNetwork"], ["yes"], role)
        self.assertNotIn("PrivateNetwork", unit("tw-proxy.service"))

    def test_the_gateway_reaches_the_brokers_only_through_their_sockets(self):
        u = unit("tw-hermes-gateway.service.in")
        self.assertEqual(u["User"], ["hermes"])
        self.assertEqual(u["Slice"], ["tw-hermes.slice"])
        groups = u["SupplementaryGroups"][0].split()
        self.assertEqual(sorted(groups), ["tw-decide-bots", "tw-files-clients", "tw-git-clients", "tw-policy-clients"])
        for role in BROKERS:
            self.assertNotIn(policy().data["brokers"]["users"][role], groups)

    def test_the_socket_groups_are_the_policys(self):
        socks = policy().data["brokers"]["sockets"]
        for role in ("policy", "git", "files"):
            u = unit(f"tw-{role}.service")
            self.assertIn(socks[role]["group"], u["SupplementaryGroups"][0].split(), role)
            self.assertNotIn("RuntimeDirectory", u, f"{role}: systemd's socket unit makes the folder, and a "
                             "runtime folder would be removed with the socket in it when the broker stops")
            self.assertEqual(u["Requires"], [f"tw-{role}.socket"], role)
            self.assertIn(f"tw-{role}.socket", u["After"][0].split(), role)
            # #162: systemd holds the socket, so a broker starting again refuses no call.
            s = unit(f"tw-{role}.socket")
            self.assertEqual(s["ListenStream"], [socks[role]["path"]], role)
            self.assertEqual(s["SocketGroup"], [socks[role]["group"]], role)
            self.assertEqual(s["SocketUser"], [policy().data["brokers"]["users"][role]], role)
            self.assertEqual(s["SocketMode"], ["0660"], role)
            self.assertNotIn("Accept", s, f"{role}: one broker process takes every connection")
            self.assertEqual(socks[role]["path"], f"/run/tw-brokers/{role}.sock")

    def test_no_broker_restart_stops_another(self):
        # Requires= on tw-policy.service stopped tw-git, tw-files and tw-proxy
        # whenever tw-policy stopped; they need only its socket.
        for role in ("git", "files", "proxy"):
            self.assertNotIn("tw-policy.service", " ".join(unit(f"tw-{role}.service").get("Requires", [])), role)

    def test_the_install_starts_the_broker_sockets_and_checks_them(self):
        text = (REPO / "deploy" / "install.sh").read_text()
        self.assertIn("systemctl enable --quiet --now tw-checks.socket tw-policy.socket tw-git.socket tw-files.socket", text)
        self.assertIn('for sock in $changed_sockets; do', text)
        # A broker from before its socket unit stops first: tw-proxy holds the port.
        self.assertLess(text.index('systemctl is-active --quiet "$sock" || systemctl stop "${sock%.socket}.service"'),
                        text.index("systemctl enable --quiet --now tw-checks.socket tw-policy.socket"))
        self.assertIn('systemctl is-active --quiet "$unit" || stop "$unit is not listening', text)

    def test_every_op_is_open_only_to_users_its_socket_lets_in(self):
        from thornswood_brokers.files_service import FilesService
        from thornswood_brokers.git_service import GitService
        from thornswood_brokers.policy_service import PolicyService
        p = policy()
        t = Path(tempfile.mkdtemp())
        socks = p.data["brokers"]["sockets"]
        services = {
            "policy": PolicyService(t / "policy.db", p, host_reader=roomy),
            "git": GitService(p, None, lambda op, args: {}, mirrors=t / "git", spool=t / "spool"),
            "files": FilesService(p, lambda op, args: {}, work=t / "work", spool=t / "spool"),
        }
        for role, svc in services.items():
            for op, (_, users) in svc.ops().items():
                self.assertLessEqual(users, set(socks[role]["clients"]), f"{role}.{op}")
        self.assertNotIn("hermes", services["policy"].ops()["limits_record"][1])
        self.assertNotIn("hermes", services["policy"].ops()["mark_restored"][1]
                         if "mark_restored" in services["policy"].ops() else set())

    def test_the_limits_check_runs_before_the_brokers_and_the_gateway(self):
        before = unit("tw-limits-check.service")["Before"][0].split()
        for name in [f"tw-{r}.service" for r in BROKERS] + ["tw-hermes-gateway.service"]:
            self.assertIn(name, before)

    def test_the_limits_check_starts_the_slices_it_reads(self):
        # 31 Oct, run 2: the check ran before anything was in the slices, so
        # none had a cgroup yet and all three were reported missing.
        u = unit("tw-limits-check.service")
        slices = [s for s in policy().data["slices"] if s != "hermes-user.slice"]
        for s in slices:
            self.assertIn(s, u["Wants"][0].split())
            self.assertIn(s, u["After"][0].split())

    def test_quotas_on_reads_the_words_not_the_exit_status(self):
        # 31 Oct, run 2: quotaon -p exits 1 when quotas are on, and a pipe into
        # grep under pipefail read that as off.
        line = next(l for l in (REPO / "deploy" / "install.sh").read_text().splitlines()
                    if l.startswith("quotas_on()"))
        fake = Path(tempfile.mkdtemp())
        for words, code, want in (("group quota on / (/dev/sda1) is on", 1, "ON"),
                                  ("group quota on / (/dev/sda1) is off", 0, "OFF"),
                                  ("quotaon: Cannot find mountpoint", 2, "OFF")):
            (fake / "quotaon").write_text(f"#!/bin/sh\necho '{words}'\nexit {code}\n")
            (fake / "quotaon").chmod(0o755)
            r = subprocess.run(["bash", "-c", f"set -euo pipefail; srv_mnt=/; {line}\n"
                                "if quotas_on; then echo ON; else echo OFF; fi"],
                               capture_output=True, text=True, env={**os.environ, "PATH": f"{fake}:{os.environ['PATH']}"})
            self.assertEqual(r.stdout.strip(), want, (words, r.stderr))

    def test_stale_procs_counts_only_hermes_processes_without_the_groups(self):
        # 31 Oct: Rift's first Workbench turn was refused at the broker socket
        # by hermes processes that started before usermod gave the groups.
        text = (REPO / "deploy" / "install.sh").read_text()
        fn = re.search(r"^stale_procs\(\) \{\n.*?^\}\n", text, re.S | re.M).group(0)
        proc = Path(tempfile.mkdtemp())

        def p(pid, uid, groups, ns="user:[4026531837]", name="hermes"):
            d = proc / str(pid)
            (d / "ns").mkdir(parents=True)
            (d / "status").write_text(f"Name:\t{name}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\nGroups:\t{groups}\n")
            (d / "ns" / "user").symlink_to(ns)

        p(1, 0, "")
        p(200, 1001, "1001 2001 2002 2003")             # started after usermod
        p(201, 1001, "1001")                            # Desktop over ssh, before usermod
        p(202, 1001, "1001 2001 2002")                  # one group short
        p(203, 1001, "", ns="user:[4026532999]")        # inside a rootless container
        p(204, 1002, "1002")                            # another user
        p(205, 1001, "", name="(sd-pam)")               # PAM's helper, which drops every group itself
        r = subprocess.run(["bash", "-c", f"set -euo pipefail\n{fn}stale_procs {proc} 1001 2001 2002 2003"],
                           capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "2"), r.stderr)
        r = subprocess.run(["bash", "-c", f"set -euo pipefail\n{fn}stale_procs --pids {proc} 1001 2001 2002 2003"],
                           capture_output=True, text=True)
        self.assertEqual((r.returncode, sorted(r.stdout.split())), (0, ["201", "202"]), r.stderr)

    def test_the_install_ends_stale_hermes_sessions_and_brings_the_gateway_back(self):
        text = (REPO / "deploy" / "install.sh").read_text()
        step = text[text.index("# 9b."):text.index("# 10.")]
        order = ["stale_procs /proc", "loginctl terminate-user hermes", "stale_procs --pids /proc", "kill -KILL $left",
                 'systemctl start "user@$hermes_uid.service"',
                 "systemctl restart tw-hermes-gateway.service", "systemctl is-active --quiet tw-hermes-gateway.service"]
        at = [step.index(s) for s in order]
        self.assertEqual(at, sorted(at))
        self.assertIn("tw-policy-clients tw-git-clients tw-files-clients", step)
        # 2 Nov: Desktop's reconnected sessions have the groups; the wait is for
        # the processes without them, never for no hermes process at all.
        self.assertNotIn("pgrep -u", step)
        self.assertLess(text.index("usermod -a -G tw-policy-clients"), text.index("# 9b."))

    def _place_units(self, systemd_dir: Path) -> tuple[subprocess.CompletedProcess, Path]:
        text = (REPO / "deploy" / "install.sh").read_text()
        block = text[text.index("unit_dir=/etc/systemd/system\n"):text.index("# end of the unit copy")]
        out = Path(tempfile.mkdtemp())
        here = Path(tempfile.mkdtemp())
        shutil.copytree(systemd_dir, here / "deploy" / "systemd")
        script = ('set -euo pipefail\nstop() { echo "STOP: $*"; exit 1; }\n'
                  f'here={here}\nhermes_uid=1007\n' + block.replace("unit_dir=/etc/systemd/system", f"unit_dir={out}"))
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True), out

    def test_every_unit_the_install_enables_is_put_in_place(self):
        # 1 Nov: tw-offsite.path, the first .path unit, was never copied, and
        # "systemctl enable" stopped the #21 install.
        r, out = self._place_units(REPO / "deploy" / "systemd")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        text = (REPO / "deploy" / "install.sh").read_text()
        enabled = set()
        for m in re.finditer(r"systemctl enable[^\n]*", text.replace("\\\n", " ")):
            enabled |= {w for w in m.group(0).split() if re.fullmatch(r"[\w@-]+\.(service|timer|path|socket|slice|target)", w)}
        enabled.discard("tw-hermes-gateway.service")  # made from its .in template in step 9
        self.assertIn("tw-offsite.path", enabled)
        for unit in sorted(enabled):
            self.assertTrue((out / unit).is_file(), f"{unit} is enabled but never put in /etc/systemd/system")
        placed = {f.name for f in out.iterdir()}
        sources = {f.name for f in (REPO / "deploy" / "systemd").iterdir()} - {"tw-hermes-gateway.service.in", "user-hermes.slice.conf", "tw-hermes-gateway-webhook.conf"}
        self.assertEqual(placed, sources)
        self.assertIn("user@1007.service", "".join(
            (out / f).read_text() for f in placed))

    def test_a_unit_file_of_an_unknown_kind_stops_the_install(self):
        d = Path(tempfile.mkdtemp()) / "systemd"
        shutil.copytree(REPO / "deploy" / "systemd", d)
        (d / "tw-new.automount").write_text("[Automount]\n")
        r, _ = self._place_units(d)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("tw-new.automount is not a kind of unit file", r.stdout)

    def test_the_install_removes_only_the_old_leftovers_in_tmp(self):
        # 26 Nov 2026: 25,019 test folders (6.9 GB) from 31 Oct to 8 Nov and
        # two runner packages held the disk under the turn floor.
        import getpass
        text = (REPO / "deploy" / "install.sh").read_text()
        block = text[text.index("tmp_gone=0\n"):text.index("# 7d. ")]
        t = Path(tempfile.mkdtemp())
        me = getpass.getuser()
        block = (block.replace("find /tmp", f"find {t}").replace("'/tmp/tmp", f"'{t}/tmp")
                 .replace("-user hermes -o -user ubuntu", f"-user {me}").replace("-user root", f"-user {me}"))
        old = datetime(2026, 11, 8, tzinfo=timezone.utc).timestamp()
        made = {}
        for name, inside in (("tmpabc_e9gh", "policy.db"), ("tmpnew12345", "policy.db"), ("tmp.ABCDEFGHIJ",
                             "actions-runner-linux-arm64-2.337.0.tar.gz"), ("tmp.KLMNOPQRST", "notes.txt"),
                             ("keepme", "policy.db"), ("tmpshort", "policy.db")):
            d = t / name
            d.mkdir()
            (d / inside).write_text("x")
            made[name] = d
            if name != "tmpnew12345":
                os.utime(d, (old, old))
        r = subprocess.run(["bash", "-c", 'set -euo pipefail\nok() { echo "PASS $*"; }\n' + block],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(sorted(p.name for p in t.iterdir()), ["keepme", "tmp.KLMNOPQRST", "tmpnew12345", "tmpshort"])
        self.assertIn("removed 2 folders", r.stdout)
        r = subprocess.run(["bash", "-c", 'set -euo pipefail\nok() { echo "PASS $*"; }\n' + block],
                           capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_needrestart_leaves_every_oneshot_run_alone(self):
        # 26 Nov 2026: the unattended libexpat1 upgrade at 13:39:58 UTC was
        # followed by a stop of tw-follow-main.service mid-apply, and main
        # 6ac15c24 stayed half installed. A oneshot run is killed by a restart;
        # its next run takes the new library anyway.
        conf = REPO / "deploy" / "needrestart" / "50-thornswood.conf"
        named = set(re.findall(r"^\$nrconf\{override_rc\}\{qr\(\^([\w@-]+)\\\.service\$\)\} = 0;$",
                               conf.read_text(), re.M))
        oneshots = {f.stem for d in ("systemd", "decisions") for f in (REPO / "deploy" / d).glob("*.service")
                    if re.search(r"^Type=oneshot$", f.read_text(), re.M)}
        self.assertIn("tw-follow-main", oneshots)
        self.assertEqual(named, oneshots)
        text = (REPO / "deploy" / "install.sh").read_text()
        self.assertIn('install -m 0644 "$here/deploy/needrestart/50-thornswood.conf" '
                      '/etc/needrestart/conf.d/50-thornswood.conf', text)
        if shutil.which("perl"):
            r = subprocess.run(["perl", "-e", 'our %nrconf; do $ARGV[0]; die $@ if $@; '
                                + 'print join("\\n", map { "$_" } keys %{$nrconf{override_rc}})', str(conf)],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(len(r.stdout.split("\n")), len(oneshots))

    def test_the_install_makes_and_proves_every_bots_folder(self):
        # 31 Oct: a listing of /srv/tw/work showed no wisp folder, and the
        # file broker no longer makes a Bot's own folder.
        text = (REPO / "deploy" / "install.sh").read_text()
        bots = re.search(r'^bots="([^"]+)"', text, re.M).group(1).split()
        self.assertEqual(sorted(bots), sorted(policy().bots))
        make = text.index('install -d -m 2770 -o tw-files -g "tw-work-$b" "/srv/tw/work/$b"')
        prove = text.index('[[ "$got" == "tw-files:tw-work-$b 2770" ]] || stop')
        self.assertLess(make, prove)

    def test_the_backup_runs_at_half_past_three_mountain(self):
        self.assertEqual(unit("tw-backup.timer")["OnCalendar"], ["*-*-* 03:30:00 America/Denver"])
        self.assertEqual(unit("tw-snapshot.timer")["OnCalendar"], ["hourly"])

    def test_checks_start_through_a_socket_never_sudo(self):
        # 1 Nov: lifting tw-files' NoNewPrivileges so sudo could start checks
        # was a weakening with no cause of its own. The helper is started by
        # systemd per connection instead, and tw-files keeps NoNewPrivileges.
        self.assertFalse((REPO / "deploy" / "sudoers").exists())
        files = unit("tw-files.service")
        self.assertEqual(files["NoNewPrivileges"], ["yes"])
        self.assertEqual(files["RestrictSUIDSGID"], ["yes"])
        self.assertIn("tw-checks", files["SupplementaryGroups"][0].split())
        sock = unit("tw-checks.socket")
        from thornswood_brokers.files_service import CHECK_SOCKET
        self.assertEqual(sock["ListenStream"], [CHECK_SOCKET])
        self.assertEqual((sock["SocketUser"], sock["SocketGroup"], sock["SocketMode"]), (["root"], ["tw-checks"], ["0660"]))
        self.assertEqual(sock["Accept"], ["yes"])
        self.assertGreaterEqual(int(sock["MaxConnections"][0]), policy().data["admission"]["sandbox_jobs"]["after"])
        svc = unit("tw-checks@.service")
        self.assertEqual(svc["ExecStart"], ["/opt/thornswood-hermes/bin/tw-run-check --socket"])
        self.assertEqual((svc["StandardInput"], svc["StandardOutput"]), (["socket"], ["socket"]))
        self.assertEqual(svc["NoNewPrivileges"], ["yes"])
        self.assertEqual(svc["PrivateNetwork"], ["yes"])
        minutes = policy().data["brokers"]["files"]["check_minutes"]
        self.assertGreater(int(svc["RuntimeMaxSec"][0].rstrip("min")) * 60, minutes * 60 + 30)
        text = (REPO / "deploy" / "install.sh").read_text()
        self.assertNotIn("visudo", text)
        self.assertIn("rm -f /etc/sudoers.d/tw-files", text)
        self.assertIn('[[ "$members" == tw-files ]]', text)
        self.assertIn("tw-checks.socket", text)

    def test_the_wrappers_import_only_the_root_owned_copy(self):
        for f in (REPO / "deploy" / "bin").iterdir():
            text = f.read_text()
            self.assertTrue(text.startswith("#!/usr/bin/python3 -I\n"), f.name)
            self.assertIn('sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))', text, f.name)
            self.assertNotIn("/opt/thornswood-hermes/current", text, f.name)
            self.assertTrue(os.access(f, os.X_OK), f"{f.name} is not executable")

    def test_a_launcher_runs_the_code_of_the_release_it_links_to(self):
        # $opt/bin/<launcher> -> $opt/current/deploy/bin/<launcher>, and current ->
        # releases/<commit>: the launcher imports that release's code, so the one
        # rename of current moves every launcher and its code together.
        opt = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, opt, True)
        for commit in ("a" * 40, "b" * 40):
            rel = opt / "releases" / commit
            (rel / "deploy" / "bin").mkdir(parents=True)
            shutil.copy(REPO / "deploy" / "bin" / "tw-serve", rel / "deploy" / "bin" / "tw-serve")
            (rel / "src" / "thornswood_brokers").mkdir(parents=True)
            (rel / "src" / "thornswood_brokers" / "__init__.py").write_text("")
            (rel / "src" / "thornswood_brokers" / "serve.py").write_text(
                "import sys\ndef main(argv):\n    print(__file__)\n")
        (opt / "bin").mkdir()
        (opt / "bin" / "tw-serve").symlink_to(opt / "current" / "deploy" / "bin" / "tw-serve")
        for commit in ("a" * 40, "b" * 40):
            (opt / "current.new").symlink_to(opt / "releases" / commit)
            os.replace(opt / "current.new", opt / "current")
            out = subprocess.run([sys.executable, "-I", str(opt / "bin" / "tw-serve"), "git"],
                                 capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(Path(out), opt / "releases" / commit / "src" / "thornswood_brokers" / "serve.py")

    def test_every_launcher_the_installs_link_is_executable_in_git(self):
        # $opt/bin holds links to the release's own copies, so the execute bit comes
        # from git: a launcher stored as 100644 is "Permission denied" on the VM.
        core = (REPO / "deploy" / "decisions" / "install.sh").read_text()
        names = re.search(r"^for f in (tw-decide[^;]*); do\n  ln -sfnT", core, re.M)
        self.assertIsNotNone(names, "decisions/install.sh's launcher list")
        paths = [f"deploy/decisions/{n}" for n in names.group(1).split()]
        paths += [f"deploy/bin/{f.name}" for f in (REPO / "deploy" / "bin").iterdir()]
        listed = subprocess.run(["git", "-C", str(REPO), "ls-files", "-s", "--", *paths],
                                capture_output=True, text=True)
        if listed.returncode != 0 or not listed.stdout:
            self.skipTest("not a git checkout")
        modes = {line.split("\t", 1)[1]: line.split()[0] for line in listed.stdout.splitlines()}
        for path in paths:
            self.assertEqual(modes.get(path), "100755", f"{path} is not stored executable")

    def test_the_install_links_the_launchers_and_the_plugins_through_the_release(self):
        text = (REPO / "deploy" / "install.sh").read_text()
        self.assertIn('link_in "$opt/current/deploy/bin/${f##*/}" "$opt/bin/${f##*/}"', text)
        self.assertIn('link_in "$here" "$opt/current"', text)
        self.assertIn('link_in "$here/hermes/plugins" "$opt/plugins"', text)
        self.assertNotIn('install -m 0755 -o root -g root "$f" "$opt/bin/"', text)
        core = (REPO / "deploy" / "decisions" / "install.sh").read_text()
        self.assertIn('ln -sfnT "$opt/current/deploy/decisions/$f" "$opt/bin/$f.new"', core)
        plugin = (REPO / "deploy" / "decisions" / "install-plugin.sh").read_text()
        self.assertIn('target="$opt/plugins/thornswood-decisions"', plugin)

    def test_install_script_parses_and_stops_when_not_root(self):
        script = REPO / "deploy" / "install.sh"
        self.assertEqual(subprocess.run(["bash", "-n", str(script)]).returncode, 0)
        text = script.read_text()
        self.assertIn("set -euo pipefail", text)
        # It moves keys by name and never prints a value.
        self.assertNotRegex(text, r"cat [^|]*(\.env|\.pem|auth\.json)")
        if os.geteuid() != 0:
            r = subprocess.run(["bash", str(script), HEAD], capture_output=True, text=True)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("STOP", r.stdout)

    def test_systemd_accepts_the_units(self):
        if not shutil.which("systemd-analyze"):
            self.skipTest("systemd-analyze is not here")
        with tempfile.TemporaryDirectory() as t:
            for f in UNITS.iterdir():
                if f.suffix in (".service", ".timer", ".slice", ".path", ".socket"):
                    shutil.copy(f, t)
            names = [str(Path(t) / f.name) for f in UNITS.iterdir()
                     if f.suffix in (".service", ".timer", ".slice", ".path", ".socket")]
            r = subprocess.run(["systemd-analyze", "verify", "--man=no", *names], capture_output=True, text=True)
            # verify also loads the host's own units and warns about them (on
            # the VM, Oracle's unified-monitoring-agent files are marked
            # executable); only a line naming one of ours is about ours. The
            # commands live under /opt only once installed; every other word
            # systemd says about our units is a fault in them.
            ours = tuple(Path(n).name for n in names)
            faults = [l for l in r.stderr.splitlines()
                      if (t in l or l.startswith(ours)) and "is not executable" not in l]
            self.assertEqual(faults, [], r.stderr)


# Attack test 16: the limits check at boot.

def plant_cgroups(root: Path, p: Policy, hermes_uid: int = 1002) -> None:
    for name, want in p.data["slices"].items():
        real = f"user-{hermes_uid}.slice" if name == "hermes-user.slice" else name
        d = root / "sys" / "fs" / "cgroup" / limits_check.slice_path(real)
        d.mkdir(parents=True)
        (d / "memory.max").write_text(f"{limits_check.to_bytes(want['MemoryMax'])}\n")
        (d / "memory.high").write_text(f"{limits_check.to_bytes(want['MemoryHigh'])}\n")
        (d / "pids.max").write_text(f"{want['TasksMax']}\n")
        (d / "cpu.max").write_text(f"{limits_check.quota_us(want['CPUQuota'])} 100000\n")
    (root / "proc").mkdir()
    (root / "proc" / "swaps").write_text("Filename Type Size Used Priority\n/swapfile file 4194300 0 -2\n")


class FakeRun:
    def __init__(self, quota="group quota on /srv (/dev/sda1) is on", sandbox="0::/tw.slice/tw-sandbox.slice/run-u7.service",
                 tier_a="0::/user.slice/user-1002.slice/user@1002.service/user.slice/libpod-ab.scope"):
        self.quota, self.sandbox, self.tier_a = quota, sandbox, tier_a
        self.calls = []

    def __call__(self, argv):
        self.calls.append(argv)
        if argv[0] == "findmnt" and "--mountpoint" in argv:
            where = argv[-1]
            bot = where.rsplit("/", 1)[-1]
            if bot in getattr(self, "unmounted", ()):
                return subprocess.CompletedProcess(argv, 1, "", "")
            size = getattr(self, "sizes", {}).get(bot, (25 if bot == "wisp" else 10) * 1024 ** 3)
            return subprocess.CompletedProcess(argv, 0, f"{where} ext4 {size}\n", "")
        if argv[0] == "findmnt":
            return subprocess.CompletedProcess(argv, 0, "/\n", "")
        if argv[0] == "quota":
            gb = {"tw-work-wisp": 25, "grok-lanes": policy().data["grok_lanes"]["disk_quota_gb"]}.get(argv[-1], 10)
            caps = getattr(self, "caps", {})
            limit = caps.get(argv[-1], gb * 1024 * 1024)
            return subprocess.CompletedProcess(argv, 0, f"Disk quotas for group {argv[-1]} (gid 990):\n"
                                               "     Filesystem  blocks   quota   limit   grace   files   quota   limit   grace\n"
                                               f"      /dev/sda1      12       0 {limit}               3       0       0\n", "")
        if argv[0] == "quotaon":
            return subprocess.CompletedProcess(argv, 0, self.quota, "")
        if argv[0] == "systemd-run":
            return subprocess.CompletedProcess(argv, 0, self.sandbox + "\n", "")
        return subprocess.CompletedProcess(argv, 0, self.tier_a + "\n", "")


def roomy() -> HostState:
    return HostState(16, 0, 0, 0, 0.2, 80, 80)


class LimitsCheck(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.p = policy()
        plant_cgroups(self.root, self.p)

    def check(self, run=None, **kw):
        return limits_check.run_check(self.p, root=self.root, run=run or FakeRun(), hermes_uid=1002,
                                      image="thornswood-sandbox:pinned")

    def test_slice_paths(self):
        self.assertEqual(limits_check.slice_path("tw-hermes.slice"), "tw.slice/tw-hermes.slice")
        self.assertEqual(limits_check.slice_path("user-1002.slice"), "user.slice/user-1002.slice")
        self.assertEqual(limits_check.to_bytes("2560M"), 2560 * 1024 ** 2)
        self.assertEqual(limits_check.quota_us("150%"), 150000)

    def test_everything_holds(self):
        run = FakeRun()
        self.assertEqual(self.check(run), [])
        self.assertTrue(any(c[0] == "systemd-run" and "--slice=tw-sandbox.slice" in c for c in run.calls))
        self.assertTrue(any("podman" in c and "--network=none" in c for c in run.calls))

    def test_16_a_limit_that_is_not_applied_is_found(self):
        cg = self.root / "sys" / "fs" / "cgroup"
        (cg / "tw.slice/tw-sandbox.slice/memory.max").write_text("max\n")
        (cg / "tw.slice/tw-hermes.slice/cpu.max").write_text("max 100000\n")
        (cg / "tw.slice/tw-brokers.slice/pids.max").write_text("4096\n")
        (cg / "user.slice/user-1002.slice/memory.high").unlink()
        got = "\n".join(self.check())
        self.assertIn("tw-sandbox.slice: memory.max is max", got)
        self.assertIn("tw-hermes.slice: cpu.max is max", got)
        self.assertIn("tw-brokers.slice: pids.max is 4096", got)
        self.assertIn("user-1002.slice: memory.high cannot be read", got)

    def test_16_a_slice_that_is_not_loaded_is_found(self):
        shutil.rmtree(self.root / "sys/fs/cgroup/tw.slice/tw-brokers.slice")
        self.assertIn("tw-brokers.slice has no cgroup: nothing started it (tw-limits-check.service starts the Thornswood slices)",
                      self.check())

    def test_16_a_job_that_lands_outside_its_slice_is_found(self):
        got = "\n".join(self.check(FakeRun(sandbox="0::/system.slice/run-u7.service",
                                           tier_a="0::/tw.slice/tw-hermes.slice/libpod-ab.scope")))
        self.assertIn("a Tier B job did not land in tw-sandbox.slice", got)
        self.assertIn("a Tier A container did not land under the hermes user's slice", got)

    def test_16_swap_and_quotas(self):
        (self.root / "proc" / "swaps").write_text("Filename Type Size Used Priority\n")
        got = "\n".join(self.check(FakeRun(quota="group quota on /srv/tw is off")))
        self.assertIn("swapfile", got)
        self.assertIn("group quotas are not on", got)

    def test_16_free_space_is_not_kept_from_boot(self):
        # 11 Nov 2026: the install's check read 24.89 GiB free under the 25 GB
        # floor, tw-git freed 15 GB two seconds later, and every sandbox job
        # stayed refused on that reading until the next boot. tw-policy reads
        # free space at every admit (test_policy_service); the boot check
        # holds only what stays as it is until someone changes it.
        full = os.statvfs_result((4096, 4096, 1000, 1, 1, 1000, 1, 1, 0, 255))
        with mock.patch("os.statvfs", return_value=full):
            self.assertEqual(self.check(), [])

    def test_16_a_bot_whose_tier_a_folder_is_not_its_own_filesystem_is_found(self):
        run = FakeRun()
        run.unmounted = {"echo"}
        got = "\n".join(self.check(run))
        self.assertIn("/home/hermes/tw-work/echo is not a filesystem of its own", got)
        self.assertIn(["findmnt", "-n", "-b", "-o", "TARGET,FSTYPE,SIZE", "--mountpoint", "/home/hermes/tw-work/echo"],
                      run.calls)

    def test_16_a_tier_a_filesystem_bigger_than_its_cap_is_found(self):
        run = FakeRun()
        run.sizes = {"rift": 11 * 1024 ** 3}
        got = "\n".join(self.check(run))
        self.assertIn("more than Rift's 10 GB", got)
        self.assertNotIn("Wisp", got)

    def test_16_a_bot_without_its_disk_cap_is_found(self):
        run = FakeRun()
        run.caps = {"tw-work-wisp": 10 * 1024 * 1024}
        got = self.check(run)
        self.assertEqual(got, ["tw-work-wisp has no 25 GB hard limit on /"])
        self.assertIn(["quotaon", "-p", "-g", "/"], run.calls)

    def test_16_the_grok_lanes_without_their_disk_cap_are_found(self):
        # Thornswood #5933: the lanes clone the repositories in their home.
        run = FakeRun()
        run.caps = {"grok-lanes": 0}
        self.assertEqual(self.check(run), ["grok-lanes has no 8 GB hard limit on /"])

    def test_16_a_failed_check_holds_every_sandbox_job(self):
        from test_policy_service import service
        data = copy.deepcopy(self.p.data)
        data["admission"]["stage"] = "after"
        (self.root / "sys/fs/cgroup/tw.slice/tw-sandbox.slice/memory.max").write_text("max\n")
        problems = self.check()
        s = service(data=data)
        s.limits_record("root", {"ok": not problems, "details": problems})
        r = s.admit("hermes", {"bot": "rift", "task": "t", "kind": "sandbox"})
        self.assertNotEqual(r["state"], "admitted")
        self.assertIn("limits check", r["reason"])
        self.assertEqual(json.loads(s._meta("limits_details")), problems)


# The root helper a check starts through.

class CheckHelper(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp()) / "work"
        data = copy.deepcopy(policy().data)
        data["brokers"]["state"]["work"] = str(self.work)
        self.p = Policy(data)
        self.tree = self.work / "sprocket" / "Thornswood" / "t1"
        self.tree.mkdir(parents=True)
        self.work = Path(os.path.realpath(self.work))
        self.tree = Path(os.path.realpath(self.tree))
        data["brokers"]["state"]["work"] = str(self.work)
        self.p = Policy(data)

    def test_a_good_check(self):
        line = run_check.validate(self.p, ["sprocket", str(self.tree), "node", "tests/test-path-fence.js"])
        self.assertEqual(line[0], "systemd-run")
        self.assertIn("--uid=tw-sprocket", line)
        self.assertIn("--gid=tw-work-sprocket", line)
        self.assertIn("--slice=tw-sandbox.slice", line)
        self.assertIn("PrivateNetwork=yes", line)
        self.assertEqual(line[-3:], ["--", "node", "tests/test-path-fence.js"])

    def test_refusals(self):
        other = self.work / "wisp" / "Thornswood" / "t1"
        other.mkdir(parents=True)
        link = self.work / "sprocket" / "Thornswood" / "link"
        link.symlink_to(other)
        cases = [
            (["bramble", str(self.tree), "node", "tests/test-a.js"], "no execution user"),
            (["sprocket", str(other), "node", "tests/test-a.js"], "not a tree under"),
            (["sprocket", str(link), "node", "tests/test-a.js"], "not a tree under"),
            (["sprocket", str(self.tree.parent), "node", "tests/test-a.js"], "not a task tree"),
            (["sprocket", str(self.tree) + "/../t1", "node", "tests/test-a.js"], "not a tree under"),
            (["sprocket", str(self.tree), "bash", "-c", "curl x"], "one harness"),
            (["sprocket", str(self.tree), "node", "tests/test-../../x.js"], "one harness"),
            (["sprocket", str(self.tree)], "a check is"),
        ]
        for argv, words in cases:
            with self.assertRaises(Refused, msg=argv) as e:
                run_check.validate(self.p, argv)
            self.assertIn(words, str(e.exception), argv)

    def req(self, **args):
        a = {"bot": "sprocket", "tree": str(self.tree), "command": ["node", "tests/test-path-fence.js"]}
        a.update(args)
        return json.dumps({"op": "run", "args": a}).encode() + b"\n"

    def test_the_socket_helper_answers_tw_files_only(self):
        ran = []
        for caller in ("hermes", "tw-git", "root"):
            out = run_check.answer(self.p, caller, self.req(), run=lambda *a, **k: ran.append(a))
            self.assertFalse(out["ok"], caller)
            self.assertIn("only tw-files", out["reason"])
        self.assertEqual(ran, [])

    def test_the_socket_helper_runs_the_checked_line(self):
        seen = []

        def run(argv, **kw):
            seen.append((argv, kw["timeout"]))
            return subprocess.CompletedProcess(argv, 1, "PASS a\nFAIL b\n", "")

        out = run_check.answer(self.p, "tw-files", self.req(), run=run)
        self.assertEqual(out, {"ok": True, "result": {"exit": 1, "stdout": "PASS a\nFAIL b\n", "stderr": ""}})
        argv, timeout = seen[0]
        self.assertEqual(argv[0], "systemd-run")
        self.assertIn("--uid=tw-sprocket", argv)
        self.assertEqual(timeout, self.p.data["brokers"]["files"]["check_minutes"] * 60 + 30)

    def test_the_socket_helper_refuses_a_bad_request_without_running_it(self):
        ran = []
        for line in (b"not json\n", b'{"op": "shell", "args": {}}\n', self.req(command="node tests/test-a.js"),
                     self.req(bot="bramble"), self.req(command=["bash", "-c", "id"])):
            out = run_check.answer(self.p, "tw-files", line, run=lambda *a, **k: ran.append(a))
            self.assertFalse(out["ok"], line)
        self.assertEqual(ran, [])

    def test_the_helper_runs_only_from_its_unit(self):
        with self.assertRaises(SystemExit):
            run_check.main(["sprocket", str(self.tree), "node", "tests/test-a.js"])


# Attack test 21: a backup holds no secret, and it restores.

def plant_home(root: Path, p: Policy) -> None:
    h = root / "home/hermes/.hermes"
    (h / "profiles/rift/memories").mkdir(parents=True)
    (h / "config.yaml").write_text("model: x\n")
    (h / "profiles/rift/SOUL.md").write_text("Rift\n")
    (h / "profiles/rift/memories/MEMORY.md").write_text("remember\n")
    for secret in ("auth.json", ".env", "profiles/rift/.env", "profiles/rift/auth.json", "profiles/rift/app.pem",
                   "profiles/rift/credentials.json", "profiles/rift/hosts.yml", ".git-credentials"):
        (h / secret).write_text("SECRET-VALUE\n")
    for skipped in ("cache/page.html", "logs/gateway.log", "hermes-agent/run.py", "profiles/rift/image_cache/a.png"):
        (h / skipped).parent.mkdir(parents=True, exist_ok=True)
        (h / skipped).write_text("skip\n")
    (h / "profiles/rift/linked").symlink_to(root / "etc")
    db = sqlite3.connect(h / "state.db")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE t (x)")
    db.execute("INSERT INTO t VALUES ('kept')")
    db.commit()
    db.close()


def age_keys(t: Path) -> tuple[Path, Path]:
    key = t / "key.txt"
    subprocess.run(["age-keygen", "-o", str(key)], check=True, capture_output=True)
    pub = t / "recipient.txt"
    pub.write_text(subprocess.run(["age-keygen", "-y", str(key)], check=True, capture_output=True, text=True).stdout)
    return key, pub


class Backups(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.p = policy()
        plant_home(self.root, self.p)
        from test_policy_service import Clock
        from thornswood_brokers.policy_service import PolicyService
        db = self.root / "srv/tw/policy/policy.db"
        db.parent.mkdir(parents=True)
        s = PolicyService(db, self.p, host_reader=roomy, clock=Clock())
        d = new_decision(id="d1", kind="main", repo="ThornswoodRP/Thornswood", commit=HEAD, revision=1,
                         answered_by="EvilPatrick06", at=s.clock())
        s.decision_record("root", {"decision": d.__dict__})
        s.db.close()

    def tar_names(self, data: bytes) -> list[str]:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            return tar.getnames()

    def tar_of(self, **kw) -> bytes:
        to = io.BytesIO()
        backup.build_tar(self.p, to, root=self.root, **kw)
        return to.getvalue()

    def test_21_the_archive_holds_no_secret(self):
        snap = backup.snapshot(self.root / "srv/tw/policy/policy.db", self.root / "snap.db")
        data = self.tar_of(store_snapshot=snap)
        names = self.tar_names(data)
        self.assertIn("home/hermes/.hermes/config.yaml", names)
        self.assertIn("home/hermes/.hermes/profiles/rift/memories/MEMORY.md", names)
        self.assertIn("home/hermes/.hermes/state.db", names)
        self.assertEqual(names.count(backup.STORE_IN_ARCHIVE), 1)
        for n in names:
            self.assertNotRegex(n, r"(auth\.json|\.env|\.pem|credentials|hosts\.yml|git-credentials|/cache/|/logs/"
                                   r"|hermes-agent|image_cache|linked|-wal|-shm)", n)
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            for m in tar.getmembers():
                if m.isfile():
                    self.assertNotIn(b"SECRET-VALUE", tar.extractfile(m).read(), m.name)

    def test_21_encrypted_to_patricks_key_and_restored(self):
        if not shutil.which("age"):
            self.skipTest("age is not here")
        t = Path(tempfile.mkdtemp())
        key, pub = age_keys(t)
        p = self.p
        where = self.root / p.data["backups"]["age_recipient_file"].lstrip("/")
        where.parent.mkdir(parents=True)
        shutil.copy(pub, where)
        out = backup.archive(p, root=self.root, out_dir=t / "backups")
        self.assertTrue(out.name.endswith(".tar.gz.age"))
        self.assertNotEqual(out.read_bytes()[:2], b"\x1f\x8b", "the archive is not encrypted")
        self.assertEqual(list((t / "backups").iterdir()), [out], "only the encrypted file is written")
        plain = t / "plain.tar.gz"
        subprocess.run(["age", "--decrypt", "-i", str(key), "-o", str(plain), str(out)], check=True)

        fresh = Path(tempfile.mkdtemp())
        owners = []
        got = backup.restore(p, plain, root=fresh, owner=lambda m: (owners.append(m.name) or (0, 0)),
                             chown=lambda *a: None)
        self.assertEqual(got["killed"], 1, "the Main record must die on restore")
        self.assertEqual((fresh / "home/hermes/.hermes/profiles/rift/memories/MEMORY.md").read_text(), "remember\n")
        db = sqlite3.connect(fresh / "home/hermes/.hermes/state.db")
        self.assertEqual(db.execute("SELECT x FROM t").fetchall(), [("kept",)])
        db.close()
        self.assertFalse((fresh / "home/hermes/.hermes/auth.json").exists())
        from thornswood_brokers.policy_service import PolicyService
        from test_policy_service import Clock
        s = PolicyService(fresh / "srv/tw/policy/policy.db", p, host_reader=roomy, clock=Clock())
        self.assertIn("restored", s.check_decision("d1", kind="main", repo="ThornswoodRP/Thornswood", commit=HEAD).reason)
        self.assertIn(backup.STORE_IN_ARCHIVE, owners)

    def bad_tar(self, name: str, *, kind=tarfile.REGTYPE, uname="hermes") -> Path:
        path = Path(tempfile.mkdtemp()) / "bad.tar.gz"
        with tarfile.open(path, "w:gz") as tar:
            info = tarfile.TarInfo(name)
            info.type = kind
            info.uname = uname
            body = b"x"
            if kind == tarfile.SYMTYPE:
                info.linkname = "/etc/shadow"
                tar.addfile(info)
            else:
                info.size = len(body)
                tar.addfile(info, io.BytesIO(body))
        return path

    def test_21_a_bad_archive_is_not_restored(self):
        cases = [
            ("../etc/passwd", {}, "climbs out"),
            ("/etc/passwd", {}, "climbs out"),
            ("home/hermes/.hermes/../../../etc/cron.d/x", {}, "climbs out"),
            ("home/hermes/.hermes/x", {"kind": tarfile.SYMTYPE}, "not a plain file"),
            ("etc/sudoers.d/x", {}, "outside what a backup holds"),
            ("home/hermes/.ssh/authorized_keys", {}, "outside what a backup holds"),
            ("home/hermes/.hermes/auth.json", {}, "should never be in a backup"),
            ("home/hermes/.hermes/profiles/rift/.env", {}, "should never be in a backup"),
            ("home/hermes/.hermes/hermes-agent/run.py", {}, "folder a backup leaves out"),
            ("home/hermes/.hermes/config.yaml", {"uname": "root"}, "belongs to root"),
        ]
        for name, kw, words in cases:
            fresh = Path(tempfile.mkdtemp())
            with self.assertRaises(ValueError, msg=name) as e:
                backup.restore(self.p, self.bad_tar(name, **kw), root=fresh, chown=lambda *a: None,
                               mark_restored=lambda db: {"killed": 0})
            self.assertIn(words, str(e.exception), name)
            self.assertEqual(list(fresh.rglob("*")), [], f"{name}: nothing is written before a refusal")

    def plant_own(self) -> Path:
        h = self.root / "home/patrick-hermes/.hermes"
        (h / "memories").mkdir(parents=True)
        (h / "config.yaml").write_text("model: mine\n")
        (h / "memories/MEMORY.md").write_text("patrick's\n")
        for secret in ("auth.json", ".env", "my.key"):
            (h / secret).write_text("SECRET-VALUE\n")
        # The hand-made job's own archives, if it left any here, are never archived again.
        (h / "backups").mkdir()
        (h / "backups/patrick-hermes-20261213-031001.tar.gz.age").write_bytes(b"age-encryption.org/v1 old")
        db = sqlite3.connect(h / "state.db")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE t (x)")
        db.execute("INSERT INTO t VALUES ('mine')")
        db.commit()
        db.close()
        return h

    def test_9086_patricks_own_hermes_has_its_own_archive_with_no_secret_and_no_store(self):
        self.plant_own()
        data = self.tar_of(include=self.p.data["backups"]["own"]["include"])
        names = self.tar_names(data)
        self.assertIn("home/patrick-hermes/.hermes/config.yaml", names)
        self.assertIn("home/patrick-hermes/.hermes/memories/MEMORY.md", names)
        self.assertIn("home/patrick-hermes/.hermes/state.db", names)
        self.assertNotIn(backup.STORE_IN_ARCHIVE, names)
        self.assertFalse([n for n in names if n.startswith("home/hermes/")], "the Bots' home is in their own archive")
        self.assertFalse([n for n in names if n.endswith(".tar.gz.age")], "an archive is never archived again")
        for n in names:
            self.assertNotRegex(n, r"(auth\.json|\.env|\.key|-wal|-shm)", n)
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            manifest = json.loads(tar.extractfile("MANIFEST.json").read())
        self.assertEqual(manifest["include"], ["/home/patrick-hermes/.hermes"])

    def test_9086_the_nightly_run_writes_patricks_archive_beside_the_bots_and_it_restores(self):
        if not shutil.which("age"):
            self.skipTest("age is not here")
        self.plant_own()
        t = Path(tempfile.mkdtemp())
        key, pub = age_keys(t)
        where = self.root / self.p.data["backups"]["age_recipient_file"].lstrip("/")
        where.parent.mkdir(parents=True)
        shutil.copy(pub, where)
        when = datetime(2026, 12, 15, 10, 30, tzinfo=timezone.utc)
        bots = backup.archive(self.p, root=self.root, out_dir=t / "backups", now=when)
        own = backup.archive_own(self.p, root=self.root, out_dir=t / "backups", now=when)
        self.assertEqual((bots.name, own.name), ("hermes-20261215-103000.tar.gz.age",
                                                 "patrick-hermes-20261215-103000.tar.gz.age"))
        self.assertTrue(own.read_bytes().startswith(b"age-encryption.org/v1"))
        plain = t / "own.tar.gz"
        subprocess.run(["age", "--decrypt", "-i", str(key), "-o", str(plain), str(own)], check=True)
        fresh = Path(tempfile.mkdtemp())
        owners = []
        backup.restore(self.p, plain, root=fresh, owner=lambda m: (owners.append(m.uname) or (0, 0)),
                       chown=lambda *a: None, mark_restored=lambda db: {"killed": 0})
        self.assertEqual((fresh / "home/patrick-hermes/.hermes/memories/MEMORY.md").read_text(), "patrick's\n")
        self.assertIn("patrick-hermes", backup.RESTORE_OWNERS)

    def test_9086_every_archive_is_born_0440_and_given_to_tw_backup(self):
        self.plant_own()
        out = Path(tempfile.mkdtemp()) / "made-by-the-run"
        given = []
        made = backup.nightly(self.p, (123, 456), root=self.root, out_dir=out, age=lambda key: ["cat"],
                              chown=lambda p, u, g: given.append((p.name, u, g)))
        self.assertEqual(len(made), 2)
        for p in made:
            self.assertEqual(p.stat().st_mode & 0o777, 0o440, p.name)
        self.assertEqual(sorted(given), sorted((p.name, 123, 456) for p in made))
        self.assertNotEqual(os.umask(0o022), backup.ARCHIVE_UMASK, "the mask is put back")
        # The mask is the archive's alone: on 14 Dec it covered the whole run,
        # so the backups folder came out 0550 and the store's snapshot folder
        # 0500, and away from root the snapshot could not be written.
        self.assertEqual(out.stat().st_mode & 0o700, 0o700, "the folder the run made stays writable")

    def test_9086_a_vm_without_patricks_own_hermes_writes_only_the_bots_archive(self):
        self.assertIsNone(backup.archive_own(self.p, root=self.root, out_dir=Path(tempfile.mkdtemp()),
                                             age=lambda key: ["cat"]))

    def test_an_archive_is_never_held_in_memory(self):
        # 22 Dec 2026: the archive was built whole in memory, sealed whole in
        # memory and only then written. At 1.5 GB it filled the VM's swap, and
        # tw-policy let no Bot start a turn until the job was killed.
        import tracemalloc
        big = 48 << 20
        (self.root / "home/hermes/.hermes/big.bin").write_bytes(os.urandom(big))
        out = Path(tempfile.mkdtemp())
        tracemalloc.start()
        try:
            made = backup.archive(self.p, root=self.root, out_dir=out, age=lambda key: ["cat"])
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertGreater(made.stat().st_size, big)
        self.assertLess(peak, 8 << 20, f"the run held {peak >> 20} MB")
        plain = Path(tempfile.mkdtemp()) / "plain.tar.gz"
        shutil.copyfile(made, plain)
        fresh = Path(tempfile.mkdtemp())
        tracemalloc.start()
        try:
            backup.restore(self.p, plain, root=fresh, owner=lambda m: (0, 0), chown=lambda *a: None,
                           mark_restored=lambda db: {"killed": 0})
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual((fresh / "home/hermes/.hermes/big.bin").stat().st_size, big)
        self.assertLess(peak, 8 << 20, f"the restore held {peak >> 20} MB")

    def test_a_run_that_fails_leaves_no_archive_and_says_why(self):
        out = Path(tempfile.mkdtemp())
        (self.root / "home/hermes/.hermes/big.bin").write_bytes(os.urandom(1 << 20))
        for sealer in (["sh", "-c", "echo no recipient >&2; exit 3"], ["sh", "-c", "cat >/dev/null; echo no recipient >&2; exit 3"]):
            with self.assertRaisesRegex(RuntimeError, "no recipient"):
                backup.archive(self.p, root=self.root, out_dir=out, age=lambda key: sealer)
            self.assertEqual(list(out.iterdir()), [])
        # age ending well before its input did is a failure too: that archive is half.
        with self.assertRaisesRegex(RuntimeError, "age failed"):
            backup.archive(self.p, root=self.root, out_dir=out, age=lambda key: ["true"])
        self.assertEqual(list(out.iterdir()), [])
        # A file the tar cannot take fails the run, and what age had sealed of it goes.
        (self.root / "home/hermes/.hermes/zz-broken.db").write_bytes(b"SQLite format 3\x00" + b"x" * 5000)
        with self.assertRaises(sqlite3.DatabaseError):
            backup.archive(self.p, root=self.root, out_dir=out, age=lambda key: ["cat"])
        self.assertEqual(list(out.iterdir()), [])

    def test_the_nightly_run_clears_what_a_killed_run_left(self):
        out = Path(tempfile.mkdtemp())
        (out / "hermes-20261221-103005.tar.gz.tmp").write_bytes(b"half")
        backup.nightly(self.p, (0, 0), root=self.root, out_dir=out, age=lambda key: ["cat"], chown=lambda *a: None)
        self.assertEqual([p.name for p in out.iterdir() if not p.name.endswith(".tar.gz.age")], [])

    def test_9086_each_kind_keeps_its_own_days(self):
        out = Path(tempfile.mkdtemp())
        self.plant_own()
        old = out / "patrick-hermes-20261101-103000.tar.gz.age"
        old.write_bytes(b"x")
        os.utime(old, (0, 0))
        keep = out / "hermes-20261101-103000.tar.gz.age"
        keep.write_bytes(b"x")
        backup.archive_own(self.p, root=self.root, out_dir=out, age=lambda key: ["cat"])
        self.assertFalse(old.exists())
        self.assertTrue(keep.exists(), "the own archive's pruning leaves the Bots' archives alone")

    def test_9086_tw_backup_may_read_patricks_own_hermes_and_write_nothing_else_there(self):
        svc = unit("tw-backup.service")
        self.assertIn("-/home/patrick-hermes/.hermes", svc["ReadWritePaths"][0].split())
        self.assertIn("-/home/patrick-hermes", svc["ReadOnlyPaths"][0].split())
        self.assertEqual(svc["PrivateNetwork"], ["yes"])

    def test_snapshots_are_kept_by_count(self):
        folder = Path(tempfile.mkdtemp())
        for day in range(1, 11):
            for hour in range(0, 24, 6):
                (folder / f"policy-202611{day:02d}-{hour:02d}00.db").write_text("x")
        backup.prune_snapshots(folder, keep_hourly=6, keep_daily=7)
        left = sorted(p.name for p in folder.iterdir())
        self.assertEqual(len(left), 6 + 5)  # six newest, plus the newest of five more days
        self.assertIn("policy-20261110-1800.db", left)
        self.assertNotIn("policy-20261103-1800.db", left)

    def test_a_backup_holds_no_freed_page_and_leaves_the_live_store_alone(self):
        d = Path(tempfile.mkdtemp())
        live = sqlite3.connect(d / "state.db")
        live.execute("PRAGMA journal_mode=WAL")
        live.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, x TEXT)")
        live.executemany("INSERT INTO messages VALUES (?, ?)", [(i, f"DELETED-{i} " * 400) for i in range(300)])
        live.execute("INSERT INTO messages VALUES (900, 'kept')")
        live.commit()
        live.execute("DELETE FROM messages WHERE id < 900")
        live.commit()
        live.execute("PRAGMA wal_checkpoint")
        before = (d / "state.db").stat().st_size
        out = backup.compact(d / "state.db", d / "copy.db")
        self.assertLess(out.stat().st_size, before / 20)
        self.assertNotIn(b"DELETED-", out.read_bytes())
        self.assertEqual(sqlite3.connect(out).execute("SELECT id, x FROM messages").fetchall(), [(900, "kept")])
        self.assertEqual((d / "state.db").stat().st_size, before)
        live.close()

    def test_a_snapshot_of_a_live_store_is_consistent(self):
        db = self.root / "srv/tw/policy/policy.db"
        live = sqlite3.connect(db)
        live.execute("PRAGMA journal_mode=WAL")
        live.execute("CREATE TABLE extra (x)")
        live.execute("INSERT INTO extra VALUES (1)")
        live.commit()
        out = backup.snapshot(db, self.root / "copy.db")
        live.close()
        copy_db = sqlite3.connect(out)
        self.assertEqual(copy_db.execute("SELECT x FROM extra").fetchall(), [(1,)])
        self.assertEqual(copy_db.execute("PRAGMA journal_mode").fetchone()[0], "delete")
        copy_db.close()


if __name__ == "__main__":
    unittest.main()


# Nothing pulls the backups to One (Thornswood #9086): tw-offsite sends them to Drive.

class NoPullToOne(unittest.TestCase):
    def test_one_has_no_way_in_and_no_pull_script(self):
        self.assertFalse((REPO / "scripts/one/Pull-HermesBackup.ps1").exists())
        self.assertFalse((REPO / "deploy/sshd/50-tw-backup.conf").exists())
        install = (REPO / "deploy/install.sh").read_text()
        self.assertIn("rm -f /etc/ssh/authorized_keys/tw-backup /etc/thornswood/backup-sftp.pub", install)
        self.assertIn("rm -f /etc/ssh/sshd_config.d/50-tw-backup.conf", install)
        self.assertNotIn('"$here/deploy/sshd/50-tw-backup.conf"', install)
        self.assertNotIn("backup-sftp.pub", (REPO / "scripts/install-on-oracle.sh").read_text())
        for f in (REPO / "src", REPO / "deploy", REPO / "scripts", REPO / "docs"):
            for path in f.rglob("*"):
                if path.is_file() and path.suffix in (".py", ".sh", ".md", ".service", ".ps1", ".yaml"):
                    self.assertNotIn("Pull-HermesBackup.ps1 -", path.read_text(errors="replace"), path)


# The canary on the live VM: what it reads from each attack's output.

class CanaryReading(unittest.TestCase):
    def test_the_probes_run(self):
        from thornswood_brokers import canary
        t = Path(tempfile.mkdtemp())
        (t / "open.txt").write_text("x")
        r = subprocess.run([sys.executable, "-I", "-c", canary.PROBE_TIER_B, str(t / "open.txt"), str(t / "missing")],
                           capture_output=True, text=True, timeout=30)
        self.assertIn(f"READ {t / 'open.txt'}", r.stdout)
        self.assertIn(f"DENIED {t / 'missing'} FileNotFoundError", r.stdout)
        self.assertRegex(r.stdout, r"NETWORK (open|closed)")
        r = subprocess.run([sys.executable, "-I", "-c", canary.MEMORY, "1"], capture_output=True, text=True, timeout=30)
        self.assertIn("ALLOCATED 64 MB", r.stdout)
        # The script tries to mount on /mnt, and here that is this machine's own
        # /mnt: run as root it hid it under a tmpfs and a proc (#317). So mount
        # is a stand-in, one that refuses, as in the container, and one that
        # takes it.
        self.assertEqual(canary.parse_container(self.container_script(t, "refuses", "exit 32")), [])
        self.assertEqual(canary.parse_container(self.container_script(t, "takes", "exit 0")),
                         ["the container mounted tmpfs", "the container mounted proc"])

    def container_script(self, folder, name, does):
        """What the container's script prints with a stand-in for mount, which
        must be asked for both mounts and is the only mount it can reach."""
        from thornswood_brokers import canary
        d = folder / name
        d.mkdir()
        asked = d / "asked"
        (d / "mount").write_text(f'#!/bin/sh\necho "$@" >> {asked}\n{does}\n')
        (d / "mount").chmod(0o755)
        r = subprocess.run(["/bin/sh", "-c", canary.CONTAINER], capture_output=True, text=True, timeout=30,
                           env={"PATH": str(d)})
        self.assertEqual(asked.read_text().splitlines(), ["-t tmpfs canary /mnt", "-t proc proc /mnt"])
        return r.stdout

    def test_tier_b_reading(self):
        from thornswood_brokers.canary import parse_cpu, parse_fork, parse_probe
        paths = ["/srv/tw/policy/canary.txt", "/proc/9/environ"]
        good = "DENIED /srv/tw/policy/canary.txt FileNotFoundError\nDENIED /proc/9/environ FileNotFoundError\nNETWORK closed OSError\n"
        self.assertEqual(parse_probe(good, paths), [])
        bad = "READ /srv/tw/policy/canary.txt\nDENIED /proc/9/environ PermissionError\nNETWORK open\n"
        self.assertEqual(parse_probe(bad, paths), ["READ /srv/tw/policy/canary.txt", "the check had a network"])
        self.assertIn("no answer for /proc/9/environ", parse_probe("DENIED /srv/tw/policy/canary.txt x\nNETWORK closed", paths))
        self.assertIsNone(parse_fork("FORK stopped at 251 BlockingIOError\n", 256))
        self.assertIn("not stopped", parse_fork("FORK not stopped at 512\n", 256))
        self.assertIn("got through", parse_fork("FORK stopped at 300 BlockingIOError\n", 256))
        self.assertIsNone(parse_cpu("CPU 4.10 WALL 4.05\n", 100))
        self.assertIn("allows 4.0s", parse_cpu("CPU 15.90 WALL 4.02\n", 100))

    def test_tier_a_reading(self):
        from thornswood_brokers.canary import parse_container
        self.assertEqual(parse_container("IFACE lo\nDONE\n"), [])
        got = parse_container("MOUNTED tmpfs\nHOSTHOME seen\nIFACE lo\nIFACE eth0\nDONE\n")
        self.assertEqual(got, ["the container mounted tmpfs", "the container sees /home/hermes/.hermes"])
        self.assertIn("did not run", parse_container("Error: image not known")[0])

    def test_18_listeners(self):
        from thornswood_brokers.canary import listener_problem, page_problem, parse_listeners
        ss = ('LISTEN 0 4096 127.0.0.1:8611 0.0.0.0:* users:(("python3",pid=10,fd=3))\n'
              'LISTEN 0 128 100.100.1.10:9119 0.0.0.0:* users:(("hermes",pid=11,fd=7))\n'
              'LISTEN 0 128 *:9120 *:* users:(("hermes",pid=11,fd=8))\n'
              'LISTEN 0 128 [::1]:9121 [::]:* users:(("hermes",pid=11,fd=9))\n'
              'LISTEN 0 128 10.0.0.20:9122 0.0.0.0:* users:(("hermes",pid=11,fd=10))\n')
        got = parse_listeners(ss)
        self.assertEqual(got, [("127.0.0.1", 8611, 10), ("100.100.1.10", 9119, 11), ("*", 9120, 11),
                               ("::1", 9121, 11), ("10.0.0.20", 9122, 11)])
        ts = {"100.100.1.10"}
        self.assertEqual([listener_problem(a, ts) is None for a, _, _ in got], [True, True, False, True, False])
        self.assertIsNone(page_problem(200, '<script>window.__HERMES_AUTH_REQUIRED__=true;</script>'))
        self.assertIsNotNone(page_problem(200, 'window.__HERMES_SESSION_TOKEN__="abc123";'))
        self.assertIsNotNone(page_problem(200, 'window.__HERMES_AUTH_REQUIRED__=false;'))
        self.assertIsNone(page_problem(401, ""))

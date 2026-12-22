"""Claude Code for the Bots: the pins, the install step, Patrick's sign-in and
the check (Patrick's answer A on q-bots-claude-plan, 22 Dec 2026).

The Bots reach the Claude plan only through Anthropic's own program, signed
in by Patrick on Anthropic's own page, and stop before paid extra usage. No
test here signs in or asks a model anything.
"""

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from helpers import REPO, policy

from thornswood_guard.tool_guard import check_tool

# Both use what Python has only on Unix (pwd, os.chown), where the VM is.
try:
    from thornswood_brokers import claude_code
    from thornswood_brokers.backup import excluded
except ImportError:
    claude_code = excluded = None

SCRIPT = REPO / "deploy" / "claude-code.sh"
TEXT = SCRIPT.read_text(encoding="utf-8")
INSTALL = (REPO / "deploy" / "install.sh").read_text(encoding="utf-8")
SPEC = policy().data["claude_code"]


def value(name: str) -> str:
    return re.search(rf"^{name}=(\S+)$", TEXT, re.M).group(1)


def arch() -> str:
    m = os.uname().machine if hasattr(os, "uname") else ""
    return {"x86_64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(m, "")


class Pins(unittest.TestCase):
    def test_one_release_both_vm_cpus_by_hash(self):
        # 2.1.354 is the first release that knows claude-opus-5-6.
        self.assertGreaterEqual(tuple(int(n) for n in value("version").split(".")), (2, 1, 354))
        for cpu in ("x86_64) arch=x64", "aarch64|arm64) arch=arm64"):
            line = next(l for l in TEXT.splitlines() if cpu in l)
            self.assertRegex(line, r"sha=[0-9a-f]{64} ;;")
        self.assertIn('"https://downloads.claude.ai/claude-code-releases/$version/linux-$arch/claude"', TEXT)
        self.assertIn("--proto '=https'", TEXT)

    def test_the_add_on_is_one_whole_commit(self):
        self.assertRegex(value("addon_commit"), r"^[0-9a-f]{40}$")
        self.assertEqual(value("addon_repo"), "https://github.com/NousResearch/hermes-official-plugins")
        self.assertEqual(value("addon"), SPEC["addon"])

    def test_nothing_is_put_in_place_before_it_is_checked(self):
        lines = TEXT.splitlines()
        for check, move in (('[[ "$got" == "$sha" ]]', 'mv -T "$tmp/program"'),
                            ('[[ "$got" == "$addon_commit" ]]', 'mv -T "$tmp/addon"')):
            self.assertLess(next(i for i, l in enumerate(lines) if check in l),
                            next(i for i, l in enumerate(lines) if move in l))


class Settings(unittest.TestCase):
    def test_it_stops_before_paid_extra_usage(self):
        self.assertEqual(SPEC["settings"]["extra_usage"], "stop")
        self.assertLess(float(SPEC["settings"]["extra_usage_reserve_percent"]), 100)

    def test_the_sign_in_is_where_no_bot_reaches(self):
        login = SPEC["login"]
        self.assertTrue(login.startswith("/home/hermes/.hermes/"))
        # Not Claude Code's default folder, where Hermes's own anthropic provider looks.
        self.assertNotIn("/.claude", login)
        for cmd in (f"ls {login}", f"cat {login}/.credentials.json", "cat /tmp/x/.credentials.json"):
            self.assertFalse(check_tool(policy(), "wisp", "terminal", {"command": cmd}).allowed, cmd)

    @unittest.skipUnless(excluded, "Unix only")
    def test_no_backup_holds_the_sign_in(self):
        login, rules = SPEC["login"], policy().data["backups"]
        self.assertTrue(excluded(login.lstrip("/"), True, rules))
        self.assertTrue(excluded("home/hermes/.claude/.credentials.json", False, rules))

    def test_the_slice_has_room_for_every_call_at_once(self):
        # About 250 MB a call, over the 2,560 MB the gateway had already filled.
        mem = policy().data["slices"]["tw-hermes.slice"]
        self.assertEqual((mem["MemoryHigh"], mem["MemoryMax"]), ("4G", "4608M"))
        self.assertLessEqual(2560 + 250 * SPEC["settings"]["max_concurrent"], 4096)


class Install(unittest.TestCase):
    STEP = INSTALL[INSTALL.index("# 6a2."):INSTALL.index("# 6b.")]

    def test_the_folder_for_the_sign_in_is_made_by_its_owner(self):
        self.assertIn("runuser -u hermes -- sh -c 'umask 077; mkdir -p", self.STEP)
        self.assertIn('== "hermes 700"', self.STEP)

    def test_claude_code_is_on_nobodys_path(self):
        self.assertNotIn("/usr/local/bin", self.STEP)


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bash") and arch(), "Linux on x64 or arm64")
class Fetch(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.bin, self.dest, self.fetched = self.root / "bin", self.root / "claude", self.root / "fetched"
        self.bin.mkdir()
        curl = self.bin / "curl"
        curl.write_text('#!/bin/sh\nout=""\nwhile [ $# -gt 0 ]; do case "$1" in -o) out="$2"; shift;; https:*) '
                        f'echo "$1" >> "{self.fetched}";; esac; shift; done\necho not-claude > "$out"\n')
        curl.chmod(0o755)

    def test_a_download_that_is_not_the_release_is_refused(self):
        env = dict(os.environ, PATH=f"{self.bin}:{os.environ.get('PATH', '/usr/bin:/bin')}")
        r = subprocess.run(["bash", str(SCRIPT), str(self.dest)], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("not the pinned", r.stderr)
        self.assertIn(f"/{value('version')}/linux-{arch()}/claude", self.fetched.read_text())
        self.assertEqual(list(self.dest.iterdir()), [])


class Done:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


@unittest.skipUnless(claude_code, "Unix only")
class SignIn(unittest.TestCase):
    ENV = {"HOME": "/home/hermes", "USER": "hermes"}

    def test_claude_code_gets_nothing_of_the_callers(self):
        os.environ["ANTHROPIC_API_KEY"] = "x"
        self.addCleanup(os.environ.pop, "ANTHROPIC_API_KEY", None)
        env = claude_code.child_env(SPEC["login"], "/home/hermes")
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], SPEC["login"])
        argv = claude_code.as_user(["claude"], env)
        self.assertEqual(argv[:6], ["runuser", "-u", "hermes", "--", "env", "-i"])

    def said(self, **auth):
        return claude_code.signed_in(json.dumps(auth))

    def test_only_a_claude_plan_counts(self):
        ok, said = self.said(loggedIn=True, authMethod="claude.ai", apiProvider="firstParty", subscriptionType="max",
                             email="someone@example.com")
        self.assertTrue(ok)
        self.assertNotIn("example.com", said)
        self.assertFalse(self.said(loggedIn=False)[0])
        self.assertFalse(self.said(loggedIn=True, authMethod="api_key", apiProvider="firstParty")[0])
        self.assertFalse(self.said(loggedIn=True, authMethod="third_party", apiProvider="bedrock")[0])
        self.assertFalse(claude_code.signed_in("")[0])

    def test_a_sign_in_that_ends_soon_is_said(self):
        now = datetime.now(timezone.utc)
        self.assertIn("soon", self.said(loggedIn=True, loginExpiresAt=(now + timedelta(days=2)).isoformat())[1])
        self.assertNotIn("soon", self.said(loggedIn=True, loginExpiresAt=(now + timedelta(days=20)).isoformat())[1])
        self.assertFalse(self.said(loggedIn=True, loginExpiresAt=(now - timedelta(days=1)).isoformat())[0])

    def test_the_sign_in_is_claude_codes_own(self):
        ran = []

        def run(argv, **kw):
            ran.append(argv)
            return Done(stdout=json.dumps({"loggedIn": True, "authMethod": "claude.ai"}))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(claude_code.login(SPEC, self.ENV, Path("/x/claude"), run), 0)
        self.assertEqual(ran[0][-4:], ["/x/claude", "auth", "login", "--claudeai"])
        self.assertIn("DONE", out.getvalue())


@unittest.skipUnless(claude_code, "Unix only")
class Check(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        d = self.home / "claude-2.1.354-linux-x64"
        d.mkdir()
        (d / "claude").write_text("x")
        (self.home / "claude").symlink_to(d / "claude")
        (self.home / "addon").mkdir()
        (self.home / "addon" / "plugin.yaml").write_text("name: x\n")
        self.config = None

    def run_check(self, answer, turn=True, auth=None):
        def run(argv, **kw):
            if argv[-1] == "--version":
                return Done(stdout="2.1.354 (Claude Code)\n")
            if "auth" in argv:
                return Done(stdout=json.dumps(auth or {"loggedIn": True, "authMethod": "claude.ai"}))
            home = next(a for a in argv if a.startswith("HERMES_HOME=")).split("=", 1)[1]
            self.config = json.loads((Path(home) / "config.yaml").read_text())
            self.assertTrue((Path(home) / "plugins" / SPEC["addon"] / "plugin.yaml").is_file())
            return Done(stdout="a line\n" + json.dumps(answer) + "\n")
        env = {"HOME": "/home/hermes", "USER": "hermes"}
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = claude_code.check(SPEC, env, self.home, turn, lambda: ["helper"], run)
        return code, out.getvalue()

    def test_the_turn_goes_as_a_bots_does(self):
        code, out = self.run_check({"usage": ["Weekly 12% used"], "usage_error": None, "reply": "READY", "model": SPEC["model"]})
        self.assertEqual((code, out.count("PASS"), out.count("FAIL")), (0, 4, 0), out)
        got = self.config["plugins"]["entries"][SPEC["addon"]]["settings"]
        self.assertEqual(got, {**SPEC["settings"], "claude_config_dir": SPEC["login"]})
        self.assertEqual(self.config["fallback_providers"], [])

    def test_another_model_or_no_answer_fails(self):
        base = {"usage": [], "usage_error": None}
        self.assertEqual(self.run_check({**base, "reply": "READY", "model": "claude-opus-5-5"})[0], 1)
        code, out = self.run_check({**base, "reply": None, "turn_error": "refused"})
        self.assertEqual(code, 1)
        self.assertIn("refused", out)

    def test_limits_that_cannot_be_read_fail(self):
        self.assertEqual(self.run_check({"usage_error": "no"}, turn=False)[0], 1)

    def test_not_signed_in_stops_there(self):
        code, out = self.run_check({}, auth={"loggedIn": False})
        self.assertEqual(code, 1)
        self.assertIsNone(self.config)
        self.assertIn("tw-claude-login", out)


@unittest.skipUnless(os.environ.get("TW_TEST_CLAUDE_CODE") and claude_code, "the pinned Claude Code is fetched only by CI's VM job")
class Real(unittest.TestCase):
    """The very program the VM runs, with no sign-in."""

    def test_it_starts_and_says_it_is_not_signed_in(self):
        root = Path(os.environ["TW_TEST_CLAUDE_CODE"])
        program = root / f"claude-{value('version')}-linux-{arch()}" / "claude"
        self.assertTrue((root / f"addon-{value('addon_commit')}" / SPEC["addon"] / "plugin.yaml").is_file())
        home = tempfile.mkdtemp()
        env = claude_code.child_env(home + "/login", home)
        r = subprocess.run([program, "--version"], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.stdout.split()[0], value("version"), r.stderr)
        r = subprocess.run([program, "auth", "status", "--json"], capture_output=True, text=True, env=env, timeout=60)
        self.assertFalse(claude_code.signed_in(r.stdout)[0], r.stdout)


if __name__ == "__main__":
    unittest.main()

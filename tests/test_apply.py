"""scripts/apply.py against a stand-in for the VM's Hermes home, the rendered
profile files, and the repo itself holding no tokens."""

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml
from helpers import REPO, policy

from render_check import rendered, rendered_policy_json


def make_home(root: Path, bots, *, skip_skill=None, env_root="", env_bot=None) -> Path:
    home = root / ".hermes"
    for bot in bots:
        p = home / "profiles" / bot
        (p / "skills" / "thornswood" / "thornswood-ops").mkdir(parents=True)
        (p / "skills" / "thornswood" / "thornswood-guide").mkdir(parents=True)
        for skill in ("thornswood-ops", "thornswood-guide"):
            if skill != skip_skill:
                (p / "skills" / "thornswood" / skill / "SKILL.md").write_text("---\nname: x\n---\n", encoding="utf-8")
        (p / "SOUL.md").write_text(f"# SOUL.md\n\nYou're **{bot}**.\n", encoding="utf-8")
        (p / "config.yaml").write_text(
            "model:\n  default: anthropic/claude-opus-4.6\n  provider: auto\n  base_url: https://openrouter.ai/api/v1\n_config_version: 51\n",
            encoding="utf-8")
        (p / ".env").write_text("# Per-profile secrets for this Hermes profile.\n" + ((env_bot or {}).get(bot, "")), encoding="utf-8")
        (p / "memories").mkdir()
        (p / "memories" / "MEMORY.md").write_text("I am here.\n", encoding="utf-8")
    (home / ".env").write_text(env_root, encoding="utf-8")
    return home


# hermes_patches.py reads the checkout with GIT_CONFIG_NOSYSTEM, so the fake
# checkout is made the same way: a Windows runner's system core.autocrlf would
# otherwise store loop.py with LF while the script sees its CRLF as a change.
GIT_ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t",
               GIT_CONFIG_NOSYSTEM="1")


def fake_hermes_checkout(home: Path, patches: dict[str, str] | None = None) -> Path:
    """A stand-in for Hermes's own git checkout at <home>/hermes-agent, and a
    series file naming the patches its HEAD takes (none unless given)."""
    d = home / "hermes-agent"
    if not (d / ".git").exists():
        (d / "agent").mkdir(parents=True)
        (d / "agent" / "loop.py").write_text("def turn():\n    return 'ended'\n", encoding="utf-8", newline="\n")
        for cmd in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "v0"]):
            subprocess.run(["git", "-C", str(d), *cmd], check=True, env=GIT_ENV, capture_output=True)
    head = subprocess.run(["git", "-C", str(d), "rev-parse", "HEAD"], check=True, capture_output=True,
                          text=True).stdout.strip()
    folder = home.parent / "patches"
    folder.mkdir(exist_ok=True)
    for name, body in (patches or {}).items():
        (folder / name).write_text(body, encoding="utf-8", newline="\n")
    series = folder / "series.json"
    series.write_text(json.dumps({"series": {head: sorted(patches or {})}}), encoding="utf-8")
    return series


def set_claude_ready(repo: Path, ready: bool) -> dict:
    """Set claude_code.ready in that checkout's policy and return the section."""
    src = repo / "src" / "thornswood_guard" / "policy.json"
    data = json.loads(src.read_text(encoding="utf-8"))
    data["claude_code"]["ready"] = ready
    src.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return data["claude_code"]


class Apply(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # A clean checkout of this tree, committed, as the VM gets it, without
        # the Claude plan's route: ClaudeCodeReady below applies it with that.
        cls.root = Path(tempfile.mkdtemp())
        cls.repo = cls.root / "repo"
        shutil.copytree(REPO, cls.repo, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"))
        set_claude_ready(cls.repo, False)
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        for cmd in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "test"]):
            subprocess.run(["git", "-C", str(cls.repo), *cmd], check=True, env=env)
        cls.commit = subprocess.run(["git", "-C", str(cls.repo), "rev-parse", "HEAD"], check=True,
                                    capture_output=True, text=True).stdout.strip()

    def run_apply(self, home: Path, *extra, expect=None, image="present", podman=None, wake_secret=True,
                  hermes=None, hermes_patches=None):
        work = home.parent / "tw-work"
        secret = home.parent / "github-webhook.env"
        if wake_secret:
            secret.write_text("WEBHOOK_SECRET=" + "0" * 64 + "\n", encoding="utf-8")
        else:
            secret.unlink(missing_ok=True)
        state = home.parent / "podman.state"
        state.write_text(image, encoding="utf-8")
        fake = f"{Path(sys.executable).as_posix()} {(Path(__file__).with_name('fake_podman.py')).as_posix()}"
        fake_hermes = f"{Path(sys.executable).as_posix()} {(Path(__file__).with_name('fake_hermes.py')).as_posix()}"
        env = dict(os.environ, FAKE_PODMAN_STATE=str(state), FAKE_HERMES_STATE=str(home.parent / "hermes.json"))
        series = fake_hermes_checkout(home, hermes_patches)
        return subprocess.run([sys.executable, str(self.repo / "scripts" / "apply.py"), "--expect", expect or self.commit,
                               "--hermes-home", str(home), "--work-root", str(work), "--podman", podman or fake,
                               "--hermes", hermes or fake_hermes, "--wake-secret-file", str(secret),
                               "--hermes-series", str(series), "--job-helper", f"{fake_hermes} --helper", *extra],
                              capture_output=True, text=True, env=env)

    def hermes_state(self, home: Path) -> dict:
        f = home.parent / "hermes.json"
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}

    def podman_log(self, home: Path) -> str:
        log = home.parent / "podman.log"
        return log.read_text(encoding="utf-8") if log.exists() else ""

    def test_the_sandbox_image_is_pulled_before_anything_is_written(self):
        home = self.home()
        r = self.run_apply(home, image="missing")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("pull -q docker.io/nousresearch/hermes-sandbox:desktop", self.podman_log(home))
        cfg = yaml.safe_load((home / "profiles" / "rift" / "config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(cfg["terminal"]["backend"], "docker")
        self.assertEqual(cfg["terminal"]["docker_image"], "docker.io/nousresearch/hermes-sandbox:desktop")
        self.assertTrue(cfg["terminal"]["docker_network"])

    def test_a_failed_pull_changes_nothing(self):
        home = self.home()
        r = self.run_apply(home, image="broken-pull")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Pulling", r.stdout)
        self.assertFalse((home / "profiles" / "rift" / "plugins").exists())

    def test_check_never_pulls(self):
        home = self.home()
        r = self.run_apply(home, "--check", image="missing")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertNotIn("pull", self.podman_log(home))

    def test_no_podman_stops_everything(self):
        home = self.home()
        r = self.run_apply(home, podman="no-such-podman-here")
        self.assertEqual(r.returncode, 1)
        self.assertIn("podman could not be run", r.stdout)
        self.assertFalse((home / "profiles" / "rift" / "plugins").exists())

    def home(self, **kw):
        return make_home(Path(tempfile.mkdtemp()), list(policy().bots), **kw)

    # Patrick's answer A on q-hermes-vm-patches (26 Nov 2026): the VM's
    # Hermes runs our reviewed fixes until a Hermes release has them.
    FIX = ("--- a/agent/loop.py\n+++ b/agent/loop.py\n@@ -1,2 +1,3 @@\n def turn():\n"
           "+    fire_end_hook()\n     return 'ended'\n")

    def test_our_hermes_patches_go_on_once_and_reload_the_bots(self):
        home = self.home()
        hermes = home / "hermes-agent"
        patches = {"0013-turn-left-early-ends.patch": self.FIX}
        r = self.run_apply(home, "--check", hermes_patches=patches)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("runs none of our patches yet; the install puts on 0013", r.stdout)
        self.assertNotIn("fire_end_hook", (hermes / "agent" / "loop.py").read_text())
        r = self.run_apply(home, hermes_patches=patches)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("put our patches 0013 on Hermes", r.stdout)
        self.assertIn("fire_end_hook", (hermes / "agent" / "loop.py").read_text())
        head = subprocess.run(["git", "-C", str(hermes), "log", "--format=%s"], capture_output=True, text=True).stdout
        self.assertEqual(head.strip(), "v0", "HEAD stays the pinned commit")
        r = self.run_apply(home, hermes_patches=patches)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("runs our patches 0013, as hermes/patches/series.json says", r.stdout)
        self.assertTrue(r.stdout.strip().splitlines()[-1].startswith("RELOAD: not needed"), r.stdout)

    def test_the_first_patching_reloads_the_bots_even_with_their_configs_current(self):
        home = self.home()
        self.assertEqual(self.run_apply(home).returncode, 0)
        r = self.run_apply(home, hermes_patches={"0013-turn-left-early-ends.patch": self.FIX})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.strip().splitlines()[-1],
                         "RELOAD: needed; 1 file a running Bot holds changed: hermes-agent (our patches)")

    ADDS = ("--- /dev/null\n+++ b/agent/door.py\n@@ -0,0 +1,2 @@\n+def admit(pin, chat):\n"
            "+    return pin == chat\n")
    FIX_AGAIN = FIX.replace("fire_end_hook()", "fire_end_hook(once=True)")

    def hermes_patches(self, *args, home):
        return subprocess.run([sys.executable, str(self.repo / "scripts" / "hermes_patches.py"), *args,
                               "--hermes-dir", str(home / "hermes-agent"),
                               "--series", str(home.parent / "patches" / "series.json")], capture_output=True, text=True)

    def git_status(self, home):
        return subprocess.run(["git", "-C", str(home / "hermes-agent"), "status", "--porcelain"],
                              capture_output=True, text=True, env=GIT_ENV).stdout

    def test_a_series_that_grows_moves_the_checkout_to_it(self):
        home = self.home()
        hermes = home / "hermes-agent"
        self.assertEqual(self.run_apply(home, hermes_patches={"0013-turn-left-early-ends.patch": self.FIX}).returncode, 0)
        grown = {"0013-turn-left-early-ends.patch": self.FIX, "0015-door.patch": self.ADDS}
        r = self.run_apply(home, "--check", hermes_patches=grown)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("runs an earlier series of our patches; the install moves it to 0013, 0015", r.stdout)
        r = self.run_apply(home, hermes_patches=grown)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("from an earlier series of ours to our patches 0013, 0015", r.stdout)
        self.assertEqual(r.stdout.strip().splitlines()[-1],
                         "RELOAD: needed; 1 file a running Bot holds changed: hermes-agent (our patches)")
        self.assertIn("fire_end_hook()", (hermes / "agent" / "loop.py").read_text())
        self.assertTrue((hermes / "agent" / "door.py").is_file())
        r = self.run_apply(home, hermes_patches=grown)
        self.assertIn("runs our patches 0013, 0015, as hermes/patches/series.json says", r.stdout)

    def test_a_checkout_patched_before_the_record_moves_when_its_series_grows(self):
        # The VM's checkout took 0011, 0013 and 0014 before installs recorded their tree.
        home = self.home()
        hermes = home / "hermes-agent"
        fake_hermes_checkout(home)
        fix = home.parent / "by-an-older-install.patch"
        fix.write_text(self.FIX, encoding="utf-8", newline="\n")
        subprocess.run(["git", "-C", str(hermes), "apply", "--index", str(fix)], check=True, env=GIT_ENV)
        r = self.run_apply(home, hermes_patches={"0013-turn-left-early-ends.patch": self.FIX, "0015-door.patch": self.ADDS})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("from an earlier series of ours to our patches 0013, 0015", r.stdout)

    def test_a_patch_changed_in_place_is_moved_by_the_recorded_tree(self):
        home = self.home()
        hermes = home / "hermes-agent"
        self.assertEqual(self.run_apply(home, hermes_patches={"0013-turn-left-early-ends.patch": self.FIX}).returncode, 0)
        r = self.run_apply(home, hermes_patches={"0013-turn-left-early-ends.patch": self.FIX_AGAIN})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("from an earlier series of ours to our patches 0013", r.stdout)
        self.assertIn("fire_end_hook(once=True)", (hermes / "agent" / "loop.py").read_text())

    def test_remove_takes_every_patch_off_with_the_files_they_added(self):
        home = self.home()
        hermes = home / "hermes-agent"
        both = {"0013-turn-left-early-ends.patch": self.FIX, "0015-door.patch": self.ADDS}
        self.assertEqual(self.run_apply(home, hermes_patches=both).returncode, 0)
        r = self.hermes_patches("--remove", home=home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("took our patches off Hermes", r.stdout)
        self.assertEqual(self.git_status(home), "")
        self.assertFalse((hermes / "agent" / "door.py").exists())
        self.assertNotIn("fire_end_hook", (hermes / "agent" / "loop.py").read_text())

    def test_a_hand_edit_over_our_patches_still_stops_the_apply(self):
        home = self.home()
        hermes = home / "hermes-agent"
        self.assertEqual(self.run_apply(home, hermes_patches={"0013-turn-left-early-ends.patch": self.FIX}).returncode, 0)
        (hermes / "agent" / "loop.py").write_text("changed by hand\n", encoding="utf-8")
        r = self.run_apply(home, hermes_patches={"0013-turn-left-early-ends.patch": self.FIX, "0015-door.patch": self.ADDS})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("has changes that are neither", r.stdout)
        self.assertEqual((hermes / "agent" / "loop.py").read_text(), "changed by hand\n", "nothing was changed")

    def test_a_hermes_checkout_changed_by_anything_else_stops_the_apply(self):
        home = self.home()
        fake_hermes_checkout(home)
        (home / "hermes-agent" / "agent" / "loop.py").write_text("changed by hand\n", encoding="utf-8")
        r = self.run_apply(home, hermes_patches={"0013-turn-left-early-ends.patch": self.FIX})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("has changes that are neither", r.stdout)
        self.assertFalse((home / "profiles" / "rift" / "plugins" / "thornswood_guard").exists(), "nothing was written")

    def test_a_patch_that_does_not_apply_stops_the_apply(self):
        home = self.home()
        bad = self.FIX.replace("return 'ended'", "return 'other'")
        r = self.run_apply(home, hermes_patches={"0099-stale.patch": bad})
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("0099-stale.patch does not apply on Hermes", r.stdout)

    def test_a_hermes_commit_with_no_series_stops_the_apply(self):
        home = self.home()
        series = fake_hermes_checkout(home)
        series.write_text('{"series": {}}', encoding="utf-8")
        r = subprocess.run([sys.executable, str(self.repo / "scripts" / "hermes_patches.py"), "--check",
                            "--hermes-dir", str(home / "hermes-agent")], capture_output=True, text=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("names no patch series for it", r.stdout)

    def test_the_repos_series_names_only_patches_it_has_for_the_pinned_hermes(self):
        from thornswood_decisions.contracts import CONTRACT_FILE
        pin = json.loads(CONTRACT_FILE.read_text(encoding="utf-8"))["hermes"]["commit"]
        spec = importlib.util.spec_from_file_location("hermes_patches", REPO / "scripts" / "hermes_patches.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        names = [p.name for p in mod.series_for(pin)]
        self.assertEqual(names, ["0011-cron-gated-fire-ends-session.patch", "0013-turn-left-early-ends.patch",
                                 "0014-codex-fallback-early-reopen.patch",
                                 "0015-reset-bot-chat-dm-admitted.patch",
                                 "0016-opus-5-6-keeps-thinking-on.patch",
                                 "0017-aux-budget-always-thinking.patch",
                                 "0018-plugin-passes-over-a-fallback.patch",
                                 "0019-sandbox-cwd-not-a-host-path.patch",
                                 "0020-reset-bot-chat-keeps-message-agent.patch",
                                 "0021-bot-reply-arrives-whole.patch",
                                 "0022-hand-backs-are-separate-exchanges.patch",
                                 "0023-stopping-a-container-command-stops-it.patch"])

    def test_applies_to_the_six_existing_profiles(self):
        home = self.home(env_root="DISCORD_BOT_TOKEN=canary\nDISCORD_ALLOWED_USERS=1\n")
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("self-test passed", r.stdout)
        for bot in policy().bots:
            p = home / "profiles" / bot
            cfg = yaml.safe_load((p / "config.yaml").read_text(encoding="utf-8"))
            self.assertEqual(cfg["model"], {"provider": "openai-codex", "default": "gpt-6.2-sol"})
            self.assertEqual(cfg["_config_version"], 51)
            self.assertEqual(cfg["plugins"]["enabled"], ["thornswood_guard", "thornswood_live"])
            self.assertTrue((p / "plugins" / "thornswood_guard" / "policy.yaml").is_file())
            # The live Board's observer, whole, and no copy of the guard in its folder.
            self.assertTrue((p / "plugins" / "thornswood_live" / "plugin.yaml").is_file())
            self.assertFalse((p / "plugins" / "thornswood_live" / "policy.yaml").exists())
            self.assertEqual((p / "SOUL.md").read_text(encoding="utf-8"), f"# SOUL.md\n\nYou're **{bot}**.\n")
            self.assertEqual((p / "memories" / "MEMORY.md").read_text(encoding="utf-8"), "I am here.\n")
            self.assertTrue((home.parent / "tw-work" / bot).is_dir())
            self.assertIn(self.commit, (p / "local" / "thornswood-hermes" / "applied.json").read_text(encoding="utf-8"))

    def test_bramble_gets_its_duties_skill_from_the_repo_and_no_other_bot_does(self):
        # 2 Nov: Bramble had merge authority, and nothing told it to merge.
        home = self.home()
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        want = (REPO / "hermes" / "skills" / "bramble-duties" / "SKILL.md").read_text(encoding="utf-8")
        got = home / "profiles" / "bramble" / "skills" / "thornswood" / "bramble-duties" / "SKILL.md"
        self.assertEqual(got.read_text(encoding="utf-8"), want)
        for bot in policy().bots:
            if bot != "bramble":
                self.assertFalse((home / "profiles" / bot / "skills" / "thornswood" / "bramble-duties").exists(), bot)
        got.write_text("changed on the VM\n", encoding="utf-8")
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(got.read_text(encoding="utf-8"), want, "the next apply puts the repo's copy back")
        self.assertEqual([p.name for p in got.parent.iterdir()], ["SKILL.md"], "no half-written file is left")

    def test_the_last_line_says_whether_the_running_bots_need_a_reload(self):
        # 9 Nov: every install reloaded every Bot; follow_main reads this line.
        home = self.home()
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        last = r.stdout.strip().splitlines()[-1]
        self.assertTrue(last.startswith("RELOAD: needed;"), last)
        self.assertIn("files a running Bot holds changed: config.yaml, plugins/thornswood_guard/", last)
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.strip().splitlines()[-1],
                         "RELOAD: not needed; nothing a running Bot holds changed (its config and plugins are as they were)")
        self.assertNotIn("tw-reload-bots", r.stdout)
        # A skill is read from disk when it is used, so changing one needs no reload.
        skill = home / "profiles" / "rift" / "skills" / "thornswood" / "thornswood-guide" / "SKILL.md"
        skill.write_text("changed on the VM\n", encoding="utf-8")
        r = self.run_apply(home)
        self.assertTrue(r.stdout.strip().splitlines()[-1].startswith("RELOAD: not needed"), r.stdout)
        # A plugin file is held by every running process.
        (home / "profiles" / "wisp" / "plugins" / "thornswood_guard" / "policy.yaml").write_text("x: 1\n")
        r = self.run_apply(home)
        last = r.stdout.strip().splitlines()[-1]
        self.assertEqual(last, "RELOAD: needed; 1 file a running Bot holds changed: "
                               "profiles/wisp/plugins/thornswood_guard/policy.yaml")
        # 12 Nov 2026: a file of the guard's folder no Bot process imports
        # (tw-git's rules, the wake check's script) reloaded every Bot.
        for name in ("github.py", "owed_wake.py"):
            (home / "profiles" / "wisp" / "plugins" / "thornswood_guard" / name).write_text("# changed\n")
            r = self.run_apply(home)
            self.assertTrue(r.stdout.strip().splitlines()[-1].startswith("RELOAD: not needed"), (name, r.stdout))
        # One it imports still does.
        brokers_file = home / "profiles" / "wisp" / "plugins" / "thornswood_guard" / "brokers.py"
        brokers_file.write_text(brokers_file.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
        r = self.run_apply(home)
        self.assertEqual(r.stdout.strip().splitlines()[-1], "RELOAD: needed; 1 file a running Bot holds changed: "
                                                            "profiles/wisp/plugins/thornswood_guard/brokers.py")

    def test_bramble_gets_its_owed_wake_check_once_and_no_other_bot_does(self):
        # 1 Nov, 10:02 PM on: every wake the fleet queue turned away was
        # dropped. The owed-wake check wakes Bramble once the queue has room.
        from thornswood_guard import owed_wake
        home = self.home()
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        script = home / "profiles" / "bramble" / "scripts" / "tw-owed-wake.py"
        self.assertEqual(script.read_bytes(), (REPO / "deploy" / "hermes-scripts" / "tw-owed-wake.py").read_bytes())
        jobs = self.hermes_state(home)["jobs"]
        self.assertEqual(list(jobs), ["bramble"], "only Bramble's profile gets a job")
        (job,) = [j for j in jobs["bramble"] if j["name"] == "tw-owed-wake"]
        self.assertEqual((job["name"], job["schedule"], job["script"], job["skills"], job["deliver"]),
                         ("tw-owed-wake", "every 2m", "tw-owed-wake.py", ["bramble-duties"], "local"))
        self.assertIn(owed_wake.OWED_WAKE_MARK, job["prompt"])
        # The final cron instruction follows the multi-worker script output.
        # It must not narrow that checked list to one worker (#238).
        self.assertIn("each checked worker", job["prompt"])
        self.assertIn("before unrelated sweep work", job["prompt"])
        self.assertIn("assignment receipt", job["prompt"])
        self.assertIn("Checked alternative", job["prompt"])
        self.assertIn("only after a concrete issue-specific blocker", job["prompt"])
        self.assertIn("stop after a claim or assignment attempt", job["prompt"])
        self.assertNotIn("then a free worker's next issue", job["prompt"])
        installed_skill = (home / "profiles" / "bramble" / "skills" / "thornswood" /
                           "bramble-duties" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("account for each checked worker before unrelated sweep work",
                      " ".join(installed_skill.split()))
        self.assertIn("A completed sweep or your own summary is not delivery proof",
                      " ".join(installed_skill.split()))
        self.assertIn("reporting a blocker does not clear the scheduler's pending observation",
                      " ".join(installed_skill.split()))
        self.assertIn("The later general pass covers remaining workers",
                      " ".join(installed_skill.split()))
        self.assertIn("a worker-level blocker stops that worker's list",
                      " ".join(installed_skill.split()))
        self.assertIn(f"owed-wake job {job['id']} is active", r.stdout)
        for bot in policy().bots:
            if bot != "bramble":
                self.assertFalse((home / "profiles" / bot / "scripts").exists(), bot)
        # A second apply brings the same job up to date; it never makes another.
        # When it runs is Patrick's once the job is there (13 Dec: he edits it
        # in the Hermes app), so a changed schedule stays.
        state = self.hermes_state(home)
        state["jobs"]["bramble"][0].update(schedule="every 1m", prompt="changed on the VM")
        (home.parent / "hermes.json").write_text(json.dumps(state), encoding="utf-8")
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        (again,) = [j for j in self.hermes_state(home)["jobs"]["bramble"] if j["name"] == "tw-owed-wake"]
        self.assertEqual((again["id"], again["schedule"], again["prompt"]), (job["id"], "every 1m", job["prompt"]))

    def test_a_paused_owed_wake_job_stays_paused(self):
        home = self.home()
        self.assertEqual(self.run_apply(home).returncode, 0)
        state = self.hermes_state(home)
        state["jobs"]["bramble"][0]["state"] = "paused"
        (home.parent / "hermes.json").write_text(json.dumps(state), encoding="utf-8")
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Patrick paused it, so it stays paused", r.stdout)
        self.assertEqual(self.hermes_state(home)["jobs"]["bramble"][0]["state"], "paused")

    def test_bramble_gets_its_two_weekly_reviews_at_the_guides_times(self):
        # #51: on 9 Nov the VM's cron list held neither review; nothing made them.
        home = self.home()
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        jobs = {j["name"]: j for j in self.hermes_state(home)["jobs"]["bramble"]}
        self.assertEqual(sorted(jobs), ["tw-owed-wake", "tw-weekly-board-review", "tw-weekly-project-review"])
        board, project = jobs["tw-weekly-board-review"], jobs["tw-weekly-project-review"]
        # Sundays at 8:37 AM and 9:53 AM Mountain (thornswood-guide section 15).
        self.assertEqual((board["schedule"], board["timezone"]), ("37 8 * * 0", "America/Denver"))
        self.assertEqual((project["schedule"], project["timezone"]), ("53 9 * * 0", "America/Denver"))
        guide = (REPO / "hermes" / "skills" / "thornswood" / "thornswood-guide" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("### Weekly board review: Sundays at 8:37 AM Mountain", guide)
        self.assertIn("### Weekly project review: Sundays at 9:53 AM Mountain", guide)
        for job in (board, project):
            self.assertEqual((job["skills"], job["deliver"], job["script"]), (["thornswood-guide"], "local", ""))
            self.assertIn("section 15", job["prompt"])
            self.assertIn("Report only", job["prompt"])
            self.assertNotIn("[Thornswood owed wake]", job["prompt"], "a review is not a sweep")
            self.assertIn(f"{job['name']} job {job['id']} is active", r.stdout)
        # A second apply edits the same two; a paused one stays paused, and the
        # time Patrick gave it in the Hermes app stays (13 Dec).
        state = self.hermes_state(home)
        for j in state["jobs"]["bramble"]:
            if j["name"] == "tw-weekly-board-review":
                j.update(state="paused", schedule="0 0 * * *")
        (home.parent / "hermes.json").write_text(json.dumps(state), encoding="utf-8")
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        again = {j["name"]: j for j in self.hermes_state(home)["jobs"]["bramble"]}
        self.assertEqual(len(self.hermes_state(home)["jobs"]["bramble"]), 3)
        self.assertEqual((again["tw-weekly-board-review"]["id"], again["tw-weekly-board-review"]["schedule"],
                          again["tw-weekly-board-review"]["state"]), (board["id"], "0 0 * * *", "paused"))

    def test_a_job_patrick_removed_in_the_app_is_not_made_again(self):
        # 13 Dec: the app removes a Bot's job and notes its name in the
        # profile's cron/removed-by-patrick.json first (room_send.py).
        home = self.home()
        self.assertEqual(self.run_apply(home).returncode, 0)
        state = self.hermes_state(home)
        state["jobs"]["bramble"] = [j for j in state["jobs"]["bramble"] if j["name"] != "tw-weekly-project-review"]
        (home.parent / "hermes.json").write_text(json.dumps(state), encoding="utf-8")
        cron = home / "profiles" / "bramble" / "cron"
        cron.mkdir(parents=True, exist_ok=True)
        (cron / "removed-by-patrick.json").write_text(json.dumps(["tw-weekly-project-review"]), encoding="utf-8")
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("bramble: tw-weekly-project-review is not made; Patrick removed it in the Hermes app", r.stdout)
        names = sorted(j["name"] for j in self.hermes_state(home)["jobs"]["bramble"])
        self.assertEqual(names, ["tw-owed-wake", "tw-weekly-board-review"])
        # A record that cannot be read leaves the job alone and says so.
        (cron / "removed-by-patrick.json").write_text("{not json", encoding="utf-8")
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("which jobs Patrick removed is not known", r.stdout)
        names = sorted(j["name"] for j in self.hermes_state(home)["jobs"]["bramble"])
        self.assertEqual(names, ["tw-owed-wake", "tw-weekly-board-review"])

    def test_finished_one_time_jobs_go_and_every_other_job_stays(self):
        # 9 Nov: Bramble still listed five 1 Nov dry runs of the board review,
        # four [completed] (one of them failed) and one paused.
        home = self.home()
        jobs = {"bramble": [
            {"id": "1297f8b5947d", "name": "Weekly board review DRY RUN (1 Nov)", "schedule": "x",
             "schedule_display": "once at 2026-11-01 15:30", "state": "completed"},
            {"id": "22cc9a1e7490", "name": "Weekly board review DRY RUN rerun 3 (1 Nov)", "schedule": "x",
             "schedule_display": "once at 2026-11-01 22:40", "state": "paused"},
            {"id": "f0f0f0f0f0f0", "name": "Patrick's hourly check", "schedule": "every 1h"},
            {"id": "e1e1e1e1e1e1", "name": "Patrick's paused nightly", "schedule": "0 2 * * *", "state": "paused"},
            {"id": "d2d2d2d2d2d2", "name": "Next year", "schedule": "x", "schedule_display": "once at 2027-01-01 09:00"}],
            "rift": [{"id": "c3c3c3c3c3c3", "name": "old one", "schedule": "x", "schedule_display": "once in 30m",
                      "state": "completed"},
                     # 13 Dec: a paused "in 30m" job names no time in its schedule; its next run does.
                     {"id": "b4b4b4b4b4b4", "name": "DRY RUN made with in", "schedule": "x",
                      "schedule_display": "once in 30m", "state": "paused",
                      "next_run_at": "2026-11-01T16:15:00-07:00"},
                     {"id": "a5a5a5a5a5a5", "name": "Soon, made with in", "schedule": "x",
                      "schedule_display": "once in 30m", "next_run_at": "2099-01-01T00:00:00+00:00"}]}
        (home.parent / "hermes.json").write_text(json.dumps({"jobs": jobs}), encoding="utf-8")
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        left = {b: sorted(j["name"] for j in js) for b, js in self.hermes_state(home)["jobs"].items()}
        self.assertEqual(left["bramble"], ["Next year", "Patrick's hourly check", "Patrick's paused nightly",
                                           "tw-owed-wake", "tw-weekly-board-review", "tw-weekly-project-review"])
        self.assertEqual(left["rift"], ["Soon, made with in"])
        for gone in ("1297f8b5947d", "22cc9a1e7490", "c3c3c3c3c3c3", "b4b4b4b4b4b4"):
            self.assertIn(f"removed the finished one-time job {gone}", r.stdout)

    def test_the_jobs_remove_jobs_names_go_and_nothing_else(self):
        # 13 Dec: the 1 Nov dry run was made with "15 16 1 11 *", every 1 Nov, so no one-time rule took it.
        home = self.home()
        dry = {"id": "22cc9a1e7490", "name": "Weekly board review DRY RUN rerun 3 (1 Nov, posts nothing)",
               "schedule": "15 16 1 11 *", "state": "paused", "next_run_at": "2026-11-01T16:15:00-07:00"}
        mine = {"id": "f0f0f0f0f0f0", "name": "Patrick's yearly", "schedule": "15 16 1 11 *", "state": "paused"}
        rift = dict(dry, name="the same id in another profile")
        (home.parent / "hermes.json").write_text(json.dumps({"jobs": {"bramble": [dry, mine], "rift": [rift]}}),
                                                 encoding="utf-8")
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("bramble: removed the job 22cc9a1e7490 (Weekly board review DRY RUN rerun 3", r.stdout)
        left = {b: sorted(j["id"] for j in js) for b, js in self.hermes_state(home)["jobs"].items()}
        self.assertIn("f0f0f0f0f0f0", left["bramble"])
        self.assertNotIn("22cc9a1e7490", left["bramble"])
        self.assertEqual(left["rift"], ["22cc9a1e7490"], "only the profile REMOVE_JOBS names")
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("removed the job", r.stdout)

    def test_a_run_patrick_asked_for_is_made_once(self):
        # 13 Dec: "have them run one more time even if they did run this morning".
        home = self.home()
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        jobs = {j["name"]: j for j in self.hermes_state(home)["jobs"]["bramble"]}
        # Made due through the helper (Hermes's trigger_job), never run in the install's own process: 13 Dec,
        # `hermes cron run` ran the project review inside the install until its timeout ended the install.
        for name in ("tw-weekly-board-review", "tw-weekly-project-review"):
            self.assertEqual(jobs[name].get("triggered"), 1, name)
            self.assertIn(f"bramble: {name} job {jobs[name]['id']} is due now, once (patrick-2026-12-13)", r.stdout)
        self.assertNotIn("triggered", jobs["tw-owed-wake"])
        log = [json.loads(x) for x in (home.parent / "hermes.log").read_text(encoding="utf-8").splitlines()]
        self.assertFalse([c for c in log if c[:1] != ["helper"] and c[3:4] == ["run"]], "no `cron run`")
        done = json.loads((home / "profiles" / "bramble" / "cron" / "run-once-done.json").read_text())
        self.assertEqual(sorted(done), ["tw-weekly-board-review@patrick-2026-12-13",
                                        "tw-weekly-project-review@patrick-2026-12-13"])
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        jobs = {j["name"]: j for j in self.hermes_state(home)["jobs"]["bramble"]}
        self.assertEqual([jobs[n].get("triggered") for n in ("tw-weekly-board-review", "tw-weekly-project-review")],
                         [1, 1], "never again at a later install")

    def test_a_run_the_helper_refuses_is_said_and_made_again_at_the_next_install(self):
        home = self.home()
        r = self.run_apply(home, "--job-helper", f"{Path(sys.executable).as_posix()} -c \"print('{{}}')\"")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("bramble: tw-weekly-board-review was not made due", r.stdout)
        self.assertFalse((home / "profiles" / "bramble" / "cron" / "run-once-done.json").exists())

    def test_a_run_record_that_cannot_be_read_makes_no_run(self):
        home = self.home()
        cron = home / "profiles" / "bramble" / "cron"
        cron.mkdir(parents=True, exist_ok=True)
        (cron / "run-once-done.json").write_text("{half", encoding="utf-8")
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("which runs were made is not known and none is made", r.stdout)
        self.assertFalse(any(j.get("triggered") for j in self.hermes_state(home)["jobs"]["bramble"]))

    def test_two_owed_wake_jobs_are_named_not_guessed_between(self):
        home = self.home()
        two = [{"id": i, "name": "tw-owed-wake", "schedule": "every 5m", "script": "tw-owed-wake.py"} for i in ("a1", "b2")]
        (home.parent / "hermes.json").write_text(json.dumps({"jobs": {"bramble": two}}), encoding="utf-8")
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 1)
        self.assertIn("2 cron jobs are named tw-owed-wake (a1, b2)", r.stdout)

    def test_a_hermes_that_does_not_answer_stops_everything(self):
        home = self.home()
        (home.parent / "hermes.json").write_text(json.dumps({"broken": True}), encoding="utf-8")
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 1)
        self.assertIn("bramble: hermes -p bramble cron list exited 1", r.stdout)
        self.assertIn("Nothing was changed", r.stdout)
        self.assertFalse((home / "profiles" / "rift" / "plugins").exists())

    def test_check_reads_the_jobs_and_writes_none(self):
        home = self.home()
        r = self.run_apply(home, "--check")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.hermes_state(home), {})
        log = (home.parent / "hermes.log").read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(line) for line in log], [["-p", "bramble", "cron", "list", "--all"]])

    def test_the_duties_skill_says_what_bramble_does(self):
        text = (REPO / "hermes" / "skills" / "bramble-duties" / "SKILL.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\nname: bramble-duties\n"))
        for must in ("ThornswoodRP/Thornswood-Ops", "ThornswoodRP/skymp", "dequeued", "gh-readonly-queue/main/pr-",
                     "There is no timer and no retry", "deploy/after/", "ops/bramble-list.md", "ops/status.md",
                     "Never merge ThornswoodRP/TWHermesAgents", "tw_decide", "start_run"):
            self.assertIn(must, text)
        self.assertIn("whoever did it", text)
        # 9 Nov: two box-step cards stayed up after Patrick ran both steps by hand.
        for must in ("tw_decide my_cards", "close_card", "`cancelled`", "Box step output:"):
            self.assertIn(must, text)
        self.assertNotIn("\u2014", text)

    def test_the_gateways_own_profile_is_set_and_guarded(self):
        # 31 Oct: the gateway runs as the hermes user's default profile, which
        # had no route and no helpers of its own, so its vision helper walked
        # to the Nous Portal. apply.py now sets it under the same rules.
        home = self.home(env_root="DISCORD_BOT_TOKEN=canary\n")
        (home / "config.yaml").write_text(
            "model:\n  provider: auto\n  default: ''\nterminal:\n  backend: local\n_config_version: 51\n", encoding="utf-8")
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("the gateway's own profile: config keys set:", r.stdout)
        cfg = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(cfg["model"], {"provider": "openai-codex", "default": "gpt-6.2-sol"})
        self.assertEqual(cfg["fallback_providers"], [])
        self.assertEqual(cfg["auxiliary"]["vision"], {"provider": "openai-codex", "model": "gpt-6.2-sol"})
        self.assertEqual(cfg["plugins"]["enabled"], ["thornswood_guard"])
        self.assertEqual(cfg["terminal"], {"backend": "local"})
        self.assertEqual(cfg["_config_version"], 51)
        self.assertTrue((home / "plugins" / "thornswood_guard" / "policy.json").is_file())
        self.assertIn(self.commit, (home / "local" / "thornswood-hermes" / "applied.json").read_text(encoding="utf-8"))
        self.assertEqual((home / ".env").read_text(encoding="utf-8"), "DISCORD_BOT_TOKEN=canary\n")

    def test_the_gateway_takes_bramble_wake_route_with_no_secret_in_config(self):
        home = self.home()
        (home / "config.yaml").write_text(
            "platforms:\n  discord:\n    enabled: true\n_config_version: 51\n", encoding="utf-8")
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        cfg = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(cfg["platforms"]["discord"], {"enabled": True})
        hook = cfg["platforms"]["webhook"]
        self.assertTrue(hook["enabled"])
        self.assertEqual(hook["extra"]["host"], "127.0.0.1")
        self.assertEqual(list(hook["extra"]["routes"]), ["github-checks"])
        self.assertEqual(hook["extra"]["routes"]["github-checks"]["profile"], "bramble")
        self.assertNotRegex((home / "config.yaml").read_text(encoding="utf-8"), r"(?m)^\s*secret\s*:")

    def test_without_the_wake_secret_nothing_is_applied(self):
        home = self.home()
        r = self.run_apply(home, wake_secret=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("github-webhook.env is not there; deploy/install.sh makes it", r.stdout)
        self.assertFalse((home / "plugins").exists())

    def test_a_secret_written_into_the_gateway_config_stops_everything(self):
        home = self.home()
        (home / "config.yaml").write_text(
            "platforms:\n  webhook:\n    extra:\n      secret: hunter2\n", encoding="utf-8")
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 1)
        self.assertIn("a webhook secret is written in the gateway's config.yaml", r.stdout)
        self.assertNotIn("hunter2", r.stdout)

    def test_a_second_webhook_route_stops_everything(self):
        home = self.home()
        (home / "config.yaml").write_text(
            "platforms:\n  webhook:\n    extra:\n      routes:\n        anything:\n          prompt: '{__raw__}'\n",
            encoding="utf-8")
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 1)
        self.assertIn("the gateway's webhook routes are ['anything', 'github-checks'], not only github-checks", r.stdout)

    def test_a_paid_helper_in_the_gateways_own_profile_stops_everything(self):
        home = self.home()
        (home / "config.yaml").write_text("auxiliary:\n  compression:\n    provider: openrouter\n", encoding="utf-8")
        before = (home / "profiles" / "rift" / "config.yaml").read_text(encoding="utf-8")
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 1)
        self.assertIn("the gateway's own profile: auxiliary.compression.provider", r.stdout)
        self.assertEqual(before, (home / "profiles" / "rift" / "config.yaml").read_text(encoding="utf-8"))
        self.assertFalse((home / "plugins").exists())

    def test_applying_twice_changes_nothing_more(self):
        home = self.home()
        self.assertEqual(self.run_apply(home).returncode, 0)
        before = (home / "profiles" / "wisp" / "config.yaml").read_text(encoding="utf-8")
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("already current", r.stdout)
        self.assertEqual(before, (home / "profiles" / "wisp" / "config.yaml").read_text(encoding="utf-8"))

    def test_check_writes_nothing(self):
        home = self.home()
        before = (home / "profiles" / "rift" / "config.yaml").read_text(encoding="utf-8")
        r = self.run_apply(home, "--check")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(before, (home / "profiles" / "rift" / "config.yaml").read_text(encoding="utf-8"))
        self.assertFalse((home / "profiles" / "rift" / "plugins").exists())

    def test_never_creates_a_profile(self):
        home = make_home(Path(tempfile.mkdtemp()), ["bramble", "rift", "sprocket", "echo", "magpie"])
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 1)
        self.assertIn("never creates one", r.stdout)
        self.assertFalse((home / "profiles" / "wisp").exists())
        self.assertFalse((home / "profiles" / "rift" / "plugins").exists())

    def test_the_skills_are_installed_from_the_commit(self):
        # 1 Nov: the two skills lived only in each profile, so their stale
        # lines (the old owner's repo names, "private now, going public")
        # could be fixed by no PR. apply.py now writes the commit's copy.
        home = self.home(skip_skill="thornswood-guide")
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for bot in policy().bots:
            for skill in ("thornswood-ops", "thornswood-guide"):
                got = (home / "profiles" / bot / "skills" / "thornswood" / skill / "SKILL.md").read_bytes()
                self.assertEqual(got, (REPO / "hermes" / "skills" / "thornswood" / skill / "SKILL.md").read_bytes(), (bot, skill))
        again = self.run_apply(home)
        self.assertIn("skills written: none, already current", again.stdout)

    def test_check_writes_no_skill(self):
        home = self.home(skip_skill="thornswood-guide")
        r = self.run_apply(home, "--check")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertFalse((home / "profiles" / "rift" / "skills" / "thornswood" / "thornswood-guide" / "SKILL.md").exists())

    def test_the_skills_name_themselves_and_name_no_old_home(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("apply_mod", REPO / "scripts" / "apply.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod.check_skills(), [])
        for skill in ("thornswood-ops", "thornswood-guide"):
            raw = (REPO / "hermes" / "skills" / "thornswood" / skill / "SKILL.md").read_bytes()
            self.assertNotIn(b"\r", raw, f"{skill}: LF line endings, as .gitattributes keeps them")
            text = raw.decode("utf-8")
            self.assertNotIn("EvilPatrick06/", text, skill)
            self.assertNotIn("going public", text, skill)
            self.assertNotIn("Desk to merge", text, skill)

    def test_a_forbidden_key_stops_everything(self):
        home = self.home(env_root="NEXUS_API_KEY=canary\n")
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 1)
        self.assertIn("NEXUS_API_KEY", r.stdout)
        self.assertNotIn("canary", r.stdout)
        self.assertFalse((home / "profiles" / "bramble" / "plugins").exists())

    def test_the_discord_token_in_a_profile_stops_everything(self):
        r = self.run_apply(self.home(env_bot={"echo": "DISCORD_BOT_TOKEN=canary\n"}))
        self.assertEqual(r.returncode, 1)
        self.assertIn("only in the gateway's own .env", r.stdout)

    def test_signing_material_on_the_box_stops_everything(self):
        home = self.home()
        (home / "profiles" / "magpie" / "workspace").mkdir()
        (home / "profiles" / "magpie" / "workspace" / "signing.json").write_text("{}", encoding="utf-8")
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 1)
        self.assertIn("signing.json", r.stdout)

    def test_a_github_login_in_the_bots_user_stops_everything(self):
        home = self.home()
        (home.parent / ".config" / "gh").mkdir(parents=True)
        (home.parent / ".config" / "gh" / "hosts.yml").write_text("github.com: {}", encoding="utf-8")
        r = self.run_apply(home)
        self.assertEqual(r.returncode, 1)
        self.assertIn("hosts.yml", r.stdout)

    def test_only_the_merged_commit_is_applied(self):
        r = self.run_apply(self.home(), expect="0" * 40)
        self.assertEqual(r.returncode, 1)
        self.assertIn("STOP", r.stdout)

    def test_a_changed_checkout_is_not_applied(self):
        extra = self.repo / "scratch.txt"
        extra.write_text("x", encoding="utf-8")
        try:
            r = self.run_apply(self.home())
            self.assertEqual(r.returncode, 1)
            self.assertIn("changes that are not in the merged commit", r.stdout)
        finally:
            extra.unlink()


class Rendered(unittest.TestCase):
    def test_policy_json_matches_policy_yaml(self):
        on_disk = (REPO / "src" / "thornswood_guard" / "policy.json").read_text(encoding="utf-8")
        self.assertEqual(on_disk, rendered_policy_json(), "policy.json is stale: run python scripts/render_profiles.py")

    def test_profile_files_match_the_policy(self):
        for bot, text in rendered().items():
            on_disk = (REPO / "hermes" / "profiles" / f"{bot}.yaml").read_text(encoding="utf-8")
            self.assertEqual(on_disk, text, f"profiles/{bot}.yaml is stale: run python scripts/render_profiles.py")


class NoTokensInTheRepo(unittest.TestCase):
    PATTERNS = [
        re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"),
        re.compile(r"github_pat_[A-Za-z0-9_]{30,}"),
        re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"),
        re.compile(r"sk-[A-Za-z0-9]{32,}"),
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
        re.compile(r"[MN][A-Za-z\d]{23,25}\.[\w-]{6}\.[\w-]{27,}"),
        re.compile(r"(?m)^\s*[A-Z][A-Z0-9_]*(KEY|TOKEN|SECRET|PASSWORD)\s*=\s*\S{8,}"),
    ]

    def test_no_token_in_any_tracked_file(self):
        for path in REPO.rglob("*"):
            if ".git" in path.parts or "__pycache__" in path.parts or not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            for pattern in self.PATTERNS:
                self.assertIsNone(pattern.search(text), f"{path.relative_to(REPO)} holds something shaped like a token")


@unittest.skipIf(os.name == "nt", "the hermes user's link, made on the VM")
class ClaudeCodeReady(unittest.TestCase):
    """apply.py once the policy says the Claude plan's route is ready (claude_code.ready)."""
    run_apply, home, hermes_state = Apply.run_apply, Apply.home, Apply.hermes_state

    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp())
        cls.repo = cls.root / "repo"
        shutil.copytree(REPO, cls.repo, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"))
        cls.spec = set_claude_ready(cls.repo, True)
        for cmd in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "test"]):
            subprocess.run(["git", "-C", str(cls.repo), *cmd], check=True, env=GIT_ENV)
        cls.commit = subprocess.run(["git", "-C", str(cls.repo), "rev-parse", "HEAD"], check=True,
                                    capture_output=True, text=True).stdout.strip()

    def claude_home(self, home: Path, text="v1") -> Path:
        d = home.parent / "claude"
        (d / "addon-1").mkdir(parents=True, exist_ok=True)
        (d / "program").write_text("#!/bin/sh\n")
        (d / "addon-1" / "plugin.yaml").write_text(f"name: {self.spec['addon']}\n")
        (d / "addon-1" / "directsdk.py").write_text(f"# {text}\n")
        for name, to in (("claude", "program"), ("addon", "addon-1")):
            if not (d / name).is_symlink():
                (d / name).symlink_to(d / to)
        return d

    def test_every_profile_gets_the_add_on_and_its_settings(self):
        home = self.home()
        claude = self.claude_home(home)
        r = self.run_apply(home, "--claude-home", str(claude))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for pdir in [home / "profiles" / b for b in policy().bots] + [home]:
            cfg = yaml.safe_load((pdir / "config.yaml").read_text(encoding="utf-8"))
            self.assertEqual(cfg["model"], {"provider": self.spec["addon"], "default": self.spec["model"]})
            got = cfg["plugins"]["entries"][self.spec["addon"]]["settings"]
            self.assertEqual((got["extra_usage"], got["claude_config_dir"]), ("stop", self.spec["login"]))
            self.assertTrue((pdir / "plugins" / self.spec["addon"] / "directsdk.py").is_file())
        link = home.parent / ".local" / "bin" / "claude"
        self.assertEqual(link.resolve(), (claude / "program").resolve())
        r = self.run_apply(home, "--claude-home", str(claude))
        self.assertTrue(r.stdout.strip().splitlines()[-1].startswith("RELOAD: not needed"), r.stdout)
        # A newer add-on is code a running Bot holds.
        r = self.run_apply(home, "--claude-home", str(self.claude_home(home, "v2")))
        self.assertTrue(r.stdout.strip().splitlines()[-1].startswith("RELOAD: needed; 7 files"), r.stdout)

    def test_without_the_program_nothing_is_changed(self):
        home = self.home()
        r = self.run_apply(home, "--claude-home", str(home.parent / "nowhere"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("run the install for this commit first", r.stdout)
        self.assertFalse((home / "profiles" / "rift" / "plugins").exists())
        self.assertFalse((home.parent / ".local").exists())

    def test_another_claude_there_is_not_replaced(self):
        home = self.home()
        link = home.parent / ".local" / "bin" / "claude"
        link.parent.mkdir(parents=True)
        link.write_text("somebody's own")
        r = self.run_apply(home, "--claude-home", str(self.claude_home(home)))
        self.assertEqual(r.returncode, 1)
        self.assertEqual(link.read_text(), "somebody's own")


if __name__ == "__main__":
    unittest.main()

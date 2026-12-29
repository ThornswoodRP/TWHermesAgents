"""tw-held queues the authorized heads with no turn of Bramble's (TWHermesAgents #296)."""

import sys
import unittest
from pathlib import Path

if not sys.platform.startswith("linux"):
    raise unittest.SkipTest("the brokers run only on the Oracle VM")

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from thornswood_brokers import held_queue, wire
from thornswood_guard.policy import Policy

POLICY = Policy.load()
SOCKS = {v["path"]: k for k, v in POLICY.data["brokers"]["sockets"].items()}
APP, FORK, OPS = (POLICY.data["repos"][r] for r in ("app", "fork", "ops"))


class HeldQueue(unittest.TestCase):
    def run_it(self, off="", answers=None):
        asked, said = [], []

        def call(path, op, args, timeout):
            asked.append((SOCKS[path], op, args.get("repo")))
            if op == "bot_turns":
                if isinstance(off, Exception):
                    raise off
                return {"bots": {"bramble": {"off": off}}}
            self.assertEqual(args["bot"], "bramble")
            got = (answers or {}).get(args["repo"], {"held": []})
            if isinstance(got, Exception):
                raise got
            return got
        return held_queue.held(POLICY, call, said.append), asked, said

    def test_it_asks_tw_git_for_each_repo_and_never_for_a_turn(self):
        queued = {"number": 7, "head": "a" * 40, "queue": {"queued": True, "said": "", "merge": {"queued": True}},
                  "card": {"opened": True}}
        there = {"number": 8, "head": "b" * 40, "queue": {"queued": True, "said": ""}, "card": None}
        status, asked, said = self.run_it(answers={APP: {"held": [queued, there]}})
        self.assertEqual(status, 0)
        self.assertEqual(asked, [("policy", "bot_turns", None), ("git", "held", APP), ("git", "held", FORK),
                                 ("git", "held", OPS)])
        self.assertEqual(said, [f"{APP}#7 is in the merge queue at aaaaaaa", f"{APP}#7 has a new Main card at aaaaaaa"])

    def test_one_repo_that_cannot_be_read_does_not_stop_the_others(self):
        status, asked, said = self.run_it(answers={APP: wire.Refused("GitHub said 502")})
        self.assertEqual((status, len(asked)), (1, 4))
        self.assertIn("GitHub said 502", said[0])

    def test_nothing_is_queued_while_bramble_is_off_or_that_cannot_be_read(self):
        status, asked, said = self.run_it(off="Bramble is off until it is turned on again")
        self.assertEqual((status, len(asked)), (0, 1))
        self.assertIn("Bramble is off", said[0])
        status, asked, said = self.run_it(off=wire.Refused("not answering"))
        self.assertEqual((status, len(asked)), (1, 1))

    def test_the_install_starts_its_timer(self):
        install = (REPO / "deploy" / "install.sh").read_text(encoding="utf-8")
        self.assertRegex(install, r"systemctl enable --quiet --now [^#]*tw-held\.timer")
        self.assertIn("bin/tw-held\n", (REPO / "deploy" / "systemd" / "tw-held.service").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()

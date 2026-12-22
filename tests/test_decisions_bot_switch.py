"""Turning a Bot off and on from the Hermes app (Patrick, 22 Dec 2026).

The core keeps no copy of what is off: it asks tw-policy, over its socket. Here
tw-policy is a stand-in on a socket of its own, or the real service where the
test says so. No test reaches a real Bot.
"""

from __future__ import annotations

import sys as _sys
import unittest as _unittest

if not _sys.platform.startswith("linux"):
    raise _unittest.SkipTest("tw-policy's socket is Linux code; its tests run on the Oracle VM")

import os
import sys
import tempfile
import threading
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from decisions_helpers import World
from helpers import REPO, policy
from test_decisions_api import Served, bearer
from test_policy_service import Clock, service, three_turns

from thornswood_brokers import wire
from thornswood_decisions import bot_switch
from thornswood_decisions.bot_switch import BotSwitches
from thornswood_decisions.store import CoreError

BOTS = ("bramble", "rift", "sprocket", "echo", "magpie", "wisp")
NOON = "2026-12-23T19:00:00+00:00"


class Policy:
    """tw-policy's three switch ops, and what they were asked."""

    def __init__(self, testcase: unittest.TestCase):
        self.path = str(Path(tempfile.mkdtemp()) / "policy.sock")
        self.off: dict[str, dict] = {}
        self.asked: list[tuple[str, dict]] = []
        me = {wire.user_name(os.getuid())}
        self.server = wire.Server(self.path, {"bots_switched": (self.shown, me), "bots_off": (self.turn_off, me),
                                              "bots_on": (self.turn_on, me)})
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        testcase.addCleanup(self.server.server_close)
        testcase.addCleanup(self.server.shutdown)

    def shown(self, _caller, _args):
        return {"bots": {b: {"off": b in self.off, "until": self.off.get(b, {}).get("until"),
                             "running": self.off.get(b, {}).get("running", False)} for b in BOTS}}

    def turn_off(self, _caller, args):
        self.asked.append(("bots_off", args))
        self.off.update({b: {"until": args["until"]} for b in args["bots"]})

    def turn_on(self, _caller, args):
        self.asked.append(("bots_on", args))
        for b in args["bots"]:
            self.off.pop(b, None)


def bound(w: World) -> World:
    for b in BOTS:
        w.core.bind_bot(w.ws, b, b, by="tests")
    return w


class TheSwitch(unittest.TestCase):
    def setUp(self):
        self.w = bound(World())
        self.addCleanup(self.w.close)
        self.policy = Policy(self)
        self.switches = BotSwitches(self.policy.path)

    def refused(self, *args) -> CoreError:
        with self.assertRaises(CoreError) as e:
            self.switches.set(self.w.core, *args)
        return e.exception

    def test_off_and_on_are_tw_policys(self):
        p = self.w.patrick()
        got = self.switches.set(self.w.core, p, "rift", False)
        self.assertEqual(got, {"bot": "rift", "switch": {"on": False, "until": None, "finishing": False}})
        got = self.switches.set(self.w.core, p, "rift", True)
        self.assertEqual(got["switch"], {"on": True, "until": None, "finishing": False})
        self.assertEqual(self.policy.asked, [
            ("bots_off", {"bots": ["rift"], "until": None, "why": bot_switch.WHY}), ("bots_on", {"bots": ["rift"]})])
        events = [r["kind"] for r in self.w.store.db.execute("SELECT kind FROM events WHERE subject = 'rift'")
                  if r["kind"] == "bot.switched"]
        self.assertEqual(len(events), 2)

    def test_only_patrick_turns_a_bot_on_or_off(self):
        # A Bot's own principal must never reach it, for itself or another Bot.
        for who in (self.w.rift, self.w.bramble):
            for bot, on in (("rift", True), ("rift", False), ("wisp", True)):
                self.assertEqual(self.refused(who, bot, on).status, 403)
        self.assertEqual(self.policy.asked, [])

    def test_bramble_has_no_switch(self):
        self.assertEqual(self.refused(self.w.patrick(), "bramble", False).reason, "always_on")
        self.assertEqual(self.policy.asked, [])
        summary = self.switches.on_summary({"bots": [{"bot": b} for b in BOTS]})
        self.assertIsNone(summary["bots"][0]["switch"])

    def test_a_field_that_is_not_true_or_false_and_a_bot_that_is_not_one(self):
        p = self.w.patrick()
        for on in (None, 0, 1, "false", "off"):
            self.assertEqual(self.refused(p, "rift", on).reason, "bad_field")
        self.assertEqual(self.refused(p, "smeagle", False).status, 404)
        self.assertEqual(self.policy.asked, [])

    def test_the_list_says_until_when_and_that_a_turn_is_finishing(self):
        self.policy.off = {"echo": {"until": NOON}, "wisp": {"until": None, "running": True}}
        rows = {b["bot"]: b["switch"] for b in self.switches.on_summary({"bots": [{"bot": b} for b in BOTS]})["bots"]}
        self.assertEqual(rows["echo"], {"on": False, "until": NOON, "finishing": False})
        self.assertEqual(rows["wisp"], {"on": False, "until": None, "finishing": True})
        self.assertEqual(rows["rift"], {"on": True, "until": None, "finishing": False})

    def test_tw_policy_not_answering_is_said_and_never_guessed(self):
        gone = BotSwitches(str(Path(tempfile.mkdtemp()) / "none.sock"))
        got = gone.on_summary({"bots": [{"bot": "rift"}]})
        self.assertNotIn("switch", got["bots"][0])
        self.assertIn("not answering", got["switch_error"])
        self.assertIn("not answering", gone.on_chat({"kind": "bot", "target": "rift"})["switch_error"])
        with self.assertRaises(CoreError) as e:
            gone.set(self.w.core, self.w.patrick(), "rift", False)
        self.assertEqual(e.exception.status, 503)
        self.assertFalse(self.w.store.db.execute("SELECT 1 FROM events WHERE kind = 'bot.switched'").fetchone())

    def test_a_chat_still_opens_where_there_are_no_unix_sockets(self):
        # The core's tests run on Windows too, which has neither these sockets nor the broker code's pwd module:
        # the read of every chat failed there.
        with mock.patch.dict(sys.modules, {"pwd": None, "thornswood_brokers.wire": None}):
            with mock.patch.object(bot_switch, "sys", types.SimpleNamespace(platform="win32")):
                got = self.switches.on_chat({"kind": "bot", "target": "rift", "messages": []})
        self.assertEqual(got["messages"], [])
        self.assertIn("only on the Bots' machine", got["switch_error"])


class OverHttp(unittest.TestCase):
    def setUp(self):
        self.s = Served(self)
        bound(self.s.w)
        self.policy = Policy(self)
        self.s.api.policy_socket = self.policy.path

    def test_his_signed_in_app_turns_one_off_and_reads_it_back(self):
        h = bearer(self.s.desktop(), csrf=True)
        status, _, body = self.s.call("POST", "/bots/sprocket/switch", headers=h, body={"on": False})
        self.assertEqual((status, body["switch"]["on"]), (200, False), body)
        rows = {b["bot"]: b["switch"] for b in self.s.call("GET", "/chat", headers=h)[2]["bots"]}
        self.assertFalse(rows["sprocket"]["on"])
        self.assertTrue(rows["rift"]["on"])
        self.assertFalse(self.s.call("GET", "/chat/sprocket", headers=h)[2]["switch"]["on"])

    def test_nobody_without_his_sign_in_and_no_page_without_its_token(self):
        d = self.s.desktop()
        self.assertEqual(self.s.call("POST", "/bots/rift/switch", body={"on": False})[0], 401)
        self.assertEqual(self.s.call("POST", "/bots/rift/switch", headers=bearer(d), body={"on": False})[0], 403)
        self.assertEqual(self.policy.asked, [])


class WithTheRealTwPolicy(unittest.TestCase):
    """The core's switch against tw-policy's own ops, store and clock."""

    def setUp(self):
        self.w = bound(World())
        self.addCleanup(self.w.close)
        self.clock = Clock()
        self.svc = service(clock=self.clock, data=three_turns())
        path = str(Path(tempfile.mkdtemp()) / "policy.sock")
        # The socket's caller is whoever runs the tests, who stands in for tw-decide alone.
        me = wire.user_name(os.getuid())
        ops = {op: (h, {me}) for op, (h, who) in self.svc.ops().items() if "tw-decide" in who}
        server = wire.Server(path, ops)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.switches = BotSwitches(path)

    def shown(self) -> dict:
        got = self.switches.on_summary({"bots": [{"bot": b} for b in BOTS]})
        self.assertNotIn("switch_error", got)
        return {b["bot"]: b["switch"] for b in got["bots"]}

    def admit(self, bot: str) -> dict:
        return self.svc.admit("hermes", {"bot": bot, "task": bot})

    def test_a_tap_stops_the_next_turn_and_a_tap_lets_it_start(self):
        p = self.w.patrick()
        self.switches.set(self.w.core, p, "rift", False)
        with self.assertRaisesRegex(wire.Refused, "Rift is off until it is turned on again"):
            self.admit("rift")
        self.assertEqual(self.admit("wisp")["state"], "admitted")
        self.switches.set(self.w.core, p, "rift", True)
        self.assertEqual(self.admit("rift")["state"], "admitted")

    def test_a_turn_that_runs_finishes_and_the_app_says_so(self):
        ticket = self.admit("wisp")["ticket"]
        self.switches.set(self.w.core, self.w.patrick(), "wisp", False)
        self.assertEqual(self.shown()["wisp"], {"on": False, "until": None, "finishing": True})
        self.svc.finish("hermes", {"bot": "wisp", "ticket": ticket})
        self.assertEqual(self.shown()["wisp"], {"on": False, "until": None, "finishing": False})

    def test_the_pause_until_noon_shows_off_and_then_on_by_itself(self):
        until = self.clock() + timedelta(hours=23)
        self.svc.bots_off("root", {"bots": list(BOTS[1:]), "until": until.isoformat(), "why": "Patrick paused them"})
        got = self.shown()
        self.assertIsNone(got["bramble"])
        self.assertEqual({b: s["on"] for b, s in got.items() if s}, {b: False for b in BOTS[1:]})
        self.assertEqual(datetime.fromisoformat(got["echo"]["until"]), until)
        self.clock.advance(hours=23)
        self.assertEqual({b: s["on"] for b, s in self.shown().items() if s}, {b: True for b in BOTS[1:]})


class WhoReachesTwPolicy(unittest.TestCase):
    def test_the_core_uses_the_policys_socket_as_its_own_user(self):
        sock = policy().data["brokers"]["sockets"]["policy"]
        self.assertEqual(bot_switch.SOCKET, sock["path"])
        self.assertIn("tw-decide", sock["clients"])
        groups = self.groups("tw-decide.service")
        self.assertIn(sock["group"], groups)

    def test_no_other_service_of_the_cores_user_reaches_it(self):
        # tw-decide-bots answers the Bots as the same user, so it must not be able to pass one through.
        for unit in (REPO / "deploy" / "decisions").glob("*.service"):
            if unit.name != "tw-decide.service":
                self.assertNotIn("tw-policy-clients", self.groups(unit.name), unit.name)

    @staticmethod
    def groups(name: str) -> list[str]:
        lines = (REPO / "deploy" / "decisions" / name).read_text(encoding="utf-8").splitlines()
        return [g for l in lines if l.startswith("SupplementaryGroups=") for g in l.split("=", 1)[1].split()]


if __name__ == "__main__":
    unittest.main()

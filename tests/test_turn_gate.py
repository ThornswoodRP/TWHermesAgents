"""The Bots' side of the brokers: the turn gate and the broker tools, against
a real tw-policy store (attack tests 14 and 19 from the Bot's side).
"""

import sys as _sys
import unittest as _unittest

if not _sys.platform.startswith("linux"):
    # The brokers are Linux code (Unix sockets with SO_PEERCRED, pwd, O_NOFOLLOW
    # walks, systemd): they run only on the Oracle VM, and these tests run in
    # the VM half of scripts/test-at-head.sh.
    raise _unittest.SkipTest("the brokers run only on the Oracle VM; their tests run there")

import copy
import json
import unittest

from helpers import policy

from test_policy_service import pilot_data
from test_policy_service import service as policy_service

from thornswood_guard import brokers
from thornswood_guard.brokers import BrokerRefused, TurnGate
from thornswood_guard.policy import Policy
from thornswood_guard.tool_guard import check_tool


def ready_policy(**flags) -> Policy:
    data = copy.deepcopy(policy().data)
    data["brokers"]["ready"] = True
    data["brokers"].update(flags)
    return Policy(data)


class Ctx:
    def __init__(self, profile_name):
        self.profile_name = profile_name
        self.hooks = {}
        self.tools = {}

    def register_hook(self, name, fn):
        self.hooks.setdefault(name, []).append(fn)

    def register_tool(self, name, toolset, schema, handler, **kw):
        self.tools[name] = (toolset, schema, handler)


class Fleet:
    """tw-policy as the gateway sees it, and brokers that record what reached them."""

    def __init__(self, claude_code=False):
        data = pilot_data()
        data["claude_code"]["ready"] = claude_code
        self.policy = policy_service(data=data)
        self.seen = []

    def ask(self, broker, op, args):
        self.seen.append((broker, op, dict(args)))
        if broker != "policy":
            return {"echo": args}
        handler, callers = self.policy.ops()[op]
        if "hermes" not in callers:
            raise BrokerRefused(f"hermes may not ask for {op}")
        from thornswood_brokers.wire import Refused
        try:
            return handler("hermes", json.loads(json.dumps(args)))
        except Refused as e:
            raise BrokerRefused(str(e)) from None


def gate(fleet, bot):
    return TurnGate(ready_policy(), bot, fleet.ask, wait_seconds=0, sleep=lambda s: None)


class Gate(unittest.TestCase):
    def test_active_worker_keeps_its_tools_and_finishes_after_midnight(self):
        from datetime import datetime, timezone
        from test_policy_service import Clock
        clock = Clock()
        clock.t = datetime(2026, 11, 18, 6, 59, tzinfo=timezone.utc)  # 11:59 PM MST
        f = Fleet()
        self.addCleanup(f.policy.db.close)
        f.policy.clock = clock
        worker = gate(f, "wisp")
        self.assertIsNone(worker.before_llm(session_id="night-1", task_id="active"))
        clock.advance(minutes=2)
        self.assertIsNone(worker.before_tool("read_file", session_id="night-1"))
        worker.after_turn(session_id="night-1")
        self.assertEqual(f.policy.db.execute("SELECT state FROM tickets WHERE bot='wisp'").fetchone()[0], "done")

    def test_one_turn_at_a_time_and_the_rest_wait_with_no_tools(self):
        f = Fleet()
        rift, wisp = gate(f, "rift"), gate(f, "wisp")
        self.assertIsNone(rift.before_llm(session_id="r1", task_id="12"))
        out = wisp.before_llm(session_id="w1", task_id="9")
        self.assertIn("not admitted", out["context"])
        self.assertIsNone(rift.before_tool("read_file", session_id="r1"))
        self.assertIn("Thornswood queue", wisp.before_tool("read_file", session_id="w1"))
        rift.after_turn(session_id="r1")
        # Wisp's next turn keeps its place in line and gets the slot.
        self.assertIsNone(wisp.before_llm(session_id="w1", task_id="9"))
        self.assertIsNone(wisp.before_tool("read_file", session_id="w1"))

    def test_a_turn_turned_away_leaves_a_note_for_its_session_and_an_admitted_one_none(self):
        # 2 Nov: the connector could not tell a Bot Chat turn the queue turned away from one that ran.
        import tempfile
        from pathlib import Path
        f = Fleet()
        notes = Path(tempfile.mkdtemp()) / "turned-away"
        rift = gate(f, "rift")
        wisp = TurnGate(ready_policy(), "wisp", f.ask, wait_seconds=0, sleep=lambda s: None, turned_away_dir=notes)
        self.assertIsNone(rift.before_llm(session_id="r1", task_id="12"))
        self.assertIn("not admitted", wisp.before_llm(session_id="sess-1", task_id="9")["context"])
        note = json.loads((notes / "sess-1.json").read_text(encoding="utf-8"))
        self.assertIn("running", note["reason"])
        self.assertTrue(note["at"].endswith("+00:00"))
        rift.after_turn(session_id="r1")
        (notes / "sess-1.json").unlink()
        self.assertIsNone(wisp.before_llm(session_id="sess-1", task_id="9"))
        self.assertEqual(list(notes.iterdir()), [], "a turn that runs leaves no note")
        # tw-policy down: the same note, with why.
        def down(broker, op, args):
            raise BrokerRefused("the broker at /run/tw/policy.sock is not answering")
        g = TurnGate(ready_policy(), "rift", down, wait_seconds=0, sleep=lambda s: None, turned_away_dir=notes)
        g.before_llm(session_id="sess-2")
        self.assertIn("not answering", json.loads((notes / "sess-2.json").read_text(encoding="utf-8"))["reason"])
        # A session id that is not a plain name leaves nothing, and a sweep is owed rather than noted.
        g.before_llm(session_id="../x")
        b = TurnGate(ready_policy(), "bramble", down, wait_seconds=0, sleep=lambda s: None, turned_away_dir=notes,
                     owed_file=notes.parent / "owed")
        b.before_llm(session_id="sess-3", platform="webhook")
        self.assertEqual(sorted(p.name for p in notes.iterdir()), ["sess-2.json"])

    def test_a_bot_chat_message_the_queue_turned_away_is_kept_in_the_decision_core(self):
        # 9 Nov 2026: a message another Bot sent with message_agent was turned away and gone.
        import tempfile
        from pathlib import Path
        f = Fleet()
        notes = Path(tempfile.mkdtemp()) / "turned-away"
        rift = gate(f, "rift")
        sprocket = TurnGate(ready_policy(), "sprocket", f.ask, wait_seconds=0, sleep=lambda s: None,
                            turned_away_dir=notes)
        self.assertIsNone(rift.before_llm(session_id="r1", task_id="12"))
        out = sprocket.before_llm(session_id="sess-bc", task_id="sess-bc", platform="cli",
                                  user_message="@Sprocket, why does the launcher not start?")
        self.assertIn("The message is kept", out["context"])
        kept = [a for b, op, a in f.seen if (b, op) == ("decide", "keep_turned_away")]
        self.assertEqual(len(kept), 1)
        self.assertEqual((kept[0]["bot"], kept[0]["text"], kept[0]["session"]),
                         ("sprocket", "@Sprocket, why does the launcher not start?", "sess-bc"))
        self.assertIn("running", kept[0]["reason"])
        self.assertTrue(json.loads((notes / "sess-bc.json").read_text(encoding="utf-8"))["kept"],
                        "the connector reads that it was kept and puts nothing back itself")
        # A gateway turn (a room, a webhook) is not a Bot Chat message: nothing is kept.
        f.seen.clear()
        out = sprocket.before_llm(session_id="room-1", platform="raft", user_message="hello room")
        self.assertIn("nothing starts it again", out["context"])
        self.assertEqual([op for b, op, a in f.seen if b == "decide"], [])
        self.assertFalse(json.loads((notes / "room-1.json").read_text(encoding="utf-8"))["kept"])

    def test_a_bots_message_into_a_bot_chat_made_in_desktop_is_kept(self):
        # 11 Nov 2026: Magpie's and Rift's hand-backs reached Bramble's Bot Chat,
        # a desktop session, while the Bots reloaded; neither was kept, and both
        # were told to send it again after their own turns had ended.
        f = Fleet()
        rift = gate(f, "rift")
        self.assertIsNone(rift.before_llm(session_id="r1", task_id="12"))
        bramble = TurnGate(ready_policy(), "bramble", f.ask, wait_seconds=0, sleep=lambda s: None)
        text = "Message from magpie (@magpie): #5765: blocked on the push, and no PR exists."
        out = bramble.before_llm(session_id="20261101_154903_0aec22", platform="desktop", user_message=text)
        self.assertIn("The message is kept", out["context"])
        kept = [a for b, op, a in f.seen if (b, op) == ("decide", "keep_turned_away")]
        self.assertEqual([(k["bot"], k["text"]) for k in kept], [("bramble", text)])
        self.assertFalse(self.owed_any(f), "a message is kept, not owed as a sweep")

    def test_a_kept_turn_gives_its_ticket_back_and_holds_nobody_in_line(self):
        # 12 Nov 2026, 9:15 PM Mountain on: kept turns of Bramble's Bot Chat
        # left their tickets waiting, nothing asked with them again, and the
        # line held every Bot's turn behind them until each went silent for
        # ten minutes, so every Bot sat idle.
        f = Fleet()
        rift = gate(f, "rift")
        self.assertIsNone(rift.before_llm(session_id="r1", task_id="12"))
        bramble = TurnGate(ready_policy(), "bramble", f.ask, wait_seconds=0, sleep=lambda s: None)
        out = bramble.before_llm(session_id="20261101_154903_0aec22", platform="desktop",
                                 user_message="Message from sprocket (@sprocket): #4431 is done.")
        self.assertIn("The message is kept", out["context"])
        self.assertIn("Refused by the Thornswood queue", bramble.before_tool("terminal", session_id="20261101_154903_0aec22"))
        bramble.after_turn(session_id="20261101_154903_0aec22")
        self.assertEqual(f.policy.db.execute("SELECT state FROM tickets WHERE bot='bramble'").fetchall(), [("done",)])
        rift.after_turn(session_id="r1")
        self.assertIsNone(gate(f, "wisp").before_llm(session_id="w1", task_id="9"),
                          "the next Bot is admitted at once, not after ten minutes")

    def test_a_message_to_a_bot_that_is_off_is_kept_and_no_brief_is_given_to_it(self):
        f = Fleet()
        f.policy.bots_off("root", {"bots": ["sprocket"], "why": "Patrick"})
        g = gate(f, "sprocket")
        out = g.before_llm(session_id="sess-bc", platform="cli", user_message="Message from magpie: #5830.")
        self.assertIn("The message is kept", out["context"])
        self.assertIn("Sprocket is off until it is turned on again", out["context"])
        self.assertEqual([a["text"] for b, op, a in f.seen if op == "keep_turned_away"], ["Message from magpie: #5830."])
        g.after_turn(session_id="sess-bc")
        self.assertEqual(f.policy.db.execute("SELECT COUNT(*) FROM tickets WHERE state='waiting'").fetchone()[0], 0)
        handle = brokers.tool_handler("decide", brokers.DECIDE_OPS, "bramble", f.ask)
        f.seen.clear()
        got = json.loads(handle({"op": "assign_task", "assign_to": "sprocket", "task": "t", "brief": "b"}))
        self.assertEqual((got["ok"], "Sprocket is off" in got["reason"]), (False, True))
        self.assertEqual([op for b, op, a in f.seen if b == "decide"], [])
        self.assertTrue(json.loads(handle({"op": "assign_task", "assign_to": "rift", "task": "t", "brief": "b"}))["ok"])

    def test_a_message_waiting_when_turns_are_held_for_a_reload_is_kept_at_once(self):
        # 12 Nov 2026, 10:09 PM Mountain: Magpie's message to Sprocket about
        # #5830 waited in Sprocket's Bot Chat; the 10:11 PM reload ended it
        # unkept, and Magpie had been told not to send it again.
        f = Fleet()
        f.policy.hold_turns("root", {"seconds": 900})
        ticks = iter(range(10000))
        g = TurnGate(ready_policy(), "sprocket", f.ask, wait_seconds=540, sleep=lambda s: None,
                     clock=lambda: next(ticks))
        out = g.before_llm(session_id="20261030_153904_d46b76", platform="desktop",
                           user_message="Message from magpie (@magpie): #5830 is in your code.")
        self.assertIn("The message is kept", out["context"])
        self.assertIn("reloaded", out["context"])
        self.assertNotIn("waited", out["context"], "it did not wait out its 540 seconds")
        asks = [a for b, op, a in f.seen if op == "admit"]
        self.assertEqual(len(asks), 1, "kept at the first answer that says new turns are held")
        g.after_turn(session_id="20261030_153904_d46b76")
        self.assertEqual(f.policy.db.execute("SELECT state FROM tickets WHERE bot='sprocket'").fetchall(), [("done",)])
        # A sweep's wake is owed at once too.
        b = TurnGate(ready_policy(), "bramble", f.ask, wait_seconds=540, sleep=lambda s: None, clock=lambda: next(ticks))
        self.assertIn("is owed", b.before_llm(session_id="w", platform="webhook")["context"])
        # A turn that cannot be kept waits as before.
        f.seen.clear()
        r = TurnGate(ready_policy(), "rift", f.ask, wait_seconds=3, sleep=lambda s: None, clock=lambda: next(ticks))
        r.before_llm(session_id="room-1", platform="raft", user_message="hello room")
        self.assertGreater(len([a for b_, op, a in f.seen if op == "admit"]), 1)

    def test_a_turn_turned_away_and_not_kept_keeps_its_place(self):
        f = Fleet()
        rift = gate(f, "rift")
        self.assertIsNone(rift.before_llm(session_id="r1", task_id="12"))
        wisp = gate(f, "wisp")
        self.assertIn("nothing starts it again", wisp.before_llm(session_id="room-1", platform="raft",
                                                                  user_message="hello room")["context"])
        wisp.after_turn(session_id="room-1")
        self.assertEqual(f.policy.db.execute("SELECT state FROM tickets WHERE bot='wisp'").fetchall(), [("waiting",)])

    def owed_any(self, f):
        return [a for b, op, a in f.seen if op == "owe_wake"]

    def test_a_message_the_core_would_not_keep_says_it_needs_asking_again(self):
        f = Fleet()
        rift = gate(f, "rift")
        self.assertIsNone(rift.before_llm(session_id="r1", task_id="12"))

        def ask(broker, op, args):
            if broker == "decide":
                raise BrokerRefused("the broker at /run/tw/decide.sock is not answering")
            return f.ask(broker, op, args)
        wisp = TurnGate(ready_policy(), "wisp", ask, wait_seconds=0, sleep=lambda s: None)
        out = wisp.before_llm(session_id="w1", platform="cli", user_message="hi")
        self.assertIn("nothing starts it again", out["context"])

    def test_keeping_is_not_one_of_the_models_decide_ops(self):
        self.assertNotIn("keep_turned_away", brokers.DECIDE_OPS)

    def test_registering_puts_the_notes_in_the_profile(self):
        from pathlib import Path
        g = brokers.register(Ctx("rift"), ready_policy(), "rift", Fleet().ask)
        self.assertEqual(g.turned_away_dir.parts[-3:], brokers.TURNED_AWAY_DIR)
        self.assertEqual(g.turned_away_dir.parents[2], Path(brokers.__file__).resolve().parents[2])

    def test_the_connector_asks_whether_a_turn_would_be_admitted_and_spends_nothing(self):
        f = Fleet()
        self.assertEqual(f.ask("policy", "turn_room", {"bot": "wisp"}), {"room": True, "why_not": ""})
        rift = gate(f, "rift")
        self.assertIsNone(rift.before_llm(session_id="r1", task_id="12"))
        tickets = f.policy.db.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
        got = f.ask("policy", "turn_room", {"bot": "wisp"})
        self.assertFalse(got["room"])
        self.assertIn("running", got["why_not"])
        self.assertEqual(f.policy.db.execute("SELECT COUNT(*) FROM tickets").fetchone()[0], tickets)
        self.assertEqual(set(f.policy.ops()["turn_room"][1]), {"hermes"})

    def test_19_a_turn_with_no_ticket_does_nothing(self):
        f = Fleet()
        g = gate(f, "echo")
        self.assertIn("no ticket", g.before_tool("terminal", session_id="never-asked"))

    def test_direct_chat_can_join_a_busy_fifo_only_after_host_recovery(self):
        from dataclasses import replace
        from test_policy_service import roomy
        f = Fleet()
        self.addCleanup(f.policy.db.close)
        state = replace(roomy(), srv_free_gb=24)
        f.policy.host_reader = lambda: state
        direct = {"bot": "wisp", "join_queue": True}

        def ask(bot, task, ticket=None):
            return f.ask("policy", "admit", {"bot": bot, "task": task, "ticket": ticket})

        self.assertFalse(f.ask("policy", "turn_room", direct)["room"])
        first = ask("bramble", "sweep")
        second = ask("echo", "work")
        self.assertEqual([first["state"], second["state"]], ["waiting", "waiting"])
        state = replace(roomy(), load5=5)
        self.assertFalse(f.ask("policy", "turn_room", direct)["room"])
        state = roomy()
        self.assertFalse(f.ask("policy", "turn_room", {"bot": "wisp"})["room"])
        self.assertTrue(f.ask("policy", "turn_room", direct)["room"])
        self.assertEqual(f.policy.db.execute("SELECT COUNT(*) FROM tickets").fetchone()[0], 2)
        human = ask("wisp", "chat")
        later = ask("magpie", "later")
        self.assertEqual([human["state"], later["state"]], ["waiting", "waiting"])
        for bot, earlier in (("bramble", first), ("echo", second)):
            self.assertEqual(ask(bot, "", earlier["ticket"])["state"], "admitted")
            self.assertEqual(ask("wisp", "", human["ticket"])["state"], "waiting")
            f.ask("policy", "finish", {"bot": bot, "ticket": earlier["ticket"]})
        self.assertEqual(ask("magpie", "", later["ticket"])["state"], "waiting")
        self.assertEqual(ask("wisp", "", human["ticket"])["state"], "admitted")
        f.policy.hold_turns("root", {"why": "reload", "seconds": 60})
        self.assertFalse(f.ask("policy", "turn_room", direct)["room"])
        f.policy.end_hold("root", {})
        f.policy.rules["queue_max_waiting"] = 1
        self.assertIn("queue holds", f.ask("policy", "turn_room", direct)["why_not"])
        f.policy.rules["queue_max_waiting"] = 20
        f.policy.rules["queue_turns_per_bot_hour"] = 1
        self.assertIn("an hour", f.ask("policy", "turn_room", direct)["why_not"])

    def test_a_broker_that_is_down_fails_closed(self):
        def down(broker, op, args):
            raise BrokerRefused("the broker at /run/tw/policy.sock is not answering")
        g = TurnGate(ready_policy(), "rift", down, wait_seconds=0, sleep=lambda s: None)
        self.assertIn("not answering", g.before_llm(session_id="s")["context"])
        self.assertIn("not answering", g.before_tool("read_file", session_id="s"))

    def test_a_stopped_turn_gives_its_ticket_back(self):
        f = Fleet()
        rift, wisp = gate(f, "rift"), gate(f, "wisp")
        rift.before_llm(session_id="r1", task_id="12")
        rift.stopped(session_key="r1")
        self.assertIsNone(wisp.before_llm(session_id="w1", task_id="9"))

    def test_a_waiting_turn_tw_policy_then_refuses_gives_its_ticket_back(self):
        # 12 Nov 2026, 9:14 PM Mountain: the install restarted tw-policy while
        # two of Bramble's turns waited out the hold. Each was refused and
        # forgot its ticket, and the two tickets held every Bot's turn in line
        # for ten minutes after the hold ended.
        f = Fleet()
        rift = gate(f, "rift")
        rift.before_llm(session_id="r1", task_id="12")
        bounce = {"on": False}

        def ask(broker, op, args):
            if bounce["on"] and op == "admit":
                raise BrokerRefused("the broker at /run/tw/policy/policy.sock is not answering")
            return f.ask(broker, op, args)
        wisp = TurnGate(ready_policy(), "wisp", ask, wait_seconds=0, sleep=lambda s: None)
        self.assertIn("not admitted", wisp.before_llm(session_id="w1", task_id="9")["context"])
        bounce["on"] = True
        self.assertIn("not answering", wisp.before_llm(session_id="w1", task_id="9")["context"])
        bounce["on"] = False
        wisp.after_turn(session_id="w1")
        self.assertEqual(f.policy.db.execute("SELECT state FROM tickets WHERE bot='wisp'").fetchall(), [("done",)])
        rift.after_turn(session_id="r1")
        self.assertIsNone(gate(f, "echo").before_llm(session_id="e1", task_id="3"),
                          "no ticket of a refused turn holds the line")

    def test_a_turn_whose_answer_was_lost_gives_its_ticket_back(self):
        # 22 Dec 2026, 3:56 to 4:13 AM Mountain: tw-policy made five of
        # Bramble's sweeps a ticket and answered after each had hung up. None
        # knew its ticket's name, so none gave it back.
        f = Fleet()
        lost = {"on": True}

        def ask(broker, op, args):
            got = f.ask(broker, op, args)
            if lost["on"] and op == "admit":
                raise BrokerRefused("the broker at /run/tw-brokers/policy.sock closed without answering (timed out)")
            return got
        for platform in ("webhook", "desktop"):
            with self.subTest(platform=platform):
                bramble = TurnGate(ready_policy(), "bramble", ask, wait_seconds=0, sleep=lambda s: None)
                lost["on"] = True
                self.assertIn("closed without answering",
                              bramble.before_llm(session_id="b1", task_id="s", platform=platform)["context"])
                lost["on"] = False
                bramble.after_turn(session_id="b1")
                self.assertEqual(f.policy.db.execute("SELECT DISTINCT state FROM tickets WHERE bot='bramble'").fetchall(),
                                 [("done",)])
                rift = gate(f, "rift")
                self.assertIsNone(rift.before_llm(session_id="r1", task_id="12"))
                rift.after_turn(session_id="r1")

    def test_a_ticket_asked_for_twice_by_name_is_one_ticket_and_only_its_bots(self):
        f = Fleet()
        gate(f, "rift").before_llm(session_id="r1", task_id="12")
        new = "ab" * 16
        ask = {"bot": "wisp", "task": "9", "new": new}
        self.assertEqual([f.ask("policy", "admit", ask)["ticket"] for _ in range(2)], [new, new])
        self.assertEqual(f.policy.db.execute("SELECT COUNT(*) FROM tickets WHERE bot='wisp'").fetchone()[0], 1)
        with self.assertRaisesRegex(BrokerRefused, "is wisp's, not echo's"):
            f.ask("policy", "admit", {**ask, "bot": "echo"})
        for bad in ("", "x" * 32, "AB" * 16, "ab" * 17, 7):
            with self.subTest(bad=bad), self.assertRaisesRegex(BrokerRefused, "32 hex digits"):
                f.ask("policy", "admit", {**ask, "new": bad})

    def test_an_admitted_turn_whose_touch_is_refused_gives_its_ticket_back(self):
        f = Fleet()
        bounce = {"on": False}

        def ask(broker, op, args):
            if bounce["on"] and op == "touch":
                raise BrokerRefused("the broker at /run/tw/policy/policy.sock is not answering")
            return f.ask(broker, op, args)
        rift = TurnGate(ready_policy(), "rift", ask, wait_seconds=0, sleep=lambda s: None)
        self.assertIsNone(rift.before_llm(session_id="r1", task_id="12"))
        bounce["on"] = True
        self.assertIn("not answering", rift.before_tool("read_file", session_id="r1"))
        bounce["on"] = False
        rift.after_turn(session_id="r1")
        self.assertIsNone(gate(f, "wisp").before_llm(session_id="w1", task_id="9"))

    def test_a_long_command_keeps_the_turns_ticket_while_its_process_lives(self):
        # 29 Dec 2026: one command of Wisp's ran the full ten minutes a foreground command may take, and the
        # turn lost its ticket in the middle of it: its next command was refused, and the build went on alone.
        from test_policy_service import Clock, Holders
        f, clock, who = Fleet(), Clock(), Holders()
        f.policy.clock, f.policy.holder, f.policy.alive = clock, who.holder, who.alive
        who.now = ("7:1", "tw-hermes-gateway.service")
        wisp, rift = gate(f, "wisp"), gate(f, "rift")
        self.assertIsNone(wisp.before_llm(session_id="w1", task_id="9"))
        # Two calls at once: the ticket stands until the last of them has ended.
        for call in ("a", "b"):
            self.assertIsNone(wisp.before_tool("terminal", session_id="w1", tool_call_id=call))
        wisp.after_tool(tool_name="terminal", session_id="w1", tool_call_id="a")
        clock.advance(minutes=45)
        self.assertIn("not admitted", rift.before_llm(session_id="r1", task_id="12")["context"])
        wisp.after_tool(tool_name="terminal", session_id="w1", tool_call_id="b")
        self.assertIsNone(wisp.before_tool("terminal", session_id="w1", tool_call_id="c"))
        wisp.after_tool(tool_name="terminal", session_id="w1", tool_call_id="c")
        # With no call running, ten silent minutes still give it back.
        clock.advance(minutes=11)
        self.assertIsNone(rift.before_llm(session_id="r1", task_id="12"))

    def test_a_turn_that_died_in_a_command_gives_its_ticket_back(self):
        from test_policy_service import Clock
        for dies in (True, False):
            with self.subTest(dies=dies):
                f, clock = Fleet(), Clock()
                f.policy.clock, f.policy.alive = clock, lambda process: not dies
                # A ticket whose process is not known goes by time alone, as before.
                f.policy.holder = lambda pid: ("7:1", "") if dies else ("", "")
                wisp = gate(f, "wisp")
                self.assertIsNone(wisp.before_llm(session_id="w1", task_id="9"))
                self.assertIsNone(wisp.before_tool("terminal", session_id="w1", tool_call_id="a"))
                clock.advance(minutes=11)
                self.assertIsNone(gate(f, "rift").before_llm(session_id="r1", task_id="12"))

    def test_a_call_that_ended_twice_or_was_never_seen_says_nothing(self):
        f = Fleet()
        wisp = gate(f, "wisp")
        wisp.after_tool(tool_name="terminal", session_id="w1", tool_call_id="a")
        self.assertIsNone(wisp.before_llm(session_id="w1", task_id="9"))
        self.assertIsNone(wisp.before_tool("terminal", session_id="w1", tool_call_id="a"))
        for _ in range(2):
            wisp.after_tool(tool_name="terminal", session_id="w1", tool_call_id="a")
        wisp.after_tool(tool_name="terminal", session_id="w1", tool_call_id="zz")
        self.assertEqual([a.get("calling") for _, op, a in f.seen if op == "touch"], [1, 0])

    def test_a_guard_from_before_the_count_still_touches(self):
        f = Fleet()
        wisp = gate(f, "wisp")
        self.assertIsNone(wisp.before_llm(session_id="w1", task_id="9"))
        ticket = f.policy.db.execute("SELECT id FROM tickets").fetchone()[0]
        self.assertEqual(f.ask("policy", "touch", {"bot": "wisp", "ticket": ticket}), {"ok": True})
        for bad in (-1, "2", True):
            with self.assertRaises(BrokerRefused):
                f.ask("policy", "touch", {"bot": "wisp", "ticket": ticket, "calling": bad})

    def test_waiting_asks_again_with_the_same_ticket(self):
        f = Fleet()
        gate(f, "rift").before_llm(session_id="r1")
        ticks = iter(range(100))
        g = TurnGate(ready_policy(), "wisp", f.ask, wait_seconds=3, sleep=lambda s: None, clock=lambda: next(ticks))
        g.before_llm(session_id="w1", task_id="9")
        asks = [a for b, op, a in f.seen if op == "admit" and a["bot"] == "wisp"]
        self.assertGreater(len(asks), 1)
        first = f.policy.db.execute("SELECT id FROM tickets WHERE bot='wisp'").fetchall()
        self.assertEqual(len(first), 1)
        self.assertEqual({a.get("ticket") for a in asks[1:]}, {first[0][0]})


class Waiting(unittest.TestCase):
    """1 Nov, 3:43 PM: the board review rerun, a Hermes cron turn, was refused
    at once and never ran, and each refusal left a waiting ticket behind.
    3:49 PM: Bramble's pick in the Workbench room answered "Queued, not
    started" and ended; nothing ran it when the queue cleared at about 3:59."""

    def clocked(self, f, bot, **kw):
        now = [0.0]
        return TurnGate(ready_policy(), bot, f.ask,
                        sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0], **kw), now

    def test_a_scheduled_turn_waits_for_its_ticket(self):
        f = Fleet()
        rift = gate(f, "rift")
        rift.before_llm(session_id="r1", task_id="12")
        g, now = self.clocked(f, "bramble")
        asks = []
        real = f.ask

        def ask(broker, op, args):
            asks.append(op)
            if op == "admit" and len(asks) == 4:
                rift.after_turn(session_id="r1")  # the slot frees while it waits
            return real(broker, op, args)
        g.ask = ask
        self.assertIsNone(g.before_llm(session_id="cron_x", task_id="board", platform="cron"))
        self.assertIsNone(g.before_tool("read_file", session_id="cron_x"))
        self.assertGreater(now[0], 0, "it waited")
        self.assertEqual(f.policy.db.execute("SELECT COUNT(*) FROM tickets WHERE bot='bramble'").fetchone()[0], 1,
                         "one ticket, asked again while it waited")

    def test_a_room_turn_waits_for_its_slot_too(self):
        f = Fleet()
        rift = gate(f, "rift")
        rift.before_llm(session_id="r1", task_id="12")
        g, now = self.clocked(f, "bramble")
        asks = []
        real = f.ask

        def ask(broker, op, args):
            asks.append(op)
            if op == "admit" and len(asks) == 8:
                rift.after_turn(session_id="r1")
            return real(broker, op, args)
        g.ask = ask
        self.assertIsNone(g.before_llm(session_id="20261031_160420_c3caf4", platform="desktop"))
        self.assertIsNone(g.before_tool("read_file", session_id="20261031_160420_c3caf4"))
        self.assertGreater(now[0], 20, "it waited past the old 20 seconds")

    def test_every_turn_waits_as_long_by_default(self):
        from thornswood_guard.brokers import TURN_WAIT
        self.assertEqual(TurnGate(ready_policy(), "bramble", Fleet().ask).wait_seconds, TURN_WAIT)

    def test_a_scheduled_turn_that_never_gets_one_says_how_long_and_gives_its_place_back(self):
        f = Fleet()
        gate(f, "rift").before_llm(session_id="r1")
        g, now = self.clocked(f, "bramble", wait_seconds=30)
        out = g.before_llm(session_id="cron_y", platform="cron")
        self.assertIn("waited 30 seconds", out["context"])
        self.assertIn("did not start", out["context"])
        g.after_turn(session_id="cron_y")
        left = f.policy.db.execute("SELECT state FROM tickets WHERE bot='bramble'").fetchall()
        self.assertEqual([r[0] for r in left], ["done"], "no waiting ticket left behind")

    def test_the_wait_fits_inside_hermess_hook_bound(self):
        from thornswood_guard.brokers import TURN_WAIT
        from thornswood_guard.profile_config import HOOK_TIMEOUT, build, build_gateway
        self.assertLess(TURN_WAIT + 30, HOOK_TIMEOUT)
        self.assertLessEqual(HOOK_TIMEOUT, 600, "Hermes's maximum")
        p = policy()
        self.assertEqual(build(p, "bramble")["plugins"]["hook_callback_timeout"], HOOK_TIMEOUT)
        self.assertEqual(build_gateway(p)["plugins"]["hook_callback_timeout"], HOOK_TIMEOUT)


class BeforeFallback(unittest.TestCase):
    """20 to 22 Dec 2026, #318: at a Claude limit Hermes switched Bramble's
    turns to the credits route, whose place in the chain is the same for every
    turn, and the proxy refused them 148 times, because they were high risk."""

    def ask(self, g, route="credits"):
        from thornswood_guard.routes import proxy_url
        r = next(r for r in g.policy.data["routes"] if r["id"] == route)
        return g.before_fallback(provider=r["provider"], model=r["model"], base_url=proxy_url(g.policy, r),
                                 session_id="s1", aux_task="")

    def test_a_high_risk_turn_goes_straight_past_the_credits(self):
        f = Fleet(claude_code=True)
        g = gate(f, "bramble")
        self.assertIsNone(g.before_llm(session_id="s1", task_id="t1", platform="webhook"))
        got = self.ask(g)
        self.assertEqual(got["action"], "skip")
        self.assertIn("low-risk work only", got["reason"])

    def test_a_weekly_review_may_still_use_them(self):
        f = Fleet(claude_code=True)
        g = gate(f, "bramble")
        self.assertIsNone(g.before_llm(session_id="s1", task_id="cron:abc:1", platform="cron",
                                       user_message=brokers.REVIEW_MARKS[0] + " run it"))
        self.assertIsNone(self.ask(g))

    def test_a_closed_route_or_no_turn_is_passed_over_too(self):
        f = Fleet(claude_code=True)
        g = gate(f, "bramble")
        self.assertIn("no admitted turn", self.ask(g)["reason"])
        self.assertIsNone(g.before_llm(session_id="s1", task_id="cron:abc:1", platform="cron",
                                       user_message=brokers.REVIEW_MARKS[0] + " run it"))
        f.policy.credit_refused("tw-proxy", {})
        self.assertIn("closed until", self.ask(g)["reason"])

    def test_any_other_route_is_not_asked_about(self):
        f = Fleet(claude_code=True)
        g = gate(f, "bramble")
        for url in ("", "https://chatgpt.com/backend-api/codex"):
            self.assertIsNone(g.before_fallback(provider="openai-codex", model="m", base_url=url))
        self.assertEqual(f.seen, [])

    def test_when_tw_policy_gives_no_answer_the_proxy_decides(self):
        def ask(broker, op, args):
            raise BrokerRefused("the broker is not answering")
        g = TurnGate(ready_policy(), "bramble", ask, wait_seconds=0, sleep=lambda s: None)
        with self.assertLogs("thornswood_guard.brokers", "WARNING"):
            self.assertIsNone(self.ask(g))


class ReviewRisk(unittest.TestCase):
    """15 Nov 2026, #181: Bramble's 8:37 AM weekly board review met a spent
    Claude limit. Its turn was high risk, as every turn was, because nothing
    gave the queue a risk class, so Claude's included credits (route 2, for
    Bramble's low-risk work) could not take it and the review was lost for the
    week. The two weekly reviews report only, so their turns are low risk."""

    def credits(self, f, bot="bramble"):
        handler, callers = f.policy.ops()["route_admit"]
        from thornswood_brokers.wire import Refused
        try:
            return handler(next(iter(callers)), {"bot": bot, "route": "credits"})
        except Refused as e:
            return {"refused": str(e)}

    def review(self, mark=0):
        # Hermes puts its cron hint before the job's prompt.
        return "[cron hint]\n\n" + brokers.REVIEW_MARKS[mark] + " It is Sunday: run the weekly review."

    def test_each_weekly_review_turn_is_low_risk_so_claudes_credits_may_take_it(self):
        for mark in (0, 1):
            with self.subTest(mark=mark):
                f = Fleet()
                g = gate(f, "bramble")
                self.assertIsNone(g.before_llm(session_id="cron_r", task_id="cron:abc:1", platform="cron",
                                               user_message=self.review(mark)))
                got = self.credits(f)
                self.assertTrue(got.get("admitted"), got)
                self.assertEqual(got["risk"], "low")
                self.assertIsNone(g.before_tool("read_file", session_id="cron_r"))

    def test_any_other_turn_stays_high_risk_and_credits_refuse_it(self):
        cases = (("bramble", {"platform": "cron", "user_message": "Board review, weekly"}),
                 ("bramble", {"platform": "desktop", "user_message": brokers.REVIEW_MARKS[0] + " from a chat"}),
                 ("bramble", {"platform": "webhook", "user_message": brokers.REVIEW_MARKS[0]}),
                 ("rift", {"platform": "cron", "user_message": brokers.REVIEW_MARKS[0]}))
        for bot, kw in cases:
            with self.subTest(bot=bot, **kw):
                f = Fleet(claude_code=True)
                self.assertIsNone(gate(f, bot).before_llm(session_id="s1", task_id="t1", **kw))
                self.assertNotIn("set_task_risk", [op for _, op, _ in f.seen])
                self.assertIn("low-risk work only" if bot == "bramble" else "not Rift's",
                              self.credits(f, bot).get("refused", ""))

    def test_a_refused_class_leaves_the_turn_running_as_before(self):
        f = Fleet(claude_code=True)
        real = f.ask

        def ask(broker, op, args):
            if op == "set_task_risk":
                raise BrokerRefused("tw-policy is starting")
            return real(broker, op, args)
        g = TurnGate(ready_policy(), "bramble", ask, wait_seconds=0, sleep=lambda s: None)
        with self.assertLogs("thornswood_guard.brokers", "ERROR") as log:
            self.assertIsNone(g.before_llm(session_id="cron_r", task_id="cron:abc:1", platform="cron",
                                           user_message=self.review()))
        self.assertIn("runs as high risk", log.output[0])
        self.assertIn("low-risk work only", self.credits(f).get("refused", ""))

    def test_a_review_the_queue_turns_away_is_owed_until_one_is_let_through(self):
        # 27 Dec 2026: the disk was under its floor at 8:37 and 9:53 AM. Both reviews were turned away, Hermes
        # counted both runs as good, and nothing ran them again that week.
        import tempfile
        from pathlib import Path
        f = Fleet()
        home = Path(tempfile.mkdtemp())
        rift = gate(f, "rift")
        g = TurnGate(ready_policy(), "bramble", f.ask, wait_seconds=0, sleep=lambda s: None,
                     owed_file=home.joinpath(*brokers.OWED_FILE))
        debt = home.joinpath(*brokers.OWED_REVIEWS_DIR, "tw-weekly-project-review.json")
        self.assertIsNone(rift.before_llm(session_id="r1", task_id="12"))
        turn = dict(session_id="cron_r", task_id="cron:abc:1", platform="cron", user_message=self.review(1))
        said = g.before_llm(**turn)["context"]
        self.assertIn("The review is owed", said)
        self.assertNotIn("nothing starts it again", said)
        g.after_turn(session_id="cron_r")
        first = json.loads(debt.read_text(encoding="utf-8"))
        self.assertIn("running", first["reason"])
        self.assertEqual([p.name for p in debt.parent.iterdir()], [debt.name], "only the job turned away")
        # Turned away again, it is owed since the first time, and may be made due again.
        debt.write_text(json.dumps({**first, "made_due": 1.0}), encoding="utf-8")
        g.before_llm(**{**turn, "session_id": "cron_r2"})
        g.after_turn(session_id="cron_r2")
        again = json.loads(debt.read_text(encoding="utf-8"))
        self.assertEqual(again["since"], first["since"])
        self.assertNotIn("made_due", again)
        # Let through, nothing is owed.
        rift.after_turn(session_id="r1")
        self.assertIsNone(g.before_llm(**{**turn, "session_id": "cron_r3"}))
        self.assertFalse(debt.exists())

    def test_a_review_is_owed_when_tw_policy_is_down_and_no_other_turn_is(self):
        import tempfile
        from pathlib import Path

        def down(broker, op, args):
            raise BrokerRefused("the broker is not answering")
        home = Path(tempfile.mkdtemp())
        g = TurnGate(ready_policy(), "bramble", down, wait_seconds=0, sleep=lambda s: None,
                     owed_file=home.joinpath(*brokers.OWED_FILE))
        debts = home.joinpath(*brokers.OWED_REVIEWS_DIR)
        self.assertIn("nothing starts it again", g.before_llm(session_id="c1", platform="cron", user_message="Else")["context"])
        self.assertFalse(debts.exists())
        self.assertIn("The review is owed", g.before_llm(session_id="c2", platform="cron", user_message=self.review())["context"])
        self.assertEqual([p.name for p in debts.iterdir()], ["tw-weekly-board-review.json"])

    def test_the_review_jobs_carry_the_marks(self):
        import importlib.util
        from pathlib import Path
        path = Path(__file__).resolve().parents[1] / "scripts" / "apply.py"
        spec = importlib.util.spec_from_file_location("apply_for_marks", path)
        apply = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(apply)
        self.assertEqual([j["prompt"].split("]")[0] + "]" for j in apply.REVIEW_JOBS], list(brokers.REVIEW_MARKS))
        self.assertEqual([j["name"] for j in apply.REVIEW_JOBS], list(brokers.REVIEWS))


class Tools(unittest.TestCase):
    def test_14_the_bot_comes_from_the_profile_not_the_model(self):
        f = Fleet()
        ctx = Ctx("rift")
        brokers.register(ctx, ready_policy(), "rift", ask=f.ask)
        _, _, handler = ctx.tools["tw_git"]
        out = json.loads(handler({"op": "merge", "bot": "bramble", "repo": "ThornswoodRP/Thornswood", "number": 42}))
        self.assertTrue(out["ok"])
        self.assertEqual(f.seen[-1], ("git", "merge", {"bot": "rift", "repo": "ThornswoodRP/Thornswood", "number": 42}))

    def test_tw_decide_names_the_bot_from_the_profile(self):
        f = Fleet()
        ctx = Ctx("echo")
        brokers.register(ctx, ready_policy(), "echo", ask=f.ask)
        out = json.loads(ctx.tools["tw_decide"][2]({"op": "my_cards", "bot": "bramble"}))
        self.assertTrue(out["ok"])
        self.assertEqual(f.seen[-1], ("decide", "my_cards", {"bot": "echo"}))
        self.assertFalse(json.loads(ctx.tools["tw_decide"][2]({"op": "answer"}))["ok"], "no Bot answers a card")

    def test_decision_open_only_uses_claim_route_after_definite_unassigned_refusal(self):
        for reason in ("not_your_task: this task is not assigned", "transport outcome unknown"):
            calls = []

            def ask(broker, op, args):
                calls.append((broker, op, args))
                if broker == "decide":
                    raise BrokerRefused(reason)
                return {"from": args["bot"]}

            handle = brokers.tool_handler("decide", brokers.DECIDE_OPS, "wisp", ask)
            result = json.loads(handle({"op": "open_card", "bot": "bramble", "kind": "question"}))
            if reason.startswith("not_your_task:"):
                self.assertEqual(result, {"ok": True, "result": {"from": "wisp"}})
                self.assertEqual([c[:2] for c in calls], [("decide", "open_card"), ("git", "open_claim_question")])
                self.assertEqual(calls[-1][2]["bot"], "wisp")
            else:
                self.assertFalse(result["ok"])
                self.assertEqual(len(calls), 1, "an unclear write result is not retried")

    def test_only_the_named_ops(self):
        f = Fleet()
        ctx = Ctx("rift")
        brokers.register(ctx, ready_policy(), "rift", ask=f.ask)
        out = json.loads(ctx.tools["tw_files"][2]({"op": "shell", "repo": "x", "task": "y"}))
        self.assertFalse(out["ok"])
        self.assertEqual(f.seen, [])

    def test_nothing_is_registered_before_the_brokers_are_ready(self):
        ctx = Ctx("rift")
        self.assertIsNone(brokers.register(ctx, ready_policy(ready=False), "rift", ask=lambda *a: None))
        self.assertEqual(ctx.hooks, {})
        self.assertEqual(ctx.tools, {})

    def test_the_hooks_hermes_calls(self):
        ctx = Ctx("bramble")
        brokers.register(ctx, ready_policy(), "bramble", ask=Fleet().ask)
        self.assertEqual(sorted(ctx.hooks), ["agent_loop_stopped", "on_session_end", "post_tool_call", "pre_llm_call",
                                             "pre_model_fallback"])
        self.assertEqual(sorted(ctx.tools), ["tw_decide", "tw_files", "tw_git"])
        for name, (toolset, schema, _) in ctx.tools.items():
            self.assertEqual(toolset, "thornswood")
            self.assertEqual(schema["name"], name)
            self.assertFalse(schema["parameters"]["additionalProperties"])
            self.assertNotIn("bot", schema["parameters"]["properties"])

    def test_tier_b_takes_the_shell_and_file_writes_away(self):
        p = ready_policy(tier_b=True)
        for tool, args in (("terminal", {"command": "ls"}), ("write_file", {"path": "a"}), ("patch", {"path": "a"}),
                           ("execute_code", {})):
            with self.subTest(tool=tool):
                self.assertFalse(check_tool(p, "rift", tool, args).allowed)
        self.assertTrue(check_tool(p, "rift", "read_file", {"path": "README.md"}).allowed)
        self.assertTrue(check_tool(policy(), "rift", "terminal", {"command": "ls"}).allowed)


if __name__ == "__main__":
    unittest.main()


class OwedSweeps(unittest.TestCase):
    def test_worker_slot_coalesces_later_webhooks_until_the_checked_cron_admits(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from test_owed_wake import NOON
        from thornswood_guard import owed_wake, worker_slot

        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        home = Path(root.name)
        f = Fleet()
        g = TurnGate(ready_policy(), "bramble", f.ask, wait_seconds=0, sleep=lambda s: None,
                     owed_file=home.joinpath(*brokers.OWED_FILE))
        owed_wake._save(home.joinpath(*owed_wake.JOBS_FILE), {"jobs": [
            {"name": owed_wake.OWED_WAKE_JOB, "enabled": True, "state": "scheduled"},
        ]})
        state = home.joinpath(*owed_wake.IDLE_FILE)
        owed_wake._save(state, {"idle_checked": NOON - 600})
        with patch("time.time", return_value=NOON):
            self.assertIsNone(g.before_llm(session_id="first", platform="webhook"))
            worker_slot.reserve(home, NOON)
            self.assertIn("next routing slot", g.before_llm(session_id="later", platform="webhook")["context"])
            self.assertIsNone(g.before_tool("tw_git", session_id="first"))
            self.assertTrue(f.policy.wake_due("hermes", {"bot": "bramble"})["owed"])
            def temporarily_offline(broker, op, args):
                if op == "owe_wake":
                    raise BrokerRefused("wake broker is temporarily unavailable")
                return f.ask(broker, op, args)

            with patch.object(g, "ask", side_effect=temporarily_offline):
                self.assertIn("is owed", g.before_llm(session_id="retry", platform="webhook")["context"])
                self.assertIsNone(g.before_tool("tw_git", session_id="first"))
            self.assertTrue(home.joinpath(*brokers.OWED_FILE).is_file())
            g.after_turn(session_id="first")
            owed_wake._save(state, {"idle_checked": NOON})  # the next board read has started
            self.assertIsNone(g.before_llm(session_id="direct", platform="desktop"))
            g.after_turn(session_id="direct")
            self.assertIsNone(g.before_llm(session_id="weekly", platform="cron", user_message="Board review"))
            g.after_turn(session_id="weekly")
            self.assertTrue(worker_slot.active(home, ready_policy().data, NOON))

            self.assertIsNone(g.before_llm(session_id="worker-cron", platform="cron", user_message=owed_wake.PROMPT))
            self.assertFalse(worker_slot.active(home, ready_policy().data, NOON))
            g.after_turn(session_id="worker-cron")
            self.assertIsNone(g.before_llm(session_id="next", platform="webhook"))

    def test_expired_disabled_and_overnight_worker_slots_do_not_hold_webhooks(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from test_owed_wake import NOON
        from thornswood_guard import owed_wake, worker_slot

        for now, created, enabled in ((NOON, NOON - worker_slot.WORKER_SLOT_SECONDS, True),
                                      (NOON, NOON, False), (NOON + 12 * 3600, NOON + 12 * 3600, True)):
            with self.subTest(now=now, created=created, enabled=enabled), tempfile.TemporaryDirectory() as temp:
                home = Path(temp)
                f = Fleet()
                g = TurnGate(ready_policy(), "bramble", f.ask, wait_seconds=0, sleep=lambda s: None,
                             owed_file=home.joinpath(*brokers.OWED_FILE))
                owed_wake._save(home.joinpath(*owed_wake.JOBS_FILE), {"jobs": [
                    {"name": owed_wake.OWED_WAKE_JOB, "enabled": enabled, "state": "scheduled"},
                ]})
                worker_slot.reserve(home, created)
                with patch("time.time", return_value=now):
                    self.assertIsNone(g.before_llm(session_id="ordinary", platform="webhook"))

    def test_a_worker_slot_write_failure_cannot_interrupt_an_admitted_cron_turn(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from test_owed_wake import NOON
        from thornswood_guard import owed_wake, worker_slot

        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            f = Fleet()
            g = TurnGate(ready_policy(), "bramble", f.ask, wait_seconds=0, sleep=lambda s: None,
                         owed_file=home.joinpath(*brokers.OWED_FILE))
            worker_slot.reserve(home, NOON)
            owed_wake._save(home.joinpath(*owed_wake.IDLE_FILE), {"idle_checked": NOON})
            with patch.object(worker_slot, "save", side_effect=OSError("local marker cannot be written")):
                self.assertIsNone(g.before_llm(session_id="worker-cron", platform="cron", user_message=owed_wake.PROMPT))
            self.assertIsNone(g.before_tool("tw_git", session_id="worker-cron"))
            g.after_turn(session_id="worker-cron")
            self.assertIsNone(g.before_llm(session_id="direct", platform="desktop"))

    """1 Nov, 10:02 PM on: Bramble's wakes were refused with "already took its
    20 tickets this hour" and dropped. A sweep the queue turns away is owed in
    tw-policy; a sweep that runs to its end pays it."""

    def full(self, f, *bots):
        """Spend each Bot's hour of turns (50 per Bot, Patrick, 9 Nov 2026); Bramble's by default."""
        for bot in bots or ("bramble",):
            for i in range(50):
                t = f.policy.admit("hermes", {"bot": bot, "task": f"t{i}"})["ticket"]
                f.policy.finish("hermes", {"bot": bot, "ticket": t})

    def owed(self, f):
        return f.policy.wake_due("hermes", {"bot": "bramble"})

    def test_a_refused_wake_is_owed_not_dropped(self):
        f = Fleet()
        self.full(f)
        g = gate(f, "bramble")
        out = g.before_llm(session_id="w1", task_id="wake", platform="webhook")
        self.assertIn("is owed", out["context"])
        self.assertNotIn("nothing starts it again", out["context"])
        self.assertIn("Refused by the Thornswood queue", g.before_tool("tw_git", session_id="w1"))
        g.after_turn(session_id="w1")
        owed = self.owed(f)
        self.assertTrue(owed["owed"])
        self.assertIn("at most 50 an hour", owed["reason"])

    def test_a_wake_that_waited_out_its_time_is_owed_and_gives_its_ticket_back(self):
        f = Fleet()
        gate(f, "rift").before_llm(session_id="r1")
        g = gate(f, "bramble")
        out = g.before_llm(session_id="w1", platform="webhook")
        self.assertIn("is owed", out["context"])
        g.after_turn(session_id="w1")
        self.assertTrue(self.owed(f)["owed"])
        left = f.policy.db.execute("SELECT state FROM tickets WHERE bot='bramble'").fetchall()
        self.assertEqual([r[0] for r in left], ["done"], "its session has no next turn")

    def test_a_sweep_that_runs_pays_and_a_stopped_one_does_not(self):
        f = Fleet()
        f.policy.owe_wake("hermes", {"bot": "bramble", "reason": "r"})
        g = gate(f, "bramble")
        self.assertIsNone(g.before_llm(session_id="w1", platform="webhook"))
        g.stopped(session_key="w1")
        self.assertTrue(self.owed(f)["owed"], "a stopped sweep did not do the work")
        self.assertIsNone(g.before_llm(session_id="w2", platform="webhook"))
        g.after_turn(session_id="w2")
        self.assertFalse(self.owed(f)["owed"])

    def test_the_owed_wake_check_pays_and_other_cron_jobs_do_not(self):
        from thornswood_guard.owed_wake import PROMPT
        f = Fleet()
        f.policy.owe_wake("hermes", {"bot": "bramble", "reason": "r"})
        g = gate(f, "bramble")
        self.assertIsNone(g.before_llm(session_id="cron_b_1", platform="cron", user_message="Board review, weekly"))
        g.after_turn(session_id="cron_b_1")
        self.assertTrue(self.owed(f)["owed"])
        # Hermes puts its cron hint and the script's output first.
        message = "[cron hint]\n## Script Output\n...\n```\n1 wake(s)\n```\n\n" + PROMPT
        self.assertIsNone(g.before_llm(session_id="cron_o_1", platform="cron", user_message=message))
        g.after_turn(session_id="cron_o_1")
        self.assertFalse(self.owed(f)["owed"])

    def test_a_refused_owed_wake_check_stays_owed(self):
        from thornswood_guard.owed_wake import PROMPT
        f = Fleet()
        f.policy.owe_wake("hermes", {"bot": "bramble", "reason": "r"})
        self.full(f)
        g = gate(f, "bramble")
        self.assertIn("is owed", g.before_llm(session_id="c", platform="cron", user_message=PROMPT)["context"])
        g.after_turn(session_id="c")
        self.assertEqual(self.owed(f)["refused"], 2)

    def test_the_wake_check_finds_no_room_for_a_sweep_while_one_runs(self):
        """TWHermesAgents #47: the morning and free worker wakes ask for a
        whole sweep, which waits for a running one as an owed wake does."""
        f = Fleet()
        g = gate(f, "bramble")
        self.assertIsNone(g.before_llm(session_id="w1", platform="webhook"))
        got = f.ask("policy", "turn_room", {"bot": "bramble", "sweep": True})
        self.assertFalse(got["room"])
        self.assertIn("one sweep runs at a time", got["why_not"])
        g.after_turn(session_id="w1")
        self.assertTrue(f.ask("policy", "turn_room", {"bot": "bramble", "sweep": True})["room"])

    def test_a_wake_during_a_sweep_is_owed_and_runs_after_it(self):
        """2 Nov, 3:57:55 and 3:58:00 PM: two of Bramble's webhook turns ran the
        whole sweep at once, and both revised #5458's card."""
        import copy
        from thornswood_guard.owed_wake import PROMPT
        from test_policy_service import Clock
        f = Fleet()
        data = copy.deepcopy(f.policy.policy.data)
        data["admission"]["stage"] = "after"
        clock = Clock()
        f.policy = policy_service(data=data, clock=clock)
        g = gate(f, "bramble")
        self.assertIsNone(g.before_llm(session_id="w1", platform="webhook"))
        clock.advance(seconds=5)
        out = g.before_llm(session_id="w2", platform="webhook")
        self.assertIn("one sweep runs at a time", out["context"])
        self.assertIn("is owed", out["context"])
        self.assertIn("Refused by the Thornswood queue", g.before_tool("tw_decide", session_id="w2"))
        self.assertIsNone(g.before_tool("tw_decide", session_id="w1"))
        g.after_turn(session_id="w2")
        self.assertFalse(self.owed(f)["due"], "not while the first sweep runs")
        clock.advance(seconds=60)
        g.after_turn(session_id="w1")
        owed = self.owed(f)
        self.assertTrue(owed["due"], "the first sweep may have read the state before the second wake")
        self.assertIsNone(g.before_llm(session_id="cron_o_1", platform="cron", user_message=PROMPT))
        g.after_turn(session_id="cron_o_1")
        self.assertFalse(self.owed(f)["owed"])

    def test_only_brambles_wakes_are_owed(self):
        f = Fleet()
        self.full(f, "bramble", "rift")
        for bot, platform in (("rift", "webhook"), ("bramble", "desktop"), ("bramble", "discord")):
            out = gate(f, bot).before_llm(session_id=f"{bot}-{platform}", platform=platform)
            self.assertIn("nothing starts it again", out["context"], (bot, platform))
        self.assertFalse(self.owed(f)["owed"])

    def test_with_tw_policy_down_the_debt_waits_in_the_profile_and_the_check_hands_it_over(self):
        import tempfile
        from pathlib import Path
        from thornswood_guard import owed_wake

        home = Path(tempfile.mkdtemp())

        def down(broker, op, args):
            raise BrokerRefused("the broker at /run/tw/policy.sock is not answering")
        g = TurnGate(ready_policy(), "bramble", down, wait_seconds=0, sleep=lambda s: None,
                     owed_file=home.joinpath(*brokers.OWED_FILE))
        self.assertIn("is owed", g.before_llm(session_id="w", platform="webhook")["context"])
        self.assertIn("not answering", home.joinpath(*brokers.OWED_FILE).read_text(encoding="utf-8"))
        f = Fleet()
        lines = owed_wake.check(home, "bramble", f.ask)
        self.assertNotEqual(lines[-1], owed_wake.SLEEP, "the debt is due once tw-policy answers")
        self.assertFalse(home.joinpath(*brokers.OWED_FILE).exists())
        self.assertIn("not answering", self.owed(f)["reason"])

    def test_registering_gives_only_bramble_an_outbox_in_its_profile(self):
        from pathlib import Path
        for bot in ("bramble", "rift"):
            ctx = Ctx(bot)
            g = brokers.register(ctx, ready_policy(), bot, Fleet().ask)
            if bot == "bramble":
                self.assertEqual(g.owed_file.parts[-3:], brokers.OWED_FILE)
                self.assertEqual(g.owed_file.parents[2], Path(brokers.__file__).resolve().parents[2])
            else:
                self.assertIsNone(g.owed_file)

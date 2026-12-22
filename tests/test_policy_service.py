"""tw-policy: the queue, receipts, decisions, routes, leases and the ledger.

Attack tests 19 (queue and quota), 20 (a crash between a write and its
receipt, at the store) and 21 (restore kills Main records) from 08 section 8.
"""

import sys as _sys
import unittest as _unittest

if not _sys.platform.startswith("linux"):
    # The brokers are Linux code (Unix sockets with SO_PEERCRED, pwd, O_NOFOLLOW
    # walks, systemd): they run only on the Oracle VM, and these tests run in
    # the VM half of scripts/test-at-head.sh.
    raise _unittest.SkipTest("the brokers run only on the Oracle VM; their tests run there")

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from helpers import HEAD, OTHER, policy

from thornswood_brokers.host import HostState
from thornswood_brokers.policy_service import PolicyService
from thornswood_brokers.wire import Refused
from thornswood_guard.decisions import new_decision

APP = "ThornswoodRP/Thornswood"


def roomy() -> HostState:
    return HostState(mem_available_gb=16, swap_used_mb=0, psi_memory_some_avg60=0, psi_memory_full_avg10=0,
                     load5=0.2, srv_free_gb=80, boot_free_gb=80)


class Clock:
    def __init__(self):
        self.t = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.t

    def advance(self, **kw):
        self.t += timedelta(**kw)


def pilot_data() -> dict:
    """The policy at the pilot stage (one turn, no checks): the queue's own
    mechanics are tested against a limit of one, whatever the stage is."""
    import copy
    data = copy.deepcopy(policy().data)
    data["admission"]["stage"] = "pilot"
    # The route mechanics are tested with both proxy routes ready; Routes
    # tests a route that is not.
    data["admission_proxy"]["ready"] = {"credits": True, "qwen": True}
    return data


def service(host=None, clock=None, db=None, data=None, **kw) -> PolicyService:
    from thornswood_guard.policy import Policy
    p = Policy(data if data else pilot_data())
    db = db or Path(tempfile.mkdtemp()) / "policy.db"
    return PolicyService(db, p, host_reader=host or roomy, clock=clock or Clock(), **kw)


class Holders:
    """Who asks for each ticket, as the socket would say: set `now` before an
    admit; `gone` names the processes that have ended."""

    def __init__(self):
        self.now = ("", "")
        self.gone: set[str] = set()

    def holder(self, pid):
        return self.now

    def alive(self, process):
        return process not in self.gone


def three_turns() -> dict:
    data = pilot_data()
    data["admission"]["model_turns"]["pilot"] = 3
    return data


class Release(unittest.TestCase):
    def test_a_reload_gives_back_every_turn_ticket_and_keeps_sandbox_jobs(self):
        s = service()
        a = s.admit("hermes", {"bot": "rift", "task": "t1"})
        b = s.admit("hermes", {"bot": "wisp", "task": "t2"})
        self.assertEqual((a["state"], b["state"]), ("admitted", "waiting"))
        s.db.execute("INSERT INTO tickets(id, bot, kind, risk, task, source, state, created_at) "
                     "VALUES('sb', 'rift', 'sandbox', 'high', 't3', 'files', 'admitted', '2026-11-01T00:00:00+00:00')")
        handler, callers = s.ops()["release_turns"]
        self.assertEqual(callers, {"root"})
        self.assertEqual(handler("root", {"why": "the Bots were reloaded"}), {"released": 2, "kept": 0})
        states = dict(s.db.execute("SELECT id, state FROM tickets").fetchall())
        self.assertEqual((states[a["ticket"]], states[b["ticket"]], states["sb"]), ("done", "done", "admitted"))
        self.assertEqual(s.admit("hermes", {"bot": "echo", "task": "t4"})["state"], "admitted")


    def test_a_reload_keeps_the_ticket_of_a_turn_whose_process_still_runs(self):
        # 12 Nov 2026: an install leaves the connector running when nothing it
        # loads changed, and its Bot Chat turns go on through the reload.
        who = Holders()
        s = service(data=three_turns(), holder=who.holder, alive=who.alive)
        who.now = ("101:5", "tw-decide-connector.service")
        chat = s.admit("hermes", {"bot": "rift", "task": "t1", "source": "cli"})
        who.now = ("202:7", "tw-hermes-gateway.service")
        hook = s.admit("hermes", {"bot": "bramble", "task": "t2", "source": "webhook"})
        who.now = ("", "")
        old = s.admit("hermes", {"bot": "wisp", "task": "t3"})
        who.gone.add("202:7")
        self.assertEqual(s.release_turns("root", {}), {"released": 2, "kept": 1})
        states = dict(s.db.execute("SELECT id, state FROM tickets").fetchall())
        self.assertEqual([states[t["ticket"]] for t in (chat, hook, old)], ["admitted", "done", "done"])


class Hold(unittest.TestCase):
    """#52: a reload holds new turns until the running ones end, instead of
    stopping the gateway on them."""

    def test_a_hold_keeps_new_turns_waiting_and_counts_the_running_ones(self):
        clock = Clock()
        s = service(clock=clock)
        a = s.admit("hermes", {"bot": "rift", "task": "t1"})
        hold, callers = s.ops()["hold_turns"]
        self.assertEqual(callers, {"root"})
        self.assertEqual(hold("root", {"why": "reload", "seconds": 900})["running"], 1)
        s.finish("hermes", {"bot": "rift", "ticket": a["ticket"]})
        b = s.admit("hermes", {"bot": "wisp", "task": "t2"})
        self.assertEqual(b["state"], "waiting")
        self.assertIn("reload", b["reason"])
        self.assertFalse(s.turn_room("hermes", {"bot": "echo"})["room"])
        self.assertEqual(s.ops()["turns_running"][0]("root", {}), {"running": 0, "held": True})
        self.assertEqual(s.ops()["end_hold"][0]("root", {}), {"ended": True})
        self.assertEqual(s.admit("hermes", {"bot": "wisp", "ticket": b["ticket"]})["state"], "admitted")

    def test_a_hold_says_whether_new_turns_were_held_already(self):
        clock = Clock()
        s = service(clock=clock)
        self.assertFalse(s.hold_turns("root", {"seconds": 900})["held_already"])
        self.assertTrue(s.hold_turns("root", {"seconds": 900})["held_already"])
        s.end_hold("root", {})
        self.assertFalse(s.hold_turns("root", {"seconds": 900})["held_already"])
        clock.advance(minutes=16)
        self.assertFalse(s.hold_turns("root", {"seconds": 900})["held_already"], "a hold that ran out is not on")

    def test_a_hold_a_dead_reload_left_ends_by_itself(self):
        clock = Clock()
        s = service(clock=clock)
        s.hold_turns("root", {"seconds": 10 ** 6})
        clock.advance(minutes=41)
        self.assertEqual(s.admit("hermes", {"bot": "rift", "task": "t1"})["state"], "admitted")

    def test_a_reload_hold_spares_the_connector_and_its_turns(self):
        who = Holders()
        s = service(data=three_turns(), holder=who.holder, alive=who.alive)
        who.now = ("101:5", "tw-decide-connector.service")
        s.admit("hermes", {"bot": "rift", "task": "t1", "source": "cli"})
        who.now = ("202:7", "tw-hermes-gateway.service")
        hook = s.admit("hermes", {"bot": "bramble", "task": "t2", "source": "webhook"})
        self.assertEqual(s.hold_turns("root", {"seconds": 900, "spare_connector": True})["running"], 1,
                         "only the gateway's turn is waited for")
        who.now = ("103:9", "tw-decide-connector.service")
        self.assertEqual(s.admit("hermes", {"bot": "echo", "task": "t3", "source": "cli"})["state"], "admitted")
        who.now = ("204:1", "tw-hermes-gateway.service")
        cron = s.admit("hermes", {"bot": "wisp", "task": "t4", "source": "cron"})
        self.assertEqual((cron["state"], cron["held"]), ("waiting", True))
        s.finish("hermes", {"bot": "bramble", "ticket": hook["ticket"]})
        self.assertEqual(s.turns_running("root", {}), {"running": 0, "held": True})

    def test_a_reload_hold_never_loosens_a_hold_on_every_turn(self):
        who = Holders()
        s = service(data=three_turns(), holder=who.holder, alive=who.alive)
        who.now = ("101:5", "tw-decide-connector.service")
        s.admit("hermes", {"bot": "rift", "task": "t1", "source": "cli"})
        self.assertEqual(s.hold_turns("root", {"seconds": 900})["running"], 1)
        got = s.hold_turns("root", {"seconds": 900, "spare_connector": True})
        self.assertEqual((got["held_already"], got["running"]), (True, 1))
        who.now = ("103:9", "tw-decide-connector.service")
        self.assertEqual(s.admit("hermes", {"bot": "echo", "task": "t2", "source": "cli"})["state"], "waiting")
        s.end_hold("root", {})
        self.assertEqual(s.hold_turns("root", {"seconds": 900, "spare_connector": True})["running"], 0)

    def test_only_root_holds(self):
        s = service()
        for op in ("hold_turns", "turns_running", "end_hold"):
            self.assertEqual(s.ops()[op][1], {"root"})


class Queue(unittest.TestCase):
    def test_one_model_turn_at_a_time_in_the_pilot(self):
        s = service()
        a = s.admit("hermes", {"bot": "rift", "task": "t1"})
        b = s.admit("hermes", {"bot": "wisp", "task": "t2"})
        self.assertEqual(a["state"], "admitted")
        self.assertEqual(b["state"], "waiting")
        self.assertIn("at most 1", b["reason"])
        s.finish("hermes", {"bot": "rift", "ticket": a["ticket"]})
        again = s.admit("hermes", {"bot": "wisp", "ticket": b["ticket"]})
        self.assertEqual(again["state"], "admitted")

    def test_a_waiting_ticket_nobody_asks_about_lets_the_next_one_by(self):
        clock = Clock()
        s = service(clock=clock)
        a = s.admit("hermes", {"bot": "rift", "task": "t1"})
        b = s.admit("hermes", {"bot": "wisp", "task": "t2"})
        c = s.admit("hermes", {"bot": "echo", "task": "t3"})
        self.assertEqual(c["state"], "waiting")
        s.finish("hermes", {"bot": "rift", "ticket": a["ticket"]})
        clock.advance(minutes=6)
        s.admit("hermes", {"bot": "echo", "ticket": c["ticket"]})
        clock.advance(minutes=5)
        # Wisp's turn went away without a word; Echo, still asking, is next.
        self.assertEqual(s.admit("hermes", {"bot": "echo", "ticket": c["ticket"]})["state"], "admitted")
        self.assertEqual(s.admit("hermes", {"bot": "wisp", "ticket": b["ticket"]})["state"], "waiting")
        clock.advance(hours=25)
        with self.assertRaises(Refused):
            s.admit("hermes", {"bot": "wisp", "ticket": b["ticket"]})

    def test_first_come_first_served(self):
        s = service()
        a = s.admit("hermes", {"bot": "rift", "task": "t1"})
        b = s.admit("hermes", {"bot": "wisp", "task": "t2"})
        c = s.admit("hermes", {"bot": "echo", "task": "t3"})
        s.finish("hermes", {"bot": "rift", "ticket": a["ticket"]})
        self.assertEqual(s.admit("hermes", {"bot": "echo", "ticket": c["ticket"]})["state"], "waiting")
        self.assertEqual(s.admit("hermes", {"bot": "wisp", "ticket": b["ticket"]})["state"], "admitted")

    def test_19_the_101st_card_is_refused(self):
        clock = Clock()
        s = service(clock=clock)
        running = s.admit("hermes", {"bot": "rift", "task": "running"})["ticket"]
        for i in range(100):
            if i % 19 == 0:
                clock.advance(hours=1, minutes=1)
                s.touch("hermes", {"bot": "rift", "ticket": running})
            self.assertEqual(s.admit("hermes", {"bot": "rift", "task": f"t{i}"})["state"], "waiting")
        clock.advance(hours=1, minutes=1)
        s.touch("hermes", {"bot": "rift", "ticket": running})
        with self.assertRaises(Refused) as e:
            s.admit("hermes", {"bot": "rift", "task": "one too many"})
        self.assertIn("at most 100", str(e.exception))

    def test_19_a_burst_of_51_turns_from_one_bot_in_an_hour_is_refused(self):
        # Patrick, 9 Nov 2026: 50 turns per Bot per hour, and checks don't count.
        s = service()
        for i in range(50):
            t = s.admit("hermes", {"bot": "rift", "task": f"t{i}"})["ticket"]
            s.finish("hermes", {"bot": "rift", "ticket": t})
        with self.assertRaises(Refused) as e:
            s.admit("hermes", {"bot": "rift", "task": "t51"})
        self.assertIn("rift started 50 turns in the last hour; each Bot starts at most 50 an hour", str(e.exception))
        self.assertEqual(s.admit("hermes", {"bot": "wisp", "task": "w"})["state"], "admitted",
                         "one Bot's busy hour does not stop another")

    def test_19_checks_do_not_count_toward_a_bots_hour(self):
        data = policy().data
        s = service(data={**data, "admission": {**data["admission"], "stage": "after"}})
        s.limits_record("root", {"ok": True})
        for i in range(60):
            t = s.admit("hermes", {"bot": "rift", "kind": "sandbox", "task": f"c{i}"})["ticket"]
            s.finish("hermes", {"bot": "rift", "ticket": t})
        self.assertEqual(s.admit("hermes", {"bot": "rift", "task": "turn"})["state"], "admitted")

    def test_19_memory_below_the_floor_waits(self):
        low = lambda: HostState(1.2, 0, 0, 0, 0.1, 80, 80)
        s = service(host=low)
        r = s.admit("hermes", {"bot": "rift", "task": "t"})
        self.assertEqual(r["state"], "waiting")
        self.assertIn("draining", r["reason"])

    def test_admission_floors(self):
        for state, words in ((HostState(2.5, 0, 0, 0, 0.1, 80, 80), "memory"),
                             (HostState(16, 900, 0, 0, 0.1, 80, 80), "swap"),
                             (HostState(16, 0, 12, 0, 0.1, 80, 80), "pressure"),
                             (HostState(16, 0, 0, 0, 2.5, 80, 80), "load"),
                             (HostState(16, 0, 0, 0, 0.1, 20, 80), "/srv/tw")):
            r = service(host=lambda st=state: st).admit("hermes", {"bot": "rift", "task": "t"})
            self.assertEqual(r["state"], "waiting", words)
            self.assertIn(words, r["reason"])

    def test_no_sandbox_in_the_pilot(self):
        r = service().admit("hermes", {"bot": "rift", "task": "t", "kind": "sandbox"})
        self.assertEqual(r["state"], "waiting")
        self.assertIn("pilot", r["reason"])

    def test_the_fleet_is_past_the_pilot_with_ceilings_from_their_causes(self):
        # 1 Nov: the pilot's 1 turn and 0 checks queued every Bot behind one
        # other. The live admission floors measure the VM; the counts are
        # one turn per Bot, and as many checks as the sandbox slice holds.
        p = policy().data
        a = p["admission"]
        self.assertEqual(a["stage"], "after")
        self.assertEqual(a["model_turns"]["after"], len(policy().bots))

        def gib(v):
            return int(v[:-1]) * (1024 if v.endswith("G") else 1) if v[-1] in "GM" else int(v)
        slice_mem = gib(p["slices"]["tw-sandbox.slice"]["MemoryMax"])
        check_mem = gib(p["brokers"]["files"]["check_limits"]["MemoryMax"])
        self.assertEqual(a["sandbox_jobs"]["after"], slice_mem // check_mem)

    def test_six_turns_run_at_once_and_a_seventh_waits(self):
        s = service(data=policy().data)
        bots = list(policy().bots)
        got = [s.admit("hermes", {"bot": b, "task": f"t{i}"}) for i, b in enumerate(bots)]
        self.assertEqual([g["state"] for g in got], ["admitted"] * len(bots))
        extra = s.admit("hermes", {"bot": bots[0], "task": "t-extra"})
        self.assertEqual(extra["state"], "waiting")

    def test_16_no_sandbox_without_a_passing_limits_check(self):
        data = policy().data
        data = {**data, "admission": {**data["admission"], "stage": "after"}}
        s = service(data=data)
        r = s.admit("hermes", {"bot": "rift", "task": "t", "kind": "sandbox"})
        self.assertIn("limits check", r["reason"])
        s.limits_record("root", {"ok": False, "details": ["tw-sandbox.slice: memory.max is max; MemoryMax=2G is "
                                                          "not applied", "swap is 0.0 GB"]})
        why = s.admit("hermes", {"bot": "rift", "task": "t2", "kind": "sandbox"})["reason"]
        # Ops #292: a failed check names the limits it found off.
        self.assertIn("limits check", why)
        self.assertIn("MemoryMax=2G is not applied; swap is 0.0 GB", why)
        s2 = service(data=data)
        s2.limits_record("root", {"ok": True})
        self.assertEqual(s2.admit("hermes", {"bot": "rift", "task": "t", "kind": "sandbox"})["state"], "admitted")

    def test_a_silent_turn_gives_its_slot_back(self):
        clock = Clock()
        s = service(clock=clock)
        a = s.admit("hermes", {"bot": "rift", "task": "t1"})
        b = s.admit("hermes", {"bot": "wisp", "task": "t2"})
        clock.advance(minutes=5)
        s.touch("hermes", {"bot": "rift", "ticket": a["ticket"]})
        clock.advance(minutes=8)
        self.assertEqual(s.admit("hermes", {"bot": "wisp", "ticket": b["ticket"]})["state"], "waiting")
        clock.advance(minutes=3)
        self.assertEqual(s.admit("hermes", {"bot": "wisp", "ticket": b["ticket"]})["state"], "admitted")

    def test_a_ticket_is_its_bots(self):
        s = service()
        a = s.admit("hermes", {"bot": "rift", "task": "t1"})
        with self.assertRaises(Refused):
            s.admit("hermes", {"bot": "wisp", "ticket": a["ticket"]})
        with self.assertRaises(Refused):
            s.touch("hermes", {"bot": "wisp", "ticket": a["ticket"]})

    def test_only_bramble_sets_risk(self):
        s = service()
        with self.assertRaises(Refused):
            s.set_task_risk("hermes", {"bot": "rift", "task": "t", "risk": "low"})
        s.set_task_risk("hermes", {"bot": "bramble", "task": "t", "risk": "low"})
        a = s.admit("hermes", {"bot": "rift", "task": "t"})
        self.assertEqual(s.active("rift")["risk"], "low")
        s.finish("hermes", {"bot": "rift", "ticket": a["ticket"]})
        s.admit("hermes", {"bot": "rift", "task": "unclassed"})
        self.assertEqual(s.active("rift")["risk"], "high")

    def test_not_a_bot(self):
        with self.assertRaises(Refused):
            service().admit("hermes", {"bot": "ops", "task": "t"})


class OwedWakes(unittest.TestCase):
    """1 Nov, 10:02 PM on: each of Bramble's wakes the queue turned away was
    dropped, so Ops #205 and #206 sat green and unswept. A turned-away wake is
    owed here instead, and the owed-wake check asks when it can run."""

    def burst(self, s, n=50, bot="bramble"):
        for i in range(n):
            t = s.admit("hermes", {"bot": bot, "task": f"t{i}"})["ticket"]
            s.finish("hermes", {"bot": bot, "ticket": t})

    def test_nothing_is_owed_at_first(self):
        self.assertEqual(service().wake_due("hermes", {"bot": "bramble"}), {"owed": False, "due": False})

    def test_an_owed_wake_waits_out_the_hours_cap_and_is_due_after_it(self):
        clock = Clock()
        s = service(clock=clock)
        self.burst(s)
        with self.assertRaises(Refused):
            s.admit("hermes", {"bot": "bramble", "task": "wake", "source": "webhook"})
        s.owe_wake("hermes", {"bot": "bramble", "reason": "bramble started 50 turns in the last hour"})
        s.owe_wake("hermes", {"bot": "bramble", "reason": "again"})
        due = s.wake_due("hermes", {"bot": "bramble"})
        self.assertTrue(due["owed"])
        self.assertFalse(due["due"])
        self.assertIn("at most 50 an hour", due["why_not"])
        self.assertEqual((due["refused"], due["reason"]), (2, "again"))
        clock.advance(hours=1, seconds=1)
        due = s.wake_due("hermes", {"bot": "bramble"})
        self.assertTrue(due["due"], due)
        self.assertEqual(due["why_not"], "")

    def test_asking_spends_no_ticket(self):
        s = service()
        s.owe_wake("hermes", {"bot": "bramble", "reason": "r"})
        for _ in range(30):
            s.wake_due("hermes", {"bot": "bramble"})
        self.assertEqual(s.db.execute("SELECT COUNT(*) FROM tickets").fetchone()[0], 0)

    def test_a_running_turn_or_one_waiting_first_keeps_it_not_due(self):
        s = service()
        s.owe_wake("hermes", {"bot": "bramble", "reason": "r"})
        running = s.admit("hermes", {"bot": "rift", "task": "a"})["ticket"]
        self.assertIn("at most 1 at once", s.wake_due("hermes", {"bot": "bramble"})["why_not"])
        s.admit("hermes", {"bot": "wisp", "task": "b"})
        s.finish("hermes", {"bot": "rift", "ticket": running})
        self.assertIn("waiting first", s.wake_due("hermes", {"bot": "bramble"})["why_not"])

    def test_a_drained_host_keeps_it_not_due(self):
        low = lambda: HostState(1.2, 0, 0, 0, 0.1, 80, 80)
        s = service(host=low)
        s.owe_wake("hermes", {"bot": "bramble", "reason": "r"})
        self.assertFalse(s.wake_due("hermes", {"bot": "bramble"})["due"])

    def test_a_sweep_pays_it_once(self):
        s = service()
        s.owe_wake("hermes", {"bot": "bramble", "reason": "r"})
        paid = s.wake_paid("hermes", {"bot": "bramble"})
        self.assertEqual((paid["paid"], paid["refused"]), (True, 1))
        self.assertEqual(s.wake_paid("hermes", {"bot": "bramble"}), {"paid": False})
        self.assertFalse(s.wake_due("hermes", {"bot": "bramble"})["owed"])

    def test_it_outlives_a_restart_and_a_reload(self):
        db = Path(tempfile.mkdtemp()) / "policy.db"
        s = service(db=db)
        s.owe_wake("hermes", {"bot": "bramble", "reason": "r"})
        s.release_turns("root", {"why": "tw-reload-bots"})
        again = service(db=db)
        self.assertTrue(again.wake_due("hermes", {"bot": "bramble"})["owed"])

    def test_only_the_router_owes_a_wake_and_only_the_gateway_asks(self):
        s = service()
        for op in (s.owe_wake, s.wake_due, s.wake_paid):
            with self.assertRaises(Refused):
                op("hermes", {"bot": "rift"})
        for name in ("owe_wake", "wake_due", "wake_paid"):
            self.assertEqual(s.ops()[name][1], {s.policy.data["brokers"]["users"]["gateway"]}, name)

    def test_a_bot_turned_off_starts_nothing_until_its_time_and_then_works_with_nothing_run(self):
        # Patrick, 22 Dec 2026: "pause their work except for Bramble ... have
        # them start again tomorrow at noon".
        db, clock = Path(tempfile.mkdtemp()) / "policy.db", Clock()
        clock.t = datetime(2026, 12, 22, 20, 0, tzinfo=timezone.utc)
        s = service(db=db, clock=clock)
        running = s.admit("hermes", {"bot": "wisp", "task": "a"})["ticket"]
        waiting = s.admit("hermes", {"bot": "rift", "task": "b"})
        self.assertEqual(waiting["state"], "waiting")
        five = ["rift", "sprocket", "echo", "magpie", "wisp"]
        s.bots_off("root", {"bots": five, "until": "2026-12-23T12:00:00-07:00", "why": "Patrick paused them"})
        says = "Rift is off until 12:00 PM Mountain on Wednesday 23 December"
        got = s.bots_switched("hermes", {})["bots"]
        self.assertEqual({b for b, r in got.items() if r["off"]}, set(five))
        self.assertEqual((got["rift"]["says"], got["rift"]["until"], got["rift"]["why"]),
                         (says, "2026-12-23T19:00:00+00:00", "Patrick paused them"))
        self.assertEqual(got["bramble"], {"off": False})
        # The one in line leaves it, and the running one goes on to its end, its checks too.
        with self.assertRaisesRegex(Refused, says):
            s.admit("hermes", {"bot": "rift", "ticket": waiting["ticket"]})
        s.touch("hermes", {"bot": "wisp", "ticket": running})
        self.assertNotIn("is off", s._queue_full("wisp", "sandbox"))
        s.finish("hermes", {"bot": "wisp", "ticket": running})
        for bot in five:
            with self.assertRaisesRegex(Refused, "is off until"):
                s.admit("hermes", {"bot": bot, "task": "c"})
            for join in (True, False):
                self.assertIn("is off until", s.turn_room("hermes", {"bot": bot, "join_queue": join})["why_not"])
        self.assertEqual(s.bot_turns("hermes", {})["bots"]["rift"]["off"], says)
        self.assertEqual(s.admit("hermes", {"bot": "bramble", "task": "d"})["state"], "admitted", "nothing holds Bramble")
        # An install or a restart changes nothing, a minute before noon.
        clock.t = datetime(2026, 12, 23, 18, 59, tzinfo=timezone.utc)
        again = service(db=db, clock=clock)
        self.assertFalse(again.turn_room("hermes", {"bot": "rift"})["room"])
        clock.t = datetime(2026, 12, 23, 19, 0, tzinfo=timezone.utc)
        self.assertTrue(again.turn_room("hermes", {"bot": "rift"})["room"])
        self.assertEqual(again.bots_switched("hermes", {})["bots"]["rift"], {"off": False})
        self.assertEqual(again.admit("hermes", {"bot": "rift", "task": "e"})["state"], "admitted")

    def test_a_bot_is_turned_on_early_and_only_root_turns_one_off_or_on(self):
        s = service()
        s.bots_off("root", {"bots": ["echo"], "why": "Patrick"})
        self.assertEqual(s.turn_room("hermes", {"bot": "echo"})["why_not"], "Echo is off until it is turned on again")
        s.bots_on("root", {"bots": ["echo"]})
        self.assertTrue(s.turn_room("hermes", {"bot": "echo"})["room"])
        for bad in ({"bots": [], "why": "x"}, {"bots": ["nobody"], "why": "x"}, {"bots": ["echo"]},
                    {"bots": ["echo"], "why": "x", "until": "2026-12-23T12:00:00"},
                    {"bots": ["echo"], "why": "x", "until": "2020-01-01T00:00:00+00:00"}):
            with self.assertRaises(Refused):
                s.bots_off("root", bad)
        # Root, and the decision core for Patrick's own tap. Never the gateway's user, which every Bot runs as.
        self.assertEqual((s.ops()["bots_off"][1], s.ops()["bots_on"][1]), ({"tw-decide", "root"}, {"tw-decide", "root"}))
        # The core asks tw-policy for the switches and nothing else.
        self.assertEqual({op for op, (_, who) in s.ops().items() if "tw-decide" in who}, {"bots_off", "bots_on", "bots_switched"})

    def test_tw_bots_says_noon_mountain_and_shows_every_bot(self):
        from thornswood_brokers.bots_switch import main
        clock = Clock()
        s, said = service(clock=clock), []

        def ask(op, args):
            return s.ops()[op][0]("root", args)
        self.assertEqual(main(["off", "rift", "wisp", "--until", "2026-12-23 12:00", "--why", "Patrick"], ask, said.append), 0)
        self.assertEqual(s.bots_switched("root", {})["bots"]["wisp"]["until"], "2026-12-23T19:00:00+00:00")
        self.assertIn("Rift is off until 12:00 PM Mountain on Wednesday 23 December (Patrick)", said)
        self.assertIn("Bramble is on", said)
        said.clear()
        main(["on", "rift", "wisp"], ask, said.append)
        self.assertEqual([x for x in said if " is off" in x], [])

    def test_bot_turns_says_who_runs_and_when_each_was_last_heard_from(self):
        # 9 Nov 2026: Sprocket stopped mid-issue at 9:23 AM and nothing woke it.
        clock = Clock()
        s = service(clock=clock)
        a = s.admit("hermes", {"bot": "sprocket", "task": "t"})["ticket"]
        self.assertEqual(s.bot_turns("hermes", {})["bots"]["sprocket"]["running"], True)
        clock.advance(minutes=5)
        s.finish("hermes", {"bot": "sprocket", "ticket": a})
        got = s.bot_turns("hermes", {})["bots"]
        self.assertEqual(got["sprocket"]["running"], False)
        self.assertEqual(datetime.fromisoformat(got["sprocket"]["last"]), clock.t)
        self.assertEqual(got["wisp"], {"running": False, "waiting": False, "last": None, "sweep_done": None, "off": ""})
        self.assertEqual(s.ops()["bot_turns"][1], {s.policy.data["brokers"]["users"]["gateway"], "root"})

    def test_bot_turns_says_when_the_newest_scheduled_sweep_that_ran_to_its_end_began(self):
        # 11 Nov 2026: the free worker look's sweep was turned away, and its
        # lines reached no sweep. Only a scheduled sweep carries them.
        import copy
        data = copy.deepcopy(policy().data)
        data["admission"]["stage"] = "after"
        clock = Clock()
        s = service(clock=clock, data=data)
        hook = s.admit("hermes", {"bot": "bramble", "task": "w", "source": "webhook", "sweep": True})["ticket"]
        s.finish("hermes", {"bot": "bramble", "ticket": hook})
        self.assertIsNone(s.bot_turns("hermes", {})["bots"]["bramble"]["sweep_done"], "a GitHub sweep never saw them")
        clock.advance(minutes=1)
        cron = s.admit("hermes", {"bot": "bramble", "task": "c", "source": "cron", "sweep": True})["ticket"]
        began = clock.t
        self.assertIsNone(s.bot_turns("hermes", {})["bots"]["bramble"]["sweep_done"], "still running")
        clock.advance(minutes=2)
        s.finish("hermes", {"bot": "bramble", "ticket": cron})
        self.assertEqual(datetime.fromisoformat(s.bot_turns("hermes", {})["bots"]["bramble"]["sweep_done"]), began)
        clock.advance(minutes=1)
        cut = s.admit("hermes", {"bot": "bramble", "task": "c2", "source": "cron", "sweep": True})["ticket"]
        s.release_turns("root", {"why": "the Bots were reloaded"})
        self.assertEqual(datetime.fromisoformat(s.bot_turns("hermes", {})["bots"]["bramble"]["sweep_done"]), began,
                         "one cut off by a reload is not done")
        self.assertTrue(cut)

    def test_bot_turns_says_a_turn_waiting_in_line(self):
        # 11 Nov 2026: a turn in line is coming, so its Bot is not stopped; one
        # that stopped asking ten minutes ago is gone and says nothing.
        clock = Clock()
        s = service(clock=clock)
        s.db.execute("INSERT INTO tickets(id, bot, kind, risk, task, source, state, created_at, sweep) "
                     "VALUES('w', 'rift', 'turn', 'high', 't', 'cli', 'waiting', ?, 0)", (clock.t.isoformat(),))
        got = s.bot_turns("hermes", {})["bots"]["rift"]
        self.assertEqual((got["running"], got["waiting"]), (False, True))
        clock.advance(minutes=11)
        self.assertFalse(s.bot_turns("hermes", {})["bots"]["rift"]["waiting"])

    def test_the_hours_cap_is_patricks_50_turns_per_bot(self):
        # Patrick, 9 Nov 2026, on q-fleet-hour-cap. It changes only with his word.
        admission = policy().data["admission"]
        self.assertEqual(admission["queue_turns_per_bot_hour"], 50)
        self.assertNotIn("queue_new_per_hour", admission)


class OneSweepAtATime(unittest.TestCase):
    """2 Nov: two webhook turns of Bramble's, at 3:57:55 and 3:58:00 PM, each
    did the whole sweep and both revised #5458's card. One sweep runs at a
    time; a wake that comes while one runs is owed, and runs after it."""

    def sweep(self, s, task="wake"):
        return s.admit("hermes", {"bot": "bramble", "task": task, "source": "webhook", "sweep": True})

    def after(self):
        import copy
        data = copy.deepcopy(policy().data)
        data["admission"]["stage"] = "after"
        return data

    def test_a_second_sweep_is_turned_away_while_one_runs_and_starts_once_it_ends(self):
        s = service(data=self.after())
        first = self.sweep(s)
        self.assertEqual(first["state"], "admitted")
        with self.assertRaises(Refused) as e:
            self.sweep(s, "wake2")
        self.assertIn("one sweep runs at a time", str(e.exception))
        self.assertEqual(s.db.execute("SELECT COUNT(*) FROM tickets").fetchone()[0], 1, "no ticket spent on it")
        s.finish("hermes", {"bot": "bramble", "ticket": first["ticket"]})
        self.assertEqual(self.sweep(s, "wake3")["state"], "admitted")

    def test_bramble_s_other_turns_and_other_bots_run_beside_a_sweep(self):
        s = service(data=self.after())
        self.sweep(s)
        self.assertEqual(s.admit("hermes", {"bot": "bramble", "task": "room", "source": "discord"})["state"], "admitted")
        self.assertEqual(s.admit("hermes", {"bot": "rift", "task": "t"})["state"], "admitted")

    def test_a_waiting_sweep_is_turned_away_once_another_sweep_got_in(self):
        s = service()
        rift = s.admit("hermes", {"bot": "rift", "task": "t"})["ticket"]
        waiting = self.sweep(s)
        self.assertEqual(waiting["state"], "waiting")
        s.finish("hermes", {"bot": "rift", "ticket": rift})
        s.db.execute("UPDATE tickets SET state='admitted', admitted_at=?, seen_at=? WHERE id=?",
                     ("2026-11-02T12:00:00+00:00", "2026-11-02T12:00:00+00:00", waiting["ticket"]))
        s.db.execute("INSERT INTO tickets(id, bot, kind, risk, task, source, state, created_at, sweep) "
                     "VALUES('w2','bramble','turn','high','wake2','webhook','waiting','2026-11-02T12:00:00+00:00',1)")
        with self.assertRaises(Refused):
            s.admit("hermes", {"bot": "bramble", "ticket": "w2"})
        self.assertEqual(s.db.execute("SELECT state FROM tickets WHERE id='w2'").fetchone()[0], "done",
                         "it holds no place in the line")

    def test_only_the_router_sweeps(self):
        with self.assertRaises(Refused):
            service().admit("hermes", {"bot": "rift", "task": "t", "sweep": True})

    def test_an_owed_wake_is_not_due_while_a_sweep_runs(self):
        s = service(data=self.after())
        first = self.sweep(s)
        s.owe_wake("hermes", {"bot": "bramble", "reason": "r"})
        due = s.wake_due("hermes", {"bot": "bramble"})
        self.assertFalse(due["due"])
        self.assertIn("one sweep runs at a time", due["why_not"])
        s.finish("hermes", {"bot": "bramble", "ticket": first["ticket"]})
        self.assertTrue(s.wake_due("hermes", {"bot": "bramble"})["due"])

    def test_a_sweep_pays_what_was_owed_when_it_started_and_not_what_came_during_it(self):
        clock = Clock()
        s = service(clock=clock, data=self.after())
        s.owe_wake("hermes", {"bot": "bramble", "reason": "before"})
        clock.advance(seconds=1)
        first = self.sweep(s)
        clock.advance(seconds=5)
        s.owe_wake("hermes", {"bot": "bramble", "reason": "during"})
        s.finish("hermes", {"bot": "bramble", "ticket": first["ticket"]})
        out = s.wake_paid("hermes", {"bot": "bramble", "ticket": first["ticket"]})
        self.assertFalse(out["paid"])
        self.assertTrue(s.wake_due("hermes", {"bot": "bramble"})["due"])
        clock.advance(seconds=5)
        second = self.sweep(s, "owed")
        s.finish("hermes", {"bot": "bramble", "ticket": second["ticket"]})
        self.assertTrue(s.wake_paid("hermes", {"bot": "bramble", "ticket": second["ticket"]})["paid"])
        self.assertFalse(s.wake_due("hermes", {"bot": "bramble"})["owed"])

    def test_a_store_made_before_the_sweep_column_takes_it(self):
        import sqlite3
        db = Path(tempfile.mkdtemp()) / "policy.db"
        old = sqlite3.connect(str(db))
        old.execute("CREATE TABLE tickets (id TEXT PRIMARY KEY, bot TEXT NOT NULL, kind TEXT NOT NULL, "
                    "risk TEXT NOT NULL, task TEXT NOT NULL, source TEXT NOT NULL, state TEXT NOT NULL, "
                    "created_at TEXT NOT NULL, admitted_at TEXT, seen_at TEXT, finished_at TEXT, reason TEXT)")
        old.execute("INSERT INTO tickets VALUES('t0','rift','turn','high','t','chat','done','2026-11-01T00:00:00+00:00',"
                    "NULL,NULL,NULL,NULL)")
        old.commit()
        old.close()
        s = service(db=db, data=self.after())
        self.assertEqual(self.sweep(s)["state"], "admitted")
        self.assertEqual(s.db.execute("SELECT sweep FROM tickets WHERE id='t0'").fetchone()[0], 0)



class Operations(unittest.TestCase):
    def begin(self, s, **kw):
        args = dict(bot="bramble", task="t1", action="merge", repo=APP, target="pr/42", commit=HEAD)
        args.update(kw)
        return s.op_begin("tw-git", args)

    def test_a_confirmed_write_is_never_done_again(self):
        s = service()
        op = self.begin(s)
        s.op_finish("tw-git", {"key": op["key"], "outcome": "confirmed", "receipt": {"sha": "m"}})
        with self.assertRaises(Refused) as e:
            self.begin(s)
        self.assertIn("already done", str(e.exception))

    def test_a_confirmed_write_whose_effect_is_gone_is_a_new_one(self):
        # Thornswood-Ops #280: a claim taken off could never go on again.
        s = service()
        op = self.begin(s, action="label-add", target="issue/4482/claimed: Wisp", commit="")
        s.op_finish("tw-git", {"key": op["key"], "outcome": "confirmed", "receipt": {"on": True}})
        again = self.begin(s, action="label-add", target="issue/4482/claimed: Wisp", commit="", undone=True)
        self.assertEqual((again["state"], again["attempt"]), ("go", 2))
        self.assertIn("op_reopen", [r[0] for r in s.db.execute("SELECT op FROM audit")])

    def test_a_write_whose_effect_stands_is_answered_so_and_begins_nothing(self):
        # #319: "already done" for a head in the merge queue read as not queued.
        s = service()
        op = self.begin(s)
        self.assertEqual(self.begin(s, target="pr/7", stands=True)["state"], "stands", "one in flight refuses nothing")
        self.assertIsNone(s.op_get(s.op_key("t1", "merge", APP, "pr/7", HEAD)))
        self.assertEqual(self.begin(s, stands=True)["state"], "reconcile", "an unknown outcome is read back first")
        s.op_finish("tw-git", {"key": op["key"], "outcome": "confirmed", "receipt": {"queued": True}})
        self.assertEqual(self.begin(s, stands=True)["state"], "stands")
        self.assertEqual(s.op_get(op["key"])["state"], "confirmed")

    def test_20_a_crash_before_the_receipt_means_reconcile(self):
        db = Path(tempfile.mkdtemp()) / "policy.db"
        s = service(db=db)
        op = self.begin(s)
        # tw-git (or tw-policy) stops here: the write may have happened.
        s.db.close()
        s2 = service(db=db)
        self.assertEqual(s2.op_get(op["key"])["state"], "unknown")
        again = self.begin(s2)
        self.assertEqual(again["state"], "reconcile")
        s2.op_reconcile("tw-git", {"key": op["key"], "found": True, "receipt": {"read_back": "merged"}})
        with self.assertRaises(Refused):
            self.begin(s2)

    def test_reconciled_not_found_may_try_again(self):
        s = service()
        op = self.begin(s)
        s.op_finish("tw-git", {"key": op["key"], "outcome": "unknown"})
        self.assertEqual(self.begin(s)["state"], "reconcile")
        s.op_reconcile("tw-git", {"key": op["key"], "found": False})
        again = self.begin(s)
        self.assertEqual(again["state"], "go")
        self.assertEqual(again["attempt"], 2)

    def test_one_write_at_a_time(self):
        s = service()
        self.begin(s)
        with self.assertRaises(Refused) as e:
            self.begin(s, target="pr/43")
        self.assertIn("in flight", str(e.exception))

    def test_a_restarted_tw_git_holds_no_write_its_earlier_process_began(self):
        # tw-git begins every write, so one still "started" when tw-git starts
        # again belongs to a process that is gone (29 Nov 2026: one such merge
        # held the fleet's one write for two days).
        s = service()
        done = self.begin(s, target="pr/41")
        s.op_finish("tw-git", {"key": done["key"], "outcome": "confirmed"})
        op = self.begin(s)
        with self.assertRaises(Refused):
            self.begin(s, target="pr/43")
        self.assertEqual(s.ops_restarted("tw-git", {}), {"left_unknown": 1})
        self.assertEqual(s.op_get(op["key"])["state"], "unknown")
        self.assertEqual(s.op_get(done["key"])["state"], "confirmed")
        self.assertEqual(self.begin(s, target="pr/43")["state"], "go")
        self.assertEqual(self.begin(s)["state"], "reconcile")
        self.assertIn("ops_restarted", [r[0] for r in s.db.execute("SELECT op FROM audit")])

    def test_a_new_head_is_a_new_operation(self):
        s = service()
        op = self.begin(s)
        s.op_finish("tw-git", {"key": op["key"], "outcome": "failed"})
        self.assertNotEqual(self.begin(s, commit=OTHER)["key"], op["key"])


class Decisions(unittest.TestCase):
    def record(self, s, **kw):
        d = new_decision(id=kw.get("id", "d1"), kind=kw.get("kind", "main"), repo=APP, commit=kw.get("commit", HEAD),
                         revision=1, answered_by=kw.get("by", "EvilPatrick06"), at=s.clock())
        return s.decision_record("root", {"decision": d.__dict__})

    def test_only_patrick_answers(self):
        with self.assertRaises(Refused):
            self.record(service(), by="thornswood-bramble[bot]")

    def test_used_once(self):
        s = service()
        self.record(s)
        self.assertTrue(s.check_decision("d1", kind="main", repo=APP, commit=HEAD).allowed)
        s.decision_use("tw-git", {"id": "d1"})
        v = s.check_decision("d1", kind="main", repo=APP, commit=HEAD)
        self.assertFalse(v.allowed)
        self.assertIn("used once", v.reason)

    def test_another_commit_or_expired(self):
        clock = Clock()
        s = service(clock=clock)
        self.record(s)
        self.assertFalse(s.check_decision("d1", kind="main", repo=APP, commit=OTHER).allowed)
        clock.advance(hours=73)
        self.assertFalse(s.check_decision("d1", kind="main", repo=APP, commit=HEAD).allowed)

    def test_21_a_restore_kills_main_records(self):
        s = service()
        self.record(s)
        self.record(s, id="d2", kind="cutover")
        self.assertEqual(s.mark_restored("root", {})["killed"], 2)
        self.assertIn("restored", s.check_decision("d1", kind="main", repo=APP, commit=HEAD).reason)
        self.assertIn("restored", s.check_decision("d2", kind="cutover", repo=APP, commit=HEAD).reason)


class Routes(unittest.TestCase):
    def test_a_subscription_limit_never_closes_credits(self):
        s = service()
        s.route_limit("hermes", {"route": "max", "window": "weekly", "reset_at": "2026-11-05T00:00:00+00:00"})
        self.assertFalse(s.route_state("max")["open"])
        self.assertTrue(s.route_state("credits")["open"])

    def test_a_credit_refusal_never_closes_route_1(self):
        s = service()
        st = s.credit_refused("tw-proxy", {})
        self.assertFalse(st["open"])
        self.assertTrue(s.route_state("max")["open"])
        self.assertEqual(st["closed"]["credit"][:10], "2026-11-21")

    def test_route_opens_only_when_every_window_reset(self):
        clock = Clock()
        s = service(clock=clock)
        s.route_limit("hermes", {"route": "max", "window": "session", "reset_at": "2026-11-02T13:00:00+00:00"})
        s.route_limit("hermes", {"route": "max", "window": "weekly", "reset_at": "2026-11-03T00:00:00+00:00"})
        clock.advance(hours=2)
        self.assertFalse(s.route_state("max")["open"])
        clock.advance(hours=11)
        self.assertTrue(s.route_state("max")["open"])

    def test_backoff_doubles_without_a_reset_time(self):
        clock = Clock()
        s = service(clock=clock)
        a = s.route_limit("hermes", {"route": "chatgpt"})["closed"]["default"]
        b = s.route_limit("hermes", {"route": "chatgpt"})["closed"]["default"]
        self.assertEqual(datetime.fromisoformat(a), clock.t + timedelta(seconds=60))
        self.assertEqual(datetime.fromisoformat(b), clock.t + timedelta(seconds=120))
        s.route_ok("hermes", {"route": "chatgpt"})
        c = s.route_limit("hermes", {"route": "chatgpt"})["closed"]["default"]
        self.assertEqual(datetime.fromisoformat(c), clock.t + timedelta(seconds=60))

    def test_credits_stop_with_ten_dollars_left_and_reset_on_the_21st(self):
        clock = Clock()
        s = service(clock=clock)
        s.credit_spend("tw-proxy", {"usd": 191})
        self.assertFalse(s.route_state("credits")["open"])
        clock.t = datetime(2026, 11, 21, 0, 1, tzinfo=timezone.utc)
        self.assertTrue(s.route_state("credits")["open"])

    def test_route_admit_needs_a_ticket_and_the_rules(self):
        s = service()
        with self.assertRaises(Refused):
            s.route_admit("tw-proxy", {"bot": "bramble", "route": "credits"})
        s.set_task_risk("hermes", {"bot": "bramble", "task": "triage", "risk": "low"})
        s.admit("hermes", {"bot": "bramble", "task": "triage"})
        self.assertEqual(s.route_admit("tw-proxy", {"bot": "bramble", "route": "credits"})["risk"], "low")

    def test_route_2_never_sees_a_worker_or_high_risk(self):
        s = service()
        s.admit("hermes", {"bot": "rift", "task": "code"})
        with self.assertRaises(Refused):
            s.route_admit("tw-proxy", {"bot": "rift", "route": "credits"})
        data = pilot_data()
        data["claude_code"]["ready"] = True
        s2 = service(data=data)
        s2.admit("hermes", {"bot": "bramble", "task": "big change"})
        with self.assertRaises(Refused) as e:
            s2.route_admit("tw-proxy", {"bot": "bramble", "route": "credits"})
        self.assertIn("low-risk", str(e.exception))

    def test_until_claude_code_is_ready_route_2_takes_any_of_brambles_work(self):
        data = pilot_data()
        data["claude_code"]["ready"] = False
        s = service(data=data)
        s.admit("hermes", {"bot": "bramble", "task": "big change"})
        self.assertEqual(s.route_admit("tw-proxy", {"bot": "bramble", "route": "credits"})["risk"], "high")

    def test_a_route_that_is_not_ready_is_refused_even_to_an_admitted_turn(self):
        data = pilot_data()
        data["admission_proxy"]["ready"] = {"credits": False, "qwen": True}
        s = service(data=data)
        s.set_task_risk("hermes", {"bot": "bramble", "task": "triage", "risk": "low"})
        s.admit("hermes", {"bot": "bramble", "task": "triage"})
        with self.assertRaises(Refused) as e:
            s.route_admit("tw-proxy", {"bot": "bramble", "route": "credits"})
        self.assertIn("not ready", str(e.exception))
        self.assertTrue(s.route_admit("tw-proxy", {"bot": "bramble", "route": "qwen"})["admitted"])

    def test_a_closed_route_is_a_wait_with_its_opening_time(self):
        s = service()
        s.set_task_risk("hermes", {"bot": "bramble", "task": "triage", "risk": "low"})
        s.admit("hermes", {"bot": "bramble", "task": "triage"})
        s.credit_refused("tw-proxy", {})
        out = s.route_admit("tw-proxy", {"bot": "bramble", "route": "credits"})
        self.assertFalse(out["admitted"])
        self.assertEqual(out["until"][:10], "2026-11-21")
        s.credit_spend("tw-proxy", {"usd": 195})
        self.assertFalse(s.route_admit("tw-proxy", {"bot": "bramble", "route": "credits"})["admitted"])


class BotModels(unittest.TestCase):
    """The models the app may move a Bot's chat to, which the connector asks
    tw-policy for (15 Nov 2026: it imported the guard to read them, and every
    policy or guard change restarted it and held the Bots at the install)."""

    def test_a_bots_models_are_its_own_routes_it_reaches_with_its_own_sign_in(self):
        from thornswood_guard.routes import chain_for
        s = service()
        for bot in s.policy.bots:
            with self.subTest(bot=bot):
                got = s.bot_models("hermes", {"bot": bot})["models"]
                self.assertTrue(got, "every Bot has a route of its own")
                own = [[r["provider"], r["model"]] for r in chain_for(s.policy, bot, proxy_ready=False)
                       if r.get("via") != "admission-proxy"]
                self.assertEqual(got, own)
        self.assertEqual(s.bot_models("hermes", {"bot": "nobody"}), {"models": []})

    def test_only_the_bots_user_asks(self):
        s = service()
        self.assertEqual(s.ops()["bot_models"][1], {s.policy.data["brokers"]["users"]["gateway"]})


class Leases(unittest.TestCase):
    def test_one_holder_and_a_new_generation_each_time(self):
        clock = Clock()
        s = service(clock=clock)
        a = s.lease_acquire("tw-proxy", {"name": "qwen", "holder": "t1", "ttl_seconds": 60})
        with self.assertRaises(Refused):
            s.lease_acquire("tw-proxy", {"name": "qwen", "holder": "t2"})
        self.assertFalse(s.lease_release("tw-proxy", {"name": "qwen", "holder": "t1", "generation": a["generation"] + 5})["released"])
        self.assertTrue(s.lease_release("tw-proxy", {"name": "qwen", "holder": "t1", "generation": a["generation"]})["released"])
        b = s.lease_acquire("tw-proxy", {"name": "qwen", "holder": "t2"})
        self.assertEqual(b["generation"], a["generation"] + 1)


class Ledger(unittest.TestCase):
    def test_an_issue_counts_once(self):
        s = service()
        for _ in range(3):
            s.ledger_event("tw-git", {"repo": APP, "issue": 3150, "event": "eligible"})
        s.ledger_event("tw-git", {"repo": APP, "issue": 3162, "event": "eligible"})
        self.assertEqual(len(s.ledger_pending()), 2)

    def test_a_verified_release_uses_its_set_and_a_failed_one_does_not(self):
        s = service()
        for n in (1, 2, 3):
            s.ledger_event("tw-git", {"repo": APP, "issue": n, "event": "eligible"})
        s.ledger_event("tw-git", {"repo": APP, "issue": 1, "event": "candidate_failed", "release": "c1"})
        self.assertEqual(len(s.ledger_pending()), 3)
        for n in (1, 2, 3):
            s.ledger_event("tw-git", {"repo": APP, "issue": n, "event": "Dev_verified", "release": "c2"})
        self.assertEqual(s.ledger_pending(), [])


class MainCardImport(unittest.TestCase):
    """Step 6: tw-git brings Patrick's "authorize" on a Main card from the
    decision core, and tw-policy records it as his decision, used once."""

    def answer(self, s, **kw):
        a = {"decision_id": "dec_abcdefghijklmnop", "for": "publish", "repo": APP, "commit": HEAD, "pr": None,
             "revision": 2, "option": "authorize", "answered_at": s.clock().isoformat(), "restored": False}
        a.update(kw)
        return a

    def test_authorize_becomes_a_record_bound_to_the_card(self):
        s = service()
        self.assertEqual(s.decision_import("tw-git", {"answer": self.answer(s)}),
                         {"id": "dec_abcdefghijklmnop", "recorded": True})
        d = s._decision("dec_abcdefghijklmnop")
        self.assertEqual((d.kind, d.repo, d.commit, d.revision, d.answered_by), ("publish", APP, HEAD, 2, "EvilPatrick06"))
        self.assertTrue(s.check_decision(d.id, kind="publish", repo=APP, commit=HEAD).allowed)
        self.assertFalse(s.check_decision(d.id, kind="publish", repo=APP, commit=OTHER).allowed)
        self.assertFalse(s.check_decision(d.id, kind="main", repo=APP, commit=HEAD).allowed)

    def test_a_merge_is_bound_to_its_pull_request(self):
        s = service()
        s.decision_import("tw-git", {"answer": self.answer(s, **{"for": "merge", "pr": 150})})
        self.assertTrue(s.check_decision("dec_abcdefghijklmnop", kind="merge", repo=APP, commit=HEAD, pr=150).allowed)
        self.assertFalse(s.check_decision("dec_abcdefghijklmnop", kind="merge", repo=APP, commit=HEAD, pr=151).allowed)

    def test_asking_again_changes_nothing_and_it_is_still_used_once(self):
        s = service()
        s.decision_import("tw-git", {"answer": self.answer(s)})
        s.decision_use("tw-git", {"id": "dec_abcdefghijklmnop"})
        self.assertFalse(s.decision_import("tw-git", {"answer": self.answer(s)})["recorded"])
        self.assertIn("used once", s.check_decision("dec_abcdefghijklmnop", kind="publish", repo=APP, commit=HEAD).reason)

    def test_a_merge_yes_carries_to_a_new_head_bound_to_it_and_used_once(self):
        """29 Nov 2026: Thornswood #7101 asked Patrick three times for the
        same workflow change; tw-git carries his yes to a head that changes
        each held file exactly as the head he authorized did."""
        s = service()
        s.decision_import("tw-git", {"answer": self.answer(s, **{"for": "merge", "pr": 150})})
        args = {"from": "dec_abcdefghijklmnop", "commit": OTHER, "pr": 150, "repo": APP,
                "evidence": [".github/workflows/x.yml 100644 100644 aa bb"]}
        r = s.decision_carry("tw-git", args)
        self.assertEqual(r, {"id": f"carried:dec_abcdefghijklmnop@{OTHER[:12]}", "recorded": True, "used": False})
        cid = r["id"]
        self.assertTrue(s.check_decision(cid, kind="merge", repo=APP, commit=OTHER, pr=150).allowed)
        self.assertFalse(s.check_decision(cid, kind="merge", repo=APP, commit=HEAD, pr=150).allowed)
        self.assertFalse(s.check_decision(cid, kind="merge", repo=APP, commit=OTHER, pr=151).allowed)
        self.assertEqual(s._decision(cid).expires_at, s._decision("dec_abcdefghijklmnop").expires_at,
                         "carried, the record keeps the yes's own time")
        self.assertFalse(s.decision_carry("tw-git", args)["recorded"], "asking again changes nothing")
        s.decision_use("tw-git", {"id": cid})
        self.assertIn("used once", s.check_decision(cid, kind="merge", repo=APP, commit=OTHER, pr=150).reason)

    def test_time_does_not_end_a_merge_yes_he_tapped_and_ends_every_other(self):
        # Patrick's A on q-312-yes-until-merge, 21 Dec 2026.
        clock = Clock()
        s = service(clock=clock)
        s.decision_import("tw-git", {"answer": self.answer(s, **{"for": "merge", "pr": 150})})
        s.decision_import("tw-git", {"answer": self.answer(s, decision_id="dec_publishpublish0")})
        clock.advance(days=30)
        self.assertTrue(s.check_decision("dec_abcdefghijklmnop", kind="merge", repo=APP, commit=HEAD, pr=150).allowed)
        cid = s.decision_carry("tw-git", {"from": "dec_abcdefghijklmnop", "commit": OTHER, "pr": 150, "repo": APP,
                                          "evidence": ["f x"]})["id"]
        self.assertTrue(s.check_decision(cid, kind="merge", repo=APP, commit=OTHER, pr=150).allowed)
        self.assertIn("expired", s.check_decision("dec_publishpublish0", kind="publish", repo=APP, commit=HEAD).reason)
        d = s._decision("dec_abcdefghijklmnop")
        d.id = "patrick-by-hand"
        self.assertTrue(d.expired(clock()), "a merge record root made by hand keeps its time")

    def test_a_carry_needs_an_unspent_merge_yes_for_the_same_pull_request(self):
        s = service()
        s.decision_import("tw-git", {"answer": self.answer(s)})  # a publish
        base = {"from": "dec_abcdefghijklmnop", "commit": OTHER, "pr": 150, "repo": APP, "evidence": ["f x"]}
        with self.assertRaises(Refused):
            s.decision_carry("tw-git", base)
        s = service()
        s.decision_import("tw-git", {"answer": self.answer(s, **{"for": "merge", "pr": 150})})
        for bad in ({"pr": 151}, {"repo": "ThornswoodRP/skymp"}, {"commit": HEAD}, {"commit": "abc"},
                    {"evidence": []}, {"from": "dec_nothere0000000"}):
            with self.subTest(bad), self.assertRaises(Refused):
                s.decision_carry("tw-git", dict(base, **bad))
        s.decision_use("tw-git", {"id": "dec_abcdefghijklmnop"})
        with self.assertRaises(Refused):
            s.decision_carry("tw-git", base)
        handler, callers = s.ops()["decision_carry"]
        self.assertEqual(callers, {"tw-git"}, "only tw-git, which read both heads, carries a yes")

    def test_another_binding_under_the_same_id_is_refused(self):
        s = service()
        s.decision_import("tw-git", {"answer": self.answer(s)})
        with self.assertRaises(Refused):
            s.decision_import("tw-git", {"answer": self.answer(s, commit=OTHER)})

    def test_only_authorize_and_only_a_core_card_with_a_full_binding(self):
        s = service()
        for bad in ({"option": "not_now"}, {"decision_id": "d1"}, {"for": "deploy"}, {"commit": HEAD[:12]},
                    {"repo": "Thornswood"}, {"revision": 0}, {"pr": True}, {"answered_at": "soon"},
                    {"for": "merge"}):
            with self.subTest(bad), self.assertRaises(Refused):
                s.decision_import("tw-git", {"answer": self.answer(s, **bad)})

    def test_a_live_run_is_bound_to_its_line(self):
        # Ops #289: a live box run names the sha256 of its exact gate line.
        s = service()
        line = "a" * 64
        s.decision_import("tw-git", {"answer": self.answer(s, **{"for": "live", "line": line})})
        did = "dec_abcdefghijklmnop"
        self.assertTrue(s.check_decision(did, kind="live", repo=APP, commit=HEAD, line=line).allowed)
        self.assertFalse(s.check_decision(did, kind="live", repo=APP, commit=HEAD, line="b" * 64).allowed)
        self.assertFalse(s.check_decision(did, kind="live", repo=APP, commit=HEAD).allowed)
        for bad in ({"for": "live"}, {"for": "live", "line": "short"}, {"for": "main", "line": line}):
            with self.subTest(bad), self.assertRaises(Refused):
                s.decision_import("tw-git", {"answer": self.answer(s, decision_id="dec_other0000000", **bad)})
        with self.assertRaises(Refused):
            s.decision_import("tw-git", {"answer": self.answer(s, **{"for": "live", "line": "b" * 64})})

    def test_an_answer_from_before_a_restore_authorizes_nothing(self):
        clock = Clock()
        s = service(clock=clock)
        with self.assertRaises(Refused):
            s.decision_import("tw-git", {"answer": self.answer(s, restored=True)})
        old = self.answer(s)
        clock.advance(minutes=5)
        s.mark_restored("root", {})
        with self.assertRaises(Refused):
            s.decision_import("tw-git", {"answer": old})
        clock.advance(minutes=1)
        self.assertTrue(s.decision_import("tw-git", {"answer": self.answer(s, decision_id="dec_after")})["recorded"])

    def test_it_expires_with_the_policys_hours(self):
        clock = Clock()
        s = service(clock=clock)
        s.decision_import("tw-git", {"answer": self.answer(s)})
        clock.advance(hours=73)
        self.assertIn("expired", s.check_decision("dec_abcdefghijklmnop", kind="publish", repo=APP, commit=HEAD).reason)


class Callers(unittest.TestCase):
    def test_each_op_names_its_callers(self):
        ops = service().ops()
        self.assertEqual(ops["decision_record"][1], {"root"})
        self.assertEqual(ops["decision_import"][1], {"tw-git"})
        self.assertEqual(ops["op_begin"][1], {"tw-git"})
        self.assertEqual(ops["ops_restarted"][1], {"tw-git"})
        self.assertNotIn("hermes", ops["decision_use"][1])
        self.assertNotIn("hermes", ops["route_admit"][1])
        self.assertNotIn("hermes", ops["limits_record"][1])


if __name__ == "__main__":
    unittest.main()


class Holder(unittest.TestCase):
    """The process and unit a ticket records, read from /proc."""

    def proc(self, pid, start, cgroup):
        root = Path(tempfile.mkdtemp())
        d = root / str(pid)
        d.mkdir()
        fields = ["S"] + ["0"] * 18 + [str(start)] + ["0"] * 10
        (d / "stat").write_text(f"{pid} (hermes chat (x)) " + " ".join(fields) + "\n")
        (d / "cgroup").write_text(cgroup)
        return root

    def test_a_connector_turn_is_named_by_its_unit_and_start_time(self):
        from thornswood_brokers.policy_service import alive, holder
        root = self.proc(1480567, 9912, "0::/system.slice/tw-decide-connector.service\n")
        self.assertEqual(holder(1480567, root), ("1480567:9912", "tw-decide-connector.service"))
        self.assertTrue(alive("1480567:9912", root))
        self.assertFalse(alive("1480567:1", root), "the same pid started again is another process")
        self.assertFalse(alive("42:1", root))

    def test_the_gateway_and_a_cron_job_are_named_by_their_own_units(self):
        from thornswood_brokers.policy_service import holder
        root = self.proc(7, 3, "0::/tw.slice/tw-hermes.slice/tw-hermes-gateway.service\n")
        self.assertEqual(holder(7, root)[1], "tw-hermes-gateway.service")
        root = self.proc(8, 3, "0::/user.slice/user-1002.slice/user@1002.service/app.slice/hermes-worker-cron-8e04.scope\n")
        self.assertEqual(holder(8, root)[1], "hermes-worker-cron-8e04.scope")

    def test_a_process_that_cannot_be_read_records_nothing(self):
        from thornswood_brokers.policy_service import holder
        self.assertEqual(holder(None), ("", ""))
        self.assertEqual(holder(5, Path(tempfile.mkdtemp())), ("", ""))

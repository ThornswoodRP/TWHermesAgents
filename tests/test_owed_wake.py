"""Bramble's owed-wake check (src/thornswood_guard/owed_wake.py and the script
Hermes's cron runs, deploy/hermes-scripts/tw-owed-wake.py)."""

import json
from datetime import datetime, timezone
import shutil
import subprocess
import sqlite3
import time
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import REPO

from thornswood_guard import owed_wake
from thornswood_guard.brokers import OWED_FILE, BrokerRefused


def wakes(output: str) -> bool:
    """Hermes 0.23.0's wake gate (cron/scheduler_prompt.py _parse_wake_gate):
    the agent is skipped only when the last non-empty line is the JSON
    {"wakeAgent": false}."""
    lines = [line for line in output.splitlines() if line.strip()]
    if not lines:
        return True
    try:
        gate = json.loads(lines[-1].strip())
    except ValueError:
        return True
    return not isinstance(gate, dict) or gate.get("wakeAgent", True) is not False


class Broker:
    def __init__(self, due=None, down=False):
        self.due = due or {"owed": False, "due": False}
        self.down = down
        self.asked = []

    def __call__(self, broker, op, args):
        self.asked.append((broker, op, args))
        if self.down:
            raise BrokerRefused("the broker at /run/tw/policy.sock is not answering")
        return self.due if op == "wake_due" else {"owed": True}


class Check(unittest.TestCase):
    def home(self):
        return Path(tempfile.mkdtemp())

    def test_nothing_owed_sleeps(self):
        out = owed_wake.check(self.home(), "bramble", Broker())
        self.assertFalse(wakes("\n".join(out)))

    def test_owed_but_no_room_sleeps_and_says_why(self):
        due = {"owed": True, "due": False, "why_not": "bramble started 50 turns in the last hour; each Bot starts at most 50 an hour", "since": "t"}
        out = owed_wake.check(self.home(), "bramble", Broker(due))
        self.assertFalse(wakes("\n".join(out)))
        self.assertIn("50 turns", out[0])

    def test_owed_with_room_wakes(self):
        due = {"owed": True, "due": True, "why_not": "", "since": "t", "refused": 3, "reason": "r"}
        out = owed_wake.check(self.home(), "bramble", Broker(due))
        self.assertTrue(wakes("\n".join(out)))
        self.assertIn("3 wake(s)", out[0])

    def test_tw_policy_down_sleeps_and_keeps_the_outbox(self):
        home = self.home()
        box = home.joinpath(*OWED_FILE)
        box.parent.mkdir(parents=True)
        box.write_text("r\n", encoding="utf-8")
        out = owed_wake.check(home, "bramble", Broker(down=True))
        self.assertFalse(wakes("\n".join(out)))
        self.assertTrue(box.exists())

    def test_the_outbox_is_handed_over_first(self):
        home = self.home()
        box = home.joinpath(*OWED_FILE)
        box.parent.mkdir(parents=True)
        box.write_text("tw-policy was not answering\n", encoding="utf-8")
        b = Broker({"owed": True, "due": True, "since": "t", "refused": 1, "reason": "x"})
        owed_wake.check(home, "bramble", b)
        self.assertEqual([op for _, op, _ in b.asked], ["owe_wake", "wake_due"])
        self.assertEqual(b.asked[0][2], {"bot": "bramble", "reason": "tw-policy was not answering"})
        self.assertFalse(box.exists())

    def test_the_prompt_is_a_whole_sweep_and_carries_the_mark(self):
        self.assertIn(owed_wake.OWED_WAKE_MARK, owed_wake.PROMPT)
        self.assertIn("bramble-duties", owed_wake.PROMPT)
        self.assertIn("approves anything", owed_wake.PROMPT)
        self.assertEqual((owed_wake.SKILL, owed_wake.SCRIPT), ("bramble-duties", "tw-owed-wake.py"))
        self.assertTrue((REPO / "hermes" / "skills" / owed_wake.SKILL / "SKILL.md").is_file())


POLICY = json.loads((REPO / "src" / "thornswood_guard" / "policy.json").read_text(encoding="utf-8"))
# 9 Nov 2026, 7:30 AM and 3:30 AM Mountain (UTC-7).
AFTER_SEVEN = 1794234600.0
BEFORE_SEVEN = AFTER_SEVEN - 4 * 3600
NOON = AFTER_SEVEN + 5 * 3600


class Idle:
    """tw-policy with no wake owed, and tw-git's issue search: claimed maps
    a claim label to its open issues, open maps a search's terms to a count
    by the first matching key."""

    def __init__(self, room=True, claimed=None, open_=None, pulls=None):
        self.room, self.claimed, self.open = room, claimed or {}, open_ or {}
        self.pulls = pulls or []
        self.cards = []
        self.turns = {}
        self.queued = {}
        self.dispatches, self.attempts = {}, {}
        self.receipt_rows = {}
        self.scan_rows = []
        self.asked = []

    def __call__(self, broker, op, args):
        self.asked.append((broker, op, args))
        if op == "wake_due":
            return {"owed": False, "due": False}
        if op == "my_cards":
            return self.cards
        if op == "bot_turns":
            return {"bots": self.turns}
        if op == "queued_for":
            if "scan_after" in args:
                for worker, row in [*self.dispatches.items(), *self.attempts.items()]:
                    ids = [r["id"] for r in self.scan_rows]
                    if row["id"] in ids:
                        self.scan_rows[ids.index(row["id"])] = dict(row, target=worker)
                    elif row["status"] != "sent":
                        self.scan_rows.append(dict(row, target=worker))
                unseen = [(n, r) for n, r in enumerate(self.scan_rows, 1)
                          if n > args["scan_after"] and r["status"] != "sent"]
            return {"bots": self.queued, **({"dispatches": self.dispatches, "attempts": self.attempts}
                                          if "since" in args else {}),
                    **({"receipts": {row["id"]: dict(row, target=worker, superseded=False, successor=None)
                                     for worker, row in [*self.dispatches.items(), *self.attempts.items(),
                                                         *((r["target"], r) for r in self.receipt_rows.values())]
                                     if row["id"] in args["receipts"]}}
                       if "receipts" in args else {}),
                    **({"outcomes": [r for _, r in unseen[:32]],
                        "scan_after": unseen[min(31, len(unseen) - 1)][0] if unseen else args["scan_after"],
                        "scan_more": len(unseen) > 32}
                       if "scan_after" in args else {})}
        if op == "turn_room":
            return {"room": self.room, "why_not": "" if self.room else "bramble started 50 turns in the last hour; each Bot starts at most 50 an hour"}
        if op == "board":
            import re
            items = []
            for key, n in self.open.items():
                shared = key.startswith("-")
                labels = ["area: Shared"] if shared else re.findall(r'"(area: [^"]+)"', key)
                base = len(items)
                items.extend({"repo": POLICY["repos"]["app"], "number": 9000 + base + i, "labels": labels} for i in range(n))
            excluded_refs = {(i["repo"], i["number"]) for i in args.get("excluded_issues", [])}
            items = [i for i in items if (i["repo"], i["number"]) not in excluded_refs]
            groups = {}
            for name, selector in args["groups"].items():
                areas, excluded = set(selector.get("areas") or []), set(selector.get("not_areas") or [])
                selected = [row for row in items if (not areas or areas & {l[6:] for l in row["labels"]})
                            and not excluded & {l[6:] for l in row["labels"]}]
                recent = selector.get("recent_candidates", [])
                fresh = [row for row in selected if {"repo": row["repo"], "number": row["number"]} not in recent]
                selected = fresh or selected
                groups[name] = {"open": len(selected), "issues": selected[:args["limit"]], "waiting": []}
            return {"groups": groups}
        if op == "read":
            import re
            import urllib.parse
            if "/pulls?" in args["path"]:
                return {"body": self.pulls}
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(args["path"]).query)["q"][0]
            # The search's one positive label: term, any of its labels (GitHub's comma).
            term = re.search(r'(?:^|\s)label:((?:"[^"]+",?)+)', q)
            wanted = re.findall(r'"([^"]+)"', term.group(1)) if term else []
            if wanted and all(w.startswith("claimed: ") for w in wanted):
                items = [{"number": 100 * (1 + list(self.claimed).index(label)) + i, "labels": [{"name": label}]}
                         for label, n in self.claimed.items() if label in wanted for i in range(n)]
                return {"body": {"total_count": len(items), "items": items}}
            if wanted:
                items, total = [], 0
                for key, n in self.open.items():
                    areas = [a for a in re.findall(r'"(area: [^"]+)"', key) if a in wanted]
                    if areas and not key.startswith("-"):
                        total += n
                        items += [{"number": 9000 + len(items), "labels": [{"name": areas[0]}]} for _ in range(n)]
                return {"body": {"total_count": total, "items": items[:100]}}
            for key, n in self.open.items():
                if key in q:
                    return {"body": {"total_count": n}}
            return {"body": {"total_count": 0}}
        raise AssertionError(op)

    def reads(self):
        return [a for _, op, a in self.asked if op == "read"]


BUSY = {f"claimed: {n}": 1 for n in ("Rift", "Sprocket", "Echo", "Magpie", "Wisp")}


class MorningAndFreeWorkers(unittest.TestCase):
    """TWHermesAgents #47: until 9 Nov 2026 a sweep ran only on a GitHub
    event, so a quiet board was never picked from and the lanes' comments
    waited for an unrelated pull request."""

    def home(self):
        return Path(tempfile.mkdtemp())

    def look(self, home, b, now):
        """The check at now, and when that run was the alert look, the next one
        five minutes on, which is the free worker look's."""
        out = owed_wake.check(home, "bramble", b, now=now, policy=POLICY)
        if "runs at the next check" in "\n".join(out):
            out = owed_wake.check(home, "bramble", b, now=now + 300, policy=POLICY)
        return out

    def day(self):
        """A home whose morning sweep ran today, and whose alert look ran at noon."""
        home = self.home()
        owed_wake._save(home.joinpath(*owed_wake.IDLE_FILE), {"morning": "2026-11-09", "alert_checked": NOON})
        return home

    def test_the_first_check_after_seven_mountain_wakes_once_that_day(self):
        home, b = self.home(), Idle(claimed=BUSY)
        out = owed_wake.check(home, "bramble", b, now=AFTER_SEVEN, policy=POLICY)
        self.assertTrue(wakes("\n".join(out)))
        self.assertIn("morning sweep", out[-1])
        self.assertIn(("policy", "turn_room", {"bot": "bramble", "sweep": True}), b.asked)
        again = owed_wake.check(home, "bramble", b, now=AFTER_SEVEN + 300, policy=POLICY)
        self.assertFalse(wakes("\n".join(again)), "the next check is the alert look, and nothing is new")
        self.assertIn("runs at the next check", again[-2], "the free worker look never shares a run with it")
        self.assertFalse([a for a in b.reads()[-3:] if "/pulls?" in a["path"]], "no free worker read in that run")
        again = owed_wake.check(home, "bramble", b, now=AFTER_SEVEN + 600, policy=POLICY)
        self.assertFalse(wakes("\n".join(again)), "the next check is the free worker one, and all are busy")
        self.assertIn("every worker is on an active issue", again[-2])
        tomorrow = owed_wake.check(home, "bramble", Idle(claimed=BUSY), now=AFTER_SEVEN + 86400, policy=POLICY)
        self.assertTrue(wakes("\n".join(tomorrow)))

    def test_no_morning_wake_before_seven(self):
        out = owed_wake.check(self.home(), "bramble", Idle(claimed=BUSY), now=BEFORE_SEVEN, policy=POLICY)
        self.assertFalse(wakes("\n".join(out)))

    def test_morning_boundary_waits_until_seven_in_winter_summer_and_dst(self):
        from zoneinfo import ZoneInfo
        zone = ZoneInfo("America/Denver")
        for day in ((2026, 11, 17), (2026, 7, 15), (2026, 3, 8), (2026, 11, 1)):
            home = self.home()
            for hour, minute, should_wake in ((6, 59, False), (7, 0, True), (7, 5, False)):
                local = datetime(*day, hour, minute, tzinfo=zone)
                out = owed_wake.check(home, "bramble", Idle(claimed=BUSY), now=local.timestamp(), policy=POLICY)
                with self.subTest(local=local.isoformat()):
                    self.assertEqual(any("morning sweep," in line for line in out), should_wake)

    def test_no_room_waits_and_keeps_the_morning_owed(self):
        home = self.home()
        out = owed_wake.check(home, "bramble", Idle(room=False), now=AFTER_SEVEN, policy=POLICY)
        self.assertFalse(wakes("\n".join(out)))
        self.assertIn("no room", out[-2])
        out = owed_wake.check(home, "bramble", Idle(claimed=BUSY), now=AFTER_SEVEN + 300, policy=POLICY)
        self.assertTrue(wakes("\n".join(out)))

    def test_a_free_worker_with_an_issue_in_its_area_wakes(self):
        claimed = dict(BUSY, **{"claimed: Sprocket": 0})
        b = Idle(claimed=claimed, open_={'"area: Launcher","area: Packaging"': 3})
        out = owed_wake.check(self.day(), "bramble", b, now=NOON, policy=POLICY)
        self.assertTrue(wakes("\n".join(out)))
        self.assertIn("sprocket", out[-1])
        boards = [a for _, op, a in b.asked if op == "board"]
        self.assertEqual(len(boards), 1)
        self.assertTrue(boards[0]["eligible"])
        self.assertEqual(boards[0]["groups"]["sprocket"], {"areas": ["Launcher", "Packaging"]})

    def test_wisp_is_busy_with_a_claim_in_the_fork(self):
        claimed = dict(BUSY, **{"claimed: Wisp": 0})
        b = Idle(claimed=claimed, open_={'"area: Gamemode"': 5})

        def ask(broker, op, args):
            if op == "read" and "/search/issues" in args["path"] and "ThornswoodRP/skymp" in args["path"].replace("%2F", "/"):
                b.asked.append((broker, op, args))
                return {"body": {"total_count": 1, "items": [{"number": 7, "labels": [{"name": "claimed: Wisp"}]}]}}
            return b(broker, op, args)
        out = owed_wake.check(self.day(), "bramble", ask, now=NOON, policy=POLICY)
        self.assertFalse(wakes("\n".join(out)))
        self.assertIn("every worker is on an active issue", out[-2])

    def test_a_free_worker_with_only_issues_of_the_part_they_name_wakes(self):
        claimed = dict(BUSY, **{"claimed: Echo": 0})
        b = Idle(claimed=claimed, open_={'-label:"area: Release"': 7})
        out = owed_wake.check(self.day(), "bramble", b, now=NOON, policy=POLICY)
        self.assertTrue(wakes("\n".join(out)))
        self.assertIn("picked by the part", out[-1])

    def test_a_free_worker_with_nothing_sleeps_and_is_looked_at_again_an_hour_later(self):
        home = self.day()
        claimed = dict(BUSY, **{"claimed: Rift": 0})
        out = owed_wake.check(home, "bramble", Idle(claimed=claimed), now=NOON, policy=POLICY)
        self.assertFalse(wakes("\n".join(out)))
        self.assertIn("no open unclaimed issue", out[-2])
        b = Idle(claimed=claimed)
        out = owed_wake.check(home, "bramble", b, now=NOON + 600, policy=POLICY)
        self.assertFalse(wakes("\n".join(out)))
        self.assertEqual(b.reads(), [], "no GitHub read until the hour is up")
        b = Idle(claimed=claimed, open_={'"area: Mods","area: Load order"': 1})
        out = self.look(home, b, NOON + owed_wake.IDLE_EVERY)
        self.assertTrue(wakes("\n".join(out)))

    def test_tw_git_down_sleeps(self):
        def ask(broker, op, args):
            if broker == "git":
                raise BrokerRefused("the broker at /run/tw/git.sock is not answering")
            return Idle()(broker, op, args)
        out = owed_wake.check(self.day(), "bramble", ask, now=NOON, policy=POLICY)
        self.assertFalse(wakes("\n".join(out)))
        self.assertIn("tw-git did not answer", out[-2])

    def test_no_free_worker_check_from_midnight_to_7_am(self):
        # Patrick, 9 Nov 2026: the workers start new work only from 7 AM to midnight Mountain,
        # while the Grok lanes audit overnight.
        lanes = dict(POLICY, work={"hours": [7, 24], "lanes_audit_overnight": True})
        for t in (BEFORE_SEVEN, AFTER_SEVEN + 17 * 3600):  # 3:30 AM, 12:30 AM
            with self.subTest(t=t):
                b = Idle(claimed=dict(BUSY, **{"claimed: Echo": 0}), open_={'"area: Website"': 4})
                out = owed_wake.check(self.day(), "bramble", b, now=t, policy=lanes)
                self.assertFalse(wakes("\n".join(out)))
                self.assertIn("no worker starts new work", out[-2])
                paths = [a["path"] for a in b.reads()]
                self.assertFalse([p for p in paths if "/pulls?" in p or "area%3A" in p], paths)

    def test_while_the_lanes_audits_are_paused_the_look_runs_at_night_and_says_so(self):
        # Patrick, 11 Nov 2026, 11:22 PM: "I want my Hermes Agents to work
        # through tonight since I pauased the audits".
        paused = dict(POLICY, work={"hours": [7, 24], "lanes_audit_overnight": False})
        b = Idle(claimed=dict(BUSY, **{"claimed: Echo": 0}), open_={'"area: Website"': 4})
        home = self.day()
        owed_wake._save(home.joinpath(*owed_wake.IDLE_FILE), {"morning": "2026-11-09", "alert_checked": AFTER_SEVEN + 17 * 3600})
        out = owed_wake.check(home, "bramble", b, now=AFTER_SEVEN + 17 * 3600, policy=paused)  # 12:30 AM
        self.assertTrue(wakes("\n".join(out)), out)
        self.assertIn("audits are paused", "\n".join(out))
        self.assertIn("in the field of echo", out[-1])

    def test_bramble_is_alert_at_any_hour_for_its_own_work(self):
        # Patrick, 9 Nov 2026, 1:27 AM: "Bramble should still be working and always be working and alert".
        home = self.home()
        items = {"Thornswood-Ops": [{"number": 261, "updated_at": "2026-11-09T08:00:00Z"}]}

        def ask(broker, op, args):
            if op == "read" and "/search/issues" in args["path"]:
                repo = args["repo"].split("/")[-1]
                q = urllib_q(args)
                if repo == "Thornswood-Ops" and '-label:"claimed: Bramble"' in q:
                    return {"body": {"total_count": len(items[repo]), "items": items[repo]}}
                return {"body": {"total_count": 0, "items": []}}
            return Idle()(broker, op, args)
        out = owed_wake.check(home, "bramble", ask, now=BEFORE_SEVEN, policy=POLICY)
        self.assertTrue(wakes("\n".join(out)), out)
        self.assertIn("Thornswood-Ops#261", out[-1])
        later = owed_wake.check(home, "bramble", ask, now=BEFORE_SEVEN + owed_wake.ALERT_EVERY, policy=POLICY)
        self.assertFalse(wakes("\n".join(later)), "nothing changed, so no turn")
        self.assertIn("nothing of your own is new", "\n".join(later))
        soon = owed_wake.check(home, "bramble", ask, now=BEFORE_SEVEN + owed_wake.ALERT_EVERY + 60, policy=POLICY)
        self.assertFalse(wakes("\n".join(soon)))
        items["Thornswood-Ops"] = [{"number": 261, "updated_at": "2026-11-09T09:00:00Z"},
                                   {"number": 262, "updated_at": "2026-11-09T09:05:00Z"}]
        changed = owed_wake.check(home, "bramble", ask, now=BEFORE_SEVEN + 2 * owed_wake.ALERT_EVERY, policy=POLICY)
        self.assertTrue(wakes("\n".join(changed)))
        self.assertIn("Thornswood-Ops#262", changed[-1])

    def test_a_worker_whose_issues_all_wait_on_a_pull_request_is_free(self):
        # Patrick, 9 Nov 2026: waiting on a check, merge, release, update or him is no reason to sit idle.
        claimed = dict(BUSY, **{"claimed: Echo": 2})
        echo = 100 * (1 + list(claimed).index("claimed: Echo"))
        pulls = [{"head": {"ref": f"echo/{echo}-site"}, "state": "open"},
                 {"head": {"ref": f"echo/{echo + 1}-feed"}, "state": "closed", "merged_at": "2026-11-09T01:00:00Z"}]
        b = Idle(claimed=claimed, open_={'"area: Website","area: Discord","area: Voice"': 2}, pulls=pulls)
        out = owed_wake.check(self.day(), "bramble", b, now=NOON, policy=POLICY)
        self.assertTrue(wakes("\n".join(out)))
        self.assertIn("echo", out[-1])
        pulls[1] = {"head": {"ref": f"echo/{echo + 1}-feed"}, "state": "closed", "merged_at": None}
        out = owed_wake.check(self.day(), "bramble", Idle(claimed=claimed, pulls=pulls), now=NOON, policy=POLICY)
        self.assertFalse(wakes("\n".join(out)), "a closed, unmerged pull request leaves its issue active")

    def test_a_worker_waiting_on_a_decision_is_free(self):
        # Patrick, 9 Nov 2026: a decision is waiting too, so the worker goes on to its next issue.
        claimed = dict(BUSY, **{"claimed: Echo": 1})
        echo = 100 * (1 + list(claimed).index("claimed: Echo"))
        b = Idle(claimed=claimed, open_={'"area: Website","area: Discord","area: Voice"': 2})
        out = owed_wake.check(self.day(), "bramble", b, now=NOON, policy=POLICY)
        self.assertFalse(wakes("\n".join(out)), "its issue is active")
        b.cards = [{"status": "pending", "task": f"ThornswoodRP/Thornswood#{echo}"}]
        out = owed_wake.check(self.day(), "bramble", b, now=NOON, policy=POLICY)
        self.assertTrue(wakes("\n".join(out)), out)
        self.assertIn("echo", out[-1])
        b.cards = [{"status": "answered", "task": f"ThornswoodRP/Thornswood#{echo}"}]
        out = owed_wake.check(self.day(), "bramble", b, now=NOON, policy=POLICY)
        self.assertFalse(wakes("\n".join(out)), "an answered card leaves the issue active")

    def test_a_worker_that_stopped_mid_issue_is_said_at_every_look_until_it_runs(self):
        # 9 Nov 2026: Sprocket's turn was turned away at 9:23 AM on #4329, its
        # claim read as active work, and nothing woke it again. At 12:59 PM
        # the line naming it was printed once and kept as told; the queue
        # turned that turn away, and the 2:00 PM look stayed quiet.
        home = self.day()
        b = Idle(claimed=BUSY)
        an_hour_ago = datetime.fromtimestamp(NOON - owed_wake.IDLE_EVERY - 60, timezone.utc).isoformat()
        just_now = datetime.fromtimestamp(NOON - 120, timezone.utc).isoformat()
        b.turns = {"sprocket": {"running": False, "last": an_hour_ago},
                   "rift": {"running": True, "last": an_hour_ago},
                   "echo": {"running": False, "last": just_now},
                   "wisp": {"running": False, "waiting": True, "last": an_hour_ago},
                   "magpie": {"running": False, "last": None}}
        out = owed_wake.check(home, "bramble", b, now=NOON, policy=POLICY)
        self.assertTrue(wakes("\n".join(out)), out)
        self.assertIn("echo, magpie, sprocket hold an active issue", out[-1],
                      "a turn that ended two minutes ago is as stopped as one that ended an hour ago")
        self.assertIn("items 5 and 6", out[-1])
        self.assertIn("take the claim off and give it its next issue", out[-1])
        for w in ("rift", "wisp"):
            self.assertNotIn(w, out[-1], "running, or in line, is not stopped")
        later = NOON + owed_wake.IDLE_EVERY + 1
        out = self.look(home, b, later)
        later += 300
        self.assertTrue(wakes("\n".join(out)), "a stop that is still there is said again an hour later")
        self.assertIn("echo, magpie, sprocket", out[-1])
        self.assertNotIn("stopped", owed_wake._load(home.joinpath(*owed_wake.IDLE_FILE)),
                         "nothing is kept as told")
        b.turns["sprocket"] = {"running": False, "last": datetime.fromtimestamp(later + owed_wake.IDLE_EVERY, timezone.utc).isoformat()}
        b.queued = {"sprocket": 1}
        b.turns["magpie"] = {"running": True, "last": None}
        b.turns["echo"] = {"running": True, "last": None}
        out = self.look(home, b, later + owed_wake.IDLE_EVERY)
        self.assertFalse(wakes("\n".join(out)), "once each ran a turn or has one queued, nothing is said")

    def test_a_hand_back_runs_the_look_at_the_next_check_not_on_the_hour(self):
        # 11 Nov 2026: Rift handed back #4980 blocked at 4:00 PM and Magpie
        # #5765 at 3:59 PM. The 4:52 PM look counted both busy, quiet just
        # under an hour, and the next look was an hour away: four of the five
        # workers sat with no turn from 4 PM while Wisp alone worked.
        home = self.day()
        # The alert look last ran at 12:15 PM, so none falls in these checks.
        owed_wake._save(home.joinpath(*owed_wake.IDLE_FILE),
                        {"morning": "2026-11-09", "alert_checked": NOON + 900, "idle_checked": NOON})
        b = Idle(claimed=BUSY)
        busy = {w: {"running": True, "last": None} for w in ("rift", "sprocket", "echo", "magpie", "wisp")}
        b.turns = dict(busy)
        out = owed_wake.check(home, "bramble", b, now=NOON + 300, policy=POLICY)
        self.assertFalse(wakes("\n".join(out)), out)
        self.assertEqual(b.reads(), [], "every worker has a turn: no GitHub read")
        handed = datetime.fromtimestamp(NOON + 400, timezone.utc).isoformat()
        b.turns["rift"] = {"running": False, "last": handed}
        b.turns["bramble"] = {"running": True, "last": handed}
        out = owed_wake.check(home, "bramble", b, now=NOON + 600, policy=POLICY)
        self.assertFalse(wakes("\n".join(out)), "Bramble is answering the hand-back; the look waits for that turn")
        self.assertIn("rift ended a turn", "\n".join(out))
        self.assertEqual(b.reads(), [])
        b.turns["bramble"] = {"running": False, "last": handed}
        b.queued = {"bramble": 1}
        out = owed_wake.check(home, "bramble", b, now=NOON + 660, policy=POLICY)
        self.assertFalse(wakes("\n".join(out)), "a hand-back queued for Bramble is still to be answered")
        b.queued = {}
        out = owed_wake.check(home, "bramble", b, now=NOON + 900, policy=POLICY)
        self.assertTrue(wakes("\n".join(out)), out)
        self.assertIn("rift hold an active issue but have no turn running", out[-1])
        self.assertTrue(b.reads(), "the look ran, a quarter hour after the last one")
        n = len(b.reads())
        b.turns["bramble"] = {"running": False, "last": handed,
                              "sweep_done": datetime.fromtimestamp(NOON + 905, timezone.utc).isoformat()}
        out = owed_wake.check(home, "bramble", b, now=NOON + 1200, policy=POLICY)
        self.assertFalse(wakes("\n".join(out)), "the hand-back was looked at; the next look is the hourly one")
        self.assertEqual(len(b.reads()), n)
        b.turns["rift"] = {"running": False, "last": handed}
        b.queued = {"rift": 1}
        b.turns["echo"] = {"running": False, "last": datetime.fromtimestamp(NOON + 1300, timezone.utc).isoformat()}
        b.queued["echo"] = 1
        out = owed_wake.check(home, "bramble", b, now=NOON + 1500, policy=POLICY)
        self.assertFalse(wakes("\n".join(out)), "a worker whose next brief is queued has its turn on the way")
        self.assertEqual(len(b.reads()), n)

    def test_a_look_whose_sweep_never_ran_looks_again_and_its_lines_ride_the_next_wake(self):
        # 11 Nov 2026: the 6:31 PM look named Rift and Magpie stopped and
        # Sprocket, Echo and Wisp free. Its sweep was turned away (another was
        # running), a GitHub sweep paid the wake it owed without its lines, the
        # 6:44 PM sweep carried only an Ops issue, and no worker got work.
        home = self.day()
        owed_wake._save(home.joinpath(*owed_wake.IDLE_FILE),
                        {"morning": "2026-11-09", "alert_checked": NOON + 60})
        claimed = dict(BUSY, **{"claimed: Sprocket": 0})
        b = Idle(claimed=claimed, open_={'"area: Launcher","area: Packaging"': 3})
        out = owed_wake.check(home, "bramble", b, now=NOON, policy=POLICY)
        self.assertTrue(wakes("\n".join(out)), out)
        self.assertIn("in the field of sprocket", out[-1])
        # The sweep it woke was turned away: no ticket. GitHub sweeps ran.
        later = datetime.fromtimestamp(NOON + 200, timezone.utc).isoformat()
        b.turns = {"bramble": {"running": False, "last": later, "sweep_done": None},
                   "sprocket": {"running": False, "waiting": False}}
        b.asked.clear()
        due = {"owed": True, "due": True, "since": "t", "refused": 1, "reason": "another sweep is running"}

        def owed(broker, op, args):
            return due if op == "wake_due" else b(broker, op, args)
        out = owed_wake.check(home, "bramble", owed, now=NOON + 240, policy=POLICY)
        self.assertTrue(wakes("\n".join(out)), out)
        self.assertIn("turned away", out[1])
        # The owed wake runs the look too (12 Nov 2026: a wake owed all
        # evening kept every look from running), fresh, so its lines ride it.
        self.assertIn("no sweep carried its lines", "\n".join(out), "the owed sweep carries the look's lines")
        self.assertIn("in the field of sprocket", out[-1])
        self.assertEqual(sum("in the field of sprocket" in l for l in out), 1, "said once, not carried twice")
        # A GitHub sweep paid the owed wake: nothing is owed, and the look runs again.
        out = owed_wake.check(home, "bramble", b, now=NOON + 300, policy=POLICY)
        self.assertTrue(wakes("\n".join(out)), out)
        self.assertIn("no sweep carried its lines", "\n".join(out))
        self.assertIn("in the field of sprocket", out[-1])
        self.assertTrue(b.reads(), "a fresh look")
        # While Bramble runs a turn, which may be that sweep, nothing runs.
        b.asked.clear()
        b.turns["bramble"] = {"running": True, "last": later, "sweep_done": None}
        out = owed_wake.check(home, "bramble", b, now=NOON + 600, policy=POLICY)
        self.assertFalse(wakes("\n".join(out)), out)
        self.assertEqual(b.reads(), [])
        # The sweep actually dispatched work. Its end alone cannot pay the
        # observation (the regression in test_worker_wake_progress).
        b.turns["bramble"] = {"running": False, "last": later,
                              "sweep_done": datetime.fromtimestamp(NOON + 305, timezone.utc).isoformat()}
        b.dispatches["sprocket"] = {"id": "cx_actual_assignment", "status": "sent",
                                    "at": datetime.fromtimestamp(NOON + 400, timezone.utc).isoformat()}
        out = owed_wake.check(home, "bramble", b, now=NOON + 900, policy=POLICY)
        self.assertFalse(wakes("\n".join(out)), out)
        self.assertNotIn("said_at", owed_wake._load(home.joinpath(*owed_wake.IDLE_FILE)))
        out = owed_wake.check(home, "bramble", b, now=NOON + 1200, policy=POLICY)
        self.assertFalse(wakes("\n".join(out)), out)
        self.assertEqual([a for a in b.reads() if "/pulls?" in a["path"]], [])

    def test_a_look_that_finds_nothing_leaves_nothing_to_carry(self):
        home = self.day()
        out = owed_wake.check(home, "bramble", Idle(claimed=BUSY), now=NOON, policy=POLICY)
        self.assertFalse(wakes("\n".join(out)), out)
        self.assertNotIn("said_at", owed_wake._load(home.joinpath(*owed_wake.IDLE_FILE)))

    def test_a_free_worker_after_a_hand_back_gets_its_next_issue_at_the_next_check(self):
        home = self.day()
        owed_wake._save(home.joinpath(*owed_wake.IDLE_FILE),
                        {"morning": "2026-11-09", "alert_checked": NOON, "idle_checked": NOON})
        claimed = dict(BUSY, **{"claimed: Sprocket": 0})
        b = Idle(claimed=claimed, open_={'"area: Launcher","area: Packaging"': 3})
        b.turns = {"sprocket": {"running": False, "last": datetime.fromtimestamp(NOON + 60, timezone.utc).isoformat()}}
        out = owed_wake.check(home, "bramble", b, now=NOON + 300, policy=POLICY)
        self.assertTrue(wakes("\n".join(out)), out)
        self.assertIn("in the field of sprocket", out[-1])
        self.assertIn("not on the hour", "\n".join(out))

    def test_a_stop_and_a_free_worker_are_both_said(self):
        claimed = dict(BUSY, **{"claimed: Wisp": 0})
        b = Idle(claimed=claimed, open_={'"area: Gamemode","area: Engine","area: In-game"': 181})
        b.turns = {"sprocket": {"running": False, "last": None}}
        out = owed_wake.check(self.day(), "bramble", b, now=NOON, policy=POLICY)
        self.assertTrue(wakes("\n".join(out)), out)
        self.assertIn("sprocket hold an active issue", "\n".join(out))
        self.assertIn("in the field of wisp", out[-1])

    def test_every_free_worker_with_work_in_its_field_is_named(self):
        # 9 Nov 2026, 2:00 PM: the line named Rift's field alone, and Wisp got nothing.
        claimed = dict(BUSY, **{"claimed: Rift": 0, "claimed: Wisp": 0})
        b = Idle(claimed=claimed, open_={'"area: Mods","area: Load order"': 2,
                                         '"area: Gamemode","area: Engine","area: In-game"': 181})
        out = owed_wake.check(self.day(), "bramble", b, now=NOON, policy=POLICY)
        self.assertTrue(wakes("\n".join(out)), out)
        self.assertIn("in the field of rift, wisp", out[-1])

    def test_a_thornswood_issue_whose_pull_request_is_in_the_fork_waits(self):
        # 10 Nov 2026: Wisp's #4513 was fixed by fork #148 (merged 5:49 AM), and
        # the check, reading Thornswood's pull requests alone, held Wisp as
        # working it from 9:44 AM while 179 issues were open in its field.
        claimed = dict(BUSY, **{"claimed: Wisp": 1})
        wisp = 100 * (1 + list(claimed).index("claimed: Wisp"))
        b = Idle(claimed=claimed, open_={'"area: Gamemode","area: Engine","area: In-game"': 179})

        def ask(broker, op, args):
            if op == "read" and "/pulls?" in args["path"]:
                b.asked.append((broker, op, args))
                if args["repo"] == POLICY["repos"]["fork"]:
                    return {"body": [{"head": {"ref": f"wisp/{wisp}-created-forms"}, "state": "closed",
                                      "merged_at": "2026-11-10T12:49:58Z", "created_at": "2026-11-10T04:00:00Z"}]}
                return {"body": []}
            if op == "read" and "/search/issues" in args["path"] and args["repo"] == POLICY["repos"]["fork"]:
                b.asked.append((broker, op, args))
                return {"body": {"total_count": 0, "items": []}}
            return b(broker, op, args)
        out = owed_wake.check(self.day(), "bramble", ask, now=NOON, policy=POLICY)
        self.assertTrue(wakes("\n".join(out)), out)
        self.assertIn("in the field of wisp", out[-1])

    def test_a_claim_the_worker_moved_on_from_is_parked_and_the_worker_is_free(self):
        # 10 Nov 2026: Rift's #4511 (last changed 2:26 AM UTC, waiting on game
        # files nobody had read) held Rift as busy while it opened pull
        # requests for #4509 and #4534, so from 10:33 AM Mountain it got nothing new.
        claimed = dict(BUSY, **{"claimed: Rift": 1})
        rift = 100 * (1 + list(claimed).index("claimed: Rift"))
        pulls = [{"head": {"ref": "rift/4534-current-revision"}, "state": "closed",
                  "merged_at": "2026-11-10T17:33:31Z", "created_at": "2026-11-10T17:08:57Z"}]
        changed = {"at": "2026-11-10T02:26:14Z"}
        b = Idle(claimed=claimed, open_={'"area: Mods","area: Load order"': 61}, pulls=pulls)

        def ask(broker, op, args):
            r = b(broker, op, args)
            if op == "read" and "/search/issues" in args["path"]:
                for i in r["body"].get("items") or []:
                    if {"name": "claimed: Rift"} in i.get("labels", []):
                        i["updated_at"] = changed["at"]
            return r
        out = owed_wake.check(self.day(), "bramble", ask, now=NOON, policy=POLICY)
        self.assertTrue(wakes("\n".join(out)), out)
        self.assertIn(f"rift #{rift}", "\n".join(out))
        self.assertIn("take the claim off", "\n".join(out))
        self.assertIn("in the field of rift", out[-1])
        # Claimed after its last pull request: that is the issue it is on now.
        changed["at"] = "2026-11-10T17:54:06Z"
        out = owed_wake.check(self.day(), "bramble", ask, now=NOON, policy=POLICY)
        self.assertFalse(wakes("\n".join(out)), out)
        self.assertIn("every worker is on an active issue", out[-2])

    def test_a_merged_fix_past_the_first_page_of_pull_requests_still_counts(self):
        # 12 Nov 2026: Echo's #4330, #4333 and #4327 had fixes merged on 9 Nov,
        # waiting for the main Ship, but the look read only the 100 most
        # recently updated pull requests and called them parked.
        claimed = dict(BUSY, **{"claimed: Echo": 1})
        echo = 100 * (1 + list(claimed).index("claimed: Echo"))
        newer = [{"head": {"ref": f"magpie/{5000 + i}-x"}, "state": "closed", "merged_at": "2026-11-11T10:00:00Z",
                  "created_at": "2026-11-11T09:00:00Z", "updated_at": "2026-11-11T10:00:00Z"} for i in range(99)]
        newer.append({"head": {"ref": "echo/5800-later"}, "state": "open", "created_at": "2026-11-11T08:00:00Z",
                      "updated_at": "2026-11-11T08:00:00Z"})
        older = [{"head": {"ref": f"echo/{echo}-age-check"}, "state": "closed", "merged_at": "2026-11-09T13:35:00Z",
                  "created_at": "2026-11-09T12:00:00Z", "updated_at": "2026-11-09T13:35:00Z"}]
        b = Idle(claimed=claimed, open_={'"area: Website","area: Discord","area: Voice"': 4})
        pages = []

        def ask(broker, op, args):
            if op == "read" and "/pulls?" in args["path"]:
                b.asked.append((broker, op, args))
                if args["repo"] == POLICY["repos"]["fork"]:
                    return {"body": []}
                page = int(args["path"].rsplit("page=", 1)[1])
                pages.append(page)
                return {"body": {1: newer, 2: older}.get(page, [])}
            r = b(broker, op, args)
            if op == "read" and "/search/issues" in args["path"]:
                for i in r["body"].get("items") or []:
                    if {"name": "claimed: Echo"} in i.get("labels", []):
                        i["updated_at"], i["created_at"] = "2026-11-09T13:35:36Z", "2026-10-30T04:47:01Z"
            return r
        out = owed_wake.check(self.day(), "bramble", ask, now=NOON, policy=POLICY)
        self.assertEqual(pages, [1, 2])
        # Its claim waits on the Ship: not parked, so no "take the claim off".
        self.assertNotIn(f"echo #{echo}", "\n".join(out))
        self.assertNotIn("take the claim off", "\n".join(out))
        self.assertIn("in the field of echo", out[-1])

    def test_a_free_worker_look_sends_few_searches(self):
        # 10 Nov 2026: one search per worker's claims and one per free worker's
        # field, after the alert look's three, passed GitHub's secondary rate
        # limit at every hourly look from 11:59 AM (a 403 on the tenth search
        # in seven seconds), so no worker was given an issue from 12:27 PM.
        claimed = {f"claimed: {n}": 0 for n in ("Rift", "Sprocket", "Echo", "Magpie", "Wisp")}
        b = Idle(claimed=claimed, open_={'"area: Mods","area: Load order"': 61,
                                         '"area: Gamemode","area: Engine","area: In-game"': 179,
                                         '"area: Website","area: Discord","area: Voice"': 4})
        out = owed_wake.check(self.day(), "bramble", b, now=NOON, policy=POLICY)
        self.assertTrue(wakes("\n".join(out)), out)
        self.assertIn("in the field of rift, echo, wisp", out[-1])
        self.assertNotIn("past the first 100", out[-1], "each field is filtered before its result limit")
        self.assertIn("pick for each free worker", out[-1])
        searches = [a for a in b.reads() if "/search/" in a["path"]]
        self.assertLessEqual(len(searches), 3, [urllib_q(a) for a in searches])
        self.assertEqual(sum(op == "board" for _, op, _ in b.asked), 1)

    def test_an_owed_wake_runs_the_free_worker_look_too(self):
        # 12 Nov 2026: a wake was owed nearly all evening (GitHub's wakes
        # turned away while another sweep ran). The check returned before the
        # look, no look ran from 7:32 PM Mountain on, and Rift, Sprocket and
        # Echo sat with no issue from 9:15 PM.
        claimed = dict(BUSY, **{"claimed: Sprocket": 0})
        b = Idle(claimed=claimed, open_={'"area: Launcher","area: Packaging"': 3})
        due = {"owed": True, "due": True, "since": "t", "refused": 7, "reason": "another sweep is running"}

        def owed(broker, op, args):
            return due if op == "wake_due" else b(broker, op, args)
        out = owed_wake.check(self.day(), "bramble", owed, now=NOON, policy=POLICY)
        self.assertTrue(wakes("\n".join(out)), out)
        self.assertIn("turned away", out[1])
        self.assertIn("in the field of sprocket", out[-1])
        # With every worker busy the owed wake still wakes, with its own line only.
        b2 = Idle(claimed=BUSY)

        def owed2(broker, op, args):
            return due if op == "wake_due" else b2(broker, op, args)
        out = owed_wake.check(self.day(), "bramble", owed2, now=NOON, policy=POLICY)
        self.assertTrue(wakes("\n".join(out)), out)
        self.assertEqual(len(out), 2, out)

    def test_an_owed_wake_comes_first(self):
        due = {"owed": True, "due": True, "since": "t", "refused": 1, "reason": "r"}
        out = owed_wake.check(self.home(), "bramble", Broker(due), now=AFTER_SEVEN, policy=POLICY)
        self.assertTrue(wakes("\n".join(out)))
        self.assertIn("turned away", out[1], "first after the work hours line")

    def test_a_worker_that_is_off_gets_no_look_and_is_looked_at_as_soon_as_it_is_on(self):
        # Patrick, 22 Dec 2026: five Bots off until noon the next day.
        five = ("rift", "sprocket", "echo", "magpie", "wisp")

        def turn(off=""):
            return {"running": False, "waiting": False, "last": None, "sweep_done": None, "off": off}
        home, b = self.home(), Idle(open_={'"area: Launcher"': 1})
        b.turns = {"bramble": turn(), **{w: turn(f"{w.capitalize()} is off until 12:00 PM Mountain") for w in five}}
        owed_wake.check(home, "bramble", b, now=AFTER_SEVEN, policy=POLICY)  # the morning sweep
        out = self.look(home, b, AFTER_SEVEN + 600)
        self.assertEqual(out[-1], owed_wake.SLEEP, out)
        self.assertEqual([a for _, op, a in b.asked if op == "board"], [], "no board read for a worker that is off")
        b.turns = {w: turn() for w in ("bramble", *five)}
        out = self.look(home, b, AFTER_SEVEN + 1500)  # well inside the hour
        self.assertNotEqual(out[-1], owed_wake.SLEEP, out)
        self.assertNotIn("is off", "\n".join(out))

    def test_a_wake_says_who_is_off_and_that_they_get_no_work(self):
        b = Idle()
        b.turns = {"rift": {"off": "Rift is off until 12:00 PM Mountain on Wednesday 23 December"}}
        out = owed_wake.check(self.home(), "bramble", b, now=AFTER_SEVEN, policy=POLICY)
        self.assertNotEqual(out[-1], owed_wake.SLEEP)
        self.assertIn("Rift is off until 12:00 PM Mountain on Wednesday 23 December. Patrick turned them off", out[1])

    def test_every_wake_says_the_work_hours_first(self):
        # 12 Nov 2026: twice at night a sweep whose wake had no free worker
        # lines told Patrick the lanes' audits were not paused, while they were.
        due = {"owed": True, "due": True, "since": "t", "refused": 1, "reason": "r"}
        night = AFTER_SEVEN + 17 * 3600  # 12:30 AM
        paused = dict(POLICY, work={"hours": [7, 24], "lanes_audit_overnight": False})
        out = owed_wake.check(self.home(), "bramble", Broker(due), now=night, policy=paused)
        self.assertIn("It is 12:30 AM Mountain. The Grok lanes' audits are paused", out[0])
        lanes = dict(POLICY, work={"hours": [7, 24], "lanes_audit_overnight": True})
        out = owed_wake.check(self.home(), "bramble", Broker(due), now=night, policy=lanes)
        self.assertIn("only from 7 AM to midnight Mountain", out[0])
        self.assertNotIn("paused", out[0])
        asleep = owed_wake.check(self.home(), "bramble", Broker({"owed": False}), now=night, policy=lanes)
        self.assertFalse(wakes("\n".join(asleep)))
        self.assertNotIn("Mountain. The workers", asleep[0], "a check that sleeps adds nothing")


class OwedReviews(unittest.TestCase):
    """A weekly review the fleet queue turned away (brokers.OWED_REVIEWS_DIR) is made due again, once, when the
    queue has room. 27 Dec 2026: both were turned away for disk space and lost for the week."""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.made = []
        self.room = {"room": True, "why_not": ""}
        self.jobs()

    def jobs(self, **change):
        path = self.home.joinpath(*owed_wake.JOBS_FILE)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"jobs": [
            {"id": f"id{i}", "name": n, "enabled": True, "state": "scheduled", **change}
            for i, n in enumerate(owed_wake.REVIEWS)]}), encoding="utf-8")

    def owe(self, i, since):
        path = self.debt(i)
        owed_wake._save(path, {"since": since, "at": since, "reason": "24 GB free on /srv/tw; the floor is 25 GB"})
        return path

    def debt(self, i):
        return self.home.joinpath(*owed_wake.OWED_REVIEWS_DIR, owed_wake.REVIEWS[i] + ".json")

    def ask(self, broker, op, args):
        self.assertEqual((broker, op, args), ("policy", "turn_room", {"bot": "bramble", "sweep": False}))
        return self.room

    def run_one(self, why=None):
        def due(home, job, note):
            self.made.append((job, note))
            return why
        return owed_wake.run_owed_review(self.home, "bramble", self.ask, NOON, make_due=due)

    def test_with_nothing_owed_nothing_is_asked(self):
        self.ask = None
        self.assertIsNone(self.run_one())

    def test_the_one_owed_longest_goes_first_each_once(self):
        self.owe(1, "2026-11-08T16:53:00+00:00")
        self.owe(0, "2026-11-08T15:37:00+00:00")
        self.assertIn("tw-weekly-board-review, turned away on 8 Nov at 8:37 AM Mountain, is due now", self.run_one())
        self.assertIn("tw-weekly-project-review", self.run_one())
        self.assertIsNone(self.run_one(), "each is made due once")
        self.assertEqual([j for j, _ in self.made], ["id0", "id1"])
        self.assertIn("due on 8 Nov at 8:37 AM Mountain and the fleet queue turned it away (24 GB free", self.made[0][1])

    def test_with_no_room_or_a_refusal_it_stays_owed(self):
        self.owe(0, "2026-11-08T15:37:00+00:00")
        self.room = {"room": False, "why_not": "24 GB free"}
        self.assertIn("no room yet: 24 GB free", self.run_one())
        self.assertEqual(self.made, [])
        self.room = {"room": True}
        self.assertIn("could not be made due (gone)", self.run_one(why="gone"))
        self.assertNotIn("made_due", owed_wake._load(self.debt(0)))

        def fails(home, job, note):
            raise ValueError("Cannot run")
        with self.assertRaises(ValueError):
            owed_wake.run_owed_review(self.home, "bramble", self.ask, NOON, make_due=fails)
        self.assertNotIn("made_due", owed_wake._load(self.debt(0)))
        self.assertIn("is due now", self.run_one())

    def test_a_job_patrick_paused_or_removed_is_not_run(self):
        for change in ({"enabled": False}, {"state": "paused"}, {"name": "other"}):
            with self.subTest(change=change):
                self.jobs(**change)
                path = self.owe(0, "2026-11-08T15:37:00+00:00")
                self.assertIn("so it is not run", self.run_one())
                self.assertEqual(self.made, [])
                self.assertFalse(path.exists())

    def test_a_turn_let_through_while_it_is_made_due_leaves_no_debt(self):
        path = self.owe(0, "2026-11-08T15:37:00+00:00")
        owed_wake.run_owed_review(self.home, "bramble", self.ask, NOON, make_due=lambda *a: path.unlink())
        self.assertFalse(path.exists())


class FailedReviews(unittest.TestCase):
    """TWHermesAgents #181: on 15 Nov 2026 the board review fired at 8:37 AM
    Mountain while the Claude limit was spent and ended "Your request was not
    processed". Bramble has no cronjob tool and the guard keeps its file tools
    out of Hermes's home, so what Hermes recorded could be read only on the VM
    (Thornswood-Ops #336). The alert look reads it and tells Bramble."""

    ERROR = ("RuntimeError: Anthropic rate-limited every one of 3 attempts, and every fallback was "
             "unavailable. Limit resets at 9:00 AM.")

    def home(self, board=None, project=None):
        home = Path(tempfile.mkdtemp())
        owed_wake._save(home.joinpath(*owed_wake.IDLE_FILE), {"morning": "2026-11-09", "alert_checked": NOON})
        self.write(home, board, project)
        return home

    def write(self, home, board=None, project=None):
        """Hermes's jobs.json for the profile (cron/jobs.py: {"jobs": [...]}), with
        tw-owed-wake beside the two reviews."""
        def job(name, at, error):
            return {"id": name[-6:], "name": name, "last_run_at": at, "last_status": "error" if error else "ok",
                    "last_error": error}
        jobs = [{"id": "owed01", "name": "tw-owed-wake", "last_run_at": "2026-11-09T12:25:00-07:00",
                 "last_status": "error", "last_error": "not a review"},
                job(owed_wake.REVIEWS[0], *(board or ("2026-11-08T08:37:02-07:00", None))),
                job(owed_wake.REVIEWS[1], *(project or ("2026-11-08T09:53:01-07:00", None)))]
        path = home.joinpath(*owed_wake.JOBS_FILE)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"jobs": jobs, "updated_at": "x"}), encoding="utf-8")

    def check(self, home, ask, now):
        return owed_wake.check(home, "bramble", ask, now=now, policy=POLICY)

    def test_the_names_are_the_jobs_apply_makes(self):
        sys.path.insert(0, str(REPO / "scripts"))
        import apply
        self.assertEqual(tuple(j["name"] for j in apply.REVIEW_JOBS), owed_wake.REVIEWS)

    def test_a_failed_run_wakes_bramble_once_with_hermes_own_line(self):
        home = self.home(board=("2026-11-09T08:37:02-07:00", self.ERROR))
        b = Idle(claimed=BUSY)
        out = self.check(home, b, NOON + owed_wake.ALERT_EVERY)
        self.assertTrue(wakes("\n".join(out)), out)
        said = "\n".join(out)
        self.assertIn("tw-weekly-board-review ran on 9 Nov at 8:37 AM Mountain and did not do its work", said)
        self.assertIn(self.ERROR, said)
        self.assertIn("Thornswood-Ops", said)
        self.assertNotIn("tw-weekly-project-review", said, "its last run was fine")
        self.assertNotIn("not a review", said, "only the two reviews are read")
        self.assertEqual(sum(self.ERROR in l for l in out), 1, "said once in this wake")
        # The next alert look finds nothing new: no turn for it alone.
        out = self.check(home, b, NOON + 2 * owed_wake.ALERT_EVERY)
        self.assertFalse(wakes("\n".join(out)), out)

    def test_it_rides_every_wake_until_a_sweep_after_it_ran_to_its_end(self):
        home = self.home(board=("2026-11-09T08:37:02-07:00", self.ERROR))
        b = Idle(claimed=BUSY)
        said_at = NOON + owed_wake.ALERT_EVERY
        self.assertTrue(wakes("\n".join(self.check(home, b, said_at))))
        # That sweep was turned away, or its turn failed: a later wake carries it.
        due = {"owed": True, "due": True, "since": "t", "refused": 1, "reason": "the fleet is busy"}

        def owed(broker, op, args):
            return due if op == "wake_due" else b(broker, op, args)
        out = self.check(home, owed, said_at + 300)
        self.assertTrue(wakes("\n".join(out)), out)
        self.assertIn(self.ERROR, "\n".join(out))
        # A sweep that started before it was said does not count.
        b.turns = {"bramble": {"sweep_done": datetime.fromtimestamp(said_at - 60, timezone.utc).isoformat()}}
        self.assertIn(self.ERROR, "\n".join(self.check(home, owed, said_at + 600)))
        # One admitted after it ran to its end: it is not said again.
        b.turns = {"bramble": {"sweep_done": datetime.fromtimestamp(said_at + 700, timezone.utc).isoformat()}}
        out = self.check(home, owed, said_at + 800)
        self.assertTrue(wakes("\n".join(out)), out)
        self.assertNotIn(self.ERROR, "\n".join(out))
        self.assertTrue(owed_wake._load(home.joinpath(*owed_wake.IDLE_FILE))["reviews"]
                        [f"{owed_wake.REVIEWS[0]}@2026-11-09T08:37:02-07:00"]["carried"])
        self.assertNotIn(self.ERROR, "\n".join(self.check(home, b, said_at + 4 * owed_wake.ALERT_EVERY)))

    def test_a_new_failed_run_of_the_same_job_is_said_again(self):
        home = self.home(board=("2026-11-09T08:37:02-07:00", self.ERROR))
        b = Idle(claimed=BUSY)
        self.assertTrue(wakes("\n".join(self.check(home, b, NOON + owed_wake.ALERT_EVERY))))
        self.write(home, board=("2026-11-16T08:37:02-07:00", "RuntimeError: another cause"))
        out = self.check(home, b, NOON + 2 * owed_wake.ALERT_EVERY)
        self.assertTrue(wakes("\n".join(out)), out)
        self.assertIn("another cause", "\n".join(out))
        self.assertNotIn(self.ERROR, "\n".join(out), "Hermes no longer holds the first one")

    def test_no_room_keeps_it_for_the_look_that_has_room(self):
        home = self.home(project=("2026-11-09T09:53:01-07:00", self.ERROR))
        out = self.check(home, Idle(room=False, claimed=BUSY), NOON + owed_wake.ALERT_EVERY)
        self.assertFalse(wakes("\n".join(out)), out)
        out = self.check(home, Idle(claimed=BUSY), NOON + owed_wake.ALERT_EVERY + 300)
        self.assertTrue(wakes("\n".join(out)), out)
        self.assertIn("tw-weekly-project-review ran on 9 Nov at 9:53 AM Mountain", "\n".join(out))

    def test_a_long_error_is_cut_and_a_missing_or_broken_file_says_nothing(self):
        home = self.home(board=("2026-11-09T08:37:02-07:00", "x" * 5000))
        out = self.check(home, Idle(claimed=BUSY), NOON + owed_wake.ALERT_EVERY)
        line = next(l for l in out if "tw-weekly-board-review" in l)
        self.assertIn("x" * (owed_wake.ERROR_CHARS - 3) + "...", line)
        self.assertNotIn("x" * owed_wake.ERROR_CHARS, line)
        for broken in (None, "{not json"):
            home = self.home()
            path = home.joinpath(*owed_wake.JOBS_FILE)
            if broken is None:
                path.unlink()
            else:
                path.write_text(broken, encoding="utf-8")
            out = self.check(home, Idle(claimed=BUSY), NOON + owed_wake.ALERT_EVERY)
            self.assertFalse(wakes("\n".join(out)), out)


def urllib_q(args):
    import urllib.parse
    return urllib.parse.parse_qs(urllib.parse.urlsplit(args["path"]).query)["q"][0]


class Script(unittest.TestCase):
    """The script as Hermes runs it: from <profile>/scripts/, with the guard
    in <profile>/plugins/. Hermes runs the agent on a failed script, so it
    must never fail."""

    def profile(self, with_guard=True):
        pdir = Path(tempfile.mkdtemp())
        (pdir / "scripts").mkdir()
        shutil.copy(REPO / "deploy" / "hermes-scripts" / "tw-owed-wake.py", pdir / "scripts")
        if with_guard:
            shutil.copytree(REPO / "src" / "thornswood_guard", pdir / "plugins" / "thornswood_guard",
                            ignore=shutil.ignore_patterns("__pycache__"))
            # The brokers' sockets point into this profile, where none
            # listens: on the VM the real tw-policy answers at its own path
            # (3 Nov: "no wake is owed" where "did not answer" was meant).
            pol = pdir / "plugins" / "thornswood_guard" / "policy.json"
            data = json.loads(pol.read_text(encoding="utf-8"))
            for name, sock in data["brokers"]["sockets"].items():
                sock["path"] = str(pdir / "no-broker" / f"{name}.sock")
            pol.write_text(json.dumps(data), encoding="utf-8")
        return pdir

    def run_script(self, pdir):
        return subprocess.run([sys.executable, "-I", str(pdir / "scripts" / "tw-owed-wake.py")],
                              capture_output=True, text=True, timeout=60, cwd=str(pdir))

    @unittest.skipUnless(sys.platform.startswith("linux"), "the brokers' Unix sockets are the VM's")
    def test_with_no_broker_socket_it_sleeps_and_exits_0(self):
        r = self.run_script(self.profile())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(wakes(r.stdout), r.stdout)
        self.assertIn("did not answer", r.stdout)

    @unittest.skipUnless(sys.platform.startswith("linux"), "the brokers' Unix sockets are the VM's")
    def test_a_cleanup_that_fails_is_kept_where_somebody_can_read_it(self):
        # Hermes drops what a check that wakes nobody printed (27 Dec 2026).
        pdir = self.profile()
        con = sqlite3.connect(pdir / "state.db")
        con.execute("CREATE TABLE sessions (id TEXT, source TEXT, started_at REAL)")
        con.execute("CREATE TABLE messages (session_id TEXT)")
        con.execute("INSERT INTO sessions VALUES ('a', 'cron', ?)", (time.time() - 30 * 86400,))
        con.commit()
        con.close()
        for times in (1, 2):
            r = self.run_script(pdir)  # with no Hermes to import, so nothing can be deleted
            self.assertFalse(wakes(r.stdout), r.stdout)
            notes = json.loads(pdir.joinpath(*owed_wake.NOTES_FILE).read_text(encoding="utf-8"))["notes"]
            self.assertEqual([n["times"] for n in notes], [times])
            self.assertIn("no sweep record was deleted (ModuleNotFoundError", notes[0]["said"])

    def test_with_no_guard_it_sleeps_and_exits_0(self):
        r = self.run_script(self.profile(with_guard=False))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(wakes(r.stdout), r.stdout)
        self.assertIn("could not load the guard", r.stdout)

    def test_a_policy_that_will_not_load_sleeps_and_exits_0(self):
        pdir = self.profile()
        (pdir / "plugins" / "thornswood_guard" / "policy.json").write_text("{", encoding="utf-8")
        r = self.run_script(pdir)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(wakes(r.stdout), r.stdout)
        self.assertIn("could not run", r.stdout)


if __name__ == "__main__":
    unittest.main()

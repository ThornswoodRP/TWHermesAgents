"""An assignment the connector could only call uncertain is settled from how that Bot's own Hermes ended the turn.

23 Dec 2026, 12:12 PM Mountain: Sprocket sat idle beside its own pull request. The connector watches a turn for
15 minutes and then says "uncertain", and nothing read how the turn ended after that, so "uncertain" was the
last word on 237 assignments since 9 Nov. Hermes had ended 155 of them as completed. Four of Sprocket's, from
10 to 12 Nov, named their issue by its number alone, and while they stood Bramble could give it only new issues
(TWHermesAgents #347).

Checks:
- the core hands the connector its own messages left uncertain, with how each begins, and none it has settled;
- hermes_took: a turn that ended with work in it is confirmed, one that ended before anything ran is failed, one
  still running is not known yet, one Hermes has nothing on is uncertain; a turn from before Hermes kept
  admissions is read from the chat; an assignment sent with older closing words is still found;
- the connector settles each on a thread of its own, reads a running one again a minute later, and calls one
  uncertain for good only an hour after it was left;
- a settled assignment is no longer held against its Bot by the owed-wake check, sent or dead.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

from decisions_helpers import World
from test_decisions_chat import flags, seat
from test_owed_wake import POLICY
from thornswood_decisions import connector, own_connector
from thornswood_decisions.bots import BotRoute
from thornswood_decisions.chat import SETTLED, Chat
from thornswood_decisions.feeds import Feeds
from thornswood_decisions.store import CoreError
from thornswood_guard import owed_wake

NO_SIGN_IN = {"failed": True, "error": "No Anthropic credentials found", "messages": []}
STOPPED = {"interrupted": True, "final_response": "Operation interrupted", "messages": [{"role": "tool", "content": "x"}]}
DONE = {"final_response": "Handed back.", "messages": [{"role": "assistant", "content": "Handed back."}]}


def bot_store(home: Path, bot: str) -> sqlite3.Connection:
    path = home / "profiles" / bot / "state.db"
    path.parent.mkdir(parents=True)
    con = sqlite3.connect(path)
    con.executescript(
        "CREATE TABLE session_admissions (seq INTEGER PRIMARY KEY AUTOINCREMENT, admission_id TEXT, "
        "target_session_id TEXT, payload_json TEXT, status TEXT, outcome TEXT);"
        "CREATE TABLE state_meta (key TEXT PRIMARY KEY, value TEXT);"
        "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, content TEXT, "
        "timestamp REAL);")
    return con


def admit(con, text, status="terminal", outcome="completed", result=DONE):
    n = con.execute("SELECT count(*) FROM session_admissions").fetchone()[0] + 1
    con.execute("INSERT INTO session_admissions(admission_id, target_session_id, payload_json, status, outcome) "
                "VALUES(?,?,?,?,?)", (f"a{n}", "chat", json.dumps({"text": text}), status, outcome))
    if result is not None:
        con.execute("INSERT INTO state_meta VALUES(?,?)",
                    (own_connector.RESULT_PREFIX + f"a{n}", json.dumps({"result": result})))
    con.commit()


class Base(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)
        seat(self.w)
        flags(self.w, "mobile_read", "mobile_chat_write", "connector_effects")
        self.chat = Chat(self.w.store)
        self.tok = Feeds(self.w.store).new_token(self.w.ws, "connector", by="tests")
        self.home = Path(tempfile.mkdtemp())

    def claim(self):
        return self.chat.claim(self.w.ws, self.tok, 7)

    def left(self, task, bot="sprocket", brief="Do it."):
        """An assignment whose turn outlived the connector's watch: (its id, the text the Bot got)."""
        self.w.core.assign_task(self.w.bramble, task, bot, brief)
        [item] = self.claim()["items"]
        self.chat.result(self.w.ws, self.tok, item["id"], "uncertain", "", "no end to the Bot's turn in 15 minutes")
        return item["id"], item["text"]

    def status(self, mid):
        return tuple(self.w.store.db.execute("SELECT status, reason FROM connector_outbox WHERE id = ?", (mid,)).fetchone())

    def connector(self):
        test = self

        class Core:
            def post(self, op, body):
                test.posted.append(body)
                try:
                    return 200, test.chat.result(test.w.ws, test.tok, body["id"], body["outcome"], body["ref"],
                                                 body["reason"], body["settled"])
                except CoreError as e:
                    return e.status, {"error": e.reason}
        self.posted, self.said = [], []
        return connector.Connector(Core(), None, say=self.said.append, hermes_home=self.home)

    def settle(self, conn, at=None):
        t = conn.settle(self.claim()["unsettled"], clock=lambda: at or self.w.clock().timestamp())
        if t is not None:
            t.join(10)


class Settling(Base):
    def test_each_ends_as_its_own_hermes_ended_it(self):
        con = bot_store(self.home, "sprocket")
        want = {}
        for task, status, outcome, result, state in (
                ("5748", "terminal", "completed", DONE, "sent"),
                ("ThornswoodRP/Thornswood#4351", "terminal", "interrupted", STOPPED, "sent"),
                ("ThornswoodRP/Thornswood#4738", "terminal", "failed", NO_SIGN_IN, "dead"),
                ("ThornswoodRP/Thornswood#4832", "started", None, None, "uncertain")):
            mid, text = self.left(task)
            admit(con, text, status, outcome, result)
            want[mid] = state
        # A Bot's Hermes keeps another Bot's assignment out of this one's record.
        conn = self.connector()
        self.settle(conn)
        self.assertEqual({m: self.status(m)[0] for m in want}, want)
        self.assertEqual(len(self.posted), 3, "a turn still running is told to nobody")
        for mid, state in want.items():
            if state != "uncertain":
                self.assertTrue(self.status(mid)[1].startswith(SETTLED))
        [left] = self.claim()["unsettled"]
        self.assertEqual(want[left["id"]], "uncertain")
        # The turn that ran on for hours ends, and the next read says so.
        con.execute("UPDATE session_admissions SET status = 'terminal', outcome = 'completed' WHERE status = 'started'")
        con.execute("INSERT INTO state_meta VALUES(?,?)", (own_connector.RESULT_PREFIX + "a4", json.dumps({"result": DONE})))
        con.commit()
        now = self.w.clock().timestamp()
        self.settle(conn, now + 30)
        self.assertEqual(self.status(left["id"])[0], "uncertain", "not read again within the minute")
        self.settle(conn, now + 5 * 3600)
        self.assertEqual(self.status(left["id"])[0], "sent")
        self.assertEqual(self.claim()["unsettled"], [])

    def test_an_older_closing_paragraph_and_a_chat_from_before_admissions(self):
        con = bot_store(self.home, "sprocket")
        old, text = self.left("5857", brief="Measure the updater.")
        head = text[: text.index("Measure the updater.") + len("Measure the updater.")]
        admit(con, head + "\n\nWork it as the guide says and hand back to Bramble.")
        chat, text = self.left("4409", brief="Read the log.")
        at = self.w.clock().timestamp()
        con.executemany("INSERT INTO messages(session_id, role, content, timestamp) VALUES(?,?,?,?)",
                        [("chat", "user", text, at), ("other", "user", "hi", at), ("chat", "assistant", "On it.", at)])
        unanswered, text = self.left("4950", brief="Read the other log.")
        con.executemany("INSERT INTO messages(session_id, role, content, timestamp) VALUES(?,?,?,?)",
                        [("chat", "user", text, at), ("chat", "user", "next", at), ("chat", "assistant", "yes", at)])
        con.commit()
        self.settle(self.connector())
        self.assertEqual([self.status(m)[0] for m in (old, chat, unanswered)], ["sent", "sent", "uncertain"])

    def test_one_put_into_a_running_turn_is_found_in_the_chat(self):
        """It has no admission of its own. Hermes writes it as a user row between two tool results, bare or in
        its own marker, and two put in one after the other are answered together."""
        con, at = bot_store(self.home, "sprocket"), self.w.clock().timestamp()
        marked = own_connector.STEERED_ROW + " \u2014 a direct message from the user]\n{}\n[/OUT-OF-BAND USER MESSAGE]"
        bare, a = self.left("5748", brief="One.")
        first, b = self.left("5857", brief="Two.")
        second, c = self.left("4409", brief="Three.")
        late, d = self.left("4950", brief="Four.")
        quoted, e = self.left("4951", brief="Five.")
        rows = [("tool", "x", at), ("user", a, at), ("tool", "y", at), ("assistant", "On it.", at),
                ("user", marked.format(b), at), ("user", marked.format(c), at), ("assistant", "Both.", at),
                ("user", "Look at what this Bot was sent: " + e, at), ("assistant", "I see.", at),
                ("user", d, at + 9 * 3600), ("assistant", "That came by another way.", at + 9 * 3600)]
        con.executemany("INSERT INTO messages(session_id, role, content, timestamp) VALUES('chat',?,?,?)", rows)
        con.commit()
        self.settle(self.connector(), at + 10 * 3600)
        self.assertEqual([self.status(m)[0] for m in (bare, first, second)], ["sent"] * 3)
        self.assertEqual([self.status(m) for m in (late, quoted)], [("uncertain", SETTLED + "nothing on this message")] * 2)

    def test_one_hermes_has_nothing_on_is_uncertain_for_good_after_an_hour_and_not_before(self):
        bot_store(self.home, "sprocket")
        mid, _ = self.left("ThornswoodRP/Thornswood#4538")
        conn, now = self.connector(), self.w.clock().timestamp()
        self.settle(conn, now + 60)
        self.assertEqual(self.posted, [], "its turn may still be waiting to go in")
        self.settle(conn, now + connector.RECORD_BY + 61)
        self.assertEqual(self.status(mid), ("uncertain", SETTLED + "nothing on this message"))
        self.assertEqual(self.claim()["unsettled"], [], "and it is not read again")

    def test_a_store_that_cannot_be_read_settles_nothing(self):
        mid, _ = self.left("ThornswoodRP/Thornswood#4538")
        self.settle(self.connector(), self.w.clock().timestamp() + 5 * 3600)
        self.assertEqual((self.posted, self.status(mid)[0]), ([], "uncertain"))

    def test_the_core_settles_only_what_is_uncertain(self):
        self.w.core.assign_task(self.w.bramble, "ThornswoodRP/Thornswood#1", "sprocket", "Do it.")
        [item] = self.claim()["items"]

        def settle(outcome, settled=True):
            return self.chat.result(self.w.ws, self.tok, item["id"], outcome, "hermes", "x", settled)
        for outcome, settled, why in (("confirmed", True, "not_uncertain"), ("not_ready", True, "bad_outcome"),
                                      ("confirmed", "yes", "bad_outcome")):
            with self.assertRaises(CoreError) as e:
                settle(outcome, settled)
            self.assertEqual(e.exception.reason, why)
        self.assertEqual(self.status(item["id"])[0], "leased")

    def test_a_confirmed_answer_counts_as_told(self):
        card = self.w.card()
        self.w.answer(card) if hasattr(self.w, "answer") else self.w.core.answer(
            self.w.patrick(), **self.w.answer_args(card))
        [item] = self.claim()["items"]
        self.chat.result(self.w.ws, self.tok, item["id"], "uncertain", "", "hermes stopped with exit code 1")
        self.assertFalse(self.w.core.states(card["id"])["bot_told"])
        admit(bot_store(self.home, "bramble"), item["text"])
        self.settle(self.connector())
        self.assertTrue(self.w.core.states(card["id"])["bot_told"])


class NoLongerHeld(Base):
    def test_a_settled_assignment_holds_nothing_against_its_bot(self):
        route = BotRoute(self.w.path, "test", clock=self.w.clock)
        self.addCleanup(route.close)

        def ask(broker, op, args):
            return route.queued_for(self.w.bramble, args)
        con, state = bot_store(self.home, "sprocket"), {}
        for task, outcome, result in (("5748", "completed", DONE), ("5857", "failed", NO_SIGN_IN)):
            _, text = self.left(task)
            admit(con, text, "terminal", outcome, result)
        lost, _ = self.left("ThornswoodRP/Thornswood#4538")
        owed_wake._scan_receipts("bramble", ask, state, POLICY, 4)
        self.assertEqual(len(state["review_receipts"]), 3)
        self.settle(self.connector())
        owed_wake._refresh_receipts("bramble", ask, state, POLICY)
        self.assertEqual(set(state["review_receipts"]), {lost})
        fresh = {}
        owed_wake._scan_receipts("bramble", ask, fresh, POLICY, 4)
        self.assertEqual(set(fresh["review_receipts"]), {lost}, "nor when the outcomes are scanned afresh")


if __name__ == "__main__":
    unittest.main()

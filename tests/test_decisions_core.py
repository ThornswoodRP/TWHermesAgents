"""Step 1 of the decision core: cards, answers, receipts, immutability, the event log.

Covers 07's T05 to T08 (same card, revisions, double tap, racing devices),
the authorization half of T24 (a specialist cannot answer as Patrick), T27 to
T29 (one logical delivery, the outboxes) and the crash windows of an answer.
"""

from __future__ import annotations

import sqlite3
import threading
import unittest

from decisions_helpers import OPTIONS, World

from thornswood_decisions.schema import FLAGS
from thornswood_decisions.store import CoreError, Store

REPO = "ThornswoodRP/Thornswood"
SHA = "0123456789abcdef0123456789abcdef01234567"
MAIN_OPTIONS = [
    {"key": "authorize", "label": "Authorize", "consequence": "Bramble starts the main run at this commit."},
    {"key": "not_now", "label": "Not now", "consequence": "Nothing runs; Bramble asks again with a new commit."},
]


def main_card(w, *, link=None, by=None, **kw):
    args = dict(kind="main", title="Main release at 0123456", options=MAIN_OPTIONS, recommendation="authorize",
                scope_of_yes=f"One main run of {REPO} at {SHA}.", links=[("release", link or f"main:{REPO}@{SHA}")])
    args.update(kw)
    return w.card(by=by, **args)


class Flags(unittest.TestCase):
    def test_every_flag_starts_off(self):
        w = World(writes=False)
        self.addCleanup(w.close)
        for f in FLAGS:
            self.assertFalse(w.store.flag(w.ws, f), f)

    def test_with_writes_off_nothing_is_written(self):
        w = World(writes=False)
        self.addCleanup(w.close)
        with self.assertRaises(CoreError) as e:
            w.card()
        self.assertEqual(e.exception.status, 423)
        self.assertEqual(w.store.db.execute("SELECT count(*) FROM decisions").fetchone()[0], 0)

    def test_a_flag_is_per_workspace(self):
        w = World()
        self.addCleanup(w.close)
        real = w.store.ensure_workspace("thornswood", is_test=False, by="tests")
        self.assertTrue(w.store.flag(w.ws, "decision_write"))
        self.assertFalse(w.store.flag(real, "decision_write"))


class Cards(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)

    def test_open_card_is_pending_with_its_hash_and_a_queued_push(self):
        c = self.w.card()
        self.assertEqual((c["status"], c["revision"], c["attention_revision"]), ("pending", 1, 1))
        art = self.w.core.artifact(self.w.patrick(), c["id"])
        self.assertEqual(art["sha256"], c["artifact_sha256"])
        pushes = self.w.store.db.execute("SELECT status FROM push_outbox WHERE decision_id = ?", (c["id"],)).fetchall()
        self.assertEqual([r[0] for r in pushes], ["queued"])

    def test_board_review_never_pushes_and_weekly_only_when_urgent(self):
        b = self.w.card(kind="board_review")
        q = self.w.card(kind="weekly_review")
        u = self.w.card(kind="weekly_review", urgent=True)
        n = {r[0]: r[1] for r in self.w.store.db.execute(
            "SELECT decision_id, count(*) FROM push_outbox GROUP BY decision_id")}
        self.assertNotIn(b["id"], n)
        self.assertNotIn(q["id"], n)
        self.assertEqual(n[u["id"]], 1)

    def test_a_card_that_is_not_main_carries_no_release_link(self):
        with self.assertRaises(CoreError) as e:
            self.w.card(links=[("release", f"main:{REPO}@{SHA}")])
        self.assertEqual(e.exception.reason, "release_link")

    def test_same_source_key_merges(self):
        a = self.w.card(source_key="rift:task-9:which-port")
        b = self.w.card(source_key="rift:task-9:which-port", title="Asked again")
        self.assertEqual(a["id"], b["id"])
        self.assertTrue(b["merged"])
        self.assertEqual(self.w.store.db.execute("SELECT count(*) FROM decisions").fetchone()[0], 1)

    def test_a_card_needs_real_options_and_a_recommendation_among_them(self):
        for bad in (dict(options=OPTIONS[:1]), dict(recommendation="z"),
                    dict(options=[OPTIONS[0], dict(OPTIONS[0])]), dict(scope_of_yes=" ")):
            with self.assertRaises(CoreError, msg=str(bad)):
                self.w.card(**bad)

    def test_who_may_open(self):
        with self.assertRaises(CoreError) as e:
            self.w.card(by=self.w.patrick())
        self.assertEqual(e.exception.status, 403)
        with self.assertRaises(CoreError) as e:
            self.w.card(by=self.w.rift, kind="change", task="t1")
        self.assertEqual(e.exception.reason, "specialist_question_only")
        with self.assertRaises(CoreError) as e:
            self.w.card(by=self.w.rift, task="t1")
        self.assertEqual(e.exception.reason, "not_your_task")
        self.w.core.assign_task(self.w.bramble, "t1", "rift")
        c = self.w.card(by=self.w.rift, task="t1")
        self.assertEqual(c["task"], "t1")

    def test_a_specialist_reads_only_its_own_cards(self):
        mine_task = "t2"
        self.w.core.assign_task(self.w.bramble, mine_task, "rift")
        mine = self.w.card(by=self.w.rift, task=mine_task)
        other = self.w.card()
        self.assertEqual(self.w.core.get_card(self.w.rift, mine["id"])["id"], mine["id"])
        with self.assertRaises(CoreError) as e:
            self.w.core.get_card(self.w.rift, other["id"])
        self.assertEqual(e.exception.status, 404)

    def test_only_explicitly_shared_project_questions_are_visible_to_other_workers(self):
        task = f"{REPO}#9001"
        self.w.core.assign_task(self.w.bramble, task, "rift")
        shared = self.w.card(by=self.w.rift, task=task, shared_project=True, title="Project choice")
        private = self.w.card(by=self.w.rift, task=task, title="Private question")
        release = main_card(self.w)
        echo = self.w.core.auth.ensure_service(self.w.ws, "specialist", "echo")
        self.w.core.answer(self.w.patrick(), **World.answer_args(shared))
        for bot in ("bramble", "echo", "magpie", "rift", "sprocket", "wisp"):
            reader = self.w.core.auth.ensure_service(self.w.ws, "bramble" if bot == "bramble" else "specialist", bot)
            self.assertEqual([c["id"] for c in self.w.core.project_cards(reader, task=task)], [shared["id"]])
        self.assertEqual(self.w.core.project_cards(echo, task=f"{REPO}#9002"), [])
        got = self.w.core.project_cards(echo, decision_id=shared["id"])
        self.assertEqual((got["from"], got["status"], got["answer"]["option_key"]), ("rift", "resolved", "a"))
        self.assertNotIn("receipt", got)
        self.assertNotIn("release_authorized", got)
        for hidden in (private, release):
            with self.assertRaises(CoreError) as e:
                self.w.core.project_cards(echo, decision_id=hidden["id"])
            self.assertEqual(e.exception.status, 404)
        with self.assertRaises(CoreError) as e:
            self.w.core.answer(echo, **World.answer_args(shared))
        self.assertEqual(e.exception.reason, "not_patrick")

    def test_a_worker_can_file_for_an_exact_verified_claim_and_keep_another_task(self):
        first = f"{REPO}#9001"
        second = f"{REPO}#9002"
        with self.assertRaises(CoreError) as e:
            self.w.card(by=self.w.rift, task=first)
        self.assertEqual(e.exception.reason, "not_your_task")
        card = self.w.card(by=self.w.rift, task=first, verified_claim=True)
        self.w.core.assign_task(self.w.bramble, second, "rift", "Continue on the other issue.")
        self.assertEqual((card["from"], card["task"], card["status"]), ("rift", first, "pending"))
        self.assertEqual(self.w.core.get_card(self.w.rift, card["id"])["status"], "pending")
        assignments = self.w.store.db.execute("SELECT task FROM task_assignments").fetchall()
        self.assertEqual([r[0] for r in assignments], [second])

    def test_a_specialist_cannot_merge_into_another_workers_private_source_key(self):
        self.w.core.assign_task(self.w.bramble, "t1", "rift")
        card = self.w.card(by=self.w.rift, task="t1", source_key="private-question")
        echo = self.w.core.auth.ensure_service(self.w.ws, "specialist", "echo")
        self.w.core.assign_task(self.w.bramble, "t2", "echo")
        with self.assertRaises(CoreError) as e:
            self.w.card(by=echo, task="t2", source_key="private-question")
        self.assertEqual(e.exception.status, 404)
        self.assertEqual(self.w.core.get_card(self.w.rift, card["id"])["from"], "rift")

    def test_needs_you_counts_only_pending(self):
        a = self.w.card()
        self.w.card()
        self.w.core.answer(self.w.patrick(), **World.answer_args(a))
        self.assertEqual(len(self.w.core.needs_you(self.w.patrick())), 1)


class Answers(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)
        self.c = self.w.card()

    def test_answer_gives_a_receipt_and_tells_the_requester(self):
        r = self.w.core.answer(self.w.patrick(device=self.w.device()), **World.answer_args(self.c))
        self.assertEqual(r["option_key"], "a")
        card = self.w.core.get_card(self.w.patrick(), self.c["id"])
        self.assertEqual(card["status"], "resolved")
        self.assertEqual(card["receipt"]["response_id"], r["response_id"])
        cx = self.w.store.db.execute("SELECT target, status, idempotency_key FROM connector_outbox").fetchall()
        self.assertEqual([tuple(x) for x in cx], [("bramble", "queued", f"answer:{r['response_id']}")])
        push = self.w.store.db.execute("SELECT status, reason FROM push_outbox").fetchone()
        self.assertEqual(tuple(push), ("cancelled", "answered"))

    def test_t07_double_tap_same_key_same_receipt(self):
        args = World.answer_args(self.c)
        r1 = self.w.core.answer(self.w.patrick(), **args)
        r2 = self.w.core.answer(self.w.patrick(), **args)
        self.assertEqual(r1["response_id"], r2["response_id"])
        self.assertTrue(r2["replayed"])
        self.assertEqual(self.w.store.db.execute("SELECT count(*) FROM responses").fetchone()[0], 1)
        self.assertEqual(self.w.store.db.execute("SELECT count(*) FROM connector_outbox").fetchone()[0], 1)

    def test_same_key_changed_body_is_refused(self):
        self.w.core.answer(self.w.patrick(), **World.answer_args(self.c))
        with self.assertRaises(CoreError) as e:
            self.w.core.answer(self.w.patrick(), **World.answer_args(self.c, option="b"))
        self.assertEqual((e.exception.status, e.exception.reason), (409, "key_reused"))

    def test_t06_a_stale_revision_is_refused_and_approves_nothing(self):
        old = dict(self.c)
        new = self.w.core.revise_card(self.w.bramble, self.c["id"], expected_revision=1, title="Pick one, again",
                                      body="The evidence changed.", options=OPTIONS, recommendation="b",
                                      scope_of_yes="Only this one change.")
        self.assertEqual((new["revision"], new["attention_revision"]), (2, 2))
        with self.assertRaises(CoreError) as e:
            self.w.core.answer(self.w.patrick(), **World.answer_args(old))
        self.assertEqual((e.exception.status, e.exception.reason), (409, "stale_revision"))
        self.assertEqual(e.exception.detail["revision"], 2)
        self.assertEqual(self.w.store.db.execute("SELECT count(*) FROM responses").fetchone()[0], 0)
        r = self.w.core.answer(self.w.patrick(), **World.answer_args(new, key="key-00000002"))
        self.assertEqual(r["revision"], 2)

    def test_a_revision_that_changes_nothing_is_not_a_new_one(self):
        """2 Nov: two overlapping Bramble sweeps revised #5458's card to revision
        3 in three minutes. The same words again leave the shown revision
        answerable."""
        same = self.w.core.revise_card(self.w.bramble, self.c["id"], expected_revision=1, title="Pick one",
                                       body="What is wrong, what was measured, each option.", options=OPTIONS,
                                       recommendation="a", scope_of_yes="Only this one change.")
        self.assertTrue(same["unchanged"])
        self.assertEqual((same["revision"], same["attention_revision"]), (1, 1))
        events = self.w.store.db.execute("SELECT count(*) FROM events WHERE kind = 'decision.revised'").fetchone()[0]
        self.assertEqual(events, 0)
        pushes = self.w.store.db.execute("SELECT status FROM push_outbox").fetchall()
        self.assertEqual([r[0] for r in pushes], ["queued"], "the shown revision's push stands")
        self.assertEqual(self.w.core.answer(self.w.patrick(), **World.answer_args(self.c))["revision"], 1)

    def test_any_changed_part_is_a_new_revision(self):
        base = dict(title="Pick one", body="What is wrong, what was measured, each option.", options=OPTIONS,
                    recommendation="a", scope_of_yes="Only this one change.")
        changed = [dict(base, title="Pick one, again"), dict(base, body="New evidence."),
                   dict(base, recommendation="b"), dict(base, scope_of_yes="Only this, and the test."),
                   dict(base, options=[dict(o, label=o["label"] + "!") for o in OPTIONS]),
                   dict(base, options=list(reversed(OPTIONS)))]
        rev = 1
        for kw in changed:
            out = self.w.core.revise_card(self.w.bramble, self.c["id"], expected_revision=rev, **kw)
            self.assertNotIn("unchanged", out, kw)
            self.assertEqual(out["revision"], rev + 1, kw)
            rev = out["revision"]
            out = self.w.core.revise_card(self.w.bramble, self.c["id"], expected_revision=rev, **base)
            rev = out["revision"]

    def test_a_wrong_hash_is_refused(self):
        args = World.answer_args(self.c)
        args["artifact_sha256"] = "f" * 64
        with self.assertRaises(CoreError) as e:
            self.w.core.answer(self.w.patrick(), **args)
        self.assertEqual(e.exception.reason, "stale_revision")

    def test_revising_cancels_the_old_push_and_queues_one_for_the_new_revision(self):
        self.w.core.revise_card(self.w.bramble, self.c["id"], expected_revision=1, title="t", body="b2",
                                options=OPTIONS, recommendation="a", scope_of_yes="s")
        rows = self.w.store.db.execute("SELECT attention_revision, status FROM push_outbox ORDER BY attention_revision")
        self.assertEqual([tuple(r) for r in rows], [(1, "cancelled"), (2, "queued")])

    def test_t08_racing_devices_one_answer_one_receipt(self):
        cores = [self.w.other() for _ in range(6)]
        devices = [self.w.device(label=f"device {i}") for i in range(len(cores))]
        barrier = threading.Barrier(len(cores))
        results, errors = [], []

        def tap(i, core):
            barrier.wait()
            try:
                results.append(core.answer(self.w.patrick(device=devices[i]),
                                           **World.answer_args(self.c, option="ab"[i % 2], key=f"device-{i:04d}")))
            except CoreError as exc:
                errors.append(exc)

        threads = [threading.Thread(target=tap, args=(i, c)) for i, c in enumerate(cores)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), len(cores) - 1)
        winner = results[0]["response_id"]
        for exc in errors:
            self.assertEqual(exc.reason, "already_answered")
            self.assertEqual(exc.detail["receipt"]["response_id"], winner)
        self.assertEqual(self.w.store.db.execute("SELECT count(*) FROM responses").fetchone()[0], 1)
        self.assertEqual(self.w.store.db.execute("SELECT count(*) FROM connector_outbox").fetchone()[0], 1)
        self.assertTrue(self.w.store.verify_events()[0])

    def test_t08_racing_same_key_from_two_handlers_one_receipt(self):
        cores = [self.w.other() for _ in range(4)]
        barrier = threading.Barrier(len(cores))
        results = []

        def tap(core):
            barrier.wait()
            results.append(core.answer(self.w.patrick(), **World.answer_args(self.c)))

        threads = [threading.Thread(target=tap, args=(c,)) for c in cores]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len({r["response_id"] for r in results}), 1)
        self.assertEqual(sum(1 for r in results if not r.get("replayed")), 1)

    def test_t24_only_patrick_answers(self):
        for who in (self.w.bramble, self.w.rift):
            with self.assertRaises(CoreError) as e:
                self.w.core.answer(who, **World.answer_args(self.c))
            self.assertEqual(e.exception.status, 403)

    def test_another_workspace_cannot_see_or_answer(self):
        w2 = self.w.store.ensure_workspace("test-2", is_test=True, by="tests")
        self.w.store.set_flag(w2, "decision_write", True, by="tests")
        pid = self.w.core.auth.ensure_patrick(w2)
        from thornswood_decisions.auth import Principal
        stranger = Principal(pid, w2, "patrick", fresh=True)
        with self.assertRaises(CoreError) as e:
            self.w.core.answer(stranger, **World.answer_args(self.c))
        self.assertEqual(e.exception.status, 404)

    def test_expired_card_refuses_and_sweeps(self):
        self.w.clock.advance(days=4)
        with self.assertRaises(CoreError) as e:
            self.w.core.answer(self.w.patrick(), **World.answer_args(self.c))
        self.assertEqual(e.exception.status, 410)
        self.assertEqual(self.w.core.expire_due(self.w.ws), 1)
        self.assertEqual(self.w.core.get_card(self.w.patrick(), self.c["id"])["status"], "expired")

    def test_high_risk_needs_a_fresh_sign_in(self):
        c = self.w.card(risk="high")
        with self.assertRaises(CoreError) as e:
            self.w.core.answer(self.w.patrick(fresh=False), **World.answer_args(c))
        self.assertEqual(e.exception.reason, "sign_in_again")
        self.w.core.answer(self.w.patrick(fresh=True), **World.answer_args(c))

    def test_superseded_card_points_to_its_replacement(self):
        new = self.w.card(title="Replacement")
        self.w.core.close_card(self.w.bramble, self.c["id"], status="superseded", reason="new evidence",
                               superseded_by=new["id"])
        with self.assertRaises(CoreError) as e:
            self.w.core.answer(self.w.patrick(), **World.answer_args(self.c))
        self.assertEqual(e.exception.detail["superseded_by"], new["id"])

    def test_four_states_stay_apart(self):
        r = self.w.core.answer(self.w.patrick(), **World.answer_args(self.c))
        s = self.w.core.states(self.c["id"])
        self.assertEqual(s, {"decision_accepted": True, "bot_told": False, "work_done": False,
                             "release_authorized": None})
        cx = self.w.store.db.execute("SELECT id FROM connector_outbox").fetchone()[0]
        self.w.core.confirm_effect(cx, outbox="connector", outcome="confirmed", detail={"run": "r1"})
        self.assertTrue(self.w.core.states(self.c["id"])["bot_told"])
        self.assertFalse(self.w.core.states(self.c["id"])["work_done"])
        self.w.core.report_work_done(self.w.bramble, self.c["id"], "merged")
        self.assertTrue(self.w.core.states(self.c["id"])["work_done"])
        self.assertIsNotNone(r)

    def test_t27_an_uncertain_effect_is_kept_as_uncertain(self):
        self.w.core.answer(self.w.patrick(), **World.answer_args(self.c))
        cx = self.w.store.db.execute("SELECT id FROM connector_outbox").fetchone()[0]
        self.w.core.confirm_effect(cx, outbox="connector", outcome="uncertain", detail={"why": "timeout"})
        self.assertEqual(self.w.store.db.execute("SELECT status FROM connector_outbox").fetchone()[0], "uncertain")
        self.assertFalse(self.w.core.states(self.c["id"])["bot_told"])


class CrashWindows(unittest.TestCase):
    """A crash anywhere inside the answer leaves nothing half written."""

    def test_each_point_rolls_back_and_the_retry_succeeds(self):
        for point in ("after_response", "after_cancel_pushes", "before_commit"):
            w = World()
            self.addCleanup(w.close)
            c = w.card()

            def fault(at, point=point):
                if at == point:
                    raise RuntimeError(f"killed at {at}")

            broken = w.other(fault=fault)
            with self.assertRaises(RuntimeError):
                broken.answer(w.patrick(), **World.answer_args(c))
            db = w.store.db
            self.assertEqual(db.execute("SELECT count(*) FROM responses").fetchone()[0], 0, point)
            self.assertEqual(db.execute("SELECT count(*) FROM commands").fetchone()[0], 0, point)
            self.assertEqual(db.execute("SELECT count(*) FROM connector_outbox").fetchone()[0], 0, point)
            self.assertEqual(db.execute("SELECT status FROM push_outbox").fetchone()[0], "queued", point)
            self.assertEqual(w.core.get_card(w.patrick(), c["id"])["status"], "pending", point)
            r = w.core.answer(w.patrick(), **World.answer_args(c))
            self.assertFalse(r.get("replayed"), point)
            self.assertTrue(w.store.verify_events()[0], point)


class History(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)
        self.c = self.w.card()
        self.w.core.answer(self.w.patrick(), **World.answer_args(self.c))

    def test_history_rows_cannot_change(self):
        db = self.w.store.db
        for sql in ("UPDATE artifact_revisions SET body = x'00'", "DELETE FROM artifact_revisions",
                    "UPDATE responses SET option_key = 'b'", "DELETE FROM responses",
                    "UPDATE events SET body_json = '{}'", "DELETE FROM events",
                    "UPDATE decision_options SET label = 'x'"):
            with self.assertRaises(sqlite3.IntegrityError, msg=sql):
                db.execute(sql)

    def test_the_event_chain_holds_and_a_tamper_is_found(self):
        ok, why = self.w.store.verify_events()
        self.assertTrue(ok, why)
        db = self.w.store.db
        db.execute("DROP TRIGGER events_no_update")
        db.execute("UPDATE events SET body_json = '{\"forged\":true}' WHERE seq = 3")
        ok, why = self.w.store.verify_events()
        self.assertFalse(ok)
        self.assertIn("event 3", why)

    def test_a_removed_event_is_found(self):
        db = self.w.store.db
        db.execute("DROP TRIGGER events_no_delete")
        db.execute("DELETE FROM events WHERE seq = 2")
        self.assertIn("missing", self.w.store.verify_events()[1])

    def test_a_newer_store_refuses_to_open(self):
        self.w.store.db.execute("UPDATE meta SET value = '99' WHERE key = 'schema_version'")
        with self.assertRaises(CoreError) as e:
            Store(self.w.path).close()
        self.assertEqual(e.exception.reason, "store_too_new")


if __name__ == "__main__":
    unittest.main()


class MainCards(unittest.TestCase):
    """Step 6: Patrick's tap on a Main card is what the brokers record as his yes."""

    def setUp(self):
        self.w = World()
        self.addCleanup(self.w.close)

    def test_a_main_card_is_high_risk_and_names_what_it_is_for(self):
        c = main_card(self.w, risk="normal")
        self.assertEqual((c["kind"], c["risk"], c["status"]), ("main", "high", "pending"))
        self.assertIn({"kind": "release", "ref": f"main:{REPO}@{SHA}"}, c["links"])
        self.assertIsNone(self.w.core.main_answer(self.w.ws, c["id"]))
        self.assertFalse(self.w.core.states(c["id"])["release_authorized"])

    def test_only_bramble_opens_one(self):
        with self.assertRaises(CoreError) as e:
            main_card(self.w, by=self.w.rift, task="t1")
        self.assertEqual(e.exception.reason, "not_bramble")

    def test_it_needs_one_good_release_link(self):
        for links, why in (([], "none"), ([("release", f"main:{REPO}@{SHA}"), ("release", f"publish:{REPO}@{SHA}")], "two"),
                           ([("release", f"main:{REPO}@{SHA[:12]}")], "short commit"),
                           ([("release", f"deploy:{REPO}@{SHA}")], "unknown kind"),
                           ([("release", f"merge:{REPO}@{SHA}")], "a merge with no pull request")):
            with self.subTest(why), self.assertRaises(CoreError) as e:
                self.w.card(kind="main", options=MAIN_OPTIONS, recommendation="authorize",
                            scope_of_yes=f"One main run at {SHA}.", links=links)
            self.assertEqual(e.exception.reason, "release_link")

    def test_a_merge_card_names_the_pull_request_at_its_head(self):
        # Ops #276: a workflow, gate or verb script pull request merges only on this.
        c = main_card(self.w, link=f"merge:{REPO}@{SHA}#150", scope_of_yes=f"PR 150 merges at {SHA}.")
        self.assertIn({"kind": "release", "ref": f"merge:{REPO}@{SHA}#150"}, c["links"])

    def test_it_offers_authorize_and_its_scope_names_the_commit(self):
        with self.assertRaises(CoreError) as e:
            main_card(self.w, options=OPTIONS, recommendation="a")
        self.assertEqual(e.exception.reason, "main_options")
        with self.assertRaises(CoreError) as e:
            main_card(self.w, scope_of_yes="One main run of the latest commit.")
        self.assertEqual(e.exception.reason, "main_scope")
        with self.assertRaises(CoreError) as e:
            main_card(self.w, source_key="bramble:main")
        self.assertEqual(e.exception.reason, "main_source_key")

    def test_his_yes_needs_a_fresh_sign_in(self):
        c = main_card(self.w)
        with self.assertRaises(CoreError) as e:
            self.w.core.answer(self.w.patrick(fresh=False), **World.answer_args(c, "authorize"))
        self.assertEqual(e.exception.reason, "sign_in_again")

    def test_authorize_is_read_back_with_the_binding(self):
        c = main_card(self.w, link=f"publish:{REPO}@{SHA}#5582")
        self.w.core.answer(self.w.patrick(), **World.answer_args(c, "authorize"))
        a = self.w.core.main_answer(self.w.ws, c["id"])
        self.assertEqual({k: a[k] for k in ("for", "repo", "commit", "pr", "revision", "option", "restored")},
                         {"for": "publish", "repo": REPO, "commit": SHA, "pr": 5582, "revision": 1,
                          "option": "authorize", "restored": False})
        self.assertTrue(self.w.core.states(c["id"])["release_authorized"])

    def test_not_now_authorizes_nothing(self):
        c = main_card(self.w)
        self.w.core.answer(self.w.patrick(), **World.answer_args(c, "not_now"))
        self.assertEqual(self.w.core.main_answer(self.w.ws, c["id"])["option"], "not_now")
        self.assertFalse(self.w.core.states(c["id"])["release_authorized"])

    def test_a_revision_keeps_authorize_and_the_commit(self):
        c = main_card(self.w)
        with self.assertRaises(CoreError) as e:
            self.w.core.revise_card(self.w.bramble, c["id"], expected_revision=1, title="t", body="b",
                                    options=OPTIONS, recommendation="a", scope_of_yes=f"at {SHA}")
        self.assertEqual(e.exception.reason, "main_options")
        r = self.w.core.revise_card(self.w.bramble, c["id"], expected_revision=1, title="Main release, checks green",
                                    body="Now green.", options=MAIN_OPTIONS, recommendation="authorize",
                                    scope_of_yes=f"One main run of {REPO} at {SHA}.")
        self.assertEqual(r["revision"], 2)

    def test_an_answer_from_before_a_restore_authorizes_nothing(self):
        from thornswood_decisions import backup
        c = main_card(self.w)
        self.w.core.answer(self.w.patrick(), **World.answer_args(c, "authorize"))
        dest = self.w.dir / "b.db"
        backup.backup(self.w.store, dest)
        back = self.w.dir / "restored.db"
        backup.restore(dest, back, clock=self.w.clock)
        w2 = Store(back, clock=self.w.clock)
        self.addCleanup(w2.close)
        from thornswood_decisions.core import DecisionCore
        core2 = DecisionCore(w2)
        self.assertTrue(core2.main_answer(self.w.ws, c["id"])["restored"])
        self.assertFalse(core2.states(c["id"])["release_authorized"])

    def test_a_release_link_gets_one_main_card_at_a_time(self):
        # Ops #331: Thornswood #6048 at a8abf30 got three Main cards, each
        # opened by a Bramble turn that did not see the one before.
        c = main_card(self.w, link=f"merge:{REPO}@{SHA}#6048", scope_of_yes=f"PR 6048 merges at {SHA}.")
        with self.assertRaises(CoreError) as e:
            main_card(self.w, link=f"merge:{REPO}@{SHA}#6048", scope_of_yes=f"PR 6048 merges at {SHA}.")
        self.assertEqual((e.exception.reason, e.exception.detail["decision_id"]), ("main_already_asked", c["id"]))
        self.assertIn(c["id"], str(e.exception))
        p = main_card(self.w, link=f"publish:{REPO}@{SHA}")
        with self.assertRaises(CoreError) as e:
            main_card(self.w, link=f"publish:{REPO}@{SHA}#5582")
        self.assertEqual(e.exception.detail["decision_id"], p["id"], "the same commit with a pull request is the same link")
        # Another commit, or a main run of the same one, is another link.
        main_card(self.w, link=f"merge:{REPO}@{'1' * 40}#6048", scope_of_yes=f"PR 6048 merges at {'1' * 40}.")
        main_card(self.w)
        self.w.clock.advance(minutes=1)
        self.w.core.answer(self.w.patrick(), **World.answer_args(c, "authorize"))
        with self.assertRaises(CoreError) as e:
            main_card(self.w, link=f"merge:{REPO}@{SHA}#6048", scope_of_yes=f"PR 6048 merges at {SHA}.")
        self.assertEqual(e.exception.reason, "main_already_authorized")
        # Reporting the exact head on auto-merge must not open a second card.
        self.w.core.report_work_done(self.w.bramble, c["id"], "on auto-merge")
        with self.assertRaises(CoreError) as e:
            main_card(self.w, link=f"merge:{REPO}@{SHA}#6048", scope_of_yes=f"PR 6048 merges at {SHA}.")
        self.assertEqual((e.exception.reason, e.exception.detail["decision_id"]),
                         ("main_already_authorized", c["id"]))
        # An approval does not stand for another pull request at the same commit.
        self.assertIsNone(self.w.core.main_standing(self.w.ws, f"merge:{REPO}@{SHA}#6050"))
        main_card(self.w, link=f"merge:{REPO}@{SHA}#6050", scope_of_yes=f"PR 6050 merges at {SHA}.")

    def test_main_standing_names_the_card_a_link_has_or_none(self):
        # tw_git held reads this for each held pull request, so Bramble sees
        # which heads still owe a card (Thornswood #6235, 16 Nov 2026).
        link = f"merge:{REPO}@{SHA}#6235"
        self.assertIsNone(self.w.core.main_standing(self.w.ws, link))
        c = main_card(self.w, link=link, scope_of_yes=f"PR 6235 merges at {SHA}.")
        self.assertEqual(self.w.core.main_standing(self.w.ws, link), {"decision_id": c["id"], "state": "asked"})
        self.assertIsNone(self.w.core.main_standing(self.w.ws, f"merge:{REPO}@{'1' * 40}#6235"), "another head")
        self.w.core.answer(self.w.patrick(), **World.answer_args(c, "authorize"))
        self.assertEqual(self.w.core.main_standing(self.w.ws, link), {"decision_id": c["id"], "state": "authorized"})
        # Bramble reports it done when the pull request goes on auto-merge, but
        # his yes holds until that head merges: nothing more is owed for it
        # (Thornswood #6243 sat on auto-merge on his yes, 16 Nov 2026).
        self.w.core.report_work_done(self.w.bramble, c["id"], "on auto-merge")
        self.assertEqual(self.w.core.main_standing(self.w.ws, link), {"decision_id": c["id"], "state": "used"})
        # Time does not end a merge yes (Patrick's A on q-312-yes-until-merge, 21 Dec 2026).
        self.w.clock.advance(days=60)
        self.assertEqual(self.w.core.main_standing(self.w.ws, link), {"decision_id": c["id"], "state": "used"})
        with self.assertRaises(CoreError) as e:
            self.w.core.main_standing(self.w.ws, "merge:not a link")
        self.assertEqual(e.exception.reason, "release_link")

    def test_main_last_names_the_newest_card_for_a_link_and_his_answer(self):
        # tw_git held reads it so a head he answered "Not now" on is not asked
        # again, and a head no card was ever opened for gets one (13 Dec 2026).
        link = f"merge:{REPO}@{SHA}#8459"
        self.assertIsNone(self.w.core.main_last(self.w.ws, link))
        c = main_card(self.w, link=link, scope_of_yes=f"PR 8459 merges at {SHA}.")
        self.assertEqual(self.w.core.main_last(self.w.ws, link), {"decision_id": c["id"], "status": "pending"})
        self.w.core.answer(self.w.patrick(), **World.answer_args(c, "not_now"))
        last = self.w.core.main_last(self.w.ws, link)
        self.assertEqual((last["decision_id"], last["status"], last["option"], last["label"]),
                         (c["id"], "resolved", "not_now", "Not now"))
        self.assertIsNone(self.w.core.main_standing(self.w.ws, link), "a no is no standing card")
        self.assertIsNone(self.w.core.main_last(self.w.ws, f"merge:{REPO}@{SHA}#8460"), "another pull request")

    def test_main_merge_yeses_lists_his_standing_yeses_for_one_pull_request(self):
        # tw_git held carries one to a new head that changes the held files
        # as the head he authorized did (Thornswood #7101, 29 Nov 2026).
        other = "1" * 40
        self.assertEqual(self.w.core.main_merge_yeses(self.w.ws, REPO, 7101), [])
        a = main_card(self.w, link=f"merge:{REPO}@{SHA}#7101", scope_of_yes=f"PR 7101 merges at {SHA}.")
        self.assertEqual(self.w.core.main_merge_yeses(self.w.ws, REPO, 7101), [], "asked is no yes")
        self.w.core.answer(self.w.patrick(), **World.answer_args(a, "authorize"))
        self.w.clock.advance(minutes=5)
        b = main_card(self.w, link=f"merge:{REPO}@{other}#7101", scope_of_yes=f"PR 7101 merges at {other}.")
        self.w.core.answer(self.w.patrick(), **World.answer_args(b, "authorize", key="key-00000002"))
        c = main_card(self.w, link=f"merge:{REPO}@{SHA}#710", scope_of_yes=f"PR 710 merges at {SHA}.")
        self.w.core.answer(self.w.patrick(), **World.answer_args(c, "authorize", key="key-00000003"))
        self.assertEqual(self.w.core.main_merge_yeses(self.w.ws, REPO, 7101),
                         [{"decision_id": b["id"], "state": "authorized", "commit": other}],
                         "the later card ended the first yes, and #710's is another pull request")
        self.w.core.report_work_done(self.w.bramble, b["id"], "queued")
        self.w.clock.advance(days=60)
        self.assertEqual(self.w.core.main_merge_yeses(self.w.ws, REPO, 7101),
                         [{"decision_id": b["id"], "state": "used", "commit": other}], "time does not end it")
        with self.assertRaises(CoreError):
            self.w.core.main_merge_yeses(self.w.ws, REPO, "7101")

    def test_a_close_ends_the_merge_yeses_given_before_it(self):
        link = f"merge:{REPO}@{SHA}#7101"
        c = main_card(self.w, link=link, scope_of_yes=f"PR 7101 merges at {SHA}.")
        early = self.w.clock().isoformat()
        self.w.clock.advance(minutes=5)
        self.w.core.answer(self.w.patrick(), **World.answer_args(c, "authorize"))
        yes = [{"decision_id": c["id"], "state": "authorized", "commit": SHA}]
        self.w.core.main_merge_closed(self.w.ws, REPO, 7101, early)
        self.w.clock.advance(minutes=5)
        at = self.w.clock().isoformat()
        self.w.core.main_merge_closed(self.w.ws, REPO, 710, at)
        self.w.core.main_merge_closed(self.w.ws, "ThornswoodRP/other", 7101, at)
        self.assertEqual(self.w.core.main_merge_yeses(self.w.ws, REPO, 7101), yes,
                         "a close before his yes, or of another pull request, ends nothing")
        self.assertEqual(self.w.core.main_merge_closed(self.w.ws, REPO, 7101, at), {"recorded": True})
        self.assertEqual(self.w.core.main_merge_closed(self.w.ws, REPO, 7101, at), {"recorded": False}, "said once")
        self.assertEqual(self.w.core.main_merge_yeses(self.w.ws, REPO, 7101), [])
        self.assertIsNone(self.w.core.main_standing(self.w.ws, link))
        # Opened again, the same head gets a new card, and that yes stands.
        self.w.clock.advance(minutes=5)
        d = main_card(self.w, link=link, scope_of_yes=f"PR 7101 merges at {SHA}.")
        self.w.core.answer(self.w.patrick(), **World.answer_args(d, "authorize", key="key-00000002"))
        self.assertEqual([y["decision_id"] for y in self.w.core.main_merge_yeses(self.w.ws, REPO, 7101)], [d["id"]])
        for bad in ((REPO, "7101", at), (REPO, True, at), (REPO, 0, at), ("Thornswood", 7101, at),
                    (REPO, 7101, "soon"), (REPO, 7101, None)):
            with self.subTest(bad), self.assertRaises(CoreError):
                self.w.core.main_merge_closed(self.w.ws, *bad)

    def test_a_later_card_for_another_head_ends_a_merge_yes_whatever_he_says_to_it(self):
        link = f"merge:{REPO}@{SHA}#7101"
        a = main_card(self.w, link=link, scope_of_yes=f"PR 7101 merges at {SHA}.")
        self.w.core.answer(self.w.patrick(), **World.answer_args(a, "authorize"))
        main_card(self.w, link=f"merge:{REPO}@{'2' * 40}#71011", scope_of_yes=f"PR 71011 merges at {'2' * 40}.")
        self.assertEqual(len(self.w.core.main_merge_yeses(self.w.ws, REPO, 7101)), 1, "another pull request's card")
        b = main_card(self.w, link=f"merge:{REPO}@{'1' * 40}#7101", scope_of_yes=f"PR 7101 merges at {'1' * 40}.")
        self.assertEqual(self.w.core.main_merge_yeses(self.w.ws, REPO, 7101), [], "asked again, so the old yes is over")
        self.w.core.answer(self.w.patrick(), **World.answer_args(b, "not_now", key="key-00000002"))
        self.assertEqual(self.w.core.main_merge_yeses(self.w.ws, REPO, 7101), [], "his no does not bring it back")
        self.assertIsNone(self.w.core.main_standing(self.w.ws, link))
        # Put back to what he first passed, it is asked about again.
        self.w.clock.advance(minutes=1)
        main_card(self.w, link=link, scope_of_yes=f"PR 7101 merges at {SHA}.")

    def test_a_card_open_before_his_yes_ends_it_only_once_he_answers_that_card(self):
        a = main_card(self.w, link=f"merge:{REPO}@{SHA}#7101", scope_of_yes=f"PR 7101 merges at {SHA}.")
        b = main_card(self.w, link=f"merge:{REPO}@{'1' * 40}#7101", scope_of_yes=f"PR 7101 merges at {'1' * 40}.")
        self.w.clock.advance(minutes=1)
        self.w.core.answer(self.w.patrick(), **World.answer_args(a, "authorize"))
        self.assertEqual([y["decision_id"] for y in self.w.core.main_merge_yeses(self.w.ws, REPO, 7101)], [a["id"]])
        self.w.clock.advance(minutes=1)
        self.w.core.answer(self.w.patrick(), **World.answer_args(b, "not_now", key="key-00000002"))
        self.assertEqual(self.w.core.main_merge_yeses(self.w.ws, REPO, 7101), [],
                         "his later no on another head is not merged past on the older yes")

    def test_a_publish_or_live_yes_still_ends_after_72_hours(self):
        c = main_card(self.w, link=f"publish:{REPO}@{SHA}")
        self.w.core.answer(self.w.patrick(), **World.answer_args(c, "authorize"))
        self.w.clock.advance(hours=71)
        self.assertEqual(self.w.core.main_standing(self.w.ws, f"publish:{REPO}@{SHA}")["state"], "authorized")
        self.w.clock.advance(hours=1)
        self.assertIsNone(self.w.core.main_standing(self.w.ws, f"publish:{REPO}@{SHA}"))

    def test_a_main_card_that_got_no_or_expired_leaves_the_link_free(self):
        c = main_card(self.w)
        self.w.core.answer(self.w.patrick(), **World.answer_args(c, "not_now"))
        d = main_card(self.w)
        self.w.core.answer(self.w.patrick(), **World.answer_args(d, "authorize", key="key-00000002"))
        self.w.clock.advance(days=3)
        e = main_card(self.w)  # his yes on d is past what a record lives
        self.w.clock.advance(days=4)
        main_card(self.w)  # e went unanswered and expired
        self.assertEqual(self.w.store.db.execute("SELECT count(*) FROM decisions WHERE kind = 'main'").fetchone()[0], 4)
        self.assertNotEqual(e["id"], d["id"])

    def test_a_live_card_names_main_and_the_exact_line_patrick_reads(self):
        # Ops #289: a live box run waits for his tap here, on the line itself.
        import hashlib
        line = f'Deploy-Server -GamemodeOnly -Build {SHA} -Why "the creation fix"'
        digest = hashlib.sha256(line.encode()).hexdigest()
        scope = f"One live box run at {SHA}, exactly this line:\n{line}\nUsed once."
        c = main_card(self.w, link=f"live:{REPO}@{SHA}!{digest}", scope_of_yes=scope)
        self.w.core.answer(self.w.patrick(), **World.answer_args(c, "authorize"))
        a = self.w.core.main_answer(self.w.ws, c["id"])
        self.assertEqual((a["for"], a["commit"], a["pr"], a["line"]), ("live", SHA, None, digest))
        # Another line at the same commit is its own card; the same line is not.
        other = f"Deploy-Server -Build {SHA}"
        main_card(self.w, link=f"live:{REPO}@{SHA}!{hashlib.sha256(other.encode()).hexdigest()}",
                  scope_of_yes=f"At {SHA}:\n{other}")
        with self.assertRaises(CoreError) as e:
            main_card(self.w, link=f"live:{REPO}@{SHA}!{digest}", scope_of_yes=scope)
        self.assertEqual(e.exception.reason, "main_already_authorized")

    def test_a_live_card_holds_its_line_in_its_scope_and_its_link(self):
        import hashlib
        line = f"Deploy-Server -Build {SHA}"
        digest = hashlib.sha256(line.encode()).hexdigest()
        with self.assertRaises(CoreError) as e:
            main_card(self.w, link=f"live:{REPO}@{SHA}!{digest}", scope_of_yes=f"A live run at {SHA}.")
        self.assertEqual(e.exception.reason, "main_scope")
        for link, why in ((f"live:{REPO}@{SHA}", "no line"), (f"main:{REPO}@{SHA}!{digest}", "a line on a main card"),
                          (f"live:{REPO}@{SHA}#5!{digest}", "a pull request"),
                          (f"live:{REPO}@{SHA}!{digest[:40]}", "a short digest")):
            with self.subTest(why), self.assertRaises(CoreError) as e:
                main_card(self.w, link=link, scope_of_yes=f"At {SHA}:\n{line}")
            self.assertEqual(e.exception.reason, "release_link")

    def test_a_second_live_run_still_requires_a_new_card_after_work_done(self):
        import hashlib
        line = f"Deploy-Server -Build {SHA}"
        link = f"live:{REPO}@{SHA}!{hashlib.sha256(line.encode()).hexdigest()}"
        scope = f"One live box run at {SHA}:\n{line}"
        c = main_card(self.w, link=link, scope_of_yes=scope)
        self.w.core.answer(self.w.patrick(), **World.answer_args(c, "authorize"))
        self.w.core.report_work_done(self.w.bramble, c["id"], "ran once")
        d = main_card(self.w, link=link, scope_of_yes=scope)
        self.assertNotEqual(c["id"], d["id"])
        self.assertFalse(self.w.core.states(d["id"])["release_authorized"])

    def test_main_answer_is_for_main_cards_only(self):
        c = self.w.card()
        with self.assertRaises(CoreError) as e:
            self.w.core.main_answer(self.w.ws, c["id"])
        self.assertEqual(e.exception.reason, "no_main_card")

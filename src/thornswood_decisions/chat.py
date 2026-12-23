"""Patrick's chat with the six Bots and the rooms, from the phone (07 step 4).

A room is one of the group chats this workspace is bound to (`bind-room`):
Thornswood Workbench now, and any later one. Its chat target is its room id;
"room" is the first name for the first room bound, kept so nothing written
before the Rooms list stops working.

The phone writes a message here; the core keeps it in `chat_messages`, queued,
in the same commit as its command record, so a retry with the same key gets the
same receipt and never a second message. The connector (`connector.py`), which
runs on the VM as the Bots' `hermes` user, leases one message per Bot (or the
room) at a time, hands it to Hermes the way Hermes itself does, and says what
came of it:

- sent: Hermes took it;
- dead: it was not sent, and Patrick sees why and may send it again himself;
- uncertain: Hermes may have it. It is never sent again by itself (07 section
  11.1, "an unclear effect blocks automatic retry"). A room message is settled
  later from the room itself, because the room's event id comes from the key
  the core gave it; a Bot Chat message stays unclear and the phone says so.
- not_ready (an outcome, not a state): the gateway was not ready (starting,
  stopped, reloading), or the connector's own Hermes helper failed and said
  so (its reason begins with HELPER_FAILED), so nothing was sent. The
  message goes back to queued as it was, its lease and that attempt undone, and
  the phone says what it waits for. A gateway that is not ready yet is not a
  failure of the message, so it is never dead for that.

The same lease carries the connector's other job: telling the Bot that asked a
card how Patrick answered it (`connector_outbox`, written by the answer's own
commit in `core.py`). Its outcome is an effect receipt, and a confirmed one is
the "Bot told" state.

A chat message answers a card only when Patrick says so on the phone (Pixel
check, 2 Nov: "A chat is never an answer to a card" was wrong, "it should be").
A Bot's Bot Chat shows the cards that Bot asked and that wait on him. When his
words name one of a card's options (its label or its key, at the start of what
he wrote), the app shows that the message answers that card and with which
option, and he can take that off before sending. A message sent with it is that
answer: `DecisionCore.answer` takes it with every check a tap has (the exact
revision he saw, the card still waiting and not expired, the option on that
revision, and a passkey sign-in from the last minutes for a high-risk card), and
his words are the answer's note. The Bot is told the answer as for a tap, and
gets his words as a chat message as well. The core never reads an answer out
of a message by itself, and a Bot's words never answer anything. Text goes to
Hermes and to the phone, never into the event chain or a log.
"""

from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import alerts
from .auth import Principal
from .core import KEPT_HEAD, DecisionCore
from .feeds import THREAD_ID, Feeds, room_events, room_threads
from . import live_turns
from .live_turns import LIVE
from .wakes import BOTS_GW, WAKES
from .own import (ATTACH_ID, DOING_STATES, MAX_ATTACHMENTS, MAX_UNSENT, MAX_UNSENT_BYTES, PAGE_TEXT, PAGES,
                  SESSION_ID, TOOL_NAME, UNSENT_FOR, _page_mid, checked_file, clean_page, fetch_page, page_kind)
from .reactions import Reactions
from .rewinds import Rewinds, rewind_of
from .reactions import emoji as _emoji
from .tasks import Tasks
from .own_control import BOT_CONTROLS, MAX_WAIT as CONTROL_WAIT, wanted as control_wanted
from .own_jobs import JOBS
from .reactions import message_id as _message_id
from .store import CoreError, Store, canonical, new_id, parse, sha256_hex

MAX_TEXT = 8000
# The cards whose answer settles something, so DECIDED.md gets its line (plan line 39,
# q-p18-decided-auto). A review, a to-do or a board or weekly review approves one step
# and settles nothing that outlives it.
SETTLES = ("question", "change")
MOUNTAIN = ZoneInfo("America/Denver")  # Patrick's dates, as DECIDED.md writes them
LEASE = timedelta(minutes=20)
ROOM = "room"  # the first room bound, by its first name
OUTCOMES = {"confirmed": "sent", "failed": "dead", "uncertain": "uncertain", "not_ready": "queued"}
WAITS = "waiting for the Bots' gateway: "  # the reason a message put back by not_ready carries
# ...unless what it waits for is the connector's own Hermes helper, which failed (connector.py
# HELPER_FAILED): then the reason is the helper's failure as the connector said it, never the gateway.
HELPER_FAILED = "the connector's Hermes helper"
# ...or the fleet queue (connector.py FLEET): a Bot Chat message waits while the queue has no room for its
# turn, or goes back when its turn was turned away all the same; the reason is the connector's, as said.
FLEET = "the fleet queue"
# A message to a Bot left uncertain and since read in that Bot's own Hermes (connector.py settle): how its
# reason begins. One still uncertain after that stays so, and is not read again.
SETTLED = "Hermes's record: "
UNSETTLED_HANDED = 10
MINE = 50
MAX_CLAIM = 7  # the six Bots and the rooms, at most this many at once
ROOM_PAGE = 50
ROOM_KINDS = ("message.user", "message.member")
DOING_ID = re.compile(r"^msg_[A-Za-z0-9_-]{1,40}$")
DOING_STALE = timedelta(seconds=60)  # the connector says it at least every 20 s while a turn runs
PAGES_GW = BOTS_GW  # the Bots' gateway, in the page store and the reactions beside Patrick's own two
# Each Bot's gateway state, as the Bots' connector last read it from Hermes (room_send.py op states), for the
# phone's online dots. Held in the core's memory only, like the pages: it is what is true now, and after a
# restart the phone says "not heard from" until the connector's next report, half a minute at most.
GATEWAY_STATES = ("absent", "starting", "ready", "draining", "incompatible", "inaccessible", "conflict",
                  "check_failed")  # Hermes's RuntimeState (gateway/runtime_contract.py), and a check that raised
LIVE_STALE = timedelta(seconds=120)  # four of the connector's reports missed: it is not heard from
_LIVE: dict[str, dict] = {}
_LIVE_LOCK = threading.Lock()
# The last line of each Bot's Bot Chat as the Bots' connector last read it from Hermes (a newest page), in
# memory only like the pages themselves: the Bots list takes it when it is newer than the feed's once-a-minute
# copy, so a Bot's answer shows there as soon as the core reads it (Patrick, 9 Nov). Keyed by workspace and Bot.
_SAID: dict[tuple[str, str], dict] = {}
# Files and photos on a message to a Bot or a room (#81): the same + as in his own Hermes's chats, with the
# same bounds (own.py: 20 MB a file, 10 a message, and what is uploaded and not sent yet). A room keeps its files
# in its own store, which takes at most 8 a message, 15,000,000 bytes a file and 25,000,000 bytes a message
# (Hermes 0.23.0 gateway/hosted_room_attachments.py MAX_ATTACHMENTS_PER_MESSAGE, MAX_ATTACHMENT_BYTES and
# MAX_MESSAGE_ATTACHMENT_BYTES), so the core refuses more there when he sends, not the room after it went.
ROOM_FILES = 8
ROOM_FILE_BYTES = 15_000_000
ROOM_MESSAGE_BYTES = 25_000_000


def clean_room_page(body, thread: str | None = None) -> dict:
    """Only what the phone shows of one page of a room, oldest first by the room's own sequence. A page of one
    thread (#108) holds only that thread's messages."""
    if not isinstance(body, dict) or not isinstance(body.get("more"), bool):
        raise CoreError(400, "bad_page", "a page is a JSON object with more true or false")
    events = body.get("events")
    if not isinstance(events, list) or len(events) > ROOM_PAGE:
        raise CoreError(400, "bad_page", f"a page of a room has at most {ROOM_PAGE} events")
    out, last = [], None
    for e in events:
        seq = e.get("seq") if isinstance(e, dict) else None
        if not isinstance(seq, int) or isinstance(seq, bool) or not 0 < seq < 2 ** 63 or (last and seq <= last):
            raise CoreError(400, "bad_page", "each event has the room's own sequence number, oldest first")
        last = seq
        if e.get("kind") not in ROOM_KINDS:
            raise CoreError(400, "bad_page", "a page of a room holds only its messages")
        t = e.get("thread") or ""
        if not isinstance(t, str) or (t and not THREAD_ID.fullmatch(t)):
            raise CoreError(400, "bad_page", "a message's thread is Hermes's thread id")
        if thread is not None and t != thread:
            raise CoreError(400, "bad_page", "a page of a thread holds only that thread's messages")
        out.append({"seq": seq, "kind": e["kind"], "actor": str(e.get("actor") or "")[:80],
                    "text": str(e.get("text") or "")[:PAGE_TEXT], "at": str(e.get("at") or "")[:40], "thread": t})
    return {"events": out, "more": body["more"]}


def room_event_id(send_key: str) -> str:
    """The id the gateway gives a room message sent with this key (hosted_rooms.py:250 user_event_id)."""
    return "user:" + sha256_hex(send_key.strip())


def room_targets(db, workspace_id: str, room_id: str) -> tuple[str, ...]:
    """The chat targets a room's messages were kept under: its id, and "room" too for the first room bound."""
    first = db.execute("SELECT room_id FROM room_bindings WHERE workspace_id = ? ORDER BY bound_at, rowid LIMIT 1",
                       (workspace_id,)).fetchone()
    return (room_id, ROOM) if first and first[0] == room_id else (room_id,)


def settle_from_room(store: Store, db, workspace_id: str, room_id: str, events: list[dict]) -> int:
    """Inside the room feed's commit: a room message the room shows was sent, whatever the connector said."""
    seen = {e.get("event_id") for e in events}
    targets = room_targets(db, workspace_id, room_id)
    rows = db.execute(f"SELECT id, send_key FROM chat_messages WHERE workspace_id = ? "
                      f"AND target IN ({','.join('?' * len(targets))}) "
                      "AND status IN ('leased', 'uncertain', 'dead')", (workspace_id, *targets)).fetchall()
    n = 0
    for r in rows:
        if room_event_id(r["send_key"]) in seen:
            db.execute("UPDATE chat_messages SET status = 'sent', lease_until = NULL, reason = ?, updated_at = ? "
                       "WHERE id = ?", ("seen in the room", store.now(), r["id"]))
            store.event(db, workspace_id, "chat.sent", r["id"], "room feed", {"seen_in_room": True})
            n += 1
    return n



def _when(at) -> datetime:
    """A time as a feed or a row gives it, for comparing; none, or one that does not read, is the oldest."""
    try:
        t = parse(at or "")
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc)
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)

class _Turns:
    """What each Bot Chat turn running now is doing, as the Bots' connector last said it (thinking, writing,
    or a tool by its plain name, from Hermes's own stream), in memory only, like the pages. Each post is
    the whole set of turns running now, so a turn that ended is gone with the next one; one not said
    again in DOING_STALE is gone too, so the phone never shows a line nobody is keeping current."""

    def __init__(self):
        self.lock = threading.Lock()
        self.said: dict[str, dict] = {}

    def put(self, ws: str, turns: list, now: datetime) -> int:
        kept = {}
        for t in turns[:10]:
            if (isinstance(t, dict) and isinstance(t.get("id"), str) and DOING_ID.match(t["id"])
                    and t.get("state") in DOING_STATES):
                tool = t.get("tool") if t["state"] == "tool" else None
                kept[t["id"]] = {"state": t["state"],
                                 "tool": tool if isinstance(tool, str) and TOOL_NAME.match(tool) else None}
        with self.lock:
            self.said[ws] = {"at": now, "turns": kept}
        return len(kept)

    def get(self, ws: str, item_id: str, now: datetime) -> dict | None:
        with self.lock:
            got = self.said.get(ws)
        if not got or now - got["at"] >= DOING_STALE:
            return None
        return got["turns"].get(item_id)

    def done(self, ws: str, item_id: str) -> None:
        with self.lock:
            if ws in self.said:
                self.said[ws]["turns"].pop(item_id, None)


TURNS = _Turns()


def _wanted_files(attachments) -> list[str]:
    """The ids of the files a message names: none, or up to MAX_ATTACHMENTS different ones."""
    if attachments is None:
        return []
    if (not isinstance(attachments, list) or len(attachments) > MAX_ATTACHMENTS
            or not all(isinstance(a, str) and ATTACH_ID.match(a) for a in attachments)
            or len(set(attachments)) != len(attachments)):
        raise CoreError(400, "bad_attachments", f"attachments are up to {MAX_ATTACHMENTS} ids of files uploaded here")
    return list(attachments)


class Chat:
    def __init__(self, store: Store):
        self.s = store

    # ── who can be talked to ──────────────────────────────────────────────

    def bots(self, workspace_id: str) -> list[str]:
        from . import contracts
        order = contracts.load()["profiles"]["ids"]
        bound = {r[0] for r in self.s.db.execute("SELECT bot FROM bot_bindings WHERE workspace_id = ?",
                                                 (workspace_id,)).fetchall()}
        return [b for b in order if b in bound]

    def rooms(self, workspace_id: str) -> list[dict]:
        """The rooms this workspace is bound to, in the order they were bound."""
        rows = self.s.db.execute("SELECT room_id, name FROM room_bindings WHERE workspace_id = ? "
                                 "ORDER BY bound_at, rowid", (workspace_id,)).fetchall()
        return [{"room_id": r["room_id"], "name": r["name"]} for r in rows]

    def room_id(self, workspace_id: str) -> str | None:
        rooms = self.rooms(workspace_id)
        return rooms[0]["room_id"] if rooms else None

    def _target(self, workspace_id: str, target: str) -> str:
        rooms = [r["room_id"] for r in self.rooms(workspace_id)]
        if target == ROOM and rooms:
            return rooms[0]
        if target in rooms or target in self.bots(workspace_id):
            return target
        raise CoreError(404, "no_chat", "there is no such chat")

    @staticmethod
    def _patrick(p: Principal) -> None:
        if p.kind != "patrick":
            raise CoreError(403, "not_patrick", f"only Patrick chats from the app; {p.label} cannot")

    # ── Patrick's side ────────────────────────────────────────────────────

    def _session(self, workspace_id: str, target: str, session) -> str | None:
        """A session of a Bot named in a request: None for its Bot Chat, else the id, checked as Hermes's.
        Whether it is really one of that Bot's own is the connector's to check, in that Bot's store."""
        if session is None:
            return None
        if target not in self.bots(workspace_id) or not isinstance(session, str) or not SESSION_ID.match(session):
            raise CoreError(400, "bad_session", "a session is one of a Bot's own session ids")
        return session

    def send(self, p: Principal, target: str, text, idempotency_key, answer=None, session=None,
             attachments=None, rewind=None, rewind_to=None, thread=None) -> dict:
        """One message to a Bot or a room. With `answer` (a card this Bot asked, the option, and the
        revision, attention revision and artifact SHA-256 the phone showed), the message is also
        Patrick's answer to that card: it is taken first, by DecisionCore.answer with all its checks, and
        nothing is sent when it is refused. With `session`, the message goes into that one session of the
        Bot (the one a Board row opens) instead of its Bot Chat, and Hermes hands it to the session as its
        busy setting says when a turn runs there (connector.py to_session). With `attachments` (ids of files
        uploaded for this chat with attach), the files go with it, and it may be files alone.

        A retry or an edit (rewinds.py) first takes the Bot's chat back to before one of his turns (rewind_to,
        by Hermes's own id): a retry sends that turn's own words again, as Hermes keeps them, and an edit sends
        these words in its place. Its text is what the phone shows meanwhile. A room has no turns to take
        back, and neither carries an answer to a card or a file.

        With `thread`, a message to a room goes into that thread of the room (#108: "Reply in this thread"),
        by Hermes's own thread id; without it, it starts a thread of its own, as before."""
        self._patrick(p)
        rewind, rewind_to = rewind_of(rewind, rewind_to)
        if not self.s.flag(p.workspace_id, "mobile_chat_write"):
            raise CoreError(423, "chat_write_off", "chat from the phone is off for now")
        target = self._target(p.workspace_id, target)
        session = self._session(p.workspace_id, target, session)
        files = _wanted_files(attachments)
        if rewind is not None and (target not in self.bots(p.workspace_id) or answer is not None or files):
            raise CoreError(400, "bad_rewind", "a retry or an edit goes to a Bot's chat as words, and answers no card")
        if thread is not None and (target in self.bots(p.workspace_id) or not isinstance(thread, str)
                                   or not THREAD_ID.fullmatch(thread)):
            raise CoreError(400, "bad_thread", "a thread is one of a room's own thread ids, and only a room has threads")
        if not isinstance(text, str) or not (text.strip() or files):
            raise CoreError(400, "bad_text", "a message has some text or a file")
        text = text.strip()
        if len(text) > MAX_TEXT:
            raise CoreError(400, "bad_text", f"a message is at most {MAX_TEXT} characters")
        if not isinstance(idempotency_key, str) or not 8 <= len(idempotency_key) <= 200:
            raise CoreError(400, "bad_key", "a message carries an idempotency key of 8 to 200 characters")
        receipt = None
        if answer is not None:
            if len(idempotency_key) > 192:
                raise CoreError(400, "bad_key", "a message that answers a card carries a key of at most 192 characters")
            receipt = self._answer(p, target, text, idempotency_key, answer)
        body_sha = sha256_hex(canonical({"target": target, "text": text}
                                        | ({"answer": receipt["response_id"]} if receipt else {})
                                        | ({"session": session} if session else {})
                                        | ({"attachments": files} if files else {})
                                        | ({"rewind": rewind, "rewind_to": rewind_to} if rewind else {})
                                        | ({"thread": thread} if thread else {})))
        with self.s.tx() as db:
            cmd = db.execute("SELECT op, body_sha256, result_json FROM commands WHERE workspace_id = ? "
                             "AND principal_id = ? AND idempotency_key = ?",
                             (p.workspace_id, p.id, idempotency_key)).fetchone()
            if cmd:
                if cmd["op"] != "chat.send" or cmd["body_sha256"] != body_sha:
                    raise CoreError(409, "key_reused", "that idempotency key was used for a different request")
                return json.loads(cmd["result_json"]) | {"replayed": True}
            now = self.s.now()
            mid = new_id("msg")
            db.execute("INSERT INTO chat_messages(id, workspace_id, target, text, send_key, principal_id, device_id, "
                       "status, created_at, updated_at, session_id, rewind, rewind_to, thread_id) "
                       "VALUES(?,?,?,?,?,?,?,'queued',?,?,?,?,?,?)",
                       (mid, p.workspace_id, target, text, f"tw-chat.{mid}", p.id, p.device_id, now, now, session,
                        rewind, rewind_to, thread))
            self._bind_files(db, p, target, mid, files)
            self.s.wake(p.workspace_id, PAGES_GW)
            self.s.event(db, p.workspace_id, "chat.queued", mid, "patrick", {"target": target, "device": p.device_id}
                         | ({"session": session} if session else {}) | ({"files": len(files)} if files else {})
                         | ({"rewind": rewind} if rewind else {}))
            out = {"message_id": mid, "target": target, "status": "queued", "created_at": now} \
                | ({"session": session} if session else {})
            if receipt:
                out["answered"] = receipt
            db.execute("INSERT INTO commands(workspace_id, principal_id, idempotency_key, op, body_sha256, "
                       "result_json, created_at) VALUES(?,?,?,?,?,?,?)",
                       (p.workspace_id, p.id, idempotency_key, "chat.send", body_sha, canonical(out), now))
        return out

    def _bind_files(self, db, p: Principal, target: str, mid: str, files: list[str]) -> None:
        """The files a message names, each one uploaded here by him for this chat and not sent with another
        message, now that message's; a room's within what its store takes."""
        for fid in files:
            done = db.execute("UPDATE chat_attachments SET message_id = ? WHERE id = ? AND workspace_id = ? "
                              "AND target = ? AND principal_id = ? AND message_id IS NULL AND body IS NOT NULL",
                              (mid, fid, p.workspace_id, target, p.id)).rowcount
            if not done:
                raise CoreError(409, "no_attachment", "a file on this message is not one uploaded here for this "
                                "chat, or it went with another message; add it again")
        if files and target in {r["room_id"] for r in self.rooms(p.workspace_id)}:
            sizes = [r[0] for r in db.execute("SELECT size FROM chat_attachments WHERE message_id = ?", (mid,))]
            if len(sizes) > ROOM_FILES or max(sizes) > ROOM_FILE_BYTES or sum(sizes) > ROOM_MESSAGE_BYTES:
                raise CoreError(413, "room_files", f"a room takes at most {ROOM_FILES} files a message, "
                                f"{ROOM_FILE_BYTES // 1_000_000} MB each and {ROOM_MESSAGE_BYTES // 1_000_000} MB "
                                "in all")

    def attach(self, p: Principal, target: str, name, mime, body: bytes) -> dict:
        """One file or photo for a message to this Bot or room, uploaded on its own before the message is
        sent (own.py OwnChat.attach). Nothing reaches Hermes until a message names it."""
        self._patrick(p)
        if not self.s.flag(p.workspace_id, "mobile_chat_write"):
            raise CoreError(423, "chat_write_off", "chat from the phone is off for now")
        target = self._target(p.workspace_id, target)
        name, mime, body = checked_file(name, mime, body)
        now = self.s.now()
        with self.s.tx() as db:
            # Uploads never sent go after a day.
            db.execute("DELETE FROM chat_attachments WHERE workspace_id = ? AND message_id IS NULL AND created_at < ?",
                       (p.workspace_id, (self.s.clock() - UNSENT_FOR).isoformat()))
            n, total = db.execute("SELECT count(*), coalesce(sum(size), 0) FROM chat_attachments WHERE workspace_id = ? "
                                  "AND principal_id = ? AND message_id IS NULL", (p.workspace_id, p.id)).fetchone()
            if n >= MAX_UNSENT or total + len(body) > MAX_UNSENT_BYTES:
                raise CoreError(429, "too_many_files", "too many files are waiting to be sent; send or take some off first")
            fid = new_id("att")
            digest = sha256_hex(body)
            db.execute("INSERT INTO chat_attachments(id, workspace_id, target, principal_id, name, mime, size, sha256, "
                       "body, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (fid, p.workspace_id, target, p.id, name, mime, len(body), digest, body, now))
        return {"id": fid, "name": name, "mime": mime, "size": len(body), "sha256": digest}

    def unattach(self, p: Principal, target: str, fid) -> dict:
        """Takes off a file uploaded for this chat and not sent."""
        self._patrick(p)
        target = self._target(p.workspace_id, target)
        if not isinstance(fid, str) or not ATTACH_ID.match(fid):
            raise CoreError(404, "no_attachment", "no such file")
        with self.s.tx() as db:
            gone = db.execute("DELETE FROM chat_attachments WHERE id = ? AND workspace_id = ? AND target = ? "
                              "AND principal_id = ? AND message_id IS NULL", (fid, p.workspace_id, target, p.id)).rowcount
        if not gone:
            raise CoreError(404, "no_attachment", "no such file waiting to be sent")
        return {"id": fid, "removed": True}

    def attachment(self, workspace_id: str, token: str | None, fid) -> bytes:
        """A file's bytes, for the Bots' connector, only while the message it goes with is leased."""
        Feeds(self.s).check_token(workspace_id, "connector", token)
        if not isinstance(fid, str) or not ATTACH_ID.match(fid):
            raise CoreError(404, "no_attachment", "no such file")
        row = self.s.db.execute("SELECT a.body FROM chat_attachments a JOIN chat_messages m ON m.id = a.message_id "
                                "WHERE a.id = ? AND a.workspace_id = ? AND m.status = 'leased' AND a.body IS NOT NULL",
                                (fid, workspace_id)).fetchone()
        if not row:
            raise CoreError(404, "no_attachment", "no such file on a message being sent")
        with self.s.tx() as db:
            db.execute("UPDATE chat_attachments SET fetched_at = coalesce(fetched_at, ?) WHERE id = ?", (self.s.now(), fid))
        return bytes(row["body"])

    def _files(self, workspace_id: str, mids: list[str]) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {}
        if not mids:
            return out
        q = ",".join("?" * len(mids))
        for r in self.s.db.execute(f"SELECT id, message_id, name, mime, size FROM chat_attachments WHERE workspace_id = ? "
                                   f"AND message_id IN ({q}) ORDER BY rowid", (workspace_id, *mids)).fetchall():
            out.setdefault(r["message_id"], []).append({"id": r["id"], "name": r["name"], "mime": r["mime"],
                                                        "size": r["size"]})
        return out

    def _answer(self, p: Principal, target: str, text: str, idempotency_key: str, answer) -> dict:
        """The card answer a message carries: only a card the Bot of this chat asked, through the one
        answer path, with his words as its note. Its own key is the message's, so the same send again
        is the same answer again, never a second one."""
        if target not in self.bots(p.workspace_id):
            raise CoreError(400, "no_cards_here", "only a Bot's Bot Chat answers a card")
        if not isinstance(answer, dict) or not isinstance(answer.get("decision_id"), str):
            raise CoreError(400, "bad_answer", "an answer names the card, the option and the revision shown")
        core = DecisionCore(self.s)
        if core.asker(p.workspace_id, answer["decision_id"]) != target:
            raise CoreError(409, "not_this_bots_card", f"that card is not one {target.capitalize()} asked")
        ints = [answer.get(k) for k in ("revision", "attention_revision")]
        if not all(isinstance(i, int) and not isinstance(i, bool) for i in ints):
            raise CoreError(400, "bad_answer", "an answer names the revision shown")
        return core.answer(p, decision_id=answer["decision_id"], option_key=str(answer.get("option_key", "")),
                           revision=ints[0], attention_revision=ints[1],
                           artifact_sha256=str(answer.get("artifact_sha256", "")),
                           idempotency_key=idempotency_key + ".answer", note=text[:2000])

    def react(self, p: Principal, target: str, message_id, emoji) -> dict:
        """Patrick's reaction on one message of a Bot's Bot Chat: exactly this emoji, or none (null).

        It rides mobile_chat_write like a message to that Bot, and the connector sets it only while
        connector_effects is on, in that Bot's own store. Hermes keeps it on the message and tells
        the Bot about it on a later turn only when that profile has display.message_reactions on
        (contracts.json "reactions"). A room has no reactions in Hermes, so a room takes none."""
        self._patrick(p)
        if not self.s.flag(p.workspace_id, "mobile_chat_write"):
            raise CoreError(423, "chat_write_off", "chat from the phone is off for now")
        target = self._target(p.workspace_id, target)
        if target in {r["room_id"] for r in self.rooms(p.workspace_id)}:
            raise CoreError(400, "no_room_reactions", "a room has no reactions in Hermes")
        mid, wanted = _message_id(message_id), _emoji(emoji)
        return {"target": target} | Reactions(self.s).want(p, PAGES_GW, target, mid, wanted)

    def rewind(self, p: Principal, target: str, op, message_id, idempotency_key, session=None) -> dict:
        """Undo from one of his turns, or branch a new chat through one message (rewinds.py), in a Bot's Bot
        Chat or the session of it a Board row opened. It rides mobile_chat_write like a message to that Bot,
        and the connector does it only while connector_effects is on, in that Bot's own store and gateway."""
        self._patrick(p)
        if not self.s.flag(p.workspace_id, "mobile_chat_write"):
            raise CoreError(423, "chat_write_off", "chat from the phone is off for now")
        target = self._target(p.workspace_id, target)
        if target not in self.bots(p.workspace_id):
            raise CoreError(400, "no_room_rewinds", "a room's messages are not taken back or branched from")
        session = self._session(p.workspace_id, target, session)
        return {"target": target} | Rewinds(self.s).ask(p, PAGES_GW, target, session, op, message_id, idempotency_key)

    def rewound(self, workspace_id: str, token: str | None, body) -> dict:
        """What came of an undo or a branch in a Bot's chat. Once done, that chat's newest page is read again."""
        Feeds(self.s).check_token(workspace_id, "connector", token)
        out = Rewinds(self.s).done(workspace_id, PAGES_GW, body, "connector")
        row = self.s.db.execute("SELECT chat FROM chat_rewinds WHERE id = ? AND workspace_id = ?",
                                (body["id"], workspace_id)).fetchone()
        if row and out.get("status") == "done":
            PAGES.forget(workspace_id, PAGES_GW, ("bot", "bot_session"), row["chat"])
        return out

    def _targets(self, workspace_id: str, target: str) -> tuple[str, ...]:
        if target in {r["room_id"] for r in self.rooms(workspace_id)}:
            return room_targets(self.s.db, workspace_id, target)
        return (target,)

    def _mine(self, workspace_id: str, target: str, session: str | None = None) -> list[dict]:
        """His newest messages in one chat: a Bot's Bot Chat (session None), one session of the Bot, or a room."""
        targets = self._targets(workspace_id, target)
        rows = self.s.db.execute("SELECT id, text, status, reason, created_at, updated_at, rewind, rewind_to, "
                                 "thread_id AS thread FROM chat_messages "
                                 f"WHERE workspace_id = ? AND target IN ({','.join('?' * len(targets))}) "
                                 "AND session_id IS ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
                                 (workspace_id, *targets, session, MINE)).fetchall()
        mine = [dict(r) for r in reversed(rows)]
        files = self._files(workspace_id, [m["id"] for m in mine])
        now = self.s.clock()
        for m in mine:
            if m["thread"] is None:
                del m["thread"]  # only a room message sent into a thread has one (#108)
            if m["id"] in files:
                m["files"] = files[m["id"]]
            if m["status"] == "queued" and (m["reason"] or "").startswith((WAITS, HELPER_FAILED, FLEET)):
                m["waits"] = m["reason"]
            if m["status"] == "leased" and (doing := TURNS.get(workspace_id, m["id"], now)):
                m["doing"] = doing  # the live line under a message being answered
        return mine

    def _last(self, workspace_id: str, bot: str, said: dict | None) -> dict | None:
        """What was last said in a Bot's Bot Chat, for the Bots list's line and its order: the newest of the
        feed's last message, the last one the connector read from Hermes in a newest page (_SAID), and his own
        newest message there. The feed is a copy made once a minute, and a message of his the Bot has not taken
        yet (or never took) is only in chat_messages; from the feed alone the list showed the Bot's older line
        and kept the Bot where it was (Patrick, 9 Nov)."""
        row = self.s.db.execute("SELECT text, status, created_at FROM chat_messages WHERE workspace_id = ? "
                                "AND target = ? AND session_id IS NULL ORDER BY created_at DESC, rowid DESC LIMIT 1",
                                (workspace_id, bot)).fetchone()
        with _LIVE_LOCK:
            read = _SAID.get((workspace_id, bot))
        lines = [m for m in (said, read) if m]
        if row is not None:
            lines.append({"role": "user", "text": row["text"], "at": row["created_at"], "status": row["status"]})
        # The newest; at the same time, the copy from Hermes over his row, and the feed's over the page's.
        return max(lines, key=lambda m: _when(m.get("at")), default=None)

    def _unsettled(self, workspace_id: str, target: str) -> int:
        targets = self._targets(workspace_id, target)
        return self.s.db.execute("SELECT count(*) FROM chat_messages WHERE workspace_id = ? "
                                 f"AND target IN ({','.join('?' * len(targets))}) "
                                 "AND status IN ('queued', 'leased', 'uncertain')",
                                 (workspace_id, *targets)).fetchone()[0]

    @staticmethod
    def _room_history(events: list[dict]) -> list[dict]:
        return [{"who": e["actor"] or "someone", "role": "user" if e["kind"] == "message.user" else "member",
                 "text": e["text"], "at": e["at"], "thread": e.get("thread") or ""} for e in events]

    def view(self, p: Principal, target: str, session=None) -> dict:
        """A chat as the phone opens it. With `session`, that one session of a Bot (the one a Board row
        opens): his messages into it, the Bot's cards and its state, and no copy from the feed, which carries
        the Bot Chat only; the session's own messages come as pages from Hermes (page)."""
        self._patrick(p)
        target = self._target(p.workspace_id, target)
        session = self._session(p.workspace_id, target, session)
        feeds = Feeds(self.s)
        rooms = {r["room_id"]: r["name"] for r in self.rooms(p.workspace_id)}
        if target in rooms:
            snap = feeds.get(p.workspace_id, "room")
            history = self._room_history(room_events(snap["room"], target))
            threads = room_threads(snap["room"], target)
            kind, name = "room", rooms[target]
        else:
            snap = feeds.get(p.workspace_id, "bots")
            chat = next((b for b in (snap["bots"] or {}).get("bots", []) if b["bot"] == target), None)
            history = [] if session else [
                {"who": "Patrick" if m["role"] == "user" else target.capitalize(), "role": m["role"],
                 "text": m["text"], "at": m["at"]} for m in (chat or {}).get("messages", [])]
            kind, name = "bot", target.capitalize()
            threads = None
        return ({"target": target, "kind": kind, "name": name, "as_of": snap["as_of"], "history": history,
                "cards": DecisionCore(self.s).asked_by(p, target) if kind == "bot" else [],
                "mine": self._mine(p.workspace_id, target, session),
                "can_send": self.s.flag(p.workspace_id, "mobile_chat_write"),
                # Reactions are set in the Bot Chat only (connector.py react), so a session shows none.
                "reactions": Reactions(self.s).shown(p.workspace_id, PAGES_GW, target)
                if kind == "bot" and not session else [],
                "rewinds": Rewinds(self.s).shown(p.workspace_id, PAGES_GW, target, session) if kind == "bot" else [],
                "live": self.live_states(p.workspace_id).get(target) if kind == "bot" else None,
                # The model its newest turn ran on, and whether that was a fallback (feeds.py _route).
                "route": (chat or {}).get("route") if kind == "bot" else None}
                | ({"session": session} if session else {})
                # A room's newest threads, each with its count (#108); the feed sends them once a minute.
                | ({"threads": threads} if threads is not None else {}))

    def summary(self, p: Principal) -> dict:
        self._patrick(p)
        feeds = Feeds(self.s)
        snap = feeds.get(p.workspace_id, "bots")
        chats = {b["bot"]: b for b in (snap["bots"] or {}).get("bots", [])}
        out = []
        live = self.live_states(p.workspace_id)
        for bot in self.bots(p.workspace_id):
            # The line is the newest thing he or the Bot said: a notice Hermes put in by itself is never
            # shown as his ("You: [IMPORTANT: Background process ...", 11 Nov), nor as the Bot's.
            said = [m for m in chats.get(bot, {}).get("messages", []) if m["role"] in ("user", "assistant")]
            out.append({"bot": bot, "last": self._last(p.workspace_id, bot, said[-1] if said else None),
                        "unsettled": self._unsettled(p.workspace_id, bot), "live": live.get(bot),
                        "route": chats.get(bot, {}).get("route")})
        room_snap = feeds.get(p.workspace_id, "room")
        rooms = []
        for r in self.rooms(p.workspace_id):
            events = room_events(room_snap["room"], r["room_id"])
            last = events[-1] if events else None
            rooms.append({"room_id": r["room_id"], "name": r["name"],
                          "last": {"who": last["actor"] or "someone", "text": last["text"], "at": last["at"]}
                          if last else None, "unsettled": self._unsettled(p.workspace_id, r["room_id"])})
        return {"as_of": snap["as_of"], "bots": out, "rooms_as_of": room_snap["as_of"], "rooms": rooms,
                "room": bool(rooms)}

    def wait(self, workspace_id: str, token: str | None, body) -> dict:
        """The Bots' connector, waiting for new work (wakes.py): the number once it changes, or after
        `seconds`. Only a number, so it is answered whatever the flags say."""
        Feeds(self.s).check_token(workspace_id, "connector", token)
        return WAKES.wait(workspace_id, PAGES_GW, body.get("after"), body.get("seconds"))

    def turn_live(self, p: Principal, message_id, after=None, wait=None) -> dict:
        """What the turn answering one of his messages (to a Bot, or to his own Hermes) shows now, as Desktop
        draws it (live_turns.py): answered as soon as it differs from the parts numbered `after`, or after
        `wait` seconds. The open chat asks again with each answer, so the turn shows as it happens."""
        self._patrick(p)
        if not isinstance(message_id, str) or not live_turns.TURN_ID.match(message_id) or not self.s.db.execute(
                "SELECT 1 FROM chat_messages WHERE id = ? AND workspace_id = ? UNION ALL "
                "SELECT 1 FROM own_messages WHERE id = ? AND workspace_id = ?",
                (message_id, p.workspace_id, message_id, p.workspace_id)).fetchone():
            raise CoreError(404, "no_item", "no such message")
        return LIVE.wait(p.workspace_id, message_id, after, wait, self.s.clock())

    # ── each Bot's gateway, for the phone's dots ──────────────────────────

    # ── a Bot's model and thinking: its chat's details, as Desktop's pickers (own_control.py) ──

    def _bot_chat(self, workspace_id: str, bot: str) -> str:
        """The Bot's own Bot Chat, as the feed last read it from Hermes."""
        if bot not in self.bots(workspace_id):
            raise CoreError(404, "no_chat", "there is no such Bot")
        snap = Feeds(self.s).get(workspace_id, "bots")
        sid = next((b["session_id"] for b in (snap["bots"] or {}).get("bots", []) if b["bot"] == bot), "")
        if not sid:
            raise CoreError(409, "no_bot_chat", f"{bot.capitalize()} has no Bot Chat yet, so it has no model to show")
        return sid

    def control(self, p: Principal, bot: str, wait=0) -> dict:
        """What Hermes holds for a Bot's Bot Chat: its model, whether that is a fallback, its thinking level, and
        the models it may be moved to, with the newest change and how it went. From memory, or read through the
        Bots' connector, waiting at most `wait` seconds; "pending" while no read is in."""
        self._patrick(p)
        if not self.s.flag(p.workspace_id, "mobile_chat_write"):
            raise CoreError(423, "chat_write_off", "chat from the phone is off for now")
        sid = self._bot_chat(p.workspace_id, bot)
        try:
            wait = min(max(float(wait or 0), 0.0), CONTROL_WAIT)
        except (TypeError, ValueError):
            raise CoreError(400, "bad_wait", f"wait is 0 to {CONTROL_WAIT} seconds") from None
        key = (p.workspace_id, bot, sid)
        BOT_CONTROLS.ask(key, self.s.clock())
        if wait:
            BOT_CONTROLS.wait(key, wait, None)
        got = BOT_CONTROLS.state(key, self.s.clock())
        return {"pending": got["state"] is None, **got, "can_change": True}

    def control_set(self, p: Principal, bot: str, body) -> dict:
        """Move a Bot's Bot Chat to another of its own models, or change its thinking level: that chat only,
        never the Bot's profile, which its policy sets. As a message to the Bot, it needs chat from the phone on
        and nothing more; only the models of the Bot's own route list that cost nothing per message are
        offered (room_send.py _bot_offered)."""
        self._patrick(p)
        if not self.s.flag(p.workspace_id, "mobile_chat_write"):
            raise CoreError(423, "chat_write_off", "chat from the phone is off for now")
        sid = self._bot_chat(p.workspace_id, bot)
        if isinstance(body, dict) and (body.get("busy") is not None or body.get("approvals") is not None):
            raise CoreError(400, "bad_control", "a Bot's chat takes a model and a thinking level only; its approvals "
                            "are its policy's")
        idem = body.get("idempotency_key") if isinstance(body, dict) else None
        if not isinstance(idem, str) or not 8 <= len(idem) <= 200:
            raise CoreError(400, "bad_key", "a change carries an idempotency key of 8 to 200 characters")
        key = (p.workspace_id, bot, sid)
        want = control_wanted(BOT_CONTROLS.state(key, self.s.clock())["state"], body)
        out = BOT_CONTROLS.change(key, want, idem, self.s.clock())
        if not out.get("replayed"):
            with self.s.tx() as db:
                self.s.event(db, p.workspace_id, "chat.control", out["id"], "patrick",
                             {"bot": bot, "device": p.device_id, **want})
        return out

    def control_post(self, workspace_id: str, token: str | None, body) -> dict:
        """What the Bots' connector read for a Bot's chat, and for a change whether Hermes took it."""
        Feeds(self.s).check_token(workspace_id, "connector", token)
        if not self.s.flag(workspace_id, "mobile_chat_write"):
            raise CoreError(423, "chat_write_off", "the core takes no control answer while chat from the phone is off")
        return BOT_CONTROLS.answer(workspace_id, None, body, self.s.clock())

    def job_set(self, p: Principal, bot: str, body) -> dict:
        """Ask the Bots' connector to pause, resume, run now, edit or remove one of a Bot's scheduled jobs, in
        that Bot's own profile (own_jobs.py). Patrick, 13 Dec: the app would not let him edit or delete
        Bramble's jobs. The same checks as one of his own Hermes's: a job that Bot listed lately, and a
        passkey sign-in from the last 30 minutes."""
        self._patrick(p)
        if not self.s.flag(p.workspace_id, "mobile_chat_write"):
            raise CoreError(423, "chat_write_off", "chat from the phone is off for now")
        if bot not in self.bots(p.workspace_id):
            raise CoreError(404, "no_bot", "that is not one of the Bots")
        from .own import OwnChat, job_change
        job, do, idem, schedule = job_change(body)
        if Tasks(self.s).job(p.workspace_id, bot, job) is None:
            raise CoreError(404, "not_listed", f"{bot.capitalize()} has not listed that job lately; open Tasks again")
        if OwnChat(self.s).sign_in_until(p) is None:
            raise CoreError(403, "passkey_needed", "changing a scheduled job needs a passkey sign-in from the last 30 "
                            "minutes; sign in with your passkey again")
        out = JOBS.add(p.workspace_id, bot, job, do, idem, self.s.clock(), schedule=schedule, wake=PAGES_GW)
        if not out.get("replayed"):
            with self.s.tx() as db:
                self.s.event(db, p.workspace_id, "bot.job", out["id"], "patrick",
                             {"bot": bot, "job": job, "do": do, "device": p.device_id}
                             | ({"schedule": schedule} if schedule else {}))
        return out

    def job_post(self, workspace_id: str, token: str | None, body) -> dict:
        """Whether Hermes made a change to a Bot's job that the Bots' connector was handed."""
        Feeds(self.s).check_token(workspace_id, "connector", token)
        if not self.s.flag(workspace_id, "mobile_chat_write"):
            raise CoreError(423, "chat_write_off", "the core takes no job answer while chat from the phone is off")
        return JOBS.answer(workspace_id, tuple(self.bots(workspace_id)), body, self.s.clock())

    def live(self, workspace_id: str, token: str | None, body) -> dict:
        """The Bots' connector's report of each Bot's gateway state. Reading only, so it is taken while
        mobile_read is on, whatever connector_effects says. Answers with the Bots to check next time."""
        Feeds(self.s).check_token(workspace_id, "connector", token)
        if not self.s.flag(workspace_id, "mobile_read"):
            raise CoreError(423, "mobile_read_off", "the phone reads nothing while mobile_read is off")
        bots = self.bots(workspace_id)
        states = body.get("states") if isinstance(body, dict) else None
        if not isinstance(states, dict) or any(k not in bots or v not in GATEWAY_STATES for k, v in states.items()):
            raise CoreError(400, "bad_states", "states names bound Bots, each with one of Hermes's gateway states")
        why = body.get("why")
        if states or why is not None:
            if why is not None and not isinstance(why, str):
                raise CoreError(400, "bad_states", "why is words")
            with _LIVE_LOCK:
                _LIVE[workspace_id] = {"at": self.s.clock(), "states": dict(states), "why": (why or "")[:200]}
        return {"bots": bots}

    def tasks(self, workspace_id: str, token: str | None, body) -> dict:
        """The Bots' connector's report of what each Bot has going besides its chats (tasks.py). Reading only,
        so it is taken while mobile_read is on, whatever connector_effects says."""
        Feeds(self.s).check_token(workspace_id, "connector", token)
        if not self.s.flag(workspace_id, "mobile_read"):
            raise CoreError(423, "mobile_read_off", "the phone reads nothing while mobile_read is off")
        bots = self.bots(workspace_id)
        if not isinstance(body, dict):
            raise CoreError(400, "bad_tasks", "a report is a JSON object")
        if "why" in body:
            for bot in bots:
                Tasks(self.s).put(workspace_id, bot, {"why": body.get("why")})
            return {"bots": bots}
        reports = body.get("tasks")
        if not isinstance(reports, dict) or any(k not in bots for k in reports):
            raise CoreError(400, "bad_tasks", "tasks names bound Bots")
        for bot, report in reports.items():
            Tasks(self.s).put(workspace_id, bot, {"tasks": report})
        return {"bots": bots}

    def tasks_view(self, p: Principal) -> dict:
        """The app's Tasks tab: Hermes, One and each bound Bot, in the rail's order (tasks.py)."""
        self._patrick(p)
        from .own import OwnChat
        from .own_jobs import JOBS
        from .schema import OWN_GATEWAYS
        own = ["me"] if Feeds(self.s).one_retired(p.workspace_id) else OWN_GATEWAYS
        out = Tasks(self.s).view(p.workspace_id, [*own, *self.bots(p.workspace_id)])
        # Every job listed takes Pause or Resume, Run now, Edit and Remove (own_jobs.py): his own Hermes's and
        # One's, and each Bot's since 13 Dec. Only for a Hermes heard from lately: one not heard shows no jobs.
        now = self.s.clock()
        for a in out["agents"]:
            if a.get("heard"):
                a["job_changes"] = JOBS.state(p.workspace_id, a["id"], now)
        out["jobs_until"] = OwnChat(self.s).sign_in_until(p)
        return out

    def live_states(self, workspace_id: str) -> dict:
        """Each Bot's state for the phone: Hermes's own word for its gateway and when it was read; "not_heard"
        when the connector has not reported in LIVE_STALE, and "check_failed" when it could not run the check."""
        with _LIVE_LOCK:
            got = _LIVE.get(workspace_id)
        if got is None or self.s.clock() - got["at"] > LIVE_STALE:
            return {b: {"state": "not_heard", "since": got["at"].isoformat() if got else None}
                    for b in self.bots(workspace_id)}
        at = got["at"].isoformat()
        if got["why"] and not got["states"]:
            return {b: {"state": "check_failed", "since": at, "why": got["why"]} for b in self.bots(workspace_id)}
        return {b: {"state": got["states"].get(b, "not_heard"), "since": at} for b in self.bots(workspace_id)}

    # ── the connector's side ──────────────────────────────────────────────

    # ── full history: pages (step 2, plan Part 4) ─────────────────────────

    def page(self, p: Principal, target: str, before=None, wait=0, session=None, thread=None) -> dict:
        """One page of a Bot's Bot Chat (`before` Hermes's own message id) or of a room (`before` the room's
        sequence number), read by the Bots' connector and held in the core's memory only. With `session`, a
        page of that one session of the Bot instead: the one the Board shows it working in (Patrick, 9 Nov:
        "clicking a working agent should open that exact session"). With `thread`, a page of that one thread of
        a room (#108)."""
        self._patrick(p)
        target = self._target(p.workspace_id, target)
        kind = "room" if target in {r["room_id"] for r in self.rooms(p.workspace_id)} else "bot"
        if thread is not None:
            if kind != "room" or not isinstance(thread, str) or not THREAD_ID.fullmatch(thread):
                raise CoreError(400, "bad_thread", "a thread is one of a room's own thread ids")
            return fetch_page((p.workspace_id, PAGES_GW, "room_thread", target, _page_mid(before), thread), wait,
                              self.s.clock())
        if session is not None:
            if kind != "bot" or not isinstance(session, str) or not SESSION_ID.match(session):
                raise CoreError(400, "bad_session", "a session is one of a Bot's own session ids")
            return fetch_page((p.workspace_id, PAGES_GW, "bot_session", target, _page_mid(before), session), wait,
                              self.s.clock())
        return fetch_page((p.workspace_id, PAGES_GW, kind, target, _page_mid(before), ""), wait, self.s.clock())

    def page_requests(self, workspace_id: str, token: str | None) -> dict:
        """The pages the phone asked for, for the Bots' connector. Reading only: it asks while mobile_read is
        on, whatever connector_effects says."""
        Feeds(self.s).check_token(workspace_id, "connector", token)
        if not self.s.flag(workspace_id, "mobile_read"):
            raise CoreError(423, "mobile_read_off", "the phone reads nothing while mobile_read is off")
        return {"pages": PAGES.hand(workspace_id, PAGES_GW, self.s.clock())}

    def page_post(self, workspace_id: str, token: str | None, body) -> dict:
        """A page the Bots' connector read. It names the request, and the Bot or room it read, which must be
        the one asked for."""
        Feeds(self.s).check_token(workspace_id, "connector", token)
        if not self.s.flag(workspace_id, "mobile_read"):
            raise CoreError(423, "mobile_read_off", "the phone reads nothing while mobile_read is off")
        key = page_kind(body.get("id") if isinstance(body, dict) else None)
        if key is None or key[0] != workspace_id or key[1] != PAGES_GW:
            raise CoreError(409, "not_asked", "no page with that id was asked of the Bots' connector")
        if body.get("target") != key[3]:
            raise CoreError(409, "not_that_chat", "the page is of another Bot or room than the one asked for")
        page = body.get("page")
        clean = clean_room_page(page) if key[2] == "room" else clean_room_page(page, key[5]) \
            if key[2] == "room_thread" else clean_page("messages", page)
        PAGES.answer(workspace_id, PAGES_GW, body["id"], clean, self.s.clock())
        if key[2] == "bot" and key[4] is None:
            said = [m for m in clean.get("messages", []) if m.get("role") in ("user", "assistant")]
            if said:
                with _LIVE_LOCK:
                    _SAID[(workspace_id, key[3])] = {"role": said[-1]["role"], "text": said[-1]["text"],
                                                     "at": said[-1]["at"]}
        return {"ok": True}

    def claim(self, workspace_id: str, token: str | None, limit: int = MAX_CLAIM,
              parked: list[str] | None = None) -> dict:
        """Lease the oldest waiting message for each Bot (and the room) that has nothing in flight, at most `limit`."""
        if not isinstance(limit, int) or isinstance(limit, bool) or not 0 <= limit <= MAX_CLAIM:
            raise CoreError(400, "bad_limit", f"the limit is 0 to {MAX_CLAIM}")
        Feeds(self.s).check_token(workspace_id, "connector", token)
        if parked is not None and (not isinstance(parked, list) or len(parked) > MAX_CLAIM
                                   or not all(isinstance(p, str) and len(p) <= 128 for p in parked)):
            raise CoreError(400, "bad_parked", "parked must be a list of gateway names")
        if not self.s.flag(workspace_id, "connector_effects"):
            raise CoreError(423, "connector_effects_off", "the connector does nothing while connector_effects is off")
        rooms = {r["room_id"] for r in self.rooms(workspace_id)}
        first = self.room_id(workspace_id)
        items = []
        with self.s.tx() as db:
            self._lapse(db, workspace_id)
            busy = {r[0] for r in db.execute(
                "SELECT target FROM chat_messages WHERE workspace_id = ? AND status = 'leased' UNION "
                "SELECT target FROM connector_outbox WHERE workspace_id = ? AND status = 'leased'",
                (workspace_id, workspace_id)).fetchall()}
            busy.update(parked or ())
            if parked and ROOM in parked:
                busy.update(rooms)  # all bound rooms share one gateway
            waiting = db.execute(
                "SELECT 'chat' AS kind, id, target, created_at, rowid AS n FROM chat_messages WHERE workspace_id = ? "
                "AND status = 'queued' UNION ALL "
                "SELECT kind, id, target, created_at, rowid AS n FROM connector_outbox WHERE workspace_id = ? "
                "AND status = 'queued' AND kind IN ('decision.answered', 'task.assigned', 'bot.message', 'one.answered') "
                "ORDER BY created_at, n",
                (workspace_id, workspace_id)).fetchall()
            # Undos and branches (rewinds.py) go in the same order as the messages to that Bot, one thing at a
            # time for each Bot as ever, since Hermes takes a chat back only while nothing runs there.
            waiting = [dict(w) for w in waiting]
            for r in Rewinds(self.s).waiting(db, workspace_id, PAGES_GW):
                if r["status"] == "leased":
                    busy.add(r["chat"])
                else:
                    waiting.append({"kind": "rewind", "id": r["id"], "target": r["chat"], "created_at": r["created_at"],
                                    "n": r["n"], "row": r})
            waiting.sort(key=lambda w: (w["created_at"], w["kind"] == "rewind", w["n"]))
            until = (self.s.clock() + LEASE).isoformat()
            now = self.s.now()
            rewinds = []
            for w in waiting:
                if w["target"] in busy or (w["kind"] != "rewind" and len(items) >= limit):
                    busy.add(w["target"])  # nothing after it for that Bot goes before it
                    continue
                busy.add(w["target"])
                if w["kind"] == "rewind":
                    rewinds.append(Rewinds(self.s).lease(db, w["row"]) | {"bot": w["target"]})
                    continue
                if w["kind"] == "chat":
                    row = db.execute("SELECT text, send_key, session_id, rewind, rewind_to, thread_id FROM chat_messages "
                                     "WHERE id = ?", (w["id"],)).fetchone()
                    db.execute("UPDATE chat_messages SET status = 'leased', lease_until = ?, attempts = attempts + 1, "
                               "updated_at = ? WHERE id = ?", (until, now, w["id"]))
                    item = {"id": w["id"], "kind": "chat", "target": w["target"], "text": row["text"],
                            "send_key": row["send_key"]}
                    files = [dict(f) for f in db.execute(
                        "SELECT id, name, mime, size, sha256 FROM chat_attachments WHERE message_id = ? ORDER BY rowid",
                        (w["id"],)).fetchall()]
                    if files:
                        item["attachments"] = files
                    if row["session_id"]:
                        item["session"] = row["session_id"]  # into that session of the Bot, not its Bot Chat
                    if row["rewind"]:
                        item["rewind"], item["rewind_to"] = row["rewind"], row["rewind_to"]
                    if row["thread_id"]:
                        item["thread"] = row["thread_id"]  # into that thread of the room (#108)
                else:
                    db.execute("UPDATE connector_outbox SET status = 'leased', lease_until = ?, "
                               "attempts = attempts + 1, updated_at = ? WHERE id = ?", (until, now, w["id"]))
                    text, tag = {"decision.answered": (self._told_text, "told"),
                                 "bot.message": (self._kept_text, "kept"),
                                 "one.answered": (self._one_text, "one")}.get(w["kind"], (self._task_text, "task"))
                    item = {"id": w["id"], "kind": w["kind"], "target": w["target"], "text": text(db, w["id"]),
                            "send_key": f"tw-{tag}.{w['id']}"}
                # The connector sends to a room by its id; to it every room is "room".
                if item["target"] == ROOM:
                    item["room_id"] = first
                elif item["target"] in rooms:
                    item["room_id"], item["target"] = item["target"], ROOM
                item["lease_until"] = until
                self.s.event(db, workspace_id, "connector.leased", w["id"], "connector", {"target": w["target"]})
                items.append(item)
            # Reactions and model controls share a batch across gateways. Keep their
            # previous behavior during an outage, so a parked gateway's action stays pending.
            reactions = [] if parked else [
                {"bot": r.pop("chat"), **r} for r in Reactions(self.s).hand(db, workspace_id, PAGES_GW)]
        # Reads and changes of a Bot's model and thinking (own_control.py BOT_CONTROLS), each naming its Bot.
        controls = BOT_CONTROLS.hand(workspace_id, None, self.s.clock()) \
            if not parked and self.s.flag(workspace_id, "mobile_chat_write") else []
        # Patrick's changes to the Bots' scheduled jobs (own_jobs.py), each naming its Bot. A change needs no
        # gateway, so a parked one holds none back.
        jobs = JOBS.hand(workspace_id, tuple(self.bots(workspace_id)), self.s.clock()) \
            if self.s.flag(workspace_id, "mobile_chat_write") else []
        return {"items": items, "reactions": reactions, "rewinds": rewinds, "controls": controls, "jobs": jobs,
                "unsettled": self._to_settle(workspace_id)}

    def _to_settle(self, workspace_id: str) -> list[dict]:
        """The core's own messages to a Bot left uncertain, for the connector to settle from how that Bot's
        Hermes ended the turn (connector.py settle), oldest first. Each is one Hermes has not been read to its
        end for: what was settled leaves the list, and one Hermes's record cannot say is kept uncertain with
        SETTLED in its reason. Until 23 Dec 2026 "uncertain" was the last word on an assignment: 237 of them
        stood so, 171 of which the Bot had finished or worked, and four of Sprocket's from November kept
        Bramble from giving it back its own pull request (TWHermesAgents #347)."""
        bots = self.bots(workspace_id)
        rows = self.s.db.execute(
            f"SELECT id, kind, target, created_at, updated_at FROM connector_outbox WHERE workspace_id = ? "
            f"AND status = 'uncertain' AND target IN ({','.join('?' * len(bots))}) "
            "AND coalesce(reason, '') NOT LIKE ? ORDER BY updated_at, rowid LIMIT ?",
            (workspace_id, *bots, SETTLED + "%", UNSETTLED_HANDED)).fetchall() if bots else []
        begins = {"decision.answered": self._told_text, "bot.message": self._kept_text, "one.answered": self._one_text,
                  "task.assigned": self._task_head}
        return [{"id": r["id"], "target": r["target"], "since": r["created_at"], "left": r["updated_at"],
                 "begins": begins[r["kind"]](self.s.db, r["id"])} for r in rows if r["kind"] in begins]

    def _lapse(self, db, workspace_id: str) -> None:
        """A lease that ran out means the connector stopped mid-send: unclear, so never sent again by itself."""
        now = self.s.clock()
        for table in ("chat_messages", "connector_outbox"):
            rows = db.execute(f"SELECT id, lease_until FROM {table} WHERE workspace_id = ? AND status = 'leased'",
                              (workspace_id,)).fetchall()
            for r in rows:
                if r["lease_until"] and now >= parse(r["lease_until"]):
                    db.execute(f"UPDATE {table} SET status = 'uncertain', lease_until = NULL, reason = ?, "
                               f"updated_at = ? WHERE id = ?",
                               ("the connector stopped before it said what happened", self.s.now(), r["id"]))
                    if table == "chat_messages":
                        db.execute("UPDATE chat_attachments SET body = NULL WHERE message_id = ?", (r["id"],))
                    if table == "connector_outbox":
                        db.execute("INSERT INTO effect_receipts(id, workspace_id, outbox, outbox_id, outcome, "
                                   "detail_json, at) VALUES(?,?,?,?,?,?,?)",
                                   (new_id("fx"), workspace_id, "connector", r["id"], "uncertain",
                                    canonical({"reason": "lease ran out"}), self.s.now()))
                    self.s.event(db, workspace_id, "chat.uncertain" if table == "chat_messages" else "effect.uncertain",
                                 r["id"], "core", {"reason": "lease ran out"})

    @staticmethod
    def _told_text(db, outbox_id: str) -> str:
        cx = db.execute("SELECT body_json FROM connector_outbox WHERE id = ?", (outbox_id,)).fetchone()
        body = json.loads(cx["body_json"])
        d = db.execute("SELECT title FROM decisions WHERE id = ?", (body["decision_id"],)).fetchone()
        head = f"Patrick answered the card \"{d['title']}\" ({body['decision_id']}, revision {body['revision']})"
        if body["option"] is None:
            # His own words instead of an option (TWHermesAgents #107): they are the answer, and no option was
            # chosen, so nothing that waits on one is approved.
            words = db.execute("SELECT note FROM responses WHERE id = ?", (body["response"],)).fetchone()["note"]
            return (f"{head} in his own words, choosing none of its options. Response {body['response']}. "
                    "Do what his words ask; if they leave the card's question open, open a new card that asks "
                    "what is still open. The card in the decision core is the record; this message approves "
                    f"nothing by itself.\n\nHis words:\n{words}"
                    + Chat._decided_text(db, body["decision_id"], body["response"]))
        o = db.execute("SELECT label FROM decision_options WHERE decision_id = ? AND revision = ? AND key = ?",
                       (body["decision_id"], body["revision"], body["option"])).fetchone()
        return (f"{head}: {o['label'] if o else body['option']} (option {body['option']}). Response {body['response']}. "
                "The card in the decision core is the record; this message approves nothing by itself."
                + Chat._decided_text(db, body["decision_id"], body["response"]))

    @staticmethod
    def _kept_text(db, outbox_id: str) -> str:
        body = json.loads(db.execute("SELECT body_json FROM connector_outbox WHERE id = ?",
                                     (outbox_id,)).fetchone()["body_json"])
        return (f"{KEPT_HEAD}{body['at']}, but the fleet queue "
                f"turned that turn away ({body['reason']}), so it was kept and comes to you now. Whoever sent it "
                "was told you had not started: do what it asks, and answer them with message_agent. This message "
                f"approves nothing by itself.\n\n{body['text']}")

    @staticmethod
    def _one_text(db, outbox_id: str) -> str:
        """What came of a Bot's message to One's Hermes (own.py ask_one), told to that Bot in its Bot Chat."""
        body = json.loads(db.execute("SELECT body_json FROM connector_outbox WHERE id = ?",
                                     (outbox_id,)).fetchone()["body_json"])
        mid = body["message_id"]
        if body["outcome"] == "confirmed":
            said = body.get("reply") or "(One's Hermes finished the turn and wrote no answer.)"
            return (f"One's Hermes answered your message {mid}:\n\n{said}\n\nIf it says a step needs a secret, money, "
                    "or something destructive outside the plan, put it on Patrick's page as a card (tw_decide "
                    "open_card); do not send it to One again.")
        if body["outcome"] == "failed":
            return (f"Your message {mid} to One's Hermes did not go: {body.get('reason') or 'no reason given'}. "
                    "Nothing ran on One.")
        return (f"Your message {mid} to One's Hermes may or may not have run: {body.get('reason') or 'no reason given'}. "
                "Do not send it again by itself; ask with tw_decide one_answer, or look at what it changed."
                + (f"\n\nWhat it said before it stopped:\n\n{body['reply']}" if body.get("reply") else ""))

    @staticmethod
    def _task_head(db, outbox_id: str) -> str:
        """An assignment's words up to the end of its brief: what follows is the turn's own, and changes."""
        body = json.loads(db.execute("SELECT body_json FROM connector_outbox WHERE id = ?",
                                     (outbox_id,)).fetchone()["body_json"])
        return f"{body['by']} assigned you task {body['task']}. The brief:\n\n{body['brief']}"

    @staticmethod
    def _task_text(db, outbox_id: str) -> str:
        """The turn's own words for an assigned task. A worker's Bot Chat is one long session, so a guide it
        read in an earlier turn stays in that session as it was then, and these words, sent fresh each turn,
        were the last it heard: "hand back to Bramble". 12 Nov 2026: the guide had a worker take its own next
        issue at its hand-back from 3:21 PM Mountain, and only Echo did; Rift, Wisp and Magpie handed back and
        stopped, idle until Bramble's 4:09 PM sweep. So the guide is loaded again here, and the step after the
        hand-back is named."""
        return (f"{Chat._task_head(db, outbox_id)}\n\n"
                "Load the thornswood-guide skill again now: what you read of it earlier in this chat may be an "
                "older version. Work the task as it says (sections 2 and 4), hand back to Bramble, and then, in "
                "this same turn, take your own next issue as section 4 step 9 says. "
                "This message approves nothing by itself.")

    @staticmethod
    def _decided_text(db, decision_id: str, response_id: str) -> str:
        """What the Bot that asked does so DECIDED.md carries this answer.

        The core is private and on the VM, and DECIDED.md links where each decision was
        made, so the Bot first puts the answer on the card's public issue and the line
        links that comment, with the card id beside it so the record can be found. The
        format and the checks that read the file are DECIDED.md's own (PR #5339)."""
        d = db.execute("SELECT kind FROM decisions WHERE id = ?", (decision_id,)).fetchone()
        if d["kind"] not in SETTLES:
            return ""
        at = db.execute("SELECT answered_at FROM responses WHERE id = ?", (response_id,)).fetchone()["answered_at"]
        day = parse(at).astimezone(MOUNTAIN)
        date = f"{day.day} {day:%b %Y}"
        issues = [r["ref"] for r in db.execute("SELECT ref FROM task_links WHERE decision_id = ? AND kind = 'issue' "
                                               "ORDER BY rowid", (decision_id,))]
        where = (f"issue {issues[0]}" if issues else
                 "a new issue for it (file it on the board first, unclaimed, in Todo)")
        return ("\n\nRecord the answer in docs/DECIDED.md in ThornswoodRP/Thornswood; every answered question "
                "or change card gets its line:\n"
                f"1. Comment on {where}: what was asked, Patrick's answer and the date, {date}. Plain, as the "
                "guide's \"How an issue and a comment are written\" says: no byline and no footer.\n"
                "2. On a branch of your own, add one bullet under the topic heading it is about, or under "
                "\"### After the plan\" when it is a design card:\n"
                f"   - **The decision as one plain sentence.** ({decision_id}) {date}, [#N](the link to that "
                "comment).\n"
                "   Wrap it near 78 columns with a two-space continuation. If it changes a line already there, "
                "that line goes and this one takes its place; never reorder or rewrite any other line.\n"
                "3. Run pwsh scripts/dev/Check-Words.ps1, node tests/test-docs-index.js and "
                "node tests/test-3283-docs-word-number.js, then open the pull request through tw_git.")

    def reacted(self, workspace_id: str, token: str | None, body) -> dict:
        """What came of setting one reaction in a Bot's Bot Chat."""
        Feeds(self.s).check_token(workspace_id, "connector", token)
        if not isinstance(body, dict) or not isinstance(body.get("bot"), str):
            raise CoreError(400, "bad_result", "a result names the Bot, the message and the version it set")
        return Reactions(self.s).answered(workspace_id, PAGES_GW, body["bot"], body, "connector")

    def doing(self, workspace_id: str, token: str | None, body) -> dict:
        """What each Bot Chat turn running now is doing, from the Bots' connector, for the live line under
        the message it answers. Reading only (nothing reaches Hermes), so it is taken while mobile_read is
        on, whatever connector_effects says."""
        Feeds(self.s).check_token(workspace_id, "connector", token)
        if not self.s.flag(workspace_id, "mobile_read"):
            raise CoreError(423, "mobile_read_off", "the phone reads nothing while mobile_read is off")
        turns = body.get("turns") if isinstance(body, dict) else None
        if not isinstance(turns, list):
            raise CoreError(400, "bad_turns", "turns is a list of what each running turn is doing")
        return {"kept": TURNS.put(workspace_id, turns, self.s.clock())}

    def turns(self, workspace_id: str, token: str | None, body) -> dict:
        """What each Bot Chat turn running now shows, as Desktop draws it (live_turns.py), from the Bots'
        connector each time it changes. Only his own messages' turns. Reading only (nothing reaches Hermes),
        so it is taken while mobile_read is on, whatever connector_effects says."""
        Feeds(self.s).check_token(workspace_id, "connector", token)
        if not self.s.flag(workspace_id, "mobile_read"):
            raise CoreError(423, "mobile_read_off", "the phone reads nothing while mobile_read is off")
        turns = body.get("turns") if isinstance(body, dict) else None
        ids = [t.get("id") for t in turns if isinstance(t, dict)] if isinstance(turns, list) else []
        if any(not isinstance(i, str) or not DOING_ID.match(i) for i in ids) or (ids and self.s.db.execute(
                f"SELECT count(*) FROM chat_messages WHERE workspace_id = ? AND id IN ({','.join('?' * len(ids))})",
                (workspace_id, *ids)).fetchone()[0] != len(set(ids))):
            raise CoreError(400, "bad_live", "each turn is one of his messages to a Bot")
        return {"kept": LIVE.put(workspace_id, turns, self.s.clock())}

    def result(self, workspace_id: str, token: str | None, item_id: str, outcome: str, ref: str = "",
               reason: str = "", settled=False) -> dict:
        """What came of one message. `settled`: one of the core's own messages to a Bot, left uncertain and
        read since in that Bot's Hermes (connector.py settle)."""
        Feeds(self.s).check_token(workspace_id, "connector", token)
        if settled is not False:
            return self._settled(workspace_id, item_id, outcome, reason, settled)
        TURNS.done(workspace_id, item_id)
        if outcome not in OUTCOMES:
            raise CoreError(400, "bad_outcome", "an outcome is confirmed, failed, uncertain or not_ready")
        ref, reason = str(ref)[:128], str(reason)[:200]
        state = OUTCOMES[outcome]
        if outcome == "not_ready":
            return self._not_ready(workspace_id, item_id, reason)
        row = self.s.db.execute("SELECT status, target FROM chat_messages WHERE id = ? AND workspace_id = ?",
                                (item_id, workspace_id)).fetchone()
        if row:
            if row["status"] == state:
                return {"id": item_id, "status": state, "replayed": True}
            if row["status"] != "leased":
                raise CoreError(409, "not_leased", f"that message is {row['status']}, not leased")
            # The turn is over and the Bot's answer is in its Bot Chat or the session (or the message in the
            # room): that chat's newest page is read again, not shown from memory for up to PAGE_FRESH without it.
            PAGES.forget(workspace_id, PAGES_GW, ("bot", "bot_session", "room", "room_thread"), row["target"])
            LIVE.done(workspace_id, item_id)
            with self.s.tx() as db:
                db.execute("UPDATE chat_messages SET status = ?, lease_until = NULL, reason = ?, updated_at = ? "
                           "WHERE id = ?", (state, reason or None, self.s.now(), item_id))
                # The files are in the Bot's own folders or the room's store now, or the message did not go:
                # either way the core keeps only their names.
                db.execute("UPDATE chat_attachments SET body = NULL WHERE message_id = ?", (item_id,))
                self.s.event(db, workspace_id, f"chat.{state}", item_id, "connector", {"ref": ref})
                # His message's turn ended in a Bot's chat: one line on his phone (alerts.py). A message steered
                # into a Bot's running turn has no turn of its own, so its end is not his to hear about.
                # One that failed, or whose end the connector could not confirm, is alerted as stopped.
                stopped = outcome in ("failed", "uncertain")
                if ((stopped or (outcome == "confirmed" and ref == "turn finished"))
                        and row["target"] in self.bots(workspace_id)):
                    sid = db.execute("SELECT session_id FROM chat_messages WHERE id = ?", (item_id,)).fetchone()[0]
                    alerts.queue(self.s, db, workspace_id, "stopped" if stopped else "answered", item_id,
                                 row["target"].capitalize(), alerts.bot_path(row["target"], sid))
                    # The Bot's answer is in its Bot Chat now: its newest page is asked for at once, so the
                    # Bots list has the answer within seconds and not at the feed's next run, up to a minute on.
                    if sid is None and not stopped:
                        PAGES.ask((workspace_id, PAGES_GW, "bot", row["target"], None, ""), self.s.clock())
            return {"id": item_id, "status": state}
        cx = self.s.db.execute("SELECT status FROM connector_outbox WHERE id = ? AND workspace_id = ?",
                               (item_id, workspace_id)).fetchone()
        if not cx:
            raise CoreError(404, "no_item", "no such message")
        if cx["status"] == state:
            return {"id": item_id, "status": state, "replayed": True}
        if cx["status"] != "leased":
            raise CoreError(409, "not_leased", f"that message is {cx['status']}, not leased")
        DecisionCore(self.s).confirm_effect(item_id, outbox="connector", outcome=outcome,
                                            detail={"ref": ref, "reason": reason})
        with self.s.tx() as db:
            db.execute("UPDATE connector_outbox SET lease_until = NULL, reason = ? WHERE id = ?",
                       (reason or None, item_id))
        return {"id": item_id, "status": state}

    def _settled(self, workspace_id: str, item_id: str, outcome: str, reason: str, settled) -> dict:
        """Only an uncertain message is settled: sent, dead, or uncertain for good when Hermes cannot say."""
        if settled is not True or outcome not in ("confirmed", "failed", "uncertain"):
            raise CoreError(400, "bad_outcome", "a settled message is confirmed, failed or uncertain")
        row = self.s.db.execute("SELECT status, target FROM connector_outbox WHERE id = ? AND workspace_id = ?",
                                (item_id, workspace_id)).fetchone()
        if not row:
            raise CoreError(404, "no_item", "no such message")
        if row["status"] != "uncertain":
            raise CoreError(409, "not_uncertain", f"that message is {row['status']}, not uncertain")
        why = (SETTLED + str(reason))[:200]
        if outcome != "uncertain":
            DecisionCore(self.s).confirm_effect(item_id, outbox="connector", outcome=outcome,
                                                detail={"ref": "hermes", "reason": why, "settled": True})
        with self.s.tx() as db:
            db.execute("UPDATE connector_outbox SET reason = ? WHERE id = ?", (why, item_id))
        return {"id": item_id, "status": OUTCOMES[outcome]}

    def _not_ready(self, workspace_id: str, item_id: str, reason: str) -> dict:
        """The gateway was not ready, so nothing was sent: back in the queue as it was, with no effect
        receipt (there was no effect) and that attempt not counted. It goes once the gateway is ready."""
        why = (reason if reason.startswith((HELPER_FAILED, FLEET)) else WAITS + (reason or "it is not ready"))[:200]
        with self.s.tx() as db:
            for table, kind in (("chat_messages", "chat.not_ready"), ("connector_outbox", "connector.not_ready")):
                row = db.execute(f"SELECT status FROM {table} WHERE id = ? AND workspace_id = ?",
                                 (item_id, workspace_id)).fetchone()
                if not row:
                    continue
                if row["status"] == "queued":
                    return {"id": item_id, "status": "queued", "replayed": True}
                if row["status"] != "leased":
                    raise CoreError(409, "not_leased", f"that message is {row['status']}, not leased")
                db.execute(f"UPDATE {table} SET status = 'queued', lease_until = NULL, reason = ?, "
                           f"attempts = max(attempts - 1, 0), updated_at = ? WHERE id = ?",
                           (why, self.s.now(), item_id))
                self.s.event(db, workspace_id, kind, item_id, "connector", {"reason": why})
                return {"id": item_id, "status": "queued"}
        raise CoreError(404, "no_item", "no such message")

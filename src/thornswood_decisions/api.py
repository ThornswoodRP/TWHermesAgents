"""The decision core's HTTP API on loopback (07 sections 2 and 5).

It listens on 127.0.0.1 only. Tailscale Serve puts the phone in front of it
(step 3); Hermes Desktop reaches it through the thornswood-decisions plugin's
backend, which runs in Patrick's Hermes on the same VM. The feeds and the
connector, on the same VM, each carry a token that does only their one job,
and so does each own-Hermes connector (my-hermes on the VM, his Hermes on One).

Two ways to carry a session, never both:
- a cookie (the phone): every write needs the exact Origin of the app and the
  CSRF token in `X-CSRF-Token`;
- `Authorization: Bearer` (the Desktop plugin's backend, a server-side caller):
  every write needs the CSRF token too, and any Origin it sends must be exact.
  The plugin passes the Hermes sign-in it saw in `X-TW-Hermes-Principal`, and a
  Desktop device answers only through the sign-in that paired it.

GET never changes a card. Every answer goes through `DecisionCore.answer`.
"""

from __future__ import annotations

import json
import re
import socket
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Iterator
from urllib.parse import parse_qs, urlsplit

from pathlib import Path

from .auth import Principal
from .bot_switch import SOCKET as POLICY_SOCKET, BotSwitches
from .chat import Chat
from .core import DecisionCore
from .feeds import MAX_FEED_BYTES, Feeds
from .own import MAX_ATTACHMENT, OwnChat
from .passkey import Passkeys
from .push import Push
from .store import CoreError, Store, now_utc
from .voice import MAX_AUDIO, SOCKET as VOICE_SOCKET, Voice

PREFIX = "/api/v1"
MAX_REQUEST_BYTES = 64 * 1024
# How much of a refused body is read before its connection closes (_read_what_was_sent).
DRAIN_MOST = 32 * 1024 * 1024
DRAIN_SECONDS = 5
COOKIE = "tw_session"
DEFAULT_PORT = 9135
APP_DIR = Path(__file__).with_name("app")
APP_FILES = {
    "index.html": "text/html; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
    "sw.js": "text/javascript; charset=utf-8",
    "manifest.webmanifest": "application/manifest+json",
    "icon-192.png": "image/png",
    "icon-512.png": "image/png",
    "icon-maskable-512.png": "image/png",
    "cinzel-latin.woff2": "font/woff2",
}
# The app's own views, each a deep link that loads the shell. needs-you, work
# and room are the tabs' first names (before Decisions, Board and Rooms), kept
# so an old alert or home screen link still opens.
APP_VIEWS = re.compile(r"^(|decisions|board|tasks|rooms|bots|bramble|settings|needs-you|work|room|"
                       r"decisions/[A-Za-z0-9_-]{1,64}|bots/[a-z0-9][a-z0-9_-]{0,63}|bots/[a-z0-9][a-z0-9_-]{0,63}/s/[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}|"
                       r"rooms/[A-Za-z0-9_-]{1,64}|"
                       r"hermes/(?:me|one)|hermes/(?:me|one)/[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}|hidden/(?:me|one))$")
APP_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
           "font-src 'self'; manifest-src 'self'; worker-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
# The service worker's own policy: it fetches only this origin, to keep the shell,
# and its alerts' icon is this origin's too.
SW_CSP = "default-src 'none'; connect-src 'self'; img-src 'self'"
# Data the phone reads only while mobile_read is on. Signing in, adding a
# passkey and signing out work with it off, so the phone can be set up first.
APP_DATA = {("GET", "cards"), ("GET", "changes"), ("GET", "work"), ("GET", "room"), ("GET", "chat"), ("GET", "push"),
            ("GET", "own"), ("POST", "own"), ("POST", "voice"),
            ("GET", "tasks"), ("POST", "bots")}
# What an own-Hermes connector (own_connector.py) posts, with its own token.
OWN_CONNECTOR = ("claim", "result", "feed", "page", "reacted", "session_done", "attachment", "tasks", "control",
                 "turns", "wait", "job_done", "rewound", "tail")
# A file or photo for a message to his own Hermes, a Bot or a room comes as its own bytes, not JSON (own.py
# and chat.py attach). A room's chat is its room id.
ATTACH_PATH = re.compile(r"^" + re.escape("/api/v1") + r"/(own/[a-z]+|chat/[A-Za-z0-9_-]{1,64})/attach$")
# A recording to dictate from comes as its own bytes too (voice.py).
VOICE_PATH = "/api/v1/voice/transcribe"


class Raw:
    """Bytes to answer with as they are (a file for an own-Hermes connector), never as JSON."""
    def __init__(self, body: bytes):
        self.body = body
SECURITY_HEADERS = {
    "Content-Type": "application/json; charset=utf-8",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
}


class Api:
    """Turns one request into one response. Each thread keeps its own store connection."""

    def __init__(self, db_path, workspace: str, *, origin: str | None = None,
                 clock: Callable[[], datetime] = now_utc):
        self.db_path = db_path
        self.workspace = workspace
        self.origin = origin
        self.clock = clock
        self.voice_socket = VOICE_SOCKET  # the voice worker's (tests point it at their own)
        self.policy_socket = POLICY_SOCKET  # tw-policy's, for the Bots' switches (bot_switch.py)
        # The server answers each request on a new thread, so a connection belongs to
        # a request, not to a thread: a request leases one and gives it back, and at
        # most IDLE are kept open between requests. Keeping one per thread left every
        # finished thread's connection open until the core ran out of files (1 Nov).
        self._idle: list[DecisionCore] = []
        self._lock = threading.Lock()
        self._closed = False
        with self._lease() as core:
            row = core.s.db.execute("SELECT id FROM workspaces WHERE name = ?", (workspace,)).fetchone()
        if not row:
            self.close()
            raise CoreError(500, "no_workspace", f"no workspace named {workspace}; run the init command first")
        self.ws = row["id"]

    IDLE = 4

    @contextmanager
    def _lease(self) -> Iterator[DecisionCore]:
        with self._lock:
            core = self._idle.pop() if self._idle else None
        if core is None:
            core = DecisionCore(Store(self.db_path, clock=self.clock))
        try:
            yield core
        finally:
            with self._lock:
                # A connection still inside a transaction is never handed to the next request.
                keep = not self._closed and len(self._idle) < self.IDLE and not core.s.db.in_transaction
                if keep:
                    self._idle.append(core)
            if not keep:
                core.s.close()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            idle, self._idle = self._idle, []
        for core in idle:
            core.s.close()

    # ── one request ───────────────────────────────────────────────────────

    def handle(self, method: str, target: str, headers: dict[str, str], body: bytes) -> tuple[int, dict, bytes]:
        headers = {k.lower(): v for k, v in headers.items()}
        extra: dict[str, str] = {}
        try:
            url = urlsplit(target)
            if len(body) > body_limit(url.path):
                raise CoreError(413, "too_big", "the request body is too big")
            if url.path == "/" and method == "GET":
                return 302, {**SECURITY_HEADERS, "Location": "/m/"}, b"{}"
            if url.path.startswith("/m/"):
                return self._static(method, url.path[3:])
            parts = [p for p in url.path.split("/") if p]
            if parts[:2] != ["api", "v1"]:
                raise CoreError(404, "no_route", "no such route")
            route = parts[2:]
            query = {k: v[-1] for k, v in parse_qs(url.query).items()}
            if method == "POST" and (ATTACH_PATH.match(url.path) or url.path == VOICE_PATH):
                data = {"_raw": body, "_type": headers.get("content-type", "")}
            else:
                data = self._json(body) if method == "POST" else {}
            status, out = self._route(method, route, query, headers, data, extra)
        except CoreError as exc:
            return _refusal(exc.status, exc.reason, str(exc), exc.detail)
        if isinstance(out, Raw):
            # Always a download's type: a file never runs or renders as anything on this origin.
            return status, {**SECURITY_HEADERS, **extra, "Content-Type": "application/octet-stream",
                            "Content-Disposition": "attachment"}, out.body
        return status, {**SECURITY_HEADERS, **extra}, json.dumps(out).encode("utf-8")

    def _static(self, method: str, rest: str) -> tuple[int, dict, bytes]:
        if method != "GET":
            return _refusal(405, "method", "the app's files are read with GET")
        name = rest if rest in APP_FILES else ("index.html" if APP_VIEWS.match(rest.rstrip("/")) else None)
        if name is None:
            return _refusal(404, "no_route", "no such file")
        body = (APP_DIR / name).read_bytes()
        headers = {"Content-Type": APP_FILES[name], "Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff",
                   "Referrer-Policy": "no-referrer", "Cross-Origin-Opener-Policy": "same-origin",
                   "Content-Security-Policy": {"index.html": APP_CSP, "sw.js": SW_CSP}.get(name, "default-src 'none'")}
        return 200, headers, body

    def _passkeys(self, core: DecisionCore) -> Passkeys:
        return Passkeys(core.s, self.origin)

    def _exact_origin(self, headers: dict) -> None:
        if not self.origin or headers.get("origin") != self.origin:
            raise CoreError(403, "origin", "this is only for the app, from its exact origin")

    def _app_session(self, s, extra: dict) -> None:
        extra["Set-Cookie"] = f"{COOKIE}={s.token}; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age={7 * 86400}"

    @staticmethod
    def _json(body: bytes) -> dict:
        if not body:
            return {}
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise CoreError(400, "bad_json", "the body is not JSON") from None
        if not isinstance(data, dict):
            raise CoreError(400, "bad_json", "the body is a JSON object")
        return data

    def _route(self, method, route, query, headers, data, extra):
        with self._lease() as core:
            return self._route_with(core, method, route, query, headers, data, extra)

    def _route_with(self, core, method, route, query, headers, data, extra):
        if method == "POST" and route == ["pair"]:
            return self._pair(core, headers, data, extra)
        if method not in ("GET", "POST"):
            raise CoreError(405, "method", "GET or POST only")
        if route[:2] == ["own", "one"] and Feeds(core.s).one_retired(self.ws):
            raise CoreError(404, "no_gateway", "there is no such gateway")
        if method == "POST" and len(route) == 3 and route[0] == "own" and route[2] in OWN_CONNECTOR:
            if "cookie" in headers or headers.get("origin") is not None:
                raise CoreError(403, "not_a_feed", "an own-Hermes connector runs beside that Hermes, not in a browser")
            token, own = _bearer(headers.get("authorization", "")), OwnChat(core.s)
            if route[2] == "feed":
                return 200, own.feed(self.ws, route[1], token, data)
            if route[2] == "page":
                return 200, own.page_post(self.ws, route[1], token, data)
            if route[2] == "reacted":
                return 200, own.reacted(self.ws, route[1], token, data)
            if route[2] == "session_done":
                return 200, own.session_done(self.ws, route[1], token, data)
            if route[2] == "rewound":
                return 200, own.rewound(self.ws, route[1], token, data)
            if route[2] == "tasks":
                return 200, own.tasks(self.ws, route[1], token, data)
            if route[2] == "control":
                return 200, own.control_post(self.ws, route[1], token, data)
            if route[2] == "job_done":
                return 200, own.job_post(self.ws, route[1], token, data)
            if route[2] == "tail":
                return 200, own.tail_post(self.ws, route[1], token, data)
            if route[2] == "turns":
                return 200, own.turns(self.ws, route[1], token, data)
            if route[2] == "wait":
                return 200, own.wait(self.ws, route[1], token, data)
            if route[2] == "attachment":
                return 200, Raw(own.attachment(self.ws, route[1], token, data.get("id"))[1])
            if route[2] == "claim":
                # Tailscale Serve sets X-Forwarded-For to the tailnet address the connector posts from
                # (and replaces any it was sent); the core reads the tailnet's view of that machine.
                return 200, own.claim(self.ws, route[1], token, data.get("limit", 3), data.get("ready", False),
                                      str(data.get("why", "")), data.get("state"), headers.get("x-forwarded-for"),
                                      {k: data.get(k) for k in ("commit", "busy", "parallel", "busy_for", "updating",
                                                                "update_why", "turns")})
            return 200, own.result(self.ws, route[1], token, str(data.get("id", "")), str(data.get("outcome", "")),
                                   str(data.get("ref", "")), str(data.get("reason", "")), data.get("session_id"),
                                   data.get("reply"), data.get("settled", False))
        if method == "POST" and len(route) == 2 and route[0] in ("feeds", "connector", "push-worker"):
            if "cookie" in headers or headers.get("origin") is not None:
                raise CoreError(403, "not_a_feed", "a feed, the connector or the push worker comes from the VM, "
                                                   "not a browser")
            token = _bearer(headers.get("authorization", ""))
            if route[0] == "feeds":
                return 200, Feeds(core.s).put(self.ws, route[1], token, data)
            if route[0] == "push-worker":
                push = Push(core.s)
                if route[1] == "hello":
                    return 200, push.hello(self.ws, token, str(data.get("vapid_public", "")),
                                           str(data.get("seal_public", "")))
                if route[1] == "claim":
                    return 200, push.claim(self.ws, token, data.get("limit", 20))
                if route[1] == "result":
                    return 200, push.result(self.ws, token, str(data.get("id", "")), data.get("results"))
                raise CoreError(404, "no_route", "no such route")
            if route[1] == "pages":
                return 200, Chat(core.s).page_requests(self.ws, token)
            if route[1] == "live":
                return 200, Chat(core.s).live(self.ws, token, data)
            if route[1] == "control":
                return 200, Chat(core.s).control_post(self.ws, token, data)
            if route[1] == "tasks":
                return 200, Chat(core.s).tasks(self.ws, token, data)
            if route[1] == "page":
                return 200, Chat(core.s).page_post(self.ws, token, data)
            if route[1] == "claim":
                return 200, Chat(core.s).claim(self.ws, token, data.get("limit", 7), data.get("parked"))
            if route[1] == "reacted":
                return 200, Chat(core.s).reacted(self.ws, token, data)
            if route[1] == "rewound":
                return 200, Chat(core.s).rewound(self.ws, token, data)
            if route[1] == "job_done":
                return 200, Chat(core.s).job_post(self.ws, token, data)
            if route[1] == "doing":
                return 200, Chat(core.s).doing(self.ws, token, data)
            if route[1] == "turns":
                return 200, Chat(core.s).turns(self.ws, token, data)
            if route[1] == "wait":
                return 200, Chat(core.s).wait(self.ws, token, data)
            if route[1] == "attachment":
                return 200, Raw(Chat(core.s).attachment(self.ws, token, data.get("id")))
            if route[1] == "result":
                return 200, Chat(core.s).result(self.ws, token, str(data.get("id", "")), str(data.get("outcome", "")),
                                                str(data.get("ref", "")), str(data.get("reason", "")),
                                                data.get("settled", False))
            raise CoreError(404, "no_route", "no such route")
        if method == "GET" and route == ["sign-in", "state"]:
            # Before any session: which sign-in screen to show. One yes or no, never names or ids.
            return 200, {"passkeys": core.auth.has_passkey(self.ws)}
        if method == "POST" and route == ["passkeys", "sign-in", "options"]:
            self._exact_origin(headers)
            key = data.get("phone_key")
            if key is not None and not isinstance(key, str):
                raise CoreError(400, "bad_field", "phone_key is a credential id")
            return 200, self._passkeys(core).sign_in_options(self.ws, key)
        if method == "POST" and route == ["passkeys", "sign-in", "failed"]:
            self._exact_origin(headers)
            self._passkeys(core).browser_failed(self.ws, data)
            return 200, {}
        if method == "POST" and route == ["passkeys", "sign-in"]:
            self._exact_origin(headers)
            keys = self._passkeys(core)
            dev, sess = keys.sign_in(self.ws, data.get("credential"))
            self._app_session(sess, extra)
            return 200, {"device_id": dev, "csrf": sess.csrf, "expires_at": sess.expires_at,
                         "accepted": keys.accepted(self.ws, dev)}
        if method == "POST" and route == ["recovery-sign-in"]:
            self._exact_origin(headers)
            label = str(data.get("label", ""))[:80] or "phone (recovery code)"
            sess = core.auth.sign_in_with_recovery_code(self.ws, str(data.get("code", "")), None, new_phone=label)
            self._app_session(sess, extra)
            return 200, {"csrf": sess.csrf, "expires_at": sess.expires_at}
        # A new CSRF token is the one write that cannot carry the old one (the app lost
        # it on a reload); it still needs the cookie and the exact Origin.
        rotate = method == "POST" and route == ["csrf"]
        p = self._principal(core, headers, write=(method == "POST"), csrf=not rotate)
        app = "cookie" in headers or p.device_kind == "phone"
        if app and (method, route[0] if route else "") in APP_DATA and not core.s.flag(self.ws, "mobile_read"):
            raise CoreError(423, "mobile_read_off", "the phone app is off for now")
        if method == "GET" and route == ["me"]:
            return 200, {"kind": p.kind, "device_id": p.device_id, "device_kind": p.device_kind,
                         "fresh": p.fresh, "workspace": self.workspace,
                         "one_available": not Feeds(core.s).one_retired(self.ws)}
        if method == "GET" and route == ["cards"]:
            return 200, {"cards": core.needs_you(p), "seq": self._seq(core)}
        if method == "GET" and len(route) == 2 and route[0] == "cards":
            return 200, core.get_card(p, route[1])
        if method == "GET" and len(route) == 3 and route[0] == "cards" and route[2] == "artifact":
            rev = query.get("revision")
            return 200, core.artifact(p, route[1], int(rev) if rev and rev.isdigit() else None)
        if method == "GET" and route == ["changes"]:
            since = query.get("since", "0")
            return 200, self._changes(core, int(since) if since.isdigit() else 0)
        if method == "POST" and len(route) == 3 and route[0] == "cards" and route[2] == "answer":
            # The same command from Desktop and the phone (07 step 4): DecisionCore.answer checks it all.
            # His own words instead of an option (#107) come as `words`, with no option.
            words = data.get("words")
            return 200, core.answer(
                p, decision_id=route[1], option_key=str(data.get("option_key", "")),
                words=words if words is None or isinstance(words, str) else "",
                revision=_int(data, "revision"), attention_revision=_int(data, "attention_revision"),
                artifact_sha256=str(data.get("artifact_sha256", "")),
                idempotency_key=str(data.get("idempotency_key", "")), note=str(data.get("note", ""))[:2000])
        if method == "GET" and route in (["work"], ["room"]):
            return 200, Feeds(core.s).get(self.ws, route[0])
        if method == "GET" and route == ["push"]:
            return 200, Push(core.s).state(p)
        if method == "POST" and route == ["push", "subscribe"]:
            self._exact_origin(headers)
            return 200, Push(core.s).subscribe(p, data.get("subscription"))
        if method == "POST" and route == ["push", "unsubscribe"]:
            return 200, Push(core.s).unsubscribe(p)
        if method == "POST" and route == ["push", "denied"]:
            return 200, Push(core.s).denied(p)
        if method == "GET" and route == ["tasks"]:
            return 200, Chat(core.s).tasks_view(p)
        if method == "GET" and route == ["chat"]:
            return 200, BotSwitches(self.policy_socket).on_summary(Chat(core.s).summary(p))
        if method == "POST" and len(route) == 3 and route[0] == "bots" and route[2] == "switch":
            return 200, BotSwitches(self.policy_socket).set(core, p, route[1], data.get("on"))
        if method == "GET" and len(route) == 2 and route[0] == "turns":
            return 200, Chat(core.s).turn_live(p, route[1], query.get("after"), query.get("wait"))
        if method == "GET" and len(route) == 3 and route[0] == "chat" and route[2] == "messages":
            return 200, Chat(core.s).page(p, route[1], before=query.get("before"), wait=query.get("wait"),
                                          session=query.get("session"), thread=query.get("thread"))
        if method == "POST" and len(route) == 3 and route[0] == "chat" and route[2] == "react":
            return 200, Chat(core.s).react(p, route[1], data.get("message_id"), data.get("emoji"))
        if method == "POST" and len(route) == 3 and route[0] == "chat" and route[2] == "attach":
            return 200, Chat(core.s).attach(p, route[1], query.get("name"), data.get("_type"), data.get("_raw"))
        if method == "POST" and len(route) == 3 and route[0] == "chat" and route[2] == "unattach":
            return 200, Chat(core.s).unattach(p, route[1], data.get("id"))
        if method == "POST" and len(route) == 3 and route[0] == "chat" and route[2] == "rewind":
            return 200, Chat(core.s).rewind(p, route[1], data.get("op"), data.get("message_id"),
                                            data.get("idempotency_key"), session=data.get("session"))
        if method == "POST" and len(route) == 3 and route[0] == "chat" and route[2] == "jobs":
            return 200, Chat(core.s).job_set(p, route[1], data)
        if len(route) == 3 and route[0] == "chat" and route[2] == "control":
            if method == "GET":
                return 200, Chat(core.s).control(p, route[1], wait=query.get("wait"))
            return 200, Chat(core.s).control_set(p, route[1], data)
        if len(route) == 2 and route[0] == "chat":
            if method == "GET":
                return 200, BotSwitches(self.policy_socket).on_chat(
                    Chat(core.s).view(p, route[1], session=query.get("session")))
            return 200, Chat(core.s).send(p, route[1], data.get("text"), data.get("idempotency_key"), data.get("answer"),
                                          session=data.get("session"), attachments=data.get("attachments"),
                                          rewind=data.get("rewind"), rewind_to=data.get("rewind_to"),
                                          thread=data.get("thread"))
        if method == "GET" and route == ["own"]:
            return 200, OwnChat(core.s).summary(p)
        if method == "GET" and len(route) == 2 and route[0] == "own":
            return 200, OwnChat(core.s).chats(p, route[1])
        if method == "GET" and len(route) == 3 and route[0] == "own" and route[2] == "chats":
            return 200, OwnChat(core.s).page(p, route[1], "chats", before=query.get("before"), q=query.get("q"),
                                             wait=query.get("wait"))
        if method == "GET" and len(route) == 4 and route[0] == "own" and route[2] == "chats" and route[3] == "archived":
            return 200, OwnChat(core.s).page(p, route[1], "archived", before=query.get("before"),
                                             wait=query.get("wait"))
        if method == "POST" and len(route) == 3 and route[0] == "own" and route[2] == "jobs":
            return 200, OwnChat(core.s).job_set(p, route[1], data)
        if method == "POST" and len(route) == 3 and route[0] == "own" and route[2] == "session":
            return 200, OwnChat(core.s).session(p, route[1], data.get("session_id"), data.get("op"),
                                                data.get("title"), data.get("idempotency_key"))
        if (method == "GET" and len(route) == 6 and route[0] == "own" and route[2] == "chats"
                and route[4] == "subagents"):
            return 200, OwnChat(core.s).subagent_tail(p, route[1], route[3], route[5], wait=query.get("wait"))
        if len(route) == 5 and route[0] == "own" and route[2] == "chats" and route[4] == "control":
            if method == "GET":
                return 200, OwnChat(core.s).control(p, route[1], route[3], wait=query.get("wait"))
            return 200, OwnChat(core.s).control_set(p, route[1], route[3], data)
        if method == "GET" and len(route) == 5 and route[0] == "own" and route[2] == "chats" and route[4] == "messages":
            return 200, OwnChat(core.s).page(p, route[1], "messages", chat=route[3], before=query.get("before"),
                                             wait=query.get("wait"))
        if method == "GET" and len(route) == 3 and route[0] == "own":
            return 200, OwnChat(core.s).view(p, route[1], route[2])
        if method == "POST" and len(route) == 3 and route[0] == "own" and route[2] == "react":
            return 200, OwnChat(core.s).react(p, route[1], data.get("session_id"), data.get("message_id"),
                                              data.get("emoji"))
        if method == "POST" and len(route) == 3 and route[0] == "own" and route[2] == "rewind":
            return 200, OwnChat(core.s).rewind(p, route[1], data.get("session_id"), data.get("op"),
                                               data.get("message_id"), data.get("idempotency_key"))
        if method == "POST" and len(route) == 3 and route[0] == "own" and route[2] == "turn":
            return 200, OwnChat(core.s).turn_order(p, route[1], data)
        if method == "POST" and len(route) == 3 and route[0] == "own" and route[2] == "send":
            return 200, OwnChat(core.s).send(p, route[1], data.get("session_id"), data.get("new"),
                                             data.get("text"), data.get("idempotency_key"),
                                             data.get("reply_to"), data.get("quote"), data.get("quote_by"),
                                             data.get("attachments"), data.get("rewind"), data.get("rewind_to"),
                                             data.get("folder"))
        if method == "POST" and route == ["voice", "transcribe"]:
            return 200, Voice(self.voice_socket).transcribe(p, data.get("_type"), data.get("_raw") or b"")
        if method == "POST" and len(route) == 3 and route[0] == "own" and route[2] == "attach":
            return 200, OwnChat(core.s).attach(p, route[1], query.get("name"), data.get("_type"), data.get("_raw"))
        if method == "POST" and len(route) == 3 and route[0] == "own" and route[2] == "unattach":
            return 200, OwnChat(core.s).unattach(p, route[1], data.get("id"))
        if method == "POST" and route == ["csrf"]:
            if "cookie" not in headers:
                raise CoreError(400, "not_the_app", "only the app's cookie session asks for a new CSRF token")
            return 200, {"csrf": core.auth.rotate_csrf(p)}
        if method == "GET" and route == ["passkeys"]:
            keys = self._passkeys(core)
            return 200, {"passkeys": keys.list(p), "sign_ins": keys.sign_ins(p)}
        if method == "POST" and route == ["passkeys", "register", "options"]:
            self._exact_origin(headers)
            return 200, self._passkeys(core).register_options(p, on_phone=data.get("on_phone") is True)
        if method == "POST" and route == ["passkeys", "register"]:
            self._exact_origin(headers)
            return 200, self._passkeys(core).register(p, data.get("credential"), str(data.get("label", ""))[:80],
                                                      on_phone=data.get("on_phone") is True)
        if method == "POST" and len(route) == 3 and route[0] == "passkeys" and route[2] == "revoke":
            self._passkeys(core).revoke(p, route[1])
            return 200, {"revoked": route[1]}
        if method == "POST" and route == ["sign-out"]:
            core.auth.revoke_session(p)
            if "cookie" in headers:
                extra["Set-Cookie"] = f"{COOKIE}=; Max-Age=0; Path=/; Secure; HttpOnly; SameSite=Lax"
            return 200, {"signed_out": True}
        if method == "POST" and route == ["pairing-codes"]:
            kind = str(data.get("device_kind", ""))
            if kind not in ("phone", "desktop"):
                raise CoreError(400, "device_kind", "a device is a phone or a desktop")
            return 200, core.auth.new_pairing_code(p, kind, str(data.get("label", ""))[:80] or kind)
        if method == "POST" and route == ["recovery-codes"]:
            return 200, {"codes": core.auth.new_recovery_codes(p)}
        raise CoreError(404, "no_route", "no such route")

    # ── who is asking ─────────────────────────────────────────────────────

    def _principal(self, core: DecisionCore, headers: dict, *, write: bool, csrf: bool = True) -> Principal:
        bearer = _bearer(headers.get("authorization", ""))
        cookie = _cookie(headers.get("cookie", ""))
        if bearer and cookie:
            raise CoreError(400, "two_sessions", "send a session one way, not two")
        origin = headers.get("origin")
        if cookie is not None:
            if write and (not self.origin or origin != self.origin):
                raise CoreError(403, "origin", "a write from the app needs its exact origin")
        elif origin is not None and origin != self.origin:
            raise CoreError(403, "origin", "that origin may not call the core")
        p = core.auth.authenticate(bearer or cookie, hermes_principal=headers.get("x-tw-hermes-principal"))
        if p.workspace_id != self.ws:
            raise CoreError(401, "signed_out", "that session is for another workspace")
        if write and csrf:
            core.auth.check_csrf(p, headers.get("x-csrf-token"))
        return p

    def _pair(self, core: DecisionCore, headers: dict, data: dict, extra: dict):
        origin = headers.get("origin")
        if origin is not None and (not self.origin or origin != self.origin):
            raise CoreError(403, "origin", "that origin may not pair a device")
        dev, s = core.auth.redeem_pairing_code(self.ws, str(data.get("code", "")),
                                               hermes_principal=headers.get("x-tw-hermes-principal"))
        if origin is not None:  # the phone: the session goes only in the cookie
            self._app_session(s, extra)
            return 200, {"device_id": dev, "csrf": s.csrf, "expires_at": s.expires_at}
        return 200, {"device_id": dev, "token": s.token, "csrf": s.csrf, "expires_at": s.expires_at}

    # ── polling ───────────────────────────────────────────────────────────

    def _seq(self, core: DecisionCore) -> int:
        row = core.s.db.execute("SELECT max(seq) FROM events").fetchone()
        return int(row[0] or 0)

    def _changes(self, core: DecisionCore, since: int) -> dict:
        rows = core.s.db.execute("SELECT DISTINCT subject FROM events WHERE seq > ? AND workspace_id = ? "
                                 "AND (kind LIKE 'decision.%' OR kind = 'work.done')", (since, self.ws)).fetchall()
        return {"seq": self._seq(core), "changed": [r[0] for r in rows]}


def body_limit(path: str) -> int:
    if ATTACH_PATH.match(path):
        return MAX_ATTACHMENT
    if path == VOICE_PATH:
        return MAX_AUDIO
    feed = (path.startswith(PREFIX + "/feeds/") or path == PREFIX + "/connector/page"
            or (path.startswith(PREFIX + "/own/") and path.endswith(("/feed", "/page"))))
    return MAX_FEED_BYTES if feed else MAX_REQUEST_BYTES


def _refusal(status: int, reason: str, message: str, detail: dict | None = None) -> tuple[int, dict, bytes]:
    out = {"error": reason, "message": message, "detail": detail or {}}
    return status, dict(SECURITY_HEADERS), json.dumps(out).encode("utf-8")


def _int(data: dict, key: str) -> int:
    v = data.get(key)
    if not isinstance(v, int) or isinstance(v, bool):
        raise CoreError(400, "bad_field", f"{key} is a whole number")
    return v


def _bearer(value: str) -> str | None:
    scheme, _, token = value.partition(" ")
    if scheme.lower() != "bearer":
        return None
    return token.strip() or None


def _cookie(value: str) -> str | None:
    for part in value.split(";"):
        name, _, v = part.strip().partition("=")
        if name == COOKIE and v:
            return v
    return None


class _Handler(BaseHTTPRequestHandler):
    api: Api
    server_version = "tw-decide"
    sys_version = ""

    def _do(self) -> None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        refused = not 0 <= length <= body_limit(urlsplit(self.path).path)
        if refused:
            # The body is not read, so the connection cannot be used again.
            self.close_connection = True
            status, headers, out = _refusal(413, "too_big", "the request body is too big")
        else:
            body = self.rfile.read(length) if length else b""
            status, headers, out = self.api.handle(self.command, self.path, dict(self.headers.items()), body)
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)
        if refused:
            self._read_what_was_sent(length)

    def _read_what_was_sent(self, length: int) -> None:
        """Reads the refused body before the socket closes, so the client gets the 413.

        A socket closed with bytes it has not read sends a reset, not a close,
        and the client loses the answer while it is still sending the body
        (WinError 10053 on Windows). So the answer is finished first, then the
        body the client promised is read and dropped. Up to DRAIN_MOST bytes and
        DRAIN_SECONDS: a client that promises more is not waited for.
        """
        try:
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_WR)
            end = time.monotonic() + DRAIN_SECONDS
            left = min(max(length, 0), DRAIN_MOST)
            while left > 0 and (wait := end - time.monotonic()) > 0:
                self.connection.settimeout(wait)
                got = self.rfile.read1(min(left, 65536))
                if not got:
                    break
                left -= len(got)
        except OSError:
            pass  # the client went first: there is nothing left to read

    do_GET = _do
    do_POST = _do
    do_PUT = _do
    do_DELETE = _do
    do_PATCH = _do

    def log_message(self, fmt, *args) -> None:
        # Logs nothing: a request line can carry ids, and a header a session.
        pass


def make_server(api: Api, host: str = "127.0.0.1", port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    if host not in ("127.0.0.1", "::1"):
        raise CoreError(500, "not_loopback", f"the core listens on loopback only, not {host}")
    handler = type("Handler", (_Handler,), {"api": api})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server

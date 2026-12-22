"""Turning a Bot off and on from the app (Patrick, 22 Dec 2026: "also add a switch in our hermes app for me
to turn them on and off").

Whether a Bot is off is kept in one place, tw-policy's own store (thornswood_brokers/policy_service.py
`bots_off`), because tw-policy is what admits every model turn: a chat, a brief, a continuation and a
scheduled job all ask it. So the core keeps no copy. It asks tw-policy what is off each time the app reads
the Bots, and hands Patrick's tap on, on tw-policy's socket as the core's own user, which may ask these
three things there and nothing else.

Off, a Bot starts no new turn. One already running finishes, so its work is saved; its claims stay, and
what is sent to it waits until it is on. An `until` turns it on again by itself at that time.

Bramble has no switch: it gives out the work, merges and opens Patrick's cards, and he kept it out of the
pause he asked for the same day.
"""

from __future__ import annotations

import sys

from .auth import Principal
from .core import DecisionCore
from .store import CoreError
from .wakes import BOTS_GW

SOCKET = "/run/tw-brokers/policy.sock"  # policy.yaml brokers.sockets.policy
TIMEOUT = 5
ALWAYS_ON = ("bramble",)
WHY = "Patrick turned it off in the Hermes app"


class BotSwitches:
    def __init__(self, path: str = SOCKET):
        self.path = path

    def _ask(self, op: str, args: dict | None = None):
        if sys.platform == "win32":  # no Unix sockets there, and the broker code does not load
            raise CoreError(503, "switch_failed", "tw-policy runs only on the Bots' machine")
        from thornswood_brokers.wire import Refused, call
        try:
            return call(self.path, op, args or {}, timeout=TIMEOUT)
        except Refused as e:
            raise CoreError(503, "switch_failed", str(e)) from None

    def _states(self) -> dict[str, dict]:
        """Each Bot with a switch: whether it is on, and when an off one comes on by itself (None: when he
        turns it on). `finishing`: it is off and its last turn still runs."""
        got = self._ask("bots_switched")
        bots = got.get("bots") if isinstance(got, dict) else None
        if not isinstance(bots, dict):
            raise CoreError(502, "switch_failed", "tw-policy did not say which Bots are off")
        return {bot: {"on": not s.get("off"), "until": s.get("until") if s.get("off") else None,
                      "finishing": bool(s.get("off") and s.get("running"))}
                for bot, s in bots.items() if bot not in ALWAYS_ON and isinstance(s, dict)}

    def on_summary(self, summary: dict) -> dict:
        """The Bots list with each Bot's switch. When tw-policy does not answer, no switch is shown and
        `switch_error` says why: never a guess at which are off."""
        try:
            states = self._states()
        except CoreError as e:
            return dict(summary, switch_error=str(e))
        return dict(summary, bots=[dict(b, switch=states.get(b["bot"])) for b in summary["bots"]])

    def on_chat(self, view: dict) -> dict:
        """One open chat with its Bot's switch, for the dot in its bar, or `switch_error` as the list has it."""
        if view.get("kind") != "bot":
            return view
        try:
            return dict(view, switch=self._states().get(view["target"]))
        except CoreError as e:
            return dict(view, switch_error=str(e))

    def set(self, core: DecisionCore, p: Principal, bot: str, on) -> dict:
        if p.kind != "patrick":
            raise CoreError(403, "not_patrick", f"only Patrick turns a Bot on or off; {p.label} cannot")
        if not isinstance(on, bool):
            raise CoreError(400, "bad_field", "on is true or false")
        if not core.s.db.execute("SELECT 1 FROM bot_bindings WHERE workspace_id = ? AND bot = ?",
                                 (p.workspace_id, bot)).fetchone():
            raise CoreError(404, "no_bot", "that is not one of the Bots")
        if bot in ALWAYS_ON:
            raise CoreError(409, "always_on", f"{bot.capitalize()} has no switch: it gives out the work and merges")
        if on:
            self._ask("bots_on", {"bots": [bot]})
        else:
            self._ask("bots_off", {"bots": [bot], "until": None, "why": WHY})
        with core.s.tx() as db:
            core.s.event(db, p.workspace_id, "bot.switched", bot, "patrick", {"on": on, "device": p.device_id})
            if on:  # what waited for it goes now, not on the connector's next look
                core.s.wake(p.workspace_id, BOTS_GW)
        return {"bot": bot, "switch": self._states().get(bot)}

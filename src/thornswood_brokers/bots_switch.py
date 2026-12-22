"""tw-bots, as root on the VM: turn Bots off and on, and show which are off.

It asks tw-policy (bots_off, bots_on, bots_switched), which holds the state and
refuses a new model turn to a Bot that is off. No Bot can ask for either change.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

from thornswood_guard.policy import Policy

from .wire import Refused, call

MOUNTAIN = ZoneInfo("America/Denver")


def mountain(text: str) -> datetime:
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=MOUNTAIN)
    except ValueError:
        raise argparse.ArgumentTypeError('a Mountain date and time, like "2026-12-23 12:00"') from None


def lines(bots: dict) -> list[str]:
    return [f"{row['says']} ({row['why']})" if row["off"] else f"{bot.capitalize()} is on" for bot, row in bots.items()]


def main(argv: list[str], ask=None, say=print) -> int:
    policy = Policy.load()
    parser = argparse.ArgumentParser(prog="tw-bots", description="Turn Bots off and on, and show which are off.")
    do = parser.add_subparsers(dest="do", required=True)
    off = do.add_parser("off", help="No new turn starts for these Bots; a running one finishes.")
    off.add_argument("bots", nargs="+", choices=list(policy.bots), metavar="bot")
    off.add_argument("--until", type=mountain, help='Mountain time, "2026-12-23 12:00". Left out: until turned on.')
    off.add_argument("--why", required=True)
    on = do.add_parser("on", help="These Bots work again.")
    on.add_argument("bots", nargs="+", choices=list(policy.bots), metavar="bot")
    do.add_parser("show", help="Which Bots are off, and until when.")
    args = parser.parse_args(argv)
    if ask is None:
        if os.geteuid() != 0:
            say("STOP: run it as root: sudo /opt/thornswood-hermes/bin/tw-bots")
            return 1
        path = policy.data["brokers"]["sockets"]["policy"]["path"]

        def ask(op, body):
            return call(path, op, body, timeout=15)
    try:
        if args.do == "off":
            got = ask("bots_off", {"bots": args.bots, "why": args.why,
                                   "until": args.until.isoformat() if args.until else None})
        elif args.do == "on":
            got = ask("bots_on", {"bots": args.bots})
        else:
            got = ask("bots_switched", {})
    except Refused as e:
        say(f"STOP: {e}")
        return 1
    for line in lines(got["bots"]):
        say(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

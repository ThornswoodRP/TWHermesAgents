"""Prepare one distinct next issue per specialist using a shared board read."""

import logging
import time
from threading import Event, Lock
from typing import Callable

from thornswood_guard.worker_slot import AREAS, BRAMBLES_OWN, working

from .github_api import GitHubError

REFRESH_SECONDS = 300
MAX_AGE = 2 * REFRESH_SECONDS
logger = logging.getLogger(__name__)


def _ref(row):
    return row["repo"], row["number"]


class NextIssues:
    def __init__(self, read_board: Callable[[dict], dict], workers, *, clock=time.monotonic):
        self.read_board = read_board
        self.workers = tuple(workers)
        self.clock = clock
        self.lock = Lock()
        self.fetched_at = None
        self.groups = {}
        self.next = {}
        self.claims = {}

    def refresh(self):
        started = self.clock()
        selectors = {worker: {"areas": list(AREAS[worker])} for worker in self.workers}
        selectors["shared"] = {"not_areas": [*(area for areas in AREAS.values() for area in areas), *BRAMBLES_OWN]}
        result = self.read_board({"bot": "bramble", "eligible": True, "groups": selectors, "limit": 5})
        groups = {name: result["groups"][name]["issues"] for name in selectors}
        with self.lock:
            # A claim written during the paged read can be missing from that
            # snapshot. A local claim also removes the issue immediately.
            self.claims = {key: at for key, at in self.claims.items() if at >= started}
            self.groups, self.fetched_at = groups, started
            self._plan()

    def _plan(self):
        own = {worker: [row for row in self.groups[worker] if _ref(row) not in self.claims]
               for worker in self.workers}
        shared = [row for row in self.groups["shared"] if _ref(row) not in self.claims]
        used, planned = set(), {}
        # Give the workers with fewer direct matches first choice among their
        # own matches, then use the shared pool for everyone still without one.
        for worker in sorted(self.workers, key=lambda name: len(own[name])):
            row = next((row for row in own[worker] if _ref(row) not in used), None)
            if row is not None:
                planned[worker] = row
                used.add(_ref(row))
        others = (worker for worker in self.workers if worker not in planned)
        planned.update(zip(others, (row for row in shared if _ref(row) not in used)))
        self.next = {worker: {"repo": row["repo"], "number": row["number"]} for worker, row in planned.items()}

    def claimed(self, repo: str, number: int):
        with self.lock:
            self.claims[(repo, number)] = self.clock()
            if self.groups:
                self._plan()

    def for_worker(self, worker: str):
        with self.lock:
            if self.fetched_at is None or self.clock() - self.fetched_at >= MAX_AGE:
                return None
            row = self.next.get(worker)
            return row.copy() if row else None

    def run(self, stop: Event, policy: dict):
        from .wire import Refused

        while not stop.is_set():
            if policy["executor"] == "bramble" and working(time.time(), policy):
                try:
                    self.refresh()
                    logger.info("Prepared next issues for %s specialists", len(self.next))
                except (GitHubError, OSError, Refused, TimeoutError) as err:
                    logger.warning("Next issue refresh will retry (%s)", type(err).__name__)
            stop.wait(REFRESH_SECONDS)

"""In-memory home notification for a verified pair. Called under Pair.lock."""

import time
from datetime import datetime, timedelta, timezone
from math import ceil

JST = timezone(timedelta(hours=9))


def stamp():
    return datetime.now(JST).strftime("%H:%M")


class PairAlerts:
    def __init__(self):
        self.kind = "normal"
        self.at = None
        self.until = 0.0

    def timeout(self):
        if self.kind == "lost":
            return
        self.kind = "lost"
        self.at = stamp()
        self.until = 0.0

    def observe(self, matched):
        # Only the first successful exchange after an outage starts recovery.
        # A short wait for the acknowledgement of a normal save is not an outage.
        if self.kind == "lost":
            self.kind = "sync"
            self.at = stamp()
        if self.kind == "sync" and matched:
            self.kind = "ok"
            self.at = stamp()
            self.until = time.monotonic() + 30

    def status(self, node):
        if node not in ("a", "b"):
            raise ValueError("Unknown serving node")
        remaining = 0
        if self.kind == "ok":
            remaining = max(0, ceil(self.until - time.monotonic()))
            if not remaining:
                self.kind = "normal"
                self.at = None
        return dict(
            kind=self.kind, node=node, at=self.at or stamp(), remaining=remaining
        )

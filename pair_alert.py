"""A verified pair's volatile home notifications. Called under Pair.lock."""

import shutil
import time
from datetime import datetime, timedelta, timezone
from math import ceil
from pathlib import Path

JST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent  # the kit data filesystem
GIB = 1024**3
NODES = {"a": "A（1台目）", "b": "B（2台目）"}


def stamp():
    return datetime.now(JST).strftime("%H:%M")


def _reading(packet):
    """Never accept display strings, node IDs, or paths from the peer."""
    if isinstance(packet, dict):
        free, total = packet.get("free"), packet.get("total")
        if (type(free) is int and type(total) is int
                and 0 <= free <= total < 2**63 and total > 0):
            return {"free": free, "total": total}
    return {}


def _warning(node, packet):
    if not packet:
        return "unknown", NODES[node] + "　測定できません"
    free, total = packet["free"], packet["total"]
    if free >= 10 * GIB and 100 * free >= 15 * total:
        return None
    level = "critical" if free < 5 * GIB else "warn"
    # Do not round a value below a warning threshold up to the threshold.
    gib = free * 10 // GIB / 10
    percent = free * 1000 // total / 10
    return level, (
        f"{NODES[node]}　空き {gib:.1f} GiB / {total / GIB:g} GiB（{percent:.1f}%）"
    )


class PairAlerts:
    def __init__(self):
        self.kind = "normal"
        self.at = None
        self.until = 0.0
        self.peer_disk = None

    @staticmethod
    def disk_packet():
        """A failed stat must never block sync, election, or a user request."""
        try:
            usage = shutil.disk_usage(ROOT)
        except OSError:
            return {}
        return _reading({"free": usage.free, "total": usage.total})

    def observe_disk(self, packet):
        # Legacy peers omit the optional field. Never retain a stale reading.
        self.peer_disk = None if packet is None else _reading(packet)

    def _disk_status(self, node):
        readings = {node: self.disk_packet()}
        if self.kind != "lost" and self.peer_disk is not None:
            readings["b" if node == "a" else "a"] = self.peer_disk
        warnings = [
            row for key in sorted(readings)
            if (row := _warning(key, readings[key]))
        ]
        if not warnings:
            return None
        levels, lines = zip(*warnings)
        kind = next(k for k in ("critical", "warn", "unknown") if k in levels)
        return dict(kind=kind, at=stamp(), lines=list(lines))

    def timeout(self):
        self.peer_disk = None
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
        status = dict(kind=self.kind, node=node, at=self.at or stamp(), remaining=remaining)
        disk = self._disk_status(node)
        if disk:
            status["disk"] = disk
        return status

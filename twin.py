"""Two public beta nodes: prefer availability, never replace a divergent history."""

import asyncio
import fcntl
import json
import os
import re
import signal
import socket
import socketserver
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import duo_node as worker
import kit
from auto_pair import Handler, ThreadingHTTPServer, record
from duo_gate import LinkError, Pipe
from duo_node import decode, digest, encode, need
from twin_store import Store

ROOT = kit.ROOT / "twin"
SOCK = ROOT / "incoming.sock"
PROTO = "g5s-public-v1"
QUIET = 6.0
# Keep the worker's 60-second parent-inactivity safeguard intact.
PROBE_INTERVAL = 15.0
LIMIT = worker.FRAME_LIMIT


def run_worker(fd, folder):
    need(
        Path(folder).resolve().parent == ROOT and Path(folder).name.startswith("session-"),
        "worker path",
    )
    need(os.path.samestat(os.fstat(fd), os.stat(kit.ROOT / ".lock")), "lock")
    worker.ROOT = Path(folder)
    worker.STATE = worker.ROOT / "base.zip"
    worker.setup()
    from public_worker import PublicWorker

    asyncio.run(PublicWorker("a").run_pipe())


def peer_link():
    for name in ("host", "peer", "known_hosts"):
        path = ROOT / name
        need(
            path.is_file()
            and not path.is_symlink()
            and path.stat().st_uid == os.geteuid()
            and not path.stat().st_mode & (0o077 if name == "peer" else 0o022),
            "peer settings",
        )
    host = (ROOT / "host").read_text().strip()
    need(
        re.fullmatch(r"[a-zA-Z_][A-Za-z0-9_.-]{0,63}@[A-Za-z0-9][A-Za-z0-9.-]{0,252}", host), "host"
    )
    return Pipe(
        [
            "/usr/bin/ssh",
            "-F",
            "/dev/null",
            "-T",
            "-i",
            str(ROOT / "peer"),
            "-o",
            "UserKnownHostsFile=" + str(ROOT / "known_hosts"),
            "-o",
            "GlobalKnownHostsFile=/dev/null",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "UpdateHostKeys=no",
            "-o",
            "IdentityAgent=none",
            "-o",
            "ClearAllForwardings=yes",
            "-o",
            "ForwardAgent=no",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "PreferredAuthentications=publickey",
            "-o",
            "HostKeyAlgorithms=ssh-ed25519",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=2",
            "-o",
            "ServerAliveInterval=1",
            "-o",
            "ServerAliveCountMax=3",
            host,
            PROTO,
        ]
    )


def bridge():
    need(kit.ROLE.read_text().strip() == "b" and os.getenv("SSH_ORIGINAL_COMMAND") == PROTO, "peer")
    with socket.socket(socket.AF_UNIX) as s:
        s.connect(str(SOCK))
        with s.makefile("rb") as inp:
            while line := sys.stdin.buffer.readline(LIMIT):
                need(line.endswith(b"\n"), "invalid request")
                s.sendall(line)
                response = inp.readline(LIMIT)
                if not response:
                    return
                need(response.endswith(b"\n"), "invalid reply")
                sys.stdout.buffer.write(response)
                sys.stdout.buffer.flush()


class Frames(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(30)
        try:
            while line := self.rfile.readline(LIMIT):
                need(line.endswith(b"\n"), "incomplete frame")
                req = json.loads(line)
                # This handshake cannot elect a node, renew the lease or change data.
                if req["action"] == "ready":
                    need(req["args"] == {"protocol": PROTO}, "protocol")
                    self.wfile.write(json.dumps({"ready": PROTO}).encode() + b"\n")
                    continue
                need(req["action"] == "sync", "action")
                p = self.server.pair
                with p.lock:
                    result = p.receive(req["args"])
                wire = json.dumps(result, separators=(",", ":")).encode()
                need(len(wire) < LIMIT, "oversize reply")
                self.wfile.write(wire + b"\n")
        except (ConnectionError, TimeoutError):
            return
        except Exception as exc:
            record("frame_rejected", reason=type(exc).__name__)


class Pair:
    def __init__(self, role, guard):
        self.me = role
        self.other = "b" if role == "a" else "a"
        self.guard = guard
        self.lock = threading.Condition()
        self.end = threading.Event()
        self.store = Store(ROOT, role)
        self.boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        self.peer_boot = None
        self.seen = None
        self.acked = None
        self.failovers = 0
        self.active = None
        self.app = self.temp = None
        self.probe_due = 0.0
        self.connected = False
        self.remote_ready = False
        self.last_announcement = None
        self.link = None
        self.queue = {}
        self.answers = {}
        self.starting = False
        self.ready = True  # status is visible while joining, application access is gated separately
        self.trigger = threading.Event()
        self.alerts = kit.new_pair_alerts()
        self.delta = None
        if getattr(kit, "DELTA_SYNC", False):
            from delta_store import Exchange

            self.delta = Exchange(record)
        self.backups = None
        if getattr(kit, "PAIRED_BACKUPS", False):
            from kit_backup import BackupService

            self.backups = BackupService(kit, record)

    @property
    def changes(self):
        return len(self.store.chain) - 1

    @property
    def sample(self):
        return dict(
            node=self.me,
            messages=self.store.sample["messages"],
            attachments=self.store.sample["attachments"],
            mirrored=self.connected and not self.store.blocked and self.store.tip == self.acked,
            connected=self.connected,
            blocked=self.store.blocked,
            serving=self.app is not None,
            accepting=self.call(self.active, "health")["status"] == "up",
            tip=self.store.tip,
        )

    def announce(self, why):
        self.last_announcement = why
        gap = round(time.monotonic() - self.seen, 3) if self.seen is not None else None
        record(
            why,
            active=self.active,
            boot=self.boot,
            peer_boot=self.peer_boot,
            contact_gap=gap,
            **self.sample,
        )

    def discard(self):
        if self.backups:
            self.backups.discard()
        if self.app is not None:
            self.app.close()
            self.app = None
        if self.temp is not None:
            self.temp.cleanup()
            self.temp = None

    def elect(self, owner):
        if owner != self.active:
            previous = self.active
            self.active = owner
            if owner != self.me:
                self.discard()
            if previous == self.other and owner == self.me:
                self.failovers += 1
            self.announce("role_change")
            self.lock.notify_all()

    def warm(self, tip, blob):
        app = None
        temp = None
        try:
            temp = tempfile.TemporaryDirectory(dir=ROOT, prefix="session-")
            (Path(temp.name) / "base.zip").write_bytes(blob)
            app = Pipe(
                [str(kit.PYTHON), "-u", "twin.py", "worker", str(self.guard), temp.name],
                pass_fds=(self.guard,),
            )
            app.ask("begin", sha=digest(blob), limit=45)
            with self.lock:
                if (
                    not self.end.is_set()
                    and not self.store.blocked
                    and self.active == self.me
                    and self.store.tip == tip
                    and self.app is None
                ):
                    self.app, self.temp = app, temp
                    self.probe_due = time.monotonic() + PROBE_INTERVAL
                    app = temp = None
                    self.announce("serving")
        except Exception as exc:
            record("startup_failed", reason=type(exc).__name__)
            self.end.wait(3)
        finally:
            if app:
                app.close()
            if temp:
                temp.cleanup()
            with self.lock:
                self.starting = False

    def watch(self):
        while not self.end.wait(0.15):
            with self.lock:
                if self.store.blocked:
                    self.elect(None)
                    continue
                if self.seen and time.monotonic() - self.seen > QUIET and self.connected:
                    self.connected = False
                    self.acked = None
                    self.remote_ready = False
                    self.announce("peer_timeout")
                    if self.alerts:
                        self.alerts.timeout()
                    # Never promote a partially received snapshot.
                    self.elect(None if self.delta and self.delta.pending else self.me)
                if self.active == self.me:
                    if self.app and self.app.p.poll() is not None:
                        self.discard()
                    elif self.app and time.monotonic() >= self.probe_due:
                        try:
                            self.app.ask("probe", limit=3)
                            self.probe_due = time.monotonic() + PROBE_INTERVAL
                        except LinkError:
                            self.discard()
                    if self.app and self.backups:
                        try:
                            self.backups.tick(self)
                        except Exception as exc:
                            record("backup_tick_failed", reason=type(exc).__name__)
                            self.discard()
                    if not self.app and not self.starting:
                        self.starting = True
                        threading.Thread(
                            target=self.warm, args=(self.store.tip, self.store.data()), daemon=True
                        ).start()

    def call(self, n, action):
        serve = not self.store.blocked and (
            (self.active == self.me and self.app is not None)
            or (self.active == self.other and self.connected and self.remote_ready)
        )
        return {"status": "up" if serve else "down"}

    def save_worker_state(self, snapshot):
        data = decode(snapshot["blob"])
        need(digest(data) == snapshot["sha"], "checksum")
        before = self.store.tip
        self.store.save(data)
        if self.store.tip != before:
            self.announce("saved")
            self.trigger.set()

    def local(self, request):
        need(self.active == self.me and self.app is not None and not self.store.blocked, "owner")
        try:
            # Both local and forwarded requests come here with the pair lock held.
            request = {
                name: request[name]
                for name in ("method", "path", "headers", "body")
                if name in request
            }
            if self.alerts:
                request["ha_status"] = self.alerts.status(self.me)
            result = self.app.ask("relay", **request)
            self.save_worker_state(result.pop("state"))
            return result
        except Exception:
            self.discard()
            raise

    def relay(self, **request):
        if self.active == self.me:
            value = self.local(request)
            target = self.store.tip
            if self.connected:
                self.lock.wait_for(
                    lambda: self.store.blocked
                    or target == self.acked
                    or self.store.tip != target
                    or not self.connected,
                    timeout=3,
                )
            need(not self.store.blocked, "conflict")
            return value
        # Relay from a surviving standby endpoint without replaying a lost POST.
        need(len(self.queue) < 16, "busy")
        key = uuid.uuid4().hex
        self.queue[key] = {"request": request}
        self.trigger.set()
        try:
            self.lock.wait_for(
                lambda: "response" in self.queue[key]
                or self.active != self.other
                or self.store.blocked
                or self.end.is_set(),
                timeout=22,
            )
            need(self.queue[key].get("response") and not self.store.blocked, "unknown outcome")
            return self.queue[key]["response"]
        finally:
            self.queue.pop(key, None)

    def freeze(self, exc):
        record("request_not_acknowledged", reason=type(exc).__name__)

    def packet(self, force=False):
        result = dict(
            protocol=PROTO,
            role=self.me,
            boot=self.boot,
            active=self.active,
            serving=self.app is not None,
            chain=self.store.chain,
            blocked=self.store.blocked,
        )
        if self.alerts:
            result["mirrored"] = self.sample["mirrored"]
        if force or self.acked != self.store.tip:
            result["blob"] = encode(self.store.data())
        if self.active == self.other and not self.store.blocked:
            for key, item in self.queue.items():
                if "request" in item:
                    result["forward"] = [key, item.pop("request")]
                    break
        if self.answers:
            result["results"] = self.answers
            self.answers = {}
        if self.delta:
            self.delta.packet(result, self.store)
            if self.alerts:
                result["disk"] = self.alerts.disk_packet()
        if self.backups and self.sample["mirrored"] and "blob" not in result:
            path = self.store.root / (self.store.tip.split(":")[1] + ".zip")
            result["backup_copy"] = self.backups.copy.packet(self.store.tip, path)
        return result

    def reconcile(self, msg, selector):
        need(msg["protocol"] == PROTO and msg["role"] == self.other, "peer")
        chain = msg["chain"]
        relation = self.store.compare(chain)
        was_synced = self.connected and self.store.tip == self.acked
        was_joined = self.connected
        self.peer_boot = msg["boot"]
        self.remote_ready = bool(msg["serving"])
        if self.store.blocked or msg["blocked"] or relation == "fork":
            if not self.store.blocked:
                # Drop the worker even when the peer payload cannot be unpacked.
                self.elect(None)
                try:
                    data = decode(msg["blob"]) if "blob" in msg else None
                except (ValueError, TypeError):
                    data = None
                self.store.freeze(chain, data)
                self.announce("conflict")
            self.lock.notify_all()
            return
        if self.delta:
            self.delta.receive(msg, self.store, relation)
            if self.alerts:
                self.alerts.observe_disk(msg.get("disk"))
        if relation == "behind":
            self.acked = None
            if "blob" not in msg:
                return
            self.discard()
            data = decode(msg["blob"])
            if self.delta:
                self.elect(self.other)
                # A forwarded POST may already be committed on the sender.
                # Preserve its one-shot result in the bounded request slot while
                # pulling missing blocks. Only release it with the matching lineage.
                for key, value in msg.get("results", {}).items():
                    if key in self.queue:
                        self.queue[key]["pending"] = (len(chain) - 1, chain[-1], value)
                if not self.delta.complete(chain[-1], data, msg):
                    self.seen = time.monotonic()
                    self.connected = True
                    self.lock.notify_all()
                    return
            self.store.adopt(chain, data)
            if self.delta:
                self.delta.committed()
                for slot in self.queue.values():
                    if "pending" in slot:
                        offset, tip, value = slot.pop("pending")
                        if offset < len(chain) and chain[offset] == tip:
                            slot["response"] = value
        self.seen = time.monotonic()
        self.connected = True
        self.acked = chain[-1] if chain[-1] == self.store.tip else None
        if selector:
            # B chooses the live owner only while both are communicating.
            # On a rejoin, the only descendant wins. Equal histories favour the survivor.
            if relation == "ahead":
                owner = self.me
            elif relation == "behind":
                owner = self.other
            elif self.active == self.me and msg["active"] != self.other:
                owner = self.me
            elif msg["active"] == self.other:
                owner = self.other
            elif self.active == msg["active"] and self.active:
                owner = self.active
            else:
                owner = "a"
        else:
            owner = msg["active"]
            need(owner in ("a", "b") and (relation != "ahead" or (self.delta and owner == self.me)), "inconsistent selection")
        self.elect(owner)
        if self.backups and self.sample["mirrored"] and "backup_copy" in msg:
            self.backups.copy.receive(msg["backup_copy"])
        if self.alerts:
            self.alerts.observe(
                self.active == self.me
                and self.app is not None
                and self.sample["mirrored"]
                and msg["active"] == self.me
                and not self.remote_ready
                and msg.get("mirrored") is True
            )
        if not was_joined:
            self.announce("joined")
        if self.acked == self.store.tip and not was_synced:
            self.announce("matched")
        for key, result in msg.get("results", {}).items():
            if key in self.queue:
                self.queue[key]["response"] = result
        if msg.get("forward"):
            key, request = msg["forward"]
            try:
                self.answers[key] = self.local(request)
            except Exception:
                self.answers[key] = None
            self.trigger.set()
        self.lock.notify_all()

    def receive(self, msg):
        self.reconcile(msg, True)
        return self.packet(force=self.store.tip != msg["chain"][-1])

    def dial(self):
        while not self.end.is_set():
            try:
                if self.link is None:
                    self.link = peer_link()
                    # Establish SSH and the remote socket before locking out local users.
                    # Only sync below may commit or acknowledge a snapshot.
                    need(
                        self.link.ask("ready", limit=5, protocol=PROTO) == {"ready": PROTO},
                        "handshake",
                    )
                # Hold A's log stable during an exchange. B serializes the matching half.
                with self.lock:
                    reply = self.link.ask("sync", limit=5, **self.packet())
                    if (
                        reply["active"] is None
                        and not reply["blocked"]
                        and self.store.tip != reply["chain"][-1]
                    ):
                        self.acked = None
                    else:
                        self.reconcile(reply, False)
                fast = (self.delta and self.delta.busy) or (self.backups and self.backups.copy.busy)
                self.trigger.wait(0.015 if fast else 0.35)
                self.trigger.clear()
            except Exception as exc:
                if self.link:
                    self.link.close()
                    self.link = None
                with self.lock:
                    self.acked = None
                record("link_wait", reason=type(exc).__name__)
                self.end.wait(1.5)


def main():
    role = kit.ROLE.read_text().strip()
    need(role in ("a", "b"), "role")
    need(not (kit.ROOT / ".lock").is_symlink(), "lock")
    with (
        (kit.ROOT / ".lock").open("a") as guard,
        ThreadingHTTPServer(("127.0.0.1", 18181), Handler) as http,
    ):
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        service = Pair(role, guard.fileno())
        need(service.store.chain, "seed required")
        http.pair = service
        signal.signal(signal.SIGTERM, lambda *_: service.end.set())
        signal.signal(signal.SIGINT, lambda *_: service.end.set())
        service.announce("waiting_for_peer")
        if role == "b":
            if SOCK.is_socket():
                SOCK.unlink()
            server = socketserver.UnixStreamServer(str(SOCK), Frames)
            server.pair = service
            threading.Thread(target=server.serve_forever, daemon=True).start()
        else:
            threading.Thread(target=service.dial, daemon=True).start()
        threading.Thread(target=http.serve_forever, daemon=True).start()
        try:
            service.watch()
        finally:
            service.end.set()
            http.shutdown()
            with service.lock:
                service.discard()
                if service.link:
                    service.link.close()


if __name__ == "__main__":
    os.umask(0o077)
    worker.setup()
    if len(sys.argv) == 4 and sys.argv[1] == "worker":
        run_worker(int(sys.argv[2]), sys.argv[3])
    elif sys.argv[1:] == ["bridge"]:
        bridge()
    elif len(sys.argv) == 1:
        main()
    else:
        raise SystemExit("Unexpected arguments")

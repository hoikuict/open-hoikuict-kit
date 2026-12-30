"""Two-controller beta integration simulation on Linux.

Real Pair.watch/warm/relay, JSON messages, generation checks, SQLite backups,
attachments and conflict markers in temporary directories. The worker is a tiny
fictional database fixture; a deterministic message pump replaces SSH and the
scheduler. This is not a machine power test, HTTP test or public deployment.
"""

import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
if sys.platform.startswith("linux"):
    kit = ModuleType("kit")
    kit.ROOT = PROJECT
    kit.APP = PROJECT / "app"
    kit.BUILD = "0" * 40
    kit.DB = "sample.db"
    kit.ENV = ".env.g5s"
    kit.PYTHON = sys.executable
    with patch.object(sys, "path", [str(PROJECT), *sys.path]), patch.dict(sys.modules, kit=kit):
        for dep in ("twin", "twin_store", "auto_store", "duo_node", "auto_pair", "duo_gate"):
            sys.modules.pop(dep, None)
        import auto_store
        import pair_alert
        import twin

    kit.new_pair_alerts = pair_alert.PairAlerts


def validate_fixture(folder):
    if (folder / kit.ENV).read_bytes() != b"fictional-only":
        raise ValueError("wrong fixture")


def seed(folder):
    (folder / "data").mkdir(parents=True)
    (folder / kit.ENV).write_bytes(b"fictional-only")
    with closing(sqlite3.connect(folder / kit.DB)) as db:
        db.executescript("""
            CREATE TABLE messages (id INTEGER PRIMARY KEY, body TEXT, deleted_at TEXT);
            CREATE TABLE message_attachments (
                message_id INTEGER REFERENCES messages(id), storage_path TEXT, file_size INTEGER);
        """)
    with closing(sqlite3.connect(folder / "data/facility.sqlite")) as db:
        db.execute("CREATE TABLE records (value TEXT)")
    return auto_store.pack(folder)


class FictionalWorker:
    """Respond only to the controller's private, synchronous worker interface."""

    def __init__(self, argv, pass_fds):
        self.folder = Path(argv[-1])
        self.p = SimpleNamespace(poll=lambda: None)

    def close(self):
        # Pair.discard owns and removes the entire session directory.
        pass

    def ask(self, action, **args):
        if action == "begin":
            blob = (self.folder / "base.zip").read_bytes()
            if twin.digest(blob) != args["sha"]:
                raise ValueError("bad snapshot")
            return auto_store.unpack(blob, self.folder)
        if action == "probe":
            return {}
        if action != "relay":
            raise ValueError(action)
        if args["method"] == "POST":
            payload = twin.decode(args["body"])
            with closing(sqlite3.connect(self.folder / kit.DB)) as db:
                cursor = db.execute("INSERT INTO messages(body) VALUES(?)", (payload.decode(),))
                filename = f"{cursor.lastrowid}.txt"
                dest = self.folder / "storage/message_attachments" / filename
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(payload)
                db.execute(
                    "INSERT INTO message_attachments VALUES(?,?,?)",
                    (cursor.lastrowid, filename, len(payload)),
                )
                db.commit()
        blob = auto_store.pack(self.folder)
        return {
            "status": 200,
            "body": twin.encode(json.dumps(args["ha_status"]).encode()),
            "headers": [],
            "state": {"sha": twin.digest(blob), "blob": twin.encode(blob)},
        }


@unittest.skipUnless(sys.platform.startswith("linux"), "requires Linux locks and /proc")
class FailoverSimulation(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temp).resolve()
        self.now = 100.0
        clock = SimpleNamespace(monotonic=lambda: self.now)
        self.enterContext(patch.object(twin, "time", clock))
        self.enterContext(patch.object(pair_alert, "time", clock))
        self.enterContext(patch.object(twin, "record"))
        self.enterContext(patch.object(twin, "Pipe", FictionalWorker))
        kit.check_config = validate_fixture
        blob = seed(self.root / "seed")
        self.a, self.b = self.load("a"), self.load("b")
        for node in (self.a, self.b):
            node.store.seed(blob)
        self.exchange()
        self.tick(self.a)
        self.exchange()

    def load(self, role):
        with patch.object(twin, "ROOT", self.root / role):
            node = twin.Pair(role, None)
        self.addCleanup(node.discard)
        return node

    def tick(self, node):
        # Run a single iteration and synchronously start its chosen worker, if any.
        with (
            patch.object(twin, "ROOT", self.root / node.me),
            patch.object(node.end, "wait", side_effect=[False, True]),
            patch.object(twin.threading, "Thread") as thread,
        ):
            node.watch()
            if thread.called:
                job = thread.call_args.kwargs
                job["target"](*job["args"])
                self.assertTrue(node.sample["serving"])

    def exchange(self):
        # Reproduce wire value semantics, not shared references to either node.
        with self.a.lock, self.b.lock:
            reply = self.b.receive(json.loads(json.dumps(self.a.packet())))
            self.a.reconcile(json.loads(json.dumps(reply)), False)

    def request(self, entry, message=None, *, drop_answer=False):
        def pump(predicate, timeout):
            for _ in range(4):
                if predicate():
                    return True
                self.exchange()
                if drop_answer and self.a.answers:
                    # A accepted a POST forwarded by B. Lose the reply after
                    # serialization. Later packets may still bring B the new data.
                    self.assertIn("results", self.a.packet())
            return predicate()

        with entry.lock, patch.object(entry.lock, "wait_for", side_effect=pump):
            response = entry.relay(
                method="POST" if message else "GET",
                path="/",
                headers={},
                body=twin.encode((message or "").encode()),
            )
        self.assertEqual(response["status"], 200)
        return json.loads(twin.decode(response["body"]))

    def verify_data(self, blob, expected):
        with tempfile.TemporaryDirectory(dir=self.root) as temp:
            stage = Path(temp)
            self.assertEqual(
                auto_store.unpack(blob, stage),
                {"messages": len(expected), "attachments": len(expected)},
            )
            with closing(sqlite3.connect(stage / kit.DB)) as db:
                rows = db.execute(
                    "SELECT body,storage_path FROM messages JOIN message_attachments "
                    "ON id=message_id ORDER BY id"
                ).fetchall()
            self.assertEqual([body for body, _ in rows], expected)
            for body, filename in rows:
                self.assertEqual(
                    (stage / "storage/message_attachments" / filename).read_bytes(), body.encode()
                )

    def test_round_trip_with_real_snapshots_and_forwarded_requests(self):
        entries = ["first"]
        self.assertEqual(self.request(self.b, entries[0])["kind"], "normal")
        self.exchange()
        for owner, stopped in (("b", "a"), ("a", "b")):
            active = getattr(self, owner)
            getattr(self, stopped).discard()
            self.now += twin.QUIET + 1
            self.tick(active)
            entries.append(f"offline-{owner}")
            status = self.request(active, entries[-1])
            self.assertEqual((status["kind"], status["node"]), ("lost", owner))
            standby = self.load(stopped)
            setattr(self, stopped, standby)
            self.verify_data(standby.store.data(), entries[:-1])
            self.exchange()
            self.exchange()
            status = self.request(standby)
            self.assertEqual((status["kind"], status["node"]), ("ok", owner))
            for _ in range(31):
                self.now += 1
                self.exchange()
            entries.append(f"forwarded-{owner}")
            self.assertEqual(self.request(standby, entries[-1])["kind"], "normal")
            self.exchange()
            self.assertFalse(standby.sample["serving"])
            self.assertEqual(active.store.chain, standby.store.chain)
            for node in (active, standby):
                self.assertTrue(node.sample["mirrored"])
                self.verify_data(node.store.data(), entries)

    def test_lost_post_response_does_not_replay_or_lose_a_committed_message(self):
        with self.assertRaisesRegex(ValueError, "unknown outcome"):
            self.request(self.b, "once", drop_answer=True)
        self.assertFalse(self.b.queue)
        self.exchange()
        self.assertEqual(self.request(self.b)["kind"], "normal")
        for node in (self.a, self.b):
            self.verify_data(node.store.data(), ["once"])

    def test_partition_preserves_both_attachments_under_the_same_filename(self):
        self.now += twin.QUIET + 1
        for node in (self.a, self.b):
            self.tick(node)
            self.assertEqual(self.request(node, node.me)["kind"], "lost")
        branches = {node.me: node.store.data() for node in (self.a, self.b)}
        self.exchange()
        for node in (self.a, self.b):
            self.assertIsNone(node.app)
        self.a, self.b = self.load("a"), self.load("b")
        self.exchange()
        for restored in (self.a, self.b):
            self.assertTrue(restored.store.blocked)
            self.assertEqual(restored.call(restored.me, "health")["status"], "down")
            for author, snapshot in branches.items():
                path = restored.store.root / (twin.digest(snapshot) + ".zip")
                self.verify_data(path.read_bytes(), [author])


if __name__ == "__main__":
    unittest.main()

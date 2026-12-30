"""Two different object directories and real controller packets, no network."""
from contextlib import closing
import hashlib
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import ModuleType
import unittest
from unittest.mock import patch


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux controller")
class Blocks(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.a, self.b = [self.base / n for n in "ab"]
        self.src = self.base / "seed"
        (self.src / "data").mkdir(parents=True)
        (self.src / "storage").mkdir()
        env = ".env.g5s"
        (self.src / env).write_bytes(b"fixture")
        kit = ModuleType("kit")
        kit.ROOT = self.a
        kit.ENV, kit.DB, kit.BUILD = env, "f.db", "pinned"
        kit.APP, kit.DELTA_SYNC = self.base / "app", True
        kit.new_pair_alerts = lambda: None
        kit.check_config = lambda p: self.assertEqual((p / env).read_bytes(), b"fixture")
        self.kit = kit
        with closing(sqlite3.connect(self.src / kit.DB)) as db:
            db.executescript("""
                CREATE TABLE messages (id INTEGER PRIMARY KEY, deleted_at TEXT);
                CREATE TABLE message_attachments (id INTEGER PRIMARY KEY,storage_path,file_size);
            """)
        with closing(sqlite3.connect(self.src / "data/facility.sqlite")) as db:
            db.execute("CREATE TABLE facilities (name TEXT)")
        self.enterContext(patch.object(sys, "path", [str(Path(__file__).resolve().parents[1]), *sys.path]))
        self.enterContext(patch.dict(sys.modules, kit=kit))
        for name in ("twin", "auto_store", "delta_store", "twin_store", "duo_node", "duo_gate", "auto_pair"):
            sys.modules.pop(name, None)
        import auto_store
        import delta_store
        import twin
        self.enterContext(patch.object(twin, "record"))
        self.state, self.ds = auto_store, delta_store
        seed = auto_store.pack(self.src)
        for node, path in (("a", self.a), ("b", self.b)):
            with patch.object(twin, "ROOT", path / "twin"):
                (path / "twin").mkdir(parents=True)
                pair = twin.Pair(node, None)
                pair.store.seed(seed)
                setattr(self, node.upper(), pair)
        self.pump()

    def pump(self, corrupt=False):
        self.kit.ROOT = self.a
        packet = self.A.packet()
        if corrupt:
            blocks = packet["blocks"]
            blocks[next(iter(blocks))] = "A" * len(next(iter(blocks.values())))
        self.kit.ROOT = self.b
        with self.B.lock:
            result = self.B.receive(packet)
        self.kit.ROOT = self.a
        with self.A.lock:
            self.A.reconcile(result, False)

    def match(self):
        for _ in range(15):
            self.pump()
            if self.B.store.tip == self.A.store.tip and self.B.sample["mirrored"] and self.A.sample["mirrored"]:
                return
        self.fail("controllers did not converge")

    def test_both_directions_and_stable_repack(self):
        p = self.src / "storage/fictional"
        p.write_bytes(os.urandom(3 * self.ds.MIB))
        first = self.ds.pack(self.src)
        self.A.store.save(first)
        self.assertEqual(first, self.ds.pack(self.src))
        self.match()
        self.assertGreater(self.B.delta.received, 3 * self.ds.MIB)
        self.kit.ROOT = self.b
        with p.open("r+b") as f:
            old = f.read(1)[0]
            f.seek(0)
            f.write(bytes([old ^ 255]))
        self.B.store.save(self.ds.pack(self.src))
        self.match()
        self.assertEqual(self.A.delta.received, self.ds.BLOCK)
        restored = self.base / "restored"
        restored.mkdir()
        self.state.unpack(self.A.store.data(), restored)
        self.assertEqual(p.read_bytes(), (restored / "storage/fictional").read_bytes())

    def test_incomplete_and_corrupt_never_replace_head(self):
        before = self.B.store.tip
        (self.src / "storage/attachment").write_bytes(os.urandom(3 * self.ds.MIB))
        self.A.store.save(self.ds.pack(self.src))
        self.pump()
        self.assertTrue(self.B.delta.pending)
        self.assertFalse(self.B.sample["mirrored"])
        with self.assertRaises(ValueError):
            self.pump(corrupt=True)
        self.assertEqual(before, self.B.store.tip)
        self.pump()
        self.match()
        sha = next(iter(self.ds.parse(self.A.store.data())[2]))
        (self.ds.directory() / sha).write_bytes(b"damaged")
        with self.assertRaises(ValueError):
            self.A.store._inspect(self.A.store.data())

    def test_bound_and_link(self):
        self.assertEqual(self.state.MAX_BYTES, 512 * self.ds.MIB)
        path = self.src / "storage/large"
        with path.open("wb") as file:
            file.truncate(self.state.MAX_BYTES)
        with self.assertRaises(ValueError):
            self.ds.pack(self.src)
        path.unlink()
        path.symlink_to(self.src / self.kit.DB)
        with self.assertRaises(ValueError):
            self.ds.pack(self.src)

    def test_outside_object_is_not_served(self):
        sha = hashlib.sha256(b"unused").hexdigest()
        self.ds.put(self.ds.directory(), sha, b"unused")
        self.A.store.save(self.ds.pack(self.src))
        self.A.delta.receive(dict(delta=1, want=[sha]), self.A.store, "ahead")
        self.assertNotIn(sha, self.A.packet().get("blocks", {}))

    def test_forwarded_result_waits_for_blocks_in_either_direction(self):
        executions = []
        for owner, standby in ((self.A, self.B), (self.B, self.A)):
            owner.active = standby.active = owner.me
            path = self.src / ("storage/file-" + owner.me)
            delivered = {"status": 303, "body": ""}
            def respond(request):
                executions.append(request)
                path.write_bytes(os.urandom(3 * self.ds.MIB))
                self.assertTrue(owner.store.save(self.ds.pack(self.src)))
                return delivered
            owner.local = respond
            key = "request-" + owner.me
            standby.queue[key] = {"request": {"method": "POST", "path": "/staff/logout"}}
            for _ in range(2):
                self.pump()
            self.assertTrue(standby.delta.pending)
            self.assertNotIn("response", standby.queue[key])
            self.match()
            self.assertEqual(delivered, standby.queue.pop(key).get("response"))
        self.assertEqual(len(executions), 2)

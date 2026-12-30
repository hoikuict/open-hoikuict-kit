"""Offline tests using synthetic committed histories and arbitrary opaque bytes."""
import base64
import hashlib
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
PROJECT = HERE if (HERE / "backup_copy.py").is_file() else HERE.parent
with patch.object(sys, "path", [str(PROJECT), *sys.path]):
    import backup_copy as bc


def digest(data):
    return hashlib.sha256(data).hexdigest()


def job(data, node="a"):
    return dict(status="succeeded", result=dict(
        backup_id="open-hoikuict_20261210_a", archive_sha256=digest(data),
        archive_bytes=len(data), node=node, verification_status="ok"))


@unittest.skipUnless(sys.platform.startswith("linux"), "production durability checks target Linux")
class BackupCopyTests(unittest.TestCase):
    def setUp(self):
        box = tempfile.TemporaryDirectory()
        self.addCleanup(box.cleanup)
        self.folder = Path(box.name)
        self.a, self.b = self.folder / "a", self.folder / "b"
        self.x, self.y = [self.peer(root) for root in (self.a, self.b)]
        self.blob = self.folder / "committed.zip"
        self.tip = 0

    def peer(self, root):
        root.mkdir(mode=0o700, exist_ok=True)
        peer = bc.BackupCopy(root)
        self.addCleanup(peer.close)
        return peer

    def commit(self, *jobs):
        self.tip += 1
        self.blob = self.folder / f"committed-{self.tip}.zip"
        with zipfile.ZipFile(self.blob, "w") as archive:
            for i, item in enumerate(jobs):
                archive.writestr(f"data/backup-control/history/{i}.json", json.dumps(item))
            archive.writestr("storage/history/example.json", json.dumps(job(b"unlisted")))

    def archive(self, root, data):
        return root / "backups" / "archives" / (digest(data) + ".zip")

    def save(self, root, data):
        path = self.archive(root, data)
        path.parent.parent.mkdir(mode=0o700, exist_ok=True)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        path.write_bytes(data)
        path.chmod(0o600)
        return path

    def exchange(self):
        for sender, receiver in ((self.x, self.y), (self.y, self.x)):
            msg = sender.packet(str(self.tip), self.blob)
            receiver.receive(json.loads(json.dumps(msg)))
        time.sleep(.005)

    def test_bidirectional_and_restart_in_new_generation(self):
        first, second = b"a" * (2 * bc.CHUNK + 7), b"b" * bc.CHUNK
        self.save(self.a, first)
        self.save(self.b, second)
        self.commit(job(first), job(second, "b"))
        target = self.archive(self.b, first)
        for _ in range(100):
            self.exchange()
            if self.y.worker.partial.exists():
                break
        self.assertFalse(target.exists())
        self.assertTrue(self.y.worker.partial.exists())
        self.y.close()
        self.y = self.peer(self.b)
        self.commit(job(first), job(second, "b"), job(b"missing"))
        for _ in range(160):
            self.exchange()
            if target.exists() and self.archive(self.a, second).exists():
                break
        self.assertEqual(target.read_bytes(), first)
        self.assertEqual(self.archive(self.a, second).read_bytes(), second)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        self.assertIsNone(self.x.last_error)
        self.assertIsNone(self.y.last_error)

    def test_empty_and_noneligible_history_never_sent(self):
        data = b"unlisted"
        self.save(self.a, data)
        self.commit()
        w = self.x.worker
        ask = {"ask": [digest(data), 0]}
        self.assertEqual(w.step("initial", self.blob, ask), {})
        rejected = [dict(job(data), status="failed")]
        for key, val in (("archive_bytes", True), ("archive_bytes", bc.MAX_ARCHIVE + 1),
                         ("archive_sha256", "../secret"), ("verification_status", "failed")):
            item = job(data)
            item["result"][key] = val
            rejected.append(item)
        self.commit(*rejected)
        self.assertEqual(w.step("rejected", self.blob, ask), {})
        self.assertEqual(w.step("rejected", self.folder / "nonexistent", ask), {})
        self.assertFalse((self.b / "backups").exists())

    def test_unsafe_messages_are_ignored(self):
        for message in (None, [], {"ask": ["../secret", 0]}, {"ask": [digest(b"a"), True]},
                        {"chunk": [digest(b"a"), 0, "a" * (bc.MAX_ENCODED + 1)]},
                        {"chunk": [digest(b"a"), -1, ""]}, {"chunk": [{}, 0, []]}):
            self.x.receive(message)
        self.assertEqual(self.x.inbox, {})

    def test_preserve_local_free_space(self):
        data = b"trial"
        self.commit(job(data))
        w = self.y.worker
        w.step("t", self.blob, {})
        message = {"chunk": [digest(data), 0, base64.b64encode(data).decode()]}
        with patch.object(bc.shutil, "disk_usage") as usage:
            usage.return_value.free = bc.RESERVE + len(data) - 1
            with self.assertRaises(OSError):
                w.step("t", self.blob, message)
        self.assertFalse(w.partial.exists())
        self.assertFalse(self.archive(self.b, data).exists())

    def test_no_wrong_digest_offset_or_replacement(self):
        data = b"a" * (bc.CHUNK + 7)
        sha = digest(data)
        self.commit(job(data))
        w = self.y.worker

        def step(offset=0, payload=b""):
            packet = {"chunk": [sha, offset, base64.b64encode(payload).decode()]}
            return w.step("t", self.blob, packet)

        self.assertEqual(step(), {"ask": [sha, 0]})
        self.assertEqual(step(bc.CHUNK, b"a" * 7), {"ask": [sha, 0]})
        self.assertEqual(step(0, data[:bc.CHUNK]), {"ask": [sha, bc.CHUNK]})
        self.assertEqual(step(0, data[:bc.CHUNK]), {"ask": [sha, bc.CHUNK]})
        with self.assertRaises(ValueError):
            step(bc.CHUNK, b"b" * 7)
        self.assertFalse(self.archive(self.b, data).exists())
        w = bc._Transfer(self.b)
        step()
        step(0, data[:bc.CHUNK])
        path = self.save(self.b, data)
        original = path.stat()
        with self.assertRaises(FileExistsError):
            step(bc.CHUNK, b"a" * 7)
        self.assertTrue(os.path.samestat(path.stat(), original))

    def test_nonprivate_sources_and_linked_destinations(self):
        data = b"xyz"
        self.commit(job(data))
        path = self.save(self.a, data)
        elsewhere = self.folder / "private"
        path.rename(elsewhere)
        path.symlink_to(elsewhere)
        ask = {"ask": [digest(data), 0]}
        w = self.x.worker
        self.assertNotIn("chunk", w.step("a", self.blob, ask))
        path.unlink()
        path.hardlink_to(elsewhere)
        self.assertNotIn("chunk", w.step("a", self.blob, ask))
        elsewhere.unlink()
        path.chmod(0o644)
        self.assertNotIn("chunk", w.step("a", self.blob, ask))
        (self.b / "backups").symlink_to(self.a / "backups")
        with self.assertRaises(ValueError):
            self.y.worker.step("b", self.blob, {})

    def test_io_never_blocks_heartbeat_and_errors_stay_local(self):
        started, release = threading.Event(), threading.Event()

        def slow(path):
            started.set()
            release.wait(2)
            raise OSError()

        with patch.object(bc, "_catalog", slow):
            try:
                self.assertEqual(self.x.packet("t", self.blob), {})
                self.assertTrue(started.wait(1))
                initial = self.x.pending
                for _ in range(100):
                    self.assertEqual(self.x.packet("t", self.blob), {})
                self.assertIs(initial, self.x.pending)
                self.assertFalse(initial.done())
            finally:
                release.set()
            with self.assertRaises(OSError):
                initial.result(timeout=2)
        self.assertEqual(self.x.packet("t", self.blob), {})
        self.assertEqual(self.x.last_error, "OSError")


if __name__ == "__main__":
    unittest.main()

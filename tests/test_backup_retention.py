"""Two independent synthetic vaults, no user backups or connections."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4
import zipfile


HERE = Path(__file__).resolve().parent
PROJECT = HERE if (HERE / "backup_copy.py").is_file() else HERE.parent
with patch.object(sys, "path", [str(PROJECT), *sys.path]):
    import backup_capture as capture
    import backup_copy as bc
    import backup_retention as retention


NOW = datetime(2025, 6, 1, tzinfo=UTC)


class PolicyTests(unittest.TestCase):
    def test_both_caps_and_inline_history_after_many_files(self):
        self.assertEqual(bc.MAX_ARCHIVE, 600 * 1024**2)
        self.assertEqual(capture.MAX_ARCHIVE_BYTES, bc.MAX_ARCHIVE)
        self.assertEqual(bc.CHUNK, 1024**2)
        sha = "a" * 64
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.zip"
            with zipfile.ZipFile(path, "w") as archive:
                for i in range(3000):
                    archive.writestr(f"data/sample-{i}", b"x")
                job = {"status": "succeeded", "result": {
                    "node": "b", "backup_id": "example", "archive_sha256": sha,
                    "archive_bytes": bc.MAX_ARCHIVE, "verification_status": "ok"}}
                archive.writestr("data/backup-control/history/1.json", json.dumps(job))
            path.write_bytes(b"KITD1\n" + path.read_bytes())
            # Portable test of the catalog itself. Linux tests below also
            # exercise the production O_NOFOLLOW opener.
            with patch.object(bc, "_open", open):
                self.assertEqual(bc._catalog(path), {sha: bc.MAX_ARCHIVE})

    def test_keep_newest_30_and_week_and_latest_baseline_per_node(self):
        samples = [retention.Generation("a" * 64, 1, "a", f"set_{i:02d}", "c" * 64, str(i),
                                        NOW - timedelta(days=31 - i)) for i in range(32)]
        self.assertEqual(retention.expired(samples[:30]), ())
        self.assertEqual(retention.expired(samples), tuple(samples[:2]))
        samples[0] = replace(samples[0], node="b")
        self.assertEqual(retention.expired(samples), (samples[1],))
        # Lots of manual backups in a week must not erase a week's history.
        week = [replace(g, finished=NOW - timedelta(hours=i)) for i, g in enumerate(samples)]
        week[1] = replace(week[1], finished=NOW - timedelta(days=7))
        self.assertEqual(retention.expired(week), ())


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux private vault permissions and locking")
class RotationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.a, self.b = [self.root / role for role in "ab"]
        for root in self.a, self.b:
            root.mkdir(mode=0o700)
            (root / "role").write_text(root.name, encoding="ascii")
            (root / "backups").mkdir(mode=0o700)
            (root / "backups/archives").mkdir(mode=0o700)
        self.history = self.root / "tip.zip"
        self.x, self.y = bc._Transfer(self.a), bc._Transfer(self.b)
        self.jobs = [self.make_job(i) for i in range(31)]
        self.old = self.jobs[0]["result"]
        self.folder = self.a / "backups" / self.old["backup_id"]
        self.sha = self.old["archive_sha256"]
        self.save()

    def make_job(self, index, managed=True):
        at = NOW - timedelta(days=40 - index)
        node = "ab"[index % 2]
        name = f"open-hoikuict_{at.strftime('%Y%m%dT%H%M%S%fZ')}_123456789012_12345678"
        uid = str(uuid4())
        vault = self.root / node / "backups"
        folder = vault / name
        folder.mkdir(mode=0o700)
        (folder / "storage").mkdir(mode=0o700)
        manifest = json.dumps(dict(actor_ref=uid, backup_id=name, format_version=2,
                                   status="complete", retention_class="daily")).encode()
        for path, data in (("COMPLETE", (name + "\n").encode()), ("manifest.json", manifest),
                           ("storage/photo", os.urandom(16))):
            (folder / path).write_bytes(data)
            (folder / path).chmod(0o600)
        size, sha = capture.make_archive(folder)
        raw = vault / "archive.zip"
        for target in self.a, self.b:
            archive = self.zip(target, sha)
            archive.write_bytes(raw.read_bytes())
            archive.chmod(0o600)
        raw.unlink()
        result = dict(archive_sha256=sha, archive_bytes=size, backup_id=name, node=node,
                      source_sha256="e" * 64, manifest_sha256=hashlib.sha256(manifest).hexdigest(),
                      verification_status="ok", format_version=2)
        if managed:
            result["retention_policy"] = retention.POLICY
        return dict(schema_version=1, status="succeeded", job_id=uid, result=result,
                    trigger="scheduled" if index % 3 else "manual", finished_at_utc=at.isoformat())

    def zip(self, node, sha):
        return node / "backups/archives" / (sha + ".zip")

    def save(self):
        with zipfile.ZipFile(self.history, "w") as archive:
            for i, job in enumerate(self.jobs):
                archive.writestr(f"data/backup-control/history/{i}.json", json.dumps(job))

    def exchange(self):
        message = self.x.step("tip", self.history, {})
        response = self.y.step("tip", self.history, message)
        self.x.step("tip", self.history, response)

    def test_verified_rotation_never_recreates_expired_zip_or_touches_legacy_sets(self):
        legacy = self.make_job(-2, managed=False)
        failed = self.make_job(-1)
        failed["status"] = "failed"
        self.jobs.extend((legacy, failed))
        self.save()
        original = self.history.read_bytes()
        self.exchange()
        self.assertIsNone(self.x.rotation_error)
        self.assertIsNone(self.y.rotation_error)
        self.assertFalse(self.folder.exists())
        self.assertEqual(self.history.read_bytes(), original)
        for node in self.a, self.b:
            self.assertFalse(self.zip(node, self.sha).exists())
            self.assertTrue((node / "backups/retired" / self.sha).exists())
            for job in self.jobs[1:]:
                result = job["result"]
                self.assertTrue(self.zip(node, result["archive_sha256"]).is_file())
                if node.name == result["node"]:
                    self.assertTrue((node / "backups" / result["backup_id"] / "COMPLETE").is_file())
            restarted = bc._Transfer(node)
            self.assertNotIn("ask", restarted.step("new", self.history, {}))
            self.assertNotIn("chunk", restarted.step("new", self.history, {"ask": [self.sha, 0]}))

    def test_no_peer_stale_proof_or_locked_capture_preserves_original(self):
        proof = self.x.step("tip", self.history, {})
        self.assertIn("coverage", proof)
        self.x.step("tip", self.history, {"coverage": "0" * 64})
        self.assertTrue(self.folder.exists())
        with retention.capture_lock(self.a / "backups"):
            self.exchange()
            self.assertEqual(self.x.rotation_error, "BlockingIOError")
            self.assertTrue(self.folder.exists())
            self.assertTrue(self.zip(self.a, self.sha).exists())
        self.x.rotation.next_check = 0
        self.exchange()
        self.assertFalse(self.folder.exists())

    def test_corrupt_kept_zip_or_missing_candidate_blocks_retirement(self):
        candidate = self.zip(self.b, self.sha)
        candidate.unlink()
        self.exchange()
        self.assertTrue(self.folder.exists())
        self.assertTrue(self.zip(self.a, self.sha).exists())
        self.y = bc._Transfer(self.b)
        candidate.write_bytes(self.zip(self.a, self.sha).read_bytes())
        candidate.chmod(0o600)
        kept = self.zip(self.b, self.jobs[2]["result"]["archive_sha256"])
        kept.write_bytes(b"x" * kept.stat().st_size)
        self.exchange()
        self.assertTrue(candidate.exists())
        self.assertTrue(self.folder.exists())
        self.assertEqual(self.y.rotation_error, "ValueError")

    def test_unknown_file_or_symlink_inside_original_is_never_removed(self):
        new = self.folder / "new-note"
        new.write_text("keep")
        self.exchange()
        self.assertTrue(new.exists())
        self.assertTrue(self.zip(self.a, self.sha).exists())
        self.assertTrue(self.zip(self.b, self.sha).exists())
        new.unlink()
        external = self.root / "external"
        external.write_bytes(b"safe")
        attachment = self.folder / "storage/photo"
        attachment.unlink()
        attachment.symlink_to(external)
        self.x.rotation.next_check = 0
        self.exchange()
        self.assertTrue(attachment.is_symlink())
        self.assertEqual(external.read_bytes(), b"safe")
        self.assertTrue(self.zip(self.a, self.sha).exists())

    def test_malformed_history_disables_deletion_without_stopping_backup_repair(self):
        self.jobs[0]["result"]["backup_id"] = "foreign"
        self.save()
        peer = self.zip(self.b, self.sha)
        peer.unlink()
        self.assertEqual(self.y.step("tip", self.history, {}), {"ask": [self.sha, 0]})
        self.exchange()
        self.assertTrue(self.folder.exists())


if __name__ == "__main__":
    unittest.main()

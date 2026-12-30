"""Offline owner, handover and job-state tests. No SSH, application or live data."""

import hashlib
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4


HERE = Path(__file__).resolve().parent
PROJECT = HERE if (HERE / "kit_backup.py").is_file() else HERE.parent
with patch.object(sys, "path", [str(PROJECT), *sys.path]):
    import kit_backup


class BackupServiceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        self.kit = SimpleNamespace(ROOT=root, PYTHON=Path(sys.executable))
        self.log = Mock()
        self.job = str(uuid4())
        self.sha = "b" * 64
        self.tip = "a:" + self.sha + ":" + "c" * 64
        self.pair = SimpleNamespace(
            me="a", active="a", connected=True, remote_ready=False, end=threading.Event(),
            store=SimpleNamespace(blocked=False, tip=self.tip), acked=self.tip,
            app=Mock(), save_worker_state=Mock(),
        )
        self.pair.app.ask.return_value = {"job": self.job, "state": None}
        self.clock = self.enterContext(patch.object(kit_backup.time, "monotonic", return_value=100))
        self.spawn = self.enterContext(patch.object(kit_backup.subprocess, "Popen"))
        self.child = self.spawn.return_value
        self.child.poll.return_value = None
        self.disk = self.enterContext(patch.object(kit_backup.shutil, "disk_usage"))
        self.disk.return_value = SimpleNamespace(free=kit_backup.CAPTURE_FREE)
        # Copy repair is tested separately. This suite exercises the controller.
        self.enterContext(patch.dict(sys.modules, backup_copy=SimpleNamespace(BackupCopy=Mock())))
        if sys.platform == "win32":
            # Windows has no geteuid, POSIX permissions or directory fsync.
            def private(path):
                path.mkdir(exist_ok=True)
                return path

            # The Windows sandbox denies hardlinks. Preserve create-only semantics.
            def link(source, dest):
                with dest.open("xb") as output:
                    output.write(source.read_bytes())

            self.enterContext(patch.object(kit_backup, "private", private))
            self.enterContext(patch.object(kit_backup, "sync"))
            self.enterContext(patch.object(kit_backup.os, "link", link))
        self.service = self.new_service()

    def new_service(self):
        service = kit_backup.BackupService(self.kit, self.log)
        self.addCleanup(service.discard)
        return service

    def tick(self, seconds=2):
        self.clock.return_value += seconds
        self.service.tick(self.pair)

    def test_waits_for_ack_of_running_generation_and_starts_once(self):
        next_tip = "a:" + "e" * 64 + ":" + "f" * 64
        self.pair.save_worker_state.side_effect = lambda state: setattr(self.pair.store, "tip", next_tip)
        self.pair.app.ask.return_value = {"job": self.job, "state": {"sha": "e" * 64}}
        self.tick()
        self.pair.save_worker_state.assert_called_once_with({"sha": "e" * 64})
        self.pair.app.ask.return_value = {"job": self.job, "state": None}
        self.tick()
        self.spawn.assert_not_called()
        self.pair.acked = next_tip
        self.tick()
        self.tick()
        self.spawn.assert_called_once()
        self.assertEqual(self.spawn.call_args.args[0][-3:-1], ["e" * 64, self.job])
        self.pair.save_worker_state.assert_called_once()

    def test_ineligible_pair_does_not_run_worker(self):
        for field, value in (("active", None), ("active", "b"), ("remote_ready", True)):
            with self.subTest(field=field, value=value), patch.object(self.pair, field, value):
                self.tick()
        with patch.object(self.pair.store, "blocked", True):
            self.tick()
        self.pair.end.set()
        self.tick()
        self.pair.app.ask.assert_not_called()
        self.spawn.assert_not_called()

    def test_demotion_cancels_even_before_poll_and_promoted_peer_resumes_same_job(self):
        self.tick()
        stage = Path(self.service.stage.name)
        self.pair.active = "b"
        self.tick(0)
        self.child.kill.assert_called_once()
        self.child.wait.assert_called_once()
        self.assertFalse(stage.exists())
        self.assertIsNone(self.service.outcome)
        self.pair.app.ask.assert_called_once()
        self.service = self.new_service()
        self.pair.me, self.pair.connected, self.pair.acked = "b", False, None
        self.tick()
        self.assertEqual(self.spawn.call_count, 2)
        for call in self.spawn.call_args_list:
            self.assertEqual(call.args[0][-3:-1], [self.sha, self.job])
        self.log.assert_called_with("backup_started", node="b", job=self.job, source=self.sha)

    def stage_result(self, actor):
        stage = Path(self.service.stage.name)
        name = "open-hoikuict_20260101T000000000000Z_abcdef012345_01234567"
        folder = stage / name
        folder.mkdir()
        manifest = json.dumps({"actor_ref": actor}).encode()
        (folder / "manifest.json").write_bytes(manifest)
        (folder / "COMPLETE").write_text(name, encoding="utf-8")
        data = b"fictional archive"
        (stage / "archive.zip").write_bytes(data)
        result = {
            "backup_id": name, "source_sha256": self.sha, "node": "a",
            "manifest_sha256": hashlib.sha256(manifest).hexdigest(),
            "archive_sha256": hashlib.sha256(data).hexdigest(),
            "archive_bytes": len(data), "verification_status": "ok", "format_version": 2,
            "retention_policy": kit_backup.POLICY,
        }
        (stage / "result.json").write_text(json.dumps(result), encoding="utf-8")
        self.child.poll.return_value = 0
        return result

    def test_success_publishes_and_commits_history_once(self):
        self.tick()
        result = self.stage_result(self.job)
        self.pair.app.ask.return_value = {"job": None, "state": {"history": "saved"}}
        self.tick()
        self.assertEqual(self.pair.app.ask.call_args.kwargs["outcome"],
                         {"job_id": self.job, "result": result})
        self.assertTrue((self.service.vault / result["backup_id"] / "COMPLETE").is_file())
        dest = self.service.vault / "archives" / (result["archive_sha256"] + ".zip")
        self.assertEqual(dest.read_bytes(), b"fictional archive")
        self.pair.app.ask.return_value = {"job": None, "state": None}
        self.tick()
        self.assertIsNone(self.pair.app.ask.call_args.kwargs["outcome"])
        self.pair.save_worker_state.assert_called_once_with({"history": "saved"})
        self.spawn.assert_called_once()

    def test_demotion_after_capture_cannot_publish(self):
        self.tick()
        result = self.stage_result(self.job)
        self.pair.store.blocked = True
        self.tick()
        self.assertFalse((self.service.vault / result["backup_id"]).exists())
        self.assertIsNone(self.service.outcome)
        self.pair.app.ask.assert_called_once()

    def test_foreign_job_metadata_rejected(self):
        self.tick()
        result = self.stage_result(str(uuid4()))
        self.pair.app.ask.return_value = {"job": None, "state": None}
        self.tick()
        self.assertFalse((self.service.vault / result["backup_id"]).exists())
        self.assertEqual(self.pair.app.ask.call_args.kwargs["outcome"],
                         {"job_id": self.job, "result": None})

    def test_existing_archive_is_never_replaced(self):
        self.tick()
        result = self.stage_result(self.job)
        dest = self.service.vault / "archives" / (result["archive_sha256"] + ".zip")
        dest.write_bytes(b"keep this copy")
        self.pair.app.ask.return_value = {"job": None, "state": None}
        self.tick()
        self.assertEqual(dest.read_bytes(), b"keep this copy")
        self.assertFalse((self.service.vault / result["backup_id"]).exists())
        self.assertIsNone(self.pair.app.ask.call_args.kwargs["outcome"]["result"])

    def test_timeout_kills_and_records_failure(self):
        self.tick()
        self.pair.app.ask.return_value = {"job": None, "state": {"history": "failed"}}
        self.tick(kit_backup.CAPTURE_TIMEOUT + 1)
        self.child.kill.assert_called_once()
        self.child.wait.assert_called_once()
        self.assertEqual(self.pair.app.ask.call_args.kwargs["outcome"],
                         {"job_id": self.job, "result": None})
        self.pair.save_worker_state.assert_called_once_with({"history": "failed"})

    def test_low_disk_does_not_spawn_and_reports_failure(self):
        self.disk.return_value = SimpleNamespace(free=kit_backup.CAPTURE_FREE - 1)
        self.tick()
        self.spawn.assert_not_called()
        self.pair.app.ask.return_value = {"job": None, "state": None}
        self.tick()
        self.assertEqual(self.pair.app.ask.call_args.kwargs["outcome"],
                         {"job_id": self.job, "result": None})


class BackupTickTests(unittest.TestCase):
    def setUp(self):
        self.app = SimpleNamespace(run=Path("fixture"), snapshot=Mock(return_value="snapshot"))
        self.control = self.app.run / "data/backup-control"
        self.job = {"job_id": str(uuid4()), "status": "running"}
        self.jobs = Mock()
        self.jobs.backup_control_dir.return_value = self.control
        self.jobs.list_backup_jobs.return_value = []
        self.jobs.claim_next_backup.return_value = None
        self.worker = Mock()
        self.enterContext(patch.dict(sys.modules, {
            "backup_jobs": self.jobs, "scripts.backup_worker": self.worker,
        }))

    def test_idle_heartbeat_never_requests_snapshot(self):
        for _ in range(3):
            self.assertEqual(kit_backup.worker_tick(self.app), {"job": None, "state": None})
        self.assertEqual(self.jobs.write_worker_heartbeat.call_count, 3)
        self.assertEqual(self.worker.enqueue_due_scheduled_backup.call_count, 3)
        self.app.snapshot.assert_not_called()

    def test_running_job_survives_repeated_ticks_without_new_schedule_or_snapshot(self):
        self.jobs.claim_next_backup.return_value = self.job
        first = kit_backup.worker_tick(self.app)
        self.assertEqual(first, {"job": self.job["job_id"], "state": "snapshot"})
        self.jobs.list_backup_jobs.return_value = [self.job]
        self.assertEqual(kit_backup.worker_tick(self.app), {"job": self.job["job_id"], "state": None})
        self.jobs.claim_next_backup.assert_called_once_with(self.control)
        self.worker.enqueue_due_scheduled_backup.assert_called_once()
        self.app.snapshot.assert_called_once()

    def test_failed_capture_records_terminal_job(self):
        self.jobs.list_backup_jobs.return_value = [self.job]
        reply = kit_backup.worker_tick(self.app, {"job_id": self.job["job_id"], "result": None})
        self.assertEqual(reply, {"job": None, "state": "snapshot"})
        self.assertEqual(self.jobs.finish_backup_job.call_args.kwargs["status"], "failed")
        self.worker.enqueue_due_scheduled_backup.assert_not_called()

    def test_verified_capture_closes_exact_running_job(self):
        self.jobs.list_backup_jobs.return_value = [self.job]
        result = {"backup_id": "fixture"}
        reply = kit_backup.worker_tick(self.app, {"job_id": self.job["job_id"], "result": result})
        self.assertEqual(reply, {"job": None, "state": "snapshot"})
        self.jobs.finish_backup_job.assert_called_once_with(
            self.job, status="succeeded", result=result, control_dir=self.control,
        )
        self.worker.enqueue_due_scheduled_backup.assert_not_called()

    def test_stale_or_ambiguous_results_cannot_complete_another_job(self):
        for jobs in ([], [self.job], [self.job, self.job]):
            with self.subTest(count=len(jobs)), self.assertRaises(ValueError):
                self.jobs.list_backup_jobs.return_value = jobs
                kit_backup.worker_tick(self.app, {"job_id": str(uuid4()), "result": {}})
        self.jobs.finish_backup_job.assert_not_called()
        self.app.snapshot.assert_not_called()


if __name__ == "__main__":
    unittest.main()

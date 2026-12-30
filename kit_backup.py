"""Active-owner backup service. Only the elected controller can publish a set."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

from backup_retention import CAPTURE_FREE, CAPTURE_TIMEOUT, MAX_ARCHIVE, POLICY, SET_ID


def worker_tick(app, outcome=None):
    """Called through the private pipe, serialized with all local and forwarded HTTP."""
    from backup_jobs import (
        backup_control_dir, claim_next_backup, finish_backup_job, list_backup_jobs,
        write_worker_heartbeat,
    )
    from scripts.backup_worker import enqueue_due_scheduled_backup

    control = backup_control_dir()
    if control != app.run / "data/backup-control":
        raise ValueError("Unexpected backup control directory")
    running = [job for job in list_backup_jobs(control_dir=control, limit=None)
               if job["status"] == "running"]
    if len(running) > 1:
        raise ValueError("Multiple running jobs")
    job = running[0] if running else None
    changed = False
    if outcome is not None:
        if not job or job["job_id"] != outcome["job_id"]:
            raise ValueError("Stale backup result")
        if outcome["result"] is None:
            finish_backup_job(job, status="failed", control_dir=control,
                              error="保存または検査に失敗しました。稼働機の空き容量と実行ログを確認してください。")
        else:
            finish_backup_job(job, status="succeeded", result=outcome["result"], control_dir=control)
        job = None
        changed = True
    elif not job:
        enqueue_due_scheduled_backup(SimpleNamespace(control_dir=control))
        job = claim_next_backup(control)
        changed = job is not None
    # This is a local liveness signal, deliberately excluded from the replicated ZIP.
    write_worker_heartbeat(control)
    return {"job": job["job_id"] if job else None, "state": app.snapshot() if changed else None}


def private(path):
    path.mkdir(mode=0o700, exist_ok=True)
    if (path.resolve() != path or not path.is_dir() or path.stat().st_uid != os.geteuid()
            or path.stat().st_mode & 0o077):
        raise ValueError("Unsafe backup directory")
    return path


def sync(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class BackupService:
    """The controller owns the subprocess, never the HTTP server or standby."""

    def __init__(self, kit, record):
        from backup_copy import BackupCopy

        self.root = kit.ROOT
        self.python = kit.PYTHON
        self.record = record
        self.vault = self.root / "backups"
        self.copy = BackupCopy(self.root)
        self.due = 0.0
        self.stage = self.child = self.job = self.outcome = None

    def discard(self):
        # Demotion revokes publication. Only the original private stage can be discarded.
        if self.child is not None:
            if self.child.poll() is None:
                self.child.kill()
            self.child.wait()
        if self.stage is not None:
            self.stage.cleanup()
        self.stage = self.child = self.job = self.outcome = None
        self.due = 0.0

    def _start(self, node, job, sha):
        if str(UUID(job)) != job or not re.fullmatch("[a-f0-9]{64}", sha):
            raise ValueError("Invalid job or generation")
        private(self.vault)
        private(self.vault / "archives")
        if shutil.disk_usage(self.vault).free < CAPTURE_FREE:
            raise OSError("Insufficient backup reserve")
        self.stage = tempfile.TemporaryDirectory(prefix=".capture-", dir=self.vault)
        self.job = job
        self.sha = sha
        self.deadline = time.monotonic() + CAPTURE_TIMEOUT
        self.child = subprocess.Popen(  # noqa: S603 -- fixed local program, no shell
            [str(self.python), "-B", str(self.root / "backup_capture.py"), sha, job, self.stage.name],
            cwd=self.root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.record("backup_started", node=node, job=job, source=sha)

    def _publish(self, node):
        stage = Path(self.stage.name)
        result = json.loads((stage / "result.json").read_bytes())
        name = result["backup_id"]
        digest = result["archive_sha256"]
        if (not SET_ID.fullmatch(name)
                or not re.fullmatch("[0-9a-f]{64}", digest)
                or result["verification_status"] != "ok" or result["format_version"] != 2
                or result["retention_policy"] != POLICY or type(result["archive_bytes"]) is not int
                or not 0 < result["archive_bytes"] <= MAX_ARCHIVE
                or result["source_sha256"] != self.sha or result["node"] != node):
            raise ValueError("Invalid backup result")
        folder = stage / name
        manifest = (folder / "manifest.json").read_bytes()
        archive = stage / "archive.zip"
        if (folder.is_symlink() or archive.is_symlink() or archive.stat().st_size != result["archive_bytes"]
                or hashlib.sha256(manifest).hexdigest() != result["manifest_sha256"]
                or json.loads(manifest)["actor_ref"] != self.job
                or (folder / "COMPLETE").read_text().strip() != name):
            raise ValueError("Mismatched capture")
        target = private(self.vault) / name
        copies = private(self.vault / "archives")
        if target.exists() or target.is_symlink():
            raise FileExistsError("Backup already exists")
        # No replacement of any existing copy, even on a hash collision.
        os.link(archive, copies / (digest + ".zip"))
        archive.unlink()
        sync(copies)
        folder.rename(target)
        sync(self.vault)
        return result

    def tick(self, pair):
        """Run under the election lock. Slow validation and compression run outside it."""
        now = time.monotonic()
        if (pair.end.is_set() or pair.store.blocked or pair.active != pair.me or not pair.app
                or (pair.connected and pair.remote_ready)):
            self.discard()
            return
        if now < self.due:
            return
        self.due = now + 1.5
        if self.child is not None:
            status = self.child.poll()
            if status is not None or now >= self.deadline:
                job = self.job
                result = None
                try:
                    if status != 0:
                        raise RuntimeError("Capture failed")
                    result = self._publish(pair.me)
                except Exception as exc:
                    self.record("backup_failed", job=job, reason=type(exc).__name__)
                finally:
                    self.discard()
                self.outcome = {"job_id": job, "result": result}
        reply = pair.app.ask("backup", limit=4, outcome=self.outcome)
        if reply["state"] is not None:
            pair.save_worker_state(reply["state"])
        if self.outcome:
            self.record("backup_finished", node=pair.me, job=self.outcome["job_id"],
                        verified=self.outcome["result"] is not None)
            self.outcome = None
        job = reply["job"]
        if self.child is not None and self.job != job:
            raise ValueError("Backup changed while capturing")
        # Wait for the running request to reach the standby when both nodes are online.
        # A surviving node can resume a replicated running request with the same UUID.
        if job and not self.child and (not pair.connected or pair.acked == pair.store.tip):
            try:
                self._start(pair.me, job, pair.store.tip.split(":")[1])
            except Exception as exc:
                self.record("backup_start_failed", job=job, reason=type(exc).__name__)
                self.discard()
                self.outcome = {"job_id": job, "result": None}

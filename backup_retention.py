"""Local, opt-in rotation. The peer can attest to coverage, never name a file.

Each new format-2 capture carries POLICY in the committed history. The two
controllers independently derive their plan from that history and hash their
own ZIPs. Only matching plans with complete coverage can retire a generation.
An immutable local receipt prevents peer repair from recreating it. An interrupted
cleanup may leave extra files for manual review, never an instruction to rm a tree.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import hashlib
import json
import os
import re
import stat
import time
from uuid import UUID
import zipfile


POLICY = "kit-30-7-v1"
KEEP = 30
MIN_AGE = timedelta(days=7)
MAX_ARCHIVE = 600 * 1024**2
RESERVE = 2 * 1024**3
CAPTURE_FREE = RESERVE + 2 * 1024**3
CAPTURE_TIMEOUT = 600
SET_ID = re.compile(r"open-hoikuict_([0-9]{8}T[0-9]{12}Z)_[0-9a-f]{12}_[0-9a-f]{8}")
SHA = re.compile(r"[0-9a-f]{64}")


def _require(ok):
    if not ok:
        raise ValueError("unsafe backup rotation")


def _sync(directory):
    fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def capture_lock(vault, *, rotate=False):
    """The child may wait for cleanup. Cleanup always yields to an active child."""
    import fcntl

    fd = os.open(vault, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB if rotate else fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


def _check(path, *, directory=False):
    info = path.lstat()
    _require(info.st_uid == os.geteuid() and not info.st_mode & 0o077)
    _require(stat.S_ISDIR(info.st_mode) if directory else
             stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    return info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns


def _hash(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@dataclass(frozen=True)
class Generation:
    sha: str
    size: int
    node: str
    name: str
    manifest: str
    job: str
    finished: datetime

    @classmethod
    def parse(cls, job):
        data = job["result"]
        name = data["backup_id"]
        match = SET_ID.fullmatch(name)
        _require(job["schema_version"] == 1 and str(UUID(job["job_id"])) == job["job_id"]
                 and job["trigger"] in ("manual", "scheduled") and job["status"] == "succeeded"
                 and data["retention_policy"] == POLICY and data["format_version"] == 2
                 and data["verification_status"] == "ok" and data["node"] in ("a", "b")
                 and SHA.fullmatch(data["archive_sha256"]) and SHA.fullmatch(data["manifest_sha256"])
                 and SHA.fullmatch(data["source_sha256"]) and type(data["archive_bytes"]) is int
                 and 0 < data["archive_bytes"] <= MAX_ARCHIVE and match)
        finished = datetime.fromisoformat(job["finished_at_utc"])
        _require(finished.utcoffset() == timedelta(0))
        _require(datetime.strptime(match[1], "%Y%m%dT%H%M%S%fZ").replace(tzinfo=UTC) <= finished)
        return cls(data["archive_sha256"], data["archive_bytes"], data["node"], name,
                   data["manifest_sha256"], job["job_id"], finished)

    def receipt(self):
        return f"{POLICY} {self.job} {self.name} {self.sha}\n".encode("ascii")


def expired(generations):
    """Require a full week of newer successful history, even if the clock jumps."""
    ordered = sorted(generations, key=lambda g: (g.finished, g.name), reverse=True)
    if len(ordered) <= KEEP:
        return ()
    # Keep each node's latest complete set for its next count comparison.
    baselines = {node: max(g.name for g in ordered if g.node == node)
                 for node in {g.node for g in ordered}}
    cutoff = min(datetime.now(UTC), ordered[0].finished) - MIN_AGE
    return tuple(g for g in reversed(ordered[KEEP:])
                 if g.finished < cutoff and g.name != baselines[g.node])


def _verified_tree(folder, archive, generation):
    """Only original, unmodified local files are eligible. Never extract a ZIP."""
    _check(folder, directory=True)
    files = {}
    directories = []
    with zipfile.ZipFile(archive) as source:
        entries = set(source.namelist())
        _require(len(entries) == len(source.infolist())
                 and sum(i.file_size for i in source.infolist()) <= MAX_ARCHIVE)
        for path in folder.rglob("*"):
            key = path.relative_to(folder.parent).as_posix()
            if stat.S_ISDIR(path.lstat().st_mode):
                _check(path, directory=True)
                directories.append(path)
                entries.remove(key + "/")
            else:
                files[path] = _check(path)
                entries.remove(key)
                _require(files[path][2] == source.getinfo(key).file_size)
                with source.open(key) as stream:
                    _require(_hash(path) == hashlib.file_digest(stream, "sha256").hexdigest())
        _require(not entries and folder / "COMPLETE" in files and folder / "manifest.json" in files)
    _require((folder / "COMPLETE").read_bytes() == (generation.name + "\n").encode())
    manifest = (folder / "manifest.json").read_bytes()
    _require(hashlib.sha256(manifest).hexdigest() == generation.manifest)
    data = json.loads(manifest)
    _require(data["actor_ref"] == generation.job and data["backup_id"] == generation.name
             and data["format_version"] == 2 and data["status"] == "complete"
             and data["retention_class"] == "daily")
    return files, directories


class Rotation:
    """Single-threaded, local to the copy worker. All errors defer rotation."""

    def __init__(self, vault):
        self.vault = vault
        self.receipts = vault / "retired"
        self.fingerprints = {}
        self.jobs = ()
        self.targets = ()
        self.target_ids = set()
        self.done = set()
        self.coverage = None
        self.next_check = 0

    def plan(self, jobs):
        if self.jobs == jobs:
            return
        targets = expired(jobs)
        done = set()
        if jobs and os.path.lexists(self.receipts):
            _check(self.receipts, directory=True)
            for g in jobs:
                receipt = self.receipts / g.sha
                if os.path.lexists(receipt):
                    _require(_check(receipt)[2] == len(g.receipt()) and receipt.read_bytes() == g.receipt())
                    done.add(g.sha)
        self.jobs, self.targets, self.done = jobs, targets, done
        self.target_ids = {g.sha for g in targets}
        self.coverage, self.next_check = None, 0

    def _verify(self):
        # ZIPs are immutable. Rehash after every local change or process restart.
        proofs = {}
        digest = hashlib.sha256()
        for g in self.jobs:
            digest.update(g.receipt())
            if g.sha in self.done:
                _require(g.sha in self.target_ids)
                continue
            path = self.vault / "archives" / (g.sha + ".zip")
            signature = _check(path)
            _require(signature[2] == g.size)
            if self.fingerprints.get(g.sha) != signature:
                _require(_hash(path) == g.sha and signature == _check(path))
            proofs[g.sha] = signature
        self.fingerprints = proofs
        for g in self.targets:
            digest.update(g.receipt())
        self.coverage = digest.hexdigest()

    def _original(self, g):
        archive = self.vault / "archives" / (g.sha + ".zip")
        folder = self.vault / g.name
        node = (self.vault.parent / "role").read_text(encoding="ascii").strip()
        _require(node in ("a", "b"))
        if g.node == node:
            return _verified_tree(folder, archive, g)
        _require(not os.path.lexists(folder))
        return {}, []

    def _retire(self, g):
        archive = self.vault / "archives" / (g.sha + ".zip")
        folder = self.vault / g.name
        files, directories = self._original(g)
        with capture_lock(self.vault, rotate=True):
            self._verify()
            _require(all(_check(p) == sig for p, sig in files.items()))
            self.receipts.mkdir(mode=0o700, exist_ok=True)
            _check(self.receipts, directory=True)
            receipt = self.receipts / g.sha
            with os.fdopen(os.open(receipt, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
                out.write(g.receipt())
                out.flush()
                os.fsync(out.fileno())
            _sync(self.receipts)
            _sync(self.vault)
            self.done.add(g.sha)
            # Delete only enumerated files. No recursive deletion, even if an
            # administrator adds a new file or directory after verification.
            if files:
                for path in files:
                    path.unlink()
                for path in sorted(directories, reverse=True):
                    path.rmdir()
                folder.rmdir()
                _sync(self.vault)
            archive.unlink()
            _sync(archive.parent)

    def step(self, peer):
        if not self.targets:
            return None
        now = time.monotonic()
        if now >= self.next_check:
            self.coverage = None
            self.next_check = now + 30
            self._verify()
            # Withhold attestation on BOTH nodes if an original is damaged,
            # contains a manually added file, or the vault paths are unsafe.
            for g in self.targets:
                if g.sha not in self.done:
                    self._original(g)
        if self.coverage and self.coverage == peer and self.target_ids != self.done:
            for g in self.targets:
                if g.sha not in self.done:
                    self._retire(g)
                    break
        return self.coverage

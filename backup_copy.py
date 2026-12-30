"""Optional peer repair of opaque backup ZIPs, independent of elections and app state.

Both peers derive the allowlist from their own committed job history. Only a digest
and a fixed-size chunk offset cross the already authenticated transport. No peer
paths, archive extraction, or remote deletion. Peers also attest to local ZIP
coverage for independent rotation. One pair process owns each root.
"""
import base64
import hashlib
import json
import os
import re
import shutil
import stat
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from backup_retention import Generation, MAX_ARCHIVE, POLICY, RESERVE, Rotation


CHUNK = 1024 * 1024
MAX_ENCODED = 4 * ((CHUNK + 2) // 3)
SHA = re.compile(r"[0-9a-f]{64}")
HISTORY = re.compile(r"data/backup-control/history/[A-Za-z0-9_-]+\.json")


def _require(condition):
    if not condition:
        raise ValueError("invalid backup transfer")


def _private(info, directory=False):
    _require(info.st_uid == os.geteuid() and not info.st_mode & 0o077)
    _require(stat.S_ISDIR(info.st_mode) if directory else
             stat.S_ISREG(info.st_mode) and info.st_nlink == 1)


def _open(path, mode):
    def opener(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)

    return open(path, mode, opener=opener)


class _Catalog(dict):
    jobs = ()


def _catalog(path):
    result = _Catalog()
    managed = []
    valid = True
    with _open(path, "rb") as stream:
        info = os.fstat(stream.fileno())
        _require(stat.S_ISREG(info.st_mode) and info.st_size <= 68 * 1024**2)
        with zipfile.ZipFile(stream) as state:
            entries = state.infolist()
            _require(len(entries) <= 8192 and sum(i.file_size for i in entries) <= 64 * 1024**2)
            for item in sorted(entries, key=lambda i: i.filename, reverse=True):
                if not HISTORY.fullmatch(item.filename):
                    continue
                try:
                    _require(item.file_size <= 256 * 1024)
                    job = json.loads(state.read(item))
                    if job["status"] != "succeeded":
                        continue
                    data = job["result"]
                    sha, size = data["archive_sha256"], data["archive_bytes"]
                    _require(data["node"] in ("a", "b") and data.get("verification_status", "ok") == "ok"
                             and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", data["backup_id"])
                             and SHA.fullmatch(sha) and type(size) is int and 0 < size <= MAX_ARCHIVE)
                    _require(sha not in result)
                    result[sha] = size
                    if data.get("retention_policy") == POLICY:
                        managed.append(Generation.parse(job))
                except (KeyError, ValueError, TypeError, RecursionError, AttributeError):
                    valid = False  # never turn questionable metadata into a deletion
    if (valid and len({g.job for g in managed}) == len(managed)
            and len({g.name for g in managed}) == len(managed)):
        result.jobs = tuple(managed)
    return result


class _Transfer:
    """All filesystem work runs serially outside the pair lock."""

    def __init__(self, root):
        self.root = root
        self.folder = root / "backups" / "archives"
        self.partial = self.folder / ".peer.partial"
        self.tip = None
        self.catalog = {}
        self.missing = []
        self.receiving = None
        self.refresh = 0
        self.rotation = Rotation(self.folder.parent)
        self.rotation_error = None

    def _directories(self):
        _private(self.root.lstat(), True)
        for folder in (self.folder.parent, self.folder):
            folder.mkdir(mode=0o700, exist_ok=True)
            _private(folder.lstat(), True)

    def _serve(self, sha, offset):
        size = self.catalog.get(sha, 0)
        if offset >= size or offset % CHUNK:
            return None
        with _open(self.folder / (sha + ".zip"), "rb") as file:
            info = os.fstat(file.fileno())
            _private(info)
            _require(info.st_size == size)
            file.seek(offset)
            data = file.read(min(CHUNK, size - offset))
            _require(len(data) == min(CHUNK, size - offset))
            return [sha, offset, base64.b64encode(data).decode("ascii")]

    def _accept(self, sha, offset, encoded):
        if sha != self.receiving or offset != self.offset:
            return  # stale or duplicate response
        size = self.catalog[sha]
        data = base64.b64decode(encoded, validate=True)
        _require(len(data) == min(CHUNK, size - offset))
        if not offset:
            # A crash leaves at most this one private, never-published staging name.
            self.partial.unlink(missing_ok=True)
        if shutil.disk_usage(self.folder).free < size - offset + RESERVE:
            raise OSError("insufficient backup reserve")
        with _open(self.partial, "xb" if not offset else "r+b") as file:
            info = os.fstat(file.fileno())
            _private(info)
            _require(info.st_size == offset)
            file.seek(offset)
            _require(file.write(data) == len(data))
            self.offset += len(data)
            self.deadline = time.monotonic() + 15
            if self.offset != size:
                return
            file.flush()
            os.fsync(file.fileno())
        with _open(self.partial, "rb") as file:
            info = os.fstat(file.fileno())
            _private(info)
            _require(info.st_size == size and hashlib.file_digest(file, "sha256").hexdigest() == sha)
        os.link(self.partial, self.folder / (sha + ".zip"), follow_symlinks=False)
        self.partial.unlink()
        fd = os.open(self.folder, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        self.receiving = None

    def step(self, tip, path, incoming):
        now = time.monotonic()
        changed = tip != self.tip
        if changed:
            catalog = _catalog(path)
            if self.receiving and catalog.get(self.receiving) != self.catalog[self.receiving]:
                self.receiving = None
            self.catalog, self.tip = catalog, tip
        if not self.catalog or (not changed and not incoming and not self.receiving
                                and not self.missing and now < self.refresh and not self.rotation.targets):
            return {}
        self._directories()
        if changed or now >= self.refresh:
            self.missing = [sha for sha in self.catalog if sha != self.receiving
                            and not os.path.lexists(self.folder / (sha + ".zip"))
                            and not os.path.lexists(self.rotation.receipts / sha)]
            self.refresh = now + 60
        response = {}
        if "ask" in incoming:
            try:
                chunk = self._serve(*incoming["ask"])
                if chunk:
                    response["chunk"] = chunk
            except (OSError, ValueError):
                pass  # never let missing local files break reverse-direction copies
            sha = incoming["ask"][0]
            if sha in self.catalog and "chunk" not in response:
                response["unavailable"] = sha
        if "chunk" in incoming and self.receiving:
            self._accept(*incoming["chunk"])
        if self.receiving and (now > self.deadline or self.receiving == incoming.get("unavailable")):
            self.receiving = None  # allow other missing jobs to progress
        if not self.receiving and self.missing:
            self.receiving = self.missing.pop(0)
            self.offset = 0
            self.deadline = now + 15
        if self.receiving:
            response["ask"] = [self.receiving, self.offset]
        elif not response:
            try:
                self.rotation.plan(self.catalog.jobs)
                proof = self.rotation.step(incoming.get("coverage"))
                if proof:
                    response["coverage"] = proof
                    self.rotation_error = None
            except Exception as exc:
                self.rotation_error = type(exc).__name__
                self.rotation.coverage = None
                self.rotation.next_check = now + 60
        return response


class BackupCopy:
    """Pair calls receive/packet under its lock. No blocking I/O or work backlog."""

    def __init__(self, root: Path):
        self.worker = _Transfer(root)
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="backup-copy")
        self.pending = None
        self.inbox = {}
        self.retry = 0
        self.last_error = None
        self.fast_until = 0
        self.last_ask = None
        self.ask_retry = 0

    @property
    def busy(self):
        return time.monotonic() < self.fast_until

    def receive(self, msg: dict) -> None:
        if not isinstance(msg, dict):
            return
        if isinstance(msg.get("unavailable"), str) and SHA.fullmatch(msg["unavailable"]):
            self.inbox["unavailable"] = msg["unavailable"]
        if isinstance(msg.get("coverage"), str) and SHA.fullmatch(msg["coverage"]):
            self.inbox["coverage"] = msg["coverage"]
        for key, length in (("ask", 2), ("chunk", 3)):
            part = msg.get(key)
            if (type(part) is list and len(part) == length and isinstance(part[0], str)
                    and SHA.fullmatch(part[0]) and type(part[1]) is int
                    and 0 <= part[1] < MAX_ARCHIVE
                    and (length == 2 or isinstance(part[2], str) and len(part[2]) <= MAX_ENCODED)):
                self.inbox[key] = part.copy()
                self.fast_until = time.monotonic() + 2

    def packet(self, tip: str, blob_path: Path) -> dict:
        if not tip or time.monotonic() < self.retry:
            return {}
        result = {}
        if self.pending:
            if not self.pending.done():
                return {}
            try:
                response = self.pending.result()
                if self.worker.tip == tip:
                    result = response
                    if "ask" in result:
                        # Give the asynchronous response time to arrive. Sending a
                        # duplicate every heartbeat would waste most of the LAN.
                        now = time.monotonic()
                        if result["ask"] == self.last_ask and now < self.ask_retry:
                            result.pop("ask")
                        else:
                            self.last_ask, self.ask_retry = result["ask"].copy(), now + 1
                            self.fast_until = now + 2
            except Exception as exc:
                self.last_error = type(exc).__name__
                self.worker.receiving = None
                self.worker.refresh = 0
                self.pending = None
                self.inbox.clear()
                self.retry = time.monotonic() + 10
                return {}
        self.pending = self.executor.submit(self.worker.step, tip, blob_path, self.inbox)
        self.inbox = {}
        return result

    def close(self):
        self.executor.shutdown(wait=True)

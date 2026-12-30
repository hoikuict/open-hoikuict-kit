"""Durable, append-only snapshot history for the two-node beta.

Only the current snapshot travels with its ordered lineage. An authenticated
peer supplies the lineage; the hashes bind its order, not the peer's identity.
No election, automatic conflict resolution or rollback occurs here.
"""

import fcntl
import json
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path

import auto_store
import duo_node
import kit

MAX_CHAIN = 100000


def _need(ok, why):
    if not ok:
        raise ValueError(why)


def _entry(parent, role, sha):
    proof = duo_node.digest(f"g5s-twin-v1:{kit.BUILD}:{parent}:{role}:{sha}".encode())
    return f"{role}:{sha}:{proof}"


def _validate(chain):
    _need(isinstance(chain, list) and 0 < len(chain) <= MAX_CHAIN, "invalid lineage")
    parent = ""
    for entry in chain:
        _need(
            isinstance(entry, str) and re.fullmatch("[abs]:[0-9a-f]{64}:[0-9a-f]{64}", entry),
            "invalid generation",
        )
        role, sha, _ = entry.split(":")
        _need(
            (role == "s") == (not parent) and entry == _entry(parent, role, sha),
            "inconsistent lineage",
        )
        _need(not parent or sha != parent.split(":")[1], "redundant generation")
        parent = entry
    return parent.split(":")[1]


def _sync(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _json(item):
    return json.dumps(item, separators=(",", ":"), sort_keys=True).encode()


def _read(path):
    _need(not path.is_symlink() and path.is_file(), "missing or invalid state file")
    _need(path.stat().st_size <= auto_store.MAX_ARCHIVE, "oversize state file")
    return path.read_bytes()


def _publish(path, data, *, replace=False):
    """Make complete bytes visible in one operation. Only HEAD may change."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temp = Path(file.name)
        try:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            file.close()
            if replace:
                os.replace(temp, path)
            else:
                try:
                    os.link(temp, path)
                except FileExistsError:
                    _need(_read(path) == data, "immutable object mismatch")
            _sync(path.parent)
        finally:
            temp.unlink(missing_ok=True)


class Store:
    def __init__(self, root: Path, role: str):
        _need(role in ("a", "b"), "role")
        self.role = role
        self.root = root.absolute() / "store"
        _need(self.root.parent.resolve() == self.root.parent, "linked store parent")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        _need(
            not self.root.is_symlink()
            and not self.root.parent.is_symlink()
            and self.root.stat().st_uid == os.getuid()
            and not self.root.stat().st_mode & 0o077,
            "unsafe store",
        )
        _sync(self.root.parent)
        self.head = self.root / "HEAD.json"
        self.flag = self.root / "CONFLICT.json"
        self.chain = []
        self.sample = {}
        self.blocked = self.flag.exists() or self.flag.is_symlink()
        if self.head.exists() or self.head.is_symlink():
            info = json.loads(_read(self.head))
            self.chain = info["chain"]
            _validate(self.chain)
            _need(_read(self.head) == self._head(self.chain), "wrong store metadata")
            self.sample = self._inspect(self.data())
        else:
            _need(not any(self.root.iterdir()), "incomplete store")

    @property
    def tip(self):
        return self.chain[-1] if self.chain else ""

    def _head(self, chain):
        return _json(dict(role=self.role, build=kit.BUILD, chain=chain))

    def _inspect(self, data):
        if getattr(kit, "DELTA_SYNC", False):
            import delta_store

            if data.startswith(delta_store.MAGIC):
                with tempfile.TemporaryDirectory(dir=self.root) as folder:
                    return delta_store.restore(data, Path(folder), inspect_only=True)
        return duo_node.inspect(data, root=self.root)

    @contextmanager
    def _writer(self):
        # Also catch a stale Store instance if another process advanced HEAD.
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.blocked = self.blocked or self.flag.exists() or self.flag.is_symlink()
            if self.chain:
                _need(_read(self.head) == self._head(self.chain), "stale store")
                # Refuse to supersede an unreadable or silently corrupted current copy.
                self.data()
            else:
                _need(not any(self.root.iterdir()), "store not empty")
            yield
        finally:
            os.close(fd)

    def data(self) -> bytes:
        sha = _validate(self.chain)
        data = _read(self.root / (sha + ".zip"))
        _need(duo_node.digest(data) == sha, "damaged snapshot")
        return data

    def _archive(self, chain, data):
        sha = _validate(chain)
        _need(
            isinstance(data, bytes)
            and len(data) <= auto_store.MAX_ARCHIVE
            and duo_node.digest(data) == sha,
            "snapshot mismatch",
        )
        sample = self._inspect(data)
        path = self.root / (sha + ".zip")
        _publish(path, data)
        _need(duo_node.digest(_read(path)) == sha, "snapshot disk verification")
        return sample

    def _advance(self, chain, data):
        _need(not self.blocked, "conflict")
        sample = self._archive(chain, data)
        _publish(self.head, self._head(chain), replace=bool(self.chain))
        self.chain, self.sample = list(chain), sample
        return True

    def seed(self, data: bytes):
        with self._writer():
            _need(not self.chain, "already seeded")
            return self._advance([_entry("", "s", duo_node.digest(data))], data)

    def save(self, data: bytes):
        with self._writer():
            _need(self.chain and not self.blocked, "not writable")
            sha = duo_node.digest(data)
            if _validate(self.chain) == sha:
                return False
            return self._advance([*self.chain, _entry(self.tip, self.role, sha)], data)

    def compare(self, chain):
        _validate(self.chain)
        _validate(chain)
        n = min(len(self.chain), len(chain))
        if self.chain[:n] != chain[:n]:
            return "fork"
        if len(self.chain) == len(chain):
            return "same"
        return "ahead" if len(self.chain) > len(chain) else "behind"

    def adopt(self, chain, data: bytes):
        chain = list(chain)
        with self._writer():
            _need(self.compare(chain) == "behind", "not a descendant")
            return self._advance(chain, data)

    def freeze(self, chain, data: bytes | None = None):
        chain = list(chain)
        with self._writer():
            _need(self.chain, "not seeded")
            self.blocked = True
            # Block first. Even a corrupt or missing peer archive must never
            # silently re-enable writes on a subsequent restart.
            if not self.flag.exists():
                _publish(self.flag, _json(dict(local=self.chain, peer=chain)))
            _validate(chain)
            if data is not None:
                self._archive(chain, data)
                _publish(
                    self.root / ("peer-" + chain[-1].split(":")[2] + ".json"),
                    _json(dict(chain=chain)),
                )

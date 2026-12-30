"""Private, immutable SHA-256 blocks. HEAD is advanced only after full verification."""
import base64
import hashlib
import io
import json
import os
import re
import sqlite3
import stat
import struct
import tempfile
import zipfile
from contextlib import closing
from functools import lru_cache
from pathlib import Path

import auto_store as state
import kit

MAGIC = b"KITD1\n"
INDEX = "index-v1.json"
CONTROL = "data/backup-control/"
MIB = 1 << 20
LIMIT = 16 * MIB
BLOCK = 256 * 1024
BATCH = 2 * MIB
SHA = re.compile("[0-9a-f]{64}")
need = state._require


def digest(data):
    return hashlib.sha256(data).hexdigest()


def directory():
    root = kit.ROOT / "twin" / "objects"
    need(root.resolve() == root, "unsafe object path")
    if not root.exists():
        root.mkdir(mode=0o700, exist_ok=True)
        sync(root.parent)
    info = root.lstat()
    need(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
         and not info.st_mode & 0o077, "unsafe object directory")
    return root


def sync(root):
    fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def signature(path):
    st = path.lstat()
    need(stat.S_ISREG(st.st_mode), "unsafe file")
    return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size


def read(root, sha, size):
    need(SHA.fullmatch(sha) and 0 < size <= BLOCK, "invalid object")
    path = root / sha
    need(signature(path)[-1] == size, "object size")
    with path.open("rb") as src:
        data = src.read(size + 1)
    need(len(data) == size and digest(data) == sha, "object damaged")
    return data


@lru_cache(maxsize=32768)
def checked(root, sha, size, stamp):
    read(root, sha, size)


def put(root, sha, data):
    need(SHA.fullmatch(sha) and 0 < len(data) <= BLOCK and digest(data) == sha, "invalid data")
    path = root / sha
    if not path.exists():
        with tempfile.NamedTemporaryFile(dir=root, delete=False) as out:
            temp = Path(out.name)
            try:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
                out.close()
                try:
                    os.link(temp, path)
                except FileExistsError:
                    pass
            finally:
                temp.unlink(missing_ok=True)
    checked(root, sha, len(data), signature(path))


def describe(root, src, size):
    blocks = []
    full = hashlib.sha256()
    left = size
    while left:
        data = src.read(min(left, BLOCK))
        need(len(data) == min(left, BLOCK), "short file")
        left -= len(data)
        sha = digest(data)
        put(root, sha, data)
        blocks.append(sha)
        full.update(data)
    need(not src.read(1), "growing file")
    return [size, full.hexdigest(), blocks]


# Private worker runs one app under the pair request lock. Never share its cache with a peer.
_cache = {}


def stamp(path, db):
    values = [signature(path)]
    if db:
        for suffix in ("-wal", "-journal"):
            side = path.with_name(path.name + suffix)
            need(not side.is_symlink(), "linked journal")
            values.append(signature(side) if side.exists() else None)
    return tuple(values)


def pack(folder):
    folder = folder.absolute()
    state._config(folder)
    root = directory()
    inline = {"build.txt": kit.BUILD.encode(), kit.ENV: (folder / kit.ENV).read_bytes()}
    total = sum(map(len, inline.values()))
    metadata = total
    entries, cache = {}, {}
    with state._readers(folder, guard=True) as readers:
        dbs = dict(zip(state.DATABASES, readers))
        paths = list(dbs)
        for top in ("data", "storage"):
            tree = folder / top
            need(not tree.is_symlink() and (not tree.exists() or tree.is_dir()), "invalid tree")
            for i, path in enumerate(tree.rglob("*")):
                need(i < 2 * state.MAX_FILES and not path.is_symlink(), "invalid data tree")
                name = path.relative_to(folder).as_posix()
                if (path.is_dir() or name in dbs or name == CONTROL + "worker-heartbeat.json"
                        or any(name == db + suffix for db in dbs for suffix in state.SIDECARS)):
                    continue
                paths.append(name)
        need(len(paths) + len(inline) <= state.MAX_FILES, "file count")
        for name in sorted(paths):
            path = state._regular(folder, name)
            db = dbs.get(name)
            before = stamp(path, db)
            size = before[0][-1]
            if db:
                size = (db.execute("PRAGMA page_count").fetchone()[0]
                        * db.execute("PRAGMA page_size").fetchone()[0])
                need(size > 0, "empty db")
            total += size
            need(total <= state.MAX_BYTES, "snapshot size")
            if name.startswith(CONTROL):
                metadata += size
                need(metadata < LIMIT, "control size")
                inline[name] = path.read_bytes()
            else:
                key = (root, path, before, size)
                entry = _cache.get(key)
                if entry is None:
                    if db:
                        with closing(sqlite3.connect(":memory:")) as copy:
                            db.backup(copy)
                            entry = describe(root, io.BytesIO(copy.serialize()), size)
                    else:
                        with path.open("rb") as stream:
                            entry = describe(root, stream, size)
                cache[key] = entries[name] = entry
            need(stamp(path, db) == before, "source changed during snapshot")
    sync(root)
    _cache.clear()
    _cache.update(cache)
    inline[INDEX] = json.dumps(entries, sort_keys=True, separators=(",", ":")).encode()
    need(sum(map(len, inline.values())) <= LIMIT, "metadata size")
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, data in sorted(inline.items()):
            archive.writestr(zipfile.ZipInfo(name), data, zipfile.ZIP_DEFLATED, compresslevel=1)
    blob = MAGIC + output.getvalue()
    need(len(blob) <= LIMIT, "index too large")
    return blob


def parts(entry):
    size, _, blocks = entry
    for i, sha in enumerate(blocks):
        yield sha, min(BLOCK, size - i * BLOCK)


def parse(blob):
    need(blob.startswith(MAGIC) and 30 < len(blob) <= LIMIT, "bad index")
    tag, disk, start, n, count, size, offset, comment = struct.unpack("<4s4H2IH", blob[-22:])
    need(tag == b"PK\x05\x06" and disk == start == comment == 0
         and n == count <= state.MAX_FILES and size <= 4*MIB
         and offset + size == len(blob)-len(MAGIC)-22, "bad directory")
    inline = {}
    with zipfile.ZipFile(io.BytesIO(blob[len(MAGIC):])) as z:
        need(len(z.filelist) == count and sum(i.file_size for i in z.filelist) <= LIMIT, "zip size")
        for item in z.filelist:
            name = item.filename
            need(name == item.orig_filename and name not in inline
                 and stat.S_IFMT(item.external_attr >> 16) in (0, stat.S_IFREG)
                 and item.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                 and not item.flag_bits & 1, "bad member")
            if name != INDEX:
                state._safe_name(name)
                need(name in ("build.txt", kit.ENV) or name.startswith(CONTROL), "unexpected metadata")
            inline[name] = z.read(item)
    need(inline.get("build.txt") == kit.BUILD.encode() and kit.ENV in inline and INDEX in inline,
         "missing metadata")
    raw = inline.pop(INDEX)
    entries = json.loads(raw)
    need(isinstance(entries, dict) and len(entries)+len(inline) <= state.MAX_FILES
         and json.dumps(entries, sort_keys=True, separators=(",", ":")).encode() == raw
         and set(state.DATABASES) <= entries.keys(), "bad file map")
    total = sum(map(len, inline.values()))
    sizes = {}
    for name, entry in entries.items():
        state._safe_name(name)
        need(name not in inline and not name.startswith(CONTROL)
             and isinstance(entry, list) and len(entry) == 3, "bad path")
        size, sha, blocks = entry
        need(type(size) is int and 0 <= size <= state.MAX_BYTES and SHA.fullmatch(sha)
             and isinstance(blocks, list) and len(blocks) == (size + BLOCK - 1)//BLOCK, "bad file")
        total += size
        need(total <= state.MAX_BYTES, "oversize")
        for key, length in parts(entry):
            need(SHA.fullmatch(key) and sizes.setdefault(key, length) == length, "bad reference")
    names = inline.keys() | entries.keys()
    for name in names:
        need(not any(str(p) in names for p in Path(name).parents), "file used as directory")
    return inline, entries, sizes


@lru_cache(maxsize=16384)
def verify_file(root, sha, blocks, stamps):
    full = hashlib.sha256()
    for key, length in blocks:
        full.update(read(root, key, length))
    need(full.hexdigest() == sha, "invalid file hash")


def restore(blob, stage, *, inspect_only=False, posts=None):
    inline, entries, _ = parse(blob)
    root = directory()
    for name, data in inline.items():
        if name != "build.txt":
            dest = stage / name
            dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with dest.open("xb") as output:
                output.write(data)
    state._config(stage)
    for name, entry in entries.items():
        blocks = tuple(parts(entry))
        if inspect_only and name not in state.DATABASES:
            verify_file(root, entry[1], blocks, tuple(signature(root / k) for k, _ in blocks))
            continue
        dest = stage / name
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        full = hashlib.sha256()
        with dest.open("xb") as output:
            for key, length in blocks:
                block = read(root, key, length)
                full.update(block)
                output.write(block)
        need(full.hexdigest() == entry[1], "file mismatch")
    with state._readers(stage) as dbs:
        for db in dbs:
            need(db.execute("PRAGMA quick_check").fetchall() == [("ok",)]
                 and db.execute("PRAGMA foreign_key_check").fetchone() is None, "db integrity")
        db = dbs[0]
        files = []
        for path, size in db.execute("SELECT storage_path,file_size FROM message_attachments ORDER BY rowid"):
            need(isinstance(path, str) and "/" not in path, "bad attachment name")
            item = entries.get("storage/message_attachments/" + path)
            need(item and item[0] == size, "bad attachment")
            files.append(item[1])
        result = dict(messages=db.execute("SELECT count(*) FROM messages WHERE deleted_at IS NULL")
                      .fetchone()[0], attachments=len(files))
        if posts:
            result.update(contents=files, counts=[db.execute(
                "SELECT count(*) FROM messages WHERE deleted_at IS NULL AND body=?", (p,)
            ).fetchone()[0] for p in posts])
        return result


class Exchange:
    """Bounded pull. Only serve content referenced by the local committed generation."""

    def __init__(self, record):
        self.record = record
        self.want = {}
        self.reply = {}
        self.pending = False
        self.received = self.sent = 0
        self.target = None
        self.remaining = {}

    @property
    def busy(self):
        return self.pending or bool(self.reply)

    def packet(self, msg, store):
        msg["delta"] = 1
        if self.want:
            msg["want"] = list(self.want)
        if self.reply and not store.blocked:
            tip, keys = self.reply
            self.reply = {}
            if store.tip == tip:
                root = directory()
                msg["blocks"] = {k: base64.b64encode(read(root, k, n)).decode("ascii")
                                 for k, n in keys.items()}
                self.sent += sum(keys.values())

    def receive(self, msg, store, relation):
        need(msg.get("delta") == 1, "update both nodes")
        self.reply = {}
        if relation == "ahead" and msg.get("want"):
            keys = msg["want"]
            need(isinstance(keys, list) and len(keys) <= 64, "request count")
            blob = store.data()
            if blob.startswith(MAGIC):
                _, _, sizes = parse(blob)
                # A request may refer to a tip that has just advanced.
                valid = {key: sizes[key] for key in keys if key in sizes}
                need(sum(valid.values()) <= BATCH, "large request")
                if valid:
                    self.reply = (store.tip, valid)
        if relation != "behind":
            self.want = {}
            self.pending = False
            self.target = None
            self.remaining = {}

    def complete(self, tip, data, msg):
        need(digest(data) == tip.split(":")[1], "index mismatch")
        if not data.startswith(MAGIC):
            return True
        self.pending = True
        root = directory()
        if tip != self.target:
            _, _, sizes = parse(data)
            missing = {}
            for key, length in sizes.items():
                try:
                    checked(root, key, length, signature(root / key))
                except FileNotFoundError:
                    missing[key] = length
            self.remaining = missing
            self.target = tip
        blocks = msg.get("blocks", {})
        need(isinstance(blocks, dict) and blocks.keys() <= self.want.keys(), "unexpected block")
        for key, encoded in blocks.items():
            if key not in self.remaining:
                continue
            size = self.remaining[key]
            need(isinstance(encoded, str) and len(encoded) == 4*((size+2)//3), "bad block size")
            payload = base64.b64decode(encoded, validate=True)
            need(len(payload) == size, "short block")
            put(root, key, payload)
            del self.remaining[key]
            self.received += size
        if blocks:
            sync(root)
        self.want = {}
        total = 0
        for key, size in self.remaining.items():
            if len(self.want) == 64 or total + size > BATCH:
                break
            self.want[key] = size
            total += size
        return not self.want

    def committed(self):
        self.target = None
        self.pending = False
        self.want = {}
        self.remaining = {}
        self.record("delta_committed", received_bytes=self.received, sent_bytes=self.sent)

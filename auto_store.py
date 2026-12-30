"""Validate and stage deterministic, fictional-data snapshots. No in-place restore."""

import io
import shutil
import sqlite3
import stat
import struct
import zipfile
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path, PurePosixPath

import kit

DATABASES = (kit.DB, "data/facility.sqlite")

REQUIRED = {"build.txt", kit.ENV, *DATABASES}
SIDECARS = ("-journal", "-wal", "-shm")
DELTA = getattr(kit, "DELTA_SYNC", False)
MAX_BYTES = (512 if DELTA else 64) * 1024 * 1024
MAX_FILES = 8192 if DELTA else 2048
MAX_ARCHIVE = 68 * 1024 * 1024


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _safe_name(name):
    path = PurePosixPath(name)
    _require(
        path.parts
        and path.as_posix() == name
        and not path.is_absolute()
        and ".." not in path.parts
        and all(c.isprintable() for c in name)
        and (name == kit.ENV or not any(p.startswith(".") for p in path.parts))
        and not name.lower().endswith((".py", ".pyc", ".pyd", ".so"))
        and not any(c in name for c in ("\\", ":", "\0"))
        and len(path.parts) <= 20
        and len(name) <= 500
        and not name.endswith(SIDECARS)
        and (name in REQUIRED or (len(path.parts) > 1 and path.parts[0] in {"data", "storage"})),
        "Unexpected snapshot path",
    )
    return path


def _regular(root, name):
    """Keep all path components inside the snapshot tree without following links."""
    path = root
    for part in _safe_name(name).parts:
        path = path / part
        _require(not path.is_symlink(), "Link in snapshot data")
    _require(path.is_file() and path.stat().st_nlink == 1, "Missing or linked file")
    return path


def _config(folder):
    _require(folder.resolve() == folder and folder.is_dir(), "Invalid data directory")
    _require(_regular(folder, kit.ENV).stat().st_size <= 65536, "Configuration too large")
    try:
        kit.check_config(folder)
    except SystemExit as error:
        raise ValueError("Invalid snapshot configuration") from error


@contextmanager
def _readers(folder, *, guard=False):
    """Acquire the write gates before reading either DB for a new snapshot."""
    with ExitStack() as stack:
        paths = [_regular(folder, name) for name in DATABASES]
        for path in paths:
            for suffix in SIDECARS:
                sidecar = path.with_name(path.name + suffix)
                _require(
                    not sidecar.is_symlink()
                    and (
                        not sidecar.exists() or (sidecar.is_file() and sidecar.stat().st_nlink == 1)
                    ),
                    "Unsafe SQLite sidecar",
                )
        if guard:
            for path in paths:
                writer = stack.enter_context(
                    closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2))
                )
                writer.execute("BEGIN IMMEDIATE")
        readers = []
        for path in paths:
            # A validated staging DB has no sidecars. SQLite can otherwise
            # create an empty -wal and -shm even during a read-only check.
            uri = path.as_uri() + "?mode=ro"
            if not guard and not any(path.with_name(path.name + s).exists() for s in SIDECARS):
                uri += "&immutable=1"
            db = stack.enter_context(closing(sqlite3.connect(uri, uri=True, timeout=2)))
            db.execute("PRAGMA trusted_schema=OFF")
            readers.append(db)
        yield readers


def check(folder: Path) -> dict:
    folder = folder.absolute()
    _config(folder)
    with _readers(folder) as databases:
        for db in databases:
            _require(
                db.execute("PRAGMA quick_check").fetchall() == [("ok",)],
                "Database integrity check failed",
            )
            _require(
                db.execute("PRAGMA foreign_key_check").fetchone() is None,
                "Database foreign key check failed",
            )
        main = databases[0]
        messages = main.execute(
            "SELECT count(*) FROM messages WHERE deleted_at IS NULL"
        ).fetchone()[0]
        attachments = 0
        for name, size in main.execute("SELECT storage_path, file_size FROM message_attachments"):
            _require(isinstance(name, str) and "/" not in name, "Invalid attachment name")
            path = _regular(folder, "storage/message_attachments/" + name)
            _require(path.stat().st_size == size, "Attachment size mismatch")
            attachments += 1
        return {"messages": messages, "attachments": attachments}


def pack(folder: Path, *, delta=False) -> bytes:
    if delta:
        import delta_store

        return delta_store.pack(folder)
    return _seed_archive(folder)


def _seed_archive(folder: Path) -> bytes:
    """Take SQLite backups and associated files while the caller gates HTTP requests."""
    folder = folder.absolute()
    _config(folder)
    output = io.BytesIO()
    with _readers(folder, guard=True) as databases, zipfile.ZipFile(output, "w") as archive:
        total = 0

        def put(name, payload):
            nonlocal total
            total += len(payload)
            _require(total <= min(MAX_BYTES, 64 * 1024 * 1024) and len(archive.filelist) < MAX_FILES, "Snapshot too large")
            # Fixed timestamps make an unchanged snapshot byte-for-byte repeatable.
            archive.writestr(zipfile.ZipInfo(name), payload, zipfile.ZIP_DEFLATED, compresslevel=1)

        put("build.txt", kit.BUILD.encode())
        put(kit.ENV, (folder / kit.ENV).read_bytes())
        for name, db in zip(DATABASES, databases):
            pages = db.execute("PRAGMA page_count").fetchone()[0]
            page_size = db.execute("PRAGMA page_size").fetchone()[0]
            _require(0 < pages * page_size <= MAX_BYTES - total, "Invalid snapshot database size")
            with closing(sqlite3.connect(":memory:")) as copy:
                db.backup(copy)
                put(name, copy.serialize())
        for tree in ("data", "storage"):
            root = folder / tree
            _require(
                not root.is_symlink() and (not root.exists() or root.is_dir()), "Invalid data tree"
            )
            files = []
            for path in root.rglob("*"):
                _require(len(files) < MAX_FILES * 2, "Too many data paths")
                files.append(path)
            for path in sorted(files):
                _require(not path.is_symlink(), "Link in data tree")
                name = path.relative_to(folder).as_posix()
                if (
                    path.is_dir()
                    or name == "data/backup-control/worker-heartbeat.json"
                    or name in DATABASES
                    or name in {db + suffix for db in DATABASES for suffix in SIDECARS}
                ):
                    continue
                path = _regular(folder, name)
                _require(path.stat().st_size <= MAX_BYTES - total, "Snapshot file too large")
                put(name, path.read_bytes())
    _require(output.tell() <= MAX_ARCHIVE, "Archive too large")
    return output.getvalue()


def unpack(blob: bytes, folder: Path) -> dict:
    """Validate an authenticated snapshot into a private, disposable stage before promotion."""
    folder = folder.absolute()
    _require(
        folder.is_dir() and folder.resolve() == folder and folder != kit.APP.resolve(),
        "Expected a separate staging directory",
    )
    for name in (kit.ENV, kit.DB, "data", "storage", *(kit.DB + suffix for suffix in SIDECARS)):
        dest = folder / name
        _require(not dest.is_symlink() and not dest.exists(), "Snapshot data already present")
    if DELTA:
        import delta_store

        if blob.startswith(delta_store.MAGIC):
            _require(folder.resolve() == folder, "unsafe staging directory")
            return delta_store.restore(blob, folder)
    _require(22 <= len(blob) <= MAX_ARCHIVE, "Invalid archive size")
    # Accept only the single-volume, comment-free format emitted by pack().
    # Cap central directory bytes before allocating ZipInfo objects.
    tag, disk, start, entries, count, size, offset, comment = struct.unpack("<4s4H2IH", blob[-22:])
    _require(
        tag == b"PK\x05\x06"
        and disk == start == comment == 0
        and entries == count <= MAX_FILES
        and size <= 4 * 1024 * 1024
        and offset + size == len(blob) - 22,
        "Invalid archive directory",
    )
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        members = archive.infolist()
        names = set(archive.namelist())
        _require(
            len(names) == len(members) == count
            and REQUIRED <= names
            and sum(item.file_size for item in members) <= min(MAX_BYTES, 64 * 1024 * 1024),
            "Invalid snapshot archive",
        )
        for item in members:
            _safe_name(item.filename)
            _require(
                item.filename == item.orig_filename
                and stat.S_IFMT(item.external_attr >> 16) in (0, stat.S_IFREG)
                and item.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                and not item.flag_bits & 1,
                "Invalid archive member",
            )
        _require(
            archive.getinfo("build.txt").file_size == len(kit.BUILD.encode())
            and archive.read("build.txt") == kit.BUILD.encode(),
            "App build mismatch",
        )
        for item in members:
            if item.filename == "build.txt":
                continue
            dest = folder / item.filename
            dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with archive.open(item) as src, dest.open("xb") as out:
                shutil.copyfileobj(src, out)
            _require(dest.stat().st_size == item.file_size, "Incomplete archive member")
    return check(folder)

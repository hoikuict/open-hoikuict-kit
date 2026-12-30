"""Offline integrity checks for disposable copies of synthetic SQLite files."""

import io
import sqlite3
import stat
import sys
import tempfile
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
if sys.platform.startswith("linux"):
    # Never import the operator's hostname or .env. The storage format binds
    # all generations to this synthetic build, unrelated to any deployment.
    fixture = ModuleType("kit")
    fixture.ROOT = PROJECT
    fixture.APP = PROJECT / "app"
    fixture.BUILD = "0" * 40
    fixture.DB = "sample.db"
    fixture.ENV = ".env.g5s"
    fixture.new_pair_alerts = lambda: None
    with patch.object(sys, "path", [str(PROJECT), *sys.path]), patch.dict(sys.modules, kit=fixture):
        for dependency in ("twin", "twin_store", "auto_store", "duo_node", "auto_pair", "duo_gate"):
            sys.modules.pop(dependency, None)
        import auto_store
        from twin_store import Store


@unittest.skipUnless(sys.platform.startswith("linux"), "requires Linux file locks")
class SnapshotTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.source = self.root / "source"
        self.source.mkdir()
        (self.source / "data").mkdir()
        self.files = self.source / "storage/message_attachments"
        self.files.mkdir(parents=True)
        (self.files / "demo.txt").write_bytes(b"one")
        self.settings = self.source / fixture.ENV
        self.settings.write_bytes(b"fictional")

        # Isolate kit policy from archive path and DB tests.
        def check_config(path):
            if (path / fixture.ENV).read_bytes() != b"fictional":
                raise ValueError("test setting")

        fixture.check_config = check_config
        self.db = self.source / fixture.DB
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("""
            CREATE TABLE messages (id INTEGER PRIMARY KEY, deleted_at TEXT);
            CREATE TABLE message_attachments (
                message_id INTEGER REFERENCES messages(id), storage_path TEXT, file_size INTEGER);
            INSERT INTO messages VALUES (1,NULL),(2,'removed');
            INSERT INTO message_attachments VALUES (1,'demo.txt',3);
            """)
        with closing(sqlite3.connect(self.source / "data/facility.sqlite")) as db:
            db.execute("CREATE TABLE records (value TEXT)")
        self.blob = auto_store.pack(self.source)
        self.store = Store(self.root / "a", "a")
        self.store.seed(self.blob)

    def repack(self, *, extra=None, replace=None):
        output = io.BytesIO()
        with (
            zipfile.ZipFile(io.BytesIO(self.blob)) as source,
            zipfile.ZipFile(output, "w") as target,
        ):
            for name in source.namelist():
                target.writestr(name, (replace or {}).get(name, source.read(name)))
            if extra is not None:
                target.writestr(extra, b"unexpected")
        return output.getvalue()

    def test_roundtrip_without_unnecessary_generation(self):
        stage = self.root / "restore"
        stage.mkdir()
        self.assertEqual(auto_store.unpack(self.blob, stage), {"messages": 1, "attachments": 1})
        self.assertEqual((stage / "storage/message_attachments/demo.txt").read_bytes(), b"one")
        self.assertFalse(self.store.save(auto_store.pack(self.source)))
        self.assertEqual(len(self.store.chain), 1)
        with self.assertRaises(ValueError):
            auto_store.unpack(self.blob, stage)

    def test_valid_new_head_is_replicated_but_not_rolled_back(self):
        other = Store(self.root / "b", "b")
        other.seed(self.blob)
        previous = list(other.chain)
        (self.files / "demo.txt").write_bytes(b"two")
        self.store.save(auto_store.pack(self.source))
        other.adopt(self.store.chain, self.store.data())
        self.assertEqual(self.store.tip, other.tip)
        with self.assertRaises(ValueError):
            other.adopt(previous, self.blob)

    def test_bad_configuration_build_attachment_and_database_preserve_head(self):
        original = self.store.tip
        bad = (
            {fixture.ENV: b"real"},
            {"build.txt": b"wrong"},
            {"storage/message_attachments/demo.txt": b"wrong length"},
            {"data/facility.sqlite": b"broken"},
            {fixture.DB: b"broken"},
        )
        for replacement in bad:
            with (
                self.subTest(key=next(iter(replacement))),
                self.assertRaises((ValueError, sqlite3.DatabaseError)),
            ):
                self.store.save(self.repack(replace=replacement))
            self.assertEqual(Store(self.root / "a", "a").tip, original)

    def test_archive_paths_and_file_types(self):
        link = zipfile.ZipInfo("storage/link")
        link.external_attr = (stat.S_IFLNK | 0o600) << 16
        for name in (
            "storage/../../outside",
            "/absolute",
            "data//alias",
            "data/hidden.py",
            "storage/new/../outside",
            "other.txt",
            "data/facility.sqlite-wal",
            "storage/back\\slash",
            link,
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.store.save(self.repack(extra=name))
        self.assertEqual(self.store.data(), self.blob)
        self.assertFalse((self.store.root / "outside").exists())

    def test_symlinks_are_rejected_on_pack_and_unpack(self):
        target = self.files / "demo.txt"
        target.unlink()
        target.symlink_to(self.settings)
        with self.assertRaises(ValueError):
            auto_store.pack(self.source)
        stage = self.root / "restore"
        stage.mkdir()
        (stage / "data").symlink_to(self.source / "data", target_is_directory=True)
        with self.assertRaises(ValueError):
            auto_store.unpack(self.blob, stage)
        with self.assertRaises(ValueError):
            Store(stage / "data", "b")

    def test_file_and_byte_caps_apply_in_both_directions(self):
        for field, value in (("MAX_FILES", 4), ("MAX_BYTES", 200)):
            with self.subTest(field=field), patch.object(auto_store, field, value):
                with self.assertRaises(ValueError):
                    auto_store.pack(self.source)
                with tempfile.TemporaryDirectory() as folder, self.assertRaises(ValueError):
                    auto_store.unpack(self.blob, Path(folder))

    def test_integrity_and_attachment_names_checked_before_commit(self):
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("UPDATE message_attachments SET message_id=999")
            db.commit()
            with self.assertRaises(ValueError):
                self.store.save(auto_store.pack(self.source))
            db.execute("UPDATE message_attachments SET message_id=1, storage_path='../demo.txt'")
            db.commit()
        with self.assertRaises(ValueError):
            self.store.save(auto_store.pack(self.source))
        self.assertEqual(self.store.data(), self.blob)

    def test_damaged_current_archive_cannot_be_replaced(self):
        archive = self.store.root / (self.store.tip.split(":")[1] + ".zip")
        archive.write_bytes(b"damage")
        old_head = self.store.head.read_bytes()
        with self.assertRaises(ValueError):
            Store(self.root / "a", "a")
        (self.files / "demo.txt").write_bytes(b"two")
        with self.assertRaises(ValueError):
            self.store.save(auto_store.pack(self.source))
        self.assertEqual(self.store.head.read_bytes(), old_head)
        self.assertEqual(archive.read_bytes(), b"damage")


if __name__ == "__main__":
    unittest.main()

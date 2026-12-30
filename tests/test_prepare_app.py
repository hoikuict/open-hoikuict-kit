"""Offline tests. KIT_APP_SOURCE optionally points at an existing local upstream clone."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
import prepare_app as builder


def scratch():
    base = tempfile.gettempdir()
    if os.name == "nt" and len(Path(base).drive) == 2:
        base = "\\\\?\\" + base
    return tempfile.TemporaryDirectory(prefix="kit-", dir=base)


class PrepareAppTests(unittest.TestCase):
    def test_selection(self):
        for name in ("main.py", "routers/staff_portal.py", "templates/portal/index.html",
                     "static/css/common.css", "requirements.txt"):
            self.assertTrue(builder.selected(name), name)
        for name in (".env", "app.db", "gen_bunnrei/real.sqlite", "private.pem", "tmp/server.py",
                     "static/.hidden.js", "static/../test.js", "static//a.js", "/main.py",
                     "static/cert.key", r"static\a.js", "test_main.py", "docs/notes.html",
                     "C:/main.py", "static/alternate:stream.js", "templates/backup.json"):
            self.assertFalse(builder.selected(name), name)

    def test_reject_changed_input(self):
        for content in ("absent", "more more"):
            with self.assertRaises(ValueError):
                builder.once(content, "more", "new")
        with patch.object(builder, "git", return_value=b"bad"):
            with self.assertRaises(ValueError):
                builder.entries(Path.cwd())

    def test_existing_app_untouched(self):
        with scratch() as tmp, patch.object(builder, "ROOT", Path(tmp)):
            app = Path(tmp) / "app"
            app.mkdir()
            (app / "marker").write_bytes(b"original")
            with self.assertRaises(FileExistsError):
                builder.prepare(Path(tmp))
            self.assertEqual((app / "marker").read_bytes(), b"original")

    @unittest.skipUnless(os.environ.get("KIT_APP_SOURCE"), "set KIT_APP_SOURCE for extraction")
    def test_offline_extraction(self):
        source = Path(os.environ["KIT_APP_SOURCE"]).resolve(strict=True)
        with scratch() as tmp:
            root = Path(tmp)
            self.assertFalse(root.resolve().is_relative_to(KIT))
            shutil.copyfile(KIT / "prepare_app.py", root / "prepare_app.py")
            shutil.copytree(KIT / "patches", root / "patches")
            cmd = [sys.executable, "-B", str(root / "prepare_app.py"), str(source)]
            subprocess.run(cmd, cwd=root, check=True)
            app = root / "app"
            paths = {p.relative_to(app).as_posix() for p in app.rglob("*") if p.is_file()}
            self.assertEqual(len(paths), 1741)
            self.assertEqual({name for name in paths if name.endswith((".sqlite", ".db"))},
                             {"gen_bunnrei/bunrei.sqlite", "gen_bunnrei/facility.sqlite"})
            self.assertTrue(set(builder.ADDITIONS) <= paths)
            self.assertTrue(all(builder.selected(p) for p in paths))
            for name in paths:
                if name.endswith(".py"):
                    compile((app / name).read_bytes(), name, "exec")
            def read(name):
                return (app / name).read_text(encoding="utf-8")
            self.assertIn("not user.is_admin", read("routers/staff_portal.py"))
            self.assertIn("current_user.is_admin and request is defined", read("templates/portal/index.html"))
            auth = read("auth.py")
            for path in ("/staff/server-alert", "/settings/guardian-terminals/alert", "/staff/reflection-reminders"):
                self.assertIn(path, auth)
            self.assertIn("refresh_idle=not background", auth)
            local = read("local_auth.py").split("def resolve_staff_session(", 1)[1]
            guard = local.index("if not refresh_idle:")
            self.assertLess(local.index("if revoke_reason:"), guard)
            self.assertLess(guard, local.index("auth_session.last_seen_at = now"))
            self.assertNotEqual(subprocess.run(cmd, cwd=root, capture_output=True).returncode, 0)


if __name__ == "__main__":
    unittest.main()

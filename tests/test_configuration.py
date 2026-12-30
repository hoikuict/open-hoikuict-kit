"""Offline deployment checks, no access to real site settings."""
import hashlib
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import bootstrap
import configure
from hostcheck import hostname
from make_tunnel import routing
import image_policy


class ConfigTests(unittest.TestCase):
    def test_only_explicit_dns(self):
        for value in ("", "127.0.0.1", "localhost", "host.local", "bad-.example.org",
                      "https://kit.example.org", "a.test:81", "a.a\nx=y", "*.example.org",
                      "user@site.example", "a" * 64 + ".example.org", "a.example/x"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                hostname(value)
        self.assertEqual(hostname("lab-8.example.org"), "lab-8.example.org")

    def test_fresh_secret_material(self):
        a = bootstrap.configuration("trial.example.invalid")
        b = bootstrap.configuration("trial.example.invalid")
        for key in ("HOIKUICT_SECRET_KEY", "HOIKUICT_LOGIN_THROTTLE_HMAC_KEY", "HOIKU_NURSERY_REF"):
            self.assertNotEqual(a[key], b[key])

    def test_configuration_is_bound_to_site_and_closed_set(self):
        if not hasattr(os, "geteuid"):
            self.skipTest("Ubuntu only")
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            source = Path(__file__).resolve().parents[1] / "kit.py"
            (folder / "kit.py").write_bytes(source.read_bytes())
            (folder / "hostname").write_text("trial.example.invalid")
            kit = runpy.run_path(str(folder / "kit.py"))
            settings = bootstrap.configuration("trial.example.invalid")

            def apply(data):
                (folder / kit["ENV"]).write_bytes(data)
                (folder / "config.sha256").write_text(hashlib.sha256(data).hexdigest())
                kit["check_config"](folder)
            good = "".join(f"{k}={v}\n" for k, v in settings.items()).encode()
            apply(good)
            for bad in (good.replace(b"trial.example", b"other.example"),
                        good.replace(b"CSRF_ENFORCE=1", b"CSRF_ENFORCE=0"),
                        good + b"PYTHONPATH=.\n", good + b"HOIKUICT_COOKIE_SECURE=1\n"):
                with self.assertRaises(ValueError):
                    apply(bad)

    @unittest.skipUnless(hasattr(os, "geteuid"), "Linux file mode")
    def test_private_artifacts_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(configure, "ROOT", Path(tmp)):
            configure.write_new("file", b"seed")
            with self.assertRaises(FileExistsError):
                configure.write_new("file", b"new")
            item = Path(tmp) / "file"
            item.chmod(0o600)
            with self.assertRaisesRegex(ValueError, "checksum"):
                configure.join_file(item, "0" * 64)
            link = Path(tmp) / "symlink"
            link.symlink_to(item)
            with self.assertRaises(ValueError):
                configure.private_file(link, 100)
            item.chmod(0o644)
            with self.assertRaises(ValueError):
                configure.private_file(item, 100)

    def test_routes_are_exact_and_local(self):
        identifier = str(uuid4())
        text = routing("pair.my-lab.org", identifier, Path("connector.json"))
        self.assertIn(b"hostname: pair.my-lab.org\n", text)
        self.assertIn(b"http://127.0.0.1:18184", text)
        self.assertTrue(text.endswith(b"http_status:404\n"))
        with self.assertRaises(ValueError):
            routing("pilot.example.invalid", identifier, Path("connector.json"))
        with self.assertRaises(ValueError):
            routing("pair.my-lab.org", "broken", Path("connector.json"))

    def test_imagemath_disabled(self):
        with patch.dict(sys.modules):
            image_policy.apply()
            for name in ("PIL.ImageMath", "PIL._imagingmath"):
                with self.assertRaises(ModuleNotFoundError):
                    __import__(name)

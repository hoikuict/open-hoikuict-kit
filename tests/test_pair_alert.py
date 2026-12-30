"""Offline checks for the opt-in flag and the administrator recovery interval."""

import os
import runpy
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(HERE), *sys.path]):
    import pair_alert


class PairAlertTests(unittest.TestCase):
    def test_requires_explicit_local_opt_in(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.dict(os.environ, HOIKUICT_HA_ENABLED="true"),
            patch.object(sys, "path", [str(HERE), *sys.path]),
        ):
            root = Path(folder)
            # kit.py checks its colocated hostname on import. Only read test data.
            shutil.copyfile(HERE / "kit.py", root / "kit.py")
            shutil.copyfile(HERE / "hostcheck.py", root / "hostcheck.py")
            host = root / "hostname"
            host.write_text("pilot.example.invalid", encoding="utf-8")
            host.chmod(0o600)
            create = runpy.run_path(str(root / "kit.py"))["new_pair_alerts"]
            config = root / "ha.env"
            self.assertIsNone(create())
            for value in ("", "false", "1", "TRUE", "${HOIKUICT_HA_ENABLED}"):
                with self.subTest(value=value):
                    config.write_text("HOIKUICT_HA_ENABLED=" + value, encoding="utf-8")
                    config.chmod(0o600)
                    self.assertIsNone(create())
            config.write_text("HOIKUICT_HA_ENABLED=true\n", encoding="utf-8")
            self.assertIsInstance(create(), pair_alert.PairAlerts)

    def test_repeated_timeouts_keep_first_failure_time(self):
        notices = pair_alert.PairAlerts()
        with patch.object(pair_alert, "stamp", side_effect=["09:15", "09:17"]):
            notices.timeout()
            notices.timeout()
            self.assertEqual(
                notices.status("a"),
                dict(kind="lost", node="a", at="09:15", remaining=0),
            )
            notices.observe(False)
            self.assertEqual(
                notices.status("b"),
                dict(kind="sync", node="b", at="09:17", remaining=0),
            )
        with self.assertRaises(ValueError):
            notices.status("unknown")

    def test_expiry_is_relative_to_confirmed_recovery_only(self):
        notices = pair_alert.PairAlerts()
        with patch.object(pair_alert.time, "monotonic", return_value=100) as now:
            self.assertEqual(notices.status("a")["kind"], "normal")
            notices.observe(False)
            notices.observe(True)
            self.assertEqual(notices.status("a")["kind"], "normal")
            notices.timeout()
            now.return_value = 200
            self.assertEqual(notices.status("a")["kind"], "lost")
            notices.observe(False)
            self.assertEqual(notices.status("a")["kind"], "sync")
            now.return_value = 400
            notices.observe(True)
            self.assertEqual(notices.status("a")["remaining"], 30)
            now.return_value = 429.8
            notices.observe(True)
            status = notices.status("a")
            self.assertEqual((status["kind"], status["remaining"]), ("ok", 1))
            now.return_value = 430
            status = notices.status("a")
            self.assertEqual((status["kind"], status["remaining"]), ("normal", 0))

    def test_new_outage_supersedes_pending_recovery(self):
        notices = pair_alert.PairAlerts()
        with patch.object(pair_alert.time, "monotonic", return_value=100) as now:
            notices.timeout()
            notices.observe(True)
            self.assertEqual(notices.status("b")["kind"], "ok")
            notices.timeout()
            now.return_value = 140
            self.assertEqual(notices.status("b")["kind"], "lost")


if __name__ == "__main__":
    unittest.main()

"""
The daily update check: when it runs, what counts as newer, and one notification per version.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from shutcap import updates
from shutcap.updates import UpdateChecker, is_newer, parse_version

TZ = timezone(timedelta(hours=6))
T0 = datetime(2026, 12, 1, 9, 0, tzinfo=TZ)


class TestVersions(unittest.TestCase):
    def test_parse(self) -> None:
        self.assertEqual(parse_version("v3.0.1"), (3, 0, 1))
        self.assertEqual(parse_version("3.10.0"), (3, 10, 0))
        self.assertIsNone(parse_version("v3.0.1-beta"))
        self.assertIsNone(parse_version(""))

    def test_newer_compares_numbers_not_text(self) -> None:
        self.assertTrue(is_newer("3.10.0", "3.9.9"))
        self.assertFalse(is_newer("3.0.1", "3.0.1"))
        self.assertFalse(is_newer("3.0.0", "3.0.1"))
        self.assertFalse(is_newer("garbage", "3.0.1"))


class TestChecker(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.answer = "3.0.2"
        self.calls = 0

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def fetch(self) -> str:
        self.calls += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def checker(self) -> UpdateChecker:
        return UpdateChecker(Path(self.tmp.name) / "updates.json", fetch=self.fetch, current="3.0.1")

    def test_waits_after_start_then_once_a_day(self) -> None:
        c = self.checker()
        self.assertFalse(c.due(T0 + timedelta(minutes=1), started=T0))
        self.assertTrue(c.due(T0 + updates.FIRST_DELAY, started=T0))
        c.check(T0 + updates.FIRST_DELAY)
        self.assertFalse(c.due(T0 + timedelta(hours=23), started=T0))
        self.assertTrue(c.due(T0 + updates.FIRST_DELAY + timedelta(days=1), started=T0))

    def test_failure_retries_after_an_hour(self) -> None:
        c = self.checker()
        self.answer = OSError("offline")
        with self.assertRaises(OSError):
            c.check(T0)
        self.assertFalse(c.due(T0 + timedelta(minutes=59), started=T0 - timedelta(hours=1)))
        self.assertTrue(c.due(T0 + timedelta(hours=1), started=T0 - timedelta(hours=1)))

    def test_newer_version_is_reported_and_notified_once(self) -> None:
        c = self.checker()
        self.assertEqual(c.check(T0), "3.0.2")
        self.assertEqual(c.to_notify(), "3.0.2")
        c.notified("3.0.2")
        self.assertIsNone(self.checker().to_notify())   # survives a restart
        self.assertEqual(self.checker().available(), "3.0.2")

    def test_same_version_is_quiet(self) -> None:
        self.answer = "3.0.1"
        c = self.checker()
        self.assertIsNone(c.check(T0))
        self.assertIsNone(c.to_notify())

    def test_after_updating_the_old_notice_is_gone(self) -> None:
        self.checker().check(T0)
        updated = UpdateChecker(Path(self.tmp.name) / "updates.json", fetch=self.fetch, current="3.0.2")
        self.assertIsNone(updated.available())


class TestNotification(unittest.TestCase):
    """The tick loop's part: one Windows notification per new version, never in the night window."""

    def setUp(self) -> None:
        from types import SimpleNamespace
        import threading
        from shutcap.ui.webapp import WebUI
        self.tmp = tempfile.TemporaryDirectory()
        self.toasts: list = []
        self.messages: list = []
        self.in_window = False
        checker = UpdateChecker(Path(self.tmp.name) / "updates.json", fetch=lambda: "3.0.2", current="3.0.1")
        checker.check(T0)
        ui = WebUI.__new__(WebUI)
        ui.updates, ui._started, ui._update_busy = checker, T0, threading.Lock()
        ui.core = SimpleNamespace(
            config=SimpleNamespace(check_updates=True, setup_complete=True, locked_mode=False),
            scheduler=SimpleNamespace(is_in_window=lambda now: self.in_window),
            notifications=SimpleNamespace(send_toast=lambda title, msg: (self.toasts.append(title),
                                                                          self.messages.append(msg))))
        self.ui = ui

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_one_toast_outside_the_night(self) -> None:
        self.in_window = True
        self.ui._maybe_check_updates(T0 + timedelta(minutes=5))
        self.assertEqual(self.toasts, [])
        self.in_window = False
        self.ui._maybe_check_updates(T0 + timedelta(minutes=6))
        self.ui._maybe_check_updates(T0 + timedelta(minutes=7))
        self.assertEqual(self.toasts, ["ShutCap 3.0.2 is available"])

    def test_locked_mode_toast_points_to_gumroad(self) -> None:
        self.ui.core.config.locked_mode = True
        self.ui._maybe_check_updates(T0 + timedelta(minutes=6))
        self.assertEqual(self.toasts, ["ShutCap 3.0.2 is available"])
        self.assertIn("Gumroad", self.messages[0])

    def test_setting_off_means_no_check_and_no_toast(self) -> None:
        self.ui.core.config.check_updates = False
        self.ui._maybe_check_updates(T0 + timedelta(days=2))
        self.assertEqual(self.toasts, [])


if __name__ == "__main__":
    unittest.main()

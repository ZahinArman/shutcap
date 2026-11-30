"""
A bad config.json falls back to defaults, keeps a copy, and never silently ends Locked mode.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from shutcap.config import ConfigManager


class TestConfigLoad(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "config.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_invalid_values_keep_locked_mode(self) -> None:
        self.path.write_text(json.dumps({"locked_mode": True, "shutdown_grace_seconds": 9999,
                                         "unlock_requested_at": "2026-11-30T22:00:00+06:00"}), encoding="utf-8")
        with self.assertLogs(level="ERROR"):
            cfg = ConfigManager(self.path).config
        self.assertTrue(cfg.locked_mode)
        self.assertEqual(cfg.unlock_requested_at, "2026-11-30T22:00:00+06:00")
        self.assertTrue(self.path.with_suffix(".json.bak").exists())

    def test_unreadable_file_gives_defaults(self) -> None:
        self.path.write_text("{not json", encoding="utf-8")
        with self.assertLogs(level="ERROR"):
            cfg = ConfigManager(self.path).config
        self.assertFalse(cfg.locked_mode)
        self.assertEqual(self.path.with_suffix(".json.bak").read_text(encoding="utf-8"), "{not json")

    def test_missing_file_gives_defaults_quietly(self) -> None:
        cfg = ConfigManager(self.path).config
        self.assertFalse(cfg.locked_mode)


if __name__ == "__main__":
    unittest.main()

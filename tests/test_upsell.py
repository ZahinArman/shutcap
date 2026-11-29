"""The next-day Locked mode card: when it shows, and when it never does."""

from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from shutcap.upsell import Upsell
from tests.test_no_lockout import dt


class TestUpsell(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "upsell.json"
        self.up = Upsell(self.path)
        self.up.record("quit", dt(27, 23, 41), "2026-11-27")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_not_the_same_night(self) -> None:
        self.assertFalse(self.up.due(dt(27, 23, 55), dt(27, 23, 40), False))
        self.assertFalse(self.up.due(dt(28, 1, 0), dt(28, 0, 30), False))

    def test_next_day_after_ten_minutes_of_use(self) -> None:
        signed_in = dt(28, 9, 0)
        self.assertFalse(self.up.due(dt(28, 9, 5), signed_in, False))
        self.assertTrue(self.up.due(dt(28, 9, 10), signed_in, False))
        self.assertEqual(self.up.title(), "You quit at 23:41 last night.")

    def test_never_inside_the_night_window(self) -> None:
        self.assertFalse(self.up.due(dt(28, 22, 40), dt(28, 9, 0), True))

    def test_once_a_week(self) -> None:
        self.up.shown(dt(28, 9, 10))
        self.up.record("cancel", dt(29, 23, 5), "2026-11-29")  # inside the 7 days: ignored
        self.assertFalse(self.up.due(dt(30, 9, 30), dt(30, 9, 0), False))

    def test_three_not_nows_end_it(self) -> None:
        for _ in range(3):
            self.up.not_now()
        self.up.rec.last_shown = None
        self.up.record("quit", dt(27, 23, 41), "2026-11-27")
        self.assertFalse(self.up.due(dt(28, 9, 30), dt(28, 9, 0), False))

    def test_survives_restart(self) -> None:
        again = Upsell(self.path)
        self.assertTrue(again.due(dt(28, 9, 30), dt(28, 9, 0), False))

    def test_stale_dodge_is_dropped(self) -> None:
        self.assertFalse(self.up.due(dt(27 + 3, 9, 30), dt(30, 9, 0), False))
        self.assertIsNone(Upsell(self.path).rec.dodged_at)


if __name__ == "__main__":
    unittest.main()

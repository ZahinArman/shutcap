"""The tray menu's status line follows the night: the menu is redrawn when the text changes."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from shutcap.ui.tray import SystemTray  # noqa: E402


class FakeIcon:
    def __init__(self) -> None:
        self.redraws = 0

    def update_menu(self) -> None:
        self.redraws += 1


class TestTrayStatus(unittest.TestCase):
    def setUp(self) -> None:
        self.text = "Off at 23:00 · Practice"
        self.tray = SystemTray(status_text=lambda: self.text, on_open=lambda: None,
                               on_settings=lambda: None, on_history=lambda: None, on_quit=None)
        self.icon = FakeIcon()
        self.tray._icon = self.icon

    def test_menu_is_redrawn_when_the_status_changes(self) -> None:
        self.tray.poll_status()           # first look: the menu was built with this text
        self.assertEqual(self.icon.redraws, 0)
        self.text = "Off tonight"
        self.assertTrue(self.tray.poll_status())
        self.assertEqual(self.icon.redraws, 1)

    def test_no_redraw_while_the_status_stays_the_same(self) -> None:
        for _ in range(5):
            self.tray.poll_status()
        self.assertEqual(self.icon.redraws, 0)

    def test_a_failing_status_never_breaks_the_tray(self) -> None:
        def boom() -> str:
            raise RuntimeError("no state yet")
        self.tray.status_text = boom
        self.assertFalse(self.tray.poll_status())


if __name__ == "__main__":
    unittest.main()

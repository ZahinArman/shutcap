"""
Test mode (and any simulated clock) never changes the real settings: a save in the test window
goes to the throwaway folder, which starts as a copy of the real settings.
"""

import argparse
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from shutcap import main  # noqa: E402
from shutcap.config import Config  # noqa: E402


def args(**kw) -> argparse.Namespace:
    base = dict(test_mode=False, accelerated=0.0, dry_run=False, live=False)
    return argparse.Namespace(**{**base, **kw})


class TestSimulatedIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"LOCALAPPDATA": self.tmp.name})
        self.env.start()
        self.real = Path(self.tmp.name) / "ShutCap" / "config.json"
        self.real.parent.mkdir(parents=True)
        real = Config(dry_run=False, setup_complete=True, check_updates=False)
        self.real.write_text(json.dumps(real.to_dict()))
        self.before = self.real.read_bytes()

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def test_test_mode_saves_never_reach_the_real_settings(self) -> None:
        core = main.build_local_core(args(test_mode=True), simulated=True)
        self.assertFalse(core.config.check_updates)  # starts from the real settings
        self.assertTrue(core.config.dry_run)         # but never shuts down
        cfg = core.config_mgr.config
        cfg.check_updates = True
        core.config_mgr.save(cfg)
        self.assertEqual(self.real.read_bytes(), self.before)
        self.assertNotEqual(core.config_mgr.config_path, self.real)

    def test_accelerated_clock_is_isolated_too(self) -> None:
        core = main.build_local_core(args(accelerated=60.0), simulated=True)
        core.config_mgr.save(core.config_mgr.config)
        self.assertEqual(self.real.read_bytes(), self.before)

    def test_real_run_still_uses_the_real_settings(self) -> None:
        core = main.build_local_core(args(), simulated=False)
        self.assertEqual(core.config_mgr.config_path, self.real)


if __name__ == "__main__":
    unittest.main()

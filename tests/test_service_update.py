"""
Locked mode updates, the public side: the signed version, when the service may update, what the
window asks and shows when it and the service run different versions, and the Gumroad link.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from shutcap import locked, manifest, remote, updates
from shutcap.config import Config
from shutcap.service_update import ServiceUpdate, signed_version
from tests.test_manifest import PRIVATE, PUBLIC
from tests.test_no_lockout import NightSim, dt


def write_build(folder: Path, version, key=PRIVATE) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for name in ("ShutCap.exe", "ShutCapService.exe"):
        (folder / name).write_bytes(name.encode() + str(version).encode())
    data = manifest.make(folder, version)
    (folder / manifest.MANIFEST).write_bytes(data)
    (folder / manifest.SIGNATURE).write_bytes(manifest.sign(data, key))


class TestSignedVersion(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "app"
        patcher = mock.patch.object(manifest, "PUBLIC_KEY", PUBLIC)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_signed_build_reports_its_version(self) -> None:
        write_build(self.dir, "3.1.0")
        self.assertEqual(signed_version(self.dir), "3.1.0")
        self.assertEqual(manifest.load_signed(self.dir).version, "3.1.0")

    def test_other_key_unsigned_or_missing_is_none(self) -> None:
        _, other = manifest.generate_key(1024)
        write_build(self.dir, "3.1.0", key=other)
        self.assertIsNone(signed_version(self.dir))
        (self.dir / manifest.SIGNATURE).unlink()
        self.assertIsNone(signed_version(self.dir))
        self.assertIsNone(signed_version(Path(self.tmp.name) / "nothing"))

    def test_bad_version_text_is_none(self) -> None:
        write_build(self.dir, "latest")
        self.assertIsNone(signed_version(self.dir))

    def test_manifest_cannot_list_itself(self) -> None:
        data = json.dumps({"version": "3.1.0", "files": {"install-manifest.json": "0" * 64}}).encode()
        with self.assertRaises(manifest.ManifestError):
            manifest.parse_signed(data, manifest.sign(data, PRIVATE))


class TestUpdateWindow(unittest.TestCase):
    """Default schedule: First Warning 22:30, Off 23:15, protected until 05:15."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.sched = NightSim(Path(self.tmp.name), Config(dry_run=True, locked_mode=True)).sched

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_day_is_allowed(self) -> None:
        for at in (dt(28, 5, 16), dt(28, 12, 0), dt(28, 21, 29)):
            self.assertTrue(locked.update_allowed(self.sched, at), at)

    def test_night_window_and_the_hour_before_are_not(self) -> None:
        for at in (dt(27, 21, 31), dt(27, 22, 30), dt(27, 23, 0), dt(28, 1, 0), dt(28, 5, 14)):
            self.assertFalse(locked.update_allowed(self.sched, at), at)

    def test_first_allowed_moment(self) -> None:
        self.assertEqual(locked.update_allowed_from(self.sched, dt(27, 23, 0)), dt(28, 5, 15))
        self.assertEqual(locked.update_allowed_from(self.sched, dt(28, 9, 0)), dt(28, 9, 0))


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class TestServiceUpdate(unittest.TestCase):
    def make(self, versions, own="3.1.0"):
        self.clock = FakeClock()
        self.asked = []
        own_dir = Path("C:/PF/ShutCap")
        return ServiceUpdate(own_dir, candidates=lambda: [Path("C:/LA/ShutCap")],
                             read_version=lambda p: versions.get(str(p).replace("\\", "/")),
                             own_version=own, clock=self.clock)

    def ask(self, answer):
        def fn(folder):
            self.asked.append(folder.replace("\\", "/"))
            return answer
        return fn

    def test_newer_user_folder_is_handed_to_the_service(self) -> None:
        su = self.make({"C:/PF/ShutCap": "3.1.0", "C:/LA/ShutCap": "3.1.1"})
        su.step("3.1.0", None, self.ask({"state": "staging", "version": "3.1.1"}))
        self.assertEqual(self.asked, ["C:/LA/ShutCap"])
        su.step("3.1.0", None, self.ask({}))  # within a minute: not again
        self.assertEqual(len(self.asked), 1)
        self.clock.t += 61
        su.step("3.1.0", {"state": "ready", "version": "3.1.1", "applies_after": "x"}, self.ask({}))
        self.assertEqual(len(self.asked), 1)  # the service has it
        info = su.info("3.1.0", {"state": "ready", "version": "3.1.1", "applies_after": "x"})
        self.assertEqual(info["pending"], "3.1.1")

    def test_failed_stage_is_asked_again_later(self) -> None:
        su = self.make({"C:/LA/ShutCap": "3.1.1"})
        su.step("3.1.0", None, self.ask({"state": "failed", "version": "3.1.1"}))
        self.clock.t += 61
        su.step("3.1.0", {"state": "failed", "version": "3.1.1"}, self.ask({}))
        self.assertEqual(len(self.asked), 2)

    def test_same_or_older_folder_asks_nothing(self) -> None:
        su = self.make({"C:/PF/ShutCap": "3.1.0", "C:/LA/ShutCap": "3.0.1"})
        su.step("3.1.0", None, self.ask({}))
        self.assertEqual(self.asked, [])

    def test_old_service_without_update_says_so_once(self) -> None:
        su = self.make({"C:/LA/ShutCap": "3.1.0"}, own="3.1.0")
        su.step("3.0.1", None, self.ask(None))
        self.clock.t += 999
        su.step("3.0.1", None, self.ask(None))
        self.assertEqual(len(self.asked), 1)
        self.assertTrue(su.info("3.0.1", None)["unsupported"])

    def test_restart_when_the_service_was_updated_under_this_window(self) -> None:
        su = self.make({"C:/PF/ShutCap": "3.1.1"}, own="3.1.0")
        self.assertTrue(su.should_restart("3.1.1"))
        self.assertFalse(su.should_restart("3.1.0"))  # files newer than the service: not yet
        su2 = self.make({"C:/PF/ShutCap": "3.1.0"}, own="3.1.0")
        self.assertFalse(su2.should_restart("3.1.1"))  # nothing new on disk: no restart loop

    def test_window_older_than_service_points_to_gumroad(self) -> None:
        su = self.make({}, own="3.1.0")
        self.assertEqual(su.info("3.1.1", None)["behind"], "3.1.1")
        self.assertIsNone(su.info("3.1.0", None)["behind"])


class TestRemoteUpdate(unittest.TestCase):
    def core(self):
        c = remote.RemoteCore.__new__(remote.RemoteCore)
        c.pipe, c.service_update = "x", None
        return c

    def test_old_service_unknown_request_is_none(self) -> None:
        with mock.patch.object(remote, "call", side_effect=remote.RemoteError("Unknown request: update")):
            self.assertIsNone(self.core().request_update("C:/x"))

    def test_update_reply_is_kept(self) -> None:
        reply = {"ok": True, "update": {"state": "staging", "version": "3.1.1"}}
        with mock.patch.object(remote, "call", return_value=reply) as call:
            c = self.core()
            self.assertEqual(c.request_update("C:/x")["state"], "staging")
            self.assertEqual(call.call_args.kwargs["from"], "C:/x")
            self.assertEqual(c.service_update["version"], "3.1.1")

    def test_other_errors_still_raise(self) -> None:
        with mock.patch.object(remote, "call", side_effect=remote.RemoteError("not available")):
            with self.assertRaises(remote.RemoteError):
                self.core().request_update("C:/x")


class TestWindowLoop(unittest.TestCase):
    """WebUI._maybe_update_service: asks the service, and restarts after the service updated."""

    def ui(self, versions, service_version, own="3.1.0"):
        from shutcap.ui.webapp import WebUI
        ui = WebUI.__new__(WebUI)
        ui.core = remote.RemoteCore.__new__(remote.RemoteCore)
        ui.core.service_version, ui.core.service_update = service_version, None
        self.asked = []
        ui.core.request_update = lambda folder: self.asked.append(folder) or {"state": "staging"}
        ui.service_update = ServiceUpdate(Path("C:/PF/ShutCap"), candidates=lambda: [Path("C:/LA/ShutCap")],
                                          read_version=lambda p: versions.get(str(p).replace("\\", "/")),
                                          own_version=own)
        return ui

    def test_newer_folder_is_sent_and_no_restart(self) -> None:
        ui = self.ui({"C:/PF/ShutCap": "3.1.0", "C:/LA/ShutCap": "3.1.1"}, "3.1.0")
        self.assertFalse(ui._maybe_update_service())
        self.assertEqual(len(self.asked), 1)

    def test_updated_service_restarts_the_window(self) -> None:
        ui = self.ui({"C:/PF/ShutCap": "3.1.1"}, "3.1.1")
        self.assertTrue(ui._maybe_update_service())


class TestDownloadLink(unittest.TestCase):
    def test_locked_mode_goes_to_gumroad(self) -> None:
        self.assertIn("gumroad.com/library", updates.download_url(True))
        self.assertIn("github.com", updates.download_url(False))


if __name__ == "__main__":
    unittest.main()

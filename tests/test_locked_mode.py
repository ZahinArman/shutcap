"""
Locked mode (Premium): only an emergency ends the night.
The invariant that replaces "a reboot ends it": an emergency always ends it, at any moment.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from shutcap import locked
from shutcap.config import Config
from shutcap.state import CurfewStatus
from shutcap.time_provider import GuardedTimeProvider, VirtualTimeProvider
from tests.test_no_lockout import NightSim, dt

REASON = "My mother called, I need to send her a file."


class TestLockedNight(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.sim = NightSim(Path(self.tmp.name), Config(dry_run=True, locked_mode=True))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def reboot(self, at: datetime) -> None:
        self.sim.clock.set_time(at)
        self.sim.events.clear()
        self.sim.start_app()

    def test_plain_night_is_unchanged(self) -> None:
        self.sim.run_until(dt(27, 23, 16), step=5)
        self.assertEqual(
            self.sim.events,
            ["warning_1", "warning_2", "curfew_start", "grace_reminder_1", "grace_reminder_2", "final_warning", "SHUTDOWN"],
        )

    def test_reboot_during_countdown_starts_a_new_countdown(self) -> None:
        self.sim.run_until(dt(27, 23, 5), step=5)
        self.reboot(dt(27, 23, 9))  # held the power button at 23:05
        self.sim.run_until(dt(27, 23, 18), step=5)
        self.assertEqual(self.sim.events, ["curfew_start"])  # Off moved to 23:19, not 23:15
        self.sim.run_until(dt(27, 23, 20), step=5)
        self.assertEqual(self.sim.events, ["curfew_start", "SHUTDOWN"])

    def test_boot_after_the_shutdown_turns_off_again(self) -> None:
        self.sim.run_until(dt(27, 23, 16), step=5)
        self.reboot(dt(27, 23, 40))
        self.sim.run_until(dt(27, 23, 51), step=5)
        self.assertEqual(self.sim.events, ["curfew_start", "SHUTDOWN"])

    def test_boot_at_1am_is_still_protected(self) -> None:
        self.sim.run_until(dt(27, 23, 16), step=5)
        self.reboot(dt(28, 1, 0))
        self.sim.run_until(dt(28, 1, 11), step=5)
        self.assertEqual(self.sim.events, ["curfew_start", "SHUTDOWN"])

    def test_boot_next_morning_is_left_alone(self) -> None:
        self.sim.run_until(dt(27, 23, 16), step=5)
        self.reboot(dt(28, 8, 0))
        self.sim.run_until(dt(28, 8, 20), step=5)
        self.assertEqual(self.sim.events, [])

    def test_emergency_always_ends_the_night(self) -> None:
        self.sim.run_until(dt(27, 23, 16), step=5)
        self.reboot(dt(27, 23, 40))
        self.sim.run_until(dt(27, 23, 41), step=5)
        self.assertTrue(self.sim.sched.user_declares_emergency(REASON))
        self.sim.run_until(dt(27, 23, 55), step=5)
        self.reboot(dt(28, 0, 30))
        self.sim.run_until(dt(28, 0, 45), step=5)
        self.assertEqual(self.sim.events, [])
        self.assertEqual(self.sim.status, CurfewStatus.EMERGENCY_EXCEPTION)

    def test_short_reason_is_refused(self) -> None:
        self.sim.run_until(dt(27, 23, 5), step=5)
        self.assertFalse(self.sim.sched.user_declares_emergency("bored"))
        self.assertEqual(self.sim.status, CurfewStatus.SHUTDOWN_PENDING)

    def test_no_reason_cancel_is_not_available(self) -> None:
        self.sim.run_until(dt(27, 23, 5), step=5)
        self.assertFalse(self.sim.sched.cancel_pending_shutdown())
        self.sim.run_until(dt(27, 23, 16), step=5)
        self.assertIn("SHUTDOWN", self.sim.events)

    def test_quick_app_restart_continues_the_countdown(self) -> None:
        self.sim.run_until(dt(27, 23, 10, 30), step=5)
        self.sim.events.clear()
        self.sim.start_app()
        self.sim.run_until(dt(27, 23, 16), step=5)
        self.assertEqual(self.sim.events, ["final_warning", "SHUTDOWN"])

    def test_rearm_cannot_reset_a_countdown(self) -> None:
        self.sim.run_until(dt(27, 23, 5), step=5)
        self.sim.sched.rearm_curfew()  # a hand-made request to the service
        self.assertEqual(self.sim.status, CurfewStatus.SHUTDOWN_PENDING)
        self.sim.run_until(dt(27, 23, 16), step=5)
        self.assertIn("SHUTDOWN", self.sim.events)

    def test_rearm_cannot_reopen_a_finished_night(self) -> None:
        self.sim.run_until(dt(27, 23, 16), step=5)
        self.sim.sched.rearm_curfew()
        self.assertEqual(self.sim.status, CurfewStatus.SHUTDOWN_COMPLETED)

    def test_retry_only_after_a_failed_shutdown(self) -> None:
        from shutcap.config import ConfigManager
        from shutcap.core import Core
        self.sim.run_until(dt(27, 23, 5), step=5)
        cm = ConfigManager(Path(self.tmp.name) / "config.json")
        cm.config = self.sim.config
        core = Core(cm, self.sim.sched.state_mgr, self.sim.sched, self.sim.sched.audit_logger,
                    self.sim.clock, None, simulated=True)
        self.assertFalse(core.retry_shutdown())  # cannot close the night during the countdown
        self.assertEqual(self.sim.status, CurfewStatus.SHUTDOWN_PENDING)

    def test_practice_mode_never_repeats_the_shutdown(self) -> None:
        self.sim.run_until(dt(27, 23, 16), step=5)
        self.sim.events.clear()
        self.sim.run_until(dt(27, 23, 40), step=5)
        self.assertEqual(self.sim.events, [])


class TestStoppedShutdown(unittest.TestCase):
    """Real shutdowns on (the simulator still never runs shutdown.exe)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.sim = NightSim(Path(self.tmp.name), Config(dry_run=False, locked_mode=True))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_stopped_shutdown_starts_a_new_countdown(self) -> None:
        self.sim.run_until(dt(27, 23, 16), step=5)
        self.sim.events.clear()  # the PC stayed on, for example after `shutdown /a`
        self.sim.run_until(dt(27, 23, 30), step=5)
        self.assertEqual(self.sim.events, ["curfew_start", "SHUTDOWN"])


class TestWeakeningChanges(unittest.TestCase):
    def setUp(self) -> None:
        self.old = Config(locked_mode=True, dry_run=False)
        self.now = dt(27, 14, 0)  # Friday 14:00: the next night is the 27th

    def later(self, shutdown: str) -> Config:
        return Config(**{**self.old.to_dict(), **Config.schedule_for_shutdown(shutdown), "pending_changes": {}})

    def split(self, new: Config, now: datetime | None = None) -> Config:
        now = now or self.now
        session = (now.date() if now.hour >= 22 else now.date() - timedelta(days=1)).isoformat()
        until = datetime.combine(datetime.fromisoformat(session).date(), datetime.min.time(), tzinfo=now.tzinfo) \
            + timedelta(hours=23, minutes=15) + locked.PROTECTED_AFTER_OFF
        return locked.split_change(self.old, new, now, session, until)

    def test_earlier_off_applies_now(self) -> None:
        out = self.split(self.later("22:30"))
        self.assertEqual(out.shutdown_time, "22:30")
        self.assertEqual(out.pending_changes, {})

    def test_later_off_waits_for_the_night_after_next(self) -> None:
        out = self.split(self.later("01:00"))
        self.assertEqual(out.shutdown_time, "23:15")
        self.assertEqual(out.pending_changes["from_night"], "2026-11-28")
        self.assertIsNone(locked.due_config(out, "2026-11-27"))
        self.assertEqual(locked.due_config(out, "2026-11-28").shutdown_time, "01:00")

    def test_earlier_off_replaces_a_waiting_later_off(self) -> None:
        self.old = self.split(self.later("01:00"))  # 01:00 waits for the night after next
        earlier = Config(**{**self.old.to_dict(), **Config.schedule_for_shutdown("22:30")})
        out = self.split(earlier)
        self.assertEqual(out.shutdown_time, "22:30")
        self.assertEqual(out.pending_changes, {})  # the newest choice wins; 01:00 never comes

    def test_waiting_practice_mode_survives_a_stricter_time(self) -> None:
        self.old = self.split(Config(**{**self.old.to_dict(), "dry_run": True}))
        earlier = Config(**{**self.old.to_dict(), **Config.schedule_for_shutdown("22:30")})
        out = self.split(earlier)
        self.assertEqual(out.pending_changes["fields"], {"dry_run": True})

    def test_change_during_the_night_waits_for_tomorrow(self) -> None:
        out = self.split(self.later("01:00"), now=dt(27, 23, 5))
        self.assertEqual(out.pending_changes["from_night"], "2026-11-28")

    def test_practice_mode_is_a_weakening_change(self) -> None:
        new = Config(**{**self.old.to_dict(), "dry_run": True})
        out = self.split(new)
        self.assertFalse(out.dry_run)
        self.assertTrue(locked.due_config(out, "2026-11-28").dry_run)

    def test_other_settings_apply_now(self) -> None:
        new = Config(**{**self.old.to_dict(), "sound_enabled": False})
        self.assertFalse(self.split(new).sound_enabled)


class TestParkedAnswer(unittest.TestCase):
    """Core.apply_config says "parked" only when part of this change waits for a later night."""

    def setUp(self) -> None:
        from shutcap.config import ConfigManager
        from shutcap.core import Core
        self.tmp = tempfile.TemporaryDirectory()
        self.sim = NightSim(Path(self.tmp.name), Config(dry_run=False, locked_mode=True))
        self.sim.clock.set_time(dt(27, 14, 0))
        cm = ConfigManager(Path(self.tmp.name) / "config.json")
        cm.config = self.sim.config
        self.core = Core(cm, self.sim.sched.state_mgr, self.sim.sched, self.sim.sched.audit_logger,
                         self.sim.clock, None, simulated=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def save_off(self, shutdown: str) -> bool:
        return self.core.apply_config(Config(**{**self.core.config.to_dict(), **Config.schedule_for_shutdown(shutdown)}))

    def test_later_off_is_parked(self) -> None:
        self.assertTrue(self.save_off("01:00"))

    def test_earlier_off_is_not_parked(self) -> None:
        self.assertFalse(self.save_off("22:30"))

    def test_earlier_off_that_clears_a_waiting_later_off_is_not_parked(self) -> None:
        self.assertTrue(self.save_off("01:00"))
        self.assertFalse(self.save_off("22:30"))
        self.assertEqual(self.core.config.shutdown_time, "22:30")
        self.assertEqual(self.core.config.pending_changes, {})


class TestUnlockDelay(unittest.TestCase):
    def test_needs_24_hours_and_no_protected_night(self) -> None:
        cfg = Config(locked_mode=True, unlock_requested_at=dt(27, 12, 0).isoformat())
        self.assertFalse(locked.unlock_allowed(cfg, dt(28, 11, 0), False))
        self.assertFalse(locked.unlock_allowed(cfg, dt(28, 23, 30), True))
        self.assertTrue(locked.unlock_allowed(cfg, dt(28, 12, 0), False))
        self.assertFalse(locked.unlock_allowed(Config(locked_mode=True), dt(28, 12, 0), False))


class TestClockGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.wall = VirtualTimeProvider(initial_dt=dt(27, 23, 5))
        self.up = 1000.0
        self.jumps: list = []
        self.protected = True
        self.clock = GuardedTimeProvider(self.wall, lambda _t: self.protected,
                                         on_jump=lambda a, b: self.jumps.append(a), ticks=lambda: self.up)
        self.clock.now()

    def step(self, secs: float) -> None:
        self.wall.advance(secs)
        self.up += secs

    def test_moving_the_clock_back_is_ignored_at_night(self) -> None:
        self.step(60)
        self.wall.set_time(dt(27, 21, 0))
        self.assertEqual(self.clock.now(), dt(27, 23, 6))
        self.step(60)
        self.assertEqual(self.clock.now(), dt(27, 23, 7))
        self.assertEqual(len(self.jumps), 1)

    def test_change_is_accepted_outside_a_protected_night(self) -> None:
        self.protected = False
        self.wall.set_time(dt(27, 15, 0))
        self.assertEqual(self.clock.now(), dt(27, 15, 0))

    def test_time_zone_change_is_not_a_jump(self) -> None:
        self.step(30)
        other = self.wall.now().astimezone(timezone(timedelta(hours=1)))
        self.wall.set_time(other)
        self.assertEqual(self.clock.now(), other)
        self.assertEqual(self.jumps, [])

    def test_sleep_is_not_a_jump(self) -> None:
        self.step(3600)
        self.assertEqual(self.clock.now(), dt(28, 0, 5))
        self.assertEqual(self.jumps, [])


if __name__ == "__main__":
    unittest.main()

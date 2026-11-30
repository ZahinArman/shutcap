"""
Timeline Scheduler module for ShutCap.

Rules (in priority order):
1. Each night's schedule is enforced at most once.
2. Never lock the user out: if the PC is turned on, restarted, or woken from sleep after
   curfew began, tonight is skipped silently. This is detected with a heartbeat saved in the
   state file (boot time is unreliable because of Windows Fast Startup).
3. Alerts are never replayed: fired milestones are persisted, and when several milestones
   are overdue at once (e.g. app started late) only the most recent one is shown.
4. Outside tonight's window nothing happens, and any unfinished session is closed quietly.

Locked mode (Premium, rules in shutcap/locked.py) replaces rule 2: a boot or wake inside a
protected night starts a short countdown instead, and only an emergency ends the night.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from datetime import tzinfo as tzinfo_t
from typing import Callable, Dict, Optional, Tuple

from shutcap import locked
from shutcap.config import MILESTONES, Config
from shutcap.logger import AuditLogger
from shutcap.shutdown import ShutdownManager
from shutcap.state import CurfewStatus, StateManager
from shutcap.time_provider import TimeProvider

# How late the shutdown may still fire after its scheduled time (covers a slow tick).
SHUTDOWN_TOLERANCE = timedelta(minutes=2)
# If the app was silent longer than this, the PC was off, asleep, or restarted.
RESUME_GAP = timedelta(seconds=60)

MILESTONE_KEYS = [key for key, _, _ in MILESTONES]


class Scheduler:
    """Coordinates the nightly curfew timeline based on the configured schedule."""

    def __init__(
        self,
        config: Config,
        state_mgr: StateManager,
        time_provider: TimeProvider,
        audit_logger: AuditLogger,
        shutdown_mgr: ShutdownManager,
        detect_resume: bool = True,
    ) -> None:
        self.config = config
        self.state_mgr = state_mgr
        self.time_provider = time_provider
        self.audit_logger = audit_logger
        self.shutdown_mgr = shutdown_mgr
        self.detect_resume = detect_resume
        self._last_tick: Optional[datetime] = None

        # UI / Notification callbacks
        self.on_warning_1: Optional[Callable[[], None]] = None
        self.on_warning_2: Optional[Callable[[], None]] = None
        self.on_curfew_start: Optional[Callable[[], None]] = None
        self.on_grace_reminder_1: Optional[Callable[[], None]] = None
        self.on_grace_reminder_2: Optional[Callable[[], None]] = None
        self.on_final_warning: Optional[Callable[[], None]] = None
        self.on_shutdown_executed: Optional[Callable[[bool, str], None]] = None
        self.on_state_change: Optional[Callable[[CurfewStatus], None]] = None

    # --- Schedule geometry ---------------------------------------------------------------

    def session_times(self, session_date: str, tzinfo: Optional[tzinfo_t] = None) -> Dict[str, datetime]:
        """Absolute datetime of every milestone in a session (handles schedules crossing midnight)."""
        start = datetime.combine(
            date.fromisoformat(session_date),
            self.config.get_time_obj("warning_1_time"),
            tzinfo=tzinfo if tzinfo is not None else self.time_provider.now().tzinfo,
        )
        return {key: start + timedelta(minutes=off) for key, _, off in self.config.milestone_offsets()}

    def current_session(self, now: datetime) -> Tuple[str, Dict[str, datetime]]:
        session_date = StateManager.get_session_date_for_time(now, self.config.get_time_obj("warning_1_time"))
        return session_date, self.session_times(session_date, now.tzinfo)

    def is_in_window(self, now: datetime) -> bool:
        """True between tonight's First Warning and shortly after its Shutdown time."""
        _, times = self.current_session(now)
        return now < times["shutdown"] + SHUTDOWN_TOLERANCE

    def next_curfew_dt(self, now: datetime) -> datetime:
        """The next curfew that will actually apply."""
        session_date, times = self.current_session(now)
        tonight_open = not (self.state_mgr.has_session(session_date) and self.state_mgr.record.is_resolved())
        if now < times["curfew"] and tonight_open:
            return times["curfew"]
        tomorrow = (date.fromisoformat(session_date) + timedelta(days=1)).isoformat()
        return self.session_times(tomorrow, now.tzinfo)["curfew"]

    def protected_until(self, times: Dict[str, datetime]) -> datetime:
        """Locked mode: end of the protected night."""
        return times["shutdown"] + locked.PROTECTED_AFTER_OFF

    def in_protected_night(self, now: datetime) -> bool:
        """Locked mode: True from tonight's curfew until the protected night ends."""
        if not self.config.locked_mode:
            return False
        _, times = self.current_session(now)
        return times["curfew"] <= now < self.protected_until(times)

    def tonight_status(self, now: datetime) -> CurfewStatus:
        """Status to display: tonight's session status inside the window, NORMAL outside it."""
        session_date, _ = self.current_session(now)
        if (self.is_in_window(now) or self.in_protected_night(now)) and self.state_mgr.has_session(session_date):
            return self.state_mgr.get_status()
        return CurfewStatus.NORMAL

    # --- Main loop -----------------------------------------------------------------------

    def tick(self) -> None:
        """Evaluates the clock against tonight's schedule. Call about once per second."""
        now = self.time_provider.now()
        prev, self._last_tick = self._last_tick, now
        session_date, times = self.current_session(now)
        sm = self.state_mgr

        if self.config.locked_mode and self._locked_tick(now, prev, session_date, times):
            return

        # Outside tonight's window: close any unfinished session silently and do nothing.
        if now >= times["shutdown"] + SHUTDOWN_TOLERANCE:
            if sm.has_session(session_date) and not sm.record.is_resolved():
                sm.resolve(CurfewStatus.MISSED, now)
                self.audit_logger.log("SESSION_MISSED", "Tonight's window passed without a shutdown (PC was off or asleep).", dt=now)
                self._state_changed(CurfewStatus.MISSED)
            return

        if not sm.has_session(session_date):
            sm.start_session(session_date, now)
        if sm.record.is_resolved():
            return

        # Never lock the user out: if the PC came on (boot or wake) after curfew began, skip tonight.
        if self.detect_resume:
            if prev is None:
                last_seen = sm.last_seen()  # app (re)started: was it alive a moment ago?
                resumed = last_seen is None or now - last_seen > RESUME_GAP
            else:
                resumed = now - prev > RESUME_GAP  # PC slept/hibernated while the app was running
            if resumed and now >= times["curfew"]:
                # (Locked mode never gets here: _locked_tick handles a boot or wake after curfew.)
                sm.resolve(CurfewStatus.SKIPPED, now)
                self.audit_logger.log(
                    "SESSION_SKIPPED",
                    "PC was turned on or woke up after curfew began. No enforcement tonight.",
                    dt=now,
                )
                self._state_changed(CurfewStatus.SKIPPED)
                return
        sm.heartbeat(now)

        due = [key for key in MILESTONE_KEYS if now >= times[key]]
        if not due:
            return
        latest = due[-1]
        curfew_started_now = False
        for key in due:
            if sm.has_fired(key):
                continue
            sm.mark_fired(key, now)
            stale = key != latest
            if key in ("warning_1", "warning_2"):
                if not stale:
                    self._fire_warning(key, now)
            elif key == "curfew":
                if "shutdown" not in due:  # never start a countdown that has already expired
                    self._fire_curfew(now, times)
                    curfew_started_now = True
            elif key == "shutdown":
                if sm.get_status() == CurfewStatus.SHUTDOWN_PENDING:
                    # A longer Locked-mode countdown (after a reboot) fires from _locked_tick instead.
                    if not sm.get_remaining_seconds_until_shutdown(now):
                        self._trigger_shutdown(now)
                elif not sm.record.is_resolved():
                    sm.resolve(CurfewStatus.MISSED, now)
                    self._state_changed(CurfewStatus.MISSED)
            elif not stale and not curfew_started_now and sm.get_status() == CurfewStatus.SHUTDOWN_PENDING:
                self._fire_reminder(key, now, times)

    def _resumed(self, now: datetime, prev: Optional[datetime]) -> bool:
        """True if the PC was off, asleep or restarted since the last tick."""
        if not self.detect_resume:
            return False
        if prev is None:
            last_seen = self.state_mgr.last_seen()
            return last_seen is None or now - last_seen > RESUME_GAP
        return now - prev > RESUME_GAP

    def _locked_tick(self, now: datetime, prev: Optional[datetime], session_date: str,
                     times: Dict[str, datetime]) -> bool:
        """
        Locked mode, from curfew until the protected night ends. Returns True if it handled the tick.
        Before curfew, and while tonight's normal countdown runs, the normal rules apply.
        """
        until = self.protected_until(times)
        if not (times["curfew"] <= now < until):
            return False
        sm = self.state_mgr
        fresh = not sm.has_session(session_date)
        resumed = True if fresh else self._resumed(now, prev)
        if fresh:
            sm.start_session(session_date, now)
        status = sm.get_status()
        if status == CurfewStatus.EMERGENCY_EXCEPTION:
            sm.heartbeat(now)
            return True
        if not resumed and self._shutdown_was_stopped(now, status):
            self.audit_logger.log("LOCKED_SHUTDOWN_STOPPED", "The PC did not turn off. A new countdown starts.", dt=now)
            resumed = True

        if resumed:
            # A boot or wake does not end the night. Give a short countdown, then turn off again.
            off = max(now + locked.RELAPSE_COUNTDOWN, times["shutdown"])
            for key in MILESTONE_KEYS:
                if key != "shutdown" or times[key] <= now:
                    sm.mark_fired(key, now)  # the countdown pill is the only timer now
            sm.accept_curfew(scheduled_shutdown_dt=off, current_dt=now)
            sm.heartbeat(now)
            self.audit_logger.log(
                "LOCKED_RELAPSE",
                "The PC came on during a protected night. A new countdown started.",
                {"scheduled_shutdown": off.isoformat()},
                dt=now,
            )
            if self.on_curfew_start:
                self.on_curfew_start()
            self._state_changed(CurfewStatus.SHUTDOWN_PENDING)
            return True

        sm.heartbeat(now)
        if status == CurfewStatus.SHUTDOWN_PENDING:
            left = sm.get_remaining_seconds_until_shutdown(now)
            if left is not None and left <= 0:
                self._trigger_shutdown(now)
                return True
        # Inside tonight's normal window the milestones still run (reminders, Off).
        # After it, a protected night is never closed as "missed".
        return now >= times["shutdown"] + SHUTDOWN_TOLERANCE

    def _state_changed(self, status: CurfewStatus) -> None:
        if self.on_state_change:
            self.on_state_change(status)

    def _fire_warning(self, key: str, now: datetime) -> None:
        status = CurfewStatus.WARNING_1 if key == "warning_1" else CurfewStatus.WARNING_2
        self.state_mgr.set_status(status, now)
        mins = self.config.minutes_between(key, "curfew")
        self.audit_logger.log(status.value, f"{mins}-minute curfew warning dispatched.", dt=now)
        callback = self.on_warning_1 if key == "warning_1" else self.on_warning_2
        if callback:
            callback()
        self._state_changed(status)

    def _fire_curfew(self, now: datetime, times: Dict[str, datetime]) -> None:
        # Ignoring the dialog does not cancel the shutdown; the countdown starts right away.
        self.state_mgr.accept_curfew(scheduled_shutdown_dt=times["shutdown"], current_dt=now)
        self.audit_logger.log(
            "CURFEW_TRIGGERED",
            "Curfew active: PC TIME IS OVER. Shutdown scheduled for grace period end.",
            {"scheduled_shutdown": times["shutdown"].isoformat()},
            dt=now,
        )
        if self.on_curfew_start:
            self.on_curfew_start()
        self._state_changed(CurfewStatus.SHUTDOWN_PENDING)

    def _fire_reminder(self, key: str, now: datetime, times: Dict[str, datetime]) -> None:
        mins = max(1, round((times["shutdown"] - times[key]).total_seconds() / 60))
        event = {"reminder_1": "SHUTDOWN_REMINDER_1", "reminder_2": "SHUTDOWN_REMINDER_2", "final_warning": "FINAL_WARNING"}[key]
        self.audit_logger.log(event, f"{mins} minute(s) until shutdown.", dt=now)
        callback = {
            "reminder_1": self.on_grace_reminder_1,
            "reminder_2": self.on_grace_reminder_2,
            "final_warning": self.on_final_warning,
        }[key]
        if callback:
            callback()

    def _shutdown_was_stopped(self, now: datetime, status: CurfewStatus) -> bool:
        """Locked mode: the shutdown was sent, but the PC is still on well after the grace time."""
        if self.config.dry_run or status not in (CurfewStatus.SHUTDOWN_COMPLETED, CurfewStatus.SHUTDOWN_INITIATED):
            return False
        sent = self.state_mgr.record.shutdown_initiated_at if self.state_mgr.record else None
        if not sent:
            return False
        try:
            sent_dt = datetime.fromisoformat(sent)
        except ValueError:
            return False
        grace = timedelta(seconds=self.config.shutdown_grace_seconds)
        return now - sent_dt > grace + locked.STILL_ON_AFTER_SHUTDOWN

    def _trigger_shutdown(self, now: datetime) -> None:
        self.state_mgr.mark_shutdown_initiated(now)
        self.audit_logger.log("SHUTDOWN_INITIATED", "Curfew grace period expired. Dispatching shutdown.", dt=now)

        success, msg = self.shutdown_mgr.execute_shutdown(
            comment="ShutCap: Curfew shutdown initiated. Save your work.",
            grace_seconds=self.config.shutdown_grace_seconds,
        )

        if success:
            self.state_mgr.mark_shutdown_completed(now)
            self.audit_logger.log("SHUTDOWN_COMPLETED", f"Shutdown successful: {msg}", dt=now)
            if self.on_shutdown_executed:
                self.on_shutdown_executed(True, msg)
            self._state_changed(CurfewStatus.SHUTDOWN_COMPLETED)
        else:
            self.state_mgr.mark_shutdown_failed(now)
            self.audit_logger.log("SHUTDOWN_FAILED", f"Shutdown failed: {msg}", dt=now)
            if self.on_shutdown_executed:
                self.on_shutdown_executed(False, msg)
            self._state_changed(CurfewStatus.SHUTDOWN_FAILED)

    # --- User actions --------------------------------------------------------------------

    def user_accepts_curfew(self) -> None:
        """User clicked 'NO EMERGENCY'. The countdown is already running; just record it."""
        now = self.time_provider.now()
        self.audit_logger.log("CURFEW_ACCEPTED", "User confirmed NO EMERGENCY. Countdown running.", dt=now)

    def user_declares_emergency(self, reason: str) -> bool:
        """Ends tonight. In Locked mode the reason must be long enough; returns False if it is not."""
        if self.config.locked_mode and not locked.reason_ok(reason):
            return False
        now = self.time_provider.now()
        self.state_mgr.grant_emergency(reason=reason, current_dt=now)
        self.audit_logger.log("EMERGENCY_GRANTED", f"Emergency exception granted: {reason}", {"reason": reason}, dt=now)
        self.shutdown_mgr.cancel_shutdown()
        self._state_changed(CurfewStatus.EMERGENCY_EXCEPTION)
        return True

    def cancel_pending_shutdown(self, reason: str = "User manual abort") -> bool:
        """The no-reason cancel. Locked mode does not have it: only an emergency ends tonight."""
        if self.config.locked_mode:
            return False
        now = self.time_provider.now()
        success, msg = self.shutdown_mgr.cancel_shutdown()
        self.state_mgr.cancel_pending_shutdown(current_dt=now)
        self.audit_logger.log("SHUTDOWN_CANCELLED", f"Pending shutdown cancelled: {reason} ({msg})", {"reason": reason}, dt=now)
        self._state_changed(CurfewStatus.SHUTDOWN_CANCELLED)
        return success

    def rearm_curfew(self) -> None:
        """Turns tonight's curfew back on after an emergency or a cancel. Any other state is left alone,
        so a hand-made request can never reset a countdown or a finished night."""
        now = self.time_provider.now()
        if self.tonight_status(now) not in (CurfewStatus.EMERGENCY_EXCEPTION, CurfewStatus.SHUTDOWN_CANCELLED):
            return
        self.state_mgr.reset_to_normal(now, self.config.get_time_obj("warning_1_time"))
        self.audit_logger.log("CURFEW_REARMED", "Curfew manually re-armed. State reset to NORMAL.", dt=now)
        self._state_changed(CurfewStatus.NORMAL)

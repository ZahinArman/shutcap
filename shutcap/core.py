"""
The app's services in one place, with no user interface.

The tray app uses Core directly. In Locked mode the ShutCap service runs Core, and the tray
app talks to it through shutcap/remote.py.
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from shutcap import locked
from shutcap.config import MILESTONES, Config, ConfigManager
from shutcap.logger import AuditLogger
from shutcap.notifications import NotificationManager
from shutcap.scheduler import Scheduler
from shutcap.state import CurfewStatus, StateManager
from shutcap.time_provider import TimeProvider
from shutcap.upsell import Upsell

LABELS: Dict[str, str] = {
    "warning_1_time": "First warning",
    "warning_2_time": "Last warning",
    "curfew_time": "Curfew",
    "grace_reminder_1_time": "Reminder",
    "grace_reminder_2_time": "Reminder",
    "final_warning_time": "Last minute",
    "shutdown_time": "Off",
}
TIME_FIELDS = [field for _, field, _ in MILESTONES]

# Tonight is still running in these states, so leaving now counts as getting out of it.
ACTIVE_NIGHT = {CurfewStatus.NORMAL, CurfewStatus.WARNING_1, CurfewStatus.WARNING_2,
                CurfewStatus.CURFEW_ACTIVE, CurfewStatus.SHUTDOWN_PENDING}

# --- Core -------------------------------------------------------------------

class Core:
    """Holds the app services and the lock that keeps the tick thread and the UI in step."""

    def __init__(self, config_mgr: ConfigManager, state_mgr: StateManager, scheduler: Scheduler,
                 audit_logger: AuditLogger, time_provider: TimeProvider,
                 notifications: Optional[NotificationManager], simulated: bool,
                 upsell: Optional[Upsell] = None) -> None:
        self.config_mgr = config_mgr
        self.state_mgr = state_mgr
        self.scheduler = scheduler
        self.audit = audit_logger
        self.clock = time_provider
        self.notifications = notifications
        self.simulated = simulated
        self.upsell = upsell
        self.lock = threading.RLock()

    @property
    def config(self) -> Config:
        return self.config_mgr.config

    def night_active(self, now: datetime) -> bool:
        """Inside tonight's window, and tonight has not ended yet."""
        return self.scheduler.is_in_window(now) and self.scheduler.tonight_status(now) in ACTIVE_NIGHT

    def record_dodge(self, kind: str) -> None:
        """Free app: the user got out of tonight without an emergency (feeds the next-day card)."""
        now = self.clock.now()
        if self.upsell and not self.config.locked_mode and self.night_active(now):
            session_date, _ = self.scheduler.current_session(now)
            self.upsell.record(kind, now, session_date)

    def apply_config(self, new_config: Config, user_change: bool = True) -> bool:
        """Saves a settings change. Returns True if Locked mode parked part of it for later."""
        parked = False
        if user_change:
            now = self.clock.now()
            if self.config.locked_mode:
                session_date, times = self.scheduler.current_session(now)
                # Parked means something in this change waits; a stricter schedule that only
                # clears a waiting later one applies at once.
                parked = bool(locked.weakening_fields(self.config, new_config))
                new_config = locked.split_change(self.config, new_config, now, session_date,
                                                 self.scheduler.protected_until(times))
                if parked:
                    self.audit.log("SETTINGS_PARKED", "A change that weakens the curfew was saved for later.",
                                   new_config.pending_changes, dt=now)
            elif locked.weakening_fields(self.config, new_config):
                self.record_dodge("change")
        self._store(new_config)
        return parked

    def apply_due_changes(self) -> None:
        """Locked mode: applies parked changes when their night comes."""
        if not self.config.pending_changes:
            return
        now = self.clock.now()
        session_date, _ = self.scheduler.current_session(now)
        due = locked.due_config(self.config, session_date)
        if due is not None:
            self._store(due)
            self.audit.log("SETTINGS_APPLIED", "A saved change now applies.", dt=now)

    def pending_note(self) -> Optional[str]:
        """Locked mode: one line about a parked change, for Settings."""
        pc = self.config.pending_changes
        if not pc:
            return None
        fields = pc.get("fields", {})
        parts = []
        if "shutdown_time" in fields:
            parts.append(f"Off at {fields['shutdown_time']}")
        if fields.get("dry_run"):
            parts.append("Practice mode")
        what = ", ".join(parts) or "Your change"
        day = datetime.fromisoformat(pc["from_night"]).strftime("%a %d %b")
        return f"{what} from {day}."

    def _store(self, new_config: Config) -> None:
        self.config_mgr.save(new_config)
        self.scheduler.config = new_config
        self.scheduler.shutdown_mgr.dry_run = new_config.dry_run
        if self.notifications:
            self.notifications.update_config(new_config)

    def check_times(self, times: Dict[str, str], lock_off: bool = False) -> Dict[str, Any]:
        """Validates the schedule. Errors name one field so the UI can mark that row."""
        merged = self.config.to_dict()
        for f in TIME_FIELDS:
            if f not in times:
                continue
            try:
                Config.parse_time_str(times[f])
            except (ValueError, TypeError):
                return {"ok": False, "field": f, "message": "Use HH:MM."}
            merged[f] = times[f]
        cfg = Config.from_dict(merged)
        offsets = cfg.milestone_offsets()
        for (_, label_a, off_a), (_, label_b, off_b) in zip(offsets, offsets[1:]):
            if off_a >= off_b:
                field_a = TIME_FIELDS[[o[1] for o in offsets].index(label_a)]
                field_b = TIME_FIELDS[[o[1] for o in offsets].index(label_b)]
                if lock_off and field_b == "shutdown_time":
                    return {"ok": False, "field": field_a, "message": "Must be before Off."}
                return {"ok": False, "field": field_b, "message": f"Must be after {LABELS[field_a].lower()}."}
        return {"ok": True, "config": cfg}

    def shutdown_dt(self, now: datetime) -> datetime:
        curfew = self.scheduler.next_curfew_dt(now)
        return curfew + timedelta(minutes=self.config.minutes_between("curfew", "shutdown"))

    def retry_shutdown(self) -> bool:
        """After 'The PC did not turn off': asks Windows again. Only after a failed shutdown."""
        if self.state_mgr.get_status() != CurfewStatus.SHUTDOWN_FAILED:
            return False
        ok, msg = self.scheduler.shutdown_mgr.execute_shutdown(
            comment="ShutCap: curfew shutdown. Save your work.", grace_seconds=self.config.shutdown_grace_seconds)
        self.audit.log("SHUTDOWN_COMPLETED" if ok else "SHUTDOWN_FAILED", f"Retry: {msg}", dt=self.clock.now())
        if ok:
            self.state_mgr.mark_shutdown_completed(self.clock.now())
        return ok

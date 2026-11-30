"""
Locked mode rules (ShutCap Premium).

These rules are pure logic, so the public app and its tests own them. What makes them hard to
get around (a SYSTEM service, a protected config, the licence) lives in the Premium package.

In Locked mode the only way out of tonight is an emergency with a written reason:
- A reboot or wake after curfew does not skip the night. It starts a short countdown.
- The no-reason "Cancel shutdown" is not available.
- Changes that weaken the curfew apply from the night after the next one.
- Turning Locked mode off, or uninstalling, takes effect 24 hours after the request,
  and never inside a protected night.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Dict, Optional

from shutcap.config import Config

# How long a night stays protected after its Off time (covers a reboot at 1am).
PROTECTED_AFTER_OFF = timedelta(hours=6)
# A boot or wake inside a protected night gets this long before the PC turns off again.
RELAPSE_COUNTDOWN = timedelta(minutes=10)
# The emergency reason must have at least this many characters.
MIN_EMERGENCY_REASON = 20
# Turning Locked mode off or uninstalling waits this long after the request.
UNLOCK_DELAY = timedelta(hours=24)
# If the PC is still on this long after the shutdown grace ended, the shutdown was stopped
# (for example with `shutdown /a`). A new countdown starts.
STILL_ON_AFTER_SHUTDOWN = timedelta(minutes=2)

# Settings that can weaken tonight. Any other setting applies at once.
_TIME_FIELDS = ("curfew_time", "shutdown_time")
_ALL_TIMES = ("warning_1_time", "warning_2_time", "curfew_time", "grace_reminder_1_time",
              "grace_reminder_2_time", "final_warning_time", "shutdown_time")


def _minutes_from_noon(hhmm: str) -> int:
    """Minutes after 12:00, so 23:00 < 00:30 < 03:00 (a night schedule never crosses noon)."""
    t = Config.parse_time_str(hhmm)
    return (t.hour * 60 + t.minute - 12 * 60) % (24 * 60)


def weakening_fields(old: Config, new: Config) -> Dict[str, Any]:
    """The changes in `new` that give the user more time tonight, or turn enforcement off."""
    out: Dict[str, Any] = {}
    for f in _TIME_FIELDS:
        if _minutes_from_noon(getattr(new, f)) > _minutes_from_noon(getattr(old, f)):
            out[f] = getattr(new, f)
    if new.dry_run and not old.dry_run:
        out["dry_run"] = True
    if out and any(f in out for f in _TIME_FIELDS):
        # A later Off moves the whole timeline, so all the times travel together.
        for f in _ALL_TIMES:
            out[f] = getattr(new, f)
    return out


def next_night(now: datetime, session_date: str, protected_until: datetime) -> date:
    """The night that is in progress now, or else the next night to come."""
    night = date.fromisoformat(session_date)
    return night if now < protected_until else night + timedelta(days=1)


def split_change(old: Config, new: Config, now: datetime, session_date: str,
                 protected_until: datetime) -> Config:
    """
    Applies a settings change under Locked mode.
    Tightening changes apply at once. Weakening changes are parked in `pending_changes`
    and start from the night after the next one. Returns the config to save now.
    """
    weak = weakening_fields(old, new)
    pending = dict(old.pending_changes.get("fields", {})) if old.pending_changes else {}
    if any(getattr(new, f) != getattr(old, f) for f in _ALL_TIMES) and not any(f in weak for f in _TIME_FIELDS):
        # A stricter schedule replaces a later one that was waiting: the newest choice wins.
        for f in _ALL_TIMES:
            pending.pop(f, None)
    if not weak:
        out = Config.from_dict(new.to_dict())
        out.pending_changes = {"fields": pending, "from_night": old.pending_changes["from_night"]} if pending else {}
        return out
    keep = Config.from_dict(new.to_dict())
    for f in weak:
        setattr(keep, f, getattr(old, f))
    starts = next_night(now, session_date, protected_until) + timedelta(days=1)
    pending.update(weak)
    keep.pending_changes = {"fields": pending, "from_night": starts.isoformat()}
    keep.validate()
    return keep


def due_config(config: Config, session_date: str) -> Optional[Config]:
    """If parked changes are due for this night, the config with them applied, else None."""
    pc = config.pending_changes
    if not pc or session_date < pc.get("from_night", "9999-12-31"):
        return None
    data = config.to_dict()
    data.update(pc.get("fields", {}))
    data["pending_changes"] = {}
    out = Config.from_dict(data)
    out.validate()
    return out


def unlock_due_at(config: Config) -> Optional[datetime]:
    """When a requested unlock (Locked mode off, or uninstall) may happen, or None."""
    if not config.unlock_requested_at:
        return None
    return datetime.fromisoformat(config.unlock_requested_at) + UNLOCK_DELAY


def unlock_allowed(config: Config, now: datetime, in_protected_night: bool) -> bool:
    """True once 24 hours have passed since the request and no night is being protected."""
    due = unlock_due_at(config)
    return due is not None and now >= due and not in_protected_night


def reason_ok(reason: str) -> bool:
    return len(reason.strip()) >= MIN_EMERGENCY_REASON


# A Locked mode update (the service swaps in a newer signed build and restarts) happens only
# during the day: never in a protected night, never in tonight's window, and not in the hour
# before tonight's First Warning.
UPDATE_MARGIN = timedelta(hours=1)


def update_allowed(scheduler: Any, now: datetime) -> bool:
    """True when the service may restart itself into a newer version now."""
    if scheduler.in_protected_night(now) or scheduler.is_in_window(now):
        return False
    session_date, _ = scheduler.current_session(now)
    tomorrow = (date.fromisoformat(session_date) + timedelta(days=1)).isoformat()
    return now < scheduler.session_times(tomorrow, now.tzinfo)["warning_1"] - UPDATE_MARGIN


def update_allowed_from(scheduler: Any, now: datetime, step: timedelta = timedelta(minutes=5)) -> Optional[datetime]:
    """The first moment (to `step`) from `now` on when an update may happen, within two days."""
    t = now
    for _ in range(int(timedelta(days=2) / step)):
        if update_allowed(scheduler, t):
            return t
        t += step
    return None

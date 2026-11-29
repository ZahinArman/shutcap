"""
The next-day Locked mode card (free app only).

When the user gets out of a night without an emergency (quits ShutCap, uses the no-reason
cancel, or weakens the schedule inside the night window), the card does not show then:
the user just wanted ShutCap gone. It shows the next day instead, once the user has used the
PC for a while, with one line: "You quit at 23:41 last night."

Limits: at most once every 7 days, and never again after 3 "Not now" clicks.
An emergency never counts: that is the honest way out.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Optional

from shutcap.config import get_default_data_dir

URL = "https://zahinarman.github.io/shutcap/#locked-mode"
MORNING = time(5, 0)                 # the "next day" starts at 05:00 after the night
SETTLE = timedelta(minutes=10)       # wait this long after sign-in or wake
EVERY = timedelta(days=7)
MAX_NOT_NOW = 3

TITLES = {
    "quit": "You quit at {t} last night.",
    "cancel": "You cancelled at {t} last night.",
    "change": "You moved the curfew at {t} last night.",
}


@dataclass
class UpsellRecord:
    dodged_at: Optional[str] = None   # when the user got out of the night
    night: Optional[str] = None       # the night it belonged to (session date)
    kind: str = "quit"
    last_shown: Optional[str] = None
    not_now: int = 0


class Upsell:
    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path else get_default_data_dir() / "upsell.json"
        self.rec = self._load()

    def _load(self) -> UpsellRecord:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return UpsellRecord(**{k: v for k, v in data.items() if k in UpsellRecord.__dataclass_fields__})
        except Exception:
            return UpsellRecord()

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(asdict(self.rec), indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            pass

    def finished(self) -> bool:
        return self.rec.not_now >= MAX_NOT_NOW

    def _capped(self, now: datetime) -> bool:
        return bool(self.rec.last_shown) and now - datetime.fromisoformat(self.rec.last_shown) < EVERY

    def record(self, kind: str, now: datetime, night: str) -> None:
        """The user got out of `night` without an emergency."""
        if self.finished() or self._capped(now):
            return
        self.rec.dodged_at, self.rec.night, self.rec.kind = now.isoformat(), night, kind
        self._save()

    def due(self, now: datetime, active_since: datetime, in_night_window: bool) -> bool:
        """True when the card should show now."""
        r = self.rec
        if not r.dodged_at or not r.night or self.finished() or in_night_window:
            return False
        if self._capped(now):
            self._drop()
            return False
        morning = datetime.combine(date.fromisoformat(r.night) + timedelta(days=1), MORNING, tzinfo=now.tzinfo)
        if now < morning:
            return False
        if now - morning > timedelta(days=2):
            self._drop()  # too old to mean anything
            return False
        return now - active_since >= SETTLE

    def title(self) -> str:
        t = datetime.fromisoformat(self.rec.dodged_at).strftime("%H:%M") if self.rec.dodged_at else ""
        return TITLES.get(self.rec.kind, TITLES["quit"]).format(t=t)

    def shown(self, now: datetime) -> None:
        self.rec.last_shown = now.isoformat()
        self._drop()

    def not_now(self) -> None:
        self.rec.not_now += 1
        self._save()

    def _drop(self) -> None:
        self.rec.dodged_at = self.rec.night = None
        self._save()

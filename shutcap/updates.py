"""
Update check.

One time each day, ShutCap asks GitHub for the tag of the newest release. It sends no data
about the user: a plain GET with a generic User-Agent. It never downloads or installs anything:
the user clicks Download, and the browser opens the release page.

Locked mode checks too (from the window app, never from the service). Its Download button opens
the buyer's Gumroad library, where the Locked mode setup is. After that setup runs, the service
updates itself from the signed files (see shutcap/service_update.py).
"""

from __future__ import annotations

import json
import logging
import re
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional, Tuple

from shutcap import __version__
from shutcap.config import get_default_data_dir

API_URL = "https://api.github.com/repos/ZahinArman/shutcap/releases/latest"
DOWNLOAD_URL = "https://github.com/ZahinArman/shutcap/releases/latest"
LOCKED_DOWNLOAD_URL = "https://app.gumroad.com/library"   # the buyer's purchases, with the Locked setup
EVERY = timedelta(days=1)            # a normal check
RETRY = timedelta(hours=1)           # after a failed check (offline, GitHub down)
FIRST_DELAY = timedelta(minutes=2)   # after the app starts, so startup stays quiet


def parse_version(text: str) -> Optional[Tuple[int, int, int]]:
    """'v3.0.1' or '3.0.1' -> (3, 0, 1). Anything else -> None."""
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", (text or "").strip())
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def is_newer(latest: str, current: str = __version__) -> bool:
    a, b = parse_version(latest), parse_version(current)
    return a is not None and b is not None and a > b


def download_url(locked: bool) -> str:
    return LOCKED_DOWNLOAD_URL if locked else DOWNLOAD_URL


def fetch_latest(timeout: float = 10.0) -> str:
    """The newest release version from GitHub, for example '3.0.2'. Raises on any failure."""
    req = urllib.request.Request(API_URL, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": f"ShutCap/{__version__}",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read(1_000_000).decode("utf-8"))
    tag = str(data.get("tag_name", ""))
    if parse_version(tag) is None:
        raise ValueError(f"Unexpected release tag: {tag!r}")
    return tag.lstrip("v")


@dataclass
class UpdateRecord:
    last_attempt: Optional[str] = None
    last_ok: bool = True
    latest: Optional[str] = None
    notified: Optional[str] = None   # the version the user was told about with a notification


class UpdateChecker:
    def __init__(self, path: Optional[Path] = None,
                 fetch: Callable[[], str] = fetch_latest, current: str = __version__) -> None:
        self.path = Path(path) if path else get_default_data_dir() / "updates.json"
        self.fetch = fetch
        self.current = current
        self.rec = self._load()

    def _load(self) -> UpdateRecord:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return UpdateRecord(**{k: v for k, v in data.items() if k in UpdateRecord.__dataclass_fields__})
        except Exception:
            return UpdateRecord()

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(asdict(self.rec), indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            pass

    def due(self, now: datetime, started: datetime) -> bool:
        """True when the daily check should run now."""
        if now - started < FIRST_DELAY:
            return False
        if not self.rec.last_attempt:
            return True
        try:
            last = datetime.fromisoformat(self.rec.last_attempt)
        except ValueError:
            return True
        return now - last >= (EVERY if self.rec.last_ok else RETRY)

    def check(self, now: datetime) -> Optional[str]:
        """Asks GitHub now. Returns the newer version, or None if this one is the newest.
        Raises if GitHub cannot be reached (the record still notes the attempt)."""
        self.rec.last_attempt = now.isoformat()
        try:
            latest = self.fetch()
        except Exception as e:
            self.rec.last_ok = False
            self._save()
            logging.info(f"Update check failed: {e}")
            raise
        self.rec.last_ok, self.rec.latest = True, latest
        self._save()
        return self.available()

    def available(self) -> Optional[str]:
        """The newer version found by the last check, if there is one."""
        latest = self.rec.latest
        return latest if latest and is_newer(latest, self.current) else None

    def to_notify(self) -> Optional[str]:
        """A newer version the user has not had a notification about yet."""
        v = self.available()
        return v if v and v != self.rec.notified else None

    def notified(self, version: str) -> None:
        self.rec.notified = version
        self._save()

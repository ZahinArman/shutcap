r"""
Locked mode updates, the window app's side.

The Locked mode setup (from Gumroad) installs the new app folder, with its signed
install-manifest.json, into %LOCALAPPDATA%\Programs\ShutCap like any install. The service runs
from a protected copy in Program Files, which the setup cannot touch. So the window app tells
the service where the newer signed files are ("update" request); the service checks them with
its own built-in key, copies them, and swaps them in during the day (shutcap_premium/updater.py).

This side only decides what to ask and what to show. It trusts nothing it reads here: the
service checks everything again.

Different versions:
- the files on disk where this window started are newer than this window, and the service runs
  that version too: the service was updated under it, so this window restarts into the new files;
- a signed app folder here is newer than the service: ask the service to update from it;
- the service is newer than this window and that is all: keep working, say "install the new
  version from your Gumroad library";
- the service cannot update itself (3.0): say so, once.
"""

from __future__ import annotations

import os
import time
import winreg
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from shutcap import __version__, manifest
from shutcap.updates import is_newer, parse_version

APP_EXE = "ShutCap.exe"
SERVICE_EXE = "ShutCapService.exe"
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\ShutCap"
ASK_EVERY = 60.0       # seconds between "update" requests while the service is behind
LOOK_EVERY = 60.0      # seconds between reads of the signed manifests on disk


def signed_version(folder: Path) -> Optional[str]:
    """The version of the signed Locked mode build in `folder`, or None (none, unsigned, bad)."""
    try:
        signed = manifest.load_signed(folder, required=(APP_EXE, SERVICE_EXE))
    except (manifest.ManifestError, OSError):
        return None
    return signed.version if signed.version and parse_version(signed.version) else None


def installed_dirs() -> List[Path]:
    """Where the setup put the app for this user: Settings > Apps first, then the default."""
    out: List[Path] = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY) as key:
            out.append(Path(winreg.QueryValueEx(key, "InstallLocation")[0]))
    except OSError:
        pass
    local = os.environ.get("LOCALAPPDATA")
    if local:
        out.append(Path(local) / "Programs" / "ShutCap")
    return out


class ServiceUpdate:
    """Called from the window's loop with the service's version and update state."""

    def __init__(self, own_dir: Optional[Path], candidates: Callable[[], List[Path]] = installed_dirs,
                 read_version: Callable[[Path], Optional[str]] = signed_version,
                 own_version: str = __version__, clock: Callable[[], float] = time.monotonic) -> None:
        self.own_dir = own_dir
        self.candidates = candidates
        self.read_version = read_version
        self.own_version = own_version
        self.clock = clock
        self._looked = -1e9
        self._asked = -1e9
        self._on_disk: Optional[str] = None             # the signed version where this window started
        self._best: Optional[tuple] = None              # (version, folder) of the newest signed folder
        self.unsupported = False                        # the service has no "update" request (3.0)

    def _look(self) -> None:
        now = self.clock()
        if now - self._looked < LOOK_EVERY:
            return
        self._looked = now
        self._on_disk = self.read_version(self.own_dir) if self.own_dir else None
        best = None
        seen = set()
        for folder in ([self.own_dir] if self.own_dir else []) + list(self.candidates()):
            key = str(folder).lower()
            if key in seen:
                continue
            seen.add(key)
            v = self.read_version(folder)
            if v and (best is None or is_newer(v, best[0])):
                best = (v, folder)
        self._best = best

    def should_restart(self, service_version: Optional[str]) -> bool:
        """The service was updated under this window: its files on disk are the new version."""
        self._look()
        disk = self._on_disk
        return bool(disk and service_version and is_newer(disk, self.own_version)
                    and not is_newer(disk, service_version))

    def step(self, service_version: Optional[str], service_update: Optional[Dict[str, Any]],
             ask: Callable[[str], Optional[Dict[str, Any]]]) -> None:
        """Asks the service to update when a newer signed folder is here. `ask` sends the request
        and returns the service's update state, or None if it cannot update itself."""
        self._look()
        if self.unsupported or not service_version or not self._best:
            return
        version, folder = self._best
        if not is_newer(version, service_version):
            return
        state = (service_update or {}).get("state")
        if (service_update or {}).get("version") == version and state in ("staging", "ready"):
            return  # the service has it; it installs it during the day
        if self.clock() - self._asked < ASK_EVERY:
            return
        self._asked = self.clock()
        if ask(str(folder)) is None:
            self.unsupported = True

    def info(self, service_version: Optional[str], service_update: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """What Settings shows about the service's version."""
        up = service_update or {}
        best = self._best[0] if self._best else None
        out: Dict[str, Any] = {"service_version": service_version, "pending": None, "applies_after": None,
                               "unsupported": False, "behind": None}
        if best and service_version and is_newer(best, service_version):
            if self.unsupported:
                out["unsupported"] = True
            elif up.get("version") == best and up.get("state") in ("staging", "ready"):
                out["pending"] = best
                out["applies_after"] = up.get("applies_after")
        if service_version and is_newer(service_version, self.own_version):
            out["behind"] = service_version  # this window is older than the service
        return out

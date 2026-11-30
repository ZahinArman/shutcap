"""
ShutCap user interface (pywebview + HTML/CSS in shutcap/ui/web).

Two kinds of window, one design system (web/base.css):
- The main window: setup, home, settings and history in one frameless window.
- One alert window that changes shape: warning card, curfew, emergency, countdown pill, failed.

Pop-up policy: alerts are the only separate windows. Confirms are sheets inside the main
window, success has no message, and errors show next to the field.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import subprocess
import sys
import threading
import time
import webbrowser
from ctypes import wintypes
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import webview

from shutcap import __version__, locked
from shutcap.autostart import disable_autostart, enable_autostart, is_autostart_enabled
from shutcap.config import Config, ScheduleError
from shutcap.core import TIME_FIELDS, Core
from shutcap.state import CurfewStatus
from shutcap import manifest
from shutcap.elevate import (STAGE_TAMPERED, first_stage_script, powershell_args, quote, run_elevated,
                             system_dir, system_powershell)
from shutcap.remote import RemoteCore, RemoteError
from shutcap.service_update import ServiceUpdate
from shutcap.updates import UpdateChecker, download_url
from shutcap.upsell import URL as UPSELL_URL

SERVICE_EXE = "ShutCapService.exe"
APP_EXE = "ShutCap.exe"
SERVICE_GONE_AFTER = 20  # seconds; a killed service is back within about 2


def _unlock_text(due: Optional[str]) -> Optional[str]:
    """'Tue 14:05' for a pending Locked mode turn-off."""
    return datetime.fromisoformat(due).strftime("%a %H:%M") if due else None


def service_exe() -> Optional[Path]:
    """ShutCapService.exe ships beside ShutCap.exe in the installer build only."""
    exe = Path(sys.executable).parent / SERVICE_EXE
    return exe if getattr(sys, "frozen", False) and exe.exists() else None


def web_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)) / "shutcap" / "ui" / "web"
    return Path(__file__).resolve().parent / "web"


WEB = web_dir()
ICON_ICO = WEB.parent.parent.parent / "assets" / "icon.ico" if not getattr(sys, "frozen", False) else \
    Path(getattr(sys, "_MEIPASS", "")) / "assets" / "icon.ico"

EVENT_NAMES: Dict[str, str] = {
    "WARNING_1": "First warning",
    "WARNING_2": "Last warning",
    "CURFEW_TRIGGERED": "Curfew",
    "CURFEW_ACCEPTED": "Curfew accepted",
    "SHUTDOWN_REMINDER_1": "Reminder",
    "SHUTDOWN_REMINDER_2": "Reminder",
    "FINAL_WARNING": "Last minute",
    "SHUTDOWN_INITIATED": "Turning off",
    "SHUTDOWN_COMPLETED": "Turned off",
    "SHUTDOWN_FAILED": "Did not turn off",
    "SHUTDOWN_CANCELLED": "Shutdown cancelled",
    "EMERGENCY_GRANTED": "Emergency",
    "CURFEW_REARMED": "Curfew back on",
    "SESSION_MISSED": "Missed: the PC was off",
    "SESSION_SKIPPED": "Skipped: the PC started after curfew",
    "LOCKED_RELAPSE": "PC came on: new countdown",
    "CLOCK_CHANGE_IGNORED": "Clock change ignored",
    "SETTINGS_PARKED": "Change saved for later",
    "SETTINGS_APPLIED": "Saved change applied",
}
HIDDEN_EVENTS = {"STARTUP", "APP_EXIT"}


# --- Win32 helpers ---------------------------------------------------------------------

def _work_area() -> tuple[float, float, float, float]:
    """Primary work area (excludes the taskbar) in logical pixels."""
    r = wintypes.RECT()
    ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(r), 0)
    try:
        scale = ctypes.windll.user32.GetDpiForSystem() / 96
    except Exception:
        scale = 1.0
    return r.left / scale, r.top / scale, r.right / scale, r.bottom / scale


def _polish_window(window: webview.Window, tool_window: bool = False) -> None:
    """Win11 rounded corners, app icon, and (for alerts) no taskbar button."""
    try:
        hwnd = window.native.Handle.ToInt32()
        pref = ctypes.c_int(2)  # DWMWCP_ROUND
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(pref), ctypes.sizeof(pref))
        if tool_window:
            GWL_EXSTYLE, WS_EX_TOOLWINDOW, WS_EX_APPWINDOW = -20, 0x80, 0x40000
            style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            ctypes.windll.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, (style | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW)
        if ICON_ICO.exists():
            # Win32 WM_SETICON, posted: safe from any thread (setting the .NET Icon here deadlocks).
            user32 = ctypes.windll.user32
            user32.LoadImageW.restype = wintypes.HANDLE
            for kind, size in ((0, 16), (1, 32)):  # ICON_SMALL, ICON_BIG
                hicon = user32.LoadImageW(None, str(ICON_ICO), 1, size, size, 0x0010)  # IMAGE_ICON, LR_LOADFROMFILE
                if hicon:
                    user32.PostMessageW(hwnd, 0x0080, kind, hicon)
    except Exception as e:
        logging.debug(f"Window polish skipped: {e}")


def _bg() -> str:
    """Window background before the page paints (matches base.css light/dark)."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            light = winreg.QueryValueEx(k, "AppsUseLightTheme")[0]
        return "#FAF9F5" if light else "#1F1E1D"
    except Exception:
        return "#FAF9F5"


def _idle_seconds() -> float:
    """Seconds since the last keyboard or mouse input."""
    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]
    try:
        info = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO), 0)
        ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info))
        return (ctypes.windll.kernel32.GetTickCount() - info.dwTime) / 1000.0
    except Exception:
        return 0.0


def _bg_surface() -> str:
    return "#FFFFFF" if _bg() == "#FAF9F5" else "#2A2927"


# --- Main window API (called from app.js) ----------------------------------------------

class AppApi:
    def __init__(self, ui: "WebUI") -> None:
        self._ui = ui
        self._core = ui.core

    def state(self) -> Dict[str, Any]:
        core = self._core
        with core.lock:
            cfg = core.config
            now = core.clock.now()
            status = core.scheduler.tonight_status(now)
            mode, reason, rearm = {
                CurfewStatus.WARNING_1: ("warning", None, False),
                CurfewStatus.WARNING_2: ("warning", None, False),
                CurfewStatus.CURFEW_ACTIVE: ("pending", None, False),
                CurfewStatus.SHUTDOWN_PENDING: ("pending", None, False),
                CurfewStatus.SHUTDOWN_INITIATED: ("done", None, False),
                CurfewStatus.SHUTDOWN_COMPLETED: ("done", None, False),
                CurfewStatus.SHUTDOWN_FAILED: ("failed", None, False),
                CurfewStatus.EMERGENCY_EXCEPTION: ("off", "emergency", True),
                CurfewStatus.SHUTDOWN_CANCELLED: ("off", "cancelled", True),
                CurfewStatus.SKIPPED: ("off", "skipped", False),
                CurfewStatus.MISSED: ("off", "missed", False),
            }.get(status, ("armed", None, False))
            off_dt = core.shutdown_dt(now)
            curfew_dt = core.scheduler.next_curfew_dt(now)
            left = core.state_mgr.get_remaining_seconds_until_shutdown(now) if mode == "pending" else None
            open_view, self._ui.open_view = self._ui.open_view, None
            return {
                "setup_complete": cfg.setup_complete,
                "practice": cfg.dry_run,
                "version": __version__,
                "times": {f: getattr(cfg, f) for f in TIME_FIELDS},
                "mode": mode,
                "off_reason": reason,
                "can_rearm": rearm,
                "off_day": "Tonight" if off_dt - now <= timedelta(hours=18) else off_dt.strftime("%A"),
                "secs_to_off": max(0.0, (off_dt - now).total_seconds()),
                "secs_to_curfew": max(0.0, (curfew_dt - now).total_seconds()),
                "pending_left": left or 0,
                "pending_total": cfg.minutes_between("curfew", "shutdown") * 60,
                "settings": {
                    "sound_enabled": cfg.sound_enabled,
                    "ntfy_enabled": cfg.ntfy_enabled,
                    "ntfy_topic": cfg.ntfy_topic,
                    "dry_run": cfg.dry_run,
                    "autostart": cfg.autostart if core.simulated else is_autostart_enabled(),
                    "check_updates": cfg.check_updates,
                },
                "update": self._ui.update_state(),
                "open_view": open_view,
                "locked": cfg.locked_mode,
                "pending_note": core.pending_note(),
                "can_activate": service_exe() is not None,
                "unlock_due": _unlock_text(getattr(core, "unlock_due", None)),
            }

    def schedule_for(self, hhmm: str) -> Dict[str, str]:
        return Config.schedule_for_shutdown(hhmm)

    def validate(self, times: Dict[str, str]) -> Dict[str, Any]:
        res = self._core.check_times(times, lock_off=not self._core.config.setup_complete)
        res.pop("config", None)
        return res

    def derive(self, times: Dict[str, str]) -> Dict[str, Any]:
        """Setup shows 3 times (first warning, curfew, off); the other 4 follow from them."""
        try:
            full = Config.derive_schedule(times["warning_1_time"], times["curfew_time"], times["shutdown_time"])
        except ScheduleError as e:
            return {"ok": False, "field": e.field, "message": e.message}
        except (KeyError, ValueError, TypeError):
            return {"ok": False, "field": "warning_1_time", "message": "Use HH:MM."}
        return {"ok": True, "times": full}

    def finish_setup(self, times: Dict[str, str], practice: bool) -> Dict[str, Any]:
        core = self._core
        derived = self.derive(times)
        if not derived["ok"]:
            return derived
        times = derived["times"]
        with core.lock:
            res = core.check_times(times, lock_off=True)
            if not res["ok"]:
                return res
            cfg: Config = res["config"]
            cfg.dry_run = bool(practice)
            cfg.setup_complete = True
            core.apply_config(cfg)
        return {"ok": True}

    def save_times(self, times: Dict[str, str]) -> Dict[str, Any]:
        core = self._core
        with core.lock:
            res = core.check_times(times)
            if res["ok"]:
                res["parked"] = core.apply_config(res["config"])
            res.pop("config", None)
            return res

    def save_setting(self, key: str, value: Any) -> Dict[str, Any]:
        if key not in {"sound_enabled", "ntfy_enabled", "ntfy_topic", "dry_run", "autostart", "check_updates"}:
            return {"ok": False}
        core = self._core
        with core.lock:
            data = core.config.to_dict()
            data[key] = str(value or "").strip()[:200] if key == "ntfy_topic" else bool(value)
            if key == "autostart" and core.config.locked_mode:
                return {"ok": False}  # the service starts ShutCap; there is nothing to turn off
            if key == "autostart" and not core.simulated:
                (enable_autostart if value else disable_autostart)()
            parked = core.apply_config(Config.from_dict(data))
        return {"ok": True, "parked": parked}

    def cancel_shutdown(self) -> None:
        with self._core.lock:
            self._core.record_dodge("cancel")
            if not self._core.scheduler.cancel_pending_shutdown(reason="Cancelled in the app"):
                return  # Locked mode: only an emergency ends tonight
        self._ui.alerts.close()

    def rearm(self) -> None:
        with self._core.lock:
            self._core.scheduler.rearm_curfew()

    def history(self) -> list:
        entries = [e for e in self._core.audit.get_entries() if e.event not in HIDDEN_EVENTS]
        today = self._core.clock.now().date()
        days: Dict[str, Dict[str, Any]] = {}
        for e in entries:
            try:
                dt = datetime.fromisoformat(e.timestamp)
            except ValueError:
                continue
            d = dt.date()
            label = "Today" if d == today else "Yesterday" if d == today - timedelta(days=1) else dt.strftime("%a %d %b")
            day = days.setdefault(d.isoformat(), {"day": label, "items": []})
            detail = ""
            if e.event == "EMERGENCY_GRANTED":
                detail = e.details.get("reason", "")
            elif e.event == "SHUTDOWN_COMPLETED" and "dry" in e.message.lower():
                detail = "Practice: the PC stayed on."
            elif e.event == "SHUTDOWN_FAILED":
                detail = e.message.split(":", 1)[-1].strip()
            day["items"].append({
                "time": dt.strftime("%H:%M"),
                "name": EVENT_NAMES.get(e.event, e.event.replace("_", " ").capitalize()),
                "detail": detail,
            })
        return [days[k] for k in sorted(days, reverse=True)]

    def export_history(self) -> Dict[str, Any]:
        docs = Path(os.environ.get("USERPROFILE", Path.home())) / "Documents"
        name = f"shutcap-history-{self._core.clock.now():%Y-%m-%d}.txt"
        result = self._ui.main.create_file_dialog(
            webview.FileDialog.SAVE, directory=str(docs if docs.exists() else Path.home()),
            save_filename=name, file_types=("Text files (*.txt)", "All files (*.*)"),
        )
        if not result:
            return {"ok": None}
        path = result[0] if isinstance(result, (list, tuple)) else result
        try:
            with open(path, "w", encoding="utf-8") as f:
                for entry in self._core.audit.get_entries():
                    f.write(entry.to_line() + "\n")
            return {"ok": True, "path": str(path)}
        except OSError as e:
            logging.error(f"History export failed: {e}")
            return {"ok": False}

    def reveal(self, path: str) -> None:
        if path and Path(path).exists():
            subprocess.Popen(["explorer", "/select,", str(Path(path))])

    def clear_history(self) -> None:
        self._core.audit.clear()

    def activate(self, key: str) -> Dict[str, Any]:
        """Turns Locked mode on: one UAC prompt, then the service takes over this app."""
        exe = service_exe()
        if exe is None:
            return {"ok": False, "message": "Install ShutCap from the website to use Locked mode."}
        key = (key or "").strip()
        if not key or '"' in key:
            return {"ok": False, "message": "Enter your licence key."}
        tampered = {"ok": False, "message": "ShutCap's files changed. Install ShutCap again, then try again."}
        try:  # the signed list of files; the service hash in it is what the first stage checks
            files = manifest.load(exe.parent, required=(APP_EXE, SERVICE_EXE))
        except manifest.ManifestError as e:
            logging.error(f"Activation refused: {e}")
            return tampered
        data = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "ShutCap"
        result = data / "activation.json"
        result.unlink(missing_ok=True)
        params = " ".join(["activate", "--key", quote(key), "--from", quote(str(exe.parent)),
                           "--data", quote(str(data)), "--result", quote(str(result))])
        try:
            script = first_stage_script(str(exe.parent), files[SERVICE_EXE], params, SERVICE_EXE)
            code = run_elevated(system_powershell(), powershell_args(script), cwd=system_dir())
        except OSError as e:
            logging.error(f"Activation could not start: {e}")
            return {"ok": False, "message": "Windows could not start the setup. Try again."}
        if code is None:
            return {"ok": False, "message": "Click Yes when Windows asks. ShutCap needs it once."}
        if code == STAGE_TAMPERED:
            logging.error("Activation refused: ShutCapService.exe does not match the manifest.")
            return tampered
        try:
            answer = json.loads(result.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            answer = {"ok": False, "message": "Something went wrong. Try again."}
        finally:
            result.unlink(missing_ok=True)
        if answer.get("ok"):
            threading.Timer(1.5, self._ui.restart, args=(None,)).start()
        return answer

    def request_unlock(self) -> Dict[str, Any]:
        core = self._core
        if not isinstance(core, RemoteCore):
            return {"ok": False}
        return {"ok": True, "due": _unlock_text(core.request_unlock())}

    def cancel_unlock(self) -> None:
        if isinstance(self._core, RemoteCore):
            self._core.cancel_unlock()

    def open_locked_page(self) -> None:
        webbrowser.open(UPSELL_URL)

    def check_updates(self) -> Dict[str, Any]:
        """The "Check now" button."""
        return self._ui.check_updates_now()

    def open_download(self) -> None:
        webbrowser.open(download_url(self._core.config.locked_mode))

    def test_warning(self) -> None:
        self._ui.alerts.warning_for("warning_1", test=True)

    def preview_curfew(self) -> None:
        self._ui.alerts.show_curfew(preview=True)

    def minimize(self) -> None:
        self._ui.main.minimize()

    def hide(self) -> None:
        self._ui.main.hide()


# --- Alert window ----------------------------------------------------------------------

class AlertApi:
    def __init__(self, ctl: "AlertController") -> None:
        self._ctl = ctl

    def alert(self) -> Optional[Dict[str, Any]]:
        return self._ctl.payload()

    def fit(self, height: int) -> None:
        self._ctl.fit(height)

    def dismiss(self) -> None:
        self._ctl.close()

    def accept(self) -> None:
        self._ctl.accept()

    def to_emergency(self) -> None:
        self._ctl.set_mode("emergency")

    def leave_emergency(self) -> None:
        self._ctl.set_mode(self._ctl.return_mode)

    def emergency(self, reason: str) -> None:
        self._ctl.emergency(reason)

    def retry_shutdown(self) -> None:
        self._ctl.retry_shutdown()

    def upsell_open(self) -> None:
        self._ctl.upsell_answer(True)

    def upsell_later(self) -> None:
        self._ctl.upsell_answer(False)


class AlertController:
    """Owns the single alert window and its mode."""

    WIDTH = {"warning": 340, "curfew": 400, "emergency": 400, "pill": 236, "failed": 360}
    PILL_HEIGHT = 64
    MARGIN = 16

    def __init__(self, core: Core) -> None:
        self.core = core
        self.window: Optional[webview.Window] = None
        self.mode: Optional[str] = None
        self.return_mode = "curfew"
        self.data: Dict[str, Any] = {}
        self.preview = False
        self._close_timer: Optional[threading.Timer] = None
        self._shown = False
        self._lock = threading.RLock()

    # -- geometry --
    def _anchor(self, mode: str) -> str:
        return "center" if mode in ("curfew", "emergency") else "top-right"

    def _place(self, width: int, height: int, mode: str) -> tuple[int, int]:
        left, top, right, bottom = _work_area()
        if self._anchor(mode) == "center":
            return int(left + (right - left - width) / 2), int(top + (bottom - top - height) / 2.6)
        return int(right - width - self.MARGIN), int(top + self.MARGIN)

    def fit(self, height: int) -> None:
        with self._lock:
            if not self.window or not self.mode:
                return
            w = self.WIDTH[self.mode]
            h = self.PILL_HEIGHT if self.mode == "pill" or height <= 0 else height
            x, y = self._place(w, h, self.mode)
            try:
                self.window.resize(w, h)
                self.window.move(x, y)
                if not self._shown:
                    self.window.show()
                    self._shown = True
            except Exception as e:
                logging.debug(f"Alert fit failed: {e}")

    # -- lifecycle --
    def _open(self, mode: str) -> None:
        with self._lock:
            self._cancel_timer()
            self.mode = mode
            if self.window is not None:
                return
            w = self.WIDTH[mode]
            h = self.PILL_HEIGHT if mode == "pill" else 180
            x, y = self._place(w, h, mode)
            self._shown = False
            self.window = webview.create_window(
                "ShutCap alert", url=str(WEB / "alert.html"), js_api=AlertApi(self),
                width=w, height=h, x=x, y=y, frameless=True, easy_drag=False, resizable=False,
                on_top=True, focus=mode != "warning", hidden=True, background_color=_bg_surface(),
            )
            win = self.window
            win.events.shown += lambda: _polish_window(win, tool_window=True)
            win.events.closed += lambda: self._on_closed(win)

    def _on_closed(self, win: webview.Window) -> None:
        with self._lock:
            if self.window is win:
                self.window = None
                self.mode = None

    def close(self) -> None:
        with self._lock:
            self._cancel_timer()
            win, self.window, self.mode = self.window, None, None
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass

    def _cancel_timer(self) -> None:
        if self._close_timer:
            self._close_timer.cancel()
            self._close_timer = None

    def set_mode(self, mode: str) -> None:
        with self._lock:
            if mode == "emergency" and self.mode != "emergency":
                self.return_mode = self.mode if self.mode in ("curfew", "pill") else "pill"
            self.mode = mode
            if self.window is not None and mode in ("curfew", "emergency"):
                try:
                    self.window.restore()
                except Exception:
                    pass

    def payload(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            if not self.mode:
                return None
            data = dict(self.data, mode=self.mode, preview=self.preview)
        core = self.core
        cfg = core.config
        data["shutdown_time"] = cfg.shutdown_time
        data["practice"] = cfg.dry_run
        data["min_reason"] = locked.MIN_EMERGENCY_REASON if cfg.locked_mode else 1
        data["pending_total"] = cfg.minutes_between("curfew", "shutdown") * 60
        if self.mode == "pill":
            if self.preview:
                data["pending_left"] = data["pending_total"]
            else:
                left = core.state_mgr.get_remaining_seconds_until_shutdown(core.clock.now())
                data["pending_left"] = left or 0
        return data

    # -- what the scheduler and UI ask for --
    def warning_for(self, key: str, test: bool = False) -> None:
        cfg = self.core.config
        mins = cfg.minutes_between(key, "curfew")
        unit = "minute" if mins == 1 else "minutes"
        level = "urgent" if key == "warning_2" else ""
        body = f"Curfew at {cfg.curfew_time}." if key == "warning_1" else "Save your work."
        self.show_warning(f"{mins} {unit} left", body, level=level, test=test)

    def show_warning(self, title: str, body: str, level: str = "", auto_close: int = 30, test: bool = False,
                     upsell: bool = False) -> bool:
        with self._lock:
            if self.mode in ("curfew", "emergency", "pill", "failed") and not self.preview:
                return False  # never cover a more important alert
            self.preview = False
            self.data = {"title": title, "body": body, "level": level, "auto_close": auto_close, "test": test,
                         "upsell": upsell}
            self._open("warning")
            self._close_timer = threading.Timer(auto_close, self._auto_close)
            self._close_timer.daemon = True
            self._close_timer.start()
            return True

    def show_upsell(self, title: str) -> bool:
        """The next-day Locked mode card: the warning card with two buttons."""
        return self.show_warning(title, "", upsell=True)

    def upsell_answer(self, keep_on: bool) -> None:
        upsell = self.core.upsell
        if upsell:
            if keep_on:
                webbrowser.open(UPSELL_URL)
            else:
                upsell.not_now()
        self.close()

    def _auto_close(self) -> None:
        with self._lock:
            if self.mode == "warning":
                self.close()

    def show_curfew(self, preview: bool = False) -> None:
        with self._lock:
            if not preview and self.mode in ("curfew", "emergency", "pill"):
                return
            self.preview = preview
            self.data = {}
            if self.window is not None:
                self.set_mode("curfew")
            else:
                self._open("curfew")

    def show_pill(self) -> None:
        with self._lock:
            if self.mode in ("pill", "curfew", "emergency") and not self.preview:
                return
            self.preview = False
            if self.window is not None:
                self.set_mode("pill")
            else:
                self._open("pill")

    def show_failed(self) -> None:
        with self._lock:
            self.preview = False
            if self.window is not None:
                self.set_mode("failed")
            else:
                self._open("failed")

    def accept(self) -> None:
        if self.preview:
            self.set_mode("pill")
            threading.Timer(4.0, self._end_preview).start()
            return
        with self.core.lock:
            self.core.scheduler.user_accepts_curfew()
        self.set_mode("pill")

    def _end_preview(self) -> None:
        with self._lock:
            if self.preview:
                self.close()
                self.preview = False

    def emergency(self, reason: str) -> None:
        if not reason.strip():
            return
        if not self.preview:
            with self.core.lock:
                if not self.core.scheduler.user_declares_emergency(reason.strip()):
                    return  # Locked mode: the reason is too short
        self.preview = False
        self.close()

    def retry_shutdown(self) -> None:
        with self.core.lock:
            ok = self.core.retry_shutdown()
        if ok:
            self.close()

    def sync(self, status: CurfewStatus) -> None:
        """Called every tick: keep the countdown pill in step with tonight's state."""
        with self._lock:
            if self.preview:
                return
            if status == CurfewStatus.SHUTDOWN_PENDING:
                if self.mode is None or self.mode == "warning":
                    if self.mode == "warning":
                        self.close()
                    self._open("pill")
            elif self.mode in ("pill", "curfew", "emergency"):
                self.close()


# --- The UI as a whole -----------------------------------------------------------------

class WebUI:
    def __init__(self, core: Core, start_hidden: bool, on_quit: Callable[[], None]) -> None:
        self.core = core
        self.on_quit = on_quit
        self.open_view: Optional[str] = None
        self.alerts = AlertController(core)
        self._running = True
        self._last_loop: Optional[datetime] = None
        self._active_since: Optional[datetime] = None
        self.restart_requested = False
        # The daily check runs in the free app and in Locked mode (the window asks, never the service).
        self.updates: Optional[UpdateChecker] = None
        if not core.simulated:
            self.updates = UpdateChecker()
        # Locked mode: hands newer signed files to the service, and notices when it was updated.
        self.service_update: Optional[ServiceUpdate] = None
        if isinstance(core, RemoteCore):
            frozen = getattr(sys, "frozen", False)
            self.service_update = ServiceUpdate(Path(sys.executable).parent if frozen else None)
        self._started: Optional[datetime] = None
        self._update_busy = threading.Lock()
        hidden = start_hidden and core.config.setup_complete
        self.main = webview.create_window(
            "ShutCap", url=str(WEB / "app.html"), js_api=AppApi(self),
            width=400, height=580, frameless=True, easy_drag=False, resizable=False,
            hidden=hidden, background_color=_bg(),
        )
        self.main.events.shown += lambda: _polish_window(self.main)
        self.main.events.closing += self._on_closing
        self._wire_scheduler()

    def _on_closing(self) -> bool:
        # Alt+F4 hides to the tray, like the close button. Quit is in the tray menu.
        if self._running:
            self.main.hide()
            return False
        return True

    def _wire_scheduler(self) -> None:
        s, core = self.core.scheduler, self.core

        def notify(title: str, message: str, sound: str, priority: str, tags: str) -> None:
            if core.notifications:
                core.notifications.notify(title, message, sound_type=sound, push_priority=priority,
                                          push_tags=tags, toast=False)

        def warning(key: str) -> None:
            mins = core.config.minutes_between(key, "curfew")
            notify(f"ShutCap: {mins} minutes left", f"Curfew at {core.config.curfew_time}.",
                   "warning" if key == "warning_1" else "urgent", "default" if key == "warning_1" else "high", "clock")
            self.alerts.warning_for(key)

        def curfew() -> None:
            notify("ShutCap: curfew", f"The PC turns off at {core.config.shutdown_time}.", "urgent", "urgent", "stop_sign")
            self.alerts.show_curfew()

        def reminder(key: str) -> None:
            # The countdown pill already shows the time. Reminders only play a sound and push.
            mins = core.config.minutes_between(key, "shutdown")
            notify(f"ShutCap: off in {mins} min", "Save your work.", "urgent", "high", "hourglass")

        def executed(success: bool, msg: str) -> None:
            if success:
                notify("ShutCap: turning off", "Windows is turning off the PC.", "urgent", "max", "zzz")
                self.alerts.close()
            else:
                notify("ShutCap: the PC did not turn off", msg, "urgent", "max", "warning")
                self.alerts.show_failed()

        s.on_warning_1 = lambda: warning("warning_1")
        s.on_warning_2 = lambda: warning("warning_2")
        s.on_curfew_start = curfew
        s.on_grace_reminder_1 = lambda: reminder("reminder_1")
        s.on_grace_reminder_2 = lambda: reminder("reminder_2")
        s.on_final_warning = lambda: reminder("final_warning")
        s.on_shutdown_executed = executed

    # -- tray / single-instance hooks (any thread) --
    def show_main(self, view: Optional[str] = None) -> None:
        self.open_view = view
        try:
            self.main.show()
            self.main.restore()
        except Exception:
            pass

    def quit(self) -> None:
        self._running = False
        self.alerts.close()
        try:
            self.main.destroy()
        except Exception:
            pass

    # -- loop --
    def _maybe_upsell(self, now: datetime) -> None:
        """Free app: the next-day Locked mode card, once the user has settled in."""
        core = self.core
        if self._last_loop is None or self._active_since is None or now - self._last_loop > timedelta(seconds=60):
            self._active_since = now  # first loop, or the PC just woke up
        self._last_loop = now
        up = core.upsell
        if not up or core.config.locked_mode or not core.config.setup_complete:
            return
        if up.due(now, self._active_since, core.scheduler.is_in_window(now)) and _idle_seconds() < 60:
            if self.alerts.show_upsell(up.title()):
                up.shown(now)

    # -- updates (free app) --
    def update_state(self) -> Dict[str, Any]:
        up, core = self.updates, self.core
        out: Dict[str, Any] = {"supported": up is not None, "available": up.available() if up else None,
                               "locked": bool(core.config.locked_mode), "service": None}
        if self.service_update and isinstance(core, RemoteCore):
            info = self.service_update.info(core.service_version, core.service_update)
            if info.get("applies_after"):
                try:
                    info["applies_after"] = datetime.fromisoformat(info["applies_after"]).strftime("%a %H:%M")
                except (TypeError, ValueError):
                    info["applies_after"] = None
            out["service"] = info
        return out

    def _run_update_check(self, now: datetime) -> Optional[str]:
        """One check, never two at once. Returns the newer version or None; raises on failure."""
        if not self.updates or not self._update_busy.acquire(blocking=False):
            return self.updates.available() if self.updates else None
        try:
            return self.updates.check(now)
        finally:
            self._update_busy.release()

    def check_updates_now(self) -> Dict[str, Any]:
        if not self.updates:
            return {"ok": False}
        try:
            return {"ok": True, "available": self._run_update_check(self.core.clock.now())}
        except Exception:
            return {"ok": False}

    def _maybe_check_updates(self, now: datetime) -> None:
        """One time each day, in the background. A newer version gets one Windows notification,
        never during the night window."""
        up, core = self.updates, self.core
        if not up or not core.config.check_updates or not core.config.setup_complete:
            return
        if self._started is None:
            self._started = now
        if up.due(now, self._started) and not self._update_busy.locked():
            def run() -> None:
                try:
                    self._run_update_check(now)
                except Exception:
                    pass  # logged by the checker; it tries again in an hour
            threading.Thread(target=run, daemon=True, name="shutcap-update").start()
        version = up.to_notify()
        if version and not core.scheduler.is_in_window(now):
            up.notified(version)
            if core.notifications:
                where = ("Download it from your Gumroad library." if core.config.locked_mode
                         else "Open ShutCap. Then open Settings to download it.")
                core.notifications.send_toast(f"ShutCap {version} is available", where)

    def _maybe_update_service(self) -> bool:
        """Locked mode: hand a newer signed build to the service. True when this window must
        restart, because the service was updated under it (its files on disk are new)."""
        su, core = self.service_update, self.core
        if not su or not isinstance(core, RemoteCore):
            return False
        version = core.service_version
        if su.should_restart(version):
            logging.info(f"The ShutCap service is now {version}. Restarting this window into it.")
            return True
        try:
            su.step(version, core.service_update, core.request_update)
        except RemoteError as e:
            logging.info(f"Update request failed: {e}")
        return False

    def _tick_loop(self) -> None:
        core = self.core
        lost_since: Optional[float] = None  # Locked mode: when the service stopped answering
        while self._running:
            try:
                # Locked mode: ask the service first, outside the lock, so a slow answer never
                # blocks the window's own calls. call() has a deadline and raises RemoteError.
                snap = core.scheduler.fetch() if isinstance(core, RemoteCore) else None
                with core.lock:
                    if core.config.setup_complete or core.simulated:
                        core.apply_due_changes()
                        if snap is None:
                            core.scheduler.tick()
                        else:
                            core.scheduler.tick(snap)
                    now = core.clock.now()
                    status = core.scheduler.tonight_status(now)
                lost_since = None
                self.alerts.sync(status)
                self._maybe_upsell(now)
                self._maybe_check_updates(now)
                if self._maybe_update_service():
                    self.restart(None)
                    return
            except RemoteError as e:
                if lost_since is None:
                    lost_since = time.monotonic()
                    logging.warning(f"No answer from the ShutCap service: {e}")
                if time.monotonic() - lost_since >= SERVICE_GONE_AFTER:
                    # The service is gone for good (Locked mode turned off): start again as the free app.
                    logging.info("The ShutCap service is gone. Restarting as the free app.")
                    enable_autostart()
                    self.restart(None)
                    return
            except Exception as e:
                logging.error(f"Tick failed: {e}", exc_info=True)
            time.sleep(1.0)

    def restart(self, _unused: Any) -> None:
        """Closes this copy; main() then starts a fresh one."""
        self.restart_requested = True
        self.quit()

    def run(self) -> None:
        def started() -> None:
            threading.Thread(target=self._tick_loop, daemon=True, name="shutcap-tick").start()

        storage = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "ShutCap" / "webview"
        webview.start(started, gui="edgechromium", private_mode=True, storage_path=str(storage))
        self._running = False
        self.on_quit()

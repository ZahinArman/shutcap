"""
Locked mode client: the tray app as a window onto the ShutCap service.

In Locked mode the service (running as SYSTEM) owns the schedule, the state and the settings.
The tray app keeps a read-only mirror of them and sends every user action to the service
through a named pipe. The service checks every action against the Locked mode rules, so the
client cannot weaken anything: it can only do what the window can do.

Wire format, both ways: 4-byte little-endian length, then UTF-8 JSON.
Request {"op": name, ...args}. Reply {"ok": bool, ...} or {"ok": false, "error": text}.
One request per connection.
"""

from __future__ import annotations

import ctypes
import json
import msvcrt
import os
import struct
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from shutcap.config import Config, ConfigManager
from shutcap.core import Core
from shutcap.logger import AuditEntry, AuditLogger
from shutcap.scheduler import Scheduler
from shutcap.shutdown import ShutdownManager
from shutcap.state import SessionRecord, StateManager
from shutcap.time_provider import RealTimeProvider, TimeProvider

PIPE_NAME = r"\\.\pipe\ShutCapService"
MAX_MESSAGE = 4 * 1024 * 1024


class RemoteError(RuntimeError):
    """The service did not answer, or refused the request."""


# --- Wire -------------------------------------------------------------------------------

def encode(message: Dict[str, Any]) -> bytes:
    body = json.dumps(message).encode("utf-8")
    return struct.pack("<I", len(body)) + body


def read_message(read: Callable[[int], bytes]) -> Dict[str, Any]:
    """Reads one framed message with `read(n)`, which returns up to n bytes."""
    def exactly(n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = read(n - len(buf))
            if not chunk:
                raise RemoteError("Connection closed.")
            buf += chunk
        return buf

    (size,) = struct.unpack("<I", exactly(4))
    if size > MAX_MESSAGE:
        raise RemoteError("Message too large.")
    return json.loads(exactly(size).decode("utf-8"))


# Exactly the rights the pipe grants users: read, plus write *data*. Plain GENERIC_WRITE would
# also ask for "create pipe instance", which the pipe refuses so nothing can pose as the service.
_ACCESS = 0x80000000 | 0x0002  # GENERIC_READ | FILE_WRITE_DATA
_OPEN_EXISTING = 3
_INVALID = ctypes.c_void_p(-1).value


def _open_once(pipe: str):
    k32 = ctypes.windll.kernel32
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                                ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    handle = k32.CreateFileW(pipe, _ACCESS, 0, None, _OPEN_EXISTING, 0, None)
    if handle in (None, _INVALID):
        err = ctypes.GetLastError()
        raise OSError(err, ctypes.FormatError(err))
    fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
    return os.fdopen(fd, "r+b", buffering=0)


def _open(pipe: str, wait: float):
    """Opens the pipe. Between two clients the server needs a moment for a new instance."""
    deadline = time.monotonic() + wait
    while True:
        try:
            return _open_once(pipe)
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def call(op: str, pipe: str = PIPE_NAME, wait: float = 2.0, **args: Any) -> Dict[str, Any]:
    """Sends one request to the service and returns its reply."""
    try:
        with _open(pipe, wait) as f:
            f.write(encode({"op": op, **args}))
            reply = read_message(f.read)
    except OSError as e:
        raise RemoteError(f"The ShutCap service is not available ({e}).") from e
    if not reply.get("ok", False) and "error" in reply:
        raise RemoteError(reply["error"])
    return reply


def service_running(pipe: str = PIPE_NAME) -> bool:
    try:
        return bool(call("ping", pipe=pipe, wait=0.3).get("ok"))
    except RemoteError:
        return False


# --- Mirror -----------------------------------------------------------------------------

class _MemoryConfig(ConfigManager):
    """Holds the service's settings in memory. Saving goes to the service, not to disk."""

    def __init__(self, send: Callable[[Config], None]) -> None:
        self._send = send
        self.config_path = Path(tempfile.gettempdir()) / "shutcap-remote-config.json"
        self.config = Config()

    def load(self) -> Config:
        return self.config

    def save(self, config: Optional[Config] = None) -> None:
        if config is not None:
            self._send(config)


class _MirrorState(StateManager):
    """Tonight's record as the service last reported it. Never written locally."""

    def __init__(self) -> None:
        self.state_file = Path(tempfile.gettempdir()) / "shutcap-remote-state.json"
        self.record = None

    def _save(self) -> None:
        pass


class _RemoteAudit(AuditLogger):
    def __init__(self, pipe: str) -> None:
        self._pipe = pipe

    def log(self, event: str, message: str, details: Optional[Dict[str, Any]] = None,
            dt: Optional[datetime] = None) -> AuditEntry:
        return AuditEntry((dt or datetime.now().astimezone()).isoformat(), event, message, details or {})

    def get_entries(self) -> List[AuditEntry]:
        entries = call("history", pipe=self._pipe).get("entries", [])
        return [AuditEntry(**e) for e in entries]

    def clear(self) -> None:
        call("clear_history", pipe=self._pipe)


class _ServiceClock(TimeProvider):
    """The service's clock (it ignores manual clock changes at night), followed locally."""

    def __init__(self) -> None:
        self.offset = timedelta(0)
        self._real = RealTimeProvider()

    def now(self) -> datetime:
        return self._real.now() + self.offset

    def sleep(self, seconds: float) -> None:
        self._real.sleep(seconds)


class RemoteScheduler(Scheduler):
    """
    The UI's scheduler in Locked mode. tick() pulls the service's state and replays its
    events (warnings, curfew, reminders, shutdown) to the UI callbacks. User actions go to
    the service.
    """

    def __init__(self, core: "RemoteCore") -> None:
        super().__init__(core.config, core.state_mgr, core.clock, core.audit,
                         ShutdownManager(dry_run=True), detect_resume=False)
        self._core = core
        self._seq: Optional[int] = None

    def tick(self) -> None:
        snap = call("snapshot", pipe=self._core.pipe, since=self._seq if self._seq is not None else -1)
        self._core.load_snapshot(snap)
        first = self._seq is None
        self._seq = snap.get("seq", self._seq)
        if first:
            return  # never replay events from before the window opened
        for ev in snap.get("events", []):
            self._dispatch(ev.get("name", ""), ev.get("args", []))

    def _dispatch(self, name: str, args: list) -> None:
        if name == "shutdown_executed":
            if self.on_shutdown_executed:
                self.on_shutdown_executed(*args)
            return
        cb = getattr(self, f"on_{name}", None)
        if callable(cb):
            cb()

    # User actions: the service decides.
    def user_accepts_curfew(self) -> None:
        call("accept", pipe=self._core.pipe)

    def user_declares_emergency(self, reason: str) -> bool:
        ok = bool(call("emergency", pipe=self._core.pipe, reason=reason).get("granted"))
        self._core.refresh()
        return ok

    def cancel_pending_shutdown(self, reason: str = "User manual abort") -> bool:
        return False  # Locked mode has no no-reason cancel

    def rearm_curfew(self) -> None:
        call("rearm", pipe=self._core.pipe)
        self._core.refresh()


class RemoteCore(Core):
    """Core for the tray app when the ShutCap service runs the show."""

    def __init__(self, pipe: str = PIPE_NAME, notifications=None) -> None:
        self.pipe = pipe
        self.clock = _ServiceClock()
        self.config_mgr = _MemoryConfig(self._send_config)
        self.state_mgr = _MirrorState()
        self.audit = _RemoteAudit(pipe)
        self.notifications = notifications
        self.simulated = False
        self.upsell = None
        self.lock = threading.RLock()
        self.unlock_due: Optional[str] = None
        self._last_parked = False
        self.scheduler = RemoteScheduler(self)
        self.refresh()

    def refresh(self) -> None:
        self.load_snapshot(call("snapshot", pipe=self.pipe, since=-1))

    def load_snapshot(self, snap: Dict[str, Any]) -> None:
        cfg = Config.from_dict(snap["config"])
        self.config_mgr.config = cfg
        self.scheduler.config = cfg
        rec = snap.get("record")
        self.state_mgr.record = SessionRecord.from_dict(rec) if rec else None
        self.clock.offset = datetime.fromisoformat(snap["now"]) - self.clock._real.now()
        self.unlock_due = snap.get("unlock_due")
        if self.notifications:
            self.notifications.update_config(cfg)

    def _send_config(self, config: Config) -> None:
        self._last_parked = bool(call("save_config", pipe=self.pipe, config=config.to_dict()).get("parked"))

    def apply_config(self, new_config: Config, user_change: bool = True) -> bool:
        self._last_parked = False
        self.config_mgr.save(new_config)
        self.refresh()
        return self._last_parked

    def apply_due_changes(self) -> None:
        pass  # the service applies them

    def record_dodge(self, kind: str) -> None:
        pass  # Locked mode has no upsell

    def retry_shutdown(self) -> bool:
        return bool(call("retry_shutdown", pipe=self.pipe).get("done"))

    def request_unlock(self) -> Optional[str]:
        self.unlock_due = call("request_unlock", pipe=self.pipe).get("due")
        return self.unlock_due

    def cancel_unlock(self) -> None:
        call("cancel_unlock", pipe=self.pipe)
        self.unlock_due = None

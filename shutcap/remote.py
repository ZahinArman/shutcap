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
    try:
        message = json.loads(exactly(size).decode("utf-8"))
    except ValueError as e:  # bad UTF-8 or bad JSON
        raise RemoteError(f"Bad message ({e}).") from e
    if not isinstance(message, dict):
        raise RemoteError("Bad message (not an object).")
    return message


# Exactly the rights the pipe grants users: read, plus write *data*. Plain GENERIC_WRITE would
# also ask for "create pipe instance", which the pipe refuses so nothing can pose as the service.
_ACCESS = 0x80000000 | 0x0002  # GENERIC_READ | FILE_WRITE_DATA
_OPEN_EXISTING = 3
_FILE_FLAG_OVERLAPPED = 0x40000000
_INVALID = ctypes.c_void_p(-1).value
_ERROR_FILE_NOT_FOUND = 2
_ERROR_BROKEN_PIPE = 109
_ERROR_PIPE_BUSY = 231
_ERROR_MORE_DATA = 234
_ERROR_IO_PENDING = 997
_WAIT_OBJECT_0 = 0

CALL_TIMEOUT = 5.0  # seconds for one whole request: open, write, read the reply


class _OVERLAPPED(ctypes.Structure):
    _fields_ = [("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p),
                ("Offset", ctypes.c_uint32), ("OffsetHigh", ctypes.c_uint32),
                ("hEvent", ctypes.c_void_p)]


def _k32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                                ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    k32.CreateEventW.restype = ctypes.c_void_p
    k32.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p]
    for name in ("ReadFile", "WriteFile"):
        fn = getattr(k32, name)
        fn.restype = ctypes.c_int
        fn.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
                       ctypes.POINTER(_OVERLAPPED)]
    k32.GetOverlappedResult.restype = ctypes.c_int
    k32.GetOverlappedResult.argtypes = [ctypes.c_void_p, ctypes.POINTER(_OVERLAPPED),
                                        ctypes.POINTER(ctypes.c_uint32), ctypes.c_int]
    k32.WaitForSingleObject.restype = ctypes.c_uint32
    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.CancelIoEx.restype = ctypes.c_int
    k32.CancelIoEx.argtypes = [ctypes.c_void_p, ctypes.POINTER(_OVERLAPPED)]
    k32.CloseHandle.restype = ctypes.c_int
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    return k32


def _last_error() -> OSError:
    err = ctypes.get_last_error()
    return OSError(err, ctypes.FormatError(err))


class _Pipe:
    """
    One client end of the pipe, opened for overlapped I/O, so every read and write has a
    deadline: a service that accepts the connection but never answers cannot hang the caller.
    """

    def __init__(self, pipe: str, deadline: float) -> None:
        self._k32 = _k32()
        self._deadline = deadline
        handle = self._k32.CreateFileW(pipe, _ACCESS, 0, None, _OPEN_EXISTING, _FILE_FLAG_OVERLAPPED, None)
        if handle in (None, _INVALID):
            raise _last_error()
        self._handle = handle
        self._event = self._k32.CreateEventW(None, True, False, None)
        if not self._event:
            err = _last_error()
            self._k32.CloseHandle(handle)
            raise err

    def close(self) -> None:
        self._k32.CloseHandle(self._event)
        self._k32.CloseHandle(self._handle)

    def __enter__(self) -> "_Pipe":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _io(self, fn, buf, n: int) -> int:
        """Runs one ReadFile/WriteFile and waits for it until the deadline. Returns the byte count."""
        ov = _OVERLAPPED()
        ov.hEvent = self._event
        done = ctypes.c_uint32(0)
        if not fn(self._handle, buf, n, None, ctypes.byref(ov)):
            err = ctypes.get_last_error()
            if err == _ERROR_BROKEN_PIPE:
                return 0
            if err not in (_ERROR_IO_PENDING, _ERROR_MORE_DATA):
                raise OSError(err, ctypes.FormatError(err))
            ms = max(0, int((self._deadline - time.monotonic()) * 1000))
            if self._k32.WaitForSingleObject(self._event, ms) != _WAIT_OBJECT_0:
                self._k32.CancelIoEx(self._handle, ctypes.byref(ov))
                # Wait for the cancel to finish: the kernel must stop using `ov` and `buf`.
                self._k32.GetOverlappedResult(self._handle, ctypes.byref(ov), ctypes.byref(done), True)
                raise TimeoutError("The ShutCap service did not answer in time.")
        if not self._k32.GetOverlappedResult(self._handle, ctypes.byref(ov), ctypes.byref(done), False):
            err = ctypes.get_last_error()
            if err == _ERROR_BROKEN_PIPE:
                return 0
            if err != _ERROR_MORE_DATA:
                raise OSError(err, ctypes.FormatError(err))
        return done.value

    def read(self, n: int) -> bytes:
        buf = ctypes.create_string_buffer(n)
        got = self._io(self._k32.ReadFile, buf, n)
        return buf.raw[:got]

    def write(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            buf = ctypes.create_string_buffer(bytes(view), len(view))
            sent = self._io(self._k32.WriteFile, buf, len(view))
            if sent <= 0:
                raise OSError(_ERROR_BROKEN_PIPE, "The pipe was closed.")
            view = view[sent:]


def _open(pipe: str, wait: float, deadline: float, busy_wait: float = 0.0) -> _Pipe:
    """
    Opens the pipe. Between two clients the server needs a moment for a new instance.
    `wait` is how long to retry when the pipe does not exist; `busy_wait` (if longer) is how
    long to retry while it exists but all instances are busy.
    """
    start = time.monotonic()
    while True:
        try:
            return _Pipe(pipe, deadline)
        except OSError as e:
            limit = max(wait, busy_wait) if e.errno == _ERROR_PIPE_BUSY else wait
            now = time.monotonic()
            if now - start >= limit or now >= deadline:
                raise
            time.sleep(0.02)


def call(op: str, pipe: str = PIPE_NAME, wait: float = 2.0, timeout: float = CALL_TIMEOUT,
         busy_wait: float = 0.0, **args: Any) -> Dict[str, Any]:
    """Sends one request to the service and returns its reply. Gives up after `timeout` seconds."""
    deadline = time.monotonic() + timeout
    try:
        with _open(pipe, wait, deadline, busy_wait) as f:
            f.write(encode({"op": op, **args}))
            reply = read_message(f.read)
    except OSError as e:  # includes TimeoutError
        raise RemoteError(f"The ShutCap service is not available ({e}).") from e
    if not reply.get("ok", False) and "error" in reply:
        raise RemoteError(str(reply["error"]))
    return reply


def service_running(pipe: str = PIPE_NAME) -> bool:
    """
    True if the service answers a ping. A missing pipe means no service, so that answer is
    quick; a busy pipe means the service is there and serving others, so wait longer for it.
    """
    try:
        return bool(call("ping", pipe=pipe, wait=0.3, busy_wait=5.0, timeout=8.0).get("ok"))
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

    def fetch(self) -> Dict[str, Any]:
        """Asks the service for its state. Call it without holding core.lock: it waits on the pipe."""
        return call("snapshot", pipe=self._core.pipe, since=self._seq if self._seq is not None else -1)

    def tick(self, snap: Optional[Dict[str, Any]] = None) -> None:
        if snap is None:
            snap = self.fetch()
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
        self.service_version: Optional[str] = None   # from the snapshot (3.1+) or a ping (3.0)
        self.service_update: Optional[Dict[str, Any]] = None  # the service's update state (3.1+)
        self._last_parked = False
        self.scheduler = RemoteScheduler(self)
        self.refresh()

    def refresh(self) -> None:
        self.load_snapshot(call("snapshot", pipe=self.pipe, since=-1))

    def load_snapshot(self, snap: Dict[str, Any]) -> None:
        try:  # parse everything before changing anything
            cfg = Config.from_dict(snap["config"])
            rec = snap.get("record")
            record = SessionRecord.from_dict(rec) if rec else None
            offset = datetime.fromisoformat(snap["now"]) - self.clock._real.now()
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            raise RemoteError(f"Bad snapshot from the service ({e!r}).") from e
        self.config_mgr.config = cfg
        self.scheduler.config = cfg
        self.state_mgr.record = record
        self.clock.offset = offset
        self.unlock_due = snap.get("unlock_due")
        update = snap.get("update")
        self.service_update = update if isinstance(update, dict) else None
        version = snap.get("version")
        if isinstance(version, str):
            self.service_version = version
        elif self.service_version is None:  # a 3.0 service: its snapshot has no version
            try:
                self.service_version = str(call("ping", pipe=self.pipe).get("version") or "") or None
            except RemoteError:
                pass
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

    def request_update(self, folder: str) -> Optional[Dict[str, Any]]:
        """
        Asks the service to update itself from the signed files in `folder`. Returns its update
        state, or None if this service cannot update itself (3.0 answers "Unknown request").
        """
        try:
            reply = call("update", pipe=self.pipe, **{"from": folder})
        except RemoteError as e:
            if "Unknown request" in str(e):
                return None
            raise
        update = reply.get("update")
        self.service_update = update if isinstance(update, dict) else None
        return self.service_update

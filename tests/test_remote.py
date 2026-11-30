"""
Locked mode client (remote.py): a silent or broken service must never hang the tray app.
A fake service on a private pipe (plain kernel32, no pywin32) plays each bad behaviour.
"""

from __future__ import annotations

import ctypes
import json
import struct
import threading
import time
import unittest
import uuid

from shutcap import remote
from shutcap.remote import RemoteError, call

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.CreateNamedPipeW.restype = ctypes.c_void_p
k32.CreateNamedPipeW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
                                 ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
k32.ConnectNamedPipe.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
k32.DisconnectNamedPipe.argtypes = [ctypes.c_void_p]
k32.ReadFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
                         ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
k32.WriteFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
                          ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
k32.CloseHandle.argtypes = [ctypes.c_void_p]
k32.FlushFileBuffers.argtypes = [ctypes.c_void_p]


def _pipe_name() -> str:
    return "\\\\.\\pipe\\shutcap-test-" + uuid.uuid4().hex


class FakeService:
    """One-instance pipe server. `behave(handle)` handles each connection."""

    def __init__(self, behave, connections: int = 1) -> None:
        self.name = _pipe_name()
        self.behave = behave
        self.release = threading.Event()  # lets a stuck connection go at the end of the test
        self._first = self._create()
        self._thread = threading.Thread(target=self._run, args=(connections,), daemon=True)
        self._thread.start()

    def _create(self):
        h = k32.CreateNamedPipeW(self.name, 3, 0, 1, 65536, 65536, 0, None)  # duplex, byte, wait, 1 instance
        assert h not in (None, ctypes.c_void_p(-1).value), ctypes.get_last_error()
        return h

    def _run(self, connections: int) -> None:
        h = self._first
        for i in range(connections):
            if i:
                h = self._create()
            k32.ConnectNamedPipe(h, None)
            try:
                self.behave(h, self)
            finally:
                k32.DisconnectNamedPipe(h)
                k32.CloseHandle(h)

    def stop(self) -> None:
        self.release.set()
        self._thread.join(5)


def read_request(h) -> dict:
    def exactly(n: int) -> bytes:
        buf = ctypes.create_string_buffer(n)
        got = ctypes.c_uint32(0)
        k32.ReadFile(h, buf, n, ctypes.byref(got), None)
        return buf.raw[:got.value]
    (size,) = struct.unpack("<I", exactly(4))
    return json.loads(exactly(size))


def send_raw(h, body: bytes) -> None:
    data = struct.pack("<I", len(body)) + body
    k32.WriteFile(h, data, len(data), ctypes.byref(ctypes.c_uint32(0)), None)
    k32.FlushFileBuffers(h)  # as the real server does: disconnecting drops unread data


def silent(h, svc) -> None:
    read_request(h)
    svc.release.wait(10)  # accepted, read, never answers


def answers(body: bytes):
    def behave(h, svc) -> None:
        read_request(h)
        send_raw(h, body)
    return behave


class TestCallDeadline(unittest.TestCase):
    def test_silent_service_times_out(self) -> None:
        svc = FakeService(silent)
        try:
            start = time.monotonic()
            with self.assertRaises(RemoteError):
                call("snapshot", pipe=svc.name, timeout=0.5)
            self.assertLess(time.monotonic() - start, 3.0)
        finally:
            svc.stop()

    def test_good_reply(self) -> None:
        svc = FakeService(answers(b'{"ok": true, "x": 1}'))
        try:
            self.assertEqual(call("ping", pipe=svc.name)["x"], 1)
        finally:
            svc.stop()

    def test_bad_json_is_remote_error(self) -> None:
        svc = FakeService(answers(b"{not json"))
        try:
            with self.assertRaises(RemoteError):
                call("ping", pipe=svc.name, timeout=2)
        finally:
            svc.stop()

    def test_non_object_reply_is_remote_error(self) -> None:
        for body in (b"[1, 2]", b'"ok"', b"\xff\xfe"):
            svc = FakeService(answers(body))
            try:
                with self.assertRaises(RemoteError, msg=body):
                    call("ping", pipe=svc.name, timeout=2)
            finally:
                svc.stop()

    def test_no_pipe_is_quick(self) -> None:
        start = time.monotonic()
        self.assertFalse(remote.service_running(pipe=_pipe_name()))
        self.assertLess(time.monotonic() - start, 2.0)


class TestBusyPipe(unittest.TestCase):
    """All instances busy means the service is there: wait for it, do not call it gone."""

    def setUp(self) -> None:
        def first_holds_then_answers(h, svc) -> None:
            if not svc.held:
                svc.held = True
                svc.release.wait(10)  # keeps the only instance busy until the test lets go
            else:
                read_request(h)
                send_raw(h, b'{"ok": true}')
        self.svc = FakeService(first_holds_then_answers, connections=2)
        self.svc.held = False
        self.holder = remote._Pipe(self.svc.name, time.monotonic() + 10)
        time.sleep(0.1)

    def tearDown(self) -> None:
        self.holder.close()
        self.svc.stop()

    def test_busy_without_busy_wait_fails_fast(self) -> None:
        with self.assertRaises(RemoteError):
            call("ping", pipe=self.svc.name, wait=0.1, timeout=2)

    def test_busy_wait_rides_out_a_busy_pipe(self) -> None:
        threading.Timer(0.6, self.svc.release.set).start()
        start = time.monotonic()
        self.assertTrue(call("ping", pipe=self.svc.name, wait=0.1, busy_wait=5, timeout=8)["ok"])
        self.assertGreaterEqual(time.monotonic() - start, 0.5)


class TestBadSnapshot(unittest.TestCase):
    def test_bad_snapshot_is_remote_error(self) -> None:
        core = remote.RemoteCore.__new__(remote.RemoteCore)
        core.clock = remote._ServiceClock()
        for snap in ({}, {"config": {}, "now": "not a date"}, {"config": "x", "now": "2026-01-01T00:00:00"}):
            with self.assertRaises(RemoteError, msg=snap):
                core.load_snapshot(snap)


if __name__ == "__main__":
    unittest.main()

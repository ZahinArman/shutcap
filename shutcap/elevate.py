"""Runs a program with administrator rights (one UAC prompt) and waits for it."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from typing import Optional

SEE_MASK_NOCLOSEPROCESS = 0x00000040
SEE_MASK_NO_CONSOLE = 0x00008000
ERROR_CANCELLED = 1223
INFINITE = 0xFFFFFFFF


class SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("fMask", ctypes.c_ulong), ("hwnd", wintypes.HWND),
        ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
        ("lpIDList", ctypes.c_void_p), ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD), ("hIconOrMonitor", wintypes.HANDLE), ("hProcess", wintypes.HANDLE),
    ]


def run_elevated(exe: str, params: str) -> Optional[int]:
    """Exit code of the program, or None if the user said No to the UAC prompt."""
    info = SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NO_CONSOLE
    info.lpVerb, info.lpFile, info.lpParameters, info.nShow = "runas", exe, params, 0
    if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(info)):
        if ctypes.GetLastError() == ERROR_CANCELLED:
            return None
        raise OSError(ctypes.GetLastError(), "Could not start the program.")
    try:
        ctypes.windll.kernel32.WaitForSingleObject(info.hProcess, INFINITE)
        code = wintypes.DWORD()
        ctypes.windll.kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(code))
        return code.value
    finally:
        ctypes.windll.kernel32.CloseHandle(info.hProcess)


def quote(arg: str) -> str:
    """Quotes one argument (paths and licence keys: no quotes inside)."""
    if '"' in arg:
        raise ValueError("Argument contains a quote.")
    if arg.endswith("\\"):
        arg += "\\"  # a backslash before the closing quote must be doubled
    return f'"{arg}"'

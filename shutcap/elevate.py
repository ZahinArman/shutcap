"""Runs a program with administrator rights (one UAC prompt) and waits for it."""

from __future__ import annotations

import base64
import ctypes
import os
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


def run_elevated(exe: str, params: str, cwd: Optional[str] = None) -> Optional[int]:
    """Exit code of the program, or None if the user said No to the UAC prompt."""
    info = SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NO_CONSOLE
    info.lpVerb, info.lpFile, info.lpParameters, info.nShow = "runas", exe, params, 0
    info.lpDirectory = cwd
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


# --- Locked mode activation: the trusted first stage ------------------------------------
#
# The app folder (%LOCALAPPDATA%\Programs\ShutCap) is writable by the user, so a program
# there must not be the one Windows elevates: a planted DLL or a swapped exe would run as
# administrator. Instead, Windows' own PowerShell (System32) runs this short script with
# administrator rights. It uses .NET calls only, so nothing loads from the user's folders. It:
#   1. makes an admin-only staging folder in Program Files,
#   2. copies ShutCapService.exe there and checks its SHA-256 (from the signed manifest),
#   3. runs that copy, with TMP in the staging folder (the onefile exe unpacks there),
#   4. deletes the staging folder and returns the exit code.

STAGE_SDDL = "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;0x1200a9;;;BU)"  # admins all, users read
STAGE_TAMPERED = 90   # ShutCapService.exe does not match the manifest
STAGE_FAILED = 91     # the staging folder or the copy failed
STAGE_NO_ROOT = 92    # Program Files was not found

_STAGE_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$source = {source}
$expected = {expected}
$arguments = {arguments}
$root = {root}
if (-not $root) {{ exit {no_root} }}
$stage = [IO.Path]::Combine($root, 'ShutCap.staging-' + [Guid]::NewGuid().ToString('N'))
$code = {failed}
try {{
    $sec = [System.Security.AccessControl.DirectorySecurity]::new()
    $sec.SetSecurityDescriptorSddlForm({sddl})
    [void][IO.Directory]::CreateDirectory($stage, $sec)
    $exe = [IO.Path]::Combine($stage, {exe_name})
    [IO.File]::Copy([IO.Path]::Combine($source, {exe_name}), $exe)
    $sha = [System.Security.Cryptography.SHA256]::Create()
    $fs = [IO.File]::OpenRead($exe)
    try {{ $hash = [BitConverter]::ToString($sha.ComputeHash($fs)).Replace('-', '').ToLowerInvariant() }}
    finally {{ $fs.Dispose() }}
    if ($hash -cne $expected) {{
        $code = {tampered}
    }} else {{
        $tmp = [IO.Path]::Combine($stage, 'tmp')
        [void][IO.Directory]::CreateDirectory($tmp)
        $psi = [Diagnostics.ProcessStartInfo]::new($exe, $arguments)
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $psi.WorkingDirectory = $stage
        $psi.EnvironmentVariables['TMP'] = $tmp
        $psi.EnvironmentVariables['TEMP'] = $tmp
        $p = [Diagnostics.Process]::Start($psi)
        $p.WaitForExit()
        $code = $p.ExitCode
    }}
}} catch {{
    $code = {failed}
}} finally {{
    for ($i = 0; $i -lt 10 -and [IO.Directory]::Exists($stage); $i++) {{
        try {{ [IO.Directory]::Delete($stage, $true) }} catch {{ [Threading.Thread]::Sleep(500) }}
    }}
}}
exit $code
"""

_PROGRAM_FILES = ("[Microsoft.Win32.Registry]::GetValue("
                  "'HKEY_LOCAL_MACHINE\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion', 'ProgramFilesDir', $null)")


def ps_literal(text: str) -> str:
    """
    A PowerShell expression for `text`. Base64 inside, so no quote in a path (PowerShell also
    treats curly quotes as quotes) can end the string.
    """
    b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
    return f"[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{b64}'))"


def first_stage_script(source: str, service_sha256: str, arguments: str, exe_name: str,
                       root: Optional[str] = None, sddl: str = STAGE_SDDL) -> str:
    """
    The first-stage script. `root` is the staging parent (tests only): by default the script
    reads Program Files from HKLM, never from environment variables, which the user can set.
    """
    if len(service_sha256) != 64 or any(c not in "0123456789abcdef" for c in service_sha256):
        raise ValueError("Bad SHA-256.")
    return _STAGE_SCRIPT.format(
        source=ps_literal(source), expected=ps_literal(service_sha256), arguments=ps_literal(arguments),
        root=_PROGRAM_FILES if root is None else ps_literal(root), sddl=ps_literal(sddl),
        exe_name=ps_literal(exe_name), no_root=STAGE_NO_ROOT, failed=STAGE_FAILED, tampered=STAGE_TAMPERED)


def powershell_args(script: str) -> str:
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return f"-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -EncodedCommand {encoded}"


def system_dir() -> str:
    """System32, from Windows itself, not from %SystemRoot% (the user can set variables)."""
    buf = ctypes.create_unicode_buffer(260)
    n = ctypes.windll.kernel32.GetSystemDirectoryW(buf, len(buf))
    if not 0 < n < len(buf):
        raise OSError("System folder not found.")
    return buf.value


def system_powershell() -> str:
    return os.path.join(system_dir(), "WindowsPowerShell", "v1.0", "powershell.exe")

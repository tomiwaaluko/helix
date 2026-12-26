"""Process liveness with an identity, so a recycled pid is never mistaken for its old owner.

`probe_process` answers one question about one pid: is there no such process (`missing`),
is there one (`present`, with a start-time token that stays constant for that process), or
can we not tell (`unknown`). Callers treat `unknown` as "maybe alive".
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

MAX_PID = 0xFFFFFFFF  # a Windows DWORD; ctypes would otherwise wrap larger values onto a live pid
STILL_ACTIVE = 259
ERROR_INVALID_PARAMETER = 87


@dataclass(frozen=True)
class ProcState:
    state: str  # "missing" | "present" | "unknown"
    start: str | None = None


def _probe_windows(pid: int) -> ProcState:
    if sys.platform != "win32":  # pragma: no cover - only reachable on Windows
        return ProcState("unknown")
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetProcessTimes.argtypes = [wintypes.HANDLE, *[ctypes.POINTER(wintypes.FILETIME)] * 4]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        err = ctypes.get_last_error()
        return ProcState("missing") if err == ERROR_INVALID_PARAMETER else ProcState("unknown")
    try:
        code = wintypes.DWORD()
        if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return ProcState("unknown")
        if code.value != STILL_ACTIVE:
            return ProcState("missing")
        created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        ok = k32.GetProcessTimes(
            handle,
            ctypes.byref(created),
            ctypes.byref(exited),
            ctypes.byref(kernel),
            ctypes.byref(user),
        )
        if not ok:
            return ProcState("present")
        return ProcState("present", str((created.dwHighDateTime << 32) | created.dwLowDateTime))
    finally:
        k32.CloseHandle(handle)


def _start_posix(pid: int) -> tuple[str | None, bool]:
    """(start token, is_zombie). Linux reads /proc; elsewhere falls back to ps."""
    stat = Path(f"/proc/{pid}/stat")
    try:
        rest = stat.read_text().rsplit(")", 1)[1].split()
        return rest[19], rest[0] == "Z"
    except (OSError, IndexError):
        pass
    try:
        out = subprocess.run(
            ["ps", "-o", "stat=,lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
    except OSError:
        return None, False
    if not out:
        return None, False
    stat_field, _, lstart = out.partition(" ")
    return (lstart.strip() or None), stat_field.startswith("Z")


def _probe_posix(pid: int) -> ProcState:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return ProcState("missing")
    except PermissionError:
        pass
    except (OSError, OverflowError):
        return ProcState("unknown")
    start, zombie = _start_posix(pid)
    if zombie:
        return ProcState("missing")
    return ProcState("present", start)


def probe_process(pid: int, platform: str = sys.platform) -> ProcState:
    """Probe one pid. Anything that is not a plain int in 1..MAX_PID is `unknown` and is
    never handed to the OS (a pid above 2**32 would wrap to a different, live process)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or not 0 < pid <= MAX_PID:
        return ProcState("unknown")
    try:
        return _probe_windows(pid) if platform == "win32" else _probe_posix(pid)
    except (OSError, OverflowError):
        return ProcState("unknown")

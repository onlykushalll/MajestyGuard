"""Process identity = PID + creation time, so a recycled PID is never mistaken for the daemon.

A bare PID file is weak evidence in both directions:

* the daemon died and Windows handed its PID to an unrelated program -> "alive" is a false positive;
* the PID file is missing or unreadable -> "dead" is a false negative.

Protection decisions therefore use three answers instead of two (``LIVE`` / ``STALE`` / ``UNKNOWN``)
and anything that *removes* protection (clearing a LOCKED marker, giving up on a restart, treating
a lock as released) requires a positive ``STALE``. ``UNKNOWN`` always keeps the shield.

stdlib + ctypes only: the lightweight monitor imports this while parked and must stay tiny.
Every OS call is injectable so the logic is testable without Windows.
"""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
from typing import Callable, Optional

LIVE = "live"
STALE = "stale"
UNKNOWN = "unknown"

RECORD_NAME = "daemon.proc"

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_TERMINATE = 0x0001
_SYNCHRONIZE = 0x00100000
_ERROR_INVALID_PARAMETER = 87
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 258


def _wait_status(kernel32, handle) -> int:
    """Poll an existing process handle. A process may even exit with code 259."""
    from ctypes import wintypes

    wait = kernel32.WaitForSingleObject
    wait.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    wait.restype = wintypes.DWORD
    return wait(handle, 0)


def creation_time(pid: int) -> Optional[int]:
    """Creation time of ``pid`` as an opaque int (FILETIME on Windows, clock ticks on Linux).

    ``None`` when the process does not exist or cannot be queried. Never touches the process.
    """
    if not 0 < pid <= 0xFFFFFFFF:
        return None
    if hasattr(ctypes, "windll"):
        return _creation_time_windows(pid)
    return _creation_time_proc(pid)


def _creation_time_windows(pid: int) -> Optional[int]:
    from ctypes import wintypes

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        kernel32.GetProcessTimes.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE, False, int(pid))
        if not handle:
            return None
        try:
            if _wait_status(kernel32, handle) != _WAIT_TIMEOUT:
                return None
            created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
            if not kernel32.GetProcessTimes(
                handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user)
            ):
                return None
            return (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return None


def _creation_time_proc(pid: int) -> Optional[int]:
    try:
        text = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8", errors="replace")
        # field 22 (starttime); comm (field 2) may contain spaces/parens, so split after the last ')'
        return int(text.rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def format_record(pid: int, created: Optional[int]) -> str:
    return f"{int(pid)}:{int(created)}" if created is not None else str(int(pid))


def parse_record(text: str) -> tuple[int, Optional[int]]:
    """``(pid, created)``; ``(0, None)`` for anything unparsable. Legacy ``"1234"`` has no created."""
    raw = (text or "").strip()
    if not raw:
        return 0, None
    head, separator, tail = raw.partition(":")
    try:
        pid = int(head)
    except ValueError:
        return 0, None
    if not 0 < pid <= 0xFFFFFFFF:
        return 0, None
    if not separator:
        return pid, None
    try:
        created = int(tail)
    except ValueError:
        return 0, None
    return (pid, created) if 0 < created < 2**64 else (0, None)


def read_record(path: Path) -> tuple[int, Optional[int]]:
    try:
        return parse_record(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        return 0, None


def write_own_record(path: Path, *, probe: Optional[Callable[[int], Optional[int]]] = None) -> bool:
    """Record this process's identity. Best effort; a failure only costs the identity check."""
    pid = os.getpid()
    probe = probe or creation_time
    try:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(format_record(pid, probe(pid)), encoding="utf-8")
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def classify(
    pid: int,
    created: Optional[int],
    *,
    probe: Optional[Callable[[int], Optional[int]]] = None,
) -> str:
    """LIVE if the recorded process is still running, STALE only if it is positively gone.

    * no record (pid <= 0)                          -> UNKNOWN (absence of evidence)
    * process missing                               -> STALE
    * recorded creation time differs (PID recycled) -> STALE
    * creation time matches                         -> LIVE
    * legacy record without creation time, process present -> LIVE  (cannot rule out recycling,
      and ``LIVE`` keeps protection)
    * process present but unqueryable (access denied) -> UNKNOWN
    """
    if not 0 < pid <= 0xFFFFFFFF:
        return UNKNOWN
    now = (probe or creation_time)(pid)
    if now is None:
        return STALE if _pid_absent(pid) else UNKNOWN
    if created is None:
        return LIVE
    return LIVE if now == created else STALE


def _pid_absent(pid: int) -> bool:
    """True only for a missing or positively exited process, never on access denial."""
    if hasattr(ctypes, "windll"):
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            from ctypes import wintypes

            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel32.OpenProcess(_SYNCHRONIZE, False, int(pid))
            if handle:
                try:
                    # Popen may still hold the kernel object after the worker exited.
                    return _wait_status(kernel32, handle) == _WAIT_OBJECT_0
                finally:
                    kernel32.CloseHandle(handle)
            return ctypes.get_last_error() == _ERROR_INVALID_PARAMETER
        except Exception:
            return False
    return not Path(f"/proc/{int(pid)}").exists()


def classify_record(path: Path, *, probe: Optional[Callable[[int], Optional[int]]] = None) -> str:
    pid, created = read_record(path)
    return classify(pid, created, probe=probe)


def terminate_if_same(
    pid: int,
    created: Optional[int],
    *,
    probe: Optional[Callable[[int], Optional[int]]] = None,
    kill: Optional[Callable[[int], bool]] = None,
    wait_ms: Optional[int] = None,
) -> bool:
    """Terminate the recorded process; on Windows, optionally require confirmed exit.

    Requires a recorded creation time: a legacy bare PID is never enough to kill anything.
    """
    if not 0 < pid <= 0xFFFFFFFF or created is None:
        return False
    if wait_ms is not None and (kill is not None or not hasattr(ctypes, "windll")):
        return False
    if kill is not None:
        if (probe or creation_time)(pid) != created:
            return False
        return kill(pid)
    if hasattr(ctypes, "windll"):
        return _terminate_windows_if_same(pid, created, wait_ms=wait_ms)
    return _terminate_pid_if_same(pid, created, probe or creation_time)


def _terminate_windows_if_same(pid: int, created: int, *, kernel32=None, wait_ms: Optional[int] = None) -> bool:
    """Check identity and terminate through one handle, avoiding PID-reuse races."""
    try:
        from ctypes import wintypes

        kernel32 = kernel32 or ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        kernel32.GetProcessTimes.restype = wintypes.BOOL
        kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        access = _PROCESS_QUERY_LIMITED_INFORMATION | _PROCESS_TERMINATE
        if wait_ms is not None:
            access |= _SYNCHRONIZE
            kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel32.WaitForSingleObject.restype = wintypes.DWORD
        handle = kernel32.OpenProcess(
            access,
            False,
            int(pid),
        )
        if not handle:
            return False
        try:
            started, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
            if not kernel32.GetProcessTimes(
                handle,
                ctypes.byref(started),
                ctypes.byref(exited),
                ctypes.byref(kernel),
                ctypes.byref(user),
            ):
                return False
            actual = (int(started.dwHighDateTime) << 32) | int(started.dwLowDateTime)
            if actual != int(created):
                return False
            if not kernel32.TerminateProcess(handle, 1):
                return False
            if wait_ms is None:
                return True
            return kernel32.WaitForSingleObject(handle, max(0, min(wait_ms, 0xFFFFFFFE))) == 0
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return False


def _terminate_pid_if_same(
    pid: int,
    created: int,
    probe: Callable[[int], Optional[int]],
) -> bool:
    """Portable best effort using a stable pidfd where supported; otherwise refuse to kill."""
    import signal

    pidfd_open = getattr(os, "pidfd_open", None)
    pidfd_send_signal = getattr(signal, "pidfd_send_signal", None)
    if pidfd_open is None or pidfd_send_signal is None or probe(pid) != created:
        return False
    try:
        fd = pidfd_open(int(pid), 0)
    except OSError:
        return False
    try:
        if probe(pid) != created:
            return False
        pidfd_send_signal(fd, signal.SIGTERM)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)

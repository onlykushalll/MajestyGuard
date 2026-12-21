"""Detect that the daemon which launched this UI process is gone.

A UI whose daemon died used to live on forever, reconnecting to the pipe (and,
once a *new* daemon started, being rejected as an unowned client in a loop).
The UI now exits when its daemon is gone -- unless the lock overlay is up, in
which case it stays so a locked desktop is never silently opened (TAB still
hands over to the Windows lock screen).

Liveness uses OpenProcess + WaitForSingleObject. Never os.kill(pid, 0): on
Windows that calls TerminateProcess and would kill the process being probed.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from typing import Optional

_SYNCHRONIZE = 0x00100000
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WAIT_OBJECT_0 = 0
ENV_VAR = "MG_DAEMON_PID"

# Private kernel32 instance with use_last_error=True — avoids mutating
# the global ctypes.windll.kernel32 prototypes that other modules may rely on.
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_k32.OpenProcess.restype = wintypes.HANDLE
_k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_k32.WaitForSingleObject.restype = wintypes.DWORD
_k32.CloseHandle.argtypes = [wintypes.HANDLE]
_k32.CloseHandle.restype = wintypes.BOOL
_k32.GetProcessTimes.argtypes = [
    wintypes.HANDLE,
    ctypes.POINTER(wintypes.FILETIME),
    ctypes.POINTER(wintypes.FILETIME),
    ctypes.POINTER(wintypes.FILETIME),
    ctypes.POINTER(wintypes.FILETIME),
]
_k32.GetProcessTimes.restype = wintypes.BOOL


def _process_create_time(handle) -> Optional[int]:
    """Return the FILETIME creation timestamp of *handle*, or None on failure."""
    creation = wintypes.FILETIME()
    _exit = wintypes.FILETIME()
    kernel = wintypes.FILETIME()
    user = wintypes.FILETIME()
    if _k32.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(_exit),
                            ctypes.byref(kernel), ctypes.byref(user)):
        return (creation.dwHighDateTime << 32) | creation.dwLowDateTime
    return None


def _probe_create_time(pid: int) -> Optional[int]:
    """Query the creation time of *pid* if accessible and currently running."""
    if pid <= 0:
        return None
    try:
        handle = _k32.OpenProcess(_SYNCHRONIZE | _PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return None
        try:
            if _k32.WaitForSingleObject(handle, 0) == _WAIT_OBJECT_0:
                return None
            return _process_create_time(handle)
        finally:
            _k32.CloseHandle(handle)
    except Exception:
        return None


def process_alive(pid: int, expected_create_time: Optional[int] = None) -> bool:
    """True if ``pid`` is a running process. Errs on the side of 'alive' when it
    cannot tell (access denied, API failure) so the UI never exits by mistake.

    When *expected_create_time* is provided the PID is considered alive only if
    its creation time matches, preventing false aliveness from PID reuse.
    """
    if pid <= 0:
        return False
    try:
        handle = _k32.OpenProcess(_SYNCHRONIZE | _PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            # 87 = ERROR_INVALID_PARAMETER: no such process. Anything else (e.g. 5 =
            # access denied) means we cannot tell, so assume it is still there.
            return ctypes.get_last_error() != 87
        try:
            # Only a signaled process handle proves exit. A failed probe does not.
            if _k32.WaitForSingleObject(handle, 0) == _WAIT_OBJECT_0:
                return False
            if expected_create_time is not None:
                ct = _process_create_time(handle)
                if ct is not None and ct != expected_create_time:
                    return False  # PID was reused by a different process
            return True
        finally:
            _k32.CloseHandle(handle)
    except Exception:
        return True


def configured_daemon_pid(environ=None) -> Optional[int]:
    raw = (environ if environ is not None else os.environ).get(ENV_VAR, "").strip()
    if not raw.isdigit():
        return None
    value = int(raw)
    return value if value > 0 else None


ENV_CREATE_TIME = "MG_DAEMON_CREATE_TIME"


def configured_daemon_create_time(environ=None) -> Optional[int]:
    raw = (environ if environ is not None else os.environ).get(ENV_CREATE_TIME, "").strip()
    if not raw.isdigit():
        return None
    value = int(raw)
    return value if value > 0 else None


class OrphanGuard:
    """Decide whether this UI should exit because its daemon is gone."""

    def __init__(
        self,
        daemon_pid: Optional[int],
        alive=process_alive,
        strikes_needed: int = 2,
        create_time: Optional[int] = None,
    ) -> None:
        self.daemon_pid = daemon_pid
        self._alive = alive
        self._strikes_needed = max(1, strikes_needed)
        self._strikes = 0
        if create_time is None and daemon_pid is not None and alive is process_alive:
            create_time = _probe_create_time(daemon_pid)
        self.daemon_create_time = create_time

    @property
    def owner_gone(self) -> bool:
        return self._strikes >= self._strikes_needed

    def should_exit(self, overlay_visible: bool, *, session_locked: Optional[bool] = None) -> bool:
        if self.daemon_pid is None:
            return False                      # standalone UI: nothing owns it
        if self.owner_gone:
            return not overlay_visible or session_locked is True
        if self._alive is process_alive:
            is_alive = process_alive(self.daemon_pid, expected_create_time=self.daemon_create_time)
        else:
            try:
                is_alive = self._alive(self.daemon_pid, expected_create_time=self.daemon_create_time)
            except TypeError:
                is_alive = self._alive(self.daemon_pid)
        if is_alive:
            self._strikes = 0
            return False
        self._strikes = min(self._strikes + 1, self._strikes_needed)
        # A missing worker isn't a successful unlock. A confirmed Windows
        # session lock, unlike an inaccessible desktop, can take ownership.
        return self.owner_gone and (not overlay_visible or session_locked is True)


QUIT_FLAG_ENV = "MG_UI_QUIT_FLAG"


def quit_flag_path(environ=None):
    """Path of the file the daemon drops to ask this UI to shut down cleanly, or None."""
    raw = (environ if environ is not None else os.environ).get(QUIT_FLAG_ENV, "").strip()
    return raw or None


def quit_requested(path, overlay_visible: bool = False) -> bool:
    """True when the daemon asked this UI to exit (and consumes the request).

    While the lock overlay is showing, this file is NOT honoured: anyone able to
    create a file in the state folder could otherwise drop the lock without a face.
    A deliberate shutdown while locked arrives over the authenticated pipe as an
    ``exit`` state instead (see daemon ``_stop_owned_overlay``).
    """
    if not path:
        return False
    if overlay_visible:
        try:                                  # discard it, so it cannot fire once the overlay hides
            os.remove(path)
        except OSError:
            pass
        return False
    try:
        if os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass
            return True
    except OSError:
        pass
    return False

"""
Windows session event monitor for the user-space daemon.

The daemon needs to know when Windows itself has entered the secure lock screen
so it can stop camera processing without trying to second-guess Secure Desktop.
This module is intentionally lazy about pywin32 imports so unit tests and
non-Windows tooling can import it without side effects.
"""
from __future__ import annotations

import logging
import sys
import threading
import time
from enum import Enum
from typing import Callable, Optional


log = logging.getLogger("majestyguard.session")

WM_WTSSESSION_CHANGE = 0x02B1
WM_POWERBROADCAST = 0x0218
PBT_APMSUSPEND = 0x0004
PBT_APMRESUMEAUTOMATIC = 0x0012
WM_HOTKEY = 0x0312
_MANUAL_LOCK_HOTKEY_ID = 1
_MANUAL_LOCK_MODIFIERS = 0x0001 | 0x0002 | 0x0004  # Alt + Ctrl + Shift
_MOD_NOREPEAT = 0x4000
LOCK_KEYS = ("L", "G", "M")
LOCK_COMBOS = {f"ready:{key}": f"Ctrl+Alt+Shift+{key}" for key in LOCK_KEYS}
_ERROR_HOTKEY_ALREADY_REGISTERED = 1409
_SHORTCUT_RETRY_SECONDS = 15.0
WTS_SESSION_LOGON = 0x5
WTS_SESSION_LOGOFF = 0x6
WTS_SESSION_LOCK = 0x7
WTS_SESSION_UNLOCK = 0x8


class SessionEvent(Enum):
    SYSTEM_SUSPEND = "system_suspend"
    SYSTEM_RESUME = "system_resume"
    SESSION_LOGON = "session_logon"
    SESSION_LOGOFF = "session_logoff"
    SESSION_LOCK = "session_lock"
    SESSION_UNLOCK = "session_unlock"
    MANUAL_PRIVACY_LOCK = "manual_privacy_lock"


_WTS_EVENT_MAP = {
    WTS_SESSION_LOGON: SessionEvent.SESSION_LOGON,
    WTS_SESSION_LOGOFF: SessionEvent.SESSION_LOGOFF,
    WTS_SESSION_LOCK: SessionEvent.SESSION_LOCK,
    WTS_SESSION_UNLOCK: SessionEvent.SESSION_UNLOCK,
}


def decode_wts_session_event(wparam: int) -> Optional[SessionEvent]:
    return _WTS_EVENT_MAP.get(int(wparam))


def register_lock_shortcut(win32gui, hwnd, shortcut_id: int, preferred: str, first=None):
    """Use the same modifier order and conflict rules for tray and daemon."""
    for key in dict.fromkeys((first or preferred, preferred, *LOCK_KEYS)):
        try:
            result = win32gui.RegisterHotKey(hwnd, shortcut_id, _MANUAL_LOCK_MODIFIERS | _MOD_NOREPEAT, ord(key))
            return None if result == 0 else key  # pywin32 normally returns None on success
        except Exception as exc:
            code = getattr(exc, "winerror", None) or (exc.args[0] if exc.args else None)
            if code != _ERROR_HOTKEY_ALREADY_REGISTERED:
                log.warning("Cannot register privacy shortcut: %s", exc)
                return None
    return None


def matches_lock_shortcut(lparam: int, key: str | None) -> bool:
    return (key in LOCK_KEYS and (lparam & 0xFFFF & ~_MOD_NOREPEAT) == _MANUAL_LOCK_MODIFIERS
            and (lparam >> 16) == ord(key))


def input_desktop_available() -> bool:
    """Whether input belongs to this thread's desktop, NOT proof of a WTS lock."""
    if sys.platform != "win32":
        return True
    import ctypes
    from ctypes import wintypes

    try:
        user = ctypes.windll.user32
        user.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        user.OpenInputDesktop.restype = wintypes.HANDLE
        user.GetThreadDesktop.argtypes = [wintypes.DWORD]
        user.GetThreadDesktop.restype = wintypes.HANDLE
        user.CloseDesktop.argtypes = [wintypes.HANDLE]
        info = user.GetUserObjectInformationW
        info.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                         wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        info.restype = wintypes.BOOL

        def name(handle):
            buf, needed = ctypes.create_unicode_buffer(256), wintypes.DWORD()
            if handle and info(handle, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)):  # UOI_NAME
                return buf.value
            return None

        active = user.OpenInputDesktop(0, False, 0x0001)  # DESKTOP_READOBJECTS
        if not active:
            return False
        try:
            # GetThreadDesktop is borrowed; only close the handle we opened.
            ours = name(user.GetThreadDesktop(ctypes.windll.kernel32.GetCurrentThreadId()))
            return bool(ours) and ours == name(active)
        finally:
            user.CloseDesktop(active)
    except (AttributeError, OSError, ValueError, ctypes.ArgumentError):
        return False


def windows_session_locked() -> Optional[bool]:
    """Query the current session's lock flag, not whether its input desktop is accessible."""
    try:
        import ctypes
        from ctypes import wintypes

        # WTSINFOEXW prefix on supported Windows: its Data union is 8-byte aligned.
        class SessionInfoPrefix(ctypes.Structure):
            _fields_ = [
                ("level", ctypes.c_uint32), ("padding", ctypes.c_uint32),
                ("session_id", ctypes.c_uint32), ("state", ctypes.c_int32),
                ("flags", ctypes.c_int32),
            ]

        api = ctypes.windll.wtsapi32
        query = api.WTSQuerySessionInformationW
        query.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_int,
                          ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD)]
        query.restype = wintypes.BOOL
        free = api.WTSFreeMemory
        free.argtypes = [ctypes.c_void_p]
        free.restype = None
        buffer, size = ctypes.c_void_p(), wintypes.DWORD()
        if not query(None, 0xFFFFFFFF, 25, ctypes.byref(buffer), ctypes.byref(size)):
            return None  # WTS_CURRENT_SESSION, WTSSessionInfoEx
        try:
            if not buffer or size.value < ctypes.sizeof(SessionInfoPrefix):
                return None
            info = SessionInfoPrefix.from_address(buffer.value)
            return {0: True, 1: False}.get(info.flags) if info.level == 1 else None
        finally:
            if buffer:
                free(buffer)
    except (AttributeError, OSError, ValueError):
        return None


class SessionMonitor:
    def __init__(
        self,
        callback: Callable[[SessionEvent], None],
        probe: Callable[[], Optional[bool]] = None,
        *,
        manual_lock_hotkey: bool = False,
        on_shortcut_status: Optional[Callable[[str], None]] = None,
        watching_verification: Optional[Callable[[], bool]] = None,
    ):
        self._callback = callback
        self._watching_verification = watching_verification
        self.desktop_interruptions = 0
        self._probe = probe if probe is not None else windows_session_locked
        self._last_locked: Optional[bool] = None   # what the daemon has been told so far
        self._lock_inferred = False                # last "locked" came from the probe, not a real event
        self._last_recheck = 0.0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._hwnd: Optional[int] = None
        self._manual_lock_hotkey = manual_lock_hotkey
        self._manual_lock_registered = False
        self._preferred_key = LOCK_KEYS[0]
        self._applied_preference = None
        self._active_key = None
        self._on_shortcut_status = on_shortcut_status
        self._shortcut_status = None
        self._shortcut_retry_at = 0.0
        self.available = False

    def start(self) -> bool:
        if self._thread and self._thread.is_alive():
            return self.available
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="MajestyGuardSessionMonitor",
            daemon=True,
        )
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _run(self) -> None:
        """Keep the window/notification registration alive.

        Lock/unlock events are the only way the daemon learns about a Windows lock, so if the
        pump dies (explorer restart, handle failure) it is rebuilt with backoff instead of the
        daemon silently going deaf for the rest of the session.
        """
        delay = 1.0
        while not self._stop.is_set():
            started = time.monotonic()
            if not self._run_once():
                return
            if self._stop.is_set():
                return
            if time.monotonic() - started > 60.0:
                delay = 1.0
            log.info("Windows session monitor restarting in %.0fs", delay)
            if self._stop.wait(delay):
                return
            delay = min(delay * 2.0, 30.0)

    def _run_once(self) -> bool:
        """One registration lifetime. Returns True when a restart is worth trying."""
        try:
            import win32gui
            import win32ts
        except Exception as exc:
            self.available = False
            log.warning("Windows session monitor unavailable: %s", exc)
            self._report_shortcut("unavailable")
            return False
        retry = False

        class_name = "MajestyGuardSessionMonitorWindow"
        atom = None
        registered = False
        try:
            wnd_class = win32gui.WNDCLASS()
            wnd_class.lpfnWndProc = self._wnd_proc
            wnd_class.lpszClassName = class_name
            atom = win32gui.RegisterClass(wnd_class)
            self._hwnd = win32gui.CreateWindow(
                atom,
                class_name,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
                None,
            )
            win32ts.WTSRegisterSessionNotification(
                self._hwnd,
                win32ts.NOTIFY_FOR_THIS_SESSION,
            )
            registered = True
            self.available = True
            self._register_manual_lock_hotkey(win32gui)
            log.info("Windows session monitor started")
            self.reconcile()
            while not self._stop.is_set():
                if win32gui.PumpWaitingMessages():
                    # WM_QUIT reached the pump without us asking: the listener is dead, rebuild it.
                    log.warning("Windows session listener received an unexpected quit message")
                    retry = True
                    break
                if not win32gui.IsWindow(self._hwnd):
                    raise RuntimeError("session monitor window was destroyed")
                # Inference may span an entire trip to and from a Windows prompt.
                # Remember it even if the verifier sees the normal desktop again.
                if self._watching_verification and self._watching_verification() and not input_desktop_available():
                    self.desktop_interruptions += 1
                if self._manual_lock_hotkey and (not self._manual_lock_registered
                                                 or self._preferred_key != self._applied_preference):
                    self._register_manual_lock_hotkey(win32gui)
                if self._lock_inferred and time.monotonic() - self._last_recheck >= 3.0:
                    self._last_recheck = time.monotonic()
                    self.recheck_inferred_lock()
                self._stop.wait(0.1)
        except Exception as exc:
            self.available = False
            retry = True
            log.warning("Windows session monitor stopped unexpectedly: %s", exc)
        finally:
            self.available = False
            if retry and not self._stop.is_set():
                self._report_shortcut("restarting")
            if self._hwnd:
                self._unregister_manual_lock_hotkey(win32gui)
                if registered:
                    try:
                        win32ts.WTSUnRegisterSessionNotification(self._hwnd)
                    except Exception:
                        pass
                try:
                    win32gui.DestroyWindow(self._hwnd)
                except Exception:
                    pass
                self._hwnd = None
            if atom:
                try:
                    win32gui.UnregisterClass(atom, None)
                except Exception:
                    pass
        return retry

    def _report_shortcut(self, status: str) -> None:
        if not self._manual_lock_hotkey or self._shortcut_status == status:
            return
        self._shortcut_status = status
        if self._on_shortcut_status is not None:
            try:
                self._on_shortcut_status(status)
            except OSError:
                log.debug("Could not report the shortcut status", exc_info=True)

    def prefer_shortcut(self, key: str) -> None:
        # The message thread owns both Windows calls. A settings refresh only
        # publishes the preference; it never changes registration itself.
        if key in LOCK_KEYS:
            self._preferred_key = key

    def _register_manual_lock_hotkey(self, win32gui) -> None:
        if not self._manual_lock_hotkey or self._stop.is_set():
            return
        preferred = self._preferred_key
        changed = preferred != self._applied_preference
        if not changed and (self._manual_lock_registered or time.monotonic() < self._shortcut_retry_at):
            return
        if self._manual_lock_registered:
            if self._active_key == preferred:
                self._applied_preference = preferred
                return
            if not self._unregister_manual_lock_hotkey(win32gui):
                # Restart the listener rather than claim a second binding on
                # a window whose previous registration may still be live.
                raise RuntimeError("Shortcut release not confirmed")
        self._applied_preference = preferred
        # On pump restart keep the last working key if possible. Do not
        # silently migrate a running binding when another application exits.
        first = preferred if changed or self._active_key is None else self._active_key
        key = register_lock_shortcut(win32gui, self._hwnd, _MANUAL_LOCK_HOTKEY_ID, preferred, first)
        if key:
            self._shortcut_retry_at = 0.0
            self._manual_lock_registered = True
            self._active_key = key
            self._report_shortcut(f"ready:{key}")
            return
        self._shortcut_retry_at = time.monotonic() + _SHORTCUT_RETRY_SECONDS
        self._report_shortcut("unavailable")

    def _unregister_manual_lock_hotkey(self, win32gui) -> bool:
        if not self._manual_lock_registered:
            return True
        self._manual_lock_registered = False
        try:
            return win32gui.UnregisterHotKey(self._hwnd, _MANUAL_LOCK_HOTKEY_ID) != 0
        except Exception as exc:
            log.debug("Could not release the privacy lock shortcut: %s", exc)
            return False

    def reconcile(self) -> Optional[SessionEvent]:
        """Emit the event we missed, if any, by comparing what we last reported with reality.

        Called each time the notification registration is (re)built: lock/unlock events that fired
        while the pump was down are otherwise lost for good and the daemon would stay in the wrong
        state until the next real event.
        """
        try:
            locked = self._probe()
        except Exception:
            return None
        if locked is None:
            return None
        if self._last_locked is None:
            self._last_locked = bool(locked)
            if not locked:
                return None
        elif bool(locked) == self._last_locked:
            return None
        self._last_locked = bool(locked)
        self._lock_inferred = bool(locked)
        event = SessionEvent.SESSION_LOCK if locked else SessionEvent.SESSION_UNLOCK
        log.info("Windows session monitor reconciled a missed event: %s", event.value)
        self._callback(event)
        return event

    def recheck_inferred_lock(self) -> Optional[SessionEvent]:
        """Recheck until this queried lock ends or a session event supersedes it.

        A real WTS lock event is authoritative and never rechecked.
        """
        if not (self._lock_inferred and self._last_locked):
            return None
        try:
            locked = self._probe()
        except Exception:
            return None
        if locked is False:
            self._last_locked = False
            self._lock_inferred = False
            log.info("Windows session monitor: inferred lock ended - %s", SessionEvent.SESSION_UNLOCK.value)
            self._callback(SessionEvent.SESSION_UNLOCK)
            return SessionEvent.SESSION_UNLOCK
        return None

    def _note_event(self, event: SessionEvent) -> None:
        self._lock_inferred = False
        if event in (SessionEvent.SESSION_LOCK, SessionEvent.SESSION_LOGOFF):
            self._last_locked = True
        elif event in (SessionEvent.SESSION_UNLOCK, SessionEvent.SESSION_LOGON):
            self._last_locked = False

    def _wnd_proc(self, hwnd, msg, wparam, lparam):
        if msg == WM_POWERBROADCAST and wparam in (PBT_APMSUSPEND, PBT_APMRESUMEAUTOMATIC):
            self.desktop_interruptions += 1
            self._callback(SessionEvent.SYSTEM_SUSPEND if wparam == PBT_APMSUSPEND else SessionEvent.SYSTEM_RESUME)
            return 1
        if msg == WM_HOTKEY and wparam == _MANUAL_LOCK_HOTKEY_ID:
            if (self._manual_lock_registered and not self._stop.is_set()
                    and not self._last_locked and hwnd == self._hwnd
                    and matches_lock_shortcut(lparam, self._active_key)):
                self._callback(SessionEvent.MANUAL_PRIVACY_LOCK)
            return 0
        if msg == WM_WTSSESSION_CHANGE:
            event = decode_wts_session_event(wparam)
            if event is not None:
                log.info("Windows session event: %s", event.value)
                self._note_event(event)
                self._callback(event)
            return 0
        try:
            import win32gui

            return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)
        except Exception:
            return 0

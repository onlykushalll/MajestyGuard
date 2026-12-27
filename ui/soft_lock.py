"""
Fullscreen MajestyGuard desktop soft-lock shield.

The shield covers the active desktop and handles ordinary input addressed to it.
It is not the Windows lock screen or a boundary for Windows shell gestures.
"""
from __future__ import annotations

import math
import os
import ctypes
import atexit
import json
import logging
from pathlib import Path
import threading
import time

from app.config import load_settings
from daemon.session_monitor import input_desktop_available

from PyQt6.QtCore import QAbstractAnimation, QEasingCurve, QEvent, QObject, QPointF, QPropertyAnimation, QRect, QRectF, Qt, QTimer, pyqtProperty, pyqtSignal, pyqtSlot
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QGuiApplication,
    QImage,
    QKeyEvent,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
    QRegion,
)
from PyQt6.QtWidgets import QApplication, QWidget

from states import IslandState, get_state
import lock_layout as _layout
try:
    from ui.brand import paint_mark
except ModuleNotFoundError:
    from brand import paint_mark
import tokens as _tok
from tab_confirm import ACTION_LOCK, TabConfirmGate

try:  # liquid-glass lenses are optional: any failure keeps the flat paint
    import glass as _glass
except Exception:  # pragma: no cover
    _glass = None

try:
    from fonts import ui_font_px as _ui_font
except Exception:  # pragma: no cover
    _ui_font = None


def _font(size, weight=QFont.Weight.Normal, **kw) -> QFont:
    """Segoe UI Variable via fonts.ui_font; plain Segoe UI if that is unavailable."""
    if _ui_font is not None:
        try:
            return _ui_font(size, weight, **kw)
        except Exception:
            pass
    fallback = QFont("Segoe UI")
    fallback.setPixelSize(max(6, int(round(float(size) * 96.0 / 72.0))))
    fallback.setWeight(weight)
    return fallback


_LOCK_NAMES = {
    "locked_passive", "soft_locked", "verifying_lock", "social_lock", "hostile_lock",
    "verify_failed", "camera_fault",
}

_OVERLAY_INPUT_EVENTS = frozenset({
    QEvent.Type.ContextMenu, QEvent.Type.ShortcutOverride, QEvent.Type.Wheel,
    QEvent.Type.MouseButtonDblClick, QEvent.Type.NativeGesture,
    QEvent.Type.TouchBegin, QEvent.Type.TouchUpdate, QEvent.Type.TouchEnd, QEvent.Type.TouchCancel,
})

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_MOUSEWHEEL = 0x020A
WM_MOUSEHWHEEL = 0x020E
WM_XBUTTONDOWN = 0x020B
WM_XBUTTONUP = 0x020C
VK_TAB = 0x09
VK_SPACE = 0x20
VK_SHIFT = 0x10
VK_CTRL = 0x11
VK_ALT = 0x12
VK_LWIN = 0x5B
VK_RWIN = 0x5C
_MODIFIER_KEYS = {VK_SHIFT, VK_CTRL, VK_ALT, VK_LWIN, VK_RWIN, *range(0xA0, 0xA6)}
WM_APPCOMMAND = 0x0319
APPCOMMAND_MEDIA_PAUSE = 47
APPCOMMAND_MEDIA_STOP = 13
WDA_NONE = 0x00000000
WDA_MONITOR = 0x00000001

import ctypes.wintypes as wintypes

LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
HHOOK = wintypes.HANDLE

HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, WPARAM, LPARAM)

ctypes.windll.user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
ctypes.windll.user32.SetWindowsHookExW.restype = HHOOK

ctypes.windll.user32.CallNextHookEx.argtypes = [HHOOK, ctypes.c_int, WPARAM, LPARAM]
ctypes.windll.user32.CallNextHookEx.restype = LRESULT

ctypes.windll.user32.UnhookWindowsHookEx.argtypes = [HHOOK]
ctypes.windll.user32.UnhookWindowsHookEx.restype = wintypes.BOOL

ctypes.windll.user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT,
]
ctypes.windll.user32.SetWindowPos.restype = wintypes.BOOL


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", ctypes.c_ulong),
        ("scanCode", ctypes.c_ulong),
        ("flags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wintypes.POINT),
        ("mouseData", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


_BLOCKED_MOUSE_MSGS = {
    WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP, WM_RBUTTONDOWN, WM_RBUTTONUP,
    WM_MBUTTONDOWN, WM_MBUTTONUP, WM_MOUSEWHEEL, WM_MOUSEHWHEEL,
    WM_XBUTTONDOWN, WM_XBUTTONUP,
}


_kb_hook_id = None
_mouse_hook_id = None
_kb_callback_ref = None
_mouse_callback_ref = None
_hook_thread = None
_hook_thread_stop = False
_hook_lock = threading.RLock()
_retired_hook_callbacks: list = []
_blocked_keydowns: set[int] = set()
_held_allowlist_keys: set[int] = set()
_overlay_locked = False
_mouse_locked = False
_hooks_ready = None
# The SoftLockOverlay instance currently locked. Set by _install_hooks(),
# cleared by _uninstall_hooks(). Lets the hook thread safely signal Space/
# Tab back to the main Qt thread instead of forwarding them via
# CallNextHookEx, which would let them reach whatever window (including a
# background app) currently has OS focus, not just this overlay.
_active_overlay = None


def _any_modifier_held() -> bool:
    if not _blocked_keydowns.isdisjoint(_MODIFIER_KEYS):
        return True
    for vk in (VK_SHIFT, VK_CTRL, VK_ALT, VK_LWIN, VK_RWIN):
        if ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000:
            return True
    return False


def _keyboard_ll_callback(nCode, wParam, lParam):
    if nCode >= 0 and _overlay_locked:
        kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
        vk = int(kb.vkCode)
        if wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
            if vk in _blocked_keydowns or ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000:
                return 1
            _blocked_keydowns.add(vk)
            if vk in _MODIFIER_KEYS:
                _held_allowlist_keys.clear()
            elif vk in (VK_TAB, VK_SPACE) and not _any_modifier_held():
                _held_allowlist_keys.add(vk)
            return 1
        if wParam in (WM_KEYUP, WM_SYSKEYUP) and vk in _blocked_keydowns:
            _blocked_keydowns.discard(vk)
            armed = vk in _held_allowlist_keys
            _held_allowlist_keys.discard(vk)
            overlay = _active_overlay
            if armed and overlay is not None and not _any_modifier_held():
                # Finish consuming this tap before the queued action can unlock.
                try:
                    if vk == VK_SPACE:
                        overlay.hook_space_pressed.emit()
                    else:
                        overlay.hook_tab_pressed.emit()
                except RuntimeError:
                    pass  # Qt may have disposed of the overlay during teardown.
            return 1
        # Releases for keys already held before the hook must reach their owner.
    return ctypes.windll.user32.CallNextHookEx(_kb_hook_id, nCode, wParam, lParam)


def _mouse_ll_callback(nCode, wParam, lParam):
    if nCode >= 0 and _mouse_locked and wParam in _BLOCKED_MOUSE_MSGS:
        return 1
    return ctypes.windll.user32.CallNextHookEx(_mouse_hook_id, nCode, wParam, lParam)


def _engage_cursor_lock():
    screen_w = ctypes.windll.user32.GetSystemMetrics(0)
    screen_h = ctypes.windll.user32.GetSystemMetrics(1)
    cx, cy = screen_w // 2, screen_h // 2
    try:
        ctypes.windll.user32.SetCursorPos(cx, cy)
    except Exception:
        pass
    rect = wintypes.RECT(cx, cy, cx + 1, cy + 1)
    if not ctypes.windll.user32.ClipCursor(ctypes.byref(rect)):
        import logging
        err = ctypes.windll.kernel32.GetLastError()
        logging.getLogger("MajestyGuard.UI").error(
            "ClipCursor FAILED (GetLastError=%d) - mouse position will NOT "
            "be pinned while locked.", err,
        )


def _release_cursor_lock():
    ctypes.windll.user32.ClipCursor(None)


def _post_media_command(command: int):
    """Ask the foreground window without injecting keys into the input hook."""
    try:
        import win32gui

        foreground = win32gui.GetForegroundWindow()
        if foreground:
            win32gui.PostMessage(foreground, WM_APPCOMMAND, foreground, command << 16)
    except Exception:
        logging.getLogger("MajestyGuard.UI").debug("Could not send media command %d", command, exc_info=True)


def _apply_background_activity():
    local = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    mode = load_settings(local / "MajestyGuard" / "settings.json").background_activity
    if mode == "pause_media":
        _post_media_command(APPCOMMAND_MEDIA_PAUSE)
    elif mode == "stop_media":
        _post_media_command(APPCOMMAND_MEDIA_STOP)


# --- Accessibility-shortcut lockdown (Sticky/Toggle/Filter Keys) ---
# These are handled by Windows below the WH_KEYBOARD_LL hook chain (5x-Shift,
# holding Shift 8s, holding NumLock 5s), so no keyboard hook can intercept
# them — they can pop an OS-level dialog regardless of anything this app
# does. This is Microsoft's own documented kiosk-mode mitigation: clear only
# the HOTKEYACTIVE bit while locked (the shortcut trigger), leave every other
# setting untouched, and restore the original saved value on unlock.
SPI_GETFILTERKEYS, SPI_SETFILTERKEYS = 0x0032, 0x0033
SPI_GETTOGGLEKEYS, SPI_SETTOGGLEKEYS = 0x0034, 0x0035
SPI_GETSTICKYKEYS, SPI_SETSTICKYKEYS = 0x003A, 0x003B
_SPIF_SENDCHANGE = 0x0002
_HOTKEYACTIVE_BIT = 0x00000004  # same bit position in all three structs


class _STICKYKEYS(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwFlags", ctypes.c_uint32)]


class _TOGGLEKEYS(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwFlags", ctypes.c_uint32)]


class _FILTERKEYS(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint), ("dwFlags", ctypes.c_uint32),
        ("iWaitMSec", ctypes.c_uint32), ("iDelayMSec", ctypes.c_uint32),
        ("iRepeatMSec", ctypes.c_uint32), ("iBounceMSec", ctypes.c_uint32),
    ]


_saved_stickykeys: "_STICKYKEYS | None" = None
_saved_togglekeys: "_TOGGLEKEYS | None" = None
_saved_filterkeys: "_FILTERKEYS | None" = None


def _accessibility_restore_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("ProgramData") or r"C:\ProgramData"
    return Path(base) / "MajestyGuard" / "accessibility_restore.json"


def _read_accessibility_backup() -> dict:
    try:
        raw = json.loads(_accessibility_restore_path().read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_accessibility_backup(data: dict) -> None:
    path = _accessibility_restore_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _remove_accessibility_backup() -> None:
    try:
        _accessibility_restore_path().unlink()
    except OSError:
        pass


def _serialize_accessibility_state() -> dict:
    payload: dict = {}
    if _saved_stickykeys is not None:
        payload["sticky"] = {
            "cbSize": int(_saved_stickykeys.cbSize),
            "dwFlags": int(_saved_stickykeys.dwFlags),
        }
    if _saved_togglekeys is not None:
        payload["toggle"] = {
            "cbSize": int(_saved_togglekeys.cbSize),
            "dwFlags": int(_saved_togglekeys.dwFlags),
        }
    if _saved_filterkeys is not None:
        payload["filter"] = {
            "cbSize": int(_saved_filterkeys.cbSize),
            "dwFlags": int(_saved_filterkeys.dwFlags),
            "iWaitMSec": int(_saved_filterkeys.iWaitMSec),
            "iDelayMSec": int(_saved_filterkeys.iDelayMSec),
            "iRepeatMSec": int(_saved_filterkeys.iRepeatMSec),
            "iBounceMSec": int(_saved_filterkeys.iBounceMSec),
        }
    return payload


def _load_accessibility_backup_into_memory() -> None:
    global _saved_stickykeys, _saved_togglekeys, _saved_filterkeys
    backup = _read_accessibility_backup()
    if not backup:
        return
    if _saved_stickykeys is None and isinstance(backup.get("sticky"), dict):
        s = backup["sticky"]
        _saved_stickykeys = _STICKYKEYS(
            cbSize=int(s.get("cbSize", ctypes.sizeof(_STICKYKEYS))),
            dwFlags=int(s["dwFlags"]),
        )
    if _saved_togglekeys is None and isinstance(backup.get("toggle"), dict):
        t = backup["toggle"]
        _saved_togglekeys = _TOGGLEKEYS(
            cbSize=int(t.get("cbSize", ctypes.sizeof(_TOGGLEKEYS))),
            dwFlags=int(t["dwFlags"]),
        )
    if _saved_filterkeys is None and isinstance(backup.get("filter"), dict):
        f = backup["filter"]
        _saved_filterkeys = _FILTERKEYS(
            cbSize=int(f.get("cbSize", ctypes.sizeof(_FILTERKEYS))),
            dwFlags=int(f["dwFlags"]),
            iWaitMSec=int(f.get("iWaitMSec", 0)),
            iDelayMSec=int(f.get("iDelayMSec", 0)),
            iRepeatMSec=int(f.get("iRepeatMSec", 0)),
            iBounceMSec=int(f.get("iBounceMSec", 0)),
        )


def _disable_accessibility_shortcuts() -> None:
    global _saved_stickykeys, _saved_togglekeys, _saved_filterkeys
    user32 = ctypes.windll.user32
    log = logging.getLogger("MajestyGuard.UI")
    try:
        # Recover any leftover originals from a prior crash before reading live state.
        _load_accessibility_backup_into_memory()

        sk = _STICKYKEYS(cbSize=ctypes.sizeof(_STICKYKEYS))
        sk_ok = bool(user32.SystemParametersInfoW(SPI_GETSTICKYKEYS, ctypes.sizeof(sk), ctypes.byref(sk), 0))
        if sk_ok and _saved_stickykeys is None:
            _saved_stickykeys = _STICKYKEYS(cbSize=sk.cbSize, dwFlags=sk.dwFlags)
        elif not sk_ok:
            log.warning("SPI_GETSTICKYKEYS failed; leaving StickyKeys unmodified.")

        tk = _TOGGLEKEYS(cbSize=ctypes.sizeof(_TOGGLEKEYS))
        tk_ok = bool(user32.SystemParametersInfoW(SPI_GETTOGGLEKEYS, ctypes.sizeof(tk), ctypes.byref(tk), 0))
        if tk_ok and _saved_togglekeys is None:
            _saved_togglekeys = _TOGGLEKEYS(cbSize=tk.cbSize, dwFlags=tk.dwFlags)
        elif not tk_ok:
            log.warning("SPI_GETTOGGLEKEYS failed; leaving ToggleKeys unmodified.")

        fk = _FILTERKEYS(cbSize=ctypes.sizeof(_FILTERKEYS))
        fk_ok = bool(user32.SystemParametersInfoW(SPI_GETFILTERKEYS, ctypes.sizeof(fk), ctypes.byref(fk), 0))
        if fk_ok and _saved_filterkeys is None:
            _saved_filterkeys = _FILTERKEYS(
                cbSize=fk.cbSize, dwFlags=fk.dwFlags, iWaitMSec=fk.iWaitMSec,
                iDelayMSec=fk.iDelayMSec, iRepeatMSec=fk.iRepeatMSec, iBounceMSec=fk.iBounceMSec,
            )
        elif not fk_ok:
            log.warning("SPI_GETFILTERKEYS failed; leaving FilterKeys unmodified.")

        payload = _serialize_accessibility_state()
        if payload:
            _write_accessibility_backup(payload)

        if sk_ok:
            sk.dwFlags &= ~_HOTKEYACTIVE_BIT
            user32.SystemParametersInfoW(SPI_SETSTICKYKEYS, ctypes.sizeof(sk), ctypes.byref(sk), _SPIF_SENDCHANGE)
        if tk_ok:
            tk.dwFlags &= ~_HOTKEYACTIVE_BIT
            user32.SystemParametersInfoW(SPI_SETTOGGLEKEYS, ctypes.sizeof(tk), ctypes.byref(tk), _SPIF_SENDCHANGE)
        if fk_ok:
            fk.dwFlags &= ~_HOTKEYACTIVE_BIT
            user32.SystemParametersInfoW(SPI_SETFILTERKEYS, ctypes.sizeof(fk), ctypes.byref(fk), _SPIF_SENDCHANGE)
    except Exception:
        log.warning(
            "Disabling accessibility-shortcut hotkeys (Sticky/Toggle/Filter "
            "Keys) failed - proceeding with the lock anyway since the "
            "primary lockdown (overlay, cursor clip, input hooks) does not "
            "depend on this.", exc_info=True,
        )
        # Still never let this block the actual lock from engaging.


def _restore_accessibility_shortcuts() -> None:
    global _saved_stickykeys, _saved_togglekeys, _saved_filterkeys
    user32 = ctypes.windll.user32
    log = logging.getLogger("MajestyGuard.UI")
    all_ok = True
    try:
        _load_accessibility_backup_into_memory()
        if _saved_stickykeys is not None:
            if not user32.SystemParametersInfoW(SPI_SETSTICKYKEYS, ctypes.sizeof(_saved_stickykeys), ctypes.byref(_saved_stickykeys), _SPIF_SENDCHANGE):
                all_ok = False
        if _saved_togglekeys is not None:
            if not user32.SystemParametersInfoW(SPI_SETTOGGLEKEYS, ctypes.sizeof(_saved_togglekeys), ctypes.byref(_saved_togglekeys), _SPIF_SENDCHANGE):
                all_ok = False
        if _saved_filterkeys is not None:
            if not user32.SystemParametersInfoW(SPI_SETFILTERKEYS, ctypes.sizeof(_saved_filterkeys), ctypes.byref(_saved_filterkeys), _SPIF_SENDCHANGE):
                all_ok = False
        if not all_ok:
            log.warning("Restoring one or more accessibility-shortcut flags returned FALSE.")
    except Exception:
        all_ok = False
        log.warning(
            "Restoring accessibility-shortcut hotkeys after unlock failed - "
            "Sticky/Toggle/Filter Keys shortcuts may remain suppressed "
            "until next login or a manual toggle in Windows Settings.",
            exc_info=True,
        )
    finally:
        if all_ok:
            _saved_stickykeys = _saved_togglekeys = _saved_filterkeys = None
            _remove_accessibility_backup()


def recover_accessibility_after_crash() -> None:
    """UI start-up: restore accessibility hotkey flags if a previous lock crashed."""
    if _read_accessibility_backup():
        _restore_accessibility_shortcuts()


def _hook_thread_func():
    global _kb_hook_id, _kb_callback_ref, _mouse_hook_id, _mouse_callback_ref, _hook_thread_stop
    import time as _time
    log = logging.getLogger("MajestyGuard.UI")
    owner = threading.current_thread()
    with _hook_lock:
        if owner is not _hook_thread:
            return
        if _hook_thread_stop:
            if _hooks_ready is not None:
                _hooks_ready.set()
            return
        _kb_callback_ref = HOOKPROC(_keyboard_ll_callback)
        _kb_hook_id = ctypes.windll.user32.SetWindowsHookExW(
            WH_KEYBOARD_LL, _kb_callback_ref, None, 0
        )

        if not _kb_hook_id:
            _kb_err = ctypes.windll.kernel32.GetLastError()
            log.error(
                "Keyboard hook install FAILED - SetWindowsHookExW(WH_KEYBOARD_LL) "
                "returned NULL (GetLastError=%d). Keyboard input will NOT be "
                "blocked while locked.", _kb_err,
            )

        _mouse_callback_ref = HOOKPROC(_mouse_ll_callback)
        _mouse_hook_id = ctypes.windll.user32.SetWindowsHookExW(
            WH_MOUSE_LL, _mouse_callback_ref, None, 0
        )
        if not _mouse_hook_id:
            _mouse_err = ctypes.windll.kernel32.GetLastError()
            log.error(
                "Mouse hook install FAILED - SetWindowsHookExW(WH_MOUSE_LL) "
                "returned NULL (GetLastError=%d). Mouse-click blocking will NOT "
                "be active (cursor-position clamp via ClipCursor is separate "
                "and unaffected).", _mouse_err,
            )

    if _hooks_ready is not None:
        _hooks_ready.set()

    msg = ctypes.wintypes.MSG()
    _last_hook_refresh = _time.monotonic()
    try:
        while not _hook_thread_stop and owner is _hook_thread:
            if ctypes.windll.user32.PeekMessageW(
                ctypes.byref(msg), None, 0, 0, 1
            ):
                ctypes.windll.user32.TranslateMessage(ctypes.byref(msg))
                ctypes.windll.user32.DispatchMessageW(ctypes.byref(msg))
            else:
                _time.sleep(0.01)
            now = _time.monotonic()
            if _overlay_locked and not _hook_thread_stop and (now - _last_hook_refresh) >= 5.0:
                _last_hook_refresh = now
                with _hook_lock:
                    if owner is not _hook_thread or _hook_thread_stop or not _overlay_locked:
                        continue
                    try:
                        kb_cb = _kb_callback_ref
                        if kb_cb is not None:
                            new_kb = ctypes.windll.user32.SetWindowsHookExW(
                                WH_KEYBOARD_LL, kb_cb, None, 0
                            )
                            if new_kb:
                                old_kb = _kb_hook_id
                                _kb_hook_id = new_kb
                                if old_kb:
                                    ctypes.windll.user32.UnhookWindowsHookEx(old_kb)
                        mouse_cb = _mouse_callback_ref
                        if mouse_cb is not None:
                            new_mouse = ctypes.windll.user32.SetWindowsHookExW(
                                WH_MOUSE_LL, mouse_cb, None, 0
                            )
                            if new_mouse:
                                old_mouse = _mouse_hook_id
                                _mouse_hook_id = new_mouse
                                if old_mouse:
                                    ctypes.windll.user32.UnhookWindowsHookEx(old_mouse)
                    except Exception:
                        pass
    finally:
        with _hook_lock:
            if owner is _hook_thread:
                if _kb_hook_id:
                    try:
                        ctypes.windll.user32.UnhookWindowsHookEx(_kb_hook_id)
                    except Exception:
                        pass
                    _kb_hook_id = None
                if _mouse_hook_id:
                    try:
                        ctypes.windll.user32.UnhookWindowsHookEx(_mouse_hook_id)
                    except Exception:
                        pass
                    _mouse_hook_id = None


_gesture_guard = None
_overlay_hwnd = 0


def _engage_gestures(overlay) -> None:
    """Touchpad gestures bypass the input hooks (they are shell-level), so they are
    switched off for the duration of the lock and the overlay follows desktop switches."""
    global _gesture_guard, _overlay_hwnd
    import logging
    log = logging.getLogger("MajestyGuard.UI")
    try:
        if overlay is not None:
            _overlay_hwnd = int(overlay.winId())
    except Exception:
        _overlay_hwnd = 0
    try:
        if _gesture_guard is None:
            from gesture_guard import GestureGuard
            _gesture_guard = GestureGuard()
        if not _gesture_guard.engage():
            log.warning("Touchpad gestures could not be disabled; Task View gestures may work while locked")
    except Exception:
        log.warning("Touchpad gesture lock failed", exc_info=True)


def _restore_gestures() -> None:
    global _overlay_hwnd
    _overlay_hwnd = 0
    try:
        if _gesture_guard is not None:
            _gesture_guard.restore()
    except Exception:
        import logging
        logging.getLogger("MajestyGuard.UI").warning("Restoring touchpad gestures failed", exc_info=True)


def recover_gestures_after_crash() -> None:
    """UI start-up: undo a gesture lock left behind by a crashed previous lock."""
    try:
        from gesture_guard import GestureGuard
        GestureGuard().recover_after_crash()
    except Exception:
        pass


def _coverage_points(bounds):
    """Physical pixels on a single display, including side panels and Start."""
    left, top, right, bottom = bounds
    w, h = max(0, right - left - 1), max(0, bottom - top - 1)
    return [(left + int(w * x), top + int(h * y)) for x in (.04, .5, .96)
            for y in (.09, .5, .88)]


def _field_size(width: int, height: int, *, constrained: bool) -> tuple[int, int]:
    # This bitmap contains only a diffuse light field. HUD and lettering
    # render separately at native resolution, even on a large display wall.
    budget = 800_000 if constrained else 3_000_000
    ratio = min(1., math.sqrt(budget / max(1, width * height)))
    return max(16, int(width * ratio)), max(16, int(height * ratio))


def _surface_obscured() -> bool:
    """Sample window ownership only. Never read another application's content."""
    if QGuiApplication.platformName() != "windows":
        return False
    try:
        import win32api
        import win32gui
        import win32process

        pid = os.getpid()
        displays = win32api.EnumDisplayMonitors()
        for _, _, bounds in displays:
            for point in _coverage_points(bounds):
                window = win32gui.WindowFromPoint(point)
                if not window or win32process.GetWindowThreadProcessId(window)[1] != pid:
                    return True
        return not displays
    except Exception:
        # Unknown coverage must not be presented as confirmed coverage.
        return True


def _install_hooks(overlay=None) -> None:
    global _overlay_locked, _mouse_locked, _hook_thread, _hook_thread_stop, _hooks_ready, _active_overlay
    if (_overlay_locked and _mouse_locked and _active_overlay is overlay
            and _hook_thread is not None and not _hook_thread_stop and _hook_thread.is_alive()):
        return
    if not _overlay_locked:
        _blocked_keydowns.clear()
        _held_allowlist_keys.clear()
    _overlay_locked = True
    _mouse_locked = True
    _active_overlay = overlay
    ready = None
    with _hook_lock:
        # The pump owns both handles and retries partial installation itself.
        # A missing handle must not cause a second pump on every heartbeat.
        if _hook_thread_stop or _hook_thread is None or not _hook_thread.is_alive():
            _hook_thread_stop = False
            ready = _hooks_ready = threading.Event()
            _hook_thread = threading.Thread(target=_hook_thread_func, name="mg-input-hook", daemon=True)
            _hook_thread.start()
    _engage_cursor_lock()
    _disable_accessibility_shortcuts()
    _engage_gestures(overlay)
    if ready is not None and not ready.wait(timeout=1.0):
        logging.getLogger("MajestyGuard.UI").error(
            "Input hook thread did not confirm installation within 1s - "
            "keyboard/mouse-click blocking may not be active yet. Overlay "
            "display and cursor-position lock remain engaged regardless."
        )


def _uninstall_hooks() -> None:
    global _kb_hook_id, _kb_callback_ref, _mouse_hook_id, _mouse_callback_ref
    global _overlay_locked, _mouse_locked, _hook_thread_stop, _hook_thread, _active_overlay
    if not (_overlay_locked or _mouse_locked or _hook_thread or _kb_hook_id or _mouse_hook_id):
        return
    _overlay_locked = False
    _mouse_locked = False
    _active_overlay = None
    _blocked_keydowns.clear()
    _held_allowlist_keys.clear()
    _hook_thread_stop = True
    for release in (_release_cursor_lock, _restore_accessibility_shortcuts, _restore_gestures):
        try:
            release()
        except Exception:
            logging.getLogger("MajestyGuard.UI").exception("Could not finish %s", release.__name__)

    with _hook_lock:
        kb_id = _kb_hook_id
        _kb_hook_id = None
        mouse_id = _mouse_hook_id
        _mouse_hook_id = None
        t = _hook_thread

    # Unhook Windows hook handles first while Python callback references remain strongly held
    if kb_id is not None:
        try:
            ctypes.windll.user32.UnhookWindowsHookEx(kb_id)
        except Exception:
            pass
    if mouse_id is not None:
        try:
            ctypes.windll.user32.UnhookWindowsHookEx(mouse_id)
        except Exception:
            pass

    # Join hook message pump thread to guarantee no incoming events are processed
    if t is not None and t.is_alive():
        try:
            t.join(timeout=1.0)
        except Exception:
            pass

    with _hook_lock:
        _retired_hook_callbacks[:] = [
            entry for entry in _retired_hook_callbacks if entry[0] is not None and entry[0].is_alive()
        ]
        if t is not None and t.is_alive():
            logging.getLogger("MajestyGuard.UI").warning(
                "Hook thread did not exit within 1s; keeping callback references alive to prevent UAF."
            )
            _retired_hook_callbacks.append((t, _kb_callback_ref, _mouse_callback_ref))
        else:
            _hook_thread = None
            # Safely release GC references to callback wrappers only after thread is dead
            _kb_callback_ref = None
            _mouse_callback_ref = None



# Legacy aliases for backward compat with tests
_install_keyboard_hook = _install_hooks
_uninstall_keyboard_hook = _uninstall_hooks


def _atexit_release_all():
    _uninstall_hooks()


atexit.register(_atexit_release_all)


# Manual-lock entrance, in seconds after the lock. Paint only: the surface is
# opaque and the keys work from the first frame.
_INTRO_SETTLE_S = 0.65
_INTRO_BLOOM_S = 0.45
_INTRO_RING = (0.06, 0.46)  # delay, duration
# part: (delay, duration, starting offset in layout px; negative drops from above)
_INTRO_ARRIVALS = {
    "card": (0.08, 0.34, 18.0),
    "status": (0.18, 0.28, -10.0),
    "space": (0.24, 0.30, 14.0),
    "tab": (0.32, 0.30, 14.0),
    "brand": (0.34, 0.30, 8.0),
}


def _ease_out(age: float, delay: float, duration: float) -> float:
    t = min(1.0, max(0.0, (age - delay) / duration))
    return 1.0 - (1.0 - t) ** 3


class _BackdropResults(QObject):
    """Worker-owned delivery survives widget teardown; Qt disconnects the receiver."""
    ready = pyqtSignal(QImage, object, int, int)


class SoftLockOverlay(QWidget):
    """Fullscreen, topmost, frameless glass shield for desktop soft-lock."""
    hook_space_pressed = pyqtSignal()
    hook_tab_pressed = pyqtSignal()

    def __init__(self, on_verify_requested=None, on_windows_lock_used=None, *, signin_on_overlay=False,
                 guarded_overlay=False):
        super().__init__()
        self._backdrops = _BackdropResults()
        self._backdrops.ready.connect(self._apply_backdrop)
        self._render_id = 0
        self._backdrop_thread = None
        self._lens_src = None
        self._lens_scale = .5
        self._lens_cache: dict = {}
        self._tick_count = 0
        self._widget_keys: set[int] = set()
        self.hook_space_pressed.connect(self._on_space_pressed, Qt.ConnectionType.QueuedConnection)
        # Every manual Windows handoff needs a deliberate second press.
        self._tab_gate = TabConfirmGate()
        self.hook_tab_pressed.connect(self._on_tab_pressed, Qt.ConnectionType.QueuedConnection)
        self._state: IslandState = get_state("idle")
        self._on_verify_requested = on_verify_requested
        self._on_windows_lock_used = on_windows_lock_used
        self._signin_on_overlay = signin_on_overlay
        self._guarded_overlay = guarded_overlay and not signin_on_overlay
        self._guard_warning_since = None
        self._guard_handoff_sent = False
        self._background = QPixmap()
        self._noise_image = self._build_noise_texture()
        self._noise = QPixmap.fromImage(self._noise_image)
        self._phase = 0.0
        self._reduce_motion = os.environ.get("MG_UI_REDUCE_MOTION") == "1"
        self._opacity_value = 0.0
        self._allow_close = False
        self._lock_shown_at = None
        self._manual_intro_at = None
        self._intro_age = None  # set for the duration of one entrance paint
        self._backdrop_start = None
        self._windows_lock_retry_at = 0.0
        self._windows_lock_requested = False
        self._windows_failure_until = 0.0
        self._worker_gone = False
        self._lock_generation = 0
        self._dissolve_generation = -1
        self._last_win32_reassert_at = 0.0

        # The mouse is pinned while locked, so there are no buttons: the SPACE and
        # TAB key caps are painted and driven by the keyboard hook alone.
        self._key_flash: dict = {}
        self._state_changed_at = time.monotonic()
        self._layout_cache = None
        self._desktop_follower = None
        self._desktop_follower_init_attempted = False
        self._last_desktop_check = 0.0
        self._desktop_changed_while_locked = False
        self._input_away = False
        self._surface_obscured = False
        self._last_reduced_paint_sec = -1
        self._connected_screens = {}

        self._setup_window()
        self._setup_motion()
        self._fit_virtual_screen()
        self._preview = QPixmap.fromImage(self._ambient_image(288, 288 * self.height() // max(1, self.width())))

        app = QGuiApplication.instance()
        if app is not None:
            app.screenAdded.connect(self._on_screen_changed)
            app.screenRemoved.connect(self._on_screen_changed)
            app.primaryScreenChanged.connect(self._on_screen_changed)
            self._connect_screen_signals()

    def _connect_screen_signals(self) -> None:
        # Geometry signals pass a QRect, not a screen. Enumerate the current
        # screens so removed devices and temporary rectangles cannot accumulate.
        screens = {id(screen): screen for screen in QGuiApplication.screens()}
        for key, screen in screens.items():
            if key not in self._connected_screens:
                screen.geometryChanged.connect(self._on_screen_changed)
                screen.virtualGeometryChanged.connect(self._on_screen_changed)
        self._connected_screens = screens

    def _on_screen_changed(self, *args) -> None:
        self._connect_screen_signals()
        screen = QGuiApplication.primaryScreen()
        if self.isFullScreen() and screen and screen.virtualGeometry() != screen.geometry():
            self.setWindowState(self.windowState() & ~Qt.WindowState.WindowFullScreen)
        self._fit_virtual_screen()
        height = max(1, min(1152, 288 * self.height() // max(1, self.width())))
        if self._preview.height() != height:
            self._preview = QPixmap.fromImage(self._ambient_image(288, height))
        self._layout_cache = None
        self._lens_cache.clear()
        if self.isVisible() and self._state.name in _LOCK_NAMES:
            self._schedule_backdrop()
            self.update()

    def _schedule_backdrop(self):
        # Discard any queued result for the previous geometry immediately.
        self._render_id += 1
        if not self._backdrop_timer.isActive():
            self._backdrop_timer.start(0)

    def _render_if_locked(self):
        if self.isVisible() and self._state.name in _LOCK_NAMES:
            if self._backdrop_thread is not None and self._backdrop_thread.is_alive():
                self._backdrop_timer.start(50)
                return
            self._capture_background()

    def _setup_window(self) -> None:
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_AcceptTouchEvents, True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.ArrowCursor)

    def _setup_motion(self) -> None:
        self._backdrop_timer = QTimer(self, singleShot=True)
        self._backdrop_timer.timeout.connect(self._render_if_locked)
        self._timer = QTimer(self)
        self._timer.setInterval(250 if self._reduce_motion else 33)
        self._timer.timeout.connect(self._tick)

        self._fade = QPropertyAnimation(self, b"overlayOpacity", self)
        self._fade.setDuration(90 if self._reduce_motion else 260)
        self._fade.setEasingCurve(QEasingCurve.Type.OutCubic)

        self._dissolve_anim = QPropertyAnimation(self, b"overlayOpacity", self)
        self._dissolve_anim.setDuration(120 if self._reduce_motion else 600)
        self._dissolve_anim.setEasingCurve(QEasingCurve.Type.OutCubic)

    def _fit_virtual_screen(self) -> None:
        # Cover the full desktop, including the taskbar area, with our own
        # window. Never change the visibility of Explorer or other apps.
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        rect = screen.virtualGeometry()
        self.setMinimumSize(rect.size())
        self.setGeometry(rect)

    def _hud_rect(self) -> QRect:
        """Return primary-screen bounds in local widget coordinates so HUD elements
        never split across a multi-monitor bezel while the glass spans virtualGeometry."""
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return self.rect()
        vrect = screen.virtualGeometry()
        prect = screen.geometry()
        if vrect.width() <= 0 or vrect.height() <= 0:
            return self.rect()
        return QRect(
            prect.x() - vrect.x(),
            prect.y() - vrect.y(),
            prect.width(),
            prect.height(),
        )

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._layout_cache = None

    def _force_topmost(self) -> None:
        if self._input_away or QGuiApplication.platformName() != "windows":
            return
        try:
            ctypes.windll.user32.SetWindowPos(
                int(self.winId()),
                -1,  # HWND_TOPMOST
                0,
                0,
                0,
                0,
                0x0001 | 0x0002 | 0x0010 | 0x0040,
            )
        except Exception:
            pass

    def _set_capture_protection(self, enabled: bool) -> None:
        """Apply WDA_MONITOR while locked so external screen-capture / screen-share
        tools cannot record the desktop or lock overlay."""
        try:
            user32 = ctypes.windll.user32
            affinity_fn = user32.SetWindowDisplayAffinity
            try:
                affinity_fn.argtypes = [wintypes.HWND, wintypes.DWORD]
                affinity_fn.restype = wintypes.BOOL
            except AttributeError:
                pass
            hwnd = int(self.winId())
            affinity = WDA_MONITOR if enabled else WDA_NONE
            ok = affinity_fn(hwnd, affinity)
            if not ok:
                app = QGuiApplication.instance()
                if app is None or app.platformName() != "offscreen":
                    logging.getLogger("MajestyGuard.UI").debug(
                        "SetWindowDisplayAffinity(%s) returned FALSE", enabled
                    )
        except Exception:
            pass

    def _show_locked_surface(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is not None and screen.virtualGeometry() != screen.geometry():
            self._fit_virtual_screen()
            self.show()
            self._fit_virtual_screen()
        else:
            self.showFullScreen()
            self._fit_virtual_screen()

    def _follow_current_virtual_desktop(self) -> None:
        if self._desktop_follower is None:
            app = QGuiApplication.instance()
            if app is not None and app.platformName() == "offscreen":
                return
            if self._desktop_follower_init_attempted:
                return
            self._desktop_follower_init_attempted = True
            try:
                from vdesktop_guard import DesktopFollower
                self._desktop_follower = DesktopFollower.create()
            except Exception:
                self._desktop_follower = None
        if self._desktop_follower is not None:
            try:
                if self._desktop_follower.follow(int(self.winId())):
                    if not self._desktop_changed_while_locked:
                        logging.getLogger("MajestyGuard.UI").warning(
                            "Virtual desktop changed while covered; gesture isolation not confirmed"
                        )
                    self._desktop_changed_while_locked = True
                    self.update()
                    if _gesture_guard is not None:
                        _gesture_guard.recheck()
            except Exception:
                pass

    def apply_state(self, state: IslandState) -> None:
        was_locked = self._state.name in _LOCK_NAMES
        if (state.name != "locked_passive"
                or state.detail not in ("manual_lock", "", "Press Space to verify")):
            self._manual_intro_at = None
        if state.name not in _LOCK_NAMES:
            self._widget_keys.clear()
            self._windows_failure_until = 0.0
            self._windows_lock_requested = False
            self._windows_lock_retry_at = 0.0
        elif state.name == "verifying_lock" and time.monotonic() >= self._windows_lock_retry_at:
            self._windows_failure_until = 0.0
            self._windows_lock_requested = False
        if state.name != self._state.name:
            self._tab_gate.reset()
            self._state_changed_at = time.monotonic()
        if state.name == self._state.name and self.isVisible():
            changed = self._state != state
            self._state = state
            # Only a lock-family repeat re-asserts lock ownership. The daemon
            # broadcasts "active" on every ACTIVE frame, and those repeats land
            # while the 600ms unlock dissolve is still running; treating them
            # as a lock refresh cancelled the dissolve and reinstalled the
            # input hooks, re-locking the desktop after a successful unlock.
            if state.name in _LOCK_NAMES:
                self._resume_lock_state(new_lock=False)
                self._set_capture_protection(True)
                self._force_topmost()
                self.raise_()
                if changed:
                    self.update()
            return
        self._state = state
        if state.name in _LOCK_NAMES:
            entering_lock = not self.isVisible()
            new_session = entering_lock or not was_locked
            self._resume_lock_state(new_lock=new_session)
            if entering_lock:
                if state.detail == "manual_lock" and not self._reduce_motion and not self._signin_on_overlay:
                    self._manual_intro_at = time.monotonic()
                self._opacity_value = 0.0  # Reset opacity before showing to avoid one-frame flash
                self._fit_virtual_screen()
                # Show first, then render the synthetic glass field off-thread.
                self._show_locked_surface()
                self._set_capture_protection(True)
                self.repaint()
                self._force_topmost()
                self.raise_()
                self.activateWindow()
                self.setFocus(Qt.FocusReason.ActiveWindowFocusReason)
                self._animate_opacity(0.0, 1.0)
                self._schedule_backdrop()

                self._lock_shown_at = time.monotonic()
                self._state_changed_at = self._lock_shown_at
            else:
                self._set_capture_protection(True)
                self._force_topmost()
                self.raise_()
                self.activateWindow()
                self.setFocus(Qt.FocusReason.ActiveWindowFocusReason)
            # During an unlock fade the window is still visible, but a new lock
            # decision must honor the chosen destination exactly once.
            if new_session and self._signin_on_overlay:
                self._use_windows_lock()
            self.update()
            return

        if self.isVisible() or was_locked:
            self.dissolve()

    def _resume_lock_state(self, *, new_lock: bool) -> None:
        """Cancel an obsolete unlock animation and restore lock ownership."""
        relocking = self._dissolve_anim.state() != QAbstractAnimation.State.Stopped
        if new_lock or relocking:
            self._lock_generation += 1
            self._desktop_changed_while_locked = False
            self._input_away = False
            self._surface_obscured = False
            self._guard_warning_since = None
            self._guard_handoff_sent = False
        if relocking:
            self._dissolve_anim.stop()
            self._animate_opacity(self._opacity_value, 1.0)
            if self._background.isNull():
                self._schedule_backdrop()
        if not self._timer.isActive():
            self._timer.start()
        _install_hooks(self)
        if self.isVisible():
            self._set_capture_protection(True)
        if new_lock:
            _apply_background_activity()

    @staticmethod
    def _ambient_image(w: int, h: int) -> QImage:
        """Content-free lock backdrop (generated pastel field; solid fallback)."""
        w, h = max(16, int(w)), max(16, int(h))
        try:
            if _glass is not None and _glass.glass_available():
                arr = _glass.build_ambient(w, h)
                return QImage(arr.data, w, h, w * 3, QImage.Format.Format_BGR888).copy()
        except Exception:
            pass
        img = QImage(w, h, QImage.Format.Format_RGB32)
        img.fill(QColor(233, 237, 243))
        return img

    def _capture_background(self) -> None:
        self._backdrop_start = None
        self._render_id += 1
        render_id = self._render_id
        results = self._backdrops
        capture_generation = self._lock_generation
        self._lens_src = None          # never refract a previous lock's desktop
        self._lens_cache.clear()
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            self._background = QPixmap()
            return
        rect = screen.virtualGeometry()
        # Privacy: the real screen is never read. The lock backdrop is a
        # generated light field, so nothing of the desktop behind it (colours,
        # windows, layout) can show through. Apps keep running underneath.
        noise_image = self._noise_image
        self._background = QPixmap()

        def _worker():
            try:
                if render_id != self._render_id:
                    return
                try:
                    import psutil
                    constrained = psutil.virtual_memory().available < 1024**3
                except Exception:
                    constrained = True
                width, height = _field_size(rect.width(), rect.height(), constrained=constrained)
                shot_image = SoftLockOverlay._ambient_image(width, height)
                if shot_image.isNull():
                    return
                lens_src = None
                if not constrained and _glass is not None and _glass.glass_enabled():
                    try:
                        # What the glass lenses refract: the generated field at half
                        # resolution, lightly softened so rims stay crisp.
                        half = shot_image.scaled(
                            width // 2,
                            height // 2,
                            Qt.AspectRatioMode.IgnoreAspectRatio,
                            Qt.TransformationMode.SmoothTransformation,
                        )
                        bgr = _glass.qimage_to_bgr(half)
                        bgr = _glass.cv2.GaussianBlur(bgr, (0, 0), 1.1)
                        lens_src = _glass.cv2.convertScaleAbs(bgr, alpha=.96, beta=8.)
                    except Exception as lens_exc:
                        import logging
                        logging.getLogger("MajestyGuard.UI").warning("Glass backdrop unavailable: %s", lens_exc)
                        lens_src = None

                # Static layer: the generated field, a light veil for text
                # contrast, a top highlight, a bottom shade and film grain.
                cache = QImage(shot_image.size(), QImage.Format.Format_ARGB32)
                if cache.isNull() or render_id != self._render_id:
                    return
                cache.fill(Qt.GlobalColor.transparent)
                painter = QPainter(cache)
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                painter.drawImage(0, 0, shot_image)
                r = QRect(0, 0, cache.width(), cache.height())
                painter.fillRect(r, QColor(248, 250, 255, 30))
                top = QLinearGradient(0.0, 0.0, 0.0, float(r.height()))
                top.setColorAt(0.0, QColor(255, 255, 255, 84))
                top.setColorAt(0.20, QColor(255, 255, 255, 0))
                top.setColorAt(0.80, QColor(40, 50, 80, 0))
                top.setColorAt(1.0, QColor(40, 50, 80, 38))
                painter.fillRect(r, top)
                painter.fillRect(QRectF(0.0, 0.0, float(r.width()), 1.5), QColor(255, 255, 255, 150))
                if noise_image is not None and not noise_image.isNull():
                    painter.save()
                    painter.setOpacity(0.08)
                    painter.fillRect(r, QBrush(noise_image))
                    painter.restore()
                painter.end()
                results.ready.emit(cache, lens_src, capture_generation, render_id)
            except Exception as e:
                import logging
                logging.getLogger("MajestyGuard.UI").error("Asynchronous background render failed: %s", e)

        import threading
        try:
            self._backdrop_thread = threading.Thread(target=_worker, name="mg-bg-blur", daemon=True)
            self._backdrop_thread.start()
        except (RuntimeError, MemoryError):
            self._backdrop_thread = None
            logging.getLogger("MajestyGuard.UI").warning("Using lightweight lock backdrop")

    @pyqtSlot(QImage, object, int, int)
    def _apply_backdrop(self, image, src, capture_generation, render_id):
        if render_id != self._render_id:
            return
        self._on_background_ready(image, capture_generation)
        if src is not None:
            self._lens_scale = src.shape[1] / max(1, self.width())
            self._on_lens_source_ready(src, capture_generation)

    def _on_background_ready(self, image: QImage, capture_generation: int) -> None:
        # Rendering happens off-thread. Never let a delayed lock backdrop
        # repaint the window after its owner has already been verified.
        if (
            capture_generation != self._lock_generation
            or self._state.name not in _LOCK_NAMES
            or self._dissolve_anim.state() != QAbstractAnimation.State.Stopped
        ):
            return
        self._background = QPixmap.fromImage(image)
        if not self._reduce_motion:
            ready = time.monotonic()
            # Smoothly blend the rendered glass right behind the entrance sweep.
            self._backdrop_start = (max(ready, self._manual_intro_at + .06)
                                    if self._manual_intro_at is not None else ready)
        self.update()

    def _on_lens_source_ready(self, src, capture_generation: int) -> None:
        if (
            capture_generation != self._lock_generation
            or self._state.name not in _LOCK_NAMES
            or self._dissolve_anim.state() != QAbstractAnimation.State.Stopped
        ):
            return
        self._lens_src = src
        self._lens_cache.clear()
        self.update()
        for child in self.findChildren(QWidget):   # the island repaints with glass
            if child.isWindow():
                child.update()

    def lens_backdrop_for(self, global_pos):
        """(backdrop, local_x, local_y, scale) for a child window's top-left, or None
        when there is no lock backdrop to refract (not locked / not ready)."""
        if (
            self._lens_src is None
            or not self.isVisible()
            or self._state.name not in _LOCK_NAMES
        ):
            return None
        p = self.mapFromGlobal(global_pos)
        return self._lens_src, p.x(), p.y(), self._lens_scale

    def _lens_image(self, rect: QRectF, radius: float, **kw):
        """Cached refractive lens QImage for ``rect`` (integer-snapped), or None."""
        if self._lens_src is None or _glass is None or not _glass.glass_enabled():
            return None
        x, y = int(round(rect.left())), int(round(rect.top()))
        w, h = int(round(rect.width())), int(round(rect.height()))
        if w < 4 or h < 4:
            return None
        key = (x, y, w, h, round(radius, 1), tuple(sorted(kw.items())))
        img = self._lens_cache.get(key)
        if img is None:
            try:
                arr = _glass.render_lens(self._lens_src, x, y, w, h, radius, scale=self._lens_scale, **kw)
                img = _glass.bgra_to_qimage(arr)
            except Exception:
                return None
            if len(self._lens_cache) >= 12:
                self._lens_cache.clear()
            self._lens_cache[key] = img
        return img

    def _draw_lens(self, painter: QPainter, rect: QRectF, radius: float, **kw) -> bool:
        img = self._lens_image(rect, radius, **kw)
        if img is None:
            return False
        painter.drawImage(int(round(rect.left())), int(round(rect.top())), img)
        return True

    @staticmethod
    def _build_noise_texture() -> QImage:
        import numpy as np
        h = w = 192
        ys, xs = np.meshgrid(np.arange(h), np.arange(w), indexing="ij")
        seed = (xs * 73856093) ^ (ys * 19349663) ^ 0xA7C15
        value = (seed ^ (seed >> 11) ^ (seed >> 23)) & 0xFF
        alpha = (1 + (value % 6)).astype(np.uint8)
        shade = np.where(value > 127, 255, 232).astype(np.uint8)
        # Build ARGB32 buffer
        argb = (alpha.astype(np.uint32) << 24) | (shade.astype(np.uint32) << 16) \
             | (shade.astype(np.uint32) << 8) | shade.astype(np.uint32)
        # Ensure QImage owns its memory using .copy()
        return QImage(argb.tobytes(), w, h, QImage.Format.Format_ARGB32).copy()

    def dissolve(self) -> None:
        # The unlock decision is already final by the time this runs. Restore
        # desktop ownership before the visual exit, then let the glass fade as
        # a purely cosmetic last step.
        self._backdrop_timer.stop()
        self._set_capture_protection(False)
        if not self.isVisible():
            self._timer.stop()
            _uninstall_hooks()
            return
        if self._dissolve_anim.state() != QAbstractAnimation.State.Stopped:
            return
        _uninstall_hooks()
        self._fade.stop()  # avoid competing writers if a fast check ends mid-entry
        self._dissolve_generation = self._lock_generation
        self._dissolve_anim.setStartValue(self._opacity_value)
        self._dissolve_anim.setEndValue(0.0)
        try:
            self._dissolve_anim.finished.disconnect(self._hide_after_dissolve)
        except TypeError:
            pass
        self._dissolve_anim.finished.connect(self._hide_after_dissolve)
        self._dissolve_anim.start()

    def _hide_after_dissolve(self) -> None:
        try:
            self._dissolve_anim.finished.disconnect(self._hide_after_dissolve)
        except TypeError:
            pass
        if self._dissolve_generation != self._lock_generation or self._state.name in _LOCK_NAMES:
            return
        self._timer.stop()
        self.hide()
        self._background = QPixmap()
        self._lens_src = None
        self._lens_cache.clear()
        self._lock_shown_at = None
        self._manual_intro_at = None
        self._backdrop_start = None
        self.setWindowOpacity(1.0)  # reset for next show
        self._set_capture_protection(False)

    def _animate_opacity(self, start: float, end: float) -> None:
        self._fade.stop()
        self._fade.setStartValue(start)
        self._fade.setEndValue(end)
        self._fade.start()

    def _clear_chord(self) -> None:
        # Ctrl+Alt+Del can deliver key-down here but key-up on another desktop.
        _blocked_keydowns.clear()
        _held_allowlist_keys.clear()
        self._widget_keys.clear()
        self._tab_gate.reset()

    def _sync_input_desktop(self, available: bool) -> None:
        if self._input_away == (not available):
            return
        self._input_away = not available
        self._clear_chord()
        self._surface_obscured = False
        self._guard_warning_since = None
        if not available:
            if _mouse_locked and _active_overlay is self:
                _release_cursor_lock()
            return
        if self._state.name in _LOCK_NAMES and self.isVisible():
            self._force_topmost()
            self.raise_()
            self.activateWindow()
            self.setFocus(Qt.FocusReason.ActiveWindowFocusReason)
            self.update()

    def _tick(self) -> None:
        now = time.monotonic()
        if not self._reduce_motion and self._lock_shown_at is not None:
            self._phase = ((now - self._lock_shown_at) / 2.75) % 1.0
        due_win32 = (now - getattr(self, "_last_win32_reassert_at", 0.0)) >= 0.22

        if _overlay_locked and due_win32:
            self._last_win32_reassert_at = now
            self._sync_input_desktop(QGuiApplication.platformName() != "windows" or input_desktop_available())
            if self._input_away:
                return
            if _mouse_locked:
                _engage_cursor_lock()
            self._set_capture_protection(True)
            self._force_topmost()
            self.raise_()
            self._surface_obscured = _surface_obscured()
            if self._surface_obscured or not self.isActiveWindow():
                self.activateWindow()
                self.setFocus(Qt.FocusReason.ActiveWindowFocusReason)

        if self._input_away:
            return

        if _overlay_locked and self.isVisible() and (now - getattr(self, "_last_desktop_check", 0.0)) >= 0.2:
            self._last_desktop_check = now
            self._follow_current_virtual_desktop()

        if self._guarded_overlay and _overlay_locked and self.isVisible():
            self._check_guarded_handoff(now)

        if self.isVisible():
            if self._reduce_motion:
                sec = int(time.time())
                if self._opacity_value < 1.0 or sec != getattr(self, "_last_reduced_paint_sec", -1):
                    self._last_reduced_paint_sec = sec
                    self.update()
                return
            # Only the animated HUD regions change between frames (clock, aura,
            # scan sweep, corner pills); repainting the whole virtual desktop
            # at 30 fps was pure waste. A full repaint every second is a safety
            # net so nothing can stay stale.
            self._tick_count += 1
            if self._backdrop_start is not None:
                if now - self._backdrop_start >= .38:
                    self._backdrop_start = None
                self.update()
            elif self._manual_intro_at is not None or self._tick_count % 30 == 0 or self._opacity_value < 1.0:
                self.update()
            else:
                self.update(self._dynamic_region())

    def _check_guarded_handoff(self, now: float) -> None:
        # Never lock from a stale timer during the unlock dissolve. A failed
        # request keeps the overlay and manual Tab recovery, not a retry loop.
        if (not self._guarded_overlay or self._guard_handoff_sent or self._windows_lock_requested
                or self._state.name not in _LOCK_NAMES or self._state.windows_handoff_pending):
            return
        if not self._input_warning():
            self._guard_warning_since = None
            return
        if self._guard_warning_since is None:
            self._guard_warning_since = now
        # Allow the asynchronous Explorer readback and retries to finish.
        if not self._desktop_changed_while_locked and now - self._guard_warning_since < 2.0:
            return
        self._guard_handoff_sent = True
        logging.getLogger("MajestyGuard.UI").warning("Guarded overlay requesting Windows sign-in")
        self._use_windows_lock()

    def _dynamic_region(self) -> QRegion:
        region = QRegion()
        for x, y, w, h in _layout.animated_bounds(self._layout()):
            region = region.united(QRegion(QRect(int(x), int(y), int(w) + 1, int(h) + 1)))
        return region

    def _camera_fault_active(self) -> bool:
        return self._state.name == "camera_fault"

    def worker_exited(self) -> bool:
        """Keep recovery local when no worker can answer a camera request."""
        if self._state.name not in _LOCK_NAMES or self._worker_gone:
            return False
        self._worker_gone = True
        self._manual_intro_at = None
        self._state = get_state("locked_passive")
        self.update()
        return True

    def _on_tab_pressed(self) -> None:
        if self._input_away or self._state.name not in _LOCK_NAMES:
            return
        self._mark_key("TAB")
        # Windows lock is never one stray key: TAB arms, a second TAB within the window confirms.
        action = self._tab_gate.press(confirmation_required=True)
        if action == ACTION_LOCK:
            self._use_windows_lock()
        else:
            self.update()

    def _use_windows_lock(self) -> None:
        import logging

        now = time.monotonic()
        if now < self._windows_lock_retry_at:
            return
        self._windows_lock_retry_at = now + 4.0
        self._windows_failure_until = 0.0
        self._windows_lock_requested = True
        try:
            requested = bool(ctypes.windll.user32.LockWorkStation())
        except Exception:
            requested = False
        self._tab_gate.reset()
        if not requested:
            self._windows_lock_requested = False
            self._windows_failure_until = now + 4.0
            self._windows_lock_retry_at = 0.0
            logging.getLogger("MajestyGuard.UI").error(
                "Windows declined the lock request; keeping the privacy overlay up",
            )
            self._recover_after_windows_lock_failure()
            return
        # Acceptance is only a request. Keep showing the shield until the daemon
        # publishes the state transition after Windows confirms the session lock.
        if self._on_windows_lock_used and not self._worker_gone:
            self._on_windows_lock_used()
        self.update()

    def _recover_after_windows_lock_failure(self) -> None:
        self._tab_gate.reset()
        self._resume_lock_state(new_lock=False)
        self._force_topmost()
        self.raise_()
        self.activateWindow()
        self.update()

    def getOverlayOpacity(self) -> float:
        return self._opacity_value

    def setOverlayOpacity(self, value: float) -> None:
        self._opacity_value = max(0.0, min(1.0, float(value)))
        self.update()

    overlayOpacity = pyqtProperty(float, fget=getOverlayOpacity, fset=setOverlayOpacity)

    def paintEvent(self, _event) -> None:  # type: ignore[override]
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        # Entrance effects are paint-only. Never fade up through the user's
        # desktop; the authenticated dissolve still uses true transparency.
        mix = 1.
        if self._backdrop_start is not None:
            u = min(1., max(0., (time.monotonic() - self._backdrop_start) / .38))
            mix = u*u*(3. - 2.*u)
        locked = self._state.name in _LOCK_NAMES
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        if self._background.isNull() or (locked and (self._opacity_value < 1. or mix < 1.)):
            painter.setOpacity(1. if locked else self._opacity_value)
            if self._preview.isNull():
                painter.fillRect(self.rect(), QColor("#BCCADA"))
            else:
                painter.drawPixmap(self.rect(), self._preview)
        if not self._background.isNull():
            painter.setOpacity(self._opacity_value * (mix if locked else 1.))
            painter.drawPixmap(self.rect(), self._background)

        self._intro_age = None
        if self._manual_intro_at is not None and not self._reduce_motion:
            age = max(0., time.monotonic() - self._manual_intro_at)
            if age >= _INTRO_SETTLE_S:
                self._manual_intro_at = None
            else:
                self._intro_age = age
                self._paint_entrance_light(painter, age)

        painter.setOpacity(self._opacity_value)
        self._paint_clock(painter)
        for part, paint in (("status", self._paint_corner_status), ("brand", self._paint_brand_signature)):
            painter.save()
            self._arrive(painter, part)
            paint(painter)
            painter.restore()
        self._intro_age = None
        painter.end()

    def _paint_entrance_light(self, painter: QPainter, age: float) -> None:
        """Aperture bloom and one ring pulse, drawn over the opaque backdrop."""
        lay = self._layout()
        s = lay.scale
        hud = self._hud_rect()
        painter.save()
        painter.setOpacity(1.0)
        if age < _INTRO_BLOOM_S:
            ep = _ease_out(age, 0.0, _INTRO_BLOOM_S)
            center = QPointF(hud.center().x(), hud.center().y())
            bloom = QRadialGradient(center, max(hud.width(), hud.height()) * (0.16 + 0.88 * ep))
            ring_alpha = int(115 * (1. - ep) ** 1.35)
            bloom.setColorAt(0.0, QColor(255, 255, 255, int(72 * (1. - ep))))
            bloom.setColorAt(0.58, self._accent(ring_alpha))
            bloom.setColorAt(0.84, QColor(255, 255, 255, ring_alpha // 2))
            bloom.setColorAt(1.0, QColor(255, 255, 255, 0))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(bloom)
            painter.drawRect(self.rect())
        ep = _ease_out(age, *_INTRO_RING)
        if 0.0 < ep < 1.0:
            grow = 44.0 * s * ep
            pen = QPen(self._accent(int(170 * (1. - ep))), (2.4 - 1.6 * ep) * s)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(QRectF(*lay.card).adjusted(-grow, -grow, grow, grow),
                                    38.0 * s + grow, 38.0 * s + grow)
        painter.restore()

    def _arrive(self, painter: QPainter, part: str) -> None:
        """Fade and glide one HUD part in. The caller owns save() and restore()."""
        if self._intro_age is None:
            return
        delay, duration, offset = _INTRO_ARRIVALS[part]
        eased = _ease_out(self._intro_age, delay, duration)
        painter.setOpacity(painter.opacity() * eased)
        painter.translate(0.0, offset * self._layout().scale * (1. - eased))

    # ------------------------------------------------------------------ layout
    def _layout(self):
        hud = self._hud_rect()
        key = (hud.x(), hud.y(), hud.width(), hud.height())
        cached = getattr(self, "_layout_cache", None)
        if cached is None or cached[0] != key:
            cached = (key, _layout.compute(*key))
            self._layout_cache = cached
        return cached[1]

    def _accent(self, alpha: int = 255) -> QColor:
        r, g, b = _tok.accent_for("social_lock" if self._state.multiple_faces or self._state.repeated_frames else self._state.name)
        return QColor(r, g, b, alpha)

    def _ink(self, alpha: int = 255, soft: int = 0) -> QColor:
        r, g, b = (_tok.INK, _tok.INK_SOFT, _tok.INK_FAINT)[soft]
        return QColor(r, g, b, alpha)

    def _content_alpha(self) -> float:
        """0 -> 1 over 220 ms after the state changes, so copy fades in."""
        if self._reduce_motion:
            return 1.0
        return max(0.0, min(1.0, (time.monotonic() - self._state_changed_at) / 0.22))

    def _mark_key(self, key: str) -> None:
        self._manual_intro_at = None
        self._key_flash[key] = time.monotonic()
        self.update()

    def _draw_text(self, painter, rect, text, font, color, align=Qt.AlignmentFlag.AlignHCenter):
        painter.setFont(font)
        painter.setPen(color)
        text = painter.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, int(rect.width()))
        painter.drawText(rect, align | Qt.AlignmentFlag.AlignVCenter, text)

    # -------------------------------------------------------------------- card
    def _lock_message(self):
        name = self._state.name
        if not self._tab_gate.armed:
            if self._state.windows_handoff_pending:
                return "Requesting lock", self._state.detail
            if time.monotonic() < self._windows_failure_until:
                return "Lock not confirmed", "Privacy overlay only. Press TAB twice to retry."
            if self._windows_lock_requested:
                if time.monotonic() < self._windows_lock_retry_at:
                    return "Requesting lock", "Waiting for Windows sign-in."
                return "Lock not confirmed", "Privacy overlay only. Press TAB twice to retry."
            if self._worker_gone:
                return "Face check offline", "Protection stopped. Press TAB twice for Windows sign-in."
            if _overlay_locked and self._surface_obscured:
                return "Privacy overlay", self._input_warning()
            if self._state.multiple_faces:
                return "Multiple faces", "Only you should be in view for the next check."
            if self._state.repeated_frames:
                return "Repeated frames", "Turn slightly on retry, or press TAB twice for Windows sign-in."
            if self._state.models_unavailable:
                if self._state.retry_seconds:
                    return self._state.label, f"Retry in {self._state.retry_label} or press TAB twice for Windows sign-in."
                return self._state.label, "Press Space to retry or TAB twice for Windows sign-in."
            if name == "verifying_lock" and self._state.progress is not None:
                return "Checking one face", "Stay in view on your own until the check finishes."
            if (_overlay_locked and name in {"locked_passive", "soft_locked", "social_lock"}
                    and (warning := self._input_warning())):
                title = "Face not recognized" if name == "social_lock" else "Privacy overlay"
                return title, warning
        return _layout.message_for(name, self._state.detail or "", self._tab_gate.armed)

    def _paint_clock(self, painter: QPainter) -> None:
        from datetime import datetime

        lay = self._layout()
        s = lay.scale
        name = self._state.name
        now = datetime.now()
        card = QRectF(*lay.card)
        cx = lay.cx
        pulse = 0.5 + 0.5 * math.sin(self._phase * math.tau * 2.0)
        painter.save()
        painter.save()
        self._arrive(painter, "card")

        # State aura: a soft coloured glow behind the card in every non-idle state.
        if name not in {"locked_passive", "soft_locked"}:
            aura_r = card.width() * (0.60 + 0.03 * pulse)
            centre = QPointF(cx, card.center().y())
            aura = QRadialGradient(centre, aura_r)
            strong = int((46 + 26 * pulse) * self._content_alpha())
            aura.setColorAt(0.0, self._accent(strong))
            aura.setColorAt(0.62, self._accent(strong // 4))
            aura.setColorAt(1.0, QColor(255, 255, 255, 0))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(aura)
            painter.drawEllipse(centre, aura_r, aura_r * 0.50)

        radius = 38.0 * s
        tint = (255, 255, 255)
        if name not in {"locked_passive", "soft_locked"}:
            ar, ag, ab = _tok.accent_for("social_lock" if self._state.multiple_faces or self._state.repeated_frames else name)
            tint = (255 - int((255 - ar) * 0.22), 255 - int((255 - ag) * 0.22), 255 - int((255 - ab) * 0.22))
        if not self._draw_lens(painter, card, radius, tint=tint, tint_alpha=0.40, saturation=1.10, bulge=0.06):
            path = QPainterPath()
            path.addRoundedRect(card, radius, radius)
            body = QLinearGradient(card.left(), card.top(), card.left(), card.bottom())
            body.setColorAt(0.0, QColor(255, 255, 255, 150))
            body.setColorAt(1.0, QColor(240, 244, 252, 112))
            painter.fillPath(path, body)
            painter.setPen(QPen(QColor(255, 255, 255, 190), 1.0))
            painter.drawPath(path)

        # Time, left; hairline; date + state message, right.
        time_font = _font(58 * s, QFont.Weight.Light, tabular=True)
        self._draw_text(painter, QRectF(*lay.time), now.strftime("%H:%M"), time_font, self._ink(235),
                        Qt.AlignmentFlag.AlignHCenter)
        dx, dy, dw, dh = lay.divider
        painter.setPen(QPen(self._ink(30), 1.0))
        painter.drawLine(QPointF(dx, dy), QPointF(dx + dw, dy + dh))

        fade = self._content_alpha()
        self._draw_text(painter, QRectF(*lay.date), now.strftime("%A, %B %d").upper(),
                        _font(9.5 * s, QFont.Weight.DemiBold, spacing=1.4), self._ink(int(185 * fade), 1),
                        Qt.AlignmentFlag.AlignLeft)
        headline, sub = self._lock_message()
        mx, my, mw, mh = lay.message
        self._draw_text(painter, QRectF(mx, my, mw, mh * 0.42), headline,
                        _font(18 * s, QFont.Weight.DemiBold), self._ink(int(240 * fade)), Qt.AlignmentFlag.AlignLeft)
        painter.setFont(_font(10 * s, QFont.Weight.Normal))
        painter.setPen(self._ink(int(212 * fade), 1))
        painter.drawText(QRectF(mx, my + mh * 0.44, mw, mh * 0.56),
                         int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap), sub)

        self._paint_ruler(painter, lay, now)
        painter.restore()

        # Glass key blocks: the only actions on this screen (the mouse is pinned).
        space, tab = _layout.key_models(name, self._state.detail or "", self._tab_gate.armed)
        if self._worker_gone:
            space = _layout.KeyModel("SPACE", "Unavailable", "Face check offline", "dim")
        elif self._state.windows_handoff_pending:
            space = _layout.KeyModel("SPACE", "Please wait", "Windows sign-in requested", "dim")
        elif self._state.models_unavailable and self._state.retry_seconds:
            space = _layout.KeyModel("SPACE", "Please wait", "Face check unavailable", "dim")
        elif self._state.models_unavailable:
            space = _layout.KeyModel("SPACE", "Retry face check", "Reload recognition", "idle")
        elif (self._state.multiple_faces or self._state.repeated_frames) and name == "verify_failed":
            space = _layout.KeyModel("SPACE", self._state.detail, "Camera paused", "dim")
        for part, rect, model in (("space", lay.space_key, space), ("tab", lay.tab_key, tab)):
            painter.save()
            self._arrive(painter, part)
            self._paint_key(painter, QRectF(*rect), model, s)
            painter.restore()
        painter.restore()

    def _paint_ruler(self, painter: QPainter, lay, now) -> None:
        """Tick marks along the card's lower edge; the lit marker is the current second,
        the faint fill before it is the minute so far. Makes the card read as a ruler."""
        s = lay.scale
        x0, y0, w, h = lay.ruler
        step = 7.0 * s
        count = max(8, int(w // step))
        step = w / count
        frac = (now.second + (0 if self._reduce_motion else now.microsecond / 1e6)) / 60.0
        marker = x0 + w * frac
        base = y0 + h
        painter.save()
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for i in range(count + 1):
            x = x0 + i * step
            major = i % 5 == 0
            near = max(0.0, 1.0 - abs(x - marker) / (46.0 * s))
            tick_h = (h * (0.78 if major else 0.44)) + h * 0.30 * near
            if x <= marker:
                col = self._accent(int(70 + 90 * near)) if near > 0.02 else self._ink(70, 1)
            else:
                col = self._ink(46 + int(60 * near), 1)
            painter.setPen(QPen(col, 1.4 if major else 1.0))
            painter.drawLine(QPointF(x, base), QPointF(x, base - tick_h))
        glow = QRadialGradient(QPointF(marker, base - h * 0.4), 16.0 * s)
        glow.setColorAt(0.0, self._accent(120))
        glow.setColorAt(1.0, self._accent(0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(glow)
        painter.drawEllipse(QPointF(marker, base - h * 0.4), 16.0 * s, 16.0 * s)
        pen = QPen(self._accent(235), 2.2 * s)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.drawLine(QPointF(marker, base), QPointF(marker, base - h * 1.1))
        painter.restore()

    def _paint_key(self, painter: QPainter, rect: QRectF, model, s: float) -> None:
        mode = model.mode
        radius = rect.height() / 2.0
        tint = (255, 225, 176) if mode == "armed" else (248, 250, 255)
        # Frost both actions enough for dark labels without painting over the refracted rim.
        alpha = 0.70
        extra = {}
        if _glass is not None:
            try:
                extra["strength"] = _glass.default_bezel(int(rect.width()), int(rect.height())) * 1.0
            except Exception:
                extra = {}
        if not self._draw_lens(painter, rect, radius, tint=tint, tint_alpha=alpha, saturation=1.22,
                               bulge=0.15, spec_gain=1.3, dispersion=0.12, **extra):
            path = QPainterPath()
            path.addRoundedRect(rect, radius, radius)
            painter.fillPath(path, QColor(*tint, 50 if mode == "dim" else 90))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(255, 255, 255, 170), 1.0))
            painter.drawPath(path)

        k = 0.5 if mode == "dim" else 1.0
        fade = self._content_alpha()
        # Use the same glass treatment and travel on both physical keys.
        cap_h = rect.height() * 0.54
        cap_font = _font(9 * s, QFont.Weight.DemiBold, spacing=0.6)
        painter.setFont(cap_font)
        cap_w = max(cap_h * 1.25, painter.fontMetrics().horizontalAdvance(model.key) + 24.0 * s)
        cap = QRectF(rect.left() + radius * 0.6, rect.center().y() - cap_h / 2.0, cap_w, cap_h)
        pressed_at = self._key_flash.get(model.key)
        press = (max(0., 1.-(time.monotonic()-pressed_at)/.18)
                 if pressed_at is not None and not self._reduce_motion else 0.)
        cap.translate(0., 1.6*s*press)
        painter.setBrush(QColor(255, 255, 255, int(90 + 75*press)))
        painter.setPen(QPen(self._ink(int(95 * k)), 1.3))
        painter.drawRoundedRect(cap, 10.0 * s, 10.0 * s)
        self._draw_text(painter, cap, model.key, cap_font, self._ink(int(225 * k), 1))

        # A disabled shortcut should fade, but the retry time must remain readable.
        pad_r = radius * 0.62 + (26.0 * s if mode == "busy" else 0.0)
        tx = cap.right() + 14.0 * s
        tw = max(10.0, rect.right() - pad_r - tx)
        self._draw_text(painter, QRectF(tx, rect.top() + rect.height() * 0.15, tw, rect.height() * 0.38), model.label,
                        _font(11.5 * s, QFont.Weight.DemiBold), self._ink(int(240 * fade)),
                        Qt.AlignmentFlag.AlignLeft)
        self._draw_text(painter, QRectF(tx, rect.top() + rect.height() * 0.52, tw, rect.height() * 0.30), model.sub,
                        _font(9.5 * s, QFont.Weight.Normal), self._ink(int(208 * fade), 1),
                        Qt.AlignmentFlag.AlignLeft)

        if mode == "busy":
            # Local activity only: leave the glass edge and both labels still.
            painter.setPen(Qt.PenStyle.NoPen)
            x = rect.right() - radius * .62 - 19 * s
            for i in range(4):
                wave = .5 + .5 * math.cos(math.tau * (self._phase - i * .15))
                h = (4 + 9 * wave) * s
                painter.setBrush(self._ink(int(95 + 125 * wave)))
                painter.drawRoundedRect(QRectF(x + i*5*s, rect.center().y()-h/2, 2.7*s, h), 1.35*s, 1.35*s)
        elif mode == "armed":
            # The key's underline drains over the real confirmation window.
            inset = 5.0 * s
            left, right = cap.left() + inset, cap.right() - inset
            y = cap.bottom() + 3.0 * s
            pen = QPen(self._ink(48), 2.0 * s, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.drawLine(QPointF(left, y), QPointF(right, y))
            pen.setColor(self._ink(205))
            painter.setPen(pen)
            painter.drawLine(QPointF(left, y), QPointF(left + (right-left)*self._tab_gate.remaining_fraction, y))

    def _paint_corner_status(self, painter: QPainter) -> None:
        lay = self._layout()
        s = lay.scale
        rect = QRectF(*lay.status)
        painter.save()
        if not self._draw_lens(painter, rect, rect.height() / 2.0, tint_alpha=0.52, spec_gain=0.9, bulge=0.04):
            path = QPainterPath()
            path.addRoundedRect(rect, rect.height() / 2.0, rect.height() / 2.0)
            painter.fillPath(path, QColor(255, 255, 255, 120))
            painter.setPen(QPen(QColor(255, 255, 255, 170), 1.0))
            painter.drawPath(path)
        label = self._status_label()
        font = _font(8.5 * s, QFont.Weight.DemiBold, spacing=1.1)
        painter.setFont(font)
        text_w = painter.fontMetrics().horizontalAdvance(label)
        dot_d = 7.0 * s
        gap = 10.0 * s
        left = rect.left() + (rect.width() - (dot_d + gap + text_w)) / 2.0
        pulse = 0.5 + 0.5 * math.sin(self._phase * math.tau * 2.0)
        halo = QRadialGradient(QPointF(left + dot_d / 2.0, rect.center().y()), dot_d * 1.9)
        halo.setColorAt(0.0, self._accent(int(90 + 70 * pulse)))
        halo.setColorAt(1.0, self._accent(0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(halo)
        painter.drawEllipse(QPointF(left + dot_d / 2.0, rect.center().y()), dot_d * 1.9, dot_d * 1.9)
        painter.setBrush(self._accent(235))
        painter.drawEllipse(QRectF(left, rect.center().y() - dot_d / 2.0, dot_d, dot_d))
        self._draw_text(painter, QRectF(left + dot_d + gap, rect.top(), text_w + 4.0, rect.height()), label, font,
                        self._ink(215, 1), Qt.AlignmentFlag.AlignLeft)
        painter.restore()

    def _paint_brand_signature(self, painter: QPainter) -> None:
        lay = self._layout()
        rect = QRectF(*lay.brand)
        text = "Secured by MajestyGuard"
        font = _font(9.5 * lay.scale, QFont.Weight.Medium)
        ink = self._ink(195, 1)
        self._draw_text(painter, rect, text, font, ink, Qt.AlignmentFlag.AlignRight)
        painter.save()
        painter.setFont(font)
        size = 20 * lay.scale
        left = rect.right() - painter.fontMetrics().horizontalAdvance(text) - size - 4 * lay.scale
        if left >= rect.left():
            paint_mark(painter, QRectF(left, rect.center().y() - size / 2, size, size), ink)
        painter.restore()

    def _input_warning(self) -> str:
        if self._worker_gone:
            return "Face check offline. Press TAB twice for Windows sign-in."
        if self._surface_obscured:
            return "Window coverage uncertain. TAB twice locks Windows."
        if self._desktop_changed_while_locked:
            return "Desktop switched. Press TAB twice to lock Windows."
        if _active_overlay is self and (not _kb_hook_id or not _mouse_hook_id):
            return "Input may reach other apps. TAB twice locks Windows."
        if _gesture_guard is None or _gesture_guard.unconfirmed:
            return "Gestures may expose apps. TAB twice locks Windows."
        return ""

    def _status_label(self) -> str:
        if self._state.windows_handoff_pending:
            return "REQUEST SENT"
        if self._windows_lock_requested:
            return "REQUEST SENT" if time.monotonic() < self._windows_lock_retry_at else "OVERLAY ONLY"
        if _overlay_locked and self._input_warning():
            return "OVERLAY ONLY"
        if self._state.multiple_faces:
            return "MULTIPLE FACES"
        if self._state.repeated_frames or self._state.models_unavailable:
            return "CHECK PAUSED"
        return _layout.status_label(self._state.name)


    def can_request_verification(self) -> bool:
        return (self._state.name in {"locked_passive", "soft_locked", "social_lock", "camera_fault"}
                and not self._worker_gone
                and not self._input_away
                and not self._state.windows_handoff_pending
                and time.monotonic() >= self._windows_lock_retry_at)

    def _request_verification(self, source: str) -> None:
        if not self.can_request_verification():
            return
        self._mark_key("SPACE")
        if self._on_verify_requested is not None:
            self._on_verify_requested(source)

    def _on_space_pressed(self) -> None:
        self._tab_gate.reset()
        self._request_verification("overlay_key")

    def mousePressEvent(self, event: QMouseEvent) -> None:  # type: ignore[override]
        if False:
            self._request_verification("overlay_click")
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # type: ignore[override]
        event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # type: ignore[override]
        event.accept()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # type: ignore[override]
        event.accept()
        if event.isAutoRepeat():
            return
        if event.modifiers() != Qt.KeyboardModifier.NoModifier:
            self._widget_keys.clear()
        elif self._state.name in _LOCK_NAMES and event.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Space):
            self._widget_keys.add(event.key())

    def focusNextPrevChild(self, next: bool) -> bool:
        return False

    def keyReleaseEvent(self, event: QKeyEvent) -> None:  # type: ignore[override]
        event.accept()
        key = event.key()
        if event.isAutoRepeat() or key not in self._widget_keys:
            return
        self._widget_keys.discard(key)
        if event.modifiers() != Qt.KeyboardModifier.NoModifier:
            return
        if key == Qt.Key.Key_Tab:
            self._on_tab_pressed()
        elif key == Qt.Key.Key_Space:
            self._on_space_pressed()

    def closeEvent(self, event) -> None:  # type: ignore[override]
        if self._allow_close:
            self._backdrop_timer.stop()
            self._timer.stop()
            self._set_capture_protection(False)
            if self._desktop_follower is not None:
                try:
                    close_follower = getattr(self._desktop_follower, "close", None)
                    if callable(close_follower):
                        close_follower()
                finally:
                    self._desktop_follower = None
            _uninstall_hooks()
            event.accept()
        elif self._state.name not in _LOCK_NAMES:
            # A close request while parked must not raise an empty shield.
            event.ignore()
        else:
            event.ignore()
            self._show_locked_surface()
            self._set_capture_protection(True)
            self._force_topmost()
            self.raise_()

    def changeEvent(self, event) -> None:  # type: ignore[override]
        if (self.isVisible() and self._state.name in _LOCK_NAMES
                and event.type() == QEvent.Type.WindowStateChange and self.isMinimized()):
            self._show_locked_surface()
            self._set_capture_protection(True)
            self._force_topmost()
            self.raise_()
            self.activateWindow()
        super().changeEvent(event)

    def event(self, event) -> bool:  # type: ignore[override]
        if self.isVisible() and self._state.name in _LOCK_NAMES:
            kind = event.type()
            if kind in _OVERLAY_INPUT_EVENTS:
                event.accept()
                return True
            if kind == QEvent.Type.WindowDeactivate:
                self._clear_chord()
                if QGuiApplication.platformName() == "windows" and not input_desktop_available():
                    self._sync_input_desktop(False)
                    return True
                self._force_topmost()
                self.raise_()
                self.activateWindow()
                return True
        return super().event(event)

"""Turn off touchpad multi-finger gestures while the desktop is locked.

Windows Precision Touchpad three/four-finger swipes (Task View, switch
desktops, show desktop, Search/Action Center taps) are handled by the shell, not
as key presses, so the keyboard/mouse hooks never see them. A four-finger swipe
exposed Task View over the overlay. The gestures are user settings stored under
HKCU, so the lock saves them, sets them to "Nothing", and puts the user's
original values back on unlock.

Crash safety: the originals are written to a restore file *before* anything is
changed, and ``recover_after_crash`` (called at UI start) restores from it, so a
crashed lock cannot leave the user's gestures permanently disabled.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import logging
import os
import sys
from pathlib import Path
from typing import Callable, Dict, Optional

from touchpad_cache import SETTINGS, RefreshQueue, explorer_cache, refresh_settings, supports_build

SUBKEY = r"Software\Microsoft\Windows\CurrentVersion\PrecisionTouchPad"
NAMES = (
    "ThreeFingerSlideEnabled", "FourFingerSlideEnabled",
    "ThreeFingerTapEnabled", "FourFingerTapEnabled",
    "ThreeFingerUp", "ThreeFingerDown", "ThreeFingerLeft", "ThreeFingerRight",
    "FourFingerUp", "FourFingerDown", "FourFingerLeft", "FourFingerRight",
)
_NOTHING = 0
_HWND_BROADCAST = 0xFFFF
_WM_SETTINGCHANGE = 0x001A
_SMTO_ABORTIFHUNG = 0x0002
_SPI_SETTOUCHPADPARAMETERS = 0x00AF
log = logging.getLogger(__name__)


def notify_touchpad_settings_changed() -> bool:
    """Broadcast WM_SETTINGCHANGE so Precision Touchpad settings refresh live."""
    try:
        user32 = ctypes.windll.user32
        send_timeout = user32.SendMessageTimeoutW
        try:
            send_timeout.argtypes = [
                wintypes.HWND,
                wintypes.UINT,
                ctypes.c_size_t,
                wintypes.LPCWSTR,
                wintypes.UINT,
                wintypes.UINT,
                ctypes.POINTER(ctypes.c_size_t),
            ]
            send_timeout.restype = ctypes.c_ssize_t
        except AttributeError:
            pass
        delivered = False
        for wparam, section in (
            (0, SUBKEY),
            (0, "PrecisionTouchPad"),
            (_SPI_SETTOUCHPADPARAMETERS, "Control Panel\\Mouse"),
        ):
            result = ctypes.c_size_t(0)
            ok = send_timeout(
                _HWND_BROADCAST,
                _WM_SETTINGCHANGE,
                wparam,
                section,
                _SMTO_ABORTIFHUNG,
                200,
                ctypes.byref(result),
            )
            if ok:
                delivered = True
        return delivered
    except Exception:
        log.debug("Touchpad WM_SETTINGCHANGE broadcast failed", exc_info=True)
        return False


def _refresh_shell(expected):
    if sys.platform != "win32" or not supports_build(sys.getwindowsversion().build):
        if not notify_touchpad_settings_changed():
            raise OSError("Windows did not acknowledge the settings broadcast")
        log.info("Touchpad settings broadcast; effective shell assignments unverified on this build")
        return False  # Delivery is not effective-settings readback.
    with explorer_cache() as cache:
        refresh_settings(cache, expected)
    log.info("Explorer touchpad assignments refreshed and read back")
    return True


_refresh_queue = RefreshQueue(_refresh_shell)


class WinRegistry:
    """HKCU\\...\\PrecisionTouchPad DWORD access. Missing values read as None."""

    def get(self, name: str) -> Optional[int]:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, SUBKEY, 0, winreg.KEY_READ) as key:
                value, kind = winreg.QueryValueEx(key, name)
                if kind != winreg.REG_DWORD:
                    raise ValueError(f"Unexpected registry type for {name}; leaving it unchanged")
                return int(value)
        except FileNotFoundError:
            return None

    def set(self, name: str, value: int) -> None:
        import winreg
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, SUBKEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, int(value) & 0xFFFFFFFF)

    def delete(self, name: str) -> None:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, SUBKEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, name)
        except FileNotFoundError:
            pass

    def refresh(self, expected, marker) -> None:
        _refresh_queue.submit(marker, {
            name: expected[name] if name in expected else self.get(name) for name in SETTINGS
        })

    @property
    def unconfirmed(self):
        # A queued registry update is not an acknowledgement from Explorer.
        return not _refresh_queue.wait(0) or _refresh_queue.unconfirmed


def default_restore_path() -> Path:
    base = os.environ.get("LOCALAPPDATA", os.environ.get("ProgramData", r"C:\ProgramData"))
    return Path(base) / "MajestyGuard" / "gesture_restore.json"


class GestureGuard:
    def __init__(
        self,
        registry=None,
        restore_path: Optional[Path] = None,
        notify: Optional[Callable[[], None]] = None,
    ) -> None:
        self._reg = registry if registry is not None else WinRegistry()
        self._path = Path(restore_path) if restore_path is not None else default_restore_path()
        self._refresh_marker = self._path.with_suffix(".refresh-pending")
        self._notify = notify
        self._saved: Optional[Dict[str, Optional[int]]] = None
        self._applied = False

    @property
    def engaged(self) -> bool:
        return self._applied

    @property
    def unconfirmed(self) -> bool:
        return not self._applied or bool(getattr(self._reg, "unconfirmed", False))

    def recheck(self) -> None:
        """Reconcile the shell cache after a desktop change, never rewrite the backup."""
        if self._applied and _refresh_queue.wait(0):
            self._notify_settings_changed(dict.fromkeys(NAMES, _NOTHING))

    # ------------------------------------------------------------------ engage
    def engage(self) -> bool:
        """Disable gestures. Idempotent: a repeat call never overwrites the saved originals."""
        if self._applied:
            return True
        try:
            leftover = self._read_restore_file()
            saved = {}
            for name in NAMES:
                # If a previous lock crashed, the live value is already "Nothing";
                # the file still holds what the user really had.
                saved[name] = leftover[name] if name in leftover else self._reg.get(name)
            self._write_restore_file(saved)           # persist BEFORE changing anything
            self._saved = saved
            for name in NAMES:
                self._reg.set(name, _NOTHING)
            if not self._notify_settings_changed(dict.fromkeys(NAMES, _NOTHING)):
                raise OSError("Touchpad settings refresh could not be scheduled")
            self._applied = True  # Registry transaction committed, not a hardware attestation.
            return True
        except Exception:
            log.warning("Could not apply gesture settings", exc_info=True)
            self._restore_quietly()
            return False

    # ----------------------------------------------------------------- restore
    def restore(self) -> bool:
        if self._saved is None:
            return False
        self._applied = False
        ok = self._apply(self._saved)
        ok = self._notify_settings_changed(self._saved) and ok
        if ok:
            self._saved = None
            self._remove_restore_file()
        return ok

    def recover_after_crash(self) -> bool:
        """Call at UI start: if a lock died while gestures were off, put them back."""
        if self._saved is not None:
            return False
        try:
            leftover = self._read_restore_file()
        except (OSError, ValueError):
            log.warning("Gesture backup unreadable; preserving it for recovery", exc_info=True)
            return False
        if not leftover:
            # The original registry values were restored before the last UI exited,
            # but Explorer may not have consumed them yet. Never rewrite them here.
            if self._refresh_marker.is_file():
                return self._notify_settings_changed({})
            return False
        ok = self._apply(leftover)
        ok = self._notify_settings_changed(leftover) and ok
        if ok:
            self._remove_restore_file()
        return ok

    # ----------------------------------------------------------------- helpers
    def _notify_settings_changed(self, expected) -> bool:
        try:
            if self._notify is not None:
                self._notify()
            elif hasattr(self._reg, "refresh"):
                self._reg.refresh(expected, self._refresh_marker)
            elif hasattr(self._reg, "notify"):
                self._reg.notify()
            return True
        except Exception:
            log.warning("Could not queue touchpad settings refresh", exc_info=True)
            return False

    def _apply(self, saved: Dict[str, Optional[int]]) -> bool:
        ok = True
        for name, value in saved.items():
            try:
                if value is None:
                    self._reg.delete(name)
                else:
                    self._reg.set(name, value)
            except Exception:
                ok = False
        return ok

    def _restore_quietly(self) -> None:
        if self._saved is not None:
            restored = self._apply(self._saved)
            restored = self._notify_settings_changed(self._saved) and restored
            self._saved = None
            if restored:
                self._remove_restore_file()
            else:
                log.warning("Gesture rollback incomplete; retained recovery file")

    def _read_restore_file(self) -> Dict[str, Optional[int]]:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(raw, dict) or not raw or any(
            k not in NAMES or (v is not None and (type(v) is not int or not 0 <= v <= 0xFFFFFFFF))
            for k, v in raw.items()
        ):
            raise ValueError("Invalid gesture recovery file")
        return raw

    def _write_restore_file(self, saved: Dict[str, Optional[int]]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(json.dumps(saved), encoding="utf-8")
        os.replace(tmp, self._path)

    def _remove_restore_file(self) -> None:
        try:
            self._path.unlink()
        except OSError:
            pass

"""Observe whether Windows' own lock is on screen (stdlib/ctypes only, no Qt).

``LockWorkStation`` is asynchronous: a non-zero return means the request was accepted, not that
the console is locked. The overlay only lets go of the screen once the input desktop has really
left the user's desktop.
"""
from __future__ import annotations

from typing import Optional


def input_desktop_locked() -> Optional[bool]:
    """True: input is on the secure/Winlogon desktop (Windows lock or UAC). False: user desktop.
    None: cannot tell."""
    try:
        import ctypes

        user32 = ctypes.windll.user32
        user32.OpenInputDesktop.restype = ctypes.c_void_p
        user32.OpenInputDesktop.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        user32.CloseDesktop.argtypes = [ctypes.c_void_p]
        handle = user32.OpenInputDesktop(0, 0, 0x0100)  # DESKTOP_SWITCHDESKTOP
        if not handle:
            return True
        user32.CloseDesktop(handle)
        return False
    except Exception:
        return None

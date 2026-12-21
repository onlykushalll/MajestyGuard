"""Forward a second launch to the existing Control Center's normal show gate."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import sys

_NAME = r"Local\MajestyGuard.OpenControlCenter.v1"


def foreground_blocked(root: Path, settings_path: Path) -> bool:
    from app.runtime import Supervisor

    return Supervisor(root, Path(sys.executable), settings_path).controls_locked()


def request_open() -> None:
    if os.name != "nt":
        return
    import win32event

    try:
        event = win32event.OpenEvent(win32event.EVENT_MODIFY_STATE, False, _NAME)
        try:
            win32event.SetEvent(event)
        finally:
            event.Close()
    except win32event.error:
        # The first launch can still be starting or already shutting down.
        return


def listen(center) -> None:
    if os.name != "nt" or getattr(center, "_open_notifier", None) is not None:
        return
    import win32event
    from PyQt6.QtCore import QWinEventNotifier

    try:
        event = win32event.CreateEvent(None, False, False, _NAME)
        notifier = QWinEventNotifier(int(event), center)
        # Retain the handle for the entire lifetime of the Qt wait.
        notifier.event_handle = event
        notifier.activated.connect(center.show_center)
        center._open_notifier = notifier
    except (win32event.error, RuntimeError, TypeError):
        logging.getLogger(__name__).exception("Could not enable secondary launch requests")

"""Render the packaged Control Center without touching the desktop or protection."""
from __future__ import annotations

import os
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory

from app.runtime import RuntimeStatus


class PreviewSupervisor:
    runtime_status = RuntimeStatus.STOPPED

    def status(self):
        return self.runtime_status

    def enrollment_present(self):
        return True

    def pause(self):
        self.runtime_status = RuntimeStatus.PAUSED
        return True


def run_native() -> int:
    """Exercise real HWND creation, without showing a tray, registering keys or starting workers."""
    import ctypes
    from PyQt6.QtWidgets import QApplication
    from app.control_center import ControlCenter

    ctypes.windll.kernel32.SetErrorMode(3)
    os.environ["QT_QPA_PLATFORM"] = "windows"
    app = QApplication([])
    if app.platformName() != "windows":
        return 1
    with TemporaryDirectory(prefix="mg-native-") as data:
        supervisor = PreviewSupervisor()
        supervisor.runtime_status = RuntimeStatus.PAUSED
        center = ControlCenter(supervisor, Path(data) / "settings.json")
        try:
            hwnd = int(center.winId())
            center._paused_key = "G"
            for _ in range(10):
                ctypes.windll.user32.SendMessageW(ctypes.c_void_p(hwnd), 0, 0, 0)
                app.processEvents()
            return int(not hwnd or center.isVisible())
        finally:
            center._end_session()


def run() -> int:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    os.environ["MG_UI_REDUCE_MOTION"] = "1"
    from PyQt6.QtCore import Qt, QTimer
    from PyQt6.QtGui import QMovie
    from PyQt6.QtWidgets import QApplication, QLabel

    from app import __version__
    from app.control_center import ControlCenter
    from app.launch import LaunchPanel
    from app.aperture import _INTRO_PATH
    from app.access_pin import valid_pin

    app = QApplication([])
    with TemporaryDirectory(prefix="mg-ui-smoke-") as data:
        settings_path = Path(data) / "settings.json"
        panel = LaunchPanel(settings_path)
        panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        panel.show()
        app.processEvents()
        if not _has_content(panel) or not _has_content(panel.mark):
            return 5
        intro = QMovie(str(_INTRO_PATH))
        # WebP can merge identical adjacent frames while retaining their duration.
        if not intro.isValid() or not 180 <= intro.frameCount() <= 204:
            return 9
        panel.finish()
        if panel.isVisible():
            return 6
        supervisor = PreviewSupervisor()
        center = ControlCenter(supervisor, settings_path)
        center.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        center._quick.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        center._refresh_timer.stop()
        center.resize(960, 680)
        center.show()
        app.processEvents()
        if center.current_page() != 0 or center.primary_action_text() != "Start protection":
            return 1
        if not _has_content(center) or not _has_content(center._brand):
            return 2
        supervisor.runtime_status = RuntimeStatus.RUNNING
        center.refresh()
        aperture = center._aperture
        if (aperture._art_opacity != 1 or aperture._still.isNull() or not _has_content(aperture)
                or aperture._movie is None or aperture._movie.state() != QMovie.MovieState.NotRunning):
            return 8
        os.environ["MG_UI_REDUCE_MOTION"] = "0"
        try:
            center._set_reduced_motion(False)
            if (aperture._movie.state() != QMovie.MovieState.Running
                    or aperture._movie.frameCount() != 72 or aperture._movie.currentPixmap().isNull()):
                return 20
        finally:
            os.environ["MG_UI_REDUCE_MOTION"] = "1"
            center._set_reduced_motion(True)
        center.show_page(2, diagnostics=True)
        app.processEvents()
        if aperture._movie.fileName() or not aperture._still.isNull():
            return 21
        if (center._health_values["Camera"].text() != "Not reported"
                or center._startup_breakdown.text() != "--"
                or not _has_content(center._stack.currentWidget())):
            return 10
        center.show_page(4)
        center._preview_motion_button.click()
        preview = center._motion_preview
        if preview is None:
            return 11
        preview.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        preview._show_running.click()
        app.processEvents()
        if not _has_content(preview.aperture):
            return 12
        preview.reject()
        center.show_page(0)
        supervisor.runtime_status = RuntimeStatus.STOPPED
        center.refresh()
        center._quick.adjustSize()
        center._quick.show()
        app.processEvents()
        if not _has_content(center._quick):
            return 3
        center._quick.routes["activity"].click()
        app.processEvents()
        if center.current_page() != 2 or center._quick.isVisible():
            return 4
        center.show_about()
        app.processEvents()
        dialog = center._about_dialog
        if (dialog is None or dialog.property("ccTheme") != center.property("ccTheme")
                or not _has_content(dialog)):
            return 7
        if not any(label.text() == f"v{__version__}" for label in dialog.findChildren(QLabel)):
            return 17
        center._show_about_film()
        film = center._about_film
        if film is None or not film._movie.isValid() or film._movie.currentPixmap().isNull():
            return 16
        film.reject()
        dialog.accept()
        # Exercise the packaged Windows credential store against this temp profile only.
        test_pin = ""
        while not valid_pin(test_pin):
            test_pin = str(secrets.randbelow(900000) + 100000)
        if not center._pin.set_pin(test_pin):
            return 13
        center._app_lock_enabled = True
        center._relock_control_center()
        center.show_page(0)
        supervisor.runtime_status = RuntimeStatus.RUNNING
        center.refresh()
        app.processEvents()
        if center._app_gate_locked() or not center._primary_button.isVisible():
            return 14
        seen = []
        for button, expected in ((center._primary_button, RuntimeStatus.RUNNING),
                                 (center._quick.primary, RuntimeStatus.PAUSED)):
            if button is center._quick.primary:
                center._quick.show()
                app.processEvents()

            def respond():
                prompt = center._pin_dialog
                if prompt is not None:
                    seen.append(prompt.anchor is button and prompt.window() is button.window()
                                and prompt.sheet.rect().contains(prompt.geometry()))
                    prompt.field.setText(test_pin)
                    if expected is RuntimeStatus.PAUSED:
                        prompt.submit.click()
                    else:
                        prompt.cancel.click()

            QTimer.singleShot(0, respond)
            button.click()
            if supervisor.status() is not expected or center._pin_dialog is not None:
                return 18
        if seen != [True, True]:
            return 19
        center._quick.hide()
        center.hide()
        return 0


def _has_content(widget) -> bool:
    frame = widget.grab().toImage()
    if frame.isNull() or min(frame.width(), frame.height()) < 16:
        return False
    return len({frame.pixel(x, y) for y in range(0, frame.height(), 3)
                for x in range(0, frame.width(), 3)}) > 8

import os
import threading

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import QApplication

from app import launch
from app.control_center import ControlCenter
from app.ui_smoke import PreviewSupervisor


def test_hidden_windows_control_center_accepts_native_messages(tmp_path):
    """Offscreen Qt never creates the Windows HWND used by the paused shortcut."""
    import subprocess
    import sys
    import pytest

    if os.name != "nt":
        pytest.skip("Windows native message dispatch")
    result = subprocess.run(
        [sys.executable, "-X", "faulthandler", "-m", "app.main", "--native-self-test"],
        env=dict(os.environ, LOCALAPPDATA=str(tmp_path), QT_QPA_PLATFORM="windows"),
        capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")


def test_panel_animates_only_while_visible_and_dissolves(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    monkeypatch.delenv("MG_UI_REDUCE_MOTION", raising=False)
    panel = launch.LaunchPanel(tmp_path / "settings.json")
    panel.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    panel.show()
    app.processEvents()
    assert panel.mark._timer.isActive()
    panel.finish()
    assert panel.isVisible()
    panel._fade.setCurrentTime(panel._fade.duration())
    assert not panel.isVisible() and not panel.mark._timer.isActive()


def test_secondary_launch_during_startup_waits_for_listener_once(monkeypatch):
    import pytest
    if os.name != "nt":
        pytest.skip("Windows activation event")
    import win32event
    from app import activation
    calls = []

    class Event:
        def Close(self):
            calls.append("closed")

    def opening(*args):
        calls.append("open")
        if calls.count("open") == 1:
            raise win32event.error(2, "OpenEvent", "not ready")
        return Event()

    monkeypatch.setattr(win32event, "OpenEvent", opening)
    monkeypatch.setattr(win32event, "SetEvent", lambda event: calls.append("sent"))
    activation.request_open()
    assert calls == ["open", "open", "sent", "closed"]


def test_secondary_launch_uses_the_live_centers_show_gate(monkeypatch):
    import uuid
    import pytest
    from PyQt6.QtCore import QObject, QEventLoop
    from app import activation

    if os.name != "nt":
        pytest.skip("Windows activation event")
    monkeypatch.setattr(activation, "_NAME", "Local\\MGTest." + uuid.uuid4().hex)
    app = QApplication.instance() or QApplication([])
    loop = QEventLoop()
    requests = []

    class Receiver(QObject):
        locked = True

        def show_center(self):
            requests.append("dropped" if self.locked else "opened")
            loop.quit()

    center = Receiver()
    activation.listen(center)
    activation.listen(center)
    activation.request_open()
    timeout = QTimer(interval=900, singleShot=True)
    timeout.timeout.connect(loop.quit)
    timeout.start()
    loop.exec()
    timeout.stop()
    assert requests == ["dropped"]
    center.locked = False
    timeout.start(75)
    loop.exec()
    assert requests == ["dropped"]
    activation.request_open()
    timeout.start(900)
    loop.exec()
    timeout.stop()
    assert requests == ["dropped", "opened"]
    center._open_notifier.setEnabled(False)
    center._open_notifier.event_handle.Close()


def test_startup_paints_first_and_event_loop_stays_responsive_until_ready(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    original_quit_setting = app.quitOnLastWindowClosed()
    app.setQuitOnLastWindowClosed(False)
    monkeypatch.setenv("MG_UI_REDUCE_MOTION", "1")
    seen = []
    enter = threading.Event()
    release = threading.Event()
    ready = threading.Event()
    panels = []
    centers = []

    class Panel(launch.LaunchPanel):
        def __init__(self, path):
            super().__init__(path)
            panels.append(self)
            self.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
            self.first_paint.connect(lambda: seen.append("paint"))

    def prepare(*_):
        seen.append("prepare")
        enter.set()
        if not release.wait(3):
            raise RuntimeError("Test failed to release preparation")
        return PreviewSupervisor()

    class Center(ControlCenter):
        def show_tray(self):
            centers.append(self)
            self.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)

        def show_center(self):
            seen.append("show")
            super().show_center()
            ready.set()

    def await_preparation():
        if enter.is_set():
            seen.append("gui-responsive")
            release.set()

    def await_handoff():
        if ready.is_set() and not panels[0].isVisible():
            app.exit(0)

    monkeypatch.setattr(launch, "LaunchPanel", Panel)
    monkeypatch.setattr(launch, "_prepare_supervisor", prepare)
    monkeypatch.setattr("app.control_center.ControlCenter", Center)
    monkeypatch.setattr(launch.QMessageBox, "critical", lambda *args: None)
    monitor = QTimer(interval=12)
    monitor.timeout.connect(await_preparation)
    monitor.timeout.connect(await_handoff)
    timeout = QTimer(interval=4000, singleShot=True)
    timeout.timeout.connect(lambda: app.exit(9))
    monitor.start()
    timeout.start()
    try:
        assert launch.open_foreground(app, tmp_path, tmp_path / "settings.json", lambda _: None) == 0
        assert seen[:3] == ["paint", "prepare", "gui-responsive"]
        assert seen.count("prepare") == 1 and seen.count("show") == 1
        assert not panels[0]._fade.state().value
        assert centers[0].status_text() == "Protection stopped"
    finally:
        release.set()
        timeout.stop()
        monitor.stop()
        for panel in panels:
            panel.hide()
        for center in centers:
            center._refresh_timer.stop()
            center.hide()
        app.setQuitOnLastWindowClosed(original_quit_setting)

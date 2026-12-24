import json
import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtCore import QCoreApplication, QEvent, Qt, QUrl
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

import app.control_center as control_center_module
from app.control_center import ControlCenter
from app.runtime import RuntimeStatus


class FakeSupervisor:
    def __init__(self, status, enrollment_present=True):
        self._status = status
        self._enrollment_present = enrollment_present
        self.start_calls = 0
        self.stop_calls = 0
        self.enrollment_calls = 0

    def status(self):
        return self._status

    def start(self):
        self.start_calls += 1
        self._status = RuntimeStatus.RUNNING
        return True

    def stop(self):
        self.stop_calls += 1
        self._status = RuntimeStatus.STOPPED

    def pause(self):
        self.stop_calls += 1
        self._status = RuntimeStatus.PAUSED
        return True

    def resume(self):
        self.start_calls += 1
        self._status = RuntimeStatus.RUNNING
        return True

    def set_idle_timeout(self, seconds):
        self.idle_timeout = seconds
        return True

    def enrollment_present(self):
        return self._enrollment_present

    def start_enrollment(self, *, start_over=False, allow_pause=False):
        self.enrollment_calls += 1
        return True


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def qapp(qt_app):
    existing = set(qt_app.topLevelWidgets())
    yield qt_app

    # Control Center close minimizes or hides it. Destroy the test windows on
    # the GUI thread before another test pumps events or a worker triggers GC.
    for widget in qt_app.topLevelWidgets():
        if widget not in existing and widget.parent() is None:
            widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize("status", [RuntimeStatus.RUNNING, RuntimeStatus.PAUSED])
def test_lock_now_does_not_toggle_protection(qapp, tmp_path, monkeypatch, status):
    supervisor = FakeSupervisor(status)
    calls = []
    supervisor.lock_now = lambda: calls.append("lock") or True
    monkeypatch.setattr(control_center_module, "windows_session_locked", lambda: False)
    monkeypatch.setattr(control_center_module, "input_desktop_available", lambda: True)
    view = ControlCenter(supervisor, tmp_path / "settings.json")
    view._lock_button.click()
    view._quick.lock_now.click()
    assert calls == ["lock", "lock"]
    assert supervisor.status() is status
    assert supervisor.start_calls == supervisor.stop_calls == 0


def test_paused_shortcut_checks_freshness_and_only_launches_one_session(qapp, tmp_path, monkeypatch):
    supervisor = FakeSupervisor(RuntimeStatus.PAUSED)
    calls = []
    supervisor.lock_once = lambda: calls.append("once") or True
    view = ControlCenter(supervisor, tmp_path / "settings.json")
    view._paused_key = "G"
    monkeypatch.setattr(control_center_module, "windows_session_locked", lambda: False)
    monkeypatch.setattr(control_center_module, "input_desktop_available", lambda: False)
    view._lock_while_paused("G")
    monkeypatch.setattr(control_center_module, "input_desktop_available", lambda: True)
    view._lock_while_paused("L")
    assert calls == []
    view._lock_while_paused("G")
    view._lock_while_paused("G")
    assert calls == ["once"] and supervisor.start_calls == supervisor.stop_calls == 0
    assert supervisor.status() == RuntimeStatus.PAUSED


def test_paused_binding_and_activity_match_the_actual_key(qapp, tmp_path, monkeypatch):
    view = ControlCenter(FakeSupervisor(RuntimeStatus.PAUSED), tmp_path / "settings.json")
    monkeypatch.setattr(view, "_sync_paused_shortcut", lambda ok: "ready:G" if ok else None)
    view.refresh()
    view.resize(720, 510)
    view.show_diagnostics()
    qapp.processEvents()
    assert view._health_values["Lock shortcut"].text() == "Ctrl+Alt+Shift+G"
    assert "Lock once" in view._shortcut_note.text()
    assert view._stack.currentWidget().horizontalScrollBar().maximum() == 0
    assert "Ctrl+Alt+Shift+G" in view._tray.toolTip()
    view._activity_modes.button(0).click()
    assert view._events_view.isVisible()


def test_control_center_start_action_starts_stopped_supervisor(qapp, tmp_path):
    supervisor = FakeSupervisor(RuntimeStatus.STOPPED)
    view = ControlCenter(supervisor, tmp_path / "settings.json")

    view.start_protection()

    assert supervisor.start_calls == 1
    assert view.status_text() == "Protection running"
    view.close()


def test_failed_start_explains_missing_installed_component(qapp, tmp_path, monkeypatch):
    import sys
    from app.runtime import Supervisor

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    settings = tmp_path / "MajestyGuard" / "settings.json"
    settings.parent.mkdir()
    (settings.parent / "embeddings_v2.npy").write_bytes(b"profile")
    (tmp_path / "MajestyGuardDaemon.exe").touch()
    supervisor = Supervisor(tmp_path, tmp_path / "MajestyGuard.exe", settings, local_app_data=tmp_path)
    view = ControlCenter(supervisor, settings)

    view.start_protection()

    assert "Missing privacy overlay" in view._diagnostic_note.text()
    assert "Reinstall MajestyGuard" in view._detail_label.text()


def test_session_close_accepts_without_minimizing_or_stopping_protection(qapp, tmp_path, monkeypatch):
    from PyQt6.QtGui import QCloseEvent

    supervisor = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(supervisor, tmp_path / "settings.json")
    monkeypatch.setattr(QApplication, "isSavingSession", lambda _: True)
    minimized = []
    monkeypatch.setattr(view, "showMinimized", lambda: minimized.append(True))
    event = QCloseEvent()
    view.closeEvent(event)

    assert event.isAccepted()
    assert minimized == [] and supervisor.stop_calls == 0
    assert not view._refresh_timer.isActive() and not view._operation_poll.isActive()
    assert not view._history_poll.isActive()


def test_title_bar_and_client_fit_after_moving_to_a_smaller_monitor(qapp, tmp_path):
    from PyQt6.QtCore import QRect

    view = ControlCenter(FakeSupervisor(RuntimeStatus.RUNNING), tmp_path / "settings.json")
    try:
        view.show()
        qapp.processEvents()
        work = QRect(-800, 20, 800, 400)
        view._fit_work_area(work)
        assert work.contains(view.frameGeometry())
        view._fit_work_area(QRect(0, 0, 1920, 1040))
        assert view.minimumHeight() == 510
        assert view.frameGeometry().left() >= 0
    finally:
        view.hide()


def test_control_center_lock_blocks_tray_actions_until_windows_verifies(qapp, tmp_path, monkeypatch):
    from PyQt6.QtCore import QSettings

    appearance = QSettings(str(tmp_path / "appearance.ini"), QSettings.Format.IniFormat)
    appearance.setValue("appAccessLock", True)
    appearance.sync()
    decisions = iter((False, True))
    monkeypatch.setattr(control_center_module, "verify_windows_password", lambda *_, **__: next(decisions), raising=False)
    supervisor = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(supervisor, tmp_path / "settings.json")
    try:
        view.show_center()
        assert view._access_stack.currentWidget() is view._access_panel
        view._tray_primary_action.trigger()
        assert supervisor.stop_calls == 0
        view._unlock_access.click()
        assert view._access_stack.currentWidget() is view._access_panel
        view._unlock_access.click()
        assert view._access_stack.currentWidget() is not view._access_panel
        view._tray_primary_action.trigger()
        assert supervisor.stop_calls == 1
        view.hide()
        view.show_center()
        assert view._access_stack.currentWidget() is view._access_panel
    finally:
        view.hide()


def test_action_pin_protects_pause_but_not_browsing(qapp, tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(control_center_module, "monotonic", lambda: now[0])
    monkeypatch.setattr("app.access_pin._ROUNDS", 100)
    supervisor = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(supervisor, tmp_path / "settings.json")
    entries = iter((("780419", True), ("780419", True), ("", False),
                    ("193572", True), ("780419", True)))
    monkeypatch.setattr(view, "_ask_pin", lambda *_: next(entries))
    view.show_center()
    view._save_app_lock(True)
    assert view._pin.configured and not view._app_gate_locked()
    view._primary_button.click()            # cancel
    view._tray_primary_action.trigger()    # incorrect
    assert supervisor.stop_calls == 0
    view._tray_primary_action.trigger()    # fresh confirmed action
    assert supervisor.stop_calls == 1
    now[0] += 60
    assert not view._app_gate_locked()
    assert view._access_stack.currentWidget() is not view._access_panel
    view.hide()
    view.show_center()
    assert not view._app_gate_locked()
    view.hide()


def test_app_pin_timeout_during_confirmation_cancels_the_action(qapp, tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(control_center_module, "monotonic", lambda: now[0])
    monkeypatch.setattr("app.access_pin._ROUNDS", 100)
    supervisor = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(supervisor, tmp_path / "settings.json")
    assert view._pin.set_pin("780419")
    view._app_lock_enabled = True
    view.show_center()
    view._grant_app_access()
    def timed_out(*_):
        now[0] += 60
        return "780419", True
    monkeypatch.setattr(view, "_ask_pin", timed_out)
    view.stop_protection()
    assert not supervisor.stop_calls
    assert not view._app_gate_locked()
    view.hide()


def test_unlocked_center_does_not_reprompt_for_normal_actions(qapp, tmp_path, monkeypatch):
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(sup, tmp_path / "settings.json")
    assert view._pin.set_pin("780419")
    view._app_lock_enabled = True
    view.show_center()
    view._grant_app_access()
    monkeypatch.setattr(view, "_ask_pin", lambda *_: pytest.fail("An unlocked settings action asked for a PIN"))
    view.apply_timeout_preset(120)
    assert sup.idle_timeout == 120
    sup._status = RuntimeStatus.PAUSED
    view.show_page(3)
    assert view.current_page() == 3
    view.hide()


@pytest.mark.parametrize("reset", [False, True])
def test_running_enrollment_requires_confirmation_before_stopping(qapp, tmp_path, monkeypatch, reset):
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(sup, tmp_path / "settings.json")
    assert view._pin.set_pin("813270")
    view._app_lock_enabled = True
    view._grant_app_access()
    calls = []
    monkeypatch.setattr(sup, "start_enrollment", lambda **kw: calls.append(kw) or True)
    monkeypatch.setattr(view, "_ask_pin", lambda *_: ("", False))
    action = view.start_over_enrollment if reset else view.start_reenrollment
    action()
    assert calls == []
    monkeypatch.setattr(view, "_ask_pin", lambda *_: ("813270", True))
    action()
    assert calls == [{"start_over": reset, "allow_pause": True}]


def test_relock_dismisses_auxiliary_windows(qapp, tmp_path):
    view = ControlCenter(FakeSupervisor(RuntimeStatus.RUNNING), tmp_path / "settings.json")
    view._app_lock_enabled = True
    view._grant_app_access()
    view.show_motion_preview()
    assert view._motion_preview is not None
    view._relock_control_center()
    assert view._motion_preview is None
    assert view._app_gate_locked()


def test_tray_pause_from_closed_center_asks_once_without_unlocking_center(qapp, tmp_path, monkeypatch):
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(sup, tmp_path / "settings.json")
    assert view._pin.set_pin("780419")
    view._app_lock_enabled = True
    view._relock_control_center()
    requests = []
    monkeypatch.setattr(view, "_ask_pin", lambda title, _: (requests.append(title) or "780419", True))
    view._tray_primary_action.trigger()
    assert requests == ["Pause protection"] and sup.status() is RuntimeStatus.PAUSED
    assert not view._app_gate_locked() and not view.isVisible()
    monkeypatch.setattr(qapp, "quit", lambda: None)
    view.quit_application()
    assert requests == ["Pause protection"] and view._quitting


@pytest.mark.parametrize("reset", [False, True])
def test_paused_enrollment_still_requires_fresh_action_pin(qapp, tmp_path, monkeypatch, reset):
    monkeypatch.setattr("app.access_pin._ROUNDS", 100)
    sup = FakeSupervisor(RuntimeStatus.PAUSED)
    view = ControlCenter(sup, tmp_path / "settings.json")
    assert view._pin.set_pin("780419")
    view._app_lock_enabled = True
    answers = iter([("", False), ("780419", True)])
    monkeypatch.setattr(view, "_ask_pin", lambda *_: next(answers))
    action = view.start_over_enrollment if reset else view.start_reenrollment
    action()
    assert sup.enrollment_calls == 0
    action()
    assert sup.enrollment_calls == 1


def test_pin_user_tray_clicks_open_only_quick_menu(qapp, tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QSystemTrayIcon
    monkeypatch.setattr("app.access_pin._ROUNDS", 100)
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(sup, tmp_path / "settings.json")
    assert view._pin.set_pin("780419")
    view._app_lock_enabled = True
    view._relock_control_center()
    monkeypatch.setattr(view, "_ask_pin", lambda *_: pytest.fail("no PIN just to view the menu"))
    for click in ("Trigger", "DoubleClick"):
        view._handle_tray_activation(getattr(QSystemTrayIcon.ActivationReason, click))
        assert view._quick.isVisible() and not view.isVisible()
    view._quick.hide()
    view.show_center()
    assert view._access_stack.currentWidget() is not view._access_panel
    view.hide()


def test_pause_aborts_if_protection_locks_while_pin_is_open(qapp, tmp_path, monkeypatch):
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    sup.controls_locked = lambda: False
    view = ControlCenter(sup, tmp_path / "settings.json")
    assert view._pin.set_pin("780419")
    view._app_lock_enabled = True
    view._relock_control_center()
    def answer(*_):
        sup.controls_locked = lambda: True
        return "780419", True
    monkeypatch.setattr(view, "_ask_pin", answer)
    view._tray_primary_action.trigger()
    assert sup.stop_calls == 0


def test_pin_prompt_is_compact_and_does_not_keep_the_pin(qapp, tmp_path):
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QLineEdit

    view = ControlCenter(FakeSupervisor(RuntimeStatus.RUNNING), tmp_path / "settings.json")
    seen = []

    def fill():
        dialog = view._pin_dialog
        field = dialog.findChild(QLineEdit)
        seen.append((dialog.width(), field.echoMode(), field.maxLength(), dialog))
        field.setText("780419")
        dialog.accept()

    QTimer.singleShot(0, fill)
    assert view._ask_pin("Pause protection", "Enter your MajestyGuard PIN") == ("780419", True)
    width, mode, limit, dialog = seen[0]
    assert (width, mode, limit) == (310, QLineEdit.EchoMode.Password, 12)
    assert not dialog.isWindow() and dialog.window() is view._quick
    assert not dialog.findChild(QLineEdit).text() and view._pin_dialog is None


@pytest.mark.parametrize("cancel", ["escape", "outside", "expire", "lock", "hide"])
def test_inline_pin_cancellation_keeps_protection_running(qapp, tmp_path, monkeypatch, cancel):
    from PyQt6.QtCore import QPoint, QTimer

    monkeypatch.setenv("MG_UI_REDUCE_MOTION", "1")
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(sup, tmp_path / "settings.json")
    assert view._pin.set_pin("780419")
    view.show()
    qapp.processEvents()
    seen = []

    def dismiss():
        editor = view._pin_dialog
        QTest.keyClicks(editor.field, "780419")
        seen.append((editor, editor.field.text(), editor._phase, editor.anchor))
        if cancel == "escape":
            QTest.keyClick(editor.field, Qt.Key.Key_Escape)
        elif cancel == "outside":
            QTest.mouseClick(editor.sheet, Qt.MouseButton.LeftButton, pos=QPoint(4, 4))
        elif cancel == "expire":
            editor.expiry.timeout.emit()
        elif cancel == "lock":
            view._relock_control_center()
        else:
            view.hide()

    QTimer.singleShot(0, dismiss)
    view._primary_button.click()
    editor, typed, phase, anchor = seen[0]
    assert (typed, phase, anchor) == ("780419", 1., view._primary_button)
    assert editor.window() is view and not editor.field.text()
    assert view._pin_dialog is None and sup.stop_calls == 0


def test_tray_plays_running_art_only_while_visible(qapp, tmp_path, monkeypatch):
    from PyQt6.QtGui import QMovie

    monkeypatch.delenv("MG_UI_REDUCE_MOTION", raising=False)
    view = ControlCenter(FakeSupervisor(RuntimeStatus.RUNNING), tmp_path / "settings.json")
    view._quick.setProperty("ccReduceMotion", False)
    view._quick.show()
    art = view._quick.aperture
    assert art._movie.state() == QMovie.MovieState.Running
    assert not art._intro
    view._quick.hide()
    assert art._movie.state() == QMovie.MovieState.NotRunning
    assert not art._movie.fileName() and art._still.isNull()
    view._quick.show()
    assert art._movie.state() == QMovie.MovieState.Running
    assert not art._movie.currentPixmap().isNull() and not art._intro
    view._quick.hide()


def test_async_pause_keeps_the_open_control_center_unlocked(qapp, tmp_path, monkeypatch):
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(sup, tmp_path / "settings.json", async_actions=True)
    assert view._pin.set_pin("780419")
    view._app_lock_enabled = True
    view.show_center()
    view._grant_app_access()
    monkeypatch.setattr(view, "_ask_pin", lambda *_: ("780419", True))
    view._primary_button.click()
    view._operation[0].result(timeout=3)
    view._complete_operation()
    assert sup.status() is RuntimeStatus.PAUSED
    assert not view._app_gate_locked()
    view.hide()


def test_header_app_lock_link_reaches_pin_settings(qapp, tmp_path):
    view = ControlCenter(FakeSupervisor(RuntimeStatus.PAUSED), tmp_path / "settings.json")
    view.show()
    view._app_lock_shortcut.click()
    assert view.current_page() == 1
    assert view._stack.currentWidget().widget().layout().itemAt(0).widget() is view._app_lock_card
    assert view._app_lock_switch.isVisible()
    view.hide()


def test_destination_is_explicit_and_failed_change_rolls_back(qapp, tmp_path, monkeypatch):
    sup = FakeSupervisor(RuntimeStatus.PAUSED)
    calls = []
    monkeypatch.setattr(sup, "set_signin_on_overlay", lambda v: calls.append(v) or False, raising=False)
    view = ControlCenter(sup, tmp_path / "settings.json")
    group = view._lock_destination
    assert group.checkedId() == 0 and not calls
    group.button(1).click()
    assert calls == [True] and group.checkedId() == 0
    view._apply_lock_state(True)
    group.button(1).click()
    assert calls == [True] and all(not b.isEnabled() for b in group.buttons())
    view._apply_lock_state(False)
    monkeypatch.setattr(sup, "set_signin_on_overlay", lambda v: calls.append(v) or True)
    group.button(1).click()
    assert group.checkedId() == 1 and calls == [True, True]
    assert "next protection start" in view._destination_note.text()


def test_hide_overview_history_persists_without_touching_the_log(qapp, tmp_path):
    path = tmp_path / "settings.json"
    view = ControlCenter(FakeSupervisor(RuntimeStatus.STOPPED), path)
    history = tmp_path / "audit.log"
    history.write_text("local records", encoding="utf-8")
    view._history_visibility.click()
    assert view._recent_list.isHidden() and view._stat_last.parentWidget().isHidden()
    assert history.read_text(encoding="utf-8") == "local records"
    reopened = ControlCenter(FakeSupervisor(RuntimeStatus.STOPPED), path)
    assert reopened._history_visibility.isChecked()
    reopened._history_visibility.click()
    assert not reopened._recent_list.isHidden()


def test_practice_space_and_two_tabs_never_change_protection(qapp, tmp_path):
    supervisor = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(supervisor, tmp_path / "settings.json")
    view._open_practice()
    practice = view._practice
    QTest.keyClick(practice.pad, Qt.Key.Key_Space)
    assert "Simulated: camera unavailable" in practice.note.text()
    QTest.keyClick(practice.pad, Qt.Key.Key_Tab)
    assert practice.gate.armed
    QTest.keyClick(practice.pad, Qt.Key.Key_Tab)
    assert "Practice complete" in practice.note.text()
    assert not practice.gate.armed
    assert supervisor.start_calls == supervisor.stop_calls == 0
    practice.reject()


def test_from_now_filters_new_events_without_discarding_history(qapp, tmp_path, monkeypatch):
    from app.activity import Activity
    view = ControlCenter(FakeSupervisor(RuntimeStatus.STOPPED), tmp_path / "settings.json")
    monkeypatch.setattr(control_center_module, "time", lambda: 100)
    seen = []
    monkeypatch.setattr(view._activity_list, "set_items", lambda items, _: seen.append([i.title for i in items]))
    view._recent_events = [Activity(99, "Old warning", "", "warn")]
    view._from_now.click()
    assert seen[-1] == []
    view._recent_events[:0] = [Activity(102, "New warning", "", "warn"), Activity(101, "New check", "", "ok")]
    view._filter_activity()
    assert seen[-1] == ["New warning", "New check"]
    view._alerts_only.click()
    assert seen[-1] == ["New warning"]
    view._from_now.click()
    assert seen[-1] == ["New warning", "Old warning"]


def test_practice_outcomes_and_countdown_cleanup(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("MG_UI_REDUCE_MOTION", "0")
    view = ControlCenter(FakeSupervisor(RuntimeStatus.STOPPED), tmp_path / "settings.json")
    view._open_practice()
    dialog = view._practice
    dialog.setProperty("ccReduceMotion", False)
    dialog.fallback()
    assert dialog.expiry.isActive() and dialog.ticks.isActive() and not dialog.track.isHidden()
    dialog.scenario.setCurrentIndex(dialog.scenario.findData("match"))
    assert not dialog.gate.armed and not dialog.ticks.isActive() and dialog.track.isHidden()
    dialog.retry()
    assert dialog.heading.text() == "Owner verified"
    dialog.scenario.setCurrentIndex(dialog.scenario.findData("unknown"))
    dialog.retry()
    assert dialog.heading.text() == "Still locked"
    dialog.setProperty("ccReduceMotion", True)
    dialog.fallback()
    assert dialog.expiry.isActive() and not dialog.ticks.isActive()
    dialog.hide()
    assert not dialog.expiry.isActive() and not dialog.gate.armed


def test_camera_release_alert_requires_a_fresh_closed_snapshot_and_only_fires_once(qapp, tmp_path, monkeypatch):
    view = ControlCenter(FakeSupervisor(RuntimeStatus.RUNNING), tmp_path / "settings.json")
    notices = []
    monkeypatch.setattr(view._tray, "showMessage", lambda *args: notices.append(args))
    snapshot = tmp_path / "camera_health.json"
    stamp = time.time() - 1
    def report(updated, opened):
        snapshot.write_text(json.dumps({"updated_at": updated, "capture_open": opened}), encoding="utf-8")
        view.refresh()
    report(stamp, True)
    view._release_alert.click()
    assert view._release_watch is not None
    report(stamp, False)
    assert not notices
    report(stamp + 0.5, False)
    view.refresh()
    assert len(notices) == 1
    assert view._release_watch is None


def test_disconnected_island_display_preference_is_preserved(qapp, tmp_path):
    view = ControlCenter(FakeSupervisor(RuntimeStatus.STOPPED), tmp_path / "settings.json")
    view._appearance.setValue("islandDisplay", "disconnected")
    view._fill_displays()
    assert view._display_choice.currentData() == "disconnected"
    view._display_choice.setCurrentIndex(0)
    assert view._appearance.value("islandDisplay", "", type=str) == ""


def test_pause_reminder_only_arms_on_success_and_never_resumes(qapp, tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(control_center_module, "monotonic", lambda: now[0])
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(sup, tmp_path / "settings.json")
    notices = []
    monkeypatch.setattr(view, "_show_pause_notice", notices.append)
    pause = sup.pause
    sup.pause = lambda: False
    view._pause_actions[15].trigger()
    assert view._pause_reminder_until is None
    sup.pause = pause
    view._pause_actions[15].trigger()
    assert view._pause_reminder_until == 100 + 15*60
    assert view._quick.primary.text() == "Resume protection"
    now[0] += 901
    view.refresh()
    view.refresh()
    assert len(notices) == 1
    assert sup.start_calls == 0 and sup.status() is RuntimeStatus.PAUSED
    assert "Reminder due" in view._pause_reminder_text.text()
    view.show_page(0)
    view._primary_button.click()
    assert sup.start_calls == 1 and not view._pause_reminder_due


def test_reminder_can_be_cancelled_without_resuming_protection(qapp, tmp_path):
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(sup, tmp_path / "settings.json")
    view._pause_actions[5].trigger()
    view._cancel_reminder_button.click()
    assert view._pause_reminder_until is None
    assert sup.status() is RuntimeStatus.PAUSED
    assert sup.start_calls == 0
    assert not hasattr(view, "_resume_here_button")


def test_motion_preview_does_not_act_on_the_supervisor(qapp, tmp_path, monkeypatch):
    monkeypatch.delenv("MG_UI_REDUCE_MOTION", raising=False)
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(sup, tmp_path / "settings.json")
    view._preview_motion_button.click()
    preview = view._motion_preview
    assert preview is not None and preview.isVisible()
    preview._play_startup.click()
    assert preview.aperture._intro
    preview._show_running.click()
    assert preview.aperture._mode == "running"
    assert not preview.aperture._intro and preview.aperture._movie.frameCount() == 72
    preview._close_shutter.click()
    assert preview.aperture._mode is None
    preview.reject()
    assert view._motion_preview is None
    assert sup.start_calls == sup.stop_calls == 0


def test_new_lifecycle_commands_refuse_when_session_is_locked(qapp, tmp_path):
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(sup, tmp_path / "settings.json")
    sup.controls_locked = lambda: True
    view.pause_with_reminder(15)
    view.stop_protection()
    view.show_motion_preview()
    view.refresh()
    assert sup.stop_calls == 0 and view._motion_preview is None
    assert not view._pause_reminder_button.isEnabled()
def test_camera_privacy_button_opens_only_the_fixed_settings_page(qapp, tmp_path, monkeypatch):
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    opened = []
    monkeypatch.setattr(control_center_module.QDesktopServices, "openUrl", lambda url: opened.append(url.toString()) or True)
    path = tmp_path / "camera_health.json"

    def fault(code):
        path.write_text(json.dumps({"status": "failed", "fault": code, "updated_at": time.time()}))

    view = ControlCenter(sup, tmp_path / "settings.json")
    fault("open_failed")
    view.refresh()
    assert view._camera_privacy_button.isHidden()
    fault("privacy_blocked")
    view.refresh()
    assert not view._camera_privacy_button.isHidden()
    view._camera_privacy_button.click()
    assert opened == ["ms-settings:privacy-webcam"]
    sup.controls_locked = lambda: True
    view.open_camera_privacy_settings()
    assert len(opened) == 1


def test_background_activity_is_saved_without_starting_or_stopping_protection(qapp, tmp_path):
    from app.runtime import Supervisor
    from app.config import load_settings

    settings = tmp_path / "settings.json"
    sup = Supervisor(tmp_path, tmp_path / "python.exe", settings)
    view = ControlCenter(sup, settings)
    choice = view._background_activity
    assert choice.currentData() == "keep_running"
    choice.setCurrentIndex(choice.findData("pause_media"))
    assert load_settings(settings).background_activity == "pause_media"
    assert sup.set_idle_timeout(90)
    assert load_settings(settings).background_activity == "pause_media"
    assert sup.status() is RuntimeStatus.STOPPED
    choice.setCurrentIndex(choice.findData("keep_running"))
    assert load_settings(settings).background_activity == "keep_running"
    view.close()


def test_waiting_for_pause_keeps_event_loop_alive_and_blocks_duplicate_commands(qapp, tmp_path):
    import threading
    from PyQt6.QtCore import QTimer
    from PyQt6.QtTest import QTest
    entered, release = threading.Event(), threading.Event()
    class SlowPause(FakeSupervisor):
        def pause(self):
            entered.set()
            assert release.wait(3)
            super().pause()
            return True

    sup = SlowPause(RuntimeStatus.RUNNING)
    view = ControlCenter(sup, tmp_path / "settings.json", async_actions=True)
    callbacks = []
    try:
        view._run_primary_action()
        assert entered.wait(2)
        QTimer.singleShot(0, lambda: callbacks.append("paintable"))
        QTest.qWait(40)
        view._run_primary_action()
        view.quit_application()
        view._quick_timeout(120)
        view.show_page(2, diagnostics=True)
        assert callbacks == ["paintable"] and sup.stop_calls == 0
        assert "Pausing" in view._detail_label.text()
        assert not view._quick.primary.isEnabled()
        assert not hasattr(sup, "idle_timeout")
    finally:
        release.set()
    view._operation[0].result(timeout=3)
    view._complete_operation()
    assert sup.stop_calls == 1 and view._quick.primary.text() == "Resume protection"
    assert view._quick.primary.isEnabled()


def test_control_center_never_labels_a_dead_daemon_as_protected(qapp, tmp_path):
    supervisor = FakeSupervisor(RuntimeStatus.DEGRADED)
    view = ControlCenter(supervisor, tmp_path / "settings.json")

    view.refresh()

    assert view.status_text() == "Protection degraded"
    assert "protected" not in view.status_text().lower()
    view.close()


def test_control_center_guides_missing_enrollment_to_enrollment_action(qapp, tmp_path):
    supervisor = FakeSupervisor(RuntimeStatus.STOPPED, enrollment_present=False)
    view = ControlCenter(supervisor, tmp_path / "settings.json")

    assert view.primary_action_text() == "Enroll face"
    view._run_primary_action()
    assert supervisor.enrollment_calls == 1
    view.close()


def test_control_center_resume_action_recovers_a_paused_supervisor(qapp, tmp_path):
    supervisor = FakeSupervisor(RuntimeStatus.PAUSED)
    view = ControlCenter(supervisor, tmp_path / "settings.json")

    assert view.primary_action_text() == "Resume protection"
    view._run_primary_action()

    assert supervisor.start_calls == 1
    assert view.status_text() == "Protection running"
    view.close()


def test_control_center_saves_bounded_idle_timeout_for_next_start(qapp, tmp_path):
    supervisor = FakeSupervisor(RuntimeStatus.STOPPED)
    view = ControlCenter(supervisor, tmp_path / "settings.json")
    view._timeout_input.setValue(180)

    view.save_idle_timeout()

    assert supervisor.idle_timeout == 180
    assert "next start" in view.timeout_note_text().lower()
    view.close()


def test_control_center_opens_only_the_local_diagnostics_directory(qapp, tmp_path, monkeypatch):
    supervisor = FakeSupervisor(RuntimeStatus.STOPPED)
    diagnostics_path = tmp_path / "diagnostics"
    supervisor.open_log_directory = lambda: diagnostics_path
    opened = []
    monkeypatch.setattr(
        control_center_module.QDesktopServices,
        "openUrl",
        lambda url: opened.append(url) or True,
    )
    view = ControlCenter(supervisor, tmp_path / "settings.json")

    view.open_diagnostics()

    assert opened == [QUrl.fromLocalFile(str(diagnostics_path))]
    view.close()


def test_control_center_reenrollment_action_uses_guarded_supervisor(qapp, tmp_path):
    supervisor = FakeSupervisor(RuntimeStatus.STOPPED)
    view = ControlCenter(supervisor, tmp_path / "settings.json")

    view.start_reenrollment()

    assert supervisor.enrollment_calls == 1
    view.close()

def test_control_center_timeout_preset_updates_spinbox_and_saves(qapp, tmp_path):
    supervisor = FakeSupervisor(RuntimeStatus.STOPPED)
    view = ControlCenter(supervisor, tmp_path / "settings.json")

    view.apply_timeout_preset(120)

    assert view._timeout_input.value() == 120
    assert supervisor.idle_timeout == 120
    view.close()


def test_perf_chip_reads_only_the_log_tail(qapp, tmp_path):
    log_file = tmp_path / "daemon.log"
    junk = ("x" * 99 + "\n") * 5000  # ~500 KB of unrelated lines
    log_file.write_text(
        "Cold start complete: total=9.99s\n" + junk + "Cold start complete: total=1.23s\nCold start complete: total=",
        encoding="utf-8",
    )
    view = ControlCenter(FakeSupervisor(RuntimeStatus.RUNNING), tmp_path / "settings.json")

    view.refresh()

    assert view._perf_chip.text() == "1.23s"
    view.close()


def test_perf_chip_ignores_a_cold_start_line_outside_the_tail(qapp, tmp_path):
    log_file = tmp_path / "daemon.log"
    log_file.write_text(
        "Cold start complete: total=9.99s\n" + ("y" * 99 + "\n") * 5000,
        encoding="utf-8",
    )
    view = ControlCenter(FakeSupervisor(RuntimeStatus.RUNNING), tmp_path / "settings.json")

    view.refresh()

    assert view._perf_chip.text() == "Not measured"
    view.close()


def test_perf_chip_displays_current_daemon_millisecond_format(qapp, tmp_path):
    (tmp_path / "daemon.log").write_text("Cold start complete: model=830ms warmup=200ms camera=90ms total=1030ms\n")
    view = ControlCenter(FakeSupervisor(RuntimeStatus.RUNNING), tmp_path / "settings.json")
    assert view._perf_chip.text() == "1.03s"
    view.close()


class LockedSupervisor(FakeSupervisor):
    def controls_locked(self):
        return True


def test_control_center_disables_every_control_while_locked(qapp, tmp_path):
    supervisor = LockedSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(supervisor, tmp_path / "settings.json")

    view.refresh()

    assert not view._primary_button.isEnabled()
    assert not view._reenroll_btn.isEnabled()
    assert not view._startover_btn.isEnabled()
    assert not view._timeout_input.isEnabled()
    assert not view._save_timeout_button.isEnabled()
    assert view._preset_buttons and not any(b.isEnabled() for b in view._preset_buttons)
    assert "locked" in view._detail_label.text().lower()
    view.close()


def test_control_center_actions_are_noops_while_locked(qapp, tmp_path):
    supervisor = LockedSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(supervisor, tmp_path / "settings.json")

    view._run_primary_action()
    view.start_reenrollment()
    view.apply_timeout_preset(300)
    view.save_idle_timeout()
    view.quit_application()

    assert supervisor.stop_calls == 0
    assert supervisor.enrollment_calls == 0
    assert not hasattr(supervisor, "idle_timeout")
    assert view._quitting is False
    view.close()


def test_current_timeout_preset_is_highlighted_and_follows_changes(qapp, tmp_path):
    view = ControlCenter(FakeSupervisor(RuntimeStatus.RUNNING), tmp_path / "settings.json")

    def current():
        return [b.property("seconds") for b in view._preset_buttons if b.property("current") == "true"]

    view._timeout_input.setValue(120)
    view.save_idle_timeout()
    assert current() == [120]

    view.apply_timeout_preset(300)
    assert current() == [300]

    view._timeout_input.setValue(77)  # not a preset -> nothing highlighted
    view.save_idle_timeout()
    assert current() == []
    view.close()


# ---------------------------------------------------------------- tabbed UI
import json
import time


class ToggleSupervisor(FakeSupervisor):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.windows_lock = False
        self.refuse = False

    def windows_lock_enabled(self):
        return self.windows_lock

    def set_windows_lock_enabled(self, enabled):
        if self.refuse:
            return False
        self.windows_lock = enabled
        return True


def test_recovery_note_and_reset_are_wired_to_supervisor(qapp, tmp_path):
    class RecoverySupervisor(FakeSupervisor):
        maintained = 0
        reset_calls = 0
        locked = False

        def maintain(self):
            self.maintained += 1

        def recovery_note(self):
            return "Protection restarted automatically."

        def start_enrollment(self, *, start_over=False, allow_pause=False):
            self.reset_calls += int(start_over)
            return True

        def controls_locked(self):
            return self.locked

    sup = RecoverySupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(sup, tmp_path / "settings.json")
    before = sup.maintained
    view.refresh()
    assert sup.maintained == before + 1
    assert view._detail_label.text() == sup.recovery_note()
    view._startover_btn.click()
    assert sup.reset_calls == 1
    sup.locked = True
    view.start_over_enrollment()
    assert sup.reset_calls == 1
    view.close()


def test_enrollment_page_shows_writer_result(qapp, tmp_path):
    view = ControlCenter(FakeSupervisor(RuntimeStatus.RUNNING), tmp_path / "settings.json")
    view.show()
    view.show_page(3)
    assert not view._enroll_result.isVisible()
    (tmp_path / "enroll_result.json").write_text(
        json.dumps({"outcome": "reset_not_authorized", "ts": time.time()}), encoding="utf-8"
    )
    view.refresh()
    assert view._enroll_result.isVisible()
    assert "did not confirm this account" in view._enroll_result.text()
    view.close()


def test_tabs_switch_by_click_and_shortcut_index(qapp, tmp_path):
    view = ControlCenter(FakeSupervisor(RuntimeStatus.RUNNING), tmp_path / "settings.json")
    titles = ["Overview", "Protection", "Activity", "Enrollment", "Appearance"]
    assert [b.text() for b in view._nav] == titles
    for index, title in enumerate(titles):
        view._nav[index].click()
        assert view.current_page() == index
        assert view._page_title.text() == title
        assert view._nav[index].isChecked()
    view.show_page(99)                      # out of range clamps, never raises
    assert view.current_page() == len(titles) - 1
    view.show_page(-4)
    assert view.current_page() == 0
    view.close()


def test_top_tabs_preserve_names_badges_and_page_width_at_both_sizes(qapp, tmp_path):
    view = ControlCenter(FakeSupervisor(RuntimeStatus.RUNNING, enrollment_present=False), tmp_path / "settings.json")
    view.resize(720, 510)
    view.show()
    qapp.processEvents()
    assert view._tab_bar.width() == view.width()
    assert all(btn.compact for btn in view._nav)
    assert len({btn.y() for btn in view._nav}) == 1
    assert view._tab_bar.geometry().bottom() < view._stack.geometry().top()
    for index, btn in enumerate(view._nav):
        assert btn.accessibleName() == btn.text()
        btn.click()
        qapp.processEvents()
        assert view.current_page() == index
        assert view._stack.currentWidget().horizontalScrollBar().maximum() == 0, btn.text()
    assert view._nav[3].accessibleDescription() and view._nav[3].badge()
    view.resize(960, 680)
    qapp.processEvents()
    assert not any(btn.compact for btn in view._nav) and view._nav[-1].isChecked()
    view.close()


def test_toggle_respects_reduced_motion_and_does_not_snap_on_poll(qapp, monkeypatch):
    from app.cc_widgets import Toggle
    switch = Toggle()
    switch.show()
    monkeypatch.setenv("MG_UI_REDUCE_MOTION", "1")
    switch.click()
    assert switch.position == 1 and not switch._animation.state().value
    monkeypatch.delenv("MG_UI_REDUCE_MOTION")
    switch.click()
    switch._animation.setCurrentTime(30)
    before = switch.position
    assert 0 < before < 1
    switch.setChecked(False)
    assert switch.position == before
    switch.hide()
    assert switch.position == 0 and not switch._animation.state().value


def test_theme_survives_reopen_without_writing_protection_settings(qapp, tmp_path):
    path = tmp_path / "settings.json"
    supervisor = ToggleSupervisor(RuntimeStatus.STOPPED)
    view = ControlCenter(supervisor, path)
    next(b for b in view._theme_group.buttons() if b.text() == "Daylight").click()
    assert view.property("ccTheme") == "daylight"
    view.close()
    reopened = ControlCenter(supervisor, path)
    assert reopened._theme_group.checkedButton().text() == "Daylight"
    assert not path.exists()
    reopened.close()


def test_lock_status_error_disables_primary_action(qapp, tmp_path):
    class Unavailable(FakeSupervisor):
        def controls_locked(self):
            raise OSError("disconnected")

    sup = Unavailable(RuntimeStatus.STOPPED)
    view = ControlCenter(sup, tmp_path / "settings.json")
    assert not view._primary_button.isEnabled()
    view._run_primary_action()
    assert sup.start_calls == 0
    view.close()


def test_protection_keeps_settings_and_about_owns_the_overlay_guide(qapp, tmp_path):
    from PyQt6.QtWidgets import QLabel

    view = ControlCenter(FakeSupervisor(RuntimeStatus.RUNNING), tmp_path / "settings.json")
    view.show_page(1)
    assert not any(label.text() == "Privacy overlay"
                   for label in view._stack.currentWidget().findChildren(QLabel))
    assert not hasattr(view, "_windows_lock_toggle")
    view._info_button.click()
    dialog = view._about_dialog
    assert {"Privacy overlay", "Space", "Tab twice", "Win + L"} <= {
        label.text() for label in dialog.findChildren(QLabel)
    }
    dialog.accept()
    view.close()


def test_info_button_opens_and_closes_about_without_changing_tabs(qapp, tmp_path):
    from PyQt6.QtWidgets import QLabel

    view = ControlCenter(FakeSupervisor(RuntimeStatus.RUNNING), tmp_path / "settings.json")
    view.show_page(2)
    view._info_button.click()
    dialog = view._about_dialog
    assert dialog.isVisible()
    assert dialog.windowTitle() == "About MajestyGuard"
    from app import __version__
    assert __version__ in view._info_button.toolTip()
    assert any(label.text() == f"v{__version__}" for label in dialog.findChildren(QLabel))
    assert view.current_page() == 2
    from app.cc_theme import theme_for
    assert theme_for(dialog) == theme_for(view)
    copy = " ".join(label.text() for label in dialog.findChildren(QLabel))
    assert "not the Windows lock screen" in copy
    assert "Tab twice" in copy
    dialog.accept()
    assert view._about_dialog is None
    view.close()


def test_touchpad_settings_button_opens_windows_settings_only_on_click(qapp, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(control_center_module.QDesktopServices, "openUrl",
                        lambda url: calls.append(url.toString()) or True)
    view = ControlCenter(FakeSupervisor(RuntimeStatus.PAUSED), tmp_path / "settings.json")
    view._info_button.click()
    assert calls == []
    view._touchpad_settings_button.click()
    assert calls == ["ms-settings:devices-touchpad"]
    view._about_dialog.accept()
    view.close()


def test_about_film_plays_locally_and_stops_on_control_center_relock(qapp, tmp_path, monkeypatch):
    from PyQt6.QtGui import QMovie
    from PyQt6.QtWidgets import QPushButton

    monkeypatch.setattr(control_center_module.QDesktopServices, "openUrl",
                        lambda *_: pytest.fail("The product film must not open a browser"))
    view = ControlCenter(FakeSupervisor(RuntimeStatus.PAUSED), tmp_path / "settings.json")
    view.show_about()
    about = view._about_dialog
    assert view._about_film is None
    about.findChild(QPushButton, "watchProductFilm").click()
    film = view._about_film
    movie = film._movie
    assert movie.isValid() and movie.frameCount() > 100
    assert film.isVisible() and not movie.currentPixmap().isNull()
    assert not film.findChildren(QPushButton)
    assert movie.state() == QMovie.MovieState.Running
    view._app_lock_enabled = True
    view._relock_control_center()
    assert movie.state() == QMovie.MovieState.NotRunning
    assert view._about_film is None and view._about_dialog is None
    view.show_about()
    assert view._about_dialog is None
    view.close()


def test_about_dismisses_on_lock_and_settings_refuses_a_stale_click(qapp, tmp_path, monkeypatch):
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    sup.controls_locked = lambda: False
    opened = []
    monkeypatch.setattr(control_center_module.QDesktopServices, "openUrl",
                        lambda url: opened.append(url.toString()) or False)
    view = ControlCenter(sup, tmp_path / "settings.json")
    view._info_button.click()
    original_timeout_note = view.timeout_note_text()
    view._touchpad_settings_button.click()
    assert "Bluetooth & devices" in view._touchpad_note.text()
    assert view.timeout_note_text() == original_timeout_note
    sup.controls_locked = lambda: True
    view._touchpad_settings_button.click()
    assert len(opened) == 1
    view.refresh()
    assert view._about_dialog is None and not view._info_button.isEnabled()
    view.close()


def test_copy_diagnostics_shares_status_and_metrics_without_raw_logs(qapp, tmp_path, monkeypatch):
    from app.diagnostics import ProcessReading

    clipboard = []
    monkeypatch.setattr(QApplication, "clipboard", lambda: type(
        "Clipboard", (), {"setText": lambda self, text: clipboard.append(text)}
    )())
    sup = FakeSupervisor(RuntimeStatus.PAUSED)
    sup.diagnostic_processes = lambda: {"Control Center": [42], "Protection": []}
    (tmp_path / "daemon.log").write_text("private local diagnostic line\n", encoding="utf-8")
    view = ControlCenter(sup, tmp_path / "settings.json")
    view._resource_sampler.sample = lambda _: (ProcessReading("Control Center", 42, 24 * 1024 ** 2, 0.1, 60),)
    view._nav[2].click()
    view._activity_modes.button(1).click()
    assert clipboard == []
    view._copy_diagnostics_button.click()
    assert len(clipboard) == 1
    assert "Protection paused" in clipboard[0]
    assert "Worker RAM: 0 MiB" in clipboard[0] and "App RAM: 24.0 MiB" in clipboard[0]
    assert "private local diagnostic line" not in clipboard[0] and str(tmp_path) not in clipboard[0]
    assert "PID" not in clipboard[0]
    report = tmp_path / "support.txt"
    monkeypatch.setattr(control_center_module.QFileDialog, "getSaveFileName", lambda *_: (str(report), ""))
    view._save_report.click()
    assert report.read_text(encoding="utf-8") == clipboard[0]
    view.close()


def finish_history(view):
    for _ in range(3):
        if view._history_pending is None:
            return
        view._history_pending[1].result(timeout=3)
        view._refresh_history(view._state_dir() / "audit.log")
    assert view._history_pending is None


def test_busy_history_read_coalesces_and_does_not_block_navigation(qapp, tmp_path, monkeypatch):
    import threading
    from app import activity
    from daemon.audit_log import AuditLog
    log = AuditLog(tmp_path / "audit.log")
    log.record("daemon_start")
    gate = threading.Event()
    calls = []
    real = activity.read_history_snapshot
    def delayed(path, check):
        calls.append((threading.get_ident(), check))
        assert gate.wait(timeout=3)
        return real(path, check)
    monkeypatch.setattr(activity, "read_history_snapshot", delayed)
    try:
        view = ControlCenter(FakeSupervisor(RuntimeStatus.PAUSED), tmp_path / "settings.json")
        first = view._history_pending
        log.record("unlock_face")
        view.show_page(2)
        view.refresh()
        assert view._history_pending is first
        assert "checking" in view._integrity_title.text().lower()
    finally:
        gate.set()
    finish_history(view)
    assert all(thread != threading.get_ident() for thread, _ in calls)
    assert [check for _, check in calls] == [False, True]
    assert "consistent" in view._integrity_title.text().lower()
    assert view._stat_last.text() == "just now"


def test_activity_tab_shows_history_and_flags_tampering(qapp, tmp_path, monkeypatch):
    import sys
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[2] / "daemon"))
    import audit_log
    log = audit_log.AuditLog(tmp_path / "audit.log")
    log.record("soft_lock", reason="idle")
    log.record("unlock_face")
    view = ControlCenter(FakeSupervisor(RuntimeStatus.RUNNING), tmp_path / "settings.json")
    finish_history(view)
    assert view._stat_last.text() == "just now"
    assert view._history_pending is None
    view.show_page(2)
    finish_history(view)
    assert "consistent" in view._integrity_title.text().lower()
    path = tmp_path / "audit.log"
    path.write_text(path.read_text().replace('"idle"', '"away"'))
    view.refresh()
    finish_history(view)
    assert "altered" in view._integrity_title.text().lower()
    view.close()


def test_activity_tab_shows_camera_and_protection_events_together(qapp, tmp_path):
    (tmp_path / "camera_health.json").write_text(json.dumps({
        "status": "degraded", "headline": "Camera view is dark", "hint": "Uncover the lens",
        "last_backend": "dshow", "recoveries": 1, "next_retry_in_s": 3, "updated_at": time.time(), "events": ["x"],
    }))
    view = ControlCenter(FakeSupervisor(RuntimeStatus.RUNNING), tmp_path / "settings.json")
    view.show_page(2)
    page = view._stack.currentWidget().widget()
    assert page.isAncestorOf(view._activity_list) and page.isAncestorOf(view._camera_headline)
    assert view._camera_headline.text() == "Camera view is dark"
    assert view._stat_camera.text() == "Degraded"
    assert view._nav[2].badge() == "!"
    (tmp_path / "camera_health.json").write_text(json.dumps({
        "status": "healthy", "headline": "", "hint": "", "last_backend": "dshow", "updated_at": time.time(),
    }))
    view.refresh()
    assert view._stat_camera.text() == "Healthy" and view._nav[2].badge() == ""
    view.close()


def test_stale_camera_data_is_not_presented_as_live(qapp, tmp_path):
    (tmp_path / "camera_health.json").write_text(json.dumps({
        "status": "healthy", "last_backend": "dshow", "updated_at": time.time() - 3600,
    }))
    view = ControlCenter(FakeSupervisor(RuntimeStatus.STOPPED), tmp_path / "settings.json")
    assert view._camera_headline.text() == "No live camera data"
    assert view._stat_camera.text() == "Idle"
    view.close()


def test_paused_protection_never_shows_a_recent_camera_snapshot_as_live(qapp, tmp_path):
    (tmp_path / "camera_health.json").write_text(json.dumps({
        "status": "healthy", "last_backend": "dshow", "updated_at": time.time(),
    }))
    view = ControlCenter(FakeSupervisor(RuntimeStatus.PAUSED), tmp_path / "settings.json")
    assert view._camera_headline.text() == "No live camera data"
    view.close()


def test_quit_refuses_to_hide_tray_if_protection_could_not_stop(qapp, tmp_path, monkeypatch):
    supervisor = FakeSupervisor(RuntimeStatus.RUNNING)
    monkeypatch.setattr(supervisor, "stop", lambda: False)
    view = ControlCenter(supervisor, tmp_path / "settings.json")
    exited = []
    monkeypatch.setattr(qapp, "quit", lambda: exited.append(True))
    view.quit_application()
    assert not exited
    assert not view._quitting
    assert view._refresh_timer.isActive()
    view.close()


def test_tray_health_reason_is_not_repeated_on_every_refresh(qapp, tmp_path, monkeypatch):
    supervisor = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(supervisor, tmp_path / "settings.json")
    messages = []
    monkeypatch.setattr(view._tray, "isVisible", lambda: True)
    monkeypatch.setattr(view._tray, "showMessage", lambda *args: messages.append(args))
    supervisor.control_note = lambda: "Protection shutdown could not be confirmed."
    view.refresh()
    view.refresh()
    assert len(messages) == 1
    assert "could not be confirmed" in view._tray.toolTip()
    supervisor.control_note = lambda: ""
    view.refresh()
    supervisor.control_note = lambda: "Protection is busy."
    view.refresh()
    assert len(messages) == 2


def test_active_shortcut_is_reported_consistently_and_fallback_does_not_change_preference(qapp, tmp_path):
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    sup.shortcut_reading = lambda: "ready:G"
    sup.startup_reading = lambda: "ready"
    sup.model_reading = lambda: "parked"
    sup.set_lock_shortcut = lambda key: key == "M"
    view = ControlCenter(sup, tmp_path / "settings.json")
    view.show_diagnostics()
    view.refresh()
    view.show_about()
    combo = "Ctrl+Alt+Shift+G"
    assert combo in view._tray.toolTip() and combo in view._shortcut_note.text()
    assert view._health_values["Lock shortcut"].text() == combo
    assert view._health_values["Engine"].text() == "Models parked"
    assert view._about_lock_key.text() == combo
    assert view._shortcut_keys.checkedButton().text() == "L"
    sup.shortcut_reading = lambda: "unavailable"
    view.refresh()
    assert view._about_lock_key.text() == "Not registered"
    assert "15 seconds" in view._shortcut_note.text()
    view._about_dialog.reject()
    view._shortcut_keys.button(1).click()
    assert view._shortcut_keys.checkedId() == 0 and "Could not" in view._shortcut_note.text()
    view._shortcut_keys.button(2).click()
    assert view._preferred_key == "M" and "Waiting" in view._shortcut_note.text()
    sup.shortcut_reading = lambda: "ready:M"
    view.refresh()
    assert view._shortcut_note.text() == "Active: Ctrl+Alt+Shift+M"
    view._apply_lock_state(True)
    assert not any(key.isEnabled() for key in view._shortcut_keys.buttons())
    view.close()


def test_diagnostics_distinguishes_worker_ram_from_control_center(qapp, tmp_path):
    from app.diagnostics import ProcessReading

    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    sup.diagnostic_processes = lambda: {"Control Center": [42], "Protection": [84]}
    view = ControlCenter(sup, tmp_path / "settings.json")
    mib = 1024 ** 2
    ui = ProcessReading("Control Center", 42, 24 * mib, 0.1, 60)
    worker = ProcessReading("Protection", 84, 64 * mib, 1.5, 12, private_bytes=320 * mib)
    view._resource_sampler.sample = lambda _groups: (ui, worker)
    view.show_diagnostics()
    assert view._worker_ram.text() == "64.0 MiB"
    assert view._private_commit.text() == "Private commit: 320.0 MiB"
    assert view._center_ram.text() == "24.0 MiB"
    assert "84" in view._process_detail.text()
    view._resource_sampler.sample = lambda _groups: (ui,)
    view._primary_button.click()
    assert sup.stop_calls == 1
    assert view._worker_ram.text() == "0 MiB"
    assert not view._private_commit.text()
    assert "84" not in view._process_detail.text()
    view.close()


def test_live_camera_release_is_shown_as_parked(qapp, tmp_path):
    (tmp_path / "camera_health.json").write_text(json.dumps({
        "status": "healthy", "last_backend": "dshow", "capture_open": False, "updated_at": time.time(),
    }))
    view = ControlCenter(FakeSupervisor(RuntimeStatus.RUNNING), tmp_path / "settings.json")
    assert view._stat_camera.text() == "Parked"
    assert view._camera_headline.text() == "Camera parked"
    view.close()


def test_diagnostics_reports_latest_measured_verify_and_camera_open(qapp, tmp_path):
    (tmp_path / "daemon.log").write_text(
        "[VerifyTiming] outcome=owner_verified camera_ready_ms=1891 first_result_ms=2188 decision_ms=2656\n",
        encoding="utf-8",
    )
    view = ControlCenter(FakeSupervisor(RuntimeStatus.RUNNING), tmp_path / "settings.json")
    view.show_diagnostics()
    assert view._verify_time.text() == "2.66 s"
    assert view._camera_open_time.text() == "1.89 s"
    view.close()


def test_diagnostics_shows_confirmed_health_and_historical_timings(qapp, tmp_path, monkeypatch):
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    sup.startup_reading = lambda: "loading"
    sup.diagnostic_processes = lambda: {"Protection": []}
    (tmp_path / "camera_health.json").write_text(json.dumps({
        "status": "healthy", "capture_open": False, "updated_at": time.time(),
    }))
    (tmp_path / "daemon.log").write_text(
        "Cold start complete: model=830ms warmup=200ms camera=90ms total=1030ms\n"
        "[VerifyTiming] outcome=owner_verified camera_ready_ms=112 first_result_ms=457 decision_ms=865\n"
        "[VerifyTiming] outcome=timeout decision_ms=13000\n", encoding="utf-8",
    )
    view = ControlCenter(sup, tmp_path / "settings.json")
    view.show_page(2, diagnostics=True)
    assert view._health_values["Engine"].text() == "Loading"
    assert view._health_values["Camera"].text() == "Awaiting worker"
    assert view._startup_breakdown.text() == "Models 0.83 s  |  Warmup 0.20 s  |  Total 1.03 s"
    assert view._first_result_time.text() == "0.46 s"
    sup.startup_reading = lambda: "ready"
    view.refresh()
    assert view._health_values["Engine"].text() == "Ready"
    assert view._health_values["Camera"].text() == "Parked"
    assert view._health_values["Worker"].text() == "No tracked worker readings"
    clipboard = []
    monkeypatch.setattr(QApplication, "clipboard", lambda: type("Clipboard", (), {"setText": staticmethod(clipboard.append)})())
    view.copy_diagnostics()
    assert "Camera: Parked" in clipboard[-1] and "Models 0.83 s" in clipboard[-1]
    sup._status = RuntimeStatus.PAUSED
    view.refresh()
    assert view._health_values["Camera"].text() == "Not requested"
    assert view._health_values["Worker"].text() == "Offloaded"
    view.close()


def test_latest_timing_reader_rejects_partial_records(tmp_path):
    from app.diagnostics import TimingSnapshot, read_timing_snapshot

    log = tmp_path / "daemon.log"
    log.write_text("Cold start complete: model=12ms warmup=24ms camera=0ms total=36ms\n"
                   "Cold start complete: model=100ms warmup=9ms camera=0ms total=2ms\n"
                   "[VerifyTiming] outcome=owner_verified camera_ready_ms=30 first_result_ms=50 decision_ms=75\n"
                   "[VerifyTiming] outcome=owner_verified first_result_ms=90 decision_ms=9",
                   encoding="utf-8")
    assert read_timing_snapshot(log) == TimingSnapshot(12, 24, 36, 30, 50, 75)

def test_diagnostics_stop_button_stops_degraded_worker(qapp, tmp_path):
    supervisor = FakeSupervisor(RuntimeStatus.DEGRADED)
    view = ControlCenter(supervisor, tmp_path / "settings.json")
    view.show_diagnostics()
    view._stop_button.click()
    assert supervisor.stop_calls == 1
    assert view.status_text() == "Protection stopped"
    assert not view._stop_button.isEnabled()
    view.close()


def test_missing_enrollment_badges_the_enrollment_tab(qapp, tmp_path):
    view = ControlCenter(FakeSupervisor(RuntimeStatus.STOPPED, enrollment_present=False), tmp_path / "settings.json")
    assert view._nav[3].badge() == "!"
    assert view._reenroll_btn.text() == "Enroll face"
    assert view._side_pill.text() == "Enroll to start"
    view.close()


def test_timeout_stat_follows_a_saved_change(qapp, tmp_path):
    view = ControlCenter(FakeSupervisor(RuntimeStatus.RUNNING), tmp_path / "settings.json")
    view.apply_timeout_preset(300)
    assert view._stat_timeout.text() == "5 min"
    view.apply_timeout_preset(90)
    assert view._stat_timeout.text() == "1 min 30 s"
    view.close()


def test_quick_controls_share_primary_state_and_reject_stale_actions(qapp, tmp_path):
    sup = FakeSupervisor(RuntimeStatus.PAUSED)
    view = ControlCenter(sup, tmp_path / "settings.json")
    panel = view._quick
    assert panel.primary.text() == "Resume protection"
    panel.primary.click()
    assert sup.start_calls == 1 and panel.primary.text() == "Pause protection"
    sup._status = RuntimeStatus.STOPPED
    panel.primary.click()
    assert sup.start_calls == 1 and sup.stop_calls == 0  # stale Pause must never start it
    assert panel.primary.text() == "Start protection"
    sup.controls_locked = lambda: True
    panel.primary.click()
    assert sup.start_calls == 1
    view.refresh()
    assert not panel.primary.isEnabled() and not view._quick_button.isEnabled()


def test_quick_routes_work_and_locked_session_does_not_raise_center(qapp, tmp_path):
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(sup, tmp_path / "settings.json")
    assert "diagnostics" not in view._quick.routes
    for key, index in (("activity", 2), ("protection", 1)):
        view._quick.routes[key].click()
        assert view.current_page() == index and view.isVisible()
    view.show_diagnostics()
    assert view.current_page() == 2 and view._diagnostics_view.isVisible()
    view._quick.routes["activity"].click()
    assert view._events_view.isVisible() and view._diagnostics_view.isHidden()
    view.hide()
    sup.controls_locked = lambda: True
    view._quick.open_center.click()
    assert not view.isVisible() and view.current_page() == 2


def test_tray_position_uses_logical_coordinates_of_taskbar_monitor():
    from PyQt6.QtCore import QRect, QSize
    from app.quick_controls import popup_position
    work = QRect(-1920, 40, 1920, 1040)
    for anchor in (QRect(-152, 0, 20, 20), QRect(-9, 1079, 18, 18), QRect(-1921, 500, 18, 18)):
        size = QSize(340, 380)
        assert work.contains(QRect(popup_position(anchor, work, size), size))


def test_quick_panel_dismisses_on_escape_and_lock_without_mutating_protection(qapp, tmp_path, monkeypatch):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    monkeypatch.setenv("MG_UI_REDUCE_MOTION", "1")
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(sup, tmp_path / "settings.json")
    view._quick_from_window()
    assert view._quick.isVisible() and not view.isVisible()
    assert not view._quick._entry.state().value
    QTest.keyClick(view._quick, Qt.Key.Key_Escape)
    assert not view._quick.isVisible()
    view._quick_from_window()
    sup.controls_locked = lambda: True
    view.refresh()
    assert not view._quick.isVisible() and sup.stop_calls == 0


def test_activity_filter_uses_cached_recent_events_and_survives_refresh(qapp, tmp_path):
    from daemon.audit_log import AuditLog
    log = AuditLog(tmp_path / "audit.log")
    log.record("unlock_face")
    log.record("camera_fault", fault="black_frames")
    view = ControlCenter(FakeSupervisor(RuntimeStatus.RUNNING), tmp_path / "settings.json")
    finish_history(view)
    view._event_kind.setCurrentText("Face checks")
    assert len(view._activity_list._times) == 1
    view._event_kind.setCurrentText("Enrollment")
    assert not view._activity_list._times
    view._event_kind.setCurrentIndex(0)
    view._activity_search.setText("LENS")
    assert len(view._activity_list._times) == 1
    view._alerts_only.click()
    view.refresh()
    assert len(view._activity_list._times) == 1
    assert len(view._recent_list._times) == 2
    view._activity_search.setText("unlocked")
    assert not view._activity_list._times
    view._alerts_only.click()
    assert len(view._activity_list._times) == 1


def test_memory_trace_expires_old_readings_and_preserves_unknowns(qapp):
    from app.cc_widgets import MemoryTrace
    trace = MemoryTrace(None)
    for n in range(80):
        trace.observe(n, now=n)
    trace.observe(None, now=79.1)
    assert len(trace._points) <= 61 and trace._points[-1][1] is None
    trace.observe(0, now=200)
    assert list(trace._points) == [(200, 0)]


def test_page_transition_drops_old_effect_and_honors_reduced_motion(qapp, tmp_path, monkeypatch):
    monkeypatch.delenv("MG_UI_REDUCE_MOTION", raising=False)
    view = ControlCenter(FakeSupervisor(RuntimeStatus.PAUSED), tmp_path / "settings.json")
    view.show()
    view.show_page(1)
    old = view._stack.currentWidget()
    assert old.graphicsEffect() is None
    motion = view._tab_bar._motion
    assert motion.state().value
    motion.setCurrentTime(60)
    intermediate = view._tab_bar._line.geometry()
    view.show_page(2)
    assert old.pos().isNull()
    assert view._stack._slide.state().value
    assert motion.startValue() == intermediate
    motion.setCurrentTime(motion.duration())
    assert view._nav[2].geometry().contains(view._tab_bar._line.geometry())
    monkeypatch.setenv("MG_UI_REDUCE_MOTION", "1")
    view.show_page(0)
    assert not motion.state().value
    assert not view._stack._slide.state().value
    assert view._stack.currentWidget().pos().isNull()
    view.hide()


def test_shutter_uses_only_explicit_live_capture_readings(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("MG_UI_REDUCE_MOTION", "1")
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(sup, tmp_path / "settings.json")
    for field, expected in (({}, "Not reported"), ({"capture_open": True}, "In use"),
                            ({"capture_open": False}, "Parked")):
        (tmp_path / "camera_health.json").write_text(json.dumps(
            {"updated_at": time.time(), "status": "healthy", **field}))
        view.refresh()
        assert view._camera_caption.text() == expected
        for aperture in (view._aperture, view._quick.aperture):
            assert aperture.opening == float(expected == "In use")
            assert not aperture._travel.state().value


def test_overview_plays_supplied_reel_only_while_visible_and_active(qapp, tmp_path, monkeypatch):
    from PyQt6.QtGui import QMovie
    from PyQt6.QtTest import QTest

    monkeypatch.delenv("MG_UI_REDUCE_MOTION", raising=False)
    sup = FakeSupervisor(RuntimeStatus.PAUSED)
    view = ControlCenter(sup, tmp_path / "settings.json")
    view.show()
    art = view._aperture
    try:
        assert art._movie is None
        for status in (RuntimeStatus.STARTING, RuntimeStatus.RUNNING):
            before = art._movie.currentFrameNumber() if art._movie else None
            sup._status = status
            view.refresh()
            assert art._movie.isValid() and 180 <= art._movie.frameCount() <= 204
            assert art._movie.state() == QMovie.MovieState.Running
            assert art._movie.speed() == 100
            assert view._camera_caption.text() == "Not reported"
            assert art.opening == 0
            assert view._quick.aperture._movie is None
            if before is None:
                for _ in range(20):
                    QTest.qWait(20)
                    if art._movie.currentFrameNumber() > 0:
                        break
            else:
                assert before > 0 and art._movie.currentFrameNumber() == before
        first = art._movie.currentFrameNumber()
        view.refresh()
        assert art._movie.currentFrameNumber() == first
        QTest.qWait(160)
        assert art._movie.currentFrameNumber() > first

        view.show_page(1)
        assert art._movie.state() == QMovie.MovieState.NotRunning
        view.show_page(0)
        assert art._movie.state() == QMovie.MovieState.Running
        assert art._movie.frameCount() == 72 and art._movie.speed() == 75
        view._set_reduced_motion(True)
        assert art._movie.state() == QMovie.MovieState.NotRunning
        assert art._art_opacity == 1 and not art._still.isNull()
        view._set_reduced_motion(False)
        assert art._movie.state() == QMovie.MovieState.Running
        sup._status = RuntimeStatus.PAUSED
        view.refresh()
        assert art._movie.state() == QMovie.MovieState.NotRunning
        assert art._closing and not art._last_image.isNull()
        art._fade.setCurrentTime(art._fade.duration())
        assert art._art_opacity == 0
        assert art._last_image is None and art._still.isNull()
        assert not art._movie.fileName() and not art._closing
    finally:
        view.hide()


def test_worker_starting_can_be_paused_and_never_implies_ready(qapp, tmp_path):
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(sup, tmp_path / "settings.json")
    for phase, title in (("loading", "Starting protection"), ("unconfirmed", "Startup not confirmed"),
                         ("profile-unavailable", "Face profile unavailable"), ("ready", "Protection running")):
        sup.startup_reading = lambda: phase
        view.refresh()
        assert view.status_text() == title
        assert view._primary_button.isEnabled() and view.primary_action_text() == "Pause protection"


def test_loading_daemon_never_reuses_a_parked_snapshot(qapp, tmp_path):
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    sup.startup_reading = lambda: "loading"
    snapshot = tmp_path / "camera_health.json"
    for age in (0, 3600):
        snapshot.write_text(json.dumps({"updated_at": time.time()-age, "capture_open": False}))
        view = ControlCenter(sup, tmp_path / "settings.json")
        assert view._stat_camera.text() == "Not reported"
        assert view._camera_caption.text() == "Not reported"
        view.close()


def test_enrollment_rechecks_worker_after_pin(qapp, tmp_path, monkeypatch):
    sup = FakeSupervisor(RuntimeStatus.DEGRADED)
    view = ControlCenter(sup, tmp_path / "settings.json")
    actions = []
    def authorize(_):
        sup.status = lambda: RuntimeStatus.RUNNING
        return True
    monkeypatch.setattr(view, "_confirm_pin_action", authorize)
    monkeypatch.setattr(sup, "start_enrollment", lambda **kw: actions.append(kw) or True)
    view.start_reenrollment()
    assert actions == [{"start_over": False, "allow_pause": True}]


def test_minimize_parks_dashboard_animation_and_restore_resumes(qapp, tmp_path, monkeypatch):
    from PyQt6.QtGui import QMovie
    monkeypatch.delenv("MG_UI_REDUCE_MOTION", raising=False)
    view = ControlCenter(FakeSupervisor(RuntimeStatus.RUNNING), tmp_path / "settings.json")
    try:
        view.show()
        qapp.processEvents()
        movie = view._aperture._movie
        assert movie.state() == QMovie.MovieState.Running
        view.showMinimized()
        qapp.processEvents()
        assert movie.state() == QMovie.MovieState.NotRunning
        view.showNormal()
        qapp.processEvents()
        assert movie.state() == QMovie.MovieState.Running
    finally:
        view.hide()

def test_resume_animates_while_worker_is_pending_then_recovers_on_failure(qapp, tmp_path, monkeypatch):
    import threading
    from PyQt6.QtGui import QMovie

    monkeypatch.delenv("MG_UI_REDUCE_MOTION", raising=False)
    release = threading.Event()
    sup = FakeSupervisor(RuntimeStatus.PAUSED)

    def resume():
        release.wait(3)
        return False

    sup.resume = resume
    view = ControlCenter(sup, tmp_path / "settings.json", async_actions=True)
    view.show()
    try:
        view._primary_button.click()
        assert view._operation is not None
        assert view._aperture._movie.state() == QMovie.MovieState.Running
        release.set()
        view._operation[0].result(timeout=3)
        view._complete_operation()
        assert view._aperture._movie.state() == QMovie.MovieState.NotRunning
        assert view.status_text() == "Protection paused"
    finally:
        release.set()
        view.hide()


def test_transport_icon_morphs_on_state_change_not_poll(qapp, tmp_path, monkeypatch):
    monkeypatch.delenv("MG_UI_REDUCE_MOTION", raising=False)
    sup = FakeSupervisor(RuntimeStatus.PAUSED)
    view = ControlCenter(sup, tmp_path / "settings.json")
    view.show()
    button = view._primary_button
    button.click()
    button._tween.setCurrentTime(55)
    phase = button.transportPhase
    assert 0 < phase < 1
    view.refresh()
    assert button.transportPhase == phase
    view.hide()
    assert not button._tween.state().value


def test_tray_timeout_persists_only_confirmed_values_and_rechecks_lock(qapp, tmp_path):
    sup = FakeSupervisor(RuntimeStatus.PAUSED)
    view = ControlCenter(sup, tmp_path / "settings.json")
    view._quick.presets[120].click()
    assert sup.idle_timeout == 120 and view._quick.readings["protection"].text() == "2 min"
    assert view._quick.presets[120].isChecked()
    sup.set_idle_timeout = lambda _: False
    view._quick.presets[300].click()
    assert view._quick.presets[120].isChecked() and not view._quick.presets[300].isChecked()
    assert "could not be saved" in view._quick.note.text()
    sup.controls_locked = lambda: True
    view._quick_timeout(30)
    assert sup.idle_timeout == 120
    assert not any(b.isEnabled() for b in view._quick.presets.values())


def test_failed_preset_rolls_back_both_views_and_keeps_live_status(qapp, tmp_path):
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(sup, tmp_path / "settings.json")
    live = view._detail_label.text()
    view._quick.presets[120].click()
    assert view._detail_label.text() == live
    sup.set_idle_timeout = lambda _: False
    view._quick.presets[300].click()
    assert view._timeout_input.value() == 120
    assert [b.property("seconds") for b in view._preset_buttons
            if b.property("current") == "true"] == [120]
    assert "could not be saved" in view._quick.note.text()
    assert view._detail_label.text() == live
    sup._status = RuntimeStatus.PAUSED
    view.refresh()
    assert view._quick.note.text() == view._detail_label.text() != live
    view._timeout_input.setValue(85)
    assert "Unsaved" in view.timeout_note_text()


def test_tray_open_restores_minimized_window(qapp, tmp_path):
    view = ControlCenter(FakeSupervisor(RuntimeStatus.RUNNING), tmp_path / "settings.json")
    view.showMinimized()
    qapp.processEvents()
    assert view.isMinimized()
    view._quick.open_center.click()
    qapp.processEvents()
    assert view.isVisible() and not view.isMinimized()


def test_feedback_expires_and_never_masks_a_changed_protection_state(qapp, tmp_path, monkeypatch):
    clock = [180.]
    monkeypatch.setattr(control_center_module, "monotonic", lambda: clock[0])
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(sup, tmp_path / "settings.json")
    live = view._detail_label.text()
    view._result_note(False, "Temporary notice")
    assert view._quick.note.text() == "Temporary notice"
    clock[0] += 10.
    view.refresh()
    assert view._quick.note.text() == live
    view._result_note(False, "Temporary notice")
    sup._status = RuntimeStatus.DEGRADED
    view.refresh()
    assert "unexpectedly" in view._quick.note.text()
    assert not view._action_note


def test_action_pin_retry_updates_without_reopening_the_prompt(qapp, tmp_path, monkeypatch):
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(sup, tmp_path / "settings.json")
    live = view._quick.note.text()
    assert view._pin.set_pin("780419")
    remaining = [12]
    monkeypatch.setattr(view._pin, "wait_seconds", lambda: remaining[0])
    view._primary_button.click()
    assert "12s" in view._quick.note.text() and sup.stop_calls == 0
    remaining[0] = 4
    view.refresh()
    assert "4s" in view._quick.note.text()
    remaining[0] = 0
    view.refresh()
    assert view._quick.note.text() == live and not view._pin_retry_note


@pytest.mark.parametrize("marker", [b"\xff", b"<b>READY</b>", b"UNLOCKED" + b" " * 4096])
def test_damaged_status_never_breaks_refresh_or_looks_live(qapp, tmp_path, marker):
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(sup, tmp_path / "settings.json")
    (tmp_path / "lock_state.txt").write_bytes(marker)
    view.refresh()
    assert view._lock_chip.text() == "Unavailable"
    assert view._stat_camera.text() == "Not reported"
    (tmp_path / "lock_state.txt").write_bytes(b"VERIFYING\r\n")
    view.refresh()
    assert view._lock_chip.text() == "Verifying"


def test_appearance_motion_preference_applies_to_tray_and_survives_reopening(qapp, tmp_path, monkeypatch):
    from app.cc_theme import reduced_motion
    monkeypatch.delenv("MG_UI_REDUCE_MOTION", raising=False)
    path = tmp_path / "settings.json"
    sup = FakeSupervisor(RuntimeStatus.PAUSED)
    view = ControlCenter(sup, path)
    view._motion_switch.click()
    assert reduced_motion(view._quick.aperture)
    reopened = ControlCenter(sup, path)
    assert reopened._motion_switch.isChecked() and reduced_motion(reopened._aperture)
    assert not path.exists()


def test_background_poll_maintains_runtime_without_rebuilding_hidden_dashboard(qapp, tmp_path):
    sup = FakeSupervisor(RuntimeStatus.PAUSED)
    calls = []
    sup.maintain = lambda: calls.append("maintain")
    view = ControlCenter(sup, tmp_path / "settings.json")
    view._refresh_pages = lambda: calls.append("pages")
    calls.clear()
    view._refresh_timer.timeout.emit()
    assert calls == ["maintain"]
    view._refresh_timer.stop()


# ------------------------------------------------------------ Helium UI lane


def test_lock_mode_indicator_reports_unknown_when_running_and_tracks_states(qapp, tmp_path, monkeypatch):
    from app.config import RuntimeSettings, save_settings

    settings_path = tmp_path / "settings.json"
    save_settings(settings_path, RuntimeSettings(windows_signin_on_overlay=True))
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    monkeypatch.setattr(
        sup, "set_guarded_overlay",
        lambda: save_settings(settings_path, RuntimeSettings(guarded_overlay=True)) or True,
        raising=False,
    )
    monkeypatch.setattr(
        sup, "set_signin_on_overlay",
        lambda enabled: save_settings(settings_path, RuntimeSettings(windows_signin_on_overlay=enabled)) or True,
        raising=False,
    )
    view = ControlCenter(sup, settings_path)
    expected = "Current: Unknown · Next start: Windows sign-in"
    assert view._overview_lock_mode.text() == expected
    assert view._protection_lock_mode.text() == expected
    assert view._quick.lock_mode.text() == expected
    assert view._readiness_values["Lock mode"].text() == expected
    with monkeypatch.context() as active:
        active.setattr(sup, "lock_mode_reading", lambda: "windows", raising=False)
        view.refresh()
        assert view._quick.lock_mode.text() == "Current: Windows sign-in"
        active.setattr(sup, "lock_mode_reading", lambda: "overlay")
        view.refresh()
        assert view._overview_lock_mode.text() == "Current: Privacy overlay · Next start: Windows sign-in"

    # Changing destination while running flags a pending restart without claiming live active mode.
    view._lock_destination.button(2).click()
    pending = "Current: Unknown · Next start: Guarded overlay (restart)"
    assert view._overview_lock_mode.text() == pending
    assert view._protection_lock_mode.text() == pending
    assert view._quick.lock_mode.text() == pending
    assert "next protection start" in view._destination_note.text()
    view.show_diagnostics()
    assert view._readiness_title.text() == "Restart pending"

    # Reverting back clears the pending marker, while current stays Unknown.
    view._lock_destination.button(1).click()
    assert view._overview_lock_mode.text() == expected

    # Inactive states report Stopped / Paused / Inactive honestly.
    for status, label in (
        (RuntimeStatus.PAUSED, "Paused"),
        (RuntimeStatus.STOPPED, "Stopped"),
        (RuntimeStatus.DEGRADED, "Inactive"),
    ):
        sup._status = status
        view.refresh()
        assert view._overview_lock_mode.text() == f"Current: {label} · Next start: Windows sign-in"
        assert view._quick.lock_mode.text() == f"Current: {label} · Next start: Windows sign-in"

    # Corrupt settings.json surfaces Unknown instead of silently defaulting to Privacy overlay.
    settings_path.write_text("{corrupt", encoding="utf-8")
    sup._status = RuntimeStatus.RUNNING
    view.refresh()
    assert view._overview_lock_mode.text() == "Current: Unknown · Next start: Unknown"
    view.close()


def test_enrollment_coverage_map_uses_non_biometric_metadata_and_explicit_unknowns(qapp, tmp_path, monkeypatch):
    from app import activity

    settings_path = tmp_path / "settings.json"
    meta_path = tmp_path / "embeddings_v2_meta.json"
    sup = FakeSupervisor(RuntimeStatus.PAUSED, enrollment_present=True)
    view = ControlCenter(sup, settings_path)
    view.show()
    view.show_page(3)

    # Missing metadata -> Unknown (never fabricated 0% or healthy).
    assert not view._coverage_card.isHidden()
    assert view._coverage_map.is_unknown
    assert "Unknown" in view._coverage_note.text()
    assert "Unknown" in view._coverage_map.toolTip()

    # Non-continuous-coverage profile -> Unknown.
    meta_path.write_text(json.dumps({"profile": "quick", "selected_count": 10}), encoding="utf-8")
    view.refresh()
    assert view._coverage_map.is_unknown
    assert "Unknown" in view._coverage_note.text()

    # Malformed / corrupt metadata -> Unknown.
    meta_path.write_text("{bad json", encoding="utf-8")
    view.refresh()
    assert view._coverage_map.is_unknown

    # Unrecognized-only buckets (even with bucket_counts present) -> Unknown.
    meta_path.write_text(json.dumps({
        "profile": "continuous-coverage",
        "selected_count": 2,
        "bucket_counts": {"up": 5},
        "selected_samples": [{"angle": "mystery"}, {"angle": 123}],
    }), encoding="utf-8")
    view.refresh()
    assert view._coverage_map.is_unknown
    assert "Unknown" in view._coverage_note.text()

    # Recognized partial continuous-coverage metadata ignores bucket_counts and embedding keys.
    calls = []
    real_loader = activity.load_enrollment_metadata
    monkeypatch.setattr(
        activity, "load_enrollment_metadata",
        lambda path: calls.append(path) or {
            "profile": "continuous-coverage",
            "selected_count": 5,
            "pitch_reliable": False,
            "bucket_counts": {"up": 99},
            "selected_samples": [
                {"angle": "center", "embedding": [0.1, 0.2]},
                {"angle": "center"},
                {"angle": "left_mild"},
                {"angle": "near"},
                {"angle": "dim"},
                {"angle": "unrecognized_bucket"},
            ],
        },
    )
    meta_path.write_text("x", encoding="utf-8")
    view.refresh()
    assert not view._coverage_map.is_unknown
    assert view._coverage_map.coverage_counts == {"center": 2, "left_mild": 1, "near": 1, "dim": 1}
    assert "up" not in view._coverage_map.coverage_counts
    assert "embedding" not in view._coverage_map.toolTip().lower()
    assert "Straight ahead: 2" in view._coverage_map.toolTip()
    assert calls

    # Grab renders cleanly without error for populated and unknown states.
    assert not view._coverage_map.grab().isNull()
    view._coverage_map.set_coverage(None, reason="Coverage: Unknown.")
    assert not view._coverage_map.grab().isNull()

    # Missing enrollment hides the coverage card.
    monkeypatch.setattr(activity, "load_enrollment_metadata", real_loader)
    sup._enrollment_present = False
    view.refresh()
    assert view._coverage_card.isHidden()
    assert view._coverage_map.is_unknown
    view.hide()


def test_unified_readiness_view_and_safe_diagnostics_copy(qapp, tmp_path, monkeypatch):
    from app.diagnostics import ProcessReading

    clipboard = []
    monkeypatch.setattr(QApplication, "clipboard", lambda: type(
        "Clipboard", (), {"setText": staticmethod(clipboard.append)}
    )())
    meta_path = tmp_path / "embeddings_v2_meta.json"
    meta_path.write_text(json.dumps({
        "profile": "continuous-coverage",
        "selected_count": 137,
        "selected_samples": [{"angle": "center"}, {"angle": "right_wide"}],
    }), encoding="utf-8")
    (tmp_path / "camera_health.json").write_text(json.dumps({
        "status": "healthy", "capture_open": False, "updated_at": time.time(),
    }), encoding="utf-8")
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(sup, tmp_path / "settings.json")
    view.show_diagnostics()

    # Exact existing _health_values keys preserved (smoke test contract keeps "Not reported").
    assert list(view._health_values) == ["Worker", "Engine", "Camera", "Lock shortcut"]
    assert view._health_values["Engine"].text() == "Not reported"
    assert view._health_values["Lock shortcut"].text() == "Not reported"
    assert view._health_values["Worker"].text() == "Readings unavailable"
    assert view._readiness_title.text() == "Unknown"

    # Empty worker readings (no Protection process) must not be reported as confirmed.
    sup.startup_reading = lambda: "ready"
    sup.shortcut_reading = lambda: "ready:L"
    sup.diagnostic_processes = lambda: {"Control Center": [10], "Protection": []}
    view._resource_sampler.sample = lambda _: ()
    view.refresh()
    assert view._readiness_title.text() == "Partially confirmed"

    # Confirmed engine/camera/shortcut/worker still leaves active lock mode Unknown.
    sup.diagnostic_processes = lambda: {"Control Center": [10], "Protection": [20]}
    view._resource_sampler.sample = lambda _: (
        ProcessReading("Control Center", 10, 20 * 1024 ** 2, 0.1, 30),
        ProcessReading("Protection", 20, 40 * 1024 ** 2, 0.5, 30),
    )
    view.refresh()
    assert view._readiness_title.text() == "Running (lock mode Unknown)"
    assert view._readiness_values["Enrollment"].text() == "Present"
    assert view._readiness_values["Lock mode"].text() == "Current: Unknown · Next start: Privacy overlay"

    # Copied diagnostics contains lock mode but NO raw paths, PIDs, logs, or enrollment details.
    view._copy_diagnostics_button.click()
    assert len(clipboard) == 1
    copied = clipboard[0]
    assert "Lock mode (current): Unknown" in copied
    assert "Lock mode (next start): Privacy overlay" in copied
    for forbidden in (str(tmp_path), "PID", "Enrollment", "template", "Coverage scan", "right_wide", "137"):
        assert forbidden not in copied
    view.close()


def test_pin_gating_preserved_on_all_destructive_actions(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr("app.access_pin._ROUNDS", 100)
    sup = FakeSupervisor(RuntimeStatus.RUNNING)
    view = ControlCenter(sup, tmp_path / "settings.json")
    assert view._pin.set_pin("780419")
    view._app_lock_enabled = True
    view._grant_app_access()
    monkeypatch.setattr(view, "_ask_pin", lambda *_: ("", False))
    monkeypatch.setattr(qapp, "quit", lambda: pytest.fail("Quit bypassed PIN"))

    view._primary_button.click()          # pause
    view.pause_with_reminder(5)           # pause with reminder
    view.stop_protection()                # stop
    view.start_reenrollment()             # re-enroll
    view.start_over_enrollment()          # start over
    view.quit_application()               # quit while running
    view._save_app_lock(False)            # disable PIN
    view._change_app_pin()                # change PIN

    assert sup.stop_calls == 0
    assert sup.enrollment_calls == 0
    assert view._pin.configured
    assert not view._quitting
    view.close()


def test_helium_ui_geometry_at_720x510_and_340px_tray(qapp, tmp_path):
    from PyQt6.QtGui import QFont, QFontInfo

    (tmp_path / "embeddings_v2_meta.json").write_text(json.dumps({
        "profile": "continuous-coverage",
        "selected_count": 4,
        "selected_samples": [
            {"angle": "center"}, {"angle": "left_mild"}, {"angle": "right_wide"}, {"angle": "bright"},
        ],
    }), encoding="utf-8")
    sup = FakeSupervisor(RuntimeStatus.RUNNING, enrollment_present=True)
    view = ControlCenter(sup, tmp_path / "settings.json")
    assert [b.text() for b in view._nav] == ["Overview", "Protection", "Activity", "Enrollment", "Appearance"]
    assert view._quick.width() == 340
    # Offscreen runs without QT_QPA_FONTDIR use an oversized fallback font; verify min width under real Segoe UI.
    if QFontInfo(QFont("Segoe UI")).family().casefold() == "segoe ui":
        assert view._quick.layout().minimumSize().width() <= 340
    assert "diagnostics" not in view._quick.routes
    assert view._quick.lock_mode.text() == "Current: Unknown · Next start: Privacy overlay"
    assert len(view._quick.routes) == 2
    assert view._quick.open_center.text() == "Open Control Center"

    view.resize(720, 510)
    view.show()
    qapp.processEvents()
    for index in range(len(view._nav)):
        view.show_page(index)
        qapp.processEvents()
        assert view._stack.currentWidget().horizontalScrollBar().maximum() == 0, view._nav[index].text()
    view.show_diagnostics()
    qapp.processEvents()
    assert view._stack.currentWidget().horizontalScrollBar().maximum() == 0, "Diagnostics"

    # Also verify Unknown coverage state fits cleanly without horizontal overflow.
    (tmp_path / "embeddings_v2_meta.json").write_text("{bad", encoding="utf-8")
    view.refresh()
    view.show_page(3)
    qapp.processEvents()
    assert view._stack.currentWidget().horizontalScrollBar().maximum() == 0, "Enrollment unknown"
    view.hide()


def test_readiness_confirms_worker_lock_mode_and_flags_external_mismatch(qapp, tmp_path):
    (tmp_path / "settings.json").write_text(json.dumps({
        "idle_timeout_seconds": 60,
        "paused": False,
        "windows_signin_on_overlay": False,
        "guarded_overlay": False,
    }), encoding="utf-8")
    (tmp_path / "camera_health.json").write_text(json.dumps({
        "status": "healthy", "capture_open": False, "updated_at": time.time(),
    }), encoding="utf-8")
    sup = FakeSupervisor(RuntimeStatus.RUNNING, enrollment_present=True)
    sup.startup_reading = lambda: "ready"
    sup.shortcut_reading = lambda: "ready:L"
    sup.lock_mode_reading = lambda: "overlay"
    sup.diagnostic_processes = lambda: {"Protection": [1234]}
    view = ControlCenter(sup, tmp_path / "settings.json")
    from app.diagnostics import ProcessReading
    view._resource_sampler.sample = lambda *a, **kw: [ProcessReading("Protection", 1234, 100, 80, 0.1)]
    view.show_diagnostics()
    qapp.processEvents()
    assert view._readiness_title.text() == "Ready"
    assert "privacy overlay" in view._readiness_detail.text().lower()
    assert view._readiness_values["Lock mode"].text() == "Current: Privacy overlay"

    # Worker reports overlay while saved settings were updated externally to windows sign-in.
    (tmp_path / "settings.json").write_text(json.dumps({
        "idle_timeout_seconds": 60,
        "paused": False,
        "windows_signin_on_overlay": True,
        "guarded_overlay": False,
    }), encoding="utf-8")
    view._refresh_diagnostics()
    assert view._readiness_title.text() == "Restart pending"
    assert view._readiness_values["Lock mode"].text() == "Current: Privacy overlay · Next start: Windows sign-in"
    view.close()


def test_startup_loading_detail_not_overwritten_by_stale_action_note(qapp, tmp_path):
    sup = FakeSupervisor(RuntimeStatus.RUNNING, enrollment_present=True)
    sup.startup_reading = lambda: "loading"
    view = ControlCenter(sup, tmp_path / "settings.json")
    view._action_feedback("Previous operation note")
    view.refresh()
    assert view._status_label.text() == "Starting protection"
    assert view._detail_label.text() == "Loading the recognition engine and your face profile."
    view.close()


def test_quick_controls_compact_mode_tightens_routes_and_hides_empty_lock_mode(qapp, tmp_path):
    from PyQt6.QtCore import QRect
    sup = FakeSupervisor(RuntimeStatus.RUNNING, enrollment_present=True)
    view = ControlCenter(sup, tmp_path / "settings.json")
    qc = view._quick
    qc.lock_mode.setText("")
    qc._placement = (QRect(300, 380, 24, 24), QRect(0, 0, 800, 420))
    qc.fit_to_anchor()
    assert qc.lock_mode.isHidden()
    assert all(btn.minimumHeight() == 30 for btn in qc.routes.values())
    assert qc.height() <= 420
    view.close()


def test_quit_cancels_pending_maintenance_and_end_session_closes_open_notifier(qapp, tmp_path):
    sup = FakeSupervisor(RuntimeStatus.RUNNING, enrollment_present=True)
    view = ControlCenter(sup, tmp_path / "settings.json")
    events = []

    class FakeFuture:
        def cancel(self):
            events.append("maintenance_cancelled")

    class FakeEventHandle:
        def Close(self):
            events.append("event_closed")

    class FakeNotifier:
        event_handle = FakeEventHandle()

        def setEnabled(self, enabled):
            events.append(("notifier_enabled", enabled))

    view._maintenance = FakeFuture()
    view._open_notifier = FakeNotifier()
    view._confirm_deactivation = lambda _label: True
    view._run_lifecycle = lambda _msg, _work, _cb: events.append("quit_started")
    view.quit_application()
    assert view._maintenance is None
    assert "maintenance_cancelled" in events and "quit_started" in events

    view._end_session()
    assert ("notifier_enabled", False) in events
    assert "event_closed" in events
    assert not hasattr(view, "_open_notifier")

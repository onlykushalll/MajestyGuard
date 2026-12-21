"""Lifecycle tests for rapid soft-lock re-engagement."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
UI = ROOT / "ui"
sys.path.insert(0, str(UI))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import soft_lock  # noqa: E402
from states import get_state  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    from PyQt6.QtWidgets import QApplication

    return QApplication.instance() or QApplication(sys.argv)


def test_relock_cancels_stale_dissolve_and_reinstalls_hooks(monkeypatch, qapp):
    """A lock arriving during the old 600ms unlock animation must retain
    visibility and input ownership; stale completion cannot tear it down."""
    calls: list[str] = []
    monkeypatch.setattr(soft_lock, "_install_hooks", lambda _overlay: calls.append("install"))
    monkeypatch.setattr(soft_lock, "_uninstall_hooks", lambda: calls.append("uninstall"))
    monkeypatch.setattr(soft_lock, "_post_media_command", lambda *_: None)

    overlay = soft_lock.SoftLockOverlay()
    overlay.apply_state(get_state("soft_locked"))
    overlay.apply_state(get_state("active"))
    assert calls == ["install", "uninstall"]
    calls_after_first_dissolve = list(calls)
    overlay.dissolve()
    assert calls == calls_after_first_dissolve
    old_generation = overlay._dissolve_generation
    overlay.apply_state(get_state("soft_locked"))
    qapp.processEvents()

    assert overlay._lock_generation != old_generation
    assert calls.count("install") == 2
    assert calls[-1] == "install"

    overlay._hide_after_dissolve()

    assert overlay.isVisible()
    assert calls.count("uninstall") == 1
    overlay.hide()


def test_parked_updates_never_touch_input_or_raise_the_screen(qapp, monkeypatch):
    from PyQt6.QtGui import QCloseEvent

    calls = []
    overlay = soft_lock.SoftLockOverlay()
    monkeypatch.setattr(soft_lock, "_uninstall_hooks", lambda: calls.append("uninstall"))
    monkeypatch.setattr(overlay, "_show_locked_surface", lambda: calls.append("raise"))
    for name in ("idle", "idle_detected", "scanning", "active", "idle"):
        overlay.apply_state(get_state(name))
    overlay.closeEvent(QCloseEvent())
    assert not calls and not overlay.isVisible()
    assert not overlay._timer.isActive()


def test_overlay_covers_full_virtual_geometry_without_changing_shell_windows(qapp, monkeypatch):
    from types import SimpleNamespace
    from PyQt6.QtCore import QRect

    overlay = soft_lock.SoftLockOverlay()
    desktop = QRect(-1280, -320, 3200, 1400)
    primary = SimpleNamespace(virtualGeometry=lambda: desktop, geometry=lambda: QRect(0, 0, 1920, 1080))
    monkeypatch.setattr(soft_lock.QGuiApplication, "primaryScreen", lambda: primary)
    overlay._fit_virtual_screen()
    assert overlay.geometry() == desktop
    assert overlay._hud_rect() == QRect(1280, 320, 1920, 1080)
    for path in ("ui/soft_lock.py", "daemon/main.py"):
        source = (ROOT / path).read_text(encoding="utf-8")
        assert "Shell_TrayWnd" not in source and "TaskManagerWindow" not in source


@pytest.mark.parametrize("accepted", [False, True])
def test_windows_request_keeps_screen_guarded_until_observed(monkeypatch, qapp, accepted):
    from types import SimpleNamespace

    requests, releases = [], []

    def lock_request():
        requests.append(True)
        return accepted

    overlay = soft_lock.SoftLockOverlay(on_windows_lock_used=lambda: requests.append("reported"))
    overlay._state = get_state("soft_locked")
    monkeypatch.setattr(soft_lock.ctypes, "windll",
                        SimpleNamespace(user32=SimpleNamespace(LockWorkStation=lock_request)), raising=False)
    monkeypatch.setattr(soft_lock, "_uninstall_hooks", lambda: releases.append("unhook"))
    monkeypatch.setattr(overlay, "_recover_after_windows_lock_failure", lambda: releases.append("recover"))
    monkeypatch.setattr(overlay, "isVisible", lambda: True)
    monkeypatch.setattr(overlay, "dissolve", lambda: releases.append("dissolve"))
    overlay._use_windows_lock()
    assert overlay._lock_message()[0] == ("Requesting lock" if accepted else "Lock not confirmed")
    if accepted:
        overlay._windows_lock_retry_at = 1.
        assert overlay._lock_message()[0] == "Lock not confirmed"
        overlay._windows_lock_retry_at = float("inf")
    assert releases == ([] if accepted else ["recover"])
    assert requests == ([True, "reported"] if accepted else [True])
    if not accepted:
        assert not overlay._windows_lock_requested
        overlay._windows_failure_until = 0.
        assert overlay._lock_message()[0] != "Lock not confirmed"
    if accepted:
        overlay._use_windows_lock()
        assert requests == [True, "reported"]
    overlay.apply_state(get_state("locked"))
    assert releases == (["dissolve"] if accepted else ["recover", "dissolve"])


@pytest.mark.parametrize("strict", [False, True])
def test_lock_destination_only_requests_on_entry(monkeypatch, qapp, strict):
    requests = []
    monkeypatch.setattr(soft_lock, "_install_hooks", lambda *_: None)
    monkeypatch.setattr(soft_lock, "_apply_background_activity", lambda: None)
    overlay = soft_lock.SoftLockOverlay(signin_on_overlay=strict)
    monkeypatch.setattr(overlay, "_use_windows_lock", lambda: requests.append(1))
    monkeypatch.setattr(overlay, "_capture_background", lambda: None)
    try:
        overlay.apply_state(get_state("soft_locked"))
        overlay.apply_state(get_state("soft_locked"))
        assert requests == ([1] if strict else [])
        monkeypatch.setattr(soft_lock, "_uninstall_hooks", lambda: None)
        overlay.apply_state(get_state("active"))
        overlay.apply_state(get_state("soft_locked"))
        assert requests == ([1, 1] if strict else [])
    finally:
        overlay.hide()


@pytest.mark.parametrize("enabled", [True, False])
def test_guarded_handoff_requires_opt_in_and_sustained_failure(qapp, monkeypatch, enabled):
    overlay = soft_lock.SoftLockOverlay(guarded_overlay=enabled)
    calls = []
    monkeypatch.setattr(overlay, "_use_windows_lock", lambda: calls.append("requested"))
    warning = ["unconfirmed"]
    monkeypatch.setattr(overlay, "_input_warning", lambda: warning[0])
    overlay._state = get_state("locked_passive")
    overlay._check_guarded_handoff(0.)
    warning[0] = ""
    overlay._check_guarded_handoff(1.)
    warning[0] = "unconfirmed"
    overlay._check_guarded_handoff(2.)
    assert not calls
    overlay._check_guarded_handoff(4.)
    overlay._check_guarded_handoff(10.)
    assert calls == (["requested"] if enabled else [])


def test_guarded_desktop_change_never_locks_after_unlock(qapp, monkeypatch):
    overlay = soft_lock.SoftLockOverlay(guarded_overlay=True)
    calls = []
    monkeypatch.setattr(overlay, "_use_windows_lock", lambda: calls.append("requested"))
    overlay._desktop_changed_while_locked = True
    overlay._state = get_state("active")
    overlay._check_guarded_handoff(1.)
    assert not calls
    overlay._state = get_state("locked_passive")
    overlay._check_guarded_handoff(2.)
    assert calls == ["requested"]


@pytest.mark.parametrize("name,detail", [("verifying_lock", ""), ("verify_failed", "multiple_faces:10"),
                                          ("camera_fault", ""), ("locked_passive", "models_unavailable")])
def test_obscured_overlay_warns_even_during_checks_and_recovers(qapp, monkeypatch, name, detail):
    overlay = soft_lock.SoftLockOverlay()
    overlay._state = get_state(name, detail=detail, progress=.4)
    monkeypatch.setattr(soft_lock, "_overlay_locked", True)
    original = overlay._lock_message()
    overlay._surface_obscured = True
    title, guidance = overlay._lock_message()
    assert "coverage" in guidance.lower() and "TAB" in guidance
    assert overlay._status_label() == "OVERLAY ONLY"
    overlay._surface_obscured = False
    assert overlay._lock_message() == original


def test_group_countdown_never_requests_a_check_until_rearmed(qapp):
    requests = []
    overlay = soft_lock.SoftLockOverlay(on_verify_requested=requests.append)
    overlay._state = get_state("verify_failed", detail="multiple_faces:5")
    assert overlay._lock_message()[0] == "Multiple faces"
    assert overlay._status_label() == "MULTIPLE FACES"
    overlay._on_space_pressed()
    assert not requests
    overlay._state = get_state("locked_passive", detail="multiple_faces")
    assert overlay._lock_message()[0] == "Multiple faces"
    overlay._on_space_pressed()
    assert requests == ["overlay_key"]


def test_model_retry_counts_down_without_inviting_a_premature_check(qapp):
    requests = []
    overlay = soft_lock.SoftLockOverlay(on_verify_requested=requests.append)
    overlay._state = get_state("verify_failed", detail="models_unavailable:15")
    assert overlay._state.models_unavailable and overlay._state.retry_seconds == 15
    assert "15s" in overlay._lock_message()[1]
    overlay._on_space_pressed()
    assert not requests
    overlay._state = get_state("locked_passive", detail="models_unavailable")
    overlay._on_space_pressed()
    assert requests == ["overlay_key"]


def test_repeated_frames_show_camera_guidance_not_a_second_person(qapp):
    requests = []
    overlay = soft_lock.SoftLockOverlay(on_verify_requested=requests.append)
    overlay._state = get_state("verify_failed", detail="repeated_frames:217")
    assert overlay._state.repeated_frames and not overlay._state.multiple_faces
    assert overlay._state.detail == "Try again in 3:37"
    title, guidance = overlay._lock_message()
    assert title == "Repeated frames"
    assert "slightly" in guidance and "TAB" in guidance
    overlay._on_space_pressed()
    assert not requests


def test_missing_worker_disables_camera_retry_but_preserves_windows_recovery(qapp, monkeypatch):
    calls = []
    overlay = soft_lock.SoftLockOverlay(on_verify_requested=calls.append)
    overlay._state = get_state("locked_passive")
    monkeypatch.setattr(overlay, "_use_windows_lock", lambda: calls.append("windows"))
    overlay.worker_exited()
    assert not overlay.can_request_verification()
    assert "TAB" in overlay._lock_message()[1]
    overlay._on_space_pressed()
    overlay._on_tab_pressed()
    overlay._on_tab_pressed()
    assert calls == ["windows"]


def test_windows_handoff_holds_verification_until_daemon_returns(qapp):
    requests = []
    overlay = soft_lock.SoftLockOverlay(on_verify_requested=requests.append)
    overlay._state = get_state("locked_passive", detail="Waiting for Windows sign-in")
    overlay._on_space_pressed()
    assert not requests
    assert overlay._status_label() == "REQUEST SENT"
    assert overlay._lock_message()[0] == "Requesting lock"
    overlay._state = get_state("locked_passive", detail="Press Space to verify")
    overlay._on_space_pressed()
    assert requests == ["overlay_key"]


def test_overlay_clears_glass_buffers_once_dissolved(monkeypatch, qapp):
    monkeypatch.setattr(soft_lock, "_uninstall_hooks", lambda: None)
    overlay = soft_lock.SoftLockOverlay()
    overlay._lens_src = object()
    overlay._lens_cache["lens"] = object()
    overlay._background = soft_lock.QPixmap(16, 16)
    overlay._dissolve_generation = overlay._lock_generation
    overlay._hide_after_dissolve()
    assert overlay._background.isNull()
    assert overlay._lens_src is None and not overlay._lens_cache


def test_lock_entry_respects_media_choice_and_never_repeats_the_command(tmp_path, monkeypatch, qapp):
    from app.config import RuntimeSettings, save_settings

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    calls = []
    monkeypatch.setattr(soft_lock, "_install_hooks", lambda *_: None)
    monkeypatch.setattr(soft_lock, "_post_media_command", calls.append)
    overlay = soft_lock.SoftLockOverlay()
    try:
        overlay._resume_lock_state(new_lock=True)
        assert calls == []
        save_settings(tmp_path / "MajestyGuard" / "settings.json", RuntimeSettings(background_activity="pause_media"))
        overlay._resume_lock_state(new_lock=True)
        overlay._resume_lock_state(new_lock=False)
        assert calls == [soft_lock.APPCOMMAND_MEDIA_PAUSE]
    finally:
        overlay._timer.stop()


def test_display_changes_coalesce_while_renderer_is_busy(qapp, monkeypatch):
    from types import SimpleNamespace
    overlay = soft_lock.SoftLockOverlay()
    overlay._state = get_state("locked_passive")
    overlay._backdrop_thread = SimpleNamespace(is_alive=lambda: True)
    monkeypatch.setattr(overlay, "isVisible", lambda: True)
    renders = []
    monkeypatch.setattr(overlay, "_capture_background", lambda: renders.append(True))
    for _ in range(6):
        overlay._render_if_locked()
    assert not renders and overlay._backdrop_timer.isActive()
    overlay._backdrop_timer.stop()
    overlay._backdrop_thread = None
    overlay._render_if_locked()
    assert renders == [True]


def test_delayed_backdrop_is_discarded_after_unlock_begins(qapp):
    """A background-blur worker from the prior lock must not repaint glass
    after ACTIVE has begun its dissolve animation."""
    from PyQt6.QtGui import QImage

    overlay = soft_lock.SoftLockOverlay()
    overlay._lock_generation = 7
    overlay._state = get_state("active")
    image = QImage(4, 4, QImage.Format.Format_ARGB32)
    image.fill(0xFFFFFFFF)

    overlay._on_background_ready(image, capture_generation=7)

    assert overlay._background.isNull()


def test_animate_opacity_fade_in_does_not_hide_overlay_on_early_finish(qapp):
    overlay = soft_lock.SoftLockOverlay()
    overlay.show()
    overlay._animate_opacity(0.0, 1.0)
    overlay._opacity_value = 0.01
    overlay._fade.finished.emit()

    assert overlay.isVisible() is True
    overlay.hide()


def test_fit_virtual_screen_tracks_virtual_geometry(monkeypatch, qapp):
    from PyQt6.QtCore import QRect

    overlay = soft_lock.SoftLockOverlay()

    class MockScreen:
        def virtualGeometry(self):
            return QRect(0, 0, 3840, 1080)

    monkeypatch.setattr(soft_lock.QGuiApplication, "primaryScreen", lambda: MockScreen())
    overlay._fit_virtual_screen()

    assert overlay.geometry() == QRect(0, 0, 3840, 1080)

    MockScreen.virtualGeometry = lambda self: QRect(0, 0, 1280, 720)
    overlay._fit_virtual_screen()
    assert overlay.geometry() == QRect(0, 0, 1280, 720)


def test_locked_widget_consumes_context_menu_and_shortcut_override(monkeypatch, qapp):
    from PyQt6.QtCore import QEvent, QPoint, Qt
    from PyQt6.QtGui import QContextMenuEvent, QKeyEvent

    overlay = soft_lock.SoftLockOverlay()
    overlay._state = get_state("soft_locked")
    monkeypatch.setattr(overlay, "isVisible", lambda: True)
    events = (
        QContextMenuEvent(QContextMenuEvent.Reason.Mouse, QPoint(5, 5), QPoint(5, 5)),
        QKeyEvent(QEvent.Type.ShortcutOverride, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier),
    )
    for event in events:
        event.ignore()
        assert overlay.event(event)
        assert event.isAccepted()


def test_widget_fallback_does_not_treat_key_repeat_as_a_second_tab(monkeypatch, qapp):
    from PyQt6.QtCore import QEvent, Qt
    from PyQt6.QtGui import QKeyEvent

    overlay = soft_lock.SoftLockOverlay()
    overlay._state = get_state("soft_locked")
    presses = []
    monkeypatch.setattr(overlay, "_on_tab_pressed", lambda: presses.append("tab"))
    for modifier, repeat in (
        (Qt.KeyboardModifier.NoModifier, True),
        (Qt.KeyboardModifier.ControlModifier, False),
        (Qt.KeyboardModifier.NoModifier, False),
    ):
        overlay.keyPressEvent(QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Tab, modifier, "", repeat))
        overlay.keyReleaseEvent(QKeyEvent(QEvent.Type.KeyRelease, Qt.Key.Key_Tab, modifier, "", repeat))
    assert presses == ["tab"]


def test_widget_fallback_verifies_on_space_release(qapp):
    from PyQt6.QtCore import QEvent, Qt
    from PyQt6.QtGui import QKeyEvent

    requests = []
    overlay = soft_lock.SoftLockOverlay(on_verify_requested=requests.append)
    overlay._state = get_state("soft_locked")
    down = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier)
    up = QKeyEvent(QEvent.Type.KeyRelease, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier)
    overlay.keyReleaseEvent(up)
    overlay.keyPressEvent(down)
    assert requests == []
    overlay.keyReleaseEvent(up)
    assert requests == ["overlay_key"]


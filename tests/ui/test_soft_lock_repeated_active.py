"""The daemon broadcasts "active" on every ACTIVE frame (confidence and
liveness vary, so the pipe reader's identical-payload dedup never drops
them). Those repeats arrive while the overlay's 600ms unlock dissolve is
still running. A repeat of a non-lock state must leave the dissolve
alone; only a lock-family repeat may re-assert lock ownership.
"""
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


@pytest.fixture
def hook_calls(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(soft_lock, "_install_hooks", lambda _overlay: calls.append("install"))
    monkeypatch.setattr(soft_lock, "_uninstall_hooks", lambda: calls.append("uninstall"))
    monkeypatch.setattr(soft_lock, "_post_media_command", lambda *_: None)
    return calls


def test_repeated_active_during_dissolve_does_not_relock(qapp, hook_calls):
    from PyQt6.QtCore import QAbstractAnimation

    overlay = soft_lock.SoftLockOverlay()
    overlay.apply_state(get_state("soft_locked"))
    assert overlay._fade.state() == QAbstractAnimation.State.Running
    overlay.apply_state(get_state("active", 0.81, 0.90))
    assert overlay._fade.state() == QAbstractAnimation.State.Stopped
    assert overlay._dissolve_anim.state() == QAbstractAnimation.State.Running

    generation = overlay._lock_generation
    installs = hook_calls.count("install")

    # The next ACTIVE frame: same state name, different confidence.
    overlay.apply_state(get_state("active", 0.83, 0.91))

    assert overlay._lock_generation == generation, "a repeated active must not bump the lock generation"
    assert hook_calls.count("install") == installs, "input hooks were reinstalled during an unlock"
    assert hook_calls == ["install", "uninstall"]
    assert overlay._dissolve_anim.state() == QAbstractAnimation.State.Running, "the dissolve was cancelled"
    overlay.hide()


def test_repeated_lock_state_still_reasserts_lock_ownership(qapp, hook_calls):
    overlay = soft_lock.SoftLockOverlay()
    overlay.apply_state(get_state("soft_locked"))
    assert hook_calls.count("install") == 1
    generation = overlay._lock_generation

    overlay.apply_state(get_state("soft_locked"))

    assert overlay._lock_generation == generation
    assert hook_calls.count("install") == 2
    assert hook_calls[-1] == "install"
    overlay.hide()


def test_reduced_motion_shortens_fades_and_keeps_hud_still(qapp, hook_calls, monkeypatch):
    monkeypatch.setenv("MG_UI_REDUCE_MOTION", "1")
    overlay = soft_lock.SoftLockOverlay()
    assert overlay._fade.duration() < 180
    assert overlay._dissolve_anim.duration() < 600
    phase = overlay._phase
    overlay._tick()
    assert overlay._phase == phase
    overlay.hide()


def test_focus_recovery_ends_at_unlock_not_at_end_of_fade(qapp, hook_calls, monkeypatch):
    from PyQt6.QtCore import QEvent

    overlay = soft_lock.SoftLockOverlay()
    overlay.apply_state(get_state("soft_locked"))
    calls = []
    monkeypatch.setattr(overlay, "_force_topmost", lambda: calls.append("topmost"))
    monkeypatch.setattr(overlay, "activateWindow", lambda: calls.append("focus"))
    overlay.event(QEvent(QEvent.Type.WindowDeactivate))
    assert calls == ["topmost", "focus"]
    overlay.apply_state(get_state("active"))
    calls.clear()
    overlay.event(QEvent(QEvent.Type.WindowDeactivate))
    assert not calls
    overlay.hide()


def test_security_screen_round_trip_discards_chords_and_restores_actions(qapp, hook_calls, monkeypatch):
    calls = []
    overlay = soft_lock.SoftLockOverlay(on_verify_requested=calls.append)
    overlay.apply_state(get_state("locked_passive"))
    monkeypatch.setattr(soft_lock, "_blocked_keydowns", {soft_lock.VK_CTRL, soft_lock.VK_ALT})
    monkeypatch.setattr(soft_lock, "_held_allowlist_keys", {soft_lock.VK_SPACE})
    monkeypatch.setattr(overlay, "_use_windows_lock", lambda: calls.append("fallback"))
    monkeypatch.setattr(overlay, "_force_topmost", lambda: calls.append("topmost"))
    monkeypatch.setattr(overlay, "activateWindow", lambda: calls.append("focus"))
    overlay._on_tab_pressed()
    overlay._widget_keys.add(soft_lock.VK_SPACE)
    overlay._sync_input_desktop(False)
    overlay._on_space_pressed()
    overlay._on_tab_pressed()
    assert calls == []
    assert not soft_lock._blocked_keydowns and not soft_lock._held_allowlist_keys
    assert not overlay._widget_keys
    overlay._sync_input_desktop(True)
    assert calls == ["topmost", "focus"]
    overlay._on_space_pressed()
    overlay._on_tab_pressed()
    assert calls[-1] == "overlay_key"
    overlay._on_tab_pressed()
    assert calls[-1] == "fallback"
    overlay.hide()


def test_shell_panel_coverage_probes_include_each_display_and_start_area():
    points = soft_lock._coverage_points((-1920, 0, 0, 1080))
    assert all(-1920 <= x < 0 and 0 <= y < 1080 for x, y in points)
    assert any(x > -150 and y > 850 for x, y in points)
    assert any(-1100 < x < -800 and y > 850 for x, y in points)
    assert any(x < -1800 and y < 200 for x, y in points)


def test_persistent_obstruction_warns_but_transient_panel_does_not_lock(qapp, hook_calls, monkeypatch):
    overlay = soft_lock.SoftLockOverlay(guarded_overlay=True)
    overlay.apply_state(get_state("locked_passive"))
    monkeypatch.setattr(soft_lock, "_gesture_guard", type("Guard", (), {"unconfirmed": False})())
    calls = []
    monkeypatch.setattr(overlay, "_use_windows_lock", lambda: calls.append("fallback"))
    for now, obscured in [(1., True), (1.5, False), (4., True), (5.9, True)]:
        overlay._surface_obscured = obscured
        overlay._check_guarded_handoff(now)
    assert not calls
    assert "window" in overlay._input_warning().lower()
    overlay._check_guarded_handoff(6.1)
    assert calls == ["fallback"]
    overlay.hide()

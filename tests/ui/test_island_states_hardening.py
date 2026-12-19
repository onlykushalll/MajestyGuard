"""Regression tests for Phase 3 ui/states.py and ui/island.py hardening."""
from __future__ import annotations

import os
import sys
from itertools import product
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ui"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QPointF, QRect, Qt  # noqa: E402
from PyQt6.QtGui import QImage, QMouseEvent, QPainter  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

import island  # noqa: E402
from states import get_state  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication(sys.argv)


def test_get_state_drops_non_finite_metrics_instead_of_clamping_to_one():
    state = get_state(
        "active",
        confidence=float("nan"),
        liveness=float("inf"),
        progress=float("-inf"),
        quality=0.65,
        face_position=float("nan"),
    )
    assert state.confidence is None
    assert state.liveness is None
    assert state.progress is None
    assert state.quality == pytest.approx(0.65)
    assert state.face_position is None


def test_island_morph_follows_same_path_at_different_refresh_rates():
    fast = slow = (92., 0.)
    for _ in range(12):
        fast = island._settle_axis(*fast, 220., .5, .46)
    for _ in range(3):
        slow = island._settle_axis(*slow, 220., 2., .46)
    assert fast == pytest.approx(slow)
    assert 92 < fast[0] < 220


def test_manual_lock_shows_locking_then_locked_without_changing_the_lock_state(qapp):
    w = island.IslandWidget()
    try:
        manual = get_state("locked_passive", detail="manual_lock")
        w.apply_state(manual)
        assert w._state.name == "locked_passive" and w._state.label == "Locking..."
        assert w._manual_lock_timer.isActive()
        w.apply_state(manual)
        w.apply_state(get_state("locked_passive", detail="Press Space to verify"))
        assert w._state.label == "Locking..." and w._manual_lock_timer.isActive()
        w._finish_manual_lock_feedback()
        assert w._state.name == "locked_passive" and w._state.label == "Locked"
        assert w._state.detail == "Press Space to verify"
        assert not w._manual_lock_timer.isActive()
    finally:
        w.close()


@pytest.mark.parametrize("reduced", [True, False])
def test_manual_lock_opens_from_dot_without_delaying_or_replaying(qapp, reduced):
    w = island.IslandWidget()
    w._reduce_motion = reduced
    try:
        with patch.object(island.time, "monotonic", return_value=123.) as clock:
            w.apply_state(get_state("locked_passive", detail="manual_lock"))
            target = get_state("locked_passive")
            assert w._state.name == target.name
            assert w._anim_w == (target.width if reduced else 10)
            assert w._anim_h == (target.height if reduced else 10)
            widths = []
            for ms in (20, 90, 180, 290, 375, 500, 710, 815, 940):
                clock.return_value = 123. + ms / 1000
                w.apply_state(target)
                w._tick_animations()
                widths.append(w._anim_w)
                assert 10 <= w._anim_h <= target.height
                assert w._manual_lock_timer.isActive()
                assert not w.grab().isNull()
            assert widths == sorted(widths)
            if not reduced:
                assert 140 < widths[4] < 190
            assert widths[-1] == target.width
            w._finish_manual_lock_feedback()
            assert w._visible_state.label == "Locked"
            assert w._anim_w == target.width and w._anim_h == target.height
    finally:
        w.close()


@pytest.mark.parametrize("name,detail", [
    ("locked_passive", "multiple_faces"), ("locked_passive", "Waiting for Windows sign-in"),
    ("locked_passive", "models_unavailable"), ("camera_fault", ""),
    ("verifying_lock", ""), ("idle", ""), ("active", ""),
])
def test_manual_lock_interruption_never_replays_a_stale_title(qapp, name, detail):
    w = island.IslandWidget()
    try:
        w.apply_state(get_state("locked_passive", detail="manual_lock"))
        interrupt = get_state(name, detail=detail)
        w.apply_state(interrupt)
        w._finish_manual_lock_feedback()
        assert not w._manual_lock_timer.isActive()
        assert w._state.name == name
        assert w._state.label != "Locking..."
        if name == "locked_passive":
            assert w._visible_state == interrupt and w._anim_w == interrupt.width
    finally:
        w.close()


@pytest.mark.parametrize("reduced", [True, False])
def test_urgent_states_own_the_pill_even_after_old_animation_callbacks(qapp, reduced):
    starts = (
        (), ("scanning",), ("locked_passive",), ("manual",), ("manual", "verifying_lock"),
        ("verifying_lock", "verify_failed"), ("verifying_lock", "stranger", "social_lock"),
        ("locked_passive", "active"), ("locked_passive", "active", "welcome"),
        ("locked_passive", "active", "welcome", "fade"), ("camera_fault", "active"),
        ("stranger",), ("multiple", "verifying_lock"), ("locked_passive", "pending"),
        ("locked_passive", "models"), ("verifying_lock", "active", "manual"),
    )
    details = {"manual": "manual_lock", "multiple": "multiple_faces",
               "pending": "Waiting for Windows sign-in", "models": "models_unavailable"}

    def state(name):
        return get_state("locked_passive", detail=details[name]) if name in details else get_state(name)

    interrupts = ("camera_fault", "multiple", "pending", "models", "hostile_lock", "idle")
    w = island.IslandWidget()
    w.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    w._reduce_motion = reduced
    try:
        with patch.object(island.time, "monotonic", return_value=500.) as clock:
            for sequence, final, delay in product(starts, interrupts, (0, .016, .075, .39)):
                w.apply_state(get_state("idle"))
                for action in sequence:
                    if action == "welcome":
                        w._after_verified()
                    elif action == "fade":
                        w._begin_pill_fade()
                    else:
                        w.apply_state(state(action))
                    clock.return_value += delay
                    w._tick_animations()
                current = state(final)
                w.apply_state(current)
                w.apply_state(current)  # duplicate from the heartbeat
                w._after_verified()
                w._begin_pill_fade()
                w._finish_manual_lock_feedback()
                w._apply_deferred_scan_result()
                clock.return_value += .12
                w._tick_animations()
                case = (sequence, final, delay)
                assert w._state == w._visible_state == current, case
                assert not w._in_exit_sequence and w._pending_state is None, case
                assert w._manual_lock_target is None and w.isHidden() == (final == "idle"), case
    finally:
        w.close()


@pytest.mark.parametrize("reduced", [True, False])
def test_group_result_does_not_flash_stranger_or_stale_scan(qapp, reduced):
    w = island.IslandWidget()
    w._reduce_motion = reduced
    try:
        w.apply_state(get_state("verifying_lock"))
        for seconds in (30, 10, 1):
            state = get_state("verify_failed", detail=f"multiple_faces:{seconds}")
            w.apply_state(state)
            assert w._state.multiple_faces and w._state.retry_seconds == seconds
            assert not w._anim_shake_active and not w._defer_timer.isActive()
            image = QImage(state.width, state.height, QImage.Format.Format_ARGB32)
            image.fill(0)
            p = QPainter(image)
            try:
                w._paint_shield(p, image.rect(), state)
            finally:
                p.end()
        w.apply_state(get_state("locked_passive", detail="multiple_faces"))
        assert w._state.multiple_faces and not w._state.retry_seconds
        w.apply_state(get_state("verifying_lock"))
        assert not w._state.multiple_faces
    finally:
        w.close()


def test_solo_recovery_rail_tracks_matches_not_animation_time(qapp):
    from PyQt6.QtCore import QRectF

    w = island.IslandWidget()
    w._reduce_motion = True
    try:
        for count in (0, 1, 2, 0, 3):
            image = QImage(110, 9, QImage.Format.Format_ARGB32)
            image.fill(0)
            painter = QPainter(image)
            try:
                state = get_state("verifying_lock", progress=count / 3)
                w._paint_scan_rail(painter, QRectF(0, 1, 110, 7), state)
            finally:
                painter.end()
            assert sum(image.pixelColor(x, 4).alpha() > 180 for x in (17, 55, 93)) == count
    finally:
        w.close()


def test_manual_lock_feedback_yields_to_windows(qapp):
    w = island.IslandWidget()
    try:
        w.apply_state(get_state("locked_passive", detail="manual_lock"))
        w.apply_state(get_state("locked_passive", detail="Waiting for Windows sign-in"))
        w._finish_manual_lock_feedback()
        assert w._state.windows_handoff_pending and not w._manual_lock_timer.isActive()
    finally:
        w.close()


def test_manual_lock_feedback_cannot_replace_a_newer_verification(qapp):
    w = island.IslandWidget()
    try:
        w.apply_state(get_state("locked_passive", detail="manual_lock"))
        w.apply_state(get_state("verifying_lock"))
        w._finish_manual_lock_feedback()
        assert w._state.name == "verifying_lock" and not w._manual_lock_timer.isActive()
    finally:
        w.close()


@pytest.mark.parametrize("lock_name", ["hostile_lock", "camera_fault", "verify_failed"])
def test_stranger_shake_only_defers_ordinary_retry_feedback(qapp, lock_name):
    w = island.IslandWidget()
    try:
        w._state = get_state("stranger")
        w._anim_shake_active = True
        w.apply_state(get_state(lock_name))
        if lock_name == "verify_failed":
            assert w._deferred_lock_state.name == lock_name
            assert w._anim_shake_active
        else:
            assert w._visible_state.name == lock_name
            assert not w._anim_shake_active and w._deferred_lock_state is None
    finally:
        w.close()


def test_mouse_press_triggers_verify_only_on_left_click(qapp):
    requested = []
    w = island.IslandWidget(on_verify_requested=requested.append)
    try:
        w.apply_state(get_state("locked_passive"))
        for button in (Qt.MouseButton.RightButton, Qt.MouseButton.MiddleButton):
            ev = QMouseEvent(
                QMouseEvent.Type.MouseButtonPress,
                QPointF(10, 10),
                QPointF(10, 10),
                button,
                button,
                Qt.KeyboardModifier.NoModifier,
            )
            w.mousePressEvent(ev)
        assert requested == []

        left_ev = QMouseEvent(
            QMouseEvent.Type.MouseButtonPress,
            QPointF(10, 10),
            QPointF(10, 10),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        w.mousePressEvent(left_ev)
        assert requested == ["island_click"]
    finally:
        w.apply_state(get_state("idle"))
        w.close()


def test_primary_screen_changed_signal_repositions_island(qapp, monkeypatch):
    called = []
    monkeypatch.setattr(island.IslandWidget, "_reposition", lambda self: called.append(self))
    w = island.IslandWidget()
    try:
        called.clear()
        qapp.primaryScreenChanged.emit(qapp.primaryScreen())
        assert called == [w]
    finally:
        w.close()


def test_paint_shield_renders_state_detail_and_guards_zero_width(qapp):
    w = island.IslandWidget()
    img = QImage(360, 80, QImage.Format.Format_ARGB32_Premultiplied)
    try:
        zero_state = get_state("social_lock")
        zero_state.width = 0
        p = QPainter(img)
        w._paint_shield(p, QRect(0, 0, 320, 66), zero_state)
        p.end()

        seen_hints = []
        orig_lock_line = w._paint_lock_line

        def spy_lock_line(painter, rect, state, symbol, title, hint, key):
            seen_hints.append(hint)
            return orig_lock_line(painter, rect, state, symbol, title, hint, key)

        w._paint_lock_line = spy_lock_line
        detail_state = get_state("camera_fault", detail="Check camera privacy shutter")
        p = QPainter(img)
        w._paint_shield(p, QRect(0, 0, detail_state.width, detail_state.height), detail_state)
        p.end()
        assert seen_hints == ["Check camera privacy shutter"]
    finally:
        w.close()


def test_fixed_pill_text_uses_pixel_sized_fonts(qapp):
    w = island.IslandWidget()
    img = QImage(500, 120, QImage.Format.Format_ARGB32_Premultiplied)
    seen_pixel_sizes = []
    orig_font_px = island._font_px

    def spy_font_px(size, *args, **kwargs):
        f = orig_font_px(size, *args, **kwargs)
        seen_pixel_sizes.append(f.pixelSize())
        return f

    try:
        with patch.object(island, "_font_px", side_effect=spy_font_px):
            p = QPainter(img)
            w._checkmark_progress = 1.0
            w._paint_verified(p, QRect(0, 0, 140, 40), get_state("active"))
            w._paint_welcome(p, QRect(0, 0, 192, 38), get_state("welcome"))
            w._paint_shield(p, QRect(0, 0, 286, 66), get_state("social_lock"))
            w._draw_score_chip(p, 10, 10, "LIVE", 0.9, "#32D74B")
            w._draw_text(p, QRect(10, 10, 120, 24), "Checking", "#FFFFFF", 10)
            p.end()
        assert len(seen_pixel_sizes) >= 6
        assert all(px > 0 for px in seen_pixel_sizes)
    finally:
        w.close()

"""Overlay liquid-glass wiring: backdrop hand-off, stale-source guards,
paint fallbacks and the partial-repaint region."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import numpy as np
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
def overlay(qapp, monkeypatch):
    monkeypatch.setattr(soft_lock, "_install_hooks", lambda _o: None)
    monkeypatch.setattr(soft_lock, "_uninstall_hooks", lambda: None)
    monkeypatch.setattr(soft_lock, "_post_media_command", lambda *_: None)
    # No real screen grab / worker thread: tests inject the backdrop themselves.
    monkeypatch.setattr(soft_lock.SoftLockOverlay, "_capture_background", lambda self: None)
    o = soft_lock.SoftLockOverlay()
    o.apply_state(get_state("soft_locked"))
    yield o
    o.hide()


def _src(w=400, h=300):
    yy, xx = np.mgrid[0:h, 0:w]
    img = np.zeros((h, w, 3), np.uint8)
    img[:, :, 0] = xx * 255 // w
    img[:, :, 1] = yy * 255 // h
    img[:, :, 2] = 140
    return img


@pytest.mark.parametrize("unconfirmed,armed,warn", [
    (True, False, True), (False, False, False), (True, True, False),
])
def test_painted_gesture_warning_preserves_confirmation(overlay, monkeypatch, unconfirmed, armed, warn):
    from types import SimpleNamespace
    from PyQt6.QtGui import QImage, QPainter

    monkeypatch.setattr(soft_lock, "_gesture_guard", SimpleNamespace(unconfirmed=unconfirmed))
    monkeypatch.setattr(soft_lock, "_overlay_locked", True)
    if armed:
        overlay._tab_gate.press(True)
    drawn = []

    class RecordingPainter(QPainter):
        def drawText(self, *args):
            drawn.append(args[-1])
            return super().drawText(*args)

    image = QImage(overlay.size(), QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0)
    painter = RecordingPainter(image)
    try:
        overlay._paint_clock(painter)
    finally:
        painter.end()
    normal_detail = soft_lock._layout.message_for("soft_locked", "", armed)[1]
    assert ("Gestures may expose apps. TAB twice locks Windows." in drawn) is warn
    assert (overlay._status_label() == "OVERLAY ONLY") is unconfirmed
    assert (normal_detail in drawn) is not warn


def test_lens_source_accepted_for_current_lock(overlay):
    src = _src()
    overlay._on_lens_source_ready(src, overlay._lock_generation)
    assert overlay._lens_src is src


def test_lens_source_dropped_for_stale_generation(overlay):
    overlay._on_lens_source_ready(_src(), overlay._lock_generation - 1)
    assert overlay._lens_src is None


def test_lens_source_dropped_outside_lock_state(overlay):
    overlay._state = get_state("active", 0.9, 0.9)
    overlay._on_lens_source_ready(_src(), overlay._lock_generation)
    assert overlay._lens_src is None


def test_capture_clears_previous_lens_source(qapp, monkeypatch):
    monkeypatch.setattr(soft_lock, "_install_hooks", lambda _o: None)
    monkeypatch.setattr(soft_lock, "_uninstall_hooks", lambda: None)
    monkeypatch.setattr(soft_lock, "_post_media_command", lambda *_: None)
    o = soft_lock.SoftLockOverlay()
    o._lens_src = _src()
    o._lens_cache[("k",)] = object()
    monkeypatch.setattr(o, "_set_capture_protection", lambda _v: None)
    o._capture_background()
    assert o._lens_src is None and not o._lens_cache


def test_backdrop_worker_can_finish_after_widget_deletion(qapp, monkeypatch, caplog):
    import threading
    from PyQt6 import sip

    jobs = []
    monkeypatch.setattr(threading.Thread, "start", lambda worker: jobs.append(worker.run))
    monkeypatch.setattr(soft_lock, "_glass", None)
    widget = soft_lock.SoftLockOverlay()
    widget._state = get_state("soft_locked")
    widget._capture_background()
    sip.delete(widget)
    jobs.pop()()
    assert "Asynchronous background render failed" not in caplog.text


def test_only_latest_display_render_reaches_overlay(qapp, monkeypatch):
    import threading

    jobs, painted = [], []
    monkeypatch.setattr(threading.Thread, "start", lambda worker: jobs.append(worker.run))
    monkeypatch.setattr(soft_lock, "_glass", None)
    monkeypatch.setattr(soft_lock.SoftLockOverlay, "_on_background_ready",
                        lambda self, *_: painted.append("frame"))
    widget = soft_lock.SoftLockOverlay()
    widget._state = get_state("soft_locked")
    widget._capture_background()
    widget._capture_background()
    jobs.pop()()
    assert painted == ["frame"]
    jobs.pop()()
    assert painted == ["frame"]


def test_lens_image_cached_and_disable_switch(overlay, monkeypatch):
    from PyQt6.QtCore import QRectF

    overlay._lens_src = _src()
    rect = QRectF(40.0, 30.0, 200.0, 60.0)
    a = overlay._lens_image(rect, 30.0, tint_alpha=0.2)
    b = overlay._lens_image(rect, 30.0, tint_alpha=0.2)
    assert a is not None and a is b
    assert (a.width(), a.height()) == (200, 60)
    monkeypatch.setenv("MG_UI_GLASS", "0")
    assert overlay._lens_image(rect, 30.0, tint_alpha=0.2) is None


def test_lock_intro_is_opaque_and_keys_interrupt_cosmetic_delay(overlay, monkeypatch):
    overlay._fade.stop()
    overlay._opacity_value = 0.
    overlay._manual_intro_at = 200.
    monkeypatch.setattr(soft_lock.time, "monotonic", lambda: 200.1)
    first = overlay.grab().toImage()
    assert first.pixelColor(1, 1).alpha() == 255
    assert first.pixelColor(20, 20) != first.pixelColor(first.width()-20, first.height()-20)
    overlay._opacity_value = 1.
    before = overlay.grab().toImage()
    overlay._mark_key("SPACE")
    assert overlay._manual_intro_at is None
    assert before != overlay.grab().toImage()


def test_high_dpi_background_preserves_aspect_and_bounds_memory():
    for constrained, pixels in ((True, 800_000), (False, 3_000_000)):
        width, height = soft_lock._field_size(7680, 2160, constrained=constrained)
        assert width * height <= pixels
        assert width / height == pytest.approx(7680 / 2160, rel=.005)


def test_late_backdrop_fades_without_exposing_the_desktop(overlay, monkeypatch):
    from PyQt6.QtGui import QColor, QImage
    overlay._fade.stop()
    overlay._opacity_value = 1.
    overlay._reduce_motion = False
    overlay._manual_intro_at = 100.
    image = QImage(64, 64, QImage.Format.Format_RGB32)
    image.fill(QColor("#4477CC"))
    pixels = []
    for when in (101., 101.16, 101.35):
        monkeypatch.setattr(soft_lock.time, "monotonic", lambda: when)
        if not pixels:
            overlay._on_background_ready(image, overlay._lock_generation)
        color = overlay.grab().toImage().pixelColor(1, 1)
        assert color.alpha() == 255
        pixels.append(color.red())
    assert pixels[0] > pixels[1] > pixels[2]


def test_manual_lock_entrance_animates_luminous_veil_and_settles_opaque(overlay, monkeypatch):
    overlay._fade.stop()
    overlay._opacity_value = 1.0
    overlay._reduce_motion = False
    overlay._manual_intro_at = 500.0
    frames = []
    for when in (500.04, 500.24, 500.60):
        monkeypatch.setattr(soft_lock.time, "monotonic", lambda t=when: t)
        img = overlay.grab().toImage()
        assert img.pixelColor(1, 1).alpha() == 255
        frames.append(img)
    assert frames[0] != frames[1]
    assert frames[1] != frames[2]
    assert overlay._manual_intro_at is None


def test_paint_works_with_and_without_glass(overlay):
    from PyQt6.QtGui import QPixmap

    overlay.resize(800, 600)
    overlay._opacity_value = 1.0
    flat = overlay.grab()
    assert not flat.isNull()
    overlay._lens_src = _src(400, 300)
    glass = overlay.grab()
    assert not glass.isNull()
    assert glass.toImage() != flat.toImage(), "glass paint left the frame unchanged"


def test_dynamic_region_covers_animated_hud(overlay):
    from PyQt6.QtCore import QPoint

    overlay.resize(800, 600)
    lay = overlay._layout()
    region = overlay._dynamic_region()

    def centre(rect):
        x, y, w, h = rect
        return QPoint(int(x + w / 2), int(y + h / 2))

    # clock card, both key caps, the status chip and the brand line all animate
    for rect in (lay.card, lay.space_key, lay.tab_key, lay.status, lay.brand):
        assert region.contains(centre(rect)), rect


def test_tick_updates_partially_then_fully(overlay, monkeypatch):
    overlay.show()
    overlay._opacity_value = 1.0
    calls = []
    monkeypatch.setattr(overlay, "update", lambda *a: calls.append(a))
    overlay._tick_count = 0
    for _ in range(30):
        overlay._tick()
    partial = [c for c in calls if c]
    full = [c for c in calls if not c]
    assert len(full) == 1 and len(partial) == 29


@pytest.mark.parametrize("name", ["verifying_lock", "social_lock", "hostile_lock", "verify_failed"])
def test_clock_paints_in_every_lock_state(overlay, name):
    """The state aura used QPointF, which soft_lock never imported: a
    NameError inside paintEvent (hard abort under PyQt6 without an
    excepthook) in every state except locked/soft_locked."""
    from PyQt6.QtGui import QImage, QPainter

    overlay.resize(800, 600)
    overlay._state = get_state(name)
    img = QImage(800, 600, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(0)
    painter = QPainter(img)
    try:
        overlay._paint_clock(painter)
    finally:
        painter.end()


@pytest.mark.parametrize("glass_enabled", [False, True], ids=["fallback", "refraction"])
def test_windows_lock_action_stays_light_when_painted_after_space(overlay, monkeypatch, glass_enabled):
    from PyQt6.QtCore import QRectF
    from PyQt6.QtGui import QColor, QImage, QPainter

    monkeypatch.setenv("MG_UI_GLASS", "1" if glass_enabled else "0")
    overlay._lens_src = np.full((45, 500, 3), (48, 42, 38), dtype=np.uint8)
    image = QImage(1000, 68, QImage.Format.Format_ARGB32)
    image.fill(QColor(233, 237, 243))
    space, tab = soft_lock._layout.key_models("camera_fault")
    if glass_enabled:
        assert overlay._lens_image(QRectF(500, 0, 500, 68), 34) is not None
    painter = QPainter(image)
    try:
        overlay._paint_key(painter, QRectF(0, 0, 500, 68), space, 1.0)
        overlay._paint_key(painter, QRectF(500, 0, 500, 68), tab, 1.0)
    finally:
        painter.end()

    space_surface = image.pixelColor(450, 34)
    tab_surface = image.pixelColor(950, 34)
    assert min(tab_surface.red(), tab_surface.green(), tab_surface.blue()) >= 150
    assert tab_surface == space_surface


@pytest.mark.parametrize("glass_enabled", [False, True], ids=["fallback", "refraction"])
def test_available_space_and_tab_use_matching_light_keycaps(overlay, monkeypatch, glass_enabled):
    from PyQt6.QtCore import QRectF
    from PyQt6.QtGui import QColor, QImage, QPainter

    monkeypatch.setenv("MG_UI_GLASS", "1" if glass_enabled else "0")
    overlay._lens_src = np.full((45, 500, 3), (48, 42, 38), dtype=np.uint8)
    image = QImage(1000, 68, QImage.Format.Format_ARGB32)
    image.fill(QColor(233, 237, 243))
    space, tab = soft_lock._layout.key_models("camera_fault")
    assert space.mode == tab.mode == "idle"
    painter = QPainter(image)
    try:
        overlay._paint_key(painter, QRectF(0, 0, 500, 68), space, 1.0)
        overlay._paint_key(painter, QRectF(500, 0, 500, 68), tab, 1.0)
    finally:
        painter.end()

    for y in (30, 34, 38):
        space_cap = image.pixelColor(24, y)
        assert space_cap == image.pixelColor(524, y)
        assert min(space_cap.red(), space_cap.green(), space_cap.blue()) >= 175

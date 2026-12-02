"""Tests for soft-lock security & resilience hardening in ui/soft_lock.py."""
from __future__ import annotations

import ctypes
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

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


def test_capture_protection_enabled_while_locked_and_cleared_on_unlock(qapp, monkeypatch):
    monkeypatch.setattr(soft_lock, "_install_hooks", lambda _o: None)
    monkeypatch.setattr(soft_lock, "_uninstall_hooks", lambda: None)
    monkeypatch.setattr(soft_lock, "_set_taskbar_visible", lambda _v: None)
    monkeypatch.setattr(soft_lock, "_stop_background_media", lambda: None)
    monkeypatch.setattr(soft_lock.SoftLockOverlay, "_capture_background", lambda self: None)

    wda_calls: list[bool] = []
    overlay = soft_lock.SoftLockOverlay()
    monkeypatch.setattr(overlay, "_set_capture_protection", lambda enabled: wda_calls.append(enabled))

    overlay.apply_state(get_state("soft_locked"))
    assert True in wda_calls

    wda_calls.clear()
    overlay.dissolve()
    assert False in wda_calls
    overlay.hide()


def test_keyboard_ll_callback_filters_tab_and_space_auto_repeats(monkeypatch):
    class FakeSignal:
        def __init__(self):
            self.count = 0

        def emit(self):
            self.count += 1

    overlay = SimpleNamespace(
        hook_space_pressed=FakeSignal(),
        hook_tab_pressed=FakeSignal(),
    )
    fake_user32 = SimpleNamespace(
        GetAsyncKeyState=lambda _vk: 0,
        CallNextHookEx=lambda *_a: 0,
    )
    monkeypatch.setattr(soft_lock.ctypes, "windll", SimpleNamespace(user32=fake_user32), raising=False)
    monkeypatch.setattr(soft_lock, "_overlay_locked", True)
    monkeypatch.setattr(soft_lock, "_active_overlay", overlay)
    soft_lock._held_allowlist_keys.clear()

    tab_kb = soft_lock.KBDLLHOOKSTRUCT(vkCode=soft_lock.VK_TAB, scanCode=0x0F, flags=0, time=1, dwExtraInfo=0)
    space_kb = soft_lock.KBDLLHOOKSTRUCT(vkCode=soft_lock.VK_SPACE, scanCode=0x39, flags=0, time=2, dwExtraInfo=0)
    tab_ptr = ctypes.addressof(tab_kb)
    space_ptr = ctypes.addressof(space_kb)

    # Holding Tab triggers only once until KEYUP.
    for _ in range(4):
        assert soft_lock._keyboard_ll_callback(0, soft_lock.WM_KEYDOWN, tab_ptr) == 1
    assert overlay.hook_tab_pressed.count == 1

    soft_lock._keyboard_ll_callback(0, soft_lock.WM_KEYUP, tab_ptr)
    soft_lock._keyboard_ll_callback(0, soft_lock.WM_KEYDOWN, tab_ptr)
    assert overlay.hook_tab_pressed.count == 2

    # Holding Space triggers only once until KEYUP.
    for _ in range(3):
        assert soft_lock._keyboard_ll_callback(0, soft_lock.WM_SYSKEYDOWN, space_ptr) == 1
    assert overlay.hook_space_pressed.count == 1

    soft_lock._keyboard_ll_callback(0, soft_lock.WM_SYSKEYUP, space_ptr)
    soft_lock._keyboard_ll_callback(0, soft_lock.WM_KEYDOWN, space_ptr)
    assert overlay.hook_space_pressed.count == 2
    soft_lock._held_allowlist_keys.clear()


def test_uninstall_hooks_keeps_callback_refs_alive_when_join_times_out(monkeypatch):
    gate = threading.Event()
    stuck_thread = threading.Thread(target=lambda: gate.wait(timeout=2.0), daemon=True)
    stuck_thread.start()

    kb_ref = object()
    mouse_ref = object()
    monkeypatch.setattr(soft_lock, "_hook_thread", stuck_thread)
    monkeypatch.setattr(soft_lock, "_kb_hook_id", 101)
    monkeypatch.setattr(soft_lock, "_mouse_hook_id", 102)
    monkeypatch.setattr(soft_lock, "_kb_callback_ref", kb_ref)
    monkeypatch.setattr(soft_lock, "_mouse_callback_ref", mouse_ref)
    monkeypatch.setattr(soft_lock, "_retired_hook_callbacks", [])
    monkeypatch.setattr(soft_lock, "_release_cursor_lock", lambda: None)
    monkeypatch.setattr(soft_lock, "_restore_accessibility_shortcuts", lambda: None)
    monkeypatch.setattr(soft_lock, "_restore_gestures", lambda: None)
    monkeypatch.setattr(
        soft_lock.ctypes,
        "windll",
        SimpleNamespace(user32=SimpleNamespace(UnhookWindowsHookEx=lambda _h: 1)),
        raising=False,
    )
    monkeypatch.setattr(stuck_thread, "join", lambda timeout=None: None)

    soft_lock._uninstall_hooks()

    try:
        assert soft_lock._kb_callback_ref is kb_ref
        assert soft_lock._mouse_callback_ref is mouse_ref
        assert any(entry[1] is kb_ref and entry[2] is mouse_ref for entry in soft_lock._retired_hook_callbacks)
    finally:
        gate.set()
        stuck_thread.join(timeout=1.0)


def test_virtual_desktop_follower_runs_on_qt_main_thread_not_hook_thread(qapp, monkeypatch):
    hook_src = soft_lock._hook_thread_func.__code__.co_names
    assert "DesktopFollower" not in hook_src

    monkeypatch.setattr(soft_lock, "_install_hooks", lambda _o: None)
    monkeypatch.setattr(soft_lock, "_uninstall_hooks", lambda: None)
    monkeypatch.setattr(soft_lock, "_set_taskbar_visible", lambda _v: None)
    monkeypatch.setattr(soft_lock, "_stop_background_media", lambda: None)
    monkeypatch.setattr(soft_lock.SoftLockOverlay, "_capture_background", lambda self: None)

    overlay = soft_lock.SoftLockOverlay()
    overlay.apply_state(get_state("soft_locked"))
    seen_threads = []

    class FakeFollower:
        def follow(self, hwnd):
            seen_threads.append((hwnd, threading.current_thread() is threading.main_thread()))
            return False

    overlay._desktop_follower = FakeFollower()
    overlay._last_desktop_check = 0.0
    monkeypatch.setattr(soft_lock, "_overlay_locked", True)
    overlay._tick()
    assert seen_threads and seen_threads[0][1] is True
    overlay.hide()
    monkeypatch.setattr(soft_lock, "_overlay_locked", False)


def test_screen_topology_change_rebuilds_backdrop_and_reduced_motion_throttles_timer(qapp, monkeypatch):
    monkeypatch.setenv("MG_UI_REDUCE_MOTION", "1")
    monkeypatch.setattr(soft_lock, "_install_hooks", lambda _o: None)
    monkeypatch.setattr(soft_lock, "_uninstall_hooks", lambda: None)
    monkeypatch.setattr(soft_lock, "_set_taskbar_visible", lambda _v: None)
    monkeypatch.setattr(soft_lock, "_stop_background_media", lambda: None)

    overlay = soft_lock.SoftLockOverlay()
    assert overlay._timer.interval() >= 200

    rebuilds = []
    monkeypatch.setattr(overlay, "_capture_background", lambda: rebuilds.append("rebuilt"))
    overlay.apply_state(get_state("soft_locked"))
    rebuilds.clear()

    overlay._layout_cache = ("stale", None)
    overlay._lens_cache["k"] = "stale"
    overlay._on_screen_changed()
    assert rebuilds == ["rebuilt"]
    assert overlay._layout_cache is None
    assert overlay._lens_cache == {}
    overlay.hide()

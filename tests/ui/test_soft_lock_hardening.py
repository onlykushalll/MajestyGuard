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
    monkeypatch.setattr(soft_lock, "_post_media_command", lambda *_: None)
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
    monkeypatch.setattr(soft_lock, "_blocked_keydowns", set())
    monkeypatch.setattr(soft_lock, "_held_allowlist_keys", set())

    tab_kb = soft_lock.KBDLLHOOKSTRUCT(vkCode=soft_lock.VK_TAB, scanCode=0x0F, flags=0, time=1, dwExtraInfo=0)
    space_kb = soft_lock.KBDLLHOOKSTRUCT(vkCode=soft_lock.VK_SPACE, scanCode=0x39, flags=0, time=2, dwExtraInfo=0)
    tab_ptr = ctypes.addressof(tab_kb)
    space_ptr = ctypes.addressof(space_kb)

    # A tap is consumed in full before dispatch, so a fast handoff cannot
    # leave the key's release to the next foreground window.
    for _ in range(4):
        assert soft_lock._keyboard_ll_callback(0, soft_lock.WM_KEYDOWN, tab_ptr) == 1
    assert overlay.hook_tab_pressed.count == 0
    assert soft_lock._keyboard_ll_callback(0, soft_lock.WM_KEYUP, tab_ptr) == 1
    assert overlay.hook_tab_pressed.count == 1

    for _ in range(3):
        assert soft_lock._keyboard_ll_callback(0, soft_lock.WM_SYSKEYDOWN, space_ptr) == 1
    assert overlay.hook_space_pressed.count == 0
    assert soft_lock._keyboard_ll_callback(0, soft_lock.WM_SYSKEYUP, space_ptr) == 1
    assert overlay.hook_space_pressed.count == 1


def test_key_release_matches_whether_the_hook_ate_the_press(monkeypatch):
    fake_user32 = SimpleNamespace(
        GetAsyncKeyState=lambda vk: 0x8000 if vk == ord("B") else 0,
        CallNextHookEx=lambda *_a: 42,
    )
    monkeypatch.setattr(soft_lock.ctypes, "windll", SimpleNamespace(user32=fake_user32), raising=False)
    monkeypatch.setattr(soft_lock, "_overlay_locked", True)
    monkeypatch.setattr(soft_lock, "_blocked_keydowns", set())
    monkeypatch.setattr(soft_lock, "_held_allowlist_keys", set())

    fresh = soft_lock.KBDLLHOOKSTRUCT(vkCode=ord("A"))
    already_down = soft_lock.KBDLLHOOKSTRUCT(vkCode=ord("B"))
    for key, expected_release in ((fresh, 1), (already_down, 42)):
        ptr = ctypes.addressof(key)
        assert soft_lock._keyboard_ll_callback(0, soft_lock.WM_KEYDOWN, ptr) == 1
        assert soft_lock._keyboard_ll_callback(0, soft_lock.WM_KEYUP, ptr) == expected_release


def test_lock_refresh_preserves_a_tap_in_progress(monkeypatch):
    held = {soft_lock.VK_SPACE}
    blocked = {soft_lock.VK_SPACE}
    monkeypatch.setattr(soft_lock, "_held_allowlist_keys", held)
    monkeypatch.setattr(soft_lock, "_blocked_keydowns", blocked)
    monkeypatch.setattr(soft_lock, "_overlay_locked", True)
    monkeypatch.setattr(soft_lock, "_mouse_locked", True)
    monkeypatch.setattr(soft_lock, "_active_overlay", None)
    monkeypatch.setattr(soft_lock, "_kb_hook_id", 101)
    monkeypatch.setattr(soft_lock, "_hook_thread", SimpleNamespace(is_alive=lambda: True))
    monkeypatch.setattr(soft_lock, "_engage_cursor_lock", lambda: None)
    monkeypatch.setattr(soft_lock, "_disable_accessibility_shortcuts", lambda: None)
    monkeypatch.setattr(soft_lock, "_engage_gestures", lambda *_: None)

    soft_lock._install_hooks()

    assert held == {soft_lock.VK_SPACE}
    assert blocked == {soft_lock.VK_SPACE}


def test_swallowed_modifier_does_not_arm_verification(monkeypatch):
    requests = []
    overlay = SimpleNamespace(hook_space_pressed=SimpleNamespace(emit=lambda: requests.append("space")))
    fake_user32 = SimpleNamespace(GetAsyncKeyState=lambda _vk: 0, CallNextHookEx=lambda *_a: 42)
    monkeypatch.setattr(soft_lock.ctypes, "windll", SimpleNamespace(user32=fake_user32), raising=False)
    monkeypatch.setattr(soft_lock, "_overlay_locked", True)
    monkeypatch.setattr(soft_lock, "_active_overlay", overlay)
    monkeypatch.setattr(soft_lock, "_blocked_keydowns", set())
    monkeypatch.setattr(soft_lock, "_held_allowlist_keys", set())
    shift = soft_lock.KBDLLHOOKSTRUCT(vkCode=0xA0)
    space = soft_lock.KBDLLHOOKSTRUCT(vkCode=soft_lock.VK_SPACE)
    for key, message in (
        (shift, soft_lock.WM_KEYDOWN),
        (space, soft_lock.WM_KEYDOWN),
        (shift, soft_lock.WM_KEYUP),
        (space, soft_lock.WM_KEYUP),
    ):
        assert soft_lock._keyboard_ll_callback(0, message, ctypes.addressof(key)) == 1
    assert requests == []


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
    monkeypatch.setattr(soft_lock, "_post_media_command", lambda *_: None)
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
    monkeypatch.setattr(soft_lock, "_post_media_command", lambda *_: None)

    overlay = soft_lock.SoftLockOverlay()
    assert overlay._timer.interval() >= 200

    rebuilds = []
    monkeypatch.setattr(overlay, "_capture_background", lambda: rebuilds.append("rebuilt"))
    overlay.apply_state(get_state("soft_locked"))
    rebuilds.clear()

    overlay._layout_cache = ("stale", None)
    overlay._lens_cache["k"] = "stale"
    from PyQt6.QtCore import QRect
    timer_id = overlay._timer.timerId()
    for _ in range(8):
        overlay._on_screen_changed(QRect(0, 0, 800, 600))
        overlay.apply_state(get_state("soft_locked"))
    assert overlay._timer.timerId() == timer_id
    assert len(overlay._connected_screens) == len(qapp.screens())
    assert rebuilds == []
    assert overlay._layout_cache is None
    assert overlay._lens_cache == {}
    qapp.processEvents()
    assert rebuilds == ["rebuilt"]
    assert overlay._layout_cache is None or overlay._layout_cache[0] != "stale"
    assert "k" not in overlay._lens_cache
    overlay.hide()

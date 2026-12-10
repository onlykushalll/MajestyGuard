"""The overlay lets go of the screen only once Windows' own lock is observed, never on the request alone.

LockWorkStation is always replaced by a fake here; nothing in this file can lock the machine.
"""
from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ui"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import soft_lock  # noqa: E402
from states import get_state  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    from PyQt6.QtWidgets import QApplication

    return QApplication.instance() or QApplication(sys.argv)


class _FakeWindll:
    class user32:
        accepted = True

        @staticmethod
        def LockWorkStation():
            return 1 if _FakeWindll.user32.accepted else 0

    class kernel32:
        @staticmethod
        def GetLastError():
            return 5


@pytest.fixture
def overlay(monkeypatch, qapp):
    monkeypatch.setattr(soft_lock, "_install_hooks", lambda _o: None)
    monkeypatch.setattr(soft_lock, "_uninstall_hooks", lambda: None)
    monkeypatch.setattr(soft_lock, "_set_taskbar_visible", lambda visible: None)
    monkeypatch.setattr(soft_lock, "_post_media_command", lambda *_: None)
    monkeypatch.setattr(ctypes, "windll", _FakeWindll, raising=False)
    _FakeWindll.user32.accepted = True
    told = []
    o = soft_lock.SoftLockOverlay(on_windows_lock_used=lambda: told.append("daemon"))
    o.apply_state(get_state("soft_locked"))
    o._told = told
    yield o
    o.hide()


def test_accepted_request_notifies_daemon_without_releasing_overlay(overlay):
    overlay._use_windows_lock()
    assert overlay.isVisible()
    assert overlay._told == ["daemon"]


def test_widget_tab_fallback_requires_two_completed_taps(overlay):
    from PyQt6.QtCore import QEvent, Qt
    from PyQt6.QtGui import QKeyEvent

    down = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Tab, Qt.KeyboardModifier.NoModifier)
    up = QKeyEvent(QEvent.Type.KeyRelease, Qt.Key.Key_Tab, Qt.KeyboardModifier.NoModifier)
    overlay.keyPressEvent(down)
    overlay.keyReleaseEvent(up)
    overlay.keyPressEvent(down)
    assert overlay._told == []
    overlay.keyReleaseEvent(up)
    assert overlay._told == ["daemon"]
    assert overlay.isVisible()


def test_refused_request_recovers_immediately(overlay, monkeypatch):
    _FakeWindll.user32.accepted = False
    recovered = []
    monkeypatch.setattr(overlay, "_recover_after_windows_lock_failure", lambda: recovered.append(1))
    overlay._use_windows_lock()
    assert recovered == [1]
    assert overlay._told == []

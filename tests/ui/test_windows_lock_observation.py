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
    monkeypatch.setattr(soft_lock, "_stop_background_media", lambda: None)
    monkeypatch.setattr(ctypes, "windll", _FakeWindll, raising=False)
    _FakeWindll.user32.accepted = True
    told = []
    o = soft_lock.SoftLockOverlay(on_windows_lock_used=lambda: told.append("daemon"))
    o.apply_state(get_state("soft_locked"))
    o._told = told
    yield o
    o.hide()


def test_accepted_request_alone_keeps_the_overlay_and_does_not_tell_the_daemon(overlay, monkeypatch):
    monkeypatch.setattr(soft_lock, "_input_desktop_locked", lambda: False)   # lock not on screen yet
    overlay._use_windows_lock()
    assert overlay.isVisible()
    assert overlay._told == []


def test_overlay_lets_go_only_after_the_lock_is_observed(overlay, monkeypatch):
    monkeypatch.setattr(soft_lock, "_input_desktop_locked", lambda: True)
    overlay._await_windows_lock(deadline=soft_lock.time.monotonic() + 1.0)
    assert overlay._told == ["daemon"]
    assert not overlay.isVisible()


def test_lock_that_never_appears_takes_the_overlay_back(overlay, monkeypatch):
    monkeypatch.setattr(soft_lock, "_input_desktop_locked", lambda: False)
    recovered = []
    monkeypatch.setattr(overlay, "_recover_after_windows_lock_failure", lambda: recovered.append(1))
    overlay._await_windows_lock(deadline=soft_lock.time.monotonic() - 1.0)   # already past the deadline
    assert recovered == [1]
    assert overlay._told == []


def test_unobservable_lock_fails_closed(overlay, monkeypatch):
    monkeypatch.setattr(soft_lock, "_input_desktop_locked", lambda: None)
    recovered = []
    monkeypatch.setattr(overlay, "_recover_after_windows_lock_failure", lambda: recovered.append(1))
    overlay._await_windows_lock(deadline=soft_lock.time.monotonic() - 1.0)
    assert recovered == [1]
    assert overlay._told == []


def test_refused_request_recovers_immediately(overlay, monkeypatch):
    _FakeWindll.user32.accepted = False
    recovered = []
    monkeypatch.setattr(overlay, "_recover_after_windows_lock_failure", lambda: recovered.append(1))
    overlay._use_windows_lock()
    assert recovered == [1]
    assert overlay._told == []

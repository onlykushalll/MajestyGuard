"""Tests use a fake Explorer; no real input or device settings are changed."""
import sys
from pathlib import Path
from threading import Event

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ui"))
from touchpad_cache import SETTINGS, RefreshQueue, refresh_settings, supports_build


class Explorer:
    def __init__(self):
        self.registry = {15: 2, 16: 4, 17: 1}
        self.cached = {**self.registry, 18: 2}
        self.notified = []

    def notify(self, index):
        self.notified.append(index)
        self.cached[index] = self.registry.get(index, 2)

    def read(self, index):
        return self.cached[index]


def test_lock_and_exact_restore_including_windows_default():
    shell = Explorer()
    originals = {name: shell.registry.get(index) for name, index in SETTINGS.items()}
    shell.registry.update(dict.fromkeys(SETTINGS.values(), 0))
    refresh_settings(shell, dict.fromkeys(SETTINGS, 0))
    assert shell.cached == dict.fromkeys([15, 16, 17, 18], 0)
    assert shell.notified == [15, 16, 17, 18]
    shell.registry = {SETTINGS[name]: val for name, val in originals.items() if val is not None}
    refresh_settings(shell, originals)
    assert shell.cached == {15: 2, 16: 4, 17: 1, 18: 2}


def test_successful_notification_without_effect_is_not_confirmation():
    shell = Explorer()
    shell.notify = lambda index: None
    with pytest.raises(OSError, match="FourFingerSlideEnabled"):
        refresh_settings(shell, dict.fromkeys(SETTINGS, 0))


def test_unknown_build_never_uses_private_interface():
    assert supports_build(26200)
    assert not any(map(supports_build, [19045, 22000, 26201, 28000]))


def test_slow_lock_refresh_cannot_overwrite_newer_restore(tmp_path):
    started, release, finished = Event(), Event(), Event()
    calls = []
    def refresh(expected):
        calls.append(expected)
        if len(calls) == 1:
            started.set()
            assert release.wait(3)
        else:
            finished.set()
    queue = RefreshQueue(refresh)
    marker = tmp_path / "pending"
    queue.submit(marker, {"tag": 0})
    assert started.wait(3)
    for n in range(1, 11):
        queue.submit(marker, {"tag": n})
    assert marker.exists()
    release.set()
    assert finished.wait(3)
    assert queue.wait(3)
    assert calls == [{"tag": 0}, {"tag": 10}]
    assert not marker.exists()


def test_failed_refresh_survives_exit_for_startup_retry(tmp_path):
    marker = tmp_path / "pending"
    def fail(_):
        raise OSError("Explorer unavailable")
    first = RefreshQueue(fail)
    first.submit(marker, {})
    assert first.wait(3)
    assert marker.exists()
    second = RefreshQueue(lambda _: None)
    second.submit(marker, {})
    assert second.wait(3)
    assert not marker.exists()


def test_transient_explorer_failure_retries_without_another_lock(tmp_path):
    attempts = []
    def refresh(expected):
        attempts.append(expected)
        if len(attempts) == 1:
            raise OSError("Explorer starting")
    queue = RefreshQueue(refresh, retry_delays=(0,))
    marker = tmp_path / "pending"
    queue.submit(marker, {"tag": 1})
    assert queue.wait(2)
    assert attempts == [{"tag": 1}] * 2
    assert not queue.unconfirmed
    assert not marker.exists()


def test_unlock_supersedes_lock_backoff(tmp_path):
    failing = Event()
    attempts = []
    def refresh(expected):
        attempts.append(expected["lock"])
        if expected["lock"]:
            failing.set()
            raise OSError("Explorer restarting")
    queue = RefreshQueue(refresh, retry_delays=(30,))
    marker = tmp_path / "pending"
    queue.submit(marker, {"lock": True})
    assert failing.wait(2)
    queue.submit(marker, {"lock": False})
    assert queue.wait(2)
    assert attempts == [True, False]
    assert not queue.unconfirmed


def test_no_readback_never_counts_as_confirmed(tmp_path):
    queue = RefreshQueue(lambda _: False)
    queue.submit(tmp_path / "pending", {})
    assert queue.wait(2)
    assert queue.unconfirmed


def test_hung_refresh_warns_without_starting_a_second_thread(tmp_path, monkeypatch):
    import touchpad_cache
    now = [0.]
    monkeypatch.setattr(touchpad_cache, "monotonic", lambda: now[0])
    started, release = Event(), Event()
    def refresh(_):
        started.set()
        assert release.wait(2)
    queue = RefreshQueue(refresh)
    queue.submit(tmp_path / "pending", {})
    try:
        assert started.wait(1)
        assert not queue.unconfirmed
        now[0] = 10.
        assert queue.unconfirmed
    finally:
        release.set()
    assert queue.wait(2)
    assert not queue.unconfirmed

import threading
from unittest.mock import Mock

import pytest

from daemon import main as daemon_main
from daemon.main import MajestyGuardDaemon, State
from state_gate import TransitionGate


def daemon_at(state=State.IDLE):
    daemon = MajestyGuardDaemon.__new__(MajestyGuardDaemon)
    daemon.state = state
    daemon._transition_gate = TransitionGate()
    daemon._loop_wake = threading.Event()
    daemon._stop = threading.Event()
    daemon._control_ready = True
    daemon._persistent_idle_loop = True
    daemon._enter_soft_lock_locked = Mock()
    return daemon


def test_shutdown_table_is_exhaustive():
    assert set(daemon_main.SHUTDOWN_STATE_POLICY) == set(State)


@pytest.mark.parametrize("attributes,reason", [
    ({"_control_ready": False}, "starting"),
    ({"_idle_probe_starting": True}, "probe_active"),
    ({"_idle_check_deadline": 123.0}, "probe_active"),
    ({"_windows_lock_exit_pending": True}, "windows_lock_pending"),
    ({"state": State.SCANNING}, "probe_active"),
    ({"state": State.SOFT_LOCK}, "locked"),
    ({"state": State.SOCIAL_LOCK}, "locked"),
    ({"state": State.HOSTILE_LOCK}, "locked"),
    ({"state": State.SYSTEM_LOCKED}, "locked"),
])
def test_shutdown_denies_and_leaves_state_unchanged(attributes, reason):
    daemon = daemon_at()
    for name, value in attributes.items():
        setattr(daemon, name, value)
    before = daemon.state
    assert daemon._commit_control_shutdown() == reason
    assert daemon.state == before and not daemon._loop_wake.is_set()


def test_committed_shutdown_cannot_start_probe_lock_or_ui():
    daemon = daemon_at(State.ACTIVE)
    daemon._launch_ui_locked = Mock()
    daemon._open_camera = Mock()
    assert daemon._commit_control_shutdown() == "accepted"
    assert daemon._commit_control_shutdown() == "accepted"
    assert daemon.state == State.SHUTTING_DOWN and daemon._loop_wake.is_set()
    daemon._start_idle_probe()
    daemon._enter_soft_lock("idle")
    daemon._launch_ui()
    daemon._transition(State.HOSTILE_LOCK)
    daemon._begin_windows_lock_confirmation()
    daemon._finish_idle_check_owner(confidence=.95, liveness=.98)
    daemon._clear_soft_lock(confidence=.95, liveness=.98)
    assert daemon.state == State.SHUTTING_DOWN
    daemon._enter_soft_lock_locked.assert_not_called()
    daemon._launch_ui_locked.assert_not_called()
    daemon._open_camera.assert_not_called()


def test_lock_that_wins_before_shutdown_is_not_discarded():
    daemon = daemon_at()
    daemon._publish_lock_marker = Mock()
    daemon._finish_verification_timing = Mock()
    daemon.ipc = Mock()
    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(daemon_main.audit_log, "record", Mock())
        patcher.setattr(daemon_main, "lock_workstation", Mock())
        daemon._transition(State.SOCIAL_LOCK)
        assert daemon._commit_control_shutdown() == "locked"
        assert daemon.state == State.SOCIAL_LOCK


@pytest.mark.parametrize("lock_first", [True, False])
def test_manual_lock_and_shutdown_cannot_both_win(lock_first):
    daemon = daemon_at()
    daemon._launch_ui_locked = Mock()
    daemon._release_camera = Mock()
    daemon._enter_soft_lock_locked.side_effect = lambda _: setattr(daemon, "state", State.SOFT_LOCK)
    if lock_first:
        daemon._lock_from_shortcut()
        assert daemon._commit_control_shutdown() == "locked"
        daemon._launch_ui_locked.assert_called_once()
    else:
        assert daemon._commit_control_shutdown() == "accepted"
        daemon._lock_from_shortcut()
        assert daemon.state == State.SHUTTING_DOWN
        daemon._launch_ui_locked.assert_not_called()


def test_inflight_camera_probe_denies_shutdown_until_probe_completes(monkeypatch):
    daemon = daemon_at()
    daemon._launch_ui_locked = Mock()
    daemon._publish_lock_marker = Mock()
    daemon._set_idle_check_phase = Mock()
    daemon.ipc = Mock()
    entered, release = threading.Event(), threading.Event()

    def open_camera(**_options):
        entered.set()
        assert release.wait(3)
        return True

    daemon._open_camera = open_camera
    thread = threading.Thread(target=daemon._start_idle_probe)
    thread.start()
    try:
        assert entered.wait(2)
        assert daemon._commit_control_shutdown() == "probe_active"
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive()
    assert daemon._commit_control_shutdown() == "probe_active"

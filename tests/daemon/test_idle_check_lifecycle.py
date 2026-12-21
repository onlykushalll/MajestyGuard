"""Regression tests for the monitor -> bounded owner-check lifecycle."""
from __future__ import annotations

import queue
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

DAEMON = Path(__file__).resolve().parents[2] / "daemon"
sys.path.insert(0, str(DAEMON))

from daemon import main as daemon_main
from daemon.main import MajestyGuardDaemon, State


class FakeIpc:
    def __init__(self):
        self.states = []

    def broadcast_state(self, state, **kwargs):
        self.states.append((state, kwargs))


class FakeMotion:
    def reset(self):
        pass


def _bare_daemon() -> MajestyGuardDaemon:
    daemon = MajestyGuardDaemon.__new__(MajestyGuardDaemon)
    daemon.state = State.IDLE
    daemon.ipc = FakeIpc()
    daemon.motion = FakeMotion()
    daemon._stop = threading.Event()
    daemon._loop_wake = threading.Event()
    daemon._session_events = queue.Queue()
    daemon._absent_frames = 0
    daemon._stranger_frames = 0
    daemon._active_reacquire_grace_frames = 0
    daemon._owner_continuity_grace_frames = 0
    daemon._scanning_owner_ambiguity_grace_frames = 0
    daemon._scanning_owner_candidate_frames = 0
    daemon._soft_lock_verify_until = 0.0
    daemon._soft_lock_verification_started_at = 0.0
    daemon._soft_lock_owner_candidate_frames = 0
    daemon._soft_lock_fast_pass_frames = 0
    daemon._background_processes_restricted = False
    daemon._input_idle_soft_lock_armed = True
    daemon._cap = None
    daemon._idle_check_mode = True
    daemon._idle_check_deadline = 0.0
    return daemon


def test_idle_prewarm_does_not_open_camera_show_ui_or_mark_verifying(monkeypatch, tmp_path):
    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    daemon = _bare_daemon()
    daemon._persistent_idle_loop = True
    daemon._standby = Mock()
    daemon._loop_wake.wait = Mock(return_value=False)
    daemon._current_idle_timeout = lambda: 60
    daemon._parked_idle_seconds = lambda: 55
    daemon._start_idle_probe = Mock()
    daemon._open_camera = Mock()
    assert daemon._handle_persistent_idle_park()
    assert daemon._standby.idle.call_args.kwargs["remaining"] == 5
    daemon._open_camera.assert_not_called()
    daemon._start_idle_probe.assert_not_called()
    assert not daemon.ipc.states and not (tmp_path / "lock_state.txt").exists()


def test_manual_lock_prepares_then_parks_without_ever_opening_camera(monkeypatch, tmp_path):
    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    monkeypatch.setattr(daemon_main.audit_log, "record", Mock())
    daemon = _bare_daemon()
    daemon._standby = Mock()
    daemon._standby.require.return_value = "ready"
    daemon._open_camera = Mock()
    daemon._launch_ui = Mock()
    daemon._ensure_overlay_alive_if_needed = Mock()
    daemon._loop_wake.wait = Mock()
    daemon._set_vcam_keepwarm = Mock()
    daemon._lock_from_shortcut()
    daemon._handle_passive_soft_lock()
    daemon._standby.require.assert_called_once()
    daemon._warm_locked_until = 0
    daemon._handle_passive_soft_lock()
    daemon._standby.idle.assert_called_once()
    daemon._open_camera.assert_not_called()
    assert daemon.state == State.SOFT_LOCK


@pytest.mark.parametrize("initial", [State.IDLE, State.SCANNING, State.SOFT_LOCK, State.SYSTEM_LOCKED,
                                      State.SHUTTING_DOWN])
def test_preparation_failure_keeps_protection_and_respects_windows(monkeypatch, tmp_path, initial):
    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    monkeypatch.setattr(daemon_main.audit_log, "record", Mock())
    daemon = _bare_daemon()
    daemon._standby = Mock()
    daemon._standby.require.side_effect = ["warming", "unavailable", "ready"]
    daemon.state = initial
    daemon._soft_lock_verify_until = daemon_main.time.monotonic() + 15
    daemon._idle_check_deadline = daemon_main.time.monotonic() + 10
    daemon._open_camera = Mock()
    assert not daemon._ensure_inference_ready()
    assert initial == daemon.state
    assert not daemon._ensure_inference_ready()
    if initial in (State.SYSTEM_LOCKED, State.SHUTTING_DOWN):
        assert initial == daemon.state and not daemon.ipc.states
    else:
        assert daemon.state == State.SOFT_LOCK and daemon._models_unavailable
        assert not daemon._is_soft_lock_verifying()
        assert daemon._ensure_inference_ready() and not daemon._models_unavailable
        assert daemon.state == State.SOFT_LOCK
    daemon._open_camera.assert_not_called()


def test_locked_cold_start_skips_heavy_loader_under_critical_pressure(monkeypatch):
    daemon = _bare_daemon()
    daemon.state = State.SOFT_LOCK
    daemon.face_eng = None
    daemon._load_cv_engine = Mock()
    daemon._report_worker_status = Mock()
    monkeypatch.setattr(daemon_main, "critical_memory_pressure", lambda: True)
    assert not daemon._load_for_start()
    daemon._load_cv_engine.assert_not_called()
    daemon._report_worker_status.assert_called_once_with("models", "unavailable")
    assert daemon.state is State.SOFT_LOCK and daemon._boot_retry_at > daemon_main.time.monotonic()


def test_idle_result_cannot_span_windows_prompt(monkeypatch, tmp_path):
    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    monkeypatch.setattr(daemon_main.audit_log, "record", Mock())
    monkeypatch.setattr(daemon_main, "input_desktop_available", lambda: True)
    daemon = _bare_daemon()
    daemon.state = State.SCANNING
    daemon._idle_check_deadline = daemon_main.time.monotonic() + 10
    daemon._probe_desktop_epoch = 2
    daemon.session_monitor = SimpleNamespace(desktop_interruptions=3)
    daemon._commit_verified_owner(.99, .95, from_overlay=False)
    assert daemon.state is State.SOFT_LOCK
    assert daemon._idle_check_deadline == 0
    assert (tmp_path / "lock_state.txt").read_text().strip() == "LOCKED"


def test_model_unavailability_is_not_an_identity_failure(monkeypatch):
    daemon = _bare_daemon()
    daemon.state = State.SOFT_LOCK
    daemon._standby = Mock()
    daemon._standby.require.return_value = "unavailable"
    daemon._soft_lock_verify_until = daemon_main.time.monotonic() + 10
    daemon._verify_fail_streak = 3
    monkeypatch.setattr(daemon_main.audit_log, "record", Mock())
    assert not daemon._ensure_inference_ready()
    assert daemon._verify_fail_streak == 3
    assert daemon.ipc.states[-1] == ("verify_failed", {"detail": "models_unavailable:15"})
    daemon._replay_hold_seconds = lambda: 180
    assert daemon._broadcast_retry_wait()
    assert daemon.ipc.states[-1] == ("verify_failed", {"detail": "repeated_frames:180"})


def test_requested_verify_opens_driver_while_models_load_but_discards_warmup_frames(monkeypatch):
    import numpy as np

    daemon = _bare_daemon()
    daemon.state = State.SOFT_LOCK
    daemon._soft_lock_verify_until = daemon_main.time.monotonic() + 15.
    warmup = np.ones((7, 8, 3), dtype=np.uint8)
    cap = Mock()
    cap.read.return_value = (True, warmup)

    def acquire(**kwargs):
        assert kwargs["expected_epoch"] == daemon._state_gate().epoch
        daemon._cap = cap
        return True

    daemon._open_camera = Mock(side_effect=acquire)
    daemon._prime_requested_capture()
    daemon._prime_requested_capture()
    daemon._open_camera.assert_called_once()
    assert cap.read.called and not warmup.any()
    assert daemon.state == State.SOFT_LOCK and not daemon.ipc.states


@pytest.mark.parametrize("case", ["passive", "pending", "urgent", "session", "shutdown", "handoff"])
def test_warmup_never_opens_a_camera_after_a_superseding_decision(case):
    daemon = _bare_daemon()
    daemon._open_camera = Mock()
    daemon.state = State.SOFT_LOCK
    if case != "passive":
        daemon._soft_lock_verify_until = daemon_main.time.monotonic() + 15.
    if case == "pending":
        daemon._session_events.put(object())
    elif case == "urgent":
        daemon._state_gate().note_urgent()
    elif case == "session":
        daemon.state = State.SYSTEM_LOCKED
    elif case == "shutdown":
        daemon._stop.set()
    elif case == "handoff":
        daemon._windows_lock_exit_pending = True
    daemon._prime_requested_capture()
    daemon._open_camera.assert_not_called()


def test_idle_owner_probe_is_short_and_separate_from_locked_verification():
    assert daemon_main.IDLE_OWNER_PROBE_SECONDS == 14.0
    assert daemon_main.SOFT_LOCK_VERIFY_WINDOW_SECONDS == 15.0


@pytest.mark.parametrize("origin", ["face", "windows", "quiet"])
def test_parked_worker_times_from_new_session_not_old_idle(monkeypatch, tmp_path, origin):
    from session_monitor import SessionEvent
    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    now = [100.]
    monkeypatch.setattr(daemon_main.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(daemon_main, "get_idle_seconds", lambda: 600.)
    daemon = _bare_daemon()
    daemon._persistent_idle_loop = True
    daemon._current_idle_timeout = lambda: 60.
    daemon._start_idle_probe = Mock()
    daemon._loop_wake.wait = Mock(return_value=False)
    if origin == "windows":
        daemon.state = State.SYSTEM_LOCKED
        daemon._handle_session_event(SessionEvent.SESSION_UNLOCK)
    elif origin == "face":
        daemon.state = State.SOFT_LOCK
        daemon._clear_soft_lock(confidence=0.93, liveness=0.86)
    else:
        daemon._finish_idle_check_owner(confidence=0.93, liveness=0.86)
    now[0] = 125.
    assert daemon._handle_persistent_idle_park()
    daemon._start_idle_probe.assert_not_called()
    daemon._current_idle_timeout = lambda: 30.
    now[0] = 131.
    assert daemon._handle_persistent_idle_park()
    daemon._start_idle_probe.assert_called_once()


@pytest.mark.parametrize("path", ["prefilter", "camera_fault", "scan"])
def test_main_loop_erases_frames_even_without_face_engine(monkeypatch, path):
    import numpy as np
    daemon = _bare_daemon()
    frame = np.full((12, 16, 3), 127, dtype=np.uint8)
    daemon._cap = SimpleNamespace(read=lambda: (True, frame))
    daemon._drain_session_events = daemon._drain_ui_commands = Mock()
    daemon._mark_verification_phase = Mock()
    daemon._should_skip_idle_frame = lambda f: path == "prefilter"
    daemon._tick_guarded = Mock()
    def observe(f):
        daemon._stop.set()
        return path == "camera_fault"
    daemon._observe_frame_health = observe
    daemon._loop_wake.wait = Mock()
    daemon._pace = Mock()
    daemon._run_loop()
    assert not frame.any()


def test_stalled_probe_open_locks_only_while_idle_and_discards_late_camera(monkeypatch, tmp_path):
    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    monkeypatch.setattr(daemon_main.audit_log, "record", Mock())
    idle = [0]
    monkeypatch.setattr(daemon_main, "get_idle_seconds", lambda: idle[0])
    daemon = _bare_daemon()
    daemon._current_idle_timeout = lambda: 60
    daemon._launch_ui = Mock()
    daemon._release_camera = Mock()
    daemon._loop_stall_guard = Mock()
    daemon._loop_stall_guard.stalled_for.return_value = daemon_main.LOOP_STALL_S + 1
    entered, resume = threading.Event(), threading.Event()

    def open_camera(**options):
        assert options['max_attempts'] == 2
        entered.set()
        return resume.wait(3)

    daemon._open_camera = open_camera
    worker = threading.Thread(target=daemon._start_idle_probe)
    worker.start()
    try:
        assert entered.wait(2)
        assert not daemon._lock_if_loop_stalled_and_idle()
        idle[0] = 120
        assert daemon._lock_if_loop_stalled_and_idle()
        assert daemon.state == State.SOFT_LOCK
        assert (tmp_path / "lock_state.txt").read_text().strip() == "LOCKED"
    finally:
        resume.set()
        worker.join(3)
    assert not worker.is_alive()
    assert [name for name, _ in daemon.ipc.states] == ["idle_detected", "locked_passive"]
    assert daemon._idle_check_deadline == 0
    daemon._release_camera.assert_called_once_with()


@pytest.mark.parametrize("probe_active", [True, False])
def test_stall_guard_distinguishes_active_probe_from_unrelated_scanning(monkeypatch, tmp_path, probe_active):
    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    monkeypatch.setattr(daemon_main.audit_log, "record", Mock())
    monkeypatch.setattr(daemon_main, "get_idle_seconds", lambda: 120)
    daemon = _bare_daemon()
    daemon.state = State.SCANNING
    daemon._current_idle_timeout = lambda: 60
    daemon._idle_check_deadline = 100.0 if probe_active else 0.0
    daemon._loop_stall_guard = Mock()
    daemon._loop_stall_guard.stalled_for.return_value = daemon_main.LOOP_STALL_S + 1
    assert daemon._lock_if_loop_stalled_and_idle() is probe_active
    assert daemon.state == (State.SOFT_LOCK if probe_active else State.SCANNING)


def test_stall_guard_rechecks_the_heartbeat_before_committing(monkeypatch, tmp_path):
    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    monkeypatch.setattr(daemon_main, "get_idle_seconds", lambda: 120)
    daemon = _bare_daemon()
    daemon.state = State.SCANNING
    daemon._idle_check_deadline = 100.0
    daemon._current_idle_timeout = lambda: 60
    daemon._loop_stall_guard = Mock()
    daemon._loop_stall_guard.stalled_for.side_effect = [daemon_main.LOOP_STALL_S + 1, 0]
    assert not daemon._lock_if_loop_stalled_and_idle()
    assert daemon.state == State.SCANNING
    assert not (tmp_path / "lock_state.txt").exists()


@pytest.mark.parametrize("state", [State.IDLE, State.SCANNING, State.ACTIVE, State.CAMERA_UNAVAILABLE])
def test_manual_lock_skips_probe_and_goes_straight_to_passive_overlay(monkeypatch, tmp_path, state):
    from session_monitor import SessionEvent

    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    monkeypatch.setattr(daemon_main.audit_log, "record", Mock())
    daemon = _bare_daemon()
    daemon.state = state
    daemon._idle_check_deadline = 200.0
    daemon._launch_ui = Mock()
    daemon._start_idle_probe = Mock()
    daemon._open_camera = Mock()
    daemon._release_camera = Mock()
    daemon._handle_session_event(SessionEvent.MANUAL_PRIVACY_LOCK)
    assert daemon.state == State.SOFT_LOCK
    assert daemon._idle_check_deadline == 0
    assert daemon._is_soft_lock_passive()
    assert daemon.ipc.states == [("locked_passive", {"detail": "manual_lock"})]
    assert (tmp_path / "lock_state.txt").read_text().strip() == "LOCKED"
    daemon._launch_ui.assert_called_once_with()
    daemon._release_camera.assert_called_once_with()
    daemon._start_idle_probe.assert_not_called()
    daemon._open_camera.assert_not_called()


@pytest.mark.parametrize("state,pending", [
    (State.SOFT_LOCK, False), (State.SOCIAL_LOCK, False), (State.HOSTILE_LOCK, False),
    (State.SYSTEM_LOCKED, False), (State.ACTIVE, True),
])
def test_manual_lock_keeps_existing_lock_or_windows_handoff(monkeypatch, tmp_path, state, pending):
    from session_monitor import SessionEvent

    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    daemon = _bare_daemon()
    daemon.state = state
    daemon._windows_lock_exit_pending = pending
    daemon._soft_lock_verify_until = 123.0
    daemon._launch_ui = Mock()
    daemon._handle_session_event(SessionEvent.MANUAL_PRIVACY_LOCK)
    assert daemon.state == state
    assert daemon._soft_lock_verify_until == 123.0
    assert not daemon.ipc.states
    daemon._launch_ui.assert_not_called()


def test_queued_manual_lock_wakes_parked_worker_and_is_idempotent(monkeypatch, tmp_path):
    from session_monitor import SessionEvent

    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    monkeypatch.setattr(daemon_main.audit_log, "record", Mock())
    daemon = _bare_daemon()
    daemon._persistent_idle_loop = True
    daemon._session_events = queue.Queue()
    daemon._launch_ui = Mock()
    daemon._release_camera = Mock()
    daemon._current_idle_timeout = lambda: 60
    daemon._start_idle_probe = Mock()
    monkeypatch.setattr(daemon_main, "get_idle_seconds", lambda: 60)
    daemon._queue_session_event(SessionEvent.MANUAL_PRIVACY_LOCK)
    daemon._queue_session_event(SessionEvent.MANUAL_PRIVACY_LOCK)
    assert daemon._loop_wake.is_set() and daemon.state == State.IDLE
    assert daemon._handle_persistent_idle_park()
    daemon._start_idle_probe.assert_not_called()
    daemon._drain_session_events()
    assert daemon.state == State.SOFT_LOCK
    assert [s for s, _ in daemon.ipc.states] == ["locked_passive"]
    daemon._launch_ui.assert_called_once_with()


def test_manual_lock_does_not_claim_success_when_ui_cannot_start(monkeypatch, tmp_path):
    from session_monitor import SessionEvent

    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    daemon = _bare_daemon()
    daemon._launch_ui = Mock(side_effect=FileNotFoundError)
    daemon._handle_session_event(SessionEvent.MANUAL_PRIVACY_LOCK)
    assert daemon.state == State.IDLE and not daemon.ipc.states
    assert not (tmp_path / "lock_state.txt").exists()


def test_shortcut_reason_survives_passive_ticks_before_island_connects(monkeypatch, tmp_path):
    from ipc_server import IPCServer
    from session_monitor import SessionEvent

    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    monkeypatch.setattr(daemon_main.audit_log, "record", Mock())
    daemon = _bare_daemon()
    daemon.ipc = IPCServer()
    daemon._loop_wake.wait = Mock()
    daemon._launch_ui = daemon._ensure_overlay_alive_if_needed = Mock()
    daemon._handle_session_event(SessionEvent.MANUAL_PRIVACY_LOCK)
    for _ in range(3):
        daemon._handle_passive_soft_lock()
    initial = daemon.ipc.get_state()
    assert (initial["state"], initial["detail"]) == ("locked_passive", "manual_lock")
    daemon.ipc.broadcast_state("verifying_lock")
    assert daemon.ipc.get_state()["state"] == "verifying_lock"


def test_hotkey_during_real_loop_read_discards_frame_and_parks(monkeypatch, tmp_path):
    import numpy as np
    from ipc_server import IPCServer
    from session_monitor import SessionMonitor, WM_HOTKEY

    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    monkeypatch.setattr(daemon_main.audit_log, "record", Mock())
    daemon = _bare_daemon()
    daemon._control_ready = daemon._persistent_idle_loop = True
    daemon._session_events = queue.Queue()
    daemon._ui_commands = queue.Queue()
    daemon._launch_ui = Mock()
    daemon._ensure_overlay_alive_if_needed = Mock()
    daemon._idle_check_deadline = daemon_main.time.monotonic() + 5
    daemon.ipc = IPCServer()
    daemon._tick_guarded = Mock()
    daemon._open_camera = Mock()
    monitor = SessionMonitor(daemon._queue_session_event, manual_lock_hotkey=True)
    monitor._hwnd = 123
    monitor._register_manual_lock_hotkey(SimpleNamespace(RegisterHotKey=Mock()))
    frame = np.full((8, 8, 3), 23, np.uint8)
    read_started, resume = threading.Event(), threading.Event()
    def read():
        read_started.set()
        assert resume.wait(4)
        return True, frame
    cap = SimpleNamespace(read=read, release=Mock())
    daemon._cap = cap
    daemon._loop_wake.wait = lambda *_: daemon.stop()
    worker = threading.Thread(target=daemon._run_loop)
    worker.start()
    try:
        assert read_started.wait(2)
        monitor._wnd_proc(123, WM_HOTKEY, 1, (ord("L") << 16) | 7)
        assert daemon.state == State.SOFT_LOCK
        cap.release.assert_not_called()
    finally:
        resume.set()
        worker.join(4)
    assert not worker.is_alive()
    assert not frame.any()
    cap.release.assert_called_once()
    daemon._tick_guarded.assert_not_called()
    daemon._open_camera.assert_not_called()
    assert daemon.ipc.get_state()["detail"] == "manual_lock"


@pytest.mark.parametrize("phase", ["warmup", "open", "read"])
def test_shortcut_during_busy_driver_does_not_wait_or_release_on_listener(monkeypatch, tmp_path, phase):
    from session_monitor import SessionEvent

    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    monkeypatch.setattr(daemon_main.audit_log, "record", Mock())
    daemon = _bare_daemon()
    daemon._persistent_idle_loop = True
    daemon._session_events = queue.Queue()
    daemon._control_ready = phase != "warmup"
    daemon._idle_probe_starting = phase == "open"
    daemon._camera_busy = phase == "read"
    daemon._launch_ui = Mock()
    daemon._release_camera = Mock()
    daemon._queue_session_event(SessionEvent.MANUAL_PRIVACY_LOCK)
    assert daemon.state == State.SOFT_LOCK and daemon._loop_wake.is_set()
    assert daemon._session_events.empty()
    daemon._launch_ui.assert_called_once()
    daemon._release_camera.assert_not_called()


def test_already_queued_lock_skips_costly_inference_and_never_skips_release(monkeypatch, tmp_path):
    from session_monitor import SessionEvent

    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    monkeypatch.setattr(daemon_main.audit_log, "record", Mock())
    daemon = _bare_daemon()
    daemon.state = State.SCANNING
    daemon._launch_ui = Mock()
    daemon._write_camera_health_snapshot = Mock()
    daemon.face_eng = Mock()
    cap = daemon._cap = Mock()
    daemon._queue_session_event(SessionEvent.MANUAL_PRIVACY_LOCK)
    daemon._tick_guarded(None, 1)
    daemon.face_eng.process_frame.assert_not_called()
    assert daemon._tick_error_streak == 0
    daemon._drain_session_events()
    cap.release.assert_called_once()
    assert daemon.state == State.SOFT_LOCK


@pytest.mark.parametrize("phase", ["presence", "inference", "release"])
def test_shortcut_during_long_native_call_wins_before_it_returns(monkeypatch, tmp_path, phase):
    from session_monitor import SessionEvent

    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    monkeypatch.setattr(daemon_main.audit_log, "record", Mock())
    daemon = _bare_daemon()
    daemon._persistent_idle_loop = True
    daemon._session_events = queue.Queue()
    daemon._control_ready = True
    daemon._launch_ui = Mock()
    daemon._write_camera_health_snapshot = Mock()
    daemon._set_vcam_keepwarm = Mock()
    daemon.state = State.IDLE if phase == "presence" else State.SCANNING
    at_interrupt = []

    def interrupt(*args):
        daemon._queue_session_event(SessionEvent.MANUAL_PRIVACY_LOCK)
        at_interrupt.append(daemon.state)
        return True

    if phase == "release":
        daemon._cap = SimpleNamespace(release=interrupt)
        daemon._finish_idle_check_owner(confidence=.91, liveness=.9)
    else:
        daemon.presence = SimpleNamespace(has_face=interrupt)
        daemon.face_eng = SimpleNamespace(process_frame=interrupt)
        daemon._tick_guarded(None, 1)
        assert daemon._tick_error_streak == 0
    assert at_interrupt == [State.SOFT_LOCK]
    assert daemon.state is State.SOFT_LOCK
    assert daemon.ipc.states[-1] == ("locked_passive", {"detail": "manual_lock"})
    assert (tmp_path / "idle_check_result.txt").read_text().strip() == "LOCKED"


def test_hotkey_during_warmup_preserves_lock_through_startup(tmp_path, monkeypatch):
    from session_monitor import SessionEvent

    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    monkeypatch.setattr(daemon_main.audit_log, "record", Mock())
    monkeypatch.setattr(daemon_main, "WHCDF_IPC_ENABLED", False)
    monkeypatch.setattr(daemon_main, "SERVICE_IPC_ENABLED", False)
    for dep in ("CMDServer", "build_user_pipe_security_attributes", "ShutdownServer"):
        monkeypatch.setattr(daemon_main, dep, Mock())
    daemon = MajestyGuardDaemon()
    daemon._persistent_idle_loop = daemon._idle_check_mode = True
    daemon.ipc = daemon.session_monitor = Mock()
    for dep in ("_launch_ui", "_start_overlay_watchdog", "_start_loop_stall_guard",
                "_warmup_inference", "_run_loop", "_write_camera_health_snapshot"):
        setattr(daemon, dep, Mock())
    daemon._load_cv_engine = lambda: daemon._queue_session_event(SessionEvent.MANUAL_PRIVACY_LOCK)
    daemon._start_and_run()
    assert daemon.state == State.SOFT_LOCK
    assert (tmp_path / "idle_check_result.txt").read_text().strip() == "LOCKED"


def test_expired_match_does_not_report_unlock(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    monkeypatch.setattr(daemon_main.audit_log, "record", Mock())
    monkeypatch.setattr(daemon_main, "get_idle_seconds", lambda: 44.)
    daemon = _bare_daemon()
    daemon.state = State.SCANNING
    daemon._idle_check_deadline = 1.
    daemon.face_eng = Mock()
    daemon.face_eng.process_frame.return_value = SimpleNamespace(
        raw_face_count=1, face_count=1, recognition_score=.9, liveness_score=.9, presence_confidence=.9,
        primary_user_present=True,
    )
    daemon._log_frame_result = Mock()
    with caplog.at_level("INFO"):
        daemon._tick_scanning(None, 1)
    assert daemon.state == State.SOFT_LOCK
    assert "active" not in [s for s, _ in daemon.ipc.states]
    assert "SCANNING -> ACTIVE" not in caplog.text


@pytest.mark.parametrize("second, starts", [(0.02, 0), (30.3, 1)])
def test_idle_probe_confirms_inactivity_before_opening_camera(monkeypatch, second, starts):
    daemon = _bare_daemon()
    daemon._persistent_idle_loop = True
    daemon._release_camera = Mock()
    daemon._current_idle_timeout = lambda: 30
    daemon._start_idle_probe = Mock()
    daemon._loop_wake.wait = Mock(return_value=False)
    monkeypatch.setattr(daemon_main, "get_idle_seconds", Mock(side_effect=[30.1, second]))
    assert daemon._handle_persistent_idle_park()
    assert daemon._start_idle_probe.call_count == starts


def test_saved_idle_timeout_survives_transient_read_error(monkeypatch, tmp_path):
    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    daemon = _bare_daemon()
    path = tmp_path / "settings.json"
    path.write_text('{"idle_timeout_seconds":300}')
    assert daemon._current_idle_timeout() == 300
    daemon._settings_mtime = -1
    with monkeypatch.context() as m:
        m.setattr(Path, "open", Mock(side_effect=PermissionError))
        assert daemon._current_idle_timeout() == 300
    assert daemon._settings_mtime == -1
    assert daemon._current_idle_timeout() == 300
    assert daemon._settings_mtime != -1


def test_shortcut_preference_reloads_while_parked_without_creating_a_new_worker(monkeypatch, tmp_path):
    daemon = _bare_daemon()
    daemon.session_monitor = Mock()
    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    path = tmp_path / "settings.json"
    path.write_text('{"idle_timeout_seconds":60,"lock_shortcut":"G"}')
    assert daemon._current_idle_timeout() == daemon._current_idle_timeout() == 60
    daemon.session_monitor.prefer_shortcut.assert_called_once_with("G")
    daemon.session_monitor.start.assert_not_called()


def test_presence_miss_gets_bounded_full_scan_only_during_probe(monkeypatch):
    daemon = _bare_daemon()
    daemon._idle_check_mode = True
    daemon.presence = Mock()
    daemon.presence.has_face.return_value = False
    daemon._transition = Mock()
    monkeypatch.setattr(daemon_main.time, "monotonic", lambda: 100)
    daemon._idle_check_deadline = 0
    daemon._tick_idle(None)
    daemon._transition.assert_not_called()
    daemon._idle_check_deadline = 110
    daemon._tick_idle(None)
    daemon._tick_idle(None)
    daemon._transition.assert_called_once_with(State.SCANNING)


def test_prefilter_cannot_reverse_a_newer_lock():
    daemon = _bare_daemon()
    daemon.presence = Mock()
    daemon.presence.has_face.return_value = True
    daemon._tick_token = daemon._state_gate().epoch
    daemon._state_gate().bump()
    daemon._tick_idle(None)
    assert daemon.state == State.IDLE


def test_idle_check_timeout_enters_passive_overlay(monkeypatch, tmp_path):
    now = {"value": 100.0}
    monkeypatch.setattr(daemon_main.time, "monotonic", lambda: now["value"])
    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    daemon = _bare_daemon()
    daemon._idle_check_deadline = 99.9

    assert daemon._expire_idle_check_if_needed() is True
    assert daemon.state == State.SOFT_LOCK
    assert daemon.ipc.states[-1] == ("locked_passive", {"detail": "idle_check_timeout"})
    assert (tmp_path / "lock_state.txt").read_text(encoding="utf-8").strip() == "LOCKED"


def test_idle_check_owner_success_exits_back_to_monitor(monkeypatch, tmp_path):
    now = {"value": 100.0}
    monkeypatch.setattr(daemon_main.time, "monotonic", lambda: now["value"])
    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    daemon = _bare_daemon()

    camera_released = []
    daemon._cap = SimpleNamespace(release=lambda: camera_released.append(True))
    daemon._finish_idle_check_owner(confidence=0.91, liveness=0.84)

    assert camera_released == [True] and daemon._cap is None
    assert daemon.state == State.ACTIVE
    assert daemon._exit_at > now["value"]
    assert (tmp_path / "lock_state.txt").read_text(encoding="utf-8").strip() == "UNLOCKED"
    assert (tmp_path / "idle_check_result.txt").read_text(encoding="utf-8").strip() == "OWNER_VERIFIED"
    assert daemon.ipc.states[-1][0] == "active"


def test_idle_probe_never_announces_scanning_after_camera_fault(monkeypatch, tmp_path):
    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    daemon = _bare_daemon()
    daemon._launch_ui = lambda: None
    def unavailable(**_options):
        assert (tmp_path / "lock_state.txt").read_text(encoding="utf-8").strip() == "VERIFYING"
        daemon._enter_soft_lock("camera_unavailable")
        daemon.ipc.broadcast_state("camera_fault")
        return False
    daemon._open_camera = unavailable
    daemon._start_idle_probe()
    assert daemon._idle_check_deadline == 0
    assert (tmp_path / "idle_check_result.txt").read_text().strip() == "LOCKED"
    assert [s for s, _ in daemon.ipc.states] == ["idle_detected", "locked_passive", "camera_fault"]


def test_monitor_handoff_dwell_does_not_relock_or_reopen_camera(monkeypatch):
    from unittest.mock import Mock
    daemon = _bare_daemon()
    daemon.state = State.ACTIVE
    daemon._exit_at = 10
    monkeypatch.setattr(daemon_main.time, "monotonic", lambda: 5)
    daemon._drain_session_events = Mock()
    daemon._drain_ui_commands = Mock()
    daemon._stop_after_time_limit = lambda _: False
    daemon._stop.wait = lambda _: daemon._stop.set()
    daemon._open_camera = Mock()
    daemon._maybe_enter_soft_lock_for_input_idle = Mock()
    daemon._run_loop()
    daemon._open_camera.assert_not_called()
    daemon._maybe_enter_soft_lock_for_input_idle.assert_not_called()


def test_idle_check_bypasses_motion_prefilter(monkeypatch):
    daemon = _bare_daemon()
    daemon._idle_check_mode = True
    daemon.motion = SimpleNamespace(has_motion=lambda _frame: False)

    assert daemon._should_skip_idle_frame(object()) is False


def test_idle_check_phase_publishes_monitor_lifecycle_boundary(monkeypatch, tmp_path):
    """The monitor may only cancel explicitly pre-camera phases, so the
    full daemon must publish a durable phase before UI/camera startup."""
    daemon = _bare_daemon()
    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)

    daemon._set_idle_check_phase("STARTING_UI")

    assert (tmp_path / "idle_check_result.txt").read_text(encoding="utf-8") == "STARTING_UI\n"

def test_persistent_idle_loop_parks_camera_and_stays_alive_after_owner_verify(monkeypatch, tmp_path):
    """Under Control Center supervision (MG_PERSISTENT_IDLE_LOOP=1), verifying the owner
    or clearing soft-lock must release the camera and return to IDLE without setting _exit_at."""
    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    daemon = _bare_daemon()
    daemon._persistent_idle_loop = True
    released = []
    daemon._release_camera = lambda: released.append(True)

    daemon._finish_idle_check_owner(confidence=0.92, liveness=0.85)

    assert not hasattr(daemon, "_exit_at") or getattr(daemon, "_exit_at", None) is None
    assert daemon.state == State.IDLE
    assert released == [True]
    assert daemon.ipc.states[-1][0] == "active"

    daemon.state = State.SOFT_LOCK
    daemon._clear_soft_lock(confidence=0.93, liveness=0.86)

    assert not hasattr(daemon, "_exit_at") or getattr(daemon, "_exit_at", None) is None
    assert daemon.state == State.IDLE
    assert len(released) == 2

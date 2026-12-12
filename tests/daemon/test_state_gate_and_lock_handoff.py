"""Lock-decision serialisation, Windows-lock confirmation and session-event reconciliation."""
import queue
import threading

import pytest

from session_monitor import SessionEvent, SessionMonitor
from state_gate import TransitionGate


# ----------------------------------------------------------------------------- TransitionGate
def test_gate_flags_a_result_older_than_a_state_change():
    gate = TransitionGate()
    token = gate.epoch
    assert not gate.is_stale(token)
    with gate.lock:
        gate.bump()
    assert gate.is_stale(token)


def test_gate_flags_results_while_an_emergency_or_session_event_is_pending():
    gate = TransitionGate()
    token = gate.epoch
    assert gate.is_stale(token, queued_session_events=1)
    gate.note_urgent()
    assert gate.is_stale(token)
    gate.clear_urgent()
    assert not gate.is_stale(token)
    gate.clear_urgent()                      # never goes negative
    assert not gate.urgent_pending


# ----------------------------------------------------------------------------- session monitor
def _monitor(probe_values):
    events = []
    values = iter(probe_values)
    mon = SessionMonitor(events.append, probe=lambda: next(values))
    return mon, events


def test_reconcile_reports_a_lock_that_happened_while_the_pump_was_down():
    mon, events = _monitor([False, True])
    assert mon.reconcile() is None                       # first look: unlocked, nothing to say
    mon._note_event(SessionEvent.SESSION_UNLOCK)
    assert mon.reconcile() == SessionEvent.SESSION_LOCK
    assert events == [SessionEvent.SESSION_LOCK]


def test_reconcile_reports_an_unlock_that_was_missed():
    mon, events = _monitor([True])
    mon._note_event(SessionEvent.SESSION_LOCK)
    assert mon.reconcile() is None                       # still locked: nothing missed
    mon2, events2 = _monitor([False])
    mon2._note_event(SessionEvent.SESSION_LOCK)
    assert mon2.reconcile() == SessionEvent.SESSION_UNLOCK


def test_reconcile_ignores_an_unknown_probe_and_a_probe_that_raises():
    mon, events = _monitor([None])
    assert mon.reconcile() is None
    mon2 = SessionMonitor(lambda e: None, probe=lambda: (_ for _ in ()).throw(OSError("x")))
    assert mon2.reconcile() is None


def test_a_lock_inferred_from_the_probe_is_released_when_it_turns_out_to_be_a_uac_prompt():
    mon, events = _monitor([True, False])
    assert mon.reconcile() == SessionEvent.SESSION_LOCK  # first look says locked (UAC looks the same)
    assert mon.recheck_inferred_lock() == SessionEvent.SESSION_UNLOCK
    assert events == [SessionEvent.SESSION_LOCK, SessionEvent.SESSION_UNLOCK]


def test_a_real_wts_lock_is_never_second_guessed():
    mon, events = _monitor([False])
    mon._note_event(SessionEvent.SESSION_LOCK)
    assert mon.recheck_inferred_lock() is None


# ----------------------------------------------------------------------------- daemon wiring
class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def env(tmp_path, monkeypatch):
    main = pytest.importorskip("daemon.main")
    clock = Clock()
    monkeypatch.setattr(main.time, "monotonic", clock)
    monkeypatch.setattr(main, "_MG_STATE_DIR", tmp_path)
    recorded = []
    monkeypatch.setattr(main.audit_log, "record", lambda event, **kw: recorded.append(event))
    d = main.MajestyGuardDaemon.__new__(main.MajestyGuardDaemon)
    d.state = main.State.SOFT_LOCK
    d.ipc = type("Ipc", (), {"broadcast_state": lambda self, *a, **k: None})()
    d._stop = threading.Event()
    d._loop_wake = threading.Event()
    d._ui_commands = queue.Queue()
    d._session_events = queue.Queue()
    d._idle_check_mode = False
    d._persistent_idle_loop = False
    d._cap = None
    d.motion = type("M", (), {"reset": lambda self: None})()
    d._absent_frames = d._stranger_frames = 0
    d._active_reacquire_grace_frames = d._owner_continuity_grace_frames = 0
    d._scanning_owner_ambiguity_grace_frames = 0
    d._lock_overlay_state_name = lambda: "locked_passive"
    return main, d, clock, tmp_path, recorded


def test_requested_windows_lock_does_not_release_protection_until_it_is_observed(env, monkeypatch):
    main, d, clock, tmp, recorded = env
    (tmp / "lock_state.txt").write_text("LOCKED\n")
    monkeypatch.setattr(main, "windows_session_locked", lambda: False)
    d._handle_ui_command("windows_lock_used", "overlay")
    assert d.state is main.State.SOFT_LOCK
    assert (tmp / "lock_state.txt").read_text().strip() == "LOCKED"
    assert not hasattr(d, "_exit_at")
    assert d._windows_lock_exit_pending


def test_observed_session_lock_completes_the_handoff_and_exits_a_one_shot_check(env, monkeypatch):
    main, d, clock, tmp, recorded = env
    monkeypatch.setattr(main, "windows_session_locked", lambda: False)
    d._handle_ui_command("windows_lock_used", "overlay")
    d._handle_session_event(SessionEvent.SESSION_LOCK)
    assert d.state is main.State.SYSTEM_LOCKED
    assert hasattr(d, "_exit_at")                         # clean teardown only now


def test_observed_session_lock_parks_a_persistent_daemon(env, monkeypatch):
    main, d, clock, tmp, recorded = env
    d._persistent_idle_loop = True
    (tmp / "lock_state.txt").write_text("LOCKED\n")
    monkeypatch.setattr(main, "windows_session_locked", lambda: False)
    d._handle_ui_command("windows_lock_used", "overlay")
    assert (tmp / "lock_state.txt").read_text().strip() == "LOCKED"
    d._handle_session_event(SessionEvent.SESSION_LOCK)
    assert d.state is main.State.SYSTEM_LOCKED
    assert (tmp / "lock_state.txt").read_text().strip() == "UNLOCKED"
    assert not hasattr(d, "_exit_at")


def test_lock_already_observed_before_the_command_arrives_hands_off_immediately(env, monkeypatch):
    main, d, clock, tmp, recorded = env
    monkeypatch.setattr(main, "windows_session_locked", lambda: True)
    d._handle_ui_command("windows_lock_used", "overlay")
    assert hasattr(d, "_exit_at")


def test_a_lock_that_never_engages_leaves_the_soft_lock_in_charge(env, monkeypatch):
    main, d, clock, tmp, recorded = env
    (tmp / "lock_state.txt").write_text("LOCKED\n")
    monkeypatch.setattr(main, "windows_session_locked", lambda: False)
    d._handle_ui_command("windows_lock_used", "overlay")
    clock.now += main.WINDOWS_LOCK_CONFIRM_S + 1
    d._expire_windows_lock_confirmation()
    assert d.state is main.State.SOFT_LOCK
    assert (tmp / "lock_state.txt").read_text().strip() == "LOCKED"
    assert not hasattr(d, "_exit_at")
    assert "windows_lock_not_observed" in recorded
    assert not d._windows_lock_exit_pending


def test_logoff_while_awaiting_handoff_does_not_strand_next_session(env, monkeypatch):
    main, d, clock, tmp, recorded = env
    monkeypatch.setattr(main, "windows_session_locked", lambda: False)
    d._handle_ui_command("windows_lock_used", "overlay")
    d._handle_session_event(SessionEvent.SESSION_LOGOFF)
    assert not d._windows_lock_exit_pending
    assert not d._windows_lock_pending_until


def test_a_missed_lock_event_is_recovered_from_the_input_desktop(env, monkeypatch):
    main, d, clock, tmp, recorded = env
    answers = iter([False, True])
    monkeypatch.setattr(main, "windows_session_locked", lambda: next(answers))
    d._handle_ui_command("windows_lock_used", "overlay")
    clock.now += main.WINDOWS_LOCK_CONFIRM_S + 1
    d._expire_windows_lock_confirmation()
    assert d.state is main.State.SYSTEM_LOCKED
    assert hasattr(d, "_exit_at")


class _Result:
    face_count = 0
    raw_face_count = 0
    recognition_score = 0.0
    smoothed_recognition_score = 0.0
    liveness_score = 0.0
    replay_suspected = False
    frame_quality = 0.5
    face_height_frac = 0.0
    face_center_offset = 0.0
    selection_reason = ""
    sticky_iou = 0.0
    predicted_iou = 0.0
    best_template_index = 0
    presence_confidence = 0.0


def _active(env, on_process):
    main, d, clock, tmp, recorded = env
    d.state = main.State.ACTIVE

    class Engine:
        def process_frame(self, frame, **kw):
            on_process()
            return _Result()

        def reset_liveness(self):
            pass

    d._require_face_engine = lambda: Engine()
    d._broadcast_detection_result = lambda r: None
    d._log_frame_result = lambda *a: None
    return main, d


def test_a_result_computed_before_a_windows_lock_is_dropped_not_applied(env):
    main, d, clock, tmp, recorded = env
    main, d = _active(env, lambda: d_events.put(SessionEvent.SESSION_LOCK))
    d_events = d._session_events
    for i in range(main.ABSENT_FRAMES_LOCK + 2):
        d._tick_guarded(None, i)
    assert d.state is main.State.ACTIVE                   # none of the stale "absent" frames counted
    assert d._absent_frames == 0


def test_a_result_older_than_an_emergency_lock_is_dropped(env):
    main, d, clock, tmp, recorded = env
    main, d = _active(env, lambda: d._state_gate().note_urgent())
    for i in range(main.ABSENT_FRAMES_LOCK + 2):
        d._tick_guarded(None, i)
    assert d.state is main.State.ACTIVE


def test_a_result_older_than_a_thread_initiated_lock_is_dropped(env):
    main, d, clock, tmp, recorded = env

    def guard_thread_locks():
        d._enter_soft_lock("loop_stalled_idle_99s")       # what the stall guard does

    main, d = _active(env, guard_thread_locks)
    d._tick_guarded(None, 1)
    assert d.state is main.State.SOFT_LOCK                # the older "no face" result did not undo it


def test_fresh_results_are_still_applied(env):
    main, d, clock, tmp, recorded = env
    main, d = _active(env, lambda: None)
    for i in range(main.ABSENT_FRAMES_LOCK):
        d._tick_guarded(None, i)
    assert d.state is main.State.SOFT_LOCK


def test_unconfirmed_face_rule_does_not_apply_to_a_routine_quiet_owner_check(env, monkeypatch):
    main, d, clock, tmp, recorded = env
    d.state = main.State.ACTIVE
    d._idle_check_mode = True
    monkeypatch.setattr(main, "UNCONFIRMED_FACE_LOCK_S", 30.0)
    assert d._unconfirmed_face_expired() is False
    clock.now += 600
    assert d._unconfirmed_face_expired() is False
    assert d.state is main.State.ACTIVE

"""Deterministic randomized state-machine tests across daemon, PipeReader, enrollment gate, and Island."""
from __future__ import annotations

import json
import math
import os
import random
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from daemon import enrollment_gate as gate
from daemon import main as dm
SessionEvent = dm.SessionEvent


class _FakeCap:
    def __init__(self) -> None:
        self.released = False

    def release(self) -> None:
        self.released = True


class _ModelDaemon:
    def __init__(self) -> None:
        d = dm.MajestyGuardDaemon.__new__(dm.MajestyGuardDaemon)
        d.state = dm.State.SOFT_LOCK
        d._suspended = False
        d._resumed_by_fallback = False
        d._resume_deadline = 0.0
        d._soft_lock_verify_until = 0.0
        d._soft_lock_verification_started_at = 0.0
        d._soft_lock_fast_pass_frames = 0
        d._soft_lock_owner_candidate_frames = 0
        d._solo_confirmed_frames = 0
        d._multiple_faces_hold = False
        d._require_full_burst = False
        d._marginal_fast_frames = 0
        d._last_check_reason = ""
        d._verify_hint = d._pending_hint = ""
        d._windows_lock_exit_pending = False
        d._windows_lock_pending_until = 0.0
        d._manual_once = False
        d._persistent_idle_loop = True
        d._idle_check_mode = False
        d._idle_check_deadline = 0.0
        d._cap = None
        d._transition_generation = 0
        d._verify_desktop_epoch = 0
        d.motion = SimpleNamespace(reset=lambda: None)
        d.ipc = SimpleNamespace(broadcast_state=lambda *a, **kw: None)
        d._loop_stall_guard = SimpleNamespace(beat=lambda: None)
        d._standby = SimpleNamespace(resumed=lambda _now: None)
        d._release_camera = lambda: self._release()
        d._finish_verification_timing = lambda _reason: None
        d._restore_passive_hint = lambda: None
        d._publish_lock_marker = lambda _state="LOCKED": None
        d._complete_windows_lock_handoff = lambda: None
        d._end_attempt = lambda *a, **kw: None
        d._start_attempt = lambda *a, **kw: None
        d._desktop_interruptions = lambda: 0
        self.d = d

    def _release(self) -> None:
        if self.d._cap is not None:
            self.d._cap.release()
            self.d._cap = None


def test_daemon_power_and_session_state_machine_model(monkeypatch):
    rng = random.Random(20261225)
    now = [1000.0]
    face_cleared = [0]
    monkeypatch.setattr(dm.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(dm.audit_log, "record", Mock())
    monkeypatch.setattr(dm.FaceState, "clear", lambda: face_cleared.__setitem__(0, face_cleared[0] + 1))

    model = _ModelDaemon()
    d = model.d
    pending_fallback = False

    for _ in range(500):
        now[0] += rng.uniform(0.1, 6.0)
        op = rng.choice((
            "suspend", "os_resume", "fallback_resume", "start_verify",
            "session_lock", "session_unlock", "camera_drop", "open_camera",
        ))
        prev_clears = face_cleared[0]
        if op == "suspend":
            d._handle_session_event(SessionEvent.SYSTEM_SUSPEND)
            pending_fallback = False
            assert d._suspended is True
            assert d._resumed_by_fallback is False
            assert d._cap is None
            assert d._soft_lock_verify_until == 0.0
            assert face_cleared[0] == prev_clears + 1
        elif op == "fallback_resume":
            if d._suspended:
                d._handle_session_event(SessionEvent.SYSTEM_RESUME, _from_resume_deadline=True)
                pending_fallback = True
                assert d._suspended is False
                assert d._resumed_by_fallback is True
                assert d._cap is None
                assert d._soft_lock_verify_until == 0.0
                assert face_cleared[0] == prev_clears + 1
        elif op == "os_resume":
            was_fallback = not d._suspended and d._resumed_by_fallback
            had_verify = d._soft_lock_verify_until > 0.0
            had_cap = d._cap
            d._handle_session_event(SessionEvent.SYSTEM_RESUME)
            if was_fallback:
                assert pending_fallback is True
                pending_fallback = False
                assert d._resumed_by_fallback is False
                assert (d._soft_lock_verify_until > 0.0) == had_verify
                assert d._cap is had_cap
            else:
                pending_fallback = False
                assert d._suspended is False
                assert d._cap is None
                assert d._soft_lock_verify_until == 0.0
                assert face_cleared[0] == prev_clears + 1
        elif op == "start_verify":
            if not d._suspended and d.state in (dm.State.SOFT_LOCK, dm.State.SOCIAL_LOCK):
                d._start_soft_lock_verification("space")
                d._cap = _FakeCap()
        elif op == "open_camera":
            if not d._suspended and d.state != dm.State.SYSTEM_LOCKED:
                d._cap = _FakeCap()
        elif op == "camera_drop":
            d._break_owner_consensus()
            assert d._soft_lock_fast_pass_frames == 0
            assert d._solo_confirmed_frames == 0
        elif op == "session_lock":
            d._handle_session_event(SessionEvent.SESSION_LOCK)
            assert d.state is dm.State.SYSTEM_LOCKED
            assert d._cap is None
        elif op == "session_unlock":
            if d.state is dm.State.SYSTEM_LOCKED:
                d._handle_session_event(SessionEvent.SESSION_UNLOCK)
                assert d.state is dm.State.IDLE


def test_pipe_reader_ordering_and_single_replay_model():
    from ui import main as ui_main

    rng = random.Random(4242)
    emitted: list[tuple[int | None, int | None, str, str]] = []

    class Sig:
        def emit(self, state):
            emitted.append((
                getattr(state, "generation", None),
                getattr(state, "seq", None),
                state.name,
                state.detail,
            ))

    sig = SimpleNamespace(state_changed=Sig())
    reader = ui_main.PipeReader(sig, threading.Event(), expected_server_pid=1234)
    states = ("idle", "scanning", "active", "locked_passive", "soft_locked", "social_lock", "verify_failed")
    locked = {"locked_passive", "soft_locked", "social_lock", "verify_failed"}
    details = ("", "Press Space to verify", "multiple_faces", "models_unavailable", "Camera not trusted")

    def line(gen, seq, name, detail):
        payload = {"state": name, "generation": gen, "seq": seq}
        if detail:
            payload["detail"] = detail
        return (json.dumps(payload) + "\n").encode("utf-8")

    highest_key: tuple[int, int] | None = None
    last_payload: tuple[int, int, str, str] | None = None
    restore_armed = False
    current_gen = 1
    current_seq = 0

    for _ in range(800):
        action = rng.choice(("send_next", "send_old", "send_same_seq_changed", "send_same_seq_exact", "reconnect"))
        before = len(emitted)
        if action == "reconnect":
            reader.invalidate_state_cache()
            reader.reset_stream()
            restore_armed = True
            continue
        if action == "send_next":
            if rng.random() < 0.15:
                current_gen += 1
                current_seq = 0
            current_seq += 1
            msg = (current_gen, current_seq, rng.choice(states), rng.choice(details))
        elif action == "send_old" and highest_key is not None:
            g, s = highest_key
            msg = (max(0, g - rng.choice((0, 1))), max(0, s - 1), rng.choice(states), rng.choice(details))
        elif action == "send_same_seq_changed" and last_payload is not None:
            g, s, name, detail = last_payload
            alt = next(st for st in states if st != name)
            msg = (g, s, alt, detail)
        elif last_payload is not None:
            msg = last_payload
        else:
            continue

        reader.feed(line(*msg))
        key = (msg[0], msg[1])
        if len(emitted) > before:
            assert len(emitted) == before + 1
            is_new_gen = highest_key is not None and msg[0] > highest_key[0]
            if is_new_gen:
                highest_key = key
                last_payload = msg
                restore_armed = False
            elif highest_key is None or key > highest_key:
                highest_key = key
                last_payload = msg
                restore_armed = False
            else:
                # Equal (gen, seq) may only emit once immediately after reconnect for an identical locked snapshot.
                assert restore_armed is True
                assert msg == last_payload
                assert msg[2] in locked
                restore_armed = False
        else:
            if highest_key is not None and key > highest_key:
                pytest.fail(f"Dropped strictly newer message {msg} after {highest_key}")


def test_enrollment_gate_result_is_durable_unique_and_rejects_future_skew(tmp_path, monkeypatch):
    events = []
    real_fsync, real_replace = gate.os.fsync, gate.os.replace
    monkeypatch.setattr(gate.os, "fsync", lambda fd: (events.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(gate.os, "replace", lambda src, dst: (events.append("replace"), real_replace(src, dst))[1])

    assert gate.write_result(tmp_path, "ok", "24 templates")
    assert events == ["fsync", "replace"]
    assert gate.read_result(tmp_path)["outcome"] == "ok"

    # Reject a timestamp far in the future (clock jumped backward) and stale past timestamps.
    result_path = tmp_path / gate.RESULT_FILE
    future = {"outcome": "ok", "detail": "future", "ts": time.time() + 3600.0}
    result_path.write_text(json.dumps(future), encoding="utf-8")
    assert gate.read_result(tmp_path) is None

    stale = {"outcome": "ok", "detail": "stale", "ts": time.time() - 3600.0}
    result_path.write_text(json.dumps(stale), encoding="utf-8")
    assert gate.read_result(tmp_path) is None

    # Ensure no leftover temp files remain.
    assert list(tmp_path.glob("*.tmp")) == []


def test_island_widget_state_machine_never_sticks_or_produces_non_finite_geometry():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    import sys

    ui_dir = str(Path(__file__).resolve().parents[2] / "ui")
    if ui_dir not in sys.path:
        sys.path.insert(0, ui_dir)
    from island import IslandWidget
    from states import get_state

    _app = QApplication.instance() or QApplication([])
    rng = random.Random(9001)
    names = ("idle", "scanning", "verifying_lock", "social_lock", "stranger", "active", "locked_passive")
    details = ("", "Press Space to verify", "multiple_faces:10", "models_unavailable:12", "Camera not trusted")

    for reduce_motion in (False, True):
        widget = IslandWidget()
        widget._reduce_motion = reduce_motion
        try:
            for _ in range(250):
                name = rng.choice(names)
                st = get_state(name, detail=rng.choice(details))
                widget.apply_state(st)
                if rng.random() < 0.35:
                    widget._apply_deferred_scan_result()
                if rng.random() < 0.45:
                    widget._tick_animations()
                for val in (widget._anim_w, widget._anim_h, widget._target_w, widget._target_h, widget._content_alpha):
                    assert math.isfinite(val) and val >= 0.0
                if name == "idle":
                    assert widget.isHidden()
                    assert not widget._in_exit_sequence
                    assert not widget._anim_shake_active
                    assert widget._deferred_scan_result is None
                    assert widget._deferred_lock_state is None
            if reduce_motion:
                widget.apply_state(get_state("verifying_lock"))
                widget.apply_state(get_state("social_lock"))
                assert widget._state.name == "social_lock"
        finally:
            widget.close()

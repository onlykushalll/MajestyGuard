"""Verification evidence must not outlive the attempt or capture that produced it.

The daemon, the FaceEngine consensus counters and the LivenessDetector's sliding
window are the real ones. Only the neural models, the per-layer image heuristics
and the camera are synthetic, so every sample's liveness and similarity is chosen
by the test.
"""
from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from companion_ipc import FaceState
from daemon import main as daemon_main
from daemon.main import MajestyGuardDaemon, State
from face_engine import BuffaloModels, FaceEngine
from session_monitor import SessionEvent

OWNER, OTHER = np.eye(512, dtype=np.float32)[:2]
LIVE = 0.9      # combined full-path liveness 0.90: passes on its own
FLAT = 0.5      # combined full-path liveness 0.53: fails the 0.70 gate on its own


class Rig:
    level = LIVE    # per-layer liveness evidence of the next sample
    score = 1.0     # its cosine similarity to the enrolled owner


class SyntheticModels(BuffaloModels):
    """The production (deferred embedding) path without ONNX files."""

    def __init__(self, rig):
        self.rig = rig

    def detect(self, image):
        return [SimpleNamespace(
            bbox=np.array([200.0, 100.0, 440.0, 380.0], np.float32), det_score=0.9, kps=None,
            normed_embedding=None, _cached_face_quality=SimpleNamespace(score=0.9))]

    def embed(self, image, face):
        score = self.rig.score
        face.normed_embedding = (score * OWNER + np.sqrt(1.0 - score * score) * OTHER).astype(np.float32)


class FakeCap:
    def isOpened(self):
        return True

    def get(self, _prop):
        return 640

    def release(self):
        pass


def _engine(rig) -> FaceEngine:
    engine = FaceEngine(model_dir="", open_camera=False, recognition_threshold=0.78,
                        liveness_threshold=0.70, defer_heavy_liveness=True)
    engine._app = SyntheticModels(rig)
    engine.load_enrolled_embeddings([OWNER.tolist()])
    engine._is_virtual_camera = lambda: False
    live = engine._liveness
    live._heavy_models_loaded = True
    for name in ("_lbp_texture_score", "_specular_score", "_color_space_score", "_moire_score",
                 "_histogram_consistency_score"):
        setattr(live, name, lambda roi: rig.level)
    for name in ("_temporal_blink_score", "_boundary_score"):
        setattr(live, name, lambda frame, face: rig.level)
    live._depth_geometry_score = lambda face: rig.level
    live._onnx_antispoof_score = lambda roi: None
    live._replay_detection = lambda roi: 0.95   # every synthetic crop counts as distinct
    live._rppg = SimpleNamespace(update=lambda frame, face: 0.5, reset=lambda: None,
                                 has_signal=False, snr=0.0)
    return engine


def _frame():
    return np.full((480, 640, 3), 150, dtype=np.uint8)


@pytest.fixture
def rig():
    return Rig()


@pytest.fixture
def daemon(monkeypatch, tmp_path, rig):
    monkeypatch.delenv("MG_FORCE_LOCK_STARTUP", raising=False)
    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    monkeypatch.setattr(daemon_main.audit_log, "record", Mock())
    monkeypatch.setattr(daemon_main, "FaceState", Mock())
    monkeypatch.setattr(daemon_main, "input_desktop_available", lambda: True)
    monkeypatch.setattr(daemon_main, "windows_session_locked", lambda: False)
    monkeypatch.setattr(daemon_main, "configure_capture", lambda cap, **kwargs: None)
    monkeypatch.setattr(daemon_main, "release_capture", lambda cap: cap.release())
    instance = MajestyGuardDaemon()
    instance.ipc = Mock()
    instance.face_eng = _engine(rig)
    instance.presence = SimpleNamespace(has_face=lambda frame: True)
    instance._idle_check_mode = instance._persistent_idle_loop = True
    instance._vcam_keepwarm_enabled = False
    instance._launch_ui = lambda: None
    instance._new_capture = lambda backend: FakeCap()
    return instance


def sample(daemon, rig, level=LIVE, score=1.0):
    rig.level, rig.score = level, score
    daemon._tick_guarded(_frame(), 1)


def accepted(daemon) -> bool:
    return any(call.args[0] == "active" for call in daemon.ipc.broadcast_state.call_args_list)


def start_probe(daemon, rig):
    daemon.ipc.reset_mock()
    daemon._start_idle_probe()
    sample(daemon, rig)                 # cheap prefilter only: IDLE -> SCANNING
    assert daemon.state == State.SCANNING


def samples_until_accepted(daemon, rig, limit=20) -> int:
    for count in range(1, limit + 1):
        sample(daemon, rig)
        if accepted(daemon):
            return count
    raise AssertionError("the live owner was never verified")


def samples_until_first_match(daemon, rig, limit=20):
    """Stop one matching sample short of the two-sample fast track."""
    for _ in range(limit):
        sample(daemon, rig)
        if daemon.face_eng._consecutive_matches == 1:
            assert not accepted(daemon)
            return
    raise AssertionError("no matching sample")


def test_live_owner_is_verified_and_the_next_probe_takes_the_same_evidence(daemon, rig):
    start_probe(daemon, rig)
    first = samples_until_accepted(daemon, rig)
    assert daemon.state == State.IDLE      # persistent mode parks after success

    start_probe(daemon, rig)
    second = samples_until_accepted(daemon, rig)

    assert first > 1 and second == first


def test_one_weak_sample_cannot_ride_the_previous_probes_evidence(daemon, rig):
    start_probe(daemon, rig)
    samples_until_accepted(daemon, rig)

    start_probe(daemon, rig)
    sample(daemon, rig, level=FLAT)

    assert not accepted(daemon)
    assert daemon.state == State.SCANNING


def test_dropped_camera_read_breaks_the_consecutive_run(daemon, rig):
    start_probe(daemon, rig)
    samples_until_first_match(daemon, rig)

    daemon._handle_camera_read_failure()
    sample(daemon, rig)

    assert not accepted(daemon)
    sample(daemon, rig)
    assert accepted(daemon)                # two fresh consecutive samples still pass


def test_discarded_in_flight_result_is_not_counted(daemon, rig):
    start_probe(daemon, rig)
    samples_until_first_match(daemon, rig)
    real = daemon.face_eng.process_frame

    def interrupted(frame, **kwargs):
        result = real(frame, **kwargs)
        daemon._state_gate().note_urgent()   # arrives while inference is outstanding
        return result

    daemon.face_eng.process_frame = interrupted
    sample(daemon, rig)
    daemon.face_eng.process_frame = real
    daemon._state_gate().clear_urgent()
    sample(daemon, rig)

    assert not accepted(daemon)


def test_sleep_and_resume_start_a_new_run(daemon, rig):
    start_probe(daemon, rig)
    samples_until_first_match(daemon, rig)

    daemon._handle_session_event(SessionEvent.SYSTEM_SUSPEND)
    daemon._handle_session_event(SessionEvent.SYSTEM_RESUME)
    assert daemon._open_camera(max_attempts=1, retry_delay_s=0)
    sample(daemon, rig, level=FLAT)

    assert not accepted(daemon)
    assert daemon.face_eng._consecutive_matches == 0


def test_sleep_withdraws_the_recognition_grant(daemon, monkeypatch):
    monkeypatch.setattr(daemon_main, "FaceState", FaceState)
    FaceState.set_recognized(liveness_score=LIVE)

    daemon._handle_session_event(SessionEvent.SYSTEM_SUSPEND)
    daemon._handle_session_event(SessionEvent.SYSTEM_RESUME)

    assert FaceState.is_authorized() == (False, "face-not-recognized")


def test_reopened_camera_does_not_inherit_the_liveness_window(daemon, rig):
    daemon._idle_check_mode = daemon._persistent_idle_loop = False
    assert daemon._open_camera(max_attempts=1, retry_delay_s=0)
    daemon.state = State.SCANNING
    samples_until_accepted(daemon, rig)

    daemon._release_camera()
    assert daemon._open_camera(max_attempts=1, retry_delay_s=0)
    rig.level = FLAT
    result = daemon.face_eng.process_frame(_frame())

    assert not result.liveness_passed
    assert not result.primary_user_present


def test_new_probe_keeps_the_replay_hold(daemon, rig):
    daemon.face_eng._liveness._replay_flagged_at = time.monotonic()

    daemon._start_idle_probe()

    assert daemon.face_eng.replay_hold_seconds() > 0

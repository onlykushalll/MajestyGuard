"""Camera identity, resume recovery, fast-window timing and warm-up scoring."""
from __future__ import annotations

import logging
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

import dshow_devices
import virtual_camera_detector as vcam
from daemon import main as daemon_main
from daemon.main import MajestyGuardDaemon, State
from decision_telemetry import DecisionStats
from liveness_detector import LivenessDetector
from session_monitor import SessionEvent

USB = ("Integrated Webcam", "\\\\?\\usb#vid_0c45&pid_6366#x")

# pnputil on German Windows: every field name and value the parser matches is translated.
GERMAN_PNPUTIL = """Microsoft-PnP-Hilfsprogramm

Instanz-ID:                USB\\VID_0C45&PID_6366&MI_00\\6&1a2b
Gerätebeschreibung:        Integrated Webcam
Klassenname:               Camera
Status:                    Gestartet
"""


def _german_windows(monkeypatch, devices):
    """pnputil answers in German; wmic and PowerShell give nothing."""
    def run(args, **_kwargs):
        tool = str(args[0]).lower()
        if "pnputil" in tool:
            return SimpleNamespace(returncode=0, stdout=GERMAN_PNPUTIL, stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(vcam.subprocess, "run", run)
    monkeypatch.setattr(dshow_devices, "directshow_cameras", lambda: devices)
    detector = vcam.VirtualCameraDetector()
    monkeypatch.setattr(detector, "_check_clsid_blocklist", lambda name=None: False)
    return detector


def test_german_windows_accepts_a_webcam_with_a_usb_device_path(monkeypatch):
    assert _german_windows(monkeypatch, [USB])._detect(0) is False


@pytest.mark.parametrize("device", [
    ("OBS Virtual Camera", ""),
    ("Camera", "\\\\?\\root#camera#0000"),
    ("Camera", "\\\\?\\swd#vcamdevapi#x"),
    ("Acme Cam", "\\\\?\\swd#acmevcam#x"),       # software device enumerator
    ("Camera", "\\\\?\\display#int3470#x"),          # not a bus the name checks vouch for
    ("ManyCam Video", "\\\\?\\usb#vid_1#x"),         # known virtual product name
], ids=["filter", "root", "frame-server", "software-device", "other-bus", "named"])
def test_german_windows_still_blocks_what_is_not_a_physical_camera(monkeypatch, device):
    assert _german_windows(monkeypatch, [device])._detect(0) is True


def test_unreadable_device_is_blocked_but_not_for_the_whole_cache_period(monkeypatch):
    devices = [dshow_devices.UNREADABLE]
    detector = _german_windows(monkeypatch, devices)
    clock = [100.0]
    monkeypatch.setattr(vcam.time, "monotonic", lambda: clock[0])
    assert detector.is_virtual(0) is True
    devices[0] = USB
    clock[0] += 1.0
    assert detector.is_virtual(0) is True          # still inside the short retry
    clock[0] += 1.5
    assert detector.is_virtual(0) is False


def test_a_software_camera_verdict_keeps_the_full_cache_period(monkeypatch):
    devices = [("OBS Virtual Camera", "")]
    detector = _german_windows(monkeypatch, devices)
    clock = [100.0]
    monkeypatch.setattr(vcam.time, "monotonic", lambda: clock[0])
    assert detector.is_virtual(0) is True
    devices[0] = USB
    clock[0] += 29.0
    assert detector.is_virtual(0) is True


@pytest.mark.parametrize("devices,safe", [
    ([USB], True),
    ([], False),
    (None, False),
    ([USB, ("Virtual", "\\\\?\\root#x")], False),
    ([USB, dshow_devices.UNREADABLE], False),
], ids=["one-webcam", "empty", "unreadable-list", "one-virtual", "one-unreadable"])
def test_media_foundation_fallback_contract(monkeypatch, devices, safe):
    monkeypatch.setattr(dshow_devices, "directshow_cameras", lambda: devices)
    assert dshow_devices.media_foundation_indexes_are_safe() is safe


# ── resume grace ────────────────────────────────────────────────────────────

class _Capture:
    def __init__(self, opened):
        self.opened = opened

    def isOpened(self):
        return self.opened

    def get(self, _prop):
        return 0

    def set(self, *_args):
        return True

    def release(self):
        pass


def _camera_daemon(monkeypatch, returns_after, grace=5.0):
    """A daemon on a fake clock whose camera opens only after ``returns_after`` seconds."""
    from test_soft_lock import _bare_daemon

    d = _bare_daemon(State.IDLE)
    clock = [1000.0]
    monkeypatch.setattr(daemon_main.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(daemon_main, "RESUME_CAMERA_GRACE_S", grace)

    def wait(seconds=None):
        clock[0] += seconds or 0
        return False

    d._stop = SimpleNamespace(wait=wait, is_set=lambda: False)
    d._loop_wake = SimpleNamespace(wait=wait, set=lambda: None, is_set=lambda: False)
    start = clock[0]
    d._new_capture = lambda backend: _Capture(clock[0] - start >= returns_after)
    faults = []
    d._enter_camera_fault = lambda: faults.append(clock[0] - start)
    d._cap = None
    return d, faults


def test_camera_that_returns_shortly_after_resume_is_not_a_fault(monkeypatch):
    d, faults = _camera_daemon(monkeypatch, returns_after=3.0)
    d._handle_session_event(SessionEvent.SYSTEM_RESUME)
    assert d._open_camera(max_attempts=2, retry_delay_s=0.5)
    assert not faults and d._cap is not None


def test_camera_that_never_returns_faults_after_the_grace(monkeypatch):
    d, faults = _camera_daemon(monkeypatch, returns_after=1e9)
    d._handle_session_event(SessionEvent.SYSTEM_RESUME)
    assert not d._open_camera(max_attempts=2, retry_delay_s=0.5)
    assert len(faults) == 1 and 5.0 <= faults[0] < 6.5


def test_without_a_resume_a_missing_camera_faults_at_once(monkeypatch):
    d, faults = _camera_daemon(monkeypatch, returns_after=3.0)
    assert not d._open_camera(max_attempts=2, retry_delay_s=0.5)
    assert len(faults) == 1 and faults[0] < 1.0


def test_a_queued_session_event_ends_the_grace_without_a_fault(monkeypatch):
    d, faults = _camera_daemon(monkeypatch, returns_after=1e9)
    d._handle_session_event(SessionEvent.SYSTEM_RESUME)
    d._pending_session_count = lambda: 1
    assert not d._open_camera(max_attempts=1, retry_delay_s=0)
    assert not faults


def test_camera_recovery_rechecks_the_device_identity(monkeypatch):
    from test_soft_lock import _bare_daemon

    calls = []
    monkeypatch.setattr(daemon_main, "invalidate_camera_cache", lambda: calls.append(1))
    d = _bare_daemon(State.IDLE)
    d._write_camera_health_snapshot = lambda: None
    d._clear_camera_fault()
    assert not calls
    d._camera_fault_active = True
    d._clear_camera_fault()
    assert calls == [1]


# ── fast window ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("first_frame,now,mode", [
    (4.0, 4.0, "fast"),     # camera took 4 s: the old window had 1 s left
    (4.0, 8.9, "fast"),
    (4.0, 9.1, "full"),
    (2.0, 7.0, "fast"),
    (2.0, 7.1, "full"),
    (8.0, 8.0, "fast"),     # very slow camera: capped so the full path keeps 6 s
    (8.0, 9.1, "full"),
    (12.0, 12.0, "full"),
])
def test_fast_window_starts_at_the_first_frame_and_stays_bounded(monkeypatch, first_frame, now, mode):
    d = MajestyGuardDaemon.__new__(MajestyGuardDaemon)
    d._soft_lock_verification_started_at = 100.0
    d._first_verify_frame_at = 100.0 + first_frame
    monkeypatch.setattr(daemon_main.time, "monotonic", lambda: 100.0 + now)
    assert d._soft_lock_liveness_mode() == mode


def test_first_processed_frame_anchors_the_window_and_the_deadline_still_applies(monkeypatch):
    from test_soft_lock import FakeFaceEngine, _bare_daemon, _result

    clock = [100.0]
    monkeypatch.setattr(daemon_main.time, "monotonic", lambda: clock[0])
    engine = FakeFaceEngine([_result(liveness=.62, score=.5)] * 3)
    d = _bare_daemon(State.SOFT_LOCK, engine)
    d._start_soft_lock_verification("overlay_key")
    clock[0] += 7.0                                   # camera and models took 7 s
    d._tick_soft_lock(object(), 1)
    assert engine.liveness_modes == ["fast"] and d._first_verify_frame_at == 107.0
    clock[0] += 9.0                                   # past the 15 s deadline
    d._tick_soft_lock(object(), 2)
    assert engine.liveness_modes == ["fast"] and d._soft_lock_verify_until == 0.0


@pytest.mark.parametrize("now,mode", [(5.0, "fast"), (5.1, "full")])
def test_short_verify_window_never_shortens_the_old_fast_window(monkeypatch, now, mode):
    d = MajestyGuardDaemon.__new__(MajestyGuardDaemon)
    d._soft_lock_verification_started_at, d._first_verify_frame_at = 100.0, 100.0
    monkeypatch.setattr(daemon_main, "SOFT_LOCK_VERIFY_WINDOW_SECONDS", 8.0)
    monkeypatch.setattr(daemon_main.time, "monotonic", lambda: 100.0 + now)
    assert d._soft_lock_liveness_mode() == mode


# ── warm-up frames ──────────────────────────────────────────────────────────

def _scored(monkeypatch, values):
    """Run score_full with every layer replaced, so each sample scores ``values[i]``."""
    det = LivenessDetector(model_dir="", defer_heavy_models=True)
    det._heavy_models_loaded = True
    det._depth_liveness = det._attention = None
    level = {"v": 0.0}

    def replay(_roi):
        det.ambiguous_crop = False
        return level["v"]

    monkeypatch.setattr(det, "_replay_detection", replay)
    monkeypatch.setattr(det, "_extract_roi", lambda *_: np.zeros((128, 128, 3), np.uint8))
    for name in ("_lbp_texture_score", "_specular_score", "_color_space_score", "_moire_score",
                 "_temporal_blink_score", "_boundary_score", "_depth_geometry_score",
                 "_histogram_consistency_score"):
        monkeypatch.setattr(det, name, lambda *_: level["v"])
    monkeypatch.setattr(det, "_onnx_antispoof_score", lambda _roi: None)
    monkeypatch.setattr(det, "_rppg", SimpleNamespace(update=lambda *_: level["v"], has_signal=False,
                                                     reset=lambda: None))
    face = SimpleNamespace(_cached_face_quality=SimpleNamespace(score=0.9))
    results = []
    for value in values:
        level["v"] = value
        results.append(det.score_full(None, face))
    return det, results


def _first_pass(results):
    return next((i + 1 for i, v in enumerate(results) if v >= 0.70), None)


@pytest.mark.parametrize("weak,sample", [(0, 5), (1, 7), (2, 10), (3, 10), (5, 10)])
def test_weak_frames_right_after_open_stop_counting_after_five_later_ones(monkeypatch, weak, sample):
    _det, results = _scored(monkeypatch, [0.55] * weak + [0.80] * (40 - weak))
    assert _first_pass(results) == sample


def test_one_blink_is_not_magnified_when_the_settling_frames_were_good(monkeypatch):
    _det, results = _scored(monkeypatch, [0.80] * 7 + [0.40] + [0.80] * 2)
    assert results[-1] >= 0.70


def test_invalidation_discards_a_check_that_was_already_running(monkeypatch):
    detector = vcam.VirtualCameraDetector()

    def detect(_index):
        detector.invalidate_cache()               # the device changes mid-check
        return False

    monkeypatch.setattr(detector, "_detect", detect)
    assert detector.is_virtual(0) is False and not detector._cache


def test_weak_frames_later_in_the_capture_still_count(monkeypatch):
    _det, results = _scored(monkeypatch, [0.80] * 6 + [0.55] * 4 + [0.80] * 20)
    assert max(results[9:]) < 0.70


def test_weak_evidence_is_still_weak_without_the_settling_frames(monkeypatch):
    _det, results = _scored(monkeypatch, [0.80] * 5 + [0.60] * 35)
    assert max(results[9:]) < 0.70


def test_settling_count_follows_the_window_and_resets(monkeypatch):
    det, _ = _scored(monkeypatch, [0.80] * 33)
    assert len(det._score_history) == 30 and det._settling_scores == 2
    det.reset_temporal_buffers()
    assert det._settling_scores == 0


# ── logging ─────────────────────────────────────────────────────────────────

def test_telemetry_never_prints_non_finite_numbers():
    stats = DecisionStats("idle_probe", 0.78)
    stats.note(SimpleNamespace(
        face_count=1, raw_face_count=1, similar_crops=False, identical_crop=False,
        ambiguous_crop=False, liveness_missing=False, replay_suspected=False, liveness_passed=False,
        frame_quality=float("nan"), face_height_frac=float("inf"), liveness_score=float("nan"),
        comparison_missing=True, recognition_score=0.0,
        liveness_detail={"mode": "full", "prev_crop": "different", "still": 0, "frozen": 0,
                         "recurrences": 0, "loop_period": 0, "cause": "", "onnx": float("nan"),
                         "diff": float("-inf"), "weakest": ("onnx", float("nan"))}))
    line = stats.line("rejected", "timeout")
    assert "nan" not in line and "inf" not in line


def test_unreadable_settings_are_reported_once(tmp_path, caplog):
    from app.config import load_settings

    path = tmp_path / "settings.json"
    with caplog.at_level(logging.WARNING, logger="app.config"):
        load_settings(path)                       # missing file is normal
        assert not caplog.records
        path.write_text("{not json", encoding="utf-8")
        load_settings(path)
        load_settings(path)
        assert len(caplog.records) == 1
        path.write_text("{}", encoding="utf-8")
        load_settings(path)
        path.write_text("[]", encoding="utf-8")
        load_settings(path)
    assert len(caplog.records) == 2


# ── loop rule ───────────────────────────────────────────────────────────────

def test_a_head_hopping_between_three_positions_is_not_a_loop():
    """Three positions in random order can line up by chance for a dozen frames.

    Seed 8 is one that does: a 12-frame loop run flags this live face at sample 412.
    """
    size = (480, 640)
    rng = np.random.default_rng(8)

    def blur(sigma):
        return cv2.GaussianBlur(rng.normal(0, 1, size).astype(np.float32), (0, 0), sigma)

    img = blur(12)
    img = img / img.std() * 25 + 120
    cv2.ellipse(img, (320, 240), (80, 105), 0, 0, 360, 165, -1)
    for dx in (-32, 32):
        cv2.ellipse(img, (320 + dx, 215), (16, 8), 0, 0, 360, 70, -1)
    cv2.line(img, (320, 225), (320, 265), 130, 6)
    cv2.ellipse(img, (320, 292), (32, 9), 0, 0, 360, 95, -1)
    cv2.ellipse(img, (320, 150), (88, 45), 0, 180, 360, 50, -1)
    img += blur(2) * 12
    face = cv2.cvtColor(np.clip(img, 0, 255).astype(np.uint8), cv2.COLOR_GRAY2BGR)

    noise = np.random.default_rng(13)
    positions = ((0, 0), (3, 0), (0, 3))
    det = LivenessDetector(model_dir="", defer_heavy_models=True)
    det.reset_session()
    for i in range(450):
        dx, dy = positions[int(noise.choice(3, p=[1 / 3] * 3))]
        frame = face.copy()
        region = frame[60:440, 170:470]
        grain = noise.standard_normal(region.shape, dtype=np.float32) * 1.5
        frame[60:440, 170:470] = np.clip(region + grain + 0.5, 0, 255).astype(np.uint8)
        det._begin_sample()
        box = (245 + dx, 140 + dy, 395 + dx, 345 + dy)
        if det._replay_detection(det._extract_roi(frame, SimpleNamespace(bbox=box))) < 0.3:
            pytest.fail(f"live face flagged at sample {i}: {det._replay_cause}")

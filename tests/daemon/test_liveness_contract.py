import inspect
from collections import deque
from types import SimpleNamespace
import time

import numpy as np
import pytest

from liveness_detector import LivenessDetector


class FakeFace:
    def __init__(self, bbox):
        self.bbox = bbox


def test_liveness_contract_keeps_window_and_percentile():
    assert LivenessDetector._WINDOW == 30
    source = inspect.getsource(LivenessDetector.score_full)
    assert "np.percentile(window, 10)" in source
    assert "np.mean(self._score_history)" in source


def test_liveness_contract_keeps_minifasnet_real_index_zero():
    source = inspect.getsource(LivenessDetector._onnx_antispoof_score)
    assert "real_prob = float(probs[0])" in source


def test_layer_diagnostic_summary_line_includes_mean_for_gate_parser():
    from mg_layers3 import _summary_stats_line

    line = _summary_stats_line("onnx", np.array([0.90, 0.95, 1.00], dtype=np.float32))

    assert line == "  onnx       median=0.950 p10=0.910 p90=0.990 mean=0.950"


def test_liveness_roi_uses_square_128_crop_at_frame_edge():
    detector = LivenessDetector.__new__(LivenessDetector)
    frame = np.zeros((96, 128, 3), dtype=np.uint8)
    frame[:, :, 0] = np.arange(128, dtype=np.uint8)
    frame[:, :, 1] = np.arange(96, dtype=np.uint8)[:, None]

    roi = LivenessDetector._extract_roi(detector, frame, FakeFace([0, 8, 32, 64]))

    assert roi is not None
    assert roi.shape == (128, 128, 3)
    assert roi.dtype == np.uint8


def test_liveness_skips_low_quality_faces_without_poisoning_window():
    detector = LivenessDetector.__new__(LivenessDetector)
    detector._score_history = deque([0.82, 0.84], maxlen=LivenessDetector._WINDOW)
    detector._frame_index = 2
    detector._last_smoothed_score = 0.83
    detector._last_smoothed_score_time = time.monotonic()
    detector._depth_liveness = None
    detector._rppg = SimpleNamespace(has_signal=False, update=lambda frame, face: 0.5)
    detector._attention = SimpleNamespace(score=lambda frame: 0.5)
    detector._last_onnx_idx0 = float("nan")
    detector._last_onnx_idx1 = float("nan")

    detector._extract_roi = lambda frame, face: np.zeros((128, 128, 3), dtype=np.uint8)
    detector._replay_detection = lambda roi: 0.95
    detector._lbp_texture_score = lambda roi: 0.80
    detector._specular_score = lambda roi: 0.80
    detector._color_space_score = lambda roi: 0.80
    detector._moire_score = lambda roi: 0.80
    detector._temporal_blink_score = lambda frame, face: 0.80
    detector._boundary_score = lambda frame, face: 0.80
    detector._onnx_antispoof_score = lambda roi: 0.80
    detector._depth_geometry_score = lambda face: 0.80
    detector._histogram_consistency_score = lambda roi: 0.80

    low_quality_frame = np.zeros((120, 160, 3), dtype=np.uint8)
    score = detector.score(low_quality_frame, FakeFace([20, 20, 24, 24]))

    assert score == 0.83
    assert list(detector._score_history) == [0.82, 0.84]
    assert detector._frame_index == 2


def test_liveness_stale_cached_score_fails_closed_instead_of_persisting():
    """H16 regression guard.

    score_full() falls back to the last smoothed score on a low-quality
    frame. Without a staleness cap, that fallback could return the same
    value indefinitely under sustained poor conditions. Once the cached
    score is older than _STALE_SCORE_MAX_AGE_S it must return 0.0 (fail
    closed), not the stale cached value.
    """
    detector = LivenessDetector.__new__(LivenessDetector)
    detector._score_history = deque([0.82, 0.84], maxlen=LivenessDetector._WINDOW)
    detector._frame_index = 2
    detector._last_smoothed_score = 0.83
    # Older than _STALE_SCORE_MAX_AGE_S (4.0s) — must not be trusted.
    detector._last_smoothed_score_time = (
        time.monotonic() - LivenessDetector._STALE_SCORE_MAX_AGE_S - 1.0
    )
    detector._depth_liveness = None
    detector._rppg = SimpleNamespace(has_signal=False, update=lambda frame, face: 0.5)
    detector._attention = SimpleNamespace(score=lambda frame: 0.5)
    detector._last_onnx_idx0 = float("nan")
    detector._last_onnx_idx1 = float("nan")

    low_quality_frame = np.zeros((120, 160, 3), dtype=np.uint8)
    score = detector.score(low_quality_frame, FakeFace([20, 20, 24, 24]))

    assert score == 0.0, "stale cached liveness score must fail closed, not persist"


def test_replay_taint_persists_across_reset_temporal_buffers_and_clears_on_reset_session():
    detector = LivenessDetector.__new__(LivenessDetector)
    detector._score_history = deque(maxlen=LivenessDetector._WINDOW)
    detector._frame_index = 0
    detector._last_smoothed_score = 0.0
    detector._last_smoothed_score_time = 0.0
    detector._eye_brightness_history = deque(maxlen=30)
    detector._blink_count = 0
    detector._blink_cooldown = 0
    detector._last_blink_frame = 0
    detector._in_blink = False
    detector._face_center_history = deque(maxlen=30)
    detector._frame_hashes = deque(maxlen=300)
    detector._duplicate_frame_count = 0
    detector._replay_flagged_at = None
    detector._replay_taint_decay_seconds = 300.0
    detector._landmark_ratios = deque(maxlen=30)
    detector._hist_history = deque(maxlen=15)
    detector._onnx_score_history = deque(maxlen=5)
    detector._depth_liveness = None
    detector._rppg = None
    detector._attention = None
    detector._onnx_consecutive_failures = 0

    roi = np.zeros((128, 128, 3), dtype=np.uint8)
    # Feed identical frames to trigger duplicate frame detection
    penalty = 1.0
    for _ in range(7):
        penalty = detector._replay_detection(roi)

    assert penalty < 0.3
    detector._replay_flagged_at = time.monotonic()

    assert detector.replay_flagged_this_session() is True
    assert len(detector._frame_hashes) > 0
    assert detector._duplicate_frame_count > 0

    # Calling reset_temporal_buffers must preserve replay taint and frame hashes
    detector.reset_temporal_buffers()
    assert detector.replay_flagged_this_session() is True
    assert len(detector._frame_hashes) > 0
    assert detector._duplicate_frame_count > 0

    # Calling reset_session must clear replay taint and frame hashes
    detector.reset_session()
    assert detector.replay_flagged_this_session() is False
    assert len(detector._frame_hashes) == 0
    assert detector._duplicate_frame_count == 0


def test_replay_taint_decays_after_configured_window(monkeypatch):
    detector = LivenessDetector.__new__(LivenessDetector)
    detector._replay_flagged_at = 100.0
    detector._replay_taint_decay_seconds = 300.0

    monkeypatch.setattr(time, "monotonic", lambda: 100.0 + detector._replay_taint_decay_seconds - 1.0)
    assert detector.replay_flagged_this_session() is True

    monkeypatch.setattr(time, "monotonic", lambda: 100.0 + detector._replay_taint_decay_seconds + 1.0)
    assert detector.replay_flagged_this_session() is False



def test_liveness_deferred_heavy_models_load_on_demand_in_score_full(monkeypatch):
    """When defer_heavy_models=True, __init__ must not instantiate DepthLivenessDetector
    or AttentionDetector until _ensure_heavy_models_loaded / score_full runs."""
    depth_calls = []
    attn_calls = []
    monkeypatch.setattr(
        "liveness_detector.DepthLivenessDetector",
        lambda model_dir: depth_calls.append(model_dir) or SimpleNamespace(available=False, score=lambda f, face: 0.5),
    )
    monkeypatch.setattr(
        "liveness_detector.AttentionDetector",
        lambda: attn_calls.append(True) or SimpleNamespace(score=lambda f: 0.5, close=lambda: None),
    )

    det = LivenessDetector(model_dir="", defer_heavy_models=True)
    assert det._heavy_models_loaded is False
    assert depth_calls == []
    assert attn_calls == []

    det._ensure_heavy_models_loaded()
    assert det._heavy_models_loaded is True
    assert len(attn_calls) == 1


def test_score_fast_does_not_bypass_score_full_warmup_cap(monkeypatch):
    """Fast-path _frame_index increments must never bypass score_full's warm-up cap."""
    det = LivenessDetector.__new__(LivenessDetector)
    det._score_history = deque(maxlen=LivenessDetector._WINDOW)
    det._frame_index = 0
    det._last_smoothed_score = 0.0
    det._last_smoothed_score_time = 0.0
    det._eye_brightness_history = deque(maxlen=30)
    det._blink_count = 0
    det._blink_cooldown = 0
    det._last_blink_frame = 0
    det._in_blink = False
    det._face_center_history = deque(maxlen=30)
    det._frame_hashes = deque(maxlen=300)
    det._duplicate_frame_count = 0
    det._replay_flagged_at = None
    det._replay_taint_decay_seconds = 300.0
    det._landmark_ratios = deque(maxlen=20)
    det._hist_history = deque(maxlen=15)
    det._onnx_score_history = deque(maxlen=5)
    det._depth_liveness = None
    det._rppg = SimpleNamespace(has_signal=False, update=lambda frame, face: 0.5, reset=lambda: None)
    det._attention = SimpleNamespace(score=lambda frame, face=None: 0.9, reset=lambda: None)
    det._last_onnx_idx0 = float("nan")
    det._last_onnx_idx1 = float("nan")
    det._onnx_consecutive_failures = 0
    det._last_layer_breakdown = {}
    det._last_raw_roi = None
    det._heavy_models_loaded = True

    monkeypatch.setattr(
        "liveness_detector.measure_face_quality",
        lambda frame, face: SimpleNamespace(
            score=0.95, sharpness=120.0, illumination_mean=128.0, height_frac=0.5, center_offset=0.1,
        ),
    )
    det._extract_roi = lambda frame, face: np.full((128, 128, 3), 128, dtype=np.uint8)
    det._replay_detection = lambda roi: 0.95
    det._lbp_texture_score = lambda roi: 0.92
    det._specular_score = lambda roi: 0.90
    det._color_space_score = lambda roi: 0.92
    det._moire_score = lambda roi: 0.90
    det._temporal_blink_score = lambda frame, face: 0.90
    det._boundary_score = lambda frame, face: 0.90
    det._onnx_antispoof_score = lambda roi: 0.95
    det._depth_geometry_score = lambda face: 0.90
    det._histogram_consistency_score = lambda roi: 0.90

    frame = np.full((160, 160, 3), 128, dtype=np.uint8)
    face = FakeFace([20, 20, 140, 140])

    for _ in range(10):
        assert det.score_fast(frame, face) > 0.85
    assert det._frame_index == 10
    assert len(det._score_history) == 0

    for _ in range(det._MIN_FRAMES_FOR_PASS - 1):
        assert det.score_full(frame, face) <= 0.65 + 1e-9

    assert det.score_full(frame, face) >= 0.70
    for negative in (0., .01, float("nan")):
        det._onnx_antispoof_score = lambda roi: negative
        assert det.score_fast(frame, face) == 0.
        assert det.score_full(frame, face) == 0.
        assert not det._score_history and det._last_smoothed_score == 0.


def test_resets_clear_attention_and_zero_last_raw_roi():
    reset_calls = []
    det = LivenessDetector.__new__(LivenessDetector)
    det._score_history = deque([0.8], maxlen=30)
    det._frame_index = 4
    det._last_smoothed_score = 0.8
    det._last_smoothed_score_time = 1.0
    det._eye_brightness_history = deque([10.0], maxlen=30)
    det._blink_count = 1
    det._blink_cooldown = 1
    det._last_blink_frame = 2
    det._in_blink = True
    det._face_center_history = deque([(1.0, 2.0)], maxlen=30)
    det._frame_hashes = deque([b"\x01" * 8], maxlen=300)
    det._duplicate_frame_count = 3
    det._replay_flagged_at = 123.0
    det._replay_taint_decay_seconds = 300.0
    det._landmark_ratios = deque([[0.1, 0.2, 0.3]], maxlen=20)
    det._hist_history = deque([np.ones(4, dtype=np.float32)], maxlen=15)
    det._onnx_score_history = deque([0.9], maxlen=5)
    det._last_layer_breakdown = {"lbp": 0.9}
    det._rppg = SimpleNamespace(reset=lambda: None)
    det._attention = SimpleNamespace(reset=lambda: reset_calls.append("reset"))
    det._onnx_consecutive_failures = 2

    roi_ref_a = np.full((16, 16, 3), 42, dtype=np.uint8)
    det._last_raw_roi = roi_ref_a
    det.reset_temporal_buffers()
    assert reset_calls == ["reset"]
    assert not np.any(roi_ref_a)
    assert det._last_raw_roi is None
    assert det._replay_flagged_at == 123.0

    roi_ref_b = np.full((16, 16, 3), 77, dtype=np.uint8)
    det._last_raw_roi = roi_ref_b
    det.reset_session()
    assert reset_calls == ["reset", "reset"]
    assert not np.any(roi_ref_b)
    assert det._last_raw_roi is None
    assert det._replay_flagged_at is None


def _textured(dx=0.0):
    yy, xx = np.mgrid[0:128, 0:128]
    grey = 120 + 60 * np.sin((xx - dx) / 11.0) + 40 * np.cos(yy / 17.0) + 30 * np.sin((xx - dx + yy) / 7.0)
    return np.repeat(np.clip(grey, 0, 255)[:, :, None], 3, axis=2)


def _sensor(image, rng):
    return np.clip(image + rng.normal(0, 2.0, image.shape), 0, 255).astype(np.uint8)


def _feed(det, frames):
    """Run frames the way score_fast does; return how many counted as evidence."""
    evidence = 0
    for frame in frames:
        det._begin_sample()
        if det._replay_detection(frame) < 0.3:
            det._flag_repeated_frames("fast")
        elif not (det.ambiguous_crop or det.identical_crop or det.similar_crops):
            evidence += 1
    return evidence


_CYCLE = (0, 6, 12, 18, 24, 30, 36, 42)


def test_still_face_with_sensor_noise_is_inconclusive_not_locked_out():
    det, rng = LivenessDetector(model_dir="", defer_heavy_models=True), np.random.default_rng(7)
    # Also covers a still picture: it gets no more evidence than before, only no hold.
    assert _feed(det, [_sensor(_textured(), rng) for _ in range(90)]) <= 4
    assert det.similar_crops and not det.replay_flagged_this_session()
    det.reset_temporal_buffers()
    assert _feed(det, [_sensor(_textured(), rng) for _ in range(30)]) == 0


def test_back_and_forth_motion_is_not_a_loop():
    det, rng = LivenessDetector(model_dir="", defer_heavy_models=True), np.random.default_rng(7)
    ping = _CYCLE + _CYCLE[-2:0:-1]
    _feed(det, [_sensor(_textured(d), rng) for _ in range(4) for d in ping])
    assert not det.replay_flagged_this_session()


@pytest.mark.parametrize("noisy", [False, True], ids=["injected", "camera-filmed"])
def test_multi_frame_video_loop_still_locks_out(noisy):
    det, rng = LivenessDetector(model_dir="", defer_heavy_models=True), np.random.default_rng(7)
    show = (lambda d: _sensor(_textured(d), rng)) if noisy else (lambda d: _textured(d).astype(np.uint8))
    _feed(det, [show(d) for _ in range(5) for d in _CYCLE])
    assert det.replay_flagged_this_session()


def test_noise_cannot_clear_or_excuse_an_active_replay_hold():
    det, rng = LivenessDetector(model_dir="", defer_heavy_models=True), np.random.default_rng(7)
    frozen = _textured().astype(np.uint8)
    _feed(det, [frozen] * 10)
    assert det.replay_hold_seconds() == 300
    det.reset_temporal_buffers()
    det._begin_sample()
    assert det._replay_detection(_sensor(_textured(), rng)) < 0.3


def test_different_vertical_patterns_are_not_a_replay_of_a_horizontal_hash():
    detector = LivenessDetector(model_dir="", defer_heavy_models=True)
    # Every horizontal gradient is identical. The vertical information differs.
    # Balanced rows with every pair differing on exactly half of the pixels.
    rows = np.array([[200 if (row & pattern).bit_count() % 2 else 40 for row in range(16)]
                     for pattern in range(1, 13)], dtype=np.uint8)
    frames = np.broadcast_to(rows[:, :, None, None], (12, 16, 16, 3)).copy()
    assert not any(detector._pose(frame).any() for frame in frames)
    for frame in frames:
        penalty = detector._replay_detection(frame)
        assert penalty >= .3
    assert detector.ambiguous_crop
    assert not detector.identical_crop
    # A real loop of the same images must still trip the existing hold.
    assert min(detector._replay_detection(frame) for frame in frames) < .3
    detector._flag_repeated_frames("fast")
    detector.reset_temporal_buffers()
    assert detector.replay_flagged_this_session()


def test_explicitly_identical_frames_never_look_ambiguous():
    detector = LivenessDetector(model_dir="", defer_heavy_models=True)
    image = np.full((144, 144, 3), 120, np.uint8)
    for _ in range(8):
        penalty = detector._replay_detection(image)
    assert detector.identical_crop and not detector.ambiguous_crop and penalty < .3


def test_repetitive_crop_hint_clears_on_fresh_or_unusable_sample():
    detector = LivenessDetector(model_dir="", defer_heavy_models=True)
    image = np.full((96, 96, 3), 120, np.uint8)
    for _ in range(6):
        detector._replay_detection(image)
    assert detector.similar_crops
    detector._begin_sample()
    assert not detector.similar_crops and not detector.identical_crop
    fresh = np.broadcast_to(np.arange(96, dtype=np.uint8)[None, :, None], image.shape).copy()
    detector._replay_detection(fresh)
    # Changed 2026-12: after a still stretch, one new crop is not yet movement (a
    # nudged photo gives exactly one). The second clears the count outright;
    # decaying it by one let it grow across attempts until nothing counted again.
    assert detector.similar_crops
    detector._begin_sample()
    detector._replay_detection(fresh[:, ::-1].copy())
    assert not detector.similar_crops
    assert detector._duplicate_frame_count == 0

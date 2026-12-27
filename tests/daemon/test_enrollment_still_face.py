"""Enrollment asks for stillness, so stillness alone must not fail liveness."""
from types import SimpleNamespace as NS

import numpy as np
import pytest

from liveness_detector import LivenessDetector

FACE = NS(_cached_face_quality=NS(score=0.9), bbox=[0, 0, 128, 128], kps=None)


def _detector(enrolling):
    live = LivenessDetector(model_dir="", defer_heavy_models=True)
    live.reject_still_crops = not enrolling
    live._extract_roi = lambda frame, face: frame
    for name in ("_lbp_texture_score", "_specular_score", "_color_space_score", "_moire_score"):
        setattr(live, name, lambda roi: 0.95)
    live._temporal_blink_score = live._boundary_score = lambda frame, face: 0.95
    live._depth_geometry_score = lambda face: 0.95
    live._onnx_antispoof_score = lambda roi: 0.99
    return live


def _frame(rng):
    yy, xx = np.mgrid[0:128, 0:128]
    grey = 120 + 60 * np.sin(xx / 11.0) + 40 * np.cos(yy / 17.0) + 30 * np.sin((xx + yy) / 7.0)
    grey = np.repeat(np.clip(grey, 0, 255)[:, :, None], 3, axis=2)
    return np.clip(grey + rng.normal(0, 2.0, grey.shape), 0, 255).astype(np.uint8)


@pytest.mark.parametrize("enrolling", [True, False], ids=["enrollment", "unlock"])
def test_still_face_passes_only_in_enrollment(enrolling):
    live, rng = _detector(enrolling), np.random.default_rng(3)
    passed = sum(live.score_fast(_frame(rng), FACE) >= 0.82 for _ in range(60))
    assert passed == 60 if enrolling else passed <= 4
    assert not live.replay_flagged_this_session()


def test_frozen_frames_are_rejected_during_enrollment():
    live, frozen = _detector(True), _frame(np.random.default_rng(3))
    scores = [live.score_fast(frozen, FACE) for _ in range(20)]
    assert max(scores[1:]) < 0.82 and live.replay_flagged_this_session()

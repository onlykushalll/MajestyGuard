"""Regressions for the support-module audit."""
import json

import audit_log
from mg_policy_audit import audit_policy
from mg_recog_diag import _default_target


def test_event_after_a_torn_line_survives(tmp_path):
    path = tmp_path / "audit.log"
    audit_log.AuditLog(path).record("soft_lock")
    with open(path, "ab") as handle:
        handle.write(b'{"event":"tor')
    assert audit_log.AuditLog(path).record("camera_fault")
    assert json.loads(path.read_text(encoding="utf-8").splitlines()[-1])["event"] == "camera_fault"
    assert audit_log.verify_chain(path)[0] is False  # the torn line is still reported


def test_values_the_daemon_rejects_cannot_turn_the_audit_green():
    result = audit_policy({
        "MG_ACTIVE_RECOGNITION_THRESHOLD": "0.55", "MG_STRANGER_SCORE_THRESHOLD": "0.1",
        "MG_PRESENCE_TRACK_MIN_SCORE": "0.05", "MG_ACTIVE_CONTINUITY_TRACK_MIN_SCORE": "0.05",
        "MG_SCANNING_OWNER_AMBIGUITY_MIN_SCORE": "0.05",
    })
    assert not {c.name: c.ok for c in result.checks}["identity_threshold_order"]


def test_audit_reports_the_two_frame_unlock_path():
    names = [w.name for w in audit_policy({}).warnings]
    assert "soft_lock_fast_owner_path_needs_fewer_frames" in names


def test_diagnostic_threshold_cannot_drop_below_the_daemon_floor():
    for raw in ("0.3", "nan"):
        assert _default_target({"MG_RECOGNITION_THRESHOLD": raw}) == 0.78


def test_preflight_rejects_non_finite_metrics_and_thresholds():
    from mg_owner_preflight import _classify_preflight

    base = dict(
        max_score=0.90, median_height=0.40, median_offset=0.10, median_quality=0.85,
        dev_score=0.78, ready_score=0.82, min_face_height=0.24, max_center_offset=0.42, min_quality=0.55,
    )
    for key in ("max_score", "dev_score", "median_quality"):
        decision = _classify_preflight(**{**base, key: float("nan")})
        assert decision.status == "WAIT" and decision.exit_code == 1


def test_companion_face_state_rejects_nan_liveness():
    import companion_ipc

    companion_ipc.FaceState.set_recognized(float("nan"))
    try:
        ok, _reason = companion_ipc.FaceState.is_authorized()
        assert ok is False
    finally:
        companion_ipc.FaceState.clear()


def test_depth_liveness_returns_neutral_on_nan_output():
    import numpy as np
    from depth_liveness import DepthLivenessDetector

    detector = DepthLivenessDetector.__new__(DepthLivenessDetector)
    detector._input_name = "input"

    class _NaNSession:
        def run(self, *_a, **_k):
            return [np.full((1, 16, 16), np.nan, dtype=np.float32)]

    detector._session = _NaNSession()
    assert detector._predict_depth(np.zeros((64, 64, 3), dtype=np.uint8)) is None

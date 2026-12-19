"""Model loading contracts, exercised without a camera or installed weights."""
import hashlib
import os
import time
from types import SimpleNamespace

import numpy as np
import pytest

import face_engine as fe


def test_every_reload_checks_the_bytes_even_after_first_pin(tmp_path, monkeypatch):
    path = tmp_path / "w600k_r50.onnx"
    path.write_bytes(b"synthetic test model")
    expected = hashlib.sha256(path.read_bytes()).hexdigest()
    monkeypatch.setattr(fe, "_verify_model_digest", lambda _path, sha: sha == expected)
    with fe.verified_model_input(str(path)) as model:
        if os.name == "nt":
            assert os.path.samefile(path, model)
            with pytest.raises(PermissionError):
                path.write_bytes(b"different")
        else:
            assert model == path.read_bytes()
    path.write_bytes(b"replacement")
    with pytest.raises(RuntimeError, match="integrity"):
        with fe.verified_model_input(str(path)):
            pytest.fail("changed model reached inference")


def test_cannot_claim_ready_with_half_a_model_pack(tmp_path):
    path = tmp_path / "models" / "buffalo_l"
    path.mkdir(parents=True)
    (path / "det_10g.onnx").touch()
    with pytest.raises(FileNotFoundError):
        fe.BuffaloModels(str(tmp_path), ["CPUExecutionProvider"])


def test_shared_view_never_computes_multiple_identities():
    app = object.__new__(fe.BuffaloModels)
    calls = []
    app.models = {"recognition": SimpleNamespace(get=lambda image, face: calls.append(face))}
    for count in (0, 1, 2, 3):
        calls.clear()
        app.det_model = SimpleNamespace(detect=lambda *a, **k: (
            np.ones((count, 5)), np.ones((count, 5, 2))))
        faces = app.get(np.zeros((16, 16, 3), dtype=np.uint8))
        assert len(faces) == count
        assert len(calls) == int(count == 1)


def test_detector_requires_all_five_landmarks_for_a_single_face():
    app = object.__new__(fe.BuffaloModels)
    app.det_model = SimpleNamespace(detect=lambda *a, **k: (np.ones((1, 5)), None))
    app.models = {"recognition": SimpleNamespace(get=lambda *_: pytest.fail("invalid alignment"))}
    with pytest.raises(ValueError, match="landmarks"):
        app.get(np.zeros((16, 16, 3), dtype=np.uint8))


def test_memory_policy_does_not_change_threads_or_model_math(monkeypatch):
    import psutil
    for mib, expected in [(1600, False), (4000, True)]:
        monkeypatch.setattr(psutil, "virtual_memory", lambda: SimpleNamespace(available=mib << 20))
        assert fe._use_model_arena() is expected


def test_depth_release_preserves_replay_evidence_and_refuses_lost_depth(monkeypatch):
    import liveness_detector as ld
    detector = ld.LivenessDetector(model_dir="", defer_heavy_models=True)
    detector._depth_liveness = SimpleNamespace(available=True)
    detector._heavy_models_loaded = True
    detector._model_dir = "test"
    detector._attention = object()
    attention = detector._attention
    detector._replay_flagged_at = time.monotonic()
    flagged_at = detector._replay_flagged_at
    with detector._heavy_models_lock:
        assert not detector.release_idle_depth()
    assert detector.release_idle_depth() and detector._depth_liveness is None
    assert detector._replay_flagged_at == flagged_at and detector._attention is attention
    monkeypatch.setattr(ld, "DepthLivenessDetector", lambda *_: SimpleNamespace(available=False))
    with pytest.raises(RuntimeError, match="depth"):
        detector.prepare_idle_depth()
    assert detector._replay_flagged_at == flagged_at and detector._depth_liveness is None

"""Runner-level tests for continuous enrollment (no camera, no models)."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "daemon"))

import enroll_continuous as run  # noqa: E402
import enrollment_commit as ecm  # noqa: E402
import enrollment_coverage as ec  # noqa: E402

DIM = 512
NEUTRAL_KPS = np.array([[30, 40], [70, 40], [50, 58], [34, 80], [66, 80]], dtype=np.float32)


@pytest.mark.parametrize("delay,expected", [(1, True), (60, False), (61, False)])
def test_review_must_finish_before_deadline(delay, expected):
    import threading
    times = iter([0, 0, delay])
    approved = threading.Event()
    approved.set()
    assert run._await_review(approved, threading.Event(), now=lambda: next(times)) is expected


def fake_protect(data, description):
    return b"ENC:" + data


def fake_is_protected(data):
    return data.startswith(b"ENC:")


def good_face(emb=None, bbox=(200, 120, 440, 400), kps=NEUTRAL_KPS, det=0.9):
    if emb is None:
        emb = ec._unit(np.random.default_rng(1).standard_normal(DIM)).astype(np.float32)
    return SimpleNamespace(bbox=np.array(bbox, dtype=np.float32), kps=kps.copy(), det_score=det,
                           normed_embedding=emb)


def make_analyzer(faces, *, quality=0.8, height=0.30, live=0.9, enhance=None):
    calls = {"live": 0}

    def liveness(frame, face):
        calls["live"] += 1
        return live

    an = run.Analyzer(
        detect=lambda frame: faces,
        measure_quality=lambda frame, face: SimpleNamespace(score=quality, height_frac=height,
                                                            illumination_mean=120.0),
        liveness_score=liveness,
        enhance=enhance or (lambda f: f),
        config=ec.CoverageConfig(),
    )
    return an, calls


FRAME = lambda: np.full((480, 640, 3), 90, dtype=np.uint8)  # noqa: E731


# ---- framing ------------------------------------------------------------------


@pytest.mark.parametrize(
    "h,dx,dy,expected",
    [(0.30, 0.0, 0.0, ""), (0.20, 0.0, 0.0, "move_closer"), (0.80, 0.0, 0.0, "move_back"),
     (0.30, 0.5, 0.0, "center"), (0.30, 0.0, 0.5, "center")],
)
def test_framing_problem(h, dx, dy, expected):
    assert run.framing_problem(h, dx, dy) == expected


# ---- Analyzer ---------------------------------------------------------------


def test_no_face_and_multiple_faces_skip_liveness():
    for faces, count in (([], 0), ([good_face(), good_face()], 2)):
        an, calls = make_analyzer(faces)
        obs = an.observe(FRAME(), 1.0, 1)
        assert obs.face_count == count and obs.embedding is None
        assert calls["live"] == 0


def test_good_face_produces_full_observation_with_copied_embedding():
    face = good_face()
    original = face.normed_embedding.copy()
    an, calls = make_analyzer([face])
    obs = an.observe(FRAME(), 2.0, 7)
    assert obs.face_count == 1 and obs.frame_id == 7 and obs.live_score == 0.9
    assert obs.framing == "" and calls["live"] == 1
    assert abs(obs.yaw) < 0.01
    np.testing.assert_allclose(obs.embedding, original)
    # the detector's own buffer was zeroed, our copy survives
    assert float(np.abs(face.normed_embedding).sum()) == 0.0
    assert float(np.abs(obs.embedding).sum()) > 0.0
    ec._zero(obs.embedding)


@pytest.mark.parametrize("box,advice", [
    ((-1, 140, 432, 360), "shift_left"),
    ((208, 140, 641, 360), "shift_right"),
    ((170, -3, 460, 320), "shift_down"),
    ((170, 160, 460, 481), "shift_up"),
    ((-10, 10, 651, 380), "move_back"),
])
def test_edge_crop_guides_in_mirrored_preview_before_embedding(box, advice):
    an, calls = make_analyzer([good_face(bbox=box)])
    an.embed = lambda *_: pytest.fail("clipped image reached the recognizer")
    obs = an.observe(FRAME(), 1.0, 1)
    assert obs.framing == advice and obs.face_box is not None
    assert calls["live"] == 0


def test_landmark_loss_gives_pose_or_light_guidance_not_a_spurious_focus_error():
    face = good_face()
    face.kps = None
    an, _ = make_analyzer([face])
    collector = ec.CoverageCollector()
    assert collector.feed(an.observe(FRAME(), 1.0, 1)).reason == "pose"
    an.measure_quality = lambda *_: SimpleNamespace(height_frac=.4, score=.1, illumination_mean=40)
    assert collector.feed(an.observe(FRAME(), 1.1, 2)).reason == "too_dark"


def test_bad_framing_or_quality_skips_liveness():
    an, calls = make_analyzer([good_face()], height=0.15)
    assert an.observe(FRAME(), 1.0, 1).framing == "move_closer"
    an, calls2 = make_analyzer([good_face()], quality=0.2)
    obs = an.observe(FRAME(), 1.0, 1)
    assert obs.live_score is None
    assert calls["live"] == 0 and calls2["live"] == 0


@pytest.mark.parametrize("height,quality,det,kps", [
    (0.15, 0.8, 0.9, NEUTRAL_KPS),
    (0.30, 0.2, 0.9, NEUTRAL_KPS),
    (0.30, 0.8, 0.1, NEUTRAL_KPS),
    (0.30, 0.8, 0.9, None),
])
def test_unsuitable_frame_does_not_run_recognition(height, quality, det, kps):
    face = good_face(det=det)
    face.kps = kps
    an, calls = make_analyzer([face], height=height, quality=quality)
    an.embed = lambda *_: pytest.fail("Recognition ran on a rejected frame")
    obs = an.observe(FRAME(), 1.0, 1)
    assert obs.embedding is None
    assert calls["live"] == 0


def test_detector_only_face_is_described_after_quality_gate():
    face = good_face()
    raw = face.normed_embedding.copy() * 2
    expected = face.normed_embedding.copy()
    del face.normed_embedding
    an, calls = make_analyzer([face])

    def describe(frame, candidate):
        assert candidate is face
        assert calls["live"] == 1
        candidate.embedding = raw
        candidate.normed_embedding = raw / np.linalg.norm(raw)
        return raw

    an.embed = describe
    obs = an.observe(FRAME(), 1.0, 1)
    np.testing.assert_allclose(obs.embedding, expected)
    assert not raw.any() and not face.normed_embedding.any()
    assert calls["live"] == 1
    run.release_observation(obs)


def test_enrollment_liveness_uses_original_and_rejects_before_embedding():
    an, _ = make_analyzer([good_face()])
    raw = FRAME()
    an.enhance = lambda frame: frame.copy()
    seen = []
    an.liveness_score = lambda frame, face: seen.append(frame is raw) or .81
    an.embed = lambda *_: pytest.fail("Rejected sample reached recognition")
    assert an.observe(raw, 1., 1).embedding is None
    assert seen == [True]


@pytest.mark.parametrize("box", [(1, 2, 3), (0, 0, float("nan"), 10), (-300, 0, -1, 100)])
def test_bad_region_skips_analysis_and_preview_marker(box):
    an, calls = make_analyzer([good_face(bbox=box)])
    obs = an.observe(FRAME(), 1.0, 1)
    assert obs.face_box is None and obs.embedding is None and calls["live"] == 0
    assert obs.framing == "center"


def test_missing_landmarks_means_no_embedding_and_no_liveness():
    face = good_face()
    face.kps = None
    an, calls = make_analyzer([face])
    obs = an.observe(FRAME(), 1.0, 1)
    assert obs.embedding is None and calls["live"] == 0


def test_enhanced_copy_is_zeroed():
    made = []

    def enhance(f):
        c = f.copy()
        made.append(c)
        return c

    an, _ = make_analyzer([good_face()], enhance=enhance)
    obs = an.observe(FRAME(), 1.0, 1)
    assert int(made[0].sum()) == 0
    ec._zero(obs.embedding)


# ---- session loop ---------------------------------------------------------------


class FakeCap:
    def __init__(self, ok=True, frames=None):
        self.ok = ok
        self.issued = []
        self.reads = 0

    def read(self):
        self.reads += 1
        if not self.ok:
            return False, None
        f = np.full((48, 64, 3), 77, dtype=np.uint8)
        f[0, 0, :2] = (self.reads % 256, (self.reads // 256) % 256)
        self.issued.append(f)
        return True, f


class ScriptedAnalyzer:
    """Steers a synthetic user toward whatever bucket the collector asks for."""

    POSE = {
        "center": (0.0, 0.0), "left_mild": (-0.22, 0.0), "left_wide": (-0.5, 0.0),
        "right_mild": (0.22, 0.0), "right_wide": (0.5, 0.0), "up": (0.0, -0.3),
        "down": (0.0, 0.3), "up_left": (-0.3, -0.3), "up_right": (0.3, -0.3),
    }

    def __init__(self, collector, seed=5):
        self.collector = collector
        self.rng = np.random.default_rng(seed)
        self.base = ec._unit(self.rng.standard_normal(DIM))
        self.n = 0
        self.pose = (0.0, 0.0)

    def observe(self, raw, t, frame_id):
        self.n += 1
        target = self.collector.next_target()
        if self.n % 3 == 1 and target:
            yaw, pitch = self.POSE.get(target, (0.0, 0.0))
            self.pose = (yaw + float(self.rng.uniform(-0.01, 0.01)), pitch)
        spread = 0.3 if self.collector.state == ec.CALIBRATING else 0.8
        emb = ec._unit(self.base + spread * ec._unit(self.rng.standard_normal(DIM))).astype(np.float32)
        return ec.Observation(t=t, frame_id=frame_id, face_count=1, yaw=self.pose[0], pitch=self.pose[1],
                              det_score=0.9, quality=0.8, height_frac=0.3, illumination=120.0,
                              live_score=0.9, embedding=emb)


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += max(s, 0.1)      # one camera frame ~ 100 ms of simulated time


@pytest.mark.parametrize("frozen", [True, False])
def test_check_compares_the_same_fresh_views_and_never_trains(frozen):
    collector = ec.CoverageCollector()
    clock = Clock()
    stop = SimpleNamespace(is_set=lambda: False, wait=clock.sleep)
    cap = FakeCap()
    def read():
        ok, raw = cap.read()
        raw[0, 0, 0] = 0 if frozen else cap.reads
        return ok, raw
    analyzer = ScriptedAnalyzer(collector)
    notes = []
    result = run.compare_fresh_views(SimpleNamespace(read=read), analyzer, collector,
                                     analyzer.base[None, :], -analyzer.base[None, :],
                                     stop, lambda reason, n: notes.append((reason, n)), now=clock, seconds=5)
    assert not collector.samples and all(not f.any() for f in cap.issued)
    assert notes == ([("", 1), ("duplicate_frame", 1)] if frozen else [("", i) for i in range(1, 6)])
    assert ("No accuracy result" if frozen else "Previous: -") in result


def test_fresh_check_cannot_score_a_frame_used_for_training():
    collector, clock = ec.CoverageCollector(), Clock()
    stop = SimpleNamespace(is_set=lambda: False, wait=clock.sleep)
    notices = []
    result = run.compare_fresh_views(
        SimpleNamespace(read=lambda: (True, FRAME())), None, collector, None, None,
        stop, lambda reason, n: notices.append((reason, n)), now=clock, seconds=4,
        seen_frames={run.zlib.crc32(memoryview(FRAME()))})
    assert notices == [("duplicate_frame", 0)] and "No accuracy result" in result


def test_check_explains_waiting_and_drops_late_frame():
    collector = ec.CoverageCollector()
    cap, clock = FakeCap(), Clock()
    stop = SimpleNamespace(is_set=lambda: False, wait=clock.sleep)
    notes = []

    def observe(raw, t, frame_id):
        if cap.reads == 1:
            return ec.Observation(t=t, frame_id=frame_id, face_count=0)
        clock.t = 30.
        return ec.Observation(t=t, frame_id=frame_id, face_count=2)

    run.compare_fresh_views(cap, SimpleNamespace(observe=observe), collector, None, None,
                            stop, lambda reason, n: notes.append((reason, n)), now=clock)
    assert notes == [("no_face", 0)]
    assert all(not f.any() for f in cap.issued)


def test_expiry_during_analysis_cannot_feed_collector():
    c, cap, clock = ec.CoverageCollector(), FakeCap(), Clock()
    def observe(raw, t, frame_id):
        clock.t = 5.
        return ec.Observation(t=t, frame_id=frame_id, face_count=0)
    outcome, _, feedback = session(cap, SimpleNamespace(observe=observe), c, clock=clock, deadline=5.)
    assert outcome.reason == "deadline" and not feedback and c.state == ec.CANCELLED
    assert not cap.issued[0].any()


def test_discard_review_does_not_write(tmp_path):
    c = ec.CoverageCollector()
    session(FakeCap(), ScriptedAnalyzer(c), c)
    result = run.finish(c, dry_run=False, gallery_path=tmp_path / "gallery.npy", review=lambda _: False,
                        commit=lambda *_a, **_k: pytest.fail("discard must not reach the writer"))
    assert not result.ok and not list(tmp_path.iterdir())


def session(cap, analyzer, collector, **kw):
    clock = kw.pop("clock", Clock())
    previews, feedbacks = [], []
    outcome = run.run_session(
        cap, analyzer, collector,
        emit_preview=lambda a: previews.append(a.copy()), emit_feedback=feedbacks.append,
        should_stop=kw.pop("should_stop", lambda: False), now=clock, sleep=clock.sleep,
        make_preview=kw.pop("make_preview", None), **kw,
    )
    return outcome, previews, feedbacks


def test_session_completes_and_finish_commits(tmp_path):
    collector = ec.CoverageCollector()
    cap = FakeCap()
    outcome, _, feedbacks = session(cap, ScriptedAnalyzer(collector), collector)
    assert outcome.reason == "complete" and collector.state == ec.COMPLETE
    assert feedbacks[-1].progress == 1.0
    assert all(int(f.sum()) == 0 for f in cap.issued)         # every raw frame zeroed

    gallery, meta = tmp_path / "g.npy", tmp_path / "m.json"
    res = run.finish(
        collector, dry_run=False, gallery_path=gallery, meta_path=meta,
        commit=lambda r, c, **kw: ecm.commit_result(r, c, protect=fake_protect,
                                                    is_protected=fake_is_protected, **kw),
    )
    assert res.ok and 50 <= res.selected <= 60
    assert gallery.exists() and meta.exists()
    assert collector.samples == []                           # discarded after commit


def test_guided_scan_finishes_with_ordered_real_life_angles():
    collector = ec.CoverageCollector(ec.CoverageConfig.guided_webcam())
    outcome, _, feedback = session(FakeCap(), ScriptedAnalyzer(collector), collector)
    result = collector.finalize()
    assert outcome.reason == "complete" and result.ok
    assert len(result.selected) == 24
    stages = list(dict.fromkeys(f.target for f in feedback if f.target))
    assert stages[:5] == ["center", "left_mild", "right_mild", "up", "down"]
    assert all(result.bucket_counts[name] >= 4 for name in stages[:5])
    assert collector.config.liveness_threshold == ec.CoverageConfig().liveness_threshold


def test_camera_that_opens_without_frames_falls_back(monkeypatch):
    import cv2
    import threading

    first, second = FakeCap(ok=False), FakeCap()
    for cap in (first, second):
        cap.isOpened = lambda: True
        cap.released = False
        cap.release = lambda cap=cap: setattr(cap, "released", True)
    monkeypatch.setattr(run, "configure_capture", lambda *_a, **_kw: None)
    monkeypatch.setattr(cv2, "VideoCapture", lambda _, backend: first if backend == cv2.CAP_DSHOW else second)
    assert run.open_enrollment_camera(cv2, 0, threading.Event()) is second
    assert first.released and not second.released and first.reads == 5


def test_identical_camera_frames_never_advance_enrollment():
    c = ec.CoverageCollector(ec.CoverageConfig.guided_webcam())
    cap = SimpleNamespace(read=lambda: (True, FRAME()))
    outcome, _, feedback = session(cap, ScriptedAnalyzer(c), c)
    assert outcome.reason == "camera"
    assert any(f.reason == "duplicate_frame" for f in feedback)
    assert not c.samples


def test_repeating_two_frames_cannot_calibrate_a_profile():
    from itertools import cycle
    c = ec.CoverageCollector(ec.CoverageConfig.guided_webcam())
    images = cycle((FRAME(), FRAME() + 1))
    cap = SimpleNamespace(read=lambda: (True, next(images).copy()))
    outcome, _, feedback = session(cap, ScriptedAnalyzer(c), c)
    assert outcome.reason == "camera" and not c.samples
    assert any(f.reason == "duplicate_frame" for f in feedback)


def test_dry_run_validates_but_writes_nothing(tmp_path):
    collector = ec.CoverageCollector()
    session(FakeCap(), ScriptedAnalyzer(collector), collector)

    def boom(*a, **k):
        raise AssertionError("must not commit on a dry run")

    res = run.finish(collector, dry_run=True, gallery_path=tmp_path / "g", meta_path=tmp_path / "m",
                     commit=boom)
    assert res.ok and "nothing was saved" in res.message.lower()
    assert not (tmp_path / "g").exists()


def test_incomplete_coverage_never_reaches_commit(tmp_path):
    collector = ec.CoverageCollector()          # still calibrating, nothing collected

    def boom(*a, **k):
        raise AssertionError("commit must not run")

    res = run.finish(collector, dry_run=False, gallery_path=tmp_path / "g", meta_path=tmp_path / "m",
                     commit=boom)
    assert not res.ok and "Nothing was saved" in res.message
    assert not (tmp_path / "g").exists()


def test_commit_failure_is_reported_honestly(tmp_path):
    collector = ec.CoverageCollector()
    session(FakeCap(), ScriptedAnalyzer(collector), collector)
    bad = lambda r, c, **kw: ecm.CommitOutcome(False, "write_failed:disk", rolled_back=False)  # noqa: E731
    res = run.finish(collector, dry_run=False, gallery_path=tmp_path / "g", meta_path=tmp_path / "m",
                     commit=bad)
    assert not res.ok and "write_failed:disk" in res.message and "Restoring" in res.message


def test_cancel_stops_and_zeroes_without_writing():
    collector = ec.CoverageCollector()
    analyzer = ScriptedAnalyzer(collector)
    cap = FakeCap()
    calls = {"n": 0}

    def should_stop():
        calls["n"] += 1
        return calls["n"] > 20

    outcome, _, _ = session(cap, analyzer, collector, should_stop=should_stop)
    assert outcome.reason == "cancelled"
    assert collector.state == ec.CANCELLED and collector.samples == []
    assert collector.finalize().ok is False


def test_deadline_aborts():
    collector = ec.CoverageCollector()
    clock = Clock()
    outcome, _, _ = session(FakeCap(), ScriptedAnalyzer(collector), collector, clock=clock, deadline=2.0)
    assert outcome.reason == "deadline" and collector.state == ec.CANCELLED


def test_camera_failure_backs_off_and_gives_up():
    collector = ec.CoverageCollector()
    clock = Clock()
    sleeps = []
    cap = FakeCap(ok=False)
    outcome = run.run_session(
        cap, ScriptedAnalyzer(collector), collector,
        emit_preview=lambda a: None, emit_feedback=lambda f: None, should_stop=lambda: False,
        now=clock, sleep=lambda s: sleeps.append(s),
    )
    assert outcome.reason == "camera"
    assert cap.reads == run.MAX_CAMERA_FAILURES
    assert len(sleeps) == run.MAX_CAMERA_FAILURES - 1 and min(sleeps) >= 0.05   # no busy loop


def test_camera_recovers_after_transient_failures():
    collector = ec.CoverageCollector()

    class Flaky(FakeCap):
        def read(self):
            self.reads += 1
            if self.reads % 7 == 0:
                return False, None
            return super().read()

    cap = Flaky()
    outcome, _, _ = session(cap, ScriptedAnalyzer(collector), collector)
    assert outcome.reason == "complete"


def test_preview_is_emitted_before_feedback_and_made_by_callback():
    collector = ec.CoverageCollector()
    order = []
    clock = Clock()
    run.run_session(
        FakeCap(), ScriptedAnalyzer(collector), collector,
        emit_preview=lambda a: order.append("p"), emit_feedback=lambda f: order.append("f"),
        should_stop=lambda: len(order) >= 6, now=clock, sleep=clock.sleep,
        make_preview=lambda raw: raw.copy(),
    )
    assert order[:4] == ["p", "f", "p", "f"]


def test_session_zeroes_observation_embeddings():
    collector = ec.CoverageCollector()
    made = []

    class Spy(ScriptedAnalyzer):
        def observe(self, raw, t, frame_id):
            obs = super().observe(raw, t, frame_id)
            made.append(obs.embedding)
            return obs

    session(FakeCap(), Spy(collector), collector, should_stop=lambda: len(made) >= 15)
    assert made and all(float(np.abs(e).sum()) == 0.0 for e in made)


def test_finish_refuses_to_replace_a_different_persons_gallery(tmp_path, monkeypatch):
    import io

    import enrollment_gate as gate

    monkeypatch.setattr(gate, "_default_unprotect", lambda b: b)     # stand-in for DPAPI
    collector = ec.CoverageCollector()
    session(FakeCap(), ScriptedAnalyzer(collector), collector)
    gallery, meta = tmp_path / "g.npy", tmp_path / "m.json"
    other = np.random.default_rng(777).standard_normal((6, DIM)).astype(np.float32)
    other /= np.linalg.norm(other, axis=1, keepdims=True)
    buf = io.BytesIO()
    np.save(buf, other, allow_pickle=False)
    gallery.write_bytes(buf.getvalue())
    before = gallery.read_bytes()

    res = run.finish(collector, dry_run=False, gallery_path=gallery, meta_path=meta)
    assert not res.ok and "did not match" in res.message
    assert gallery.read_bytes() == before
    assert gate.read_result(tmp_path)["outcome"] == "rejected_different_person"


def test_finish_rechecks_identity_after_waiting_for_commit_lock(tmp_path, monkeypatch):
    import io

    import enrollment_gate as gate

    monkeypatch.setattr(gate, "_default_unprotect", lambda b: b)
    gallery, meta = tmp_path / "g.npy", tmp_path / "m.json"

    seed = ec.CoverageCollector()
    session(FakeCap(), ScriptedAnalyzer(seed), seed)
    seed_result = seed.finalize()
    seed_embeddings = seed_result.embeddings()
    try:
        with gallery.open("wb") as stream:
            np.save(stream, seed_embeddings, allow_pickle=False)
    finally:
        seed_embeddings.fill(0)
        seed.discard()

    stranger = np.random.default_rng(777).standard_normal((6, DIM)).astype(np.float32)
    stranger /= np.linalg.norm(stranger, axis=1, keepdims=True)
    buf = io.BytesIO()
    np.save(buf, stranger, allow_pickle=False)
    stranger_gallery = buf.getvalue()
    stranger.fill(0)

    collector = ec.CoverageCollector()
    session(FakeCap(), ScriptedAnalyzer(collector), collector)

    def concurrent_enrollment_wins(result, config, **kwargs):
        # Simulate another writer completing after the earlier preflight check
        # but before this writer acquires the shared commit lock.
        gallery.write_bytes(stranger_gallery)
        return ecm.commit_result(
            result, config, protect=fake_protect,
            is_protected=fake_is_protected, **kwargs,
        )

    res = run.finish(
        collector, dry_run=False, gallery_path=gallery, meta_path=meta,
        commit=concurrent_enrollment_wins,
    )

    assert not res.ok and "did not match" in res.message
    assert gallery.read_bytes() == stranger_gallery
    assert gate.read_result(tmp_path)["outcome"] == "rejected_different_person"


def test_cancelled_reset_stops_before_models_or_camera(tmp_path, monkeypatch):
    import enrollment_gate as gate
    gallery = tmp_path / "embeddings_v2.npy"
    gallery.write_bytes(b"unreadable existing gallery")
    monkeypatch.setenv(gate.CONTINUITY_ENV, "0")
    monkeypatch.setattr(gate, "authorize_reset_once", lambda: False)
    monkeypatch.setattr(run, "_build_analyzer", lambda *_: pytest.fail("scan started after cancellation"))
    assert run.main(["--gallery", str(gallery)]) == 1
    assert gate.read_result(tmp_path)["outcome"] == "reset_not_authorized"
    assert gallery.read_bytes() == b"unreadable existing gallery"


def test_self_test_exercises_pipeline_without_camera_or_ui_loop(monkeypatch):
    seen = {"detect": 0, "liveness": 0, "closed": 0}

    def fake_build_analyzer(config):
        assert config.liveness_threshold == 0.82

        class FakeLiveness:
            def score_fast(self, frame, face):
                seen["liveness"] += 1
                assert frame.shape == (480, 640, 3)
                assert getattr(face, "bbox", None) is not None
                return 0.91

            def close(self):
                seen["closed"] += 1

        liveness = FakeLiveness()
        analyzer = run.Analyzer(
            detect=lambda frame: seen.__setitem__("detect", seen["detect"] + 1) or [],
            measure_quality=lambda *_a: None,
            liveness_score=liveness.score_fast,
            enhance=lambda f: f,
            config=config,
            embed=lambda frame, face: np.ones(DIM, dtype=np.float32),
        )
        return analyzer, liveness

    import cv2
    import import_speedups

    # The fake analyzer never loads face_engine; undo stubs on exit so later tests stay isolated.
    stubbed = import_speedups.skip_unused_insightface_modules()
    try:
        monkeypatch.setattr(cv2, "VideoCapture", lambda *a, **k: pytest.fail("camera opened in --self-test"))
        monkeypatch.setattr(run, "_load_window", lambda: object)
        monkeypatch.setattr(run, "_build_analyzer", fake_build_analyzer)

        assert run.main(["--self-test"]) == 0
        assert seen == {"detect": 1, "liveness": 1, "closed": 1}
    finally:
        for name in stubbed:
            sys.modules.pop(name, None)


def test_build_analyzer_fails_closed_when_model_verification_fails(monkeypatch):
    import face_engine

    monkeypatch.setattr(face_engine, "_verify_model_pack_tofu", lambda *a, **k: False)
    with pytest.raises(RuntimeError, match="integrity check failed"):
        run._build_analyzer(ec.CoverageConfig())


def test_build_analyzer_requires_models_for_both_packs(monkeypatch):
    import face_engine

    calls = []

    def spy_verify(directory, **kwargs):
        calls.append((directory, kwargs))
        return len(calls) < 2  # pass first, fail second

    monkeypatch.setattr(face_engine, "_verify_model_pack_tofu", spy_verify)
    with pytest.raises(RuntimeError, match="Auxiliary model pack integrity check failed"):
        run._build_analyzer(ec.CoverageConfig())

    assert len(calls) == 2
    assert all(kw.get("require_models") is True for _, kw in calls)


def test_enrollment_worker_hides_raw_exception_text_and_preserves_saved_status(monkeypatch, tmp_path):
    class _Signal:
        def __init__(self):
            self.handlers = []

        def connect(self, fn):
            self.handlers.append(fn)

        def emit(self, *args):
            for fn in self.handlers:
                fn(*args)

    class _Label:
        def setText(self, _text):
            pass

    def _run_case(*, fail_after_commit):
        import threading

        emitted = []
        recorded = []
        finished = threading.Event()

        class _FakeWindow:
            def __init__(self):
                self.cancel_requested = _Signal()
                self.save_requested = _Signal()
                self.feedback_signal = _Signal()
                self.check_signal = _Signal()
                self.review_signal = _Signal()
                self.preview_signal = _Signal()
                self.result_signal = _Signal()
                self.result_signal.connect(lambda ok, msg: (emitted.append((ok, msg)), finished.set()))
                self.title = _Label()
                self.hint = _Label()

            def set_loading(self, _flag):
                pass

            def show(self):
                pass

        class _FakeApp:
            def exec(self):
                finished.wait(timeout=5.0)
                return 0

        import enrollment_gate as gate
        monkeypatch.setattr(gate, "prepare_enrollment", lambda *_a, **_k: True)
        monkeypatch.setattr(gate, "write_result", lambda *_a, **_k: None)
        monkeypatch.setattr(run, "_record_failure", lambda path: recorded.append(path))
        monkeypatch.setattr(run, "_load_window", lambda: _FakeWindow)
        import PyQt6.QtWidgets as qtw
        monkeypatch.setattr(qtw.QApplication, "instance", staticmethod(lambda: _FakeApp()))

        if not fail_after_commit:
            def _boom(_cfg):
                raise RuntimeError(r"C:\Users\secret_user\embeddings.npy denied")
            monkeypatch.setattr(run, "_build_analyzer", _boom)
        else:
            monkeypatch.setattr(run, "_build_analyzer", lambda _cfg: (object(), None))
            import virtual_camera_detector as vcd
            monkeypatch.setattr(vcd, "is_virtual_camera", lambda _idx: False)
            monkeypatch.setattr(run, "open_enrollment_camera", lambda *_a, **_k: SimpleNamespace(release=lambda: None))
            monkeypatch.setattr(run, "run_session", lambda *_a, **_k: SimpleNamespace(reason="complete"))
            monkeypatch.setattr(run, "finish", lambda *_a, **_k: SimpleNamespace(ok=True, selected=3, message="Saved"))
            def _prune_boom(_paths):
                raise OSError(r"C:\Users\secret_user\bak locked")
            monkeypatch.setattr(gate, "prune_backups", _prune_boom)

        gallery = tmp_path / ("after" if fail_after_commit else "before") / "embeddings_v2.npy"
        gallery.parent.mkdir(parents=True, exist_ok=True)
        meta = gallery.with_name("meta.json")
        run.main(["--gallery", str(gallery), "--meta", str(meta)])
        return emitted, recorded

    emitted_fail, recorded_fail = _run_case(fail_after_commit=False)
    assert len(emitted_fail) == 1
    assert emitted_fail[0] == (False, "Enrollment failed (RuntimeError). Nothing was saved.")
    assert "secret_user" not in emitted_fail[0][1]
    assert len(recorded_fail) == 1

    emitted_saved, recorded_saved = _run_case(fail_after_commit=True)
    assert len(emitted_saved) == 1
    assert emitted_saved[0] == (True, "Enrollment saved, but post-save cleanup failed (OSError).")
    assert "secret_user" not in emitted_saved[0][1]
    assert recorded_saved == []


# ---- what the person is told ----------------------------------------------


def test_liveness_rejection_is_reported_as_liveness_not_focus():
    an, _ = make_analyzer([good_face()], live=0.5)
    collector = ec.CoverageCollector(ec.CoverageConfig.guided_webcam())
    assert collector.feed(an.observe(FRAME(), 1.0, 1)).reason == "liveness"


def scanned_collector():
    collector = ec.CoverageCollector()
    session(FakeCap(), ScriptedAnalyzer(collector), collector)
    return collector


def test_save_refused_before_writing_does_not_claim_a_restore_failed(tmp_path):
    def no_dpapi(data, description):
        raise RuntimeError("no dpapi")

    res = run.finish(
        scanned_collector(), dry_run=False, gallery_path=tmp_path / "g.npy", meta_path=tmp_path / "m.json",
        commit=lambda r, c, **kw: ecm.commit_result(r, c, protect=no_dpapi,
                                                    is_protected=fake_is_protected, **kw),
    )
    assert not res.ok and "encryption_failed" in res.message
    assert "Restoring" not in res.message


@pytest.mark.parametrize("failure", ["scan", "save"])
def test_failed_attempt_replaces_the_previous_saved_result(tmp_path, failure):
    import enrollment_gate as gate

    (tmp_path / "g.npy").write_bytes(b"previous profile")
    gate.write_result(tmp_path, "ok", "24 templates")
    collector = ec.CoverageCollector() if failure == "scan" else scanned_collector()
    res = run.finish(
        collector, dry_run=False, gallery_path=tmp_path / "g.npy", meta_path=tmp_path / "m.json",
        commit=lambda r, c, **kw: ecm.CommitOutcome(False, "write_failed:disk", rolled_back=True),
    )
    assert not res.ok
    assert gate.read_result(tmp_path)["outcome"] == "failed"


def test_first_time_failure_does_not_claim_a_profile_was_kept(tmp_path):
    import enrollment_gate as gate

    gate.write_result(tmp_path, "ok", "24 templates")          # stale: that profile is gone
    res = run.finish(ec.CoverageCollector(), dry_run=False, gallery_path=tmp_path / "g.npy",
                     meta_path=tmp_path / "m.json")
    assert not res.ok
    assert gate.read_result(tmp_path) is None


def test_dry_run_leaves_the_previous_result_alone(tmp_path):
    import enrollment_gate as gate

    gate.write_result(tmp_path, "ok", "24 templates")
    run.finish(ec.CoverageCollector(), dry_run=True, gallery_path=tmp_path / "g.npy",
               meta_path=tmp_path / "m.json")
    assert gate.read_result(tmp_path)["outcome"] == "ok"


@pytest.mark.parametrize("failure", ["no_camera", "camera", "deadline", "virtual"])
def test_capture_failure_replaces_the_previous_saved_result(tmp_path, monkeypatch, failure):
    import threading
    import enrollment_gate as gate

    finished = threading.Event()
    signal = SimpleNamespace(emit=lambda *_: None, connect=lambda *_: None)
    label = SimpleNamespace(setText=lambda *_: None)
    window = SimpleNamespace(
        set_loading=lambda *_: None, show=lambda: None, title=label, hint=label,
        cancel_requested=signal, save_requested=signal, preview_signal=signal, feedback_signal=signal,
        result_signal=SimpleNamespace(emit=lambda *_: finished.set()))
    app = SimpleNamespace(exec=lambda: finished.wait(10))
    monkeypatch.setitem(sys.modules, "PyQt6.QtWidgets",
                        SimpleNamespace(QApplication=SimpleNamespace(instance=lambda: app)))
    monkeypatch.setattr(run, "_load_window", lambda: lambda: window)
    monkeypatch.setattr(run, "_build_analyzer", lambda config: (None, None))
    cap = None if failure == "no_camera" else SimpleNamespace(release=lambda: None)
    monkeypatch.setattr(run, "open_enrollment_camera", lambda *_: cap)
    monkeypatch.setattr(run, "run_session", lambda *_a, **_kw: run.SessionOutcome(failure))
    # Never query the machine's real cameras from a test.
    monkeypatch.setattr("virtual_camera_detector.is_virtual_camera", lambda _index: failure == "virtual")
    (tmp_path / "g.npy").write_bytes(b"previous profile")
    gate.write_result(tmp_path, "ok", "24 templates")

    run.main(["--gallery", str(tmp_path / "g.npy"), "--meta", str(tmp_path / "m.json")])

    assert finished.is_set()
    assert gate.read_result(tmp_path)["outcome"] == "failed"

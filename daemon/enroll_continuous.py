"""MajestyGuard continuous, hands-free coverage enrollment.

    python daemon/enroll_continuous.py            # real run, writes the gallery
    python daemon/enroll_continuous.py --dry-run  # whole flow, writes nothing

One circular camera guide. Move your head slowly toward the dot; the ring fills
as distinct, high-quality views are collected. Nothing is written until the
coverage, liveness, quality and diversity checks all pass; the previous gallery
is backed up first and restored if the write fails. No images or video are
saved: only embeddings and scalar pose numbers, protected with DPAPI.

This is RGB-webcam enrollment. It is not Face ID / TrueDepth and makes no
depth-sensor claim.
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import threading
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import numpy as np

from camera_io import configure_capture, read_bgr_frame, release_capture
from face_quality import visible_face_box

sys.path.insert(0, os.path.dirname(__file__))
from enrollment_commit import commit_result  # noqa: E402
from enrollment_coverage import (  # noqa: E402
    COMPLETE, CoverageCollector, CoverageConfig, Feedback, Observation, pose_from_5pt,
)

OUT_DIR = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "MajestyGuard"
OUT_FILE = OUT_DIR / "embeddings_v2.npy"
OUT_META_FILE = OUT_DIR / "embeddings_v2_meta.json"
log = logging.getLogger("majestyguard.enrollment")

MIN_FACE_HEIGHT = 0.28   # same enrollment framing floor as the guided flow
MAX_FACE_HEIGHT = 0.68
MAX_CENTER_OFFSET = 0.34
MAX_CAMERA_FAILURES = 100  # ~5 s of consecutive failed reads
DEFAULT_SESSION_SECONDS = 240
REVIEW_SECONDS = 60


def _max_seconds_from_env() -> float:
    try:
        value = float(os.environ.get("MG_MAX_SECONDS", "0") or 0)
    except ValueError:
        return 0.0
    return value if value > 0 else 0.0


# --------------------------------------------------------------------------
# One frame -> Observation
# --------------------------------------------------------------------------


def framing_problem(height_frac: float, center_dx: float, center_dy: float) -> str:
    if height_frac < MIN_FACE_HEIGHT:
        return "move_closer"
    if height_frac > MAX_FACE_HEIGHT:
        return "move_back"
    if center_dx > MAX_CENTER_OFFSET or center_dy > MAX_CENTER_OFFSET:
        return "center"
    return ""


def _framing_cue(box, w, h, height_frac):
    # The detector works on unmirrored pixels; the user sees the opposite x axis.
    x1, y1, x2, y2 = box
    dx, dy = (x1 + x2 - w) / w, (y1 + y2 - h) / h
    cue = framing_problem(height_frac, abs(dx), abs(dy))
    if (x1 <= 0 and x2 >= w) or (y1 <= 0 and y2 >= h) or cue == "move_back":
        return "move_back"
    if x1 <= 0 or x2 >= w:
        return "shift_left" if x1 <= 0 else "shift_right"
    if y1 <= 0 or y2 >= h:
        return "shift_down" if y1 <= 0 else "shift_up"
    if cue != "center":
        return cue
    if abs(dx) >= abs(dy):
        return "shift_left" if dx < 0 else "shift_right"
    return "shift_down" if dy < 0 else "shift_up"


@dataclass
class Analyzer:
    """Wraps the detector, quality metric and liveness model behind one call."""

    detect: Callable[[np.ndarray], list]            # frame -> faces
    measure_quality: Callable[[np.ndarray, Any], Any]
    liveness_score: Callable[[np.ndarray, Any], float]
    enhance: Callable[[np.ndarray], np.ndarray]
    config: CoverageConfig
    embed: Callable[[np.ndarray, Any], Any] | None = None

    def observe(self, raw_frame: np.ndarray, t: float, frame_id: int) -> Observation:
        frame = self.enhance(raw_frame)
        faces: list = []
        emb = None
        raw_embedding = None
        try:
            faces = self.detect(frame)
            if len(faces) != 1:
                return Observation(t=t, frame_id=frame_id, face_count=len(faces))
            face = faces[0]
            h, w = frame.shape[:2]
            box = visible_face_box(frame, face)
            if box is None:
                return Observation(t=t, frame_id=frame_id, face_count=1, framing="center")
            x1, y1, x2, y2 = box
            quality = self.measure_quality(frame, face)
            height_frac = float(quality.height_frac)
            framing = _framing_cue(box, w, h, height_frac)
            try:
                det = float(getattr(face, "det_score", 0.0))
            except (TypeError, ValueError, OverflowError):
                det = 0.0
            light = float(getattr(quality, "illumination_mean", 0.0))
            hint = ("too_dark" if light < 75 else "too_bright" if light > 185 else
                    "blur" if getattr(quality, "sharp_score", 1.0) < 0.35 else "")
            obs = Observation(
                t=t, frame_id=frame_id, face_count=1, det_score=det,
                quality=float(quality.score), height_frac=height_frac,
                illumination=light, framing=framing, quality_hint=hint,
                face_box=(1.0 - x2 / w, y1 / h, 1.0 - x1 / w, y2 / h),
            )
            pose = pose_from_5pt(getattr(face, "kps", None))
            cfg = self.config
            if (framing or not cfg.min_det <= det <= 1.0
                    or not cfg.min_quality <= obs.quality <= 1.0):
                return obs
            if pose is None or not np.isfinite(height_frac) or not 0 <= light <= 255:
                obs.framing = "pose"
                return obs
            obs.yaw, obs.pitch, obs.roll = pose
            obs.live_score = float(self.liveness_score(raw_frame, face))
            if not cfg.liveness_threshold <= obs.live_score <= 1.0:
                return obs
            # Describe only single-face frames that pass the inexpensive gates.
            if self.embed is not None:
                raw_embedding = self.embed(frame, face)
            emb = getattr(face, "normed_embedding", None)
            if emb is not None and np.all(np.isfinite(emb)) and np.any(emb):
                obs.embedding = np.asarray(emb, dtype=np.float32).copy()
            return obs
        finally:
            for e in (emb, raw_embedding):
                if isinstance(e, np.ndarray) and e.flags.writeable:
                    e.fill(0)
            for face in faces:
                # In the production detector-only path the Face owns the raw
                # vector, including if recognition raised before returning it.
                e = getattr(face, "embedding" if self.embed else "normed_embedding", None)
                if isinstance(e, np.ndarray) and e.flags.writeable:
                    e.fill(0)
            if frame is not raw_frame:
                frame[:] = 0


def release_observation(obs: Observation) -> None:
    if isinstance(obs.embedding, np.ndarray):
        obs.embedding.fill(0)


# --------------------------------------------------------------------------
# Capture session (pure loop over injected IO)
# --------------------------------------------------------------------------


@dataclass
class SessionOutcome:
    reason: str       # complete | cancelled | deadline | camera


def run_session(
    cap: Any,
    analyzer: Analyzer,
    collector: CoverageCollector,
    *,
    emit_preview: Callable[[np.ndarray], None],
    emit_feedback: Callable[[Feedback], None],
    should_stop: Callable[[], bool],
    deadline: Optional[float] = None,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    make_preview: Optional[Callable[[np.ndarray], np.ndarray]] = None,
    seen_frames: Optional[set[int]] = None,
) -> SessionOutcome:
    failures = 0
    frame_id = 0
    # Some drivers cycle several buffers when stalled. Remember checksums only,
    # scoped to this capture and its holdout check, never raw camera frames.
    seen = seen_frames if seen_frames is not None else set()
    stale = 0

    def interrupted():
        if should_stop():
            collector.cancel()
            return SessionOutcome("cancelled")
        if deadline is not None and now() >= deadline:
            collector.cancel()
            return SessionOutcome("deadline")
        return None

    while True:
        if outcome := interrupted():
            return outcome
        try:
            raw = read_bgr_frame(cap)
        except Exception:
            raw = None
        if raw is None:
            failures += 1
            if failures >= MAX_CAMERA_FAILURES:
                collector.cancel()
                return SessionOutcome("camera")
            sleep(0.05)                      # never spin on a failing camera
            continue
        failures = 0
        frame_id += 1
        obs = None
        try:
            if outcome := interrupted():
                return outcome
            fingerprint = zlib.crc32(memoryview(np.ascontiguousarray(raw)))
            if fingerprint in seen:
                stale += 1
                if stale == 5:
                    emit_feedback(collector._fb(False, "duplicate_frame"))
                if stale >= MAX_CAMERA_FAILURES:
                    collector.cancel()
                    return SessionOutcome("camera")
                sleep(0.05)
                continue
            stale = 0
            seen.add(fingerprint)
            if make_preview is not None:
                emit_preview(make_preview(raw))
            obs = analyzer.observe(raw, now(), frame_id)
            if outcome := interrupted():
                return outcome
            fb = collector.feed(obs)
            fb.face_box = obs.face_box
            emit_feedback(fb)
        finally:
            if obs is not None:
                release_observation(obs)
            raw[:] = 0
        if collector.state == COMPLETE:
            return SessionOutcome("complete")
        sleep(0.005)


# --------------------------------------------------------------------------
# Finish: validate -> commit (or dry run)
# --------------------------------------------------------------------------


@dataclass
class FinishResult:
    ok: bool
    message: str
    selected: int = 0


def _await_review(approved, stop, *, now=time.monotonic, deadline=None):
    """Bound how long unsaved biometric templates can wait for the user's decision."""
    if deadline is None:
        deadline = now() + REVIEW_SECONDS
    while not stop.is_set() and now() < deadline:
        if approved.wait(.1):
            return not stop.is_set() and now() < deadline
    return False


def compare_fresh_views(cap, analyzer, collector, candidate, previous, stop, notify, *,
                        now=time.monotonic, seconds=25, seen_frames=None):
    """Compare both galleries on the same new camera reads. Never train on these views."""
    start = now()
    next_read = start + 1.0
    scores = []
    seen = seen_frames if seen_frames is not None else set()
    last_notice = None

    def report(reason):
        nonlocal last_notice
        notice = (reason, len(scores))
        if notice != last_notice:
            notify(*notice)
            last_notice = notice

    deadline = start + seconds
    while not stop.is_set() and now() < deadline and len(scores) < 5:
        if stop.wait(max(0.05, next_read - now())) or now() >= deadline:
            break
        next_read = now() + 0.45
        try:
            raw = read_bgr_frame(cap)
        except Exception:
            break
        if raw is None:
            report("camera_wait")
            continue
        obs = None
        try:
            if stop.is_set() or now() >= deadline:
                break
            fingerprint = zlib.crc32(memoryview(np.ascontiguousarray(raw)))
            if fingerprint in seen:
                report("duplicate_frame")
                continue
            obs = analyzer.observe(raw, now(), len(scores))
            if stop.is_set() or now() >= deadline:
                break
            reason = collector._gate(obs)
            if reason:
                report(reason)
                continue
            norm = float(np.linalg.norm(obs.embedding))
            if not np.isfinite(norm) or norm < 1e-6:
                report("no_embedding")
                continue
            probe = obs.embedding / norm
            try:
                scores.append((float(np.max(candidate @ probe)),
                               None if previous is None else float(np.max(previous @ probe))))
                seen.add(fingerprint)
            finally:
                probe.fill(0)
            report("")
        finally:
            if obs is not None:
                release_observation(obs)
            raw.fill(0)
    if len(scores) < 5:
        return "Not enough clear, live views for a comparison. No accuracy result."
    new = float(np.median([v for v, _ in scores]))
    old = "" if previous is None else f"   Previous: {np.median([v for _, v in scores]):.2f}."
    return (f"New: {new:.2f}.{old} Median match similarity on five fresh views "
            "in this light; higher is closer. This is not an unlock accuracy rating.")


_FAIL_COPY = {
    "coverage_incomplete": "Not every direction was covered.",
    "liveness_failed": "A live face could not be confirmed for every view.",
    "coverage_lost_after_pruning": "Some views were too inconsistent to keep. Try again in even light.",
    "insufficient_diversity": "Not enough distinct views were collected.",
    "selection_undercovered": "The final selection missed a direction.",
    "duplicate_templates": "Too many near-identical views were collected.",
}


def _check_owner_continuity(result: Any, gallery_path: Path, *, final: bool = True) -> "FinishResult | None":
    """None when the new face may replace the stored one, else the refusal to show."""
    import enrollment_gate as gate

    emb = result.embeddings()
    try:
        verdict = gate.check_continuity(emb, gallery_path, final=final)
    finally:
        emb.fill(0)
    if verdict.allowed:
        return None
    outcome, message = gate.refusal(verdict.reason)
    gate.write_result(Path(gallery_path).parent, outcome, message)
    return FinishResult(False, message)


def _record_failure(gallery_path: Path) -> None:
    """Replace an earlier attempt's result so the Control Center cannot still report it."""
    import enrollment_gate as gate

    gallery_path = Path(gallery_path)
    if gallery_path.is_file():
        gate.write_result(gallery_path.parent, "failed")
        return
    try:        # "failed" reads as "your previous profile was kept", and there is none
        (gallery_path.parent / gate.RESULT_FILE).unlink(missing_ok=True)
    except OSError:
        pass


def finish(
    collector: CoverageCollector,
    *,
    dry_run: bool,
    gallery_path: Path = OUT_FILE,
    meta_path: Path = OUT_META_FILE,
    commit: Callable[..., Any] = commit_result,
    review: Optional[Callable[[Any], bool]] = None,
) -> FinishResult:
    result = collector.finalize()
    try:
        if not result.ok:
            if not dry_run:
                _record_failure(gallery_path)
            return FinishResult(False, _FAIL_COPY.get(result.reason, result.reason) + " Nothing was saved.")
        if dry_run:
            return FinishResult(True, f"Dry run: {len(result.selected)} templates validated; nothing was saved.",
                                len(result.selected))
        if review is not None:
            refusal = _check_owner_continuity(result, gallery_path, final=False)
            if refusal is not None:
                return refusal
            if not review(result):
                return FinishResult(False, "Setup closed without saving. Your previous profile was not changed.")
        continuity_refusal: list[FinishResult] = []

        def check_owner_continuity() -> Optional[str]:
            refusal = _check_owner_continuity(result, gallery_path)
            if refusal is not None:
                continuity_refusal.append(refusal)
                return "owner_continuity"
            return None

        outcome = commit(
            result, collector.config, gallery_path=gallery_path, meta_path=meta_path,
            pre_commit_check=check_owner_continuity,
        )
        if continuity_refusal:
            return continuity_refusal[0]
        if not outcome.ok:
            # Only a failed write can have touched the live files. Earlier refusals restore nothing.
            unrestored = outcome.error.startswith("write_failed") and not getattr(outcome, "rolled_back", True)
            if not unrestored:          # the stored result says the previous profile was kept
                _record_failure(gallery_path)
            tail = " Restoring the previous gallery failed." if unrestored else ""
            return FinishResult(False, f"Could not save the gallery ({outcome.error}).{tail}")
        return FinishResult(True, f"{len(result.selected)} templates saved.", len(result.selected))
    finally:
        collector.discard()


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------


def _build_analyzer(config: CoverageConfig):
    import cv2  # noqa: F401
    from diagnostic_common import enhance_frame, resolve_resource_dir
    from face_engine import BuffaloModels, _verify_model_pack_tofu
    from face_quality import measure_face_quality
    from liveness_detector import LivenessDetector

    models = resolve_resource_dir("models_insightface")
    live_dir = resolve_resource_dir("models")
    if not _verify_model_pack_tofu(str(models), require_models=True):
        raise RuntimeError(f"Model pack integrity check failed for {models}")
    if not _verify_model_pack_tofu(str(live_dir), require_models=True):
        raise RuntimeError(f"Auxiliary model pack integrity check failed for {live_dir}")
    log.info("Loading face model")
    app = BuffaloModels(str(models), ["CPUExecutionProvider"])
    # Enrollment can spend more on locating a small face than the live worker.
    app.prepare(ctx_id=0, det_size=(512, 512))
    log.info("Loading liveness model")
    liveness = LivenessDetector(model_dir=str(live_dir), defer_heavy_models=True)
    liveness.reset_session()
    liveness.reject_still_crops = False

    analyzer = Analyzer(
        detect=app.detect, measure_quality=measure_face_quality,
        liveness_score=liveness.score_fast, enhance=enhance_frame, config=config,
        embed=app.models["recognition"].get,
    )
    return analyzer, liveness


def _load_window():
    import importlib
    from diagnostic_common import resolve_resource_dir

    ui_dir = str(resolve_resource_dir("ui"))
    if ui_dir not in sys.path:
        sys.path.insert(0, ui_dir)
    return importlib.import_module("coverage_enrollment_window").CoverageEnrollmentWindow


def open_enrollment_camera(cv2, index, stop):
    """A backend must actually deliver a valid frame before we start the scan."""
    import dshow_devices

    for backend in (cv2.CAP_DSHOW, cv2.CAP_MSMF):
        if stop.is_set():
            return None
        if backend != cv2.CAP_DSHOW and not dshow_devices.media_foundation_indexes_are_safe():
            continue  # its numbering could reach a camera nobody checked
        cap = None
        accepted = False
        try:
            cap = cv2.VideoCapture(index, backend)
            if not cap.isOpened():
                continue
            configure_capture(cap, fps=15)
            for _ in range(5):
                if stop.is_set():
                    break
                frame = read_bgr_frame(cap)
                if frame is not None:
                    frame.fill(0)
                    accepted = True
                    return cap
                stop.wait(0.06)
        except (cv2.error, OSError):
            log.debug("Enrollment camera backend %s was unavailable", backend, exc_info=True)
        finally:
            if not accepted:
                release_capture(cap)
    return None


def self_test() -> int:
    """Exercise native imports and model initialization without capture or UI."""
    _load_window()
    liveness = None
    synthetic_frame = None
    synthetic_embedding = None
    try:
        from scipy import signal

        signal.butter(2, (0.1, 0.4), btype="band")
        analyzer, liveness = _build_analyzer(CoverageConfig())
        from insightface.app.common import Face

        synthetic_frame = np.full((480, 640, 3), 128, dtype=np.uint8)
        synthetic_frame[200:400, 220:420:2] = 180
        synthetic_face = Face(
            bbox=np.array([220.0, 200.0, 420.0, 400.0], dtype=np.float32),
            kps=np.array(
                [[280.0, 260.0], [360.0, 260.0], [320.0, 300.0], [290.0, 345.0], [350.0, 345.0]],
                dtype=np.float32,
            ),
            det_score=0.95,
        )
        detected = analyzer.detect(synthetic_frame)
        if not isinstance(detected, list):
            raise RuntimeError("FaceAnalysis detect() returned invalid result")
        synthetic_embedding = analyzer.embed(synthetic_frame, synthetic_face)
        if synthetic_embedding.shape != (512,) or not np.all(np.isfinite(synthetic_embedding)):
            raise RuntimeError("Invalid recognition vector from self-test")
        score = float(analyzer.liveness_score(synthetic_frame, synthetic_face))
        if not (0.0 <= score <= 1.0):
            raise RuntimeError(f"Invalid liveness score from self-test: {score}")
        return 0
    finally:
        if isinstance(synthetic_embedding, np.ndarray):
            synthetic_embedding.fill(0)
        if isinstance(synthetic_frame, np.ndarray) and synthetic_frame.flags.writeable:
            synthetic_frame.fill(0)
        if liveness is not None and hasattr(liveness, "close"):
            liveness.close()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--camera", type=int, default=0)
    parser.add_argument("--max-seconds", type=float, default=_max_seconds_from_env())
    parser.add_argument("--dry-run", action="store_true", help="run everything but write nothing")
    parser.add_argument("--gallery", type=Path, default=OUT_FILE)
    parser.add_argument("--meta", type=Path, default=OUT_META_FILE)
    parser.add_argument("--self-test", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.self_test:
        return self_test()

    import enrollment_gate as gate
    if not args.dry_run and not gate.prepare_enrollment(args.gallery):
        return 1

    import cv2
    import importlib

    # Dynamic imports keep the daemon package free of static Qt imports
    # (tests/test_suite_contract.py); this tool is the only Qt-using entry point.
    QImage = importlib.import_module("PyQt6.QtGui").QImage
    QApplication = importlib.import_module("PyQt6.QtWidgets").QApplication
    CoverageEnrollmentWindow = _load_window()

    config = CoverageConfig.guided_webcam()
    qt_app = QApplication.instance() or QApplication(sys.argv)
    window = CoverageEnrollmentWindow()
    window.set_loading(True)
    window.title.setText("Preparing face setup")
    window.hint.setText("Loading the recognition engine on this PC.")
    collector = CoverageCollector(config)
    stop = threading.Event()
    committing = threading.Event()
    window.cancel_requested.connect(stop.set)
    save_approved = threading.Event()
    window.save_requested.connect(save_approved.set)
    status = {"code": 1}

    def make_preview(raw: np.ndarray) -> np.ndarray:
        if raw is None or raw.ndim < 2 or raw.shape[0] <= 0 or raw.shape[1] <= 0:
            return np.zeros((1, 1, 3), dtype=np.uint8)
        small = cv2.resize(raw, (360, max(1, int(raw.shape[0] * 360 / raw.shape[1]))))
        return cv2.flip(small, 1)           # mirror: user's left is the screen's left

    def emit_preview(arr: np.ndarray) -> None:
        h, w = arr.shape[:2]
        img = QImage(arr.data, w, h, w * 3, QImage.Format.Format_BGR888).copy()
        arr[:] = 0
        window.preview_signal.emit(img)

    def worker() -> None:
        cap = liveness = None
        committed = False
        try:
            analyzer, liveness = _build_analyzer(config)
            if stop.is_set():
                window.result_signal.emit(False, "Enrollment canceled. Nothing was saved.")
                return
            from virtual_camera_detector import is_virtual_camera
            if is_virtual_camera(args.camera):
                if not args.dry_run:
                    _record_failure(args.gallery)
                window.result_signal.emit(False, "This camera looks virtual or could not be verified. Nothing was saved.")
                return
            cap = open_enrollment_camera(cv2, args.camera, stop)
            if cap is None:
                if not stop.is_set() and not args.dry_run:
                    _record_failure(args.gallery)
                window.result_signal.emit(False, "Setup cancelled. Nothing was saved." if stop.is_set() else
                                          "No camera frames. Close other camera apps or check Windows camera access, then try again.")
                return
            deadline = time.monotonic() + (args.max_seconds if args.max_seconds > 0 else DEFAULT_SESSION_SECONDS)
            seen_frames = set()
            outcome = run_session(
                cap, analyzer, collector, emit_preview=emit_preview,
                emit_feedback=window.feedback_signal.emit, should_stop=stop.is_set,
                deadline=deadline, make_preview=make_preview, seen_frames=seen_frames,
            )
            if stop.is_set():
                window.result_signal.emit(False, "Enrollment canceled. Nothing was saved.")
            elif outcome.reason == "complete":
                def review(result):
                    nonlocal cap
                    window.check_signal.emit("", 0)
                    candidate = result.embeddings()
                    previous = None
                    try:
                        if gate.continuity_required():
                            _, previous = gate.read_gallery(args.gallery)
                        compatible = previous is not None and previous.shape[1] == candidate.shape[1]
                        report = compare_fresh_views(cap, analyzer, collector, candidate,
                                                     previous if compatible else None, stop,
                                                     window.check_signal.emit, seen_frames=seen_frames)
                    finally:
                        candidate.fill(0)
                        if previous is not None:
                            previous.fill(0)
                        release_capture(cap)
                        cap = None
                    if stop.is_set():
                        return False
                    review_deadline = time.monotonic() + REVIEW_SECONDS
                    window.review_signal.emit(f"{len(result.selected)} templates across "
                                              f"{len(result.bucket_counts)} view groups.\n{report}",
                                              review_deadline)
                    return _await_review(save_approved, stop, deadline=review_deadline)

                def tracked_commit(result, cfg, **kw):
                    committing.set()
                    try:
                        return commit_result(result, cfg, **kw)
                    finally:
                        committing.clear()

                res = finish(collector, dry_run=args.dry_run, gallery_path=args.gallery, meta_path=args.meta,
                             review=review, commit=tracked_commit)
                status["code"] = 0 if res.ok else 1
                if res.ok and not args.dry_run:
                    committed = True
                    gate.prune_backups([args.gallery, args.meta])
                    gate.write_result(args.gallery.parent, "ok", f"{res.selected} templates")
                window.result_signal.emit(res.ok, res.message)
            else:
                copy = {
                    "cancelled": "Enrollment canceled. Nothing was saved.",
                    "deadline": "Enrollment timed out. Nothing was saved.",
                    "camera": "The camera stopped responding. Close other camera apps and try again.",
                }[outcome.reason]
                if outcome.reason != "cancelled" and not args.dry_run:
                    _record_failure(args.gallery)
                window.result_signal.emit(False, copy)
        except Exception as exc:  # keep the window honest instead of dying silently
            log.exception("Enrollment failed")
            if committed:
                window.result_signal.emit(
                    True,
                    f"Enrollment saved, but post-save cleanup failed ({type(exc).__name__}).",
                )
            else:
                if not args.dry_run:
                    _record_failure(args.gallery)
                collector.discard()
                window.result_signal.emit(False, f"Enrollment failed ({type(exc).__name__}). Nothing was saved.")
        finally:
            collector.discard()
            release_capture(cap)
            try:
                if liveness is not None:
                    liveness.close()
            except Exception:
                pass

    thread = threading.Thread(target=worker, name="enroll-continuous", daemon=True)
    window.show()
    thread.start()
    qt_app.exec()
    stop.set()
    thread.join(timeout=30.0 if committing.is_set() else 5.0)
    return status["code"]


if __name__ == "__main__":
    raise SystemExit(main())

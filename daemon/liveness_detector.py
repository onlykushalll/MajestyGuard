# MajestyGuard.CVEngine/liveness_detector.py
# 12-layer passive anti-spoofing. No user action required.
#
# PER-FRAME LAYERS (fast, every frame):
#   1. LBP texture       — real skin has micro-texture, printed photos are flat
#   2. Specular reflect   — screens have uniform glare, real faces don't
#   3. Color space        — YCbCr skin-tone + chromatic moments + Cr-Cb correlation
#   4. Moiré/frequency    — FFT detects screen pixel-grid artifacts
#   5. Temporal blink     — eye-region pixel tracking (works with 5-point landmarks)
#   6. Face boundary      — detects rectangular photo/screen edges around face
#   7. ONNX anti-spoof    — MiniFASNetV2 (supporting per-frame signal)
#   8. Depth geometry     — landmark ratio variance (flat images stay rigid)
#   9. Histogram consist. — colour distribution temporal stability
#  10. MiDaS depth        — monocular 3-D face map (strong spoof signal)
#
# TEMPORAL LAYERS (stateful, require multiple frames):
#  11. rPPG blood flow    — CHROM cardiac signal from skin colour
#  12. Attention/gaze     — MediaPipe iris: must look at camera
#
# Anti-replay gate: frame fingerprint dedup detects video loops.

import cv2
import numpy as np
import hashlib
import itertools
import logging
import math
import os
import time
from collections import deque
from typing import Any, Optional

from attention_detector import AttentionDetector
from depth_liveness import DepthLivenessDetector
from face_quality import measure_face_quality
from rppg_detector import CHROMrPPGDetector

logger = logging.getLogger("MajestyGuard.Liveness")

_ONNX_AVAILABLE = False
_ort = None
try:
    import onnxruntime as ort
    _ort = ort
    _ONNX_AVAILABLE = True
except ImportError:
    pass


class LivenessDetector:
    _WINDOW = 30           # 2 seconds at 15 FPS — 10th percentile tolerates ~3 bad frames
    _MIN_FRAMES_FOR_PASS = 5
    # Scored frames right after a capture opens, while exposure is still settling.
    _SETTLE_FRAMES = 5
    _MIN_USABLE_FACE_QUALITY = float(os.environ.get("MG_LIVENESS_MIN_FACE_QUALITY", "0.40"))
    # H16 fix: score_full() falls back to the last smoothed score when the
    # current frame's quality is too poor to score. Without a time cap, a
    # sustained quality drop (bad lighting, camera obstruction settling in
    # slowly, or a deliberate attempt to hold a stale PASS score) could make
    # that fallback return the same value indefinitely. Past this age, the
    # fallback fails closed instead.
    _STALE_SCORE_MAX_AGE_S = 4.0

    # Anti-replay. All counts are frames, not seconds.
    #
    # A still crop with ordinary sensor noise can be a printed photo or a person
    # sitting still; these hashes cannot tell the two apart. It therefore never
    # causes a hold. It just stops counting until something moves. The hold is
    # kept for what live capture does not produce: a frozen stream, a crop that
    # returns byte for byte, or a moving sequence that repeats with a fixed period.
    _STATIC_WINDOW = 30        # recent crops a new one is compared with
    _STATIC_EVIDENCE = 3       # unchanged crops after a change that still count
    _FROZEN_HOLD = 6           # consecutive byte-identical crops before the hold
    # A small non-zero difference is deliberately not "frozen": the 128px resize
    # averages sensor noise below one grey level for a still face on a clean camera.
    _RECURRENCE_HOLD = 3       # byte-exact returns of earlier crops before the hold
    _LOOP_RUN = 24             # crops that must line up one period back (one miss allowed)
    _LOOP_MIN_PERIOD = 8
    _LOOP_MAX_PERIOD = 150
    # A pose is the 8x8 grid of contrasts between neighbouring cells of the crop.
    _MOTION_LEVELS = 4         # contrast change (grey levels) sensor noise does not reach
    _STILL_CELLS = 3           # fewer changed contrasts than this is the same pose
    _LOOP_POSE_CELLS = 6       # changed contrasts that separate two poses in a loop

    def __init__(self, model_dir: str = "", *, defer_heavy_models: bool = False):
        self._model_dir = model_dir
        self._heavy_models_lock = __import__("threading").Lock()
        self._heavy_models_loaded = False
        self._score_history: deque[float] = deque(maxlen=self._WINDOW)
        self._settling_scores = 0  # leading entries of _score_history from settling frames
        self._frame_index = 0
        self._last_smoothed_score = 0.0
        self._last_smoothed_score_time = 0.0

        # Temporal blink state
        self._eye_brightness_history: deque[float] = deque(maxlen=30)
        self._blink_count = 0
        self._blink_cooldown = 0
        self._last_blink_frame = 0
        self._in_blink = False

        # Face movement tracking
        self._face_center_history: deque[tuple[float, float]] = deque(maxlen=30)

        # Anti-replay: frame fingerprint history
        # (pose, structure) per counted crop, see _replay_detection.
        self._frame_hashes: deque[tuple[np.ndarray, bytes]] = deque(maxlen=300)
        self.ambiguous_crop = False
        self.liveness_missing = True
        self._duplicate_frame_count = 0
        # Set to the timestamp of the most recent replay/duplicate-frame
        # gate firing; None means "never flagged" or "decayed since". This
        # deliberately does NOT clear on reset_temporal_buffers() (used by
        # the soft-lock verify-retry path, clickable by anyone physically
        # at the device with no authentication) or on the SCANNING/ACTIVE
        # absence-triggered reset_liveness() calls (stepping briefly out of
        # frame and back in). Similar-looking crops can occur during live
        # capture too. The hold is a precaution, not a finding of intent.
        # It DOES decay after MG_REPLAY_TAINT_DECAY_SECONDS of no further
        # detections, since there is no live-path caller of the full
        # reset_session() at all - without a decay, one false-positive
        # (e.g. someone sitting very still long enough to accumulate
        # near-duplicate frames) would permanently lock the daemon's
        # fast/primary unlock paths until a manual restart. The decay
        # window is long relative to any plausible retry cadence (clicking
        # Verify Now, or stepping out and back in, every few seconds gets
        # nowhere close to resetting it) but short relative to "this
        # daemon process might run for days".
        self._replay_flagged_at: Optional[float] = None
        try:
            decay = float(os.environ.get("MG_REPLAY_TAINT_DECAY_SECONDS", "300"))
        except ValueError:
            decay = 300.0
        self._replay_taint_decay_seconds = decay if math.isfinite(decay) and decay > 0 else 300.0
        # SNR below this is treated as a confidently-flat CHROM spectrum
        # (no periodic pulse signal at all, not just a noisy real one) and
        # gets weighted far more heavily than a merely-inconclusive
        # reading. The existing score-clip floor is 1.3 (below which the
        # normalized score already hits 0.0); this sits meaningfully
        # below that specifically to target near-theoretical-floor
        # readings, not just "weak". Chosen conservatively without live
        # camera validation - worth field-checking against real sessions
        # rather than trusted blindly.
        self._rppg_confident_no_pulse_snr = float(
            os.environ.get("MG_RPPG_CONFIDENT_NO_PULSE_SNR", "1.15")
        )

        # Depth estimation: landmark geometry history
        self._landmark_ratios: deque[list[float]] = deque(maxlen=20)

        # Color histogram consistency
        self._hist_history: deque[np.ndarray] = deque(maxlen=15)

        # ONNX anti-spoof can produce isolated low spikes on real webcam frames
        # when the face crop jitters. Median-of-5 keeps sustained spoof signals
        # low while preventing one bad frame from poisoning the 10th percentile.
        self._onnx_score_history: deque[float] = deque(maxlen=5)

        # Phase 1 (Immediate fast-path layers): rPPG + MiniFASNetV2 ONNX (1.9MB)
        self._rppg = CHROMrPPGDetector()
        self._depth_liveness: Optional[DepthLivenessDetector] = None
        self._attention: Optional[AttentionDetector] = None

        # Optional ONNX anti-spoof model
        self._antispoof_session: Optional[Any] = None
        # E-3: initialize attrs so _onnx_antispoof_score works even if model load fails midway
        self._antispoof_input_name: str = "input"
        self._antispoof_h: int = 128
        self._antispoof_w: int = 128
        self._last_onnx_idx0: float = float("nan")
        self._last_onnx_idx1: float = float("nan")
        # E-2: track consecutive ONNX failures — init in __init__ not lazily
        self._onnx_consecutive_failures: int = 0
        self._last_layer_breakdown: dict[str, float | None] = {}
        self._last_raw_roi: Optional[np.ndarray] = None
        self._load_antispoof_model(model_dir)

        if not defer_heavy_models:
            self._ensure_heavy_models_loaded()

    def _ensure_heavy_models_loaded(self) -> None:
        """Load Phase-2 full-path models (MiDaS depth + MediaPipe attention) sequentially."""
        if getattr(self, "_heavy_models_loaded", True):
            return
        lock = getattr(self, "_heavy_models_lock", None)
        if lock is None:
            self._heavy_models_loaded = True
            return
        with lock:
            if self._heavy_models_loaded:
                return
            t0 = time.perf_counter()
            model_dir = getattr(self, "_model_dir", "")
            if self._depth_liveness is None and model_dir:
                self._depth_liveness = DepthLivenessDetector(model_dir)
            t_midas = time.perf_counter()
            if self._attention is None:
                self._attention = AttentionDetector()
            t_end = time.perf_counter()
            self._heavy_models_loaded = True
            logger.info(
                "Phase-2 full-liveness models loaded sequentially: midas=%dms attention=%dms total=%dms",
                round((t_midas - t0) * 1000),
                round((t_end - t_midas) * 1000),
                round((t_end - t0) * 1000),
            )

    def release_idle_depth(self) -> bool:
        # Keep the replay fingerprints, hold and counters across parking.
        # Raw pixels for comparing consecutive crops need not survive it.
        if not self._heavy_models_lock.acquire(blocking=False):
            return False
        try:
            if not self._heavy_models_loaded:
                return False
            self._restore_depth = self._depth_liveness is not None and self._depth_liveness.available
            self._depth_liveness = None
            self._clear_last_raw_roi()
            return True
        finally:
            self._heavy_models_lock.release()

    def prepare_idle_depth(self):
        if not self._restore_depth:
            return None
        model = DepthLivenessDetector(self._model_dir)
        if not model.available:
            raise RuntimeError("Cannot restore the depth model")
        return model

    def install_idle_depth(self, model):
        if self._restore_depth and (model is None or not model.available):
            raise RuntimeError("Missing depth model after standby")
        self._depth_liveness = model

    def start_background_heavy_load(self) -> None:
        """Kick off sequential Phase-2 loading of MiDaS + MediaPipe on a background thread."""
        if getattr(self, "_heavy_models_loaded", True):
            return
        import threading

        threading.Thread(
            target=self._ensure_heavy_models_loaded,
            name="mg-liveness-phase2",
            daemon=True,
        ).start()

    def _clear_last_raw_roi(self) -> None:
        self._previous_crop_comparison = "not_comparable"
        self._current_crop_repeated = False
        roi = getattr(self, "_last_raw_roi", None)
        if isinstance(roi, np.ndarray) and roi.flags.writeable:
            roi.fill(0)
        self._last_raw_roi = None

    def reset_temporal_buffers(self) -> None:
        """Reset temporal scoring buffers (score smoothing, blink tracking,
        face-center tracking, landmark ratios, histogram/ONNX history,
        rPPG, attention) for a fresh deliberate verification attempt -- but
        deliberately does NOT touch anti-replay evidence (_frame_hashes,
        _duplicate_frame_count, _replay_flagged_at).

        Use this instead of reset_session() anywhere a retry can be
        triggered without authentication beyond physical presence at the
        device (e.g. the soft-lock "Verify Now" burst check) -- clearing
        anti-replay evidence there would hand an attacker a clean slate on
        demand: hold up a replay, get caught, click Verify Now, try again
        with the duplicate-frame history wiped.
        reset_session() remains correct for genuinely new sessions
        (enrollment angle changes, a fresh SCANNING approach) where
        starting over completely is the actual intent."""
        self._score_history.clear()
        self._settling_scores = 0
        self._frame_index = 0
        self._last_smoothed_score = 0.0
        self._last_smoothed_score_time = 0.0
        self._eye_brightness_history.clear()
        self._blink_count = 0
        self._blink_cooldown = 0
        self._last_blink_frame = 0
        self._in_blink = False
        self._face_center_history.clear()
        self._landmark_ratios.clear()
        self._hist_history.clear()
        if hasattr(self, "_last_layer_breakdown"):
            self._last_layer_breakdown.clear()
        self._clear_last_raw_roi()
        self._reset_capture_replay_state()
        self._onnx_score_history.clear()
        if self._rppg is not None:
            self._rppg.reset()
        if getattr(self, "_attention", None) is not None and hasattr(self._attention, "reset"):
            self._attention.reset()
        self._onnx_consecutive_failures = 0

    def reset_session(self) -> None:
        self._score_history.clear()
        self._settling_scores = 0
        self._frame_index = 0
        self._last_smoothed_score = 0.0
        self._last_smoothed_score_time = 0.0
        self._eye_brightness_history.clear()
        self._blink_count = 0
        self._blink_cooldown = 0
        self._last_blink_frame = 0
        self._in_blink = False
        self._face_center_history.clear()
        self._frame_hashes.clear()
        self.ambiguous_crop = False
        self.liveness_missing = True
        self._duplicate_frame_count = 0
        self._replay_flagged_at = None
        self._replay_cause = ""
        self._crop_digests = deque(maxlen=900)
        self._landmark_ratios.clear()
        self._hist_history.clear()
        if hasattr(self, "_last_layer_breakdown"):
            self._last_layer_breakdown.clear()
        self._clear_last_raw_roi()
        self._reset_capture_replay_state()
        self._onnx_score_history.clear()
        if self._rppg is not None:
            self._rppg.reset()
        if getattr(self, "_attention", None) is not None and hasattr(self._attention, "reset"):
            self._attention.reset()
        self._onnx_consecutive_failures = 0  # E-2: proper field reset

    # Enrollment asks the person to hold still, so stillness must not count against
    # them there. Frozen streams, returning bytes and loops are rejected either way.
    reject_still_crops = True

    def _reset_capture_replay_state(self) -> None:
        """Counters that only mean something within one unbroken capture."""
        self._frozen_frames = 0
        self._recurrences = 0
        self._capture_frames = 0
        self._motion_run = 0
        self._loop_period = 0
        self._last_diff = None

    def sample_diagnostics(self) -> dict:
        """Numbers and fixed tags describing the last scored sample. No image data."""
        layers = getattr(self, "_sample_layers", None) or {}
        ranked = sorted((value, name) for name, value in layers.items()
                        if value is not None and name != "replay")
        return {
            "mode": getattr(self, "_sample_mode", ""),
            "prev_crop": getattr(self, "_previous_crop_comparison", "not_comparable"),
            "diff": getattr(self, "_last_diff", None),
            "still": int(getattr(self, "_duplicate_frame_count", 0)),
            "frozen": int(getattr(self, "_frozen_frames", 0)),
            "recurrences": int(getattr(self, "_recurrences", 0)),
            "loop_period": int(getattr(self, "_loop_period", 0)),
            "cause": getattr(self, "_replay_cause", ""),
            "onnx": layers.get("onnx"),
            "weakest": (ranked[0][1], float(ranked[0][0])) if ranked else None,
        }

    def get_layer_breakdown(self) -> dict[str, float | None]:
        """Return the dictionary of individual layer scores from the last full evaluation."""
        return dict(getattr(self, "_last_layer_breakdown", {}))

    def replay_flagged_this_session(self) -> bool:
        """True if a replay/duplicate-frame gate (in either score_fast or
        score_full) has fired recently enough to still be disqualifying.
        Persists across reset_temporal_buffers() and the SCANNING/ACTIVE
        absence-triggered reset_liveness() calls (see the comment on
        _replay_flagged_at in __init__ for why), decays after
        MG_REPLAY_TAINT_DECAY_SECONDS with no further detections, and is
        fully cleared by reset_session(). Callers should treat a True here
        as disqualifying for any fast-path/shortcut unlock decision even
        if the current individual frame looks clean on its own — a real
        spoof rarely produces duplicate frames on every frame, only
        intermittently (e.g. at a video loop boundary), so one clean frame
        is not reliable evidence the earlier detection was a false alarm."""
        return self.replay_hold_seconds() > 0

    def replay_hold_seconds(self) -> int:
        """Round up for display, keeping the original inclusive expiry boundary."""
        flagged_at = getattr(self, "_replay_flagged_at", None)
        if flagged_at is None:
            return 0
        decay_s = getattr(self, "_replay_taint_decay_seconds", 300.0)
        remaining = decay_s - (time.monotonic() - flagged_at)
        return 0 if remaining < 0 else max(1, math.ceil(remaining))

    def close(self) -> None:
        """Release optional detector resources. Non-blocking — never hangs."""
        self._clear_last_raw_roi()
        if self._attention is not None:
            try:
                self._attention.close()
            except Exception:
                pass

    # Candidate filenames — tries each in order so either naming works
    _ANTISPOOF_FILENAMES = [
        "antispoof_minifasv2.onnx",   # downloaded by download_models.py
        "anti_spoof.onnx",            # legacy / alternative name
        "MiniFASNetV2.onnx",
        "minifasv2_128.onnx",
    ]

    def _load_antispoof_model(self, model_dir: str):
        if not _ONNX_AVAILABLE or not model_dir:
            return

        model_path = None
        for fname in self._ANTISPOOF_FILENAMES:
            candidate = os.path.join(model_dir, fname)
            if os.path.exists(candidate):
                model_path = candidate
                break

        if model_path is None:
            logger.info(
                "No anti-spoof ONNX model found in %s — using heuristic layers only. "
                "Run download_models.py to add Layer 7.", model_dir)
            return

        try:
            model_input: Any = model_path
            if os.path.isfile(model_path):
                import face_engine

                verified_bytes = face_engine._read_verified_onnx_bytes(model_path)
                if verified_bytes is None:
                    logger.critical(
                        "Refusing to load unverified anti-spoof model: %s", model_path
                    )
                    self._antispoof_session = None
                    return
                model_input = verified_bytes

            opts = _ort.SessionOptions()
            opts.inter_op_num_threads = 1   # keep it lean — single thread for 600KB model
            opts.intra_op_num_threads = 2
            opts.graph_optimization_level = _ort.GraphOptimizationLevel.ORT_ENABLE_ALL

            # CPU-first by default: DirectML can hang on some laptop ONNX
            # stacks (same lesson already applied in face_engine.py's
            # InsightFace loading). This model is tiny (600KB) and runs
            # essentially instantly on CPU regardless, so there is no real
            # upside to risking DirectML here.
            # Set MG_ONNX_PROVIDERS=DmlExecutionProvider,CPUExecutionProvider
            # to opt in.
            _provider_env = os.environ.get("MG_ONNX_PROVIDERS", "").strip()
            _providers = (
                [p.strip() for p in _provider_env.split(",") if p.strip()]
                if _provider_env else ["CPUExecutionProvider"]
            )
            self._antispoof_session = _ort.InferenceSession(
                model_input,
                sess_options=opts,
                providers=_providers,
            )

            # Detect expected input size from model metadata
            inp = self._antispoof_session.get_inputs()[0]
            self._antispoof_input_name = inp.name
            shape = inp.shape  # [batch, C, H, W]
            self._antispoof_h = int(shape[2]) if len(shape) > 2 and isinstance(shape[2], int) else 128
            self._antispoof_w = int(shape[3]) if len(shape) > 3 and isinstance(shape[3], int) else 128

            logger.info(
                "Anti-spoof ONNX loaded: %s (input %dx%d)",
                os.path.basename(model_path), self._antispoof_h, self._antispoof_w,
            )
        except Exception as e:
            logger.warning("Failed to load anti-spoof model: %s", e)
            self._antispoof_session = None

    def _begin_sample(self) -> None:
        self._previous_crop_comparison = "not_comparable"
        self._current_crop_repeated = False
        self.ambiguous_crop = False
        self.liveness_missing = True
        self._sample_layers = {}
        self._replay_cause = ""
        self._last_diff = None

    def score_fast(self, frame: np.ndarray, face: Any) -> float:
        """
        Fast-path liveness for burst verification.

        Uses only per-frame layers and deliberately skips rPPG, attention,
        MiDaS, and histogram temporal consistency. The daemon applies a
        stricter threshold to this score before clearing the soft lock.
        """
        self._begin_sample()
        self._sample_mode = "fast"
        quality = getattr(face, '_cached_face_quality', None) or measure_face_quality(frame, face)
        if quality.score < self._MIN_USABLE_FACE_QUALITY:
            logger.debug(
                "Skipping fast liveness frame below quality floor: q=%.2f sharp=%.1f illum=%.1f h=%.2f center=%.2f",
                quality.score,
                quality.sharpness,
                quality.illumination_mean,
                quality.height_frac,
                quality.center_offset,
            )
            return 0.0

        roi = self._extract_roi(frame, face)
        if roi is None:
            return 0.0

        self._frame_index += 1
        replay_penalty = self._replay_detection(roi)
        if replay_penalty < 0.3:
            self._flag_repeated_frames("fast")
            return 0.1
        if self.ambiguous_crop or self.identical_crop or self.similar_crops:
            return 0.0
        self.liveness_missing = False

        lbp_score = self._lbp_texture_score(roi)
        specular_score = self._specular_score(roi)
        color_score = self._color_space_score(roi)
        moire_score = self._moire_score(roi)
        temporal_score = self._temporal_blink_score(frame, face)
        boundary_score = self._boundary_score(frame, face)
        onnx_score = self._onnx_antispoof_score(roi)
        if onnx_score is not None and (not np.isfinite(onnx_score) or onnx_score <= 0.01):
            self._sample_layers = {"onnx": float(onnx_score)}
            return 0.0
        depth_score = self._depth_geometry_score(face)
        self._sample_layers = {
            "lbp": lbp_score, "specular": specular_score, "color": color_score,
            "moire": moire_score, "temporal": temporal_score, "boundary": boundary_score,
            "onnx": onnx_score, "depth": depth_score, "replay": replay_penalty,
        }

        if onnx_score is not None:
            combined = (
                onnx_score * 0.24
                + lbp_score * 0.16
                + color_score * 0.12
                + moire_score * 0.12
                + specular_score * 0.10
                + boundary_score * 0.10
                + temporal_score * 0.04
                + depth_score * 0.04
                + replay_penalty * 0.08
            )
        else:
            combined = (
                lbp_score * 0.20
                + color_score * 0.16
                + moire_score * 0.16
                + specular_score * 0.12
                + boundary_score * 0.12
                + temporal_score * 0.06
                + depth_score * 0.06
                + replay_penalty * 0.12
            )

        logger.debug(
            "Fast liveness: LBP=%.2f Spec=%.2f Color=%.2f Moire=%.2f Temp=%.2f Bound=%.2f Depth=%.2f Replay=%.2f ONNX=%s -> %.3f",
            lbp_score,
            specular_score,
            color_score,
            moire_score,
            temporal_score,
            boundary_score,
            depth_score,
            replay_penalty,
            f"{onnx_score:.2f}" if onnx_score is not None else "N/A",
            combined,
        )
        return float(np.clip(combined, 0.0, 1.0))

    def score_full(self, frame: np.ndarray, face: Any) -> float:
        self._begin_sample()
        self._sample_mode = "full"
        quality = getattr(face, '_cached_face_quality', None) or measure_face_quality(frame, face)
        if quality.score < self._MIN_USABLE_FACE_QUALITY:
            logger.debug(
                "Skipping liveness frame below quality floor: q=%.2f sharp=%.1f illum=%.1f h=%.2f center=%.2f",
                quality.score,
                quality.sharpness,
                quality.illumination_mean,
                quality.height_frac,
                quality.center_offset,
            )
            # H16 fix: only trust the cached score while it's recent. A
            # sustained quality drop must not let a stale PASS score persist
            # forever — fail closed once it's too old to be meaningful.
            if not self._score_history:
                return 0.0
            age = time.monotonic() - getattr(self, "_last_smoothed_score_time", 0.0)
            if age > self._STALE_SCORE_MAX_AGE_S:
                logger.warning(
                    "Liveness score stale for %.1fs (cap %.1fs) — failing closed, "
                    "not returning cached score",
                    age, self._STALE_SCORE_MAX_AGE_S,
                )
                return 0.0
            return self._last_smoothed_score

        roi = self._extract_roi(frame, face)
        if roi is None:
            return 0.0  # S-5: fail-closed — ROI failure = cannot verify liveness = deny

        self._frame_index += 1

        # Anti-replay gate: detect video loops / identical frames
        replay_penalty = self._replay_detection(roi)
        if replay_penalty < 0.3:
            self._flag_repeated_frames("full")
            return 0.1
        if self.ambiguous_crop or self.identical_crop or self.similar_crops:
            return 0.0
        self.liveness_missing = False

        # Layer 1: LBP texture
        lbp_score = self._lbp_texture_score(roi)

        # Layer 2: Specular reflection
        specular_score = self._specular_score(roi)

        # Layer 3: Color space analysis
        color_score = self._color_space_score(roi)

        # Layer 4: Moiré/frequency analysis
        moire_score = self._moire_score(roi)

        # Layer 5: Temporal blink detection (eye region pixel tracking)
        temporal_score = self._temporal_blink_score(frame, face)

        # Layer 6: Face boundary analysis
        boundary_score = self._boundary_score(frame, face)

        # Layer 7: ONNX anti-spoof model (if available)
        onnx_score = self._onnx_antispoof_score(roi)
        # Never average away a near-unanimous negative neural verdict with
        # unrelated heuristics or a previously live window.
        if onnx_score is not None and (not np.isfinite(onnx_score) or onnx_score <= 0.01):
            self._score_history.clear()
            self._settling_scores = 0
            self._last_smoothed_score = 0.
            self._last_smoothed_score_time = 0.
            self._last_layer_breakdown = {"onnx": float(onnx_score) if np.isfinite(onnx_score) else None}
            self._sample_layers = self._last_layer_breakdown
            return 0.

        # Layer 8: Depth estimation from landmark geometry
        depth_score = self._depth_geometry_score(face)

        # Layer 9: Color histogram temporal consistency
        hist_score = self._histogram_consistency_score(roi)

        if not getattr(self, "_heavy_models_loaded", True):
            self._ensure_heavy_models_loaded()

        # Layer 10: MiDaS monocular depth (neutral if model is missing)
        midas_score = (
            self._depth_liveness.score(frame, face)
            if self._depth_liveness is not None else 0.5
        )

        # Layer 11/12: rPPG blood-flow and MediaPipe iris attention.
        rppg_score = self._rppg.update(frame, face)
        if self._attention is not None:
            try:
                attention_score = self._attention.score(frame, face)
            except TypeError:
                attention_score = self._attention.score(frame)
        else:
            attention_score = 0.5

        if onnx_score is not None:
            combined = (
                onnx_score       * 0.10 +
                lbp_score        * 0.13 +
                specular_score   * 0.08 +
                color_score      * 0.09 +
                moire_score      * 0.10 +
                temporal_score   * 0.10 +
                boundary_score   * 0.09 +
                depth_score      * 0.09 +
                hist_score       * 0.08 +
                replay_penalty   * 0.14
            )
        else:
            combined = (
                lbp_score        * 0.18 +
                specular_score   * 0.10 +
                color_score      * 0.14 +
                moire_score      * 0.10 +
                temporal_score   * 0.14 +
                boundary_score   * 0.08 +
                depth_score      * 0.12 +
                hist_score       * 0.07 +
                replay_penalty   * 0.07
            )

        if self._depth_liveness is not None and self._depth_liveness.available:
            # MiDaS on a monocular RGB-only webcam returns 0.40-0.72 even for real faces
            # (it has no IR / structured light to get true depth). Applying it
            # unconditionally drags combined from ~0.83 down to ~0.77 for no gain.
            # Only blend when MiDaS gives a DEFINITIVE verdict:
            #   < 0.38 → strong spoof signal (flat screen / printed photo) → penalise
            #   > 0.72 → strong real signal → boost
            #   0.38-0.72 → uncertain (monocular RGB typical range) → skip
            if midas_score < 0.38:
                combined = combined * 0.85 + midas_score * 0.15   # penalise spoof
            elif midas_score > 0.72:
                combined = combined * 0.88 + midas_score * 0.12   # boost real

        if self._rppg.has_signal:
            if self._rppg.snr < self._rppg_confident_no_pulse_snr:
                # Confidently flat CHROM spectrum, not merely a noisy
                # reading -- genuinely no periodic signal in the pulse
                # band. This is exactly what a flat screen produces (no
                # blood flow to modulate), so it's weighted far more than
                # the soft blend below, which exists specifically to
                # protect a noisy-but-real reading from being penalized,
                # not a confidently-absent one.
                combined = combined * 0.70 + rppg_score * 0.30
            # rPPG + attention are supplementary otherwise. They can
            # lightly penalize a face with no physiological/attention
            # signal, but a merely noisy rPPG estimate must not drag down
            # otherwise strong real-face evidence.
            elif rppg_score >= 0.60 or attention_score >= 0.75:
                combined = min(
                    0.98,
                    combined
                    + max(0.0, rppg_score - 0.50) * 0.06
                    + max(0.0, attention_score - 0.50) * 0.04,
                )
            else:
                combined = combined * 0.94 + rppg_score * 0.04 + attention_score * 0.02

        self._last_layer_breakdown = {
            "lbp": float(lbp_score),
            "specular": float(specular_score),
            "color": float(color_score),
            "moire": float(moire_score),
            "temporal": float(temporal_score),
            "boundary": float(boundary_score),
            "onnx": float(onnx_score) if onnx_score is not None else None,
            "depth": float(depth_score),
            "hist": float(hist_score),
            "midas": float(midas_score),
            "rppg": float(rppg_score),
            "attention": float(attention_score),
            "replay": float(replay_penalty),
        }

        self._sample_layers = self._last_layer_breakdown
        settling = getattr(self, "_settling_scores", 0)
        if len(self._score_history) == self._WINDOW and settling:
            settling -= 1  # the oldest one is about to drop off
        self._score_history.append(combined)
        self._settling_scores = settling + (self._frame_index <= self._SETTLE_FRAMES)

        # Require minimum full-path frames before allowing high scores (fast-path
        # _frame_index increments must never bypass full-liveness warm-up).
        if len(self._score_history) < self._MIN_FRAMES_FOR_PASS:
            # MG-D-01: warm-up cap lowered 0.75 -> 0.65 so the first
            # _MIN_FRAMES_FOR_PASS frames can never clear the 0.70
            # full-path liveness gate. Before temporal evidence
            # exists (blink/movement/depth/histogram/rPPG all neutral), a
            # replay scoring ~0.75 on per-frame layers alone could pass;
            # capping below the gate forces real temporal evidence before
            # any unlock decision.
            smoothed = min(float(np.mean(self._score_history)), 0.65)
        else:
            # Use a sliding window of the last 30 frames (2 seconds at 15 FPS).
            # Aggregate with 10th percentile instead of global min():
            #   - Global min() kept every early warm-up frame forever — one 0.48
            #     frame from frame 1 would block unlock indefinitely. BAD.
            #   - Pure mean() is too lenient — 9×0.9 + 1×0.1 spoof = 0.82. WRONG.
            #   - 10th percentile of a 30-frame window: robust against occasional
            #     bad frames (blink, motion) but a sustained spoof will have
            #     multiple bad frames and will fail. CORRECT.
            window = list(self._score_history)[-30:]
            # Once enough later samples exist to decide on their own, stop letting
            # the settling frames drag down a short window. They are left out
            # whatever they scored, so this cannot favour a good early frame.
            settling = getattr(self, "_settling_scores", 0)
            smoothed = float(np.percentile(window, 10))
            if settling and len(window) - settling >= self._MIN_FRAMES_FOR_PASS:
                # The better of the two: leaving out good settling frames would
                # only shrink the window and let one blink decide it.
                smoothed = max(smoothed, float(np.percentile(window[settling:], 10)))

        self._last_smoothed_score = smoothed
        self._last_smoothed_score_time = time.monotonic()

        logger.debug(
            "Liveness: LBP=%.2f Spec=%.2f Color=%.2f Moire=%.2f Temp=%.2f "
            "Bound=%.2f Depth=%.2f Hist=%.2f Replay=%.2f MiDaS=%.2f "
            "rPPG=%.2f Attention=%.2f ONNX=%s -> %.3f",
            lbp_score, specular_score, color_score, moire_score,
            temporal_score, boundary_score, depth_score, hist_score,
            replay_penalty, midas_score, rppg_score, attention_score,
            f"{onnx_score:.2f}" if onnx_score is not None else "N/A",
            smoothed)

        return smoothed

    def score(self, frame: np.ndarray, face: Any) -> float:
        """Backward-compatible alias for the full 12-layer liveness path."""
        return self.score_full(frame, face)

    # ── Layer 1: LBP Texture ─────────────────────────────────────────

    def _lbp_texture_score(self, roi: np.ndarray) -> float:
        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        lbp = self._compute_lbp(gray)
        # Exclude uncomputed boundary/border pixels
        lbp_inner = lbp[1:-1, 1:-1]

        hist, _ = np.histogram(lbp_inner.ravel(), bins=256, range=(0, 256))
        hist = hist.astype(float)
        hist /= (hist.sum() + 1e-7)

        entropy = -np.sum(hist * np.log2(hist + 1e-7))

        # Variance of LBP — real skin has higher variance
        lbp_var = float(np.var(lbp_inner.astype(np.float32)))

        # Entropy: photos ~3.5, real faces ~6.5
        entropy_score = float(np.clip((entropy - 3.5) / 3.0, 0.0, 1.0))

        # Variance: photos < 1000, real faces > 2000
        var_score = float(np.clip((lbp_var - 1000) / 2000, 0.0, 1.0))

        return entropy_score * 0.7 + var_score * 0.3

    def _compute_lbp(self, gray: np.ndarray) -> np.ndarray:
        rows, cols = gray.shape
        lbp = np.zeros_like(gray)
        offsets = [(-1,-1), (-1,0), (-1,1), (0,1), (1,1), (1,0), (1,-1), (0,-1)]
        center = gray[1:-1, 1:-1].astype(np.int16)

        for bit, (dr, dc) in enumerate(offsets):
            neighbor = gray[1+dr:rows-1+dr, 1+dc:cols-1+dc].astype(np.int16)
            lbp[1:-1, 1:-1] |= ((neighbor >= center).astype(np.uint8) << bit)

        return lbp

    # ── Layer 2: Specular Reflection ─────────────────────────────────

    def _specular_score(self, roi: np.ndarray) -> float:
        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        saturation = hsv[:, :, 1]
        value = hsv[:, :, 2]
        glare_mask = (value > 225) & (saturation < 40)

        glare_fraction = float(np.count_nonzero(glare_mask)) / float(glare_mask.size)
        if glare_fraction < 0.05:
            return 0.9

        ys, xs = np.nonzero(glare_mask)
        if xs.size == 0:
            return 0.9

        spatial_std = float((np.std(xs) + np.std(ys)) * 0.5)

        # Screen: high glare fraction + low spatial spread
        if glare_fraction > 0.15 and spatial_std < 30.0:
            return 0.2

        t = np.clip((glare_fraction - 0.05) / 0.10, 0.0, 1.0)
        score = 0.9 - (0.7 * t)
        if spatial_std >= 30.0:
            score = max(score, 0.65)
        return float(np.clip(score, 0.2, 0.9))

    # ── Layer 3: Color Space Analysis ────────────────────────────────

    def _color_space_score(self, roi: np.ndarray) -> float:
        # Work from the central face crop. The ROI has padding for texture and
        # boundary layers; including hair/background makes skin ratio too harsh.
        h, w = roi.shape[:2]
        y1, y2 = int(h * 0.12), int(h * 0.88)
        x1, x2 = int(w * 0.12), int(w * 0.88)
        core = roi[y1:y2, x1:x2]
        if core.size == 0:
            core = roi

        ycrcb = cv2.cvtColor(core, cv2.COLOR_BGR2YCrCb)
        cr = ycrcb[:, :, 1].astype(np.float32)
        cb = ycrcb[:, :, 2].astype(np.float32)
        hsv = cv2.cvtColor(core, cv2.COLOR_BGR2HSV)
        hue = hsv[:, :, 0]
        sat = hsv[:, :, 1]
        val = hsv[:, :, 2]

        # Skin tone range in YCrCb.
        # Widened for real webcams and diverse skin tones; spoof detection is
        # still carried by texture, moire, ONNX, replay, and temporal layers.
        skin_ycrcb = (cr >= 118) & (cr <= 190) & (cb >= 55) & (cb <= 155)
        skin_hsv = (((hue <= 28) | (hue >= 160)) & (sat >= 18) & (sat <= 210) & (val >= 35))
        skin_mask = skin_ycrcb | skin_hsv
        skin_ratio = float(np.count_nonzero(skin_mask)) / float(skin_mask.size)

        if skin_ratio < 0.10:
            skin_score = 0.35
        elif skin_ratio > 0.85:
            skin_score = 0.70
        else:
            skin_score = float(np.clip(0.45 + (skin_ratio - 0.10) / 0.55, 0.45, 1.0))

        # Chromatic moment analysis
        # Real faces have natural Cr/Cb variance from lighting and skin features
        # Printed/screen faces often have compressed or shifted color distributions
        cr_std = float(np.std(cr))
        cb_std = float(np.std(cb))

        # Real face: cr_std 8-25, cb_std 5-20
        # Printed: often < 5 or > 30 (over-saturated screen)
        cr_var_score = 1.0 - float(np.clip(abs(cr_std - 15) / 15, 0.0, 1.0))
        cb_var_score = 1.0 - float(np.clip(abs(cb_std - 12) / 12, 0.0, 1.0))
        chromatic_score = (cr_var_score + cb_var_score) / 2.0

        # Cross-channel correlation — real skin has consistent Cr-Cb relationship
        cr_flat = cr.flatten()
        cb_flat = cb.flatten()
        if cr_flat.std() > 0 and cb_flat.std() > 0:
            corr = float(np.corrcoef(cr_flat, cb_flat)[0, 1])
            corr_score = float(np.clip(corr * 0.5 + 0.5, 0.2, 1.0))
        else:
            corr_score = 0.3

        score = skin_score * 0.45 + chromatic_score * 0.30 + corr_score * 0.25
        return float(np.clip(score, 0.55, 0.95))

    # ── Layer 4: Moiré/Frequency Analysis ────────────────────────────

    def _moire_score(self, roi: np.ndarray) -> float:
        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY).astype(np.float32)

        # FFT to detect periodic screen artifacts
        f_transform = np.fft.fft2(gray)
        f_shift = np.fft.fftshift(f_transform)
        magnitude = np.log1p(np.abs(f_shift))

        h, w = magnitude.shape
        cy, cx = h // 2, w // 2

        # Exclude DC component and very low frequencies
        r_inner = 5
        r_outer = min(cy, cx) - 1
        y, x = np.ogrid[:h, :w]
        dist = np.sqrt((x - cx)**2 + (y - cy)**2)
        ring_mask = (dist >= r_inner) & (dist <= r_outer)

        ring_values = magnitude[ring_mask]
        if ring_values.size == 0:
            return 0.7

        # Screen Moiré creates periodic spikes in frequency domain
        mean_mag = float(np.mean(ring_values))
        std_mag = float(np.std(ring_values))

        if std_mag < 1e-6:
            return 0.7

        # Peak-to-mean ratio — high ratio indicates periodic artifacts
        max_mag = float(np.max(ring_values))
        peak_ratio = (max_mag - mean_mag) / std_mag

        # Screens typically have peak_ratio > 8, real faces < 5
        if peak_ratio > 10:
            return 0.15
        elif peak_ratio > 7:
            return 0.4
        elif peak_ratio < 4:
            return 0.9
        else:
            return float(np.clip(1.0 - (peak_ratio - 4) / 6, 0.3, 0.9))

    # ── Layer 5: Temporal Blink Detection ────────────────────────────
    # Uses eye-region pixel intensity tracking instead of EAR
    # (InsightFace 5-point landmarks only give eye centers, not eyelid points)

    def _temporal_blink_score(self, frame: np.ndarray, face: Any) -> float:
        kps = getattr(face, "kps", None)
        if kps is None or len(kps) < 2:
            return 0.5

        # Track face center for micro-movement detection
        bbox = face.bbox
        fc_x = float(bbox[0] + bbox[2]) / 2.0
        fc_y = float(bbox[1] + bbox[3]) / 2.0
        self._face_center_history.append((fc_x, fc_y))

        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)

        # Extract eye region patches around eye center landmarks
        left_eye = kps[0]
        right_eye = kps[1]

        # Eye patch size proportional to inter-eye distance
        eye_dist = float(np.sqrt((left_eye[0] - right_eye[0])**2 +
                                  (left_eye[1] - right_eye[1])**2))
        patch_h = max(int(eye_dist * 0.25), 6)
        patch_w = max(int(eye_dist * 0.35), 8)

        left_brightness = self._eye_patch_brightness(gray, left_eye, patch_w, patch_h)
        right_brightness = self._eye_patch_brightness(gray, right_eye, patch_w, patch_h)

        if left_brightness is None or right_brightness is None:
            return 0.5

        # Average eye brightness — drops during blink (eyelid occludes iris)
        avg_brightness = (left_brightness + right_brightness) / 2.0
        self._eye_brightness_history.append(avg_brightness)

        if self._blink_cooldown > 0:
            self._blink_cooldown -= 1

        # Blink detection: brightness drops then recovers
        if len(self._eye_brightness_history) >= 3 and self._blink_cooldown == 0:
            vals = list(self._eye_brightness_history)
            current = vals[-1]
            prev = vals[-2]
            before = vals[-3]

            # Detect blink pattern: high -> low -> high
            if not self._in_blink and prev < before * 0.85 and prev < current * 0.85:
                # Completed blink (dip and recovery detected)
                self._blink_count += 1
                self._last_blink_frame = self._frame_index
                self._blink_cooldown = 5  # Prevent double-counting
                self._in_blink = False
                logger.debug("Blink detected (#%d)", self._blink_count)
            elif current < prev * 0.82:
                self._in_blink = True
            elif current > prev * 1.1:
                self._in_blink = False

        # Score based on blink evidence and micro-movement
        blink_score = 0.5
        if self._blink_count >= 1:
            frames_since_blink = self._frame_index - self._last_blink_frame
            if frames_since_blink <= 60:
                blink_score = 0.95
            elif frames_since_blink <= 120:
                blink_score = 0.8
            else:
                blink_score = 0.6

        # Micro-movement: photos/video have unnaturally stable face position
        movement_score = self._micro_movement_score()

        return blink_score * 0.6 + movement_score * 0.4

    def _eye_patch_brightness(self, gray: np.ndarray, eye_center, pw: int, ph: int) -> Optional[float]:
        h, w = gray.shape
        cx, cy = int(eye_center[0]), int(eye_center[1])
        x1 = max(0, cx - pw)
        x2 = min(w, cx + pw)
        y1 = max(0, cy - ph)
        y2 = min(h, cy + ph)
        if x2 <= x1 or y2 <= y1:
            return None
        patch = gray[y1:y2, x1:x2]
        # Weight upper half more (eyelid covers from top)
        mid = patch.shape[0] // 2
        upper = float(patch[:mid, :].mean()) if mid > 0 else float(patch.mean())
        lower = float(patch[mid:, :].mean())
        return upper * 0.6 + lower * 0.4

    def _micro_movement_score(self) -> float:
        if len(self._face_center_history) < 10:
            return 0.5
        centers = np.array(list(self._face_center_history))
        # Frame-to-frame displacement
        diffs = np.diff(centers, axis=0)
        displacements = np.sqrt(diffs[:, 0]**2 + diffs[:, 1]**2)
        mean_disp = float(np.mean(displacements))
        std_disp = float(np.std(displacements))

        # Real face: natural micro-sway, mean_disp 0.5-5px, non-zero std
        # Photo: near-zero displacement (static mount) OR very uniform (video replay)
        if mean_disp < 0.1:
            return 0.2  # Completely static — likely photo
        if std_disp < 0.05 and mean_disp > 0.3:
            return 0.3  # Uniform motion — possible video replay (panning phone)
        if mean_disp > 15:
            return 0.4  # Too much movement — shaking phone with photo

        return float(np.clip(0.5 + std_disp * 0.3, 0.5, 0.95))

    # ── Layer 6: Face Boundary Analysis ──────────────────────────────

    def _boundary_score(self, frame: np.ndarray, face: Any) -> float:
        bbox = face.bbox
        x1, y1, x2, y2 = [int(v) for v in bbox]
        h, w = frame.shape[:2]

        # Expand bbox outward to check for photo/screen edges
        expand = int((x2 - x1) * 0.4)
        ox1 = max(0, x1 - expand)
        oy1 = max(0, y1 - expand)
        ox2 = min(w, x2 + expand)
        oy2 = min(h, y2 + expand)

        outer_roi = frame[oy1:oy2, ox1:ox2]
        if outer_roi.size == 0:
            return 0.7

        gray = cv2.cvtColor(outer_roi, cv2.COLOR_BGR2GRAY)
        edges = cv2.Canny(gray, 50, 150)

        # Hough line detection — photos held up have strong straight edges
        lines = cv2.HoughLinesP(edges, 1, np.pi / 180, threshold=40,
                                minLineLength=30, maxLineGap=10)

        if lines is None:
            return 0.9  # No strong lines — likely real

        # Count only rectangle-like border lines. The old version counted any
        # long scene edge, so shelves/doors/background geometry could look like
        # a held photo. A spoof frame should show border evidence on multiple
        # sides of the expanded face crop.
        roi_h, roi_w = outer_roi.shape[:2]
        min_dim = min(roi_h, roi_w)
        border_margin = max(12, int(min_dim * 0.12))
        long_lines = 0
        sides = {"top": False, "bottom": False, "left": False, "right": False}

        for line in lines:
            x1l, y1l, x2l, y2l = line[0]
            dx = float(x2l - x1l)
            dy = float(y2l - y1l)
            length = float(np.sqrt(dx * dx + dy * dy))
            if length <= min_dim * 0.38:
                continue

            long_lines += 1
            angle = abs(float(np.degrees(np.arctan2(dy, dx))))
            angle = min(angle, 180.0 - angle)

            if angle <= 12.0:
                avg_y = (float(y1l) + float(y2l)) * 0.5
                if avg_y <= border_margin:
                    sides["top"] = True
                elif avg_y >= roi_h - border_margin:
                    sides["bottom"] = True
            elif abs(angle - 90.0) <= 12.0:
                avg_x = (float(x1l) + float(x2l)) * 0.5
                if avg_x <= border_margin:
                    sides["left"] = True
                elif avg_x >= roi_w - border_margin:
                    sides["right"] = True

        side_count = sum(1 for present in sides.values() if present)
        if side_count >= 4:
            return 0.2  # Rectangular frame detected — likely photo/phone
        if side_count == 3:
            return 0.45
        if side_count == 2 and long_lines >= 4:
            return 0.65
        if long_lines >= 6:
            return 0.72  # busy background: weak signal, not a spoof verdict
        return 0.85

    # ── Layer 7: ONNX Anti-Spoof Model ───────────────────────────────

    def _onnx_antispoof_score(self, roi: np.ndarray) -> Optional[float]:
        """
        MiniFASNetV2 anti-spoof inference.

        Model: minifasv2_128.onnx (facenox/face-antispoof-onnx)
        Input:  [1, 3, H, W] float32  — RGB, normalized to [0, 1]
        Output: [1, 2] float32        — [real_logit, spoof_logit]

        The model uses Fourier-transform auxiliary loss during training,
        making it robust against frequency-domain spoofing attacks
        (printed photos with visible patterns, screen glare artifacts).
        """
        if self._antispoof_session is None:
            return None

        try:
            h = self._antispoof_h
            w = self._antispoof_w
            input_name = self._antispoof_input_name

            # Resize ROI to model's expected input size
            resized = cv2.resize(roi, (w, h), interpolation=cv2.INTER_LINEAR)

            # Convert BGR→RGB, normalize [0,255]→[0,1], add batch dim
            rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0

            # HWC → CHW → NCHW
            chw  = np.transpose(rgb, (2, 0, 1))
            blob = np.expand_dims(chw, axis=0)  # [1, 3, H, W]

            # Run inference
            outputs = self._antispoof_session.run(None, {input_name: blob})
            logits  = outputs[0][0]  # [2] — bundled model: [real, spoof]

            # Softmax
            exp_logits = np.exp(logits - np.max(logits))
            probs = exp_logits / exp_logits.sum()
            self._last_onnx_idx0 = float(probs[0])
            self._last_onnx_idx1 = float(probs[1]) if len(probs) > 1 else float("nan")

            # Some MiniFASNetV2 exports use index 1 = real, index 0 = spoof.
            # HOWEVER — our bundled antispoof_minifasv2.onnx uses the opposite convention
            # (confirmed by diagnostic: real face scores ~0.01 at index 1, ~0.99 at index 0).
            # So index 0 = real for THIS model. Do not flip this without rerunning
            # the per-layer diagnostic against the exact bundled ONNX file.
            if len(probs) >= 2:
                real_prob = float(probs[0])  # index 0 = real in antispoof_minifasv2.onnx
            else:
                real_prob = float(probs[0])

            self._onnx_score_history.append(real_prob)
            if len(self._onnx_score_history) >= 3:
                real_prob = float(np.median(self._onnx_score_history))

            logger.debug("ONNX antispoof: real=%.3f spoof=%.3f (idx0=%.3f idx1=%.3f)",
                         real_prob, 1.0 - real_prob, self._last_onnx_idx0,
                         self._last_onnx_idx1 if len(probs) > 1 else 0.0)
            return float(np.clip(real_prob, 0.0, 1.0))

        except Exception as e:
            # B-029 FIX: do NOT null the session on single-frame failure.
            # Attacker could trigger one ONNX error to permanently disable Layer 7.
            self._onnx_consecutive_failures += 1
            if self._onnx_consecutive_failures >= 5:
                logger.warning("ONNX anti-spoof: %d consecutive failures — model may be broken: %s",
                               self._onnx_consecutive_failures, e)
            else:
                logger.debug("ONNX inference failed this frame (retry next): %s", e)
            return None  # Skip this frame only — session stays alive

    # ── ROI Extraction ───────────────────────────────────────────────

    def _extract_roi(self, frame: np.ndarray, face: Any) -> Optional[np.ndarray]:
        try:
            x1, y1, x2, y2 = [int(v) for v in face.bbox]
            h, w = frame.shape[:2]
            box_w = max(1, x2 - x1)
            box_h = max(1, y2 - y1)

            # Match the upstream MiniFASNet preprocessing: expanded square face
            # crop with reflected borders. Resizing a rectangular crop directly
            # to 128x128 distorts the face and can flip real faces to spoof.
            crop_size = int(max(box_w, box_h) * 1.5)
            if crop_size <= 1:
                return None

            center_x = (x1 + x2) * 0.5
            center_y = (y1 + y2) * 0.5
            crop_x1 = int(center_x - crop_size * 0.5)
            crop_y1 = int(center_y - crop_size * 0.5)
            crop_x2 = crop_x1 + crop_size
            crop_y2 = crop_y1 + crop_size

            src_x1 = max(0, crop_x1)
            src_y1 = max(0, crop_y1)
            src_x2 = min(w, crop_x2)
            src_y2 = min(h, crop_y2)
            if src_x2 <= src_x1 or src_y2 <= src_y1:
                return None

            roi = frame[src_y1:src_y2, src_x1:src_x2]
            top = max(0, -crop_y1)
            left = max(0, -crop_x1)
            bottom = max(0, crop_y2 - h)
            right = max(0, crop_x2 - w)
            if top or bottom or left or right:
                roi = cv2.copyMakeBorder(
                    roi, top, bottom, left, right, cv2.BORDER_REFLECT_101
                )

            interpolation = cv2.INTER_LANCZOS4 if crop_size < 128 else cv2.INTER_AREA
            roi = cv2.resize(roi, (128, 128), interpolation=interpolation)
            return roi
        except Exception as e:
            logger.error("ROI extraction failed: %s", e)
            return None

    # ── Layer 8: Depth Geometry Estimation ────────────────────────────
    # Uses ratios between facial landmarks to detect flat images.
    # Real 3D faces produce varying ratios as head moves;
    # flat photos/screens keep ratios constant.

    def _depth_geometry_score(self, face: Any) -> float:
        kps = getattr(face, "kps", None)
        if kps is None or len(kps) < 5:
            return 0.5

        left_eye = kps[0]
        right_eye = kps[1]
        nose = kps[2]
        left_mouth = kps[3]
        right_mouth = kps[4]

        eye_dist = float(np.sqrt((left_eye[0] - right_eye[0])**2 +
                                  (left_eye[1] - right_eye[1])**2))
        if eye_dist < 1.0:
            return 0.3

        # Compute geometric ratios that vary with head pose
        nose_to_left = float(np.sqrt((nose[0] - left_eye[0])**2 +
                                      (nose[1] - left_eye[1])**2))
        nose_to_right = float(np.sqrt((nose[0] - right_eye[0])**2 +
                                       (nose[1] - right_eye[1])**2))
        mouth_width = float(np.sqrt((left_mouth[0] - right_mouth[0])**2 +
                                     (left_mouth[1] - right_mouth[1])**2))

        # Asymmetry ratio: nose offset from eye midline
        asymmetry = abs(nose_to_left - nose_to_right) / eye_dist
        # Vertical proportion: eye-to-nose vs eye-to-mouth
        eye_mid_y = (left_eye[1] + right_eye[1]) / 2.0
        mouth_mid_y = (left_mouth[1] + right_mouth[1]) / 2.0
        upper_face = abs(nose[1] - eye_mid_y)
        lower_face = abs(mouth_mid_y - nose[1])
        vert_ratio = upper_face / (lower_face + 1e-6)
        # Mouth-to-eye width ratio
        width_ratio = mouth_width / eye_dist

        ratios = [asymmetry, vert_ratio, width_ratio]
        self._landmark_ratios.append(ratios)

        if len(self._landmark_ratios) < 5:
            return 0.5

        # Real faces: ratios vary naturally as head micro-sways
        # Photos/screens: ratios are nearly constant
        ratios_arr = np.array(list(self._landmark_ratios))
        ratio_stds = np.std(ratios_arr, axis=0)
        mean_variance = float(np.mean(ratio_stds))

        if mean_variance < 0.003:
            return 0.2  # Too rigid — likely flat image
        if mean_variance < 0.008:
            return 0.5
        if mean_variance > 0.12:
            return 0.45  # Very erratic — shaking a phone or unstable detector
        if mean_variance > 0.05:
            return 0.62  # Webcam landmark jitter: weak, not decisive, evidence
        return float(np.clip(0.55 + mean_variance * 10, 0.55, 0.95))

    # ── Layer 9: Color Histogram Temporal Consistency ─────────────────
    # Real faces have natural micro-variations in color over time.
    # Screens/photos show unnatural color stability or periodic patterns.

    def _histogram_consistency_score(self, roi: np.ndarray) -> float:
        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        hist = cv2.calcHist([hsv], [0, 1], None, [18, 8],
                            [0, 180, 0, 256]).flatten().astype(np.float32)
        hist /= (hist.sum() + 1e-7)
        self._hist_history.append(hist)

        if len(self._hist_history) < 5:
            return 0.60

        # Compare consecutive histograms
        similarities = []
        hists = list(self._hist_history)
        for i in range(1, len(hists)):
            sim = float(cv2.compareHist(hists[i-1], hists[i], cv2.HISTCMP_CORREL))
            similarities.append(sim)

        mean_sim = float(np.mean(similarities))
        std_sim = float(np.std(similarities))

        # Real face in normal lighting: mean_sim typically 0.90-0.98.
        # Spoof signals require BOTH near-perfect stability AND near-zero jitter.
        # A real face in a stable environment can have high mean_sim but will
        # still show std_sim > 0.001 from natural micro-movement and lighting.
        if mean_sim > 0.999 and std_sim < 0.0005:
            return 0.45  # Near-perfect stability + zero variance = suspicious, not decisive
        if mean_sim > 0.996 and std_sim < 0.001:
            return 0.55  # Very suspicious but not conclusive alone
        if mean_sim < 0.70:
            return 0.55  # Too much variation — screen flicker or rapid movement
        jitter_score = float(np.clip(std_sim / 0.006, 0.0, 1.0))
        variation_score = float(np.clip((1.0 - mean_sim) / 0.08, 0.0, 1.0))
        return float(np.clip(0.62 + jitter_score * 0.20 + variation_score * 0.13, 0.55, 0.95))

    def _pose(self, roi: np.ndarray) -> np.ndarray:
        # Area averaging, then differences: sensor noise cancels. Scaling to a fixed
        # mean makes a lamp or screen getting brighter not count as movement.
        # Sign bits alone (a dHash) flip with noise wherever skin is flat.
        cells = cv2.resize(cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY).astype(np.float32), (9, 8),
                           interpolation=cv2.INTER_AREA)
        return np.diff(cells * (128.0 / max(float(cells.mean()), 1.0)), axis=1).ravel()

    def _changed_cells(self, poses: np.ndarray, pose: np.ndarray) -> np.ndarray:
        return (np.abs(poses - pose) > self._MOTION_LEVELS).sum(axis=-1)

    def _hamming_distance(self, h1: bytes, h2: bytes) -> int:
        return (int.from_bytes(h1, "little") ^ int.from_bytes(h2, "little")).bit_count()

    @property
    def similar_crops(self) -> bool:
        """Unchanged for too long to count: ask the person to move, do not punish."""
        return getattr(self, "_current_crop_repeated", False)

    @property
    def identical_crop(self) -> bool:
        return getattr(self, "_previous_crop_comparison", "") == "identical"

    # ── Anti-Replay: Frame Fingerprint Deduplication ──────────────────
    # Detects video loop attacks by comparing frame hashes.

    def _flag_repeated_frames(self, mode: str) -> None:
        self._replay_flagged_at = time.monotonic()
        logger.warning(
            "Repeated face crops: mode=%s previous_crop=%s hold_s=%d cause=%s still=%d",
            mode, getattr(self, "_previous_crop_comparison", "unknown"), self.replay_hold_seconds(),
            getattr(self, "_replay_cause", "") or "unknown", getattr(self, "_duplicate_frame_count", 0),
        )

    def _replay_detection(self, roi: np.ndarray) -> float:
        pose = self._pose(roi)
        self.ambiguous_crop = False
        # Horizontal contrasts alone cannot distinguish very different
        # vertical patterns. Corroborate against the *matching historical crop*,
        # not just the immediately preceding one (loops are non-consecutive).
        small = cv2.cvtColor(cv2.resize(roi, (16, 16), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
        structure = np.packbits(small > small.mean()).tobytes()

        diff_val = None
        comparison = "not_comparable"
        last = getattr(self, "_last_raw_roi", None)
        if last is not None and last.shape == roi.shape:
            diff_val = cv2.norm(roi, last, cv2.NORM_L1) / roi.size
            comparison = "identical" if diff_val == 0 else "different"
        self._clear_last_raw_roi()
        self._previous_crop_comparison = comparison
        self._last_raw_roi = roi.copy()
        self._last_diff = diff_val
        self._frozen_frames = (getattr(self, "_frozen_frames", 0) + 1
                               if comparison == "identical" else 0)

        # A sensor does not deliver the same bytes twice. An earlier crop coming
        # back (other than the one just seen, counted above) is injected footage.
        digests = getattr(self, "_crop_digests", None)
        if digests is None:
            digests = self._crop_digests = deque(maxlen=900)
        digest = hashlib.blake2b(roi.tobytes(), digest_size=16).digest()
        self._recurrences = getattr(self, "_recurrences", 0) + (
            comparison != "identical" and digest in digests)
        digests.append(digest)

        # Compare with recent crops only. Counting matches against the whole
        # history, which outlives an attempt, made any still person a "replay".
        hashes = getattr(self, "_frame_hashes", None)
        if hashes is None:
            hashes = self._frame_hashes = deque(maxlen=300)
        recent = list(itertools.islice(reversed(hashes), self._STATIC_WINDOW))
        coarse = []
        if recent:
            changed = self._changed_cells(np.stack([entry[0] for entry in recent]), pose)
            coarse = [entry for entry, cells in zip(recent, changed) if cells < self._STILL_CELLS]
        hashes.append((pose, structure))
        self._capture_frames = getattr(self, "_capture_frames", 0) + 1
        novel = not coarse
        self._motion_run = getattr(self, "_motion_run", 0) + 1 if novel else 0
        self._loop_period = self._loop_period_frames(hashes)

        cause = ("frozen" if self._frozen_frames >= self._FROZEN_HOLD
                 else "recurrence" if self._recurrences >= self._RECURRENCE_HOLD
                 else "loop" if self._loop_period else "")
        if cause:
            self._replay_cause = cause
            self._duplicate_frame_count += 1
            return 0.1

        if (coarse and comparison != "identical" and not self.replay_flagged_this_session()
                and small.std() >= 8
                and all(self._hamming_distance(entry[1], structure) > 64 for entry in coarse)):
            # A gross disagreement is inconclusive, never evidence of life.
            # Neither increase nor forgive the still count.
            self.ambiguous_crop = True
            return 0.5

        # Something moved, so an earlier still stretch is not held against this crop.
        # After such a stretch one odd frame is not enough: a nudged photo or a
        # slideshow gives exactly one. A new capture may differ from the last one.
        if novel and (not self._duplicate_frame_count or self._motion_run >= 2
                      or self._capture_frames == 1):
            self._duplicate_frame_count = 0
            return 0.95

        self._duplicate_frame_count += 1
        self._current_crop_repeated = (self.reject_still_crops
                                       and self._duplicate_frame_count > self._STATIC_EVIDENCE)
        # A tripped hold is never relaxed by sensor noise.
        if self.replay_flagged_this_session():
            return 0.1
        if self._frozen_frames:   # cameras occasionally repeat a buffer
            return 0.8 if self._frozen_frames <= 2 else 0.5
        if not self.reject_still_crops:
            return 0.95
        if self._duplicate_frame_count <= 2:
            return 0.85
        if self._duplicate_frame_count <= self._STATIC_EVIDENCE:
            return 0.8
        return 0.5

    def _loop_period_frames(self, hashes) -> int:
        """Period of a moving sequence that repeats within this capture, else 0.

        Catches a looping clip filmed by a real camera, where noise rules out a
        byte-exact match. A still scene has no distinct poses and never qualifies.
        Best effort: a clip whose period is not a whole number of frames can pass.
        """
        run = self._LOOP_RUN
        span = min(getattr(self, "_capture_frames", 0), len(hashes), run + self._LOOP_MAX_PERIOD)
        if span < run + self._LOOP_MIN_PERIOD:
            return 0
        newest = np.stack([entry[0] for entry in itertools.islice(reversed(hashes), span)])
        tail = newest[:run]
        distinct: list[np.ndarray] = []
        for pose in tail:
            if not distinct or self._changed_cells(np.stack(distinct), pose).min() >= self._LOOP_POSE_CELLS:
                distinct.append(pose)
        # Box jitter on a still head gives one usual pose and a few stray ones.
        # A clip that is really moving has no pose filling a third of the tail.
        if len(distinct) < 3 or max(int((self._changed_cells(tail, pose) < self._STILL_CELLS).sum())
                                    for pose in tail) > run // 3:
            return 0
        for period in range(self._LOOP_MIN_PERIOD, span - run + 1):
            if not self._same_run(newest[period:period + run], tail):
                continue
            # Rocking back and forth also has a period, but it retraces its path
            # in reverse, which a clip playing forwards never does.
            backwards = any(self._same_run(newest[start:start + run][::-1], tail)
                            for start in range(1, min(period, span - run) + 1))
            return 0 if backwards else period
        return 0

    def _same_run(self, poses: np.ndarray, tail: np.ndarray) -> bool:
        """Frame by frame the same, allowing one miss."""
        return int((self._changed_cells(poses, tail) >= self._STILL_CELLS).sum()) <= 1

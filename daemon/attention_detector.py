"""
attention_detector.py — MediaPipe iris gaze VARIABILITY detector.

PURPOSE: Detect a live person vs a static photo/video.
  - Static photo: iris position never changes → std_dev ≈ 0.0 → LOW score
  - Real person working: eyes shift constantly while reading → std_dev > 0.01 → HIGH score

WHAT WE DO NOT DO:
  - We do NOT penalise looking away from the camera.
  - The user is sitting at their computer looking at the screen, not the lens.
    Penalising this would make the system unusable in normal working conditions.
  - The ONNX MiniFASNet + other 10 layers handle photo/video spoof detection.
    This layer adds the specific signal: are these eyes MOVING over time?

SECONDARY SIGNAL: blink detection via Eye Aspect Ratio (EAR).
  Real faces blink every 3-5 seconds. Static photos never blink.
"""
import cv2
import math
import numpy as np
import logging
from collections import deque
from typing import Any

logger = logging.getLogger("MajestyGuard.Attention")

# MediaPipe landmark indices
_LEFT_IRIS   = 468
_RIGHT_IRIS  = 473
_L_EAR_V     = [(159, 145), (158, 153)]
_L_EAR_H     = (33, 133)
_R_EAR_V     = [(386, 374), (385, 380)]
_R_EAR_H     = (362, 263)

# Gaze variability thresholds (in normalised eye-width units)
_MIN_STD_LIVE   = 0.008   # real person working: std > this (eyes shift while reading)
_SPOOF_STD_MAX  = 0.002   # static photo: std below this
_HISTORY_LEN    = 45      # frames of iris history (~3 seconds at 15 FPS)

# EAR blink threshold
_EAR_BLINK_THRESH = 0.18


class AttentionDetector:
    def __init__(self):
        self._mesh   = None
        self._ready  = False

        # Iris position history — (x, y) normalised per-eye
        self._iris_x_hist: deque[float] = deque(maxlen=_HISTORY_LEN)
        self._iris_y_hist: deque[float] = deque(maxlen=_HISTORY_LEN)
        self._kps_gaze_hist: deque[tuple[float, float]] = deque(maxlen=_HISTORY_LEN)

        # Blink tracking
        self._blink_hist: deque[bool] = deque(maxlen=_HISTORY_LEN)
        self._blink_count    = 0
        self._was_blinking   = False
        self._frames_watched = 0

        try:
            import mediapipe as mp
            self._mesh = mp.solutions.face_mesh.FaceMesh(
                static_image_mode=False,
                max_num_faces=1,
                refine_landmarks=True,        # enables iris landmarks 468-477
                min_detection_confidence=0.5,
                min_tracking_confidence=0.5,
            )
            self._ready = True
            logger.info("AttentionDetector ready (gaze variability mode)")
        except Exception as e:
            logger.warning("MediaPipe unavailable — attention layer disabled: %s", e)

    # ── Public API ────────────────────────────────────────────────────

    def score(self, frame: np.ndarray, face: Any = None) -> float:
        """
        Returns 0.0–1.0.
          ≥ 0.70 → live person (eyes moving and/or blinking)
          ≤ 0.35 → suspicious (eyes never move — possible static photo)
          0.5    → neutral (not enough history yet, or MediaPipe unavailable)
        """
        if not self._ready or self._mesh is None:
            if face is not None:
                return self._score_kps_gaze(face)
            return 0.5   # neutral — don't penalise if MediaPipe is unavailable

        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        result = self._mesh.process(rgb)

        if not result.multi_face_landmarks or len(result.multi_face_landmarks) != 1:
            self.reset()
            if face is not None:
                return self._score_kps_gaze(face)
            return 0.5   # no face — neutral, not a penalty

        lm = result.multi_face_landmarks[0].landmark
        aspect = frame.shape[0] / frame.shape[1]
        iris_x, iris_y = self._iris_position(lm, aspect)
        if iris_x is None:
            self.reset()
            return 0.5
        ear = self._ear(lm, aspect)
        if not math.isfinite(ear):
            self.reset()
            return 0.5
        self._iris_x_hist.append(iris_x)
        self._iris_y_hist.append(iris_y)
        self._frames_watched = len(self._iris_x_hist)
        is_blinking = ear < _EAR_BLINK_THRESH
        self._blink_hist.append(self._was_blinking and not is_blinking)
        self._blink_count = sum(self._blink_hist)
        self._was_blinking = is_blinking

        # ── Score computation ─────────────────────────────────────────
        return self._compute_score()

    # ── Internal ──────────────────────────────────────────────────────

    def _iris_position(self, lm, aspect=1.0):
        """
        Compute mean iris position normalised by eye width.
        Returns (x, y) or (None, None) if landmarks missing.
        """
        try:
            # Project onto each eye's own axes in square-pixel units. Image
            # translation, roll and zoom must not look like eye movement.
            positions = []
            for center, (start, end) in ((_LEFT_IRIS, _L_EAR_H), (_RIGHT_IRIS, _R_EAR_H)):
                iris, a, b = lm[center], lm[start], lm[end]
                dx, dy = b.x - a.x, (b.y - a.y) * aspect
                width_sq = dx * dx + dy * dy
                if not math.isfinite(width_sq) or width_sq < 1e-10:
                    return None, None
                ox = iris.x - (a.x + b.x) * .5
                oy = (iris.y - (a.y + b.y) * .5) * aspect
                x = (ox * dx + oy * dy) / width_sq
                y = (oy * dx - ox * dy) / width_sq
                if not (abs(x) <= .65 and abs(y) <= .65):
                    return None, None
                positions.append((x, y))
            (lx, ly), (rx, ry) = positions
            return (lx + rx) * .5, (ly + ry) * .5
        except (AttributeError, IndexError, TypeError, ValueError):
            return None, None

    def _ear(self, lm, aspect=1.0) -> float:
        """Eye Aspect Ratio — averaged left + right."""
        def distance(a, b):
            return math.hypot(lm[a].x - lm[b].x, (lm[a].y - lm[b].y) * aspect)

        def _single(v_pairs, h_pair):
            v_sum = sum(distance(a, b) for a, b in v_pairs)
            h = distance(*h_pair)
            if h < 1e-5:
                return math.nan
            return v_sum / (len(v_pairs) * h)

        l = _single(_L_EAR_V, _L_EAR_H)
        r = _single(_R_EAR_V, _R_EAR_H)
        return (l + r) / 2

    def _compute_score(self) -> float:
        n = len(self._iris_x_hist)

        # ── Not enough frames yet — return neutral ────────────────────
        if n < 8:
            return 0.5

        # ── Gaze variability score ────────────────────────────────────
        # Standard deviation of iris position across recent frames.
        # A real person's gaze wanders; a photo's iris is perfectly still.
        xs = np.array(self._iris_x_hist)
        ys = np.array(self._iris_y_hist)
        std = float(np.mean([np.std(xs), np.std(ys)]))
        if not math.isfinite(std):
            return 0.5

        if std >= _MIN_STD_LIVE:
            variability_score = 1.0
        elif std <= _SPOOF_STD_MAX:
            variability_score = 0.2   # completely still eyes → likely photo
        else:
            # Linear interpolation between spoof and live thresholds
            variability_score = 0.2 + 0.8 * (
                (std - _SPOOF_STD_MAX) / (_MIN_STD_LIVE - _SPOOF_STD_MAX)
            )

        # ── Blink score ────────────────────────────────────────────────
        # Blink evidence expires with the corresponding gaze window.
        if self._frames_watched >= _HISTORY_LEN:
            blink_score = 1.0 if self._blink_count else 0.4
        else:
            blink_score = 0.5            # not enough frames — neutral

        # ── Combined: variability is primary, blink is supplementary ──
        final = variability_score * 0.70 + blink_score * 0.30

        logger.debug(
            "Attention: std=%.4f var_score=%.3f blinks=%d blink_score=%.3f → %.3f",
            std, variability_score, self._blink_count, blink_score, final
        )
        return float(np.clip(final, 0.0, 1.0))

    def _score_kps_gaze(self, face: Any) -> float:
        kps = getattr(face, "kps", None)
        if kps is None or len(kps) < 5:
            return 0.5
        try:
            pts = np.asarray(kps, dtype=np.float32)
            if pts.ndim != 2 or pts.shape[0] < 5 or pts.shape[1] < 2 or not np.all(np.isfinite(pts)):
                return 0.5
            left_eye, right_eye, nose = pts[0], pts[1], pts[2]
            eye_w = float(np.linalg.norm(right_eye - left_eye))
            if not math.isfinite(eye_w) or eye_w < 1.0:
                return 0.5
            eye_mid = (left_eye + right_eye) * 0.5
            gx = float((nose[0] - eye_mid[0]) / eye_w)
            gy = float((nose[1] - eye_mid[1]) / eye_w)
            if not (math.isfinite(gx) and math.isfinite(gy)):
                return 0.5
            self._kps_gaze_hist.append((gx, gy))
            if len(self._kps_gaze_hist) < 8:
                return 0.5
            arr = np.array(self._kps_gaze_hist)
            std = float(np.mean([np.std(arr[:, 0]), np.std(arr[:, 1])]))
            if not math.isfinite(std):
                return 0.5
            # Five face landmarks describe pose, not iris motion.
            return 0.35 if std <= 0.0015 else 0.5
        except Exception:
            return 0.5

    def reset(self) -> None:
        self._iris_x_hist.clear()
        self._iris_y_hist.clear()
        self._kps_gaze_hist.clear()
        self._blink_hist.clear()
        self._blink_count    = 0
        self._was_blinking   = False
        self._frames_watched = 0

    def close(self) -> None:
        """Release MediaPipe resources."""
        self.reset()
        if self._mesh is not None:
            try:
                self._mesh.close()
            except Exception:
                pass
            self._mesh  = None
            self._ready = False

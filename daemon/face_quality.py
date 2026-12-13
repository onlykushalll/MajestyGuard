"""Shared face quality heuristics for enrollment and recognition.

These metrics are not authentication evidence by themselves. They decide
whether a frame is trustworthy enough to feed into recognition consensus.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any

import cv2
import numpy as np


@dataclass(frozen=True)
class FaceQuality:
    score: float
    det_score: float
    sharpness: float
    sharp_score: float
    illumination_mean: float
    illumination_score: float
    size_score: float
    height_frac: float
    center_offset: float


def visible_face_box(frame: np.ndarray, face: Any) -> tuple[float, float, float, float] | None:
    """Clip detector coordinates before slicing: negative ends wrap in NumPy."""
    try:
        x1, y1, x2, y2 = map(float, face.bbox)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None
    if not all(map(math.isfinite, (x1, y1, x2, y2))):
        return None
    h, w = frame.shape[:2]
    x1, y1 = max(0.0, x1), max(0.0, y1)
    x2, y2 = min(float(w), x2), min(float(h), y2)
    if x2 - x1 <= 1 or y2 - y1 <= 1:
        return None
    return x1, y1, x2, y2


def measure_face_quality(frame: np.ndarray, face: Any) -> FaceQuality:
    """Estimate if a detected face is sharp, lit, foreground-sized, and centered."""
    try:
        det_score = float(getattr(face, "det_score", 0.75))
    except (TypeError, ValueError, OverflowError):
        return _empty_quality(0.0)
    if not 0.0 <= det_score <= 1.0:
        return _empty_quality(0.0)
    h, w = frame.shape[:2]
    box = visible_face_box(frame, face)
    if box is None:
        return _empty_quality(det_score)
    x1, y1, x2, y2 = box
    box_w, box_h = x2 - x1, y2 - y1
    ix1, iy1, ix2, iy2 = map(round, box)
    roi = frame[iy1:iy2, ix1:ix2]
    if roi.size == 0:
        return _empty_quality(det_score)

    gray = cv2.cvtColor(cv2.resize(roi, (64, 64)), cv2.COLOR_BGR2GRAY)
    sharpness = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    sharp_score = float(np.clip(sharpness / 400.0, 0.0, 1.0))

    ycrcb = cv2.cvtColor(roi, cv2.COLOR_BGR2YCrCb)
    illumination_mean = float(np.mean(ycrcb[:, :, 0]))
    if 75.0 <= illumination_mean <= 185.0:
        illumination_score = 1.0
    elif illumination_mean < 75.0:
        illumination_score = float(np.clip(illumination_mean / 75.0, 0.0, 1.0))
    else:
        illumination_score = float(np.clip((255.0 - illumination_mean) / 70.0, 0.0, 1.0))

    face_area = box_w * box_h
    size_score = float(np.clip(face_area / ((h * w + 1.0) * 0.15), 0.0, 1.0))
    height_frac = float(box_h / max(1.0, float(h)))

    face_center_x = (x1 + x2) / 2.0
    face_center_y = (y1 + y2) / 2.0
    dist_x = abs(face_center_x - w / 2.0) / max(1.0, w / 2.0)
    dist_y = abs(face_center_y - h / 2.0) / max(1.0, h / 2.0)
    center_offset = float(np.clip((dist_x + dist_y) / 2.0, 0.0, 1.0))
    center_score = 1.0 - center_offset

    score = float(
        det_score * 0.30
        + sharp_score * 0.25
        + illumination_score * 0.20
        + size_score * 0.15
        + center_score * 0.10
    )
    return FaceQuality(
        score=score,
        det_score=det_score,
        sharpness=sharpness,
        sharp_score=sharp_score,
        illumination_mean=illumination_mean,
        illumination_score=illumination_score,
        size_score=size_score,
        height_frac=height_frac,
        center_offset=center_offset,
    )


def _empty_quality(det_score: float) -> FaceQuality:
    return FaceQuality(
        score=0.0,
        det_score=float(det_score),
        sharpness=0.0,
        sharp_score=0.0,
        illumination_mean=0.0,
        illumination_score=0.0,
        size_score=0.0,
        height_frac=0.0,
        center_offset=1.0,
    )

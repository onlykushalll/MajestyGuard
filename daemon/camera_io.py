"""Boundary between OpenCV capture backends and the BGR recognition pipeline."""
import math

import cv2
import numpy as np


def configure_capture(cap, *, fps):
    # Setting an unchanged mode can restart the driver's stream negotiation.
    for prop, target in ((cv2.CAP_PROP_FPS, fps), (cv2.CAP_PROP_FRAME_WIDTH, 640), (cv2.CAP_PROP_FRAME_HEIGHT, 480)):
        try:
            current = cap.get(prop)
        except (cv2.error, OSError):
            current = None
        if current is None or not math.isclose(current, target, rel_tol=0, abs_tol=0.01):
            cap.set(prop, target)


def read_bgr_frame(cap):
    try:
        ok, frame = cap.read()
    except (cv2.error, OSError, TypeError, ValueError):
        return None
    if (not ok or not isinstance(frame, np.ndarray) or frame.dtype != np.uint8
            or frame.ndim != 3 or frame.shape[2] != 3 or frame.size == 0 or not frame.flags.writeable):
        return None
    return frame


def release_capture(cap):
    if cap is not None:
        try:
            cap.release()
        except (cv2.error, OSError):
            # A disconnected backend may already have destroyed the native handle.
            pass

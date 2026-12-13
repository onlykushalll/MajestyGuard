from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from camera_io import configure_capture, read_bgr_frame, release_capture


@pytest.mark.parametrize("value", [None, np.empty((0, 2, 3), np.uint8),
                                   np.zeros((2, 2), np.uint8), np.zeros((2, 2, 3), np.float32)])
def test_invalid_frame_never_reaches_recognition(value):
    assert read_bgr_frame(SimpleNamespace(read=lambda: (True, value))) is None


def test_camera_read_requires_writable_pixels_for_cleanup():
    frame = np.zeros((2, 2, 3), np.uint8)
    frame.setflags(write=False)
    assert read_bgr_frame(SimpleNamespace(read=lambda: (True, frame))) is None
    assert read_bgr_frame(SimpleNamespace(read=lambda: None)) is None


def test_frame_is_not_copied():
    frame = np.zeros((2, 2, 3), np.uint8)
    assert read_bgr_frame(SimpleNamespace(read=lambda: (True, frame))) is frame


@pytest.mark.parametrize("error", [OSError, cv2.error])
def test_disconnected_backend_uses_existing_failure_path(error):
    def disconnected():
        raise error("device unavailable")
    cap = SimpleNamespace(read=disconnected, release=disconnected)
    assert read_bgr_frame(cap) is None
    release_capture(cap)


@pytest.mark.parametrize("fps, width, height, expected", [
    (15.000015, 640, 480, []),
    (0, 640, 480, [(cv2.CAP_PROP_FPS, 15)]),
    (float("nan"), 1280, 720, [(cv2.CAP_PROP_FPS, 15),
                              (cv2.CAP_PROP_FRAME_WIDTH, 640), (cv2.CAP_PROP_FRAME_HEIGHT, 480)]),
])
def test_configure_capture_does_not_reset_already_negotiated_properties(fps, width, height, expected):
    current = {cv2.CAP_PROP_FPS: fps, cv2.CAP_PROP_FRAME_WIDTH: width, cv2.CAP_PROP_FRAME_HEIGHT: height}
    sets = []
    configure_capture(SimpleNamespace(get=current.__getitem__, set=lambda *args: sets.append(args)), fps=15)
    assert sets == expected

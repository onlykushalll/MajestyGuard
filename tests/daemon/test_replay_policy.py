"""What counts as evidence, what only asks the person to move, and what holds for 5 minutes.

Everything here is synthetic. These sequences pin the policy; they do not measure
how often a real face or a real spoof produces each kind of sequence.
"""
from __future__ import annotations

import cv2
import numpy as np
import pytest

from liveness_detector import LivenessDetector

NOISE = 3   # +/- grey levels, about what two frames of a webcam differ by


def detector() -> LivenessDetector:
    return LivenessDetector(model_dir="", defer_heavy_models=True)


def texture(seed: int) -> np.ndarray:
    """A 128px crop of 9x8 flat cells with strong contrast between neighbours."""
    rng = np.random.default_rng(seed)
    grid = np.array([rng.permutation(9) * 22 + 30 for _ in range(8)], dtype=np.uint8)
    image = cv2.resize(grid, (128, 128), interpolation=cv2.INTER_NEAREST)
    return np.repeat(image[:, :, None], 3, axis=2)


class Sensor:
    def __init__(self, seed: int = 1, noise: int = NOISE):
        self.rng = np.random.default_rng(seed)
        self.noise = noise

    def __call__(self, image: np.ndarray) -> np.ndarray:
        noise = self.rng.integers(-self.noise, self.noise + 1, image.shape, dtype=np.int16)
        return np.clip(image.astype(np.int16) + noise, 0, 255).astype(np.uint8)


def see(det: LivenessDetector, roi: np.ndarray) -> tuple[float, bool]:
    """(penalty, whether this crop may count towards an unlock)."""
    det._begin_sample()
    penalty = det._replay_detection(roi)
    if penalty < 0.3:
        det._flag_repeated_frames("full")
        return penalty, False
    return penalty, not (det.ambiguous_crop or det.identical_crop or det.similar_crops)


def test_a_steady_face_is_asked_to_move_and_is_never_held():
    det, sensor = detector(), Sensor()
    face = texture(1)
    jitter = np.random.default_rng(2)
    seen = [see(det, sensor(np.roll(face, int(jitter.integers(-1, 2)), axis=1))) for _ in range(150)]

    assert det.replay_hold_seconds() == 0
    assert min(penalty for penalty, _ in seen) >= 0.5
    assert [counts for _, counts in seen[:4]] == [True] * 4
    # Each jitter position counts once or twice while it is new, then nothing does.
    assert not any(counts for _, counts in seen[12:])
    assert det.similar_crops


def test_moving_after_a_long_still_stretch_counts_again_at_once():
    det, sensor = detector(), Sensor()
    for _ in range(100):
        see(det, sensor(texture(1)))

    turned = [see(det, sensor(np.roll(texture(1), shift, axis=1))) for shift in (20, 40, 60)]

    # One odd frame is not movement; the second consecutive one is.
    assert [counts for _, counts in turned] == [False, True, True]
    assert det.replay_hold_seconds() == 0


def test_the_still_count_does_not_pile_up_across_attempts():
    det, sensor = detector(), Sensor()
    for _ in range(3):
        det.reset_temporal_buffers()
        for _ in range(40):
            see(det, sensor(texture(1)))

    det.reset_temporal_buffers()
    penalty, counts = see(det, sensor(texture(2)))

    assert counts and penalty == pytest.approx(0.95)
    assert det._duplicate_frame_count == 0 and det.replay_hold_seconds() == 0


def test_a_still_photo_gets_no_second_allowance_from_a_retry():
    det, sensor = detector(), Sensor()
    counted = 0
    for _ in range(3):
        det.reset_temporal_buffers()
        counted += sum(see(det, sensor(texture(1)))[1] for _ in range(40))

    assert counted == 4   # fewer than the five full-path frames needed to pass


def test_a_frozen_stream_is_held():
    det = detector()
    penalties = [see(det, texture(1))[0] for _ in range(8)]

    assert penalties[-1] < 0.3
    assert det.replay_hold_seconds() > 0
    assert det._replay_cause == "frozen"


def test_a_sub_noise_difference_stops_counting_but_is_not_frozen():
    # A still face on a quiet camera looks like this after the 128px resize.
    det = detector()
    rng = np.random.default_rng(3)
    seen = []
    for _ in range(60):
        frame = texture(1)
        frame[rng.random(frame.shape) < 0.2] += 1     # mean difference about 0.3
        seen.append(see(det, frame))

    assert det.replay_hold_seconds() == 0
    assert sum(counts for _, counts in seen) == 4


def test_an_injected_loop_with_identical_bytes_is_held_across_a_retry():
    det = detector()
    loop = [texture(seed) for seed in range(10, 45)]     # longer than the still-face window
    for frame in loop:
        assert see(det, frame)[1]
    det.reset_temporal_buffers()

    penalties = [see(det, frame)[0] for frame in loop[:3]]

    assert penalties[-1] < 0.3
    assert det._replay_cause == "recurrence"


@pytest.mark.parametrize("period", [10, 40])
def test_a_looping_video_seen_through_a_noisy_camera_is_held(period):
    det, sensor = detector(), Sensor()
    loop = [texture(100 + index) for index in range(period)]
    penalties = []
    for index in range(period * 2 + 20):
        penalties.append(see(det, sensor(loop[index % period]))[0])
        if penalties[-1] < 0.3:
            break

    assert penalties[-1] < 0.3
    assert det._replay_cause == "loop"
    assert det._loop_period == period


@pytest.mark.parametrize("seed", range(4))
def test_noise_on_flat_skin_never_looks_like_movement(seed):
    # Smooth shading has many near-zero contrasts, whose signs flip with noise.
    det, sensor = detector(), Sensor(seed)
    ramp = np.linspace(90, 170, 128)[None, :] * 0.25 + np.linspace(90, 170, 128)[:, None] * 0.75
    skin = np.repeat(ramp.astype(np.uint8)[:, :, None], 3, axis=2)

    assert sum(see(det, sensor(skin))[1] for _ in range(200)) == 4
    assert det.replay_hold_seconds() == 0


def test_wandering_live_motion_is_not_mistaken_for_a_loop():
    det, sensor = detector(), Sensor()
    rng = np.random.default_rng(4)
    scene = cv2.resize(rng.integers(0, 256, (24, 24), dtype=np.uint8), (640, 640), interpolation=cv2.INTER_CUBIC)
    scene = np.repeat(scene[:, :, None], 3, axis=2)
    x = y = 256
    for _ in range(600):
        x = int(np.clip(x + rng.integers(-7, 8), 0, 512))
        y = int(np.clip(y + rng.integers(-7, 8), 0, 512))
        see(det, sensor(scene[y:y + 128, x:x + 128]))

    assert det.replay_hold_seconds() == 0


def test_two_alternating_stills_are_not_fresh_evidence():
    det, sensor = detector(), Sensor()
    counted = [see(det, sensor(texture(1 + index % 2)))[1] for index in range(60)]

    assert sum(counted) <= 6
    assert det.replay_hold_seconds() == 0


def nudged(index, rng):
    return np.roll(texture(1), (index // 4) * 20, axis=1)


def flickering(index, rng):
    return np.clip(texture(1) * rng.uniform(0.75, 1.25), 0, 255).astype(np.uint8)


def slideshow(index, rng):
    return texture(1 + (index // 16) % 3)


@pytest.mark.parametrize("trick", [nudged, flickering, slideshow])
def test_stills_cannot_collect_the_five_full_path_samples(trick):
    det, sensor = detector(), Sensor()
    rng = np.random.default_rng(6)

    counted = [see(det, sensor(trick(index, rng)))[1] for index in range(96)]

    assert sum(counted) <= 4


@pytest.mark.parametrize("seed", range(20))
def test_head_jitter_on_a_still_face_is_not_a_loop(seed):
    # One usual pose with an occasional stray one, as face-box jitter produces.
    det, sensor = detector(), Sensor(seed)
    rng = np.random.default_rng(seed)
    face = texture(1)
    for _ in range(200):
        stray = int(rng.choice([0, 3, -3, 6], p=[0.82, 0.08, 0.06, 0.04]))
        see(det, sensor(np.roll(face, stray, axis=1)))

    assert det.replay_hold_seconds() == 0


def test_a_session_reset_forgets_everything():
    det = detector()
    for _ in range(8):
        see(det, texture(1))
    det.reset_session()

    assert det.replay_hold_seconds() == 0
    assert see(det, texture(1)) == (pytest.approx(0.95), True)

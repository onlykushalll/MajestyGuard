"""Soft-lock verification through the real daemon, engine and replay detector.

Models, per-layer heuristics and the camera are synthetic (see
test_evidence_lifecycle); the replay detector is not.
"""
from __future__ import annotations

import logging
import re
from unittest.mock import Mock

import cv2
import numpy as np
import pytest

from daemon.main import State
from test_evidence_lifecycle import Rig, daemon, rig  # noqa: F401  (fixtures)
from test_replay_policy import texture


@pytest.fixture
def locked(daemon, rig):  # noqa: F811
    del daemon.face_eng._liveness._replay_detection      # the real one
    daemon.state = State.SOFT_LOCK
    daemon._clear_soft_lock = Mock(side_effect=lambda **kwargs: daemon._finish_verification_timing("owner_verified"))
    daemon._start_soft_lock_verification("overlay_key")
    return daemon


def frame(shift=0, rng=None):
    image = cv2.resize(texture(1), (640, 480), interpolation=cv2.INTER_NEAREST)
    image = np.roll(image, shift, axis=1)
    if rng is None:
        return image
    noise = rng.integers(-3, 4, image.shape, dtype=np.int16)
    return np.clip(image.astype(np.int16) + noise, 0, 255).astype(np.uint8)


def hints(d):
    return [call.kwargs.get("detail") for call in d.ipc.broadcast_state.call_args_list]


def decisions(caplog):
    return [message for message in caplog.messages if message.startswith("[Decision]")]


def test_a_still_owner_is_prompted_then_unlocks_after_moving(locked, rig, caplog):
    caplog.set_level(logging.INFO)
    rig.level = 0.75                     # above the full gate, below the fast one
    noise = np.random.default_rng(5)
    for n in range(30):
        locked._tick_soft_lock(frame(rng=noise), n)

    assert locked.face_eng.replay_hold_seconds() == 0
    assert "Turn slightly" in hints(locked)
    assert locked._soft_lock_verify_until > 0 and not locked._clear_soft_lock.called

    for step in range(1, 9):
        locked._tick_soft_lock(frame(shift=40 * step, rng=noise), 30 + step)
        if locked._clear_soft_lock.called:
            break

    assert locked._clear_soft_lock.called
    summary = decisions(caplog)[-1]
    assert "kind=soft_lock_verify outcome=accepted reason=owner_verified" in summary
    assert int(re.search(r" still=(\d+)", summary)[1]) >= 20


def test_a_frozen_camera_still_takes_the_long_hold(locked, rig, caplog):
    caplog.set_level(logging.INFO)
    rig.level = 0.6                      # never passes, so only the replay gate can end it
    for n in range(12):
        locked._tick_soft_lock(frame(), n)
        if locked._soft_lock_verify_until == 0:
            break

    assert locked.face_eng.replay_hold_seconds() > 0
    assert locked._last_check_reason == "repeated_frames"
    summary = decisions(caplog)[-1]
    assert "reason=repeated_frames" in summary and "cause=frozen" in summary


@pytest.mark.parametrize("level, why", [(0.75, "marginal_liveness"), (0.5, "fast_window")])
def test_the_switch_to_the_full_path_says_why(locked, rig, caplog, level, why):
    caplog.set_level(logging.INFO)
    rig.level = level
    for n in range(3):
        if why == "fast_window":
            locked._soft_lock_verification_started_at -= 60
        locked._tick_soft_lock(frame(shift=40 * n), n)

    switches = [line for line in decisions(caplog) if "escalate=fast->full" in line]
    assert len(switches) == 1 and f"why={why}" in switches[0]


def test_the_decision_line_holds_only_tags_and_numbers(locked, rig, caplog):
    caplog.set_level(logging.INFO)
    for n in range(2):
        locked._tick_soft_lock(frame(shift=40 * n), n)
    locked._finish_verification_timing("timeout")

    summary = decisions(caplog)[-1]
    assert all(re.fullmatch(r"[a-z0-9_]+=[a-z0-9_.:/>-]+", token) for token in summary.split()[1:]), summary
    assert "\\" not in summary and len(summary) < 700

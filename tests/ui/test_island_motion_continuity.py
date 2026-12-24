"""Regression tests for Dynamic Island same-name mode transitions, reduced motion, and distinct messaging."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "ui") not in sys.path:
    sys.path.insert(0, str(ROOT / "ui"))

from island import IslandWidget
from states import get_state


@pytest.fixture
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


def test_same_name_verify_failed_mode_switch_clears_shake_and_updates_geometry(qapp):
    widget = IslandWidget()
    widget._reduce_motion = False
    try:
        cooldown = get_state("verify_failed", detail="Retry cooldown (8s)")
        widget.apply_state(cooldown)
        assert widget._state.mode == "failure"

        # Simulate an active shake residual before an immediate mode change on the same state name
        widget._anim_shake_active = True
        widget._shake_offset = 6.5

        multi = get_state("verify_failed", detail="multiple_faces:12")
        widget.apply_state(multi)
        assert widget._visible_state.mode == "shield"
        assert widget._visible_state.multiple_faces is True
        assert widget._visible_state.label == "Multiple faces"
        assert widget._anim_shake_active is False
        assert widget._shake_offset == 0.0
        assert widget._target_w == float(multi.width)
        assert widget._target_h == float(multi.height)
    finally:
        widget.close()


def test_same_name_reduced_motion_snaps_geometry_without_morph(qapp):
    widget = IslandWidget()
    widget._reduce_motion = True
    try:
        first = get_state("locked_passive", detail="Press Space to verify")
        widget.apply_state(first)
        assert widget._anim_w == float(first.width)
        assert widget._anim_h == float(first.height)

        wider = get_state("locked_passive", detail="models_unavailable")
        wider.width = 320
        widget.apply_state(wider)
        assert widget._anim_w == 320.0
        assert widget._target_w == 320.0
        assert widget._anim_morph_active is False
    finally:
        widget.close()


def test_multiple_faces_and_stranger_states_remain_visually_distinct(qapp):
    stranger = get_state("stranger")
    multi = get_state("verify_failed", detail="multiple_faces:10")
    unavail = get_state("verify_failed", detail="models_unavailable:15")

    assert stranger.mode == "failure"
    assert multi.mode == "shield" and multi.multiple_faces is True
    assert unavail.mode == "shield" and unavail.models_unavailable is True
    assert multi.label != stranger.label
    assert multi.accent_color != stranger.accent_color
    assert unavail.retry_label == "15s"
    assert multi.retry_label == "10s"

"""One line per verification attempt saying why it ended the way it did.

Counts, scores and fixed tags only: no images, embeddings, names or paths.
"""
from __future__ import annotations

import math
from collections import Counter

_KEEP = 900   # samples kept per value; an attempt lasts seconds


def _spread(values: list[float]) -> str:
    """min/median/max, or - when nothing was measured."""
    if not values:
        return "-"
    ordered = sorted(values)
    return "/".join(f"{v:.3f}" for v in (ordered[0], ordered[len(ordered) // 2], ordered[-1]))


class DecisionStats:
    def __init__(self, kind: str, recognition_threshold: float):
        self.kind = kind
        self.threshold = recognition_threshold
        self.counts: Counter = Counter()
        self.score: list[float] = []
        self.liveness: list[float] = []
        self.quality: list[float] = []
        self.face_h: list[float] = []
        self.onnx: list[float] = []
        self.diff: list[float] = []
        self.weakest: Counter = Counter()
        self.weakest_low: dict[str, float] = {}
        self.peak = Counter()
        self.cause = "none"
        self.escalated = "no"

    def _keep(self, values: list[float], value) -> None:
        if len(values) < _KEEP and value is not None and math.isfinite(value):
            values.append(float(value))

    def note(self, result) -> None:
        counts = self.counts
        counts["frames"] += 1
        if result.face_count != 1 or result.raw_face_count != 1:
            counts["not_one_face"] += 1
            return
        for tag, flag in (("still", "similar_crops"), ("identical", "identical_crop"),
                          ("ambiguous", "ambiguous_crop"), ("unscored", "liveness_missing"),
                          ("replay", "replay_suspected"), ("live_pass", "liveness_passed")):
            counts[tag] += bool(getattr(result, flag))
        self._keep(self.quality, result.frame_quality)
        self._keep(self.face_h, result.face_height_frac)
        if not result.liveness_missing:
            self._keep(self.liveness, result.liveness_score)
        # Identity is only computed for samples that pass liveness.
        if not result.comparison_missing:
            self._keep(self.score, result.recognition_score)
            counts["id_pass" if result.recognition_score >= self.threshold else "id_fail"] += 1

        detail = result.liveness_detail
        if not isinstance(detail, dict):
            return
        counts["mode_" + detail["mode"]] += 1
        counts["prev_" + detail["prev_crop"]] += 1
        for name, key in (("still", "still"), ("frozen", "frozen"),
                          ("recurrence", "recurrences"), ("loop", "loop_period")):
            self.peak[name] = max(self.peak[name], detail[key])
        self.cause = detail["cause"] or self.cause
        self._keep(self.onnx, detail["onnx"])
        self._keep(self.diff, detail["diff"])
        if detail["weakest"] and math.isfinite(detail["weakest"][1]):
            layer, value = detail["weakest"]
            self.weakest[layer] += 1
            self.weakest_low[layer] = min(value, self.weakest_low.get(layer, 1.0))

    def escalate(self, why: str) -> str | None:
        """The line to log the first time this attempt leaves the fast path."""
        if self.escalated != "no":
            return None
        self.escalated = why
        c = self.counts
        return (f"[Decision] escalate=fast->full why={why} frames={c['frames']} "
                f"score={_spread(self.score)} liveness={_spread(self.liveness)} "
                f"still={c['still']} id_fail={c['id_fail']}")

    def line(self, outcome: str, reason: str) -> str:
        c = self.counts
        weakest = "none"
        if self.weakest:
            layer, times = self.weakest.most_common(1)[0]
            weakest = f"{layer}:{times}:{self.weakest_low[layer]:.2f}"
        onnx = f"{min(self.onnx):.3f}" if self.onnx else "-"
        counted = " ".join(f"{name}={c[name]}" for name in (
            "frames", "mode_fast", "mode_full", "not_one_face", "unscored", "still", "identical",
            "ambiguous", "replay", "live_pass", "id_pass", "id_fail", "prev_identical",
            "prev_different"))
        return (f"[Decision] kind={self.kind} outcome={outcome} reason={reason} {counted} "
                f"score={_spread(self.score)} liveness={_spread(self.liveness)} "
                f"quality={_spread(self.quality)} face_h={_spread(self.face_h)} "
                f"crop_diff={_spread(self.diff)} "
                f"still_max={self.peak['still']} frozen_max={self.peak['frozen']} "
                f"recurrence_max={self.peak['recurrence']} loop_period={self.peak['loop']} "
                f"cause={self.cause} onnx_min={onnx} weakest={weakest} escalated={self.escalated}")

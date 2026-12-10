import pytest

from tools.verification_rates import summarize, wilson


def _attempt(key, start, end, outcome, fusion=False):
    detail = {"id": key, "kind": "soft_lock_verify"}
    begin = dict(event="attempt_start", ts=start, detail=detail)
    if end is None:
        return [begin]
    return [begin, dict(event="attempt_end", ts=end,
                        detail={**detail, "outcome": outcome, "fusion_used": fusion})]


def test_attempt_rates_exclude_missing_end_and_label_straddles():
    events = (_attempt("a", 1, 2, "accepted", True) + _attempt("b", 3, None, None)
              + _attempt("c", 9, 11, "accepted") + _attempt("d", 12, 13, "rejected"))
    labels = [{"start": 0, "end": 10, "subject": "owner"},
              {"start": 10, "end": 20, "subject": "impostor"}]
    rows = {g["subject"]: g for g in summarize(events, labels)["groups"] if g["fusion"] == "any"}
    assert rows["owner"]["n"] == 1 and rows["owner"]["ambiguous"] == 2
    assert rows["owner"]["rate"] is None
    assert rows["impostor"]["rate"] == 0 and rows["impostor"]["errors"] == 0
    assert wilson(0, 100) == pytest.approx((0, 0.0369935), abs=1e-6)

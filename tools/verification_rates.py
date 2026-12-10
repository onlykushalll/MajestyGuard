"""Offline FAR/FRR over audit attempts and operator-labeled time windows.

Run from the checkout: python -m tools.verification_rates AUDIT_LOG LABELS_JSON
Labels are [{"start": unix_seconds, "end": unix_seconds, "subject": "owner",
"condition": "normal_light"}]. Other subjects: "impostor" and "nobody".
"""
from __future__ import annotations

import argparse
import collections
import json
import math
from pathlib import Path

from daemon.audit_log import verify_chain


MAX_AMBIGUOUS_SHARE = 0.10
_SUBJECTS = {"owner", "impostor", "nobody"}
_KINDS = {"idle_probe", "soft_lock_verify"}


def wilson(errors, total):
    if not total:
        return None
    z = 1.959963984540054
    rate = errors / total
    scale = 1 + z * z / total
    middle = (rate + z * z / (2 * total)) / scale
    width = z * math.sqrt((rate * (1 - rate) + z * z / (4 * total)) / total) / scale
    return max(0.0, middle - width), min(1.0, middle + width)


def _labels(rows):
    windows = []
    for row in rows:
        start, end = float(row["start"]), float(row["end"])
        subject, condition = row["subject"], row.get("condition", "unspecified")
        if (not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end)
                or subject not in _SUBJECTS or not isinstance(condition, str)
                or not condition.isascii() or not condition.isprintable() or len(condition) > 40):
            raise ValueError("Invalid label window")
        windows.append((start, end, subject, condition))
    windows.sort()
    if any(left[1] > right[0] for left, right in zip(windows, windows[1:])):
        raise ValueError("Label windows cannot overlap")
    return windows


def summarize(events, labels):
    windows = _labels(labels)
    starts, ends = {}, {}
    for event in events:
        name = event.get("event")
        if name not in {"attempt_start", "attempt_end"}:
            continue
        detail, ts = event["detail"], float(event["ts"])
        kind, key = detail["kind"], detail["id"]
        store = starts if name == "attempt_start" else ends
        if kind not in _KINDS or not isinstance(key, str) or not math.isfinite(ts) or key in store:
            raise ValueError("Invalid or duplicate attempt boundary")
        store[key] = (ts, detail)

    groups = collections.defaultdict(collections.Counter)
    unassigned = collections.Counter()
    for key, (start, begin) in starts.items():
        label = next((window for window in windows if window[0] <= start < window[1]), None)
        if label is None or label[2] == "nobody":
            unassigned["unlabeled" if label is None else "nobody"] += 1
            continue
        _, label_end, subject, condition = label
        terminal = ends.get(key)
        fusion = None
        if terminal is None:
            outcome, reason = "ambiguous", "no_end"
        else:
            end, detail = terminal
            if end < start or detail["kind"] != begin["kind"]:
                raise ValueError("Invalid attempt end")
            outcome, reason = detail.get("outcome"), detail.get("reason", "unspecified")
            fusion = detail.get("fusion_used")
            if outcome not in {"accepted", "rejected", "ambiguous"} or type(fusion) is not bool:
                raise ValueError("Invalid attempt outcome")
            if end >= label_end:
                outcome, reason = "ambiguous", "crosses_label_boundary"
        for mode in ("any", "used" if fusion is True else "not_used" if fusion is False else "unknown"):
            counter = groups[(subject, condition, begin["kind"], mode)]
            counter[outcome] += 1
            if outcome == "ambiguous":
                counter[f"ambiguous:{reason}"] += 1
    unassigned["missing_start"] = len(ends.keys() - starts.keys())
    reports = []
    for (subject, condition, kind, mode), counts in sorted(groups.items()):
        accepted, rejected, ambiguous = (counts[key] for key in ("accepted", "rejected", "ambiguous"))
        total = accepted + rejected
        errors = rejected if subject == "owner" else accepted
        reportable = bool(total and ambiguous / (total + ambiguous) <= MAX_AMBIGUOUS_SHARE)
        reports.append(dict(subject=subject, condition=condition, kind=kind, fusion=mode,
                            metric="FRR" if subject == "owner" else "FAR", n=total, errors=errors,
                            ambiguous=ambiguous, ambiguous_reasons={
                                key.split(":", 1)[1]: value for key, value in counts.items()
                                if key.startswith("ambiguous:")
                            }, rate=errors / total if reportable else None,
                            wilson95=wilson(errors, total) if reportable else None,
                            zero_event_approx_upper=min(1.0, 3 / total) if reportable and not errors else None))
    return {"groups": reports, "excluded": dict(unassigned), "max_ambiguous_share": MAX_AMBIGUOUS_SHARE,
            "zero_event_note": "Zero observed errors does not imply zero risk. The 3/n upper bound is approximate."}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("audit_log", type=Path)
    parser.add_argument("labels", type=Path)
    args = parser.parse_args()
    try:
        rotated = args.audit_log.with_suffix(args.audit_log.suffix + ".1")
        previous = None
        events = []
        for path in ([rotated] if rotated.is_file() else []) + [args.audit_log]:
            ok, _, message = verify_chain(path, expected_first_prev=previous)
            if not ok:
                raise ValueError(f"Audit records could not be verified: {message}")
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
            if rows:
                previous = rows[-1]["hash"]
            events.extend(rows)
        result = summarize(events, json.loads(args.labels.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError, KeyError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()

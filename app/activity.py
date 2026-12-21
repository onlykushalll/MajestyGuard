"""Read-only views of what the daemon wrote: the audit trail and camera health.

Pure Python (no Qt) so it is cheap to test. The audit log carries no biometric
data by design (event names and short non-biometric details only), so showing it
in the Control Center leaks nothing the lock screen would not.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Optional

from daemon.enrollment_metadata import load_enrollment_metadata

_TAIL_BYTES = 96 * 1024


def gallery_summary(path: Path) -> str:
    return profile_overview(path)[0]


def profile_overview(path: Path) -> tuple[str, tuple[str, ...]]:
    try:
        stamp = path.stat()
        return _profile_at(path, stamp.st_mtime_ns, stamp.st_size, stamp.st_ino)
    except (OSError, ValueError):
        return "Enrolled", ()


@lru_cache(maxsize=4)
def _profile_at(path: Path, mtime: int, size: int, inode: int) -> tuple[str, tuple[str, ...]]:
    if size > 1_048_576:
        return "Enrolled", ()
    try:
        meta = load_enrollment_metadata(path)
    except (OSError, ValueError, RecursionError):
        return "Enrolled", ()
    count = meta.get("selected_count")
    if type(count) is not int or count <= 0:
        return "Enrolled", ()
    label = {"continuous-coverage": "Coverage scan", "robust": "Robust", "quick": "Quick",
             "real-life": "Real-life"}
    profile = meta.get("profile")
    mode = label.get(profile) if isinstance(profile, str) else None
    summary = f"{count} {'template' if count == 1 else 'templates'}" + (f" | {mode}" if mode else "")
    samples = meta.get("selected_samples")
    if profile != "continuous-coverage" or not isinstance(samples, list):
        return summary, ()
    kept = {s["angle"] for s in samples if isinstance(s, dict) and isinstance(s.get("angle"), str)}
    groups = {
        "Head position": ("center", "left_mild", "left_wide", "right_mild", "right_wide",
                          "up", "down", "up_left", "up_right", "down_left", "down_right", "tilt_left", "tilt_right"),
        "Distance": ("near", "far"), "Light": ("dim", "bright"),
    }
    if not any(kept.intersection(keys) for keys in groups.values()):
        return summary, ()
    def describe(key):
        return {"center": "straight ahead", "left_mild": "slight left", "right_mild": "slight right",
                "left_wide": "wide left", "right_wide": "wide right"}.get(key, key.replace("_", " "))
    lines = []
    for title, keys in groups.items():
        names = ", ".join(describe(k) for k in keys if k in kept)
        lines.append(f"{title}: {names or 'not recorded separately'}")
    return summary, tuple(lines)

# event -> (headline, tone). Tone drives the dot colour: ok | info | warn | bad.
_EVENTS = {
    "daemon_start": ("Protection started", "ok"),
    "unlock_face": ("Unlocked with your face", "ok"),
    "soft_lock": ("Screen locked", "info"),
    "verify_requested": ("Face check requested", "info"),
    "verify_failed": ("Face check incomplete", "warn"),
    "face_mismatch": ("Face not recognized", "warn"),
    "camera_fault": ("Camera problem", "warn"),
    "windows_lock": ("Handed over to the Windows lock", "info"),
    "enroll_completed": ("Face profile saved", "ok"),
    "enroll_rejected": ("Re-enrollment refused", "bad"),
    "gallery_restored": ("Face profile restored from backup", "warn"),
    "control_committed": ("Protection shutdown accepted", "info"),
    "control_denied": ("Protection shutdown denied", "warn"),
    "control_blocked": ("Protection shutdown blocked", "warn"),
    "control_exit_unconfirmed": ("Protection shutdown unconfirmed", "warn"),
    "pin_set": ("Action PIN set", "info"),
    "pin_changed": ("Action PIN changed", "info"),
    "pin_removed": ("Action PIN removed", "warn"),
    "pin_missing_unexpectedly": ("Action PIN record is missing", "bad"),
    "pin_lockout": ("Action PIN retry delay started", "warn"),
}
_HIDDEN = {"state", "control_refused_after_commit", "attempt_start", "attempt_end"}

_REASONS = {
    "idle": "no activity",
    "manual": "locked on request",
    "manual_lock": "locked on request",
    "multiple_faces": "multiple faces detected",
    "idle_check_timeout": "presence check timed out",
    "models_unavailable": "face check unavailable",
    "away": "you stepped away",
    "social": "someone else in view",
}
_FAULTS = {
    "black_frames": "lens covered or shutter closed",
    "frozen_frames": "camera stopped responding",
    "privacy_blocked": "blocked by Windows privacy settings",
    "open_failed": "camera could not be opened",
    "no_frames": "camera sent no images",
}


@dataclass(frozen=True)
class Activity:
    ts: float
    title: str
    detail: str
    tone: str
    event: str = ""


def _digest(prev: str, body: dict) -> str:
    # Identical to daemon/audit_log._digest; tests assert the two stay in step.
    payload = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256((prev + payload).encode("utf-8")).hexdigest()


def verify_integrity(path: Path) -> tuple[bool, int, str]:
    """(ok, records, message). A missing file is simply an empty, intact log."""
    path = Path(path)
    if not path.is_file():
        return True, 0, "No activity recorded yet"
    prev: Optional[str] = None
    count = 0
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for number, raw in enumerate(handle, 1):
                if not raw.strip():
                    continue
                try:
                    rec = json.loads(raw)
                    claimed_hash = rec.pop("hash")
                    claimed_prev = rec.pop("prev")
                    if not isinstance(claimed_prev, str) or not isinstance(claimed_hash, str):
                        return False, count, f"Line {number} has invalid hash fields"
                    computed = _digest(claimed_prev, rec)
                except Exception:
                    return False, count, f"Line {number} is unreadable"
                if prev is not None and claimed_prev != prev:
                    return False, count, f"Line {number}: link to the previous record is broken"
                if computed != claimed_hash:
                    return False, count, f"Line {number}: a record was altered"
                prev = claimed_hash
                count += 1
    except (OSError, UnicodeError) as exc:
        return False, count, f"Cannot read the log ({exc.__class__.__name__})"
    return True, count, "Stored records are consistent"


def _describe(event: str, detail: dict) -> tuple[str, str, str]:
    title, tone = _EVENTS.get(event, (event.replace("_", " ").capitalize(), "info"))
    note = ""
    if event == "soft_lock":
        note = _REASONS.get(str(detail.get("reason", "")), str(detail.get("reason", "")))
    elif event == "verify_failed":
        title = {
            "repeated_frames": "Face check paused: repeated frames",
            "multiple_faces": "Multiple faces detected",
            "timeout": "Face check timed out",
            "models_unavailable": "Face check unavailable",
        }.get(str(detail.get("reason", "")), title)
        streak = detail.get("streak")
        cooldown = detail.get("cooldown_s")
        parts = []
        if isinstance(streak, int) and streak > 1:
            parts.append(f"{streak} in a row")
        if isinstance(cooldown, (int, float)) and 0 < cooldown <= 86400:
            parts.append(f"{int(cooldown)} s wait")
        note = ", ".join(parts)
        tone = "bad" if isinstance(streak, int) and streak >= 4 else tone
    elif event == "camera_fault":
        note = _FAULTS.get(str(detail.get("fault", "")), str(detail.get("fault", "")).replace("_", " "))
    elif event == "enroll_rejected":
        note = "the new face did not match the enrolled one"
    elif event == "gallery_restored":
        note = "the live profile was unreadable"
    elif event == "verify_requested":
        note = {"overlay_key": "SPACE on the lock screen"}.get(str(detail.get("by", "")), "")
    return title, note, tone


def read_enroll_result(state_dir: Path, max_age_s: float = 900.0) -> "str | None":
    """One line about the last enrollment attempt (written by the enrollment tool), or None.

    Reads enroll_result.json, which never holds biometric data.
    """
    try:
        data = json.loads((Path(state_dir) / "enroll_result.json").read_text(encoding="utf-8"))
        if time.time() - float(data["ts"]) > max_age_s:
            return None
        outcome = str(data.get("outcome", ""))
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return {
        "ok": "Last enrollment: saved.",
        "reset_not_authorized": "Last enrollment: Windows did not confirm this account. Nothing was replaced.",
        "existing_unreadable": "Last enrollment: previous profile unreadable. Use Start over to recover.",
        "rejected_different_person": "Last enrollment: not saved, the new face did not match your current profile. "
                                     "If your look changed a lot, use Start over.",
        "failed": "Last enrollment: failed. Your previous profile was kept.",
    }.get(outcome)


def read_recent(path: Path, limit: int = 40) -> list[Activity]:
    """Newest first. Reads only the file's tail so a large log costs nothing."""
    path = Path(path)
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - _TAIL_BYTES))
            raw = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    out: list[Activity] = []
    for line in reversed(raw.splitlines()):
        try:
            rec = json.loads(line)
            event = str(rec["event"])
            ts = float(rec["ts"])
        except Exception:
            continue          # also drops the partial first line of a tail read
        if event in _HIDDEN or not math.isfinite(ts) or ts < 0:
            continue
        detail = rec.get("detail") if isinstance(rec.get("detail"), dict) else {}
        title, note, tone = _describe(event, detail)
        out.append(Activity(ts, title, note, tone, event))
        if len(out) >= limit:
            break
    return out


def read_history_snapshot(path: Path, check_chain: bool):
    control = path.with_name("control-audit.log")
    recent = sorted(read_recent(path, 40) + read_recent(control, 40),
                    key=lambda entry: entry.ts, reverse=True)[:40]
    if not check_chain:
        return recent, None
    summaries = [verify_integrity(source) for source in (path, control)]
    failures = [msg for ok, _, msg in summaries if not ok]
    count = sum(n for _, n, _ in summaries)
    return recent, (not failures, count, "; ".join(failures) or
                    ("Stored records are consistent" if count else "No activity recorded yet"))


def history_key(path: Path) -> tuple:
    versions = []
    for source in (path, path.with_name("control-audit.log")):
        try:
            stat = source.stat()
            versions.append((stat.st_ino, stat.st_mtime_ns, stat.st_size))
        except FileNotFoundError:
            versions.append(None)
    return tuple(versions) if any(versions) else ()


def ago(ts: float, now: Optional[float] = None) -> str:
    seconds = max(0.0, (time.time() if now is None else now) - ts)
    if seconds < 45:
        return "just now"
    if seconds < 90:
        return "1 min ago"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        hours = int(seconds // 3600)
        return f"{hours} h ago"
    return time.strftime("%d %b, %H:%M", time.localtime(ts))


@dataclass(frozen=True)
class CameraInfo:
    status: str          # healthy | degraded | recovering | failed
    headline: str
    hint: str
    backend: str
    recoveries: int
    open_failures: int
    next_retry_s: float
    events: tuple
    age_s: float
    capture_open: Optional[bool] = None
    fault: str = ""
    updated_at: float = 0.0
    sample_tick: float = 0.0


def read_camera_health(path: Path, now: Optional[float] = None) -> Optional[CameraInfo]:
    try:
        with Path(path).open("rb") as handle:
            raw = handle.read(65537)
        if len(raw) > 65536:
            return None
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            return None
        updated = float(data.get("updated_at", 0.0))
        tick = float(data.get("sample_tick", 0.0))
        retry = float(data.get("next_retry_in_s", 0.0))
        status = data.get("status", "healthy")
        events = data.get("events") or []
        if (status not in ("healthy", "degraded", "recovering", "failed")
                or not math.isfinite(updated) or not math.isfinite(retry) or not math.isfinite(tick)
                or tick < 0 or tick > time.monotonic() + 1
                or not isinstance(events, list)):
            return None
        return CameraInfo(
            status=status,
            headline=str(data.get("headline", "")),
            hint=str(data.get("hint", "")),
            backend=str(data.get("last_backend") or "-"),
            recoveries=int(data.get("recoveries", 0)),
            open_failures=int(data.get("open_failures", 0)),
            next_retry_s=max(0.0, retry),
            events=tuple(str(e) for e in events[-6:]),
            age_s=(max(0., time.monotonic() - tick) if tick else
                   max(0., (time.time() if now is None else now) - updated) if updated else 1e9),
            capture_open=data.get("capture_open") if isinstance(data.get("capture_open"), bool) else None,
            fault=data.get("fault") if isinstance(data.get("fault"), str) else "",
            updated_at=updated,
            sample_tick=tick,
        )
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        return None

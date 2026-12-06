"""Validated, local-only Control Center settings."""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path


DEFAULT_IDLE_TIMEOUT_SECONDS = 60
MIN_IDLE_TIMEOUT_SECONDS = 15
MAX_IDLE_TIMEOUT_SECONDS = 1800
BACKGROUND_ACTIVITY_MODES = ("keep_running", "pause_media", "stop_media")


@dataclass(frozen=True)
class RuntimeSettings:
    idle_timeout_seconds: int = DEFAULT_IDLE_TIMEOUT_SECONDS
    paused: bool = False
    enable_windows_lock: bool = False
    background_activity: str = "keep_running"
    windows_signin_on_overlay: bool = False


def _validated_settings(data: object) -> RuntimeSettings:
    if not isinstance(data, dict):
        return RuntimeSettings()

    idle_timeout = data.get("idle_timeout_seconds", DEFAULT_IDLE_TIMEOUT_SECONDS)
    if not isinstance(idle_timeout, int) or isinstance(idle_timeout, bool):
        idle_timeout = DEFAULT_IDLE_TIMEOUT_SECONDS
    elif not MIN_IDLE_TIMEOUT_SECONDS <= idle_timeout <= MAX_IDLE_TIMEOUT_SECONDS:
        idle_timeout = DEFAULT_IDLE_TIMEOUT_SECONDS

    paused = data.get("paused", False)
    if not isinstance(paused, bool):
        paused = False

    enable_windows_lock = data.get("enable_windows_lock", False)
    if not isinstance(enable_windows_lock, bool):
        enable_windows_lock = False
    activity = data.get("background_activity")
    if "background_activity" not in data and data.get("stop_media_on_lock") is True:
        activity = "stop_media"
    if activity not in BACKGROUND_ACTIVITY_MODES:
        activity = "keep_running"

    return RuntimeSettings(
        idle_timeout_seconds=idle_timeout,
        paused=paused,
        enable_windows_lock=enable_windows_lock,
        background_activity=activity,
        windows_signin_on_overlay=data.get("windows_signin_on_overlay") is True,
    )


def load_settings(path: Path) -> RuntimeSettings:
    """Load valid settings, falling back to safe defaults for bad local data."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return RuntimeSettings()
    return _validated_settings(data)


def save_settings(path: Path, settings: RuntimeSettings) -> None:
    """Atomically persist settings after applying the same validation as reads."""
    normalized = _validated_settings(asdict(settings))
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    try:
        data = asdict(normalized)
        # An older installer cannot pause. Keep it from defaulting to Stop on rollback.
        data["stop_media_on_lock"] = normalized.background_activity == "stop_media"
        temporary_path.write_text(json.dumps(data, sort_keys=True, separators=(",", ":")), encoding="utf-8")
        os.replace(temporary_path, path)
    except Exception:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

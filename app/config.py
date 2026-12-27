"""Validated, local-only Control Center settings."""
from __future__ import annotations

import json
import logging
import os
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path

from daemon.session_monitor import LOCK_KEYS

log = logging.getLogger(__name__)
_warned_paths: set[str] = set()  # one warning per file until it reads cleanly again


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
    lock_shortcut: str = LOCK_KEYS[0]
    guarded_overlay: bool = False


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
        guarded_overlay=(data.get("guarded_overlay") is True and data.get("windows_signin_on_overlay") is not True),
        lock_shortcut=data.get("lock_shortcut") if data.get("lock_shortcut") in LOCK_KEYS else LOCK_KEYS[0],
    )


def load_settings(path: Path) -> RuntimeSettings:
    """Load valid settings, falling back to safe defaults for bad local data."""
    try:
        with path.open("rb") as stream:
            data = json.loads(stream.read(8192).decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("settings root is not an object")
    except FileNotFoundError:
        return RuntimeSettings()
    except (OSError, ValueError, RecursionError) as exc:
        if str(path) not in _warned_paths:
            _warned_paths.add(str(path))
            # The defaults turn off the optional Windows lock and guarded overlay.
            log.warning("settings.json is unreadable (%s); using defaults, so saved lock "
                        "options are not applied", type(exc).__name__)
        return RuntimeSettings()
    _warned_paths.discard(str(path))
    return _validated_settings(data)


def save_settings(path: Path, settings: RuntimeSettings) -> None:
    """Atomically persist settings after applying the same validation as reads."""
    normalized = _validated_settings(asdict(settings))
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_name(f"{path.name}.tmp.{uuid.uuid4().hex}")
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

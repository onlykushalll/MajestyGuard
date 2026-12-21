"""
Dynamic Island state definitions.

The daemon only needs to send a state name and optional numeric fields. The UI
maps that payload to a compact visual presentation.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

PIPE_NAME = r"\\.\pipe\MajestyGuard_UI"
COMMAND_PIPE_NAME = r"\\.\pipe\MajestyGuard_CMD"


@dataclass
class IslandState:
    name: str
    width: int
    height: int
    bg_color: str
    border_color: str
    accent_color: str
    label: str
    label_color: str
    mode: str = "pill"
    pulse: bool = False
    flash: bool = False
    confidence: Optional[float] = None
    liveness: Optional[float] = None
    progress: Optional[float] = None
    quality: Optional[float] = None
    face_position: Optional[float] = None
    detail: str = ""
    multiple_faces: bool = False
    retry_seconds: int = 0
    repeated_frames: bool = False
    generation: Optional[int] = field(default=None, compare=False)

    @property
    def retry_label(self) -> str:
        minutes, seconds = divmod(self.retry_seconds, 60)
        return f"{minutes}:{seconds:02d}" if minutes else f"{seconds}s"

    @property
    def models_unavailable(self) -> bool:
        return self.detail == "models_unavailable" and self.name in ("locked_passive", "social_lock", "verify_failed")

    @property
    def windows_handoff_pending(self) -> bool:
        # A display hint only. The daemon still authorizes every request.
        return self.detail == "Waiting for Windows sign-in"


STATES: dict[str, IslandState] = {
    "idle": IslandState(
        name="idle",
        width=120,
        height=28,
        bg_color="#111111",
        border_color="#1C1C1E",
        accent_color="#343438",
        label="",
        label_color="#77777C",
    ),
    "idle_detected": IslandState(
        name="idle_detected",
        width=160,
        height=34,
        bg_color="#0A0A0A",
        border_color="#3A2F1F",
        accent_color="#FFB340",
        label="Checking presence",
        label_color="#E7FFEC",
        mode="dot_scan",
        pulse=True,
    ),
    "scanning": IslandState(
        name="scanning",
        width=160,
        height=34,
        bg_color="#0A0A0A",
        border_color="#3A2F1F",
        accent_color="#FFB340",
        label="Verifying...",
        label_color="#E7FFEC",
        mode="dot_scan",
        pulse=True,
    ),

    "active": IslandState(
        name="active",
        width=160,
        height=34,
        bg_color="#030303",
        border_color="#1F4A2A",
        accent_color="#34C759",
        label="",
        label_color="#B9F6C8",
        mode="verified",
    ),
    "welcome": IslandState(
        name="welcome",
        width=198,
        height=48,
        bg_color="#11131B",
        border_color="#77717E",
        accent_color="#FFBF88",
        label="Welcome back",
        label_color="#FFF6EA",
        mode="welcome",
    ),
    "stranger": IslandState(
        name="stranger",
        width=220,
        height=54,
        bg_color="#030303",
        border_color="#4A1515",
        accent_color="#FF453A",
        label="Unknown face",
        label_color="#FFD0CC",
        mode="failure",
    ),
    "locked": IslandState(
        name="locked",
        width=120,
        height=28,
        bg_color="#030303",
        border_color="#211010",
        accent_color="#663333",
        label="",
        label_color="#553333",
    ),
    "soft_locked": IslandState(
        name="soft_locked",
        width=286,
        height=66,
        bg_color="#020406",
        border_color="#2B3A4A",
        accent_color="#64D2FF",
        label="Locked",
        label_color="#EAF7FF",
        mode="shield",
    ),
    "locked_passive": IslandState(
        name="locked_passive",
        width=286,
        height=66,
        bg_color="#020406",
        border_color="#3A2F1F",
        accent_color="#FFB340",
        label="Locked",
        label_color="#FFE3B0",
        mode="shield",
    ),
    "verifying_lock": IslandState(
        name="verifying_lock",
        width=206,
        height=72,
        bg_color="#020406",
        border_color="#25282B",
        accent_color="#34C759",
        label="Verifying",
        label_color="#E7FFEC",
        mode="face_scan",
        pulse=True,
    ),
    "social_lock": IslandState(
        name="social_lock",
        width=318,
        height=68,
        bg_color="#050303",
        border_color="#473015",
        accent_color="#FFB340",
        label="Face not recognized",
        label_color="#FFE3B0",
        mode="shield",
    ),
    "hostile_lock": IslandState(
        name="hostile_lock",
        width=326,
        height=70,
        bg_color="#050202",
        border_color="#4A1515",
        accent_color="#FF453A",
        label="Security lock",
        label_color="#FFD0CC",
        mode="shield",
    ),
    "verify_failed": IslandState(
        name="verify_failed",
        width=286,
        height=66,
        bg_color="#050202",
        border_color="#4A1515",
        accent_color="#FF453A",
        label="Not verified",
        label_color="#FFD0CC",
        mode="failure",
        pulse=False,
    ),
    "enrolling": IslandState(
        name="enrolling",
        width=312,
        height=52,
        bg_color="#030303",
        border_color="#24272E",
        accent_color="#64D2FF",
        label="Enrollment",
        label_color="#E8F7FF",
        mode="enrollment",
        pulse=True,
    ),
    "calibrating": IslandState(
        name="calibrating",
        width=286,
        height=54,
        bg_color="#030303",
        border_color="#1D2730",
        accent_color="#64D2FF",
        label="Calibrating",
        label_color="#E8F7FF",
        mode="diagnostic",
        pulse=True,
    ),
    "camera_fault": IslandState(
        name="camera_fault",
        width=286,
        height=66,
        bg_color="#050302",
        border_color="#4A3418",
        accent_color="#FF9F0A",
        label="Camera unavailable",
        label_color="#FFE3B0",
        mode="shield",
    ),
    "exit": IslandState(
        name="exit",
        width=120,
        height=28,
        bg_color="#111111",
        border_color="#1C1C1E",
        accent_color="#343438",
        label="Shutting down",
        label_color="#77777C",
    ),
}


_STATIC_LABEL_OVERRIDES: dict[str, str] = {
    "soft_locked": "Locked",
    "locked_passive": "Locked",
    "camera_fault": "Camera unavailable",
    "verifying_lock": "Verifying",
    "social_lock": "Face not recognized",
    "hostile_lock": "Security lock",
    "calibrating": "Face quality",
}



def _clamp_optional(value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    value = float(value)
    if not -float("inf") < value < float("inf"):
        return None
    return max(0.0, min(1.0, value))


def get_state(
    name: str,
    confidence: Optional[float] = None,
    liveness: Optional[float] = None,
    progress: Optional[float] = None,
    quality: Optional[float] = None,
    face_position: Optional[float] = None,
    detail: str = "",
) -> IslandState:
    """Return a copy of the named state, with optional live metrics merged in."""
    base = STATES.get(name, STATES["idle"])
    state = IslandState(**base.__dict__)
    state.confidence = _clamp_optional(confidence)
    state.liveness = _clamp_optional(liveness)
    state.progress = _clamp_optional(progress)
    state.quality = _clamp_optional(quality)
    state.face_position = _clamp_optional(face_position)
    state.detail = detail if isinstance(detail, str) else ""

    reason, sep, seconds = state.detail.partition(":")
    if name == "verify_failed" and reason == "models_unavailable" and sep:
        if 1 <= len(seconds) <= 7 and seconds.isascii() and seconds.isdecimal():
            state.retry_seconds = int(seconds)
            state.detail = reason
    if state.models_unavailable:
        state.mode = "shield"
        state.label = "Face check unavailable"
        state.accent_color = "#FFBC61"
        state.border_color = "#553919"
        state.label_color = "#FFE3B0"
        return state

    # Keep the existing locked states on the wire, including for older overlays.
    if ((name == "locked_passive" and detail == "multiple_faces")
            or (name == "verify_failed" and sep and reason in {"multiple_faces", "repeated_frames"})):
        state.multiple_faces = reason == "multiple_faces"
        state.repeated_frames = reason == "repeated_frames"
        state.label = "Multiple faces" if state.multiple_faces else "Repeated frames"
        state.mode = "shield"
        state.bg_color = "#080603"
        state.border_color = "#553919"
        state.accent_color = "#FFC16C"
        state.label_color = "#FFE3B0"
        state.detail = "Only you should be in view"
        if name == "verify_failed":
            if 1 <= len(seconds) <= 7 and seconds.isascii() and seconds.isdecimal():
                state.retry_seconds = int(seconds)
            state.detail = f"Try again in {state.retry_label}" if state.retry_seconds else "Please wait to retry"
        return state

    if name in _STATIC_LABEL_OVERRIDES:
        state.label = _STATIC_LABEL_OVERRIDES[name]
    elif name == "enrolling":
        pct = state.progress * 100 if state.progress is not None else 0.0
        state.label = f"Enrollment {pct:.0f}%"
    return state

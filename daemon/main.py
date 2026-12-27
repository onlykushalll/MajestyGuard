"""
MajestyGuard v2 Python daemon.

Owns camera capture, frame-diff/YuNet prefiltering, FaceEngine recognition,
12-layer liveness, state transitions, WHCDF authorization state, and UI IPC.
"""
from __future__ import annotations

import ctypes
import json
import logging
import math
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from enum import Enum, auto
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional
from diagnostic_common import resolve_resource_dir
import audit_log
import model_prehash

# Start hashing the ONNX packs now so it overlaps with the heavy imports below.
if __name__ == "__main__" and "--enroll" not in sys.argv and "--self-test" not in sys.argv:
    model_prehash.start(resolve_resource_dir("models_insightface"), resolve_resource_dir("models"))

import cv2
import dshow_devices
import numpy as np
import io

_DAEMON_DIR = Path(__file__).resolve().parent
_ROOT_DIR = _DAEMON_DIR.parent
_MODELS_DIR = resolve_resource_dir("models")
sys.path.insert(0, str(_DAEMON_DIR))
if str(_ROOT_DIR) not in sys.path:
    sys.path.append(str(_ROOT_DIR))  # app.process_identity (shared with the Control Center and monitor)
from app.process_identity import RECORD_NAME as _IDENTITY_RECORD, write_own_record as _write_identity, creation_time
from app.shutdown_channel import ShutdownServer, _RIGHTS as CONTROL_PIPE_RIGHTS

_MG_STATE_DIR = Path(
    os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")
) / "MajestyGuard"
log = logging.getLogger("majestyguard.daemon")

_ACTIVE_DAEMON: Optional[MajestyGuardDaemon] = None

from companion_ipc import FaceState, start_companion_ipc_thread
from face_engine import FaceEngine
from model_standby import ModelStandby, RETRY_S as MODEL_RETRY_S, critical_memory_pressure
from camera_io import configure_capture, read_bgr_frame, release_capture
from cmd_server import CMDServer
from camera_health import (
    BACKEND_ANY,
    BACKEND_DSHOW,
    BACKEND_MSMF,
    CameraFault,
    CameraHealth,
    frame_brightness,
    frame_signature,
    windows_camera_privacy_blocked,
)
from idle_monitor import get_idle_seconds, read_idle_timeout
from ipc_server import IPCServer, ServiceIPCServer
from presence import MotionFilter, PresenceDetector
from virtual_camera_detector import invalidate_camera_cache, keep_virtual_camera_check_warm
from loop_watchdog import LoopStallGuard, should_idle_lock_while_stalled
from pipe_security import build_user_pipe_security_attributes, verify_client_identity
from session_monitor import SessionEvent, SessionMonitor, input_desktop_available, windows_session_locked
from state_gate import TransitionGate
from verification_attempts import VerificationAttempts
from decision_telemetry import DecisionStats

def _env_int(name: str, default: int, minimum: int = 0) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        log.warning("Invalid %s=%r; using %d", name, raw, default)
        return default
    if value < minimum:
        log.warning("Invalid %s=%d; using %d", name, value, default)
        return default
    return value


def _env_float(name: str, default: float, minimum: float = 0.0, maximum: float = 1.0) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        log.warning("Invalid %s=%r; using %.3f", name, raw, default)
        return default
    if value < minimum or value > maximum:
        log.warning("Invalid %s=%.3f; using %.3f", name, value, default)
        return default
    return value


def _atomic_write_file(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(f".tmp.{os.getpid()}")
    try:
        tmp_path.write_text(text, encoding="utf-8")
        tmp_path.replace(path)
    except OSError as exc:
        log.warning("Atomic write failed for %s: %s", path, exc)



CAMERA_INDEX = _env_int("MG_CAMERA_IDX", 0, 0)
TARGET_FPS = _env_int("MG_TARGET_FPS", 15, 1)
MAX_FRAMES = _env_int("MG_MAX_FRAMES", 0, 0)
MAX_SECONDS = _env_float("MG_MAX_SECONDS", 0.0, 0.0, 86400.0)
LOG_EVERY_N_FRAMES = _env_int("MG_LOG_EVERY_N_FRAMES", 30, 0)
FRAME_INTERVAL_S = 1.0 / TARGET_FPS
CAMERA_RETRY_ATTEMPTS = _env_int("MG_CAMERA_RETRY_ATTEMPTS", 10, 1)
CAMERA_RETRY_DELAY_S = _env_float("MG_CAMERA_RETRY_DELAY_S", 2.0, 0.0, 60.0)
CAMERA_UNAVAILABLE_RETRY_S = _env_float("MG_CAMERA_UNAVAILABLE_RETRY_S", 30.0, 0.1, 3600.0)
# A USB camera can re-enumerate a few seconds after the machine resumes. Until
# then a failed open is retried instead of being declared a camera fault.
RESUME_CAMERA_GRACE_S = _env_float("MG_RESUME_CAMERA_GRACE_S", 5.0, 0.0, 30.0)
RESUME_CAMERA_RETRY_S = 0.5
CAMERA_READ_FAILURES_BEFORE_UNAVAILABLE = _env_int("MG_CAMERA_READ_FAILURES_BEFORE_UNAVAILABLE", 3, 1)
# A camera call that blocks the main loop longer than this lets the guard thread take over the
# idle soft-lock and emergency lock (see loop_watchdog.py).
LOOP_STALL_S = _env_float("MG_LOOP_STALL_S", 5.0, 2.0, 60.0)
# One bad frame (a transient inference/OpenCV error) is skipped; this many in a row is a real
# fault and takes the existing crash path (fail-closed lock, Supervisor restart).
TICK_ERRORS_BEFORE_CRASH = _env_int("MG_TICK_ERRORS_BEFORE_CRASH", 5, 1)
# While ACTIVE (never during a routine quiet-owner check), a face that stays present but is never
# confirmed as the owner soft-locks after this many seconds. 0 disables.
UNCONFIRMED_FACE_LOCK_S = _env_float("MG_UNCONFIRMED_FACE_LOCK_S", 30.0, 0.0, 600.0)
# LockWorkStation is asynchronous: its return value only says the request was accepted. Protection
# is handed to Windows only once the session lock is observed; this is how long to wait for it.
WINDOWS_LOCK_CONFIRM_S = _env_float("MG_WINDOWS_LOCK_CONFIRM_S", 8.0, 2.0, 60.0)
SOFT_LOCK_IDLE_SECONDS = read_idle_timeout()
SOFT_LOCK_IDLE_REARM_SECONDS = _env_float("MG_SOFT_LOCK_IDLE_REARM_SECONDS", 1.0, 0.0, 10.0)
SOFT_LOCK_RELEASE_GRACE_SECONDS = _env_float("MG_SOFT_LOCK_RELEASE_GRACE_SECONDS", 15.0, 0.0, 300.0)
SOFT_LOCK_VERIFY_WINDOW_SECONDS = _env_float("MG_SOFT_LOCK_VERIFY_WINDOW_SECONDS", 15.0, 3.0, 60.0)
# Retry cooldown after consecutive inconclusive verifications: the first misses are
# cheap for the real owner, repeated ones (a spoof being iterated on) get slower.
VERIFY_COOLDOWN_SCHEDULE_S = (5.0, 5.0, 8.0, 15.0, 30.0, 60.0)


def verify_cooldown_for(streak: int) -> float:
    """Cooldown after the ``streak``-th consecutive inconclusive verification (1-based)."""
    index = max(1, int(streak)) - 1
    return VERIFY_COOLDOWN_SCHEDULE_S[min(index, len(VERIFY_COOLDOWN_SCHEDULE_S) - 1)]
IDLE_CHECK_MODE = os.environ.get("MG_IDLE_CHECK_MODE", "0") == "1"
IDLE_OWNER_PROBE_SECONDS = _env_float("MG_IDLE_OWNER_PROBE_SECONDS", 14.0, 3.0, 20.0)
IDLE_CHECK_SUCCESS_EXIT_SECONDS = _env_float("MG_IDLE_CHECK_SUCCESS_EXIT_SECONDS", 1.25, 0.5, 5.0)
PERSISTENT_IDLE_LOOP = os.environ.get("MG_PERSISTENT_IDLE_LOOP", "0") == "1"
PASSIVE_FPS = _env_float("MG_PASSIVE_FPS", 0.0, 0.0, 5.0)
PASSIVE_LOOP_SLEEP_S = 0.5 if PASSIVE_FPS <= 0 else max(0.2, 1.0 / PASSIVE_FPS)
BURST_FAST_PATH_SECONDS = _env_float("MG_BURST_FAST_PATH_SECONDS", 5.0, 0.5, 10.0)
# The fast window starts at the first frame, but a slow camera may not push it
# past the point where the full path still has this long before the deadline.
BURST_FULL_RESERVE_SECONDS = 6.0
BURST_FAST_LIVENESS_THRESHOLD = _env_float("MG_BURST_FAST_LIVENESS_THRESHOLD", 0.82, 0.70, 0.99)
BURST_FAST_CONFIRM_FRAMES = _env_int("MG_BURST_FAST_CONFIRM_FRAMES", 3, 1)

ABSENT_FRAMES_LOCK = 75
NO_FACE_LIVENESS_RESET_FRAMES = _env_int("MG_NO_FACE_LIVENESS_RESET_FRAMES", 15, 1)
ACTIVE_REACQUIRE_GRACE_FRAMES = _env_int("MG_ACTIVE_REACQUIRE_GRACE_FRAMES", 8, 0)
# SCANNING: 3 consecutive unrecognized frames → social lock (fast response to intruder)
# ACTIVE: 8 consecutive unrecognized frames → social lock (tolerates brief quality drops)
STRANGER_CONFIRM_FRAMES_SCANNING = 3
STRANGER_CONFIRM_FRAMES_ACTIVE   = 8
MAX_LOCK_STRANGER_STRIKES = _env_int("MG_MAX_LOCK_STRANGER_STRIKES", 3, 1)
# MG-B-09/A-11: env-tunable security thresholds now carry hard floors
# (and ceilings where raising weakens) via _env_float bounds; defaults
# are unchanged, only out-of-bounds env values are rejected.
RECOGNITION_THRESHOLD = _env_float("MG_RECOGNITION_THRESHOLD", 0.78, 0.70, 1.0)
# Fast owner path: combine two strong live owner-like frames instead of waiting
# for one perfect peak frame. This improves UX without lowering stranger gates.
SCANNING_FAST_OWNER_SCORE = _env_float("MG_SCANNING_FAST_OWNER_SCORE", 0.72, 0.70, 1.0)
SCANNING_FAST_OWNER_PRESENCE = _env_float("MG_SCANNING_FAST_OWNER_PRESENCE", 0.72, 0.55, 1.0)
SCANNING_FAST_OWNER_CONFIRM_FRAMES = _env_int("MG_SCANNING_FAST_OWNER_CONFIRM_FRAMES", 2, 1)
SCANNING_FAST_OWNER_MIN_QUALITY = _env_float("MG_SCANNING_FAST_OWNER_MIN_QUALITY", 0.78, 0.55, 1.0)
SCANNING_FAST_OWNER_MIN_FACE_HEIGHT = _env_float("MG_SCANNING_FAST_OWNER_MIN_FACE_HEIGHT", 0.38, 0.24, 1.0)
SCANNING_FAST_OWNER_MAX_CENTER_OFFSET = _env_float("MG_SCANNING_FAST_OWNER_MAX_CENTER_OFFSET", 0.26, 0.0, 0.42)
# _is_fast_owner_candidate previously had no dedicated liveness floor at
# all - it relied only on the caller's generic liveness_ok gate
# (LIVENESS_THRESHOLD, 0.70), same as the primary/full path, despite using
# the same rPPG/depth-skipping fast scorer as the soft-lock burst path,
# which already requires 0.82 for exactly that reason
# (BURST_FAST_LIVENESS_THRESHOLD, burst_fast_threshold_stricter_than_full
# in mg_policy_audit.py). This was the actual gap behind the 2026-08-16
# live-tested video-replay bypass: a fast-scored 0.756 cleared 0.70
# comfortably. Matches the burst path's existing, already-justified
# standard rather than inventing a new number.
SCANNING_FAST_OWNER_MIN_LIVENESS = _env_float("MG_SCANNING_FAST_OWNER_MIN_LIVENESS", 0.82, 0.70, 1.0)
SCANNING_QUICK_OWNER_SCORE = _env_float("MG_SCANNING_QUICK_OWNER_SCORE", 0.70, 0.70, 1.0)
SCANNING_QUICK_OWNER_PRESENCE = _env_float("MG_SCANNING_QUICK_OWNER_PRESENCE", 0.70, 0.55, 1.0)
# Raised from 0.74 to match BURST_FAST_LIVENESS_THRESHOLD (0.82) for the
# same reason as SCANNING_FAST_OWNER_MIN_LIVENESS above - this path uses
# the identical rPPG/depth-skipping fast scorer.
SCANNING_QUICK_OWNER_MIN_LIVENESS = _env_float("MG_SCANNING_QUICK_OWNER_MIN_LIVENESS", 0.82, 0.70, 1.0)
SCANNING_QUICK_OWNER_MIN_QUALITY = _env_float("MG_SCANNING_QUICK_OWNER_MIN_QUALITY", 0.80, 0.55, 1.0)
SCANNING_QUICK_OWNER_MIN_FACE_HEIGHT = _env_float("MG_SCANNING_QUICK_OWNER_MIN_FACE_HEIGHT", 0.36, 0.24, 1.0)
SCANNING_QUICK_OWNER_MAX_CENTER_OFFSET = _env_float("MG_SCANNING_QUICK_OWNER_MAX_CENTER_OFFSET", 0.25, 0.0, 0.42)
SCANNING_QUICK_OWNER_MIN_TRACK_IOU = _env_float("MG_SCANNING_QUICK_OWNER_MIN_TRACK_IOU", 0.75, 0.20, 1.0)
# After a high-confidence match moves us to ACTIVE, tolerate normal webcam angle
# drift without lowering the initial unlock-grade threshold.
ACTIVE_RECOGNITION_THRESHOLD = _env_float("MG_ACTIVE_RECOGNITION_THRESHOLD", 0.65, 0.55, 1.0)
STRANGER_SCORE_THRESHOLD = _env_float("MG_STRANGER_SCORE_THRESHOLD", 0.55, 0.50, 1.0)
STRANGER_MIN_FACE_HEIGHT = _env_float("MG_STRANGER_MIN_FACE_HEIGHT", 0.24, 0.0, 0.40)
STRANGER_MAX_CENTER_OFFSET = _env_float("MG_STRANGER_MAX_CENTER_OFFSET", 0.42, 0.40, 1.0)
STRANGER_MIN_FRAME_QUALITY = _env_float("MG_STRANGER_MIN_FRAME_QUALITY", 0.42, 0.0, 0.55)
STRANGER_MAX_SMOOTHED_SCORE = _env_float("MG_STRANGER_MAX_SMOOTHED_SCORE", 0.58, 0.50, 1.0)
SCANNING_OWNER_AMBIGUITY_GRACE_FRAMES = _env_int("MG_SCANNING_OWNER_AMBIGUITY_GRACE_FRAMES", 15, 0)
SOLO_RECOVERY_FRAMES = 3
SCANNING_OWNER_AMBIGUITY_MIN_SCORE = _env_float("MG_SCANNING_OWNER_AMBIGUITY_MIN_SCORE", 0.50, 0.50, 1.0)
SCANNING_OWNER_AMBIGUITY_PRESENCE = _env_float("MG_SCANNING_OWNER_AMBIGUITY_PRESENCE", 0.65, 0.55, 1.0)
ACTIVE_CONTINUITY_SMOOTH_THRESHOLD = _env_float("MG_ACTIVE_CONTINUITY_SMOOTH_THRESHOLD", 0.60, 0.55, 1.0)
ACTIVE_CONTINUITY_GRACE_FRAMES = _env_int("MG_ACTIVE_CONTINUITY_GRACE_FRAMES", 5, 0)
ACTIVE_CONTINUITY_TRACK_MIN_SCORE = _env_float("MG_ACTIVE_CONTINUITY_TRACK_MIN_SCORE", 0.35, 0.30, 1.0)
# Liveness threshold: 0.70 -- the calibrated value for RGB-only webcam
# hardware (restored 2026-09-20 realignment; the briefly-applied 0.82
# default broke two mg_policy_audit invariants -- burst_fast must stay
# strictly above the full-path gate and liveness must stay below the
# 0.78 identity threshold -- which made run_daemon.bat refuse to start
# the daemon). Replay defense does not depend on this number: the
# fast/quick/burst paths all require 0.82 (they skip rPPG), the
# session-scoped replay taint (cc60a7b/aee290f) blocks unlock for the
# whole session once replay evidence fires, the rPPG SNR
# confident-negative veto (9d18452) penalizes flat/screen-like pulse
# hard, and the warm-up cap in liveness_detector.py keeps early frames
# below this gate. Raising the full-path gate is MG-D-02, an open owner
# decision. Calibration notes (original): the 12-layer stack is
# designed for 0.82 with IR depth; on monocular RGB MiDaS depth returns
# 0.40-0.72 (uncertain range, skip-blended), rPPG blending is additive
# not substitutive, per-frame combined for a real face is ~0.78-0.85,
# and the 10th percentile of a 30-frame window is ~0.70-0.78 -- raising
# the gate to 0.82 would false-reject the owner in normal sessions.
# Floor 0.55 (MG-B-09/A-11): env override can no longer drop the gate
# below it. Invariants now hold: burst_fast 0.82 > 0.70, liveness
# 0.70 < recognition 0.78.
LIVENESS_THRESHOLD = _env_float("MG_LIVENESS_THRESHOLD", 0.70, 0.55, 1.0)
ACTIVE_LIVENESS_JITTER_FLOOR = _env_float("MG_ACTIVE_LIVENESS_JITTER_FLOOR", 0.55, 0.50, 1.0)
LOCK_ENABLED = os.environ.get("MG_ENABLE_LOCK", "0") == "1"
WHCDF_IPC_ENABLED = os.environ.get("MG_ENABLE_WHCDF_IPC", "0") == "1"
SERVICE_IPC_ENABLED = os.environ.get("MG_ENABLE_SERVICE_IPC", "0") == "1"
OVERLAY_WATCHDOG_ENABLED = os.environ.get("MG_OVERLAY_WATCHDOG", "0") == "1"
OVERLAY_WATCHDOG_INTERVAL_S = _env_float("MG_OVERLAY_WATCHDOG_INTERVAL_S", 2.0, 0.5, 30.0)

BIOMETRIC_PATH = (
    Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    / "MajestyGuard"
    / "biometric.mgd"
)
INSIGHTFACE_MODEL_DIR = resolve_resource_dir("models_insightface")


def _resolve_dpapi_helper_path() -> Path:
    r"""MG-E-02: resolve the DPAPI helper only from explicit env or install/data
    locations, never from world-writable C:\tmp."""
    candidates: list[Path] = []
    env_path = os.environ.get("MG_DPAPI_HELPER_PATH") or os.environ.get("MG_DPAPI_HELPER")
    if env_path:
        candidates.append(Path(env_path))
    candidates.append(_ROOT_DIR / "MajestyGuard.DpapiHelper.exe")
    candidates.append(
        Path(os.environ.get("ProgramData", r"C:\ProgramData"))
        / "MajestyGuard"
        / "MajestyGuard.DpapiHelper.exe"
    )
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(Path(local_app_data) / "MajestyGuard" / "MajestyGuard.DpapiHelper.exe")
    for candidate in candidates:
        if candidate.exists():
            log.info("DPAPI helper resolved to: %s", candidate)
            return candidate
    log.info("DPAPI helper not found; keeping last candidate: %s", candidates[-1])
    return candidates[-1]


DPAPI_HELPER_PATH = _resolve_dpapi_helper_path()


class State(Enum):
    IDLE = auto()
    SCANNING = auto()
    ACTIVE = auto()
    SOFT_LOCK = auto()
    SOCIAL_LOCK = auto()
    HOSTILE_LOCK = auto()
    SYSTEM_LOCKED = auto()
    CAMERA_UNAVAILABLE = auto()
    SHUTTING_DOWN = auto()


SHUTDOWN_STATE_POLICY = {
    State.IDLE: "accepted",
    State.SCANNING: "probe_active",
    State.ACTIVE: "accepted",
    State.SOFT_LOCK: "locked",
    State.SOCIAL_LOCK: "locked",
    State.HOSTILE_LOCK: "locked",
    State.SYSTEM_LOCKED: "locked",
    State.CAMERA_UNAVAILABLE: "accepted",
    State.SHUTTING_DOWN: "accepted",
}


def lock_workstation() -> None:
    if not LOCK_ENABLED:
        log.warning("LOCK SUPPRESSED (set MG_ENABLE_LOCK=1 to enable real locking)")
        return
    log.warning("LOCKING WORKSTATION")
    audit_log.record("windows_lock")
    if not ctypes.windll.user32.LockWorkStation():
        log.error(
            "LockWorkStation FAILED (GetLastError=%d) - system is NOT locked "
            "despite the escalation that triggered this call.",
            ctypes.windll.kernel32.GetLastError(),
        )


class MajestyGuardDaemon:
    def __init__(self):
        self._manual_once = (IDLE_CHECK_MODE and not PERSISTENT_IDLE_LOOP
                             and os.environ.get("MG_MANUAL_LOCK_ONCE") == "1"
                             and os.environ.get("MG_FORCE_LOCK_STARTUP") == "1")
        if os.environ.get("MG_FORCE_LOCK_STARTUP") == "1":
            self.state = State.SOFT_LOCK
        else:
            self.state = State.IDLE
        # H15 fix: incremented on every _transition() call. Timers scheduled
        # from within a transition (e.g. the post-lock idle timer) capture
        # this value and re-check it before firing, so a stale timer from an
        # earlier LOCKED period cannot clobber a fresh, legitimate one that
        # re-entered LOCKED before the old timer fired.
        self._transition_generation = 0
        self._transition_gate = TransitionGate()
        self._control_ready = False
        self._attempts = VerificationAttempts(audit_log.record)
        self._idle_probe_starting = False
        self._camera_busy = False
        self._standby: ModelStandby | None = None
        self._models_unavailable = False
        self._warm_locked_until = 0.0
        self._stop = threading.Event()
        self._loop_wake = threading.Event()
        self._whcdf_stop = threading.Event()
        self._is_tearing_down = False

        self.motion = MotionFilter()
        self.presence = PresenceDetector()
        self.face_eng: Optional[FaceEngine] = None
        self.ipc = IPCServer(expected_client_pid=self._owned_overlay_pid,
                             generation_source=lambda: self._transition_gate.epoch)
        self.service_ipc: Optional[ServiceIPCServer] = None
        self.command_ipc: Optional[CMDServer] = None
        self._control_server: Optional[ShutdownServer] = None
        self.session_monitor = SessionMonitor(
            self._queue_session_event, manual_lock_hotkey=IDLE_CHECK_MODE and PERSISTENT_IDLE_LOOP,
            on_shortcut_status=self._report_shortcut_status,
            watching_verification=self._watching_verification,
        )
        self._session_events: "queue.Queue[SessionEvent]" = queue.Queue()
        self._ui_commands: "queue.Queue[tuple[str, str]]" = queue.Queue()
        self._vcam_keepwarm_enabled = True

        self._absent_frames = 0
        self._stranger_frames = 0
        self._active_reacquire_grace_frames = 0
        self._owner_continuity_grace_frames = 0
        self._scanning_owner_ambiguity_grace_frames = 0
        self._scanning_owner_candidate_frames = 0
        self._cap: Optional[cv2.VideoCapture] = None
        self._last_camera_retry_at = 0.0
        self._camera_read_failures = 0
        self._background_processes_restricted = False
        self._input_idle_soft_lock_armed = True
        self._soft_lock_release_grace_until = 0.0
        self._soft_lock_verify_until = 0.0
        self._soft_lock_verification_started_at = 0.0
        self._verification_phase_ms: dict[str, int] | None = None
        self._soft_lock_owner_candidate_frames = 0
        self._soft_lock_fast_pass_frames = 0
        self._verify_cooldown_until = 0.0
        self._multiple_faces_hold = False
        self._last_check_reason = ""
        self._verify_hint = self._pending_hint = ""
        self._solo_confirmed_frames = 0
        self._soft_lock_stranger_strikes = 0
        self._idle_check_mode = IDLE_CHECK_MODE
        self._persistent_idle_loop = PERSISTENT_IDLE_LOOP
        self._idle_check_deadline = 0.0
        self._settings_mtime = 0.0
        self._dynamic_idle_timeout = SOFT_LOCK_IDLE_SECONDS
        self._cold_start_ms: dict[str, int] = {}
        self._overlay_proc: Optional[subprocess.Popen] = None
        self._overlay_watchdog_thread: Optional[threading.Thread] = None

    def start(self) -> None:
        try:
            self._start_and_run()
        except KeyboardInterrupt:
            log.info("Keyboard interrupt - shutting down")
        finally:
            if not self._is_tearing_down:
                self._shutdown()

    def _start_and_run(self) -> None:
        log.info("MajestyGuard daemon starting")
        log.info("Biometric: %s (exists=%s)", BIOMETRIC_PATH, BIOMETRIC_PATH.exists())
        self._write_daemon_pid()
        mode = ("windows" if os.environ.get("MG_SIGNIN_ON_OVERLAY") == "1" else
                "guarded" if os.environ.get("MG_GUARDED_OVERLAY") == "1" else "overlay")
        try:
            self._report_worker_status("lock_mode", mode)
        except OSError:
            log.warning("Could not report the session lock mode")
        if self.state == State.IDLE:
            # A restarted worker is not still running its predecessor's probe.
            path = _MG_STATE_DIR / "lock_state.txt"
            try:
                with path.open("rb") as handle:
                    marker = handle.read(33)
                if len(marker) <= 32 and marker.strip() == b"VERIFYING":
                    self._publish_lock_marker("UNLOCKED")
            except OSError:
                pass

        self.ipc.start()
        # The daemon owns the only UI process permitted to consume state and
        # submit commands. Starting it here covers ordinary daily-use startup,
        # not just the special idle-check and locked watchdog paths.
        if not self._idle_check_mode or self.state == State.SOFT_LOCK:
            self._launch_ui()
        self.command_ipc = CMDServer(
            self._queue_ui_command,
            expected_client_pid=self._owned_overlay_pid,
        )
        self.command_ipc.start()
        if self._persistent_idle_loop:
            try:
                security = build_user_pipe_security_attributes(f"0x{CONTROL_PIPE_RIGHTS:08x}")
                self._control_server = ShutdownServer(self._handle_control_request, self._is_control_peer, security)
                self._control_server.start()
            except (RuntimeError, OSError):
                log.exception("Could not open the protection control channel; shutdown requests will be denied")
        if self.state == State.SOFT_LOCK:
            self._publish_lock_marker("LOCKED")
            manual = getattr(self, "_manual_once", False)
            self.ipc.broadcast_state("locked_passive", detail="manual_lock" if manual else "Force lock startup")
            if manual:
                audit_log.record("soft_lock", reason="manual_lock")
        else:
            self.ipc.broadcast_state("idle")
        self._current_idle_timeout()  # seed the preferred shortcut before Windows registration
        self.session_monitor.start()
        self._start_overlay_watchdog()
        self._start_loop_stall_guard()

        if WHCDF_IPC_ENABLED:
            start_companion_ipc_thread(self._whcdf_stop)
            log.info("WHCDF companion IPC thread started")
        else:
            log.info("WHCDF companion IPC disabled (set MG_ENABLE_WHCDF_IPC=1 to enable)")

        if SERVICE_IPC_ENABLED:
            self.service_ipc = ServiceIPCServer()
            self.service_ipc.start()
            log.info("Service DetectionResult IPC enabled")
        else:
            log.info("Service DetectionResult IPC disabled (set MG_ENABLE_SERVICE_IPC=1 to enable)")

        t0 = time.perf_counter()
        if self.state is State.SOFT_LOCK:
            self._load_for_start()
        else:
            self._load_cv_engine()
        t_model = time.perf_counter()
        open_begin = open_end = t_model

        def warm():
            self._warmup_inference()
            return time.perf_counter()

        if (self.state is State.IDLE and self._idle_check_mode
                and not getattr(self, "_persistent_idle_loop", False)):
            # Only synthetic inference runs on the worker. The daemon thread
            # owns camera open/read/release throughout, including on driver faults.
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="mg-warmup") as pool:
                warmed = pool.submit(warm)
                self._set_idle_check_phase("WAITING_FOR_IDLE")
                while not self._stop.is_set() and get_idle_seconds() < self._current_idle_timeout():
                    self._stop.wait(.05)
                if not self._stop.is_set():
                    open_begin, open_end = self._start_idle_probe(ready=warmed.result)
                t_warm = warmed.result()
        else:
            t_warm = warm()
            if getattr(self, "_persistent_idle_loop", False):
                with self._state_gate().lock:
                    if self.state is State.IDLE:
                        self._set_idle_check_phase("WAITING_FOR_IDLE")
                        log.info("Persistent idle-guard ready: camera parked until system idle >= %.1fs",
                                 self._current_idle_timeout())
                    elif self.state is State.SOFT_LOCK:
                        self._set_idle_check_phase("LOCKED")
                        log.info("Persistent idle-guard ready: locked, camera parked until verification")
                self._write_camera_health_snapshot()
            elif self._should_open_camera_on_start():
                open_begin = time.perf_counter()
                self._open_camera()
                open_end = time.perf_counter()
            else:
                log.info("Passive soft-lock startup: camera parked until verification request")

        camera_open_s = open_end - open_begin
        overlap = max(0., min(t_warm, open_end) - open_begin)
        self._cold_start_ms = {
            "model_load": round((t_model - t0) * 1000),
            "warmup": round((t_warm - t_model) * 1000),
            "camera_open": round(camera_open_s * 1000),
            "total": round((t_warm - t0 + camera_open_s - overlap) * 1000),
        }
        log.info(
            "Cold start complete: model=%dms warmup=%dms camera=%dms total=%dms",
            self._cold_start_ms["model_load"],
            self._cold_start_ms["warmup"],
            self._cold_start_ms["camera_open"],
            self._cold_start_ms["total"],
        )
        token = os.environ.get("MG_STARTUP_TOKEN", "")
        if len(token) == 32 and all(c in "0123456789abcdef" for c in token):
            # This reports startup, not biometric verification. Heavy liveness stays lazy.
            result = "ready" if self.face_eng is not None and self.face_eng.has_enrolled_profile else "profile-unavailable"
            try:
                _atomic_write_file(_MG_STATE_DIR / "startup.status", f"{token} {result}")
            except OSError as exc:
                log.warning("Could not report startup status: %s", exc)
        if (self._persistent_idle_loop or getattr(self, "_manual_once", False) is True) and self.face_eng is not None:
            self._standby = ModelStandby(self.face_eng, now=time.monotonic(),
                                         report=lambda value: self._report_worker_status("models", value))
        self._control_ready = True
        self._run_loop()

    def stop(self) -> None:
        self._stop.set()
        self._loop_wake.set()

    def _warmup_inference(self) -> None:
        if self.face_eng is None:
            return
        try:
            if hasattr(self.face_eng, "warmup_fast"):
                self.face_eng.warmup_fast()
            else:
                blank = np.full((480, 640, 3), 128, dtype=np.uint8)
                self.face_eng.process_frame(blank, liveness_mode="fast")
            log.info("Warmup inference complete (Phase-1 ONNX arenas ready)")
        except Exception as exc:
            log.warning("Warmup inference failed (non-fatal): %s", exc)

    def _load_for_start(self) -> bool:
        """A shield already on screen must retain the Windows recovery path."""
        try:
            if critical_memory_pressure():
                raise MemoryError("Insufficient available memory to load models while covered")
            self._load_cv_engine()
        except Exception:
            log.exception("Model startup failed while locked; keeping the shield active")
            partial, self.face_eng = self.face_eng, None
            if partial is not None:
                try:
                    partial.shutdown()
                except Exception:
                    log.exception("Partial engine cleanup failed")
            self._models_unavailable = True
            self._boot_retry_at = time.monotonic() + MODEL_RETRY_S
            try:
                self._report_worker_status("models", "unavailable")
            except OSError:
                log.warning("Could not report unavailable models")
            return False
        self._models_unavailable = False
        self._boot_retry_at = None
        return True

    def _load_cv_engine(self) -> None:
        log.info("Loading FaceEngine from %s", INSIGHTFACE_MODEL_DIR)
        self.face_eng = FaceEngine(
            model_dir=str(INSIGHTFACE_MODEL_DIR),
            camera_idx=CAMERA_INDEX,
            recognition_threshold=RECOGNITION_THRESHOLD,
            liveness_threshold=LIVENESS_THRESHOLD,
            open_camera=False,
            liveness_model_dir=str(_MODELS_DIR),
            defer_heavy_liveness=True,
        )
        # Reading + decrypting the embeddings file doesn't depend on the
        # engine being initialized -- only registering the result into it
        # does. Model loading dominates cold start (~4s vs low tens of ms
        # for this file), so this mainly keeps the new decrypt step from
        # adding pure extra sequential latency after an already-slow load,
        # rather than meaningfully shrinking cold start by itself.
        embeddings_result: dict = {}
        embeddings_thread = threading.Thread(
            target=self._read_enrolled_embeddings_from_disk,
            args=(embeddings_result,),
            name="mg-embeddings-load",
            daemon=True,
        )
        embeddings_thread.start()

        if not self.face_eng.initialize():
            raise RuntimeError("FaceEngine failed to initialize")

        embeddings_thread.join(timeout=10)
        if embeddings_thread.is_alive():
            log.warning("Embeddings load thread did not finish in time; proceeding without enrolled embeddings")
        else:
            self._register_enrolled_embeddings(embeddings_result)
        log.info("FaceEngine loaded")

    def _load_enrolled_embeddings(self) -> None:
        """Synchronous convenience wrapper composing the two pieces below:
        same behavior and error messages as before the parallel-loading
        split. _load_cv_engine does not call this - it runs
        _read_enrolled_embeddings_from_disk in parallel with
        FaceEngine.initialize() instead, then _register_enrolled_embeddings
        afterward. This wrapper exists for direct/synchronous callers
        (tests, and any future one-off use) that want the old single-call
        interface without needing to know about the threaded split."""
        result: dict = {}
        self._read_enrolled_embeddings_from_disk(result)
        self._register_enrolled_embeddings(result)

    # SHA-256 of the single legacy plaintext embeddings_v2.npy known to
    # predate the fail-closed loader fix (file unchanged since 2026-07-12;
    # hash pinned 2026-09-20 during the security-audit alignment). Any
    # other plaintext content is treated as unknown provenance and refused.
    _LEGACY_V2_PLAINTEXT_SHA256 = "54F6FAB074A8244488A790FB97E8B2C43372A39A642B7623CE2D8F6E334AEF1A"

    def _migrate_pinned_legacy_plaintext(self, v2_path: Path, raw: bytes):
        """One-time migration of the pinned legacy plaintext embeddings store.

        Returns the parsed np array on success - the file is atomically
        replaced with a DPAPI-encrypted copy (identical protection to what
        enroll_v2.py writes), so this plaintext path can never load again.
        Returns None when the content is not the pinned store, fails shape
        validation, or anything goes wrong (original file left untouched).
        Preserves the owner's existing enrollment (continuity) without
        reopening the plaintext-substitution hole (fail-closed stays).
        """
        import hashlib

        digest = hashlib.sha256(raw).hexdigest().upper()
        if digest != self._LEGACY_V2_PLAINTEXT_SHA256:
            return None
        try:
            data = np.load(io.BytesIO(raw), allow_pickle=False)
            if getattr(data, "ndim", 0) != 2 or data.shape[1] < 128:
                log.error(
                    "Pinned legacy embeddings failed shape validation %s - refusing",
                    getattr(data, "shape", None),
                )
                return None
            import win32crypt

            encrypted = win32crypt.CryptProtectData(
                raw, "MajestyGuard biometric embeddings", None, None, None, 0
            )
            tmp = v2_path.with_name(v2_path.name + ".migrate.tmp")
            tmp.write_bytes(encrypted)
            os.replace(tmp, v2_path)
            log.warning(
                "Migrated the pinned legacy plaintext embeddings store to "
                "DPAPI-encrypted storage (one-time automatic migration). "
                "Plaintext backup copies of earlier enrollments may still "
                "exist in %s - delete them when convenient.",
                v2_path.parent,
            )
            return data
        except Exception as e:
            log.error(
                "Legacy plaintext migration failed (%s); original file untouched",
                e,
            )
            return None

    def _read_enrolled_embeddings_from_disk(self, out: dict) -> None:
        """Read the gallery, allowing one proven same-owner backup on corruption."""
        self._read_enrolled_embeddings_once(out)
        if out.get("kind") not in ("none_plaintext_refused", "error"):
            return
        try:
            import enrollment_gate

            v2_path = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "MajestyGuard" / "embeddings_v2.npy"
            used = enrollment_gate.restore_confirmed_backup(
                v2_path, v2_path.with_name("embeddings_v2_meta.json"))
        except Exception:
            log.exception("Gallery self-heal failed")
            return
        if used is not None:
            log.warning("Gallery was unreadable; restored from backup %s", used.name)
            try:
                audit_log.record("gallery_restored", backup=used.name)
            except Exception:
                pass
            out.clear()
            self._read_enrolled_embeddings_once(out)

    def _read_enrolled_embeddings_once(self, out: dict) -> None:
        """Runs on a background thread, in parallel with FaceEngine.initialize().
        Pure disk I/O + parsing only -- must not touch self.face_eng, since it
        may not be initialized yet while this runs. Populates `out` with a
        result dict for _register_enrolled_embeddings to act on afterward."""
        v2_path = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "MajestyGuard" / "embeddings_v2.npy"
        if v2_path.exists():
            try:
                from enrollment_metadata import MAX_GALLERY_BYTES, compatible_gallery
                with v2_path.open("rb") as stream:
                    raw = stream.read(MAX_GALLERY_BYTES + 1)
                if len(raw) > MAX_GALLERY_BYTES:
                    out["kind"] = "incompatible"
                    return
                try:
                    import win32crypt
                    description, decrypted = win32crypt.CryptUnprotectData(raw, None, None, None, 1)
                    if not compatible_gallery(description):
                        out["kind"] = "incompatible"
                        return
                    data = np.load(io.BytesIO(decrypted), allow_pickle=False)
                except Exception as dpapi_exc:
                    # MG-A-03/C-03/D-03: FAIL CLOSED. A plaintext fallback
                    # here lets any same-user write to embeddings_v2.npy
                    # substitute the enrolled gallery (attacker-face
                    # persistence = unlock without the owner's face). The
                    # unlock path degrades to "not enrolled" instead.
                    # ALIGNMENT (2026-09-20): exactly one legacy plaintext
                    # store auto-migrates once - pinned by the SHA-256
                    # captured from the pre-fix on-disk file (unchanged
                    # since 2026-07-12, weeks before fail-closed landed),
                    # so the owner keeps their existing enrollment.
                    # Any OTHER plaintext byte sequence (hash mismatch)
                    # stays refused - attacker substitution included.
                    # MG_ALLOW_PLAINTEXT_EMBEDDINGS=1 remains the explicit
                    # escape hatch for a different legacy store.
                    migrated = self._migrate_pinned_legacy_plaintext(v2_path, raw)
                    if migrated is not None:
                        data = migrated
                    elif os.environ.get("MG_ALLOW_PLAINTEXT_EMBEDDINGS", "0") != "1":
                        log.error(
                            "Refusing to load plaintext embeddings from %s "
                            "(DPAPI decrypt failed: %s; not the pinned "
                            "legacy store). Treating as NOT ENROLLED - "
                            "re-run: python daemon/enroll_v2.py. Set "
                            "MG_ALLOW_PLAINTEXT_EMBEDDINGS=1 only to "
                            "migrate a known legacy plaintext store, then "
                            "re-enroll.",
                            v2_path,
                            dpapi_exc,
                        )
                        out["kind"] = "none_plaintext_refused"
                        return
                    else:
                        log.warning(
                            "MG_ALLOW_PLAINTEXT_EMBEDDINGS=1: loading legacy "
                            "plaintext embeddings from %s (migration mode) - "
                            "re-run daemon/enroll_v2.py to store them encrypted.",
                            v2_path,
                        )
                        data = np.load(io.BytesIO(raw), allow_pickle=False)
                out["kind"] = "v2"
                out["data"] = data
            except Exception as e:
                out["kind"] = "error"
                out["exc"] = RuntimeError(f"Failed to load v2 embeddings from {v2_path}: {e}")
            return

        if not BIOMETRIC_PATH.exists():
            out["kind"] = "none"
            return
        if not DPAPI_HELPER_PATH.exists():
            out["kind"] = "none_dpapi_missing"
            return
        try:
            proc = subprocess.run(
                [str(DPAPI_HELPER_PATH), str(BIOMETRIC_PATH)],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                capture_output=True,
                text=True,
                timeout=10,
                shell=False,
            )
            if proc.returncode != 0:
                out["kind"] = "v1_failed"
                out["returncode"] = proc.returncode
                out["stderr"] = proc.stderr.strip()
                return
            out["kind"] = "v1"
            out["data"] = json.loads(proc.stdout)
        except Exception as e:
            out["kind"] = "error"
            out["exc"] = e

    def _register_enrolled_embeddings(self, result: dict) -> None:
        """Runs on the main thread after FaceEngine.initialize() completes
        and the background read has joined. Same log messages and error
        behavior as the previous single-threaded implementation, just fed
        from a result dict instead of computing inline."""
        engine = self._require_face_engine()
        kind = result.get("kind")

        if kind == "v2":
            data = result["data"]
            accepted_count = engine.load_enrolled_embeddings(data.tolist())
            if accepted_count <= 0:
                raise RuntimeError(f"No valid v2 enrolled embeddings loaded")
            log.info("Loaded %d valid v2 embeddings", accepted_count)
            self._attach_adaptive_templates(engine, data)
            return

        if kind == "v1":
            embeddings = result["data"]
            engine.load_enrolled_embeddings(embeddings)
            log.warning("Loaded %d LEGACY v1 embeddings — recognition may fail. Run enroll_v2.py.", len(embeddings))
            return

        if kind == "none":
            log.warning("No biometric found — run: python daemon/enroll_v2.py")
            return
        if kind == "incompatible":
            log.error("Face profile is incompatible with the installed recognizer. No templates loaded.")
            return
        if kind == "none_plaintext_refused":
            log.error(
                "Plaintext/unreadable embeddings refused (fail-closed) - "
                "recognition stays disabled until re-enrollment. Run: "
                "python daemon/enroll_v2.py"
            )
            return
        if kind == "none_dpapi_missing":
            log.warning("DPAPI helper not found: %s", DPAPI_HELPER_PATH)
            return
        if kind == "v1_failed":
            log.warning("Embedding load failed (%d): %s", result.get("returncode"), result.get("stderr"))
            return
        if kind == "error":
            raise result["exc"]
        log.warning("No embeddings result produced (unexpected state: %r)", kind)

    def _attach_adaptive_templates(self, engine, anchors) -> None:
        """Opt-in collection for offline evaluation. Never feeds identity decisions."""
        if os.environ.get("MG_ADAPTIVE_TEMPLATES", "").strip() != "1":
            return
        try:
            from adaptive_templates import AdaptiveTemplateStore

            store = AdaptiveTemplateStore(_MG_STATE_DIR / "adaptive_templates.bin", anchors)
            engine.attach_adaptive_store(store)
            log.info("Adaptive templates ready (%d learned)", store.size)
        except Exception:
            log.warning("Adaptive templates unavailable", exc_info=True)

    def _camera_health_tracker(self) -> CameraHealth:
        """Lazily created so bare/partially-constructed daemons (tests) work."""
        health = getattr(self, "_camera_health", None)
        if health is None:
            health = CameraHealth(privacy_probe=windows_camera_privacy_blocked)
            self._camera_health = health
        return health

    @staticmethod
    def _new_capture(backend: str):
        # The camera identity check follows DirectShow numbering.
        if backend != BACKEND_DSHOW and not dshow_devices.media_foundation_indexes_are_safe():
            return cv2.VideoCapture()  # stays closed; counts as a failed open
        if backend == BACKEND_ANY:
            return cv2.VideoCapture(CAMERA_INDEX)
        constant = cv2.CAP_DSHOW if backend == BACKEND_DSHOW else getattr(cv2, "CAP_MSMF", 1400)
        return cv2.VideoCapture(CAMERA_INDEX, constant)

    def _set_vcam_keepwarm(self, enabled: bool) -> None:
        """While locked, keep the virtual-camera verdict fresh so unlock never
        waits on the slow identity check. Opt-in per instance (bare test
        daemons never start the thread)."""
        if not getattr(self, "_vcam_keepwarm_enabled", False):
            return
        try:
            keep_virtual_camera_check_warm(CAMERA_INDEX, enabled)
        except Exception as exc:
            log.debug("virtual-camera keep-warm toggle failed: %s", exc)

    def _write_camera_health_snapshot(self) -> None:
        try:
            self._camera_health_tracker().write_snapshot(
                _MG_STATE_DIR / "camera_health.json", capture_open=self._cap is not None
            )
            self._last_camera_snapshot_at = time.monotonic()
        except Exception:
            pass

    def _adopt_camera(self, cap, backend: str) -> None:
        self._cap = cap
        self._camera_read_failures = 0
        self._last_camera_retry_at = time.monotonic()
        self._camera_health_tracker().record_open_success(backend)
        self._clear_camera_fault()
        if self.state == State.CAMERA_UNAVAILABLE:
            self._transition(State.IDLE)

    def _clear_camera_fault(self) -> None:
        if getattr(self, "_camera_fault_active", False):
            self._camera_fault_active = False
            invalidate_camera_cache()  # the device that came back may not be the one that left
            log.info("[Camera] recovered - normal verification resumes")
        self._write_camera_health_snapshot()

    def _enter_camera_fault(self) -> None:
        """Camera cannot be used. Never auto-locks Windows.

        While locked the overlay stays up and shows what is wrong; only a
        deliberate Tab-then-confirm hands over to the Windows password. While
        unlocked, the daemon waits in CAMERA_UNAVAILABLE and soft-locks if the
        user goes input-idle. A passive lock only retries on an owner request.
        """
        tracker = self._camera_health_tracker()
        diagnosis = tracker.diagnosis()
        audit_log.record("camera_fault", fault=tracker.fault.value)
        self._camera_fault_active = True
        self._finish_verification_timing("camera_fault")
        self._end_attempt("ambiguous", "camera_fault")
        self._soft_lock_verify_until = 0.0
        self._soft_lock_verification_started_at = 0.0
        self._write_camera_health_snapshot()
        if self.state in (State.SOFT_LOCK, State.SOCIAL_LOCK, State.HOSTILE_LOCK):
            self.ipc.broadcast_state("camera_fault", detail=diagnosis.overlay_text(manual_retry=True))
            return
        if self.state == State.SYSTEM_LOCKED:
            return
        if getattr(self, "_idle_check_mode", False) and self.state in (State.IDLE, State.SCANNING):
            # The idle probe could not verify the owner: lock, but with the
            # overlay (Tab twice for Windows) rather than a forced Windows lock.
            self._enter_soft_lock("camera_unavailable")
            self.ipc.broadcast_state("camera_fault", detail=diagnosis.overlay_text(manual_retry=True))
            return
        if self.state != State.CAMERA_UNAVAILABLE:
            self._transition(State.CAMERA_UNAVAILABLE)

    def _observe_frame_health(self, frame) -> bool:
        """Track frame-level faults; True when the camera must be reopened."""
        health = self._camera_health_tracker()
        health.record_read_success()
        before = health.fault
        fault = health.observe_frame(frame_brightness(frame), frame_signature(frame))
        changed = fault is not before
        if changed:
            # A covered lens / returning image changes camera_health.json right away,
            # not only at the next open/close event.
            if fault is CameraFault.BLACK_FRAMES:
                log.warning("[Camera] sustained dark frames - lens covered or shutter closed")
                audit_log.record("camera_fault", fault=fault.value)
        if fault is CameraFault.FROZEN_FRAMES:
            log.warning("[Camera] identical frames - driver looks hung, reopening")
            self._release_camera()
            self._enter_camera_fault()
            return True
        if changed or time.monotonic() - getattr(self, "_last_camera_snapshot_at", 0.0) >= 5.0:
            self._write_camera_health_snapshot()
        return False

    def _open_camera(
        self,
        *,
        max_attempts: int = CAMERA_RETRY_ATTEMPTS,
        retry_delay_s: float = CAMERA_RETRY_DELAY_S,
        expected_epoch: int | None = None,
    ) -> bool:
        gate = self._state_gate()

        def superseded():
            with gate.lock:
                return self._stop.is_set() or (expected_epoch is not None and gate.epoch != expected_epoch)

        if superseded():
            return False
        self._release_camera()
        health = self._camera_health_tracker()
        max_attempts = max(1, max_attempts)
        entry_epoch = gate.epoch
        attempt = 0
        while True:
            attempt += 1
            log.info("Opening camera index %d (attempt %d/%d)",
                     CAMERA_INDEX, attempt, max(attempt, max_attempts))
            for backend in health.backends():
                if superseded():
                    return False
                cap = None
                try:
                    cap = self._new_capture(backend)
                    if superseded():
                        release_capture(cap)
                        return False
                    if cap.isOpened():
                        # Driver configuration can block, so never do it under the state gate.
                        configure_capture(cap, fps=TARGET_FPS)
                        width = cap.get(cv2.CAP_PROP_FRAME_WIDTH)
                        height = cap.get(cv2.CAP_PROP_FRAME_HEIGHT)
                        fps = cap.get(cv2.CAP_PROP_FPS)
                        # Another attempt, sleep, a session change or a reconnect separates this
                        # capture from the last one, so nothing seen before it may count.
                        self._engine_evidence("reset_liveness")
                        with gate.lock:
                            if not superseded():
                                self._adopt_camera(cap, backend)
                                log.info("Camera opened (%s): %dx%d @ %.1f FPS", backend, width, height, fps)
                                return True
                except (cv2.error, OSError) as exc:
                    log.warning("[Camera] %s could not open/configure the device: %s", backend, exc)
                if self._cap is cap:
                    self._cap = None
                release_capture(cap)
            settling = time.monotonic() < getattr(self, "_resume_grace_until", 0.0)
            if attempt >= max_attempts and not settling:
                break
            if superseded():
                return False
            if settling:
                # Nothing else runs while this waits, so give way to any queued
                # lock or session event instead of declaring a fault.
                self._loop_guard().beat()
                self._stop.wait(RESUME_CAMERA_RETRY_S)
                if gate.is_stale(entry_epoch, self._pending_session_count()):
                    return False
            elif retry_delay_s > 0:
                self._loop_wake.wait(retry_delay_s)
        with gate.lock:
            if superseded():
                return False
            self._last_camera_retry_at = time.monotonic()
            health.record_open_failure(f"after {attempt} attempt(s)")
            log.error(
                "[Camera] unavailable after %d attempt(s): %s (next retry in %.0fs)",
                attempt,
                health.diagnosis().overlay_text(),
                health.seconds_until_retry(),
            )
            self._enter_camera_fault()
        return False

    def _retry_unavailable_camera(self) -> None:
        gate = self._state_gate()
        with gate.lock:
            if self.state != State.CAMERA_UNAVAILABLE or not self._camera_health_tracker().ready_to_retry():
                return
            epoch = gate.epoch
        self._open_camera(max_attempts=1, retry_delay_s=0, expected_epoch=epoch)

    def _camera_call(self, fn, *args, epoch=None, must_run=False, **kwargs):
        """Allow the shortcut to commit while the loop is blocked in native code.

        Only wrap the blocking call, never the state transition that consumes
        its result. Inference results are revalidated against the frame epoch.
        """
        gate = self._state_gate()
        with gate.lock:
            if epoch is None:
                epoch = getattr(self, "_tick_token", None)
            if not must_run and epoch is not None and gate.is_stale(epoch, self._pending_session_count()):
                return None
            self._camera_busy = True
        try:
            return fn(*args, **kwargs)
        finally:
            with gate.lock:
                self._camera_busy = False

    def _release_camera(self) -> None:
        cap, self._cap = self._cap, None
        if cap is not None:
            self._camera_call(release_capture, cap, must_run=True)
            self._write_camera_health_snapshot()

    @staticmethod
    def _report_shortcut_status(status: str) -> None:
        MajestyGuardDaemon._report_worker_status("shortcut", status)

    @staticmethod
    def _report_worker_status(name: str, status: str) -> None:
        token = os.environ.get("MG_STARTUP_TOKEN", "")
        if len(token) == 32 and all(c in "0123456789abcdef" for c in token):
            _atomic_write_file(_MG_STATE_DIR / f"{name}.status", f"{token} {status}")

    def _queue_session_event(self, event: SessionEvent) -> None:
        if event in (SessionEvent.SYSTEM_SUSPEND, SessionEvent.SYSTEM_RESUME):
            self._loop_guard().beat()
        with self._state_gate().lock:
            if event is SessionEvent.MANUAL_PRIVACY_LOCK:
                # Don't wait behind model warmup or a blocking camera driver. Only
                # the loop may release its camera; it discards the old epoch first.
                busy = (not getattr(self, "_control_ready", True)
                        or getattr(self, "_idle_probe_starting", False)
                        or getattr(self, "_camera_busy", False))
                if busy and self._session_events.empty():
                    self._lock_from_shortcut(release_camera=False)
                    self._loop_wake.set()
                    return
            self._session_events.put(event)
        self._loop_wake.set()

    def _queue_ui_command(self, command: str, detail: str) -> None:
        if command == "windows_lock_used":
            # Discard in-flight inference even before the main loop drains the request.
            self._state_gate().note_urgent()
        if command == "emergency_lock":
            # Results computed before this request must not be applied over it.
            self._state_gate().note_urgent()
            if self._loop_guard().is_stalled(LOOP_STALL_S):
                # The loop is stuck in a camera call and would never read the queue. A requested
                # lock must not wait for a driver: apply it from this thread.
                log.warning("[Guard] main loop stalled - applying emergency lock directly")
                try:
                    self._handle_ui_command(command, detail)
                finally:
                    self._loop_wake.set()
                return
        self._ui_commands.put((command, detail))
        self._loop_wake.set()

    def _state_gate(self) -> TransitionGate:
        """Lazily created so bare/partially-constructed daemons (tests) work."""
        gate = getattr(self, "_transition_gate", None)
        if gate is None:
            gate = TransitionGate()
            self._transition_gate = gate
        return gate

    def _loop_guard(self) -> LoopStallGuard:
        guard = getattr(self, "_loop_stall_guard", None)
        if guard is None:
            guard = LoopStallGuard()
            self._loop_stall_guard = guard
        return guard

    def _pending_session_count(self) -> int:
        return self._session_events.qsize() if hasattr(self, "_session_events") else 0

    def _discard_stale_result(self) -> bool:
        """True when the frame result in hand predates a newer lock decision and must be dropped."""
        token = getattr(self, "_tick_token", None)
        if token is None:
            return False
        if self._state_gate().is_stale(token, self._pending_session_count()):
            log.info("Dropping stale frame result (state changed or urgent request pending)")
            self._break_owner_consensus()  # a result nobody applied is not evidence either
            return True
        return False

    def _start_loop_stall_guard(self) -> None:
        thread = getattr(self, "_loop_stall_thread", None)
        if thread is not None and thread.is_alive():
            return
        self._loop_stall_thread = threading.Thread(
            target=self._watch_loop_stall, name="mg-loop-stall-guard", daemon=True
        )
        self._loop_stall_thread.start()

    def _watch_loop_stall(self) -> None:
        while not self._stop.wait(1.0):
            try:
                self._lock_if_loop_stalled_and_idle()
            except Exception:
                log.exception("[Guard] loop-stall check failed")

    def _lock_if_loop_stalled_and_idle(self) -> bool:
        guard = self._loop_guard()
        stalled_for = guard.stalled_for()
        if stalled_for < LOOP_STALL_S:
            return False
        idle_seconds = get_idle_seconds()
        if (
            not getattr(self, "_input_idle_soft_lock_armed", True)
            and idle_seconds > SOFT_LOCK_IDLE_REARM_SECONDS
            and time.monotonic() < getattr(self, "_soft_lock_release_grace_until", 0.0)
        ):
            return False  # just unlocked: same grace the loop gives, so a fresh unlock is not undone
        idle_timeout = self._current_idle_timeout()
        if not should_idle_lock_while_stalled(
            stalled_for_s=stalled_for,
            threshold_s=LOOP_STALL_S,
            state_can_idle_lock=self._stall_guard_can_lock(),
            idle_seconds=idle_seconds,
            idle_timeout_s=idle_timeout,
        ):
            return False
        with self._state_gate().lock:
            if (not self._stall_guard_can_lock() or guard.stalled_for() < LOOP_STALL_S
                    or get_idle_seconds() < idle_timeout):
                return False  # the loop resumed, the user returned, or state changed
            log.warning("[Guard] main loop stalled %.0fs and input idle %.0fs - soft-locking", stalled_for, idle_seconds)
            audit_log.record("loop_stalled", stalled_s=round(stalled_for, 1))
            self._enter_soft_lock(f"loop_stalled_idle_{idle_seconds:.0f}s")
            self._loop_wake.set()
        return True

    def _stall_guard_can_lock(self) -> bool:
        if getattr(self, "_suspended", False) or self._pending_session_count():
            return False
        if self.state in (State.ACTIVE, State.CAMERA_UNAVAILABLE):
            return True
        return (self.state in (State.IDLE, State.SCANNING)
                and (getattr(self, "_idle_probe_starting", False)
                     or getattr(self, "_idle_check_deadline", 0.0) > 0.0))

    def _drain_session_events(self) -> None:
        while True:
            try:
                event = self._session_events.get_nowait()
            except queue.Empty:
                return
            self._handle_session_event(event)

    def _drain_ui_commands(self) -> None:
        while True:
            try:
                command, detail = self._ui_commands.get_nowait()
            except queue.Empty:
                return
            self._handle_ui_command(command, detail)

    def _handle_session_event(self, event: SessionEvent, *, _from_resume_deadline: bool = False) -> None:
        if event in (SessionEvent.SYSTEM_SUSPEND, SessionEvent.SYSTEM_RESUME):
            self._loop_guard().beat()
            if event == SessionEvent.SYSTEM_RESUME and not _from_resume_deadline:
                if not getattr(self, "_suspended", False) and getattr(self, "_resumed_by_fallback", False):
                    self._resumed_by_fallback = False
                    return
            self._suspended = event == SessionEvent.SYSTEM_SUSPEND
            if self._suspended:
                self._resumed_by_fallback = False
                self._resume_deadline = time.monotonic() + 5.
            else:
                self._resumed_by_fallback = _from_resume_deadline
                self._resume_grace_until = time.monotonic() + RESUME_CAMERA_GRACE_S
                if getattr(self, "_standby", None) is not None:
                    self._standby.resumed(time.monotonic())
            self._break_owner_consensus()
            FaceState.clear()  # recognition from before the sleep grants nothing after it
            if self.state in (State.SOFT_LOCK, State.SOCIAL_LOCK) and self._soft_lock_verify_until:
                self._finish_verification_timing("power_interrupted")
                self._soft_lock_verify_until = self._soft_lock_verification_started_at = 0.
                self._restore_passive_hint()
            self._release_camera()
            return
        if event == SessionEvent.MANUAL_PRIVACY_LOCK:
            self._lock_from_shortcut()
            return
        if event in (SessionEvent.SESSION_LOCK, SessionEvent.SESSION_LOGOFF):
            log.info("Session event %s -> SYSTEM_LOCKED", event.value)
            pending = getattr(self, "_windows_lock_exit_pending", False)
            self._windows_lock_exit_pending = False
            self._windows_lock_pending_until = 0.0
            self._transition(State.SYSTEM_LOCKED)
            if event == SessionEvent.SESSION_LOCK and (pending or getattr(self, "_manual_once", False)):
                # Windows lock was requested from the overlay and has now actually engaged.
                self._complete_windows_lock_handoff()
            return
        if event in (SessionEvent.SESSION_UNLOCK, SessionEvent.SESSION_LOGON):
            log.info("Session event %s -> Unlocked, stopping main processes", event.value)
            self._windows_lock_exit_pending = False
            self._windows_lock_pending_until = 0.0
            self._publish_lock_marker("UNLOCKED")
            self._idle_check_deadline = 0.0
            self._defer_input_idle_soft_lock()
            self._transition(State.IDLE)
            if getattr(self, "_idle_check_mode", False) and not getattr(self, "_persistent_idle_loop", False):
                self.schedule_exit()
            return
        log.info(
            "Ignoring unknown session event: %s",
            getattr(event, "value", event),
        )

    def _lock_from_shortcut(self, *, release_camera: bool = True) -> None:
        gate = self._state_gate()
        with gate.lock:
            if (self._stop.is_set() or getattr(self, "_windows_lock_exit_pending", False)
                    or self.state not in (State.IDLE, State.SCANNING, State.ACTIVE, State.CAMERA_UNAVAILABLE)):
                return
            # Starting the UI is idempotent, and the IPC retains the lock for a late client.
            try:
                self._launch_ui()
            except OSError:
                log.exception("Could not show the privacy overlay for the manual shortcut")
                return
            gate.bump()
            self._enter_soft_lock_locked("manual_lock")
        if release_camera:
            self._release_camera()

    def _handle_ui_command(self, command: str, detail: str) -> None:
        if command == "emergency_lock":
            gate = self._state_gate()
            with gate.lock:
                gate.clear_urgent()
                if getattr(self, "state", None) is State.SHUTTING_DOWN:
                    audit_log.record("control_refused_after_commit", action="emergency_lock")
                    return
                log.warning("UI requested emergency lock from %s", detail or "unknown")
                self._transition(State.HOSTILE_LOCK)
            return
        if command == "windows_lock_used":
            try:
                self._begin_windows_lock_confirmation()
            finally:
                self._state_gate().clear_urgent()
            return
        if getattr(self, "state", None) is State.SHUTTING_DOWN:
            return
        if command != "verify_requested":
            log.warning("Ignoring unknown UI command: %s", command)
            return
        if self.state not in (State.SOFT_LOCK, State.SOCIAL_LOCK):
            log.debug("Ignoring verify_requested while state=%s", self.state.name)
            return
        if getattr(self, "_windows_lock_exit_pending", False):
            return
        # Commands are drained before the idle/passive loop settles expired attempts.
        self._expire_soft_lock_verification_if_needed()
        if getattr(self, "_soft_lock_verify_until", 0.0) > 0.0:
            log.info("[CMD] verify_requested ignored — verification already active")
            return
        if self._broadcast_retry_wait():
            log.info("[CMD] verify_requested ignored — cooldown active")
            return
        if getattr(self, "_camera_fault_active", False) and not self._camera_health_tracker().ready_to_retry():
            remaining = max(1, math.ceil(self._camera_health_tracker().seconds_until_retry()))
            self.ipc.broadcast_state("camera_fault", detail=f"Camera unavailable. Retry in {remaining}s")
            return
        if input_desktop_available():
            self._start_soft_lock_verification(detail or "ui")
        else:
            self._restore_passive_hint()

    def _begin_windows_lock_confirmation(self) -> None:
        """The overlay asked Windows to lock. That request is not yet a lock.

        LockWorkStation returns as soon as the request is accepted; the lock engages
        asynchronously. Protection (the shield, lock_state.txt, this process) is only handed over
        once Windows reports a locked session through a WTS notification or session query.
        Until then the soft lock stays authoritative.
        """
        with self._state_gate().lock:
            if self.state == State.SHUTTING_DOWN:
                return
            self._begin_windows_lock_confirmation_locked()

    def _begin_windows_lock_confirmation_locked(self) -> None:
        if self.state in (State.SOFT_LOCK, State.SOCIAL_LOCK) and getattr(self, "_soft_lock_verify_until", 0):
            self._finish_verification_timing("windows_handoff")
            self._soft_lock_verify_until = 0.0
            self._soft_lock_verification_started_at = 0.0
            self._soft_lock_fast_pass_frames = self._soft_lock_owner_candidate_frames = 0
        if self.state == State.SYSTEM_LOCKED or windows_session_locked() is True:
            self._complete_windows_lock_handoff()
            return
        self._windows_lock_exit_pending = True
        self._windows_lock_pending_until = time.monotonic() + WINDOWS_LOCK_CONFIRM_S
        log.info("[CMD] Windows lock requested - keeping protection until the lock is observed")

    def _commit_control_shutdown(self) -> str:
        gate = self._state_gate()
        with gate.lock:
            if self.state == State.SHUTTING_DOWN:
                return "accepted"
            if not getattr(self, "_control_ready", False) or self._stop.is_set():
                return "starting"
            if getattr(self, "_windows_lock_exit_pending", False):
                return "windows_lock_pending"
            if getattr(self, "_idle_probe_starting", False) or getattr(self, "_idle_check_deadline", 0) > 0:
                return "probe_active"
            if gate.urgent_pending or getattr(self, "_session_events", None) and not self._session_events.empty():
                return "state_pending"
            reason = SHUTDOWN_STATE_POLICY.get(self.state, "state_unknown")
            if reason == "accepted":
                gate.bump()
                self.state = State.SHUTTING_DOWN
                self._loop_wake.set()
            return reason

    @staticmethod
    def _is_control_peer(pid: int) -> bool:
        # A restarted Control Center can adopt a worker. Parent PID alone does not prove identity.
        # Same-account processes that can modify this installation remain outside this boundary.
        import psutil

        try:
            proc = psutil.Process(pid)
            started = proc.create_time()
            if not verify_client_identity(pid, label="ShutdownServer"):
                return False
            image = Path(proc.exe()).resolve()
            if getattr(sys, "frozen", False):
                root = Path(sys.executable).resolve().parent.parent
                matches = image == root / "MajestyGuard" / "MajestyGuard.exe"
            else:
                argv = proc.cmdline()
                matches = (image == Path(psutil.Process().exe()).resolve()
                           and (argv[1:] in (["-m", "app.main"], ["-m", "app.main", "--background"])
                                and Path(proc.cwd()).resolve() == _ROOT_DIR.resolve()
                                or len(argv) > 1 and Path(argv[1]).resolve() == _ROOT_DIR / "app" / "main.py"))
            return matches and psutil.Process(pid).create_time() == started
        except (psutil.Error, OSError, ValueError):
            return False

    def _handle_control_request(self, action: str) -> str:
        if action == "lock_now":
            with self._state_gate().lock:
                if self._stop.is_set() or self._pending_session_count():
                    return "state_pending"
                if not self._control_ready:
                    return "starting"
                if (getattr(self, "_windows_lock_exit_pending", False) or self.state not in
                        (State.IDLE, State.SCANNING, State.ACTIVE, State.CAMERA_UNAVAILABLE)):
                    return "locked"
                self._queue_session_event(SessionEvent.MANUAL_PRIVACY_LOCK)
                return "lock_queued"
        if action not in ("pause", "stop", "quit"):
            return "state_unknown"
        result = self._commit_control_shutdown()
        audit_log.record("control_committed" if result == "accepted" else "control_denied",
                         action=action, reason=result)
        return result

    def _expire_windows_lock_confirmation(self) -> None:
        until = getattr(self, "_windows_lock_pending_until", 0.0)
        if not until or time.monotonic() < until:
            return
        self._windows_lock_pending_until = 0.0
        if not getattr(self, "_windows_lock_exit_pending", False):
            return
        if windows_session_locked() is True:
            # The WTS event was missed but the lock is real.
            log.info("[CMD] Windows lock confirmed via session query after missed event")
            self._transition(State.SYSTEM_LOCKED)
            self._windows_lock_exit_pending = False
            self._complete_windows_lock_handoff()
            return
        self._windows_lock_exit_pending = False
        log.warning("[CMD] Windows lock was requested but never observed - staying protected")
        audit_log.record("windows_lock_not_observed")
        if self.state in (State.SOFT_LOCK, State.SOCIAL_LOCK, State.HOSTILE_LOCK):
            self.ipc.broadcast_state(
                self._lock_overlay_state_name(),
                detail=("Windows lock did not engage. Press Tab twice to retry"
                        if self.state is State.HOSTILE_LOCK else "Windows lock did not engage. Press Space to verify"),
            )

    def _complete_windows_lock_handoff(self) -> None:
        """Windows now owns protection: park (persistent) or exit (one-shot idle check)."""
        self._windows_lock_exit_pending = False
        self._windows_lock_pending_until = 0.0
        if getattr(self, "_persistent_idle_loop", False):
            log.info("[CMD] Windows lock observed - parking camera in SYSTEM_LOCKED until session unlock")
            self._publish_lock_marker("UNLOCKED")
            if self.state != State.SYSTEM_LOCKED:
                self._transition(State.SYSTEM_LOCKED)
            return
        log.info("[CMD] Windows lock observed - scheduling clean teardown")
        self.schedule_exit()

    def schedule_exit(self) -> None:
        """Schedule clean exit of daemon process."""
        log.info("[Daemon] schedule_exit called — scheduling clean teardown in 0.5s")
        self._publish_lock_marker("UNLOCKED")
        self._exit_epoch = self._state_gate().epoch
        self._exit_at = time.monotonic() + 0.5

    def _claim_scheduled_exit(self) -> bool:
        """Never let a delayed exit tear down a newer lock."""
        deadline = getattr(self, "_exit_at", None)
        if deadline is None or time.monotonic() < deadline:
            return False
        gate = self._state_gate()
        with gate.lock:
            if gate.epoch != self._exit_epoch:
                del self._exit_at
                return False
            if gate.urgent_pending or (hasattr(self, "_session_events") and not self._session_events.empty()):
                return False
            gate.bump()
            self.state = State.SHUTTING_DOWN
            return True

    def _write_daemon_pid(self) -> None:
        """Write this daemon's PID to daemon.pid for monitor watchdog."""
        try:
            pid_file = _MG_STATE_DIR / "daemon.pid"
            pid_file.write_text(str(os.getpid()), encoding="utf-8")
        except OSError as e:
            log.warning("Failed to write daemon.pid: %s", e)
        # PID + creation time, so a recycled PID is never taken for this daemon.
        _write_identity(_MG_STATE_DIR / _IDENTITY_RECORD)

    def teardown(self) -> None:
        """Called exactly once on successful owner verification to cleanly exit.

        Idempotent — calling twice must not crash.
        """
        if getattr(self, "_is_tearing_down", False):
            log.info("[Teardown] Already tearing down — skipping duplicate call")
            return
        self._is_tearing_down = True

        log.info("[Teardown] Starting clean teardown sequence")

        # 1. Signal UI to exit cleanly and wait briefly
        try:
            self.ipc.broadcast_state("exit")
            time.sleep(0.5)
        except Exception as e:
            log.warning("[Teardown] Failed to broadcast exit: %s", e)

        # The overlay covers the screen without modifying Explorer.
        log.info("[Teardown] Clearing FaceState")
        try:
            FaceState.clear()
        except Exception as e:
            log.error("[Teardown] FaceState clear failed: %s", e)

        # 4. Write UNLOCKED to lock_state.txt
        log.info("[Teardown] Writing UNLOCKED to lock_state.txt")
        self._publish_lock_marker("UNLOCKED")

        # 5. Remove daemon.pid
        log.info("[Teardown] Removing daemon.pid")
        try:
            pid_file = _MG_STATE_DIR / "daemon.pid"
            if pid_file.exists():
                pid_file.unlink(missing_ok=True)
            (_MG_STATE_DIR / _IDENTITY_RECORD).unlink(missing_ok=True)
        except OSError as e:
            log.warning("[Teardown] Failed to remove daemon.pid: %s", e)

        # 6. Stop overlay (terminates the process if it's still alive)
        log.info("[Teardown] Stopping overlay process")
        try:
            self._stop_owned_overlay()
        except Exception as e:
            log.error("[Teardown] Overlay stop failed: %s", e)

        # 7. Shut down all subsystems
        log.info("[Teardown] Shutting down subsystems")
        try:
            self._shutdown()
        except Exception as e:
            log.error("[Teardown] Subsystem shutdown failed: %s", e)

        # 8. Exit cleanly
        log.info("[Teardown] Exiting full daemon")
        sys.exit(0)

    def _shutdown(self) -> None:
        log.info("Shutting down")
        self._end_attempt("ambiguous", "worker_shutdown")
        if hasattr(self, "_stop"):
            self._stop.set()
        if hasattr(self, "_whcdf_stop"):
            self._whcdf_stop.set()
        if getattr(self, "session_monitor", None):
            self.session_monitor.stop()
        if getattr(self, "_control_server", None):
            self._control_server.stop()
        # Before the pipe closes: the overlay is asked to exit over it.
        self._stop_owned_overlay()
        if hasattr(self, "ipc"):
            self.ipc.stop()
        if getattr(self, "command_ipc", None):
            self.command_ipc.stop()
        if getattr(self, "service_ipc", None):
            self.service_ipc.stop()
        self._release_camera()
        if getattr(self, "face_eng", None):
            self.face_eng.shutdown()
        FaceState.clear()
        log.info("Daemon stopped")

    def _run_loop(self) -> None:
        run_started_at = time.monotonic()
        limits = []
        if MAX_FRAMES > 0:
            limits.append(f"max frames {MAX_FRAMES}")
        if MAX_SECONDS > 0:
            limits.append(f"max seconds {MAX_SECONDS:.1f}")
        limit_text = ", " + ", ".join(limits) if limits else ""
        log.info("Camera loop started - target %d FPS%s", TARGET_FPS, limit_text)
        frame_no = 0

        while not self._stop.is_set():
            # Clear before draining: a command posted after the drain leaves
            # the event set, so it cannot sleep through the next passive wait.
            self._loop_wake.clear()
            if self._stop.is_set():
                break
            self._loop_guard().beat()
            if self.state is State.SHUTTING_DOWN:
                self.teardown()
                break
            self._drain_session_events()
            if getattr(self, "_suspended", False) and self.state != State.SHUTTING_DOWN:
                if time.monotonic() < self._resume_deadline:
                    self._loop_wake.wait(.25)
                    continue
                # The session listener can be rebuilt between the two notices.
                self._handle_session_event(SessionEvent.SYSTEM_RESUME, _from_resume_deadline=True)
            self._drain_ui_commands()
            self._expire_windows_lock_confirmation()
            if self._cancel_interrupted_verification():
                self._release_camera()
                continue
            if self.state is State.SHUTTING_DOWN:
                continue
            if self._claim_scheduled_exit():
                log.info("[MainLoop] Scheduled exit time reached — tearing down")
                self.teardown()
                break
            if self._stop_after_time_limit(run_started_at):
                break
            if self.state in (State.ACTIVE, State.IDLE) and self._idle_check_mode and hasattr(self, "_exit_at"):
                # Only the Island's confirmation is still running. Do not reopen
                # the camera or interpret the same idle interval as a new lock.
                self._stop.wait(0.05)
                continue
            loop_start = time.monotonic()
            if self._expire_idle_check_if_needed():
                self._pace(loop_start)
                continue
            if self.state == State.SYSTEM_LOCKED:
                self._release_camera()
                if standby := getattr(self, "_standby", None):
                    standby.idle(remaining=float("inf"), now=time.monotonic())
                self._loop_wake.wait(0.5)
                continue
            if self.state == State.CAMERA_UNAVAILABLE:
                if self._maybe_enter_soft_lock_for_input_idle():
                    self._pace(loop_start)
                    continue
                self._retry_unavailable_camera()
                self._loop_wake.wait(0.5)
                continue
            if self._maybe_enter_soft_lock_for_input_idle():
                self._pace(loop_start)
                continue
            if self._handle_persistent_idle_park():
                continue
            if self._is_soft_lock_passive():
                self._handle_passive_soft_lock()
                continue
            if not self._ensure_inference_ready():
                self._prime_requested_capture()
                self._loop_wake.wait(0.05)
                continue
            if self._cap is None:
                if not self._open_camera(max_attempts=1, retry_delay_s=0):
                    self._loop_wake.wait(0.5)
                    continue
            self._mark_verification_phase("camera_ready")
            capture_start = time.perf_counter() if os.environ.get("MG_PROFILE_PIPELINE") == "1" else None
            gate = self._state_gate()
            with gate.lock:
                if self._is_soft_lock_passive() or self.state in (State.SHUTTING_DOWN, State.SYSTEM_LOCKED):
                    continue
                read_epoch = gate.epoch
            frame = self._camera_call(read_bgr_frame, self._cap, epoch=read_epoch)
            if gate.is_stale(read_epoch, self._pending_session_count()):
                if frame is not None:
                    frame.fill(0)
                    del frame
                continue
            if capture_start is not None:
                log.info("[PipelineTiming] camera_read_ms=%.2f", (time.perf_counter() - capture_start) * 1000)
            if frame is None:
                self._handle_camera_read_failure()
                self._loop_wake.wait(0.5)
                continue
            try:
                self._mark_verification_phase("first_frame")
                self._camera_read_failures = 0
                reopen = self._observe_frame_health(frame)
                if not reopen:
                    frame_no += 1
                    if self.state != State.IDLE or not self._should_skip_idle_frame(frame):
                        self._tick_guarded(frame, frame_no)
            finally:
                # The prefilter and fault paths never reach FaceEngine's wipe.
                # The parked loop may wait indefinitely before the next read.
                frame.fill(0)
                del frame
            if reopen:
                self._loop_wake.wait(0.5)
                continue
            if self._stop_after_frame_limit(frame_no) or self._stop_after_time_limit(run_started_at):
                break
            self._pace(loop_start)

    def _stop_after_frame_limit(self, frame_no: int) -> bool:
        if MAX_FRAMES <= 0 or frame_no < MAX_FRAMES:
            return False
        log.info("Dry-run frame limit reached (%d); stopping daemon", frame_no)
        self._stop.set()
        return True

    def _stop_after_time_limit(self, run_started_at: float) -> bool:
        if MAX_SECONDS <= 0:
            return False
        elapsed = time.monotonic() - run_started_at
        if elapsed < MAX_SECONDS:
            return False
        log.info("Dry-run time limit reached (%.1fs); stopping daemon", elapsed)
        self._stop.set()
        return True

    def _pace(self, loop_start: float) -> None:
        sleep_for = FRAME_INTERVAL_S - (time.monotonic() - loop_start)
        if sleep_for > 0:
            time.sleep(sleep_for)

    def _parked_idle_seconds(self) -> float:
        # Windows may still report input idle from before a hands-free unlock.
        # Measure from the later of last input and last verified presence.
        elapsed = get_idle_seconds()
        verified_at = getattr(self, "_idle_reset_at", None)
        if verified_at is not None:
            elapsed = min(elapsed, max(0.0, time.monotonic() - verified_at))
        return elapsed

    def _prime_requested_capture(self) -> None:
        """Overlap a requested camera start with a parked model reload.

        The loop remains the sole camera owner. No frame captured before
        readiness contributes to face matching or the liveness window.
        """
        gate = self._state_gate()
        with gate.lock:
            epoch = gate.epoch
            if (self._stop.is_set() or gate.is_stale(epoch, self._pending_session_count())
                    or getattr(self, "_windows_lock_exit_pending", False)):
                return
            requested = self._is_soft_lock_verifying()
            probing = (self.state in (State.IDLE, State.SCANNING)
                       and getattr(self, "_idle_check_deadline", 0.) > time.monotonic())
            if not requested and not probing:
                return
        if self._cap is None:
            if requested and self._open_camera(max_attempts=1, retry_delay_s=0, expected_epoch=epoch):
                self._mark_verification_phase("camera_ready")
            return
        # A driver can queue frames while the native sessions initialize.
        # Drain without feeding them to the detector or recording them.
        frame = self._camera_call(read_bgr_frame, self._cap, epoch=epoch)
        if frame is not None:
            frame.fill(0)

    def _ensure_inference_ready(self) -> bool:
        standby = getattr(self, "_standby", None)
        retry_at = getattr(self, "_boot_retry_at", None)
        if standby is None and retry_at is None:
            return True
        # The passive loop never gets here. Retry on a deliberate request only.
        if standby is None and time.monotonic() >= retry_at and self._load_for_start():
            self._loop_guard().beat()
            self._warmup_inference()
            self._loop_guard().beat()
            self._standby = standby = ModelStandby(
                self.face_eng, now=time.monotonic(),
                report=lambda value: self._report_worker_status("models", value))
        status = standby.require(now=time.monotonic()) if standby is not None else "unavailable"
        if status == "ready":
            self._models_unavailable = False
            self._mark_verification_phase("models_ready")
            return True
        if status == "warming":
            return False
        with self._state_gate().lock:
            if (self._stop.is_set() or self._pending_session_count()
                    or getattr(self, "_windows_lock_exit_pending", False)
                    or self.state in (State.SYSTEM_LOCKED, State.SHUTTING_DOWN, State.HOSTILE_LOCK)):
                return False
            self._models_unavailable = True
            # No face decision was possible. Respect the model loader's backoff
            # and any existing hold without adding an identity failure.
            self._verify_cooldown_until = max(
                getattr(self, "_verify_cooldown_until", 0.0), time.monotonic() + MODEL_RETRY_S)
            if self.state in (State.SOFT_LOCK, State.SOCIAL_LOCK):
                self._finish_verification_timing("models_unavailable")
                self._soft_lock_verify_until = self._soft_lock_verification_started_at = 0.0
                self._break_owner_consensus()
                self._last_check_reason = "models_unavailable"
                self._broadcast_retry_wait()
            else:
                self._enter_soft_lock("models_unavailable")
        self._release_camera()
        return False

    def _handle_persistent_idle_park(self) -> bool:
        """When MG_PERSISTENT_IDLE_LOOP=1 and state is IDLE with no active probe,
        keep the camera released and Dynamic Island hidden until input idle hits threshold."""
        if not getattr(self, "_persistent_idle_loop", False):
            return False
        if self.state != State.IDLE or getattr(self, "_idle_check_deadline", 0.0) > 0.0:
            return False

        self._release_camera()
        idle_seconds = self._parked_idle_seconds()
        target_idle = self._current_idle_timeout()
        if standby := getattr(self, "_standby", None):
            now = time.monotonic()
            # A quietly watching owner can get another probe soon. Avoid
            # repeatedly unloading and reloading while no input has resumed.
            last = getattr(self, "_quiet_owner_at", None)
            quiet = last is not None and target_idle <= 65 and now - last <= idle_seconds + .5
            standby.idle(remaining=target_idle - idle_seconds, now=now, quiet_owner=quiet)
        if idle_seconds < target_idle:
            self._loop_wake.wait(0.2)
            return True
        # Confirm the boundary on the next poll. Input can race the first
        # sample, but must never dismiss an already started verification.
        if self._loop_wake.wait(0.2) or self._stop.is_set():
            return True
        idle_seconds = self._parked_idle_seconds()
        target_idle = self._current_idle_timeout()
        if idle_seconds < target_idle or self._loop_wake.is_set():
            return True

        self._input_idle_soft_lock_armed = True
        log.info("System idle threshold reached (%.1fs >= %.1fs) — starting owner probe", idle_seconds, target_idle)
        self._start_idle_probe()
        return True

    def _start_idle_probe(self, *, ready=None) -> tuple[float, float]:
        gate = self._state_gate()
        with gate.lock:
            if self.state not in (State.IDLE, State.SCANNING) or self._stop.is_set():
                now = time.perf_counter()
                return now, now
            epoch = gate.epoch
            self._idle_probe_starting = True
        try:
            with gate.lock:
                if not self._idle_probe_is_current(epoch):
                    now = time.perf_counter()
                    return now, now
                self._start_attempt("idle_probe")
                self._probe_desktop_epoch = self._desktop_interruptions()
                self._probe_started_at = time.monotonic()
                self._probe_camera_ms = None
                self._probe_first_frame_ms = None
                self._publish_lock_marker("VERIFYING")
                self._set_idle_check_phase("STARTING_UI")
                self._launch_ui()
                self.ipc.broadcast_state("idle_detected", detail="System Idle Detected")
                self._set_idle_check_phase("CAMERA_OPENING")
                self._loop_guard().beat()
            started = time.perf_counter()
            opened = self._open_camera(max_attempts=min(2, CAMERA_RETRY_ATTEMPTS),
                                       retry_delay_s=min(0.5, CAMERA_RETRY_DELAY_S), expected_epoch=epoch)
            ended = time.perf_counter()
            self._probe_camera_ms = round((ended - started) * 1000)
            if ready is not None:
                ready()
            if opened:
                with gate.lock:
                    if self._idle_probe_is_current(epoch):
                        now = time.monotonic()
                        self._idle_check_deadline = now + IDLE_OWNER_PROBE_SECONDS
                        self._next_idle_full_scan = now + 1.0
                        self._set_idle_check_phase("PROBING")
                        self.ipc.broadcast_state("scanning", detail="Verifying...")
                        return started, ended
                self._release_camera()
            return started, ended
        finally:
            with gate.lock:
                self._idle_probe_starting = False

    def _idle_probe_is_current(self, epoch: int) -> bool:
        gate = self._state_gate()
        with gate.lock:
            return (gate.epoch == epoch and self.state in (State.IDLE, State.SCANNING)
                    and not self._stop.is_set())

    def _replay_hold_seconds(self) -> int:
        read = getattr(getattr(self, "face_eng", None), "replay_hold_seconds", None)
        seconds = read() if callable(read) else 0
        return seconds if isinstance(seconds, int) and seconds > 0 else 0

    def _broadcast_retry_wait(self) -> bool:
        remaining = getattr(self, "_verify_cooldown_until", 0.0) - time.monotonic()
        # The replay guard outlives an individual burst. Do not invite a retry
        # that cannot succeed or keep refreshing the hold with more frames.
        hold = self._replay_hold_seconds()
        if hold > 0:
            self.ipc.broadcast_state("verify_failed", detail=f"repeated_frames:{max(hold, math.ceil(remaining))}")
            return True
        if remaining <= 0:
            return False
        seconds = math.ceil(remaining)
        reason = getattr(self, "_last_check_reason", "")
        detail = (f"{reason}:{seconds}" if reason in {"multiple_faces", "models_unavailable"}
                  else f"Retry cooldown ({seconds}s)")
        self.ipc.broadcast_state("verify_failed", detail=detail)
        return True

    def _handle_passive_soft_lock(self) -> None:
        self._set_vcam_keepwarm(True)
        if getattr(self, "_windows_lock_exit_pending", False):
            self.ipc.broadcast_state(self._lock_overlay_state_name(), detail="Waiting for Windows sign-in")
        elif self.state == State.HOSTILE_LOCK:
            self.ipc.broadcast_state("hostile_lock", detail="Security hold")
        elif getattr(self, "_camera_fault_active", False):
            self.ipc.broadcast_state(
                "camera_fault",
                detail=self._camera_health_tracker().diagnosis().overlay_text(manual_retry=True),
            )
        elif not self._broadcast_retry_wait():
            if getattr(self, "_models_unavailable", False):
                self.ipc.broadcast_state(self._lock_overlay_state_name(), detail="models_unavailable")
            elif getattr(self, "_last_check_reason", "") == "multiple_faces":
                self.ipc.broadcast_state("locked_passive", detail="multiple_faces")
            else:
                self.ipc.broadcast_state(self._lock_overlay_state_name(), detail="Press Space to verify")
        if OVERLAY_WATCHDOG_ENABLED:
            self._ensure_overlay_alive_if_needed()
        # Passive lock must be camera-cold: only a deliberate UI request can
        # open the device and begin a bounded verification burst.
        self._release_camera()
        if standby := getattr(self, "_standby", None):
            now = time.monotonic()
            if (now < getattr(self, "_warm_locked_until", 0.0)
                    and not getattr(self, "_windows_lock_exit_pending", False)
                    and not getattr(self, "_models_unavailable", False)):
                self._models_unavailable = standby.require(now=now, speculative=True) == "unavailable"
            else:
                standby.idle(remaining=float("inf"), now=now)
        self._loop_wake.wait(PASSIVE_LOOP_SLEEP_S)

    def _start_overlay_watchdog(self) -> None:
        if not OVERLAY_WATCHDOG_ENABLED:
            return
        if self._overlay_watchdog_thread and self._overlay_watchdog_thread.is_alive():
            return
        self._overlay_watchdog_thread = threading.Thread(
            target=self._watch_overlay,
            name="mg-overlay-watchdog",
            daemon=True,
        )
        self._overlay_watchdog_thread.start()

    def _watch_overlay(self) -> None:
        while not self._stop.is_set():
            self._ensure_overlay_alive_if_needed()
            self._stop.wait(OVERLAY_WATCHDOG_INTERVAL_S)

    def _ensure_overlay_alive_if_needed(self) -> None:
        if self.state not in (State.SOFT_LOCK, State.SOCIAL_LOCK, State.HOSTILE_LOCK):
            return
        if self._overlay_proc is not None and self._overlay_proc.poll() is None:
            return
        log.warning("[Overlay] Overlay died or is missing while locked - restarting")
        try:
            self._launch_overlay()
        except OSError:
            log.exception("[Overlay] restart failed; will retry")

    def _launch_ui(self) -> None:
        with self._state_gate().lock:
            if getattr(self, "state", None) is not State.SHUTTING_DOWN:
                self._launch_ui_locked()

    def _launch_ui_locked(self) -> None:
        ui_path = _ROOT_DIR / "ui" / "main.py"
        if self._overlay_proc is not None and self._overlay_proc.poll() is None:
            return
        env = dict(os.environ)
        env.setdefault("PYTHONUNBUFFERED", "1")
        env["MG_DAEMON_PID"] = str(os.getpid())  # lets the UI exit if this daemon dies
        env.pop("MG_DAEMON_CREATE_TIME", None)
        created = creation_time(os.getpid())
        if created:
            env["MG_DAEMON_CREATE_TIME"] = str(created)
        quit_flag = _MG_STATE_DIR / "ui_quit.flag"
        try:
            quit_flag.unlink(missing_ok=True)       # a stale request must not kill the new UI
        except OSError:
            pass
        env["MG_UI_QUIT_FLAG"] = str(quit_flag)
        packaged_ui = Path(env.get("MG_UI_EXECUTABLE", ""))
        if getattr(sys, "frozen", False) and not packaged_ui.is_file():
            sibling = Path(sys.executable).resolve().parent.parent / "MajestyGuardUI" / "MajestyGuardUI.exe"
            if not sibling.is_file():
                raise FileNotFoundError("Privacy overlay is missing. Reinstall MajestyGuard to repair it.")
            packaged_ui = sibling
        command = [str(packaged_ui)] if packaged_ui.is_file() else [sys.executable, str(ui_path)]
        self._overlay_proc = subprocess.Popen(
            command,
            cwd=str(_ROOT_DIR),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def _launch_overlay(self) -> None:
        """Compatibility name: ui/main.py owns both Island and overlay."""
        self._launch_ui()

    def _owned_overlay_pid(self) -> Optional[int]:
        proc = self._overlay_proc
        if proc is None or proc.poll() is not None:
            return None
        return int(proc.pid)

    def _stop_owned_overlay(self) -> None:
        proc = getattr(self, "_overlay_proc", None)
        if proc is None or proc.poll() is not None:
            return
        # Ask the UI to leave through its normal shutdown (restores cursor clip,
        # hooks, gestures). terminate() skips all of that, so it is only the fallback.
        # The authenticated pipe carries the request that works while the lock overlay is
        # up; the flag file is only honoured by a UI that is not locking the screen.
        ipc = getattr(self, "ipc", None)
        if ipc is not None:
            try:
                ipc.broadcast_state("exit")
            except Exception:
                log.debug("exit broadcast failed", exc_info=True)
        flag = _MG_STATE_DIR / "ui_quit.flag"
        try:
            flag.write_text("quit\n", encoding="utf-8")
            proc.wait(timeout=2.5)
            return
        except (OSError, subprocess.TimeoutExpired):
            pass
        proc.terminate()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            proc.kill()

    def _start_monitor_watchdog(self) -> None:
        """Start background thread that relaunches the monitor if it dies while locked."""
        t = threading.Thread(target=self._monitor_watchdog_loop, name="mg-monitor-watchdog", daemon=True)
        t.start()

    def _monitor_watchdog_loop(self) -> None:
        """If monitor daemon dies while we are locked, relaunch it."""
        monitor_script = _DAEMON_DIR / "mg_monitor.py"
        while not self._stop.is_set():
            if self.state in (State.SOFT_LOCK, State.SOCIAL_LOCK, State.HOSTILE_LOCK):
                monitor_pid_file = _MG_STATE_DIR / "monitor.pid"
                if monitor_pid_file.exists():
                    try:
                        pid = int(monitor_pid_file.read_text(encoding="utf-8").strip())
                    except (OSError, ValueError):
                        pid = 0
                    if pid > 0:
                        try:
                            import psutil

                            monitor_alive = psutil.pid_exists(pid)  # existence check only: os.kill with signal 0 terminates on Windows
                        except ImportError:
                            monitor_alive = True
                        if not monitor_alive:
                            log.warning("[Watchdog] Monitor daemon (PID %d) died while locked — relaunching", pid)
                            subprocess.Popen(
                                [sys.executable, str(monitor_script)],
                                cwd=str(_ROOT_DIR),
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                            )
            self._stop.wait(0.5)

    def _tick_guarded(self, frame: np.ndarray, frame_no: int) -> None:
        """Run one frame under the transition gate; a transient error skips it instead of crashing.

        The epoch is captured before the frame is analysed. If a lock, a Windows session event or an
        emergency request lands while inference is running, the result is dropped (see
        ``_discard_stale_result``) instead of being applied over the newer decision.

        A crash costs a full cold start (model load) with no protection in between, so one odd
        frame must not cause one. Skipping a frame never unlocks anything and never resets the
        idle soft-lock; repeated failures still escalate to the crash path.
        """
        self._tick_token = self._state_gate().epoch
        try:
            self._tick(frame, frame_no)
            self._tick_error_streak = 0
        except Exception as exc:
            self._break_owner_consensus()
            streak = getattr(self, "_tick_error_streak", 0) + 1
            self._tick_error_streak = streak
            log.error("Frame processing failed (%d/%d): %s", streak, TICK_ERRORS_BEFORE_CRASH, exc, exc_info=True)
            if streak == 1:
                audit_log.record("tick_error", error=type(exc).__name__)
            if streak >= TICK_ERRORS_BEFORE_CRASH:
                raise
            self._loop_wake.wait(0.2)
        finally:
            self._tick_token = None

    def _tick(self, frame: np.ndarray, frame_no: int) -> None:
        if self.state == State.IDLE:
            self._tick_idle(frame)
        elif self.state == State.SCANNING:
            self._tick_scanning(frame, frame_no)
        elif self.state == State.ACTIVE:
            self._tick_active(frame, frame_no)
        elif self.state in (State.SOFT_LOCK, State.SOCIAL_LOCK, State.HOSTILE_LOCK):
            self._tick_soft_lock(frame, frame_no)

    def _current_idle_timeout(self) -> float:
        settings_file = _MG_STATE_DIR / "settings.json"
        try:
            mtime = settings_file.stat().st_mtime_ns
            if mtime != getattr(self, "_settings_mtime", None):
                with settings_file.open("rb") as stream:
                    data = json.loads(stream.read(8192).decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("settings root is not an object")
                val = data.get("idle_timeout_seconds")
                if isinstance(val, int) and not isinstance(val, bool) and 15 <= val <= 1800:
                    self._dynamic_idle_timeout = float(val)
                    if monitor := getattr(self, "session_monitor", None):
                        monitor.prefer_shortcut(data.get("lock_shortcut", "L"))
                    self._settings_mtime = mtime
                    log.info("Hot-reloaded idle timeout from settings.json: %.0fs", self._dynamic_idle_timeout)
        except FileNotFoundError:
            pass  # not written yet
        except (OSError, ValueError, RecursionError) as exc:
            # Keep the last known setting and retry the same revision next poll.
            if not getattr(self, "_settings_warned", False):
                self._settings_warned = True
                log.warning("settings.json is unreadable (%s): saved lock options are not being applied",
                            type(exc).__name__)
        else:
            self._settings_warned = False
        return float(getattr(self, "_dynamic_idle_timeout", SOFT_LOCK_IDLE_SECONDS))

    def _maybe_enter_soft_lock_for_input_idle(self) -> bool:
        if getattr(self, "state", None) not in (State.ACTIVE, State.CAMERA_UNAVAILABLE):
            return False
        idle_seconds = get_idle_seconds()
        if not getattr(self, "_input_idle_soft_lock_armed", True):
            if idle_seconds <= SOFT_LOCK_IDLE_REARM_SECONDS:
                self._input_idle_soft_lock_armed = True
            elif time.monotonic() < getattr(self, "_soft_lock_release_grace_until", 0.0):
                return False
            else:
                self._input_idle_soft_lock_armed = True
        if idle_seconds < self._current_idle_timeout():
            return False
        self._enter_soft_lock(f"input_idle_{idle_seconds:.0f}s")
        return True

    def _break_owner_consensus(self) -> None:
        """A gap cannot bridge two runs of supposedly consecutive evidence."""
        self._marginal_fast_frames = 0
        self._stranger_frames = 0
        self._scanning_owner_candidate_frames = 0
        self._soft_lock_owner_candidate_frames = 0
        self._soft_lock_fast_pass_frames = 0
        self._solo_confirmed_frames = 0
        self._engine_evidence("break_consensus")

    def _engine_evidence(self, action: str) -> None:
        """The engine keeps its own evidence; a no-op before there is an engine."""
        if call := getattr(getattr(self, "face_eng", None), action, None):
            call()

    def _handle_camera_read_failure(self) -> None:
        self._break_owner_consensus()
        self._camera_read_failures += 1
        log.warning(
            "Camera read failed (%d/%d)",
            self._camera_read_failures,
            CAMERA_READ_FAILURES_BEFORE_UNAVAILABLE,
        )
        if self._camera_read_failures < CAMERA_READ_FAILURES_BEFORE_UNAVAILABLE:
            return
        log.warning("Camera read failure threshold reached - self-healing")
        self._camera_read_failures = 0
        self._release_camera()
        self._camera_health_tracker().record_no_frames()
        # Camera loss never forces a Windows lock. While locked the overlay
        # stays up with a diagnosis (Tab twice -> Windows password); while
        # unlocked the daemon waits in CAMERA_UNAVAILABLE and soft-locks on
        # input idle. Reopen attempts follow the health module's backoff.
        self._enter_camera_fault()

    def _tick_idle(self, frame: np.ndarray) -> None:
        start = getattr(self, "_probe_started_at", None)
        if start is not None and self._probe_first_frame_ms is None:
            self._probe_first_frame_ms = round((time.monotonic() - start) * 1000)
        detected = self._camera_call(self.presence.has_face, frame)
        with self._state_gate().lock:
            if self.state != State.IDLE or self._discard_stale_result():
                return
            if not detected:
                # A miss by the cheap prefilter is not evidence of absence.
                # Only retry inside a bounded probe, using normal verification.
                now = time.monotonic()
                if not (self._idle_check_mode and now < self._idle_check_deadline
                        and now >= getattr(self, "_next_idle_full_scan", 0.0)):
                    return
                self._next_idle_full_scan = now + 2.0
            log.info("STATE: IDLE -> SCANNING (%s)", "face detected" if detected else "prefilter retry")
            self._stranger_frames = 0
            self._transition(State.SCANNING)

    def _should_skip_idle_frame(self, frame: np.ndarray) -> bool:
        """An idle owner probe must not wait for incidental scene motion."""
        return not self._idle_check_mode and not self.motion.has_motion(frame)

    def _expire_idle_check_if_needed(self) -> bool:
        if not self._idle_check_mode or self.state not in (State.IDLE, State.SCANNING):
            return False
        if self._idle_check_deadline <= 0.0 or time.monotonic() < self._idle_check_deadline:
            return False
        self._idle_check_deadline = 0.0
        self._end_attempt("rejected", "idle_deadline")
        log.info("Idle owner probe elapsed without a verified owner (input idle now %.1fs, setting %.1fs)",
                 get_idle_seconds(), self._current_idle_timeout())
        self._enter_soft_lock("idle_check_timeout")
        return True

    def _finish_idle_check_owner(self, *, confidence: float, liveness: float) -> None:
        """Return a successful idle probe to the lightweight monitor or persistent idle park."""
        self._commit_verified_owner(confidence, liveness, from_overlay=False)

    def _deny_shared_frame(self, result) -> bool:
        """A second detection ends the whole attempt, not just this frame."""
        if getattr(result, "raw_face_count", 0) <= 1 and result.face_count <= 1:
            return False
        gate = self._state_gate()
        with gate.lock:
            if self._discard_stale_result() or getattr(self, "_windows_lock_exit_pending", False):
                return True
            self._break_owner_consensus()
            if self.state in (State.SCANNING, State.ACTIVE):
                self._end_attempt("ambiguous", "multiple_faces")
                self._enter_soft_lock("multiple_faces")
            elif self.state in (State.SOFT_LOCK, State.SOCIAL_LOCK):
                gate.bump()
                self._multiple_faces_hold = True
                FaceState.clear()
                self._finish_verification_timing("multiple_faces")
                self._soft_lock_verify_until = self._soft_lock_verification_started_at = 0.0
                self._on_verify_inconclusive("multiple_faces")
        return True

    def _tick_scanning(self, frame: np.ndarray, frame_no: int) -> None:
        result = self._camera_call(self._require_face_engine().process_frame, frame)
        if self._discard_stale_result() or self._deny_shared_frame(result):
            return
        self._note_attempt_frame(result)
        self._broadcast_detection_result(result)
        self._log_frame_result("Scanning", frame_no, result)

        if result.face_count != 1 or getattr(result, "raw_face_count", 0) != 1:
            self._break_owner_consensus()
            self._absent_frames += 1
            if self._absent_frames < NO_FACE_LIVENESS_RESET_FRAMES:
                log.debug(
                    "Scanning: brief face loss (%d/%d frames), carrying liveness window",
                    self._absent_frames,
                    NO_FACE_LIVENESS_RESET_FRAMES,
                )
                self.ipc.broadcast_state("scanning")
                return

            self._require_face_engine().reset_liveness()
            log.info("STATE: SCANNING -> IDLE (face lost for %d frames)", self._absent_frames)
            self._scanning_owner_candidate_frames = 0
            self._transition(State.IDLE)
            return

        self._absent_frames = 0

        if not self._fresh_comparison(result):
            self._break_owner_consensus()
            self.ipc.broadcast_state("scanning")
            return
        self.ipc.broadcast_state("scanning")

        # A strong single sample is a candidate, not an owner decision.
        score   = result.recognition_score
        liveness_ok = result.liveness_score >= LIVENESS_THRESHOLD

        if score >= RECOGNITION_THRESHOLD and liveness_ok and not getattr(result, "replay_suspected", False):
            self._stranger_frames = 0
            self._scanning_owner_candidate_frames = 0
            if not getattr(result, "primary_user_present", False):
                return
            log.debug("Scanning: owner candidate (score=%.3f, liveness=%.3f)",
                     score, result.liveness_score)
            self._finish_idle_check_owner(
                confidence=self._presence_confidence(result),
                liveness=result.liveness_score,
            )
            return

        if self._is_scanning_fast_owner_candidate(result, liveness_ok):
            self._stranger_frames = 0
            self._scanning_owner_candidate_frames += 1
            log.info(
                "Scanning: fast owner candidate (score=%.3f, presence=%.3f, "
                "liveness=%.3f, quality=%.2f, face_h=%.2f, center=%.2f, frames=%d/%d)",
                score,
                self._presence_confidence(result),
                result.liveness_score,
                result.frame_quality,
                result.face_height_frac,
                result.face_center_offset,
                self._scanning_owner_candidate_frames,
                SCANNING_FAST_OWNER_CONFIRM_FRAMES,
            )
            if self._scanning_owner_candidate_frames >= SCANNING_FAST_OWNER_CONFIRM_FRAMES:
                log.debug(
                    "Scanning: fast owner consensus candidate (score=%.3f, liveness=%.3f)",
                    score,
                    result.liveness_score,
                )
                self._finish_idle_check_owner(
                    confidence=self._presence_confidence(result),
                    liveness=result.liveness_score,
                )
            return

        self._scanning_owner_candidate_frames = 0

        if self._is_scanning_owner_ambiguous(result, liveness_ok):
            current_grace = getattr(self, "_scanning_owner_ambiguity_grace_frames", 0)
            self._scanning_owner_ambiguity_grace_frames = max(
                current_grace,
                SCANNING_OWNER_AMBIGUITY_GRACE_FRAMES,
            )
            self._stranger_frames = 0
            log.debug(
                "Scanning: owner ambiguity held for more evidence "
                "(score=%.3f, presence=%.3f, liveness=%.3f, quality=%.2f, raw_faces=%d)",
                score,
                self._presence_confidence(result),
                result.liveness_score,
                result.frame_quality,
                result.raw_face_count,
            )
            return

        # Only count as a confirmed stranger when score is DEFINITIVELY low.
        # Scores 0.55-0.78 are uncertain (quality variation, slight angle) — not stranger.
        # Scores < 0.55 with liveness passing = different person confirmed.
        if self._is_stranger_evidence(result, liveness_ok):
            self._stranger_frames += 1
            log.info(
                "Scanning: definite stranger (score=%.3f, liveness=%.3f, "
                "smooth=%.3f, quality=%.2f, face_h=%.2f, center=%.2f, "
                "raw_faces=%d, frames=%d/%d)",
                score,
                result.liveness_score,
                result.smoothed_recognition_score,
                result.frame_quality,
                result.face_height_frac,
                result.face_center_offset,
                result.raw_face_count,
                self._stranger_frames,
                STRANGER_CONFIRM_FRAMES_SCANNING,
            )
            if self._stranger_frames >= STRANGER_CONFIRM_FRAMES_SCANNING:
                log.warning("STATE: SCANNING -> SOCIAL_LOCK (stranger confirmed)")
                self._soft_lock_stranger()
            return

        # Uncertain frame (low liveness OR score 0.55-0.78) — keep scanning, don't penalise
        self._stranger_frames = 0
        self._decay_scanning_owner_ambiguity_grace()
        log.debug(
            "Scanning: uncertain frame reason=%s (score=%.3f, smooth=%.3f, "
            "liveness=%.3f, quality=%.2f)",
            self._stranger_evidence_reason(result, liveness_ok),
            score,
            result.smoothed_recognition_score,
            result.liveness_score,
            result.frame_quality,
        )

    def _tick_active(self, frame: np.ndarray, frame_no: int) -> None:
        result = self._camera_call(self._require_face_engine().process_frame, frame)
        if self._discard_stale_result() or self._deny_shared_frame(result):
            return
        self._broadcast_detection_result(result)
        self._log_frame_result("Active", frame_no, result)

        if result.face_count != 1 or getattr(result, "raw_face_count", 0) != 1:
            self._absent_frames += 1
            self._stranger_frames = 0
            self._active_reacquire_grace_frames = max(
                self._active_reacquire_grace_frames,
                ACTIVE_REACQUIRE_GRACE_FRAMES,
            )
            log.debug(
                "Active: no face (%d/%d absent frames)",
                self._absent_frames,
                ABSENT_FRAMES_LOCK,
            )
            if self._absent_frames == NO_FACE_LIVENESS_RESET_FRAMES:
                self._require_face_engine().reset_liveness()
                FaceState.clear()
                log.debug(
                    "Active: reset liveness after %d consecutive no-face frames",
                    self._absent_frames,
                )
            self.ipc.broadcast_state("scanning")
            self._unconfirmed_since = 0.0  # absence has its own lock rule
            if self._absent_frames >= ABSENT_FRAMES_LOCK:
                log.warning("STATE: ACTIVE -> SOFT_LOCK (absent %d frames)", self._absent_frames)
                self._enter_soft_lock("owner_absent")
            return

        self._absent_frames = 0
        score       = result.recognition_score
        liveness_ok = result.liveness_score >= LIVENESS_THRESHOLD
        if not self._fresh_comparison(result):
            self._break_owner_consensus()
            FaceState.clear()
            if not self._unconfirmed_face_expired():
                self.ipc.broadcast_state("scanning")
            return
        if not liveness_ok or score < RECOGNITION_THRESHOLD or getattr(result, "replay_suspected", False):
            FaceState.clear()

        if score >= ACTIVE_RECOGNITION_THRESHOLD and liveness_ok and not getattr(result, "replay_suspected", False):
            self._unconfirmed_since = 0.0
            self._stranger_frames = 0
            self._active_reacquire_grace_frames = 0
            self._decay_owner_continuity_grace()
            if score >= RECOGNITION_THRESHOLD:
                FaceState.set_recognized(liveness_score=result.liveness_score)
            self.ipc.broadcast_state("active",
                                     confidence=self._presence_confidence(result),
                                     liveness=result.liveness_score)
            return

        if self._unconfirmed_face_expired():
            return

        # Only count as stranger when score is definitively not-owner (< 0.55).
        # Brief quality drops (0.55-0.78) are uncertain — reset stranger counter.
        if self._is_stranger_evidence(result, liveness_ok):
            FaceState.clear()
            self._stranger_frames += 1
            log.warning(
                "Active: definite stranger (score=%.3f, liveness=%.3f, "
                "smooth=%.3f, quality=%.2f, face_h=%.2f, center=%.2f, "
                "raw_faces=%d, select_reason=%s, sticky_iou=%.2f, kalman_iou=%.2f, "
                "template=%d, frames=%d/%d)",
                score,
                result.liveness_score,
                result.smoothed_recognition_score,
                result.frame_quality,
                result.face_height_frac,
                result.face_center_offset,
                result.raw_face_count,
                result.selection_reason,
                result.sticky_iou,
                result.predicted_iou,
                result.best_template_index,
                self._stranger_frames,
                STRANGER_CONFIRM_FRAMES_ACTIVE,
            )
            if self._stranger_frames >= STRANGER_CONFIRM_FRAMES_ACTIVE:
                log.warning("STATE: ACTIVE -> SOCIAL_LOCK (stranger while active)")
                self._soft_lock_stranger()
            else:
                # A single low score is not a verdict. Keep the search visible
                # until the same evidence threshold that commits the lock.
                self.ipc.broadcast_state("scanning")
            self._decay_active_reacquire_grace()
            self._decay_owner_continuity_grace()
        else:
            reason = self._stranger_evidence_reason(result, liveness_ok)
            liveness_jitter = self._is_owner_liveness_jitter(result, reason, liveness_ok)
            if self._is_owner_continuity_dip(result, reason, liveness_ok) or liveness_jitter:
                confidence = self._presence_confidence(result)
                if liveness_jitter:
                    confidence = min(confidence, max(0.0, RECOGNITION_THRESHOLD - 1e-3))
                    reason = "owner_liveness_jitter"
                self._owner_continuity_grace_frames = max(
                    self._owner_continuity_grace_frames,
                    ACTIVE_CONTINUITY_GRACE_FRAMES,
                )
                log.info(
                    "Active: owner-continuity dip held active "
                    "reason=%s (score=%.3f, smooth=%.3f, liveness=%.3f, "
                    "quality=%.2f, face_h=%.2f, center=%.2f, raw_faces=%d)",
                    reason,
                    score,
                    result.smoothed_recognition_score,
                    result.liveness_score,
                    result.frame_quality,
                    result.face_height_frac,
                    result.face_center_offset,
                    result.raw_face_count,
                )
                self._stranger_frames = 0
                self._decay_active_reacquire_grace()
                self.ipc.broadcast_state("active", confidence=confidence, liveness=result.liveness_score)
                return

            if liveness_ok and score < STRANGER_SCORE_THRESHOLD:
                log.info(
                    "Active: low-score face treated as uncertain "
                    "reason=%s (score=%.3f, smooth=%.3f, liveness=%.3f, "
                    "quality=%.2f, face_h=%.2f, center=%.2f, raw_faces=%d)",
                    reason,
                    score,
                    result.smoothed_recognition_score,
                    result.liveness_score,
                    result.frame_quality,
                    result.face_height_frac,
                    result.face_center_offset,
                    result.raw_face_count,
                )
            self._stranger_frames = 0
            self._decay_active_reacquire_grace()
            self._decay_owner_continuity_grace()
            self.ipc.broadcast_state("scanning")

    def _unconfirmed_face_expired(self) -> bool:
        """A face has been in view for UNCONFIRMED_FACE_LOCK_S with no confirmed-owner frame.

        Never applies to a routine quiet-owner check (idle-check mode): there a missing
        confirmation is handled by that check's own deadline, and a reader who sits still must not
        be treated as an unknown face.
        """
        if UNCONFIRMED_FACE_LOCK_S <= 0.0 or getattr(self, "_idle_check_mode", False):
            return False
        now = time.monotonic()
        since = getattr(self, "_unconfirmed_since", 0.0)
        if since <= 0.0:
            self._unconfirmed_since = now
            return False
        if now - since < UNCONFIRMED_FACE_LOCK_S:
            return False
        self._unconfirmed_since = 0.0
        log.warning("STATE: ACTIVE -> SOFT_LOCK (face present but owner unconfirmed for %.0fs)", now - since)
        self._enter_soft_lock("unconfirmed_face")
        return True

    def _tick_soft_lock(self, frame: np.ndarray, frame_no: int) -> None:
        if self._cancel_interrupted_verification() or self._expire_soft_lock_verification_if_needed():
            return
        if not self._is_soft_lock_verifying():
            if (not getattr(self, "_windows_lock_exit_pending", False)
                    and not getattr(self, "_camera_fault_active", False)
                    and not getattr(self, "_models_unavailable", False)
                    and self.state in (State.SOFT_LOCK, State.SOCIAL_LOCK)
                    and not self._broadcast_retry_wait()):
                if getattr(self, "_last_check_reason", "") == "multiple_faces":
                    self.ipc.broadcast_state("locked_passive", detail="multiple_faces")
                else:
                    self.ipc.broadcast_state(self._lock_overlay_state_name(), detail="Press Space to verify")
            return

        if getattr(self, "_first_verify_frame_at", 0.0) <= 0.0:
            self._first_verify_frame_at = time.monotonic()
        liveness_mode = self._soft_lock_liveness_mode()
        self._mark_verification_phase(f"{liveness_mode}_started")
        if liveness_mode == "full":
            self._note_escalation()
        result = self._camera_call(self._require_face_engine().process_frame, frame, liveness_mode=liveness_mode)
        if self._discard_stale_result() or self._cancel_interrupted_verification():
            return
        self._note_attempt_frame(result)
        self._mark_verification_phase("first_result")
        # A second face on the last frame still requires solo recovery.
        if self._deny_shared_frame(result) or self._expire_soft_lock_verification_if_needed():
            return
        self._broadcast_detection_result(result)
        self._log_frame_result("SoftLock", frame_no, result)

        if getattr(result, "replay_suspected", False) and self._replay_hold_seconds() > 0:
            self._finish_verification_timing("repeated_frames")
            self._soft_lock_verify_until = self._soft_lock_verification_started_at = 0.0
            self._break_owner_consensus()
            self._on_verify_inconclusive("repeated_frames")
            return

        if getattr(result, "virtual_camera_detected", False):
            self._break_owner_consensus()
            self._show_verify_hint("Camera not trusted")
            return

        if result.face_count != 1 or getattr(result, "raw_face_count", 0) != 1:
            self._absent_frames += 1
            self._break_owner_consensus()
            self._show_verify_hint("Look at camera")
            return

        self._absent_frames = 0
        if not self._fresh_comparison(result):
            self._break_owner_consensus()
            if getattr(result, "identical_crop", False):
                hint = "Waiting for video"
            elif getattr(result, "ambiguous_crop", False) or getattr(result, "similar_crops", False):
                self._require_full_burst = True
                self._full_burst_reason = ("still_crop" if getattr(result, "similar_crops", False)
                                           else "ambiguous_crop")
                hint = "Turn slightly"
            else:
                hint = "Check lighting" if getattr(result, "liveness_missing", False) else "Look at camera"
            self._show_verify_hint(hint)
            return
        score = result.recognition_score
        liveness_threshold = (
            BURST_FAST_LIVENESS_THRESHOLD
            if liveness_mode == "fast" else LIVENESS_THRESHOLD
        )
        liveness_ok = result.liveness_score >= liveness_threshold
        solo_required = getattr(self, "_multiple_faces_hold", False)
        matched = score >= RECOGNITION_THRESHOLD and liveness_ok and not getattr(result, "replay_suspected", False)
        if liveness_mode == "fast":
            # Start the full temporal window early instead of spending five
            # seconds recycling marginal per-frame scores. Never promote them.
            marginal = (score >= RECOGNITION_THRESHOLD and not liveness_ok
                        and LIVENESS_THRESHOLD <= result.liveness_score
                        and not getattr(result, "replay_suspected", False))
            self._marginal_fast_frames = getattr(self, "_marginal_fast_frames", 0) + 1 if marginal else 0
            if self._marginal_fast_frames >= 2:
                self._require_full_burst = True
                self._full_burst_reason = "marginal_liveness"
                self._break_owner_consensus()
                self._show_verify_hint("Hold steady")
                return
        if solo_required:
            # One missed bystander detection must not immediately undo the hold.
            self._solo_confirmed_frames = self._solo_confirmed_frames + 1 if matched else 0
            self._verify_hint = self._pending_hint = ""
            self.ipc.broadcast_state("verifying_lock", detail="Checking one face",
                                     progress=self._solo_confirmed_frames / SOLO_RECOVERY_FRAMES)
        else:
            # Similarity is not completion. Offer actionable framing guidance
            # without exposing identity scores or predicting the verdict.
            hint = "Hold steady"
            if result.face_height_frac < STRANGER_MIN_FACE_HEIGHT:
                hint = "Move closer"
            elif result.face_center_offset > STRANGER_MAX_CENTER_OFFSET:
                hint = "Center your face"
            elif result.frame_quality < STRANGER_MIN_FRAME_QUALITY:
                hint = "Check lighting"
            self._show_verify_hint(hint)

        if solo_required:
            if matched:
                self._stranger_frames = 0
                if self._solo_confirmed_frames >= SOLO_RECOVERY_FRAMES:
                    self._clear_soft_lock(confidence=self._presence_confidence(result),
                                          liveness=result.liveness_score)
                return
        elif liveness_mode == "fast":
            if matched:
                self._stranger_frames = 0
                self._soft_lock_owner_candidate_frames = 0
                self._soft_lock_fast_pass_frames += 1
                if self._soft_lock_fast_pass_frames >= BURST_FAST_CONFIRM_FRAMES:
                    self._clear_soft_lock(
                        confidence=self._presence_confidence(result),
                        liveness=result.liveness_score,
                    )
                return
            self._soft_lock_fast_pass_frames = 0
        elif matched:
            self._stranger_frames = self._soft_lock_owner_candidate_frames = 0
            if not getattr(result, "primary_user_present", False):
                return
            self._clear_soft_lock(
                confidence=self._presence_confidence(result),
                liveness=result.liveness_score,
            )
            return

        if not solo_required and self._is_soft_lock_fast_owner_candidate(result, liveness_ok):
            self._stranger_frames = 0
            self._soft_lock_owner_candidate_frames += 1
            log.info(
                "SoftLock: fast owner candidate (score=%.3f, presence=%.3f, "
                "liveness=%.3f, quality=%.2f, face_h=%.2f, center=%.2f, frames=%d/%d)",
                score,
                self._presence_confidence(result),
                result.liveness_score,
                result.frame_quality,
                result.face_height_frac,
                result.face_center_offset,
                self._soft_lock_owner_candidate_frames,
                SCANNING_FAST_OWNER_CONFIRM_FRAMES,
            )
            if self._soft_lock_owner_candidate_frames >= SCANNING_FAST_OWNER_CONFIRM_FRAMES:
                self._clear_soft_lock(
                    confidence=self._presence_confidence(result),
                    liveness=result.liveness_score,
                )
            return

        self._soft_lock_owner_candidate_frames = 0

        if self._is_stranger_evidence(result, liveness_ok):
            self._stranger_frames += 1
            if self._stranger_frames >= STRANGER_CONFIRM_FRAMES_SCANNING:
                self._soft_lock_stranger()
            return

        self._stranger_frames = 0

    def _show_verify_hint(self, hint: str) -> None:
        # Only guidance is debounced. A decision, a group, or a safety hold
        # always replaces it immediately, without waiting for another frame.
        current = getattr(self, "_verify_hint", "")
        urgent = hint in {"Turn slightly", "Waiting for video", "Camera not trusted"}
        if not urgent and current and hint != current and hint != getattr(self, "_pending_hint", ""):
            self._pending_hint = hint
        else:
            self._pending_hint = ""
            self._verify_hint = hint
        # Preserve the overlay heartbeat even when its caption is unchanged.
        self.ipc.broadcast_state("verifying_lock", detail=self._verify_hint)

    def _soft_lock_liveness_mode(self) -> str:
        if getattr(self, "_multiple_faces_hold", False) or getattr(self, "_require_full_burst", False):
            return "full"
        started_at = getattr(self, "_soft_lock_verification_started_at", 0.0)
        if started_at <= 0.0:
            return "full"
        fast_until = started_at + BURST_FAST_PATH_SECONDS
        first_frame_at = getattr(self, "_first_verify_frame_at", 0.0)
        if first_frame_at >= started_at:
            # Camera open and model restore do not use up the window.
            fast_until = max(fast_until, min(
                first_frame_at + BURST_FAST_PATH_SECONDS,
                started_at + SOFT_LOCK_VERIFY_WINDOW_SECONDS - BURST_FULL_RESERVE_SECONDS))
        return "fast" if time.monotonic() <= fast_until else "full"

    def _is_soft_lock_passive(self) -> bool:
        if self.state not in (State.SOFT_LOCK, State.SOCIAL_LOCK, State.HOSTILE_LOCK):
            return False
        if self._is_soft_lock_verifying():
            return False
        self._expire_soft_lock_verification_if_needed()
        return True

    def _is_soft_lock_verifying(self) -> bool:
        if self.state not in (State.SOFT_LOCK, State.SOCIAL_LOCK):
            return False
        return time.monotonic() <= getattr(self, "_soft_lock_verify_until", 0.0)

    def _should_open_camera_on_start(self) -> bool:
        """Keep a restored passive lock camera-cold until its owner asks to verify."""
        return not (
            self.state in (State.SOFT_LOCK, State.SOCIAL_LOCK)
            and not self._is_soft_lock_verifying()
        )

    def _expire_soft_lock_verification_if_needed(self) -> bool:
        verify_until = getattr(self, "_soft_lock_verify_until", 0.0)
        if verify_until <= 0.0 or time.monotonic() <= verify_until:
            return False
        self._finish_verification_timing("timeout")
        self._soft_lock_verify_until = 0.0
        self._soft_lock_verification_started_at = 0.0
        self._soft_lock_owner_candidate_frames = 0
        self._soft_lock_fast_pass_frames = 0
        self._stranger_frames = 0
        self._on_verify_inconclusive("timeout")
        return True

    def _on_verify_inconclusive(self, reason: str = "inconclusive") -> None:
        now = time.monotonic()
        self._last_check_reason = reason
        self._verify_fail_streak = getattr(self, "_verify_fail_streak", 0) + 1
        cooldown = verify_cooldown_for(self._verify_fail_streak)
        self._verify_cooldown_until = now + cooldown
        wait = max(cooldown, self._replay_hold_seconds())
        audit_log.record("verify_failed", streak=self._verify_fail_streak, cooldown_s=wait, reason=reason)
        self._broadcast_retry_wait()
        log.info(
            "[Verify] Inconclusive: %s (streak %d), retry in %.1fs",
            reason,
            self._verify_fail_streak,
            wait,
        )

    def _desktop_interruptions(self) -> int:
        return getattr(getattr(self, "session_monitor", None), "desktop_interruptions", 0)

    def _watching_verification(self) -> bool:
        return (self._is_soft_lock_verifying() or self._idle_probe_starting
                or self._idle_check_deadline > 0.0)

    def _restore_passive_hint(self) -> None:
        if self._broadcast_retry_wait():
            return
        reason = ("models_unavailable" if getattr(self, "_models_unavailable", False) else
                  "multiple_faces" if getattr(self, "_multiple_faces_hold", False) else "Press Space to verify")
        self.ipc.broadcast_state(self._lock_overlay_state_name(), detail=reason)

    def _cancel_interrupted_verification(self) -> bool:
        if (self.state in (State.IDLE, State.SCANNING)
                and getattr(self, "_idle_check_deadline", 0.) > 0.
                and hasattr(self, "_probe_desktop_epoch")
                and (self._desktop_interruptions() != self._probe_desktop_epoch or not input_desktop_available())):
            self._break_owner_consensus()
            self._enter_soft_lock("desktop_interrupted")
            return True
        if (self.state not in (State.SOFT_LOCK, State.SOCIAL_LOCK)
                or not getattr(self, "_soft_lock_verify_until", 0.0)):
            return False
        if (self._desktop_interruptions() == getattr(self, "_verify_desktop_epoch", 0)
                and input_desktop_available()):
            return False
        self._finish_verification_timing("desktop_interrupted")
        self._soft_lock_verify_until = self._soft_lock_verification_started_at = 0.0
        self._break_owner_consensus()
        self._restore_passive_hint()
        return True

    def _start_soft_lock_verification(self, detail: str) -> None:
        now = time.monotonic()
        self._verify_desktop_epoch = self._desktop_interruptions()
        self._require_full_burst = False
        self._full_burst_reason = "none"
        self._marginal_fast_frames = 0
        # Retain the stronger solo recovery rule, not the last attempt's diagnosis.
        self._last_check_reason = ""
        self._verify_hint = self._pending_hint = ""
        self._break_owner_consensus()
        self._start_attempt("soft_lock_verify")
        self._soft_lock_verify_until = now + SOFT_LOCK_VERIFY_WINDOW_SECONDS
        self._soft_lock_verification_started_at = now
        self._first_verify_frame_at = 0.0
        self._verification_phase_ms = {}
        audit_log.record("verify_requested", by=detail)
        self._absent_frames = 0
        self._stranger_frames = 0
        if self.face_eng is not None:
            self.face_eng.reset_liveness()
        self.ipc.broadcast_state("verifying_lock", detail="Face verification")
        log.info("SoftLock: verification requested by %s", detail)

    def _mark_verification_phase(self, phase: str) -> None:
        phases = getattr(self, "_verification_phase_ms", None)
        if phases is not None and phase not in phases:
            phases[phase] = round((time.monotonic() - self._soft_lock_verification_started_at) * 1000)

    def _finish_verification_timing(self, outcome: str) -> None:
        phases = getattr(self, "_verification_phase_ms", None)
        if phases is None:
            return
        category = {"owner_verified": "accepted", "timeout": "rejected", "stranger": "rejected"}
        self._end_attempt(category.get(outcome, "ambiguous"), outcome)
        self._mark_verification_phase("decision")
        fields = " ".join(f"{phase}_ms={ms}" for phase, ms in phases.items())
        log.info("[VerifyTiming] outcome=%s %s", outcome, fields)
        self._verification_phase_ms = None

    def _start_attempt(self, kind: str) -> None:
        self._decision = DecisionStats(kind, RECOGNITION_THRESHOLD)
        if isinstance(attempts := getattr(self, "_attempts", None), VerificationAttempts):
            attempts.start(kind)

    def _end_attempt(self, outcome: str, reason: str) -> None:
        if (stats := getattr(self, "_decision", None)) is not None:
            self._decision = None
            log.info("%s", stats.line(outcome, reason))
        start = getattr(self, "_probe_started_at", None)
        if start is not None:
            self._probe_started_at = None
            log.info("[IdleTiming] outcome=%s reason=%s camera_open_ms=%s first_frame_ms=%s decision_ms=%d",
                     outcome, reason, self._probe_camera_ms, self._probe_first_frame_ms,
                     round((time.monotonic() - start) * 1000))
        if isinstance(attempts := getattr(self, "_attempts", None), VerificationAttempts):
            attempts.end(outcome, reason)

    def _note_escalation(self) -> None:
        if (stats := getattr(self, "_decision", None)) is None:
            return
        why = ("multiple_faces" if getattr(self, "_multiple_faces_hold", False)
               else self._full_burst_reason if getattr(self, "_require_full_burst", False)
               else "fast_window")
        if line := stats.escalate(why):
            log.info("%s", line)

    def _note_attempt_frame(self, result) -> None:
        if (stats := getattr(self, "_decision", None)) is not None:
            try:
                stats.note(result)
            except Exception:
                # Diagnostics must never change a verification decision.
                log.debug("Decision telemetry skipped a sample", exc_info=True)
        if (getattr(result, "fusion_used", False) is True
                and isinstance(attempts := getattr(self, "_attempts", None), VerificationAttempts)):
            attempts.note_fusion()

    def _lock_overlay_state_name(self) -> str:
        if self.state == State.SOCIAL_LOCK and getattr(self, "_last_check_reason", "stranger") == "stranger":
            return "social_lock"
        if self.state == State.HOSTILE_LOCK:
            return "hostile_lock"
        return "locked_passive"

    def _enter_soft_lock(self, reason: str) -> None:
        gate = self._state_gate()
        with gate.lock:
            if self.state == State.SHUTTING_DOWN:
                return
            gate.bump()
            self._enter_soft_lock_locked(reason)

    def _enter_soft_lock_locked(self, reason: str) -> None:
        old = self.state
        # Start preparing for a quick return only after the lock is committed.
        self._warm_locked_until = time.monotonic() + 45.0 if reason == "manual_lock" else 0.0
        self._multiple_faces_hold = reason == "multiple_faces"
        self._last_check_reason = reason
        self._end_attempt("ambiguous", "lock_transition")
        self._publish_lock_marker()
        self.state = State.SOFT_LOCK
        audit_log.record("soft_lock", reason=reason, frm=old.name)
        self._absent_frames = 0
        self._stranger_frames = 0
        self._active_reacquire_grace_frames = 0
        self._owner_continuity_grace_frames = 0
        self._scanning_owner_ambiguity_grace_frames = 0
        self._soft_lock_verify_until = 0.0
        self._soft_lock_verification_started_at = 0.0
        self._soft_lock_owner_candidate_frames = 0
        self._soft_lock_fast_pass_frames = 0
        self._soft_lock_stranger_strikes = 0
        self._background_processes_restricted = False
        FaceState.clear()
        if not self._broadcast_retry_wait():
            self.ipc.broadcast_state("locked_passive", detail=reason)
        log.info("STATE: %s -> SOFT_LOCK (%s)", old.name, reason)
        if getattr(self, "_idle_check_mode", False):
            self._idle_check_deadline = 0.0
            self._write_idle_check_result("LOCKED")

    def _publish_lock_marker(self, state: str = "LOCKED") -> None:
        """Publish the protection state for lifecycle controls in the other process."""
        path = _MG_STATE_DIR / "lock_state.txt"
        temp = path.with_name(f"lock_state.{os.getpid()}.tmp")
        try:
            temp.write_text(state + "\n", encoding="utf-8")
            os.replace(temp, path)
        except OSError:
            log.warning("Could not publish the protection lock marker", exc_info=True)
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass

    def _clear_soft_lock(self, *, confidence: float, liveness: float) -> None:
        self._commit_verified_owner(confidence, liveness, from_overlay=True)

    def _commit_verified_owner(self, confidence: float, liveness: float, *, from_overlay: bool) -> None:
        gate = self._state_gate()
        persistent = getattr(self, "_persistent_idle_loop", False)
        idle_check = getattr(self, "_idle_check_mode", False)
        with gate.lock:
            # Logging and IPC after inference can yield to newer lock decisions.
            if self._discard_stale_result() or gate.urgent_pending or getattr(self, "_windows_lock_exit_pending", False):
                return
            if from_overlay:
                if (self.state not in (State.SOFT_LOCK, State.SOCIAL_LOCK)
                        or self._cancel_interrupted_verification() or self._expire_soft_lock_verification_if_needed()):
                    return
                self._finish_verification_timing("owner_verified")
                self._multiple_faces_hold = False
                self._soft_lock_stranger_strikes = 0
                self._verify_fail_streak = 0
                self._verify_cooldown_until = 0.0
                audit_log.record("unlock_face")
            else:
                if self.state not in (State.IDLE, State.SCANNING):
                    return
                if self._cancel_interrupted_verification():
                    return
                if idle_check and self._expire_idle_check_if_needed():
                    return
                self._end_attempt("accepted", "owner_verified")
                self._scanning_owner_ambiguity_grace_frames = 0
                self._scanning_owner_candidate_frames = 0
            FaceState.set_recognized(liveness_score=liveness)
            self._transition(State.ACTIVE)
            self._publish_lock_marker("UNLOCKED")
            self.ipc.broadcast_state("active", confidence=confidence, liveness=liveness)
            if not (idle_check or persistent):
                return
            self._idle_check_deadline = 0.0
            epoch = gate.epoch

        # Driver release can block. Never hold the state gate across it or
        # let completion park a newer lock / schedule a stale one-shot exit.
        self._release_camera()
        with gate.lock:
            if self.state != State.ACTIVE or gate.is_stale(epoch):
                return
            if not from_overlay or not persistent:
                self._write_idle_check_result("OWNER_VERIFIED")
            if persistent:
                self._defer_input_idle_soft_lock()
                self._quiet_owner_at = None if from_overlay else self._idle_reset_at
                gate.bump()
                self.state = State.IDLE
                log.info("Owner verified; camera parked for next idle cycle")
            else:
                self._exit_epoch = epoch
                self._exit_at = time.monotonic() + (3.0 if from_overlay else IDLE_CHECK_SUCCESS_EXIT_SECONDS)

    @staticmethod
    def _write_idle_check_result(result: str) -> None:
        _atomic_write_file(_MG_STATE_DIR / "idle_check_result.txt", f"{result}\n")

    def _set_idle_check_phase(self, phase: str) -> None:
        """Publish lifecycle boundaries used by the lightweight monitor."""
        if self._idle_check_mode:
            self._write_idle_check_result(phase)


    def _defer_input_idle_soft_lock(self) -> None:
        self._input_idle_soft_lock_armed = False
        self._idle_reset_at = time.monotonic()
        self._soft_lock_release_grace_until = self._idle_reset_at + SOFT_LOCK_RELEASE_GRACE_SECONDS

    def _soft_lock_stranger(self) -> None:
        was_locked = self.state in (State.SOFT_LOCK, State.SOCIAL_LOCK)
        if not was_locked:
            self._end_attempt("rejected", "stranger")
        self._last_check_reason = "stranger"
        self._finish_verification_timing("stranger")
        self._soft_lock_verify_until = 0.0
        self._soft_lock_verification_started_at = 0.0
        self._soft_lock_owner_candidate_frames = 0
        self._soft_lock_fast_pass_frames = 0
        FaceState.clear()
        if was_locked:
            strikes = getattr(self, "_soft_lock_stranger_strikes", 0) + 1
            self._soft_lock_stranger_strikes = strikes
            if strikes >= MAX_LOCK_STRANGER_STRIKES:
                log.warning(
                    "SoftLock: %d consecutive stranger strikes while locked — escalating to HOSTILE_LOCK",
                    strikes,
                )
                self._transition(State.HOSTILE_LOCK)
                audit_log.record("face_mismatch")
                return
        else:
            self._soft_lock_stranger_strikes = 1
        self._transition(State.SOCIAL_LOCK)
        audit_log.record("face_mismatch")

    def _is_foreground_face(self, result) -> bool:
        return (
            result.face_height_frac >= STRANGER_MIN_FACE_HEIGHT and
            result.face_center_offset <= STRANGER_MAX_CENTER_OFFSET
        )

    @staticmethod
    def _fresh_comparison(result) -> bool:
        # The liveness detector still processes every crop for replay history.
        # A missing comparison or an exact repeat is evidence of neither identity.
        return not any(getattr(result, flag, False) for flag in (
            "comparison_missing", "identical_crop", "ambiguous_crop", "similar_crops", "liveness_missing",
            "camera_obstructed", "virtual_camera_detected",
        ))

    def _stranger_evidence_reason(self, result, liveness_ok: bool) -> str:
        if not self._fresh_comparison(result):
            return "no_comparison"
        if getattr(result, "replay_suspected", False):
            return "repeated_frames"
        if not liveness_ok:
            return "low_liveness"
        if not self._is_foreground_face(result):
            return "background_geometry"
        if result.frame_quality < STRANGER_MIN_FRAME_QUALITY:
            return "low_quality"
        if result.recognition_score >= STRANGER_SCORE_THRESHOLD:
            return "uncertain_or_owner_score"
        if result.smoothed_recognition_score > STRANGER_MAX_SMOOTHED_SCORE:
            return "recent_owner_smooth"
        if self._is_scanning_owner_ambiguity_gracing():
            return "scanning_owner_ambiguity"
        if self._is_owner_continuity_gracing():
            return "owner_continuity_grace"
        if self._is_active_reacquiring():
            return "active_reacquiring"
        if self._is_owner_track_associated(result):
            return "owner_track_uncertain"
        return "definite_stranger"

    def _is_stranger_evidence(self, result, liveness_ok: bool) -> bool:
        return self._stranger_evidence_reason(result, liveness_ok) == "definite_stranger"

    def _is_scanning_owner_ambiguous(self, result, liveness_ok: bool) -> bool:
        if getattr(self, "state", None) != State.SCANNING or not liveness_ok:
            return False
        if not self._is_foreground_face(result) or result.frame_quality < STRANGER_MIN_FRAME_QUALITY:
            return False
        if self._presence_confidence(result) >= SCANNING_OWNER_AMBIGUITY_PRESENCE:
            return True
        return (
            result.raw_face_count > 1 and
            result.recognition_score >= SCANNING_OWNER_AMBIGUITY_MIN_SCORE
        )

    def _is_scanning_fast_owner_candidate(self, result, liveness_ok: bool) -> bool:
        if getattr(self, "state", None) != State.SCANNING or not liveness_ok:
            return False
        if getattr(result, "replay_suspected", False):
            return False
        return self._is_fast_owner_candidate(result) or self._is_quick_owner_candidate(result)

    def _is_soft_lock_fast_owner_candidate(self, result, liveness_ok: bool) -> bool:
        if getattr(self, "state", None) not in (State.SOFT_LOCK, State.SOCIAL_LOCK) or not liveness_ok:
            return False
        if getattr(result, "replay_suspected", False):
            return False
        return self._is_fast_owner_candidate(result) or self._is_quick_owner_candidate(result)

    def _is_fast_owner_candidate(self, result) -> bool:
        if result.raw_face_count != 1 or result.face_count != 1:
            return False
        return (
            result.recognition_score >= SCANNING_FAST_OWNER_SCORE
            and self._presence_confidence(result) >= SCANNING_FAST_OWNER_PRESENCE
            and result.liveness_score >= SCANNING_FAST_OWNER_MIN_LIVENESS
            and result.frame_quality >= SCANNING_FAST_OWNER_MIN_QUALITY
            and result.face_height_frac >= SCANNING_FAST_OWNER_MIN_FACE_HEIGHT
            and result.face_center_offset <= SCANNING_FAST_OWNER_MAX_CENTER_OFFSET
            and not getattr(result, "virtual_camera_detected", False)
            and not getattr(result, "camera_obstructed", False)
        )

    def _is_quick_owner_candidate(self, result) -> bool:
        if result.raw_face_count != 1 or result.face_count != 1:
            return False
        track_iou = max(float(result.sticky_iou), float(result.predicted_iou))
        return (
            result.recognition_score >= SCANNING_QUICK_OWNER_SCORE
            and self._presence_confidence(result) >= SCANNING_QUICK_OWNER_PRESENCE
            and result.liveness_score >= SCANNING_QUICK_OWNER_MIN_LIVENESS
            and result.frame_quality >= SCANNING_QUICK_OWNER_MIN_QUALITY
            and result.face_height_frac >= SCANNING_QUICK_OWNER_MIN_FACE_HEIGHT
            and result.face_center_offset <= SCANNING_QUICK_OWNER_MAX_CENTER_OFFSET
            and track_iou >= SCANNING_QUICK_OWNER_MIN_TRACK_IOU
            and result.selection_reason in {"sticky_iou", "kalman_iou", "identity"}
            and not getattr(result, "virtual_camera_detected", False)
            and not getattr(result, "camera_obstructed", False)
        )

    def _is_scanning_owner_ambiguity_gracing(self) -> bool:
        return (
            getattr(self, "state", None) == State.SCANNING and
            getattr(self, "_scanning_owner_ambiguity_grace_frames", 0) > 0
        )

    def _decay_scanning_owner_ambiguity_grace(self) -> None:
        frames = getattr(self, "_scanning_owner_ambiguity_grace_frames", 0)
        if frames > 0:
            self._scanning_owner_ambiguity_grace_frames = frames - 1

    @staticmethod
    def _is_owner_continuity_dip(result, reason: str, liveness_ok: bool) -> bool:
        if not liveness_ok:
            return False
        if reason == "recent_owner_smooth":
            return result.smoothed_recognition_score >= ACTIVE_CONTINUITY_SMOOTH_THRESHOLD
        if reason == "owner_track_uncertain":
            return result.recognition_score >= ACTIVE_CONTINUITY_TRACK_MIN_SCORE
        return False

    def _is_owner_liveness_jitter(self, result, reason: str, liveness_ok: bool) -> bool:
        if liveness_ok or reason != "low_liveness":
            return False
        if getattr(self, "state", None) != State.ACTIVE:
            return False
        if result.liveness_score < ACTIVE_LIVENESS_JITTER_FLOOR:
            return False
        if not self._is_foreground_face(result) or result.frame_quality < STRANGER_MIN_FRAME_QUALITY:
            return False
        if result.recognition_score >= ACTIVE_RECOGNITION_THRESHOLD:
            return True
        if (
            result.smoothed_recognition_score >= ACTIVE_CONTINUITY_SMOOTH_THRESHOLD and
            result.recognition_score >= ACTIVE_CONTINUITY_TRACK_MIN_SCORE
        ):
            return True
        return self._is_owner_track_associated(result)

    @staticmethod
    def _presence_confidence(result) -> float:
        return max(
            float(getattr(result, "recognition_score", 0.0)),
            float(getattr(result, "presence_confidence", 0.0)),
        )

    def _is_active_reacquiring(self) -> bool:
        return (
            getattr(self, "state", None) == State.ACTIVE and
            getattr(self, "_active_reacquire_grace_frames", 0) > 0
        )

    def _is_owner_continuity_gracing(self) -> bool:
        return (
            getattr(self, "state", None) == State.ACTIVE and
            getattr(self, "_owner_continuity_grace_frames", 0) > 0
        )

    @staticmethod
    def _is_owner_track_associated(result) -> bool:
        if result.selection_reason not in {"sticky_iou", "kalman_iou", "identity"}:
            return False
        return max(float(result.sticky_iou), float(result.predicted_iou)) >= 0.20

    def _decay_active_reacquire_grace(self) -> None:
        if self._active_reacquire_grace_frames > 0:
            self._active_reacquire_grace_frames -= 1

    def _decay_owner_continuity_grace(self) -> None:
        if self._owner_continuity_grace_frames > 0:
            self._owner_continuity_grace_frames -= 1

    def _log_frame_result(self, phase: str, frame_no: int, result) -> None:
        if LOG_EVERY_N_FRAMES <= 0 or frame_no % LOG_EVERY_N_FRAMES != 0:
            return
        log.info(
            "%s frame=%d faces=%d raw_faces=%d owner=%s score=%.3f liveness=%.3f "
            "live=%s smooth=%.3f presence=%.3f quality=%.2f face_h=%.2f center=%.2f select=%.2f "
            "reason=%s candidate=%.3f sticky_iou=%.2f kalman_iou=%.2f template=%d inference=%.1fms",
            phase,
            frame_no,
            result.face_count,
            result.raw_face_count,
            result.primary_user_present,
            result.recognition_score,
            result.liveness_score,
            result.liveness_passed,
            result.smoothed_recognition_score,
            self._presence_confidence(result),
            result.frame_quality,
            result.face_height_frac,
            result.face_center_offset,
            result.selected_face_score,
            result.selection_reason,
            result.candidate_owner_score,
            result.sticky_iou,
            result.predicted_iou,
            result.best_template_index,
            result.inference_ms,
        )

    def _broadcast_detection_result(self, result) -> None:
        service_ipc = getattr(self, "service_ipc", None)
        if service_ipc is not None:
            service_ipc.broadcast_detection_result(result)

    def _transition(self, new_state: State) -> None:
        gate = self._state_gate()
        with gate.lock:
            gate.bump()
            self._transition_locked(new_state)
            release = new_state == State.SYSTEM_LOCKED and self.state == new_state
        # Driver release can block; never hold the state gate while waiting.
        if release:
            self._release_camera()

    def _transition_locked(self, new_state: State) -> None:
        old = self.state
        if old == State.SHUTTING_DOWN:
            return
        if new_state in (State.SYSTEM_LOCKED, State.HOSTILE_LOCK):
            self._multiple_faces_hold = False
            self._end_attempt("ambiguous", "lock_transition")
        if new_state in (State.SOCIAL_LOCK, State.HOSTILE_LOCK):
            self._publish_lock_marker()
        self.state = new_state
        if old != new_state:
            audit_log.record("state", frm=old.name, to=new_state.name)
            self._finish_verification_timing("state_changed")
        # getattr default handles bare/partially-constructed instances (e.g.
        # test helpers that skip __init__) so this never raises AttributeError.
        self._transition_generation = getattr(self, "_transition_generation", 0) + 1

        if new_state == State.IDLE:
            self._absent_frames = 0
            self._stranger_frames = 0
            self._active_reacquire_grace_frames = 0
            self._owner_continuity_grace_frames = 0
            self.motion.reset()
            # Prefilter retries alternate IDLE and SCANNING inside one probe.
            # Only a real park should hide the Island and reset its animation.
            probing = (old == State.SCANNING and getattr(self, "_idle_check_mode", False)
                       and getattr(self, "_idle_check_deadline", 0.0) > 0.0)
            self.ipc.broadcast_state("scanning" if probing else "idle")
        elif new_state == State.SCANNING:
            self._absent_frames = 0
            self._stranger_frames = 0
            self._active_reacquire_grace_frames = 0
            self._owner_continuity_grace_frames = 0
            self.ipc.broadcast_state("scanning")
        elif new_state == State.ACTIVE:
            self._unconfirmed_since = 0.0
            self._absent_frames = 0
            self._stranger_frames = 0
            self._active_reacquire_grace_frames = 0
            self._owner_continuity_grace_frames = 0
            self._soft_lock_verify_until = 0.0
            self._soft_lock_verification_started_at = 0.0
            self._soft_lock_owner_candidate_frames = 0
            self._soft_lock_fast_pass_frames = 0
            self._defer_input_idle_soft_lock()
            self._set_vcam_keepwarm(False)
        elif new_state == State.SOCIAL_LOCK:
            self._absent_frames = 0
            self._stranger_frames = 0
            self._active_reacquire_grace_frames = 0
            self._owner_continuity_grace_frames = 0
            self._scanning_owner_ambiguity_grace_frames = 0
            self._soft_lock_verify_until = 0.0
            self._soft_lock_verification_started_at = 0.0
            self._soft_lock_owner_candidate_frames = 0
            self._soft_lock_fast_pass_frames = 0
            self._background_processes_restricted = False
            self.ipc.broadcast_state("social_lock", detail="Unknown person detected")
        elif new_state == State.HOSTILE_LOCK:
            self._absent_frames = 0
            self._stranger_frames = 0
            self._active_reacquire_grace_frames = 0
            self._owner_continuity_grace_frames = 0
            self._scanning_owner_ambiguity_grace_frames = 0
            self._soft_lock_verify_until = 0.0
            self._soft_lock_verification_started_at = 0.0
            self._soft_lock_owner_candidate_frames = 0
            self._soft_lock_fast_pass_frames = 0
            self._background_processes_restricted = False
            FaceState.clear()
            self.ipc.broadcast_state("hostile_lock", detail="Security hold")
            lock_workstation()
        elif new_state == State.SYSTEM_LOCKED:
            self._absent_frames = 0
            self._stranger_frames = 0
            self._active_reacquire_grace_frames = 0
            self._owner_continuity_grace_frames = 0
            self._scanning_owner_ambiguity_grace_frames = 0
            self._soft_lock_verify_until = 0.0
            self._soft_lock_verification_started_at = 0.0
            self._soft_lock_owner_candidate_frames = 0
            self._soft_lock_fast_pass_frames = 0
            FaceState.clear()
            self.ipc.broadcast_state("locked")
        elif new_state == State.CAMERA_UNAVAILABLE:
            self._absent_frames = 0
            self._stranger_frames = 0
            self._active_reacquire_grace_frames = 0
            self._owner_continuity_grace_frames = 0
            self._scanning_owner_ambiguity_grace_frames = 0
            FaceState.clear()
            self.ipc.broadcast_state("idle")

        log.info("STATE: %s -> %s", old.name, new_state.name)

    def _require_face_engine(self) -> FaceEngine:
        if self.face_eng is None:
            raise RuntimeError("FaceEngine is not initialized")
        return self.face_eng


def _configure_logging() -> None:
    _MG_STATE_DIR.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        RotatingFileHandler(
            _MG_STATE_DIR / "daemon.log",
            maxBytes=_env_int("MG_LOG_MAX_BYTES", 5242880, 1024),
            backupCount=_env_int("MG_LOG_BACKUP_COUNT", 3, 1),
            encoding="utf-8",
        ),
    ]
    if sys.stdout is not None:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )


def _record_process_exit() -> None:
    """Never clear crash recovery state based only on a Windows lock request."""
    try:
        state = getattr(_ACTIVE_DAEMON, "state", None)
        clean = getattr(_ACTIVE_DAEMON, "_is_tearing_down", False) or state is State.SHUTTING_DOWN
        marker = _MG_STATE_DIR / "lock_state.txt"
        try:
            marked_locked = marker.read_text(encoding="utf-8").strip().upper() == "LOCKED"
        except FileNotFoundError:
            marked_locked = False
        except (OSError, UnicodeError):
            marked_locked = True
        protected = (marked_locked or _lock_state_for_exit(state)
                     or os.environ.get("MG_FORCE_LOCK_STARTUP") == "1")
        if protected and not clean and windows_session_locked() is not True:
            # Retain the identity as well: recovery must know which process owned the lock.
            _atomic_write_file(marker, "LOCKED\n")
            if LOCK_ENABLED:
                lock_workstation()
                if windows_session_locked() is not True:
                    return
            else:
                return
        _atomic_write_file(marker, "UNLOCKED\n")
        for name in ("daemon.pid", _IDENTITY_RECORD):
            (_MG_STATE_DIR / name).unlink(missing_ok=True)
    except Exception:
        log.exception("Could not finish protection exit handling")


def _lock_state_for_exit(state: State | None) -> bool:
    return state in (State.SOFT_LOCK, State.SOCIAL_LOCK, State.HOSTILE_LOCK, State.SYSTEM_LOCKED)


def main() -> None:
    global _ACTIVE_DAEMON
    _configure_logging()
    daemon = MajestyGuardDaemon()
    _ACTIVE_DAEMON = daemon
    audit_log.record("daemon_start", pid=os.getpid())

    def _sig_handler(sig, frame):
        log.info("Signal %d received - stopping", sig)
        daemon.stop()

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)
    daemon.start()


if __name__ == "__main__":
    if "--self-test" in sys.argv and sys.argv[1:] not in (["--self-test"], ["--enroll", "--self-test"]):
        # A mistyped diagnostic must never fall through to live protection.
        raise SystemExit(2)
    if sys.argv[1:] == ["--self-test"]:
        from import_speedups import skip_unused_insightface_modules
        skip_unused_insightface_modules()
        from insightface.app import FaceAnalysis
        from mediapipe.python.solutions.face_mesh import FaceMesh
        from onnxruntime import get_available_providers
        sys.path.insert(0, str(resolve_resource_dir("ui")))
        import coverage_enrollment_window
        import enroll_continuous
        if os.environ.get("MG_TEST_MODEL_STANDBY") == "1":
            from model_smoke import check_models
            measurements = check_models(INSIGHTFACE_MODEL_DIR, _MODELS_DIR)
            # Windowed applications have no reliable stdout. The release
            # verifier supplies a fresh temporary profile for each check.
            with (Path(os.environ["LOCALAPPDATA"]) / "standby-test.json").open("x", encoding="utf-8") as stream:
                json.dump(measurements, stream)
        raise SystemExit(0 if "CPUExecutionProvider" in get_available_providers() else 1)
    if "--enroll" in sys.argv:
        sys.argv.remove("--enroll")
        if "--self-test" not in sys.argv:
            import win32event
            _enrollment_lifetime = win32event.CreateMutex(None, False, r"Local\MajestyGuardEnrollment")
        _configure_logging()
        try:
            import enroll_continuous
            raise SystemExit(enroll_continuous.main())
        except Exception:
            log.exception("Face setup could not initialize")
            raise SystemExit(1)

    import ctypes
    _MUTEX = ctypes.windll.kernel32.CreateMutexW(None, True, "Global\\MajestyGuardDaemon")
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        sys.exit(0)

    # Hide console window (no-op when launched via pythonw.exe)
    _hwnd_console = ctypes.windll.kernel32.GetConsoleWindow()
    if _hwnd_console:
        ctypes.windll.user32.ShowWindow(_hwnd_console, 0)  # SW_HIDE

    import atexit
    atexit.register(_record_process_exit)

    main()

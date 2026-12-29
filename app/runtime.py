"""Process supervision for the local MajestyGuard daemon."""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
import uuid
from dataclasses import replace
from enum import Enum
from pathlib import Path
from typing import Callable, Optional, Sequence

import psutil

from app import process_identity
from app.shutdown_channel import request_lock, request_shutdown
from daemon.audit_log import AuditLog
from daemon.session_monitor import LOCK_COMBOS, LOCK_KEYS
from app.config import (
    BACKGROUND_ACTIVITY_MODES,
    MAX_IDLE_TIMEOUT_SECONDS,
    MIN_IDLE_TIMEOUT_SECONDS,
    RuntimeSettings,
    load_settings,
    save_settings,
)


def _overlay_present() -> bool:
    """Catch a recovery window whose parent exited before our first poll."""
    if os.name != "nt":
        return False
    import win32event
    try:
        handle = win32event.OpenMutex(0x00100000, False, r"Local\MajestyGuardUI")
    except win32event.error as exc:
        return exc.winerror != 2  # only ERROR_FILE_NOT_FOUND confirms absence
    handle.Close()
    return True


class RuntimeStatus(Enum):
    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    PAUSED = "paused"
    DEGRADED = "degraded"


def read_lock_marker(state_dir: Path) -> str | None:
    """Bound reads on the UI thread. Missing and unreadable markers are distinct."""
    try:
        with (state_dir / "lock_state.txt").open("rb") as stream:
            raw = stream.read(33)
    except FileNotFoundError:
        return None
    except OSError:
        return "UNAVAILABLE"
    value = raw.strip().upper()
    if len(raw) > 32 or value not in (b"UNLOCKED", b"LOCKED", b"VERIFYING"):
        return "UNAVAILABLE"
    return value.decode("ascii")


# A daemon that dies unexpectedly is restarted with growing pauses; too many deaths in a short
# window means something is really wrong (bad camera driver, corrupt install), so stop and say so
# instead of restarting forever.
RECOVERY_DELAYS_S = (2.0, 5.0, 15.0, 45.0, 120.0)
CRASH_WINDOW_S = 600.0
MAX_CRASHES_IN_WINDOW = 6
STABLE_AFTER_S = 120.0
PACKAGED_MODEL_FILES = (
    "models/model_hashes.reference.json",
    "models/antispoof_minifasv2.onnx",
    "models/face_detection_yunet_2023mar.onnx",
    "models/midas_v21_small_256.onnx",
    "models_insightface/models/buffalo_l/det_10g.onnx",
    "models_insightface/models/buffalo_l/w600k_r50.onnx",
    "models_insightface/models/buffalo_l/2d106det.onnx",
)
log = logging.getLogger(__name__)


def packaged_child_env() -> dict[str, str]:
    env = dict(os.environ)
    if getattr(sys, "frozen", False):
        # Packaged workers get explicit settings below, not arbitrary developer overrides.
        env = {name: value for name, value in env.items() if not name.upper().startswith("MG_")}
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        bundle_dir = getattr(sys, "_MEIPASS", None)
        if bundle_dir and "PATH" in env:
            bundled = Path(bundle_dir).resolve()
            env["PATH"] = os.pathsep.join(
                entry for entry in env["PATH"].split(os.pathsep)
                if entry and not Path(entry.strip('"')).resolve().is_relative_to(bundled)
            )
    return env


class Supervisor:
    """Own the daemon lifecycle without becoming a biometric decision-maker."""

    def __init__(
        self,
        root: Path,
        python_executable: Path,
        settings_path: Path,
        *,
        local_app_data: Optional[Path] = None,
        daemon_executable: Optional[Path] = None,
        clock: Callable[[], float] = time.monotonic,
        identity_probe: Optional[Callable[[int], Optional[int]]] = None,
    ) -> None:
        self._root = Path(root)
        self._python = Path(python_executable)
        self._settings_path = Path(settings_path)
        self._local_app_data = Path(local_app_data) if local_app_data else Path(
            os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
        )
        self._daemon_executable = Path(daemon_executable) if daemon_executable else None
        self._process: Optional[subprocess.Popen] = None
        self._manual_once = False
        self._worker_children: set[psutil.Process] = set()
        self._waiting_for_children = False
        self._enrollment_process: Optional[subprocess.Popen] = None
        self._resume_after_enrollment: bool = False
        self._resume_retry_pending = False
        self._adopted_seen = False
        self._clock = clock
        self._identity_probe = identity_probe  # None: the real OS probe
        self._started_at: Optional[float] = None
        self._startup_token = ""
        self._startup_result = None
        self._crashes: list[float] = []
        self._noted_dead: Optional[subprocess.Popen] = None
        self._next_restart_at: float = 0.0
        self._gave_up = False
        self._last_recovery_at: Optional[float] = None
        self._protection_start_issue = ""
        self._control_note = ""
        self._control_audit = AuditLog(self._settings_path.parent / "control-audit.log")

    def status(self) -> RuntimeStatus:
        # Reading the tray caption or asking for a PIN must never spawn a process.
        if self._resume_after_enrollment and not self.enrollment_running():
            return RuntimeStatus.STARTING
        if self._manual_once:
            return RuntimeStatus.DEGRADED if self._waiting_for_children else RuntimeStatus.PAUSED
        if self._process is None:
            if self._orphan_state() == process_identity.LIVE:
                return RuntimeStatus.RUNNING  # a daemon from before this Control Center started
            if load_settings(self._settings_path).paused:
                return RuntimeStatus.PAUSED
            return RuntimeStatus.DEGRADED if self._resume_retry_pending else RuntimeStatus.STOPPED
        return RuntimeStatus.RUNNING if self._process.poll() is None else RuntimeStatus.DEGRADED

    def enrollment_present(self) -> bool:
        state_dir = self._local_app_data / "MajestyGuard"
        for name in ("embeddings_v2.npy", "biometric.mgd"):
            path = state_dir / name
            try:
                if path.is_file() and path.stat().st_size > 0:
                    return True
            except OSError:
                continue
        return False

    def startup_reading(self):
        """Presentation only. Never use a UI readiness report to authorize access."""
        if self._process is None and self._orphan_state() == process_identity.LIVE:
            # Running, but not from a launch we made: there is no token to check a report against,
            # so never present it as a verified start.
            return "unconfirmed"
        if not self._startup_token or self._process is None or self._process.poll() is not None:
            return None
        if self._startup_result is None:
            marker = self._local_app_data / "MajestyGuard" / "startup.status"
            try:
                with marker.open("rb") as stream:
                    raw = stream.read(128)
                for result in ("ready", "profile-unavailable"):
                    if raw == f"{self._startup_token} {result}".encode("ascii"):
                        self._startup_result = result
                        break
            except OSError:
                pass
        if self._startup_result is None and self._started_at is not None and self._clock() - self._started_at >= 45:
            return "unconfirmed"
        return self._startup_result or "loading"

    def current_camera_sample(self, sample_tick: float) -> bool:
        """Windows monotonic time is shared between the supervisor and its worker."""
        return self._started_at is None or sample_tick >= self._started_at

    def shortcut_reading(self) -> Optional[str]:
        """Display registration for this worker only. It may change while running."""
        return self._worker_report("shortcut", (*LOCK_COMBOS, "unavailable", "restarting"))

    def model_reading(self) -> Optional[str]:
        return self._worker_report("models", ("ready", "parked", "warming", "unavailable"))

    def lock_mode_reading(self) -> Optional[str]:
        return self._worker_report("lock_mode", ("overlay", "windows", "guarded"))

    def _worker_report(self, name, accepted):
        if not self._startup_token or self._process is None or self._process.poll() is not None:
            return None
        marker = self._local_app_data / "MajestyGuard" / f"{name}.status"
        try:
            with marker.open("rb") as stream:
                raw = stream.read(128)
        except OSError:
            return None
        for status in accepted:
            if raw == f"{self._startup_token} {status}".encode("ascii"):
                return status
        return None

    def start(self) -> bool:
        """Start protection on the user's request (forgives earlier crashes)."""
        self._protection_start_issue = ""
        if self._process is None and self._orphan_state() == process_identity.LIVE:
            return True  # already protecting (started before this Control Center); never spawn a second
        started = self._launch()
        if started:
            self._crashes.clear()
            self._gave_up = False
        return started

    def enrollment_running(self) -> bool:
        return self._enrollment_process is not None and self._enrollment_process.poll() is None

    def _restore_after_enrollment(self, *, launch_failed: bool = False) -> None:
        if not self._resume_after_enrollment:
            return
        self._resume_after_enrollment = False
        if (not launch_failed and not self.enrollment_present()) or load_settings(self._settings_path).paused:
            return
        if not self.start():
            # The original worker exited cleanly. A failed spawn has no dead
            # process handle, so keep the restart intent until explicit stop.
            self._resume_retry_pending = True
            self._schedule_recovery(self._clock())

    def _save_settings(self, settings: RuntimeSettings) -> bool:
        try:
            save_settings(self._settings_path, settings)
        except OSError:
            log.exception("Could not save protection settings")
            return False
        return True

    def _owned_daemon_children(self) -> list[psutil.Process]:
        """Keep process identities even if their parent exits before they do."""
        self._worker_children = {p for p in self._worker_children if p.is_running()}
        process = self._process
        if process is not None and process.poll() is None and getattr(process, "pid", None):
            try:
                children = psutil.Process(process.pid).children(recursive=True)
                if process.poll() is None:
                    self._worker_children.update(children)
            except psutil.NoSuchProcess:
                pass
        return sorted(self._worker_children, key=lambda p: p.pid)

    def diagnostic_processes(self) -> dict[str, list[int]]:
        """Only report processes owned by this Control Center."""
        groups = {"Control Center": [os.getpid()], "Protection": [], "Enrollment": []}
        worker = self._process
        if worker is not None and worker.poll() is None:
            groups["Protection"].append(worker.pid)
        try:
            groups["Protection"].extend(p.pid for p in self._owned_daemon_children())
        except psutil.AccessDenied as exc:
            raise RuntimeError("Could not read worker processes") from exc
        if self.enrollment_running():
            groups["Enrollment"].append(self._enrollment_process.pid)
        return groups

    def maintain(self) -> str:
        """Keep protection alive. Call every couple of seconds.

        Returns '' (nothing to do), 'waiting' (restart scheduled), 'restarted' or 'gave_up'.
        Never restarts anything the user stopped or paused, and never without an enrollment.
        """
        if self.enrollment_running():
            return ""
        if self._enrollment_process is not None:
            self._enrollment_process = None
            self._restore_after_enrollment()
        process = self._process
        if process is not None and process.poll() is None:
            try:
                self._owned_daemon_children()
            except psutil.Error:
                log.debug("Helper inventory unavailable", exc_info=True)
        if self._manual_once and process is not None:
            code = process.poll()
            if code is not None:
                # A visible helper may still own Windows recovery. Keep the
                # dead parent record until its complete process tree is gone.
                try:
                    self._waiting_for_children = bool(self._owned_daemon_children())
                except psutil.Error:
                    self._waiting_for_children = True
                if (self._waiting_for_children or _overlay_present()
                        or self._control_worker()[0] != process_identity.STALE):
                    self._waiting_for_children = True
                    return "waiting"
                self._clear_lock_state()
                self._manual_once = False
                self._process = None
                self._startup_token = ""
                self._started_at = None
                if code:
                    self._control_note = "The manual lock ended unexpectedly. Protection is still paused."
                    self._control_event("control_blocked", "manual_lock", "worker_exited")
            return ""
        if process is None and not self._resume_retry_pending:
            state = self._orphan_state()
            if state == process_identity.LIVE:
                self._adopted_seen = True
            elif state == process_identity.STALE and self._adopted_seen:
                # A daemon we adopted rather than spawned has died: recover it too.
                self._adopted_seen = False
                if not load_settings(self._settings_path).paused:
                    self._resume_retry_pending = True
                    self._schedule_recovery(self._clock())
                    return "waiting"
            return ""
        now = self._clock()
        if process is not None and process.poll() is None:
            if self._started_at is not None and now - self._started_at >= STABLE_AFTER_S:
                self._crashes.clear()
                self._gave_up = False
            return ""
        if load_settings(self._settings_path).paused or not self.enrollment_present():
            return ""
        if self._gave_up:
            return "gave_up"
        if process is not None and self._noted_dead is not process:
            self._noted_dead = process
            self._schedule_recovery(now)
            if self._gave_up:
                return "gave_up"
        if now < self._next_restart_at:
            return "waiting"
        try:
            self._waiting_for_children = bool(self._owned_daemon_children())
        except psutil.Error:
            self._waiting_for_children = True
        if self._waiting_for_children:
            # A helper still releasing its resources is not another crash.
            return "waiting"
        if self._launch():
            self._last_recovery_at = now
            return "restarted"
        self._schedule_recovery(now)
        return "gave_up" if self._gave_up else "waiting"

    def _schedule_recovery(self, now: float) -> None:
        self._crashes = [c for c in self._crashes if now - c < CRASH_WINDOW_S] + [now]
        if len(self._crashes) > MAX_CRASHES_IN_WINDOW:
            self._gave_up = True
            return
        delay = RECOVERY_DELAYS_S[min(len(self._crashes), len(RECOVERY_DELAYS_S)) - 1]
        self._next_restart_at = now + delay

    def recovery_note(self) -> str:
        """Plain-language line for the UI, or ''."""
        if self._waiting_for_children:
            return "Waiting for the previous protection session to finish closing."
        if self._gave_up:
            return "Protection keeps stopping. Open diagnostics, or restart it yourself."
        if self._last_recovery_at is not None and self._clock() - self._last_recovery_at < CRASH_WINDOW_S:
            return "Protection stopped unexpectedly and was restarted automatically."
        return ""

    def lock_now(self) -> bool:
        if self.controls_locked() or self.enrollment_running() or not self.enrollment_present():
            return False
        status = self.status()
        if status is RuntimeStatus.PAUSED:
            return self.lock_once()
        if status is not RuntimeStatus.RUNNING:
            return False
        state, pid, process = self._control_worker()
        if state != process_identity.LIVE or not pid:
            return False
        record = self._daemon_record()
        if process is None and (record[0] != pid or record[1] is None):
            return False
        return request_lock(pid, is_alive=lambda: (
            self._control_worker() == (state, pid, process) and self._daemon_record() == record))

    def lock_once(self) -> bool:
        """Lock without changing the persisted pause or enabling idle checks."""
        if (self._manual_once or self.enrollment_running() or self.controls_locked()
                or not self.enrollment_present() or self.status() != RuntimeStatus.PAUSED):
            return False
        self._control_note = ""
        return self._launch(manual_once=True)

    def _launch(self, *, manual_once: bool = False) -> bool:
        self._protection_start_issue = ""
        if self._manual_once or self.status() in (RuntimeStatus.STARTING, RuntimeStatus.RUNNING):
            return False
        if self.enrollment_running():
            return False
        if self._worker_children and self._owned_daemon_children():
            return False
        if self._has_daemon_record() and self._orphan_state() != process_identity.STALE:
            return False  # a live or unqueryable recorded worker must not be duplicated

        source_entrypoint = self._root / "daemon" / "main.py"
        daemon_command: list[str]
        packaged_daemon = self._packaged_daemon_executable()
        packaged_ui = self._packaged_ui_executable()
        if getattr(sys, "frozen", False):
            missing = self._missing_packaged_component(packaged_daemon, packaged_ui)
            if missing:
                self._protection_start_issue = f"Missing {missing}. Reinstall MajestyGuard to repair it."
                log.error("%s", self._protection_start_issue)
                return False
        if packaged_daemon is not None:
            daemon_command = [str(packaged_daemon)]
        elif source_entrypoint.is_file():
            daemon_command = [str(self._python), str(source_entrypoint)]
        else:
            return False

        settings = load_settings(self._settings_path)
        if settings.paused != manual_once:
            return False

        environment = packaged_child_env()
        environment.pop("MG_FORCE_LOCK_STARTUP", None)
        environment.pop("MG_MANUAL_LOCK_ONCE", None)
        environment.update(
            {
                "MG_ENABLE_LOCK": "1" if settings.enable_windows_lock else "0",
                "MG_SIGNIN_ON_OVERLAY": "1" if settings.windows_signin_on_overlay else "0",
                "MG_GUARDED_OVERLAY": "1" if settings.guarded_overlay else "0",
                "MG_MAX_SECONDS": "0",
                "MG_OVERLAY_WATCHDOG": "1",
                "MG_IDLE_TIMEOUT": str(settings.idle_timeout_seconds),
                "MG_PASSIVE_FPS": "0",
                "MG_ENABLE_WHCDF_IPC": "0",
                "MG_ENABLE_SERVICE_IPC": "0",
                "MG_ADAFACE_FLIP_FUSION": "1",
                "MG_IDLE_CHECK_MODE": "1",
                "MG_PERSISTENT_IDLE_LOOP": "0" if manual_once else "1",
                "PYTHONUNBUFFERED": "1",
            }
        )
        if manual_once:
            environment.update(MG_FORCE_LOCK_STARTUP="1", MG_MANUAL_LOCK_ONCE="1")
        if packaged_ui is not None:
            environment["MG_UI_EXECUTABLE"] = str(packaged_ui)
        token = uuid.uuid4().hex
        environment["MG_STARTUP_TOKEN"] = token
        started_at = self._clock()
        try:
            self._process = self._spawn(daemon_command, environment)
        except OSError:
            # Keep a tracked dead worker so a rejected spawn doesn't erase
            # the pending recovery or make the UI report an intentional stop.
            log.exception("Could not launch protection worker")
            return False
        self._manual_once = manual_once
        self._waiting_for_children = False
        self._started_at = started_at
        self._resume_retry_pending = False
        self._startup_token = token
        self._startup_result = None
        return True

    def protection_start_issue(self) -> str:
        return self._protection_start_issue

    def check_model_files(self) -> str:
        """Compare the six known files to the local manifest, without loading the engine."""
        import hashlib
        import json

        root = self._root
        if getattr(sys, "frozen", False):
            daemon = self._packaged_daemon_executable()
            if daemon is None or self._packaged_ui_executable() is None:
                return "A protection component is missing. Reinstall MajestyGuard."
            root = daemon.parent / "_internal"
        manifest, *files = PACKAGED_MODEL_FILES
        try:
            with (root / manifest).open("rb") as stream:
                data = stream.read(65537)
            if len(data) > 65536:
                raise ValueError
            hashes = json.loads(data)
            if not isinstance(hashes, dict):
                raise ValueError
            for name in files:
                with (root / name).open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != hashes.get(name):
                        return "Model files differ from the manifest. Reinstall MajestyGuard."
        except (OSError, ValueError, RecursionError):
            return "Model files or manifest missing or unreadable."
        return f"All {len(files)} model files match the local manifest."

    @staticmethod
    def _missing_packaged_component(daemon: Optional[Path], overlay: Optional[Path]) -> str:
        if daemon is None:
            return "protection daemon"
        if overlay is None:
            return "privacy overlay"
        resources = daemon.parent / "_internal"
        if not all((resources / name).is_file() for name in PACKAGED_MODEL_FILES):
            return "required face models or model manifest"
        return ""

    def _state_dir(self) -> Path:
        return self._settings_path.parent

    def _has_daemon_record(self) -> bool:
        for name in (process_identity.RECORD_NAME, "daemon.pid"):
            try:
                (self._state_dir() / name).stat()
            except FileNotFoundError:
                continue
            except OSError:
                return True  # an inaccessible record is not absent
            return True
        return False

    def _daemon_record(self) -> tuple[int, Optional[int]]:
        """(pid, creation time) the daemon recorded about itself; legacy daemon.pid has no creation time."""
        pid, created = process_identity.read_record(self._state_dir() / process_identity.RECORD_NAME)
        if pid <= 0:
            pid, created = process_identity.read_record(self._state_dir() / "daemon.pid")
        return pid, created

    def _orphan_state(self) -> str:
        """LIVE / STALE / UNKNOWN for a daemon this Supervisor did not start (or has lost track of).

        Only a positive STALE (process gone, or its PID now belongs to a newer process) means the
        record is dead. A missing record or an unqueryable process is UNKNOWN and keeps protection.
        """
        pid, created = self._daemon_record()
        return process_identity.classify(pid, created, probe=self._identity_probe)

    def session_locked(self) -> bool:
        """True during a protected owner check or when the overlay lock is engaged."""
        return read_lock_marker(self._settings_path.parent) not in (None, "UNLOCKED")

    def controls_locked(self) -> bool:
        """Lifecycle and settings controls are unavailable while locked.

        A lock that can be paused, stopped or reconfigured from the unlocked
        desktop tools is not a lock, so every control that could weaken
        protection refuses while the session is locked. A daemon this
        supervisor knows is dead cannot be holding a lock, so a stale
        LOCKED file does not strand the user.
        """
        if self._manual_once:
            return True
        if not self.session_locked():
            return False
        return self._control_worker()[0] != process_identity.STALE or _overlay_present()

    def _control_worker(self):
        """Return identity, PID, and the original Popen when this is our child."""
        process = self._process
        if process is not None and process.poll() is None:
            pid = getattr(process, "pid", 0)
            worker_pid, created = self._daemon_record()
            if (pid and worker_pid and worker_pid != pid and created is not None
                    and process_identity.classify(worker_pid, created, probe=self._identity_probe)
                    == process_identity.LIVE):
                try:
                    # The Windows venv redirector can be the Popen child while the
                    # interpreter behind it owns the daemon record and pipe.
                    parent = psutil.Process(pid)
                    worker = psutil.Process(worker_pid)
                    if (worker.ppid() == pid and worker.create_time() >= parent.create_time()
                            and process.poll() is None
                            and process_identity.classify(worker_pid, created, probe=self._identity_probe)
                            == process_identity.LIVE):
                        pid = worker_pid
                except psutil.Error:
                    pass
            return process_identity.LIVE, pid, process
        pid, created = self._daemon_record()
        if not pid and not self._has_daemon_record():
            if process is not None or not self.session_locked():
                return process_identity.STALE, 0, None
        state = process_identity.classify(pid, created, probe=self._identity_probe)
        if state == process_identity.LIVE and created is None:
            state = process_identity.UNKNOWN
        return state, pid, None

    def control_note(self) -> str:
        return self._control_note

    def record_pin_event(self, event: str) -> None:
        if event in {"pin_set", "pin_changed", "pin_removed", "pin_missing_unexpectedly", "pin_lockout"}:
            self._control_audit.record(event)

    def _control_event(self, event, action, reason):
        self._control_audit.record(event, action=action, reason=reason)

    def quit_protection(self) -> bool:
        return self.stop(action="quit")

    def stop(self, timeout_seconds: float | None = None, *, action: str = "stop") -> bool:
        """Ask the daemon to stop itself; confirm exit before reporting success."""
        self._control_note = ""
        response_limit = 10.0 if timeout_seconds is None else min(10., max(.1, float(timeout_seconds)))
        exit_limit = 5.0 if timeout_seconds is None else max(.1, float(timeout_seconds))
        if self.controls_locked():
            self._control_event("control_blocked", action, "locked")
            return False
        try:
            children = self._owned_daemon_children()
            if self.controls_locked():
                self._control_event("control_blocked", action, "locked")
                return False
            state, pid, process = self._control_worker()
            if state != process_identity.STALE:
                if state != process_identity.LIVE or not pid:
                    return self._shutdown_unconfirmed(action, "unknown_worker")
                adopted = None
                if process is None:
                    identity = self._daemon_record()
                    adopted = psutil.Process(pid)
                    if identity[0] != pid or self._daemon_record() != identity or self._control_worker() != (state, pid, None):
                        return self._shutdown_unconfirmed(action, "identity_changed")
                    children = adopted.children(recursive=True)
                worker = process if process is not None else adopted
                result = request_shutdown(
                    pid, action, timeout=response_limit,
                    is_alive=lambda: self._control_worker() == (state, pid, process),
                )
                if result not in ("accepted", None):
                    self._control_note = "Protection is busy or locked. Try again after the check or lock ends."
                    return False
                if result is None:
                    # A committed shutdown can close its pipe before the reply
                    # arrives. Only confirmed process exit can resolve that race.
                    try:
                        worker.wait(timeout=min(1.5, exit_limit))
                    except (subprocess.TimeoutExpired, psutil.TimeoutExpired):
                        return self._shutdown_unconfirmed(action)
                else:
                    worker.wait(timeout=exit_limit)
            deadline = time.monotonic() + exit_limit
            for child in children:
                try:
                    child.wait(timeout=max(0.1, deadline - time.monotonic()))
                except psutil.NoSuchProcess:
                    pass
            if self._control_worker()[0] != process_identity.STALE:
                return self._shutdown_unconfirmed(action, "exit_not_confirmed")
        except (subprocess.TimeoutExpired, psutil.TimeoutExpired):
            self._control_event("control_exit_unconfirmed", action, "exit_timeout")
            self._control_note = "Shutdown was requested, but exit is not confirmed. Sign out of Windows if it stays stuck."
            return False
        except (OSError, psutil.Error):
            log.exception("Could not confirm that all protection processes stopped")
            return self._shutdown_unconfirmed(action, "worker_error")
        self._process = None
        self._worker_children.clear()
        self._waiting_for_children = False
        self._resume_after_enrollment = False
        self._resume_retry_pending = False
        self._adopted_seen = False
        self._crashes.clear()
        self._gave_up = False
        self._noted_dead = None
        self._last_recovery_at = None
        self._clear_lock_state()
        return True

    def _shutdown_unconfirmed(self, action: str, reason: str = "worker_unreachable") -> bool:
        self._control_event("control_blocked", action, reason)
        self._control_note = "Protection shutdown could not be confirmed. To end it, sign out of Windows and back in."
        return False

    def _clear_lock_state(self) -> None:
        """After an allowed pause nothing can enforce a stale LOCKED marker."""
        path = self._settings_path.parent / "lock_state.txt"
        try:
            if path.is_file():
                tmp_path = path.with_name(path.name + ".tmp")
                tmp_path.write_text("UNLOCKED\n", encoding="utf-8")
                os.replace(tmp_path, path)
        except OSError:
            pass

    def pause(self) -> bool:
        if self.controls_locked():
            self._control_event("control_blocked", "pause", "locked")
            return False
        if self.enrollment_running():
            return False
        was_running = self.status() in (RuntimeStatus.RUNNING, RuntimeStatus.STARTING)
        # Never leave a persisted pause behind if the daemon refuses or the
        # supervisor exits while waiting for shutdown confirmation.
        if not self.stop(action="pause"):
            return False
        if self._save_settings(replace(load_settings(self._settings_path), paused=True)):
            return True
        self._control_note = "Could not save the pause."
        if was_running:
            self._control_note += (" Restarting protection." if self.start()
                                   else " Protection stopped. Start it again.")
        return False

    def resume(self) -> bool:
        if self.controls_locked() or self.enrollment_running():
            return False
        settings = load_settings(self._settings_path)
        if not self._save_settings(
            replace(settings, paused=False),
        ):
            return False
        if self.start():
            return True
        if settings.paused:
            self._save_settings(settings)
        return False

    def set_idle_timeout(self, seconds: int) -> bool:
        if self.controls_locked():
            return False
        if not isinstance(seconds, int) or isinstance(seconds, bool):
            return False
        if not MIN_IDLE_TIMEOUT_SECONDS <= seconds <= MAX_IDLE_TIMEOUT_SECONDS:
            return False
        settings = load_settings(self._settings_path)
        return self._save_settings(replace(settings, idle_timeout_seconds=seconds))

    def set_lock_shortcut(self, key: str) -> bool:
        if key not in LOCK_KEYS or self.controls_locked():
            return False
        return self._save_settings(replace(load_settings(self._settings_path), lock_shortcut=key))

    def set_background_activity(self, mode: str) -> bool:
        if mode not in BACKGROUND_ACTIVITY_MODES or self.controls_locked():
            return False
        return self._save_settings(replace(load_settings(self._settings_path), background_activity=mode))

    def windows_lock_enabled(self) -> bool:
        return load_settings(self._settings_path).enable_windows_lock

    def set_signin_on_overlay(self, enabled: bool) -> bool:
        if type(enabled) is not bool or self.controls_locked():
            return False
        return self._save_settings(replace(load_settings(self._settings_path),
                                           windows_signin_on_overlay=enabled, guarded_overlay=False))

    def set_guarded_overlay(self) -> bool:
        if self.controls_locked():
            return False
        return self._save_settings(replace(load_settings(self._settings_path),
                                           windows_signin_on_overlay=False, guarded_overlay=True))

    def set_windows_lock_enabled(self, enabled: bool) -> bool:
        if self.controls_locked():
            return False
        if not isinstance(enabled, bool):
            return False
        settings = load_settings(self._settings_path)
        if settings.enable_windows_lock == enabled:
            return True
        was_running = self.status() is RuntimeStatus.RUNNING
        if not self._save_settings(
            replace(settings, enable_windows_lock=enabled),
        ):
            return False
        if was_running and not self.stop():
            self._save_settings(settings)
            return False
        if was_running and not self.start():
            if self._save_settings(settings):
                self.start()
            return False
        return True

    def start_enrollment(self, *, start_over: bool = False, allow_pause: bool = False) -> bool:
        """Launch the guided enrollment tool at most once at a time.

        By default a new face may only replace the enrolled one if it is recognisably the same
        person. Start over requests a Windows challenge from the gallery writer; the
        environment carries a request, never authorization.
        """
        if self._enrollment_process is not None and self._enrollment_process.poll() is None:
            return False

        # Resolve what to launch BEFORE touching the running daemon, so a
        # missing enrollment tool cannot leave protection switched off.
        packaged_daemon = self._packaged_daemon_executable()
        if packaged_daemon is not None and packaged_daemon.is_file():
            cmd = [str(packaged_daemon), "--enroll"]
        else:
            entrypoint = self._root / "daemon" / "enroll_continuous.py"
            if not entrypoint.is_file():
                return False
            cmd = [str(self._python), str(entrypoint)]

        if self.controls_locked():
            return False
        was_running = self.status() in (RuntimeStatus.RUNNING, RuntimeStatus.STARTING)
        if was_running:
            # A worker may have started between the UI decision and this job.
            if not allow_pause or not self.stop():
                return False
            self._resume_after_enrollment = True

        environment = packaged_child_env()
        environment.update(
            {
                "MG_ENABLE_LOCK": "0",
                "MG_ENABLE_WHCDF_IPC": "0",
                "MG_ENABLE_SERVICE_IPC": "0",
                "MG_ENROLL_CONTINUITY": "0" if start_over else "1",
                "PYTHONUNBUFFERED": "1",
            }
        )
        try:
            self._enrollment_process = self._spawn_enrollment(
                cmd,
                environment,
            )
        except OSError:
            self._enrollment_process = None
            if was_running:
                # Nothing will ever signal completion; put protection back now.
                self._restore_after_enrollment(launch_failed=True)
            return False
        return True

    def open_log_directory(self) -> Path:
        """Return the local diagnostic directory without exposing biometric data."""
        path = self._local_app_data / "MajestyGuard"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _spawn(self, command: Sequence[str], environment: dict[str, str]) -> subprocess.Popen:
        return subprocess.Popen(
            list(command),
            cwd=str(self._root),
            env=environment,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def _spawn_enrollment(self, command: Sequence[str], environment: dict[str, str]) -> subprocess.Popen:
        return subprocess.Popen(
            list(command),
            cwd=str(self._root),
            env=environment,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def _packaged_daemon_executable(self) -> Optional[Path]:
        candidates = (
            self._daemon_executable,
            self._root / "MajestyGuardDaemon.exe",
            self._root / "MajestyGuardDaemon" / "MajestyGuardDaemon.exe",
        )
        return next((candidate for candidate in candidates if candidate is not None and candidate.is_file()), None)

    def _packaged_ui_executable(self) -> Optional[Path]:
        candidates = (
            self._root / "MajestyGuardUI.exe",
            self._root / "MajestyGuardUI" / "MajestyGuardUI.exe",
        )
        return next((candidate for candidate in candidates if candidate.is_file()), None)

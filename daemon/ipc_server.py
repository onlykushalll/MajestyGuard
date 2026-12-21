r"""
ipc_server.py — Named pipe broadcast server → Dynamic Island UI.

Pipe name: \\.\pipe\MajestyGuard_UI
Protocol: newline-terminated JSON, one message per connection.

The UI client connects, reads one JSON line, disconnects.
The daemon calls broadcast_state() whenever state changes.

State JSON schema:
  {"state": "active",   "confidence": 0.91, "liveness": 0.87, "seq": 1}
  {"state": "scanning"}
  {"state": "stranger"}
  {"state": "locked"}
  {"state": "locked_passive", "detail": "idle_timeout"}
  {"state": "soft_locked", "detail": "idle_timeout"}
  {"state": "verifying_lock"}
  {"state": "social_lock"}
  {"state": "hostile_lock"}
  {"state": "idle"}
  {"state": "enrolling", "progress": 0.42, "detail": "Left 25 degrees"}
  {"state": "calibrating", "confidence": 0.86, "liveness": 0.78, "quality": 0.82}

Valid states: active | scanning | stranger | locked | locked_passive |
soft_locked | verifying_lock | social_lock | hostile_lock | idle | enrolling | calibrating
"""
from __future__ import annotations

import json
import logging
import math
import threading
import time
from typing import Callable, Iterable, Mapping, Optional

import pywintypes   # type: ignore
import win32file    # type: ignore
import win32pipe    # type: ignore
import win32security  # type: ignore

from pipe_security import (
    build_user_pipe_security_attributes,
    is_expected_pipe_client,
    process_user_sid_str,
    verify_client_identity,
)

log = logging.getLogger(__name__)

PIPE_NAME = r"\\.\pipe\MajestyGuard_UI"
SERVICE_PIPE_NAME = r"\\.\pipe\MajestyGuard_CV"
_PIPE_REJECT_REMOTE_CLIENTS = getattr(win32pipe, "PIPE_REJECT_REMOTE_CLIENTS", 0x00000008)
_FILE_FLAG_FIRST_PIPE_INSTANCE = getattr(win32file, "FILE_FLAG_FIRST_PIPE_INSTANCE", 0x00080000)
_ERROR_PIPE_CONNECTED = 535
_ERROR_NO_DATA = 232
_DEFAULT_SERVICE_SIDS = frozenset({"S-1-5-18", "S-1-5-32-544"})
VALID_STATES = frozenset({
    "active",
    "scanning",
    "stranger",
    "locked",
    "locked_passive",
    "soft_locked",
    "verifying_lock",
    "verify_failed",
    "social_lock",
    "hostile_lock",
    "idle",
    "idle_detected",
    "enrolling",
    "calibrating",
    "camera_fault",
    "exit",
})


def _build_sa() -> win32security.SECURITY_ATTRIBUTES:
    return build_user_pipe_security_attributes("GR")


def _sanitize_metric(value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numeric):
        return None
    return round(numeric, 4)


# ---------------------------------------------------------------------------
# IPCServer — runs in its own thread, broadcasts latest state to UI clients
# ---------------------------------------------------------------------------

class IPCServer:
    """
    Runs a named-pipe server loop.  When the UI connects, it gets the latest
    state JSON immediately.  If no state has been set yet, it waits up to
    1 second then sends "idle".

    Thread-safe: call broadcast_state() from any thread.
    """

    def __init__(self, expected_client_pid: Optional[Callable[[], Optional[int]]] = None,
                 *, generation_source: Optional[Callable[[], int]] = None):
        self._state: dict = {"state": "idle", "seq": 0}
        self._generation_source = generation_source
        self._seq: int = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._client_handle = None
        self._has_new_state = threading.Event()
        self._client_connected = threading.Event()
        self._expected_client_pid = expected_client_pid

    def wait_for_client(self, timeout: float = 0.5) -> bool:
        """Wait up to `timeout` seconds for the owned UI client to connect."""
        return self._client_connected.wait(timeout=max(0.0, float(timeout)))

    def _is_expected_client(self, client_pid: int) -> bool:
        """Reject any client that isn't the owned UI process or a valid child."""
        return is_expected_pipe_client(
            client_pid,
            self._expected_client_pid,
            self._client_pid_is_stable,
            label="IPCServer",
        )

    @staticmethod
    def _client_pid_is_stable(client_pid: int) -> bool:
        """PID-reuse & user-SID TOCTOU guard (fails closed on any error)."""
        return verify_client_identity(client_pid, label="IPCServer")

    # ------------------------------------------------------------------
    # Public API (called from daemon main loop)
    # ------------------------------------------------------------------

    def broadcast_state(
        self,
        state: str,
        confidence: Optional[float] = None,
        liveness: Optional[float] = None,
        progress: Optional[float] = None,
        quality: Optional[float] = None,
        face_position: Optional[float] = None,
        detail: Optional[str] = None,
        generation: Optional[int] = None,
    ) -> None:
        """Update the current state. Next UI poll will receive this."""
        if state not in VALID_STATES:
            log.warning("IPCServer: unknown state '%s' — ignoring", state)
            return
        if generation is None and self._generation_source is not None:
            generation = self._generation_source()
        payload: dict = {"state": state}
        for key, raw_value in (
            ("confidence", confidence),
            ("liveness", liveness),
            ("progress", progress),
            ("quality", quality),
            ("face_position", face_position),
        ):
            clean = _sanitize_metric(raw_value)
            if clean is not None:
                payload[key] = clean
        if detail:
            payload["detail"] = detail
        if generation is not None:
            payload["generation"] = int(generation)
        with self._lock:
            if generation is not None:
                if generation < self._state.get("generation", 0):
                    return
                if self._generation_source is not None and generation != self._generation_source():
                    return
            # A fresh overlay may take longer to connect than the first passive
            # tick. Don't let a heartbeat erase a not-yet-sent shortcut cue.
            # Real state changes (including a Windows handoff) always supersede it.
            if (state == "locked_passive" and detail == "Press Space to verify"
                    and self._state.get("state") == state and self._state.get("detail") == "manual_lock"
                    and self._state.get("generation") == generation and self._has_new_state.is_set()):
                return
            self._seq += 1
            payload["seq"] = self._seq
            self._state = payload
            self._has_new_state.set()
        log.debug("IPCServer: state → %s", payload)

    def get_state(self) -> dict:
        with self._lock:
            return dict(self._state)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        sa = _build_sa()
        self._thread = threading.Thread(target=self._loop, args=(sa,), name="mg-ui-ipc", daemon=True)
        self._thread.start()
        log.info("IPCServer started on %s", PIPE_NAME)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is None or not self._thread.is_alive():
            return
        # Unblock the waiting pipe by connecting to it briefly
        try:
            h = win32file.CreateFile(
                PIPE_NAME,
                win32file.GENERIC_READ,
                0, None, win32file.OPEN_EXISTING, 0, None,
            )
            win32file.CloseHandle(h)
        except pywintypes.error:
            pass
        if self._thread:
            self._thread.join(timeout=3.0)
        log.info("IPCServer stopped")

    # ------------------------------------------------------------------
    # Internal pipe loop
    # ------------------------------------------------------------------

    @staticmethod
    def _create_pipe(sa: win32security.SECURITY_ATTRIBUTES):
        return win32pipe.CreateNamedPipe(
            PIPE_NAME,
            win32pipe.PIPE_ACCESS_DUPLEX | _FILE_FLAG_FIRST_PIPE_INSTANCE,
            win32pipe.PIPE_TYPE_MESSAGE
            | win32pipe.PIPE_READMODE_MESSAGE
            | win32pipe.PIPE_WAIT
            | _PIPE_REJECT_REMOTE_CLIENTS,
            1,
            4096, 4096, 0, sa,
        )

    @staticmethod
    def _close_handle(handle) -> None:
        if handle is None:
            return
        try:
            win32pipe.DisconnectNamedPipe(handle)
        except pywintypes.error:
            pass
        try:
            win32file.CloseHandle(handle)
        except pywintypes.error:
            pass

    def _loop(self, sa: Optional[win32security.SECURITY_ATTRIBUTES] = None) -> None:
        if sa is None:
            try:
                sa = _build_sa()
            except Exception:
                log.error("IPCServer cannot start without user-bound pipe security; failing closed")
                return

        handle = None
        retry_delay = .2
        try:
            while not self._stop.is_set():
                try:
                    if handle is None:
                        handle = self._create_pipe(sa)
                        retry_delay = .2
                    # Block until UI client connects (or stop() unblocks us)
                    try:
                        win32pipe.ConnectNamedPipe(handle, None)
                    except pywintypes.error as exc:
                        winerr = getattr(exc, "winerror", None)
                        if winerr == _ERROR_PIPE_CONNECTED:
                            pass
                        elif winerr == _ERROR_NO_DATA:
                            try:
                                win32pipe.DisconnectNamedPipe(handle)
                            except pywintypes.error:
                                pass
                            continue
                        else:
                            raise

                    if self._stop.is_set():
                        break

                    if self._expected_client_pid is not None:
                        try:
                            client_pid = int(win32pipe.GetNamedPipeClientProcessId(handle))
                        except (TypeError, ValueError, pywintypes.error):
                            log.warning("IPCServer rejected client with unknown PID")
                            continue
                        if not self._is_expected_client(client_pid):
                            log.warning("IPCServer rejected unowned client PID %d", client_pid)
                            continue

                    with self._lock:
                        self._client_handle = handle
                        self._client_connected.set()
                        # Don't clear an update that arrives during the first pipe write.
                        self._has_new_state.clear()
                        payload = json.dumps(self._state, allow_nan=False) + "\n"
                    # Pipe I/O happens OUTSIDE the lock: a stalled UI client fills the
                    # pipe buffer and blocks WriteFile, and broadcast_state() (called
                    # from the camera/state loop) needs this same lock.
                    win32file.WriteFile(handle, payload.encode("utf-8"))
                    try:
                        win32file.FlushFileBuffers(handle)
                    except pywintypes.error:
                        pass

                    # Keep connection open and push new states
                    while not self._stop.is_set():
                        signaled = self._has_new_state.wait(timeout=0.2)
                        if self._stop.is_set():
                            break
                        if signaled:
                            with self._lock:
                                self._has_new_state.clear()
                                payload = json.dumps(self._state, allow_nan=False) + "\n"
                            try:
                                win32file.WriteFile(handle, payload.encode("utf-8"))
                                win32file.FlushFileBuffers(handle)
                            except pywintypes.error:
                                # Client disconnected
                                break
                        else:
                            # Periodically check if client disconnected
                            try:
                                win32pipe.GetNamedPipeHandleState(handle)
                            except pywintypes.error:
                                break

                except pywintypes.error as e:
                    if not self._stop.is_set():
                        log.warning("IPCServer pipe error: %s", e)
                        self._close_handle(handle)
                        handle = None
                        self._stop.wait(retry_delay)
                        retry_delay = min(5., retry_delay * 2)
                except Exception:
                    log.exception("IPCServer unexpected error")
                    self._close_handle(handle)
                    handle = None
                    self._stop.wait(retry_delay)
                    retry_delay = min(5., retry_delay * 2)
                finally:
                    with self._lock:
                        self._client_handle = None
                        self._client_connected.clear()
                    if handle is not None:
                        try:
                            win32pipe.DisconnectNamedPipe(handle)
                        except pywintypes.error:
                            pass
        finally:
            self._close_handle(handle)


def service_ipc_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return whether the v2-to-service DetectionResult bridge should run."""
    import os

    source = os.environ if env is None else env
    return str(source.get("MG_ENABLE_SERVICE_IPC", "0")).strip() == "1"


def detection_result_payload(result) -> dict:
    """Convert a FrameResult-like object into the service wire protocol."""
    return {
        "MessageType": "DetectionResult",
        "FaceCount": int(getattr(result, "face_count", 0)),
        "PrimaryUserPresent": bool(getattr(result, "primary_user_present", False)),
        "RecognitionScore": round(float(getattr(result, "recognition_score", 0.0)), 4),
        "LivenessScore": round(float(getattr(result, "liveness_score", 0.0)), 4),
        "LivenessPassed": bool(getattr(result, "liveness_passed", False)),
        "VirtualCameraDetected": bool(getattr(result, "virtual_camera_detected", False)),
        "CameraObstructed": bool(getattr(result, "camera_obstructed", False)),
        "InferenceMs": round(float(getattr(result, "inference_ms", 0.0)), 1),
    }


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def validate_detection_result_payload(payload: Mapping[str, object]) -> list[str]:
    """Return field names that violate the service DetectionResult schema."""
    required = {
        "MessageType",
        "FaceCount",
        "PrimaryUserPresent",
        "RecognitionScore",
        "LivenessScore",
        "LivenessPassed",
        "VirtualCameraDetected",
        "CameraObstructed",
        "InferenceMs",
    }
    issues: list[str] = []
    for field in sorted(required - set(payload)):
        issues.append(field)

    if payload.get("MessageType") != "DetectionResult":
        issues.append("MessageType")
    face_count = payload.get("FaceCount")
    if not isinstance(face_count, int) or isinstance(face_count, bool) or face_count < 0:
        issues.append("FaceCount")
    for field in ("PrimaryUserPresent", "LivenessPassed", "VirtualCameraDetected", "CameraObstructed"):
        if not isinstance(payload.get(field), bool):
            issues.append(field)
    for field in ("RecognitionScore", "LivenessScore"):
        value = payload.get(field)
        if not _is_number(value) or not 0.0 <= float(value) <= 1.0:
            issues.append(field)
    inference_ms = payload.get("InferenceMs")
    if not _is_number(inference_ms) or float(inference_ms) < 0.0:
        issues.append("InferenceMs")
    return sorted(set(issues))


def detection_result_json(result) -> str:
    return json.dumps(detection_result_payload(result), separators=(",", ":")) + "\n"


class ServiceIPCServer:
    """
    Default-off bridge from v2 daemon frames to the service DetectionResult pipe.

    The C# service owns ``MajestyGuard_CV`` as the named-pipe server. This class
    keeps the requested ServiceIPCServer name for the v2 daemon bridge, but it
    behaves as a reconnecting pipe client so it does not invert the service
    architecture from CREDENTIAL_PROVIDER_PLAN.md.
    """

    def __init__(
        self,
        pipe_name: str = SERVICE_PIPE_NAME,
        *,
        connect_timeout_ms: int = 250,
        reconnect_backoff_s: float = 1.0,
        allowed_server_sids: Optional[Iterable[str]] = None,
    ):
        self.pipe_name = pipe_name
        self.connect_timeout_ms = max(1, int(connect_timeout_ms))
        self.reconnect_backoff_s = max(0.1, float(reconnect_backoff_s))
        self._allowed_server_sids = (
            frozenset(allowed_server_sids)
            if allowed_server_sids is not None
            else _DEFAULT_SERVICE_SIDS
        )
        self._pipe = None
        self._running = False
        self._reconnecting = False
        self._lock = threading.Lock()
        self._last_payload: dict = detection_result_payload(type("EmptyResult", (), {})())

    def start(self) -> None:
        self._running = True
        self._begin_reconnect()
        log.info("ServiceIPCServer enabled for %s", self.pipe_name)

    def stop(self) -> None:
        self._running = False
        self._close_pipe()
        log.info("ServiceIPCServer stopped")

    def get_last_payload(self) -> dict:
        with self._lock:
            return dict(self._last_payload)

    def broadcast_detection_result(self, result) -> None:
        payload = detection_result_payload(result)
        with self._lock:
            self._last_payload = payload
        if not self._running:
            return
        self._send(json.dumps(payload, separators=(",", ":")) + "\n")

    def _verify_server_identity(self, handle) -> bool:
        """Ensure the pipe server is SYSTEM or Built-in Administrators (fail closed)."""
        try:
            server_pid = int(win32pipe.GetNamedPipeServerProcessId(handle))
            if server_pid <= 0:
                return False
            sd = win32security.GetSecurityInfo(
                handle,
                win32security.SE_KERNEL_OBJECT,
                win32security.OWNER_SECURITY_INFORMATION,
            )
            owner_sid = win32security.ConvertSidToStringSid(sd.GetSecurityDescriptorOwner())
            if owner_sid in self._allowed_server_sids:
                return True
            proc_sid = process_user_sid_str(server_pid)
            if proc_sid and proc_sid in self._allowed_server_sids:
                return True
            log.warning(
                "ServiceIPCServer rejected untrusted server on %s (pid=%d, owner=%r, proc_sid=%r)",
                self.pipe_name,
                server_pid,
                owner_sid,
                proc_sid,
            )
            return False
        except Exception as exc:
            log.warning("ServiceIPCServer failed to verify pipe server identity: %s", exc)
            return False

    def _send(self, line: str) -> None:
        with self._lock:
            pipe = self._pipe
        if pipe is None:
            self._begin_reconnect()
            return
        try:
            win32file.WriteFile(pipe, line.encode("utf-8"))
        except pywintypes.error as e:
            if getattr(e, "winerror", None) == 109:
                log.warning("ServiceIPCServer pipe broken; reconnecting")
            else:
                log.warning("ServiceIPCServer pipe write failed: %s", e)
            self._close_pipe()
            self._begin_reconnect()

    def _begin_reconnect(self) -> None:
        with self._lock:
            if self._reconnecting or not self._running:
                return
            self._reconnecting = True
        threading.Thread(target=self._reconnect_loop, name="mg-service-ipc", daemon=True).start()

    def _reconnect_loop(self) -> None:
        try:
            while self._running and self._pipe is None:
                handle = None
                try:
                    win32pipe.WaitNamedPipe(self.pipe_name, self.connect_timeout_ms)
                    handle = win32file.CreateFile(
                        self.pipe_name,
                        win32file.GENERIC_WRITE,
                        0,
                        None,
                        win32file.OPEN_EXISTING,
                        0,
                        None,
                    )
                    if not self._verify_server_identity(handle):
                        win32file.CloseHandle(handle)
                        handle = None
                        time.sleep(self.reconnect_backoff_s)
                        continue
                    with self._lock:
                        if not self._running:
                            win32file.CloseHandle(handle)
                            handle = None
                            return
                        self._pipe = handle
                        handle = None
                    log.info("ServiceIPCServer connected to %s", self.pipe_name)
                    return
                except pywintypes.error:
                    if handle is not None:
                        try:
                            win32file.CloseHandle(handle)
                        except pywintypes.error:
                            pass
                    time.sleep(self.reconnect_backoff_s)
        finally:
            with self._lock:
                self._reconnecting = False

    def _close_pipe(self) -> None:
        with self._lock:
            pipe = self._pipe
            self._pipe = None
        if pipe is not None:
            try:
                win32file.CloseHandle(pipe)
            except pywintypes.error:
                pass

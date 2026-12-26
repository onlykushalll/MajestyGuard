r"""
companion_ipc.py — Python WHCDF bridge server for MajestyGuard.

Listens on \\.\pipe\MajestyGuard_WHCDF.
C# UnlockTask connects when the lock screen activates, sends three nonces,
and expects an HMAC-SHA256 back if the face is currently authorized.

Protocol (line-delimited, UTF-8):
  C# → Python:
    WHCDF_HMAC_REQUEST
    <serviceNonce_hex>
    <deviceNonce_hex>
    <sessionNonce_hex>

  Python → C# (success):
    HMAC_OK
    <hmac_hex>

  Python → C# (denied):
    HMAC_DENIED
    <reason>

IMPORTANT: asyncio.create_task() is used (not deprecated ensure_future).
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import math
import os
import threading
import time
from typing import Optional

import win32file   # type: ignore
import win32pipe   # type: ignore
import win32security  # type: ignore
import pywintypes  # type: ignore

from pipe_security import (
    build_user_pipe_security_attributes,
    current_user_sid_str,
    verify_client_identity,
)

log = logging.getLogger(__name__)

PIPE_NAME = r"\\.\pipe\MajestyGuard_WHCDF"
_PIPE_REJECT_REMOTE_CLIENTS = getattr(win32pipe, "PIPE_REJECT_REMOTE_CLIENTS", 0x00000008)
_FILE_FLAG_FIRST_PIPE_INSTANCE = getattr(win32file, "FILE_FLAG_FIRST_PIPE_INSTANCE", 0x00080000)
_ERROR_PIPE_CONNECTED = 535
_ERROR_NO_DATA = 232

# ---------------------------------------------------------------------------
# Shared face-state — updated by the daemon's recognition loop
# ---------------------------------------------------------------------------

class FaceState:
    """Thread-safe singleton holding the daemon's current recognition result."""

    _lock = threading.Lock()
    _user_recognized: bool = False
    _recognized_at: float = 0.0
    _liveness_score: float = 0.0

    # How long (seconds) a recognition result stays valid for unlock purposes.
    # After this window the user must re-verify.
    VALIDITY_WINDOW: float = 30.0

    @classmethod
    def set_recognized(cls, liveness_score: float = 1.0) -> None:
        with cls._lock:
            cls._user_recognized = True
            cls._recognized_at = time.monotonic()
            cls._liveness_score = liveness_score
        log.debug("FaceState: recognized (liveness=%.3f)", liveness_score)

    @classmethod
    def clear(cls) -> None:
        with cls._lock:
            cls._user_recognized = False
            cls._recognized_at = 0.0
            cls._liveness_score = 0.0
        log.debug("FaceState: cleared")

    @classmethod
    def is_authorized(cls) -> tuple[bool, str]:
        """Return (authorized, reason_string)."""
        with cls._lock:
            if not cls._user_recognized:
                return False, "face-not-recognized"
            age = time.monotonic() - cls._recognized_at
            if age > cls.VALIDITY_WINDOW:
                cls._user_recognized = False  # expire
                return False, f"recognition-expired ({age:.1f}s > {cls.VALIDITY_WINDOW}s)"
            if not math.isfinite(cls._liveness_score) or cls._liveness_score < 0.70:
                return False, f"liveness-below-threshold ({cls._liveness_score:.3f})"
            return True, "ok"


# ---------------------------------------------------------------------------
# HMAC key — loaded once from env or generated per-session
# ---------------------------------------------------------------------------

_MUTUAL_AUTH_KEY: Optional[bytes] = None
_MUTUAL_AUTH_KEY_LOCK = threading.Lock()


def _env_enabled(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _load_mutual_auth_key() -> Optional[bytes]:
    """
    Fail closed until WHCDF has a secure DPAPI/Credential Manager handoff.

    A machine/user environment variable is intentionally ignored by default
    because any local process in the same account boundary can discover it.
    It is accepted only for isolated development tests with an explicit opt-in.
    """
    raw = os.environ.get("MAJESTYGUARD_MUTUAL_AUTH_KEY", "")
    if raw:
        if not _env_enabled("MG_ALLOW_INSECURE_WHCDF_ENV_KEY"):
            log.error(
                "Ignoring MAJESTYGUARD_MUTUAL_AUTH_KEY because environment "
                "storage is not a secure WHCDF key source. Set "
                "MG_ALLOW_INSECURE_WHCDF_ENV_KEY=1 only for isolated dev tests."
            )
            return None
        try:
            key = bytes.fromhex(raw)
            if len(key) == 32:
                log.warning("MutualAuthKey loaded from insecure environment dev override")
                return key
            log.warning("MutualAuthKey env-var wrong length (%d bytes)", len(key))
        except ValueError:
            log.warning("MutualAuthKey env-var is not valid hex")

    log.error("WHCDF MutualAuthKey not securely configured; denying HMAC requests")
    return None


def _get_mutual_auth_key() -> Optional[bytes]:
    global _MUTUAL_AUTH_KEY
    with _MUTUAL_AUTH_KEY_LOCK:
        if _MUTUAL_AUTH_KEY is None:
            _MUTUAL_AUTH_KEY = _load_mutual_auth_key()
        return _MUTUAL_AUTH_KEY


# ---------------------------------------------------------------------------
# Pipe helpers (synchronous, runs in executor thread)
# ---------------------------------------------------------------------------

def _local_pipe_clients_allowed() -> bool:
    """
    WHCDF IPC is login-adjacent. Until caller identity is verified with a real
    companion SID/app identity check, local clients must be explicitly enabled.
    """
    return _env_enabled("MG_WHCDF_ALLOW_LOCAL_PIPE_CLIENTS")


def _build_security_attributes() -> win32security.SECURITY_ATTRIBUTES:
    """Bind WHCDF pipe to SYSTEM, Administrators, and current user SID (fail closed)."""
    return build_user_pipe_security_attributes()


def _is_allowed_whcdf_client(client_pid: int) -> bool:
    """Verify connected client PID is stable and runs as current user or SYSTEM."""
    try:
        allowed = {current_user_sid_str(), "S-1-5-18"}
    except Exception:
        return False
    return verify_client_identity(client_pid, allowed_sids=allowed, label="WHCDF")


def _create_whcdf_pipe_handle(pipe_name: str = PIPE_NAME):
    sa = _build_security_attributes()
    return win32pipe.CreateNamedPipe(
        pipe_name,
        win32pipe.PIPE_ACCESS_DUPLEX | _FILE_FLAG_FIRST_PIPE_INSTANCE,
        win32pipe.PIPE_TYPE_MESSAGE
        | win32pipe.PIPE_READMODE_MESSAGE
        | win32pipe.PIPE_WAIT
        | _PIPE_REJECT_REMOTE_CLIENTS,
        1,
        4096, 4096, 0, sa,
    )


def _close_pipe_handle(handle) -> None:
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


def _authorize_hmac_request() -> tuple[Optional[bytes], Optional[str]]:
    """
    Return (key, denial_reason). Check caller/key configuration before reading
    FaceState so unauthenticated local clients cannot probe recognition state.
    """
    if not _local_pipe_clients_allowed():
        log.error("WHCDF: denied - local pipe client authentication is not configured")
        return None, "client-auth-not-configured"

    key = _get_mutual_auth_key()
    if key is None:
        return None, "mutual-auth-key-not-configured"

    authorized, reason = FaceState.is_authorized()
    if not authorized:
        log.warning("WHCDF: denied - %s", reason)
        return None, reason

    return key, None


def _serve_one_connection_sync(handle=None, *, close_on_exit: bool = True) -> None:
    """Block until one client connects, verify PID/SID, handle HMAC exchange, disconnect."""
    owns_handle = handle is None
    if owns_handle:
        handle = _create_whcdf_pipe_handle(PIPE_NAME)
    try:
        try:
            win32pipe.ConnectNamedPipe(handle, None)
        except pywintypes.error as exc:
            winerr = getattr(exc, "winerror", None)
            if winerr == _ERROR_PIPE_CONNECTED:
                pass
            elif winerr == _ERROR_NO_DATA:
                return
            else:
                raise

        try:
            client_pid = int(win32pipe.GetNamedPipeClientProcessId(handle))
        except (TypeError, ValueError, pywintypes.error):
            log.warning("WHCDF: rejected client with unknown PID")
            _reply(handle, "HMAC_DENIED\nclient-pid-unknown")
            return

        if not _is_allowed_whcdf_client(client_pid):
            log.warning("WHCDF: rejected unauthorized client PID %d", client_pid)
            _reply(handle, "HMAC_DENIED\nunauthorized-client")
            return

        # Read all lines (up to 4096 bytes covers 4 lines of hex easily)
        _hr, raw = win32file.ReadFile(handle, 4096)
        lines = raw.decode("utf-8").strip().splitlines()

        if len(lines) < 4 or lines[0] != "WHCDF_HMAC_REQUEST":
            _reply(handle, f"HMAC_DENIED\nbad-protocol (got {len(lines)} lines, header={lines[0] if lines else 'empty'})")
            return

        service_nonce_hex = lines[1].strip()
        device_nonce_hex  = lines[2].strip()
        session_nonce_hex = lines[3].strip()

        key, denial_reason = _authorize_hmac_request()
        if denial_reason:
            _reply(handle, f"HMAC_DENIED\n{denial_reason}")
            return
        assert key is not None

        # Compute HMAC-SHA256(MutualAuthKey, serviceNonce || deviceNonce || sessionNonce)
        msg, nonce_error = _build_nonce_message(service_nonce_hex, device_nonce_hex, session_nonce_hex)
        if nonce_error:
            log.error("WHCDF: nonce rejected — %s", nonce_error)
            _reply(handle, f"HMAC_DENIED\n{nonce_error}")
            return
        assert msg is not None

        mac = hmac.new(key, msg, hashlib.sha256).hexdigest()
        log.info("WHCDF: authorized — sending HMAC")
        _reply(handle, f"HMAC_OK\n{mac}")

    except pywintypes.error as e:
        winerr = getattr(e, "winerror", None)
        if winerr in (109, 232):  # ERROR_BROKEN_PIPE / ERROR_NO_DATA (premature client disconnect)
            log.debug("WHCDF client disconnected before exchange: %s", e)
            return
        log.error("WHCDF pipe error: %s", e)
        if not close_on_exit:
            raise
    finally:
        try:
            win32file.FlushFileBuffers(handle)
        except pywintypes.error:
            pass
        try:
            win32pipe.DisconnectNamedPipe(handle)
        except pywintypes.error:
            pass
        if owns_handle and close_on_exit:
            try:
                win32file.CloseHandle(handle)
            except pywintypes.error:
                pass


def _build_nonce_message(*nonce_hexes: str):
    """Concatenate the three hex nonces into the HMAC input.

    Returns ``(message, None)`` on success or ``(None, reason)`` when a nonce is
    malformed or empty. An empty nonce would let a caller obtain a MAC over a
    predictable, attacker-controlled message, so it is refused outright.
    """
    parts = []
    for name, value in zip(("service", "device", "session"), nonce_hexes):
        try:
            raw = bytes.fromhex(value)
        except ValueError as exc:
            return None, f"nonce-parse-error: {exc}"
        if not raw:
            return None, f"empty-nonce: {name}"
        parts.append(raw)
    return b"".join(parts), None


def _reply(handle, text: str) -> None:
    win32file.WriteFile(handle, (text + "\n").encode("utf-8"))


# ---------------------------------------------------------------------------
# Async server — runs pipe loop in a thread pool so it doesn't block the loop
# ---------------------------------------------------------------------------

async def run_companion_ipc_server(stop_event: Optional[asyncio.Event] = None) -> None:
    """
    Run the WHCDF pipe server until stop_event is set (or forever).
    Call this as an asyncio task from the daemon's main loop.
    """
    log.info("WHCDF companion IPC server starting on %s", PIPE_NAME)
    loop = asyncio.get_running_loop()
    handle = None
    try:
        while stop_event is None or not stop_event.is_set():
            try:
                if handle is None:
                    handle = _create_whcdf_pipe_handle(PIPE_NAME)
                await loop.run_in_executor(None, lambda h=handle: _serve_one_connection_sync(h, close_on_exit=False))
            except pywintypes.error as exc:
                log.warning("WHCDF pipe error; recreating handle: %s", exc)
                _close_pipe_handle(handle)
                handle = None
                await asyncio.sleep(0.2)
            except Exception:
                log.exception("WHCDF: unexpected error in connection handler")
                _close_pipe_handle(handle)
                handle = None
                await asyncio.sleep(0.5)
    finally:
        _close_pipe_handle(handle)

    log.info("WHCDF companion IPC server stopped")


def start_companion_ipc_thread(stop_event: threading.Event) -> threading.Thread:
    """
    Convenience: start the IPC server in a background thread (non-async contexts).
    The daemon's main.py can use this if it's not async-first.
    """
    def _loop():
        handle = None
        try:
            while not stop_event.is_set():
                try:
                    if handle is None:
                        handle = _create_whcdf_pipe_handle(PIPE_NAME)
                    _serve_one_connection_sync(handle, close_on_exit=False)
                except pywintypes.error as exc:
                    if not stop_event.is_set():
                        log.warning("WHCDF thread pipe error; recreating handle: %s", exc)
                    _close_pipe_handle(handle)
                    handle = None
                    time.sleep(0.2)
                except Exception:
                    log.exception("WHCDF thread: connection handler error")
                    _close_pipe_handle(handle)
                    handle = None
                    time.sleep(0.5)
        finally:
            _close_pipe_handle(handle)
        log.info("WHCDF companion IPC thread exited")

    t = threading.Thread(target=_loop, name="whcdf-ipc", daemon=True)
    t.start()
    return t


def stop_companion_ipc(pipe_name: str = PIPE_NAME) -> None:
    """Wake up ConnectNamedPipe on the companion thread by opening a connection."""
    try:
        handle = win32file.CreateFile(
            pipe_name,
            win32file.GENERIC_WRITE,
            0,
            None,
            win32file.OPEN_EXISTING,
            0,
            None,
        )
        win32file.CloseHandle(handle)
    except pywintypes.error:
        pass

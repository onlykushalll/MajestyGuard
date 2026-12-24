r"""
main.py — MajestyGuard Dynamic Island UI entry point.

Reads state JSON from \\.\pipe\\MajestyGuard_UI and drives IslandWidget.
Run AFTER the daemon is started (daemon creates the pipe).

Usage:
    python ui/main.py
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import json
import logging
import os
import queue
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from PyQt6.QtCore import Qt, QTimer, QObject, QSettings, pyqtSignal
from PyQt6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parent))
if not getattr(sys, "frozen", False):
    sys.path.insert(1, str(Path(__file__).resolve().parents[1]))
from island import IslandWidget
from parent_watch import (
    OrphanGuard,
    configured_daemon_create_time,
    configured_daemon_pid,
    quit_flag_path,
    quit_requested,
)
from soft_lock import SoftLockOverlay
from daemon.session_monitor import windows_session_locked
from states import STATES, get_state, COMMAND_PIPE_NAME, PIPE_NAME
from verification_feedback import show_verification_feedback

log = logging.getLogger("MajestyGuard.UI")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)

# ── Win32 Pipe & Server Identity Prototypes ───────────────────────────────────

_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_SECURITY_SQOS_PRESENT = 0x00100000
_SECURITY_IDENTIFICATION = 0x00010000
_PIPE_CLIENT_FLAGS = _SECURITY_SQOS_PRESENT | _SECURITY_IDENTIFICATION
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TOKEN_QUERY = 0x0008
_TOKEN_USER_CLASS = 1
_OPEN_EXISTING = 3
_FILE_WRITE_DATA = 0x00000002


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]


class _TOKEN_USER(ctypes.Structure):
    _fields_ = [("User", _SID_AND_ATTRIBUTES)]


def _is_invalid_handle(handle) -> bool:
    return handle in (None, 0, -1, _INVALID_HANDLE_VALUE)


def _bind_kernel32_pipe_api(k32) -> None:
    specs = {
        "WaitNamedPipeW": ([wintypes.LPCWSTR, wintypes.DWORD], wintypes.BOOL),
        "CreateFileW": (
            [
                wintypes.LPCWSTR,
                wintypes.DWORD,
                wintypes.DWORD,
                ctypes.c_void_p,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.HANDLE,
            ],
            wintypes.HANDLE,
        ),
        "ReadFile": (
            [
                wintypes.HANDLE,
                ctypes.c_void_p,
                wintypes.DWORD,
                ctypes.POINTER(wintypes.DWORD),
                ctypes.c_void_p,
            ],
            wintypes.BOOL,
        ),
        "WriteFile": (
            [
                wintypes.HANDLE,
                ctypes.c_void_p,
                wintypes.DWORD,
                ctypes.POINTER(wintypes.DWORD),
                ctypes.c_void_p,
            ],
            wintypes.BOOL,
        ),
        "FlushFileBuffers": ([wintypes.HANDLE], wintypes.BOOL),
        "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
        "CancelIoEx": ([wintypes.HANDLE, ctypes.c_void_p], wintypes.BOOL),
        "GetNamedPipeServerProcessId": (
            [wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG)],
            wintypes.BOOL,
        ),
        "OpenProcess": ([wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
        "GetCurrentProcess": ([], wintypes.HANDLE),
    }
    for name, (argtypes, restype) in specs.items():
        fn = getattr(k32, name, None)
        if fn is None:
            continue
        try:
            fn.argtypes = argtypes
            fn.restype = restype
        except AttributeError:
            pass


def _bind_advapi32_api(advapi32) -> None:
    specs = {
        "OpenProcessToken": (
            [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)],
            wintypes.BOOL,
        ),
        "GetTokenInformation": (
            [
                wintypes.HANDLE,
                ctypes.c_int,
                ctypes.c_void_p,
                wintypes.DWORD,
                ctypes.POINTER(wintypes.DWORD),
            ],
            wintypes.BOOL,
        ),
        "IsValidSid": ([ctypes.c_void_p], wintypes.BOOL),
        "GetLengthSid": ([ctypes.c_void_p], wintypes.DWORD),
    }
    for name, (argtypes, restype) in specs.items():
        fn = getattr(advapi32, name, None)
        if fn is None:
            continue
        try:
            fn.argtypes = argtypes
            fn.restype = restype
        except AttributeError:
            pass


def _process_user_sid_bytes(proc_handle, k32, advapi32) -> Optional[bytes]:
    tok = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(proc_handle, _TOKEN_QUERY, ctypes.byref(tok)):
        return None
    try:
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(tok, _TOKEN_USER_CLASS, None, 0, ctypes.byref(needed))
        if needed.value <= 0:
            return None
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(
            tok, _TOKEN_USER_CLASS, buf, needed.value, ctypes.byref(needed)
        ):
            return None
        token_user = ctypes.cast(buf, ctypes.POINTER(_TOKEN_USER)).contents
        sid_ptr = token_user.User.Sid
        if not sid_ptr or not advapi32.IsValidSid(sid_ptr):
            return None
        sid_len = int(advapi32.GetLengthSid(sid_ptr))
        if sid_len <= 0:
            return None
        return ctypes.string_at(sid_ptr, sid_len)
    finally:
        k32.CloseHandle(tok)


def _verify_pipe_server(
    handle,
    expected_pid: Optional[int] = None,
    *,
    k32=None,
    advapi32=None,
) -> bool:
    """Verify the connected named-pipe server PID and user SID before trusting I/O."""
    if _is_invalid_handle(handle):
        return False
    try:
        if k32 is None:
            k32 = ctypes.windll.kernel32
        if advapi32 is None:
            advapi32 = ctypes.windll.advapi32
        _bind_kernel32_pipe_api(k32)
        _bind_advapi32_api(advapi32)

        server_pid = wintypes.ULONG(0)
        if not k32.GetNamedPipeServerProcessId(handle, ctypes.byref(server_pid)):
            log.warning("Rejecting pipe: GetNamedPipeServerProcessId failed")
            return False
        pid = int(server_pid.value)
        if pid <= 0:
            log.warning("Rejecting pipe: invalid server PID %d", pid)
            return False
        if expected_pid is not None and pid != int(expected_pid):
            log.warning("Rejecting pipe: server PID %d != expected daemon PID %d", pid, expected_pid)
            return False

        current_sid = _process_user_sid_bytes(k32.GetCurrentProcess(), k32, advapi32)
        if not current_sid:
            log.warning("Rejecting pipe: unable to query current user SID")
            return False

        server_proc = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if _is_invalid_handle(server_proc):
            log.warning("Rejecting pipe: unable to open server PID %d", pid)
            return False
        try:
            server_sid = _process_user_sid_bytes(server_proc, k32, advapi32)
        finally:
            k32.CloseHandle(server_proc)

        if not server_sid or server_sid != current_sid:
            log.warning("Rejecting pipe: server PID %d SID mismatch", pid)
            return False
        return True
    except Exception:
        log.warning("Rejecting pipe: server identity verification raised", exc_info=True)
        return False


# ── IPC bridge ────────────────────────────────────────────────────────────────

class StateSignal(QObject):
    state_changed = pyqtSignal(object)


class _ShutdownBridge(QObject):
    requested = pyqtSignal()


class PipeReader(threading.Thread):
    """
    Background thread: polls MajestyGuard_UI named pipe.
    Each connection delivers newline-terminated JSON states.
    Emits via StateSignal → Qt main thread (thread-safe).
    """

    def __init__(
        self,
        signal_obj: StateSignal,
        stop_event: threading.Event,
        *,
        expected_server_pid: Optional[int] = None,
        server_verifier: Optional[Callable[[object, Optional[int]], bool]] = None,
    ):
        super().__init__(name="mg-ui-pipe", daemon=True)
        self._sig = signal_obj
        # NOT ``_stop``: that name belongs to threading.Thread internals and
        # shadowing it breaks Thread.join().
        self._stop_event = stop_event
        self._state_lock = threading.Lock()
        self._last_state_dict: dict = {}
        self._restore_snapshot = False
        self._last_seq: Optional[int] = None
        self._last_generation: Optional[int] = None
        self._pending = b""
        self._discard_line = False
        self._expected_server_pid = (
            configured_daemon_pid() if expected_server_pid is None else expected_server_pid
        )
        self._verify_server = server_verifier or _verify_pipe_server

    def invalidate_state_cache(self) -> None:
        """Clear last-state dedup so a daemon re-emit after optimistic UI state is not dropped."""
        with self._state_lock:
            self._restore_snapshot = True

    def reset_stream(self) -> None:
        with self._state_lock:
            self._pending = b""
            self._discard_line = False
            self._restore_snapshot = True
            # A new connection to the same owned daemon is not a new session.
            if not self._expected_server_pid:
                self._last_state_dict = {}
                self._last_seq = None
                self._last_generation = None

    def is_current(self, state) -> bool:
        # A Qt signal may have queued before the newer transition arrived.
        with self._state_lock:
            return state.generation == self._last_generation

    def run(self) -> None:
        GENERIC_READ = 0x80000000
        k32 = ctypes.windll.kernel32
        _bind_kernel32_pipe_api(k32)

        log.info("Pipe reader started — connecting to %s", PIPE_NAME)

        while not self._stop_event.is_set():
            # Wait up to 2s for pipe to become available
            available = k32.WaitNamedPipeW(PIPE_NAME, 2000)
            if not available:
                time.sleep(0.3)
                continue

            handle = k32.CreateFileW(
                PIPE_NAME,
                GENERIC_READ,
                0,
                None,
                _OPEN_EXISTING,
                _PIPE_CLIENT_FLAGS,
                None,
            )
            if _is_invalid_handle(handle):
                time.sleep(0.3)
                continue

            if not self._verify_server(handle, self._expected_server_pid):
                k32.CloseHandle(handle)
                time.sleep(0.3)
                continue

            self.reset_stream()
            try:
                while not self._stop_event.is_set():
                    buf = ctypes.create_string_buffer(4096)
                    bytes_read = wintypes.DWORD(0)
                    ok = k32.ReadFile(
                        handle,
                        buf,
                        ctypes.sizeof(buf) - 1,
                        ctypes.byref(bytes_read),
                        None,
                    )
                    if not ok or bytes_read.value == 0:
                        break  # Server disconnected or pipe closed
                    self.feed(buf.raw[:bytes_read.value])
            except Exception as e:
                log.debug("Pipe connection error: %s", e)
            finally:
                k32.CloseHandle(handle)

    def feed(self, chunk: bytes) -> None:
        """Accept raw pipe bytes; emit one state per complete newline-
        terminated line. A line split across two reads (or a UTF-8 character
        split at a read boundary) is held until its remainder arrives."""
        if self._discard_line:
            _, separator, chunk = chunk.partition(b"\n")
            if not separator:
                return
            self._discard_line = False
        *lines, self._pending = (self._pending + chunk).split(b"\n")
        if len(self._pending) > 65536:
            self._pending = b""
            self._discard_line = True
        for line in lines:
            if len(line) > 65536:
                continue
            text = line.decode("utf-8", errors="replace").strip()
            if text:
                self._parse_and_emit(text)

    def _parse_and_emit(self, raw: str) -> None:
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                log.warning("Ignoring non-object state payload: %r", raw[:80])
                return

            has_seq = "seq" in data and data["seq"] is not None
            has_gen = "generation" in data and data["generation"] is not None
            seq = data.get("seq")
            gen = data.get("generation")
            if has_seq and (type(seq) is not int or seq < 0):
                log.warning("Ignoring state payload with non-integer seq: %r", raw[:80])
                return
            if has_gen and (type(gen) is not int or gen < 0):
                log.warning("Ignoring state payload with non-integer generation: %r", raw[:80])
                return

            # Only a usable update can advance the stream. Unknown names must
            # not be converted to the local placeholder state by get_state().
            name = data.get("state")
            detail = data.get("detail", "")
            if not isinstance(name, str) or name not in STATES or not isinstance(detail, str):
                log.warning("Ignoring update with invalid state or detail")
                return
            state = get_state(
                name, data.get("confidence"), data.get("liveness"),
                data.get("progress"), data.get("quality"), data.get("face_position"), detail,
            )
            state.generation = gen
            with self._state_lock:
                if self._last_generation is not None and not has_gen:
                    return
                if self._last_seq is not None and not has_seq:
                    return
                if has_gen:
                    if self._last_generation is not None and gen < self._last_generation:
                        return
                    if self._last_generation is None or gen > self._last_generation:
                        self._last_generation = gen
                        self._last_seq = None
                        self._last_state_dict = {}

                if has_seq:
                    if self._last_seq is not None and seq < self._last_seq:
                        return
                    # Repaint an identical locked snapshot once, without
                    # accepting changed data at the same sequence number.
                    if seq == self._last_seq and not (
                        self._restore_snapshot and data == self._last_state_dict
                        and name in ("locked_passive", "soft_locked", "social_lock", "verify_failed")
                    ):
                        return
                    self._last_seq = seq
                    self._last_state_dict = data
                else:
                    if not self._restore_snapshot and data == self._last_state_dict:
                        return
                    self._last_state_dict = data
                self._restore_snapshot = False

            self._sig.state_changed.emit(state)
            log.debug("State: %s", data.get("state"))
        except json.JSONDecodeError as e:
            log.warning("Bad JSON from pipe: %r — %s", raw[:80], e)
        except (TypeError, ValueError, OverflowError, RecursionError) as e:
            # e.g. a non-numeric metric: drop this one update, keep the pipe.
            log.warning("Unusable state payload %r — %s", raw[:80], e)


# ── Main ──────────────────────────────────────────────────────────────────────


class _QueuedCommand:
    def __init__(self, payload: str, timeout: float) -> None:
        self.payload = payload
        self.deadline = time.monotonic() + timeout
        self.done = threading.Event()
        self.cancelled = threading.Event()
        self.ok = False
        self.handle_lock = threading.Lock()
        self.active_handle: Optional[int] = None

    def expired(self) -> bool:
        return self.cancelled.is_set() or time.monotonic() >= self.deadline


class CommandWriter:
    """Cancellable queued UI-to-daemon command sender."""

    def __init__(
        self,
        *,
        expected_server_pid: Optional[int] = None,
        server_verifier: Optional[Callable[[object, Optional[int]], bool]] = None,
        write_timeout: float = 0.4,
    ):
        self._last_verify_at = 0.0
        self._verify_lock = threading.Lock()
        self._expected_server_pid = (
            configured_daemon_pid() if expected_server_pid is None else expected_server_pid
        )
        self._verify_server = server_verifier or _verify_pipe_server
        self._write_timeout = max(0.05, float(write_timeout))
        self._queue: queue.Queue[Optional[_QueuedCommand]] = queue.Queue(maxsize=16)
        self._stop_event = threading.Event()
        self._worker_lock = threading.Lock()
        self._worker: Optional[threading.Thread] = None
        self._active_lock = threading.Lock()
        self._active_item: Optional[_QueuedCommand] = None

    def _ensure_worker(self) -> None:
        with self._worker_lock:
            if self._stop_event.is_set():
                return
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(
                    target=self._worker_loop, name="mg-cmd-writer", daemon=True
                )
                self._worker.start()

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                item = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None:
                break
            if self._stop_event.is_set() or item.expired():
                item.ok = False
                item.done.set()
                continue
            with self._active_lock:
                self._active_item = item
            try:
                item.ok = bool(self._sync_write_command(item.payload, item=item))
            except Exception:
                log.debug("Command pipe write raised", exc_info=True)
                item.ok = False
            finally:
                with self._active_lock:
                    if self._active_item is item:
                        self._active_item = None
                item.done.set()

    def _cancel_item(self, item: _QueuedCommand) -> None:
        item.cancelled.set()
        with item.handle_lock:
            handle = item.active_handle
            if not _is_invalid_handle(handle):
                try:
                    k32 = ctypes.windll.kernel32
                    _bind_kernel32_pipe_api(k32)
                    k32.CancelIoEx(handle, None)
                except Exception:
                    pass

    def cancel_pending(self) -> None:
        """Cancel any queued or in-flight command writes."""
        with self._active_lock:
            active = self._active_item
        if active is not None:
            self._cancel_item(active)
        while True:
            try:
                queued = self._queue.get_nowait()
            except queue.Empty:
                break
            if queued is not None:
                queued.cancelled.set()
                queued.ok = False
                queued.done.set()

    def close(self) -> None:
        self._stop_event.set()
        self.cancel_pending()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        with self._worker_lock:
            worker = self._worker
        if worker is not None and worker.is_alive():
            worker.join(timeout=0.5)

    def verify_requested(self, source: str) -> bool:
        with self._verify_lock:
            now = time.monotonic()
            if now - self._last_verify_at < 0.35:
                return False
            ok = self._write_command("verify_requested", source)
            if ok:
                self._last_verify_at = time.monotonic()
            return ok

    def emergency_lock(self, source: str = "ui") -> bool:
        return self._write_command("emergency_lock", source)

    def windows_lock_used(self, source: str = "ui") -> bool:
        return self._write_command("windows_lock_used", source)

    def _write_command(self, command: str, source: str) -> bool:
        """Queue a command write onto the dedicated pipe worker and wait briefly
        for completion. Timed-out or superseded writes are cancelled so stale
        commands cannot fire later after state transitions."""
        item = self.enqueue(command, source)
        if item is None:
            return False
        if not item.done.wait(timeout=self._write_timeout):
            self._cancel_item(item)
            return False
        return not item.cancelled.is_set() and bool(item.ok)

    def enqueue(self, command: str, source: str) -> Optional[_QueuedCommand]:
        if self._stop_event.is_set():
            return None
        if command in ("windows_lock_used", "emergency_lock"):
            self.cancel_pending()
        self._ensure_worker()
        payload = json.dumps({"cmd": command, "source": source}, separators=(",", ":")) + "\n"
        item = _QueuedCommand(payload, self._write_timeout)
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            log.warning("Command writer queue full; dropping command")
            return None
        return item

    def _sync_write_command(self, payload: str, item: Optional[_QueuedCommand] = None) -> bool:
        if item is not None and item.expired():
            return False
        k32 = ctypes.windll.kernel32
        _bind_kernel32_pipe_api(k32)

        k32.WaitNamedPipeW(COMMAND_PIPE_NAME, 250)
        if item is not None and item.expired():
            return False

        handle = k32.CreateFileW(
            COMMAND_PIPE_NAME,
            _FILE_WRITE_DATA,
            0,
            None,
            _OPEN_EXISTING,
            _PIPE_CLIENT_FLAGS,
            None,
        )
        if _is_invalid_handle(handle):
            log.debug("Command pipe unavailable")
            return False
        try:
            if not self._verify_server(handle, self._expected_server_pid):
                return False
            if item is not None and item.expired():
                return False
            if item is not None:
                with item.handle_lock:
                    item.active_handle = handle
                    if item.expired():
                        item.active_handle = None
                        return False
            data = payload.encode("utf-8")
            written = wintypes.DWORD(0)
            ok = k32.WriteFile(
                handle,
                ctypes.create_string_buffer(data),
                len(data),
                ctypes.byref(written),
                None,
            )
            if not ok:
                log.debug("Command pipe write failed")
            return bool(ok) and int(written.value) == len(data)
        finally:
            if item is not None:
                with item.handle_lock:
                    item.active_handle = None
            k32.CloseHandle(handle)


class _OverlayCommands:
    """One UI request at a time. Only the pipe worker may wait on Windows."""

    def __init__(self, writer, delivered):
        self._writer = writer
        self._delivered = delivered
        self._pending = None
        self._command = ""
        self._retry_at = 0.
        self._origin = None
        self._timer = QTimer()
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._poll)

    def observe(self, state):
        # Coalesce identical heartbeats, but never show an acknowledgement
        # over a newer verification result, handoff or independent lock.
        identity = (state.name, state.multiple_faces, state.windows_handoff_pending)
        if self._pending is not None and self._command == "verify_requested" and self._origin != identity:
            self.cancel()
        self._origin = identity

    def verify(self, source):
        if self._pending is not None or time.monotonic() < self._retry_at:
            return False
        return self._begin("verify_requested", source)

    def windows_lock_used(self):
        self.cancel()
        self._begin("windows_lock_used", "ui")

    def _begin(self, command, source):
        self._pending = self._writer.enqueue(command, source)
        if self._pending is None:
            return False
        self._command = command
        self._timer.start()
        return True

    def _poll(self):
        item = self._pending
        if item is None:
            return
        if not item.done.is_set() and not item.expired():
            return
        self._timer.stop()
        self._pending = None
        if item.expired() or not item.ok:
            self._writer._cancel_item(item)
            log.warning("Overlay request %s not confirmed; waiting for worker state", self._command)
        elif self._command == "verify_requested":
            self._retry_at = time.monotonic() + .35
            self._delivered()

    def cancel(self):
        self._timer.stop()
        if self._pending is not None:
            self._writer._cancel_item(self._pending)
            self._pending = None


def _make_signal_shutdown_handler(
    stop_event: threading.Event,
    schedule_shutdown: Callable[[], None],
) -> Callable[[int, object], None]:
    """Signal handler that only sets stop_event and schedules Qt teardown."""

    def _handler(_signum: int, _frame: object = None) -> None:
        stop_event.set()
        try:
            schedule_shutdown()
        except Exception:
            pass

    return _handler


def main() -> None:
    if os.name == "nt":
        import win32event
        # Keep the installer and supervisor aware of recovery after parent exit.
        _ui_lifetime = win32event.CreateMutex(None, False, r"Local\MajestyGuardUI")
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    command_writer = CommandWriter()
    disable_soft_lock_overlay = os.environ.get("MG_DISABLE_SOFT_LOCK_OVERLAY", "0") == "1"
    shield: Optional[SoftLockOverlay] = None
    widget: Optional[IslandWidget] = None

    sig = StateSignal()
    stop_event = threading.Event()
    reader = PipeReader(sig, stop_event)

    def _show_feedback():
        if widget is not None and (shield is None or shield.can_request_verification()):
            show_verification_feedback(shield, widget, pipe_reader=reader)

    commands = _OverlayCommands(command_writer, _show_feedback)

    def _request_verification(source: str) -> None:
        if widget is not None and (shield is None or shield.can_request_verification()):
            commands.verify(source)

    shield = None if disable_soft_lock_overlay else SoftLockOverlay(
        on_verify_requested=_request_verification,
        on_windows_lock_used=commands.windows_lock_used,
        signin_on_overlay=(os.environ.get("MG_SIGNIN_ON_OVERLAY") == "1" and app.platformName() == "windows"),
        guarded_overlay=(os.environ.get("MG_GUARDED_OVERLAY") == "1" and app.platformName() == "windows"),
    )
    prefs_dir = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    prefs = QSettings(str(prefs_dir / "MajestyGuard" / "appearance.ini"), QSettings.Format.IniFormat)
    def preferred_display():
        prefs.sync()
        return prefs.value("islandDisplay", "", type=str)

    widget = IslandWidget(
        on_verify_requested=_request_verification,
        on_overlay_dissolve=shield.dissolve if shield is not None else None,
        preferred_display=preferred_display,
    )
    if shield is not None:
        widget.setParent(shield, widget.windowFlags())
    # Do not map a blank native tool window before the first real IPC state.

    try:
        from soft_lock import recover_accessibility_after_crash, recover_gestures_after_crash
        recover_gestures_after_crash()
        recover_accessibility_after_crash()
    except Exception:
        pass

    shutdown_started = threading.Event()
    guard = OrphanGuard(configured_daemon_pid(), create_time=configured_daemon_create_time())

    def _shutdown() -> None:
        if shutdown_started.is_set():
            return
        shutdown_started.set()
        log.info("Shutting down UI")
        stop_event.set()
        commands.cancel()
        command_writer.close()
        try:
            from soft_lock import _uninstall_hooks
            _uninstall_hooks()
        except Exception:
            pass
        if shield is not None:
            shield._allow_close = True
            shield.close()
        app.quit()

    def _apply_state(state):
        if shutdown_started.is_set() or guard.owner_gone or not reader.is_current(state):
            return
        commands.observe(state)
        if state.name == "exit":
            log.info("Exit state received — shutting down UI cleanly")
            _shutdown()
            return
        # Finish synchronous shield setup before starting the island's clock.
        if shield is not None:
            shield.apply_state(state)
        widget.apply_state(state)
        if widget.isVisible():
            widget.raise_()

    sig.state_changed.connect(_apply_state)
    reader.start()
    log.info("MajestyGuard Dynamic Island running")

    shutdown_bridge = _ShutdownBridge()
    shutdown_bridge.requested.connect(_shutdown, Qt.ConnectionType.QueuedConnection)
    signal_handler = _make_signal_shutdown_handler(stop_event, shutdown_bridge.requested.emit)
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    # Exit when the daemon that launched this UI is gone (see parent_watch).
    orphan_timer = QTimer()
    orphan_timer.setInterval(1000)

    def _check_orphan() -> None:
        visible = bool(shield is not None and shield.isVisible())
        lost = guard.owner_gone
        locked = windows_session_locked() if lost and visible else None
        if guard.should_exit(visible, session_locked=locked):
            log.warning("Daemon %s is gone - UI exiting", guard.daemon_pid)
            _shutdown()
        elif visible and guard.owner_gone and not lost:
            log.warning("Worker exited while covered; switching to Windows recovery")
            commands.cancel()
            if shield.worker_exited():
                widget.hide()
            orphan_timer.setInterval(300)

    quit_path = quit_flag_path()

    def _check_quit_request() -> None:
        # Deliberate stop by the daemon (it is unlocking or exiting): shut down through the
        # normal path so the cursor and hooks are restored, unlike terminate().
        if quit_requested(quit_path, bool(shield is not None and shield.isVisible())):
            log.info("Daemon asked the UI to quit")
            _shutdown()

    if quit_path:
        quit_timer = QTimer()
        quit_timer.setInterval(250)
        quit_timer.timeout.connect(_check_quit_request)
        quit_timer.start()
    orphan_timer.timeout.connect(_check_orphan)
    if guard.daemon_pid is not None:
        orphan_timer.start()

    # Let Ctrl+C propagate through Qt event loop
    timer = QTimer()
    timer.start(250)
    timer.timeout.connect(lambda: None)

    sys.exit(app.exec())


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        # All UI modules have imported, but no window, IPC client or hooks exist.
        raise SystemExit(0)
    main()

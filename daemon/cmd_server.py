r"""
cmd_server.py - UI-to-daemon named pipe commands.

Pipe: \\.\pipe\MajestyGuard_CMD

The UI can request verification or emergency lock, but commands never
authorize access directly. The daemon still owns every security decision.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Callable, Optional

import pywintypes  # type: ignore
import win32file  # type: ignore
import win32pipe  # type: ignore
import win32security  # type: ignore
from winnt import FILE_WRITE_DATA

from pipe_security import (
    build_user_pipe_security_attributes,
    is_expected_pipe_client,
    verify_client_identity,
)

log = logging.getLogger(__name__)

CMD_PIPE_NAME = r"\\.\pipe\MajestyGuard_CMD"
_PIPE_REJECT_REMOTE_CLIENTS = getattr(win32pipe, "PIPE_REJECT_REMOTE_CLIENTS", 0x00000008)
_FILE_FLAG_FIRST_PIPE_INSTANCE = getattr(win32file, "FILE_FLAG_FIRST_PIPE_INSTANCE", 0x00080000)
_ERROR_PIPE_CONNECTED = 535
_ERROR_NO_DATA = 232
VALID_COMMANDS = frozenset({"verify_requested", "emergency_lock", "windows_lock_used"})


def cmd_payload(cmd: str, source: str = "") -> dict:
    """Build a command payload for the UI-to-daemon pipe."""
    return {"cmd": cmd, "source": source}


def parse_cmd(raw: str) -> tuple[str, str] | None:
    """Parse a newline-delimited command message."""
    try:
        payload = json.loads(raw.strip())
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    cmd = payload.get("cmd")
    source = payload.get("source", "")
    if not isinstance(cmd, str) or cmd not in VALID_COMMANDS:
        return None
    if not isinstance(source, str):
        source = ""
    return cmd, "".join(ch for ch in source if ch.isprintable())[:80]


def _build_sa() -> win32security.SECURITY_ATTRIBUTES:
    # FILE_WRITE_DATA | FILE_READ_ATTRIBUTES | SYNCHRONIZE, without FILE_APPEND_DATA.
    return build_user_pipe_security_attributes("0x00100082")


class CMDServer:
    """Daemon-side named pipe server for local UI commands."""

    def __init__(
        self,
        on_command,
        pipe_name: str = CMD_PIPE_NAME,
        *,
        expected_client_pid: Optional[Callable[[], Optional[int]]] = None,
    ):
        self.pipe_name = pipe_name
        self._on_command = on_command
        self._expected_client_pid = expected_client_pid
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _is_expected_client(self, client_pid: int) -> bool:
        return is_expected_pipe_client(
            client_pid,
            self._expected_client_pid,
            self._client_pid_is_stable,
            label="CMDServer",
        )

    @staticmethod
    def _client_pid_is_stable(client_pid: int) -> bool:
        """Verify the client user SID and reject a process change during that check."""
        return verify_client_identity(client_pid, label="CMDServer")

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        sa = _build_sa()
        self._thread = threading.Thread(target=self._loop, args=(sa,), name="mg-cmd-ipc", daemon=True)
        self._thread.start()
        log.info("CMDServer started on %s", self.pipe_name)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is None or not self._thread.is_alive():
            return
        try:
            handle = win32file.CreateFile(
                self.pipe_name,
                FILE_WRITE_DATA,
                0,
                None,
                win32file.OPEN_EXISTING,
                0,
                None,
            )
            win32file.CloseHandle(handle)
        except pywintypes.error:
            pass
        if self._thread:
            self._thread.join(timeout=3.0)
        log.info("CMDServer stopped")

    def _create_pipe(self, sa: win32security.SECURITY_ATTRIBUTES):
        return win32pipe.CreateNamedPipe(
            self.pipe_name,
            win32pipe.PIPE_ACCESS_INBOUND | _FILE_FLAG_FIRST_PIPE_INSTANCE,
            win32pipe.PIPE_TYPE_MESSAGE
            | win32pipe.PIPE_READMODE_MESSAGE
            | win32pipe.PIPE_WAIT
            | _PIPE_REJECT_REMOTE_CLIENTS,
            1,
            4096,
            4096,
            0,
            sa,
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
                log.error("CMDServer cannot start without user-bound pipe security; failing closed")
                return

        handle = None
        retry_delay = .2
        try:
            while not self._stop.is_set():
                try:
                    if handle is None:
                        handle = self._create_pipe(sa)
                        retry_delay = .2
                    if self._stop.is_set():
                        break
                    try:
                        win32pipe.ConnectNamedPipe(handle, None)
                    except pywintypes.error as exc:
                        # A fast writer can connect, write and close before ConnectNamedPipe.
                        # ERROR_NO_DATA can still have a buffered message and a valid peer PID.
                        if exc.winerror not in (_ERROR_PIPE_CONNECTED, _ERROR_NO_DATA):
                            raise
                    if self._stop.is_set():
                        break
                    try:
                        client_pid = int(win32pipe.GetNamedPipeClientProcessId(handle))
                    except (TypeError, ValueError, pywintypes.error):
                        log.warning("CMDServer rejected client with unknown PID")
                        continue
                    if not self._is_expected_client(client_pid):
                        log.warning("CMDServer rejected unowned client PID %d", client_pid)
                        continue
                    try:
                        # The UI verifies the server before writing. Give it a bounded
                        # window on a busy machine, not a single fixed 50 ms sample.
                        deadline = time.monotonic() + 0.25
                        while True:
                            _flags, avail, _message = win32pipe.PeekNamedPipe(handle, 0)
                            if avail or time.monotonic() >= deadline or self._stop.wait(0.01):
                                break
                        if self._stop.is_set():
                            break
                        if not avail:
                            log.warning("CMDServer client PID %d connected without sending data", client_pid)
                            continue
                    except pywintypes.error:
                        continue
                    hr, raw = win32file.ReadFile(handle, 4096)
                    if hr or self._stop.is_set():
                        continue

                    parsed = parse_cmd(raw.decode("utf-8", errors="replace"))
                    if parsed is None:
                        log.warning("CMDServer ignored invalid command")
                        continue
                    self._on_command(*parsed)
                except pywintypes.error as exc:
                    if not self._stop.is_set():
                        log.warning("CMDServer pipe error: %s", exc)
                        self._close_handle(handle)
                        handle = None
                        self._stop.wait(retry_delay)
                        retry_delay = min(5., retry_delay * 2)
                except Exception:
                    log.exception("CMDServer unexpected error")
                    self._close_handle(handle)
                    handle = None
                    self._stop.wait(retry_delay)
                    retry_delay = min(5., retry_delay * 2)
                finally:
                    if handle is not None:
                        try:
                            win32pipe.DisconnectNamedPipe(handle)
                        except pywintypes.error:
                            pass
        finally:
            self._close_handle(handle)

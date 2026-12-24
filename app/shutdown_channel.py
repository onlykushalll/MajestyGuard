"""One bounded local request/response per connection. The marker is not authority."""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
from collections import OrderedDict


log = logging.getLogger(__name__)
_MAX = 256
_RIGHTS = 0x00100083  # read data, write data, read attributes, synchronize; not create instance
_FIRST = 0x00080000
_LOCAL_ONLY = 0x00000008
_NONCE = re.compile(r"[0-9a-f]{32}")
_SHUTDOWN_ACTIONS = {"pause", "stop", "quit"}
_ACTIONS = _SHUTDOWN_ACTIONS | {"lock_now"}
_RESULTS = {"accepted", "lock_queued", "starting", "probe_active", "locked", "windows_lock_pending",
            "state_pending", "state_unknown"}


def _pipe(pid):
    return rf"\\.\pipe\MajestyGuard_Control_{pid}"


def _decode(raw):
    if len(raw) > _MAX or not raw.endswith(b"\n") or raw.count(b"\n") != 1:
        return {}
    try:
        value = json.loads(raw.decode("ascii"))
    except (ValueError, UnicodeError):
        return {}
    return value if isinstance(value, dict) else {}


def parse_request(raw):
    fields = _decode(raw)
    action, nonce = fields.get("action"), fields.get("nonce")
    if (fields.keys() == {"action", "nonce"} and isinstance(action, str) and action in _ACTIONS
            and isinstance(nonce, str) and _NONCE.fullmatch(nonce)):
        return action, nonce


def parse_reply(raw, nonce):
    fields = _decode(raw)
    result = fields.get("result")
    if (fields.keys() == {"result", "nonce"} and fields.get("nonce") == nonce
            and isinstance(result, str) and result in _RESULTS):
        return result


def _encode(**fields):
    return json.dumps(fields, separators=(",", ":")).encode("ascii") + b"\n"


def _receive(file_api, pipe_api, handle, deadline, stop=None):
    data = bytearray()
    while time.monotonic() < deadline and not (stop and stop.is_set()):
        _, available, _ = pipe_api.PeekNamedPipe(handle, 0)
        if available:
            if len(data) + available > _MAX:
                return b""
            status, raw = file_api.ReadFile(handle, available)
            if status or not raw:
                return b""
            data.extend(raw)
            if b"\n" in data:
                return bytes(data)
        else:
            time.sleep(0.015)
    return b""


def request_shutdown(pid, action, *, timeout=10.0, is_alive=None):
    if action not in _SHUTDOWN_ACTIONS:
        return None
    return _request(pid, action, timeout=timeout, is_alive=is_alive)


def request_lock(pid, *, is_alive):
    return _request(pid, "lock_now", timeout=2., is_alive=is_alive) == "lock_queued"


def _request(pid, action, *, timeout, is_alive):
    import pywintypes
    import win32file
    import win32pipe

    if type(pid) is not int or pid <= 0 or action not in _ACTIONS:
        return None
    deadline = time.monotonic() + timeout
    path = _pipe(pid)
    while time.monotonic() < deadline:
        if is_alive is not None and not is_alive():
            return None
        try:
            # Don't allow the server to impersonate this client.
            handle = win32file.CreateFile(path, _RIGHTS, 0, None, win32file.OPEN_EXISTING,
                                          0x00110000, None)  # SQOS_PRESENT | SECURITY_IDENTIFICATION
        except pywintypes.error as exc:
            if getattr(exc, "winerror", None) not in (2, 231):
                return None
            time.sleep(max(0., min(.04, deadline - time.monotonic())))
            continue
        try:
            if (win32pipe.GetNamedPipeServerProcessId(handle) != pid
                    or (is_alive is not None and not is_alive())):
                return None
            nonce = uuid.uuid4().hex
            status, _ = win32file.WriteFile(handle, _encode(action=action, nonce=nonce))
            if status:
                return None
            result = parse_reply(_receive(win32file, win32pipe, handle, deadline), nonce)
            if result != "starting":
                return result
        except pywintypes.error:
            return None
        finally:
            win32file.CloseHandle(handle)
        # A launch may still be loading the models. Never retry a lock denial
        # or an ambiguous write: the daemon may already have committed.
        time.sleep(max(0., min(.15, deadline - time.monotonic())))
    return None


class ShutdownServer:
    def __init__(self, callback, verify_peer, security_attributes):
        self._callback = callback
        self._verify_peer = verify_peer
        self._security = security_attributes
        self._recent = OrderedDict()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, name="mg-control-ipc", daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=1.5)

    def _remember(self, nonce):
        if nonce in self._recent:
            return False
        self._recent[nonce] = None
        if len(self._recent) > 4096:
            self._recent.popitem(last=False)
        return True

    def _serve(self):
        import pywintypes
        import win32file
        import win32pipe

        try:
            handle = win32pipe.CreateNamedPipe(
                _pipe(os.getpid()), win32pipe.PIPE_ACCESS_DUPLEX | _FIRST,
                win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_NOWAIT | _LOCAL_ONLY,
                1, _MAX, _MAX, 0, self._security,
            )
        except pywintypes.error:
            log.exception("Could not start the shutdown request listener")
            return
        try:
            while not self._stop.is_set():
                try:
                    result = win32pipe.ConnectNamedPipe(handle, None)
                except pywintypes.error as exc:
                    result = getattr(exc, "winerror", None)
                if result == 536:  # listening
                    self._stop.wait(0.02)
                    continue
                if result not in (0, None, 535, 232):  # connected, already connected, or gone
                    log.warning("Shutdown listener stopped: pipe status %s", result)
                    return
                try:
                    if result == 232:
                        continue
                    pid = win32pipe.GetNamedPipeClientProcessId(handle)
                    if not self._verify_peer(pid):
                        continue
                    request = parse_request(_receive(win32file, win32pipe, handle, time.monotonic() + 1, self._stop))
                    if request is None or win32pipe.GetNamedPipeClientProcessId(handle) != pid:
                        continue
                    action, nonce = request
                    if not self._remember(nonce):
                        continue
                    answer = self._callback(action)
                    win32file.WriteFile(handle, _encode(result=answer, nonce=nonce))
                    # The client's close acknowledges receipt; disconnecting earlier discards the reply.
                    deadline = time.monotonic() + 1
                    while not self._stop.is_set() and time.monotonic() < deadline:
                        win32pipe.PeekNamedPipe(handle, 0)
                        time.sleep(0.015)
                except pywintypes.error:
                    pass
                except Exception:
                    log.exception("Control request failed")
                finally:
                    try:
                        win32pipe.DisconnectNamedPipe(handle)
                    except pywintypes.error:
                        pass
        finally:
            win32file.CloseHandle(handle)

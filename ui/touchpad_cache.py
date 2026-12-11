"""Refresh Explorer's Precision Touchpad assignments without blocking the overlay."""
from __future__ import annotations

import ctypes as C
import logging
from contextlib import contextmanager
from threading import Event, Lock, Thread
from time import monotonic
from uuid import UUID

log = logging.getLogger("MajestyGuard.UI")

# Private Explorer ABI: nvaccess/nvda discussion 19841. Never guess IDs on a new build.
SETTINGS = {"ThreeFingerTapEnabled": 15, "FourFingerTapEnabled": 16,
            "ThreeFingerSlideEnabled": 17, "FourFingerSlideEnabled": 18}


def supports_build(build):
    return build == 26200


def refresh_settings(shell, expected):
    errors = []
    for name, index in SETTINGS.items():
        try:
            shell.notify(index)
            effective = shell.read(index)
            # An absent DWORD is an OS-selected default, not zero.
            if expected[name] is not None and effective != expected[name]:
                errors.append(f"{name}: expected {expected[name]}, effective {effective}")
        except OSError as exc:
            errors.append(f"{name}: {exc}")
    if errors:
        raise OSError("; ".join(errors))


class RefreshQueue:
    """One worker, at most one queued transition. Never writes a gesture setting."""
    def __init__(self, refresh, retry_delays=(0.25, 1.0)):
        self._refresh = refresh
        self._retry_delays = tuple(retry_delays)
        self._lock = Lock()
        self._pending = None
        self._changed = Event()
        self._since = None
        self._unconfirmed = False
        self._idle = Event()
        self._idle.set()

    def submit(self, marker, expected):
        with self._lock:
            marker.touch()
            self._pending = (marker, dict(expected))
            self._changed.set()
            self._since = monotonic()
            self._unconfirmed = False
            if self._idle.is_set():
                self._idle.clear()
                try:
                    Thread(target=self._run, name="mg-touchpad-refresh", daemon=True).start()
                except RuntimeError:
                    self._unconfirmed = True
                    self._idle.set()
                    raise

    def wait(self, timeout):
        return self._idle.wait(timeout)

    @property
    def unconfirmed(self):
        with self._lock:
            return self._unconfirmed or (self._since is not None and monotonic() - self._since >= 2.)

    def _run(self):
        while True:
            with self._lock:
                marker, expected = self._pending
                self._pending = None
                self._changed.clear()
            succeeded = confirmed = False
            for attempt in range(len(self._retry_delays) + 1):
                try:
                    confirmed = self._refresh(expected) is not False
                    succeeded = True
                    break
                except Exception as exc:
                    if attempt == len(self._retry_delays):
                        log.warning("Effective touchpad settings not confirmed: %s", exc)
                        break
                    if self._changed.wait(self._retry_delays[attempt]):
                        break  # Unlock or a new lock superseded this request.
            with self._lock:
                if self._pending is None:
                    self._unconfirmed = not confirmed
                    self._since = None
                    if succeeded:
                        try:
                            marker.unlink(missing_ok=True)
                        except OSError:
                            log.warning("Touchpad refresh marker retained for startup")
                    self._idle.set()
                    return


def _guid(value):
    return (C.c_ubyte * 16).from_buffer_copy(UUID(value).bytes_le)


def _slot(ptr, index, result, *args):
    address = C.cast(ptr, C.POINTER(C.POINTER(C.c_void_p))).contents[index]
    return C.WINFUNCTYPE(result, C.c_void_p, *args)(address)


def _check(hr):
    if hr < 0:
        raise OSError(f"Explorer settings HRESULT 0x{hr & 0xffffffff:08x}")


class _Cache:
    def __init__(self, ptr):
        self._ptr = ptr

    def notify(self, index):
        _check(_slot(self._ptr, 3, C.c_int32, C.c_int)(self._ptr, index))

    def read(self, index):
        value = C.c_uint32()
        _check(_slot(self._ptr, 5, C.c_int32, C.c_int, C.POINTER(C.c_uint32))(
            self._ptr, index, C.byref(value)))
        return value.value


@contextmanager
def explorer_cache():
    import sys
    if sys.platform != "win32" or not supports_build(sys.getwindowsversion().build):
        raise OSError("Unsupported Explorer settings ABI")
    void = C.c_void_p
    out = C.POINTER(void)
    ole = C.WinDLL("ole32")
    ole.CoInitializeEx.argtypes = [void, C.c_uint32]
    ole.CoInitializeEx.restype = C.c_int32
    ole.CoUninitialize.argtypes = []
    ole.CoUninitialize.restype = None
    ole.CoCreateInstance.argtypes = [void, void, C.c_uint32, void, out]
    ole.CoCreateInstance.restype = C.c_int32
    provider, cache = void(), void()
    _check(ole.CoInitializeEx(None, 2))
    try:
        cls = _guid("c2f03a33-21f5-47fa-b4bb-156362a2f239")
        iid = _guid("6d5140c1-7436-11ce-8034-00aa006009fa")
        _check(ole.CoCreateInstance(C.byref(cls), None, 4, C.byref(iid), C.byref(provider)))
        service = _guid("53660488-8855-460b-a9ab-5cfc6b5012ca")
        iid = _guid("4214f6fa-eb36-4e2f-9ca2-23fdc1832df7")
        _check(_slot(provider, 3, C.c_int32, void, void, out)(
            provider, C.byref(service), C.byref(iid), C.byref(cache)))
        yield _Cache(cache)
    finally:
        for ptr in (cache, provider):
            if ptr:
                _slot(ptr, 2, C.c_uint32)(ptr)
        ole.CoUninitialize()

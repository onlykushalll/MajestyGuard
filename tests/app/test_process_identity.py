"""PID + creation-time identity: a recycled PID is not the daemon, and 'cannot tell' keeps protection."""
import ctypes
import os
import subprocess
import sys

import pytest

from app import process_identity as pi


def _probe(table):
    return lambda pid: table.get(pid)


def test_record_round_trip_and_legacy_format():
    assert pi.parse_record(pi.format_record(4242, 1234567)) == (4242, 1234567)
    assert pi.parse_record("4242") == (4242, None)          # legacy daemon.pid
    for junk in ("", "abc", "-4", "0:12", "12:zz"):
        pid, created = pi.parse_record(junk)
        assert pid <= 12 and (pid == 0 or created is None)
    assert pi.parse_record("abc") == (0, None)


def test_matching_creation_time_is_live():
    assert pi.classify(10, 555, probe=_probe({10: 555})) == pi.LIVE


def test_invalid_identity_record_does_not_become_a_legacy_or_recycled_pid():
    for text in ("42:", "42:bad", "42:-5", "42:0", "4294967296:55"):
        assert pi.parse_record(text) == (0, None)
    assert pi.classify(2**32, 55, probe=lambda _: 55) == pi.UNKNOWN
    assert not pi.terminate_if_same(2**32, 55, probe=lambda _: 55, kill=lambda _: True)


def test_only_missing_process_error_proves_absence_on_windows(monkeypatch):
    from types import SimpleNamespace
    api = SimpleNamespace(OpenProcess=lambda *_: 0, CloseHandle=lambda *_: 1)
    monkeypatch.setattr(ctypes, "windll", object(), raising=False)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: api, raising=False)
    for error, absent in ((5, False), (8, False), (0, False), (87, True)):
        monkeypatch.setattr(ctypes, "get_last_error", lambda: error, raising=False)
        assert pi._pid_absent(1234) is absent


def test_recycled_pid_is_stale_not_live():
    # same PID, but the process now running there started later than the recorded daemon
    assert pi.classify(10, 555, probe=_probe({10: 999})) == pi.STALE


@pytest.mark.skipif(os.name != "nt", reason="Checks Windows process object lifetime")
@pytest.mark.parametrize("code", [0, 1, 259])
def test_exited_process_with_a_held_handle_is_stale(code):
    # Block on our private pipe until the running identity has been observed.
    with subprocess.Popen(
        [sys.executable, "-I", "-S", "-c", f"import sys; sys.stdin.read(); sys.exit({code})"],
        stdin=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW,
    ) as child:
        created = pi.creation_time(child.pid)
        child.stdin.close()
        assert created and child.wait(timeout=5) == code
        assert pi.classify(child.pid, created) == pi.STALE


def test_process_wait_failure_is_not_proof_of_exit(monkeypatch):
    from types import SimpleNamespace
    closed = []
    api = SimpleNamespace(OpenProcess=lambda *_: 42, CloseHandle=lambda handle: closed.append(handle),
                          WaitForSingleObject=lambda handle, timeout: 0xffffffff)
    monkeypatch.setattr(ctypes, "windll", object(), raising=False)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: api, raising=False)
    assert not pi._pid_absent(1234)
    assert closed == [42]


def test_missing_process_is_stale_and_no_record_is_unknown(monkeypatch):
    monkeypatch.setattr(pi, "_pid_absent", lambda pid: True)
    assert pi.classify(10, 555, probe=_probe({})) == pi.STALE
    assert pi.classify(0, None, probe=_probe({})) == pi.UNKNOWN


def test_unqueryable_process_is_unknown_never_stale(monkeypatch):
    monkeypatch.setattr(pi, "_pid_absent", lambda pid: False)   # exists, but we cannot open it
    assert pi.classify(10, 555, probe=_probe({})) == pi.UNKNOWN


def test_legacy_record_with_a_running_pid_stays_live():
    assert pi.classify(10, None, probe=_probe({10: 1})) == pi.LIVE


def test_terminate_requires_a_recorded_creation_time_that_still_matches():
    killed = []
    kill = lambda pid: killed.append(pid) or True
    assert pi.terminate_if_same(10, None, probe=_probe({10: 1}), kill=kill) is False   # bare PID: never
    assert pi.terminate_if_same(10, 555, probe=_probe({10: 999}), kill=kill) is False  # recycled
    assert pi.terminate_if_same(10, 555, probe=_probe({}), kill=kill) is False         # gone
    assert killed == []
    assert pi.terminate_if_same(10, 555, probe=_probe({10: 555}), kill=kill) is True
    assert killed == [10]


def test_windows_termination_checks_and_kills_through_the_same_handle(monkeypatch):
    from ctypes import wintypes

    calls = []

    class Api:
        def __init__(self, callback):
            self.callback = callback

        def __call__(self, *args):
            return self.callback(*args)

    class Kernel:
        def __init__(self, start_time):
            self.start_time = start_time
            self.OpenProcess = Api(lambda access, inherit, pid: calls.append(("open", pid)) or 77)
            self.GetProcessTimes = Api(self.get_times)
            self.TerminateProcess = Api(lambda handle, code: calls.append(("terminate", handle)) or 1)
            self.CloseHandle = Api(lambda handle: calls.append(("close", handle)) or 1)

        def get_times(self, handle, created, exited, kernel, user):
            calls.append(("times", handle))
            value = ctypes.cast(created, ctypes.POINTER(wintypes.FILETIME)).contents
            value.dwLowDateTime = self.start_time & 0xFFFFFFFF
            value.dwHighDateTime = self.start_time >> 32
            return 1

    kernel = Kernel(0x123456789)
    assert pi._terminate_windows_if_same(1234, 0x123456789, kernel32=kernel) is True
    assert calls == [("open", 1234), ("times", 77), ("terminate", 77), ("close", 77)]

    for wait_result in (0, 258, 0xFFFFFFFF):
        calls.clear()
        kernel.WaitForSingleObject = Api(lambda handle, ms: calls.append(("wait", handle, ms)) or wait_result)
        result = pi._terminate_windows_if_same(1234, 0x123456789, kernel32=kernel, wait_ms=125)
        assert result is (wait_result == 0)
        assert calls == [("open", 1234), ("times", 77), ("terminate", 77), ("wait", 77, 125), ("close", 77)]

    calls.clear()
    kernel = Kernel(0x123456788)
    assert pi._terminate_windows_if_same(1234, 0x123456789, kernel32=kernel) is False
    assert calls == [("open", 1234), ("times", 77), ("close", 77)]


def test_write_own_record_then_classify_live(tmp_path):
    path = tmp_path / "daemon.proc"
    assert pi.write_own_record(path, probe=lambda pid: 777) is True
    assert pi.read_record(path) == (os.getpid(), 777)
    assert pi.classify_record(path, probe=lambda pid: 777) == pi.LIVE
    assert pi.classify_record(path, probe=lambda pid: 778) == pi.STALE


def test_real_probe_sees_this_process_as_live_when_supported():
    created = pi.creation_time(os.getpid())
    if created is None:
        return  # platform without a supported probe: nothing to assert
    assert pi.classify(os.getpid(), created) == pi.LIVE
    assert pi.classify(os.getpid(), created + 1) == pi.STALE

from types import SimpleNamespace

import pytest

import parent_watch
from parent_watch import OrphanGuard, configured_daemon_pid


@pytest.mark.parametrize(
    ("wait_result", "expected_alive"),
    [(0, False), (0x102, True), (-1, True)],
    ids=["signaled", "running", "wait-failed"],
)
def test_process_probe_only_reports_exit_for_a_signaled_handle(monkeypatch, wait_result, expected_alive):
    closed = []
    kernel32 = SimpleNamespace(
        OpenProcess=lambda *_: 42,
        WaitForSingleObject=lambda *_: wait_result,
        CloseHandle=lambda handle: closed.append(handle.value if hasattr(handle, "value") else handle),
        GetProcessTimes=lambda *_: 0,
    )
    monkeypatch.setattr(parent_watch, "_k32", kernel32)

    assert parent_watch.process_alive(1234) is expected_alive
    assert closed == [42]


def test_private_kernel32_bindings_do_not_mutate_global_windll():
    import ctypes
    from ctypes import wintypes

    assert parent_watch._k32 is not ctypes.windll.kernel32
    assert parent_watch._k32.OpenProcess.restype is wintypes.HANDLE
    assert parent_watch._k32.WaitForSingleObject.restype is wintypes.DWORD
    assert parent_watch._k32.CloseHandle.restype is wintypes.BOOL
    assert parent_watch._k32.GetProcessTimes.restype is wintypes.BOOL


def test_process_alive_rejects_reused_pid_with_mismatched_create_time(monkeypatch):
    def fake_get_times(_h, c_ptr, _e, _k, _u):
        ft = ctypes_obj(c_ptr)
        ft.dwHighDateTime = 0x1111
        ft.dwLowDateTime = 0x2222
        return 1

    import ctypes

    def ctypes_obj(ptr):
        return ctypes.cast(ptr, ctypes.POINTER(ctypes.wintypes.FILETIME)).contents

    closed = []
    kernel32 = SimpleNamespace(
        OpenProcess=lambda *_: 77,
        WaitForSingleObject=lambda *_: 0x102,
        CloseHandle=lambda handle: closed.append(handle),
        GetProcessTimes=fake_get_times,
    )
    monkeypatch.setattr(parent_watch, "_k32", kernel32)

    expected = (0x1111 << 32) | 0x2222
    assert parent_watch.process_alive(1234, expected_create_time=expected) is True
    assert parent_watch.process_alive(1234, expected_create_time=expected + 1) is False
    assert closed == [77, 77]


def test_openprocess_error_codes_distinguish_gone_from_access_denied(monkeypatch):
    err = {"code": 87}
    kernel32 = SimpleNamespace(
        OpenProcess=lambda *_: 0,
        WaitForSingleObject=lambda *_: 0x102,
        CloseHandle=lambda *_: 1,
        GetProcessTimes=lambda *_: 0,
    )
    monkeypatch.setattr(parent_watch, "_k32", kernel32)
    monkeypatch.setattr(parent_watch.ctypes, "get_last_error", lambda: err["code"])

    assert parent_watch.process_alive(1234) is False
    err["code"] = 5  # ERROR_ACCESS_DENIED
    assert parent_watch.process_alive(1234) is True


def test_orphan_guard_detects_pid_reuse_when_bound_to_create_time(monkeypatch):
    def fake_get_times(_h, c_ptr, _e, _k, _u):
        import ctypes
        ft = ctypes.cast(c_ptr, ctypes.POINTER(ctypes.wintypes.FILETIME)).contents
        ft.dwHighDateTime = 1
        ft.dwLowDateTime = 999
        return 1

    kernel32 = SimpleNamespace(
        OpenProcess=lambda *_: 88,
        WaitForSingleObject=lambda *_: 0x102,
        CloseHandle=lambda *_: 1,
        GetProcessTimes=fake_get_times,
    )
    monkeypatch.setattr(parent_watch, "_k32", kernel32)

    expected = (1 << 32) | 100
    assert parent_watch.configured_daemon_create_time({"MG_DAEMON_CREATE_TIME": str(expected)}) == expected
    assert parent_watch.configured_daemon_create_time({"MG_DAEMON_CREATE_TIME": "bad"}) is None

    guard = OrphanGuard(1234, strikes_needed=1, create_time=expected)
    assert guard.should_exit(False) is True


def test_standalone_ui_never_exits():
    guard = OrphanGuard(None, alive=lambda pid: False)
    assert not any(guard.should_exit(False) for _ in range(5))


def test_exits_after_consecutive_confirmations_when_daemon_is_gone_and_no_lock():
    guard = OrphanGuard(1234, alive=lambda pid: False, strikes_needed=2)
    assert guard.should_exit(False) is False
    assert guard.should_exit(False) is True


def test_a_live_daemon_resets_the_strikes():
    state = {"alive": False}
    guard = OrphanGuard(1234, alive=lambda pid: state["alive"], strikes_needed=2)
    assert guard.should_exit(False) is False
    state["alive"] = True
    assert guard.should_exit(False) is False
    state["alive"] = False
    assert guard.should_exit(False) is False  # counting restarted
    assert guard.should_exit(False) is True


def test_never_abandons_a_visible_lock_overlay():
    guard = OrphanGuard(1234, alive=lambda pid: False, strikes_needed=1)
    assert not any(guard.should_exit(True) for _ in range(10))
    assert guard.should_exit(False) is True  # once the overlay is gone it may leave


def test_visible_orphan_only_exits_after_confirmed_windows_lock():
    probes = iter([False, False, True, True])
    guard = OrphanGuard(1234, alive=lambda pid: next(probes), strikes_needed=2)
    assert not guard.should_exit(True)
    assert not guard.owner_gone
    assert not guard.should_exit(True, session_locked=None)
    assert guard.owner_gone
    assert not guard.should_exit(True, session_locked=False)
    assert guard.owner_gone  # PID reuse cannot bring the original worker back.
    assert guard.should_exit(True, session_locked=True)


def test_daemon_pid_comes_from_the_environment():
    assert configured_daemon_pid({"MG_DAEMON_PID": "4242"}) == 4242
    assert configured_daemon_pid({"MG_DAEMON_PID": "abc"}) is None
    assert configured_daemon_pid({"MG_DAEMON_PID": "0"}) is None
    assert configured_daemon_pid({}) is None


def test_quit_flag_is_consumed_once(tmp_path):
    from parent_watch import QUIT_FLAG_ENV, quit_flag_path, quit_requested
    flag = tmp_path / "ui_quit.flag"
    assert quit_flag_path({QUIT_FLAG_ENV: str(flag)}) == str(flag)
    assert quit_flag_path({}) is None
    assert quit_requested(str(flag)) is False
    flag.write_text("quit")
    assert quit_requested(str(flag)) is True
    assert not flag.exists()
    assert quit_requested(str(flag)) is False
    assert quit_requested(None) is False


def test_quit_flag_is_ignored_while_lock_overlay_is_visible(tmp_path):
    from parent_watch import quit_requested
    flag = tmp_path / "ui_quit.flag"
    flag.write_text("quit\n")
    assert quit_requested(str(flag), overlay_visible=True) is False
    assert not flag.exists()                  # discarded, so it cannot fire after the overlay hides
    assert quit_requested(str(flag), overlay_visible=False) is False

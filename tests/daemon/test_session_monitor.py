from session_monitor import SessionEvent, SessionMonitor, decode_wts_session_event


def test_windows_session_query_reads_only_a_valid_lock_flag(monkeypatch):
    import ctypes
    from ctypes import wintypes
    from types import SimpleNamespace

    from session_monitor import windows_session_locked

    payload = (ctypes.c_int32 * 5)(1, 0, 7, 0, 1)
    released = []
    size = ctypes.sizeof(payload)

    def query(server, session, info_class, buffer_out, size_out):
        assert (server, session, info_class) == (None, 0xFFFFFFFF, 25)
        ctypes.cast(buffer_out, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.addressof(payload)
        ctypes.cast(size_out, ctypes.POINTER(wintypes.DWORD))[0] = size
        return 1

    def free(buffer):
        released.append(buffer.value)

    api = SimpleNamespace(WTSQuerySessionInformationW=query, WTSFreeMemory=free)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(wtsapi32=api), raising=False)
    assert windows_session_locked() is False
    payload[4] = 0
    assert windows_session_locked() is True
    payload[4] = -1
    assert windows_session_locked() is None
    size = 4
    assert windows_session_locked() is None
    assert released == [ctypes.addressof(payload)] * 4


def test_wts_session_events_decode_to_daemon_events():
    assert decode_wts_session_event(0x7) == SessionEvent.SESSION_LOCK
    assert decode_wts_session_event(0x8) == SessionEvent.SESSION_UNLOCK
    assert decode_wts_session_event(0x5) == SessionEvent.SESSION_LOGON
    assert decode_wts_session_event(0x6) == SessionEvent.SESSION_LOGOFF


def test_unknown_wts_session_event_is_ignored():
    assert decode_wts_session_event(0xFFFF) is None


def test_manual_lock_hotkey_registers_without_repeat_and_unregisters():
    from types import SimpleNamespace

    events, calls = [], []
    api = SimpleNamespace(
        RegisterHotKey=lambda *args: calls.append(("register", args)),
        UnregisterHotKey=lambda *args: calls.append(("unregister", args)),
    )
    monitor = SessionMonitor(events.append, manual_lock_hotkey=True)
    monitor._hwnd = 123
    monitor._register_manual_lock_hotkey(api)
    _, (_, hotkey_id, mods, virtual_key) = calls[0]
    assert (mods, virtual_key) == (0x4007, ord("L"))
    monitor._wnd_proc(123, 0x0312, hotkey_id + 1, 0)
    monitor._wnd_proc(123, 0x0312, hotkey_id, ord("L") << 16)
    monitor._wnd_proc(123, 0x0312, hotkey_id, (ord("L") << 16) | 6)
    monitor._wnd_proc(123, 0x0312, hotkey_id, (ord("N") << 16) | 6)
    assert events == []
    monitor._wnd_proc(123, 0x0312, hotkey_id, (ord("L") << 16) | 7)
    assert events == [SessionEvent.MANUAL_PRIVACY_LOCK]
    monitor._unregister_manual_lock_hotkey(api)
    assert calls[-1] == ("unregister", (123, hotkey_id))
    monitor._wnd_proc(123, 0x0312, hotkey_id, (ord("L") << 16) | 7)
    assert events == [SessionEvent.MANUAL_PRIVACY_LOCK]


def test_suspend_and_resume_invalidate_inflight_observations():
    import session_monitor as sm

    events = []
    monitor = SessionMonitor(events.append)
    for signal in (sm.PBT_APMSUSPEND, sm.PBT_APMRESUMEAUTOMATIC):
        assert monitor._wnd_proc(1, sm.WM_POWERBROADCAST, signal, 0) == 1
    assert events == [SessionEvent.SYSTEM_SUSPEND, SessionEvent.SYSTEM_RESUME]
    assert monitor.desktop_interruptions == 2


def test_monitor_without_shortcut_does_not_reserve_the_keys():
    monitor = SessionMonitor(lambda _: None)
    monitor._register_manual_lock_hotkey(object())
    assert not monitor._manual_lock_registered


def test_shortcut_recovers_from_collision_without_retry_spin(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    import session_monitor

    clock = [100.]
    monkeypatch.setattr(session_monitor.time, "monotonic", lambda: clock[0])
    api = SimpleNamespace(RegisterHotKey=Mock(side_effect=[OSError("busy"), OSError("busy"), None]))
    reports = []
    monitor = SessionMonitor(lambda event: None, manual_lock_hotkey=True, on_shortcut_status=reports.append)
    monitor._hwnd = 123
    monitor._register_manual_lock_hotkey(api)
    monitor._register_manual_lock_hotkey(api)
    assert api.RegisterHotKey.call_count == 1 and reports == ["unavailable"]
    for _ in range(2):
        clock[0] += 31
        monitor._register_manual_lock_hotkey(api)
    assert monitor._manual_lock_registered
    assert reports == ["unavailable", "ready:L"]
    clock[0] += 31
    monitor._register_manual_lock_hotkey(api)
    assert api.RegisterHotKey.call_count == 3


def test_fallback_accepts_only_the_actual_binding_and_preserves_it_on_restart():
    from unittest.mock import Mock
    events, reports = [], []
    monitor = SessionMonitor(events.append, manual_lock_hotkey=True, on_shortcut_status=reports.append)
    api = Mock()
    api.RegisterHotKey.side_effect = [OSError(1409, "in use"), None, None, None]
    monitor._hwnd = 125
    monitor._register_manual_lock_hotkey(api)
    monitor._register_manual_lock_hotkey(api)
    assert [chr(c.args[3]) for c in api.RegisterHotKey.call_args_list] == ["L", "G"]
    assert reports == ["ready:G"]
    for key in "LGM":
        monitor._wnd_proc(125, 0x0312, 1, (ord(key) << 16) | 7)
    assert events == [SessionEvent.MANUAL_PRIVACY_LOCK]
    monitor._unregister_manual_lock_hotkey(api)
    monitor._register_manual_lock_hotkey(api)
    assert api.RegisterHotKey.call_args.args[-1] == ord("G")
    monitor.prefer_shortcut("M")
    monitor._register_manual_lock_hotkey(api)
    assert api.RegisterHotKey.call_args.args[-1] == ord("M")
    assert api.UnregisterHotKey.call_count == 2 and reports == ["ready:G", "ready:M"]


def test_three_collisions_wait_then_retry_without_claiming_a_key(monkeypatch):
    from unittest.mock import Mock
    import session_monitor
    clock = [90.]
    monkeypatch.setattr(session_monitor.time, "monotonic", lambda: clock[0])
    reports = []
    api = Mock()
    api.RegisterHotKey.side_effect = [OSError(1409, "in use")] * 3 + [None]
    monitor = SessionMonitor(lambda *_: None, manual_lock_hotkey=True, on_shortcut_status=reports.append)
    monitor._hwnd = 123
    monitor._register_manual_lock_hotkey(api)
    clock[0] += 14.9
    monitor._register_manual_lock_hotkey(api)
    assert api.RegisterHotKey.call_count == 3 and reports == ["unavailable"]
    assert not monitor._manual_lock_registered
    clock[0] += .2
    monitor._register_manual_lock_hotkey(api)
    assert api.RegisterHotKey.call_count == 4 and reports[-1] == "ready:L"


def test_manual_lock_hotkey_collision_leaves_session_events_available():
    from types import SimpleNamespace

    events = []

    def unavailable(*_):
        raise OSError("Shortcut already taken")

    monitor = SessionMonitor(events.append, manual_lock_hotkey=True)
    monitor._hwnd = 123
    monitor._register_manual_lock_hotkey(SimpleNamespace(RegisterHotKey=unavailable))
    assert not monitor._manual_lock_registered
    monitor._wnd_proc(123, 0x02B1, 0x7, 0)
    assert events == [SessionEvent.SESSION_LOCK]


def test_listener_retries_with_backoff_and_never_reopens_after_stop(monkeypatch):
    monitor = SessionMonitor(lambda event: None)
    waits = []
    attempts = []

    def register_once():
        attempts.append(True)
        if len(attempts) == 3:
            monitor._stop.set()
        return True

    monkeypatch.setattr(monitor, "_run_once", register_once, raising=False)
    monkeypatch.setattr(monitor._stop, "wait", lambda delay: waits.append(delay) or False)
    monitor._run()
    assert len(attempts) == 3
    assert waits == [1.0, 2.0]
    assert not monitor.available


def test_session_monitor_rebuilds_itself_after_an_unexpected_stop():
    import threading

    from session_monitor import SessionMonitor

    mon = SessionMonitor(lambda event: None)
    waits = []

    class FastStop(threading.Event):
        def wait(self, timeout=None):
            waits.append(timeout)
            return False

    mon._stop = FastStop()
    outcomes = iter([True, True, False])          # two crashes, then "don't retry"
    calls = []

    def fake_once():
        calls.append(1)
        return next(outcomes)

    mon._run_once = fake_once
    mon._run()
    assert len(calls) == 3
    assert waits == [1.0, 2.0]                    # exponential backoff


def test_session_monitor_does_not_restart_after_stop():
    from session_monitor import SessionMonitor

    mon = SessionMonitor(lambda event: None)
    calls = []

    def fake_once():
        calls.append(1)
        mon._stop.set()
        return True

    mon._run_once = fake_once
    mon._run()
    assert len(calls) == 1

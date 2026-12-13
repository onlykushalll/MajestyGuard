"""PipeReader framing/robustness (pure logic; no pipe needed)."""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
UI = Path(__file__).resolve().parents[2] / "ui"
sys.path.insert(0, str(UI))


def _load_ui_main():
    spec = importlib.util.spec_from_file_location("mg_ui_main_under_test", UI / "main.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Sig:
    def __init__(self):
        self.states = []
        self.state_changed = self

    def emit(self, state):
        self.states.append(state)


def _reader():
    mod = _load_ui_main()
    sig = _Sig()
    return mod.PipeReader(sig, threading.Event()), sig


def _line(**kw):
    return (json.dumps(kw, ensure_ascii=False) + "\n").encode("utf-8")


def test_two_lines_in_one_chunk_emit_two_states():
    r, sig = _reader()
    r.feed(_line(state="scanning") + _line(state="active"))
    assert [s.name for s in sig.states] == ["scanning", "active"]


def test_line_split_across_chunks_is_reassembled():
    r, sig = _reader()
    data = _line(state="soft_locked", detail="héllo")
    cut = data.index("é".encode()) + 1  # split inside a UTF-8 character
    r.feed(data[:cut])
    assert sig.states == []
    r.feed(data[cut:])
    assert [s.name for s in sig.states] == ["soft_locked"]
    assert sig.states[0].detail == "héllo"


def test_non_object_and_bad_values_do_not_raise_or_emit():
    r, sig = _reader()
    r.feed(b"[1,2,3]\n")
    r.feed(b'"text"\n')
    r.feed(_line(state="scanning", confidence="not-a-number"))
    r.feed(b"{broken\n")
    assert sig.states == []
    r.feed(_line(state="active"))
    assert [s.name for s in sig.states] == ["active"]


def test_unusable_updates_do_not_advance_the_stream_or_invent_idle():
    r, sig = _reader()
    r.feed(_line(state="scanning", seq=7, generation=2))
    r.feed(_line(state="scanning", confidence="not available", seq=99, generation=3))
    r.feed(_line(state="locked_passive", seq=8, generation=2))
    r.feed(_line(seq=9))
    r.feed(_line(state="unrecognized_update", seq=9))
    r.feed(_line(state="scanning", detail=["not a label"], seq=9))
    r.feed(_line(state="verifying_lock", seq=9, generation=2))
    assert [s.name for s in sig.states] == ["scanning", "locked_passive", "verifying_lock"]


def test_overlong_line_discards_its_tail_and_reconnect_starts_clean():
    r, sig = _reader()
    r.feed(b" " * 66000)
    r.feed(_line(state="scanning") + _line(state="locked_passive"))
    r.feed(b" " * 66000 + _line(state="scanning"))
    r.feed(b" " * 66000)
    r.reset_stream()
    r.feed(_line(state="verifying_lock"))
    assert [s.name for s in sig.states] == ["locked_passive", "verifying_lock"]


def test_thread_stop_name_is_not_shadowed():
    r, _ = _reader()
    # Thread internals own the name ``_stop``; an instance attribute would shadow it.
    assert "_stop" not in vars(r)
    assert isinstance(r._stop_event, threading.Event)


def test_monotonic_seq_and_generation_do_not_drop_reemitted_states():
    r, sig = _reader()
    r.feed(_line(state="locked_passive", detail="Press Space", seq=1, generation=1))
    r.feed(_line(state="locked_passive", detail="Press Space", seq=1, generation=1))  # duplicate seq dropped
    r.feed(_line(state="locked_passive", detail="Press Space", seq=2, generation=1))  # new seq accepted
    r.feed(_line(state="locked_passive", detail="Press Space", seq=1, generation=0))  # older generation dropped
    r.feed(_line(state="locked_passive", detail="Press Space", seq=1, generation=2))  # newer generation accepted

    assert len(sig.states) == 3
    assert all(s.name == "locked_passive" for s in sig.states)


def test_optimistic_verifying_feedback_invalidates_pipe_reader_cache():
    from verification_feedback import request_verification_with_feedback

    class FakeWriter:
        def verify_requested(self, _source):
            return True

    class FakeTarget:
        def __init__(self):
            self.states = []

        def apply_state(self, state):
            self.states.append(state)

    r, sig = _reader()
    r.feed(_line(state="locked_passive", detail="Press Space"))
    assert [s.name for s in sig.states] == ["locked_passive"]

    shield = FakeTarget()
    island = FakeTarget()
    assert request_verification_with_feedback(FakeWriter(), shield, island, "overlay_key", pipe_reader=r) is True
    assert shield.states[-1].name == "verifying_lock"

    # Re-emitted identical locked_passive without seq must NOT be dropped after optimistic state.
    r.feed(_line(state="locked_passive", detail="Press Space"))
    assert [s.name for s in sig.states] == ["locked_passive", "locked_passive"]


def test_win32_handle_prototypes_and_server_sid_verification(monkeypatch):
    import ctypes
    from types import SimpleNamespace

    mod = _load_ui_main()
    closed = []

    def get_pipe_pid(_handle, pid_ptr):
        pid_ptr._obj.value = 4242
        return 1

    def open_proc(_access, _inherit, pid):
        return 100 if pid == 4242 else 0

    k32 = SimpleNamespace(
        GetNamedPipeServerProcessId=get_pipe_pid,
        OpenProcess=open_proc,
        GetCurrentProcess=lambda: 99,
        CloseHandle=lambda h: closed.append(h) or 1,
    )
    advapi32 = SimpleNamespace()
    monkeypatch.setattr(
        mod,
        "_process_user_sid_bytes",
        lambda proc, *_a: b"\x01\x01sid" if proc in (99, 100) else b"\x01\x01other",
    )

    assert mod._verify_pipe_server(1234, expected_pid=4242, k32=k32, advapi32=advapi32) is True
    assert mod._verify_pipe_server(1234, expected_pid=9999, k32=k32, advapi32=advapi32) is False

    # Mismatched SID fails closed
    monkeypatch.setattr(
        mod,
        "_process_user_sid_bytes",
        lambda proc, *_a: b"\x01\x01user" if proc == 99 else b"\x01\x01evil",
    )
    assert mod._verify_pipe_server(1234, expected_pid=4242, k32=k32, advapi32=advapi32) is False
    assert mod._is_invalid_handle(18446744073709551615) is True
    assert mod._is_invalid_handle(0) is True
    assert mod._is_invalid_handle(None) is True
    assert 100 in closed

    # Real kernel32 CreateFileW gets explicit 64-bit HANDLE restype
    real_k32 = ctypes.windll.kernel32
    mod._bind_kernel32_pipe_api(real_k32)
    assert real_k32.CreateFileW.restype is mod.wintypes.HANDLE


def test_command_writer_queues_cancels_stale_writes_and_does_not_stamp_on_failure(monkeypatch):
    mod = _load_ui_main()
    calls = []
    cancel_events = []

    writer = mod.CommandWriter(write_timeout=0.1)

    # Failed write must not stamp _last_verify_at
    monkeypatch.setattr(writer, "_sync_write_command", lambda payload, item=None: False)
    assert writer.verify_requested("overlay_key") is False
    assert writer._last_verify_at == 0.0

    # Immediate retry succeeds because failed write did not engage cooldown
    monkeypatch.setattr(writer, "_sync_write_command", lambda payload, item=None: calls.append(payload) or True)
    assert writer.verify_requested("overlay_key") is True
    assert len(calls) == 1
    assert writer._last_verify_at > 0.0

    # Timed-out write gets cancelled cleanly
    gate = threading.Event()

    def slow_write(payload, item=None):
        gate.wait(timeout=1.0)
        cancel_events.append(item.cancelled.is_set() if item else False)
        return True

    monkeypatch.setattr(writer, "_sync_write_command", slow_write)
    assert writer.emergency_lock("ui") is False
    gate.set()
    writer.close()
    assert cancel_events == [True]


def test_signal_shutdown_handler_defers_to_qt_loop():
    mod = _load_ui_main()
    stop_event = threading.Event()
    scheduled = []

    handler = mod._make_signal_shutdown_handler(stop_event, lambda: scheduled.append("queued"))
    handler(2, None)

    assert stop_event.is_set() is True
    assert scheduled == ["queued"]

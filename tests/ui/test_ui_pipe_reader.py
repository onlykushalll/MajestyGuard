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


def test_bound_reader_keeps_order_after_reconnect_and_drops_queued_old_generation():
    mod = _load_ui_main()
    sig = _Sig()
    reader = mod.PipeReader(sig, threading.Event(), expected_server_pid=999)
    reader.feed(_line(state="active", generation=8, seq=13))
    reader.feed(_line(state="locked_passive", generation=9, seq=14))
    reader.reset_stream()
    reader.feed(_line(state="active", generation=8, seq=100))
    reader.feed(_line(state="active", seq=101))
    reader.feed(_line(state="active", generation=9, seq=13))
    reader.feed(_line(state="verifying_lock", generation=9, seq=15))
    assert [s.name for s in sig.states] == ["active", "locked_passive", "verifying_lock"]
    assert not reader.is_current(sig.states[0])
    assert reader.is_current(sig.states[-1])


def test_bound_reconnect_can_restore_only_the_identical_locked_snapshot_once():
    sig = _Sig()
    reader = _load_ui_main().PipeReader(sig, threading.Event(), expected_server_pid=999)
    current = _line(state="locked_passive", generation=2, seq=5)
    reader.feed(current)
    reader.invalidate_state_cache()
    reader.reset_stream()
    reader.feed(_line(state="active", generation=2, seq=5))
    reader.feed(current)
    reader.feed(current)
    assert [s.name for s in sig.states] == ["locked_passive", "locked_passive"]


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


def test_confirmation_waits_off_gui_and_drops_superseded_requests(monkeypatch):
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    mod = _load_ui_main()
    entered, resume = threading.Event(), threading.Event()
    delivered = []
    calls = []
    writer = mod.CommandWriter(write_timeout=1)
    def delayed(payload, item=None):
        calls.append(json.loads(payload)["cmd"])
        entered.set()
        return resume.wait(2)

    monkeypatch.setattr(writer, "_sync_write_command", delayed)
    commands = mod._OverlayCommands(writer, lambda: delivered.append(threading.get_ident()))
    try:
        commands.observe(mod.get_state("locked_passive"))
        assert commands.verify("overlay_key")
        assert entered.wait(.8)
        first = commands._pending
        for _ in range(20):
            assert not commands.verify("island_click")
        commands.observe(mod.get_state("locked_passive", detail="Press Space to verify"))
        app.processEvents()
        assert not first.done.is_set() and commands._timer.isActive() and not delivered
        commands.observe(mod.get_state("active"))
        assert first.cancelled.is_set() and not commands._timer.isActive()
        resume.set()
        assert first.done.wait(.8)
        commands._poll()
        assert calls == ["verify_requested"] and not delivered
        commands.observe(mod.get_state("locked_passive"))
        assert commands.verify("overlay_key")
        assert commands._pending.done.wait(.8)
        commands._poll()
        assert delivered == [threading.get_ident()]
        assert not commands.verify("overlay_key")
    finally:
        resume.set()
        commands.cancel()
        writer.close()


def test_command_deadline_and_windows_fallback_cancel_pending_feedback():
    from PyQt6.QtWidgets import QApplication
    from unittest.mock import Mock

    app = QApplication.instance() or QApplication([])
    mod = _load_ui_main()
    writer = mod.CommandWriter()
    # Do not contact a real pipe. Hold queued items until the timer runs.
    writer._ensure_worker = Mock()
    feedback = Mock()
    commands = mod._OverlayCommands(writer, feedback)
    try:
        assert commands.verify("overlay_key")
        first = commands._pending
        first.deadline = 0
        commands._poll()
        assert first.cancelled.is_set() and not commands._timer.isActive()
        assert commands.verify("overlay_key")
        second = commands._pending
        commands.windows_lock_used()
        assert second.cancelled.is_set()
        assert json.loads(commands._pending.payload)["cmd"] == "windows_lock_used"
        assert not commands.verify("overlay_key")
        commands._pending.ok = True
        commands._pending.done.set()
        commands._poll()
        app.processEvents()
        feedback.assert_not_called()
    finally:
        commands.cancel()
        writer.close()


def test_signal_shutdown_handler_defers_to_qt_loop():
    mod = _load_ui_main()
    stop_event = threading.Event()
    scheduled = []

    handler = mod._make_signal_shutdown_handler(stop_event, lambda: scheduled.append("queued"))
    handler(2, None)

    assert stop_event.is_set() is True
    assert scheduled == ["queued"]

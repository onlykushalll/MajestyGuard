"""Hardening tests for IPCServer and CMDServer persistent handles and monotonic seq."""
import inspect
import json
import os
import uuid

import pytest
import pywintypes
import win32file
import win32pipe
from winnt import FILE_WRITE_DATA

from cmd_server import CMDServer
from ipc_server import IPCServer


def test_ipc_server_broadcast_state_adds_monotonic_seq_and_optional_generation():
    server = IPCServer()
    server.broadcast_state("locked_passive", detail="Press Space to verify", generation=2)
    first = server.get_state()
    server.broadcast_state("verifying_lock")
    second = server.get_state()
    server.broadcast_state("locked_passive", detail="Press Space to verify", generation=3)
    third = server.get_state()

    assert first["seq"] < second["seq"] < third["seq"]
    assert first["generation"] == 2
    assert "generation" not in second
    assert third["generation"] == 3
    assert third["state"] == "locked_passive"


def test_ipc_and_cmd_servers_use_first_pipe_instance_and_handle_error_535():
    ipc_src = inspect.getsource(IPCServer)
    cmd_src = inspect.getsource(CMDServer)
    assert "_FILE_FLAG_FIRST_PIPE_INSTANCE" in ipc_src
    assert "_FILE_FLAG_FIRST_PIPE_INSTANCE" in cmd_src
    assert "_ERROR_PIPE_CONNECTED" in ipc_src
    assert "_ERROR_PIPE_CONNECTED" in cmd_src


@pytest.mark.parametrize("owned", [True, False])
def test_cmd_server_reads_buffered_message_after_fast_client_close(monkeypatch, owned):
    """Deterministically close the client before the server starts its connect."""
    pipe_name = rf"\\.\pipe\MajestyGuard_CMD_test_{uuid.uuid4().hex}"
    commands = []
    server = CMDServer(
        lambda cmd, src: commands.append((cmd, src)), pipe_name=pipe_name,
        expected_client_pid=os.getpid if owned else None,
    )
    connect = win32pipe.ConnectNamedPipe
    disconnect = win32pipe.DisconnectNamedPipe

    def connect_after_write(handle, overlapped):
        client = win32file.CreateFile(
            pipe_name, FILE_WRITE_DATA, 0, None, win32file.OPEN_EXISTING, 0, None,
        )
        try:
            win32file.WriteFile(client, b'{"cmd":"verify_requested","source":"test"}\n')
        finally:
            win32file.CloseHandle(client)
        return connect(handle, overlapped)

    def end_after_connection(handle):
        server._stop.set()
        return disconnect(handle)

    monkeypatch.setattr(win32pipe, "ConnectNamedPipe", connect_after_write)
    monkeypatch.setattr(win32pipe, "DisconnectNamedPipe", end_after_connection)
    server._loop()
    assert commands == ([("verify_requested", "test")] if owned else [])


@pytest.mark.parametrize("ready_at", [0.09, None])
def test_cmd_server_bounds_wait_for_client_identity_check(monkeypatch, ready_at):
    commands = []
    server = CMDServer(lambda cmd, src: commands.append((cmd, src)))
    elapsed = 0.0

    def wait(interval):
        nonlocal elapsed
        elapsed += interval
        return False

    monkeypatch.setattr(server._stop, "wait", wait)
    monkeypatch.setattr("cmd_server.time.monotonic", lambda: elapsed)
    monkeypatch.setattr(server, "_create_pipe", lambda _: object())
    monkeypatch.setattr(server, "_close_handle", lambda _: None)
    monkeypatch.setattr(server, "_is_expected_client", lambda pid: True)
    monkeypatch.setattr(win32pipe, "GetNamedPipeClientProcessId", lambda _: 10)
    monkeypatch.setattr(win32pipe, "ConnectNamedPipe", lambda *_: None)
    monkeypatch.setattr(win32pipe, "DisconnectNamedPipe", lambda _: server._stop.set())
    monkeypatch.setattr(
        win32pipe, "PeekNamedPipe",
        lambda *_: (b"", int(ready_at is not None and elapsed >= ready_at), 0),
    )
    monkeypatch.setattr(win32file, "ReadFile", lambda *_: (0, b'{"cmd":"verify_requested"}'))

    server._loop(object())
    assert commands == ([("verify_requested", "")] if ready_at else [])
    assert (ready_at or 0.25) <= elapsed < 0.27


def test_cmd_server_reuses_persistent_handle_across_connections(monkeypatch):
    pipe_name = rf"\\.\pipe\MajestyGuard_CMD_test_{uuid.uuid4().hex}"
    commands = []
    server = CMDServer(lambda cmd, src: commands.append((cmd, src)), pipe_name=pipe_name)
    monkeypatch.setattr(server, "_is_expected_client", lambda _pid: True)
    server.start()
    try:
        for _idx in range(2):
            for _ in range(20):
                try:
                    win32pipe.WaitNamedPipe(pipe_name, 100)
                    h = win32file.CreateFile(
                        pipe_name,
                        FILE_WRITE_DATA,
                        0,
                        None,
                        win32file.OPEN_EXISTING,
                        0,
                        None,
                    )
                    try:
                        assert win32pipe.GetNamedPipeServerProcessId(h) == os.getpid()
                        win32file.WriteFile(h, b'{"cmd":"verify_requested","source":"test"}\n')
                    finally:
                        win32file.CloseHandle(h)
                    break
                except pywintypes.error:
                    import time
                    time.sleep(0.05)
            else:
                pytest.fail(f"could not send command {_idx + 1} to test pipe")
        import time
        deadline = time.monotonic() + 2.0
        while len(commands) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert commands == [("verify_requested", "test"), ("verify_requested", "test")]
    finally:
        server.stop()


def test_ipc_server_drops_non_finite_metrics():
    server = IPCServer()
    server.broadcast_state(
        "active",
        confidence=float("nan"),
        liveness=float("inf"),
        progress=-float("inf"),
        quality=0.88,
        face_position=float("nan"),
    )
    state = server.get_state()
    assert state["state"] == "active"
    assert state["quality"] == 0.88
    assert "confidence" not in state
    assert "liveness" not in state
    assert "progress" not in state
    assert "face_position" not in state
    json.dumps(state, allow_nan=False)


def test_ipc_preserves_lock_update_during_initial_write(monkeypatch):
    server = IPCServer()
    sent = []
    connections = []
    server.broadcast_state("idle")
    monkeypatch.setattr(server, "_create_pipe", lambda _: object())
    monkeypatch.setattr(server, "_close_handle", lambda _: None)
    monkeypatch.setattr(win32pipe, "ConnectNamedPipe", lambda handle, _: connections.append(handle))
    monkeypatch.setattr(win32pipe, "DisconnectNamedPipe", lambda _: None)
    monkeypatch.setattr(win32file, "FlushFileBuffers", lambda _: None)

    def write(_, payload):
        sent.append(json.loads(payload)["state"])
        if len(sent) == 1:
            server.broadcast_state("locked_passive")
        else:
            server._stop.set()

    def wait(timeout):
        if server._has_new_state.is_set():
            return True
        server._stop.set()
        return False

    monkeypatch.setattr(win32file, "WriteFile", write)
    monkeypatch.setattr(server._has_new_state, "wait", wait)
    server._loop(object())

    assert sent == ["idle", "locked_passive"]
    assert len(connections) == 1

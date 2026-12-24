import json
import os

import pytest

from app.shutdown_channel import ShutdownServer, parse_request, parse_reply, request_shutdown


TOKEN = "4" * 32


def encoded(**fields):
    return json.dumps(fields).encode("ascii") + b"\n"


def test_request_and_reply_are_bound_to_nonce_and_fixed_fields():
    assert parse_request(encoded(action="pause", nonce=TOKEN)) == ("pause", TOKEN)
    assert parse_reply(encoded(result="accepted", nonce=TOKEN), TOKEN) == "accepted"
    assert parse_reply(encoded(result="accepted", nonce="1" * 32), TOKEN) is None
    assert parse_reply(encoded(result="maybe", nonce=TOKEN), TOKEN) is None


def test_long_lived_server_keeps_accepting_fresh_requests():
    server = ShutdownServer(None, None, None)
    for n in range(5000):
        nonce = f"{n:032x}"
        assert server._remember(nonce)
        assert not server._remember(nonce)
    assert len(server._recent) <= 4096


@pytest.mark.skipif(os.name != "nt", reason="Windows named pipes")
def test_dead_worker_never_waits_the_entire_pipe_timeout(monkeypatch):
    import win32file
    monkeypatch.setattr(win32file, "CreateFile", lambda *_: pytest.fail("contacted an exited worker"))
    assert request_shutdown(445, "pause", timeout=1, is_alive=lambda: False) is None


@pytest.mark.skipif(os.name != "nt", reason="Windows named pipes")
def test_worker_exits_before_connect_without_reusing_deadline(monkeypatch):
    import pywintypes
    import win32file
    calls = []
    def not_created(*args):
        calls.append(True)
        raise pywintypes.error(2, "CreateFile", "Not found")
    monkeypatch.setattr(win32file, "CreateFile", not_created)
    assert request_shutdown(445, "pause", timeout=1, is_alive=lambda: not calls) is None
    assert calls == [True]


@pytest.mark.skipif(os.name != "nt", reason="Windows named pipes")
def test_request_while_loading_retries_only_until_the_first_decision():
    from pipe_security import build_user_pipe_security_attributes

    replies = iter(["starting", "probe_active", "accepted"])
    server = ShutdownServer(lambda _: next(replies), lambda pid: pid == os.getpid(),
                            build_user_pipe_security_attributes("0x00100083"))
    server.start()
    try:
        assert request_shutdown(os.getpid(), "pause", timeout=2) == "probe_active"
        assert next(replies) == "accepted"
    finally:
        server.stop()


@pytest.mark.skipif(os.name != "nt", reason="Windows named pipes")
def test_request_lock_retries_starting_once_and_never_retries_denial():
    from app.shutdown_channel import request_lock
    from pipe_security import build_user_pipe_security_attributes

    replies = iter(["starting", "lock_queued", "locked"])
    seen = []

    def answer(action):
        seen.append(action)
        return next(replies)

    server = ShutdownServer(answer, lambda pid: pid == os.getpid(),
                            build_user_pipe_security_attributes("0x00100083"))
    server.start()
    try:
        assert request_lock(os.getpid(), is_alive=lambda: True) is True
        assert seen == ["lock_now", "lock_now"]
        assert request_lock(os.getpid(), is_alive=lambda: True) is False
        assert seen == ["lock_now", "lock_now", "lock_now"]
    finally:
        server.stop()


@pytest.mark.parametrize("packet", [
    encoded(action="start", nonce=TOKEN),
    encoded(action="pause", nonce=40),
    encoded(action="pause", nonce=TOKEN.upper().replace("4", "A")),
    encoded(action="pause", nonce=TOKEN, note="extra"),
    b'{"action":"pause"',
    b"[]" + b" " * 300,
])
def test_invalid_request_is_denied(packet):
    assert parse_request(packet) is None


@pytest.mark.skipif(os.name != "nt", reason="Windows named pipes")
def test_local_pipe_roundtrip_and_same_server_can_answer_again():
    from pipe_security import build_user_pipe_security_attributes

    calls = []
    server = ShutdownServer(lambda action: calls.append(action) or "probe_active",
                            lambda pid: pid == os.getpid(),
                            build_user_pipe_security_attributes("0x00100083"))
    server.start()
    try:
        assert request_shutdown(os.getpid(), "pause", timeout=2) == "probe_active"
        assert request_shutdown(os.getpid(), "quit", timeout=2) == "probe_active"
        assert calls == ["pause", "quit"]
    finally:
        server.stop()


@pytest.mark.skipif(os.name != "nt", reason="Windows named pipes")
def test_server_survives_unexpected_callback_exception():
    from pipe_security import build_user_pipe_security_attributes

    calls = []

    def flaky(action):
        calls.append(action)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return "probe_active"

    server = ShutdownServer(flaky, lambda pid: pid == os.getpid(),
                            build_user_pipe_security_attributes("0x00100083"))
    server.start()
    try:
        assert request_shutdown(os.getpid(), "pause", timeout=1) is None
        assert request_shutdown(os.getpid(), "quit", timeout=2) == "probe_active"
        assert calls == ["pause", "quit"]
    finally:
        server.stop()


@pytest.mark.skipif(os.name != "nt", reason="Windows named pipes")
def test_supervisor_and_worker_use_the_pipe_across_processes(tmp_path):
    import subprocess
    import sys

    program = """
import sys
import threading
from app.shutdown_channel import ShutdownServer
from app.process_identity import write_own_record
from daemon.pipe_security import build_user_pipe_security_attributes

received = threading.Event()
def answer(action):
    if action != "quit":
        return "state_unknown"
    received.set()
    return "accepted"

server = ShutdownServer(answer, lambda pid: pid == int(sys.argv[1]),
                        build_user_pipe_security_attributes("0x00100083"))
server.start()
assert write_own_record(sys.argv[2])
completed = received.wait(10)
server.stop()
raise SystemExit(0 if completed else 1)
"""
    import time
    from pathlib import Path
    from app.runtime import Supervisor

    record = tmp_path / "daemon.proc"
    child = subprocess.Popen([sys.executable, "-c", program, str(os.getpid()), str(record)],
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        limit = time.monotonic() + 4
        while not record.is_file() and time.monotonic() < limit:
            time.sleep(.02)
        assert record.is_file()
        supervisor = Supervisor(tmp_path, Path(sys.executable), tmp_path / "settings.json")
        supervisor._process = child
        assert supervisor.quit_protection(), supervisor.control_note()
        assert child.poll() == 0
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=4)

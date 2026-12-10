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

"""Tests for user-specific named pipe SDDL security in pipe_security.py."""
import logging
import sys
from pathlib import Path

import pytest
import win32api
import win32security

ROOT = Path(__file__).resolve().parents[2]
DAEMON = ROOT / "daemon"
sys.path.insert(0, str(DAEMON))

from pipe_security import build_user_pipe_sddl, build_user_pipe_security_attributes


def test_build_user_pipe_sddl_format():
    sddl = build_user_pipe_sddl()
    assert "SY" in sddl
    assert "BA" in sddl
    assert "D:" in sddl
    assert "S-1-5-" in sddl
    assert "IU" not in sddl


def test_active_pipe_acl_grants_only_the_client_direction():
    import cmd_server
    import ipc_server

    for build, mask in ((cmd_server._build_sa, 0x00100082), (ipc_server._build_sa, 0x80000000)):
        dacl = build().SECURITY_DESCRIPTOR.GetSecurityDescriptorDacl()
        _, user_mask, _ = dacl.GetAce(2)
        assert user_mask & 0xFFFFFFFF == mask


def test_pipe_servers_refuse_to_start_when_user_sid_is_unavailable(monkeypatch):
    from cmd_server import CMDServer
    from ipc_server import IPCServer

    def mock_open_process_token(*args, **kwargs):
        raise RuntimeError("simulated token failure")

    monkeypatch.setattr(win32security, "OpenProcessToken", mock_open_process_token)

    for server in (CMDServer(lambda *_: None), IPCServer()):
        with pytest.raises(RuntimeError, match="current user SID"):
            server.start()
        assert server._thread is None


def test_build_user_pipe_sddl_fails_closed_without_iu_fallback(monkeypatch, caplog):
    def mock_open_process_token(*args, **kwargs):
        raise RuntimeError("simulated token failure")

    monkeypatch.setattr(win32security, "OpenProcessToken", mock_open_process_token)

    with caplog.at_level(logging.ERROR):
        with pytest.raises(RuntimeError, match="current user SID"):
            build_user_pipe_sddl()
    assert not any("Interactive-User (IU)" in record.message for record in caplog.records)


def test_build_user_pipe_sddl_closes_token_handle_on_success_and_error(monkeypatch):
    closed = []
    monkeypatch.setattr(win32security, "OpenProcessToken", lambda *_a, **_kw: 777)
    monkeypatch.setattr(win32api, "CloseHandle", lambda h: closed.append(h))

    def boom(*_a, **_kw):
        raise ValueError("token info error")

    monkeypatch.setattr(win32security, "GetTokenInformation", boom)
    with pytest.raises(RuntimeError):
        build_user_pipe_sddl()
    assert closed == [777]


def test_build_user_pipe_security_attributes_fails_closed(monkeypatch):
    monkeypatch.setattr(
        win32security,
        "OpenProcessToken",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("no token")),
    )
    with pytest.raises(RuntimeError):
        build_user_pipe_security_attributes()

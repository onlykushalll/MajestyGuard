"""Tests for secure credential buffer zeroing in daemon/enroll_reauth.py."""
from __future__ import annotations

import ctypes
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "daemon"))

import enroll_reauth as reauth  # noqa: E402


def test_authenticate_zeroes_ctypes_buffers_on_success_and_failure():
    for logon_result in (True, False):
        user_buf = ctypes.create_unicode_buffer("alice")
        domain_buf = ctypes.create_unicode_buffer("WORKGROUP")
        pw_buf = ctypes.create_unicode_buffer("s3cr3t-pw")

        seen = []

        def fake_logon(u, d, p):
            seen.append((u.value, d.value, p.value))
            return logon_result

        assert reauth.authenticate(lambda: (user_buf, domain_buf, pw_buf), fake_logon) is logon_result
        assert seen == [("alice", "WORKGROUP", "s3cr3t-pw")]
        assert bytes(pw_buf) == b"\x00" * ctypes.sizeof(pw_buf)
        assert bytes(user_buf) == b"\x00" * ctypes.sizeof(user_buf)
        assert bytes(domain_buf) == b"\x00" * ctypes.sizeof(domain_buf)


def test_authenticate_zeroes_bytearray_buffers_even_when_logon_raises():
    user_buf = bytearray(b"alice")
    domain_buf = bytearray(b"DOM")
    pw_buf = bytearray(b"secret")

    def boom(_u, _d, _p):
        raise RuntimeError("lsass error")

    assert reauth.authenticate(lambda: (user_buf, domain_buf, pw_buf), boom) is False
    assert pw_buf == bytearray(len(pw_buf))
    assert user_buf == bytearray(len(user_buf))
    assert domain_buf == bytearray(len(domain_buf))


def test_prompt_buffers_binds_explicit_credui_prototypes(monkeypatch):
    from ctypes import wintypes

    class FakeFn:
        def __init__(self, rc):
            self.argtypes = None
            self.restype = None
            self.rc = rc

        def __call__(self, *args):
            assert self.argtypes is not None and self.restype is not None
            return self.rc

    class FakeCredUI:
        CredUIPromptForWindowsCredentialsW = FakeFn(1223)  # ERROR_CANCELLED
        CredUnPackAuthenticationBufferW = FakeFn(0)

    class FakeOle32:
        CoTaskMemFree = FakeFn(None)

    def fake_windll(name, **_kwargs):
        if name == "credui":
            return FakeCredUI
        if name == "ole32":
            return FakeOle32
        raise AssertionError(f"Unexpected DLL: {name}")

    monkeypatch.setattr(ctypes, "WinDLL", fake_windll)

    assert reauth._prompt_buffers(0) is None
    assert FakeCredUI.CredUIPromptForWindowsCredentialsW.restype == wintypes.DWORD
    assert len(FakeCredUI.CredUIPromptForWindowsCredentialsW.argtypes) == 9
    assert FakeCredUI.CredUnPackAuthenticationBufferW.restype == wintypes.BOOL
    assert len(FakeCredUI.CredUnPackAuthenticationBufferW.argtypes) == 9

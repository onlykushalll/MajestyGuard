from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from app import uac


def test_shared_data_is_not_a_default_admin_executable_root(monkeypatch):
    monkeypatch.setenv("ProgramData", "C:/ProgramData")
    assert Path("C:/ProgramData/MajestyGuard") not in uac._default_trusted_roots()


def test_admin_wait_requires_confirmed_success_and_releases_handle():
    for wait_result, exit_code in [(258, 0), (0, 9), (0, None), (0, 0)]:
        closed = []

        def read_exit(handle, output):
            if exit_code is None:
                return False
            output._obj.value = exit_code
            return True

        api = SimpleNamespace(WaitForSingleObject=lambda *_: wait_result,
                              GetExitCodeProcess=read_exit, CloseHandle=closed.append)
        result = uac._map_elevation_launch_result(
            "security_cleanup", ok=True, err=0, h_process=42, wait=True,
            timeout_ms=1000, k32=api)
        assert result.ok == (wait_result == 0 and exit_code == 0)
        assert result.exit_code == (exit_code if wait_result == 0 else None)
        assert closed == [42]


def test_routine_actions_never_require_or_allow_auto_elevation():
    assert uac.should_auto_elevate_startup() is False
    for action in uac.ROUTINE_USER_ACTIONS:
        assert uac.requires_elevation(action) is False
        scope = uac.assess_runtime_scope(
            action,
            uac.ElevationContext(
                is_elevated=False,
                elevation_type=uac.ElevationType.LIMITED,
                is_interactive=True,
                is_system=False,
                can_request_elevation=True,
                platform="win32",
            ),
        )
        assert scope["is_routine"] is True
        assert scope["requires_elevation"] is False
        assert scope["allow_silent_relaunch"] is False
        assert scope["allow_dev_autostart"] is False
        assert scope["overprivileged"] is False


def test_routine_action_in_elevated_context_is_flagged_overprivileged():
    scope = uac.assess_runtime_scope(
        "control_center",
        uac.ElevationContext(
            is_elevated=True,
            elevation_type=uac.ElevationType.FULL,
            is_interactive=True,
            is_system=False,
            can_request_elevation=True,
            platform="win32",
        ),
    )
    assert scope["overprivileged"] is True
    assert scope["allow_silent_relaunch"] is False


def test_request_elevation_rejects_routine_or_unconsented_actions(tmp_path):
    target = tmp_path / "tool.exe"
    target.write_bytes(b"exe")
    ctx = uac.ElevationContext(
        is_elevated=False,
        elevation_type=uac.ElevationType.LIMITED,
        is_interactive=True,
        is_system=False,
        can_request_elevation=True,
        platform="win32",
    )

    routine_res = uac.request_elevation(
        "control_center",
        target,
        explicit_user_consent=True,
        context=ctx,
        trusted_roots=[tmp_path],
    )
    assert routine_res.ok is False
    assert routine_res.outcome == uac.ElevationOutcome.NOT_ALLOWED

    no_consent_res = uac.request_elevation(
        "install_service",
        target,
        explicit_user_consent=False,
        context=ctx,
        trusted_roots=[tmp_path],
    )
    assert no_consent_res.ok is False
    assert no_consent_res.outcome == uac.ElevationOutcome.NOT_ALLOWED


def test_trusted_target_rejects_tmp_unc_relative_and_user_writable_paths(tmp_path, monkeypatch):
    local_app = tmp_path / "LocalAppData"
    local_app.mkdir()
    isolated_env = tmp_path / "EnvProfile"
    isolated_env.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(local_app))
    for env_name in ("TEMP", "TMP", "APPDATA"):
        monkeypatch.setenv(env_name, str(isolated_env))
    user_exe = local_app / "tool.exe"
    user_exe.write_bytes(b"x")

    assert uac.is_trusted_elevation_target(r"C:\tmp\evil.exe", require_exists=False) is False
    assert uac.is_trusted_elevation_target(r"\\server\share\evil.exe", require_exists=False) is False
    assert uac.is_trusted_elevation_target(r"relative\tool.exe", require_exists=False) is False
    assert uac.is_trusted_elevation_target(user_exe, trusted_roots=[tmp_path]) is False

    trusted_dir = tmp_path / "ProgramFiles"
    trusted_dir.mkdir()
    trusted_exe = trusted_dir / "tool.exe"
    trusted_exe.write_bytes(b"x")
    assert uac.is_trusted_elevation_target(trusted_exe, trusted_roots=[trusted_dir]) is True


def test_request_elevation_handles_cancel_denial_unavailable_and_success(tmp_path, monkeypatch):
    isolated_env = tmp_path / "EnvProfile"
    isolated_env.mkdir()
    for env_name in ("TEMP", "TMP", "LOCALAPPDATA", "APPDATA"):
        monkeypatch.setenv(env_name, str(isolated_env))
    trusted_dir = tmp_path / "ProgramFiles"
    trusted_dir.mkdir()
    exe = trusted_dir / "powershell.exe"
    exe.write_bytes(b"x")
    std_ctx = uac.ElevationContext(
        is_elevated=False,
        elevation_type=uac.ElevationType.LIMITED,
        is_interactive=True,
        is_system=False,
        can_request_elevation=True,
        platform="win32",
    )

    cancelled = uac.request_elevation(
        "install_service",
        exe,
        ["-File", "Install.ps1"],
        explicit_user_consent=True,
        context=std_ctx,
        trusted_roots=[trusted_dir],
        shell_execute_ex=lambda _info: (False, 1223),
    )
    assert cancelled.ok is False
    assert cancelled.outcome == uac.ElevationOutcome.CANCELLED
    assert "canceled" in cancelled.fallback_message.lower()

    denied = uac.request_elevation(
        "uninstall_service",
        exe,
        explicit_user_consent=True,
        context=std_ctx,
        trusted_roots=[trusted_dir],
        shell_execute_ex=lambda _info: (False, 5),
    )
    assert denied.ok is False
    assert denied.outcome == uac.ElevationOutcome.ACCESS_DENIED
    assert "denied" in denied.fallback_message.lower()

    non_interactive_ctx = uac.ElevationContext(
        is_elevated=False,
        elevation_type=uac.ElevationType.DEFAULT,
        is_interactive=False,
        is_system=False,
        can_request_elevation=False,
        platform="win32",
    )
    unavailable = uac.request_elevation(
        "security_cleanup",
        exe,
        explicit_user_consent=True,
        context=non_interactive_ctx,
        trusted_roots=[trusted_dir],
    )
    assert unavailable.ok is False
    assert unavailable.outcome == uac.ElevationOutcome.UNAVAILABLE

    seen_verbs = []

    def _ok_exec(info):
        seen_verbs.append((info.lpVerb, info.lpFile, info.lpParameters))
        return True, 0

    launched = uac.request_elevation(
        "security_cleanup",
        exe,
        ["-WhatIf"],
        explicit_user_consent=True,
        context=std_ctx,
        trusted_roots=[trusted_dir],
        shell_execute_ex=_ok_exec,
    )
    assert launched.ok is True
    assert launched.outcome == uac.ElevationOutcome.ELEVATED_LAUNCHED
    assert seen_verbs == [("runas", str(exe), "-WhatIf")]

    admin_ctx = uac.ElevationContext(
        is_elevated=True,
        elevation_type=uac.ElevationType.FULL,
        is_interactive=True,
        is_system=False,
        can_request_elevation=True,
        platform="win32",
    )
    already = uac.request_elevation(
        "repair_programdata_acl",
        exe,
        ["arg1"],
        explicit_user_consent=True,
        context=admin_ctx,
        trusted_roots=[trusted_dir],
        direct_runner=lambda cmd: 0 if cmd[0] == str(exe) else 1,
    )
    assert already.ok is True
    assert already.outcome == uac.ElevationOutcome.ALREADY_ELEVATED
    assert already.exit_code == 0


def test_get_elevation_context_parses_win32_tokens_and_closes_handle(monkeypatch):
    import ctypes

    closed = []

    def open_token(_proc, _access, tok_ptr):
        tok_ptr._obj.value = 123
        return 1

    def get_tok_info(_tok, info_class, buf, size, ret_ptr):
        if info_class == uac._TOKEN_ELEVATION:
            ctypes.cast(buf, ctypes.POINTER(uac._TOKEN_ELEVATION_STRUCT)).contents.TokenIsElevated = 0
            return 1
        if info_class == uac._TOKEN_ELEVATION_TYPE:
            ctypes.cast(buf, ctypes.POINTER(uac.wintypes.DWORD)).contents.value = uac._ELEVATION_TYPE_LIMITED
            return 1
        if info_class == uac._TOKEN_SESSION_ID:
            ctypes.cast(buf, ctypes.POINTER(uac.wintypes.DWORD)).contents.value = 1
            return 1
        if info_class == uac._TOKEN_USER:
            ret_ptr._obj.value = 64
            if buf is None:
                return 0
            return 1
        return 0

    k32 = SimpleNamespace(
        GetCurrentProcess=lambda: 7,
        CloseHandle=lambda h: closed.append(h.value) or 1,
        WaitForSingleObject=lambda *_a: 0,
        GetExitCodeProcess=lambda *_a: 1,
        GetFileAttributesW=lambda *_a: 0,
        LocalFree=lambda *_a: None,
    )
    adv = SimpleNamespace(
        OpenProcessToken=open_token,
        GetTokenInformation=get_tok_info,
        ConvertSidToStringSidW=lambda *_a: 0,
    )
    sh32 = SimpleNamespace(IsUserAnAdmin=lambda: 0, ShellExecuteExW=lambda *_a: 0)

    ctx = uac.get_elevation_context(kernel32=k32, advapi32=adv, shell32=sh32)
    assert ctx.is_elevated is False
    assert ctx.elevation_type == uac.ElevationType.LIMITED
    assert ctx.is_interactive is True
    assert ctx.is_system is False
    assert ctx.can_request_elevation is True
    assert closed == [123]

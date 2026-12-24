from mg_status import _find_daemon_pid, collect_status, format_status


def test_status_recognizes_frozen_daemon_but_not_enrollment_or_smoke_tests():
    assert _find_daemon_pid([
        "MajestyGuardDaemon.exe 1001 C:\\MG\\MajestyGuardDaemon.exe --enroll",
        "MajestyGuardDaemon.exe 1002 C:\\MG\\MajestyGuardDaemon.exe --self-test",
        "MajestyGuardDaemon.exe 1003 C:\\MG\\MajestyGuardDaemon.exe",
    ]) == 1003


def test_status_reports_policy_and_daemon_process():
    status = collect_status(
        env={
            "MG_ENABLE_LOCK": "1",
            "MG_ENABLE_WHCDF_IPC": "0",
            "MG_ENABLE_SERVICE_IPC": "0",
        },
        process_lines=[
            "pythonw.exe 1234 C:\\tmp\\MajestyGuard\\daemon\\main.py",
        ],
    )

    text = format_status(status)

    assert status["daemon_running"] is True
    assert status["daemon_pid"] == 1234
    assert "running" in text
    assert "PID 1234" in text
    assert "MG_ENABLE_LOCK" in text
    assert "SAC:" in text or "Smart App Control:" in text


def test_task_state_uses_system_schtasks_path_without_bare_command(monkeypatch, tmp_path):
    import mg_status

    called = {}

    def fake_run(cmd, **_kw):
        called["cmd"] = cmd
        return type("Proc", (), {"returncode": 0, "stdout": "Status: Ready\n"})()

    monkeypatch.setattr(mg_status.subprocess, "run", fake_run)
    monkeypatch.setattr(mg_status, "_startup_fallback_path", lambda: tmp_path / "legacy.cmd")
    state = mg_status._task_state()
    assert state == "Ready"
    (tmp_path / "MajestyGuard.lnk").touch()
    assert "Multiple startup entries" in mg_status._task_state()
    monkeypatch.setattr(mg_status.subprocess, "run", lambda *a, **kw: type("Proc", (), {"returncode": 1})())
    assert "Startup shortcut present" in mg_status._task_state()
    assert called["cmd"][0].lower().endswith("schtasks.exe")
    assert ":" in called["cmd"][0]


def test_collect_status_handles_empty_localappdata(monkeypatch):
    from pathlib import Path
    status = collect_status(env={"LOCALAPPDATA": ""}, process_lines=[])
    assert Path(status["log_path"]).is_absolute()


def test_find_daemon_pid_prefers_process_id_column_and_matches_monitor():
    lines = [
        "CommandLine                                                      Name         ProcessId",
        r"C:\Python311\python.exe C:\MG\daemon\mg_monitor.py --idle 15     python.exe   4242",
    ]
    assert _find_daemon_pid(lines) == 4242


def test_smart_app_control_status_matches_exact_policy_state_line(monkeypatch):
    import mg_status

    samples = [
        ("PSPath : HKLM\\2\\Policy\nVerifiedAndReputablePolicyState : 0\n", "off"),
        ("OtherField : 2\nVerifiedAndReputablePolicyState : 1\n", "evaluation"),
        ("VerifiedAndReputablePolicyState : 2\n", "on"),
        ("OtherField : 2\n", "unknown"),
    ]
    for stdout, expected in samples:
        monkeypatch.setattr(
            mg_status.subprocess,
            "run",
            lambda *_a, _out=stdout, **_kw: type("Proc", (), {"returncode": 0, "stdout": _out})(),
        )
        assert mg_status._smart_app_control_status() == expected


def test_format_status_displays_verifying_lock_state():
    status = collect_status(env={}, process_lines=[])
    status["lock_state"] = "VERIFYING"
    text = format_status(status)
    assert "VERIFYING" in text

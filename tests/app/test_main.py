from pathlib import Path

import importlib

import pytest

from app.main import default_daemon_executable, default_paths, main, parse_args


def test_parse_args_supports_background_start_without_camera_flags():
    args = parse_args(["--background"])

    assert args.background is True


def test_parse_args_supports_a_packaging_self_test():
    assert parse_args(["--self-test"]).self_test is True
    assert parse_args(["--ui-self-test"]).ui_self_test is True


def test_studio_render_smoke_uses_isolated_mock_protection(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys

    env = dict(os.environ, LOCALAPPDATA=str(tmp_path), MG_ENABLE_LOCK="0")
    result = subprocess.run(
        [sys.executable, "-B", "-m", "app.main", "--ui-self-test"],
        cwd=Path(__file__).resolve().parents[2],
        env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert not list(tmp_path.iterdir())


def test_packaging_self_test_imports_widgets_without_starting_gui(monkeypatch):
    imported = []
    monkeypatch.setattr(importlib, "import_module", lambda name: imported.append(name))

    assert main(["--self-test"]) == 0
    assert imported == ["PyQt6.QtWidgets", "app.control_center"]


def test_frozen_self_test_launches_the_same_enrollment_entrypoint(monkeypatch, tmp_path):
    import sys
    from types import SimpleNamespace

    import app.main as entry

    daemon = tmp_path / "MajestyGuardDaemon.exe"
    calls = []
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(entry, "default_paths", lambda: (tmp_path, tmp_path / "settings.json"))
    monkeypatch.setattr(entry, "default_daemon_executable", lambda _root: daemon)
    monkeypatch.setattr(importlib, "import_module", lambda _name: None)
    monkeypatch.setattr(entry.subprocess, "run", lambda command, **kw: calls.append((command, kw))
                        or SimpleNamespace(returncode=1))
    assert main(["--self-test"]) == 1
    assert calls[0][0] == [str(daemon), "--enroll", "--self-test"]
    assert calls[0][1]["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"


def test_help_exits_cleanly_when_windowed_stdout_is_unavailable(monkeypatch):
    monkeypatch.setattr("sys.stdout", None)

    with pytest.raises(SystemExit) as exit_info:
        main(["--help"])

    assert exit_info.value.code == 0


def test_windowed_self_test_timeout_returns_code_without_error_dialog(monkeypatch, tmp_path):
    import app.main as entry
    monkeypatch.setattr(entry.sys, "frozen", True, raising=False)
    monkeypatch.setattr(entry, "default_daemon_executable", lambda _: tmp_path / "worker.exe")
    def timeout(command, **kw):
        raise entry.subprocess.TimeoutExpired(command, kw["timeout"])
    monkeypatch.setattr(entry.subprocess, "run", timeout)
    assert entry.main(["--self-test"]) == 124


def test_default_paths_are_root_relative_and_user_state_relative(monkeypatch, tmp_path):
    local_app_data = tmp_path / "local"
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))

    root, settings_path = default_paths(Path("C:/installed/MajestyGuard"))

    assert root == Path("C:/installed/MajestyGuard")
    assert settings_path == local_app_data / "MajestyGuard" / "settings.json"


def test_default_paths_use_the_frozen_executable_directory(monkeypatch, tmp_path):
    from app import main

    monkeypatch.setattr(main.sys, "frozen", True, raising=False)
    monkeypatch.setattr(main.sys, "executable", str(tmp_path / "MajestyGuard.exe"))

    root, _settings_path = main.default_paths()

    assert root == tmp_path


def test_default_paths_use_shared_bundle_root_for_onedir_layout(monkeypatch, tmp_path):
    from app import main

    bundle_root = tmp_path / "bundle"
    executable_dir = bundle_root / "MajestyGuard"
    executable_dir.mkdir(parents=True)
    (bundle_root / "MajestyGuardDaemon").mkdir()
    executable = executable_dir / "MajestyGuard.exe"

    monkeypatch.setattr(main.sys, "frozen", True, raising=False)
    monkeypatch.setattr(main.sys, "executable", str(executable))

    root, _settings_path = main.default_paths()

    assert root == bundle_root


def test_default_daemon_executable_uses_packaged_sibling_layout(tmp_path):
    daemon = tmp_path / "MajestyGuardDaemon" / "MajestyGuardDaemon.exe"
    daemon.parent.mkdir()
    daemon.write_bytes(b"daemon")

    assert default_daemon_executable(tmp_path) == daemon


def test_default_paths_handle_empty_localappdata(monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", "")
    _root, settings_path = default_paths(Path("C:/installed/MajestyGuard"))
    assert settings_path == Path.home() / "AppData" / "Local" / "MajestyGuard" / "settings.json"


def test_main_exits_cleanly_when_single_instance_mutex_already_exists(monkeypatch):
    from app import main as app_main

    focused = []
    monkeypatch.setattr(app_main, "_acquire_control_center_mutex", lambda: (None, 183))
    monkeypatch.setattr(app_main, "_focus_existing_window", lambda: focused.append(True))
    assert main([]) == 0
    assert focused == [True]


@pytest.mark.parametrize("marker", ["LOCKED", "VERIFYING", "malformed"])
def test_launch_during_lock_neither_restores_a_window_nor_shows_a_splash(monkeypatch, tmp_path, marker):
    from app import main as app_main, launch, process_identity

    settings = tmp_path / "settings.json"
    (tmp_path / "lock_state.txt").write_text(marker, encoding="ascii")
    assert process_identity.write_own_record(tmp_path / "daemon.proc")
    monkeypatch.setattr(app_main, "default_paths", lambda: (tmp_path, settings))
    monkeypatch.setattr(app_main, "_acquire_control_center_mutex", lambda: (None, 183))
    monkeypatch.setattr(app_main, "_focus_existing_window", lambda: pytest.fail("requested foreground"))
    monkeypatch.setattr(launch, "LaunchPanel", lambda *_: pytest.fail("showed splash"))
    assert main([]) == 0
    assert launch.open_foreground(None, tmp_path, settings, None) == 0


def test_dead_worker_record_does_not_block_foreground(tmp_path, monkeypatch):
    from app import activation, process_identity

    (tmp_path / "lock_state.txt").write_text("LOCKED", encoding="ascii")
    (tmp_path / "daemon.proc").write_text("304:654", encoding="ascii")
    monkeypatch.setattr(process_identity, "classify", lambda *a, **kw: process_identity.STALE)
    monkeypatch.setattr("app.runtime._overlay_present", lambda: False)
    assert not activation.foreground_blocked(tmp_path, tmp_path / "settings.json")

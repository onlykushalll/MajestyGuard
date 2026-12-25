import subprocess
import sys
import time
from pathlib import Path
from weakref import WeakValueDictionary

import psutil
import pytest

from app.config import RuntimeSettings, load_settings, save_settings
from app.diagnostics import ResourceSampler
from app.runtime import RuntimeStatus, Supervisor
from app import runtime as runtime_module


@pytest.fixture(autouse=True)
def _no_live_overlay_mutex(monkeypatch):
    """Keep synthetic Supervisor tests isolated from a live MajestyGuardUI mutex."""
    monkeypatch.setattr(runtime_module, "_overlay_present", lambda: False)


_fake_workers = WeakValueDictionary()


class FakeProcess:
    def __init__(self, returncode=None):
        self.pid = 0x7F000000 + len(_fake_workers)
        while self.pid in _fake_workers:
            self.pid += 1
        _fake_workers[self.pid] = self
        self.returncode = returncode
        self.terminated = False
        self.killed = False
        self.shutdown_requested = None

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = 0

    def wait(self, timeout):
        if self.returncode is None:
            raise subprocess.TimeoutExpired("test worker", timeout)
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9


@pytest.fixture(autouse=True)
def simulate_worker_control(monkeypatch):
    def request(pid, action, **options):
        worker = _fake_workers.get(pid)
        if worker is None:
            return None
        worker.shutdown_requested = action
        worker.returncode = 0
        return "accepted"
    monkeypatch.setattr(runtime_module, "request_shutdown", request)


def test_supervisor_launches_daemon_with_safe_daily_use_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("MG_FORCE_LOCK_STARTUP", "1")
    monkeypatch.setenv("MG_MANUAL_LOCK_ONCE", "1")
    launched = {}
    daemon_entry = tmp_path / "daemon" / "main.py"
    daemon_entry.parent.mkdir()
    daemon_entry.write_text("# test entrypoint", encoding="utf-8")
    supervisor = Supervisor(tmp_path, Path("python.exe"), tmp_path / "settings.json")
    monkeypatch.setattr(
        supervisor,
        "_spawn",
        lambda command, env: launched.update(command=command, env=env) or FakeProcess(),
    )

    assert supervisor.start() is True
    assert launched["command"] == ["python.exe", str(tmp_path / "daemon" / "main.py")]
    assert launched["env"]["MG_ENABLE_LOCK"] == "0"
    assert launched["env"]["MG_MAX_SECONDS"] == "0"
    assert launched["env"]["MG_OVERLAY_WATCHDOG"] == "1"
    assert launched["env"]["MG_IDLE_TIMEOUT"] == "60"
    assert "MG_FORCE_LOCK_STARTUP" not in launched["env"]
    assert "MG_MANUAL_LOCK_ONCE" not in launched["env"]
    assert supervisor.status() is RuntimeStatus.RUNNING


def test_offline_model_check_uses_required_files_not_manifest_supplied_paths(tmp_path):
    import hashlib
    import json
    sup = Supervisor(tmp_path, Path("python.exe"), tmp_path / "settings.json", local_app_data=tmp_path)
    manifest, *names = runtime_module.PACKAGED_MODEL_FILES
    hashes = {}
    for name in names:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"model")
        hashes[name] = hashlib.sha256(b"model").hexdigest()
    (tmp_path / manifest).write_text(json.dumps(hashes))
    assert "All 6" in sup.check_model_files()
    path.write_bytes(b"changed")
    assert "differ" in sup.check_model_files()
    path.unlink()
    assert "missing" in sup.check_model_files()


def test_paused_shortcut_is_one_shot_and_never_resumes_protection(tmp_path, monkeypatch):
    path = tmp_path / "MajestyGuard" / "settings.json"
    path.parent.mkdir()
    entry = tmp_path / "daemon" / "main.py"
    entry.parent.mkdir()
    entry.touch()
    sup = Supervisor(tmp_path, Path("python.exe"), path, local_app_data=tmp_path)
    launched = []
    monkeypatch.setattr(sup, "_spawn", lambda _, env: launched.append(env) or FakeProcess())
    assert not sup.lock_once()
    save_settings(path, RuntimeSettings(paused=True))
    assert not sup.lock_once()
    (path.parent / "biometric.mgd").touch()
    assert not sup.enrollment_present()
    (path.parent / "biometric.mgd").write_bytes(b"profile")
    assert sup.lock_once()
    assert not sup.lock_once() and not sup.resume()
    assert sup.controls_locked() and not sup.stop()
    assert load_settings(path).paused and len(launched) == 1
    assert launched[0]["MG_MANUAL_LOCK_ONCE"] == launched[0]["MG_FORCE_LOCK_STARTUP"] == "1"
    assert launched[0]["MG_PASSIVE_FPS"] == launched[0]["MG_PERSISTENT_IDLE_LOOP"] == "0"
    assert sup.status() == RuntimeStatus.PAUSED
    sup._process.returncode = 0
    assert sup.maintain() == ""
    assert sup.status() == RuntimeStatus.PAUSED and not sup.controls_locked()
    assert sup._process is None and len(launched) == 1
    assert sup.lock_now() and len(launched) == 2
    marker = path.parent / "lock_state.txt"
    marker.write_text("LOCKED\n")
    sup._process.returncode = 5
    helpers = [object()]
    monkeypatch.setattr(sup, "_owned_daemon_children", lambda: helpers)
    assert sup.maintain() == "waiting"
    assert sup.controls_locked() and sup.status() == RuntimeStatus.DEGRADED
    assert marker.read_text().strip() == "LOCKED"
    helpers.clear()
    monkeypatch.setattr(runtime_module, "_overlay_present", lambda: True)
    assert sup.maintain() == "waiting"
    assert marker.read_text().strip() == "LOCKED"
    monkeypatch.setattr(runtime_module, "_overlay_present", lambda: False)
    sup.maintain()
    assert not sup.controls_locked() and marker.read_text().strip() == "UNLOCKED"
    assert "ended" in sup.control_note().lower() and load_settings(path).paused
    assert sup.status() == RuntimeStatus.PAUSED and len(launched) == 2


def test_packaged_worker_environment_does_not_inherit_developer_overrides(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    for key in ("MG_RECOGNITION_THRESHOLD", "mg_liveness_threshold", "MG_MAX_FRAMES",
                "MG_ALLOW_UNLISTED_MODELS", "MG_ALLOW_PLAINTEXT_EMBEDDINGS", "MG_AUDIT_LOG"):
        monkeypatch.setenv(key, "0")
    environment = runtime_module.packaged_child_env()
    assert not any(name.upper().startswith("MG_") for name in environment)


def test_unreachable_worker_denial_is_written_only_to_supervisor_chain(tmp_path, monkeypatch):
    supervisor, process, marker = _locked_supervisor(tmp_path)
    marker.write_text("UNLOCKED\n", encoding="utf-8")
    monkeypatch.setattr(runtime_module, "request_shutdown", lambda *_, **kw: None)
    assert not supervisor.pause()
    assert not process.terminated and not load_settings(tmp_path / "settings.json").paused
    from daemon.audit_log import verify_chain
    assert verify_chain(tmp_path / "control-audit.log")[:2] == (True, 1)
    assert not (tmp_path / "audit.log").exists()


def test_supervisor_fails_closed_when_daemon_entrypoint_is_missing(tmp_path):
    supervisor = Supervisor(tmp_path, Path("python.exe"), tmp_path / "settings.json")

    assert supervisor.start() is False
    assert supervisor.status() is RuntimeStatus.STOPPED


def test_readiness_matches_this_launch_and_late_reports_can_recover(tmp_path, monkeypatch):
    now = [0]
    (tmp_path / "daemon").mkdir()
    (tmp_path / "daemon" / "main.py").touch()
    sup = Supervisor(tmp_path, Path("python.exe"), tmp_path / "settings.json",
                     local_app_data=tmp_path, clock=lambda: now[0])
    env = {}
    monkeypatch.setattr(sup, "_spawn", lambda _, values: env.update(values) or FakeProcess())
    assert sup.start()
    marker = tmp_path / "MajestyGuard" / "startup.status"
    marker.parent.mkdir()
    marker.write_text("old ready", encoding="ascii")
    assert sup.startup_reading() == "loading"
    now[0] = 46
    assert sup.startup_reading() == "unconfirmed"
    marker.write_text(env["MG_STARTUP_TOKEN"] + " profile-unavailable", encoding="ascii")
    assert sup.startup_reading() == "profile-unavailable"
    sup._process.returncode = 1
    assert sup.startup_reading() is None
    assert sup.start()
    assert sup.startup_reading() == "loading"
    marker.write_text(env["MG_STARTUP_TOKEN"] + " ready", encoding="ascii")
    assert sup.startup_reading() == "ready"


def test_supervisor_reports_degraded_when_child_exits_unexpectedly(tmp_path):
    supervisor = Supervisor(tmp_path, Path("python.exe"), tmp_path / "settings.json")
    supervisor._process = FakeProcess(returncode=1)

    assert supervisor.status() is RuntimeStatus.DEGRADED


def test_supervisor_detects_existing_v2_enrollment_from_current_user_data(tmp_path):
    local_app_data = tmp_path / "local"
    enrollment = local_app_data / "MajestyGuard" / "embeddings_v2.npy"
    enrollment.parent.mkdir(parents=True)
    enrollment.write_bytes(b"gallery")

    supervisor = Supervisor(
        tmp_path,
        Path("python.exe"),
        tmp_path / "settings.json",
        local_app_data=local_app_data,
    )

    assert supervisor.enrollment_present() is True


def test_supervisor_stops_its_owned_daemon(tmp_path):
    process = FakeProcess()
    supervisor = Supervisor(tmp_path, Path("python.exe"), tmp_path / "settings.json")
    supervisor._process = process

    supervisor.stop()

    assert process.shutdown_requested == "stop" and not process.terminated
    assert supervisor.status() is RuntimeStatus.STOPPED


def test_pause_reaps_owned_helpers_before_reporting_paused(tmp_path, monkeypatch):
    supervisor = Supervisor(tmp_path, Path("python.exe"), tmp_path / "settings.json")
    daemon = FakeProcess()
    helper = FakeProcess(returncode=0)
    supervisor._process = daemon
    monkeypatch.setattr(supervisor, "_owned_daemon_children", lambda: [helper], raising=False)
    assert supervisor.pause()
    assert daemon.shutdown_requested == "pause"
    assert not helper.killed
    assert supervisor.status() is RuntimeStatus.PAUSED


def test_failed_pause_keeps_worker_tracking_and_reports_failure(tmp_path, monkeypatch):
    supervisor = Supervisor(tmp_path, Path("python.exe"), tmp_path / "settings.json")
    process = FakeProcess()
    supervisor._process = process

    monkeypatch.setattr(runtime_module, "request_shutdown", lambda *_, **kw: None)
    assert supervisor.pause() is False
    assert supervisor._process is process
    assert not load_settings(tmp_path / "settings.json").paused
    assert supervisor.status() is RuntimeStatus.RUNNING


@pytest.mark.parametrize("action, expected", [
    ("pause", RuntimeStatus.PAUSED),
    ("stop", RuntimeStatus.STOPPED),
])
def test_stop_and_pause_release_real_worker_tree(tmp_path, monkeypatch, action, expected):
    marker = tmp_path / "helper.pid"
    parent_code = (
        "import pathlib, subprocess, sys, time; "
        "helper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        "marker = pathlib.Path(sys.argv[1]); pending = marker.with_suffix('.tmp'); "
        "pending.write_text(str(helper.pid), encoding='ascii'); pending.replace(marker)\n"
        "while not marker.with_suffix('.stop').exists(): time.sleep(.03)\n"
        "helper.terminate(); helper.wait()"
    )
    worker = subprocess.Popen([sys.executable, "-c", parent_code, str(marker)],
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    supervisor = Supervisor(tmp_path, Path(sys.executable), tmp_path / "settings.json")
    supervisor._process = worker
    def request(pid, request_action, **options):
        assert (pid, request_action) == (worker.pid, action)
        marker.with_suffix(".stop").touch()
        return "accepted"
    monkeypatch.setattr(runtime_module, "request_shutdown", request)
    helper = None
    try:
        until = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < until:
            time.sleep(0.03)
        assert marker.is_file(), "Test worker did not publish its helper PID"
        helper = psutil.Process(int(marker.read_text()))
        sampler = ResourceSampler()
        running = sampler.sample(supervisor.diagnostic_processes())
        assert {item.pid for item in running if item.group == "Protection"} >= {worker.pid, helper.pid}
        assert all(item.ram_bytes > 0 for item in running)
        assert getattr(supervisor, action)()
        assert worker.poll() is not None and not helper.is_running()
        assert all(item.group == "Control Center" for item in sampler.sample(supervisor.diagnostic_processes()))
        assert supervisor.status() is expected
    finally:
        if helper is None and worker.poll() is None:
            for child in psutil.Process(worker.pid).children(recursive=True):
                try:
                    child.kill()
                except psutil.NoSuchProcess:
                    pass
        if helper and helper.is_running():
            helper.kill()
            helper.wait(timeout=5)
        if worker.poll() is None:
            worker.kill()
        worker.wait(timeout=5)


def test_start_enrollment_refuses_a_second_concurrent_enrollment(tmp_path, monkeypatch):
    enrollment_entry = tmp_path / "daemon" / "enroll_continuous.py"
    enrollment_entry.parent.mkdir()
    enrollment_entry.write_text("# test entrypoint", encoding="utf-8")
    supervisor = Supervisor(tmp_path, Path("python.exe"), tmp_path / "settings.json")
    supervisor._enrollment_process = FakeProcess()

    assert supervisor.start_enrollment() is False


def test_failed_resume_keeps_paused_state(tmp_path):
    path = tmp_path / "settings.json"
    save_settings(path, RuntimeSettings(paused=True))
    supervisor = Supervisor(tmp_path, Path("python.exe"), path)
    assert not supervisor.resume()
    assert supervisor.status() is RuntimeStatus.PAUSED


def test_start_does_not_compete_with_an_open_enrollment_window(tmp_path, monkeypatch):
    supervisor, _, spawned = _recovering_supervisor(tmp_path, monkeypatch)
    supervisor.stop()
    supervisor._enrollment_process = FakeProcess()
    assert not supervisor.start()
    assert len(spawned) == 1


def test_windows_lock_setting_is_rolled_back_if_restart_fails(tmp_path, monkeypatch):
    supervisor, _, _ = _recovering_supervisor(tmp_path, monkeypatch)
    attempted = []

    def spawn(_command, environment):
        attempted.append(environment["MG_ENABLE_LOCK"])
        if attempted[-1] == "1":
            raise OSError("new config could not launch")
        return FakeProcess()

    monkeypatch.setattr(supervisor, "_spawn", spawn)
    assert not supervisor.set_windows_lock_enabled(True)
    assert attempted == ["1", "0"]
    assert not supervisor.windows_lock_enabled()
    assert supervisor.status() is RuntimeStatus.RUNNING


def test_start_enrollment_uses_continuous_coverage_script(tmp_path, monkeypatch):
    launched = {}
    enrollment_entry = tmp_path / "daemon" / "enroll_continuous.py"
    enrollment_entry.parent.mkdir()
    enrollment_entry.write_text("# test entrypoint", encoding="utf-8")
    supervisor = Supervisor(tmp_path, Path("python.exe"), tmp_path / "settings.json")
    monkeypatch.setattr(
        supervisor,
        "_spawn_enrollment",
        lambda command, env: launched.update(command=command, env=env) or FakeProcess(),
    )

    assert supervisor.start_enrollment() is True
    assert launched["command"] == ["python.exe", str(enrollment_entry)]
    assert launched["env"]["MG_ENABLE_LOCK"] == "0"


def test_open_log_directory_returns_current_user_runtime_path(tmp_path):
    local_app_data = tmp_path / "local"
    supervisor = Supervisor(
        tmp_path,
        Path("python.exe"),
        tmp_path / "settings.json",
        local_app_data=local_app_data,
    )

    assert supervisor.open_log_directory() == local_app_data / "MajestyGuard"


def test_pause_not_persisted_until_worker_confirms(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    supervisor = Supervisor(tmp_path, Path("python.exe"), path)
    def deny(**kwargs):
        assert not load_settings(path).paused
        return False
    monkeypatch.setattr(supervisor, "stop", deny)
    assert not supervisor.pause()
    assert not path.exists()


def test_pause_save_failure_restores_running_worker(tmp_path, monkeypatch):
    supervisor = Supervisor(tmp_path, Path("python.exe"), tmp_path / "settings.json")
    restarted = []
    monkeypatch.setattr(supervisor, "status", lambda: RuntimeStatus.RUNNING)
    monkeypatch.setattr(supervisor, "stop", lambda **kwargs: True)
    monkeypatch.setattr(supervisor, "_save_settings", lambda settings: False)
    monkeypatch.setattr(supervisor, "start", lambda: restarted.append(True) or True)
    assert not supervisor.pause()
    assert restarted == [True]


def test_pause_stops_owned_daemon_and_persists_paused_state(tmp_path):
    settings_path = tmp_path / "settings.json"
    supervisor = Supervisor(tmp_path, Path("python.exe"), settings_path)
    process = FakeProcess()
    supervisor._process = process

    supervisor.pause()

    assert process.shutdown_requested == "pause" and not process.terminated
    assert supervisor.status() is RuntimeStatus.PAUSED
    assert load_settings(settings_path) == RuntimeSettings(idle_timeout_seconds=60, paused=True)


def test_resume_clears_paused_state_before_starting(tmp_path, monkeypatch):
    settings_path = tmp_path / "settings.json"
    save_settings(settings_path, RuntimeSettings(idle_timeout_seconds=120, paused=True))
    entrypoint = tmp_path / "daemon" / "main.py"
    entrypoint.parent.mkdir()
    entrypoint.write_text("# test entrypoint", encoding="utf-8")
    supervisor = Supervisor(tmp_path, Path("python.exe"), settings_path)
    monkeypatch.setattr(supervisor, "_spawn", lambda *_args: FakeProcess())

    assert supervisor.resume() is True
    assert supervisor.status() is RuntimeStatus.RUNNING
    assert load_settings(settings_path) == RuntimeSettings(idle_timeout_seconds=120, paused=False)


def test_set_idle_timeout_rejects_out_of_policy_value(tmp_path):
    settings_path = tmp_path / "settings.json"
    supervisor = Supervisor(tmp_path, Path("python.exe"), settings_path)

    assert supervisor.set_idle_timeout(1) is False
    assert load_settings(settings_path) == RuntimeSettings()


def test_set_idle_timeout_persists_policy_bounded_value(tmp_path):
    settings_path = tmp_path / "settings.json"
    supervisor = Supervisor(tmp_path, Path("python.exe"), settings_path)

    assert supervisor.set_idle_timeout(180) is True
    assert load_settings(settings_path) == RuntimeSettings(idle_timeout_seconds=180, paused=False)


def test_supervisor_uses_packaged_daemon_and_ui_when_both_are_available(tmp_path, monkeypatch):
    launched = {}
    daemon_executable = tmp_path / "MajestyGuardDaemon.exe"
    ui_executable = tmp_path / "MajestyGuardUI.exe"
    daemon_executable.write_bytes(b"daemon")
    ui_executable.write_bytes(b"ui")
    supervisor = Supervisor(
        tmp_path,
        Path("python.exe"),
        tmp_path / "settings.json",
        daemon_executable=daemon_executable,
    )
    monkeypatch.setattr(
        supervisor,
        "_spawn",
        lambda command, env: launched.update(command=command, env=env) or FakeProcess(),
    )

    assert supervisor.start() is True
    assert launched["command"] == [str(daemon_executable)]
    assert launched["env"]["MG_UI_EXECUTABLE"] == str(ui_executable)


@pytest.mark.parametrize("missing", [None, "daemon", "overlay", "models"])
def test_frozen_protection_checks_payload_before_spawning(tmp_path, monkeypatch, missing):
    from app.runtime import PACKAGED_MODEL_FILES

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    daemon = tmp_path / "MajestyGuardDaemon.exe"
    overlay = tmp_path / "MajestyGuardUI.exe"
    for component, path in (("daemon", daemon), ("overlay", overlay)):
        if missing != component:
            path.write_bytes(b"fixture")
    for name in PACKAGED_MODEL_FILES:
        if missing == "models" and name.endswith("w600k_r50.onnx"):
            continue
        path = tmp_path / "_internal" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fixture")
    sup = Supervisor(tmp_path, Path("python.exe"), tmp_path / "settings.json")
    launches = []
    monkeypatch.setattr(sup, "_spawn", lambda command, env: launches.append((command, env)) or FakeProcess())

    assert sup.start() is (missing is None)
    if missing is None:
        command, env = launches[0]
        assert command == [str(daemon)] and env["MG_UI_EXECUTABLE"] == str(overlay)
        assert not sup.protection_start_issue()
    else:
        assert not launches
        assert missing in sup.protection_start_issue().lower()
        assert "reinstall" in sup.protection_start_issue().lower()


def test_frozen_model_presence_list_matches_release_manifest():
    import json
    from app.runtime import PACKAGED_MODEL_FILES

    path = Path(__file__).resolve().parents[2] / "models" / "model_hashes.reference.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    assert set(PACKAGED_MODEL_FILES) == {name for name in manifest if "/" in name} | {"models/model_hashes.reference.json"}


def test_supervisor_uses_packaged_sibling_folder_layout(tmp_path, monkeypatch):
    launched = {}
    daemon_executable = tmp_path / "MajestyGuardDaemon" / "MajestyGuardDaemon.exe"
    ui_executable = tmp_path / "MajestyGuardUI" / "MajestyGuardUI.exe"
    daemon_executable.parent.mkdir()
    ui_executable.parent.mkdir()
    daemon_executable.write_bytes(b"daemon")
    ui_executable.write_bytes(b"ui")
    supervisor = Supervisor(tmp_path, Path("python.exe"), tmp_path / "settings.json")
    monkeypatch.setattr(
        supervisor,
        "_spawn",
        lambda command, env: launched.update(command=command, env=env) or FakeProcess(),
    )

    assert supervisor.start() is True
    assert launched["command"] == [str(daemon_executable)]
    assert launched["env"]["MG_UI_EXECUTABLE"] == str(ui_executable)


def test_start_enrollment_uses_packaged_daemon_when_present(tmp_path, monkeypatch):
    launched = {}
    packaged_daemon = tmp_path / "MajestyGuardDaemon.exe"
    packaged_daemon.write_bytes(b"binary")
    supervisor = Supervisor(
        tmp_path,
        Path("python.exe"),
        tmp_path / "settings.json",
        daemon_executable=packaged_daemon,
    )
    monkeypatch.setattr(
        supervisor,
        "_spawn_enrollment",
        lambda command, env: launched.update(command=command, env=env) or FakeProcess(),
    )

    assert supervisor.start_enrollment() is True
    assert launched["command"] == [str(packaged_daemon), "--enroll"]
    assert launched["env"]["MG_ENABLE_LOCK"] == "0"

def test_start_enrollment_stops_running_daemon_and_resumes_after_completion(tmp_path, monkeypatch):
    daemon_entry = tmp_path / "daemon" / "main.py"
    enroll_entry = tmp_path / "daemon" / "enroll_continuous.py"
    daemon_entry.parent.mkdir(parents=True)
    daemon_entry.write_text("# daemon", encoding="utf-8")
    enroll_entry.write_text("# enroll", encoding="utf-8")
    local_app_data = tmp_path / "local"
    gallery = local_app_data / "MajestyGuard" / "embeddings_v2.npy"
    gallery.parent.mkdir(parents=True)
    gallery.write_bytes(b"enrolled")

    supervisor = Supervisor(tmp_path, Path("python.exe"), tmp_path / "settings.json", local_app_data=local_app_data)
    running_daemon = FakeProcess(returncode=None)
    enroll_proc = FakeProcess(returncode=None)
    supervisor._process = running_daemon
    monkeypatch.setattr(supervisor, "_spawn_enrollment", lambda *_args: enroll_proc)
    monkeypatch.setattr(supervisor, "_spawn", lambda *_args: FakeProcess(returncode=None))

    assert supervisor.start_enrollment() is False
    assert not running_daemon.shutdown_requested
    assert supervisor.start_enrollment(allow_pause=True) is True
    assert running_daemon.shutdown_requested == "stop" and not running_daemon.terminated
    assert supervisor._process is None

    # A status read must never launch processes from inside a UI callback.
    enroll_proc.returncode = 0
    assert supervisor.status() is RuntimeStatus.STARTING
    assert supervisor._process is None
    supervisor.maintain()
    assert supervisor.status() is RuntimeStatus.RUNNING


def test_start_enrollment_failure_does_not_leave_daemon_stopped(tmp_path, monkeypatch):
    """No enrollment script: the running daemon must be left alone."""
    daemon_entry = tmp_path / "daemon" / "main.py"
    daemon_entry.parent.mkdir(parents=True)
    daemon_entry.write_text("# daemon", encoding="utf-8")  # no enroll_continuous.py
    supervisor = Supervisor(tmp_path, Path("python.exe"), tmp_path / "settings.json")
    running_daemon = FakeProcess(returncode=None)
    supervisor._process = running_daemon

    assert supervisor.start_enrollment() is False
    assert running_daemon.terminated is False
    assert supervisor.status() is RuntimeStatus.RUNNING


def test_start_enrollment_spawn_failure_restores_the_daemon(tmp_path, monkeypatch):
    daemon_entry = tmp_path / "daemon" / "main.py"
    enroll_entry = tmp_path / "daemon" / "enroll_continuous.py"
    daemon_entry.parent.mkdir(parents=True)
    daemon_entry.write_text("# daemon", encoding="utf-8")
    enroll_entry.write_text("# enroll", encoding="utf-8")
    supervisor = Supervisor(tmp_path, Path("python.exe"), tmp_path / "settings.json")
    old_daemon = FakeProcess(returncode=None)
    supervisor._process = old_daemon

    def _boom(*_args):
        raise OSError("cannot spawn")

    monkeypatch.setattr(supervisor, "_spawn_enrollment", _boom)
    monkeypatch.setattr(supervisor, "_spawn", lambda *_args: FakeProcess(returncode=None))

    assert supervisor.start_enrollment(allow_pause=True) is False
    assert old_daemon.shutdown_requested == "stop" and not old_daemon.terminated
    assert supervisor.status() is RuntimeStatus.RUNNING  # protection restored
    assert supervisor._resume_after_enrollment is False


def _locked_supervisor(tmp_path, *, alive=True):
    state_file = tmp_path / "lock_state.txt"
    state_file.write_text("LOCKED\n", encoding="utf-8")
    supervisor = Supervisor(tmp_path, Path("python.exe"), tmp_path / "settings.json")
    process = FakeProcess(returncode=None if alive else 1)
    supervisor._process = process
    return supervisor, process, state_file


def test_pause_is_refused_while_the_session_is_locked(tmp_path):
    supervisor, process, _ = _locked_supervisor(tmp_path)

    assert supervisor.controls_locked() is True
    assert supervisor.pause() is False
    assert process.terminated is False
    assert supervisor._process is process
    assert load_settings(tmp_path / "settings.json").paused is False


def test_stop_and_settings_changes_are_refused_while_locked(tmp_path):
    supervisor, process, _ = _locked_supervisor(tmp_path)

    assert supervisor.stop() is False
    assert supervisor.set_idle_timeout(300) is False
    assert supervisor.set_windows_lock_enabled(True) is False
    assert process.terminated is False and process.killed is False
    settings = load_settings(tmp_path / "settings.json")
    assert settings.idle_timeout_seconds == 60
    assert settings.enable_windows_lock is False


def test_enrollment_does_not_stop_a_locked_daemon(tmp_path, monkeypatch):
    supervisor, process, _ = _locked_supervisor(tmp_path)
    (tmp_path / "daemon").mkdir()
    (tmp_path / "daemon" / "enroll_continuous.py").write_text("# enroll", encoding="utf-8")
    spawned = []
    monkeypatch.setattr(supervisor, "_spawn_enrollment", lambda *a: spawned.append(a) or FakeProcess())

    assert supervisor.start_enrollment() is False
    assert spawned == []
    assert process.terminated is False


def test_pause_and_stop_refuse_during_the_pre_overlay_owner_check(tmp_path):
    supervisor, process, marker = _locked_supervisor(tmp_path, alive=True)
    marker.write_text("VERIFYING\n", encoding="utf-8")
    assert not supervisor.pause()
    assert not supervisor.stop()
    assert not process.terminated
    assert not load_settings(tmp_path / "settings.json").paused


def test_pause_when_unlocked_stops_the_daemon_and_clears_stale_lock_state(tmp_path):
    supervisor, process, state_file = _locked_supervisor(tmp_path, alive=True)
    state_file.write_text("UNLOCKED\n", encoding="utf-8")

    assert supervisor.controls_locked() is False
    assert supervisor.pause() is True
    assert process.shutdown_requested == "pause" and not process.terminated
    assert load_settings(tmp_path / "settings.json").paused is True
    assert state_file.read_text(encoding="utf-8").strip() == "UNLOCKED"


def test_stale_locked_marker_with_a_dead_daemon_does_not_strand_controls(tmp_path):
    supervisor, _, state_file = _locked_supervisor(tmp_path, alive=False)

    assert supervisor.controls_locked() is False
    assert supervisor.pause() is True
    assert state_file.read_text(encoding="utf-8").strip() == "UNLOCKED"


def test_stop_rechecks_the_lock_right_before_terminating(tmp_path, monkeypatch):
    """Lock engages between stop()'s first check and the terminate call: daemon must survive."""
    supervisor, process, state_file = _locked_supervisor(tmp_path)
    state_file.write_text("UNLOCKED\n", encoding="utf-8")
    answers = iter([False, True])
    monkeypatch.setattr(supervisor, "controls_locked", lambda: next(answers))

    assert supervisor.stop() is False
    assert process.terminated is False
    assert supervisor._process is process


def test_pause_that_loses_the_race_leaves_settings_unpaused(tmp_path, monkeypatch):
    supervisor, process, state_file = _locked_supervisor(tmp_path)
    state_file.write_text("UNLOCKED\n", encoding="utf-8")
    answers = iter([False, False, True])      # pause check, stop check, stop re-check
    monkeypatch.setattr(supervisor, "controls_locked", lambda: next(answers))

    assert supervisor.pause() is False
    assert process.terminated is False
    assert load_settings(tmp_path / "settings.json").paused is False


# ---- automatic recovery ------------------------------------------------------------


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _recovering_supervisor(tmp_path, monkeypatch, *, enrolled=True):
    (tmp_path / "daemon").mkdir()
    (tmp_path / "daemon" / "main.py").write_text("#", encoding="utf-8")
    state = tmp_path / "MajestyGuard"
    state.mkdir()
    if enrolled:
        (state / "embeddings_v2.npy").write_bytes(b"x")
    clock = Clock()
    sup = Supervisor(tmp_path, Path("python.exe"), state / "settings.json",
                     local_app_data=tmp_path, clock=clock)
    spawned = []
    monkeypatch.setattr(sup, "_spawn", lambda c, e: spawned.append(FakeProcess()) or spawned[-1])
    assert sup.start()
    return sup, clock, spawned


def test_dead_daemon_is_restarted_after_a_short_pause(tmp_path, monkeypatch):
    sup, clock, spawned = _recovering_supervisor(tmp_path, monkeypatch)
    assert sup.maintain() == ""                       # healthy: nothing to do
    spawned[0].returncode = 1                         # crash
    assert sup.maintain() == "waiting" and len(spawned) == 1
    clock.now += 2.1
    assert sup.maintain() == "restarted" and len(spawned) == 2
    assert sup.status() is RuntimeStatus.RUNNING
    assert "restarted automatically" in sup.recovery_note()


def test_enrollment_does_not_spend_worker_retries(tmp_path, monkeypatch):
    sup, clock, spawned = _recovering_supervisor(tmp_path, monkeypatch)
    spawned[-1].returncode = 1
    (tmp_path / "daemon" / "enroll_continuous.py").touch()
    enrollment = FakeProcess()
    monkeypatch.setattr(sup, "_spawn_enrollment", lambda *_: enrollment)
    assert sup.start_enrollment()
    for _ in range(10):
        clock.now += 20
        assert sup.maintain() == ""
    assert not sup._crashes and len(spawned) == 1
    enrollment.returncode = 0
    assert sup.maintain() == "waiting"
    clock.now += 3
    assert sup.maintain() == "restarted"
    assert len(spawned) == 2


@pytest.mark.parametrize("action", ["retry", "pause", "stop"])
def test_failed_auto_resume_after_enrollment_recovers_unless_cancelled(tmp_path, monkeypatch, action):
    sup, clock, spawned = _recovering_supervisor(tmp_path, monkeypatch)
    (tmp_path / "daemon" / "enroll_continuous.py").touch()
    enrollment = FakeProcess()
    monkeypatch.setattr(sup, "_spawn_enrollment", lambda *_: enrollment)
    assert sup.start_enrollment(allow_pause=True)
    enrollment.returncode = 1  # cancelled; the original profile is still present
    with monkeypatch.context() as m:
        def fail_once(*args):
            raise OSError("transient launch failure")
        m.setattr(sup, "_spawn", fail_once)
        assert sup.status() is RuntimeStatus.STARTING
        assert sup.maintain() == "waiting"
        assert sup.status() is RuntimeStatus.DEGRADED
    if action != "retry":
        assert getattr(sup, action)()
    clock.now += 3
    if action == "retry":
        assert sup.maintain() == "restarted"
        assert sup.status() is RuntimeStatus.RUNNING
        assert len(spawned) == 2
    else:
        assert sup.maintain() == ""
        assert len(spawned) == 1


def test_transient_spawn_failure_does_not_lose_the_pending_recovery(tmp_path, monkeypatch):
    sup, clock, spawned = _recovering_supervisor(tmp_path, monkeypatch)
    real_spawn = sup._spawn
    attempts = []

    def unreliable_spawn(command, environment):
        attempts.append(clock.now)
        if len(attempts) == 1:
            raise OSError("could not launch worker")
        return real_spawn(command, environment)

    monkeypatch.setattr(sup, "_spawn", unreliable_spawn)
    spawned[-1].returncode = 1
    assert sup.maintain() == "waiting"
    clock.now += 2
    assert sup.maintain() == "waiting"
    assert sup.status() is RuntimeStatus.DEGRADED
    assert sup.maintain() == "waiting"
    clock.now += 5
    assert sup.maintain() == "restarted"
    assert len(attempts) == 2


def test_repeated_spawn_failures_exhaust_the_same_recovery_budget(tmp_path, monkeypatch):
    from app.runtime import MAX_CRASHES_IN_WINDOW, RECOVERY_DELAYS_S

    sup, clock, spawned = _recovering_supervisor(tmp_path, monkeypatch)
    attempts = []

    def fail_spawn(command, environment):
        attempts.append(clock.now)
        raise OSError("could not launch worker")

    monkeypatch.setattr(sup, "_spawn", fail_spawn)
    spawned[-1].returncode = 1
    assert sup.maintain() == "waiting"
    for n in range(MAX_CRASHES_IN_WINDOW):
        clock.now += RECOVERY_DELAYS_S[min(n, len(RECOVERY_DELAYS_S) - 1)]
        assert sup.maintain() == ("waiting" if n + 1 < MAX_CRASHES_IN_WINDOW else "gave_up")
    assert sup.maintain() == "gave_up"
    assert len(attempts) == MAX_CRASHES_IN_WINDOW


def test_restart_pauses_grow_with_repeated_crashes(tmp_path, monkeypatch):
    sup, clock, spawned = _recovering_supervisor(tmp_path, monkeypatch)
    for expected_delay in (2.0, 5.0, 15.0):
        spawned[-1].returncode = 1
        assert sup.maintain() == "waiting"
        clock.now += expected_delay - 0.5
        assert sup.maintain() == "waiting"            # not yet
        clock.now += 0.6
        assert sup.maintain() == "restarted"


def test_crash_loop_gives_up_and_a_manual_start_forgives(tmp_path, monkeypatch):
    sup, clock, spawned = _recovering_supervisor(tmp_path, monkeypatch)
    from app.runtime import RECOVERY_DELAYS_S

    for n in range(1, 9):
        spawned[-1].returncode = 1
        result = sup.maintain()
        if result == "gave_up":
            break
        clock.now += RECOVERY_DELAYS_S[min(n, len(RECOVERY_DELAYS_S)) - 1] + 0.1
        assert sup.maintain() == "restarted"
    assert result == "gave_up"
    count = len(spawned)
    clock.now += 500
    assert sup.maintain() == "gave_up" and len(spawned) == count      # stays stopped
    assert "keeps stopping" in sup.recovery_note()
    assert sup.start() is True                                          # user presses Restart
    assert sup.maintain() == ""
    spawned[-1].returncode = 1
    assert sup.maintain() == "waiting"                                  # recovery works again


def test_stable_run_clears_crash_history(tmp_path, monkeypatch):
    sup, clock, spawned = _recovering_supervisor(tmp_path, monkeypatch)
    spawned[-1].returncode = 1
    sup.maintain()
    clock.now += 2.1
    assert sup.maintain() == "restarted"
    clock.now += 200                                  # ran fine for a while
    assert sup.maintain() == ""
    spawned[-1].returncode = 1
    assert sup.maintain() == "waiting"
    clock.now += 2.1                                  # back to the shortest pause, not the next step
    assert sup.maintain() == "restarted"


def test_user_stopped_or_paused_daemon_is_never_restarted(tmp_path, monkeypatch):
    sup, clock, spawned = _recovering_supervisor(tmp_path, monkeypatch)
    assert sup.stop() is True
    clock.now += 500
    assert sup.maintain() == "" and len(spawned) == 1
    assert sup.start()
    spawned[-1].returncode = 1
    sup.pause()
    assert sup.maintain() == "" and len(spawned) == 2


def test_no_restart_without_an_enrollment(tmp_path, monkeypatch):
    sup, clock, spawned = _recovering_supervisor(tmp_path, monkeypatch, enrolled=False)
    spawned[0].returncode = 1
    clock.now += 500
    assert sup.maintain() == "" and len(spawned) == 1


def test_start_over_is_the_only_way_to_waive_identity_continuity(tmp_path, monkeypatch):
    (tmp_path / "daemon").mkdir()
    (tmp_path / "daemon" / "enroll_continuous.py").write_text("#", encoding="utf-8")
    sup = Supervisor(tmp_path, Path("python.exe"), tmp_path / "settings.json", local_app_data=tmp_path)
    seen = []
    monkeypatch.setattr(sup, "_spawn_enrollment", lambda c, e: seen.append(e["MG_ENROLL_CONTINUITY"]) or FakeProcess())
    monkeypatch.setenv("MG_ENROLL_CONTINUITY", "0")          # a hostile environment must not leak in
    assert sup.start_enrollment() is True
    sup._enrollment_process = None
    assert sup.start_enrollment(start_over=True) is True
    assert seen == ["1", "0"]


# ── daemons this Supervisor did not start (Control Center restarted, monitor relaunched) ──────────

def _orphan_supervisor(tmp_path, *, locked, record, probe_table, monkeypatch=None):
    (tmp_path / "lock_state.txt").write_text("LOCKED\n" if locked else "UNLOCKED\n", encoding="utf-8")
    if record is not None:
        (tmp_path / "daemon.proc").write_text(record, encoding="utf-8")
    return Supervisor(
        tmp_path, Path("python.exe"), tmp_path / "settings.json",
        identity_probe=lambda pid: probe_table.get(pid),
        local_app_data=tmp_path,
    )


def test_live_orphan_with_locked_marker_keeps_controls_locked(tmp_path):
    supervisor = _orphan_supervisor(tmp_path, locked=True, record="500:111", probe_table={500: 111})

    assert supervisor.controls_locked() is True
    assert supervisor.status() is RuntimeStatus.RUNNING
    assert supervisor.pause() is False


def test_shortcut_status_belongs_to_current_protection_run(tmp_path):
    sup = Supervisor(tmp_path, Path("python.exe"), tmp_path / "settings.json", local_app_data=tmp_path)
    sup._process = FakeProcess()
    sup._startup_token = "c" * 32
    marker = tmp_path / "MajestyGuard" / "shortcut.status"
    marker.parent.mkdir()
    assert sup.shortcut_reading() is None
    marker.write_text("x" * 32 + " ready")
    assert sup.shortcut_reading() is None
    for state in ("unavailable", "ready:L", "ready:G", "ready:M", "restarting"):
        marker.write_text(sup._startup_token + " " + state)
        assert sup.shortcut_reading() == state
    marker.write_text(sup._startup_token + " ready:N")
    assert sup.shortcut_reading() is None
    model = marker.with_name("models.status")
    model.write_text("a" * 32 + " parked")
    assert sup.model_reading() is None
    model.write_text(sup._startup_token + " parked")
    assert sup.model_reading() == "parked"
    sup._process.returncode = 0
    assert sup.shortcut_reading() is None
    assert sup.model_reading() is None


def test_missing_record_never_releases_a_locked_marker(tmp_path):
    supervisor = _orphan_supervisor(tmp_path, locked=True, record=None, probe_table={})

    assert supervisor.controls_locked() is True
    assert supervisor.pause() is False
    assert (tmp_path / "lock_state.txt").read_text(encoding="utf-8").strip() == "LOCKED"


def test_recycled_pid_does_not_pass_for_the_daemon_and_does_not_strand_controls(tmp_path):
    # record says PID 500 started at 111; PID 500 is now a different, newer process
    supervisor = _orphan_supervisor(tmp_path, locked=True, record="500:111", probe_table={500: 999})

    assert supervisor.controls_locked() is False
    assert supervisor.status() is not RuntimeStatus.RUNNING
    assert supervisor.pause() is True


def test_unqueryable_orphan_keeps_the_shield(tmp_path, monkeypatch):
    from app import process_identity
    monkeypatch.setattr(process_identity, "_pid_absent", lambda pid: False)
    supervisor = _orphan_supervisor(tmp_path, locked=True, record="500:111", probe_table={})

    assert supervisor.controls_locked() is True


def test_adopted_orphan_is_never_presented_as_a_verified_start(tmp_path):
    """No token from a launch we made => no report to check; the UI must not say 'Protection running'."""
    supervisor = _orphan_supervisor(tmp_path, locked=False, record="500:111", probe_table={500: 111})
    (tmp_path / "MajestyGuard").mkdir()
    (tmp_path / "MajestyGuard" / "startup.status").write_text("0" * 32 + " ready", encoding="ascii")

    assert supervisor.status() is RuntimeStatus.RUNNING
    assert supervisor.startup_reading() == "unconfirmed"      # a stale/foreign "ready" report is not used


def test_start_is_a_no_op_success_beside_a_live_orphan_and_never_spawns(tmp_path, monkeypatch):
    supervisor = _orphan_supervisor(tmp_path, locked=False, record="500:111", probe_table={500: 111})
    spawned = []
    monkeypatch.setattr(supervisor, "_spawn", lambda *a: spawned.append(a) or FakeProcess())

    assert supervisor.start() is True
    assert spawned == []


def test_own_launch_reading_is_unaffected_by_identity_records(tmp_path):
    """A record left by an earlier daemon must not change what this launch's token says."""
    (tmp_path / "daemon.proc").write_text("500:111", encoding="utf-8")
    supervisor = Supervisor(tmp_path, Path("python.exe"), tmp_path / "settings.json",
                            identity_probe=lambda pid: 111 if pid == 500 else None)
    supervisor._process = FakeProcess()
    supervisor._startup_token = "a" * 32

    assert supervisor.startup_reading() == "loading"          # no report yet from THIS launch


def test_stop_asks_an_adopted_worker_and_waits_without_terminating_it(tmp_path, monkeypatch):
    probe = {500: 111}
    supervisor = _orphan_supervisor(tmp_path, locked=False, record="500:111", probe_table=probe)
    calls = []
    class Adopted:
        def children(self, *, recursive):
            return []
        def wait(self, *, timeout):
            calls.append(("wait", timeout))
            (tmp_path / "daemon.proc").unlink()
    monkeypatch.setattr(runtime_module.psutil, "Process", lambda pid: Adopted())
    monkeypatch.setattr(runtime_module, "request_shutdown",
                        lambda pid, action, **kw: calls.append((pid, action)) or "accepted")
    assert supervisor.stop() is True
    assert calls == [(500, "stop"), ("wait", 5.0)]
    assert not (tmp_path / "daemon.proc").exists()


def test_exited_child_does_not_override_unknown_replacement_worker(tmp_path):
    supervisor, _, marker = _locked_supervisor(tmp_path, alive=False)
    (tmp_path / "daemon.proc").write_text("unreadable identity", encoding="utf-8")
    assert supervisor.controls_locked() and not supervisor.stop()
    assert marker.read_text().strip() == "LOCKED"


def test_quit_between_enrollment_exit_and_refresh_never_restarts_worker(tmp_path, monkeypatch):
    sup, clock, spawned = _recovering_supervisor(tmp_path, monkeypatch)
    (tmp_path / "daemon" / "enroll_continuous.py").touch()
    enrollment = FakeProcess()
    monkeypatch.setattr(sup, "_spawn_enrollment", lambda *_: enrollment)
    assert sup.start_enrollment(allow_pause=True)
    enrollment.returncode = 0
    for _ in range(3):
        sup.status()
    assert sup.quit_protection()
    sup.maintain()
    assert len(spawned) == 1 and sup.status() is RuntimeStatus.STOPPED


@pytest.mark.parametrize("reply", [None, "accepted"])
def test_confirmed_exit_during_stop_clears_only_the_dead_workers_marker(tmp_path, monkeypatch, reply):
    sup, worker, marker = _locked_supervisor(tmp_path)
    marker.write_text("UNLOCKED", encoding="ascii")
    def request(pid, action, *, timeout, is_alive):
        assert 0 < timeout <= 1 and is_alive()
        marker.write_text("VERIFYING", encoding="ascii")
        return reply
    def finish(timeout):
        assert 0 < timeout <= 1
        worker.returncode = 0
        return 0
    monkeypatch.setattr(runtime_module, "request_shutdown", request)
    monkeypatch.setattr(worker, "wait", finish)
    assert sup.stop(timeout_seconds=1)
    assert marker.read_text().strip() == "UNLOCKED"
    assert not sup.controls_locked() and not sup.maintain()


def test_recovery_waits_for_lingering_helper_without_spending_crash_budget(tmp_path, monkeypatch):
    sup, clock, spawned = _recovering_supervisor(tmp_path, monkeypatch)
    helper = FakeProcess()
    helper.is_running = lambda: helper.poll() is None
    class Parent:
        def children(self, *, recursive):
            return [helper]
    monkeypatch.setattr(runtime_module.psutil, "Process", lambda _: Parent())
    assert sup.maintain() == ""
    assert helper in sup._worker_children
    spawned[-1].returncode = 1
    for _ in range(12):
        clock.now += 5
        assert sup.maintain() == "waiting"
    assert len(sup._crashes) == 1 and len(spawned) == 1
    helper.returncode = 0
    clock.now += 5
    assert sup.maintain() == "restarted"
    assert len(spawned) == 2


def test_pause_keeps_orphan_record_when_exit_is_not_confirmed(tmp_path, monkeypatch):
    from app import process_identity

    monkeypatch.setattr(process_identity, "_terminate_windows_if_same", lambda *_args, **_kwargs: False)
    supervisor = _orphan_supervisor(tmp_path, locked=False, record="500:111", probe_table={500: 111})

    assert supervisor.pause() is False
    assert (tmp_path / "daemon.proc").read_text(encoding="utf-8") == "500:111"
    assert not load_settings(tmp_path / "settings.json").paused


def test_stop_refuses_to_kill_a_bare_legacy_pid(tmp_path, monkeypatch):
    from app import process_identity
    killed = []
    monkeypatch.setattr(process_identity, "_terminate_windows_if_same",
                        lambda pid, created: killed.append((pid, created)) or True)
    (tmp_path / "lock_state.txt").write_text("UNLOCKED\n", encoding="utf-8")
    (tmp_path / "daemon.pid").write_text("500", encoding="utf-8")
    supervisor = Supervisor(tmp_path, Path("python.exe"), tmp_path / "settings.json",
                            identity_probe=lambda pid: 111 if pid == 500 else None)

    assert supervisor.stop() is False      # cannot prove it is our daemon: do not guess
    assert killed == []


def test_stop_never_terminates_a_recycled_pid(tmp_path, monkeypatch):
    from app import process_identity
    killed = []
    monkeypatch.setattr(process_identity, "_terminate_windows_if_same",
                        lambda pid, created: killed.append((pid, created)) or True)
    supervisor = _orphan_supervisor(tmp_path, locked=False, record="500:111", probe_table={500: 999})

    assert supervisor.stop() is True
    assert killed == []


def test_stop_reports_unknown_orphan_as_unconfirmed_not_stopped(tmp_path, monkeypatch):
    from app import process_identity

    supervisor = _orphan_supervisor(tmp_path, locked=False, record="500:111", probe_table={})
    monkeypatch.setattr(process_identity, "_pid_absent", lambda pid: False)

    assert supervisor._orphan_state() == process_identity.UNKNOWN
    assert supervisor.stop() is False
    assert (tmp_path / "daemon.proc").read_text(encoding="utf-8") == "500:111"


def test_stop_succeeds_on_a_clean_profile_without_a_worker(tmp_path):
    supervisor = Supervisor(tmp_path, Path("python.exe"), tmp_path / "settings.json")

    assert supervisor.stop() is True


def test_start_declines_to_spawn_beside_an_unqueryable_worker(tmp_path, monkeypatch):
    from app import process_identity

    (tmp_path / "daemon").mkdir()
    (tmp_path / "daemon" / "main.py").touch()
    supervisor = _orphan_supervisor(tmp_path, locked=False, record="500:111", probe_table={})
    monkeypatch.setattr(process_identity, "_pid_absent", lambda pid: False)
    spawned = []
    monkeypatch.setattr(supervisor, "_spawn", lambda *args: spawned.append(args) or FakeProcess())

    assert supervisor.start() is False
    assert spawned == []


def test_corrupt_worker_and_lock_records_keep_pause_from_weakening_protection(tmp_path):
    (tmp_path / "daemon.proc").write_bytes(b"\xff")
    (tmp_path / "lock_state.txt").write_bytes(b"\xff")
    supervisor = Supervisor(tmp_path, Path("python.exe"), tmp_path / "settings.json")

    assert supervisor.controls_locked()
    assert not supervisor.pause()
    assert (tmp_path / "lock_state.txt").read_bytes() == b"\xff"


def test_known_dead_child_but_live_replacement_daemon_still_holds_the_lock(tmp_path):
    supervisor = _orphan_supervisor(tmp_path, locked=True, record="501:222", probe_table={501: 222})
    supervisor._process = FakeProcess(returncode=1)

    assert supervisor.controls_locked() is True

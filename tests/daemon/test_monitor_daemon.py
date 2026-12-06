"""Tests for the lightweight monitor daemon (mg_monitor.py)."""
import ast
import importlib.util
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
DAEMON = ROOT / "daemon"

BANNED_MODULES = {
    "numpy", "cv2", "insightface", "mediapipe", "onnxruntime",
    "PIL", "torch", "tensorflow", "scipy", "sklearn", "pandas",
    "win32file", "win32pipe", "win32security", "pywintypes", "win32api",
    "PyQt6", "PyQt5",
}


def test_mg_monitor_imports_nothing_outside_stdlib():
    """mg_monitor.py must only import stdlib + ctypes."""
    source = (DAEMON / "mg_monitor.py").read_text(encoding="utf-8")
    tree = ast.parse(source)

    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module.split(".")[0])

    violations = imported & BANNED_MODULES
    assert not violations, f"mg_monitor.py imports banned modules: {violations}"


def test_mg_monitor_reads_idle_timeout_from_env():
    """mg_monitor.py must support MG_IDLE_TIMEOUT env var."""
    source = (DAEMON / "mg_monitor.py").read_text(encoding="utf-8")
    assert "MG_IDLE_TIMEOUT" in source


def test_monitor_uses_fifteen_second_default_prewarm_lead(monkeypatch):
    """The normal monitor needs enough lead time to warm this machine's CV stack."""
    monkeypatch.delenv("MG_PREWARM_LEAD_S", raising=False)
    monitor = _load_monitor_module()

    watcher = monitor.MonitorDaemon()

    assert watcher._prewarm_lead_s == 15.0


def test_monitor_clamps_configured_prewarm_lead(monkeypatch):
    """A malformed or excessive environment override cannot defeat idle behavior."""
    monkeypatch.setenv("MG_PREWARM_LEAD_S", "900")
    monitor = _load_monitor_module()

    watcher = monitor.MonitorDaemon()

    assert watcher._prewarm_lead_s == 60.0


def test_mg_monitor_writes_monitor_pid():
    """mg_monitor.py must write monitor.pid on startup."""
    source = (DAEMON / "mg_monitor.py").read_text(encoding="utf-8")
    assert "monitor.pid" in source


def test_mg_monitor_reads_daemon_pid_for_watchdog():
    """mg_monitor.py must read daemon.pid for watchdog checks."""
    source = (DAEMON / "mg_monitor.py").read_text(encoding="utf-8")
    assert "daemon.pid" in source


def test_mg_monitor_reads_lock_state():
    """mg_monitor.py must read lock_state.txt for watchdog decisions."""
    source = (DAEMON / "mg_monitor.py").read_text(encoding="utf-8")
    assert "lock_state.txt" in source


def test_mg_monitor_has_main_entry_point():
    """mg_monitor.py must have if __name__ == '__main__' block."""
    source = (DAEMON / "mg_monitor.py").read_text(encoding="utf-8")
    assert "__name__" in source
    assert "__main__" in source


def test_mg_monitor_uses_getlastinputinfo():
    """mg_monitor.py must use GetLastInputInfo for idle detection."""
    source = (DAEMON / "mg_monitor.py").read_text(encoding="utf-8")
    assert "GetLastInputInfo" in source


def test_mg_monitor_launches_main_py():
    """mg_monitor.py must launch main.py (not itself) as the full daemon."""
    source = (DAEMON / "mg_monitor.py").read_text(encoding="utf-8")
    assert "main.py" in source


def _load_monitor_module():
    path = DAEMON / "mg_monitor.py"
    spec = importlib.util.spec_from_file_location("mg_monitor_under_test", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_monitor_launches_bounded_idle_check_not_force_lock(monkeypatch, tmp_path):
    monitor = _load_monitor_module()
    captured = {}

    class FakeProcess:
        pid = 123

    monkeypatch.setattr(monitor.subprocess, "Popen", lambda _args, **kwargs: captured.update(kwargs) or FakeProcess())
    result_file = tmp_path / "idle_check_result.txt"
    monkeypatch.setattr(monitor, "_MG_STATE_DIR", tmp_path)
    monkeypatch.setattr(monitor, "IDLE_CHECK_RESULT_FILE", result_file)
    monkeypatch.setattr(monitor, "_DAEMON_LOG_PATH", tmp_path / "daemon_stdout.log")

    monitor._launch_full_daemon()

    assert captured["env"]["MG_IDLE_CHECK_MODE"] == "1"
    assert "MG_FORCE_LOCK_STARTUP" not in captured["env"]
    assert monitor._read_idle_check_result() == "PREWARMING"


def test_monitor_keeps_same_idle_stretch_latched_after_owner_success(monkeypatch, tmp_path):
    monitor = _load_monitor_module()
    monkeypatch.setattr(monitor, "_MG_STATE_DIR", tmp_path)
    monkeypatch.setattr(monitor, "IDLE_CHECK_RESULT_FILE", tmp_path / "idle_check_result.txt")
    (tmp_path / "idle_check_result.txt").write_text("OWNER_VERIFIED\n", encoding="utf-8")
    watcher = monitor.MonitorDaemon()
    watcher._daemon_proc = type("Exited", (), {"poll": lambda self: 0})()
    watcher._idle_fired = True

    assert watcher._is_daemon_running() is False
    assert watcher._idle_fired is True


def test_quiet_owner_is_rechecked_once_per_interval(monkeypatch):
    monitor = _load_monitor_module()
    watcher = monitor.MonitorDaemon()
    watcher._idle_timeout = 60
    clock = [100.]
    monkeypatch.setattr(monitor.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(monitor, "_read_lock_state", lambda: "UNLOCKED")
    monkeypatch.setattr(monitor, "_daemon_identity_state", lambda: (monitor.process_identity.UNKNOWN, 0))
    monkeypatch.setattr(monitor, "_read_idle_check_result", lambda: "OWNER_VERIFIED")
    monkeypatch.setattr(monitor, "get_idle_seconds", lambda: 999.)
    launches = []
    running = type("Running", (), {"poll": lambda self: None})()
    monkeypatch.setattr(monitor, "_launch_full_daemon", lambda: launches.append(True) or running)
    watcher._daemon_proc = type("Exited", (), {"poll": lambda self: 0})()
    for clock[0] in (100., 159.9, 160., 161.):
        watcher._tick()
    assert launches == [True]


def test_failed_idle_launch_retries_without_input_or_a_launch_storm(monkeypatch):
    monitor = _load_monitor_module()
    clock = [100.]
    attempts = []
    running = type("Running", (), {"poll": lambda self: None})()

    def launch():
        attempts.append(clock[0])
        if len(attempts) == 1:
            raise OSError("worker unavailable")
        return running

    monkeypatch.setattr(monitor.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(monitor, "_read_lock_state", lambda: "UNLOCKED")
    monkeypatch.setattr(monitor, "_daemon_identity_state", lambda: (monitor.process_identity.UNKNOWN, 0))
    monkeypatch.setattr(monitor, "get_idle_seconds", lambda: 999.)
    monkeypatch.setattr(monitor, "_launch_full_daemon", launch)
    watcher = monitor.MonitorDaemon()
    for clock[0] in (100., 101., 109., 110., 111.):
        watcher._tick()
    assert attempts == [100., 110.]
    assert watcher._daemon_proc is running


def test_monitor_startup_preserves_live_worker_even_if_unlocked(monkeypatch, tmp_path):
    monitor = _load_monitor_module()
    monkeypatch.setattr(monitor, "_MG_STATE_DIR", tmp_path)
    monkeypatch.setattr(monitor, "MONITOR_PID_FILE", tmp_path / "monitor.pid")
    monkeypatch.setattr(monitor, "DAEMON_PID_FILE", tmp_path / "daemon.pid")
    monkeypatch.setattr(monitor, "LOCK_STATE_FILE", tmp_path / "lock_state.txt")
    monitor.DAEMON_PID_FILE.write_text("42\n", encoding="utf-8")
    monitor.LOCK_STATE_FILE.write_text("UNLOCKED\n", encoding="utf-8")
    monkeypatch.setattr(monitor, "_is_pid_alive", lambda pid: pid == 42)
    monkeypatch.setattr(
        monitor,
        "_daemon_identity_state",
        lambda: (monitor.process_identity.LIVE, 42),
    )
    monkeypatch.setattr(monitor, "_launch_full_daemon", lambda: pytest.fail("Duplicate launch"))
    monkeypatch.setattr(monitor, "get_idle_seconds", lambda: 999.)
    monkeypatch.setattr(monitor.signal, "signal", lambda *args: None)
    watcher = monitor.MonitorDaemon()
    monkeypatch.setattr(watcher, "_loop", watcher._tick)
    watcher.run()
    assert monitor.DAEMON_PID_FILE.read_text(encoding="utf-8") == "42\n"


def test_tick_terminates_prewarmed_daemon_if_user_active_before_full_idle(monkeypatch, tmp_path):
    """If the user goes active again before reaching the full idle
    timeout, a pre-warmed daemon that positively reports PREWARMING (hasn't opened the
    camera or shown UI yet) must be terminated rather than left alive in
    memory until the next uninterrupted idle stretch."""
    monitor = _load_monitor_module()
    monkeypatch.setattr(monitor, "_MG_STATE_DIR", tmp_path)
    monkeypatch.setattr(monitor, "_read_lock_state", lambda: "UNLOCKED")
    result_file = tmp_path / "idle_check_result.txt"
    result_file.write_text("PREWARMING", encoding="utf-8")
    monkeypatch.setattr(monitor, "IDLE_CHECK_RESULT_FILE", result_file)
    # User is active now (well below any reasonable prewarm threshold).
    monkeypatch.setattr(monitor, "get_idle_seconds", lambda: 1.0)

    terminated = {"called": False}

    class FakeAliveProcess:
        pid = 999

        def poll(self):
            return None  # still running

        def terminate(self):
            terminated["called"] = True

    watcher = monitor.MonitorDaemon()
    watcher._idle_timeout = 60.0
    watcher._idle_fired = True  # a pre-warm launch already fired earlier
    watcher._daemon_proc = FakeAliveProcess()

    watcher._tick()

    assert terminated["called"] is True
    assert watcher._idle_fired is False


def test_tick_does_not_terminate_daemon_once_it_progressed_past_pre_camera(monkeypatch, tmp_path):
    """Once the pre-warmed daemon has moved past a pre-camera phase (e.g. it reached
    the probe and wrote a real result), it must NOT be killed just
    because the user's idle counter dipped -- it's already doing
    something real, not just waiting."""
    monitor = _load_monitor_module()
    monkeypatch.setattr(monitor, "_MG_STATE_DIR", tmp_path)
    result_file = tmp_path / "idle_check_result.txt"
    result_file.write_text("OWNER_VERIFIED", encoding="utf-8")
    monkeypatch.setattr(monitor, "IDLE_CHECK_RESULT_FILE", result_file)
    monkeypatch.setattr(monitor, "get_idle_seconds", lambda: 1.0)

    terminated = {"called": False}

    class FakeAliveProcess:
        pid = 999

        def poll(self):
            return None

        def terminate(self):
            terminated["called"] = True

    watcher = monitor.MonitorDaemon()
    watcher._idle_timeout = 60.0
    watcher._idle_fired = True
    watcher._daemon_proc = FakeAliveProcess()

    watcher._tick()

    assert terminated["called"] is False


def test_tick_does_not_trust_legacy_pending_as_a_pre_camera_boundary(monkeypatch, tmp_path):
    """PENDING can belong to a daemon already launching UI/camera, so the
    monitor must fail safe rather than terminate it during renewed input."""
    monitor = _load_monitor_module()
    monkeypatch.setattr(monitor, "_MG_STATE_DIR", tmp_path)
    result_file = tmp_path / "idle_check_result.txt"
    result_file.write_text("PENDING", encoding="utf-8")
    monkeypatch.setattr(monitor, "IDLE_CHECK_RESULT_FILE", result_file)
    monkeypatch.setattr(monitor, "get_idle_seconds", lambda: 1.0)

    terminated = {"called": False}

    class FakeAliveProcess:
        pid = 999

        def poll(self):
            return None

        def terminate(self):
            terminated["called"] = True

    watcher = monitor.MonitorDaemon()
    watcher._idle_timeout = 60.0
    watcher._idle_fired = True
    watcher._daemon_proc = FakeAliveProcess()

    watcher._tick()

    assert terminated["called"] is False


# ── watchdog: identity-based, bounded ─────────────────────────────────────────────────────────────

def _watchdog_monitor(monkeypatch, tmp_path, *, record, locked=True, probe=None, absent=True):
    monitor = _load_monitor_module()
    for name, value in (
        ("_MG_STATE_DIR", tmp_path),
        ("MONITOR_PID_FILE", tmp_path / "monitor.pid"),
        ("LOCK_STATE_FILE", tmp_path / "lock_state.txt"),
        ("DAEMON_PID_FILE", tmp_path / "daemon.pid"),
        ("DAEMON_RECORD_FILE", tmp_path / "daemon.proc"),
        ("IDLE_CHECK_RESULT_FILE", tmp_path / "idle_check_result.txt"),
    ):
        monkeypatch.setattr(monitor, name, value)
    (tmp_path / "lock_state.txt").write_text("LOCKED\n" if locked else "UNLOCKED\n", encoding="utf-8")
    if record is not None:
        (tmp_path / "daemon.proc").write_text(record, encoding="utf-8")
    table = probe if probe is not None else {}
    monkeypatch.setattr(monitor.process_identity, "creation_time", lambda pid: table.get(pid))
    monkeypatch.setattr(monitor.process_identity, "_pid_absent", lambda pid: absent)
    monkeypatch.setattr(monitor, "get_idle_seconds", lambda: 0.0)
    return monitor


def test_watchdog_relaunches_only_when_the_recorded_daemon_is_provably_gone(monkeypatch, tmp_path):
    monitor = _watchdog_monitor(monkeypatch, tmp_path, record="500:111", probe={})
    launches = []
    monkeypatch.setattr(monitor, "_launch_full_daemon", lambda: launches.append(1) or object())

    monitor.MonitorDaemon()._tick()

    assert launches == [1]


def test_watchdog_does_not_relaunch_when_the_pid_was_recycled_by_a_live_daemon(monkeypatch, tmp_path):
    # the record's creation time matches the live process: it is still our daemon
    monitor = _watchdog_monitor(monkeypatch, tmp_path, record="500:111", probe={500: 111})
    launches = []
    monkeypatch.setattr(monitor, "_launch_full_daemon", lambda: launches.append(1) or object())

    monitor.MonitorDaemon()._tick()

    assert launches == []


def test_watchdog_treats_a_recycled_pid_as_a_dead_daemon(monkeypatch, tmp_path):
    monitor = _watchdog_monitor(monkeypatch, tmp_path, record="500:111", probe={500: 999})
    launches = []
    monkeypatch.setattr(monitor, "_launch_full_daemon", lambda: launches.append(1) or object())

    monitor.MonitorDaemon()._tick()

    assert launches == [1]


def test_watchdog_does_nothing_without_proof_of_death(monkeypatch, tmp_path):
    for record, absent in ((None, True), ("500:111", False)):   # no record / process cannot be queried
        monitor = _watchdog_monitor(monkeypatch, tmp_path, record=record, probe={}, absent=absent)
        launches = []
        monkeypatch.setattr(monitor, "_launch_full_daemon", lambda: launches.append(1) or object())

        monitor.MonitorDaemon()._tick()

        assert launches == []


def test_watchdog_backs_off_then_stops_after_a_bounded_number_of_attempts(monkeypatch, tmp_path):
    monitor = _watchdog_monitor(monkeypatch, tmp_path, record="500:111", probe={})
    clock = [1000.0]
    monkeypatch.setattr(monitor.time, "monotonic", lambda: clock[0])
    launches = []
    # the relaunched daemon dies instantly every time (its Popen reports exit)
    dead = type("Dead", (), {"poll": lambda self: 1, "pid": 1})()
    monkeypatch.setattr(monitor, "_launch_full_daemon", lambda: launches.append(clock[0]) or dead)
    watcher = monitor.MonitorDaemon()

    for step in range(0, 590, 5):            # inside one 600 s window
        clock[0] = 1000.0 + step
        watcher._tick()

    assert len(launches) == monitor._WATCHDOG_MAX_ATTEMPTS == 3
    gaps = [b - a for a, b in zip(launches, launches[1:])]
    assert gaps[0] >= monitor._WATCHDOG_BACKOFF_S[0]
    assert gaps[1] >= monitor._WATCHDOG_BACKOFF_S[1]
    assert (tmp_path / "lock_state.txt").read_text(encoding="utf-8").strip() == "LOCKED"  # shield state untouched


def test_watchdog_attempts_resume_once_the_window_clears(monkeypatch, tmp_path):
    monitor = _watchdog_monitor(monkeypatch, tmp_path, record="500:111", probe={})
    clock = [0.0]
    monkeypatch.setattr(monitor.time, "monotonic", lambda: clock[0])
    watcher = monitor.MonitorDaemon()
    watcher._relaunch_times = [0.0, 10.0, 40.0]
    watcher._last_watchdog_launch = 40.0

    clock[0] = 100.0
    assert watcher._watchdog_wait_s(clock[0]) is None
    clock[0] = 40.0 + monitor._WATCHDOG_WINDOW_S + 1
    assert watcher._watchdog_wait_s(clock[0]) == 0.0


def test_startup_preserves_a_locked_marker_even_without_a_live_daemon(monkeypatch, tmp_path):
    cases = (
        ("500:111", {500: 111}, True, "LOCKED"),     # live: keep
        ("500:111", {}, False, "LOCKED"),            # exists but cannot be queried: keep
        ("500:111", {500: 999}, True, "LOCKED"),     # PID recycled: the overlay may still exist
        ("500:111", {}, True, "LOCKED"),             # daemon gone is not proof of unlock
        (None, {}, True, "LOCKED"),                  # no PID record is not proof either
    )
    for record, probe, absent, expected in cases:
        monitor = _watchdog_monitor(monkeypatch, tmp_path, record=record, probe=probe, absent=absent)
        if record is None:
            (tmp_path / "daemon.proc").unlink(missing_ok=True)
        watcher = monitor.MonitorDaemon()
        monkeypatch.setattr(watcher, "_loop", lambda: None)
        monkeypatch.setattr(watcher, "_cleanup", lambda: None)
        monkeypatch.setattr(monitor.signal, "signal", lambda *a: None)

        watcher.run()

        assert (tmp_path / "lock_state.txt").read_text(encoding="utf-8").strip() == expected, (record, probe, absent)


@pytest.mark.parametrize("lock_text", [b"LOCKED\n", b"partial\n", b"\xff"])
def test_idle_tick_waits_when_protection_state_cannot_be_resolved(monkeypatch, tmp_path, lock_text):
    monitor = _watchdog_monitor(monkeypatch, tmp_path, record=None)
    monitor.LOCK_STATE_FILE.write_bytes(lock_text)
    monkeypatch.setattr(monitor, "get_idle_seconds", lambda: 9999.0)
    monkeypatch.setattr(monitor, "_launch_full_daemon", lambda: pytest.fail("Unexpected normal idle launch"))

    monitor.MonitorDaemon()._tick()

    assert monitor.LOCK_STATE_FILE.read_bytes() == lock_text


def test_tick_does_not_let_a_recycled_live_pid_defer_the_idle_launch(monkeypatch, tmp_path):
    """Main's 'a live PID defers launching' must not mean any process that reuses the daemon's PID."""
    monitor = _watchdog_monitor(monkeypatch, tmp_path, record="500:111", probe={500: 999}, locked=False)
    monkeypatch.setattr(monitor, "get_idle_seconds", lambda: 9999.0)
    monkeypatch.setattr(monitor, "_read_idle_check_result", lambda: "")
    launches = []
    monkeypatch.setattr(monitor, "_launch_full_daemon", lambda: launches.append(1) or object())
    watcher = monitor.MonitorDaemon()
    watcher._idle_timeout = 60.0

    watcher._tick()

    assert launches == [1]   # PID 500 is alive, but it is not the daemon we recorded


def test_tick_defers_to_a_separately_launched_worker_whose_identity_matches(monkeypatch, tmp_path):
    monitor = _watchdog_monitor(monkeypatch, tmp_path, record="500:111", probe={500: 111}, locked=False)
    monkeypatch.setattr(monitor, "get_idle_seconds", lambda: 9999.0)
    launches = []
    monkeypatch.setattr(monitor, "_launch_full_daemon", lambda: launches.append(1) or object())
    watcher = monitor.MonitorDaemon()
    watcher._idle_timeout = 60.0

    watcher._tick()

    assert launches == []


@pytest.mark.parametrize("lock_text", ["LOCKED\n", None, "corrupt\n", b"\xff"])
def test_monitor_cleanup_preserves_worker_unless_unlock_is_confirmed(monkeypatch, tmp_path, lock_text):
    monitor = _load_monitor_module()
    monkeypatch.setattr(monitor, "LOCK_STATE_FILE", tmp_path / "lock_state.txt")
    if lock_text is not None:
        monitor.LOCK_STATE_FILE.write_bytes(lock_text if isinstance(lock_text, bytes) else lock_text.encode())
    process = type("Worker", (), {
        "pid": 501,
        "poll": lambda self: None,
        "terminate": lambda self: setattr(self, "terminated", True),
        "wait": lambda self, timeout: 0,
    })()
    watcher = monitor.MonitorDaemon()
    watcher._daemon_proc = process

    watcher._cleanup()

    assert not getattr(process, "terminated", False)


def test_monitor_cleanup_stops_owned_worker_after_confirmed_unlock(monkeypatch, tmp_path):
    monitor = _load_monitor_module()
    monkeypatch.setattr(monitor, "LOCK_STATE_FILE", tmp_path / "lock_state.txt")
    monitor.LOCK_STATE_FILE.write_text("UNLOCKED\n", encoding="utf-8")
    process = type("Worker", (), {
        "pid": 501,
        "poll": lambda self: None,
        "terminate": lambda self: setattr(self, "terminated", True),
        "wait": lambda self, timeout: 0,
    })()
    watcher = monitor.MonitorDaemon()
    watcher._daemon_proc = process

    watcher._cleanup()

    assert process.terminated is True

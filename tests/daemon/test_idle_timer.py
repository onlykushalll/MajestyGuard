import queue

from idle_monitor import IdleMonitor, clamp_idle_timeout, read_idle_timeout


def test_idle_timeout_env_clamps_to_safe_range():
    warnings = []

    assert read_idle_timeout({"MG_IDLE_TIMEOUT": "15"}, warn=warnings.append) == 15.0
    assert read_idle_timeout({"MG_IDLE_TIMEOUT": "900"}, warn=warnings.append) == 900.0
    assert read_idle_timeout({"MG_IDLE_TIMEOUT": "5000"}, warn=warnings.append) == 1800.0
    assert read_idle_timeout({"MG_IDLE_TIMEOUT": "120"}, warn=warnings.append) == 120.0
    assert read_idle_timeout({"MG_IDLE_TIMEOUT": "bad"}, warn=warnings.append) == 60.0
    assert len(warnings) == 2


def test_clamp_idle_timeout_accepts_boundaries():
    assert clamp_idle_timeout(15) == 15.0
    assert clamp_idle_timeout(600) == 600.0
    assert clamp_idle_timeout(1800) == 1800.0


def test_idle_monitor_emits_after_configured_idle_time():
    events = queue.Queue()
    idle_values = iter([10.0, 29.9, 30.0, 45.0])
    monitor = IdleMonitor(
        idle_timeout_s=30.0,
        get_idle_seconds=lambda: next(idle_values),
        emit=lambda event, value: events.put((event, value)),
    )

    monitor.poll_once()
    monitor.poll_once()
    assert events.empty()

    monitor.poll_once()
    assert events.get_nowait()[0] == "IDLE_TIMEOUT"

    monitor.poll_once()
    assert events.empty()


def test_idle_monitor_resets_only_after_successful_owner_verification():
    events = queue.Queue()
    idle = {"value": 120.0}
    monitor = IdleMonitor(
        idle_timeout_s=90.0,
        get_idle_seconds=lambda: idle["value"],
        emit=lambda event, value: events.put((event, value)),
    )

    monitor.poll_once()
    assert events.get_nowait()[0] == "IDLE_TIMEOUT"

    monitor.note_overlay_input()
    monitor.poll_once()
    assert events.empty()

    monitor.note_owner_verified()
    monitor.poll_once()
    # Face-only unlock leaves GetLastInputInfo stale; must not immediately re-fire.
    assert events.empty()

    # Advancing idle by another full timeout from verification baseline DOES fire.
    idle["value"] = 120.0 + 90.0
    monitor.poll_once()
    assert events.get_nowait()[0] == "IDLE_TIMEOUT"

    # Real desktop input below timeout clears baseline and re-arms normally.
    idle["value"] = 5.0
    monitor.poll_once()
    assert events.empty()
    idle["value"] = 90.0
    monitor.poll_once()
    assert events.get_nowait()[0] == "IDLE_TIMEOUT"


def test_idle_monitor_loop_survives_transient_poll_error():
    import threading

    calls = {"n": 0}
    recovered = threading.Event()

    def flaky_idle():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient GetLastInputInfo glitch")
        recovered.set()
        return 0.0

    monitor = IdleMonitor(
        idle_timeout_s=30.0,
        get_idle_seconds=flaky_idle,
        emit=lambda *_a: None,
        poll_interval_s=0.1,
    )
    monitor.start()
    try:
        assert recovered.wait(timeout=2.0) is True
    finally:
        monitor.stop()

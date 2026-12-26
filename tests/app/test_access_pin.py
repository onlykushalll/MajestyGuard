from PyQt6.QtCore import QSettings

from app.access_pin import AccessPin


def test_clock_jump_and_restart_do_not_shorten_or_extend_retry(tmp_path, monkeypatch):
    monkeypatch.setattr("app.access_pin._ROUNDS", 100)
    wall, tick = [2000.0], [450.0]
    events = []

    def reopen():
        return AccessPin(QSettings(str(tmp_path / "pin.ini"), QSettings.Format.IniFormat),
                         clock=lambda: wall[0], monotonic=lambda: tick[0],
                         protect=lambda v: v, unprotect=lambda v: v, audit=events.append)

    pin = reopen()
    assert pin.set_pin("780419")
    assert pin.set_pin("813270")
    for _ in range(3):
        assert not pin.check("193572")[0]
    wall[0] += 3600
    tick[0] += 3
    assert reopen().wait_seconds() == 12
    wall[0] -= 7200
    tick[0] += 12
    pin = reopen()
    assert pin.check("813270")[0]
    assert pin.remove()
    assert events == ["pin_set", "pin_changed", "pin_lockout", "pin_removed"]


def test_reboot_uses_bounded_remaining_wall_time_and_logs_missing_once(tmp_path, monkeypatch):
    monkeypatch.setattr("app.access_pin._ROUNDS", 100)
    settings = QSettings(str(tmp_path / "pin.ini"), QSettings.Format.IniFormat)
    events = []
    pin = AccessPin(settings, clock=lambda: 70, monotonic=lambda: 600,
                    protect=lambda v: v, unprotect=lambda v: v)
    assert pin.set_pin("813270")
    for _ in range(3):
        assert not pin.check("193572")[0]
    uptime = [2]
    restarted = AccessPin(settings, clock=lambda: 80, monotonic=lambda: uptime[0],
                          protect=lambda v: v, unprotect=lambda v: v, audit=events.append)
    assert restarted.wait_seconds() == 5
    uptime[0] = 600
    assert restarted.wait_seconds() == 0
    settings.remove("controlCenterPIN")
    assert restarted.configured and not restarted.check("813270")[0]
    assert restarted.configured and events == ["pin_missing_unexpectedly"]


def test_pin_check_and_shared_delay_survive_reopen(tmp_path, monkeypatch):
    import app.access_pin as module
    monkeypatch.setattr(module, "_ROUNDS", 100)
    path = str(tmp_path / "appearance.ini")
    now = [1000.0]

    def load():
        return AccessPin(QSettings(path, QSettings.Format.IniFormat), clock=lambda: now[0],
                         monotonic=lambda: now[0], protect=lambda v: v, unprotect=lambda v: v)

    lock = load()
    assert not lock.set_pin("123456")
    assert lock.set_pin("780419")
    assert "780419" not in (tmp_path / "appearance.ini").read_text(encoding="utf-8")
    for _ in range(3):
        assert not lock.check("193572")[0]
    restarted = load()
    assert restarted.wait_seconds() == 15
    assert not restarted.check("780419")[0]
    now[0] += 15
    assert restarted.check("780419") == (True, "")
    assert restarted.wait_seconds() == 0


def test_unreadable_pin_record_still_enables_gate(tmp_path):
    settings = QSettings(str(tmp_path / "appearance.ini"), QSettings.Format.IniFormat)
    settings.setValue("controlCenterPIN", "broken")
    lock = AccessPin(settings)
    assert lock.configured
    assert lock.check("780419") == (False, "PIN unavailable. Use Recover access.")


def test_missing_verifier_does_not_disable_configured_action_pin(tmp_path, monkeypatch):
    monkeypatch.setattr("app.access_pin._ROUNDS", 100)
    settings = QSettings(str(tmp_path / "appearance.ini"), QSettings.Format.IniFormat)
    lock = AccessPin(settings, protect=lambda v: v, unprotect=lambda v: v)
    assert lock.set_pin("780419")
    settings.remove("controlCenterPIN")
    settings.sync()
    assert AccessPin(settings).configured
    assert not lock.check("780419")[0]
    assert lock.remove()
    assert not lock.configured


def test_transient_read_only_write_failure_does_not_brick_pin(tmp_path, monkeypatch):
    import os
    import stat

    monkeypatch.setattr("app.access_pin._ROUNDS", 100)
    path = tmp_path / "appearance.ini"
    now = [1000.0]
    settings = QSettings(str(path), QSettings.Format.IniFormat)
    lock = AccessPin(
        settings,
        clock=lambda: now[0],
        monotonic=lambda: now[0],
        protect=lambda v: v,
        unprotect=lambda v: v,
    )
    assert lock.set_pin("780419")
    os.chmod(path, stat.S_IREAD)
    try:
        assert lock.check("193572") == (False, "PIN verification is unavailable. Try again shortly.")
    finally:
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
    now[0] += 30
    assert lock.check("780419") == (True, "")
    assert lock.remove()
    assert not lock.configured

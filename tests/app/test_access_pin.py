from PyQt6.QtCore import QSettings

from app.access_pin import AccessPin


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

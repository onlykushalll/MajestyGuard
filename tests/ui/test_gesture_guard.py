import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ui"))

from gesture_guard import NAMES, GestureGuard  # noqa: E402


class FakeReg:
    def __init__(self, initial):
        self.values = dict(initial)
        self.fail_on_set = None

    def get(self, name):
        return self.values.get(name)

    def set(self, name, value):
        if self.fail_on_set == name:
            raise OSError("denied")
        self.values[name] = value

    def delete(self, name):
        self.values.pop(name, None)


USER = {"ThreeFingerSlideEnabled": 1, "ThreeFingerTapEnabled": 2, "FourFingerTapEnabled": 4,
        "ThreeFingerUp": 2, "ThreeFingerDown": 3, "ThreeFingerLeft": 1, "ThreeFingerRight": 1}


def test_engage_zeroes_every_gesture_and_restore_returns_exact_originals(tmp_path):
    reg = FakeReg(USER)
    guard = GestureGuard(reg, tmp_path / "restore.json")

    assert guard.engage() is True
    assert all(reg.values[name] == 0 for name in NAMES)

    assert guard.restore() is True
    assert reg.values == USER                    # values that were absent are gone again, not left at 0
    assert not (tmp_path / "restore.json").exists()


def test_a_second_engage_never_overwrites_the_saved_originals(tmp_path):
    reg = FakeReg(USER)
    guard = GestureGuard(reg, tmp_path / "restore.json")
    guard.engage()
    guard.engage()
    guard.restore()
    assert reg.values == USER


def test_crash_recovery_restores_from_the_file(tmp_path):
    reg = FakeReg(USER)
    path = tmp_path / "restore.json"
    GestureGuard(reg, path).engage()             # ... and the process "crashes" here
    assert reg.values["FourFingerUp"] == 0

    fresh = GestureGuard(reg, path)
    assert fresh.recover_after_crash() is True
    assert reg.values == USER


def test_engage_after_a_crash_keeps_the_users_real_values(tmp_path):
    reg = FakeReg(USER)
    path = tmp_path / "restore.json"
    GestureGuard(reg, path).engage()             # crashed lock left everything at 0
    guard = GestureGuard(reg, path)
    guard.engage()                               # next lock must not treat the zeros as originals
    guard.restore()
    assert reg.values == USER


def test_failure_midway_rolls_back_instead_of_leaving_gestures_half_disabled(tmp_path):
    reg = FakeReg(USER)
    reg.fail_on_set = "FourFingerDown"
    guard = GestureGuard(reg, tmp_path / "restore.json")
    assert guard.engage() is False
    reg.fail_on_set = None
    assert reg.values == USER
    assert not guard.engaged


def test_nothing_to_recover_is_a_no_op(tmp_path):
    assert GestureGuard(FakeReg(USER), tmp_path / "none.json").recover_after_crash() is False


def test_refresh_only_recovery_does_not_rewrite_current_user_settings(tmp_path):
    calls = []
    class Reg(FakeReg):
        def refresh(self, expected, marker):
            calls.append(dict(expected))
            marker.touch()
    reg = Reg(USER)
    path = tmp_path / "restore.json"
    guard = GestureGuard(reg, path)
    assert guard.engage()
    assert calls[-1] == dict.fromkeys(NAMES, 0)
    assert guard.restore()
    assert calls[-1]["FourFingerSlideEnabled"] is None
    assert not path.exists()
    reg.values["ThreeFingerTapEnabled"] = 7
    assert GestureGuard(reg, path).recover_after_crash()
    assert calls[-1] == {}
    assert reg.values == {**USER, "ThreeFingerTapEnabled": 7}


def test_new_lock_after_partial_restore_reapplies_without_losing_originals(tmp_path):
    reg = FakeReg(USER)
    guard = GestureGuard(reg, tmp_path / "restore.json")
    assert guard.engage()
    reg.fail_on_set = "ThreeFingerUp"
    assert not guard.restore()
    reg.fail_on_set = None
    assert guard.engage()
    assert all(reg.values.get(name) == 0 for name in NAMES)
    assert guard.restore()
    assert reg.values == USER


def test_failed_rollback_keeps_originals_for_recovery(tmp_path):
    reg = FakeReg(USER)
    path = tmp_path / "restore.json"
    reg.fail_on_set = "ThreeFingerUp"
    guard = GestureGuard(reg, path)
    assert not guard.engage()
    assert not guard.engaged
    assert path.is_file()
    reg.fail_on_set = None
    assert GestureGuard(reg, path).recover_after_crash()
    assert reg.values == USER


def test_invalid_existing_journal_never_gets_overwritten(tmp_path):
    reg = FakeReg(USER)
    path = tmp_path / "restore.json"
    for original in ('{', '{"FourFingerTapEnabled":"bad"}', '{}'):
        path.write_text(original, encoding="utf-8")
        guard = GestureGuard(reg, path)
        assert not guard.recover_after_crash()
        assert not guard.engage()
        assert reg.values == USER
        assert path.read_text(encoding="utf-8") == original


def test_engage_restore_and_crash_recovery_notify_settings_change(tmp_path):
    events = []

    class NotifyingReg(FakeReg):
        def notify(self):
            events.append("notified")

    reg = NotifyingReg(USER)
    path = tmp_path / "restore.json"
    guard = GestureGuard(reg, path)
    assert guard.engage() is True
    assert len(events) == 1
    assert guard.restore() is True
    assert len(events) == 2

    # Crash path + recovery
    assert GestureGuard(reg, path).engage() is True
    assert GestureGuard(reg, path).recover_after_crash() is True
    assert len(events) == 4


def test_win_registry_notify_broadcasts_wm_settingchange(monkeypatch):
    import gesture_guard
    from types import SimpleNamespace

    calls = []

    class FakeSend:
        def __call__(self, hwnd, msg, wparam, lparam, flags, timeout, _result_ref):
            calls.append((hwnd, msg, wparam, lparam, flags, timeout))
            return 1

    fake_user32 = SimpleNamespace(SendMessageTimeoutW=FakeSend())
    monkeypatch.setattr(gesture_guard.ctypes, "windll", SimpleNamespace(user32=fake_user32), raising=False)

    assert gesture_guard.notify_touchpad_settings_changed() is True
    assert any(
        c[0] == gesture_guard._HWND_BROADCAST
        and c[1] == gesture_guard._WM_SETTINGCHANGE
        and "PrecisionTouchPad" in str(c[3])
        for c in calls
    )

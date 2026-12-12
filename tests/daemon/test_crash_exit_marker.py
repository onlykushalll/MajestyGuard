from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from daemon import main as daemon_main
from daemon.main import State


@pytest.mark.parametrize("enabled,observations,keep,requests", [
    (False, [False], True, 0),
    (True, [False, False], True, 1),
    (True, [False, True], False, 1),
    (True, [True], False, 0),
    (True, [None, None], True, 1),
])
def test_abnormal_exit_uses_observed_windows_lock_not_request_acknowledgement(
        monkeypatch, tmp_path, enabled, observations, keep, requests):
    marker = tmp_path / "lock_state.txt"
    marker.write_text("LOCKED\n", encoding="utf-8")
    identity = tmp_path / daemon_main._IDENTITY_RECORD
    identity.write_text("123:123", encoding="utf-8")
    request = Mock(return_value=True)
    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    monkeypatch.setattr(daemon_main, "_ACTIVE_DAEMON", SimpleNamespace(state=State.SOFT_LOCK))
    monkeypatch.setattr(daemon_main, "LOCK_ENABLED", enabled)
    monkeypatch.setattr(daemon_main, "lock_workstation", request)
    monkeypatch.setattr(daemon_main, "windows_session_locked", Mock(side_effect=observations))
    daemon_main._record_process_exit()
    assert marker.read_text(encoding="utf-8").strip() == ("LOCKED" if keep else "UNLOCKED")
    assert identity.exists() is keep and request.call_count == requests


def test_committed_shutdown_can_clear_stale_marker_without_locking(monkeypatch, tmp_path):
    marker = tmp_path / "lock_state.txt"
    marker.write_text("LOCKED\n", encoding="utf-8")
    request = Mock()
    monkeypatch.setattr(daemon_main, "_MG_STATE_DIR", tmp_path)
    monkeypatch.setattr(daemon_main, "_ACTIVE_DAEMON", SimpleNamespace(state=State.SHUTTING_DOWN))
    monkeypatch.setattr(daemon_main, "LOCK_ENABLED", True)
    monkeypatch.setattr(daemon_main, "lock_workstation", request)
    daemon_main._record_process_exit()
    assert marker.read_text(encoding="utf-8").strip() == "UNLOCKED"
    request.assert_not_called()

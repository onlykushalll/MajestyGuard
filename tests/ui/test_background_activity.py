import pytest

from app.config import RuntimeSettings, save_settings
import soft_lock


@pytest.mark.parametrize(("mode", "actions"), [
    ("keep_running", []), ("pause_media", [47]), ("stop_media", [13]),
])
def test_overlay_reads_the_new_choice_without_restart(tmp_path, monkeypatch, mode, actions):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    calls = []
    monkeypatch.setattr(soft_lock, "_post_media_command", calls.append)
    settings = tmp_path / "MajestyGuard" / "settings.json"
    save_settings(settings, RuntimeSettings(background_activity=mode))
    soft_lock._apply_background_activity()
    assert calls == actions

    save_settings(settings, RuntimeSettings(background_activity="keep_running"))
    soft_lock._apply_background_activity()
    assert calls == actions


@pytest.mark.parametrize("command", [47, 13])
def test_explicit_media_command_never_sends_a_play_pause_toggle(monkeypatch, command):
    import win32gui

    messages = []
    monkeypatch.setattr(win32gui, "GetForegroundWindow", lambda: 123)
    monkeypatch.setattr(win32gui, "PostMessage", lambda *args: messages.append(args))
    soft_lock._post_media_command(command)
    assert messages == [(123, 0x0319, 123, command << 16)]

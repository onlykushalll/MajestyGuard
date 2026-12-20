import json

from app.config import RuntimeSettings, load_settings, save_settings


def test_load_settings_uses_safe_defaults_when_file_is_missing(tmp_path):
    assert load_settings(tmp_path / "settings.json") == RuntimeSettings(
        idle_timeout_seconds=60,
        paused=False,
    )


def test_load_settings_rejects_out_of_range_idle_timeout(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"idle_timeout_seconds": 1, "paused": true}', encoding="utf-8")

    assert load_settings(path) == RuntimeSettings(idle_timeout_seconds=60, paused=True)


def test_load_settings_rejects_invalid_pause_value(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"idle_timeout_seconds": 300, "paused": "yes"}', encoding="utf-8")

    assert load_settings(path) == RuntimeSettings(idle_timeout_seconds=300, paused=False)


def test_guarded_overlay_only_accepts_explicit_opt_in(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"guarded_overlay":"true"}', encoding="utf-8")
    assert not load_settings(path).guarded_overlay
    save_settings(path, RuntimeSettings(guarded_overlay=True))
    assert load_settings(path).guarded_overlay
    save_settings(path, RuntimeSettings(guarded_overlay=True, windows_signin_on_overlay=True))
    assert load_settings(path).windows_signin_on_overlay and not load_settings(path).guarded_overlay


def test_system_lock_destination_requires_literal_opt_in(tmp_path):
    path = tmp_path / "settings.json"
    for invalid in (1, "true", False, None):
        path.write_text(json.dumps({"windows_signin_on_overlay": invalid}), encoding="utf-8")
        assert not load_settings(path).windows_signin_on_overlay
    save_settings(path, RuntimeSettings(windows_signin_on_overlay=True))
    assert load_settings(path).windows_signin_on_overlay


def test_save_settings_round_trips_valid_values(tmp_path):
    path = tmp_path / "settings.json"
    save_settings(path, RuntimeSettings(idle_timeout_seconds=300, paused=False))

    assert load_settings(path) == RuntimeSettings(idle_timeout_seconds=300, paused=False)


def test_background_activity_defaults_to_untouched_and_preserves_legacy_choices(tmp_path):
    path = tmp_path / "settings.json"
    assert load_settings(path).background_activity == "keep_running"
    for raw, expected in [('{"stop_media_on_lock": true}', "stop_media"),
                          ('{"stop_media_on_lock": false}', "keep_running"),
                          ('{"background_activity": "bad", "stop_media_on_lock": true}', "keep_running"),
                          ('{"background_activity": "pause_media"}', "pause_media")]:
        path.write_text(raw, encoding="utf-8")
        settings = load_settings(path)
        assert settings.background_activity == expected
        save_settings(path, settings)
        assert load_settings(path).background_activity == expected
        assert json.loads(path.read_text(encoding="utf-8"))["stop_media_on_lock"] is (expected == "stop_media")

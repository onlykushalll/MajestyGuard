import json
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

verify_bundle_smoke = SimpleNamespace(**runpy.run_path(
    str(Path(__file__).resolve().parents[2] / "packaging" / "verify_bundle_smoke.py")
))


def test_environment_is_isolated_and_inbound_flags_are_ignored(tmp_path):
    env = verify_bundle_smoke.smoke_env(tmp_path, {
        "Path": "keep", "PYTHONPATH": "drop", "_PYI_APPLICATION_HOME_DIR": "old",
        "APPDATA": "normal-profile", "QT_QPA_PLATFORM": "windows", "MG_TEST_MODEL_STANDBY": "1",
        "MG_ENABLE_LOCK": "1", "MG_FORCE_LOCK_STARTUP": "1", "MG_PROFILE_PIPELINE": "1",
    })
    assert env["Path"] == "keep" and env["MG_ENABLE_LOCK"] == "0"
    assert env["LOCALAPPDATA"] == env["APPDATA"] == str(tmp_path)
    assert env["QT_QPA_PLATFORM"] == "offscreen" and "MG_TEST_MODEL_STANDBY" not in env
    assert not ({"PYTHONPATH", "_PYI_APPLICATION_HOME_DIR", "MG_FORCE_LOCK_STARTUP", "MG_PROFILE_PIPELINE"} & env.keys())


def test_smoke_logs_exits_and_times_out(tmp_path):
    env = verify_bundle_smoke.smoke_env(tmp_path)
    run = verify_bundle_smoke.run_check
    assert run("ok", [sys.executable, "-c", "print('ok')"], tmp_path, env, 5) is None
    assert "ok" in (tmp_path / "ok.log").read_text()
    assert "exit 7" in run("bad", [sys.executable, "-c", "exit(7)"], tmp_path, env, 5)
    assert "timed out" in run("slow", [sys.executable, "-c", "import time; time.sleep(5)"], tmp_path, env, .3)


@pytest.mark.parametrize("resume", [1250, None, -1, True, float("nan")])
def test_standby_requires_fresh_results_from_only_the_model_check(tmp_path, monkeypatch, resume):
    calls = []

    def check(label, command, state, env, timeout):
        calls.append((label, env.get("MG_TEST_MODEL_STANDBY")))
        if label == "model-standby" and resume is not None:
            result = {phase: {"resident_bytes": 1024} for phase in ("ready", "parked", "resumed")}
            result.update(load_ms=1300, resume_ms=resume)
            (state / "standby-test.json").write_text(json.dumps(result), encoding="utf-8")

    main = verify_bundle_smoke.main
    monkeypatch.setitem(main.__globals__, "run_check", check)
    result = main(["--bundle-root", str(tmp_path), "--smoke-state", str(tmp_path), "--check-standby"])
    assert result == (0 if resume == 1250 else 1)
    assert calls[-1] == ("model-standby", "1")
    assert ("native-window", None) in calls
    assert len(calls) == 7 and all(flag is None for _, flag in calls[:-1])

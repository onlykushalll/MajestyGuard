"""Deterministic offline unit tests for tools/perf_harness.py."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import perf_harness as ph


def test_build_isolated_env_strips_mg_overrides_and_enforces_safety(tmp_path):
    base = {
        "PATH": r"C:\Windows\System32",
        "LOCALAPPDATA": r"C:\Users\RealUser\AppData\Local",
        "APPDATA": r"C:\Users\RealUser\AppData\Roaming",
        "MG_ENABLE_LOCK": "1",
        "MG_SIGNIN_ON_OVERLAY": "1",
        "MG_CUSTOM_SECRET": "leak",
        "OMP_NUM_THREADS": "16",
    }
    env = ph.build_isolated_env(tmp_path, base=base)

    assert env["LOCALAPPDATA"] == str(tmp_path.resolve())
    assert env["APPDATA"] == str(tmp_path.resolve())
    assert env["QT_QPA_PLATFORM"] == "offscreen"
    assert env["MG_ENABLE_LOCK"] == "0"
    assert env["MG_SIGNIN_ON_OVERLAY"] == "0"
    assert env["MG_GUARDED_OVERLAY"] == "0"
    assert env["MG_ENABLE_WHCDF_IPC"] == "0"
    assert env["MG_ENABLE_SERVICE_IPC"] == "0"
    assert env["MG_TEST_SIGNED_UPGRADE"] == "0"
    assert env["MG_TEST_INNO_LIFECYCLE"] == "0"
    assert env["OMP_NUM_THREADS"] == "1"
    assert "MG_CUSTOM_SECRET" not in env


def test_take_sample_and_summarize_retention_with_synthetic_process():
    def _proc(rss_mib: int, priv_mib: int, threads: int, handles: int, user_s: float, sys_s: float):
        return SimpleNamespace(
            memory_info=lambda: SimpleNamespace(rss=rss_mib * ph.MIB, private=priv_mib * ph.MIB),
            cpu_times=lambda: SimpleNamespace(user=user_s, system=sys_s),
            num_threads=lambda: threads,
            num_handles=lambda: handles,
        )

    ready = ph.take_sample("ready", process=_proc(500, 420, 12, 300, 1.5, 0.4), elapsed_ms=4200.0)
    parked = ph.take_sample("parked", process=_proc(190, 160, 8, 260, 1.6, 0.45), elapsed_ms=25.0)
    resumed = ph.take_sample("resumed", process=_proc(540, 455, 13, 310, 2.8, 0.7), elapsed_ms=3900.0)
    shutdown = ph.take_sample("shutdown", process=_proc(150, 120, 5, 220, 2.9, 0.72), elapsed_ms=18.0)

    d = ready.to_dict()
    assert d["working_set_mib"] == 500.0
    assert d["private_mib"] == 420.0
    assert d["cpu_total_s"] == 1.9

    ret = ph.summarize_retention(ready, parked, resumed, shutdown)
    assert ret["park_reclaimed_ws_mib"] == 310.0
    assert ret["park_reclaimed_private_mib"] == 260.0
    assert ret["resume_drift_ws_mib"] == 40.0
    assert ret["resume_drift_private_mib"] == 35.0
    assert ret["parked_thread_delta"] == -4
    assert ret["resumed_thread_delta"] == 1
    assert ret["parked_handle_delta"] == -40
    assert ret["resumed_handle_delta"] == 10
    assert ret["shutdown_retained_ws_mib"] == 150.0
    assert ret["shutdown_retained_private_mib"] == 120.0


def test_time_callable_runs_warmup_and_samples():
    calls = []
    stats = ph.time_callable(lambda: calls.append(1), warmup=3, samples=10)
    assert len(calls) == 13
    assert stats["samples"] == 10
    assert stats["min_ms"] <= stats["median_ms"] <= stats["p95_ms"] <= stats["max_ms"]


def test_measure_hashing_overhead_uses_synthetic_onnx_files(tmp_path):
    rec = tmp_path / "rec"
    live = tmp_path / "live"
    rec.mkdir()
    live.mkdir()
    (rec / "a.onnx").write_bytes(b"\x01" * 1024 * 64)
    (live / "b.onnx").write_bytes(b"\x02" * 1024 * 128)

    result = ph.measure_hashing_overhead(rec, live)
    assert [entry["file"] for entry in result["files"]] == ["a.onnx", "b.onnx"]
    assert result["total_mib"] == pytest.approx(0.19, abs=0.01)
    assert result["single_pass_total_ms"] >= 0.0


def test_run_suite_skip_models_and_cli_json_output(tmp_path, monkeypatch):
    monkeypatch.setattr(ph, "measure_import_breakdown", lambda root, state: [{"module": "mock", "import_ms": 1.0}])
    out_file = tmp_path / "perf.json"
    rc = ph.main(["--skip-models", "--json-out", str(out_file)])
    assert rc == 0
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["imports"] == [{"module": "mock", "import_ms": 1.0}]
    assert "transition_gate_bump_check" in data["microbenchmarks"]
    assert "camera_health_full_frame_sha256_observe" in data["microbenchmarks"]
    assert "settings_atomic_save_load" in data["microbenchmarks"]
    assert "model_lifecycle" not in data

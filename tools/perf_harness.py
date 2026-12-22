"""Reproducible, isolated performance and memory measurement harness for MajestyGuard.

Measures startup imports, model initialization, SHA-256 verification overhead,
standby/park, resume, repeated park/resume cycles, synthetic stage latency,
pure-Python lifecycle operations, and shutdown retention.

Strictly offline and camera-free: uses isolated temporary directories for
LOCALAPPDATA/APPDATA, forces MG_ENABLE_LOCK=0 / QT_QPA_PLATFORM=offscreen /
OMP_NUM_THREADS=1, and never touches live cameras, desktop hooks, or user data.
"""
from __future__ import annotations

import argparse
import gc
import hashlib
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

import psutil

MIB = 1024 * 1024

SAFE_ENV_OVERRIDES = {
    "QT_QPA_PLATFORM": "offscreen",
    "MG_ENABLE_LOCK": "0",
    "MG_SIGNIN_ON_OVERLAY": "0",
    "MG_GUARDED_OVERLAY": "0",
    "MG_ENABLE_WHCDF_IPC": "0",
    "MG_ENABLE_SERVICE_IPC": "0",
    "MG_AUDIT_LOG": "0",
    "MG_TEST_SIGNED_UPGRADE": "0",
    "MG_TEST_INNO_LIFECYCLE": "0",
    "OMP_NUM_THREADS": "1",
    "OPENBLAS_NUM_THREADS": "1",
}


@dataclass(frozen=True)
class ProcessSample:
    phase: str
    elapsed_ms: float
    working_set_bytes: int
    private_bytes: int | None
    cpu_user_s: float
    cpu_system_s: float
    num_threads: int
    num_handles: int | None

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["working_set_mib"] = round(self.working_set_bytes / MIB, 2)
        out["private_mib"] = round(self.private_bytes / MIB, 2) if self.private_bytes is not None else None
        out["cpu_total_s"] = round(self.cpu_user_s + self.cpu_system_s, 4)
        return out


def build_isolated_env(state_dir: Path, base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return an isolated, camera/lock-safe environment rooted at ``state_dir``."""
    env = dict(os.environ if base is None else base)
    for key in list(env):
        if key.upper().startswith("MG_"):
            env.pop(key, None)
    state = str(Path(state_dir).resolve())
    env["LOCALAPPDATA"] = state
    env["APPDATA"] = state
    env["MPLCONFIGDIR"] = str(Path(state_dir).resolve() / "matplotlib")
    env.update(SAFE_ENV_OVERRIDES)
    return env


def take_sample(
    phase: str,
    *,
    process: Any | None = None,
    elapsed_ms: float = 0.0,
) -> ProcessSample:
    proc = process if process is not None else psutil.Process()
    mem = proc.memory_info()
    cpu = proc.cpu_times()
    handles = None
    if hasattr(proc, "num_handles"):
        try:
            handles = int(proc.num_handles())
        except psutil.Error:
            handles = None
    private_val = getattr(mem, "private", None)
    if private_val is None:
        private_val = getattr(mem, "uss", None)
    return ProcessSample(
        phase=phase,
        elapsed_ms=round(float(elapsed_ms), 2),
        working_set_bytes=int(mem.rss),
        private_bytes=int(private_val) if private_val is not None else None,
        cpu_user_s=round(float(cpu.user), 4),
        cpu_system_s=round(float(cpu.system), 4),
        num_threads=int(proc.num_threads()),
        num_handles=handles,
    )


def summarize_retention(
    ready: ProcessSample,
    parked: ProcessSample,
    resumed: ProcessSample,
    shutdown: ProcessSample | None = None,
) -> dict[str, Any]:
    """Compute memory/thread/handle deltas between lifecycle phases."""
    def _delta_mib(after: int | None, before: int | None) -> float | None:
        if after is None or before is None:
            return None
        return round((after - before) / MIB, 2)

    report: dict[str, Any] = {
        "park_reclaimed_ws_mib": _delta_mib(ready.working_set_bytes, parked.working_set_bytes),
        "park_reclaimed_private_mib": _delta_mib(ready.private_bytes, parked.private_bytes),
        "resume_drift_ws_mib": _delta_mib(resumed.working_set_bytes, ready.working_set_bytes),
        "resume_drift_private_mib": _delta_mib(resumed.private_bytes, ready.private_bytes),
        "parked_thread_delta": parked.num_threads - ready.num_threads,
        "resumed_thread_delta": resumed.num_threads - ready.num_threads,
    }
    if ready.num_handles is not None and parked.num_handles is not None and resumed.num_handles is not None:
        report["parked_handle_delta"] = parked.num_handles - ready.num_handles
        report["resumed_handle_delta"] = resumed.num_handles - ready.num_handles
    if shutdown is not None:
        report["shutdown_retained_ws_mib"] = round(shutdown.working_set_bytes / MIB, 2)
        report["shutdown_retained_private_mib"] = (
            round(shutdown.private_bytes / MIB, 2) if shutdown.private_bytes is not None else None
        )
        report["shutdown_threads"] = shutdown.num_threads
        report["shutdown_handles"] = shutdown.num_handles
    return report


def time_callable(fn: Callable[[], Any], *, warmup: int = 2, samples: int = 10) -> dict[str, float]:
    """Run ``fn`` with warmup and return median/p95/min/max latency in ms."""
    for _ in range(max(0, warmup)):
        fn()
    timings: list[float] = []
    for _ in range(max(1, samples)):
        t0 = time.perf_counter()
        fn()
        timings.append((time.perf_counter() - t0) * 1000.0)
    timings.sort()
    p95_idx = min(len(timings) - 1, max(0, int(round(0.95 * (len(timings) - 1)))))
    return {
        "samples": len(timings),
        "median_ms": round(statistics.median(timings), 3),
        "p95_ms": round(timings[p95_idx], 3),
        "min_ms": round(timings[0], 3),
        "max_ms": round(timings[-1], 3),
    }


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _default_model_dirs(root: Path) -> tuple[Path, Path]:
    rec = root / "models_insightface"
    live = root / "models"
    if not (rec / "models" / "buffalo_l" / "w600k_r50.onnx").is_file():
        fallback = Path(r"C:\tmp\MajestyGuard")
        if (fallback / "models_insightface" / "models" / "buffalo_l" / "w600k_r50.onnx").is_file():
            rec = fallback / "models_insightface"
            live = fallback / "models"
    return rec, live


def measure_import_breakdown(root: Path, state_dir: Path) -> list[dict[str, Any]]:
    """Measure isolated cumulative import times and memory deltas in a fresh child process."""
    script = """
import importlib, json, sys, time
import psutil
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[2])
proc = psutil.Process()
def snap(label, ms):
    m = proc.memory_info()
    return {
        "module": label,
        "import_ms": round(ms, 2),
        "working_set_mib": round(m.rss / 1048576, 2),
        "private_mib": round(getattr(m, "private", 0) / 1048576, 2),
        "threads": proc.num_threads(),
    }
out = [snap("baseline_python_psutil", 0.0)]
from import_speedups import skip_unused_insightface_modules
skip_unused_insightface_modules()
for mod in [
    "numpy",
    "cv2",
    "onnxruntime",
    "insightface.model_zoo.retinaface",
    "insightface.model_zoo.arcface_onnx",
    "scipy.signal",
    "mediapipe",
    "PyQt6.QtWidgets",
]:
    t0 = time.perf_counter()
    try:
        importlib.import_module(mod)
        ms = (time.perf_counter() - t0) * 1000.0
        out.append(snap(mod, ms))
    except Exception as exc:
        out.append({"module": mod, "error": str(exc)})
print(json.dumps(out))
"""
    env = build_isolated_env(state_dir)
    proc = subprocess.run(
        [sys.executable, "-c", script, str(root / "daemon"), str(root)],
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
        check=True,
    )
    return json.loads(proc.stdout)


def measure_hashing_overhead(rec_dir: Path, live_dir: Path) -> dict[str, Any]:
    """Measure single-pass SHA-256 cost across all shipped ONNX files."""
    files = sorted(
        list(live_dir.rglob("*.onnx")) + list(rec_dir.rglob("*.onnx")),
        key=lambda p: p.name,
    )
    entries = []
    total_ms = 0.0
    total_bytes = 0
    for path in files:
        size = path.stat().st_size
        t0 = time.perf_counter()
        with path.open("rb") as fh:
            hashlib.file_digest(fh, "sha256").hexdigest()
        ms = (time.perf_counter() - t0) * 1000.0
        total_ms += ms
        total_bytes += size
        entries.append({
            "file": path.name,
            "size_mib": round(size / MIB, 2),
            "sha256_ms": round(ms, 2),
        })
    return {
        "files": entries,
        "total_mib": round(total_bytes / MIB, 2),
        "single_pass_total_ms": round(total_ms, 2),
    }


def measure_lifecycle_microbenchmarks(root: Path, state_dir: Path) -> dict[str, Any]:
    """Measure pure-Python lifecycle operations with synthetic doubles (no live OS/camera)."""
    if str(root / "daemon") not in sys.path:
        sys.path.insert(0, str(root / "daemon"))
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

    import numpy as np
    from camera_health import CameraHealth, frame_brightness, frame_signature
    from state_gate import TransitionGate
    from app.config import RuntimeSettings, load_settings, save_settings

    gate = TransitionGate()
    health = CameraHealth(privacy_probe=lambda: False)
    frame_a = np.full((480, 640, 3), 120, dtype=np.uint8)
    frame_b = np.full((480, 640, 3), 121, dtype=np.uint8)
    settings_path = state_dir / "settings.json"
    cfg = RuntimeSettings(idle_timeout_seconds=60, paused=False)

    def _gate_cycle():
        with gate.lock:
            tok = gate.epoch
            gate.bump()
            _ = gate.is_stale(tok)

    toggle = [False]
    def _health_observe():
        toggle[0] = not toggle[0]
        f = frame_a if toggle[0] else frame_b
        health.observe_frame(frame_brightness(f), frame_signature(f))

    def _settings_roundtrip():
        save_settings(settings_path, cfg)
        load_settings(settings_path)

    return {
        "transition_gate_bump_check": time_callable(_gate_cycle, warmup=5, samples=200),
        "camera_health_full_frame_sha256_observe": time_callable(_health_observe, warmup=3, samples=40),
        "settings_atomic_save_load": time_callable(_settings_roundtrip, warmup=2, samples=20),
    }


def run_model_lifecycle_benchmark(
    root: Path,
    rec_dir: Path,
    live_dir: Path,
    state_dir: Path,
    *,
    cycles: int = 3,
    force_gc: bool = False,
    arena_override: bool | None = None,
    intra_threads: int | None = None,
    frame_samples: int = 10,
) -> dict[str, Any]:
    """Run isolated model startup -> standby -> resume -> repeated cycles -> shutdown in-process."""
    # Ensure isolated env is active before importing daemon modules
    os.environ.update(build_isolated_env(state_dir))
    if str(root / "daemon") not in sys.path:
        sys.path.insert(0, str(root / "daemon"))
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

    import cv2
    import numpy as np
    import onnxruntime as ort
    import face_engine as fe
    from face_engine import FaceEngine
    from model_standby import ModelStandby, WARM_GRACE_S

    cv2.setNumThreads(1)
    ort.set_default_logger_severity(3)

    orig_arena = fe._use_model_arena
    orig_session = ort.InferenceSession
    if arena_override is not None:
        fe._use_model_arena = lambda: arena_override
    if intra_threads is not None:
        def _wrapped_session(path_or_bytes, sess_options=None, **kwargs):
            opts = sess_options if sess_options is not None else ort.SessionOptions()
            opts.intra_op_num_threads = intra_threads
            opts.inter_op_num_threads = 1
            return orig_session(path_or_bytes, sess_options=opts, **kwargs)
        ort.InferenceSession = _wrapped_session  # type: ignore[misc]

    proc = psutil.Process()
    phases: list[dict[str, Any]] = []
    cycle_reports: list[dict[str, Any]] = []
    stage_timings: dict[str, Any] = {}
    engine = None

    try:
        phases.append(take_sample("pre_init", process=proc).to_dict())

        t_init_start = time.perf_counter()
        t_ctor0 = time.perf_counter()
        engine = FaceEngine(
            str(rec_dir),
            open_camera=False,
            liveness_model_dir=str(live_dir),
            defer_heavy_liveness=True,
        )
        ctor_ms = (time.perf_counter() - t_ctor0) * 1000.0
        phases.append(take_sample("after_ctor_aux_models", process=proc, elapsed_ms=ctor_ms).to_dict())

        t_load0 = time.perf_counter()
        if not engine.initialize():
            raise RuntimeError("FaceEngine.initialize() returned False")
        init_ms = (time.perf_counter() - t_load0) * 1000.0
        phases.append(take_sample("after_buffalo_init", process=proc, elapsed_ms=init_ms).to_dict())

        t_warm0 = time.perf_counter()
        engine.warmup_fast()
        warm_ms = (time.perf_counter() - t_warm0) * 1000.0
        phases.append(take_sample("after_warmup_fast", process=proc, elapsed_ms=warm_ms).to_dict())

        t_heavy0 = time.perf_counter()
        engine._liveness._ensure_heavy_models_loaded()
        heavy_ms = (time.perf_counter() - t_heavy0) * 1000.0
        total_load_ms = (time.perf_counter() - t_init_start) * 1000.0
        ready_sample = take_sample("ready", process=proc, elapsed_ms=total_load_ms)
        phases.append(ready_sample.to_dict())

        # Measure synthetic stage timings (camera-free)
        dim_frame = np.full((480, 640, 3), 75, dtype=np.uint8)
        bright_frame = np.full((480, 640, 3), 135, dtype=np.uint8)
        chip = np.random.default_rng(101).integers(0, 256, (112, 112, 3), dtype=np.uint8)
        roi128 = np.random.default_rng(102).integers(0, 256, (128, 128, 3), dtype=np.uint8)
        gallery = np.random.default_rng(7).random((60, 512), dtype=np.float32)
        gallery /= np.linalg.norm(gallery, axis=1, keepdims=True)
        probe = gallery[0].copy()

        from types import SimpleNamespace
        fake_face = SimpleNamespace(
            bbox=np.array([200.0, 120.0, 440.0, 360.0], dtype=np.float32),
            kps=np.array(
                [[270.0, 210.0], [370.0, 210.0], [320.0, 255.0], [285.0, 305.0], [355.0, 305.0]],
                dtype=np.float32,
            ),
            det_score=0.95,
        )

        stage_timings["enhance_low_light"] = time_callable(
            lambda: engine._enhance_frame(dim_frame), warmup=2, samples=frame_samples
        )
        stage_timings["detect_no_face"] = time_callable(
            lambda: engine._app.detect(bright_frame), warmup=2, samples=frame_samples
        )
        stage_timings["embed_w600k_r50"] = time_callable(
            lambda: engine._app.models["recognition"].get_feat(chip), warmup=2, samples=frame_samples
        )
        stage_timings["antispoof_minifasv2"] = time_callable(
            lambda: engine._liveness._onnx_antispoof_score(roi128), warmup=2, samples=frame_samples
        )
        if engine._liveness._depth_liveness is not None and engine._liveness._depth_liveness.available:
            stage_timings["midas_depth"] = time_callable(
                lambda: engine._liveness._depth_liveness.score(bright_frame, fake_face),
                warmup=2, samples=max(5, frame_samples // 2),
            )
        if engine._liveness._attention is not None:
            stage_timings["mediapipe_attention"] = time_callable(
                lambda: engine._liveness._attention.score(bright_frame, fake_face),
                warmup=2, samples=max(5, frame_samples // 2),
            )
        stage_timings["gallery_matmul_60x512"] = time_callable(
            lambda: gallery @ probe, warmup=5, samples=100
        )

        # Repeated park -> resume cycles
        now = time.monotonic()
        standby = ModelStandby(engine, now=now - WARM_GRACE_S - 1.0)
        first_parked = None
        first_resumed = None
        for idx in range(1, max(1, cycles) + 1):
            t_park0 = time.perf_counter()
            standby._keep_until = now - 1.0
            standby.idle(remaining=60.0, now=now)
            if not standby.parked:
                raise RuntimeError(f"Cycle {idx}: models did not park")
            if force_gc:
                gc.collect()
            park_ms = (time.perf_counter() - t_park0) * 1000.0
            parked_sample = take_sample(f"parked_cycle_{idx}", process=proc, elapsed_ms=park_ms)

            t_res0 = time.perf_counter()
            while standby.require(now=time.monotonic()) == "warming":
                time.sleep(0.01)
            if standby.parked:
                raise RuntimeError(f"Cycle {idx}: models failed to resume")
            resume_ms = (time.perf_counter() - t_res0) * 1000.0
            resumed_sample = take_sample(f"resumed_cycle_{idx}", process=proc, elapsed_ms=resume_ms)

            if idx == 1:
                first_parked = parked_sample
                first_resumed = resumed_sample
            cycle_reports.append({
                "cycle": idx,
                "park": parked_sample.to_dict(),
                "resume": resumed_sample.to_dict(),
            })
            now = time.monotonic() + WARM_GRACE_S + 2.0

        t_shut0 = time.perf_counter()
        engine.shutdown()
        engine = None
        gc.collect()
        shut_ms = (time.perf_counter() - t_shut0) * 1000.0
        shutdown_sample = take_sample("after_shutdown_gc", process=proc, elapsed_ms=shut_ms)
        phases.append(shutdown_sample.to_dict())

        assert first_parked is not None and first_resumed is not None
        return {
            "config": {
                "cycles": cycles,
                "force_gc": force_gc,
                "arena_override": arena_override,
                "intra_threads": intra_threads,
                "omp_num_threads": os.environ.get("OMP_NUM_THREADS"),
            },
            "initial_load_breakdown_ms": {
                "ctor_aux_models_ms": round(ctor_ms, 2),
                "buffalo_init_ms": round(init_ms, 2),
                "warmup_fast_ms": round(warm_ms, 2),
                "heavy_liveness_ms": round(heavy_ms, 2),
                "total_load_ms": round(total_load_ms, 2),
            },
            "phases": phases,
            "cycles": cycle_reports,
            "retention": summarize_retention(ready_sample, first_parked, first_resumed, shutdown_sample),
            "stage_timings_ms": stage_timings,
        }
    finally:
        fe._use_model_arena = orig_arena
        ort.InferenceSession = orig_session
        if engine is not None:
            try:
                engine.shutdown()
            except Exception:
                pass


def run_suite(
    *,
    root: Path | None = None,
    rec_dir: Path | None = None,
    live_dir: Path | None = None,
    cycles: int = 3,
    force_gc: bool = False,
    arena_override: bool | None = None,
    intra_threads: int | None = None,
    frame_samples: int = 10,
    skip_models: bool = False,
) -> dict[str, Any]:
    root = _repo_root() if root is None else Path(root).resolve()
    default_rec, default_live = _default_model_dirs(root)
    rec_dir = default_rec if rec_dir is None else Path(rec_dir).resolve()
    live_dir = default_live if live_dir is None else Path(live_dir).resolve()

    with tempfile.TemporaryDirectory(prefix="mg-perf-") as tmp:
        state_dir = Path(tmp)
        report: dict[str, Any] = {
            "python": sys.version.split()[0],
            "cpu_logical": psutil.cpu_count(logical=True),
            "cpu_physical": psutil.cpu_count(logical=False),
            "ram_total_gib": round(psutil.virtual_memory().total / (1024**3), 2),
            "ram_available_gib": round(psutil.virtual_memory().available / (1024**3), 2),
            "imports": measure_import_breakdown(root, state_dir),
            "microbenchmarks": measure_lifecycle_microbenchmarks(root, state_dir),
        }
        if not skip_models:
            report["hashing"] = measure_hashing_overhead(rec_dir, live_dir)
            report["model_lifecycle"] = run_model_lifecycle_benchmark(
                root,
                rec_dir,
                live_dir,
                state_dir,
                cycles=cycles,
                force_gc=force_gc,
                arena_override=arena_override,
                intra_threads=intra_threads,
                frame_samples=frame_samples,
            )
        return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cycles", type=int, default=3)
    parser.add_argument("--samples", type=int, default=10)
    parser.add_argument("--force-gc", action="store_true")
    parser.add_argument("--no-arena", action="store_true")
    parser.add_argument("--intra-threads", type=int, default=None)
    parser.add_argument("--skip-models", action="store_true")
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args(argv)

    arena_override = False if args.no_arena else None
    report = run_suite(
        cycles=args.cycles,
        force_gc=args.force_gc,
        arena_override=arena_override,
        intra_threads=args.intra_threads,
        frame_samples=args.samples,
        skip_models=args.skip_models,
    )
    payload = json.dumps(report, indent=2)
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Camera-free exercise of the shipped model loader, with no user gallery."""
from __future__ import annotations

import time

import numpy as np
import psutil

from face_engine import FaceEngine
from model_standby import ModelStandby, WARM_GRACE_S


def check_models(recognition_dir, liveness_dir):
    process = psutil.Process()
    results = {}

    def sample(phase):
        memory = process.memory_info()
        results[phase] = {"resident_bytes": memory.rss, "private_bytes": getattr(memory, "private", None)}

    def feature():
        model = engine._app.models["recognition"]
        chip = np.random.default_rng(101).integers(0, 256, (112, 112, 3), dtype=np.uint8)
        vector = model.get_feat(chip)
        if vector.shape != (1, 512) or not np.isfinite(vector).all() or not vector.any():
            raise RuntimeError("Invalid synthetic model output")
        return vector

    started = time.monotonic()
    engine = FaceEngine(str(recognition_dir), open_camera=False, liveness_model_dir=str(liveness_dir),
                        defer_heavy_liveness=True)
    try:
        if not engine.initialize():
            raise RuntimeError("Recognition models could not initialize")
        engine.warmup_fast()
        engine._liveness._ensure_heavy_models_loaded()
        if not getattr(engine._liveness._depth_liveness, "available", False):
            raise RuntimeError("Depth model unavailable")
        baseline = feature()
        results["load_ms"] = round((time.monotonic() - started) * 1000)
        sample("ready")

        # Advance only the residency policy's clock, never the OS clock.
        now = time.monotonic()
        standby = ModelStandby(engine, now=now - WARM_GRACE_S - 1.)
        standby.idle(remaining=60., now=now)
        if not standby.parked or engine._app is not None or engine._liveness._depth_liveness is not None:
            raise RuntimeError("Native sessions did not park")
        sample("parked")

        resume = time.monotonic()
        while standby.require(now=time.monotonic()) == "warming":
            time.sleep(.025)
        if standby.parked or not getattr(engine._liveness._depth_liveness, "available", False):
            raise RuntimeError("Model restart failed or timed out")
        results["resume_ms"] = round((time.monotonic() - resume) * 1000)
        if engine._cap is not None or not np.allclose(baseline, feature(), atol=1e-6, rtol=1e-6):
            raise RuntimeError("Unexpected camera access or changed recognition output")
        sample("resumed")
        return results
    finally:
        engine.shutdown()

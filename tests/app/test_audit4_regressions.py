"""Regressions for the production-readiness audit."""
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import numpy as np

from app.config import RuntimeSettings, save_settings
from app.runtime import Supervisor
from check_enrollment_pose_coverage import analyze_pose_coverage
from enrollment_commit import build_metadata
from enrollment_coverage import CoverageConfig, CoverageSample


def test_adopted_daemon_that_dies_is_relaunched(tmp_path):
    state = tmp_path / "MajestyGuard"
    state.mkdir()
    save_settings(state / "settings.json", RuntimeSettings())
    (state / "embeddings_v2.npy").write_bytes(b"x")
    (state / "daemon.proc").write_text("1234:1000")
    created, clock, spawned = [1000], [0.0], []
    supervisor = Supervisor(Path(__file__).parents[2], Path(sys.executable), state / "settings.json",
                            local_app_data=tmp_path, clock=lambda: clock[0],
                            identity_probe=lambda pid: created[0])
    supervisor._spawn = lambda command, env: spawned.append(command) or NS(pid=1, poll=lambda: None)
    assert supervisor.maintain() == "" and not spawned
    created[0] = 9999
    assert supervisor.maintain() == "waiting" and not spawned
    clock[0] += 3
    assert supervisor.maintain() == "restarted" and len(spawned) == 1


def test_a_complete_guided_gallery_passes_the_pose_report():
    config = CoverageConfig.guided_webcam()
    plan = config.coverage_plan(True)
    selected = [CoverageSample(embedding=np.zeros(512, np.float32), bucket=b, rel_yaw=0, rel_pitch=0, rel_roll=0,
                               quality=0.8, det_score=0.9, height_frac=0.45, illumination=120,
                               live_score=0.95, t=0, cohesion=0.9) for b in plan for _ in range(6)]
    result = NS(selected=selected, bucket_counts={b: 6 for b in plan}, captured_count=40,
                pruned_count=0, pitch_reliable=True)
    report = analyze_pose_coverage(build_metadata(result, config))
    assert report["ok"] and not report["missing"]

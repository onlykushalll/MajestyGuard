"""Run packaged self-tests with isolated data and bounded diagnostics."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

import psutil


def smoke_env(state, parent=None):
    inherited = os.environ if parent is None else parent
    env = {key: value for key, value in inherited.items()
           if key.upper() not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"}
           and not key.upper().startswith(("_MEIPASS", "_PYI_", "MG_"))}
    env.update(LOCALAPPDATA=str(state), APPDATA=str(state), MPLCONFIGDIR=str(state / "matplotlib"),
               QT_QPA_PLATFORM="offscreen",
               MG_ENABLE_LOCK="0", MG_SIGNIN_ON_OVERLAY="0", MG_GUARDED_OVERLAY="0",
               MG_ENABLE_WHCDF_IPC="0", MG_ENABLE_SERVICE_IPC="0",
               MG_AUDIT_LOG="0", PYINSTALLER_RESET_ENVIRONMENT="1",
               OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1")
    return env


def _tail(path):
    try:
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - 8192))
            return stream.read().decode("utf-8", errors="replace").strip()
    except OSError:
        return ""


def run_check(label, command, state, env, timeout):
    output_path = state / (label + ".log")
    with output_path.open("wb") as output:
        try:
            process = subprocess.Popen([str(arg) for arg in command], cwd=state,
                                       stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                       env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as exc:
            return f"could not start: {exc}"
        observed = set()
        deadline = time.monotonic() + timeout
        result = None
        root = None
        try:
            try:
                root = psutil.Process(process.pid)
            except psutil.Error:
                pass
            while process.poll() is None:
                if root is not None and root.is_running():
                    try:
                        observed.update(root.children(recursive=True))
                    except psutil.Error:
                        pass
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    result = f"timed out after {timeout:g} s"
                    break
                try:
                    process.wait(timeout=min(remaining, .25))
                except subprocess.TimeoutExpired:
                    pass
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            for child in observed:
                try:
                    # psutil rechecks process identity (including creation time).
                    if child.is_running():
                        child.kill()
                except psutil.NoSuchProcess:
                    pass
                except psutil.Error as exc:
                    result = f"could not clean up an owned child: {exc}"
            if observed:
                _, alive = psutil.wait_procs(observed, timeout=3)
                if alive:
                    result = "child process did not exit"
    if result:
        return result
    if process.returncode:
        return f"exit {process.returncode} (0x{process.returncode & 0xffffffff:08X})"
    return None


def _standby_report(state):
    report = json.loads((state / "standby-test.json").read_text(encoding="utf-8"))
    phases = ("ready", "parked", "resumed")
    values = [report[phase]["resident_bytes"] for phase in phases]
    values += [report["load_ms"], report["resume_ms"]]
    if any(type(value) is not int or value <= 0 for value in values):
        raise ValueError("Expected positive integer byte counts and timings")
    for phase in phases:
        print(f"{phase}: {report[phase]['resident_bytes']/1048576:.1f} MiB resident")
    print(f"Model load: {report['load_ms']} ms, resume: {report['resume_ms']} ms")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle-root", type=Path, required=True)
    parser.add_argument("--smoke-state", type=Path, required=True)
    parser.add_argument("--check-standby", action="store_true",
                        help="Run the camera-free model residency check on 0.1.16 and later.")
    parser.add_argument("--enrollment-timeout", type=int, default=90, choices=range(5, 601),
                        metavar="5..600")
    args = parser.parse_args(argv)
    base = args.bundle_root.resolve()
    args.smoke_state.mkdir(parents=True, exist_ok=True)
    state = Path(tempfile.mkdtemp(prefix="check-", dir=args.smoke_state.resolve()))
    env = smoke_env(state)
    daemon = base / "MajestyGuardDaemon" / "MajestyGuardDaemon.exe"
    center = base / "MajestyGuard" / "MajestyGuard.exe"
    checks = [
        ("daemon-imports", [daemon, "--self-test"], 45),
        ("enrollment", [daemon, "--enroll", "--self-test"], args.enrollment_timeout),
        ("control-center", [center, "--self-test"], 90),
        ("native-window", [center, "--native-self-test"], 30),
        ("studio-render", [center, "--ui-self-test"], 25),
        ("overlay", [base / "MajestyGuardUI" / "MajestyGuardUI.exe", "--self-test"], 45),
    ]
    if args.check_standby:
        checks.append(("model-standby", [daemon, "--self-test"], args.enrollment_timeout))
    for label, command, timeout in checks:
        standby = label == "model-standby"
        check_env = dict(env, MG_TEST_MODEL_STANDBY="1") if standby else env
        failure = run_check(label, command, state, check_env, timeout)
        if standby and not failure:
            try:
                _standby_report(state)
            except (KeyError, TypeError, ValueError, OSError) as exc:
                failure = f"Invalid model standby report: {exc}"
        if failure:
            report = [f"{label}: {failure}", f"Logs: {state}"]
            for path in (state / f"{label}.log", state / "MajestyGuard" / "daemon.log"):
                if tail := _tail(path):
                    report.extend((f"--- {path.name} ---", tail))
            message = "\n".join(report)
            (state / "smoke-failure.txt").write_text(message + "\n", encoding="utf-8")
            print(message, flush=True)
            return 1
        print(f"{label}: PASS", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

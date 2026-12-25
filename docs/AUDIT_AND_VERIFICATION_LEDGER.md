# MajestyGuard — Consolidated Security, Code & UI/UX Audit Ledger

This document consolidates the six historical audit and verification reports conducted across the MajestyGuard codebase (June–September 2026). The raw historical point-in-time reports are preserved under `archive/historical-audits/`.

---

## 1. Security & Offensive Audit Summary (52 Canonical Findings — Sep 2026)

| Category | Key Remediations Landed & Verified | Status |
|---|---|---|
| **Biometric Gallery Protection (MG-001)** | Plaintext `embeddings_v2.npy` fallback removed (fail-closed); one-time SHA-256 pinned legacy migration to Windows DPAPI (`CryptProtectData`). | **FIXED & VERIFIED** |
| **Installer & Path Hygiene (MG-002 / MG-004)** | `Resolve-CvPythonPath` rejects `C:\tmp` dev venvs; `_resolve_dpapi_helper_path` (`daemon/main.py:257-278`) and `scripts/run_daemon.bat` / `run_ui.bat` **removed** all `C:\tmp` fallbacks (`b0cdb38`, `fcce042`). | **FIXED & VERIFIED** (`test_daemon_phase4_resilience.py`, `test_runner_safety.py`) |
| **ONNX Model Integrity (MG-003 / MG-D-05)** | Trust-On-First-Use (TOFU) SHA-256 manifest (`%LOCALAPPDATA%\MajestyGuard\model_hashes.json`) backed by shipped `models/model_hashes.reference.json`. | **FIXED & VERIFIED** |
| **Named Pipe Authentication (MG-B-07)** | Kernel-derived `GetNamedPipeClientProcessId` check on both `MajestyGuard_CMD` and `MajestyGuard_UI` with `psutil.Process.create_time()` double-read TOCTOU guard and user-SID SDDL ACLs. | **FIXED & VERIFIED** |
| **Liveness & Anti-Replay Stack (MG-007 / MG-D-01 / MG-D-08)** | Warm-up frames capped at `0.65` (below `0.70` full gate); fast/quick/burst paths gated at `0.82`; session-scoped replay taint (`300s` decay) preserved across soft-lock retries; both `score_full()` and `score_fast()` hard-veto `onnx_score <= 0.01` / non-finite (`b0cdb38`). *(Open calibration note: `onnx_score` in `(0.01, 0.30)` can still be diluted by heuristic weights — spoof testing is out of scope for `0.1.22`.)* | **PARTIAL (CODE VERIFIED; SPOOF UNCALIBRATED)** (`test_liveness_contract.py`) |
| **Virtual Camera Detection (MG-D-06)** | Primary `daemon/dshow_devices.py` enumerates DirectShow monikers in `cv2.CAP_DSHOW` order, trusts `DevicePath` only on `@device:pnp:` monikers, and gates `CAP_MSMF`/`BACKEND_ANY` on `media_foundation_indexes_are_safe()` (`bool(devices)` + all PnP paths hardware); `pnputil` returns `Started` devices only; enrollment checks `is_virtual_camera()` before opening camera (`b0cdb38`, `8168d6b`, `fcce042`). Kernel drivers spoofing USB hardware paths remain out of user-space scope. | **FIXED & VERIFIED OFFLINE** (`test_virtual_camera_detector.py`, `test_review_gates.py`) |
| **Certificate & Policy Hygiene (MG-C-06 / MG-E-03 / MG-E-04)** | Dev signing restricted to `LocalMachine\TrustedPublisher` (never `Root`); `Uninstall.ps1` and `setup/security_cleanup.ps1` purge legacy dev certs, `AppModelUnlock` keys, and machine-scope `MAJESTYGUARD_MUTUAL_AUTH_KEY`. | **FIXED & VERIFIED** |

---

## 2. Core Win32, IPC & Concurrency Bugs Resolved (`BUG-01` – `BUG-21`)

- **BUG-01 / BUG-02 (`ui/soft_lock.py`):** Explicit 64-bit `ctypes` `.argtypes`/`.restype` bindings (`LRESULT`, `WPARAM`, `LPARAM`, `HHOOK`) and synchronous hook-thread installation event (`_hooks_ready.wait(timeout=1.0)`) + safe join before releasing callback references.
- **BUG-03 / BUG-04 (`ui/island.py`):** Unified 60 FPS animation timer, particle-orb state renderers (`searching`, `working`, `resolving`, `guarded`), and `blipp` contraction exit sequence.
- **BUG-05 / BUG-06 (`ui/main.py`):** 64-bit unsigned `INVALID_HANDLE_VALUE` check (`18446744073709551615`) and background-threaded `CommandWriter` with honest delivery confirmation.
- **BUG-08 / BUG-09 / BUG-10 (`daemon/`):** Closed `log_fh` handle in `mg_monitor.py`, non-blocking `PeekNamedPipe` before `ReadFile` in `cmd_server.py`, and atomic temp-file + `Path.replace()` state writes in `main.py`.
- **BUG-11 / BUG-21 (`daemon/face_engine.py`, `daemon/main.py`):** Kalman filter `np.linalg.pinv` fallback on singular matrices and fail-closed workstation lock on repeated camera read/open failures while locked.

---

## 3. UI/UX & Multi-Monitor Verification Ledger (`U1` – `U37`)

- **Keyboard & Media Isolation (`U1`, `soft_lock.py`):** Only `WM_KEYDOWN`/`WM_SYSKEYDOWN` are consumed; `WM_KEYUP` passes through to prevent stuck keys. `Space` and `Tab` are consumed at the hook level and routed via thread-safe Qt signals (`hook_space_pressed`, `hook_tab_pressed`). Media stopping is controlled by the user's `background_activity` / `stop_media_on_lock` preference (default keeps media/background apps running unless enabled).
- **Zero Unblurred Frame Retention (`U2`, `test_privacy_audit.py`):** Unblurred desktop capture is zeroed (`shot_image.fill(0)`) immediately after downscaling; camera frames and face embeddings are zeroed on every exit path in `FaceEngine.process_frame`.
- **Multi-Monitor Glass + Primary-Monitor HUD (`U16`, `U25`, `soft_lock.py`):** Fullscreen glass shield spans `virtualGeometry()` across all connected displays (updating dynamically on `screenAdded`/`screenRemoved`/`geometryChanged`), while the clock, status pill, brand signature, guidance capsule, and fallback button anchor to the primary screen (`_hud_rect()`).

---

## 4. Post-Sep 2026 Current-Code Addendum (`0.1.20` – `0.1.22`, `ae1cbc4`)

*Updated December 25, 2026. Historical sections above remain point-in-time records; entries below reflect verified code and tests at `ae1cbc4` (do not confuse offline tests with live device/VM checks).*

| Area | Change & Exact Source | Automated Verification | Still Requires Live / Human / VM |
|---|---|---|---|
| **Startup `QtCore.pyd` Crash** | `ControlCenter.nativeEvent()` returns `False, 0` instead of calling the PyQt base trampoline (`790d1f4`, `app/control_center.py:622-627`). | `tests/app/test_launch.py::test_hidden_windows_control_center_accepts_native_messages` + packaged `--native-self-test`. | Next real sign-in (`--background` tray-only) & pause persistence. |
| **Evidence Lifecycle & Sleep/Resume** | Reset temporal evidence on camera (re)open, break consensus on stale dropped results, clear `FaceState` on suspend/resume (`57cdf8d`, `4408d4d`); delayed OS `SYSTEM_RESUME` ignored after deadline fallback (`54836c5`, `daemon/main.py:1221-1248`). | `tests/daemon/test_evidence_lifecycle.py`, `test_soft_lock.py`, `test_state_machine_model.py`. | Modern Standby (`S0ix`) real suspend/wake & 14 s idle-probe latency under load. |
| **Camera Enumeration & Enrollment Gate** | DirectShow PnP moniker check + gated MF/ANY fallback + enrollment `is_virtual_camera()` + overlay `"Camera not trusted"` message (`8168d6b`, `fcce042`). | `tests/daemon/test_virtual_camera_detector.py`, `tests/daemon/test_review_gates.py`, live read-only PnP check (0 cameras opened). | Real webcam unplug/reconnect, enrollment run, and disabled-webcam fallback. |
| **Enrollment Durability & Honest Copy** | `fsync` before `os.replace` for gallery, metadata, backups, rollback, and `enroll_result.json`; UUID temp files; future clock-skew rejection (`age < -60s`); liveness rejection reported before `no_embedding`; `tracked_commit` 30 s save join (`79f2e2f`, `ae1cbc4`). | `tests/daemon/test_enrollment_commit.py`, `test_enroll_continuous.py`, `test_state_machine_model.py`. | Power-cut durability & real enrollment flow. |
| **Overlay / Control Resilience & Startup Speed** | `_ensure_overlay_alive_if_needed()` catches `OSError`; `ShutdownServer._serve()` catches unexpected exceptions; `_stub_matplotlib()` skips MediaPipe font-cache rebuild (`b0cdb38`). | `tests/daemon/test_daemon_phase4_resilience.py`, `tests/app/test_shutdown_channel.py`, `AttentionDetector` smoke. | Daily-session RAM, prewarm on battery/load, touchpad restoration on `0.1.22`. |
| **Packaging & Upgrade Matrix** | `Local\MajestyGuardUI` & `Local\MajestyGuardEnrollment` mutexes, `reuse.sha256` manifest, silent startup-choice preservation, `0.1.17 → 0.1.22` SHA-256 matrix (`790d1f4`, `ae1cbc4`). | `tests/packaging/test_release_upgrade_offline.py`, `test_inno_installer.py`, `test_stage_update.py` (`REUSE_OK=1170`). | Disposable VM install/upgrade/uninstall/wrong-base rehearsal (deferred). |
| **Open Security / Policy Items** | Workspace ACLs on `C:\tmp\MajestyGuard` grant Modify to `Authenticated Users` / `CodexSandboxUsers`; `_confirm_pin_action()` always prompts even when unlocked (settings-weakening PIN policy awaiting owner decision); local self-signed cert (`CN=MajestyGuard`) is not public publisher trust. | Verified via `icacls`, `app/control_center.py:454-478`, `Get-AuthenticodeSignature`. | Move checkout to `%USERPROFILE%\dev\MajestyGuard`; owner policy decisions. |

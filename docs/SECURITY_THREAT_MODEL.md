# Security Threat Model

**Scope reviewed:** December 25, 2026 (`0.1.22`, `ae1cbc4`). This is a high-level description of the active Python/PyQt6 desktop product, not a certification or proof of resistance. Source code and live Windows behavior may differ; re-review this document when security-sensitive code changes.

## Intended Protection

MajestyGuard is intended to add a local presence check and user-space soft-lock layer to an already signed-in Windows session. The daemon owns camera processing, recognition/liveness decisions, and security state. The Control Center supervises the daemon, while the Dynamic Island and overlay render status and send limited requests.

The overlay is **not** Windows Secure Desktop and cannot guarantee protection against another process, a privileged user, or every Windows input and accessibility path. Touchpad gestures, OS-level security screens, system dialogs, crashes, and process termination require separate live validation. Keep Windows sign-in active and use **Win+L** when leaving the PC unattended.

## Assets and Local Data

- **Camera frames:** consumed locally for inference; the active app does not intentionally save camera images or video or transmit them to project maintainers.
- **Enrollment gallery:** stored under the current Windows user profile and protected with Windows DPAPI in the active implementation. This does not protect against malware running as that user, memory inspection, or an unlocked account.
- **Enrollment metadata, settings, and diagnostics:** local files with protection distinct from the encrypted gallery. Logs can include event timing, state, camera/runtime status, errors, and local paths; review before sharing.
- **Model files:** local build inputs or packaged files. Reference hashes detect unexpected content changes only when the reference itself is trusted; they do not prove origin, licensing, or robustness.

## Main Threats and Limits

| Threat | Intended mitigation | Remaining limit |
|---|---|---|
| Casual walk-up use after an inactivity check | Recognition/liveness policy and a full-screen overlay | User-space UI is bypassable; no Secure Desktop guarantee |
| Another person or presentation attack | Face matching, 12-layer liveness, `onnx_score <= 0.01` hard veto on both `score_fast` and `score_full`, session replay taint | `onnx_score` in `(0.01, 0.30)` can still be outweighed by heuristics; physical stranger and spoof coverage is unverified and excluded for `0.1.22` |
| Virtual / injected camera feed | DirectShow moniker enumeration (`daemon/dshow_devices.py`) requiring `@device:pnp:` + hardware path, gated `CAP_MSMF`/`BACKEND_ANY` fallback, `pnputil` `Started`-only check, and enrollment camera gate | Kernel drivers impersonating USB hardware paths or same-user driver tampering remain outside user-space scope |
| Malformed, stale, or unauthorized local IPC | Named-pipe ACLs, client PID + creation-time validation, `ShutdownServer` exception guard, and `PipeReader` `(generation, seq)` ordering | Same-user malware or an administrator can still interfere with a user-session app |
| Local disk access to enrollment | Windows DPAPI for the gallery, `fsync` before `os.replace` on gallery/metadata/backups/rollback/`enroll_result.json`, future clock-skew rejection | Metadata/logs differ; DPAPI does not defend against same-user malware writing its own encrypted gallery or a process memory dump |
| Writable dev-checkout hijack | `C:\tmp` fallbacks removed from `_resolve_dpapi_helper_path()` and `scripts/run_*.bat`; `Install.ps1` / `run_phase3_admin.ps1` block `C:\tmp` | Running/building directly from `C:\tmp\MajestyGuard` still exposes Modify ACLs (`Authenticated Users` / `CodexSandboxUsers`) until migrated under `%USERPROFILE%\dev\MajestyGuard` |
| Camera/device/runtime failure | Status reporting, `"Camera not trusted"` overlay guidance, `Local\MajestyGuardUI` recovery mutex, and Windows sign-in fallback | Failure may prevent verification; preserve a normal Windows sign-in method |
| Installer or model tampering | Package/model SHA-256 checks, `reuse.sha256` manifest on incremental updates, and local Authenticode signing | The project has no publicly trusted publisher certificate; a local self-issued signature (`CN=MajestyGuard`) is not public trust |

## Safe Operation

- Do not disable Windows security protections to install MajestyGuard.
- Do not treat the overlay as the only security control or leave the device unattended without using **Win+L**.
- Do not test on another person without informed agreement. Do not store or publish face images or enrollment data.
- Keep recovery available before testing camera, input-hook, or lock paths.
- Treat automated tests as code-level evidence only. Physical camera, touchpad, sleep/resume, and installer lifecycle claims require explicit device or VM observations.

## Implementation References

The active pipe names are declared in `ui/states.py` and `daemon/cmd_server.py` (`MajestyGuard_UI` and `MajestyGuard_CMD`), with control shutdown/lock requests handled by `app/shutdown_channel.py`. DirectShow PnP verification lives in `daemon/dshow_devices.py` and `daemon/virtual_camera_detector.py`; enrollment durability and reset authorization live in `daemon/enrollment_commit.py` and `daemon/enrollment_gate.py`. Note that `app/control_center.py` gates Pause/Stop/Quit/re-enrollment with the local Action PIN when configured, while settings changes (e.g., idle timeout / lock destination) currently do not prompt separately (pending owner policy decision). Review access-control and message handling in `app/`, `daemon/`, and `ui/` whenever those files change. This document intentionally avoids treating implementation comments or tests as proof of the full Windows security boundary.

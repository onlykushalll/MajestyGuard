# Code Signing Policy

**Status:** Policy in preparation (no publicly trusted signing certificate is currently issued to MajestyGuard).

## Purpose

This document defines the rules that govern free or commercial code signing for **MajestyGuard** (`https://github.com/onlykushalll/MajestyGuard`), a non-commercial open-source Windows 11 desktop application licensed under **GPL-3.0-or-later** ([LICENSE.md](LICENSE.md)).

## Free Code Signing Eligibility

MajestyGuard does not currently hold a publicly trusted signing certificate or SignPath Foundation approval. When public releases, third-party model redistribution checks, and community adoption meet SignPath Foundation's requirements, this policy will govern signed builds via:

- **Repository:** Public GitHub repository at `https://github.com/onlykushalll/MajestyGuard`
- **License:** Pure OSI-approved open-source license (`GPL-3.0-or-later`), matching `PyQt6` (`GPL v3`), with no proprietary source components
- **Scope:** Original MajestyGuard source artifacts built directly from this repository (per-user Python/PyQt6 application and installer). Legacy Credential Provider and Windows service prototypes under `src/` are retired and excluded from signed releases.

## Roles and Approval Controls

- **Maintainer / Author:** Kushal (`@onlykushalll`) — reviews changes, approves releases, and verifies SHA-256 checksums and test results before any signing request.
- **Reviewers:** All security-sensitive changes (`app/`, `daemon/`, `ui/`, `packaging/`, `.github/workflows/`) require pull-request or diff review, automated CI verification, and documented limitations prior to release tagging.
- **Approvers:** Release signing requests require explicit maintainer approval with hardware-backed or platform-enforced multi-factor authentication (MFA) enabled on the GitHub and signing-provider accounts.

## Build Provenance and Integrity

1. Signed binaries must be built exclusively from tagged commits on `main` via reproducible CI workflows (GitHub Actions), never from arbitrary developer laptops.
2. Source commits must pass the repository's CI checks (`ci.yml`) and packaged smoke checks (`packaging/verify_bundle_smoke.py`) with camera/lock/security side effects disabled.
3. Third-party model weights are excluded from Git and checked for upstream redistribution rights before inclusion in any published release artifact.
4. Generated installers, signing keys, certificates, local logs, and user enrollment data are never committed to source control.
5. Every published release includes its source commit hash, exact SHA-256 digests, test results, known limitations, and a link to [PRIVACY.md](PRIVACY.md) and [TERMS.md](TERMS.md).

## Malware and User-Safety Guarantees

MajestyGuard will not sign or distribute malware, potentially unwanted programs (PUPs), hidden telemetry, cloud biometric uploads, or tools that instruct users to disable Windows Smart App Control, Defender, or Code Integrity. Official builds will remain clearly described as a user-space overlay — never as Windows Secure Desktop.

## Privacy Policy

See [PRIVACY.md](PRIVACY.md).

## Reporting Issues

Report security vulnerabilities privately as described in [SECURITY.md](SECURITY.md).

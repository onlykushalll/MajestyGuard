# Downloads and Verification

MajestyGuard is experimental, non-commercial open-source Windows 11 software licensed under **GNU GPL v3.0 or later (`GPL-3.0-or-later`)**. See [LICENSE.md](LICENSE.md) and [TERMS.md](TERMS.md).

## Current Release Status

- **No publicly signed production release is published yet.**
- Local builds may carry a self-issued development signature (`CN=MajestyGuard`). That signature detects accidental tampering relative to the local key only — it is **not** a publicly trusted publisher identity and does **not** satisfy Windows Smart App Control.
- **Do not disable Smart App Control, Code Integrity, or Microsoft Defender** to run experimental builds.

## Building From Source

Until publicly audited and signed binaries are published on the [GitHub Releases](https://github.com/onlykushalll/MajestyGuard/releases) page, build locally from the reviewed source commit using the instructions in [README.md](README.md) and [docs/guides/INSTALL_AND_UPDATE.md](docs/guides/INSTALL_AND_UPDATE.md).

Model weights are **not** included in this Git repository and carry separate upstream licenses. Supply only model files you are authorized to use and verify them against `models/model_hashes.reference.json` via `packaging/verify_model_bundle.py`.

## Verifying Future Official Releases

When official release binaries are published on GitHub Releases, verify each download before running it:

```powershell
Get-FileHash .\MajestyGuard-Setup.exe -Algorithm SHA256
Get-AuthenticodeSignature .\MajestyGuard-Setup.exe | Format-List Status, SignerCertificate
```

Compare the SHA-256 digest against the checksum published in the matching GitHub Release notes, and review [PRIVACY.md](PRIVACY.md) and [SECURITY.md](SECURITY.md) before installing.

## Security Boundary

The soft-lock overlay is a user-space layer over an already signed-in Windows 11 session — it is **not** Windows Secure Desktop or a replacement for your Windows password, PIN, or **Win+L**.

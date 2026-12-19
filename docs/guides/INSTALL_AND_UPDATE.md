# Install and Update MajestyGuard

## What the Installer Provides

The installer supports Windows 11 x64 and deploys the current-user MajestyGuard application to
`%LOCALAPPDATA%\Programs\MajestyGuard` and adds a Start menu shortcut.
It does not install a service, modify Windows sign-in, or activate a real Windows
lock automatically. **Start MajestyGuard when I sign in** is an unchecked setup
option. When selected, the current user's Startup shortcut opens MajestyGuard
in the notification area at sign-in and leaves paused protection paused.

The private local installer bundles six hash-verified model files and does not
download them during installation. Do not redistribute this installer unless
the model and dependency redistribution terms have been resolved.

Open MajestyGuard from Start. If enrollment is missing, select **Enroll face**
and follow the moving dot until the coverage ring fills. A normal update does
not require re-enrollment. **Start over** is separate and, for an existing
profile, requires confirmation of the current Windows account before scanning.
Start protection only after reviewing the camera flow and soft-lock behavior on
your own device.

## Signing and Windows Protection

The project has no production-supported release or publicly trusted publisher
certificate. A local build may carry a self-issued development signature; that
does not establish a publicly trusted publisher identity. Windows reputation
checks or Smart App Control may warn about or block experimental software.
Treat this as a safety boundary: install only a build you produced or received
from a source you trust, verify its published hash, and do not bypass Windows
protections to run it.

## Daily Use

The Control Center owns the local daemon lifecycle. Its notification-area menu
lets you start or pause protection, change the bounded soft-lock timeout,
re-enroll, and open the local diagnostics directory. Pausing and quitting stop
only MajestyGuard-owned processes; neither action deletes biometric data.

In **Protection**, turn on **Protect sensitive actions** to set an app PIN.
It authorizes one action at a time: pausing or stopping protection, quitting
while protection is on, changing enrollment, or managing the PIN. Opening the
Control Center and resuming protection need no app PIN. Users of the older
Windows-password-only gate can choose **Switch to an app PIN**. Recovering an
app PIN uses the current Windows account password, not the Windows Hello PIN.
This feature does not change Windows sign-in or protect against software running
under the same Windows account.

While protection is running, press **Ctrl+Alt+Shift+L** to lock immediately using
the configured lock destination. Change the preferred letter in **Protection**.
If Windows reports a conflict, MajestyGuard tries the other letters (L, G, M).
The active shortcut appears in Protection and the tray tooltip. If all three
are busy, registration retries every 15 seconds. In privacy-overlay mode, a
manual lock skips the idle owner check. The camera stays off until you press
**Space** to verify. If more than one face is detected, verify again alone.
**Win+L** still locks Windows directly.

On **Diagnostics**, the worker can report that models are parked. This means
the worker is still monitoring inactivity but has released the large model
sessions. Preparing them for the next check does not start the camera.

The soft-lock overlay is a user-space UI layer. Background applications can
continue running while it is shown. It is not equivalent to the Windows lock
screen: touchpad gestures may still expose apps.
Ctrl+Alt+Del remains controlled by Windows. Use **Windows sign-in** for
unattended access control.

## Updating

Check the installed version under **About** (the **i** button). Choose **Quit**
from the MajestyGuard notification area controls, then run **one** installer.
Use a small `MajestyGuard-Update-from-X.Y.Z.exe` only for the matching installed
version. If the patch refuses the installation or the version differs, use
`MajestyGuard-Setup.exe` instead. No uninstall is needed.

Pausing alone leaves the Control Center running, and Setup
will not replace its files while it is open. Active face checks and desktop
locks must finish before Quit can stop protection. Updates replace the
application files while enrollment and settings remain under
`%LOCALAPPDATA%\MajestyGuard`.

If protection is not responding and Quit cannot confirm shutdown, sign out of
Windows and back in before updating. The app does not force an unreachable
worker to exit. This path applies to the persistent worker launched by Control
Center; the standalone development monitor is not used by the installer.

## Uninstalling

Standard uninstall removes the installed application and its Start menu shortcut.
Choosing **No** at the optional data-removal prompt preserves enrollment.
Silent uninstall also leaves enrollment intact.

The uninstaller explicitly asks **Remove enrollment and diagnostic data?**.
Choose **Yes** only when you intend to delete `embeddings_v2.npy`,
`biometric.mgd`, settings, and local logs from `%LOCALAPPDATA%\MajestyGuard`.

## Release Gates

Do not describe a build as ready for daily use until all of the following have
been recorded on the intended device:

1. Automated source and packaging tests pass.
2. Clean install, update, normal uninstall, and reinstall behave as documented.
3. First-run enrollment and a normal daily soft-lock/verify/unlock loop work.
4. A real stranger attempt stays blocked.
5. A printed-photo spoof attempt stays blocked.
6. A video replay spoof attempt stays blocked.
7. The Dynamic Island and overlay render correctly at the target display scale.

These physical checks cannot be replaced by automated tests because camera,
lighting, placement, and real presentation attacks are device-specific.

## Current Release Limits

The installer currently packages model files supplied to the local build; it
does not download models from the web. A future downloader must use authorized
sources, pinned versions, and verified hashes, and must document model licenses
before release. Installer upgrade behavior also requires a successful test in
a disposable Windows account or VM before claiming it as validated.

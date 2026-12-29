"""Opt-in private binary check. Use a disposable VM with a local MGReleaseTest user.

Set MG_TEST_SIGNED_UPGRADE=1 in the guest. For the latest release (0.1.24) set
paths MG_SETUP_0123, MG_UPDATE_0123_TO_0124 and MG_SETUP_0124.
For older MG_TEST_SIGNED_TARGET values use the matching base and target pair in
_BASES / _TARGETS (for example 0.1.16 via MG_SETUP_0114, MG_UPDATE_0114_TO_0115,
MG_UPDATE_0115_TO_0116, MG_SETUP_0116; or 0.1.10..0.1.13 via MG_SETUP_019).
There is no download, elevation, startup opt-in, or application launch.
"""
from collections.abc import Mapping, Sequence
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest


DEFAULT_TARGET = "0.1.24"
ALLOWED_VM_MODELS = frozenset({
    ("Microsoft Corporation", "Virtual Machine"),
    ("innotek GmbH", "VirtualBox"),
    ("Oracle Corporation", "VirtualBox"),
    ("VMware, Inc.", "VMware Virtual Platform"),
})
EXPECTED_SIGNER_SUBJECT = "CN=MajestyGuard"
EXPECTED_SIGNER_THUMBPRINT = "4849307CEB1E5A7FF6018269FA54A8324C44A882"

_VERSION_RE = re.compile(r"^(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_THUMBPRINT_RE = re.compile(r"^[0-9A-Fa-f]{40}$")

_BASES = {
    "0.1.9": ("MG_SETUP_019", "7dd5f01c976601b1f0a4f5a96756ba37ec0811e06f6b164b70b4952b819ce986"),
    "0.1.14": ("MG_SETUP_0114", "8b754720442a2439c63d749bc667a964c96f66b7793fc31f1431e2be8948a1f2"),
    "0.1.15": ("MG_UPDATE_0114_TO_0115", "98875f8a0962ba4535e995761545428c092defefa396b0107a586b1f3ad479d3"),
    "0.1.17": ("MG_SETUP_0117", "e38dbad6ae696b605d7a2efde4f39196bc522f6f7cbec5094393500e6e2e7411"),
    "0.1.18": ("MG_SETUP_0118", "a8eaf1a4f7d68ea067958eccf8f5ed997c273122d9fa0e8167d74393e5ec77db"),
    "0.1.20": ("MG_SETUP_0120", "128eb999f1830813cd613dd2477996e5d4ddc0a2b3bc01e69731d7ae646cc375"),
    "0.1.21": ("MG_SETUP_0121", "af46e0a97f32791f4e95a56b2aff4b9e5e57f6a6e8ef155d8b8218afc4f58c6a"),
    "0.1.23": ("MG_SETUP_0123", "d65d582e00b0e40a45122f5c9b8b7f1ccfc928db2d19d42f7df1d3f43affbece"),
}
_TARGETS = {
    "0.1.24": (
        ("MG_UPDATE_0123_TO_0124", "545eef51cd0afb91baa506eca0566b12d6019d4e2dca04c6828267097e6aead6"),
        ("MG_SETUP_0124", "84110e87665b8bee30f7168670315ebab9ad5b87dbcc489c8eefeaf660aa6991"),
    ),
    "0.1.23": (
        ("MG_SETUP_0123", "d65d582e00b0e40a45122f5c9b8b7f1ccfc928db2d19d42f7df1d3f43affbece"),
    ),
    "0.1.22": (
        ("MG_UPDATE_0121_TO_0122", "7acf49c6009071d8bc0016645a291690aa50192ce03f9577ab53b477e291a0a6"),
        ("MG_SETUP_0122", "119735460eccd17ec5585bdfd88f91cdd7f1d7b80726c45b1baf43b8553bf1a7"),
    ),
    "0.1.21": (
        ("MG_UPDATE_0120_TO_0121", "140ae79bb8f910c6048544c0c24cbd3643f432e4bac79fee2f418ad65e3986a7"),
        ("MG_SETUP_0121", "af46e0a97f32791f4e95a56b2aff4b9e5e57f6a6e8ef155d8b8218afc4f58c6a"),
    ),
    "0.1.20": (
        ("MG_UPDATE_0118_TO_0120", "55bab88d893e03c7eb194a8e6e98e33fc4dfa02abce076a30fbd0bfab5182f7f"),
        ("MG_SETUP_0120", "128eb999f1830813cd613dd2477996e5d4ddc0a2b3bc01e69731d7ae646cc375"),
    ),
    "0.1.19": (
        ("MG_UPDATE_0118_TO_0119", "11864e291e0322c9b5fa207b8b7e50038f790f0102f243ea719d3c7923bbe769"),
        ("MG_SETUP_0119", "94aae6b926d27450bd9cb3b9a7f25108c1875d564ae0fe5eb1bfbd61d9fad93a"),
    ),
    "0.1.10": (
        ("MG_UPDATE_019_TO_0110", "d34cf24374e75b0e1f86b1ada9497d557d0d8224f5b08583cf0ab9f2e066fb53"),
        ("MG_SETUP_0110", "8a7f01375c4c0de5c288ebcb2c4af4964831c4b909f1c38af4582424d431eaa7"),
    ),
    "0.1.11": (
        ("MG_UPDATE_019_TO_0111", "cdb29850f873ea5985e309298c231e9c106e81386e24104732062eb34ac34c90"),
        ("MG_SETUP_0111", "d2786de9e841efafc388218f94b112c3a7a42afe2db8230faaa19f0bd429b07c"),
    ),
    "0.1.12": (
        ("MG_UPDATE_019_TO_0112", "9060d88629ee010901e36b1430487c7581927685a78309b6d0ca5ce96d35dd78"),
        ("MG_SETUP_0112", "33743320ba6d32956ea398bc33b606e743930463c1a4e9729a52acc0f4a760b9"),
    ),
    "0.1.13": (
        ("MG_UPDATE_019_TO_0113", "5024dee2f880e92d9f57fe2b010872c3e7d9c3dab6d11212d54417cc6301e37b"),
        ("MG_SETUP_0113", "4ddb47862b3bb48a75b12732a79b01baeac4a724fca6b8828715ace3314e6001"),
    ),
    "0.1.16": (
        ("MG_UPDATE_0115_TO_0116", "095b2f157eca3c16e12e1d4136f5087df6bc1125c77af848f941c6b828824ade"),
        ("MG_SETUP_0116", "c810196df7e92b780a21e1ede113ff0b3f057326bd744064b66a6bece3d67922"),
    ),
    "0.1.18": (
        ("MG_UPDATE_0117_TO_0118", "cde05ad87bf9ad0ebb17f6619e3c84b477673163c17c49fdd06ff114accf669c"),
        ("MG_SETUP_0118", "a8eaf1a4f7d68ea067958eccf8f5ed997c273122d9fa0e8167d74393e5ec77db"),
    ),
}
_PREREQUISITE_CHAINS = {
    "0.1.10": ("0.1.9",),
    "0.1.11": ("0.1.9",),
    "0.1.12": ("0.1.9",),
    "0.1.13": ("0.1.9",),
    "0.1.16": ("0.1.14", "0.1.15"),
    "0.1.18": ("0.1.17",),
    "0.1.19": ("0.1.18",),
    "0.1.20": ("0.1.18",),
    "0.1.21": ("0.1.20",),
    "0.1.22": ("0.1.21",),
    "0.1.23": ("0.1.21",),
    "0.1.24": ("0.1.23",),
}


def parse_version(version: str) -> tuple[int, int, int]:
    """Parse a strict X.Y.Z release version tuple."""
    if not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
        raise ValueError(f"Invalid release version: {version!r}")
    major, minor, patch = version.split(".")
    return int(major), int(minor), int(patch)


def validate_upgrade_order(sequence: Sequence[str]) -> tuple[str, ...]:
    """Verify a release chain is strictly increasing without downgrades or repeats."""
    if len(sequence) < 2:
        raise ValueError("Upgrade sequence must include at least a base and target version")
    parsed = [parse_version(item) for item in sequence]
    for prev_ver, next_ver, prev_parsed, next_parsed in zip(
        sequence, sequence[1:], parsed, parsed[1:], strict=False
    ):
        if prev_parsed >= next_parsed:
            raise ValueError(f"Invalid upgrade order: {prev_ver!r} -> {next_ver!r}")
    return tuple(sequence)


def validate_installed_version(observed: str, expected: str) -> str:
    """Ensure the observed installed DisplayVersion matches the expected version."""
    parse_version(expected)
    if not isinstance(observed, str) or not _VERSION_RE.fullmatch(observed) or observed != expected:
        raise ValueError(f"Mismatched installed version: expected {expected!r}, got {observed!r}")
    return observed


def validate_update_transition(installed_version: str | None, patch_from_version: str, target_version: str) -> None:
    """Check whether an incremental update from patch_from_version to target_version may apply."""
    validate_upgrade_order((patch_from_version, target_version))
    if not installed_version:
        raise ValueError(f"Incremental update from {patch_from_version} requires an existing installation")
    validate_installed_version(installed_version, patch_from_version)


def _validate_artifact_entry(entry: object, *, label: str) -> tuple[str, str]:
    if not isinstance(entry, tuple | list) or len(entry) != 2:
        raise ValueError(f"Malformed artifact specification for {label}")
    variable, digest = entry
    if not isinstance(variable, str) or not variable.strip():
        raise ValueError(f"Missing artifact environment variable name for {label}")
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        raise ValueError(f"Missing or invalid configured SHA-256 digest for {variable}")
    return variable, digest


def validate_target_version(
    target: str,
    *,
    bases: Mapping[str, tuple[str, str]] = _BASES,
    targets: Mapping[str, Sequence[tuple[str, str]]] = _TARGETS,
    chains: Mapping[str, Sequence[str]] = _PREREQUISITE_CHAINS,
) -> str:
    """Validate that target is a configured upgrade destination with a monotonic chain."""
    parse_version(target)
    if target not in targets or target not in chains:
        raise ValueError(f"Unsupported release target: {target!r}")
    chain = tuple(chains[target])
    if not chain:
        raise ValueError(f"Missing prerequisite chain for target: {target!r}")
    validate_upgrade_order((*chain, target))
    for version in chain:
        if version not in bases:
            raise ValueError(f"Missing base artifact definition for prerequisite {version!r}")
        _validate_artifact_entry(bases[version], label=f"base {version}")
    target_entries = targets[target]
    if len(target_entries) not in (1, 2):
        raise ValueError(f"Expected (full,) or (update, full) artifacts for target {target!r}")
    for entry in target_entries:
        _validate_artifact_entry(entry, label=f"target {target}")
    return target


def _prerequisites(
    target: str,
    *,
    bases: Mapping[str, tuple[str, str]] = _BASES,
    targets: Mapping[str, Sequence[tuple[str, str]]] = _TARGETS,
    chains: Mapping[str, Sequence[str]] = _PREREQUISITE_CHAINS,
) -> tuple[str, ...]:
    validate_target_version(target, bases=bases, targets=targets, chains=chains)
    return tuple(chains[target])


def artifact_specs(
    target: str,
    *,
    bases: Mapping[str, tuple[str, str]] = _BASES,
    targets: Mapping[str, Sequence[tuple[str, str]]] = _TARGETS,
    chains: Mapping[str, Sequence[str]] = _PREREQUISITE_CHAINS,
) -> tuple[tuple[str, str], ...]:
    """Return ordered (env_var, sha256) pairs required to test an upgrade to target."""
    prereqs = _prerequisites(target, bases=bases, targets=targets, chains=chains)
    chain = [tuple(bases[version]) for version in prereqs]
    target_pair = [tuple(entry) for entry in targets[target]]
    return tuple((*chain, *target_pair))


def select_target(
    env: Mapping[str, str],
    *,
    default_target: str = DEFAULT_TARGET,
    bases: Mapping[str, tuple[str, str]] = _BASES,
    targets: Mapping[str, Sequence[tuple[str, str]]] = _TARGETS,
    chains: Mapping[str, Sequence[str]] = _PREREQUISITE_CHAINS,
) -> str:
    """Select and validate MG_TEST_SIGNED_TARGET (defaulting to DEFAULT_TARGET when unset)."""
    target = env["MG_TEST_SIGNED_TARGET"] if "MG_TEST_SIGNED_TARGET" in env else default_target
    return validate_target_version(target, bases=bases, targets=targets, chains=chains)


def validate_authenticode_signature(
    signature: Mapping[str, object] | None,
    *,
    expected_subject: str = EXPECTED_SIGNER_SUBJECT,
    expected_thumbprint: str = EXPECTED_SIGNER_THUMBPRINT,
    require_valid: bool = True,
    artifact_name: str = "artifact",
) -> None:
    """Validate Authenticode status and signer identity metadata without executing a binary."""
    if not isinstance(expected_subject, str) or not expected_subject.strip():
        raise ValueError("Configured signer subject must be non-empty")
    if not isinstance(expected_thumbprint, str) or not _THUMBPRINT_RE.fullmatch(expected_thumbprint):
        raise ValueError("Configured signer thumbprint must be a 40-character hex SHA-1 digest")
    if not isinstance(signature, Mapping):
        raise ValueError(f"Missing Authenticode signature metadata for {artifact_name}")

    status = signature.get("Status", signature.get("status"))
    signer = signature.get("SignerCertificate", signature.get("signer_certificate"))
    if isinstance(signer, Mapping):
        subject = signer.get("Subject", signer.get("subject"))
        thumbprint = signer.get("Thumbprint", signer.get("thumbprint"))
    else:
        subject = signature.get("Subject", signature.get("subject"))
        thumbprint = signature.get("Thumbprint", signature.get("thumbprint"))

    if require_valid and (not isinstance(status, str) or status.casefold() != "valid"):
        raise ValueError(f"Untrusted Authenticode status for {artifact_name}: {status!r}")
    if not isinstance(subject, str) or subject != expected_subject:
        raise ValueError(
            f"Unexpected Authenticode signer subject for {artifact_name}: expected {expected_subject!r}, got {subject!r}"
        )
    if (
        not isinstance(thumbprint, str)
        or not _THUMBPRINT_RE.fullmatch(thumbprint)
        or thumbprint.upper() != expected_thumbprint.upper()
    ):
        raise ValueError(
            f"Unexpected Authenticode signer thumbprint for {artifact_name}: expected {expected_thumbprint!r}, got {thumbprint!r}"
        )


def inspect_authenticode_signature(path: Path, *, runner=None) -> dict[str, str | None]:
    """Read PE Authenticode signature metadata via PowerShell without executing the file."""
    if runner is None and sys.platform != "win32":
        raise RuntimeError("Authenticode inspection requires Windows")
    ps = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = (
        "$ErrorActionPreference = 'Stop'; "
        "$sig = Get-AuthenticodeSignature -LiteralPath $env:MG_SIG_PATH -ErrorAction Stop; "
        "[PSCustomObject]@{"
        "Status=[string]$sig.Status;"
        "Subject=if($sig.SignerCertificate){$sig.SignerCertificate.Subject}else{$null};"
        "Thumbprint=if($sig.SignerCertificate){$sig.SignerCertificate.Thumbprint}else{$null}"
        "} | ConvertTo-Json -Compress"
    )
    if runner is None:
        raw = subprocess.check_output(
            [str(ps), "-NoProfile", "-NonInteractive", "-Command", script],
            # Windows PowerShell cannot import the PowerShell 7 security module.
            env=dict(os.environ, MG_SIG_PATH=str(path), PSModulePath=str(ps.parent / "Modules")),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            text=True,
            timeout=60,
        )
    else:
        raw = runner(path)
    try:
        parsed = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Malformed Authenticode inspection output for {path}") from exc
    if not isinstance(parsed, Mapping):
        raise ValueError(f"Unexpected Authenticode inspection payload for {path}")
    return {
        "Status": parsed.get("Status"),
        "Subject": parsed.get("Subject"),
        "Thumbprint": parsed.get("Thumbprint"),
    }


def checked_artifacts(
    target: str,
    env: Mapping[str, str],
    *,
    bases: Mapping[str, tuple[str, str]] = _BASES,
    targets: Mapping[str, Sequence[tuple[str, str]]] = _TARGETS,
    chains: Mapping[str, Sequence[str]] = _PREREQUISITE_CHAINS,
    signature_inspector=None,
    expected_subject: str = EXPECTED_SIGNER_SUBJECT,
    expected_thumbprint: str = EXPECTED_SIGNER_THUMBPRINT,
    require_valid_signature: bool = True,
) -> tuple[Path, ...]:
    """Resolve and verify SHA-256 (and optional Authenticode) for every artifact in target's chain."""
    specs = artifact_specs(target, bases=bases, targets=targets, chains=chains)
    paths = []
    for variable, digest in specs:
        raw_path = env.get(variable)
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError(f"Missing artifact path environment variable: {variable}")
        path = Path(raw_path).resolve(strict=True)
        if not path.is_file():
            raise FileNotFoundError(f"Artifact path is not a file: {path}")
        with path.open("rb") as file:
            actual_digest = hashlib.file_digest(file, "sha256").hexdigest()
        if actual_digest != digest:
            raise ValueError(f"Wrong artifact: {variable} (expected {digest}, got {actual_digest})")
        if signature_inspector is not None:
            signature = signature_inspector(path)
            validate_authenticode_signature(
                signature,
                expected_subject=expected_subject,
                expected_thumbprint=expected_thumbprint,
                require_valid=require_valid_signature,
                artifact_name=variable,
            )
        paths.append(path)
    return tuple(paths)


def is_signed_upgrade_enabled(env: Mapping[str, str] | None = None, *, platform: str | None = None) -> bool:
    """Return True only on Windows when MG_TEST_SIGNED_UPGRADE=1 is explicitly opted in."""
    resolved_env = os.environ if env is None else env
    resolved_platform = sys.platform if platform is None else platform
    return resolved_platform == "win32" and resolved_env.get("MG_TEST_SIGNED_UPGRADE") == "1"


def query_vm_identity(*, runner=None) -> Mapping[str, object]:
    """Query Win32_ComputerSystem Manufacturer and Model via PowerShell."""
    ps = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    command = [
        str(ps),
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        "Get-CimInstance Win32_ComputerSystem -ErrorAction Stop | "
        "Select-Object Manufacturer,Model | ConvertTo-Json -Compress",
    ]
    run = subprocess.check_output if runner is None else runner
    raw = run(command, text=True, timeout=30)
    try:
        guest = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError("Could not parse virtual machine identity response") from exc
    if not isinstance(guest, Mapping):
        raise RuntimeError("Unexpected virtual machine identity payload")
    return guest


def ensure_isolated_release_guest(
    *,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
    username_probe=None,
    admin_probe=None,
    vm_probe=None,
) -> tuple[str, tuple[str, str]]:
    """Refuse to run installer upgrades outside the opted-in non-admin mgreleasetest VM."""
    resolved_env = os.environ if env is None else env
    resolved_platform = sys.platform if platform is None else platform
    if resolved_platform != "win32":
        raise RuntimeError("Private release upgrade tests require Windows")
    if resolved_env.get("MG_TEST_SIGNED_UPGRADE") != "1":
        raise RuntimeError("MG_TEST_SIGNED_UPGRADE=1 is required to run private release upgrade tests")

    get_user = os.getlogin if username_probe is None else username_probe
    try:
        username = get_user()
    except OSError as exc:
        raise RuntimeError("Could not determine active Windows session user") from exc
    if not isinstance(username, str) or username.casefold() != "mgreleasetest":
        raise RuntimeError(f"Refusing to install under user {username!r}; expected 'mgreleasetest'")

    check_admin = (lambda: bool(ctypes.windll.shell32.IsUserAnAdmin())) if admin_probe is None else admin_probe
    if check_admin():
        raise RuntimeError("Refusing to install with administrator privileges")

    get_vm = query_vm_identity if vm_probe is None else vm_probe
    guest = get_vm()
    if not isinstance(guest, Mapping):
        raise RuntimeError("Could not determine virtual machine computer system identity")
    identity = (guest.get("Manufacturer"), guest.get("Model"))
    if identity not in ALLOWED_VM_MODELS:
        raise RuntimeError(f"Refusing to install outside a recognized virtual machine: {identity!r}")
    return username, identity


@pytest.mark.skipif(not is_signed_upgrade_enabled(),
                    reason="needs private artifacts and an opted-in disposable Windows guest")
def test_exact_private_release_upgrade():
    from ctypes import wintypes
    import winreg

    ensure_isolated_release_guest()
    target = select_target(os.environ)
    inspector = inspect_authenticode_signature if os.getenv("MG_TEST_VERIFY_AUTHENTICODE") == "1" else None
    resolved = checked_artifacts(target, os.environ, signature_inspector=inspector)
    prereq_versions = _prerequisites(target)
    prerequisites = resolved[:len(prereq_versions)]
    tail = resolved[len(prereq_versions):]
    update, full = (None, tail[0]) if len(tail) == 1 else tail

    local = Path(os.environ["LOCALAPPDATA"])
    programs = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs"
    folder = local / "Programs/MajestyGuard"
    data = local / "MajestyGuard"
    shortcut = programs / "MajestyGuard.lnk"
    startup = programs / "Startup/MajestyGuard.lnk"
    assert not any(p.exists() for p in (folder, data, shortcut, startup))
    key = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\{4F4B2A97-2C2B-4F4A-930E-D1CDE2DC90D3}_is1"
    def assert_unregistered():
        with pytest.raises(FileNotFoundError), winreg.OpenKey(winreg.HKEY_CURRENT_USER, key):
            pass

    silent = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"]
    names = ("MajestyGuard", "MajestyGuardDaemon", "MajestyGuardUI")

    def install(setup, version):
        subprocess.run([str(setup), "/SP-", *silent], check=True, timeout=900)
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as handle:
            validate_installed_version(winreg.QueryValueEx(handle, "DisplayVersion")[0], version)
        assert shortcut.is_file() and not startup.exists()
        for name in names:
            assert (folder / name / (name + ".exe")).is_file()

    def assert_refused(setup):
        result = subprocess.run([str(setup), "/SP-", *silent], timeout=900)
        assert result.returncode != 0

    def installed_payload():
        result = {}
        for name in names:
            for path in (folder / name).rglob("*"):
                if path.is_file():
                    with path.open("rb") as stream:
                        result[path.relative_to(folder)] = hashlib.file_digest(stream, "sha256").hexdigest()
        return result

    assert_unregistered()
    if update is not None:
        assert_refused(update)
        assert_unregistered()
    for version, setup in zip(prereq_versions, prerequisites, strict=True):
        install(setup, version)
        if version == "0.1.14" and update is not None:
            before = installed_payload()
            assert_refused(update)
            assert installed_payload() == before
    assert not data.exists()
    data.mkdir()
    samples = {"settings.json": b'{"fixture":true}', "biometric.mgd": b"not a real face profile"}
    for name, content in samples.items():
        (data / name).write_bytes(content)
    # Verify the installer refuses to update while the Control Center is open
    # without starting the real app or camera in this lifecycle rehearsal.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    before = installed_payload()
    mutex = kernel.CreateMutexW(None, False, r"Local\MajestyGuardControlCenter")
    assert mutex
    try:
        if update is not None:
            assert_refused(update)
        assert_refused(full)
        assert installed_payload() == before
    finally:
        kernel.CloseHandle(mutex)

    if update is not None:
        install(update, target)
        upgraded = installed_payload()
        assert all((data / name).read_bytes() == content for name, content in samples.items())
        assert_refused(update)
        install(full, target)
        assert installed_payload() == upgraded
    else:
        install(full, target)
        upgraded = installed_payload()
        assert all((data / name).read_bytes() == content for name, content in samples.items())
    uninstaller, = folder.glob("unins*.exe")
    subprocess.run([str(uninstaller), *silent], check=True, timeout=900)
    assert_unregistered()
    assert not shortcut.exists() and not startup.exists() and not (folder / "MajestyGuard/MajestyGuard.exe").exists()
    assert all((data / name).read_bytes() == content for name, content in samples.items())
    install(full, target)
    assert installed_payload() == upgraded
    assert all((data / name).read_bytes() == content for name, content in samples.items())
    uninstaller, = folder.glob("unins*.exe")
    subprocess.run([str(uninstaller), *silent], check=True, timeout=900)
    assert_unregistered()
    assert not shortcut.exists() and not startup.exists()
    assert all((data / name).read_bytes() == content for name, content in samples.items())

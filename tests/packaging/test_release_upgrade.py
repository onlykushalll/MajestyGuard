"""Opt-in private binary check. Use a disposable VM with a local MGReleaseTest user.

Set MG_TEST_SIGNED_UPGRADE=1 in the guest. For the latest release set paths
MG_SETUP_0114, MG_UPDATE_0114_TO_0115, MG_UPDATE_0115_TO_0116 and MG_SETUP_0116.
For an older MG_TEST_SIGNED_TARGET use MG_SETUP_019 and its pair in _TARGETS.
There is no download, elevation, startup opt-in, or application launch.
"""
import ctypes
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


_BASES = {
    "0.1.9": ("MG_SETUP_019", "7dd5f01c976601b1f0a4f5a96756ba37ec0811e06f6b164b70b4952b819ce986"),
    "0.1.14": ("MG_SETUP_0114", "8b754720442a2439c63d749bc667a964c96f66b7793fc31f1431e2be8948a1f2"),
    "0.1.15": ("MG_UPDATE_0114_TO_0115", "98875f8a0962ba4535e995761545428c092defefa396b0107a586b1f3ad479d3"),
}
_TARGETS = {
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
}


def _prerequisites(target):
    # 0.1.15 shipped as an incremental update, not a standalone installer.
    return ("0.1.14", "0.1.15") if target == "0.1.16" else ("0.1.9",)


def checked_artifacts(target, env):
    paths = []
    chain = [_BASES[version] for version in _prerequisites(target)]
    for variable, digest in (*chain, *_TARGETS[target]):
        path = Path(env[variable]).resolve(strict=True)
        with path.open("rb") as file:
            assert hashlib.file_digest(file, "sha256").hexdigest() == digest, f"Wrong artifact: {variable}"
        paths.append(path)
    return tuple(paths)


@pytest.mark.skipif(sys.platform != "win32" or os.getenv("MG_TEST_SIGNED_UPGRADE") != "1",
                    reason="needs private artifacts and an opted-in disposable Windows guest")
def test_exact_private_release_upgrade():
    from ctypes import wintypes
    import winreg

    assert os.getlogin().casefold() == "mgreleasetest" and not ctypes.windll.shell32.IsUserAnAdmin()
    ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    raw = subprocess.check_output([str(ps), "-NoProfile", "-NonInteractive", "-Command",
                                   "Get-CimInstance Win32_ComputerSystem -ErrorAction Stop | "
                                   "Select-Object Manufacturer,Model | ConvertTo-Json -Compress"],
                                  text=True, timeout=30)
    guest = json.loads(raw)
    assert (guest["Manufacturer"], guest["Model"]) in {
        ("Microsoft Corporation", "Virtual Machine"), ("innotek GmbH", "VirtualBox"),
        ("Oracle Corporation", "VirtualBox"), ("VMware, Inc.", "VMware Virtual Platform"),
    }, "Refusing to install outside a recognized virtual machine"
    target = os.environ.get("MG_TEST_SIGNED_TARGET", "0.1.16")
    *prerequisites, update, full = checked_artifacts(target, os.environ)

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
            assert winreg.QueryValueEx(handle, "DisplayVersion")[0] == version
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
    assert_refused(update)
    assert_unregistered()
    for version, setup in zip(_prerequisites(target), prerequisites, strict=True):
        install(setup, version)
        if version == "0.1.14":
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
        assert_refused(update)
        assert_refused(full)
        assert installed_payload() == before
    finally:
        kernel.CloseHandle(mutex)

    install(update, target)
    upgraded = installed_payload()
    assert all((data / name).read_bytes() == content for name, content in samples.items())
    assert_refused(update)
    install(full, target)
    assert installed_payload() == upgraded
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

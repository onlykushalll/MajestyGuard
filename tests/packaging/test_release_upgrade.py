"""Opt-in private binary check. Use a disposable VM with a local MGReleaseTest user.

Set MG_TEST_SIGNED_UPGRADE=1, MG_SETUP_019, MG_UPDATE_019_TO_0110, and
MG_SETUP_0110 inside the guest.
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


_HASHES = {
    "MG_SETUP_019": "7dd5f01c976601b1f0a4f5a96756ba37ec0811e06f6b164b70b4952b819ce986",
    "MG_UPDATE_019_TO_0110": "d34cf24374e75b0e1f86b1ada9497d557d0d8224f5b08583cf0ab9f2e066fb53",
    "MG_SETUP_0110": "8a7f01375c4c0de5c288ebcb2c4af4964831c4b909f1c38af4582424d431eaa7",
}


@pytest.mark.skipif(sys.platform != "win32" or os.getenv("MG_TEST_SIGNED_UPGRADE") != "1",
                    reason="needs the three private artifacts and an opted-in disposable Windows guest")
def test_exact_private_release_upgrade():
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
    setups = {}
    for variable, digest in _HASHES.items():
        path = Path(os.environ[variable]).resolve(strict=True)
        with path.open("rb") as file:
            assert hashlib.file_digest(file, "sha256").hexdigest() == digest
        setups[variable] = path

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
        subprocess.run([str(setups[setup]), "/SP-", *silent], check=True, timeout=900)
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as handle:
            assert winreg.QueryValueEx(handle, "DisplayVersion")[0] == version
        assert shortcut.is_file() and not startup.exists()
        for name in names:
            assert (folder / name / (name + ".exe")).is_file()

    def force_reject_small_update():
        result = subprocess.run([str(setups["MG_UPDATE_019_TO_0110"]), "/SP-", *silent], timeout=900)
        assert result.returncode != 0

    def installed_binary_hashes():
        result = {}
        for name in names:
            with (folder / name / (name + ".exe")).open("rb") as stream:
                result[name] = hashlib.file_digest(stream, "sha256").hexdigest()
        return result

    assert_unregistered()
    force_reject_small_update()
    assert_unregistered()
    install("MG_SETUP_019", "0.1.9")
    assert not data.exists()
    data.mkdir()
    samples = {"settings.json": b'{"fixture":true}', "biometric.mgd": b"not a real face profile"}
    for name, content in samples.items():
        (data / name).write_bytes(content)
    install("MG_UPDATE_019_TO_0110", "0.1.10")
    upgraded = installed_binary_hashes()
    assert all((data / name).read_bytes() == content for name, content in samples.items())
    force_reject_small_update()
    install("MG_SETUP_0110", "0.1.10")
    assert installed_binary_hashes() == upgraded
    uninstaller, = folder.glob("unins*.exe")
    subprocess.run([str(uninstaller), *silent], check=True, timeout=900)
    assert_unregistered()
    assert not shortcut.exists() and not startup.exists() and not (folder / "MajestyGuard/MajestyGuard.exe").exists()
    assert all((data / name).read_bytes() == content for name, content in samples.items())
    install("MG_SETUP_0110", "0.1.10")
    assert installed_binary_hashes() == upgraded
    assert all((data / name).read_bytes() == content for name, content in samples.items())

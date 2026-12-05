"""Opt-in private binary check. Use a disposable VM with a local MGReleaseTest user.

Set MG_TEST_SIGNED_UPGRADE=1, MG_SETUP_014 and MG_SETUP_015 inside the guest.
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
    "0.1.4": "230ffcfc1642f5c7ae0c385cc12fe3b9d30f1d37ba1c8ab522caada726feaf52",
    "0.1.5": "546ed651c08322173c71c277650cdc1f425946d4941c150b1f1f74c716f5bafc",
}


@pytest.mark.skipif(sys.platform != "win32" or os.getenv("MG_TEST_SIGNED_UPGRADE") != "1",
                    reason="needs two private installers and an opted-in disposable Windows guest")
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
    for version, digest in _HASHES.items():
        path = Path(os.environ["MG_SETUP_" + version.replace(".", "")]).resolve(strict=True)
        with path.open("rb") as file:
            assert hashlib.file_digest(file, "sha256").hexdigest() == digest
        setups[version] = path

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
    def install(version):
        subprocess.run([str(setups[version]), "/SP-", *silent], check=True, timeout=900)
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as handle:
            assert winreg.QueryValueEx(handle, "DisplayVersion")[0] == version
        assert shortcut.is_file() and not startup.exists()
        for name in ("MajestyGuard", "MajestyGuardDaemon", "MajestyGuardUI"):
            assert (folder / name / (name + ".exe")).is_file()

    assert_unregistered()
    install("0.1.4")
    assert not data.exists()
    data.mkdir()
    sample = data / "settings.json"
    sample.write_bytes(b'{"fixture":true}')
    install("0.1.5")
    assert sample.read_bytes() == b'{"fixture":true}'
    uninstaller, = folder.glob("unins*.exe")
    subprocess.run([str(uninstaller), *silent], check=True, timeout=900)
    assert_unregistered()
    assert not shortcut.exists() and not startup.exists() and not (folder / "MajestyGuard/MajestyGuard.exe").exists()
    assert sample.read_bytes() == b'{"fixture":true}'

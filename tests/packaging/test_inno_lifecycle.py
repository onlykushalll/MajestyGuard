"""Exercise the real Inno recipe on a disposable hosted Windows runner only."""
import ctypes
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest


pytestmark = pytest.mark.skipif(
    sys.platform != "win32"
    or os.environ.get("GITHUB_ACTIONS") != "true"
    or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
    or os.environ.get("MG_TEST_INNO_LIFECYCLE") != "1",
    reason="installer lifecycle uses a disposable GitHub-hosted Windows profile",
)

ROOT = Path(__file__).resolve().parents[2]
RECIPE = ROOT / "packaging" / "MajestyGuard.iss"


def build_fixture(compiler, tmp_path, label, *, old=False):
    bundle = tmp_path / label / "bundle" / "MajestyGuard"
    bundle.mkdir(parents=True)
    # Not executable: the installer can copy it and point a shortcut at it,
    # but nothing biometric or privileged can run in this test.
    (bundle / "MajestyGuard.exe").write_text(label, encoding="ascii")
    recipe = RECIPE
    if old:
        recipe = tmp_path / "previous.iss"
        source, count = re.subn(r"(?m)^AppVersion=.+$", "AppVersion=0.0.0", RECIPE.read_text(encoding="utf-8"))
        assert count == 1
        recipe.write_text(source, encoding="utf-8")
    subprocess.run(
        [str(compiler), f"/DBundleRoot={bundle.parent}", f"/O{tmp_path}", f"/F{label}", str(recipe)],
        check=True,
        timeout=60,
    )
    return tmp_path / f"{label}.exe"


def test_per_user_install_upgrade_uninstall_and_reinstall(tmp_path):
    from ctypes import wintypes
    import winreg

    compiler = Path(os.environ["ProgramFiles(x86)"]) / "Inno Setup 6" / "ISCC.exe"
    assert compiler.is_file(), f"Hosted runner is missing Inno Setup: {compiler}"
    local = Path(os.environ["LOCALAPPDATA"])
    programs = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    installed = local / "Programs" / "MajestyGuard"
    data = local / "MajestyGuard"
    shortcut = programs / "MajestyGuard.lnk"
    startup = programs / "Startup" / "MajestyGuard.lnk"
    assert not any(path.exists() for path in (installed, data, shortcut, startup))

    recipe = RECIPE.read_text(encoding="utf-8")
    app_id = re.search(r"(?m)^AppId=\{(\{[A-Fa-f0-9-]+\})$", recipe).group(1)
    current_version = re.search(r"(?m)^AppVersion=(.+)$", recipe).group(1)
    key = rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{app_id}_is1"
    with pytest.raises(FileNotFoundError), winreg.OpenKey(winreg.HKEY_CURRENT_USER, key):
        pass

    previous = build_fixture(compiler, tmp_path, "previous", old=True)
    current = build_fixture(compiler, tmp_path, "current")
    silent = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"]
    installed_exe = installed / "MajestyGuard" / "MajestyGuard.exe"

    def install(setup, label, *, startup_task=None):
        tasks = [] if startup_task is None else [f"/MERGETASKS={'startup' if startup_task else '!startup'}"]
        subprocess.run([str(setup), "/SP-", *silent, *tasks], check=True, timeout=60)
        assert installed_exe.read_text(encoding="ascii") == label
        assert shortcut.is_file() and startup.exists() == bool(startup_task)
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as entry:
            version = winreg.QueryValueEx(entry, "DisplayVersion")[0]
        assert version == ("0.0.0" if label == "previous" else current_version)

    install(previous, "previous")
    install(previous, "previous", startup_task=True)
    assert not data.exists()
    data.mkdir()
    sample = {"biometric.mgd": b"test enrollment", "settings.json": b'{"test": true}\n'}
    for name, content in sample.items():
        (data / name).write_bytes(content)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    mutex = kernel.CreateMutexW(None, False, r"Local\MajestyGuardControlCenter")
    assert mutex
    try:
        result = subprocess.run([str(current), "/SP-", *silent], timeout=60)
        assert result.returncode != 0
        assert installed_exe.read_text(encoding="ascii") == "previous"
        assert startup.is_file()
    finally:
        kernel.CloseHandle(mutex)

    install(current, "current", startup_task=False)
    assert all((data / name).read_bytes() == content for name, content in sample.items())
    uninstaller, = installed.glob("unins*.exe")
    subprocess.run([str(uninstaller), *silent], check=True, timeout=60)
    assert not shortcut.exists() and not startup.exists()
    assert not installed_exe.exists()
    with pytest.raises(FileNotFoundError), winreg.OpenKey(winreg.HKEY_CURRENT_USER, key):
        pass
    assert all((data / name).read_bytes() == content for name, content in sample.items())
    install(current, "current")
    assert all((data / name).read_bytes() == content for name, content in sample.items())

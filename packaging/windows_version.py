"""Generate the Windows file properties for the three executables before signing."""
from pathlib import Path
import sys

from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo, StringFileInfo, StringStruct, StringTable, VarFileInfo, VarStruct, VSVersionInfo,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import __version__


def write_versions(output: Path) -> None:
    recipe = Path(__file__).with_name("MajestyGuard.iss").read_text(encoding="utf-8").splitlines()
    if not {f"AppVersion={__version__}", f"VersionInfoVersion={__version__}.0"}.issubset(recipe):
        raise ValueError("Installer and Control Center versions differ")
    version = (*map(int, __version__.split(".")), 0)
    for name, component in (
        ("MajestyGuard", "Control Center"),
        ("MajestyGuardDaemon", "Protection"),
        ("MajestyGuardUI", "Privacy overlay"),
    ):
        strings = [
            StringStruct("FileDescription", f"MajestyGuard {component}"),
            StringStruct("ProductName", "MajestyGuard"),
            StringStruct("OriginalFilename", f"{name}.exe"),
            StringStruct("FileVersion", __version__),
            StringStruct("ProductVersion", __version__),
        ]
        info = VSVersionInfo(ffi=FixedFileInfo(filevers=version, prodvers=version), kids=[
            StringFileInfo([StringTable("040904B0", strings)]),
            VarFileInfo([VarStruct("Translation", [1033, 1200])]),
        ])
        (output / f"{name}.version").write_text(str(info), encoding="utf-8")


if __name__ == "__main__":
    write_versions(Path(sys.argv[1]))

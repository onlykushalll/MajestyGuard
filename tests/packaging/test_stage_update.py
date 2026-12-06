from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packaging"))
from stage_update import stage


_BINARIES = ("MajestyGuard", "MajestyGuardDaemon", "MajestyGuardUI")


@pytest.fixture
def builds(tmp_path):
    before, after = tmp_path / "before", tmp_path / "after"
    for root in (before, after):
        for name in _BINARIES:
            folder = root / name
            folder.mkdir(parents=True)
            (folder / (name + ".exe")).write_bytes(name.encode())
        (root / "model.onnx").write_bytes(b"same model fixture")
    return before, after, tmp_path / "delta"


def test_only_actual_changes_are_staged(builds):
    before, after, output = builds
    changed = Path("MajestyGuard/MajestyGuard.exe")
    (after / changed).write_bytes(b"new executable")
    (after / "new.dll").write_bytes(b"new dependency")
    result = stage(before, after, output)
    assert result["files"] == [changed.as_posix(), "new.dll"]
    assert (output / changed).read_bytes() == b"new executable"
    assert not (output / "model.onnx").exists()
    assert len(result["base_executables"]) == 3 and result["bytes"] == 28


def test_removed_files_require_a_full_installer(builds):
    before, after, output = builds
    (after / "model.onnx").unlink()
    with pytest.raises(ValueError, match="paths were removed"):
        stage(before, after, output)
    assert not output.exists()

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


def test_reuse_manifest_covers_dependencies_without_shipping_them(builds):
    import hashlib
    before, after, output = builds
    for root in (before, after):
        (root / "MajestyGuard" / "QtCore.pyd").write_bytes(b"native Qt")
    (after / "MajestyGuard/MajestyGuard.exe").write_bytes(b"replacement")
    manifest = output.parent / "reuse.sha256"
    stage(before, after, output, manifest=manifest)
    entries = {line[65:]: line[:64] for line in manifest.read_text(encoding="utf-8-sig").splitlines()}
    assert entries[r"MajestyGuard\QtCore.pyd"] == hashlib.sha256(b"native Qt").hexdigest()
    assert "model.onnx" in entries
    assert r"MajestyGuard\MajestyGuard.exe" not in entries
    assert not (output / manifest.name).exists()


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS junctions require Windows")
def test_junction_inside_bundle_is_rejected_without_descending(builds, tmp_path):
    import os
    import subprocess

    before, after, output = builds
    external = tmp_path / "outside"
    external.mkdir()
    (external / "secret.bin").write_bytes(b"outside")
    junction = after / "linked_dir"
    subprocess.run(
        ["cmd.exe", "/c", "mklink", "/J", str(junction), str(external)],
        check=True,
        capture_output=True,
    )
    try:
        with pytest.raises(ValueError, match="Linked bundle entry"):
            stage(before, after, output)
        assert not output.exists()
    finally:
        if junction.exists():
            os.rmdir(junction)
    assert (external / "secret.bin").read_bytes() == b"outside"

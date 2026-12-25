from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_release_version_matches_running_app_and_installer():
    from app import __version__

    recipe = (ROOT / "packaging" / "MajestyGuard.iss").read_text(encoding="utf-8").splitlines()
    assert f"AppVersion={__version__}" in recipe
    assert f"VersionInfoVersion={__version__}.0" in recipe
    build = (ROOT / "packaging" / "build_bundle.ps1").read_text(encoding="utf-8")
    for name in ("MajestyGuard", "MajestyGuardDaemon", "MajestyGuardUI"):
        assert f'"--version-file", (Join-Path $BuildRoot "{name}.version")' in build


def test_bundle_script_builds_a_fresh_distribution_not_a_copied_venv():
    text = (ROOT / "packaging" / "build_bundle.ps1").read_text(encoding="utf-8")

    assert "PyInstaller" in text
    assert ".venv" not in text
    assert "app\\main.py" in text


def test_build_requirements_pin_pyinstaller():
    text = (ROOT / "packaging" / "requirements-build.txt").read_text(encoding="utf-8")

    assert any(line.startswith("pyinstaller==") for line in text.splitlines())


def test_build_only_uses_verified_crt_for_isolated_import_probes():
    folder = ROOT / "packaging"
    build = (folder / "build_bundle.ps1").read_text(encoding="utf-8")
    installer = (folder / "install_bundle_crt.ps1").read_text(encoding="utf-8")
    crt = (folder / "bundle_crt.ps1").read_text(encoding="utf-8")
    assert "Get-BundleCrtFiles" in build and "Get-BundleCrtFiles" in installer
    assert "Get-AuthenticodeSignature" in crt and "O=Microsoft Corporation" in crt
    assert 'Join-Path $PSScriptRoot "build_runtime"' in build
    assert '$env:PYTHONPATH = $priorPythonPath' in build
    assert '$env:MG_BUILD_CRT_DIR = $priorBuildCrt' in build
    assert '"--icon", $brandIcon' in build


def test_bundle_script_requires_models_and_builds_all_three_processes():
    text = (ROOT / "packaging" / "build_bundle.ps1").read_text(encoding="utf-8")

    assert "ModelDir" in text
    assert "InsightFaceModelDir" in text
    assert "MajestyGuardDaemon" in text
    assert "MajestyGuardUI" in text
    assert "${Description}:" in text
    assert "[string]$OutputDir," in text


def test_all_frozen_processes_use_onedir_bundles():
    text = (ROOT / "packaging" / "build_bundle.ps1").read_text(encoding="utf-8")

    assert text.count('"--onedir"') == 3
    assert '"--onefile"' not in text
    assert '"MajestyGuard"' in text
    assert '"MajestyGuardUI"' in text


def test_bundle_script_has_an_explicit_no_camera_smoke_test():
    text = (ROOT / "packaging" / "build_bundle.ps1").read_text(encoding="utf-8")
    verifier = (ROOT / "packaging" / "verify_bundle_smoke.py").read_text(encoding="utf-8")

    assert "--self-test" in verifier
    assert 'MG_ENABLE_LOCK="0"' in verifier
    assert 'MajestyGuard\\MajestyGuard.exe' in text


def test_packager_checks_each_entrypoint_without_starting_protection():
    text = (ROOT / "packaging" / "build_bundle.ps1").read_text(encoding="utf-8")
    assert "verify_bundle_smoke.py" in text
    verifier = (ROOT / "packaging/verify_bundle_smoke.py").read_text(encoding="utf-8")
    assert '[daemon, "--enroll", "--self-test"]' in verifier
    assert '"--collect-all", "onnxruntime"' not in text
    assert '"--exclude-module", "onnx.reference"' in text
    assert '"--hidden-import", "scipy._cyutility"' in text
    for path in ["daemon/main.py", "ui/main.py"]:
        entry = (ROOT / path).read_text(encoding="utf-8").split('if __name__ == "__main__":')[-1]
        assert entry.index('"--self-test"') < entry.rindex("main()")


def test_frozen_enrollment_is_imported_without_shipping_the_ui_source_tree():
    text = (ROOT / "packaging" / "build_bundle.ps1").read_text(encoding="utf-8")
    assert '"--hidden-import", "coverage_enrollment_window"' in text
    assert '$Root\\ui;ui' not in text


def test_build_scripts_guard_native_stderr_and_validate_update_target_version():
    bundle = (ROOT / "packaging" / "build_bundle.ps1").read_text(encoding="utf-8")
    update = (ROOT / "packaging" / "build_update.ps1").read_text(encoding="utf-8")
    for text in (bundle, update):
        assert "function Invoke-Native" in text
        assert "$ErrorActionPreference = " in text and "Continue" in text
        assert "$global:LASTEXITCODE = $null" in text
    assert bundle.count("$global:LASTEXITCODE = $null") >= 2
    assert "GetVersionInfo($currentExe)" in update
    assert "AppVersion=" in update
    assert "$bundleVersion -ne $targetVersion" in update

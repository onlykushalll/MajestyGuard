"""Offline unit tests for release upgrade selection, version checks, and guest guards."""
import hashlib
import importlib.util
import json
from pathlib import Path
import re

import pytest


ROOT = Path(__file__).resolve().parents[2]
HARNESS_PATH = ROOT / "tests" / "packaging" / "test_release_upgrade.py"


def _load_harness():
    spec = importlib.util.spec_from_file_location("mg_release_upgrade", HARNESS_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


harness = _load_harness()


def _write_fake_artifacts(tmp_path, specs):
    env = {}
    expected = []
    bases = {}
    for index, (variable, _) in enumerate(specs):
        payload = f"synthetic-artifact-{index}-{variable}".encode("utf-8")
        artifact = tmp_path / f"{variable}.bin"
        artifact.write_bytes(payload)
        env[variable] = str(artifact)
        expected.append(artifact.resolve())
        bases[variable] = hashlib.sha256(payload).hexdigest()
    return env, tuple(expected), bases


def test_default_target_aligns_with_app_and_installer_recipe():
    from app import __version__

    assert harness.DEFAULT_TARGET == "0.1.24"
    assert __version__ == harness.DEFAULT_TARGET
    recipe = (ROOT / "packaging" / "MajestyGuard.iss").read_text(encoding="utf-8")
    assert f"AppVersion={harness.DEFAULT_TARGET}" in recipe.splitlines()
    assert f"VersionInfoVersion={harness.DEFAULT_TARGET}.0" in recipe.splitlines()
    assert "PatchFromVersion" in recipe
    assert "RegQueryStringValue(HKCU, Key, 'DisplayVersion', Version)" in recipe
    assert "Version <> '{#PatchFromVersion}'" in recipe
    assert "PatchCenterSHA256" in recipe and "PatchDaemonSHA256" in recipe and "PatchUI_SHA256" in recipe

    build_update = (ROOT / "packaging" / "build_update.ps1").read_text(encoding="utf-8")
    assert r"^\d+\.\d+\.\d+$" in build_update
    assert re.fullmatch(r"\d+\.\d+\.\d+", "0.1.17")

    win_version = (ROOT / "packaging" / "windows_version.py").read_text(encoding="utf-8")
    assert 'f"AppVersion={__version__}"' in win_version
    assert 'f"VersionInfoVersion={__version__}.0"' in win_version
    for component in ("MajestyGuard", "MajestyGuardDaemon", "MajestyGuardUI"):
        assert component in win_version


def test_artifact_selection_supports_0117_to_0118_and_preserves_legacy_chains():
    assert harness.select_target({}) == "0.1.24"
    assert harness._prerequisites("0.1.24") == ("0.1.23",)
    assert harness.artifact_specs("0.1.24") == (
        ("MG_SETUP_0123", "d65d582e00b0e40a45122f5c9b8b7f1ccfc928db2d19d42f7df1d3f43affbece"),
        ("MG_UPDATE_0123_TO_0124", "545eef51cd0afb91baa506eca0566b12d6019d4e2dca04c6828267097e6aead6"),
        ("MG_SETUP_0124", "84110e87665b8bee30f7168670315ebab9ad5b87dbcc489c8eefeaf660aa6991"),
    )
    assert harness.select_target({"MG_TEST_SIGNED_TARGET": "0.1.23"}) == "0.1.23"
    assert harness._prerequisites("0.1.23") == ("0.1.21",)
    assert harness.artifact_specs("0.1.23") == (
        ("MG_SETUP_0121", "af46e0a97f32791f4e95a56b2aff4b9e5e57f6a6e8ef155d8b8218afc4f58c6a"),
        ("MG_SETUP_0123", "d65d582e00b0e40a45122f5c9b8b7f1ccfc928db2d19d42f7df1d3f43affbece"),
    )
    assert harness.select_target({"MG_TEST_SIGNED_TARGET": "0.1.22"}) == "0.1.22"
    assert harness._prerequisites("0.1.22") == ("0.1.21",)
    assert harness.artifact_specs("0.1.22") == (
        ("MG_SETUP_0121", "af46e0a97f32791f4e95a56b2aff4b9e5e57f6a6e8ef155d8b8218afc4f58c6a"),
        ("MG_UPDATE_0121_TO_0122", "7acf49c6009071d8bc0016645a291690aa50192ce03f9577ab53b477e291a0a6"),
        ("MG_SETUP_0122", "119735460eccd17ec5585bdfd88f91cdd7f1d7b80726c45b1baf43b8553bf1a7"),
    )
    assert harness._prerequisites("0.1.21") == ("0.1.20",)
    assert harness.artifact_specs("0.1.21") == (
        ("MG_SETUP_0120", "128eb999f1830813cd613dd2477996e5d4ddc0a2b3bc01e69731d7ae646cc375"),
        ("MG_UPDATE_0120_TO_0121", "140ae79bb8f910c6048544c0c24cbd3643f432e4bac79fee2f418ad65e3986a7"),
        ("MG_SETUP_0121", "af46e0a97f32791f4e95a56b2aff4b9e5e57f6a6e8ef155d8b8218afc4f58c6a"),
    )
    assert harness._prerequisites("0.1.20") == ("0.1.18",)
    assert harness.artifact_specs("0.1.20") == (
        ("MG_SETUP_0118", "a8eaf1a4f7d68ea067958eccf8f5ed997c273122d9fa0e8167d74393e5ec77db"),
        ("MG_UPDATE_0118_TO_0120", "55bab88d893e03c7eb194a8e6e98e33fc4dfa02abce076a30fbd0bfab5182f7f"),
        ("MG_SETUP_0120", "128eb999f1830813cd613dd2477996e5d4ddc0a2b3bc01e69731d7ae646cc375"),
    )
    assert harness._prerequisites("0.1.19") == ("0.1.18",)
    assert harness.artifact_specs("0.1.19")[0] == harness.artifact_specs("0.1.18")[-1]
    assert harness._prerequisites("0.1.18") == ("0.1.17",)
    assert harness.artifact_specs("0.1.18") == (
        ("MG_SETUP_0117", "e38dbad6ae696b605d7a2efde4f39196bc522f6f7cbec5094393500e6e2e7411"),
        ("MG_UPDATE_0117_TO_0118", "cde05ad87bf9ad0ebb17f6619e3c84b477673163c17c49fdd06ff114accf669c"),
        ("MG_SETUP_0118", "a8eaf1a4f7d68ea067958eccf8f5ed997c273122d9fa0e8167d74393e5ec77db"),
    )

    assert harness.select_target({"MG_TEST_SIGNED_TARGET": "0.1.16"}) == "0.1.16"
    assert harness._prerequisites("0.1.16") == ("0.1.14", "0.1.15")
    assert harness.artifact_specs("0.1.16") == (
        ("MG_SETUP_0114", "8b754720442a2439c63d749bc667a964c96f66b7793fc31f1431e2be8948a1f2"),
        ("MG_UPDATE_0114_TO_0115", "98875f8a0962ba4535e995761545428c092defefa396b0107a586b1f3ad479d3"),
        ("MG_UPDATE_0115_TO_0116", "095b2f157eca3c16e12e1d4136f5087df6bc1125c77af848f941c6b828824ade"),
        ("MG_SETUP_0116", "c810196df7e92b780a21e1ede113ff0b3f057326bd744064b66a6bece3d67922"),
    )

    expected_019 = {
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
    }
    for version, pair in expected_019.items():
        assert harness.select_target({"MG_TEST_SIGNED_TARGET": version}) == version
        assert harness._prerequisites(version) == ("0.1.9",)
        assert harness.artifact_specs(version) == (
            ("MG_SETUP_019", "7dd5f01c976601b1f0a4f5a96756ba37ec0811e06f6b164b70b4952b819ce986"),
            *pair,
        )


@pytest.mark.parametrize("target", ["0.1.10", "0.1.11", "0.1.12", "0.1.13", "0.1.16", "0.1.18", "0.1.19", "0.1.20", "0.1.21", "0.1.22", "0.1.23", "0.1.24"])
def test_checked_artifacts_resolves_and_verifies_offline_without_executing_binaries(tmp_path, target):
    original_specs = harness.artifact_specs(target)
    env, expected, digests = _write_fake_artifacts(tmp_path, original_specs)
    bases = {
        version: (var, digests[var])
        for version, (var, _) in harness._BASES.items()
        if var in digests
    }
    targets = {
        target: tuple((var, digests[var]) for var, _ in harness._TARGETS[target]),
    }
    inspected = []

    def fake_inspector(path):
        inspected.append(path)
        return {
            "Status": "Valid",
            "Subject": harness.EXPECTED_SIGNER_SUBJECT,
            "Thumbprint": harness.EXPECTED_SIGNER_THUMBPRINT,
        }

    resolved = harness.checked_artifacts(
        target,
        env,
        bases=bases,
        targets=targets,
        signature_inspector=fake_inspector,
    )
    assert resolved == expected
    assert inspected == list(expected)


@pytest.mark.parametrize("bad_target", ["", " ", "0.1.9", "0.1.14", "0.1.15", "0.1.17", "0.1.25", "0.1.18-rc1", "v0.1.18", "0.1", "0.1.018"])
def test_invalid_targets_are_rejected(bad_target):
    with pytest.raises(ValueError):
        harness.validate_target_version(bad_target)
    with pytest.raises(ValueError):
        harness._prerequisites(bad_target)
    with pytest.raises(ValueError):
        harness.artifact_specs(bad_target)
    with pytest.raises(ValueError):
        harness.select_target({"MG_TEST_SIGNED_TARGET": bad_target})
    with pytest.raises(ValueError):
        harness.checked_artifacts(bad_target, {})


@pytest.mark.parametrize(
    "bad_sequence",
    [
        (),
        ("0.1.18",),
        ("0.1.18", "0.1.17"),
        ("0.1.17", "0.1.17"),
        ("0.1.16", "0.1.15"),
        ("0.1.10", "0.1.9"),
        ("0.1.14", "0.1.16", "0.1.15"),
        ("0.1.17", "0.1.18-rc1"),
    ],
)
def test_upgrade_order_rejects_downgrades_repeats_and_invalid_versions(bad_sequence):
    with pytest.raises(ValueError):
        harness.validate_upgrade_order(bad_sequence)


def test_version_checks_and_update_transition_validation():
    assert harness.validate_installed_version("0.1.17", "0.1.17") == "0.1.17"
    assert harness.validate_upgrade_order(("0.1.17", "0.1.18")) == ("0.1.17", "0.1.18")
    assert harness.validate_upgrade_order(("0.1.14", "0.1.15", "0.1.16")) == ("0.1.14", "0.1.15", "0.1.16")
    harness.validate_update_transition("0.1.17", "0.1.17", "0.1.18")

    with pytest.raises(ValueError, match="Mismatched installed version"):
        harness.validate_installed_version("0.1.17", "0.1.18")
    with pytest.raises(ValueError, match="Mismatched installed version"):
        harness.validate_installed_version("0.1.18-rc1", "0.1.18")
    with pytest.raises(ValueError, match="existing installation"):
        harness.validate_update_transition(None, "0.1.17", "0.1.18")
    with pytest.raises(ValueError, match="Mismatched installed version"):
        harness.validate_update_transition("0.1.16", "0.1.17", "0.1.18")
    with pytest.raises(ValueError, match="Mismatched installed version"):
        harness.validate_update_transition("0.1.18", "0.1.17", "0.1.18")
    with pytest.raises(ValueError, match="Invalid upgrade order"):
        harness.validate_update_transition("0.1.18", "0.1.18", "0.1.17")


@pytest.mark.parametrize("bad_digest", [None, "", "TODO", "not-a-hash", "0" * 63, "A" * 64, "g" * 64])
def test_unconfigured_or_malformed_digests_fail_loudly(bad_digest):
    bad_bases = dict(harness._BASES, **{"0.1.17": ("MG_SETUP_0117", bad_digest)})
    with pytest.raises(ValueError, match="SHA-256"):
        harness.validate_target_version("0.1.18", bases=bad_bases)
    with pytest.raises(ValueError, match="SHA-256"):
        harness.checked_artifacts("0.1.18", {}, bases=bad_bases)

    bad_targets = dict(
        harness._TARGETS,
        **{
            "0.1.18": (
                ("MG_UPDATE_0117_TO_0118", bad_digest),
                harness._TARGETS["0.1.18"][1],
            )
        },
    )
    with pytest.raises(ValueError, match="SHA-256"):
        harness.validate_target_version("0.1.18", targets=bad_targets)


def test_non_monotonic_chain_config_is_rejected():
    bad_chains = dict(harness._PREREQUISITE_CHAINS, **{"0.1.18": ("0.1.18",)})
    with pytest.raises(ValueError, match="Invalid upgrade order"):
        harness.validate_target_version("0.1.18", chains=bad_chains)

    downgrade_chains = dict(harness._PREREQUISITE_CHAINS, **{"0.1.16": ("0.1.15", "0.1.14")})
    with pytest.raises(ValueError, match="Invalid upgrade order"):
        harness.validate_target_version("0.1.16", chains=downgrade_chains)

    missing_base_chains = dict(harness._PREREQUISITE_CHAINS, **{"0.1.18": ("0.1.16",)})
    with pytest.raises(ValueError, match="Missing base artifact definition"):
        harness.validate_target_version("0.1.18", chains=missing_base_chains)


def test_checked_artifacts_rejects_missing_env_vars_missing_files_dirs_and_wrong_hashes(tmp_path):
    specs = harness.artifact_specs("0.1.18")
    env, _, digests = _write_fake_artifacts(tmp_path, specs)
    bases = {"0.1.17": ("MG_SETUP_0117", digests["MG_SETUP_0117"])}
    targets = {
        "0.1.18": (
            ("MG_UPDATE_0117_TO_0118", digests["MG_UPDATE_0117_TO_0118"]),
            ("MG_SETUP_0118", digests["MG_SETUP_0118"]),
        ),
    }

    missing_env = dict(env)
    del missing_env["MG_UPDATE_0117_TO_0118"]
    with pytest.raises(ValueError, match="MG_UPDATE_0117_TO_0118"):
        harness.checked_artifacts("0.1.18", missing_env, bases=bases, targets=targets)

    blank_env = dict(env, MG_SETUP_0118="   ")
    with pytest.raises(ValueError, match="MG_SETUP_0118"):
        harness.checked_artifacts("0.1.18", blank_env, bases=bases, targets=targets)

    missing_file_env = dict(env, MG_SETUP_0117=str(tmp_path / "does-not-exist.exe"))
    with pytest.raises(FileNotFoundError):
        harness.checked_artifacts("0.1.18", missing_file_env, bases=bases, targets=targets)

    dir_env = dict(env, MG_SETUP_0117=str(tmp_path))
    with pytest.raises(FileNotFoundError, match="not a file"):
        harness.checked_artifacts("0.1.18", dir_env, bases=bases, targets=targets)

    Path(env["MG_SETUP_0118"]).write_bytes(b"tampered installer bytes")
    with pytest.raises(ValueError, match="Wrong artifact: MG_SETUP_0118"):
        harness.checked_artifacts("0.1.18", env, bases=bases, targets=targets)


@pytest.mark.parametrize(
    "bad_signature",
    [
        None,
        {},
        {"Status": "NotSigned", "Subject": harness.EXPECTED_SIGNER_SUBJECT, "Thumbprint": harness.EXPECTED_SIGNER_THUMBPRINT},
        {"Status": "HashMismatch", "Subject": harness.EXPECTED_SIGNER_SUBJECT, "Thumbprint": harness.EXPECTED_SIGNER_THUMBPRINT},
        {"Status": "UnknownError", "Subject": harness.EXPECTED_SIGNER_SUBJECT, "Thumbprint": harness.EXPECTED_SIGNER_THUMBPRINT},
        {"Status": "Valid", "Subject": "CN=OtherPublisher", "Thumbprint": harness.EXPECTED_SIGNER_THUMBPRINT},
        {"Status": "Valid", "Subject": harness.EXPECTED_SIGNER_SUBJECT, "Thumbprint": "0" * 40},
        {"Status": "Valid", "Subject": harness.EXPECTED_SIGNER_SUBJECT, "Thumbprint": "not-a-thumbprint"},
    ],
)
def test_authenticode_validation_rejects_mismatched_or_invalid_signatures(tmp_path, bad_signature):
    with pytest.raises(ValueError):
        harness.validate_authenticode_signature(bad_signature)

    specs = harness.artifact_specs("0.1.18")
    env, _, digests = _write_fake_artifacts(tmp_path, specs)
    bases = {"0.1.17": ("MG_SETUP_0117", digests["MG_SETUP_0117"])}
    targets = {
        "0.1.18": (
            ("MG_UPDATE_0117_TO_0118", digests["MG_UPDATE_0117_TO_0118"]),
            ("MG_SETUP_0118", digests["MG_SETUP_0118"]),
        ),
    }
    with pytest.raises(ValueError):
        harness.checked_artifacts(
            "0.1.18",
            env,
            bases=bases,
            targets=targets,
            signature_inspector=lambda _path: bad_signature,
        )


def test_authenticode_inspector_parses_metadata_without_executing_binary(tmp_path):
    dummy = tmp_path / "dummy.exe"
    dummy.write_bytes(b"not executed")
    seen = []
    payload = json.dumps({
        "Status": "Valid",
        "Subject": harness.EXPECTED_SIGNER_SUBJECT,
        "Thumbprint": harness.EXPECTED_SIGNER_THUMBPRINT.lower(),
    })

    def fake_runner(path):
        seen.append(path)
        return payload

    sig = harness.inspect_authenticode_signature(dummy, runner=fake_runner)
    assert seen == [dummy]
    harness.validate_authenticode_signature(sig)

    untrusted_same_signer = {
        "Status": "UnknownError",
        "SignerCertificate": {
            "Subject": harness.EXPECTED_SIGNER_SUBJECT,
            "Thumbprint": harness.EXPECTED_SIGNER_THUMBPRINT,
        },
    }
    harness.validate_authenticode_signature(untrusted_same_signer, require_valid=False)
    with pytest.raises(ValueError, match="subject"):
        harness.validate_authenticode_signature(
            {"Status": "UnknownError", "Subject": "CN=Wrong", "Thumbprint": harness.EXPECTED_SIGNER_THUMBPRINT},
            require_valid=False,
        )

    with pytest.raises(ValueError, match="Malformed"):
        harness.inspect_authenticode_signature(dummy, runner=lambda _path: "not-json")


def test_query_vm_identity_parses_and_validates_payload():
    guest = harness.query_vm_identity(
        runner=lambda *_a, **_kw: json.dumps({"Manufacturer": "Microsoft Corporation", "Model": "Virtual Machine"})
    )
    assert guest == {"Manufacturer": "Microsoft Corporation", "Model": "Virtual Machine"}

    with pytest.raises(RuntimeError, match="parse"):
        harness.query_vm_identity(runner=lambda *_a, **_kw: "not-json")
    with pytest.raises(RuntimeError, match="payload"):
        harness.query_vm_identity(runner=lambda *_a, **_kw: "[]")


def test_private_upgrade_test_carries_opt_in_skipif_marker():
    skip_marks = [
        mark for mark in getattr(harness.test_exact_private_release_upgrade, "pytestmark", [])
        if mark.name == "skipif"
    ]
    assert len(skip_marks) == 1
    assert skip_marks[0].args == (not harness.is_signed_upgrade_enabled(),)


def test_opt_in_and_isolated_user_guard_refuses_unsafe_environments():
    assert not harness.is_signed_upgrade_enabled({}, platform="win32")
    assert not harness.is_signed_upgrade_enabled({"MG_TEST_SIGNED_UPGRADE": "0"}, platform="win32")
    assert not harness.is_signed_upgrade_enabled({"MG_TEST_SIGNED_UPGRADE": "true"}, platform="win32")
    assert not harness.is_signed_upgrade_enabled({"MG_TEST_SIGNED_UPGRADE": "1"}, platform="linux")
    assert harness.is_signed_upgrade_enabled({"MG_TEST_SIGNED_UPGRADE": "1"}, platform="win32")

    vm_calls = []

    def unexpected_vm_probe():
        vm_calls.append("called")
        return {"Manufacturer": "Microsoft Corporation", "Model": "Virtual Machine"}

    # Unset / non-Windows / wrong opt-in
    with pytest.raises(RuntimeError, match="Windows"):
        harness.ensure_isolated_release_guest(
            env={"MG_TEST_SIGNED_UPGRADE": "1"},
            platform="linux",
            username_probe=lambda: "mgreleasetest",
            admin_probe=lambda: False,
            vm_probe=unexpected_vm_probe,
        )
    for bad_env in ({}, {"MG_TEST_SIGNED_UPGRADE": "0"}, {"MG_TEST_SIGNED_UPGRADE": "true"}):
        with pytest.raises(RuntimeError, match="MG_TEST_SIGNED_UPGRADE=1"):
            harness.ensure_isolated_release_guest(
                env=bad_env,
                platform="win32",
                username_probe=lambda: "mgreleasetest",
                admin_probe=lambda: False,
                vm_probe=unexpected_vm_probe,
            )

    # Wrong user or unreadable session user
    for bad_user in ("Administrator", "Default", "", "mgreleasetest "):
        with pytest.raises(RuntimeError, match="mgreleasetest"):
            harness.ensure_isolated_release_guest(
                env={"MG_TEST_SIGNED_UPGRADE": "1"},
                platform="win32",
                username_probe=lambda u=bad_user: u,
                admin_probe=lambda: False,
                vm_probe=unexpected_vm_probe,
            )

    def failing_login():
        raise OSError("no controlling terminal")

    with pytest.raises(RuntimeError, match="session user"):
        harness.ensure_isolated_release_guest(
            env={"MG_TEST_SIGNED_UPGRADE": "1"},
            platform="win32",
            username_probe=failing_login,
            admin_probe=lambda: False,
            vm_probe=unexpected_vm_probe,
        )

    # Elevated / administrator user
    with pytest.raises(RuntimeError, match="administrator"):
        harness.ensure_isolated_release_guest(
            env={"MG_TEST_SIGNED_UPGRADE": "1"},
            platform="win32",
            username_probe=lambda: "mgreleasetest",
            admin_probe=lambda: True,
            vm_probe=unexpected_vm_probe,
        )
    assert vm_calls == []

    # Non-VM or malformed hardware metadata
    for bad_guest in (
        {"Manufacturer": "Dell Inc.", "Model": "Latitude 5430"},
        {"Manufacturer": "LENOVO", "Model": "21HM"},
        {},
        None,
    ):
        with pytest.raises(RuntimeError, match="virtual machine"):
            harness.ensure_isolated_release_guest(
                env={"MG_TEST_SIGNED_UPGRADE": "1"},
                platform="win32",
                username_probe=lambda: "MGReleaseTest",
                admin_probe=lambda: False,
                vm_probe=lambda g=bad_guest: g,
            )

    # Recognized disposable VMs pass cleanly
    for manufacturer, model in sorted(harness.ALLOWED_VM_MODELS):
        user, identity = harness.ensure_isolated_release_guest(
            env={"MG_TEST_SIGNED_UPGRADE": "1"},
            platform="win32",
            username_probe=lambda: "MGReleaseTest",
            admin_probe=lambda: False,
            vm_probe=lambda m=manufacturer, d=model: {"Manufacturer": m, "Model": d},
        )
        assert user == "MGReleaseTest"
        assert identity == (manufacturer, model)

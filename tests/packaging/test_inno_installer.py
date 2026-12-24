from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_installer_is_current_user_only_and_requires_manual_start():
    text = (ROOT / "packaging" / "MajestyGuard.iss").read_text(encoding="utf-8")

    assert "PrivilegesRequired=lowest" in text
    assert "PrivilegesRequiredOverridesAllowed" not in text
    assert "{localappdata}\\Programs\\MajestyGuard" in text
    assert 'UninstallDisplayIcon={app}\\MajestyGuard\\MajestyGuard.exe' in text
    assert 'Name: "{autoprograms}\\MajestyGuard"' in text
    assert 'Name: "startup"; Description: "Start MajestyGuard when I sign in"; Flags: unchecked' in text
    assert 'Name: "{userstartup}\\MajestyGuard";' in text
    assert 'Parameters: "--background"; Tasks: startup' in text
    assert 'Type: files; Name: "{userstartup}\\MajestyGuard.lnk"; Tasks: not startup' in text
    assert "Check: RemoveStartupShortcut" in text and "Result := not WizardSilent" in text
    assert "Local\\MajestyGuardUI,Local\\MajestyGuardEnrollment" in text
    assert "ArchitecturesAllowed=x64os" in text
    assert "MinVersion=10.0.22000" in text
    assert "[Registry]" not in text
    assert "[Run]" not in text


def test_installer_does_not_contain_legacy_privileged_integrations():
    text = (ROOT / "packaging" / "MajestyGuard.iss").read_text(encoding="utf-8").lower()

    assert "credential provider" not in text
    assert "safeboot" not in text
    assert "hosts file" not in text
    assert "new-service" not in text


def test_installer_waits_for_protection_to_exit_without_shutting_apps_down():
    text = (ROOT / "packaging" / "MajestyGuard.iss").read_text(encoding="utf-8")
    assert "AppMutex=Local\\MajestyGuardControlCenter,Global\\MajestyGuardDaemon,Global\\MajestyGuardMonitor" in text
    assert "CloseApplications=no" in text and "RestartApplications=no" in text
    assert "taskkill" not in text.lower()
    assert "SetupIconFile={#BrandIcon}" in text
    for script in ("build_bundle.ps1", "build_update.ps1"):
        builder = (ROOT / "packaging" / script).read_text(encoding="utf-8")
        assert "render_brand_icon.py" in builder and '"/DBrandIcon=$brandIcon"' in builder


def test_uninstall_preserves_enrollment_unless_explicitly_selected():
    text = (ROOT / "packaging" / "MajestyGuard.iss").read_text(encoding="utf-8")

    assert "Remove enrollment and diagnostic data" in text
    assert "usPostUninstall" in text and "UninstallSilent" in text
    assert "MB_DEFBUTTON2" in text
    assert "embeddings_v2.npy" in text
    assert "{localappdata}\\MajestyGuard" in text

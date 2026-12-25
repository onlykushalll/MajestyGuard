import pytest
import winreg
import subprocess
import time
from types import SimpleNamespace
from virtual_camera_detector import (
    VirtualCameraDetector,
    is_virtual_camera,
    invalidate_camera_cache,
    _VIRTUAL_CAMERA_CLSIDS
)

def test_obs_virtual_camera_clsid_stays_blocked():
    assert "{A3FCE0F5-3493-419F-958A-ABA1250EC20B}" in _VIRTUAL_CAMERA_CLSIDS

def test_standard_vfw_capture_class_is_not_blocked():
    assert "{860BB310-5D01-11D0-BD3B-00A0C911CE86}" not in _VIRTUAL_CAMERA_CLSIDS

# ── Mock Classes for Winreg and Subprocess ───────────────────────────────────

class MockKey:
    def __init__(self, name):
        self.name = name
    def __enter__(self):
        return self
    def __exit__(self, exc_type, exc_val, exc_tb):
        pass
    def Close(self):
        pass

class MockCompletedProcess:
    def __init__(self, returncode, stdout, stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr

# Helper to configure mock subprocess responses
def get_mock_run(wmic_output="", ps_mf_output="", ps_hw_output="", ps_name_output="", pnputil_output=""):
    def mock_run(args, **kwargs):
        from pathlib import Path
        tool = Path(args[0])
        assert tool.is_absolute()
        cmd = tool.stem.lower()
        if cmd == "pnputil" or cmd.endswith("pnputil.exe"):
            return MockCompletedProcess(0 if pnputil_output else 1, pnputil_output)
        elif cmd == "wmic":
            return MockCompletedProcess(0 if wmic_output else 1, wmic_output)
        elif cmd == "powershell":
            ps_cmd = args[-1]
            if "VideoCapture" in ps_cmd and "ConvertTo-Json" in ps_cmd:
                return MockCompletedProcess(0, ps_mf_output)
            elif "VideoCapture" in ps_cmd:
                return MockCompletedProcess(0, ps_name_output)
            elif "Get-PnpDevice" in ps_cmd:
                return MockCompletedProcess(0, ps_hw_output)
        return MockCompletedProcess(1, "")
    return mock_run

# ── Tests for VirtualCameraDetector ──────────────────────────────────────────

def test_virtual_camera_detector_caching(monkeypatch):
    detector = VirtualCameraDetector()
    call_count = 0

    def mock_detect(camera_index):
        nonlocal call_count
        call_count += 1
        return False

    monkeypatch.setattr(detector, "_detect", mock_detect)

    # First call: invokes _detect
    assert not detector.is_virtual(0)
    assert call_count == 1

    # Second call: uses cache, call_count remains 1
    assert not detector.is_virtual(0)
    assert call_count == 1

    # Invalidate cache
    detector.invalidate_cache()
    assert not detector.is_virtual(0)
    assert call_count == 2


def test_virtual_camera_detector_fails_closed_while_refresh_is_in_progress():
    detector = VirtualCameraDetector()
    detector._inflight_wait_s = 0.05
    detector._updating.add(0)

    assert detector.is_virtual(0) is True

def test_virtual_camera_detector_by_name(monkeypatch):
    detector = VirtualCameraDetector()

    # Mock wmic returning OBS Virtual Camera
    monkeypatch.setattr(subprocess, "run", get_mock_run(wmic_output="Name=OBS Virtual Camera\n"))
    
    # OBS Virtual Camera should be flagged by name matching _VIRTUAL_CAMERA_NAMES
    assert detector._detect(0) is True

def test_virtual_camera_detector_by_clsid(monkeypatch):
    detector = VirtualCameraDetector()

    # Mock camera name as "OBS Virtual Camera"
    monkeypatch.setattr(subprocess, "run", get_mock_run(wmic_output="Name=OBS Virtual Camera\n"))

    # Mock winreg database containing OBS virtual CLSID
    def mock_open_key(key, sub_key, *args, **kwargs):
        if sub_key in [r"SOFTWARE\Classes\CLSID", "{A3FCE0F5-3493-419F-958A-ABA1250EC20B}"]:
            return MockKey(sub_key)
        raise FileNotFoundError("Key not found")

    def mock_query_value_ex(key, name):
        if key.name == "{A3FCE0F5-3493-419F-958A-ABA1250EC20B}":
            return "OBS Virtual Camera", 1
        raise FileNotFoundError("Value not found")

    monkeypatch.setattr(winreg, "OpenKey", mock_open_key)
    monkeypatch.setattr(winreg, "QueryValueEx", mock_query_value_ex)

    assert detector._check_clsid_blocklist("OBS Virtual Camera") is True
    # Non-matching name should not trigger block
    assert detector._check_clsid_blocklist("Integrated Webcam") is False

def test_virtual_camera_detector_by_mf_source(monkeypatch):
    detector = VirtualCameraDetector()

    # Mock camera name as "Integrated Webcam" to pass name check
    # Mock powershell MF source returning a list with "Windows Virtual Camera" at index 1
    ps_mf_json = '[{"Name":"Integrated Webcam","Id":"usb1"},{"Name":"Windows Virtual Camera","Id":"virtual1"}]'
    monkeypatch.setattr(subprocess, "run", get_mock_run(wmic_output="Name=Integrated Webcam\n", ps_mf_output=ps_mf_json))

    # Index 0 is hardware (Integrated Webcam)
    assert detector._check_mf_hardware_source(0) is True
    # Index 1 is confirmed virtual camera
    assert detector._check_mf_hardware_source(1) is False

def test_virtual_camera_detector_by_hw_id_virtual(monkeypatch):
    detector = VirtualCameraDetector()

    # Mock wmic returning a camera name, and setupapi returning a ROOT\\ device ID
    ps_hw_json = '[{"FriendlyName":"Integrated Webcam","HardwareID":["ROOT\\\\OBSVIRTUALCAMERA"]}]'
    monkeypatch.setattr(subprocess, "run", get_mock_run(wmic_output="Name=Integrated Webcam\n", ps_hw_output=ps_hw_json))

    # Should flag virtual since hw ID starts with ROOT\ (in _VIRTUAL_HW_ID_PREFIXES)
    assert detector._detect(0) is True

def test_virtual_camera_detector_by_hw_id_non_physical(monkeypatch):
    detector = VirtualCameraDetector()

    # Mock setupapi returning an unrecognized bus ID (not USB, PCI, ACPI, SWD)
    ps_hw_json = '[{"FriendlyName":"Integrated Webcam","HardwareID":["UNKNOWN\\\\DEVICEID"]}]'
    monkeypatch.setattr(subprocess, "run", get_mock_run(wmic_output="Name=Integrated Webcam\n", ps_hw_output=ps_hw_json))

    # Should flag virtual since hw ID lacks physical prefixes
    assert detector._detect(0) is True

def test_virtual_camera_detector_physical_happy_path(monkeypatch):
    detector = VirtualCameraDetector()

    # Mock normal physical camera name and hardware ID (USB\)
    ps_hw_json = '[{"FriendlyName":"Integrated Webcam","HardwareID":["USB\\\\VID_04F2&PID_B6D8"]}]'
    monkeypatch.setattr(subprocess, "run", get_mock_run(wmic_output="Name=Integrated Webcam\n", ps_hw_output=ps_hw_json))

    # Should return False (not virtual)
    assert detector._detect(0) is False

def test_virtual_camera_detector_verifies_physical_via_pnputil_when_wmic_and_ps_are_dead(monkeypatch):
    """MG-D-06 live fix: on current Win11 (wmic removed, WinRT/PS broken in
    detached contexts) the pnputil enumeration alone must provide enough
    positive physical evidence to clear the camera — while still going
    through the name blocklist and CLSID cross-reference."""
    detector = VirtualCameraDetector()

    pnputil_out = (
        "Microsoft PnP Utility\n\n"
        "Instance ID:                USB\\VID_0C45&PID_6730&MI_00\\6&de2538b&0&0000\n"
        "Device Description:         Integrated Webcam\n"
        "Class Name:                 Camera\n"
        "Status:                     Started\n"
    )
    # wmic and every PowerShell path fail (empty outputs -> returncode 1)
    monkeypatch.setattr(subprocess, "run", get_mock_run(pnputil_output=pnputil_out))

    assert detector._get_camera_name(0) == "Integrated Webcam"
    assert detector._detect(0) is False


def test_virtual_camera_detector_blocks_root_device_via_pnputil(monkeypatch):
    """A ROOT\\ enumerated device listed by pnputil must stay blocked —
    pnputil as an evidence source must not weaken the virtual-camera
    verdicts."""
    detector = VirtualCameraDetector()

    pnputil_out = (
        "Microsoft PnP Utility\n\n"
        "Instance ID:                ROOT\\OBSVIRTUALCAMERA\\0000\n"
        "Device Description:         OBS Virtual Camera\n"
        "Class Name:                 Camera\n"
        "Status:                     Started\n"
    )
    monkeypatch.setattr(subprocess, "run", get_mock_run(pnputil_output=pnputil_out))

    # Blocked by name blocklist (and would also be by ROOT\ hardware prefix)
    assert detector._get_camera_name(0) == "OBS Virtual Camera"
    assert detector._detect(0) is True


def test_public_api_wrappers(monkeypatch):
    # Test public entry points is_virtual_camera and invalidate_camera_cache
    call_count = 0
    def mock_is_virtual(self, index):
        nonlocal call_count
        call_count += 1
        return True

    monkeypatch.setattr(VirtualCameraDetector, "is_virtual", mock_is_virtual)
    
    assert is_virtual_camera(0) is True
    assert call_count == 1

    # Invalidate cache wrapper call
    cache_cleared = False
    def mock_invalidate_cache(self):
        nonlocal cache_cleared
        cache_cleared = True

    monkeypatch.setattr(VirtualCameraDetector, "invalidate_cache", mock_invalidate_cache)
    invalidate_camera_cache()
    assert cache_cleared


def test_virtual_camera_detector_re_evaluates_synchronously_when_ttl_expires(monkeypatch):
    detector = VirtualCameraDetector()
    current_time = 100.0
    detect_return = False

    def mock_time():
        return current_time

    def mock_detect(camera_index):
        return detect_return

    monkeypatch.setattr(time, "monotonic", mock_time)
    monkeypatch.setattr(detector, "_detect", mock_detect)

    # Initial call at t=100.0: physical camera
    assert detector.is_virtual(0) is False

    # Still within TTL (< 30s): returns cached False even if detect_return changed
    current_time = 120.0
    detect_return = True
    assert detector.is_virtual(0) is False

    # TTL expired (t=131.0 > 100.0 + 30.0): re-evaluates synchronously and returns True
    current_time = 131.0
    assert detector.is_virtual(0) is True


def test_out_of_range_camera_index_never_falls_back_to_index_zero(monkeypatch):
    detector = VirtualCameraDetector()
    pnputil_out = (
        "Microsoft PnP Utility\n\n"
        "Instance ID:                USB\\VID_0C45&PID_6730&MI_00\\6&de2538b&0&0000\n"
        "Device Description:         Integrated Webcam\n"
        "Class Name:                 Camera\n"
        "Status:                     Started\n"
    )
    monkeypatch.setattr(subprocess, "run", get_mock_run(pnputil_output=pnputil_out))

    assert detector._get_camera_name(-1) is None
    assert detector._get_camera_name(1) is None
    assert detector._detect(1) is True


def test_empty_friendly_name_never_matches_camera_hardware_id(monkeypatch):
    detector = VirtualCameraDetector()
    ps_hw_json = '[{"FriendlyName":"","HardwareID":["USB\\\\VID_04F2&PID_B6D8"]}]'
    monkeypatch.setattr(subprocess, "run", get_mock_run(wmic_output="Name=Unknown DirectShow Camera\n", ps_hw_output=ps_hw_json))

    assert detector._get_hardware_id("Unknown DirectShow Camera") is None
    assert detector._detect(0) is True


def test_pnputil_never_returns_stopped_or_disabled_cameras(monkeypatch):
    detector = VirtualCameraDetector()
    pnputil_out = (
        "Microsoft PnP Utility\n\n"
        "Instance ID:                USB\\VID_0C45&PID_6730&MI_00\\6&de2538b&0&0000\n"
        "Device Description:         Integrated Webcam\n"
        "Class Name:                 Camera\n"
        "Status:                     Disabled\n"
    )
    monkeypatch.setattr(subprocess, "run", get_mock_run(pnputil_output=pnputil_out))
    assert detector._enumerate_pnputil_cameras_uncached() == []



@pytest.fixture(autouse=True)
def _no_live_directshow(monkeypatch):
    """Keep these tests independent of the cameras on the machine running them."""
    monkeypatch.setattr("dshow_devices.directshow_cameras", lambda: None)


def test_directshow_entry_without_hardware_path_is_blocked(monkeypatch):
    devices = [("Webcam", "\\\\?\\usb#vid_0c45#x"), ("OBS Virtual Camera", ""),
               ("Other", "\\\\?\\swd#vcamdevapi#x"), ("Driver cam", "\\\\?\\root#camera#0")]
    monkeypatch.setattr("dshow_devices.directshow_cameras", lambda: devices)
    detector = VirtualCameraDetector()
    assert [detector._directshow_software_camera(i) for i in range(5)] == [False, True, True, True, False]

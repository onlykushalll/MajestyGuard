"""User Account Control (UAC) context and explicit-elevation policy helper.

Routine MajestyGuard UI, monitoring, enrollment, and lock-overlay workflows
always execute in standard user context without silent auto-elevation or
privileged dev autostart. Explicit elevation is permitted only for specific
machine-level administrative actions after explicit user consent, with clean
fallbacks when UAC is canceled, denied, or unavailable.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
from dataclasses import dataclass
from enum import Enum
import os
from pathlib import Path
import subprocess
import sys
from typing import Callable, Optional, Sequence


ROUTINE_USER_ACTIONS = frozenset({
    "control_center",
    "monitor_daemon",
    "lock_overlay",
    "enroll_face",
    "open_diagnostics",
    "settings_update",
})

PRIVILEGED_ACTIONS = frozenset({
    "install_service",
    "uninstall_service",
    "register_credential_provider",
    "security_cleanup",
    "repair_programdata_acl",
})

_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_TOKEN_SESSION_ID = 12
_TOKEN_ELEVATION_TYPE = 18
_TOKEN_ELEVATION = 20

_ELEVATION_TYPE_DEFAULT = 1
_ELEVATION_TYPE_FULL = 2
_ELEVATION_TYPE_LIMITED = 3

_SEE_MASK_NOCLOSEPROCESS = 0x00000040
_SEE_MASK_FLAG_NO_UI = 0x00000400
_SW_SHOWNORMAL = 1
_WAIT_OBJECT_0 = 0

_ERROR_ACCESS_DENIED = 5
_ERROR_ELEVATION_REQUIRED = 740
_ERROR_CANCELLED = 1223
_ERROR_PRIVILEGE_NOT_HELD = 1314

_SYSTEM_SID_STR = "S-1-5-18"
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400


class ElevationType(str, Enum):
    FULL = "full"
    LIMITED = "limited"
    DEFAULT = "default"
    UNKNOWN = "unknown"
    NON_WINDOWS = "non_windows"


class ElevationOutcome(str, Enum):
    ALREADY_ELEVATED = "already_elevated"
    ELEVATED_LAUNCHED = "elevated_launched"
    CANCELLED = "cancelled"
    ACCESS_DENIED = "access_denied"
    UNAVAILABLE = "unavailable"
    NOT_ALLOWED = "not_allowed"


@dataclass(frozen=True)
class ElevationContext:
    is_elevated: bool
    elevation_type: ElevationType
    is_interactive: bool
    is_system: bool
    can_request_elevation: bool
    platform: str


@dataclass(frozen=True)
class ElevationResult:
    action: str
    outcome: ElevationOutcome
    ok: bool
    fallback_message: str
    exit_code: Optional[int] = None
    error_code: Optional[int] = None


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]


class _TOKEN_USER_STRUCT(ctypes.Structure):
    _fields_ = [("User", _SID_AND_ATTRIBUTES)]


class _TOKEN_ELEVATION_STRUCT(ctypes.Structure):
    _fields_ = [("TokenIsElevated", wintypes.DWORD)]


class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("fMask", ctypes.c_ulong),
        ("hwnd", wintypes.HWND),
        ("lpVerb", wintypes.LPCWSTR),
        ("lpFile", wintypes.LPCWSTR),
        ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR),
        ("nShow", ctypes.c_int),
        ("hInstApp", wintypes.HINSTANCE),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", wintypes.LPCWSTR),
        ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD),
        ("hIconOrMonitor", wintypes.HANDLE),
        ("hProcess", wintypes.HANDLE),
    ]


def _bind_uac_win32(k32, advapi32, shell32) -> None:
    specs = (
        (k32, "GetCurrentProcess", [], wintypes.HANDLE),
        (k32, "CloseHandle", [wintypes.HANDLE], wintypes.BOOL),
        (k32, "WaitForSingleObject", [wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
        (k32, "GetExitCodeProcess", [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
        (k32, "GetFileAttributesW", [wintypes.LPCWSTR], wintypes.DWORD),
        (
            advapi32,
            "OpenProcessToken",
            [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)],
            wintypes.BOOL,
        ),
        (
            advapi32,
            "GetTokenInformation",
            [
                wintypes.HANDLE,
                ctypes.c_int,
                ctypes.c_void_p,
                wintypes.DWORD,
                ctypes.POINTER(wintypes.DWORD),
            ],
            wintypes.BOOL,
        ),
        (
            advapi32,
            "ConvertSidToStringSidW",
            [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)],
            wintypes.BOOL,
        ),
        (k32, "LocalFree", [ctypes.c_void_p], ctypes.c_void_p),
        (shell32, "IsUserAnAdmin", [], wintypes.BOOL),
        (shell32, "ShellExecuteExW", [ctypes.POINTER(_SHELLEXECUTEINFOW)], wintypes.BOOL),
    )
    for dll, name, argtypes, restype in specs:
        fn = getattr(dll, name, None)
        if fn is None:
            continue
        try:
            fn.argtypes = argtypes
            fn.restype = restype
        except AttributeError:
            pass


def _query_token_elevation(token, advapi32) -> Optional[bool]:
    elev = _TOKEN_ELEVATION_STRUCT()
    returned = wintypes.DWORD(0)
    ok = advapi32.GetTokenInformation(
        token,
        _TOKEN_ELEVATION,
        ctypes.byref(elev),
        ctypes.sizeof(elev),
        ctypes.byref(returned),
    )
    if not ok:
        return None
    return bool(elev.TokenIsElevated)


def _query_token_elevation_type(token, advapi32) -> ElevationType:
    val = wintypes.DWORD(0)
    returned = wintypes.DWORD(0)
    ok = advapi32.GetTokenInformation(
        token,
        _TOKEN_ELEVATION_TYPE,
        ctypes.byref(val),
        ctypes.sizeof(val),
        ctypes.byref(returned),
    )
    if not ok:
        return ElevationType.UNKNOWN
    return {
        _ELEVATION_TYPE_DEFAULT: ElevationType.DEFAULT,
        _ELEVATION_TYPE_FULL: ElevationType.FULL,
        _ELEVATION_TYPE_LIMITED: ElevationType.LIMITED,
    }.get(int(val.value), ElevationType.UNKNOWN)


def _query_token_session_id(token, advapi32) -> Optional[int]:
    val = wintypes.DWORD(0)
    returned = wintypes.DWORD(0)
    ok = advapi32.GetTokenInformation(
        token,
        _TOKEN_SESSION_ID,
        ctypes.byref(val),
        ctypes.sizeof(val),
        ctypes.byref(returned),
    )
    return int(val.value) if ok else None


def _query_token_is_system(token, k32, advapi32) -> bool:
    needed = wintypes.DWORD(0)
    advapi32.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(needed))
    if needed.value <= 0:
        return False
    buf = ctypes.create_string_buffer(needed.value)
    if not advapi32.GetTokenInformation(token, _TOKEN_USER, buf, needed.value, ctypes.byref(needed)):
        return False
    tu = ctypes.cast(buf, ctypes.POINTER(_TOKEN_USER_STRUCT)).contents
    sid_str_ptr = wintypes.LPWSTR()
    if not advapi32.ConvertSidToStringSidW(tu.User.Sid, ctypes.byref(sid_str_ptr)):
        return False
    try:
        return (sid_str_ptr.value or "") == _SYSTEM_SID_STR
    finally:
        if sid_str_ptr:
            k32.LocalFree(sid_str_ptr)


def get_elevation_context(
    *,
    kernel32=None,
    advapi32=None,
    shell32=None,
) -> ElevationContext:
    """Detect whether the current process is elevated, standard user, or system."""
    if os.name != "nt" and kernel32 is None:
        return ElevationContext(
            is_elevated=False,
            elevation_type=ElevationType.NON_WINDOWS,
            is_interactive=False,
            is_system=False,
            can_request_elevation=False,
            platform=sys.platform,
        )

    k32 = kernel32 or ctypes.WinDLL("kernel32", use_last_error=True)
    adv = advapi32 or ctypes.WinDLL("advapi32", use_last_error=True)
    sh32 = shell32 or ctypes.WinDLL("shell32", use_last_error=True)
    _bind_uac_win32(k32, adv, sh32)

    is_admin = False
    elevation_type = ElevationType.UNKNOWN
    is_system = False
    is_interactive = True

    token = wintypes.HANDLE()
    opened = bool(adv.OpenProcessToken(k32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)))
    if opened and token:
        try:
            elev_flag = _query_token_elevation(token, adv)
            if elev_flag is not None:
                is_admin = elev_flag
            else:
                try:
                    is_admin = bool(sh32.IsUserAnAdmin())
                except Exception:
                    is_admin = False
            elevation_type = _query_token_elevation_type(token, adv)
            is_system = _query_token_is_system(token, k32, adv)
            session_id = _query_token_session_id(token, adv)
            if session_id is not None:
                is_interactive = session_id > 0 and not is_system
            elif is_system:
                is_interactive = False
        finally:
            k32.CloseHandle(token)
    else:
        try:
            is_admin = bool(sh32.IsUserAnAdmin())
        except Exception:
            is_admin = False
        is_interactive = False

    can_request = bool(is_interactive and not is_system)
    return ElevationContext(
        is_elevated=is_admin,
        elevation_type=elevation_type,
        is_interactive=is_interactive,
        is_system=is_system,
        can_request_elevation=can_request,
        platform=sys.platform,
    )


def is_elevated() -> bool:
    """Return True only when the current token holds elevated privileges."""
    return get_elevation_context().is_elevated


def should_auto_elevate_startup() -> bool:
    """Routine startup and dev autostart must never silently auto-elevate."""
    return False


def requires_elevation(action: str) -> bool:
    """Return True only for explicit machine-administration actions."""
    return action in PRIVILEGED_ACTIONS


def assess_runtime_scope(
    action: str,
    context: Optional[ElevationContext] = None,
) -> dict[str, object]:
    """Verify routine UI/monitoring actions remain user-scoped without silent elevation."""
    ctx = context or get_elevation_context()
    is_routine = action in ROUTINE_USER_ACTIONS
    is_privileged = action in PRIVILEGED_ACTIONS
    return {
        "action": action,
        "is_routine": is_routine,
        "requires_elevation": is_privileged,
        "allow_silent_relaunch": False,
        "allow_dev_autostart": False,
        "overprivileged": bool(is_routine and ctx.is_elevated),
    }


def _default_trusted_roots() -> tuple[Path, ...]:
    roots: list[Path] = []
    for env_name in ("ProgramFiles", "ProgramFiles(x86)", "SystemRoot"):
        raw = os.environ.get(env_name, "").strip()
        if raw:
            base = Path(raw)
            if env_name == "SystemRoot":
                roots.append(base / "System32")
            else:
                roots.append(base)
    return tuple(roots)


def _has_reparse_component(path: Path, *, require_exists: bool = True) -> bool:
    if os.name == "nt":
        attributes = ctypes.WinDLL("kernel32", use_last_error=True).GetFileAttributesW
        attributes.argtypes = [wintypes.LPCWSTR]
        attributes.restype = wintypes.DWORD
    current = path
    while True:
        try:
            if current.is_symlink():
                return True
            if os.name == "nt":
                attrs = attributes(str(current))
                if attrs == 0xFFFFFFFF:
                    if require_exists or ctypes.get_last_error() not in (2, 3):
                        return True
                elif attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
                    return True
        except OSError:
            return True
        parent = current.parent
        if parent == current:
            break
        current = parent
    return False


def _is_under_root(path: Path, root: Path) -> bool:
    try:
        resolved_path = os.path.normcase(str(path.resolve(strict=False)))
        resolved_root = os.path.normcase(str(root.resolve(strict=False))).rstrip("\\/")
    except OSError:
        return False
    if not resolved_root:
        return False
    return resolved_path == resolved_root or resolved_path.startswith(resolved_root + os.sep)


def is_trusted_elevation_target(
    executable: Path | str,
    *,
    trusted_roots: Optional[Sequence[Path | str]] = None,
    require_exists: bool = True,
) -> bool:
    """Reject UNC, relative, reparse-point, C:\\tmp, or user-writable targets."""
    raw = str(executable).strip()
    if not raw or raw.startswith("\\\\"):
        return False
    candidate = Path(raw)
    if not candidate.is_absolute():
        return False

    blocked_roots = (
        Path("C:\\tmp"),
        *(
            Path(val)
            for env_name in ("TEMP", "TMP", "LOCALAPPDATA", "APPDATA")
            if (val := os.environ.get(env_name, "").strip())
        ),
    )
    for blocked in blocked_roots:
        if _is_under_root(candidate, blocked):
            return False

    if _has_reparse_component(candidate, require_exists=require_exists):
        return False

    roots = tuple(Path(r) for r in trusted_roots) if trusted_roots is not None else _default_trusted_roots()
    if not roots or not any(_is_under_root(candidate, root) for root in roots):
        return False

    if require_exists and not candidate.is_file():
        return False
    return True


def request_elevation(
    action: str,
    executable: Path | str,
    args: Sequence[str] = (),
    *,
    explicit_user_consent: bool = False,
    wait: bool = False,
    timeout_ms: int = 30000,
    working_directory: Optional[Path | str] = None,
    context: Optional[ElevationContext] = None,
    trusted_roots: Optional[Sequence[Path | str]] = None,
    require_target_exists: bool = True,
    shell_execute_ex: Optional[Callable[[object], tuple[bool, int]]] = None,
    direct_runner: Optional[Callable[[list[str]], int]] = None,
) -> ElevationResult:
    """Request explicit UAC elevation for an allowlisted admin action with safe fallback."""
    if action not in PRIVILEGED_ACTIONS:
        return ElevationResult(
            action=action,
            outcome=ElevationOutcome.NOT_ALLOWED,
            ok=False,
            fallback_message=(
                f"Action '{action}' is user-scoped or unsupported for elevation; "
                "continuing without administrator privileges."
            ),
        )

    if not explicit_user_consent:
        return ElevationResult(
            action=action,
            outcome=ElevationOutcome.NOT_ALLOWED,
            ok=False,
            fallback_message="Explicit user approval is required before requesting administrator elevation.",
        )

    if not is_trusted_elevation_target(
        executable,
        trusted_roots=trusted_roots,
        require_exists=require_target_exists,
    ):
        return ElevationResult(
            action=action,
            outcome=ElevationOutcome.UNAVAILABLE,
            ok=False,
            fallback_message=(
                "Administrative action target failed path/trust validation. "
                "Continuing in standard user mode."
            ),
        )

    ctx = context or get_elevation_context()
    target = Path(os.path.abspath(str(executable)))
    arg_list = [str(a) for a in args]

    if ctx.is_elevated:
        exit_code = None
        if direct_runner is not None:
            exit_code = int(direct_runner([str(target), *arg_list]))
        return ElevationResult(
            action=action,
            outcome=ElevationOutcome.ALREADY_ELEVATED,
            ok=True,
            fallback_message="",
            exit_code=exit_code,
        )

    if not ctx.can_request_elevation:
        return ElevationResult(
            action=action,
            outcome=ElevationOutcome.UNAVAILABLE,
            ok=False,
            fallback_message=(
                "Administrator elevation is unavailable in this session. "
                "Continuing in standard user mode."
            ),
        )

    workdir = str(Path(working_directory)) if working_directory else str(target.parent)
    params = subprocess.list2cmdline(arg_list) if arg_list else None

    if shell_execute_ex is not None:
        info = _SHELLEXECUTEINFOW()
        info.cbSize = ctypes.sizeof(_SHELLEXECUTEINFOW)
        info.fMask = _SEE_MASK_NOCLOSEPROCESS | _SEE_MASK_FLAG_NO_UI
        info.lpVerb = "runas"
        info.lpFile = str(target)
        info.lpParameters = params
        info.lpDirectory = workdir
        info.nShow = _SW_SHOWNORMAL
        ok, err = shell_execute_ex(info)
        return _map_elevation_launch_result(
            action,
            ok=ok,
            err=err,
            h_process=info.hProcess,
            wait=wait,
            timeout_ms=timeout_ms,
            k32=None,
        )

    if os.name != "nt":
        return ElevationResult(
            action=action,
            outcome=ElevationOutcome.UNAVAILABLE,
            ok=False,
            fallback_message="UAC elevation is only supported on Windows. Continuing in standard user mode.",
        )

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    sh32 = ctypes.WinDLL("shell32", use_last_error=True)
    _bind_uac_win32(k32, adv, sh32)

    info = _SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(_SHELLEXECUTEINFOW)
    info.fMask = _SEE_MASK_NOCLOSEPROCESS | _SEE_MASK_FLAG_NO_UI
    info.lpVerb = "runas"
    info.lpFile = str(target)
    info.lpParameters = params
    info.lpDirectory = workdir
    info.nShow = _SW_SHOWNORMAL

    ctypes.set_last_error(0)
    ok = bool(sh32.ShellExecuteExW(ctypes.byref(info)))
    err = int(ctypes.get_last_error())
    return _map_elevation_launch_result(
        action,
        ok=ok,
        err=err,
        h_process=info.hProcess,
        wait=wait,
        timeout_ms=timeout_ms,
        k32=k32,
    )


def _map_elevation_launch_result(
    action: str,
    *,
    ok: bool,
    err: int,
    h_process,
    wait: bool,
    timeout_ms: int,
    k32,
) -> ElevationResult:
    try:
        if not ok:
            if err == _ERROR_CANCELLED:
                return ElevationResult(
                    action=action,
                    outcome=ElevationOutcome.CANCELLED,
                    ok=False,
                    error_code=err,
                    fallback_message="Administrator approval was canceled. Continuing in standard user mode.",
                )
            if err in (_ERROR_ACCESS_DENIED, _ERROR_PRIVILEGE_NOT_HELD):
                return ElevationResult(
                    action=action,
                    outcome=ElevationOutcome.ACCESS_DENIED,
                    ok=False,
                    error_code=err,
                    fallback_message="Administrator privileges were denied. Continuing in standard user mode.",
                )
            if err == _ERROR_ELEVATION_REQUIRED:
                return ElevationResult(
                    action=action,
                    outcome=ElevationOutcome.UNAVAILABLE,
                    ok=False,
                    error_code=err,
                    fallback_message="Elevation policy prevented launching this tool. Continuing in standard user mode.",
                )
            return ElevationResult(
                action=action,
                outcome=ElevationOutcome.UNAVAILABLE,
                ok=False,
                error_code=err or None,
                fallback_message="Unable to launch elevated administrative prompt. Continuing in standard user mode.",
            )

        exit_code: Optional[int] = None
        if wait and h_process and k32 is not None:
            wait_rc = k32.WaitForSingleObject(h_process, min(0xFFFFFFFE, max(0, int(timeout_ms))))
            if wait_rc == _WAIT_OBJECT_0:
                code = wintypes.DWORD(0)
                if k32.GetExitCodeProcess(h_process, ctypes.byref(code)):
                    exit_code = int(code.value)

        if wait and exit_code != 0:
            return ElevationResult(
                action=action, outcome=ElevationOutcome.ELEVATED_LAUNCHED,
                ok=False, exit_code=exit_code,
                fallback_message=("Administrator action started but completion was not confirmed."
                                  if exit_code is None else
                                  f"Administrator action failed with exit code {exit_code}."),
            )
        return ElevationResult(
            action=action,
            outcome=ElevationOutcome.ELEVATED_LAUNCHED,
            ok=True,
            fallback_message="",
            exit_code=exit_code,
        )
    finally:
        if h_process and k32 is not None:
            k32.CloseHandle(h_process)

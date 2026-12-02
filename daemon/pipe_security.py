"""pipe_security.py — Dynamically builds user-bound SDDL configurations and pipe identity checks."""
from __future__ import annotations

import logging
from typing import Callable, Iterable, Optional

import win32api  # type: ignore
import win32security  # type: ignore

log = logging.getLogger(__name__)

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def current_user_sid_str() -> str:
    """Return the current process user's SID string, closing handles deterministically."""
    token = None
    try:
        token = win32security.OpenProcessToken(
            win32api.GetCurrentProcess(),
            win32security.TOKEN_QUERY,
        )
        sid, _ = win32security.GetTokenInformation(token, win32security.TokenUser)
        return win32security.ConvertSidToStringSid(sid)
    except Exception as exc:
        log.error(
            "Could not resolve current process user SID for named pipe security",
            exc_info=True,
        )
        raise RuntimeError("Could not resolve the current user SID for local pipe access") from exc
    finally:
        if token is not None:
            try:
                win32api.CloseHandle(token)
            except Exception:
                pass


def build_user_pipe_sddl(user_rights: str = "GWGR") -> str:
    """Construct an SDDL string granting SYSTEM/BA full access and scoped user access.

    Fails closed by raising ``RuntimeError`` if the current user's SID cannot
    be resolved (never widens access to Interactive Users / Everyone).
    """
    user_sid_str = current_user_sid_str()
    return f"D:(A;;GA;;;SY)(A;;GA;;;BA)(A;;{user_rights};;;{user_sid_str})"


def build_user_pipe_security_attributes(user_rights: str = "GWGR") -> win32security.SECURITY_ATTRIBUTES:
    """Build SECURITY_ATTRIBUTES bound to SYSTEM, Administrators, and current user SID."""
    sddl = build_user_pipe_sddl(user_rights)
    try:
        sd_compiled = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
            sddl, win32security.SDDL_REVISION_1
        )
        sa = win32security.SECURITY_ATTRIBUTES()
        sa.SECURITY_DESCRIPTOR = sd_compiled
        sa.bInheritHandle = 0
        return sa
    except Exception as exc:
        log.error("Failed to compile user-bound pipe security attributes", exc_info=True)
        raise RuntimeError("Failed to build user-bound pipe security attributes") from exc


def process_user_sid_str(pid: int) -> Optional[str]:
    """Return the TokenUser SID string for ``pid``, or None on failure (fail closed)."""
    if pid <= 0:
        return None
    proc_handle = None
    token = None
    try:
        proc_handle = win32api.OpenProcess(
            _PROCESS_QUERY_LIMITED_INFORMATION,
            False,
            int(pid),
        )
        token = win32security.OpenProcessToken(proc_handle, win32security.TOKEN_QUERY)
        sid, _ = win32security.GetTokenInformation(token, win32security.TokenUser)
        return win32security.ConvertSidToStringSid(sid)
    except Exception:
        return None
    finally:
        if token is not None:
            try:
                win32api.CloseHandle(token)
            except Exception:
                pass
        if proc_handle is not None:
            try:
                win32api.CloseHandle(proc_handle)
            except Exception:
                pass


def verify_client_identity(
    client_pid: int,
    *,
    allowed_sids: Optional[Iterable[str]] = None,
    label: str = "Pipe",
) -> bool:
    """Verify PID stability (TOCTOU reuse guard) and user SID ownership."""
    try:
        import psutil

        proc = psutil.Process(int(client_pid))
        first_create_time = proc.create_time()
        allowed = (
            set(allowed_sids)
            if allowed_sids is not None
            else {current_user_sid_str()}
        )
        client_sid = process_user_sid_str(int(client_pid))
        if not client_sid or client_sid not in allowed:
            log.warning(
                "%s rejected PID %d due to mismatched/unverifiable user SID (%r)",
                label,
                client_pid,
                client_sid,
            )
            return False
        if psutil.Process(int(client_pid)).create_time() != first_create_time:
            log.warning(
                "%s PID %d identity changed between checks - rejecting (PID reuse?)",
                label,
                client_pid,
            )
            return False
        return True
    except Exception:
        log.warning("%s failed to verify PID %d identity - rejecting", label, client_pid)
        return False


def is_expected_pipe_client(
    client_pid: int,
    expected_client_pid_fn: Optional[Callable[[], Optional[int]]],
    stability_check_fn: Callable[[int], bool],
    *,
    label: str,
) -> bool:
    """Verify ``client_pid`` is the owned UI process or a valid child spawned by it."""
    if client_pid <= 0 or expected_client_pid_fn is None:
        return False
    try:
        expected_pid = expected_client_pid_fn()
    except Exception:
        log.exception("%s failed to resolve owned UI PID", label)
        return False
    if not expected_pid:
        return False
    if client_pid == expected_pid:
        return bool(stability_check_fn(client_pid))
    try:
        import psutil

        proc = psutil.Process(client_pid)
        if proc.ppid() != expected_pid:
            return False
        child_ct_fn = getattr(proc, "create_time", None)
        if callable(child_ct_fn):
            parent_proc = psutil.Process(expected_pid)
            parent_ct_fn = getattr(parent_proc, "create_time", None)
            if not callable(parent_ct_fn):
                return False
            if float(child_ct_fn()) < float(parent_ct_fn()):
                log.warning(
                    "%s rejected child PID %d created before parent PID %d (PPID reuse?)",
                    label,
                    client_pid,
                    expected_pid,
                )
                return False
        return bool(stability_check_fn(client_pid))
    except Exception:
        return False

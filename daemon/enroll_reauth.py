"""Ask the person at the keyboard to prove they own this Windows account.

Used before the one action that can hand the PC to a different face: starting the face
profile over. Wraps the standard Windows credential dialog and checks what was typed with
LogonUser; nothing typed is stored, logged or sent anywhere, and the buffers are wiped.

The Windows pieces are injected so the decision logic is testable without Windows.
"""
from __future__ import annotations

import ctypes
import sys
from typing import Any, Callable, Optional, Union

# (username, domain, password) typed into the dialog, or None if the user cancelled.
# Elements may be immutable str (unit-test mocks) or mutable ctypes/bytearray buffers.
BufferLike = Union[str, ctypes.Array, bytearray, memoryview]
Credentials = tuple[BufferLike, BufferLike, BufferLike]
Prompt = Callable[[], Optional[Credentials]]
Logon = Callable[[BufferLike, BufferLike, BufferLike], bool]
_RESET_PROMPT = ("Starting your face profile over replaces who can unlock this PC. "
                 "Enter your Windows password to continue.")


def _secure_zero_buffer(buf: Any) -> None:
    """Best-effort overwrite of mutable ctypes/bytearray/memoryview credential buffers."""
    if buf is None or isinstance(buf, str):
        return
    if isinstance(buf, ctypes.Array):
        ctypes.memset(buf, 0, ctypes.sizeof(buf))
    elif isinstance(buf, bytearray):
        for idx in range(len(buf)):
            buf[idx] = 0
    elif isinstance(buf, memoryview) and not buf.readonly:
        for idx in range(len(buf)):
            buf[idx] = 0


def _buffer_nonempty(val: Any) -> bool:
    if isinstance(val, str):
        return bool(val)
    if isinstance(val, ctypes.Array):
        return len(val) > 0 and bool(val[0])
    if isinstance(val, (bytearray, bytes, memoryview)):
        return len(val) > 0 and any(b != 0 for b in val)
    return bool(val)


def authenticate(prompt: Prompt, logon: Logon) -> bool:
    """True only when the dialog was completed AND Windows accepts the credentials."""
    creds = prompt()
    if creds is None:
        return False
    user, domain, password = creds
    try:
        if not _buffer_nonempty(user) or not _buffer_nonempty(password):
            return False
        return bool(logon(user, domain, password))
    except Exception:
        return False
    finally:
        _secure_zero_buffer(password)
        _secure_zero_buffer(user)
        _secure_zero_buffer(domain)
        creds = None  # noqa: F841  (drop our references promptly)
        password = ""
        user = domain = ""


def verify_windows_password(parent_hwnd: int = 0, *, message: str = _RESET_PROMPT) -> bool:
    """Show the Windows 'Make sure it's you' dialog. Always False off Windows or on any error."""
    if sys.platform != "win32":
        return False
    try:
        return authenticate(lambda: _prompt_buffers(parent_hwnd, message=message), _logon_buffers)
    except Exception:
        return False


# --------------------------------------------------------------------------- Windows glue
def _prompt_buffers(parent_hwnd: int, *, message: str = _RESET_PROMPT) -> Optional[Credentials]:  # pragma: no cover
    from ctypes import wintypes

    credui = ctypes.WinDLL("credui", use_last_error=True)
    ole32 = ctypes.WinDLL("ole32")
    ole32.CoTaskMemFree.argtypes = [wintypes.LPVOID]
    ole32.CoTaskMemFree.restype = None

    class CREDUI_INFOW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hwndParent", wintypes.HWND),
            ("pszMessageText", wintypes.LPCWSTR),
            ("pszCaptionText", wintypes.LPCWSTR),
            ("hbmBanner", wintypes.HBITMAP),
        ]

    credui.CredUIPromptForWindowsCredentialsW.argtypes = [
        ctypes.POINTER(CREDUI_INFOW),
        wintypes.DWORD,
        ctypes.POINTER(wintypes.ULONG),
        wintypes.LPCVOID,
        wintypes.ULONG,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
        ctypes.POINTER(wintypes.BOOL),
        wintypes.DWORD,
    ]
    credui.CredUIPromptForWindowsCredentialsW.restype = wintypes.DWORD
    credui.CredUnPackAuthenticationBufferW.argtypes = [
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    credui.CredUnPackAuthenticationBufferW.restype = wintypes.BOOL

    info = CREDUI_INFOW(ctypes.sizeof(CREDUI_INFOW), parent_hwnd or None, message, "MajestyGuard", None)
    auth_package = wintypes.ULONG(0)
    out_buf = ctypes.c_void_p()
    out_size = wintypes.ULONG(0)
    save = wintypes.BOOL(False)
    CREDUIWIN_ENUMERATE_CURRENT_USER = 0x200
    rc = credui.CredUIPromptForWindowsCredentialsW(
        ctypes.byref(info), 0, ctypes.byref(auth_package), None, 0,
        ctypes.byref(out_buf), ctypes.byref(out_size), ctypes.byref(save),
        CREDUIWIN_ENUMERATE_CURRENT_USER,
    )
    if rc != 0:                                   # 1223 = cancelled, anything else = failure
        return None
    user_buf = domain_buf = password_buf = None
    handed_off = False
    try:
        user_len, dom_len, pw_len = wintypes.DWORD(256), wintypes.DWORD(256), wintypes.DWORD(256)
        user_buf = ctypes.create_unicode_buffer(user_len.value)
        domain_buf = ctypes.create_unicode_buffer(dom_len.value)
        password_buf = ctypes.create_unicode_buffer(pw_len.value)
        ok = credui.CredUnPackAuthenticationBufferW(
            0, out_buf, out_size, user_buf, ctypes.byref(user_len),
            domain_buf, ctypes.byref(dom_len), password_buf, ctypes.byref(pw_len),
        )
        if not ok and ctypes.get_last_error() == 122:  # ERROR_INSUFFICIENT_BUFFER
            _secure_zero_buffer(password_buf)
            _secure_zero_buffer(user_buf)
            _secure_zero_buffer(domain_buf)
            user_buf = ctypes.create_unicode_buffer(max(1, user_len.value))
            domain_buf = ctypes.create_unicode_buffer(max(1, dom_len.value))
            password_buf = ctypes.create_unicode_buffer(max(1, pw_len.value))
            ok = credui.CredUnPackAuthenticationBufferW(
                0, out_buf, out_size, user_buf, ctypes.byref(user_len),
                domain_buf, ctypes.byref(dom_len), password_buf, ctypes.byref(pw_len),
            )
        if not ok:
            return None
        handed_off = True
        return (user_buf, domain_buf, password_buf)
    finally:
        if not handed_off:
            _secure_zero_buffer(password_buf)
            _secure_zero_buffer(user_buf)
            _secure_zero_buffer(domain_buf)
        if out_buf and out_buf.value and out_size.value:
            ctypes.memset(out_buf, 0, out_size.value)
        if out_buf and out_buf.value:
            ole32.CoTaskMemFree(out_buf)


def _prompt(parent_hwnd: int) -> Optional[Credentials]:  # pragma: no cover - needs Windows
    creds = _prompt_buffers(parent_hwnd)
    if creds is None:
        return None
    user_buf, domain_buf, password_buf = creds
    try:
        return (user_buf.value, domain_buf.value, password_buf.value)
    finally:
        _secure_zero_buffer(password_buf)
        _secure_zero_buffer(user_buf)
        _secure_zero_buffer(domain_buf)


def _logon_buffers(user_buf: Any, domain_buf: Any, password_buf: Any) -> bool:  # pragma: no cover - needs Windows
    """Verify credentials directly from ctypes buffers without copying the password to Python str."""
    if isinstance(user_buf, str) and isinstance(domain_buf, str) and isinstance(password_buf, str):
        return _logon(user_buf, domain_buf, password_buf)

    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    advapi32.LogonUserW.argtypes = [
        wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
        wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.LogonUserW.restype = wintypes.BOOL
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.EqualSid.argtypes = [wintypes.LPVOID, wintypes.LPVOID]
    advapi32.EqualSid.restype = wintypes.BOOL
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    LOGON32_LOGON_INTERACTIVE = 2
    LOGON32_PROVIDER_DEFAULT = 0
    TOKEN_QUERY = 0x0008
    TokenUser = 1

    # Split "DOMAIN\\user" inside mutable buffers if domain_buf is empty.
    split_user = split_domain = None
    user_arg = user_buf
    domain_arg = domain_buf if _buffer_nonempty(domain_buf) else None
    if domain_arg is None and isinstance(user_buf, ctypes.Array):
        sep_idx = None
        for idx, ch in enumerate(user_buf):
            if ch == "\x00":
                break
            if ch == "\\":
                sep_idx = idx
                break
        if sep_idx is not None:
            split_domain = ctypes.create_unicode_buffer(sep_idx + 1)
            for idx in range(sep_idx):
                split_domain[idx] = user_buf[idx]
            tail_chars = []
            for ch in user_buf[sep_idx + 1:]:
                if ch == "\x00":
                    break
                tail_chars.append(ch)
            split_user = ctypes.create_unicode_buffer(len(tail_chars) + 1)
            for idx, ch in enumerate(tail_chars):
                split_user[idx] = ch
            domain_arg = split_domain
            user_arg = split_user

    token = wintypes.HANDLE()
    current = wintypes.HANDLE()
    try:
        if not advapi32.LogonUserW(
            user_arg,
            domain_arg,
            password_buf,
            LOGON32_LOGON_INTERACTIVE,
            LOGON32_PROVIDER_DEFAULT,
            ctypes.byref(token),
        ):
            return False
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(current)):
            return False

        def _token_user_buf(tok: wintypes.HANDLE) -> ctypes.Array:
            needed = wintypes.DWORD(0)
            advapi32.GetTokenInformation(tok, TokenUser, None, 0, ctypes.byref(needed))
            if needed.value == 0:
                raise OSError("GetTokenInformation size query failed")
            buf = (ctypes.c_ubyte * needed.value)()
            if not advapi32.GetTokenInformation(tok, TokenUser, buf, needed.value, ctypes.byref(needed)):
                raise OSError("GetTokenInformation failed")
            return buf

        login_info = _token_user_buf(token)
        current_info = _token_user_buf(current)
        login_sid = ctypes.cast(login_info, ctypes.POINTER(ctypes.c_void_p))[0]
        current_sid = ctypes.cast(current_info, ctypes.POINTER(ctypes.c_void_p))[0]
        return bool(advapi32.EqualSid(login_sid, current_sid))
    finally:
        _secure_zero_buffer(split_user)
        _secure_zero_buffer(split_domain)
        if current and current.value:
            kernel32.CloseHandle(current)
        if token and token.value:
            kernel32.CloseHandle(token)


def _logon(user: str, domain: str, password: str) -> bool:  # pragma: no cover - needs Windows
    import win32api
    import win32con
    import win32security as security
    if not domain and "\\" in user:                # 'PC\\name' as returned by the dialog
        domain, user = user.split("\\", 1)
    token = security.LogonUser(user, domain or None, password, win32con.LOGON32_LOGON_INTERACTIVE,
                               win32con.LOGON32_PROVIDER_DEFAULT)
    try:
        current = security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            def sid(handle):
                return security.ConvertSidToStringSid(security.GetTokenInformation(handle, security.TokenUser)[0])
            return sid(token) == sid(current)
        finally:
            current.Close()
    finally:
        token.Close()

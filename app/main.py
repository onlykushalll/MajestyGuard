"""MajestyGuard Control Center application entry point."""
from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes
import importlib
import os
import subprocess
import sys
from pathlib import Path
from typing import Sequence

from app import __version__

def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the MajestyGuard Control Center.")
    parser.add_argument("--version", action="version", version=f"MajestyGuard {__version__}")
    parser.add_argument(
        "--background",
        action="store_true",
        help="start in the notification area instead of opening the Control Center window",
    )
    parser.add_argument("--self-test", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--ui-self-test", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def default_paths(root: Path | None = None) -> tuple[Path, Path]:
    if root is not None:
        application_root = Path(root)
    elif getattr(sys, "frozen", False):
        executable_dir = Path(sys.executable).resolve().parent
        shared_bundle_root = executable_dir.parent
        application_root = (
            shared_bundle_root
            if (shared_bundle_root / "MajestyGuardDaemon").is_dir()
            else executable_dir
        )
    else:
        application_root = Path(__file__).resolve().parents[1]
    raw_local = (os.environ.get("LOCALAPPDATA") or "").strip()
    local_app_data = Path(raw_local) if raw_local else (Path.home() / "AppData" / "Local")
    return application_root, local_app_data / "MajestyGuard" / "settings.json"


def default_daemon_executable(root: Path) -> Path | None:
    """Find the daemon beside a frozen Control Center, if present."""
    candidates = (
        root / "MajestyGuardDaemon.exe",
        root / "MajestyGuardDaemon" / "MajestyGuardDaemon.exe",
    )
    return next((candidate for candidate in candidates if candidate.is_file()), None)


def _acquire_control_center_mutex(name: str = "Local\\MajestyGuardControlCenter"):
    if not hasattr(ctypes, "windll"):
        return None, 0
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.argtypes = [ctypes.wintypes.LPVOID, ctypes.wintypes.BOOL, ctypes.wintypes.LPCWSTR]
    k32.CreateMutexW.restype = ctypes.wintypes.HANDLE
    k32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
    k32.CloseHandle.restype = ctypes.wintypes.BOOL
    handle = k32.CreateMutexW(None, True, name)
    err = ctypes.get_last_error()
    if not handle:
        return None, err
    if err == 183:  # ERROR_ALREADY_EXISTS
        k32.CloseHandle(handle)
        return None, err
    return handle, 0


def _release_mutex(handle) -> None:
    if handle is None or not hasattr(ctypes, "windll"):
        return
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
        k32.CloseHandle.restype = ctypes.wintypes.BOOL
        k32.CloseHandle(handle)
    except Exception:
        pass


def _focus_existing_window() -> None:
    if not hasattr(ctypes, "windll"):
        return
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.FindWindowW.argtypes = [ctypes.wintypes.LPCWSTR, ctypes.wintypes.LPCWSTR]
        user32.FindWindowW.restype = ctypes.wintypes.HWND
        user32.ShowWindow.argtypes = [ctypes.wintypes.HWND, ctypes.c_int]
        user32.ShowWindow.restype = ctypes.wintypes.BOOL
        user32.SetForegroundWindow.argtypes = [ctypes.wintypes.HWND]
        user32.SetForegroundWindow.restype = ctypes.wintypes.BOOL
        hwnd = user32.FindWindowW(None, "MajestyGuard")
        if hwnd:
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.SetForegroundWindow(hwnd)
    except Exception:
        pass


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    if args.ui_self_test:
        from app.ui_smoke import run

        return run()
    if args.self_test:
        importlib.import_module("PyQt6.QtWidgets")
        importlib.import_module("app.control_center")
        if getattr(sys, "frozen", False):
            from app.runtime import packaged_child_env

            root, _ = default_paths()
            daemon = default_daemon_executable(root)
            if daemon is None:
                return 1
            # First launch can build native-library caches. A windowed binary
            # must return a failure code, not present a hidden exception dialog.
            try:
                return subprocess.run(
                    [str(daemon), "--enroll", "--self-test"],
                    env=packaged_child_env(),
                    stdin=subprocess.DEVNULL,
                    timeout=75,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                ).returncode
            except subprocess.TimeoutExpired:
                return 124
            except OSError:
                return 1
        return 0

    mutex_handle, mutex_err = _acquire_control_center_mutex()
    if mutex_err in (5, 183):
        if not args.background:
            _focus_existing_window()
        return 0
    if mutex_handle is None and hasattr(ctypes, "windll"):
        return 1

    try:
        from PyQt6.QtCore import QTimer
        from PyQt6.QtWidgets import QApplication

        root, settings_path = default_paths()
        app = QApplication([sys.argv[0]])
        app.setApplicationName("MajestyGuard")
        app.setApplicationVersion(__version__)
        app.setQuitOnLastWindowClosed(False)

        if not args.background:
            from app.launch import open_foreground

            return open_foreground(app, root, settings_path, default_daemon_executable)

        from app.config import load_settings
        from app.control_center import ControlCenter
        from app.runtime import Supervisor

        supervisor = Supervisor(
            root,
            Path(sys.executable),
            settings_path,
            daemon_executable=default_daemon_executable(root),
        )
        center = ControlCenter(supervisor, settings_path, async_actions=True)
        app.setWindowIcon(center.windowIcon())
        center.show_tray()
        if center.enrollment_present() and not load_settings(settings_path).paused:
            QTimer.singleShot(0, center.start_background_protection)

        return app.exec()
    finally:
        _release_mutex(mutex_handle)


if __name__ == "__main__":
    raise SystemExit(main())

"""MajestyGuard Control Center: a local device dashboard.

Lifecycle and settings UI only. It never receives biometric or liveness data;
everything it shows about the camera and history comes from the small
non-biometric files the daemon writes (camera_health.json, audit.log).
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
from time import monotonic, time
from typing import Protocol

from concurrent.futures import ThreadPoolExecutor
from PyQt6.QtCore import QEvent, QIODevice, QPoint, QRect, QSaveFile, QSettings, QSize, Qt, QTimer, QUrl
from PyQt6.QtGui import QAction, QColor, QCursor, QDesktopServices, QIcon, QKeySequence, QPainter, QPixmap, QShortcut
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QBoxLayout,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from app import activity
from app import __version__
from app.about_film import AboutFilm
from app.access_pin import AccessPin, IDLE_SECONDS, valid_pin
from app.aperture import Aperture
from app.cc_theme import THEMES, reduced_motion, stylesheet
from app.cc_widgets import (
    Dot, EnrollmentCoverageMap, EventMarker, InstrumentPlate, MemoryTrace, NavButton, PageStack,
    RECOGNIZED_BUCKETS, RouteMark, Surface, TabStrip, Toggle, TransportButton, WorkspaceBackground,
    make_tray_icon,
)
from app.config import load_settings
from daemon.session_monitor import (
    LOCK_COMBOS, LOCK_KEYS, WM_HOTKEY, input_desktop_available, matches_lock_shortcut,
    register_lock_shortcut, windows_session_locked,
)
from app.diagnostics import ResourceSampler, TimingSnapshot, format_ms, read_timing_snapshot
from app.motion_preview import MotionPreview
from app.pin_cloud import PinCloud
from app.recovery_practice import RecoveryPractice
from app.quick_controls import QuickControls
from app.runtime import RuntimeStatus, read_lock_marker
from daemon.enroll_reauth import verify_windows_password
from ui.brand import BrandTrace


class SupervisorProtocol(Protocol):
    def status(self) -> RuntimeStatus: ...
    def start(self) -> bool: ...
    def stop(self) -> bool: ...
    def enrollment_present(self) -> bool: ...
    def start_enrollment(self, *, start_over: bool = False, allow_pause: bool = False) -> bool: ...
    def open_log_directory(self) -> Path: ...
    def pause(self) -> bool: ...
    def resume(self) -> bool: ...
    def lock_once(self) -> bool: ...
    def lock_now(self) -> bool: ...
    def check_model_files(self) -> str: ...
    def set_idle_timeout(self, seconds: int) -> bool: ...


_LOCKED_NOTE = "Controls are locked during a face check or while the privacy overlay is up."

_STATUS_COPY = {
    RuntimeStatus.STOPPED: ("Protection stopped", "Start protection", "#8590a3"),
    RuntimeStatus.STARTING: ("Starting protection", "Starting", "#0a84ff"),
    RuntimeStatus.RUNNING: ("Protection running", "Pause protection", "#1fa855"),
    RuntimeStatus.PAUSED: ("Protection paused", "Resume protection", "#8590a3"),
    RuntimeStatus.DEGRADED: ("Protection degraded", "Restart protection", "#d97706"),
}
_SIDE_PILL = {
    RuntimeStatus.STOPPED: ("Stopped", "idle"),
    RuntimeStatus.STARTING: ("Starting", "info"),
    RuntimeStatus.RUNNING: ("Protected", "ok"),
    RuntimeStatus.PAUSED: ("Paused", "idle"),
    RuntimeStatus.DEGRADED: ("Needs attention", "warn"),
}

_PAGES = (
    ("overview", "Overview", "Protection and activity on this device"),
    ("protection", "Protection", "How and when this PC locks"),
    ("activity", "Activity", "Camera, protection events and system health"),
    ("enrollment", "Enrollment", "Your face profile"),
    ("appearance", "Appearance", "Control Center theme"),
)
_ACTIVITY_PAGE = 2
_ENROLLMENT_PAGE = 3
_PAUSE_REMINDERS = (5, 15, 30, 60)
_PAUSED_HOTKEY_ID = 0x4D47
_DESTINATION_LABELS = ("Privacy overlay", "Windows sign-in", "Guarded overlay")

def _palette_icon(p) -> QIcon:
    pix = QPixmap(112, 64)
    pix.fill(QColor(p.bg))
    painter = QPainter(pix)
    painter.fillRect(0, 0, 28, 64, QColor(p.rail))
    painter.fillRect(5, 9, 16, 4, QColor(p.muted))
    painter.fillRect(4, 22, 20, 8, QColor(p.selected))
    painter.fillRect(4, 22, 2, 8, QColor(p.accent))
    painter.fillRect(36, 10, 35, 4, QColor(p.text))
    painter.fillRect(36, 21, 68, 21, QColor(p.panel))
    painter.fillRect(36, 21, 2, 21, QColor(p.accent))
    painter.fillRect(43, 27, 31, 3, QColor(p.text))
    painter.fillRect(43, 34, 17, 3, QColor(p.accent))
    painter.fillRect(36, 47, 32, 9, QColor(p.raised))
    painter.fillRect(72, 47, 32, 9, QColor(p.raised))
    painter.end()
    return QIcon(pix)


class ActivityList(QWidget):
    """Rows of (dot, title + note, time). Rebuilt only when the content changes."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)
        self._rows = []
        self._times: list[QLabel] = []
        self._empty = QLabel(self)
        self._empty.setObjectName("detail")
        self._empty.setWordWrap(True)
        self._empty.setContentsMargins(2, 10, 2, 10)
        self._layout.addWidget(self._empty)

    def _add_row(self):
        row = QWidget(self)
        line = QHBoxLayout(row)
        line.setContentsMargins(2, 0, 2, 0)
        line.setSpacing(12)
        marker = EventMarker("idle", first=False, last=False, parent=row)
        line.addWidget(marker)
        text = QVBoxLayout()
        text.setContentsMargins(0, 9, 0, 9)
        text.setSpacing(1)
        title = _label("", "rowTitle", row)
        meta = _label("", "rowMeta", row, True)
        for label in (title, meta):
            label.setTextFormat(Qt.TextFormat.PlainText)
            text.addWidget(label)
        line.addLayout(text, 1)
        when = _label("", "rowMeta", row)
        when.setContentsMargins(0, 9, 0, 0)
        line.addWidget(when, 0, Qt.AlignmentFlag.AlignTop)
        self._layout.addWidget(row)
        self._rows.append((row, marker, title, meta, when))

    def set_items(self, items: list, empty_text: str) -> None:
        self._empty.setVisible(not items)
        if not items:
            self._empty.setText(empty_text)
        while len(self._rows) < len(items):
            self._add_row()
        self._times = []
        for i, (row, marker, title, meta, when) in enumerate(self._rows):
            row.setVisible(i < len(items))
            if i >= len(items):
                continue
            item = items[i]
            marker.set_segment(item.tone, i == 0, i+1 == len(items))
            title.setText(item.title)
            meta.setText(item.detail)
            meta.setVisible(bool(item.detail))
            when.setText(activity.ago(item.ts))
            self._times.append(when)


def _card(parent: QWidget, *, radius: float = 22.0, margins=(22, 18, 22, 18), spacing: int = 10):
    panel = Surface(parent, radius=min(radius, 8))
    box = QVBoxLayout(panel)
    box.setContentsMargins(*margins)
    box.setSpacing(spacing)
    return panel, box


def _label(text: str, name: str, parent: QWidget, wrap: bool = False) -> QLabel:
    lab = QLabel(text, parent)
    lab.setTextFormat(Qt.TextFormat.PlainText)
    lab.setObjectName(name)
    lab.setWordWrap(wrap)
    return lab


class ControlCenter(QMainWindow):
    """Lifecycle UI only; it never receives biometric or liveness data."""

    def __init__(self, supervisor: SupervisorProtocol, settings_path: Path, *, async_actions: bool = False) -> None:
        super().__init__()
        self._supervisor = supervisor
        self._settings_path = Path(settings_path)
        self._appearance = QSettings(str(self._settings_path.with_name("appearance.ini")), QSettings.Format.IniFormat)
        self._pin = AccessPin(self._appearance, audit=getattr(supervisor, "record_pin_event", None))
        self._app_lock_enabled = self._pin.configured or self._appearance.value("appAccessLock", False, type=bool)
        self._app_access_granted = False
        self._access_until = 0.0
        self._access_timer = QTimer(self, singleShot=True)
        self._access_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._access_timer.timeout.connect(self._expire_app_access)
        self._app_auth_pending = False
        self._pin_dialog: PinCloud | None = None
        theme = self._appearance.value("theme", "daylight")
        self.setProperty("ccReduceMotion", self._appearance.value("reduceMotion", False, type=bool))
        self.setProperty("ccTheme", theme if isinstance(theme, str) and theme in THEMES else "daylight")
        self._tray_color = None
        self._tray_health = None
        self._quitting = False
        self._about_dialog: QDialog | None = None
        self._about_film: AboutFilm | None = None
        self._motion_preview: MotionPreview | None = None
        self._practice = None
        self._release_watch = None
        self._pause_reminder_until: float | None = None
        self._pause_reminder_due = False
        self._touchpad_settings_button: QPushButton | None = None
        self._touchpad_note: QLabel | None = None
        self._action_note = ""
        self._action_status = None
        self._action_until = 0.
        self._pin_retry_note = False
        self._async_actions = async_actions
        self._operation = None
        self._maintenance = None
        self._lifecycle_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mg-lifecycle")
        self._history_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mg-history")
        self._paused_key = None
        self._paused_binding = None
        self._paused_retry_at = 0.
        QApplication.instance().aboutToQuit.connect(self._end_session)
        self._operation_poll = QTimer(self, interval=30)
        self._operation_poll.timeout.connect(self._complete_operation)
        self._resource_sampler = ResourceSampler()
        self._timings = TimingSnapshot()
        self._integrity_key: tuple | None = None
        self._recent_key = None
        self._recent_events = []
        self._history_pending = None
        self._history_poll = QTimer(self, interval=60)
        self._history_poll.timeout.connect(lambda: self._refresh_history(self._state_dir() / "audit.log"))
        self._integrity: tuple[bool, int, str] = (True, 0, "")
        self._destination_before_change: int | None = None
        self._destination_changed_while_active = False
        self._coverage_cache_key: tuple | None = None
        self._coverage_cache_val: tuple[tuple[dict[str, int], int, bool | None] | None, str] = (
            None, "Coverage metadata unavailable.",
        )
        self._coverage_data: tuple[dict[str, int], int, bool | None] | None = None
        self._coverage_reason = "Coverage metadata unavailable."
        self._build_window()
        self._build_access_panel()
        self._build_tray()
        self._setup_shortcuts()
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(2000)
        self._refresh_timer.timeout.connect(self.refresh)
        self._refresh_timer.start()
        QApplication.instance().installEventFilter(self)
        self.refresh()

    # ------------------------------------------------------------------ build
    def _state_dir(self) -> Path:
        return self._settings_path.parent

    def _build_access_panel(self) -> None:
        self._access_stack = QStackedWidget(self)
        self._access_stack.addWidget(self.takeCentralWidget())
        self._access_panel = WorkspaceBackground(self._access_stack)
        outer = QVBoxLayout(self._access_panel)
        outer.setContentsMargins(24, 24, 24, 24)
        outer.setAlignment(Qt.AlignmentFlag.AlignCenter)
        form = Surface(self._access_panel)
        form.setFixedWidth(382)
        outer.addWidget(form, 0, Qt.AlignmentFlag.AlignCenter)
        layout = QVBoxLayout(form)
        layout.setContentsMargins(32, 30, 32, 22)
        layout.setSpacing(12)
        mark = QLabel(form)
        mark.setPixmap(make_tray_icon(THEMES[self.property("ccTheme")].accent).pixmap(56, 56))
        layout.addWidget(mark, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(_label("MAJESTYGUARD", "mono", form), 0, Qt.AlignmentFlag.AlignHCenter)
        title = _label("Control Center locked", "status", form, True)
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)
        self._pin_field = QLineEdit(self._access_panel)
        self._pin_field.setAccessibleName("MajestyGuard PIN")
        self._pin_field.setPlaceholderText("MajestyGuard PIN")
        self._pin_field.setEchoMode(QLineEdit.EchoMode.Password)
        self._pin_field.setMaxLength(12)
        self._pin_field.setMinimumHeight(44)
        self._pin_field.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._pin_field.setInputMethodHints(Qt.InputMethodHint.ImhDigitsOnly | Qt.InputMethodHint.ImhSensitiveData)
        self._pin_field.setObjectName("accessEntry")
        self._pin_field.returnPressed.connect(self._unlock_control_center)
        layout.addWidget(self._pin_field)
        self._unlock_access = QPushButton(self._unlock_label(), self._access_panel)
        self._unlock_access.setObjectName("primary")
        self._unlock_access.clicked.connect(self._unlock_control_center)
        layout.addWidget(self._unlock_access)
        self._access_status = _label("", "detail", self._access_panel, True)
        self._access_status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._access_status.setAccessibleName("Control Center verification status")
        layout.addWidget(self._access_status)
        self._recover_pin = QPushButton("Recover access", self._access_panel)
        self._recover_pin.setObjectName("link")
        self._recover_pin.setToolTip("Set a new app PIN after verifying your Windows account password")
        self._recover_pin.clicked.connect(self._recover_app_access)
        layout.addWidget(self._recover_pin, 0, Qt.AlignmentFlag.AlignHCenter)
        self._access_stack.addWidget(self._access_panel)
        self.setCentralWidget(self._access_stack)
        self._relock_control_center()

    def _app_gate_locked(self) -> bool:
        # A local PIN authorizes one sensitive command, not a browsing session.
        # Preserve the older Windows-password-only gate until its user migrates.
        if self._pin.configured:
            return False
        self._expire_app_access()
        return self._app_lock_enabled and not self._app_access_granted

    def _unlock_label(self):
        return "Unlock Control Center" if self._pin.configured else "Verify with Windows password"

    def _note_app_input(self):
        self._access_until = monotonic() + IDLE_SECONDS
        self._access_timer.start(IDLE_SECONDS * 1000)

    def _expire_app_access(self):
        if self._app_access_granted and self._access_until and monotonic() >= self._access_until:
            self._relock_control_center()

    def eventFilter(self, obj, event):
        if (self._pin_dialog is not None and event.type() == QEvent.Type.Shortcut
                and isinstance(obj, QShortcut) and obj.parent() is self):
            return True
        if (self._app_access_granted and isinstance(obj, QWidget) and obj.window() is self
                and event.type() in (QEvent.Type.KeyPress, QEvent.Type.MouseButtonPress, QEvent.Type.Wheel,
                                     QEvent.Type.TouchBegin)):
            self._expire_app_access()
            if not self._app_access_granted:
                return True
            self._note_app_input()
        return super().eventFilter(obj, event)

    def _relock_control_center(self) -> None:
        self._app_access_granted = False
        self._access_until = 0
        self._access_timer.stop()
        if hasattr(self, "_access_stack"):
            self._access_status.clear()
            self._pin_field.clear()
            self._pin_field.setVisible(self._pin.configured)
            self._recover_pin.setVisible(self._pin.configured)
            self._unlock_access.setText(self._unlock_label())
            self._access_stack.setCurrentIndex(int(self._app_gate_locked()))
        if hasattr(self, "_quick"):
            self._quick.hide()
        self._dismiss_auxiliary_windows()

    def _dismiss_auxiliary_windows(self):
        for window in (self._pin_dialog, self._motion_preview, self._practice,
                       self._about_film, self._about_dialog):
            if window is not None:
                window.reject()

    def _verify_app_access(self) -> bool:
        if self._app_auth_pending or self._controls_locked() or self._operation is not None:
            return False
        self._app_auth_pending = True
        try:
            verified = verify_windows_password(
                int(self.winId()), message="Enter your Windows account password to manage MajestyGuard."
            )
            return verified and not self._controls_locked() and self.isVisible() and not self.isMinimized()
        finally:
            self._app_auth_pending = False

    def _unlock_control_center(self) -> None:
        if not self._app_gate_locked() or self._controls_locked() or self._app_auth_pending:
            return
        if self._pin.configured:
            pin = self._pin_field.text()
            self._pin_field.clear()
            verified, note = self._pin.check(pin)
            self._access_status.setText(note)
        else:
            verified = self._verify_app_access()
        if verified and not self._controls_locked():
            self._grant_app_access()
        elif self._app_gate_locked():
            if not self._pin.configured:
                self._access_status.setText("Not verified. Use this Windows account's password, not its PIN.")

    def _grant_app_access(self):
        self._app_access_granted = not self._pin.configured
        if self._app_access_granted:
            self._note_app_input()
        else:
            self._access_timer.stop()
            self._access_until = 0
        self._access_stack.setCurrentIndex(0)
        self.refresh()

    def _ask_pin(self, title, message):
        if self._pin_dialog is not None or self._refuse_if_protection_locked():
            return "", False
        sender = self.sender()
        opened_quick = not self._quick.isVisible() and (
            not self.isVisible() or self.isMinimized() or isinstance(sender, QAction)
        )
        if opened_quick:
            rect = self._tray.geometry()
            self._present_quick(rect if rect.isValid() else QRect(QCursor.pos(), QSize(1, 1)))
            if not self._quick.isVisible():
                return "", False
        if self._quick.isVisible():
            host, anchor = self._quick, self._quick.primary
        else:
            host = self
            anchor = sender if isinstance(sender, QWidget) and sender.window() is self else None
            if anchor is None or not anchor.isVisible():
                anchor = self._app_lock_shortcut
        editor = PinCloud(host, anchor, title, message)
        self._pin_dialog = editor
        try:
            return editor.ask()
        finally:
            self._pin_dialog = None
            if opened_quick:
                self._quick.hide()
            elif anchor.isVisible() and anchor.isEnabled():
                anchor.setFocus(Qt.FocusReason.OtherFocusReason)

    def _confirm_pin_action(self, action, *, from_tray=False):
        deadline = monotonic() + IDLE_SECONDS
        def blocked():
            return (monotonic() >= deadline or self._refuse_if_protection_locked()
                    or (not from_tray and self._app_gate_locked()))

        if self._app_auth_pending or blocked():
            return False
        if not self._pin.configured:
            return True  # preserve existing Windows-password gate on upgrade
        self._app_auth_pending = True
        try:
            if self._pin.wait_seconds():
                self._pin_retry_note = True
                self.refresh()
                return False
            pin, accepted = self._ask_pin(action, "Enter your MajestyGuard PIN")
            if not accepted or blocked():
                return False
            verified, note = self._pin.check(pin)
            if verified and not blocked():
                if self._app_access_granted:
                    self._note_app_input()
                return True
            self._action_feedback(note or _LOCKED_NOTE)
            self._pin_retry_note = bool(self._pin.wait_seconds())
            self.refresh()
            return False
        finally:
            self._app_auth_pending = False

    def _confirm_deactivation(self, action):
        if self._app_auth_pending or self._refuse_if_protection_locked():
            return False
        if self._supervisor.status() in (RuntimeStatus.PAUSED, RuntimeStatus.STOPPED):
            return True
        if not self._pin.configured:
            return not self._refuse_while_locked()
        # A tray request can authenticate this action without opening or unlocking the app.
        return self._confirm_pin_action(action, from_tray=self._app_gate_locked())

    def _setup_app_pin(self, *, recovery=False):
        deadline = monotonic() + IDLE_SECONDS
        def available():
            return (self.isVisible() and not self.isMinimized() and not self._controls_locked()
                    and monotonic() < deadline and (recovery or not self._app_gate_locked()))

        pin, accepted = self._ask_pin("Set MajestyGuard PIN", "Choose a new PIN (6 to 12 digits)")
        if not accepted or not available():
            return False
        if not valid_pin(pin):
            self._app_lock_note.setText("Use 6 to 12 digits. Avoid repeated digits and simple sequences.")
            return False
        repeated, accepted = self._ask_pin("Confirm MajestyGuard PIN", "Enter the new PIN again")
        if not accepted or not available():
            return False
        if repeated != pin:
            self._app_lock_note.setText("The PINs did not match. Nothing changed.")
            return False
        if not self._pin.set_pin(pin):
            self._app_lock_note.setText("The PIN could not be saved. Nothing changed.")
            return False
        self._appearance.remove("appAccessLock")
        self._appearance.sync()
        self._app_lock_enabled = True
        self._app_lock_note.setText(self._pin_scope_note)
        self._grant_app_access()
        return True

    def _recover_app_access(self):
        if not self._pin.configured or not self._verify_app_access():
            return
        self._app_auth_pending = True
        try:
            if not self._setup_app_pin(recovery=True):
                self._app_lock_note.setText("PIN was not changed.")
        finally:
            self._app_auth_pending = False

    def _save_app_lock(self, enabled: bool) -> None:
        if not self._app_gate_locked() and not self._controls_locked() and not self._app_auth_pending:
            if enabled:
                self._app_auth_pending = True
                try:
                    if self._setup_app_pin():
                        return
                finally:
                    self._app_auth_pending = False
            elif self._pin.configured:
                if self._confirm_pin_action("Turn off action PIN") and self._pin.remove():
                    self._app_lock_enabled = False
                    self._relock_control_center()
                    self._app_lock_note.setText("Action PIN is off.")
                    return
            elif self._verify_app_access():
                self._appearance.remove("appAccessLock")
                self._appearance.sync()
                if self._appearance.status() == QSettings.Status.NoError:
                    self._app_lock_enabled = False
                    self._relock_control_center()
                    self._app_lock_note.setText("Control Center lock is off.")
                    return
        prior = self._app_lock_switch.blockSignals(True)
        self._app_lock_switch.setChecked(self._app_lock_enabled)
        self._app_lock_switch.blockSignals(prior)
        if not enabled:
            self._app_lock_note.setText("Control Center lock was not changed.")

    def _change_app_pin(self):
        if self._refuse_while_locked() or self._app_auth_pending:
            return
        approved = (self._confirm_pin_action("Change MajestyGuard PIN") if self._pin.configured
                    else self._verify_app_access())
        if approved:
            self._app_auth_pending = True
            try:
                self._setup_app_pin()
            finally:
                self._app_auth_pending = False

    def hideEvent(self, event) -> None:  # type: ignore[override]
        if self._app_lock_enabled:
            self._relock_control_center()
        super().hideEvent(event)

    def changeEvent(self, event) -> None:  # type: ignore[override]
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            if self._app_lock_enabled and self.isMinimized():
                self._relock_control_center()
            if hasattr(self, "_aperture"):
                self._aperture.sync_motion_preference()

    def _release_paused_shortcut(self):
        if self._paused_key and self._paused_binding:
            try:
                import win32gui
                win32gui.UnregisterHotKey(self._paused_binding[0], _PAUSED_HOTKEY_ID)
            except Exception:
                pass  # an already destroyed HWND no longer owns a shortcut
        self._paused_key = self._paused_binding = None
        self._paused_retry_at = 0.

    def _sync_paused_shortcut(self, eligible: bool):
        if not eligible or not self._async_actions or QApplication.platformName() != "windows":
            self._release_paused_shortcut()
            return None
        binding = (int(self.winId()), self._preferred_key)
        if binding != self._paused_binding:
            self._release_paused_shortcut()
            self._paused_binding = binding
        if self._paused_key is None and monotonic() >= self._paused_retry_at:
            self._paused_retry_at = monotonic() + 15.
            try:
                import win32gui
                self._paused_key = register_lock_shortcut(win32gui, binding[0], _PAUSED_HOTKEY_ID, binding[1])
            except ImportError:
                pass
        return f"ready:{self._paused_key}" if self._paused_key else "unavailable"

    def nativeEvent(self, event_type, message):
        if getattr(self, "_paused_key", None) and bytes(event_type) == b"windows_generic_MSG":
            from ctypes import wintypes
            event = wintypes.MSG.from_address(int(message))
            if (event.message == WM_HOTKEY and event.wParam == _PAUSED_HOTKEY_ID
                    and self._paused_binding and event.hWnd == self._paused_binding[0]
                    and matches_lock_shortcut(event.lParam, self._paused_key)):
                # Never launch a process from inside the Windows message dispatch.
                key = self._paused_key
                QTimer.singleShot(0, lambda: self._lock_while_paused(key))
                return True, 0
        # Let Qt dispatch ordinary messages. Calling the PyQt base trampoline
        # here can crash QtCore while Windows creates the first native HWND.
        return False, 0

    def _lock_while_paused(self, key):
        if (not key or key != self._paused_key or self._quitting or self._operation is not None
                or self._app_auth_pending or self._controls_locked()
                or self._supervisor.status() is not RuntimeStatus.PAUSED
                or not input_desktop_available() or windows_session_locked() is True):
            return
        self._quick.hide()
        self._dismiss_auxiliary_windows()
        self._run_lifecycle("Locking this session", self._supervisor.lock_once,
                            lambda ok: self._result_note(ok, "Could not lock. Protection is still paused."))

    def _request_lock(self) -> None:
        if (self._quitting or self._operation is not None or self._app_auth_pending
                or self._controls_locked() or not self._lock_button.isEnabled()
                or not input_desktop_available() or windows_session_locked() is True):
            return
        self._quick.hide()
        self._dismiss_auxiliary_windows()
        self._run_lifecycle("Requesting lock...", self._supervisor.lock_now,
                            lambda ok: self._result_note(ok, "Could not request a lock. Try again."))

    def _setup_shortcuts(self) -> None:
        QShortcut(QKeySequence("Ctrl+R"), self, activated=self.start_reenrollment)
        QShortcut(QKeySequence("Ctrl+D"), self, activated=self.show_diagnostics)
        for index in range(len(_PAGES)):
            QShortcut(QKeySequence(f"Ctrl+{index + 1}"), self, activated=lambda i=index: self.show_page(i))

    def _build_window(self) -> None:
        self.setWindowTitle("MajestyGuard")
        self.setWindowIcon(make_tray_icon("#9DB9C4"))
        self.setMinimumSize(720, 510)
        self.resize(960, 680)
        self.setStyleSheet(stylesheet(THEMES[self.property("ccTheme")]))
        root = WorkspaceBackground(self)
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        header = QFrame(root)
        header.setObjectName("masthead")
        bar = QHBoxLayout(header)
        bar.setContentsMargins(25, 12, 25, 12)
        self._brand = BrandTrace(header, size=35)
        bar.addWidget(self._brand)
        bar.addWidget(_label("MajestyGuard", "mastBrand", header))
        bar.addSpacing(5)
        self._header_subtitle = _label("Control Center", "mastSub", header)
        bar.addWidget(self._header_subtitle)
        bar.addStretch()
        self._compact_status = Dot(parent=header)
        bar.addWidget(self._compact_status)
        self._side_pill = _label("", "mastSub", header)
        bar.addWidget(self._side_pill)
        bar.addSpacing(12)
        self._app_lock_shortcut = QPushButton("Action PIN", header)
        self._app_lock_shortcut.setObjectName("mastButton")
        self._app_lock_shortcut.setToolTip("Set or manage the MajestyGuard PIN")
        self._app_lock_shortcut.clicked.connect(self._show_app_lock_settings)
        bar.addWidget(self._app_lock_shortcut)
        self._quick_button = QPushButton("Quick controls", header)
        self._quick_button.setObjectName("mastButton")
        self._quick_button.setToolTip("Open the notification-area controls")
        self._quick_button.clicked.connect(self._quick_from_window)
        bar.addWidget(self._quick_button)
        self._info_button = QPushButton("i", header)
        self._info_button.setObjectName("mastInfo")
        self._info_button.setFixedSize(32, 32)
        self._info_button.setAccessibleName("About MajestyGuard")
        self._info_button.setToolTip(f"About MajestyGuard {__version__}")
        self._info_button.clicked.connect(self.show_about)
        bar.addWidget(self._info_button)
        outer.addWidget(header)
        self._tab_bar = TabStrip(root)
        tabs = QHBoxLayout(self._tab_bar)
        tabs.setContentsMargins(20, 0, 20, 0)
        tabs.setSpacing(0)
        self._nav = []
        for i, (kind, title, _) in enumerate(_PAGES):
            btn = NavButton(kind, title, self._tab_bar)
            btn.setToolTip(f"{title}  (Ctrl+{i + 1})")
            btn.clicked.connect(lambda _, index=i: self.show_page(index))
            tabs.addWidget(btn, 1)
            self._nav.append(btn)
        outer.addWidget(self._tab_bar)
        rule = QFrame(root)
        rule.setObjectName("hair")
        outer.addWidget(rule)
        content = QVBoxLayout()
        content.setContentsMargins(24, 18, 24, 16)
        content.setSpacing(6)
        self._page_title = _label("", "pageTitle", root)
        self._page_sub = _label("", "pageSub", root, True)
        content.addWidget(self._page_title)
        content.addWidget(self._page_sub)
        self._stack = PageStack(root)
        content.addWidget(self._stack, 1)
        outer.addLayout(content, 1)

        for builder in (self._page_overview, self._page_protection,
                        self._page_activity, self._page_enrollment, self._page_appearance):
            scroll = QScrollArea(self._stack)
            scroll.setObjectName("pageScroll")
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            scroll.setWidget(builder())
            self._stack.addWidget(scroll)
        self.show_page(0)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "_nav"):
            self._header_subtitle.setVisible(self.width() >= 790)
            self._side_pill.setVisible(self.width() >= 640)
            for nav in self._nav:
                nav.compact = self.width() < 820
                nav.update()
        if hasattr(self, "_overview_split"):
            self._overview_split.setDirection(QBoxLayout.Direction.TopToBottom if self.width() < 820
                                              else QBoxLayout.Direction.LeftToRight)

    def _page(self) -> tuple[QWidget, QVBoxLayout]:
        page = QWidget(self)
        page.setObjectName("pageContent")
        box = QVBoxLayout(page)
        box.setContentsMargins(0, 0, 7, 0)
        box.setSpacing(14)
        return page, box

    def _page_overview(self) -> QWidget:
        page, box = self._page()
        split = QHBoxLayout()
        self._overview_split = split
        split.setSpacing(16)
        plate = InstrumentPlate(page)
        plate.setObjectName("aperturePlate")
        deck = QVBoxLayout(plate)
        deck.setContentsMargins(20, 16, 20, 20)
        deck.setSpacing(7)
        title = QHBoxLayout()
        title.addWidget(_label("CAMERA", "engraving", plate))
        title.addStretch()
        self._camera_caption = _label("", "engraving", plate)
        title.addWidget(self._camera_caption)
        deck.addLayout(title)
        self._aperture = Aperture(plate)
        plate.lens = self._aperture
        deck.addWidget(self._aperture, 1)
        self._status_label = _label("", "plateTitle", plate, True)
        self._detail_label = _label("", "plateDetail", plate, True)
        for label in (self._status_label, self._detail_label):
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._detail_label.setTextFormat(Qt.TextFormat.PlainText)
        deck.addWidget(self._status_label)
        deck.addWidget(self._detail_label)
        deck.addSpacing(5)
        self._primary_button = TransportButton(plate)
        self._primary_button.setObjectName("plateAction")
        self._primary_button.clicked.connect(self._run_primary_action)
        self._lock_button = QPushButton("Lock now", plate)
        self._lock_button.setObjectName("secondary")
        self._lock_button.clicked.connect(self._request_lock)
        actions = QHBoxLayout()
        actions.addStretch()
        actions.addWidget(self._primary_button)
        actions.addWidget(self._lock_button)
        actions.addStretch()
        deck.addLayout(actions)
        split.addWidget(plate, 4)
        journal = Surface(page)
        body = QVBoxLayout(journal)
        body.setContentsMargins(20, 18, 20, 18)
        body.setSpacing(6)
        body.addWidget(_label("This session", "journalTitle", journal))
        values = []
        for caption, index, icon in (("Idle check", 1, "protection"), ("Camera", _ACTIVITY_PAGE, "camera"),
                                     ("Last unlock", _ACTIVITY_PAGE, "activity")):
            button = QPushButton(journal)
            button.setObjectName("ledgerRow")
            button.setMinimumHeight(48)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setAccessibleName(caption)
            button.setToolTip("Open " + _PAGES[index][1])
            button.clicked.connect(lambda _, i=index: self.show_page(i))
            row = QHBoxLayout(button)
            row.setContentsMargins(3, 3, 6, 3)
            row.setSpacing(10)
            row.addWidget(RouteMark(icon, button))
            row.addWidget(_label(caption, "rowTitle", button), 1)
            value = _label("--", "ledgerValue", button)
            row.addWidget(value)
            row.addSpacing(6)
            row.addWidget(_label("\u203a", "quickArrow", button))
            for label in button.findChildren(QLabel):
                label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            body.addWidget(button)
            values.append(value)
        self._stat_timeout, self._stat_camera, self._stat_last = values
        body.addSpacing(12)
        heading = QHBoxLayout()
        heading.addWidget(_label("Recent activity", "cardTitle", journal), 1)
        self._history_visibility = QPushButton(journal)
        self._history_visibility.setObjectName("link")
        self._history_visibility.setCheckable(True)
        self._history_visibility.setChecked(self._appearance.value("hideOverviewHistory", False, type=bool))
        self._history_visibility.setToolTip("Hide unlock times and recent events on Overview only")
        self._history_visibility.toggled.connect(self._toggle_history)
        heading.addWidget(self._history_visibility)
        more = QPushButton("View all", journal)
        more.setObjectName("link")
        more.clicked.connect(lambda: self.show_page(_ACTIVITY_PAGE))
        heading.addWidget(more)
        body.addLayout(heading)
        self._recent_list = ActivityList(journal)
        body.addWidget(self._recent_list)
        self._display_history_visibility()
        body.addStretch()
        split.addWidget(journal, 5)
        box.addLayout(split, 1)
        rule = QFrame(journal)
        rule.setObjectName("hair")
        body.addWidget(rule)
        body.addSpacing(4)
        footer = QHBoxLayout()
        values = []
        for caption in ("Face profile", "Session state", "Last cold start"):
            column = QVBoxLayout()
            column.setSpacing(2)
            column.addWidget(_label(caption, "rowMeta", journal))
            value = _label("", "rowTitle", journal, True)
            column.addWidget(value)
            values.append(value)
            footer.addLayout(column, 1)
        self._gallery_chip, self._lock_chip, self._perf_chip = values
        body.addLayout(footer)
        mode_rule = QFrame(journal)
        mode_rule.setObjectName("hair")
        body.addWidget(mode_rule)
        mode_row = QHBoxLayout()
        mode_row.setSpacing(8)
        self._overview_lock_mode_dot = Dot("idle", 8, journal)
        mode_row.addWidget(self._overview_lock_mode_dot, 0, Qt.AlignmentFlag.AlignVCenter)
        mode_row.addWidget(_label("Lock mode", "rowMeta", journal), 0, Qt.AlignmentFlag.AlignVCenter)
        self._overview_lock_mode = _label("Current: Unknown · Next start: Unknown", "rowTitle", journal, True)
        self._overview_lock_mode.setAccessibleName("Lock mode status")
        mode_row.addWidget(self._overview_lock_mode, 1)
        body.addLayout(mode_row)
        return page

    def _display_history_visibility(self):
        hidden = self._history_visibility.isChecked()
        self._history_visibility.setText("Show history" if hidden else "Hide history")
        self._recent_list.setVisible(not hidden)
        self._stat_last.parentWidget().setVisible(not hidden)

    def _toggle_history(self, hidden):
        if self._controls_locked():
            self._history_visibility.blockSignals(True)
            self._history_visibility.setChecked(not hidden)
            self._history_visibility.blockSignals(False)
            return
        self._appearance.setValue("hideOverviewHistory", hidden)
        self._appearance.sync()
        self._display_history_visibility()

    def _stat_card(self, parent: QWidget, row: QHBoxLayout, caption: str, page_index: int | None = None) -> QLabel:
        card, box = _card(parent, radius=20, margins=(20, 14, 20, 14), spacing=2)
        heading = QHBoxLayout()
        heading.addWidget(_label(caption, "statLabel", card), 1)
        if page_index is not None:
            go = QPushButton("\u203a", card)
            go.setObjectName("statLink")
            go.setFixedSize(24, 24)
            destination = "Open " + _PAGES[page_index][1]
            go.setAccessibleName(destination)
            go.setToolTip(destination)
            go.setCursor(Qt.CursorShape.PointingHandCursor)
            go.clicked.connect(lambda _checked=False: self.show_page(page_index))
            heading.addWidget(go)
        box.addLayout(heading)
        value = _label("--", "value", card, True)
        box.addWidget(value)
        row.addWidget(card, 1)
        return value

    def _page_protection(self) -> QWidget:
        page, box = self._page()
        idle, idle_box = _card(page)
        idle_box.addWidget(_label("Lock after inactivity", "cardTitle", idle))
        idle_box.addWidget(_label("After this interval, MajestyGuard checks for your face before locking.", "detail", idle, True))
        row = QHBoxLayout()
        row.setSpacing(10)
        self._timeout_input = QSpinBox(idle)
        self._timeout_input.setRange(15, 1800)
        self._timeout_input.setSuffix(" seconds")
        self._timeout_input.setMinimumWidth(150)
        self._saved_timeout = self._current_idle_timeout()
        self._timeout_input.setValue(self._saved_timeout)
        self._timeout_input.valueChanged.connect(self._timeout_edited)
        row.addWidget(self._timeout_input)
        self._save_timeout_button = QPushButton("Save", idle)
        self._save_timeout_button.setObjectName("secondary")
        self._save_timeout_button.clicked.connect(self.save_idle_timeout)
        row.addWidget(self._save_timeout_button)
        row.addSpacing(10)
        self._preset_buttons: list[QPushButton] = []
        for label_text, secs in (("30s", 30), ("1m", 60), ("2m", 120), ("5m", 300)):
            btn = QPushButton(label_text, idle)
            btn.setObjectName("secondary")
            btn.setFixedHeight(36)
            btn.setProperty("seconds", secs)
            btn.clicked.connect(lambda _c=False, s=secs: self.apply_timeout_preset(s))
            self._preset_buttons.append(btn)
            row.addWidget(btn)
        row.addStretch(1)
        idle_box.addLayout(row)
        self._timeout_note = _label("", "detail", idle, True)
        idle_box.addWidget(self._timeout_note)
        shortcut = QHBoxLayout()
        shortcut.setSpacing(6)
        shortcut.addWidget(_label("Preferred lock key", "rowTitle", idle, True), 1)
        shortcut.addWidget(_label("Ctrl+Alt+Shift+", "detail", idle))
        self._shortcut_keys = QButtonGroup(idle)
        self._preferred_key = load_settings(self._settings_path).lock_shortcut
        self._key_save_failed = False
        for index, letter in enumerate(LOCK_KEYS):
            key = QPushButton(letter, idle)
            key.setObjectName("filter")
            key.setCheckable(True)
            key.setChecked(letter == self._preferred_key)
            key.setFixedSize(44, 34)
            combo = LOCK_COMBOS[f"ready:{letter}"]
            key.setAccessibleName(f"Prefer {combo}")
            key.setToolTip(f"Lock with {combo}")
            self._shortcut_keys.addButton(key, index)
            shortcut.addWidget(key)
        self._shortcut_keys.idClicked.connect(self._save_shortcut)
        idle_box.addLayout(shortcut)
        self._shortcut_note = _label("", "detail", idle, True)
        idle_box.addWidget(self._shortcut_note)
        box.addWidget(idle)

        boundary, boundary_box = _card(page)
        boundary_box.addWidget(_label("When protection locks", "cardTitle", boundary))
        self._lock_destination = QButtonGroup(boundary)
        choices = QGridLayout()
        choices.setHorizontalSpacing(12)
        choices.setVerticalSpacing(10)
        choices.setColumnStretch(1, 1)
        for index, (title, note) in enumerate((
            ("Privacy overlay", "Use face verification to return. Touchpad gestures may expose apps."),
            ("Windows sign-in", "Lock the Windows session. Return with your usual Windows sign-in method."),
            ("Guarded overlay", "Request Windows sign-in on a desktop switch or after 2 seconds without confirmed input protection."),
        )):
            choice = QPushButton(title, boundary)
            choice.setObjectName("filter")
            choice.setCheckable(True)
            choice.setAccessibleDescription(note)
            choice.setCursor(Qt.CursorShape.PointingHandCursor)
            self._lock_destination.addButton(choice, index)
            choices.addWidget(choice, index, 0)
            choices.addWidget(_label(note, "detail", boundary, True), index, 1)
        selected = self._saved_destination()
        self._lock_destination.button(selected).setChecked(True)
        boundary_box.addLayout(choices)
        self._protection_lock_mode = _label("Current: Unknown · Next start: Unknown", "detail", boundary, True)
        self._protection_lock_mode.setAccessibleName("Lock mode status")
        boundary_box.addWidget(self._protection_lock_mode)
        self._destination_note = _label("Changes apply the next time protection starts.", "detail", boundary, True)
        boundary_box.addWidget(self._destination_note)
        self._lock_destination.idClicked.connect(self._save_destination)
        box.addWidget(boundary)

        media, media_box = _card(page)
        media_row = QHBoxLayout()
        media_copy = QVBoxLayout()
        media_copy.addWidget(_label("Background activity", "rowTitle", media))
        media_copy.addWidget(_label("Media commands work with supported players. Other apps keep running.", "detail", media, True))
        media_row.addLayout(media_copy, 1)
        self._background_activity = QComboBox(media)
        self._background_activity.setAccessibleName("Background activity when locked")
        for mode, label in (("keep_running", "Keep apps running"), ("pause_media", "Pause media"),
                            ("stop_media", "Stop media")):
            self._background_activity.addItem(label, mode)
        self._background_activity.setCurrentIndex(self._background_activity.findData(
            load_settings(self._settings_path).background_activity))
        self._background_activity.currentIndexChanged.connect(self._save_background_activity)
        media_row.addWidget(self._background_activity)
        media_box.addLayout(media_row)
        self._media_note = _label("", "detail", media, True)
        self._media_note.hide()
        media_box.addWidget(self._media_note)
        box.addWidget(media)

        access, access_box = _card(page)
        self._app_lock_card = access
        access_row = QHBoxLayout()
        access_row.addWidget(_label("Protect sensitive actions", "rowTitle", access), 1)
        self._app_lock_switch = Toggle(access)
        self._app_lock_switch.setAccessibleName("Require a PIN to stop protection or change face enrollment")
        self._app_lock_switch.setChecked(self._app_lock_enabled)
        self._app_lock_switch.toggled.connect(self._save_app_lock)
        access_row.addWidget(self._app_lock_switch)
        access_box.addLayout(access_row)
        self._pin_scope_note = ("Your PIN is required to pause or stop protection, change your face profile, "
                                "or manage the PIN. Opening the app and resuming protection need no PIN.")
        self._app_lock_note = _label(self._pin_scope_note if self._pin.configured
                                     else ("Legacy Windows-password lock is on." if self._app_lock_enabled
                                           else "Set a separate PIN for this app."), "detail", access, True)
        access_box.addWidget(self._app_lock_note)
        self._change_pin_button = QPushButton("Change PIN" if self._pin.configured else "Switch to an app PIN", access)
        self._change_pin_button.setObjectName("secondary")
        self._change_pin_button.setVisible(self._app_lock_enabled)
        self._change_pin_button.clicked.connect(self._change_app_pin)
        pin_actions = QHBoxLayout()
        pin_actions.addWidget(self._change_pin_button)
        self._forgot_pin = QPushButton("Forgot PIN?", access)
        self._forgot_pin.setObjectName("link")
        self._forgot_pin.setVisible(self._pin.configured)
        self._forgot_pin.clicked.connect(self._recover_app_access)
        pin_actions.addWidget(self._forgot_pin)
        pin_actions.addStretch()
        access_box.addLayout(pin_actions)
        box.insertWidget(0, access)

        pause, pause_box = _card(page)
        pause_box.addWidget(_label("Pause protection", "cardTitle", pause))
        self._pause_reminder_text = _label("", "detail", pause, True)
        pause_box.addWidget(self._pause_reminder_text)
        actions = QHBoxLayout()
        self._pause_reminder_button = QPushButton("Pause && remind me", pause)
        self._pause_reminder_button.setObjectName("secondary")
        self._pause_reminder_button.setToolTip("Pause protection and receive a reminder. Resuming is manual.")
        self._pause_menu = QMenu(self._pause_reminder_button)
        self._pause_actions = self._populate_pause_menu(self._pause_menu)
        self._pause_reminder_button.setMenu(self._pause_menu)
        self._cancel_reminder_button = QPushButton("Cancel reminder", pause)
        self._cancel_reminder_button.setObjectName("secondary")
        self._cancel_reminder_button.clicked.connect(self.cancel_pause_reminder)
        actions.addWidget(self._pause_reminder_button)
        actions.addWidget(self._cancel_reminder_button)
        actions.addStretch(1)
        pause_box.addLayout(actions)
        box.addWidget(pause)

        self._practice_button = QPushButton("Practice lock recovery", page)
        self._practice_button.setObjectName("secondary")
        self._practice_button.setToolTip("Try the overlay keys without turning on the camera or locking Windows")
        self._practice_button.clicked.connect(self._open_practice)
        box.addWidget(self._practice_button, 0, Qt.AlignmentFlag.AlignLeft)
        box.addStretch(1)
        self._mark_current_preset()
        return page

    def _show_app_lock_settings(self):
        if self._refuse_while_locked():
            return
        self.show_page(1)
        self._stack.currentWidget().ensureWidgetVisible(self._app_lock_card)
        self._app_lock_switch.setFocus(Qt.FocusReason.ShortcutFocusReason)

    def _page_diagnostics(self) -> QWidget:
        page, box = self._page()
        health, health_box = _card(page)
        health_header = QHBoxLayout()
        health_header.addWidget(_label("Readiness & protection health", "cardTitle", health), 1)
        health_box.addLayout(health_header)
        banner = QHBoxLayout()
        banner.setSpacing(10)
        self._readiness_dot = Dot("idle", 12, health)
        banner.addWidget(self._readiness_dot, 0, Qt.AlignmentFlag.AlignTop)
        banner_copy = QVBoxLayout()
        banner_copy.setSpacing(1)
        self._readiness_title = _label("Unknown", "rowTitle", health, True)
        self._readiness_detail = _label("Checking protection signals.", "rowMeta", health, True)
        banner_copy.addWidget(self._readiness_title)
        banner_copy.addWidget(self._readiness_detail)
        banner.addLayout(banner_copy, 1)
        health_box.addLayout(banner)
        ready_rule = QFrame(health)
        ready_rule.setObjectName("hair")
        health_box.addWidget(ready_rule)
        self._readiness_values: dict[str, QLabel] = {}
        self._readiness_dots: dict[str, Dot] = {}
        for name in ("Protection", "Enrollment", "Lock mode"):
            row = QHBoxLayout()
            dot = Dot("idle", 10, health)
            row.addWidget(dot)
            row.addWidget(_label(name, "rowTitle", health), 1)
            value = _label("Unknown", "detail", health, True)
            value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            row.addWidget(value, 2)
            health_box.addLayout(row)
            self._readiness_values[name] = value
            self._readiness_dots[name] = dot
        signals_rule = QFrame(health)
        signals_rule.setObjectName("hair")
        health_box.addWidget(signals_rule)
        self._health_values = {}
        self._health_dots = {}
        for name in ("Worker", "Engine", "Camera", "Lock shortcut"):
            row = QHBoxLayout()
            dot = Dot("idle", 10, health)
            row.addWidget(dot)
            row.addWidget(_label(name, "rowTitle", health), 1)
            value = _label("Not reported", "detail", health, True)
            value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            row.addWidget(value, 2)
            health_box.addLayout(row)
            self._health_values[name] = value
            self._health_dots[name] = dot
        box.addWidget(health)
        row = QHBoxLayout()
        row.setSpacing(14)
        self._worker_ram = self._stat_card(page, row, "WORKER RAM")
        self._center_ram = self._stat_card(page, row, "APP RAM")
        self._worker_cpu = self._stat_card(page, row, "WORKER CPU")
        self._worker_ram.setToolTip("Combined working set of the protection worker and its helpers.")
        self._center_ram.setToolTip("Working set of the Control Center, which stays open when paused.")
        self._worker_cpu.setToolTip("Share of total CPU capacity used by the protection worker and helpers.")
        box.addLayout(row)
        trace_card, trace_box = _card(page, margins=(18, 12, 18, 10), spacing=3)
        trace_header = QHBoxLayout()
        trace_header.addWidget(_label("Worker memory", "rowTitle", trace_card), 1)
        self._private_commit = _label("", "detail", trace_card)
        self._private_commit.setToolTip("Memory Windows has committed to the worker. Some may be on disk, not in RAM.")
        trace_header.addWidget(self._private_commit)
        trace_box.addLayout(trace_header)
        self._memory_trace = MemoryTrace(trace_card)
        trace_box.addWidget(self._memory_trace)
        box.addWidget(trace_card)
        card, detail = _card(page)
        header = QHBoxLayout()
        header.addWidget(_label("Processes", "cardTitle", card), 1)
        self._stop_button = QPushButton("Stop", card)
        self._stop_button.setAccessibleName("Stop protection")
        self._stop_button.setToolTip("Stop protection and release its worker memory.")
        self._stop_button.setObjectName("secondary")
        self._stop_button.clicked.connect(self.stop_protection)
        header.addWidget(self._stop_button)
        detail.addLayout(header)
        self._process_detail = _label("", "mono", card, True)
        self._process_detail.setTextFormat(Qt.TextFormat.PlainText)
        detail.addWidget(self._process_detail)
        self._diagnostic_note = _label("", "detail", card, True)
        self._diagnostic_note.setTextFormat(Qt.TextFormat.PlainText)
        self._diagnostic_note.hide()
        detail.addWidget(self._diagnostic_note)
        copy_row = QHBoxLayout()
        self._copy_diagnostics_button = QPushButton("Copy summary", card)
        self._copy_diagnostics_button.setObjectName("secondary")
        self._copy_diagnostics_button.setToolTip("Copy status and metrics, without logs or personal data.")
        self._copy_diagnostics_button.clicked.connect(self.copy_diagnostics)
        copy_row.addWidget(self._copy_diagnostics_button)
        self._save_report = QPushButton("Save summary", card)
        self._save_report.setObjectName("secondary")
        self._save_report.clicked.connect(self._save_summary)
        copy_row.addWidget(self._save_report)
        self._check_models = QPushButton("Check models", card)
        self._check_models.setObjectName("secondary")
        self._check_models.setToolTip("Compare local files without opening the camera.")
        self._check_models.clicked.connect(self._start_model_check)
        copy_row.addWidget(self._check_models)
        copy_row.addStretch(1)
        detail.addLayout(copy_row)
        self._model_check_note = _label("", "detail", card, True)
        self._model_check_note.hide()
        detail.addWidget(self._model_check_note)
        self._check_timer = QTimer(self)
        self._check_timer.setInterval(150)
        self._check_timer.timeout.connect(self._collect_model_check)
        box.addWidget(card)
        timings, timing_box = _card(page)
        timing_box.addWidget(_label("Last recorded timings", "cardTitle", timings))
        grid = QGridLayout()
        grid.setHorizontalSpacing(16)
        for row, (caption, field) in enumerate((
            ("Protection startup", "_startup_breakdown"),
            ("Face unlock", "_verify_time"),
            ("Camera ready", "_camera_open_time"),
            ("First recognition result", "_first_result_time"),
        )):
            grid.addWidget(_label(caption, "rowTitle", timings, True), row, 0)
            value = _label("--", "detail", timings, True)
            grid.addWidget(value, row, 1)
            setattr(self, field, value)
        self._startup_breakdown.setToolTip("Last worker startup measured in the daemon. Excludes Windows process launch.")
        self._verify_time.setToolTip("Time from a verification request to a successful face decision.")
        self._camera_open_time.setToolTip("Time from that request until the camera was ready.")
        self._first_result_time.setToolTip("Time from that request until the first recognition result.")
        grid.setColumnStretch(1, 1)
        timing_box.addLayout(grid)
        box.addWidget(timings)
        box.addStretch(1)
        return page

    def _startup_reading(self, status):
        if status is RuntimeStatus.RUNNING:
            return getattr(self._supervisor, "startup_reading", lambda: None)()
        return None

    def _read_saved_lock_mode(self) -> tuple[int | None, str]:
        try:
            with self._settings_path.open("rb") as stream:
                raw = stream.read(8193)
        except FileNotFoundError:
            return 0, _DESTINATION_LABELS[0]
        except OSError:
            return None, "Unknown"
        if len(raw) > 8192:
            return None, "Unknown"
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError, RecursionError):
            return None, "Unknown"
        if not isinstance(data, dict):
            return None, "Unknown"
        for field in ("windows_signin_on_overlay", "guarded_overlay"):
            if field in data and type(data[field]) is not bool:
                return None, "Unknown"
        signin = data.get("windows_signin_on_overlay") is True
        guarded = data.get("guarded_overlay") is True and not signin
        index = 2 if guarded else int(signin)
        return index, _DESTINATION_LABELS[index]

    def _lock_mode_snapshot(self, status: RuntimeStatus) -> tuple[str, str, str, str, str]:
        saved_idx, next_label = self._read_saved_lock_mode()
        if status in (RuntimeStatus.RUNNING, RuntimeStatus.STARTING):
            mode = getattr(self._supervisor, "lock_mode_reading", lambda: None)()
            if mode in ("overlay", "windows", "guarded"):
                index = ("overlay", "windows", "guarded").index(mode)
                current = _DESTINATION_LABELS[index]
                if saved_idx == index:
                    return current, next_label, f"Current: {current}", "ok", "Reported by this protection session."
                return (current, next_label, f"Current: {current} · Next start: {next_label}",
                        "warn", "Saved changes apply on the next protection start.")
            current_label = "Unknown"
            pending = self._destination_changed_while_active and saved_idx is not None
            if saved_idx is None:
                compact = "Current: Unknown · Next start: Unknown"
                tone = "warn"
                tip = ("The running worker does not report its active lock mode, "
                       "and the saved lock destination could not be read.")
            elif pending:
                compact = f"Current: Unknown · Next start: {next_label} (restart)"
                tone = "warn"
                tip = ("The running worker does not report its active lock mode. "
                       "Saved change applies on the next protection start.")
            else:
                compact = f"Current: Unknown · Next start: {next_label}"
                tone = "idle"
                tip = ("The running worker does not report its active lock mode. "
                       "Saved setting applies on the next protection start.")
            return current_label, next_label, compact, tone, tip
        self._destination_changed_while_active = False
        self._destination_before_change = None
        current_label = {
            RuntimeStatus.STOPPED: "Stopped",
            RuntimeStatus.PAUSED: "Paused",
            RuntimeStatus.DEGRADED: "Inactive",
        }[status]
        compact = f"Current: {current_label} · Next start: {next_label}"
        tone = "warn" if (saved_idx is None or status is RuntimeStatus.DEGRADED) else "idle"
        tip = ("Saved lock destination could not be read."
               if saved_idx is None
               else "Protection is not actively running. Next start will use the saved lock destination.")
        return current_label, next_label, compact, tone, tip

    def _refresh_lock_mode(self, status: RuntimeStatus) -> tuple[str, str, str, str, str]:
        snapshot = self._lock_mode_snapshot(status)
        _current, _next, compact, tone, tip = snapshot
        for label in (self._overview_lock_mode, self._protection_lock_mode, self._quick.lock_mode):
            label.setText(compact)
            label.setToolTip(tip)
        self._overview_lock_mode_dot.set_tone(tone)
        self._overview_lock_mode_dot.setToolTip(tip)
        if "Lock mode" in self._readiness_values:
            self._readiness_values["Lock mode"].setText(compact)
            self._readiness_values["Lock mode"].setToolTip(tip)
            self._readiness_dots["Lock mode"].set_tone(tone)
        return snapshot

    def _refresh_readiness(self, status, enrolled: bool, readings, startup) -> None:
        _cur, _nxt, lock_compact, lock_tone, lock_tip = self._refresh_lock_mode(status)
        protection_text, protection_tone = {
            RuntimeStatus.STOPPED: ("Stopped", "idle"),
            RuntimeStatus.STARTING: ("Starting", "info"),
            RuntimeStatus.RUNNING: ("Running", "ok"),
            RuntimeStatus.PAUSED: ("Paused", "idle"),
            RuntimeStatus.DEGRADED: ("Degraded", "warn"),
        }[status]
        if not enrolled:
            enrollment_text, enrollment_tone = "Missing", "warn"
            enrollment_tip = "No local face profile file found."
        elif self._coverage_data is not None:
            enrollment_text, enrollment_tone = "Present", "ok"
            enrollment_tip = "Face profile file present with readable coverage metadata."
        else:
            enrollment_text, enrollment_tone = "Present · coverage Unknown", "idle"
            enrollment_tip = "Face profile file present, but coverage metadata is unavailable or unrecognized."
        for key, (text, tone, tip) in (
            ("Protection", (protection_text, protection_tone, "")),
            ("Enrollment", (enrollment_text, enrollment_tone, enrollment_tip)),
            ("Lock mode", (lock_compact, lock_tone, lock_tip)),
        ):
            self._readiness_values[key].setText(text)
            self._readiness_values[key].setToolTip(tip)
            self._readiness_dots[key].set_tone(tone)

        camera_text = self._health_values["Camera"].text()
        engine_text = self._health_values["Engine"].text()
        shortcut_text = self._health_values["Lock shortcut"].text()
        has_worker_reading = any(item.group == "Protection" for item in readings or ())
        shortcut_confirmed = shortcut_text not in ("Not reported", "Unknown", "Shortcut unavailable", "Reconnecting")
        lock_mode_known = _cur not in ("Unknown", "Stopped", "Paused", "Inactive")
        lock_mode_mismatch = self._destination_changed_while_active or (
            lock_mode_known and _nxt != "Unknown" and _cur != _nxt
        )
        if not enrolled:
            title, tone, detail = "Not ready", "warn", "Face profile missing. Enroll a face before starting protection."
        elif status is RuntimeStatus.DEGRADED:
            title, tone, detail = "Needs attention", "warn", "Protection exited unexpectedly or failed to restart."
        elif status is RuntimeStatus.STOPPED:
            title, tone, detail = "Inactive", "idle", "Protection is stopped. Live checks are off."
        elif status is RuntimeStatus.PAUSED:
            title, tone, detail = "Paused", "idle", "Protection is paused. Live checks are off."
        elif status is RuntimeStatus.STARTING or startup == "loading":
            title, tone, detail = "Starting", "info", "Waiting for worker startup confirmation."
        elif startup == "profile-unavailable":
            title, tone, detail = "Needs attention", "warn", "Worker could not load an enrolled face profile."
        elif startup == "unconfirmed":
            title, tone, detail = "Unknown", "warn", "Worker startup is not confirmed. Check signals below."
        elif engine_text == "Face check unavailable":
            title, tone, detail = "Needs attention", "warn", "Face check engine is unavailable."
        elif camera_text == "Needs attention":
            title, tone, detail = "Needs attention", "warn", "Camera reported a problem."
        elif lock_mode_mismatch:
            title, tone, detail = "Restart pending", "warn", "Saved lock mode changed while running. Restart to apply."
        elif engine_text == "Preparing models":
            title, tone, detail = "Preparing", "info", "Recognition models are warming up."
        elif shortcut_text in ("Shortcut unavailable", "Reconnecting"):
            title, tone, detail = "Needs attention", "warn", "Lock shortcut is not currently registered."
        elif (
            startup == "ready"
            and camera_text in ("In use", "Parked")
            and has_worker_reading
            and shortcut_confirmed
        ):
            if lock_mode_known:
                title = "Ready"
                tone = "ok"
                detail = f"Worker, engine, camera, shortcut, and {_cur.lower()} lock mode confirmed."
            else:
                title = "Running (lock mode Unknown)"
                tone = "info"
                detail = "Worker, engine, camera, and shortcut confirmed. Active lock mode is not reported by the worker."
        elif startup == "ready" and camera_text in ("In use", "Parked"):
            title = "Partially confirmed"
            tone = "idle"
            detail = "Engine and camera confirmed. One or more other signals are Unknown."
        else:
            title = "Unknown"
            tone = "idle"
            detail = "Protection is running, but one or more live signals are Unknown."
        self._readiness_dot.set_tone(tone)
        self._readiness_title.setText(title)
        self._readiness_detail.setText(detail)

    def _refresh_health(self, status, readings, enrolled: bool | None = None):
        if enrolled is None:
            enrolled = self._enrolled if hasattr(self, "_enrolled") else self._supervisor.enrollment_present()
        startup = self._startup_reading(status)
        inactive = status in (RuntimeStatus.STOPPED, RuntimeStatus.PAUSED, RuntimeStatus.DEGRADED)
        workers = [item for item in readings or () if item.group == "Protection"]
        count = len(workers)
        if readings is None:
            worker = "Readings unavailable", "idle"
        elif count:
            worker = (f"{count} tracked process" if count == 1 else f"{count} tracked processes"), "info"
        elif status is RuntimeStatus.DEGRADED:
            worker = "Exited unexpectedly", "warn"
        elif inactive:
            worker = "Offloaded", "idle"
        else:
            worker = "No tracked worker readings", "idle"
        engine = {
            "ready": ("Ready", "ok"),
            "loading": ("Loading", "info"),
            "profile-unavailable": ("Face profile unavailable", "warn"),
            "unconfirmed": ("Startup not confirmed", "warn"),
        }.get(startup, ("Not running", "idle") if inactive else
              ("Loading", "info") if status is RuntimeStatus.STARTING else ("Not reported", "idle"))
        if startup == "ready":
            models = getattr(self._supervisor, "model_reading", lambda: None)()
            engine = {
                "parked": ("Models parked", "ok"),
                "warming": ("Preparing models", "info"),
                "unavailable": ("Face check unavailable", "warn"),
            }.get(models, engine)
        camera = ("Not requested", "idle") if inactive else (
            ("Awaiting worker", "idle") if startup == "loading" or status is RuntimeStatus.STARTING else {
                "In use": ("In use", "ok"),
                "Parked": ("Parked", "idle"),
                "Needs attention": ("Needs attention", "warn"),
            }.get(self._camera_caption.text(), ("Not reported", "idle"))
        )
        shortcut = {
            **{status: (key, "ok") for status, key in LOCK_COMBOS.items()},
            "unavailable": ("Shortcut unavailable", "warn"),
            "restarting": ("Reconnecting", "warn"),
        }.get(getattr(self, "_shortcut_state", None), ("Not reported", "idle"))
        if inactive and not (status is RuntimeStatus.PAUSED and self._shortcut_state):
            shortcut = "Off", "idle"
        for name, (text, tone) in (
            ("Worker", worker),
            ("Engine", engine),
            ("Camera", camera),
            ("Lock shortcut", shortcut),
        ):
            self._health_values[name].setText(text)
            self._health_dots[name].set_tone(tone)
        self._refresh_readiness(status, enrolled, readings, startup)

    def _refresh_diagnostics(self) -> None:
        if (self._operation is not None or self.current_page() != _ACTIVITY_PAGE
                or self._diagnostics_view.isHidden()):
            return
        status = self._supervisor.status()
        self._stop_button.setEnabled(
            status in (RuntimeStatus.RUNNING, RuntimeStatus.STARTING, RuntimeStatus.DEGRADED)
            and not self._controls_locked()
        )
        latest = read_timing_snapshot(self._state_dir() / "daemon.log")
        old = self._timings
        cold = latest if latest.startup_ms is not None else old
        unlock = latest if latest.decision_ms is not None else old
        self._timings = TimingSnapshot(cold.model_ms, cold.warmup_ms, cold.startup_ms,
                                       unlock.camera_ms, unlock.first_result_ms, unlock.decision_ms)
        self._startup_breakdown.setText("--" if cold.startup_ms is None else
                                       f"Models {format_ms(cold.model_ms)}  |  Warmup {format_ms(cold.warmup_ms)}"
                                       f"  |  Total {format_ms(cold.startup_ms)}")
        self._verify_time.setText(format_ms(unlock.decision_ms))
        self._camera_open_time.setText(format_ms(unlock.camera_ms))
        self._first_result_time.setText(format_ms(unlock.first_result_ms))
        query = getattr(self._supervisor, "diagnostic_processes", None)
        try:
            readings = self._resource_sampler.sample(query()) if callable(query) else None
        except (OSError, RuntimeError):
            readings = None
        self._refresh_health(status, readings)
        if readings is None:
            self._memory_trace.observe(None)
            self._private_commit.clear()
            for label in (self._worker_ram, self._center_ram, self._worker_cpu):
                label.setText("--")
            self._process_detail.setText("Process readings unavailable.")
            return

        def ram(amount: int) -> str:
            return f"{amount / (1024 ** 2):.1f} MiB" if amount else "0 MiB"

        workers = [item for item in readings if item.group == "Protection"]
        centers = [item for item in readings if item.group == "Control Center"]
        self._private_commit.setText(
            f"Private commit: {ram(sum(item.private_bytes for item in workers))}"
            if workers and all(item.private_bytes is not None for item in workers) else ""
        )
        self._memory_trace.observe(sum(item.ram_bytes for item in workers)
                                   if all(item.ram_bytes is not None for item in workers) else None)
        for label, group in ((self._worker_ram, workers), (self._center_ram, centers)):
            label.setText(ram(sum(item.ram_bytes for item in group))
                          if all(item.ram_bytes is not None for item in group) else "--")
        self._worker_cpu.setText(f"{sum(item.cpu_percent for item in workers):.1f}%"
                                 if all(item.cpu_percent is not None for item in workers) else "--")
        lines = []
        for item in readings:
            memory = ram(item.ram_bytes) if item.ram_bytes is not None else "--"
            cpu = f"{item.cpu_percent:.1f}% CPU" if item.cpu_percent is not None else "CPU --"
            uptime = self._format_seconds(int(item.uptime_seconds)) if item.uptime_seconds is not None else "--"
            lines.append(f"{item.group}  |  PID {item.pid}  |  {memory}  |  {cpu}  |  Up {uptime}")
        self._process_detail.setText("\n".join(lines) or "No processes to show.")

    def _page_activity(self) -> QWidget:
        page, box = self._page()
        bar = QHBoxLayout()
        bar.setSpacing(6)
        self._activity_modes = QButtonGroup(page)
        for index, label in enumerate(("Events", "Diagnostics")):
            button = QPushButton(label, page)
            button.setObjectName("filter")
            button.setCheckable(True)
            self._activity_modes.addButton(button, index)
            bar.addWidget(button)
        self._activity_modes.button(0).setChecked(True)
        self._activity_modes.idClicked.connect(self._select_activity_view)
        bar.addStretch(1)
        folder = QPushButton("Open log folder", page)
        folder.setObjectName("secondary")
        folder.clicked.connect(self.open_diagnostics)
        bar.addWidget(folder)
        box.addLayout(bar)
        self._events_view = self._page_events()
        self._diagnostics_view = self._page_diagnostics()
        for view in (self._events_view, self._diagnostics_view):
            view.layout().setContentsMargins(0, 0, 0, 0)
            box.addWidget(view, 1)
        self._diagnostics_view.hide()
        return page

    def _select_activity_view(self, index: int, *, refresh: bool = True):
        diagnostics = index == 1
        self._activity_modes.button(int(diagnostics)).setChecked(True)
        self._events_view.setVisible(not diagnostics)
        self._diagnostics_view.setVisible(diagnostics)
        scroll = self._stack.widget(_ACTIVITY_PAGE)
        scroll.verticalScrollBar().setValue(0)
        if refresh and self.current_page() == _ACTIVITY_PAGE:
            self._refresh_pages()

    def _page_events(self) -> QWidget:
        page, box = self._page()
        card, cbox = _card(page, radius=28, margins=(26, 22, 26, 22))
        row = QHBoxLayout()
        row.setSpacing(16)
        self._camera_dot = Dot("idle", 16, card)
        row.addWidget(self._camera_dot, 0, Qt.AlignmentFlag.AlignTop)
        text = QVBoxLayout()
        text.setSpacing(3)
        self._camera_headline = _label("No camera data yet", "status", card)
        text.addWidget(self._camera_headline)
        self._camera_hint = _label("Camera status appears here while protection is running.", "detail", card, True)
        text.addWidget(self._camera_hint)
        row.addLayout(text, 1)
        cbox.addLayout(row)
        self._camera_privacy_button = QPushButton("Open camera privacy settings", card)
        self._camera_privacy_button.setObjectName("secondary")
        self._camera_privacy_button.clicked.connect(self.open_camera_privacy_settings)
        self._camera_privacy_button.hide()
        cbox.addWidget(self._camera_privacy_button, 0, Qt.AlignmentFlag.AlignLeft)
        self._release_alert = QPushButton("Notify when camera is released", card)
        self._release_alert.setObjectName("secondary")
        self._release_alert.clicked.connect(self._toggle_release_watch)
        self._release_alert.hide()
        cbox.addWidget(self._release_alert, 0, Qt.AlignmentFlag.AlignLeft)
        box.addWidget(card)

        self._camera_meta = _label("", "rowMeta", card, True)
        cbox.addWidget(self._camera_meta)
        self._camera_events = _label("", "mono", card, True)
        self._camera_events.setTextFormat(Qt.TextFormat.PlainText)
        cbox.addWidget(self._camera_events)
        banner, bbox = _card(page, radius=20, margins=(20, 14, 20, 14))
        row = QHBoxLayout()
        row.setSpacing(12)
        self._integrity_dot = Dot("ok", 12, banner)
        row.addWidget(self._integrity_dot)
        col = QVBoxLayout()
        col.setSpacing(1)
        self._integrity_title = _label("Recent events", "rowTitle", banner)
        self._integrity_meta = _label("", "rowMeta", banner, True)
        col.addWidget(self._integrity_title)
        col.addWidget(self._integrity_meta)
        row.addLayout(col, 1)
        bbox.addLayout(row)
        box.addWidget(banner)
        card, cbox = _card(page, margins=(22, 14, 22, 10), spacing=2)
        filters = QHBoxLayout()
        self._activity_search = QLineEdit(card)
        self._activity_search.setObjectName("activitySearch")
        self._activity_search.setPlaceholderText("Search recent events")
        self._activity_search.setAccessibleName("Search the latest 40 events")
        self._activity_search.setClearButtonEnabled(True)
        self._event_kind = QComboBox(card)
        self._event_kind.setAccessibleName("Event type")
        for title, prefixes in (("All events", ()), ("Face checks", ("verify_", "face_", "unlock_face")),
                                ("Locks", ("soft_lock", "windows_lock")), ("Camera", ("camera_",)),
                                ("Enrollment", ("enroll_", "gallery_")), ("Protection", ("control_", "daemon_", "pin_"))):
            self._event_kind.addItem(title, prefixes)
        self._event_kind.currentIndexChanged.connect(self._filter_activity)
        self._alerts_only = QPushButton("Warnings only", card)
        self._alerts_only.setObjectName("filter")
        self._alerts_only.setCheckable(True)
        self._activity_since = None
        self._from_now = QPushButton("From now", card)
        self._from_now.setObjectName("filter")
        self._from_now.setCheckable(True)
        self._from_now.setToolTip("Only show new events in this view. Existing history is kept.")
        self._from_now.toggled.connect(self._mark_activity_start)
        self._activity_search.textChanged.connect(self._filter_activity)
        self._alerts_only.toggled.connect(self._filter_activity)
        filters.addWidget(self._activity_search, 1)
        filters.addWidget(self._event_kind)
        filters.addWidget(self._alerts_only)
        filters.addWidget(self._from_now)
        cbox.addLayout(filters)
        self._activity_list = ActivityList(card)
        cbox.addWidget(self._activity_list)
        cbox.addStretch(1)
        box.addWidget(card, 1)
        return page

    def _current_camera(self):
        if self._startup_reading(self._supervisor.status()) == "loading":
            return None
        cam = activity.read_camera_health(self._state_dir() / "camera_health.json")
        current = getattr(self._supervisor, "current_camera_sample", None)
        if cam is not None and callable(current) and not current(cam.sample_tick):
            return None
        return cam

    def _toggle_release_watch(self):
        if self._refuse_while_locked():
            return
        cam = self._current_camera()
        running = self._supervisor.status() is RuntimeStatus.RUNNING
        if self._release_watch is not None:
            self._release_watch = None
        elif running and cam and cam.capture_open is True and cam.status == "healthy" and cam.age_s < 60:
            self._release_watch = (cam.sample_tick or cam.updated_at, monotonic() + 900)
        self._update_release_watch(cam, running)

    def _update_release_watch(self, cam, running):
        if self._release_watch is not None:
            after, deadline = self._release_watch
            if not running or monotonic() >= deadline:
                self._release_watch = None
            elif (cam and cam.status == "healthy" and cam.capture_open is False and cam.age_s < 60
                  and (cam.sample_tick or cam.updated_at) > after and not self._controls_locked()):
                self._release_watch = None
                self._tray.showMessage("MajestyGuard", "MajestyGuard has released the camera.")
        waiting = self._release_watch is not None
        self._release_alert.setVisible(waiting or bool(running and cam and cam.capture_open is True
                                                       and cam.status == "healthy" and cam.age_s < 60))
        self._release_alert.setText("Cancel release alert" if waiting else "Notify when camera is released")
        self._release_alert.setToolTip("One notification in the next 15 minutes. Other apps may still be using the camera.")

    def _mark_activity_start(self, checked):
        self._activity_since = time() if checked else None
        self._filter_activity()

    def _filter_activity(self, *_):
        query = self._activity_search.text().casefold().strip()
        alerts = self._alerts_only.isChecked()
        prefixes = self._event_kind.currentData()
        items = [item for item in getattr(self, "_recent_events", ())
                 if (not alerts or item.tone in {"bad", "warn"})
                 and (not prefixes or item.event.startswith(tuple(prefixes)))
                 and (self._activity_since is None or item.ts >= self._activity_since)
                 and query in (item.title + " " + item.detail).casefold()]
        if self._activity_since is not None:
            empty = "No matching events since your marker." if query or alerts or prefixes else "Waiting for the next event."
        else:
            empty = "No matching events in the latest 40." if query or alerts or prefixes else "No activity recorded yet."
        self._activity_list.set_items(items, empty)

    def _page_enrollment(self) -> QWidget:
        page, box = self._page()
        card, cbox = _card(page, radius=28, margins=(26, 22, 26, 22))
        row = QHBoxLayout()
        row.setSpacing(16)
        self._enroll_dot = Dot("ok", 16, card)
        row.addWidget(self._enroll_dot, 0, Qt.AlignmentFlag.AlignTop)
        text = QVBoxLayout()
        text.setSpacing(3)
        self._enroll_title = _label("Face profile ready", "status", card, True)
        self._enroll_sub = _label("", "detail", card, True)
        text.addWidget(self._enroll_title)
        text.addWidget(self._enroll_sub)
        row.addLayout(text, 1)
        self._reenroll_btn = QPushButton("Re-enroll face", card)
        self._reenroll_btn.setMinimumWidth(170)
        self._reenroll_btn.clicked.connect(self.start_reenrollment)
        row.addWidget(self._reenroll_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        cbox.addLayout(row)
        box.addWidget(card)
        self._enroll_result = _label("", "detail", page, True)
        self._enroll_result.hide()
        box.addWidget(self._enroll_result)
        coverage, coverage_box = _card(page)
        coverage_box.addWidget(_label("Views in your saved profile", "cardTitle", coverage))
        self._coverage_map = EnrollmentCoverageMap(coverage)
        coverage_box.addWidget(self._coverage_map)
        self._coverage_note = _label("", "detail", coverage, True)
        coverage_box.addWidget(self._coverage_note)
        self._coverage_card = coverage
        box.addWidget(coverage)
        reset, reset_box = _card(page)
        reset_box.addWidget(_label("Replace face profile", "cardTitle", reset))
        reset_box.addWidget(_label("Use this if your existing profile no longer matches. "
                                   "Windows confirms your account before the new scan starts.", "detail", reset, True))
        self._startover_btn = QPushButton("Start over...", reset)
        self._startover_btn.setObjectName("secondary")
        self._startover_btn.clicked.connect(self.start_over_enrollment)
        reset_box.addWidget(self._startover_btn, 0, Qt.AlignmentFlag.AlignLeft)
        box.addWidget(reset)
        tips, tbox = _card(page)
        tbox.addWidget(_label("For a profile that works everywhere", "cardTitle", tips, True))
        for tip in (
            "Sit where you normally sit, at your usual distance from the screen.",
            "Use the light you usually work in, then add a second pass in dimmer or brighter light.",
            "Follow the ring: turn slowly so every direction fills up before you finish.",
            "Wear what you normally wear. Glasses on if you use them day to day.",
            "Protection pauses while you enroll and resumes by itself afterwards.",
        ):
            line = QHBoxLayout()
            line.setSpacing(10)
            line.addWidget(Dot("info", 8, tips), 0, Qt.AlignmentFlag.AlignTop)
            line.addWidget(_label(tip, "detail", tips, True), 1)
            tbox.addLayout(line)
        box.addWidget(tips)
        box.addStretch(1)
        return page

    def show_about(self) -> None:
        if self._operation is not None or self._controls_locked() or self._app_gate_locked():
            return
        if self._about_dialog is not None:
            self._about_dialog.raise_()
            return
        page = QDialog(self)
        page.setWindowTitle("About MajestyGuard")
        page.setObjectName("aboutDialog")
        page.setProperty("ccTheme", self.property("ccTheme"))
        page.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        page.finished.connect(self._about_closed)
        page.setMinimumWidth(350)
        screen = self.screen()
        height = min(650, screen.availableGeometry().height() - 84) if screen else 570
        page.resize(490, max(300, height))
        box = QVBoxLayout(page)
        header = QHBoxLayout()
        mark = QLabel(page)
        mark.setPixmap(make_tray_icon("#9DB9C4").pixmap(43, 43))
        header.addWidget(mark)
        header.addWidget(_label("MajestyGuard", "pageTitle", page), 1)
        version = _label(f"v{__version__}", "chip", page)
        version.setAccessibleName(f"MajestyGuard version {__version__}")
        version.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        header.addWidget(version, 0, Qt.AlignmentFlag.AlignVCenter)
        box.addLayout(header)
        scroll = QScrollArea(page)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        body = QWidget(scroll)
        body.setObjectName("pageContent")
        content = QVBoxLayout(body)
        content.setContentsMargins(0, 0, 4, 0)
        scroll.setWidget(body)
        box.addWidget(scroll, 1)
        watch = QPushButton("Watch product film", body)
        watch.setObjectName("watchProductFilm")
        watch.setCursor(Qt.CursorShape.PointingHandCursor)
        watch.clicked.connect(self._show_about_film)
        content.addWidget(watch, 0, Qt.AlignmentFlag.AlignLeft)
        priv, pbox = _card(body)
        pbox.addWidget(_label("Privacy overlay", "cardTitle", priv))
        pbox.addWidget(_label("The overlay covers your desktop while apps keep running. It is not the Windows lock screen. "
                              "Windows gestures and system windows can still appear above it.", "detail", priv, True))
        controls = QGridLayout()
        controls.setHorizontalSpacing(12)
        controls.setVerticalSpacing(8)
        for row, (key, title, detail) in enumerate((
            ("Space", "Verify your face", "If multiple faces are detected, wait until only you are in view, then retry."),
            ("Tab twice", "Windows sign-in fallback", "Switch to Windows lock, then sign in as usual."),
            ("Win + L", "Lock from the desktop", "Use Windows lock before leaving the PC unattended."),
        )):
            cap = _label(key, "keycap", priv)
            cap.setAlignment(Qt.AlignmentFlag.AlignCenter)
            controls.addWidget(cap, row, 0, Qt.AlignmentFlag.AlignTop)
            text = QVBoxLayout()
            text.setSpacing(2)
            text.addWidget(_label(title, "rowTitle", priv))
            text.addWidget(_label(detail, "rowMeta", priv, True))
            controls.addLayout(text, row, 1)
        controls.setColumnStretch(1, 1)
        pbox.addLayout(controls)
        self._touchpad_settings_button = QPushButton("Touchpad settings", priv)
        self._touchpad_settings_button.setObjectName("secondary")
        self._touchpad_settings_button.clicked.connect(self.open_touchpad_settings)
        pbox.addWidget(self._touchpad_settings_button, 0, Qt.AlignmentFlag.AlignLeft)
        self._touchpad_note = _label("", "detail", priv, True)
        self._touchpad_note.hide()
        pbox.addWidget(self._touchpad_note)
        content.addWidget(priv)
        files, fbox = _card(body)
        fbox.addWidget(_label("Local data", "cardTitle", files))
        fbox.addWidget(_label("Your encrypted face profile stays on this PC. Camera frames are not saved or uploaded.",
                              "detail", files, True))
        directory = QLineEdit(str(self._state_dir()), files)
        directory.setReadOnly(True)
        directory.setObjectName("folderPath")
        directory.setAccessibleName("Local data folder")
        directory.setToolTip(directory.text())
        directory.setCursorPosition(0)
        fbox.addWidget(directory)
        content.addWidget(files)
        keys, kbox = _card(body)
        kbox.addWidget(_label("Keyboard shortcuts", "cardTitle", keys))
        grid = QGridLayout()
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(8)
        for r, (combo, what) in enumerate((("", "Lock while protection is running"),
                                           (f"Ctrl + 1 to {len(_PAGES)}", "Switch tab"), ("Ctrl + R", "Re-enroll face"),
                                           ("Ctrl + D", "Open diagnostics"))):
            cap = _label(combo, "keycap", keys)
            cap.setAlignment(Qt.AlignmentFlag.AlignCenter)
            grid.addWidget(cap, r, 0)
            if r == 0:
                self._about_lock_key = cap
            grid.addWidget(_label(what, "detail", keys, True), r, 1)
        grid.setColumnStretch(1, 1)
        self._update_shortcut_note(self._supervisor.status())
        kbox.addLayout(grid)
        content.addWidget(keys)
        content.addStretch()
        close = QPushButton("Done", page)
        close.clicked.connect(page.accept)
        box.addWidget(close, 0, Qt.AlignmentFlag.AlignRight)
        self._about_dialog = page
        page.open()

    def _show_about_film(self) -> None:
        if (self._about_dialog is None or self._operation is not None
                or self._controls_locked() or self._app_gate_locked()):
            return
        if self._about_film is not None:
            self._about_film.raise_()
            return
        film = AboutFilm(self._about_dialog)
        self._about_film = film
        film.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        film.finished.connect(self._about_film_closed)
        film.open()
        film.play()

    def _about_film_closed(self, _result: int) -> None:
        self._about_film = None

    def _about_closed(self, _result: int) -> None:
        if self._about_film is not None:
            self._about_film.reject()
        self._about_dialog = None
        self._about_lock_key = None
        self._touchpad_settings_button = None
        self._touchpad_note = None

    def _page_appearance(self) -> QWidget:
        page, box = self._page()
        choices = QGridLayout()
        choices.setSpacing(10)
        self._theme_group = QButtonGroup(page)
        for i, (name, palette) in enumerate(THEMES.items()):
            button = QPushButton(name.title(), page)
            button.setObjectName("themeOption")
            button.setIcon(_palette_icon(palette))
            button.setIconSize(QSize(84, 48))
            button.setCheckable(True)
            button.setChecked(name == self.property("ccTheme"))
            button.setMinimumHeight(78)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            self._theme_group.addButton(button)
            button.clicked.connect(lambda _checked, key=name: self._select_theme(key))
            choices.addWidget(button, i // 2, i % 2)
        box.addLayout(choices)
        self._theme_note = _label("Applies to the Control Center only.", "detail", page, True)
        box.addWidget(self._theme_note)
        motion, motion_box = _card(page)
        row = QHBoxLayout()
        copy = QVBoxLayout()
        copy.addWidget(_label("Reduce motion", "rowTitle", motion))
        copy.addWidget(_label("Skip page and tray animations. Protection is unchanged.", "detail", motion, True))
        row.addLayout(copy, 1)
        self._motion_switch = Toggle(motion)
        self._motion_switch.setAccessibleName("Reduce Control Center motion")
        self._motion_switch.setChecked(reduced_motion(self))
        self._motion_switch.setDisabled(os.environ.get("MG_UI_REDUCE_MOTION") == "1")
        self._motion_switch.toggled.connect(self._set_reduced_motion)
        row.addWidget(self._motion_switch)
        motion_box.addLayout(row)
        self._preview_motion_button = QPushButton("Preview protection motion", motion)
        self._preview_motion_button.setObjectName("secondary")
        self._preview_motion_button.clicked.connect(self.show_motion_preview)
        motion_box.addWidget(self._preview_motion_button, 0, Qt.AlignmentFlag.AlignLeft)
        box.addWidget(motion)
        display, dbox = _card(page)
        dbox.addWidget(_label("Dynamic Island display", "rowTitle", display))
        self._display_choice = QComboBox(display)
        self._display_choice.setAccessibleName("Dynamic Island display")
        self._fill_displays()
        self._display_choice.currentIndexChanged.connect(self._select_display)
        QApplication.instance().screenAdded.connect(self._fill_displays)
        QApplication.instance().screenRemoved.connect(self._fill_displays)
        dbox.addWidget(self._display_choice, 0, Qt.AlignmentFlag.AlignLeft)
        dbox.addWidget(_label("Applies when the Island next appears. If disconnected, it uses the primary display.",
                              "detail", display, True))
        box.addWidget(display)
        box.addStretch(1)
        return page

    def _fill_displays(self, *_):
        choice = self._display_choice
        saved = self._appearance.value("islandDisplay", "", type=str)
        choice.blockSignals(True)
        try:
            choice.clear()
            choice.addItem("Follow primary display", "")
            for index, screen in enumerate(QApplication.screens(), 1):
                if screen.name():
                    size = screen.size()
                    choice.addItem(f"Display {index}: {screen.model() or screen.name()} ({size.width()} x {size.height()})",
                                   screen.name())
            if saved and choice.findData(saved) < 0:
                choice.addItem("Preferred display (disconnected)", saved)
            choice.setCurrentIndex(max(0, choice.findData(saved)))
        finally:
            choice.blockSignals(False)

    def _select_display(self, _):
        if self._refuse_while_locked():
            self._fill_displays()
            return
        self._appearance.setValue("islandDisplay", self._display_choice.currentData())
        self._appearance.sync()

    def _open_practice(self):
        if self._refuse_while_locked():
            return
        if self._practice is None:
            self._practice = RecoveryPractice(self)
            self._practice.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            self._practice.finished.connect(self._practice_closed)
        self._practice.open()

    def _practice_closed(self, _):
        self._practice = None

    def _set_reduced_motion(self, value):
        if value:
            self._stack.settle()
            self._tab_bar.select(self._nav[self.current_page()], False)
        self.setProperty("ccReduceMotion", value)
        self._quick.setProperty("ccReduceMotion", value)
        self._brand.set_busy(self._operation is not None)
        self._quick.brand.set_busy(self._operation is not None)
        if value:
            self._tab_bar.select(self._nav[self.current_page()], False)
        self._aperture.sync_motion_preference()
        self._quick.aperture.sync_motion_preference()
        self._appearance.setValue("reduceMotion", value)
        self._appearance.sync()
        if self._appearance.status() != QSettings.Status.NoError:
            self._theme_note.setText("Applied for this session. Could not save the motion preference.")

    def _select_theme(self, key: str) -> None:
        if key == self.property("ccTheme") or key not in THEMES:
            return
        self.setProperty("ccTheme", key)
        self._quick.setProperty("ccTheme", key)
        self.setStyleSheet(stylesheet(THEMES[key]))
        for child in self.findChildren(QWidget):
            child.update()
        self._appearance.setValue("theme", key)
        self._appearance.sync()
        if self._appearance.status() != QSettings.Status.NoError:
            self._theme_note.setText("Applied for this session. Could not save the theme.")

    def _build_tray(self) -> None:
        self._quick = QuickControls(self)
        self._quick.setProperty("ccTheme", self.property("ccTheme"))
        self._quick.setProperty("ccReduceMotion", self.property("ccReduceMotion"))
        self._quick.primaryRequested.connect(self._run_primary_action)
        self._quick.lock_now.clicked.connect(self._request_lock)
        self._quick.timeoutRequested.connect(self._quick_timeout)
        self._quick.destinationRequested.connect(self._open_destination)
        self._tray = QSystemTrayIcon(make_tray_icon("#7f8b9c"), self)
        self._tray.setToolTip("MajestyGuard")
        menu = QMenu(self)
        self._tray_primary_action = QAction(self)
        self._tray_primary_action.triggered.connect(self._run_primary_action)
        menu.addAction(self._tray_primary_action)
        for text, slot in (("Open Control Center", self.show_center),
                           ("Face profile", lambda: self._open_destination("enrollment")),
                           ("Diagnostics", lambda: self._open_destination("diagnostics"))):
            action = QAction(text, self)
            action.triggered.connect(slot)
            menu.addAction(action)
        menu.addSeparator()
        quit_action = QAction("Quit MajestyGuard", self)
        quit_action.triggered.connect(self.quit_application)
        menu.addAction(quit_action)
        self._tray.setContextMenu(menu)
        self._tray.messageClicked.connect(self._pause_notice_clicked)
        self._tray.activated.connect(self._handle_tray_activation)

    # --------------------------------------------------------------- queries
    def show_page(self, index: int, *, diagnostics: bool = False) -> None:
        index = max(0, min(len(_PAGES) - 1, int(index)))
        if index == _ACTIVITY_PAGE:
            self._select_activity_view(int(diagnostics), refresh=False)
        self._stack.setCurrentIndex(index)
        self._nav[index].setChecked(True)
        self._tab_bar.select(self._nav[index])
        _kind, title, sub = _PAGES[index]
        self._page_title.setText(title)
        self._page_sub.setText(sub)
        self._page_title.setVisible(index != 0)
        self._page_sub.setVisible(index != 0)
        if self._operation is None:
            self._refresh_pages()

    def _open_destination(self, kind):
        self._quick.hide()
        if self._operation is not None or self._controls_locked():
            return
        if self._app_gate_locked():
            self.show_center()
            return
        if kind == "diagnostics":
            self.show_page(_ACTIVITY_PAGE, diagnostics=True)
        else:
            index = next(i for i, (key, _, _) in enumerate(_PAGES) if key == kind)
            self.show_page(index)
        self.show_center()

    def _quick_from_window(self):
        button = self._quick_button
        self._present_quick(QRect(button.mapToGlobal(QPoint()), button.size()))

    def _quick_timeout(self, seconds):
        saved = self.apply_timeout_preset(seconds)
        self.refresh()
        if not saved and self._quick.primary.isEnabled():
            self._quick.note.setText(self._timeout_note.text())
            self._quick.fit_to_anchor()

    def _present_quick(self, anchor):
        if self._quick.isVisible():
            self._quick.hide()
            return
        if self._operation is not None:
            return
        self.refresh()
        if self._controls_locked():
            return
        if self._app_gate_locked():
            self.show_center()
            return
        screen = QApplication.screenAt(anchor.center()) or self.screen()
        if screen is not None:
            self._quick.present(anchor, screen.availableGeometry())

    def current_page(self) -> int:
        return self._stack.currentIndex()

    def status_text(self) -> str:
        return self._status_label.text()

    def primary_action_text(self) -> str:
        return self._primary_button.text()

    def enrollment_present(self) -> bool:
        return self._supervisor.enrollment_present()

    def timeout_note_text(self) -> str:
        return self._timeout_note.text()

    def _controls_locked(self) -> bool:
        check = getattr(self._supervisor, "controls_locked", None)
        try:
            return bool(check()) if callable(check) else False
        except Exception:
            return True

    def _current_idle_timeout(self) -> int:
        try:
            from app.config import load_settings

            return load_settings(self._settings_path).idle_timeout_seconds
        except OSError:
            return 60

    def _timeout_edited(self, value: int) -> None:
        self._mark_current_preset()
        self._timeout_note.setText("Unsaved changes." if value != self._saved_timeout else "")

    def _mark_current_preset(self) -> None:
        """Highlight the preset that matches the timeout currently in the box."""
        value = self._timeout_input.value()
        for btn in self._preset_buttons:
            btn.setProperty("current", "true" if btn.property("seconds") == value else "false")
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    # --------------------------------------------------------------- refresh
    def _apply_lock_state(self, locked: bool, *, operation_pending: bool = False) -> None:
        if not locked and self._timeout_note.text() == _LOCKED_NOTE:
            self._timeout_edited(self._timeout_input.value())
        for widget in (self._reenroll_btn, self._startover_btn, self._timeout_input,
                       self._save_timeout_button, self._info_button, self._background_activity, self._app_lock_switch,
                       self._history_visibility, self._practice_button, self._display_choice,
                       self._release_alert, *self._lock_destination.buttons(), self._change_pin_button,
                       self._app_lock_shortcut, self._forgot_pin, *self._preset_buttons,
                       *self._shortcut_keys.buttons()):
            widget.setEnabled(not locked)
        if locked:
            if self._app_access_granted and not operation_pending:
                self._relock_control_center()
            else:
                self._dismiss_auxiliary_windows()
            for control in (self._preview_motion_button, self._pause_reminder_button, self._cancel_reminder_button,
                            self._camera_privacy_button):
                control.setEnabled(False)
            self._primary_button.setEnabled(False)
            self._tray_primary_action.setEnabled(False)
            self._detail_label.setText(_LOCKED_NOTE)

    def _refuse_while_locked(self) -> bool:
        if self._refuse_if_protection_locked():
            return True
        if self._app_gate_locked():
            self.show_center()
            return True
        return False

    def _refuse_if_protection_locked(self) -> bool:
        if self._operation is not None:
            return True
        if not self._controls_locked():
            return False
        self._timeout_note.setText(_LOCKED_NOTE)
        self._diagnostic_note.setText(_LOCKED_NOTE)
        self._diagnostic_note.show()
        return True

    def _read_enrollment_coverage(
        self, path: Path
    ) -> tuple[tuple[dict[str, int], int, bool | None] | None, str]:
        try:
            stamp = path.stat()
        except FileNotFoundError:
            self._coverage_cache_key = None
            return None, "Metadata file missing."
        except OSError:
            self._coverage_cache_key = None
            return None, "Metadata unreadable or malformed."
        if stamp.st_size > 1_048_576:
            self._coverage_cache_key = None
            return None, "Metadata unreadable or malformed."
        key = (str(path), stamp.st_mtime_ns, stamp.st_size, stamp.st_ino)
        if key == self._coverage_cache_key:
            return self._coverage_cache_val
        result = self._parse_enrollment_coverage(path)
        self._coverage_cache_key = key
        self._coverage_cache_val = result
        return result

    @staticmethod
    def _parse_enrollment_coverage(
        path: Path
    ) -> tuple[tuple[dict[str, int], int, bool | None] | None, str]:
        try:
            meta = activity.load_enrollment_metadata(path)
        except (OSError, ValueError, TypeError, RecursionError):
            return None, "Metadata unreadable or malformed."
        if not isinstance(meta, dict):
            return None, "Metadata unreadable or malformed."
        count = meta.get("selected_count")
        if type(count) is not int or count <= 0:
            return None, "Metadata unreadable or malformed."
        profile = meta.get("profile")
        if profile != "continuous-coverage":
            return None, "No direction breakdown for this profile type."
        samples = meta.get("selected_samples")
        if not isinstance(samples, list):
            return None, "Metadata unreadable or malformed."
        # Non-biometric allowlist only: count recognized angle strings, ignore all other fields.
        counts: dict[str, int] = {}
        for row in samples:
            if isinstance(row, dict):
                angle = row.get("angle")
                if isinstance(angle, str) and angle in RECOGNIZED_BUCKETS:
                    counts[angle] = counts.get(angle, 0) + 1
        if not counts:
            return None, "No recognized coverage views."
        pitch_reliable = meta.get("pitch_reliable") if type(meta.get("pitch_reliable")) is bool else None
        return (counts, count, pitch_reliable), ""

    def _refresh_telemetry_chips(self, enrolled: bool) -> str:
        state_dir = self._state_dir()
        meta_path = state_dir / "embeddings_v2_meta.json"
        gallery, coverage = activity.profile_overview(meta_path) if enrolled else ("Not enrolled", ())
        self._coverage_data, self._coverage_reason = (
            self._read_enrollment_coverage(meta_path) if enrolled else (None, "Not enrolled")
        )
        self._coverage_card.setVisible(enrolled)
        if self._coverage_data is not None:
            counts, selected_count, pitch_reliable = self._coverage_data
            self._coverage_map.set_coverage(
                counts, selected_count=selected_count, pitch_reliable=pitch_reliable,
            )
            self._coverage_note.setText("\n".join(coverage) or self._coverage_reason)
        else:
            self._coverage_map.set_coverage(None, reason=self._coverage_reason)
            self._coverage_note.setText(
                "Coverage: Unknown — read-only metadata check only." if enrolled else "Not enrolled"
            )
        self._gallery_chip.setText(gallery)

        marker = read_lock_marker(state_dir)
        self._lock_chip.setText(marker.capitalize() if marker else "Not reported")

        perf_text = "Not measured"
        log_file = state_dir / "daemon.log"
        if log_file.is_file():
            try:
                # Only the last 4 KB matters; never slurp a multi-MB log every 2 s.
                with log_file.open("rb") as handle:
                    handle.seek(0, os.SEEK_END)
                    handle.seek(max(0, handle.tell() - 4096))
                    tail = handle.read().decode("utf-8", errors="replace")
                for line in reversed(tail.splitlines()):
                    if "total=" in line and "Cold start complete:" in line:
                        fields = line.split("total=", 1)[1].split()
                        if fields and fields[0].endswith("s"):
                            token = fields[0]
                            try:
                                seconds = (int(token[:-2]) / 1000 if token.endswith("ms")
                                           else float(token[:-1]))
                            except ValueError:
                                continue
                            if 0 <= seconds < float("inf"):
                                perf_text = f"{seconds:.2f}s"
                                break
            except OSError:
                pass
        self._perf_chip.setText(perf_text)
        return gallery

    def _action_feedback(self, text: str) -> None:
        self._action_note = text
        self._action_status = self._supervisor.status()
        self._action_until = monotonic() + 8.
        self._pin_retry_note = False

    def _maintain_protection(self):
        maintain = getattr(self._supervisor, "maintain", None)
        if not callable(maintain) or self._app_auth_pending:
            return
        if not self._async_actions:
            maintain()
            return
        if self._maintenance is not None:
            if not self._maintenance.done():
                return
            try:
                self._maintenance.result()
            except Exception:
                import logging
                logging.getLogger(__name__).exception("Protection recovery failed")
                self._action_feedback("Could not check protection. See Activity for details.")
        # Serialize recovery with explicit actions. Never launch a process or
        # walk the worker tree on Qt's event thread.
        self._maintenance = self._lifecycle_worker.submit(maintain)

    def refresh(self) -> None:
        if self._quitting or self._operation is not None:
            return
        self._expire_app_access()
        self._change_pin_button.setVisible(self._app_lock_enabled)
        self._forgot_pin.setVisible(self._pin.configured)
        if self._pin.configured:
            self._change_pin_button.setText("Change PIN")
        self._maintain_protection()
        enrolled = self._supervisor.enrollment_present()
        status = self._supervisor.status()
        startup = self._startup_reading(status)
        if self._pin_retry_note:
            remaining = self._pin.wait_seconds() if self._pin.configured else 0
            self._pin_retry_note = bool(remaining)
            self._action_note = f"PIN retry available in {remaining}s." if remaining else ""
        elif self._action_note and (status != self._action_status or monotonic() >= self._action_until):
            self._action_note = ""
        if not enrolled:
            text, action, color = "Enrollment required", "Enroll face", "#c06a00"
            detail = "Create a local face profile before starting protection."
            pill, tone = "Enroll to start", "warn"
        else:
            text, action, color = _STATUS_COPY[status]
            detail = {
                RuntimeStatus.STOPPED: "Presence checks are off.",
                RuntimeStatus.STARTING: "Preparing the recognition engine.",
                RuntimeStatus.RUNNING: "Monitoring this Windows session.",
                RuntimeStatus.PAUSED: "Presence checks are paused until you resume.",
                RuntimeStatus.DEGRADED: "Protection stopped unexpectedly. Restart to resume checks.",
            }[status]
            note = getattr(self._supervisor, "recovery_note", None)
            if callable(note):
                detail = note() or detail
            pill, tone = _SIDE_PILL[status]
            if startup == "loading":
                text, detail = "Starting protection", "Loading the recognition engine and your face profile."
                pill, tone, color = "Starting", "info", "#0a84ff"
            elif startup in ("unconfirmed", "profile-unavailable"):
                text = "Startup not confirmed" if startup == "unconfirmed" else "Face profile unavailable"
                detail = ("The worker has not confirmed startup. Check Diagnostics."
                          if startup == "unconfirmed" else "The worker could not load an enrolled face profile.")
                pill, tone, color = "Needs attention", "warn", "#d97706"
        enrolling = getattr(self._supervisor, "enrollment_running", lambda: False)()
        if enrolling:
            detail = "Face setup is open. Protection cannot use the camera until it closes."
            if status is not RuntimeStatus.RUNNING:
                action = "Face setup open"
        elif self._action_note and status not in (RuntimeStatus.DEGRADED, RuntimeStatus.STARTING) and startup not in (
            "loading", "unconfirmed", "profile-unavailable",
        ):
            detail = self._action_note
        self._status_label.setText(text)
        self._detail_label.setText(detail)
        self._diagnostic_note.setText(self._action_note)
        self._diagnostic_note.setVisible(bool(self._action_note))
        self._primary_button.setText(action)
        self._primary_button.setEnabled(status is not RuntimeStatus.STARTING and not enrolling)
        self._tray_primary_action.setText(action)
        self._tray_primary_action.setEnabled(status is not RuntimeStatus.STARTING and not enrolling)
        self._side_pill.setText(pill)
        self._compact_status.set_tone(tone)
        self._compact_status.setAccessibleName(pill)
        self._compact_status.setToolTip(pill)
        if color != self._tray_color:
            self.setProperty("statusInk", color)
            self._tray.setIcon(make_tray_icon(color))
            self._tray_color = color
        self._enrolled = enrolled
        locked = self._controls_locked()
        lock_available = (enrolled and not locked and not enrolling and self._operation is None
                          and status in (RuntimeStatus.RUNNING, RuntimeStatus.PAUSED))
        for lock_button in (self._lock_button, self._quick.lock_now):
            lock_button.setVisible(lock_available)
            lock_button.setEnabled(lock_available)
            lock_button.setToolTip("Lock once without resuming protection." if status is RuntimeStatus.PAUSED
                                   else "Lock immediately without an idle check.")
        paused_key = self._sync_paused_shortcut(
            status is RuntimeStatus.PAUSED and enrolled and not enrolling and not locked and not self._quitting
        )
        self._shortcut_state = (getattr(self._supervisor, "shortcut_reading", lambda: None)()
                                if status is RuntimeStatus.RUNNING else paused_key)
        self._update_shortcut_note(status)
        artwork = ("starting" if status is RuntimeStatus.STARTING or startup == "loading" else
                   "running" if status is RuntimeStatus.RUNNING and startup in (None, "ready") else None)
        self._set_protection_art(artwork if enrolled and not enrolling else None)
        # Keep supervision and command guards alive in the tray. The hidden window
        # need not scan log tails, rebuild timelines or poll process memory.
        if (self.sender() is not self._refresh_timer or (self.isVisible() and not self.isMinimized())
                or self._quick.isVisible()):
            self._gallery_text = self._refresh_telemetry_chips(enrolled)
            self._refresh_lock_mode(status)
            self._refresh_pages()
        elif self._release_watch is not None:
            self._update_release_watch(self._current_camera(), status is RuntimeStatus.RUNNING)
        self._apply_lock_state(locked)
        self._refresh_pause_controls(status, locked, enrolling)
        self._camera_privacy_button.setEnabled(not (locked or enrolling))
        self._quick_button.setEnabled(not locked)
        if locked:
            self._quick.hide()
        self._quick.headline.setText(text)
        self._quick.note.setText(self._detail_label.text())
        self._quick.primary.setText(action)
        self._quick.primary.setEnabled(self._primary_button.isEnabled())
        for seconds, button in self._quick.presets.items():
            button.setChecked(self._saved_timeout == seconds)
            button.setEnabled(not locked)
        for key, value in (("activity", self._stat_camera.text()), ("protection", self._stat_timeout.text())):
            self._quick.readings[key].setText(value)
            self._quick.routes[key].setAccessibleDescription(value)
        health_note = (getattr(self._supervisor, "control_note", lambda: "")()
                       or (detail if status is RuntimeStatus.DEGRADED else ""))
        registered = LOCK_COMBOS.get(self._shortcut_state)
        if not health_note and self._shortcut_state == "unavailable":
            health_note = "Lock shortcut unavailable. Retrying in 15 seconds."
        if not health_note and registered and self._shortcut_state != f"ready:{self._preferred_key}":
            health_note = f"Lock shortcut: {registered} (alternate)"
        self._tray.setToolTip("MajestyGuard: " + ("Session locked" if locked else text)
                              + (f"\nLock: {registered}" if registered and not locked and not health_note else "")
                              + (f"\n{health_note}" if health_note and not locked else ""))
        if health_note != self._tray_health:
            self._tray_health = health_note
            if health_note and not locked and self._tray.isVisible():
                self._tray.showMessage("MajestyGuard", health_note)
        if self._quick.isVisible():
            self._quick.fit_to_anchor()
        if enrolling:
            self._reenroll_btn.setEnabled(False)
            self._startover_btn.setEnabled(False)

    def _refresh_pages(self) -> None:
        """Fill the data-driven parts of every tab (cheap: tail reads, cached integrity)."""
        state = self._state_dir()
        enrolled = self._enrolled if hasattr(self, "_enrolled") else self._supervisor.enrollment_present()
        self._stat_timeout.setText(self._format_seconds(self._saved_timeout))
        self._refresh_history(state / "audit.log")

        cam = self._current_camera()
        running = self._operation is None and self._supervisor.status() is RuntimeStatus.RUNNING
        self._update_release_watch(cam, running)
        parked = cam is not None and cam.capture_open is False and cam.status == "healthy"
        live = cam is not None and (cam.age_s < 60 or parked) and running
        self._camera_privacy_button.setVisible(bool(live and cam.status != "healthy" and cam.fault == "privacy_blocked"))
        if cam is None or not live:
            self._camera_dot.set_tone("idle")
            self._camera_headline.setText("No live camera data")
            self._camera_hint.setText("Camera status appears here while protection is running.")
            self._stat_camera.setText("Not reported" if running else "Idle")
            self._camera_meta.setText("")
            self._camera_meta.hide()
            self._camera_events.setText("")
            self._nav[_ACTIVITY_PAGE].set_badge("")
        else:
            healthy = cam.status == "healthy"
            tone = "idle" if parked else ("ok" if healthy else ("bad" if cam.status == "failed" else "warn"))
            self._camera_dot.set_tone(tone)
            self._camera_headline.setText("Camera parked" if parked else
                                          cam.headline or ("Camera is healthy" if healthy else "Camera needs attention"))
            self._camera_hint.setText("MajestyGuard isn't using the camera." if parked else
                                      cam.hint or ("Frames are arriving normally." if healthy else "Retrying automatically."))
            self._stat_camera.setText("Parked" if parked else ("Healthy" if healthy else cam.status.capitalize()))
            camera_details = []
            if cam.backend not in ("", "-"):
                camera_details.append(f"Backend: {cam.backend}")
            if cam.recoveries:
                camera_details.append(f"Recovered: {cam.recoveries}")
            if cam.next_retry_s > 0.5 and not parked:
                camera_details.append(f"Retry in {cam.next_retry_s:.0f} s")
            self._camera_meta.setText("  |  ".join(camera_details))
            self._camera_meta.setVisible(bool(camera_details))
            self._camera_events.setText("\n".join(cam.events[-2:]) if not healthy else "")
            self._nav[_ACTIVITY_PAGE].set_badge("" if healthy else "!", tone)
        self._camera_events.setVisible(bool(self._camera_events.text()))
        reading = ("unknown" if not live else "fault" if cam.status != "healthy" else
                   "parked" if parked else "open" if cam.capture_open is True else "unknown")
        self._aperture.set_reading(reading)
        self._camera_caption.setText({"parked": "Parked", "fault": "Needs attention",
                                      "open": "In use", "unknown": "Not reported"}[reading])
        if hasattr(self, "_quick"):
            self._quick.aperture.set_reading(reading)

        gallery = getattr(self, "_gallery_text", "")
        outcome = activity.read_enroll_result(state)
        self._enroll_result.setText(outcome or "")
        self._enroll_result.setVisible(outcome is not None)
        if enrolled:
            self._enroll_dot.set_tone("ok")
            self._enroll_title.setText("Face profile ready")
            self._enroll_sub.setText(f"{gallery}. Re-enroll if your look changes a lot or recognition feels off.")
            self._reenroll_btn.setText("Re-enroll face")
            self._nav[_ENROLLMENT_PAGE].set_badge("")
        else:
            self._enroll_dot.set_tone("warn")
            self._enroll_title.setText("No face profile yet")
            self._enroll_sub.setText("Create a local face profile to switch protection on.")
            self._reenroll_btn.setText("Enroll face")
            self._nav[_ENROLLMENT_PAGE].set_badge("!", "warn")
        self._refresh_diagnostics()

    def _refresh_history(self, path: Path) -> None:
        if self._quitting:
            return
        check_chain = self.current_page() == _ACTIVITY_PAGE and not self._events_view.isHidden()
        try:
            key = activity.history_key(path)
            if not key:
                self._recent_key, self._recent_events = key, []
                self._integrity_key, self._integrity = key, (True, 0, "No activity recorded yet")
        except OSError as exc:
            key = ()
            self._recent_key, self._recent_events = key, []
            self._integrity_key, self._integrity = key, (False, 0, f"Cannot read the log ({type(exc).__name__})")
        if self._history_pending is not None:
            pending_key, future = self._history_pending
            if future.done():
                self._history_pending = None
                # A new append must not starve the timeline. Show the completed
                # snapshot, but only attest integrity for the exact file version.
                if pending_key == key or (key and pending_key and all(
                    old == new or (old and new and old[0] == new[0] and old[2] < new[2])
                    for old, new in zip(pending_key, key)
                )):
                    try:
                        self._recent_events, integrity = future.result()
                    except (ValueError, OSError, RecursionError) as exc:
                        self._recent_events, integrity = [], (False, 0, f"History unreadable ({type(exc).__name__})")
                    self._recent_key = pending_key
                    if integrity is not None and key == pending_key:
                        self._integrity_key, self._integrity = key, integrity
        unlock = next((i for i in self._recent_events if i.title.startswith("Unlocked")), None)
        self._stat_last.setText(activity.ago(unlock.ts) if unlock else ("None yet" if self._recent_key == key else "Reading"))
        self._recent_list.set_items(self._recent_events[:5], "Reading history..." if self._recent_key != key
                                    else "No activity recorded yet.")
        self._filter_activity()
        if key != self._recent_key or (check_chain and key != self._integrity_key):
            if self._history_pending is None:
                self._history_pending = (key, self._history_worker.submit(activity.read_history_snapshot, path, check_chain))
            if not self._history_poll.isActive():
                self._history_poll.start()
            self._integrity_dot.set_tone("idle")
            self._integrity_title.setText("Checking stored records")
            self._integrity_meta.setText("")
            return
        self._history_poll.stop()
        ok, count, message = self._integrity
        self._integrity_dot.set_tone("ok" if ok else "bad")
        self._integrity_title.setText(("Stored records are consistent" if count else "No records to check")
                                      if ok else "History may have been altered")
        self._integrity_meta.setText(
            (f"{count} records across the local audit logs." if count else message) if ok else message
        )

    @staticmethod
    def _format_seconds(seconds: int) -> str:
        if seconds < 60:
            return f"{seconds} s"
        minutes, rest = divmod(seconds, 60)
        return f"{minutes} min" if not rest else f"{minutes} min {rest} s"

    # --------------------------------------------------------------- actions
    def _populate_pause_menu(self, menu):
        actions = {}
        for minutes in _PAUSE_REMINDERS:
            action = menu.addAction("In 1 hour" if minutes == 60 else f"In {minutes} min")
            action.triggered.connect(lambda _checked=False, value=minutes: self.pause_with_reminder(value))
            actions[minutes] = action
        return actions

    def _clear_pause_reminder(self):
        self._pause_reminder_until = None
        self._pause_reminder_due = False

    def cancel_pause_reminder(self):
        if not self._refuse_while_locked():
            self._clear_pause_reminder()
            self.refresh()

    def _refresh_pause_controls(self, status, locked, enrolling):
        if status is not RuntimeStatus.PAUSED:
            self._clear_pause_reminder()
        enabled = not (locked or enrolling)
        allow_pause = enabled and status is RuntimeStatus.RUNNING
        self._preview_motion_button.setEnabled(not locked)
        self._pause_reminder_button.setEnabled(allow_pause)
        self._pause_reminder_button.setVisible(status is not RuntimeStatus.PAUSED)
        message = ("Protection is paused until you resume." if status is RuntimeStatus.PAUSED else
                   "Get a reminder while MajestyGuard is open. Resuming is manual.")
        short = ""
        if self._pause_reminder_until is not None:
            remaining = math.ceil(self._pause_reminder_until - monotonic())
            if remaining <= 0:
                self._pause_reminder_until = None
                self._pause_reminder_due = True
                self._show_pause_notice("Protection is still paused. Resume when you're ready.")
            else:
                mins, secs = divmod(remaining, 60)
                short = f"Reminder in {mins}:{secs:02d}"
                message = f"{short}. Protection will stay paused."
        if self._pause_reminder_due:
            short = "Reminder due"
            message = "Reminder due. Protection is still paused."
        self._pause_reminder_text.setText(message)
        self._cancel_reminder_button.setVisible(bool(short))
        self._cancel_reminder_button.setEnabled(enabled and bool(short))
        if short and not locked and not enrolling and not self._action_note:
            self._detail_label.setText(message)

    def _show_pause_notice(self, message):
        if self._tray.isVisible():
            self._tray.showMessage("MajestyGuard", message)

    def _pause_notice_clicked(self):
        if self._pause_reminder_due and not self._refuse_while_locked():
            self.show_page(0)
            self.show_center()

    def pause_with_reminder(self, minutes):
        if minutes not in _PAUSE_REMINDERS or self._refuse_while_locked():
            return
        if (self._supervisor.status() is not RuntimeStatus.RUNNING
                or getattr(self._supervisor, "enrollment_running", lambda: False)()):
            return
        if not self._confirm_deactivation("Pause protection") or self._supervisor.status() is not RuntimeStatus.RUNNING:
            return

        def done(ok):
            if ok and self._supervisor.status() is RuntimeStatus.PAUSED:
                self._pause_reminder_until = monotonic() + minutes * 60
                self._pause_reminder_due = False
            self._result_note(ok, "Could not pause protection. No reminder was set.")

        self._run_lifecycle("Pausing protection...", self._supervisor.pause, done)

    def show_motion_preview(self):
        if self._refuse_while_locked():
            return
        if self._motion_preview is not None:
            self._motion_preview.raise_()
            return
        dialog = MotionPreview(self)
        self._motion_preview = dialog

        def closed(_result):
            self._motion_preview = None
            dialog.deleteLater()

        dialog.finished.connect(closed)
        dialog.open()

    def _set_protection_art(self, mode):
        self._aperture.set_protection_art(mode)
        self._quick.aperture.set_protection_art(mode)

    def _run_lifecycle(self, label, work, done, *, protection_start=False):
        self._release_paused_shortcut()
        if not self._async_actions:
            done(work())
            return
        self._operation = (self._lifecycle_worker.submit(work), done)
        self._brand.set_busy(True)
        self._quick.brand.set_busy(True)
        self._apply_lock_state(True, operation_pending=True)
        self._detail_label.setText(label)
        if protection_start:
            self._status_label.setText("Starting protection")
            self._set_protection_art("starting")
        else:
            self._set_protection_art(None)
        self._diagnostic_note.setText(label)
        self._diagnostic_note.show()
        self._quick.note.setText(label)
        for control in (self._stop_button, self._copy_diagnostics_button, self._quick_button,
                        self._lock_button, self._quick.lock_now, self._quick.primary, *self._quick.presets.values()):
            control.setEnabled(False)
        self._operation_poll.start()

    def _complete_operation(self):
        if self._operation is None:
            return
        future, done = self._operation
        if not future.done():
            return
        self._operation_poll.stop()
        self._operation = None
        self._brand.set_busy(False)
        self._quick.brand.set_busy(False)
        self._copy_diagnostics_button.setEnabled(True)
        try:
            result = future.result()
        except Exception:
            import logging
            logging.getLogger(__name__).exception("Protection operation failed")
            result = False
        done(result)

    def _result_note(self, result, failure):
        control_note = getattr(self._supervisor, "control_note", lambda: "")()
        self._action_feedback((control_note or failure) if result is False else "")
        self.refresh()

    def _protection_start_result(self, result, failure):
        issue = getattr(self._supervisor, "protection_start_issue", lambda: "")()
        self._result_note(result, issue or failure)

    def start_protection(self) -> None:
        if self._refuse_while_locked():
            return
        self.start_background_protection()

    def start_background_protection(self) -> None:
        if self._operation is not None or self._controls_locked():
            return
        self._run_lifecycle("Starting protection...", self._supervisor.start,
                            lambda ok: self._protection_start_result(ok, "Protection could not start. Check Diagnostics."),
                            protection_start=True)

    def apply_timeout_preset(self, seconds: int) -> bool:
        if self._refuse_while_locked():
            return False
        self._timeout_input.setValue(int(seconds))
        if self.save_idle_timeout():
            return True
        message = self._timeout_note.text()
        self._timeout_input.setValue(self._saved_timeout)
        self._timeout_note.setText(message)
        return False

    def save_idle_timeout(self) -> bool:
        if self._refuse_while_locked():
            return False
        seconds = self._timeout_input.value()
        if self._supervisor.set_idle_timeout(seconds):
            self._saved_timeout = seconds
            if self._supervisor.status() is RuntimeStatus.RUNNING:
                self._timeout_note.setText("Saved for the next idle check.")
            else:
                self._timeout_note.setText("Saved. Changes apply on the next start.")
            self._stat_timeout.setText(self._format_seconds(seconds))
            return True
        self._timeout_note.setText("The idle timeout could not be saved.")
        return False

    def _update_shortcut_note(self, status):
        state = getattr(self, "_shortcut_state", None)
        current = LOCK_COMBOS.get(state)
        preferred = LOCK_COMBOS[f"ready:{self._preferred_key}"]
        if self._key_save_failed:
            note = "Could not save the shortcut."
        elif current and status is RuntimeStatus.PAUSED:
            note = f"Lock once: {current}. Protection stays paused after unlock."
        elif current:
            note = (f"Active: {current}" if current == preferred else
                    f"Active: {current}. Using an alternate shortcut for this session.")
        elif state == "unavailable":
            note = "No shortcut registered. Retrying every 15 seconds."
        elif status in (RuntimeStatus.RUNNING, RuntimeStatus.STARTING):
            note = "Waiting for shortcut registration."
        else:
            note = "Available while protection is running or paused in the tray."
        self._shortcut_note.setText(note)
        if (cap := getattr(self, "_about_lock_key", None)) is not None:
            cap.setText(current or ("Not registered" if status is RuntimeStatus.RUNNING else preferred))

    def _save_shortcut(self, index):
        key = LOCK_KEYS[index]
        save = getattr(self._supervisor, "set_lock_shortcut", None)
        self._key_save_failed = self._refuse_while_locked() or not callable(save) or not save(key)
        if self._key_save_failed:
            self._shortcut_keys.button(LOCK_KEYS.index(self._preferred_key)).setChecked(True)
        else:
            self._preferred_key = key
            self._shortcut_state = None
            if self._supervisor.status() is RuntimeStatus.PAUSED:
                self.refresh()
                return
        self._update_shortcut_note(self._supervisor.status())

    def _save_background_activity(self, _index: int) -> None:
        choice = self._background_activity
        save = getattr(self._supervisor, "set_background_activity", None)
        if not self._refuse_while_locked() and callable(save) and save(choice.currentData()):
            self._media_note.setText("Saved for the next overlay lock.")
        else:
            previous = choice.blockSignals(True)
            try:
                choice.setCurrentIndex(choice.findData(load_settings(self._settings_path).background_activity))
            finally:
                choice.blockSignals(previous)
            self._media_note.setText("The playback preference could not be changed.")
        self._media_note.show()

    def _saved_destination(self):
        settings = load_settings(self._settings_path)
        return 2 if settings.guarded_overlay else int(settings.windows_signin_on_overlay)

    def _save_destination(self, index):
        previous_idx, _ = self._read_saved_lock_mode()
        save = getattr(self._supervisor, "set_guarded_overlay" if index == 2 else "set_signin_on_overlay", None)
        if (index not in (0, 1, 2) or self._refuse_while_locked() or not callable(save)
                or not (save() if index == 2 else save(index == 1))):
            saved = self._saved_destination()
            self._lock_destination.button(saved).setChecked(True)
            self._destination_note.setText("Lock destination was not changed.")
        else:
            status = self._supervisor.status()
            if status in (RuntimeStatus.RUNNING, RuntimeStatus.STARTING):
                if self._destination_before_change is None:
                    self._destination_before_change = previous_idx if previous_idx is not None else index
                self._destination_changed_while_active = (index != self._destination_before_change)
            else:
                self._destination_before_change = None
                self._destination_changed_while_active = False
            self._destination_note.setText("Saved for the next protection start.")
            self._refresh_lock_mode(status)

    def _open_enrollment(self, *, start_over=False):
        if self._refuse_while_locked():
            return
        action = "Replace face profile" if start_over else "Set up face recognition"
        if not self._confirm_pin_action(action) or self._refuse_while_locked():
            return
        # The PIN prompt runs a nested event loop. Check again on the serialized
        # worker, after any recovery that started before the prompt opened.
        def begin():
            running = self._supervisor.status() in (RuntimeStatus.RUNNING, RuntimeStatus.STARTING)
            return self._supervisor.start_enrollment(start_over=start_over, allow_pause=running)
        self._run_lifecycle(
            "Opening face setup...", begin, self._enrollment_result,
        )

    def start_reenrollment(self) -> None:
        self._open_enrollment()

    def _enrollment_result(self, ok):
        self.refresh()
        message = ("Enrollment opened in a separate window." if ok
                   else "Enrollment is already running or unavailable.")
        self._enroll_sub.setText(message)

    def start_over_enrollment(self) -> None:
        self._open_enrollment(start_over=True)

    def open_diagnostics(self) -> None:
        if self._refuse_while_locked():
            return
        try:
            directory = self._supervisor.open_log_directory()
            opened = QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))
        except OSError:
            opened = False
        self._action_feedback("" if opened else "The local log folder could not be opened.")
        self._diagnostic_note.setText(self._action_note)
        self._diagnostic_note.setVisible(not opened)
        if not opened:
            self._detail_label.setText(self._action_note)

    def show_diagnostics(self) -> None:
        self._open_destination("diagnostics")

    def open_touchpad_settings(self) -> None:
        if self._refuse_while_locked():
            return
        opened = QDesktopServices.openUrl(QUrl("ms-settings:devices-touchpad"))
        if self._touchpad_note is not None:
            self._touchpad_note.setText("Open Windows Settings > Bluetooth & devices > Touchpad.")
            self._touchpad_note.setVisible(not opened)

    def open_camera_privacy_settings(self) -> None:
        if self._refuse_while_locked() or self._camera_privacy_button.isHidden():
            return
        if not QDesktopServices.openUrl(QUrl("ms-settings:privacy-webcam")):
            self._camera_hint.setText("Open Windows Settings > Privacy & security > Camera.")

    def _start_model_check(self):
        if self._check_timer.isActive() or self._quitting or self._refuse_while_locked():
            return
        self._check_models.setEnabled(False)
        self._model_check_note.setText("Checking local files...")
        self._model_check_note.show()
        self._model_check = self._history_worker.submit(self._supervisor.check_model_files)
        self._check_timer.start()

    def _collect_model_check(self):
        if not self._model_check.done():
            return
        self._check_timer.stop()
        self._check_models.setEnabled(True)
        try:
            self._model_check_note.setText(self._model_check.result())
        except Exception:
            self._model_check_note.setText("Model check could not finish.")

    def _diagnostics_summary(self) -> str:
        self._refresh_diagnostics()
        # Share curated fields only. Do not copy paths, logs, enrollment info,
        # process names or IDs, or free-form text from the camera driver.
        status = self.status_text()
        current_mode, next_mode, _compact, _tone, _tip = self._lock_mode_snapshot(self._supervisor.status())
        return "\n".join((
            "MajestyGuard diagnostics",
            f"Version: {__version__}",
            f"Status: {status}",
            f"Lock mode (current): {current_mode}",
            f"Lock mode (next start): {next_mode}",
            *(f"{name}: {label.text()}" for name, label in self._health_values.items()),
            f"Worker RAM: {self._worker_ram.text()}",
            self._private_commit.text() or "Private commit: --",
            f"App RAM: {self._center_ram.text()}",
            f"Worker CPU: {self._worker_cpu.text()}",
            f"Last face unlock: {self._verify_time.text()}",
            f"Camera ready: {self._camera_open_time.text()}",
            f"First recognition result: {self._first_result_time.text()}",
            f"Protection startup: {self._startup_breakdown.text()}",
        ))

    def _save_summary(self):
        if self._refuse_while_locked():
            return
        name, _ = QFileDialog.getSaveFileName(self, "Save diagnostics", "MajestyGuard-summary.txt", "Text (*.txt)")
        if not name or self._quitting or self._refuse_while_locked():
            return
        data = self._diagnostics_summary().encode("utf-8")
        target = QSaveFile(name)
        saved = (name.lower().endswith(".txt") and target.open(QIODevice.OpenModeFlag.WriteOnly)
                 and target.write(data) == len(data) and target.commit())
        self._diagnostic_note.setText("Summary saved." if saved else "Could not save the summary as a text file.")
        self._diagnostic_note.show()

    def copy_diagnostics(self) -> None:
        if self._refuse_while_locked():
            return
        QApplication.clipboard().setText(self._diagnostics_summary())
        self._diagnostic_note.setText("Diagnostics summary copied.")
        self._diagnostic_note.show()

    def stop_protection(self) -> None:
        if not self._confirm_deactivation("Stop protection"):
            return
        self._run_lifecycle("Stopping protection...", self._supervisor.stop,
                            lambda ok: self._result_note(ok, "Could not stop protection."))

    def _run_primary_action(self) -> None:
        if self._app_auth_pending or self._refuse_if_protection_locked():
            return
        enrolled = self._supervisor.enrollment_present()
        status = self._supervisor.status()
        expected = _STATUS_COPY[status][1] if enrolled else "Enroll face"
        if (self._primary_button.text() != expected or status is RuntimeStatus.STARTING
                or getattr(self._supervisor, "enrollment_running", lambda: False)()):
            self.refresh()
            return
        if not enrolled:
            self._open_enrollment()
            return
        if status is not RuntimeStatus.RUNNING and self._refuse_while_locked():
            return
        if status is RuntimeStatus.RUNNING:
            if (not self._confirm_deactivation("Pause protection")
                    or self._supervisor.status() is not RuntimeStatus.RUNNING):
                return
            self._run_lifecycle("Pausing protection...", self._supervisor.pause,
                                lambda ok: self._result_note(ok, "Could not pause protection. Check Diagnostics."))
        elif status is RuntimeStatus.PAUSED:
            self._run_lifecycle("Resuming protection...", self._supervisor.resume,
                                lambda ok: self._protection_start_result(ok, "Protection could not resume. Check Diagnostics."),
                                protection_start=True)
        else:
            self.start_protection()
            return

    def _fit_work_area(self, available):
        if not available.isValid() or self.isMaximized() or self.isMinimized():
            return
        # Client geometry alone excludes the native title bar and resize frame.
        border = self.frameGeometry().size() - self.size()
        maximum = available.size() - border.expandedTo(QSize(0, 0))
        self.setMinimumSize(QSize(720, 510).boundedTo(maximum))
        self.resize(self.size().boundedTo(maximum))
        frame = self.frameGeometry()
        if not available.contains(frame):
            self.move(max(available.left(), min(frame.left(), available.right() - frame.width() + 1)),
                      max(available.top(), min(frame.top(), available.bottom() - frame.height() + 1)))

    def _adjust_to_screen(self, *_):
        if self._quitting or not self.isVisible():
            return
        screen = self.screen() or QApplication.primaryScreen()
        if screen is not None:
            self._fit_work_area(screen.availableGeometry())

    def showEvent(self, event):
        super().showEvent(event)
        handle = self.windowHandle()
        if handle is not None and getattr(self, "_fit_handle", None) is not handle:
            self._fit_handle = handle
            handle.screenChanged.connect(self._adjust_to_screen)

    def show_center(self) -> None:
        if self._quitting or self._app_auth_pending or self._operation is not None or self._controls_locked():
            return
        self._quick.hide()
        self.refresh()
        if self._controls_locked():
            return
        if self.isMinimized():
            self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        screen = self.screen() or QApplication.primaryScreen()
        if screen is not None:
            self._fit_work_area(screen.availableGeometry())
        self.show()
        self._adjust_to_screen()
        self.raise_()
        self.activateWindow()

    def show_tray(self) -> None:
        from app.activation import listen

        listen(self)
        self._tray.show()

    def quit_application(self) -> None:
        if self._app_auth_pending or self._refuse_if_protection_locked():
            return
        if getattr(self._supervisor, "enrollment_running", lambda: False)():
            self._action_feedback("Close face setup before quitting MajestyGuard.")
            self.refresh()
            self.show_center()
            return
        if self._confirm_deactivation("Quit MajestyGuard"):
            if self._maintenance is not None:
                self._maintenance.cancel()
                self._maintenance = None
            work = getattr(self._supervisor, "quit_protection", self._supervisor.stop)
            self._run_lifecycle("Closing MajestyGuard...", work, self._finish_quit)

    def _finish_quit(self, stopped):
        if stopped is False:
            self._action_feedback(getattr(self._supervisor, "control_note", lambda: "")()
                                  or "Could not stop protection. MajestyGuard is still open.")
            self.refresh()
            return
        self._end_session()
        QApplication.instance().quit()

    def _end_session(self):
        if self._quitting:
            return
        self._quitting = True
        for timer in (self._refresh_timer, self._history_poll, self._operation_poll, self._access_timer,
                      self._check_timer):
            timer.stop()
        self._release_paused_shortcut()
        if hasattr(self, "_open_notifier"):
            self._open_notifier.setEnabled(False)
            self._open_notifier.event_handle.Close()
            del self._open_notifier
        app = QApplication.instance()
        app.removeEventFilter(self)
        for signal in (app.screenAdded, app.screenRemoved):
            try:
                signal.disconnect(self._fill_displays)
            except (TypeError, RuntimeError):
                pass
        self._tray.hide()
        self._history_worker.shutdown(wait=False, cancel_futures=True)
        self._lifecycle_worker.shutdown(wait=False, cancel_futures=True)

    def closeEvent(self, event) -> None:  # type: ignore[override]
        if self._quitting or QApplication.instance().isSavingSession():
            self._end_session()
            event.accept()
            return
        if self._tray.isVisible() and QSystemTrayIcon.isSystemTrayAvailable():
            event.ignore()
            self.hide()
        else:
            event.ignore()
            self.showMinimized()

    def _handle_tray_activation(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            if reason == QSystemTrayIcon.ActivationReason.DoubleClick and self._quick.isVisible():
                return
            anchor = self._tray.geometry()
            self._present_quick(anchor if anchor.isValid() else QRect(QCursor.pos(), QSize(1, 1)))

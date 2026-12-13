"""Hands-free enrollment window: one camera circle inside a coverage ring.

The ring has a faint arc for every head direction. An arc fills (blue -> green)
as real, distinct views in that direction are collected; a small dot glides to
the direction the user should turn toward next. There is no capture button.
The window is a thin view: all decisions come from ``Feedback`` objects made
by ``enrollment_coverage.CoverageCollector``.

Thread model: the camera worker emits ``preview_signal`` / ``feedback_signal`` /
``result_signal`` from its own thread; Qt queues them onto the GUI thread.
"""
from __future__ import annotations

import logging
import math
import os
import time
from typing import Optional

from PyQt6.QtCore import QPointF, QRectF, QSettings, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QImage, QPainter, QPainterPath, QPen, QRadialGradient
from PyQt6.QtWidgets import QApplication, QPushButton, QStackedWidget, QVBoxLayout, QLabel, QWidget

log = logging.getLogger("MajestyGuard.UI")

try:
    from ui.brand import BrandTrace, brand_icon
except ModuleNotFoundError:  # Direct source launch through the ui directory.
    from brand import BrandTrace, brand_icon

try:
    from fonts import ui_font as _ui_font
except Exception:  # pragma: no cover
    _ui_font = None

_COVERAGE_LOAD_ERROR: Optional[str] = None
try:
    from enrollment_coverage import SECTOR_ANGLE
except Exception as exc:  # pragma: no cover
    SECTOR_ANGLE = {}
    _COVERAGE_LOAD_ERROR = str(exc) or exc.__class__.__name__
    log.error("Failed to load enrollment coverage geometry (SECTOR_ANGLE): %s", _COVERAGE_LOAD_ERROR)

CUE_TEXT = {
    "center": "Look straight at the camera",
    "left": "Slowly turn your head to the left",
    "right": "Slowly turn your head to the right",
    "up": "Lift your chin a little",
    "down": "Lower your chin a little",
    "up_left": "Look up and a little to the left",
    "up_right": "Look up and a little to the right",
    "down_left": "Look down and a little to the left",
    "down_right": "Look down and a little to the right",
    "tilt_left": "Tilt your head gently to the left",
    "tilt_right": "Tilt your head gently to the right",
    "closer": "Move a little closer",
    "back": "Lean back a little",
    "": "Keep moving slowly",
}

REASON_TEXT = {
    "no_face": "Move into the camera frame",
    "multiple_faces": "Only one person can enroll at a time",
    "quality": "Use even light and hold still",
    "detection": "Face the camera",
    "liveness": "Keep your face uncovered and facing the screen",
    "move_closer": "Move a little closer",
    "move_back": "Move back a little",
    "center": "Center your face in the circle",
    "pose": "Keep both eyes and your mouth in view",
    "shift_left": "Move a little to your left",
    "shift_right": "Move a little to your right",
    "shift_down": "Move a little lower",
    "shift_up": "Sit a little higher",
    "identity_mismatch": "Please keep to one person",
    "hold_still": "Hold still for a moment",
    "identity_unstable": "Hold still, starting again",
    "no_embedding": "Hold still while the camera focuses",
    "settling": "Pause briefly at this angle",
    "bucket_full": "This angle is covered. Follow the next direction.",
    "too_similar": "Try a slightly different angle",
    "duplicate_embedding": "This view is already covered",
    "duplicate_frame": "Waiting for a fresh camera frame",
    "no_bucket": "Come back towards the centre, then turn slowly",
    "too_dark": "Put a light in front of you, not behind you",
    "too_bright": "Move away from direct light",
    "blur": "Pause briefly so the camera can focus",
    "chin_level": "Keep your chin level as you turn",
    "face_forward": "Face forward as you move your chin",
}

_RECOVER_VIEW = {
    "shift_left", "shift_right", "shift_up", "shift_down", "move_back", "move_closer",
    "center", "pose", "multiple_faces", "no_face", "too_dark", "too_bright", "blur",
    "identity_mismatch", "duplicate_frame",
}

_BLUE = QColor(127, 178, 255)
_GREEN = QColor(95, 211, 154)


def _mix(a: QColor, b: QColor, t: float) -> QColor:
    t = max(0.0, min(1.0, t))
    return QColor(
        int(a.red() + (b.red() - a.red()) * t),
        int(a.green() + (b.green() - a.green()) * t),
        int(a.blue() + (b.blue() - a.blue()) * t),
    )


def _font(size: float, weight: int = 400):
    if _ui_font is not None:
        return _ui_font(size, QFont.Weight(weight))

    f = QFont("Segoe UI", int(size))
    f.setWeight(QFont.Weight(weight))
    return f


def reduced_motion() -> bool:
    return any(os.environ.get(key) == "1" for key in ("MG_UI_REDUCE_MOTION", "MG_REDUCED_MOTION"))


class CoverageRing(QWidget):
    """Camera circle + coverage arcs + guidance dot."""

    SPAN = 34.0  # degrees per arc

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setMinimumSize(220, 220)
        self._preview: Optional[QImage] = None
        self._face_box = None
        self._accepted = False
        self._fill: dict = {}
        self._progress = self._shown_progress = 0.0
        self._calibration = 0.0
        self._state = "calibrating"
        self._target: Optional[str] = None
        self._dot_angle: Optional[float] = None
        self._dot_goal: Optional[float] = None
        self._dot_layer: Optional[float] = None
        self._flash = 0.0
        self._pulse = 0.0
        self._last_tick = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)

    # ---- state in -----------------------------------------------------------

    def set_preview(self, image: Optional[QImage]) -> None:
        self._preview = image
        self.update()

    def set_feedback(self, fb) -> None:
        self._face_box = getattr(fb, "face_box", None)
        self._accepted = fb.accepted
        self._state = fb.state
        self._fill = dict(getattr(fb, "fill", {}) or {})
        self._progress = float(fb.progress)
        self._shown_progress = min(self._shown_progress, self._progress)
        self._calibration = float(getattr(fb, "calibration", 0.0))
        target = None if getattr(fb, "reason", "") in _RECOVER_VIEW else getattr(fb, "target", None)
        self._target = target
        goal = None
        if target in SECTOR_ANGLE and SECTOR_ANGLE[target][1] != 2:
            goal = SECTOR_ANGLE[target][0]
        self._dot_goal = goal
        if goal is not None and self._dot_angle is None:
            self._dot_angle = goal
            self._dot_layer = float(SECTOR_ANGLE[target][1])
        elif goal is None:
            self._dot_angle = self._dot_layer = None
        if fb.accepted and not reduced_motion():
            self._flash = 1.0
        self._sync_motion()
        self.update()

    def _sync_motion(self) -> None:
        if reduced_motion() or self.window().property("ccReduceMotion") or self._state != "collecting":
            self._dot_angle = self._dot_goal
            if self._dot_goal is not None:
                self._dot_layer = float(SECTOR_ANGLE[self._target][1])
            self._flash = 0.0
            self._shown_progress = self._progress
            self._timer.stop()
        elif self.isVisible() and not self._timer.isActive():
            self._last_tick = time.monotonic()
            self._timer.start()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync_motion()

    def hideEvent(self, event) -> None:
        self._timer.stop()
        super().hideEvent(event)

    # ---- animation ------------------------------------------------------------

    def _tick(self) -> None:
        now = time.monotonic()
        dt = max(0.0, now - self._last_tick)
        self._last_tick = now
        self._pulse = (self._pulse + 2.1 * dt) % math.tau
        self._flash = max(0.0, self._flash - 3.6 * dt)
        self._shown_progress += (self._progress - self._shown_progress) * -math.expm1(-15 * dt)
        if self._dot_goal is not None and self._dot_angle is not None:
            delta = (self._dot_goal - self._dot_angle + 180.0) % 360.0 - 180.0
            blend = -math.expm1(-9.4 * dt)
            self._dot_angle += delta * blend
            layer = SECTOR_ANGLE[self._target][1]
            self._dot_layer += (layer - self._dot_layer) * blend
        self.update()

    # ---- paint ----------------------------------------------------------------

    def paintEvent(self, _event) -> None:  # type: ignore[override]
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        w, h = self.width(), self.height()
        cx, cy = w / 2.0, h / 2.0
        r = min(w, h) / 2.0 - 10.0
        cam_r = r * 0.68

        self._paint_camera(p, cx, cy, cam_r)
        self._paint_center_ring(p, cx, cy, cam_r)
        self._paint_arcs(p, cx, cy, r)
        self._paint_progress(p, cx, cy, r)
        self._paint_dot(p, cx, cy, r)
        p.end()

    def _paint_camera(self, p: QPainter, cx: float, cy: float, cam_r: float) -> None:
        path = QPainterPath()
        path.addEllipse(QPointF(cx, cy), cam_r, cam_r)
        p.save()
        p.setClipPath(path)
        p.fillRect(QRectF(cx - cam_r, cy - cam_r, cam_r * 2, cam_r * 2), QColor(16, 20, 28))
        img = self._preview
        if img is not None and not img.isNull():
            scale = max(cam_r * 2 / img.width(), cam_r * 2 / img.height())
            dw, dh = img.width() * scale, img.height() * scale
            x, y = cx - dw / 2, cy - dh / 2
            p.drawImage(QRectF(x, y, dw, dh), img)
            if self._face_box is not None:
                x1, y1, x2, y2 = self._face_box
                box = QRectF(x + x1 * dw, y + y1 * dh, (x2 - x1) * dw, (y2 - y1) * dh)
                self._paint_corners(p, box, _GREEN if self._accepted else QColor("#E4EEF7"))
            else:
                guide = QRectF(cx-.52*cam_r, cy-.66*cam_r, 1.04*cam_r, 1.32*cam_r)
                self._paint_corners(p, guide, QColor("#E4EEF7"))
        elif self._state in ("calibrating", "collecting"):
            p.translate(cx, cy)
            p.scale(cam_r/100, cam_r/100)
            glow = QRadialGradient(QPointF(0, -12), 110)
            glow.setColorAt(0, QColor("#203D44"))
            glow.setColorAt(1, QColor("#10171F"))
            p.fillRect(QRectF(-100, -100, 200, 200), glow)
            p.setPen(QPen(QColor(131, 222, 210, 45), .8))
            for offset in range(-80, 81, 20):
                p.drawLine(offset, -100, offset, 100)
                p.drawLine(-100, offset, 100, offset)
            head = QPainterPath()
            head.moveTo(0, -52)
            head.cubicTo(64, -52, 32, 43, 0, 43)
            head.cubicTo(-32, 43, -64, -52, 0, -52)
            p.setBrush(QColor(98, 218, 201, 24))
            p.setPen(QPen(QColor(156, 237, 217, 190), 1.25))
            p.drawPath(head)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawArc(QRectF(-75, 52, 150, 90), 16*12, 16*156)
            self._paint_corners(p, QRectF(-49, -62, 98, 116), QColor("#91E5D1"))
        p.restore()

    @staticmethod
    def _paint_corners(p, box, color):
        side = min(15., box.width() * .2, box.height() * .2)
        for corner, dx, dy in ((box.topLeft(), 1, 1), (box.topRight(), -1, 1),
                               (box.bottomLeft(), 1, -1), (box.bottomRight(), -1, -1)):
            path = QPainterPath(corner + QPointF(dx*side, 0))
            path.quadTo(corner, corner + QPointF(0, dy*side))
            for ink, width in ((QColor(10, 27, 30, 110), 3.5), (color, 1.8)):
                p.setPen(QPen(ink, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawPath(path)

    def _paint_center_ring(self, p: QPainter, cx: float, cy: float, cam_r: float) -> None:
        frac = float(self._fill.get("center", 0.0))
        color = _mix(_BLUE, _GREEN, frac)
        color.setAlphaF(0.55 + 0.45 * frac)
        pen = QPen(color, 3.0)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        extra = self._flash * 4.0
        p.drawEllipse(QPointF(cx, cy), cam_r + 3 + extra, cam_r + 3 + extra)
        if self._target == "center" and self._timer.isActive():
            glow = QColor(_BLUE)
            glow.setAlphaF(0.25 + 0.2 * math.sin(self._pulse))
            p.setPen(QPen(glow, 6.0))
            p.drawEllipse(QPointF(cx, cy), cam_r + 10, cam_r + 10)

    def _arc_radius(self, r: float, layer: float) -> float:
        return r * (0.80 + 0.10 * layer)

    def _paint_arcs(self, p: QPainter, cx: float, cy: float, r: float) -> None:
        if not SECTOR_ANGLE:
            p.setPen(QColor(255, 160, 140))
            p.setFont(_font(11, 500))
            p.drawText(
                QRectF(cx - r * 0.7, cy - 20.0, r * 1.4, 40.0),
                int(Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap),
                "Coverage map unavailable",
            )
            return
        done = self._state == "complete"
        for bucket, (angle, layer) in SECTOR_ANGLE.items():
            if layer == 2:
                continue
            rad = self._arc_radius(r, layer)
            rect = QRectF(cx - rad, cy - rad, rad * 2, rad * 2)
            start = angle - self.SPAN / 2.0
            track = QColor(110, 198, 253, 125) if bucket == self._target else QColor(172, 208, 214, 48)
            p.setPen(QPen(track, 5.0 if layer == 0 else 7.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawArc(rect, int(start * 16), int(self.SPAN * 16))
            frac = 1.0 if done else float(self._fill.get(bucket, 0.0))
            if frac > 0.0:
                col = _mix(_BLUE, _GREEN, frac)
                p.setPen(QPen(col, 5.0 if layer == 0 else 7.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawArc(rect, int(start * 16), int(self.SPAN * frac * 16))

    def _paint_progress(self, p: QPainter, cx: float, cy: float, r: float) -> None:
        rad = r * 0.985
        rect = QRectF(cx - rad, cy - rad, rad * 2, rad * 2)
        value = self._calibration if self._state == "calibrating" else self._shown_progress
        p.setPen(QPen(QColor(255, 255, 255, 22), 2.0))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(rect)
        if value > 0.0:
            col = _mix(QColor(190, 205, 230), _GREEN, value if self._state != "calibrating" else 0.0)
            p.setPen(QPen(col, 2.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawArc(rect, 90 * 16, int(-value * 360.0 * 16))

    def _paint_dot(self, p: QPainter, cx: float, cy: float, r: float) -> None:
        if self._state != "collecting" or self._dot_angle is None or self._dot_goal is None:
            return
        rad = self._arc_radius(r, self._dot_layer)
        a = math.radians(self._dot_angle)
        x, y = cx + rad * math.cos(a), cy - rad * math.sin(a)
        halo = QColor(110, 223, 215, int(48 + 28 * math.sin(self._pulse)))
        p.save()
        p.translate(x, y)
        p.rotate(-self._dot_angle)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(halo)
        p.drawEllipse(QPointF(), 16., 16.)
        p.setBrush(QColor("#9CF6DF"))
        p.drawEllipse(QPointF(), 10., 10.)
        p.setPen(QPen(QColor("#102629"), 2.1, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(-2, -4, 2, 0)
        p.drawLine(2, 0, -2, 4)
        p.restore()


class CoverageEnrollmentWindow(QWidget):
    cancel_requested = pyqtSignal()
    save_requested = pyqtSignal()
    check_signal = pyqtSignal(str, int)
    review_signal = pyqtSignal(str, float)
    preview_signal = pyqtSignal(object)
    feedback_signal = pyqtSignal(object)
    result_signal = pyqtSignal(bool, str)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("MajestyGuard enrollment")
        self.setWindowIcon(brand_icon())
        local = os.environ.get("LOCALAPPDATA")
        if local:
            preferences = QSettings(os.path.join(local, "MajestyGuard", "appearance.ini"),
                                    QSettings.Format.IniFormat)
            self.setProperty("ccReduceMotion", preferences.value("reduceMotion", False, type=bool))
        self.setMinimumWidth(320)
        self.setStyleSheet("background:#0E1116;")
        self.finished = False
        self._saving = False
        self._cancelling = False
        self._capture_closed = False
        self._review_timer = QTimer(self, interval=250)
        self._review_timer.timeout.connect(self._refresh_review)
        self._review_deadline = None
        self.coverage_load_error = _COVERAGE_LOAD_ERROR
        self.last_feedback = None

        self.ring = CoverageRing(self)
        self._visuals = QStackedWidget(self)
        self._visuals.addWidget(self.ring)
        prep = QWidget(self._visuals)
        prep_box = QVBoxLayout(prep)
        prep_box.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._load_mark = BrandTrace(prep, size=150)
        prep_box.addWidget(self._load_mark)
        self._visuals.addWidget(prep)
        self.title = QLabel("Look straight at the camera", self)
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title.setWordWrap(True)
        self.title.setFont(_font(17, 500))
        self.title.setStyleSheet("color:#F3F6FB;background:transparent;")
        self.hint = QLabel("", self)
        self.hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.hint.setWordWrap(True)
        self.hint.setFont(_font(11, 400))
        self.hint.setStyleSheet("color:#9AA6B8;background:transparent;")
        self.percent = QLabel("0%", self)
        self.percent.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.percent.setFont(_font(11, 500))
        self.percent.setStyleSheet("color:#9CE6D6;font-weight:600;background:transparent;")
        self.cancel_button = QPushButton("Cancel", self)
        self.cancel_button.setFont(_font(11, 500))
        self.cancel_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_button.setStyleSheet(
            "QPushButton{color:#C8D1E0;background:rgba(255,255,255,0.07);border:1px solid rgba(255,255,255,0.14);"
            "border-radius:16px;padding:8px 26px;}"
            "QPushButton:hover{background:rgba(255,255,255,0.12);}"
            "QPushButton:pressed{background:rgba(255,255,255,0.18);}"
            "QPushButton:disabled{color:#7F8CA0;background:rgba(255,255,255,0.03);border:1px solid rgba(255,255,255,0.08);}"
        )
        self.cancel_button.clicked.connect(self._on_cancel)
        self.save_button = QPushButton("Use this profile", self)
        self.save_button.setStyleSheet("QPushButton{background:#C8EDDE;color:#122A20;border:0;"
                                      "border-radius:6px;padding:10px 24px;font-weight:600;}")
        self.save_button.clicked.connect(self._approve)
        self.save_button.hide()
        self.phase = QLabel("01   /   BASELINE", self)
        self.phase.setStyleSheet("color:#A3D8C5;font-weight:600;")
        self.phase.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.evidence = QLabel("", self)
        self.evidence.setWordWrap(True)
        self.evidence.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.evidence.setStyleSheet("color:#C9D3D9;")

        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 20, 24, 20)
        lay.setSpacing(10)
        lay.addWidget(self.phase)
        lay.addWidget(self._visuals, 1)
        lay.addWidget(self.title)
        lay.addWidget(self.hint)
        lay.addWidget(self.percent)
        lay.addWidget(self.evidence)
        lay.addSpacing(6)
        lay.addWidget(self.save_button, 0, Qt.AlignmentFlag.AlignHCenter)
        lay.addWidget(self.cancel_button, 0, Qt.AlignmentFlag.AlignHCenter)
        screen = QApplication.primaryScreen()
        if screen is not None:
            area = screen.availableGeometry()
            self.resize(min(520, area.width() - 32), min(680, area.height() - 56))

        self.preview_signal.connect(self.set_preview)
        self.feedback_signal.connect(self.apply_feedback)
        self.result_signal.connect(self.show_result)
        self.check_signal.connect(self._show_check)
        self.review_signal.connect(self._show_review)

        if self.coverage_load_error is not None or not SECTOR_ANGLE:
            detail = self.coverage_load_error or "coverage sector geometry is empty"
            self.show_result(False, f"Enrollment cannot start: coverage geometry failed to load ({detail}).")
            self.title.setText("Enrollment unavailable")

    # ---- slots ----------------------------------------------------------------

    def set_loading(self, loading: bool) -> None:
        self._load_mark.set_busy(loading)
        self._visuals.setCurrentIndex(int(loading))
        if loading:
            self.percent.clear()

    def set_preview(self, image) -> None:
        if not self.finished and not self._capture_closed:
            if self._visuals.currentIndex() != 0:
                self.set_loading(False)
            self.ring.set_preview(image)

    def apply_feedback(self, fb) -> None:
        if self.finished or self._capture_closed:
            return
        if self._visuals.currentIndex() != 0:
            self.set_loading(False)
        self.last_feedback = fb
        self.ring.set_feedback(fb)
        self.percent.setText(f"{int(fb.progress * 100)}%" if fb.state != "calibrating" else "")
        if fb.state == "calibrating":
            self.phase.setText("01   /   BASELINE")
            self.title.setText("Look straight at the camera")
            self.hint.setText(REASON_TEXT.get(fb.reason, "Hold still for a moment"))
            self.evidence.setText("Face located" if fb.face_box else "")
        elif fb.state == "collecting":
            self.phase.setText("02   /   VIEW COVERAGE")
            fills = list(fb.fill.values())
            evidence = (f"{fb.total} accepted views   |   {sum(v >= 1 for v in fills)} of "
                        f"{len(fills)} angles covered") if fills else ""
            if 0 < fb.target_goal and fb.target_count < fb.target_goal:
                evidence = f"{fb.target_count} of {fb.target_goal} views at this angle   |   {fb.total} accepted total"
            self.evidence.setText(evidence)
            self.title.setText(CUE_TEXT.get(fb.cue, CUE_TEXT[""]))
            self.hint.setText(REASON_TEXT.get(fb.target_hint or fb.reason, ""))
        elif fb.state == "complete":
            self.title.setText("Checking your scan")
            self.hint.setText("")
        if fb.state in ("calibrating", "collecting") and fb.reason in _RECOVER_VIEW:
            self.title.setText(REASON_TEXT[fb.reason])
            self.hint.setText("Your completed views are kept." if fb.total else
                              "Capture starts automatically when the view is clear.")

    def _end_capture(self):
        self._review_timer.stop()
        self._capture_closed = True
        self.last_feedback = None
        self.ring.set_preview(None)
        self._load_mark.set_busy(False)
        self._visuals.hide()

    def _show_check(self, reason, count=0):
        if self.finished or self._cancelling or self._saving or self._review_deadline is not None:
            return
        if not self._capture_closed:
            self._end_capture()
            self.phase.setText("03   /   FRESH VIEW CHECK")
            self.set_loading(True)
            self._visuals.show()
            self.title.setText("Check your everyday view")
            self.evidence.setText("These views are not added to your profile.")
        guidance = {
            "": "Look at the screen as you normally would.",
            "center": "Face the camera straight on",
            "camera_wait": "Waiting for the camera to reconnect",
        }
        self.hint.setText(guidance.get(reason, REASON_TEXT.get(reason, "Hold still for a moment")))
        self.percent.setText(f"{count} of 5 clear views")

    def _show_review(self, message, deadline=None):
        if self.finished or self._cancelling or self._saving:
            return
        self._end_capture()
        self.percent.clear()
        self.phase.setText("04   /   PROFILE REVIEW")
        self.title.setText("Keep this scan?")
        self.hint.setText(message)
        self._review_deadline = deadline
        self._review_timer.start()
        self._refresh_review()
        self.save_button.show()
        self.cancel_button.setText("Discard scan")

    def _refresh_review(self):
        if self._review_deadline is None:
            self._review_timer.stop()
            self.evidence.setText("Camera off. Nothing has been replaced.")
            return
        remaining = math.ceil(self._review_deadline - time.monotonic())
        if remaining <= 0:
            self._review_timer.stop()
            self.save_button.setEnabled(False)
            self.evidence.setText("Review expired. Nothing was replaced.")
        else:
            self.evidence.setText(f"Camera off. Discarding unsaved scan in {remaining}s.")

    def _approve(self):
        if self._cancelling or self.finished or self.save_button.isHidden():
            return
        self._refresh_review()
        if not self.save_button.isEnabled():
            return
        self._review_timer.stop()
        self.evidence.clear()
        self.save_button.hide()
        self.cancel_button.setEnabled(False)
        self._saving = True
        self.hint.setText("Saving your encrypted profile...")
        self.save_requested.emit()

    def show_result(self, ok: bool, message: str) -> None:
        self.finished = True
        self._saving = False
        self._cancelling = False
        self._end_capture()
        self.set_loading(False)
        self.phase.setText("PROFILE SAVED" if ok else "SETUP CLOSED")
        self.evidence.clear()
        self.save_button.hide()
        self.title.setText("Face enrolled" if ok else "Enrollment not saved")
        self.hint.setText(message)
        self.percent.setText("100%" if ok else "")
        self.cancel_button.setText("Close")
        self.cancel_button.setEnabled(True)
        self.cancel_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ring.set_feedback(_ResultFeedback(ok))

    def _on_cancel(self) -> None:
        if self._saving:
            return
        if self.finished:
            self.close()
            return
        if self._cancelling:
            return
        self._cancelling = True
        self._end_capture()
        self.save_button.hide()
        self.evidence.clear()
        self.cancel_button.setEnabled(False)
        self.cancel_button.setText("Canceling...")
        self.cancel_button.setCursor(Qt.CursorShape.ArrowCursor)
        self.hint.setText("Stopping enrollment...")
        self.cancel_requested.emit()

    def keyPressEvent(self, event) -> None:  # type: ignore[override]
        if event.key() == Qt.Key.Key_Escape:
            self._on_cancel()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event) -> None:  # type: ignore[override]
        if self._saving:
            event.ignore()
            return
        if not self.finished and not self._cancelling:
            self._cancelling = True
            self._end_capture()
            self.cancel_requested.emit()
        super().closeEvent(event)


class _ResultFeedback:
    def __init__(self, ok: bool) -> None:
        self.state = "complete" if ok else "cancelled"
        self.fill = {}
        self.progress = 1.0 if ok else 0.0
        self.calibration = 1.0
        self.target = None
        self.accepted = False

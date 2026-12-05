"""Keyboard rehearsal. No camera, IPC, credentials, hooks, or Windows lock calls."""
from PyQt6.QtCore import QEasingCurve, QEvent, QRectF, Qt, QTimer, QVariantAnimation
from PyQt6.QtGui import QColor, QPainter, QPen
from PyQt6.QtWidgets import QComboBox, QDialog, QHBoxLayout, QLabel, QProgressBar, QPushButton, QVBoxLayout

from app.cc_theme import reduced_motion, theme_for
from app.cc_widgets import StatusOrb
from ui.tab_confirm import ACTION_LOCK, TabConfirmGate


class _ResultDial(StatusOrb):
    """One settling outline on a result, no animation loop while idle."""

    def __init__(self, parent):
        super().__init__(56, parent)
        self.reveal = QVariantAnimation(self)
        self.reveal.setStartValue(0.0)
        self.reveal.setEndValue(1.0)
        self.reveal.setDuration(240)
        self.reveal.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.reveal.valueChanged.connect(lambda _: self.update())
        self.reveal.finished.connect(self.update)

    def present(self, symbol):
        self.reveal.stop()
        self.set_state_visual(theme_for(self).accent, animated=False, symbol=symbol)
        if self.isVisible() and not reduced_motion(self):
            self.reveal.start()
        self.update()

    def hideEvent(self, event):
        self.reveal.stop()
        super().hideEvent(event)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.reveal.state() != QVariantAnimation.State.Running:
            return
        phase = float(self.reveal.currentValue())
        color = QColor(theme_for(self).accent)
        color.setAlphaF(.7 * (1 - phase))
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(color, 1.4))
        inset = 5 - 3 * phase
        painter.drawEllipse(QRectF(self.rect()).adjusted(inset, inset, -inset, -inset))


class RecoveryPractice(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Practice lock recovery")
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.setObjectName("aboutDialog")
        if parent is not None:
            for prop in ("ccTheme", "ccReduceMotion"):
                self.setProperty(prop, parent.window().property(prop))
        self.setMinimumWidth(360)
        self.resize(440, 330)
        self.gate = TabConfirmGate()
        self.expiry = QTimer(self, singleShot=True)
        self.expiry.setTimerType(Qt.TimerType.PreciseTimer)
        self.expiry.timeout.connect(self._expire)
        self.ticks = QTimer(self, interval=40)
        self.ticks.timeout.connect(self._tick)
        box = QVBoxLayout(self)
        box.setContentsMargins(22, 18, 22, 18)
        caption = QLabel("PRACTICE  /  NO LIVE PROTECTION CHANGES", self)
        caption.setObjectName("eyebrow")
        box.addWidget(caption)
        row = QHBoxLayout()
        self.dial = _ResultDial(self)
        row.addWidget(self.dial)
        self.heading = QLabel(self)
        self.heading.setObjectName("journalTitle")
        self.heading.setWordWrap(True)
        row.addWidget(self.heading, 1)
        box.addLayout(row)
        self.scenario = QComboBox(self)
        self.scenario.setAccessibleName("Simulated camera outcome")
        for label, key in (("Camera unavailable", "offline"), ("Owner recognized", "match"),
                           ("Face not recognized", "unknown")):
            self.scenario.addItem(label, key)
        box.addWidget(self.scenario)
        self.note = QLabel(self)
        self.note.setWordWrap(True)
        box.addWidget(self.note)
        self.track = QProgressBar(self)
        self.track.setObjectName("confirmationTrack")
        self.track.setAccessibleName("Time left to confirm Windows fallback")
        self.track.setRange(0, 1000)
        self.track.setTextVisible(False)
        self.track.setFixedHeight(4)
        policy = self.track.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.track.setSizePolicy(policy)
        box.addWidget(self.track)
        self.pad = QPushButton("Verify face (Space)", self)
        self.pad.setObjectName("primary")
        self.pad.setAutoDefault(False)
        self.pad.clicked.connect(self.retry)
        self.pad.setAccessibleDescription("Space retries the camera. Two Tab presses simulate Windows fallback. Escape closes practice.")
        self.pad.installEventFilter(self)
        box.addWidget(self.pad)
        row = QHBoxLayout()
        for text, action in (("Windows fallback (Tab)", self.fallback), ("Done", self.accept)):
            button = QPushButton(text, self)
            button.setAutoDefault(False)
            button.clicked.connect(action)
            row.addWidget(button)
        box.addLayout(row)
        self.scenario.currentIndexChanged.connect(self._reset)
        self._reset()
        self.pad.setFocus()

    def _stop_countdown(self):
        self.expiry.stop()
        self.ticks.stop()
        self.gate.reset()
        self.track.hide()

    def _show_state(self, title, detail, symbol):
        self.heading.setText(title)
        self.note.setText(detail)
        self.dial.present(symbol)

    def _reset(self, *_):
        self._stop_countdown()
        self._show_state("Overlay locked", "Try Space to verify, or Tab twice for Windows fallback.", "paused")

    def _tick(self):
        self.track.setValue(round(self.gate.remaining_fraction * 1000))

    def hideEvent(self, event):
        self._reset()
        super().hideEvent(event)

    def eventFilter(self, obj, event):
        if (obj is self.pad and event.type() in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease)
                and event.modifiers() == Qt.KeyboardModifier.NoModifier
                and event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Tab)):
            if event.type() == QEvent.Type.KeyPress and not event.isAutoRepeat():
                (self.retry if event.key() == Qt.Key.Key_Space else self.fallback)()
            return True
        return super().eventFilter(obj, event)

    def retry(self):
        self._stop_countdown()
        outcome = self.scenario.currentData()
        if outcome == "match":
            self._show_state("Owner verified", "Practice complete. The real overlay would release the desktop.", "running")
        elif outcome == "unknown":
            self._show_state("Still locked", "Simulated: face not recognized. The desktop stays covered.", "paused")
        else:
            self._show_state("Camera unavailable", "Simulated: camera unavailable. Try Tab twice to practice recovery.", "degraded")

    def fallback(self):
        if self.gate.press(confirmation_required=True) == ACTION_LOCK:
            self._stop_countdown()
            self._show_state("Windows fallback", "Practice complete. The real overlay would now ask Windows to lock.", "running")
        else:
            self._show_state("Confirm fallback", f"Press Tab again within {self.gate.window_s:g} seconds.", "paused")
            if not reduced_motion(self):
                self._tick()
                self.track.show()
                self.ticks.start()
            self.expiry.start(int(self.gate.window_s * 1000))

    def _expire(self):
        self._stop_countdown()
        self._show_state("Still locked", "Confirmation expired. Nothing happened. Try Tab again.", "paused")

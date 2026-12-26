"""An action-scoped PIN editor hosted by the desk or its quick panel."""
from __future__ import annotations

from PyQt6.QtCore import QEvent, QEventLoop, QPointF, QRectF, QRegularExpression, Qt, QTimer, QVariantAnimation
from PyQt6.QtGui import QColor, QLinearGradient, QPainter, QPen, QRegularExpressionValidator
from PyQt6.QtWidgets import (
    QGraphicsOpacityEffect, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget,
)

from app.access_pin import IDLE_SECONDS
from app.cc_theme import reduced_motion, theme_for


class _Scrim(QWidget):
    def mousePressEvent(self, event):
        event.accept()
        self.editor.reject()

    def wheelEvent(self, event):
        event.accept()


class PinCloud(QWidget):
    """Keep the responder in the same window; the animation never delays input."""

    def __init__(self, host, anchor, title, message):
        sheet = _Scrim(host)
        super().__init__(sheet)
        self.sheet = sheet
        sheet.editor = self
        self.host, self.anchor = host, anchor
        self.loop = QEventLoop(self)
        self.accepted = False
        self._done = False
        self._phase = 0.
        sheet.setObjectName("pinScrim")
        sheet.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        sheet.setStyleSheet("QWidget#pinScrim { background:rgba(4,11,16,74); }")
        self.content = QWidget(self)
        self.opacity = QGraphicsOpacityEffect(self.content)
        self.content.setGraphicsEffect(self.opacity)
        self.opacity.setOpacity(0)
        palette = theme_for(host)
        self.content.setStyleSheet(f"""
            QLabel {{ background:transparent; color:{palette.text}; font-size:13px; font-weight:600; }}
            QLabel#pinKey {{ color:{palette.accent}; }}
            QPushButton {{ padding:0; border-radius:12px; outline:none; }}
            QPushButton#pinClose {{ background:transparent; font-size:19px; border:1px solid transparent;
                color:{palette.muted}; }}
            QPushButton#pinSubmit {{ background:{palette.accent}; color:{palette.ink}; font-size:20px; }}
            QPushButton#pinClose:hover, QPushButton#pinClose:focus {{ background:{palette.selected}; }}
            QPushButton#pinSubmit:focus, QPushButton#pinSubmit:hover {{ border:2px solid {palette.text}; }}
            QLineEdit {{ background:{palette.bg}; border:1px solid {palette.line}; border-radius:10px;
                padding:0 10px; color:{palette.text}; font-size:16px; }}
            QLineEdit:focus {{ border-color:{palette.accent}; }}
        """)
        layout = QVBoxLayout(self.content)
        layout.setContentsMargins(2, 8, 2, 12)
        layout.setSpacing(4)
        header = QHBoxLayout()
        label = QLabel(title, self.content)
        label.setTextFormat(Qt.TextFormat.PlainText)
        header.addWidget(label, 1)
        self.cancel = QPushButton("\u00d7", self.content)
        self.cancel.setObjectName("pinClose")
        self.cancel.setFixedSize(26, 26)
        self.cancel.setToolTip("Cancel")
        self.cancel.setAccessibleName("Cancel")
        self.cancel.clicked.connect(self.reject)
        header.addWidget(self.cancel)
        layout.addLayout(header)
        row = QHBoxLayout()
        row.setSpacing(9)
        key = QLabel("PIN:", self.content)
        key.setObjectName("pinKey")
        row.addWidget(key)
        self.field = QLineEdit(self.content)
        self.field.setFixedHeight(38)
        self.field.setEchoMode(QLineEdit.EchoMode.Password)
        self.field.setMaxLength(12)
        self.field.setValidator(QRegularExpressionValidator(QRegularExpression("[0-9]{0,12}"), self.field))
        self.field.setInputMethodHints(Qt.InputMethodHint.ImhDigitsOnly | Qt.InputMethodHint.ImhSensitiveData)
        self.field.setAccessibleName(message)
        self.field.setPlaceholderText("6 to 12 digits" if title == "Set MajestyGuard PIN" else "")
        self.field.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self.field.returnPressed.connect(self.accept)
        self.field.textEdited.connect(self._reset_idle)
        row.addWidget(self.field, 1)
        self.submit = QPushButton("\u2192", self.content)
        self.submit.setObjectName("pinSubmit")
        self.submit.setToolTip(title)
        self.submit.setAccessibleName(title)
        self.submit.setFixedSize(38, 38)
        self.submit.clicked.connect(self.accept)
        row.addWidget(self.submit)
        layout.addLayout(row)
        self.motion = QVariantAnimation(self)
        self.motion.setDuration(330)
        self.motion.setStartValue(0.)
        self.motion.setEndValue(1.)
        self.motion.valueChanged.connect(self._animate)
        self.expiry = QTimer(self, singleShot=True, interval=IDLE_SECONDS * 1000)
        self.expiry.timeout.connect(self.reject)
        self._place()

    def _place(self):
        self.sheet.setGeometry(self.host.rect())
        center = self.anchor.mapTo(self.host, self.anchor.rect().center())
        right = center.x() + self.anchor.width() // 2 + 1
        bottom = center.y() + self.anchor.height() // 2 + 1
        self.side = right + 338 <= self.host.width()
        width = min(310, self.host.width() - 20)
        if self.side:
            self.setFixedSize(width + 20, 96)
            y = max(8, min(center.y() - 48, self.host.height() - 104))
            self.move(right, y)
            self.start = QPointF(0, max(18, min(78, center.y() - y)))
            self.direction = QPointF(1, 0)
            self.panel = QRectF(22, 2, width - 4, 92)
        else:
            self.setFixedSize(width, 116)
            x = max(8, min(center.x() - width // 2, self.host.width() - width - 8))
            above = bottom + 124 > self.host.height()
            y = bottom - self.anchor.height() - 116 if above else bottom
            self.move(x, max(8, min(y, self.host.height() - 124)))
            self.start = QPointF(max(30, min(width - 30, center.x() - x)), 116 if above else 0)
            self.direction = QPointF(0, -1 if above else 1)
            self.panel = QRectF(2, 2 if above else 22, width - 4, 92)
        self.content.setGeometry(self.panel.adjusted(12, -2, -12, 2).toRect())
        self.update()

    def mousePressEvent(self, event):
        # Only clicks outside the editor should reach the dismissing scrim.
        event.accept()

    def _animate(self, phase):
        self._phase = phase
        self.opacity.setOpacity(min(1., max(0., (phase - .54) / .4)))
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        palette = theme_for(self)
        phase = self._phase
        t = 1 - (1 - max(0., (phase - .15) / .85)) ** 3
        tangent = QPointF(self.direction.y(), self.direction.x())
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(palette.accent))
        for i, (dx, dy, radius) in enumerate(((-7, 4, 2.5), (0, 12, 4.5), (6, 21, 7))):
            r = radius * min(1., max(0., (phase - i * .08) * 7))
            p.setOpacity(.90 - .23 * i)
            p.drawEllipse(self.start + self.direction * dy + tangent * dx, r, r)
        p.setOpacity(1.)
        w = 14 + (self.panel.width() - 14) * t
        h = 14 + 78 * t
        bud = self.start + self.direction * 20
        center = bud + (self.panel.center() - bud) * t
        box = QRectF(center.x() - w/2, center.y() - h/2, w, h)
        glow = QLinearGradient(box.topLeft(), box.bottomRight())
        glow.setColorAt(0., QColor(palette.selected))
        glow.setColorAt(.72, QColor(palette.panel))
        p.setBrush(glow)
        rim = QColor(palette.accent)
        rim.setAlpha(140)
        p.setPen(QPen(rim, 1.2))
        radius = min(h/2, 18 + 22*(1-t))
        p.drawRoundedRect(box, radius, radius)

    def eventFilter(self, obj, event):
        kind = event.type()
        if obj is self.host:
            if kind in (QEvent.Type.Hide, QEvent.Type.WindowDeactivate, QEvent.Type.Close):
                self.reject()
            elif kind == QEvent.Type.Resize:
                self._place()
        if kind == QEvent.Type.KeyPress:
            if event.key() == Qt.Key.Key_Escape:
                self.reject()
                return True
            if event.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
                chain = (self.field, self.submit, self.cancel)
                step = -1 if event.modifiers() & Qt.KeyboardModifier.ShiftModifier else 1
                if obj in chain:
                    chain[(chain.index(obj)+step) % len(chain)].setFocus()
                    return True
        return super().eventFilter(obj, event)

    def _reset_idle(self, _text=None):
        if not self._done and self.isVisible():
            self.expiry.start()

    def reject(self):
        self._done = True
        self.accepted = False
        self.field.clear()
        self.loop.quit()

    def accept(self):
        if not self._done and self.isVisible() and self.field.text():
            self._done = self.accepted = True
            self.loop.quit()

    def ask(self):
        targets = (self.host, self.field, self.submit, self.cancel)
        for widget in targets:
            widget.installEventFilter(self)
        try:
            self.sheet.show()
            self.sheet.raise_()
            self.field.setFocus()
            if reduced_motion(self):
                self._animate(1.)
            else:
                self.motion.start()
            self.expiry.start()
            if not self._done and self.isVisible():
                self.loop.exec()
            return (self.field.text() if self.accepted else "", self.accepted)
        finally:
            for widget in targets:
                widget.removeEventFilter(self)
            self.expiry.stop()
            self.motion.stop()
            self.field.clear()
            self.sheet.hide()
            self.sheet.deleteLater()

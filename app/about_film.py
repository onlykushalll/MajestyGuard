"""Play the bundled product film without a browser, network, or camera."""
from pathlib import Path

from PyQt6.QtCore import QSize, Qt
from PyQt6.QtGui import QMovie
from PyQt6.QtWidgets import QDialog, QLabel, QVBoxLayout


FILM = Path(__file__).resolve().parents[1] / "assets" / "about-film.webp"


class AboutFilm(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("Still There? | MajestyGuard")
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.resize(640, 360)
        self._movie = QMovie(str(FILM), parent=self)
        self.setStyleSheet("QDialog, QLabel { background:#080c0e; color:#F5F6F7; }")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self._screen = QLabel(self)
        self._screen.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._screen.setAccessibleName("Still There? Captioned product film")
        self._screen.setMinimumSize(300, 169)
        layout.addWidget(self._screen)
        self._movie.frameChanged.connect(self._frame)
        self._movie.error.connect(self._unavailable)
        if not self._movie.isValid():
            self._unavailable()

    def play(self):
        if not self.isVisible() or not self._movie.isValid():
            return
        self._movie.start()

    def _paint_frame(self):
        pixmap = self._movie.currentPixmap()
        if not pixmap.isNull():
            self._screen.setPixmap(pixmap.scaled(self._screen.size().boundedTo(QSize(640, 360)),
                                                 Qt.AspectRatioMode.KeepAspectRatio,
                                                 Qt.TransformationMode.SmoothTransformation))

    def _frame(self, number):
        self._paint_frame()
        if number == self._movie.frameCount() - 1:
            self._movie.setPaused(True)

    def _unavailable(self, *_):
        self._screen.setText("Film unavailable in this build.")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._paint_frame()

    def hideEvent(self, event):
        self._movie.stop()
        super().hideEvent(event)

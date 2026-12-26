from PyQt6.QtWidgets import QApplication, QPushButton, QWidget

from app.pin_cloud import PinCloud


def test_pin_cloud_typing_restarts_idle_expiry_timer():
    app = QApplication.instance() or QApplication([])
    host = QWidget()
    host.resize(800, 600)
    anchor = QPushButton("PIN", host)
    anchor.move(40, 40)
    host.show()
    app.processEvents()

    cloud = PinCloud(host, anchor, "Unlock", "Enter PIN")
    try:
        cloud.expiry.setInterval(500)
        cloud.sheet.show()
        cloud.expiry.start()
        restarts = []
        orig_start = cloud.expiry.start

        def _spy():
            restarts.append(True)
            orig_start()

        cloud.expiry.start = _spy
        cloud.field.textEdited.emit("1")
        assert len(restarts) == 1

        cloud.field.clear()  # programmatic clear must not restart idle timer
        assert len(restarts) == 1

        cloud._done = True
        cloud.field.textEdited.emit("2")
        assert len(restarts) == 1
    finally:
        cloud.expiry.stop()
        cloud.sheet.hide()
        cloud.sheet.deleteLater()
        host.close()
        host.deleteLater()

import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PyQt6.QtWidgets import QApplication, QMessageBox
from PyQt6.QtCore import Qt

from desktop_app import server_launcher
from desktop_app.theme import QSS
from desktop_app.face_camera import OpenCVCamera


class InSighterApp:
    def __init__(self, camera=None, camera_factory=None):
        self.qapp = QApplication(sys.argv)
        self.qapp.setQuitOnLastWindowClosed(False)
        self.qapp.setStyleSheet(QSS)
        self.camera = camera
        self.camera_factory = camera_factory or OpenCVCamera
        self.main_window = None
        self.login_window = None

    def start(self):
        ok = server_launcher.ensure_backend_running()
        if not ok:
            reason = server_launcher.last_error or "Could not start the InSighter backend."
            dialog = QMessageBox(
                QMessageBox.Icon.Critical,
                "InSighter backend unavailable",
                reason,
                QMessageBox.StandardButton.Ok,
            )
            dialog.setTextFormat(Qt.TextFormat.PlainText)
            dialog.exec()
            sys.exit(1)

        self._show_login()
        sys.exit(self.qapp.exec())

    def _show_login(self):
        from desktop_app.login_window import LoginWindow

        self.login_window = LoginWindow(
            camera=getattr(self, "camera", None),
            camera_factory=getattr(self, "camera_factory", OpenCVCamera),
        )
        self.login_window.login_succeeded.connect(self._show_main_window)
        self.login_window.show()

    def _show_main_window(self, client):
        from desktop_app.main_window import MainWindow

        self.login_window.close()
        self.main_window = MainWindow(
            client,
            on_logout=self._on_logout,
            camera=getattr(self, "camera", None),
            camera_factory=getattr(self, "camera_factory", OpenCVCamera),
        )
        self.main_window.show()

    def _on_logout(self):
        self.main_window.close()
        self._show_login()


if __name__ == "__main__":
    InSighterApp().start()

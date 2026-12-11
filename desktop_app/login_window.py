import logging

from PyQt6.QtWidgets import (
    QVBoxLayout, QLabel, QLineEdit, QPushButton, QFrame, QHBoxLayout
)
from PyQt6.QtCore import pyqtSignal

from desktop_app.api_client import ApiClient, ApiError
from desktop_app.async_utils import run_async
from desktop_app.camera_capture_dialog import capture_camera_frames
from desktop_app.face_camera import Camera, CameraError, OpenCVCamera
from desktop_app.safe_text import plain_label
from desktop_app.theme import GridBackground

logger = logging.getLogger(__name__)


class LoginWindow(GridBackground):
    login_succeeded = pyqtSignal(object)  # emits the ApiClient once authenticated

    def __init__(self, camera: Camera | None = None, camera_factory=None):
        super().__init__()
        self.client = ApiClient()
        self.camera = camera
        self.camera_factory = camera_factory or OpenCVCamera
        self._face_attempt = False
        self.setWindowTitle("InSighter · Sign In")
        self.setFixedSize(420, 480)
        self._build_ui()
        run_async(
            self.client.get_face_login_enabled,
            self._face_feature_loaded,
            lambda _exc: None,
            parent=self,
            key="face-feature",
            report_success=False,
        )

    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addStretch()

        card = QFrame()
        card.setObjectName("card")
        card.setFixedWidth(340)
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(32, 32, 32, 32)
        card_layout.setSpacing(4)

        logo_row = QHBoxLayout()
        dot = QLabel("●")
        dot.setStyleSheet("color:#3b82f6; font-size:10px;")
        title = QLabel("InSighter")
        title.setObjectName("h1")
        logo_row.addWidget(dot)
        logo_row.addWidget(title)
        logo_row.addStretch()
        card_layout.addLayout(logo_row)

        subtitle = QLabel("Insider Threat Monitoring · Sign in to continue")
        subtitle.setObjectName("muted")
        card_layout.addWidget(subtitle)
        card_layout.addSpacing(4)

        card_layout.addWidget(self._field_label("Username"))
        self.username_input = QLineEdit()
        card_layout.addWidget(self.username_input)

        card_layout.addWidget(self._field_label("Password"))
        self.password_input = QLineEdit()
        self.password_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_input.setPlaceholderText("••••••••")
        self.password_input.returnPressed.connect(self._attempt_login)
        card_layout.addWidget(self.password_input)

        card_layout.addSpacing(6)
        self.login_btn = QPushButton("Sign In")
        self.login_btn.setObjectName("primary")
        self.login_btn.clicked.connect(self._attempt_login)
        card_layout.addWidget(self.login_btn)

        self.face_login_btn = QPushButton("Sign In with Face")
        self.face_login_btn.clicked.connect(self._attempt_face_login)
        self.face_login_btn.hide()
        card_layout.addWidget(self.face_login_btn)

        self.error_label = plain_label("")
        self.error_label.setObjectName("error")
        self.error_label.setWordWrap(True)
        card_layout.addWidget(self.error_label)

        card_layout.addSpacing(6)
        hint = QLabel(
            "Demo accounts:\nadmin / admin123  (full access)\n"
            "manager / manager123  (summary-only)\n"
            "hr_officer / hr_officer123  (compliance)"
        )
        hint.setObjectName("muted")
        hint.setStyleSheet("border-top:1px solid #292929; padding-top:14px; line-height:1.6;")
        card_layout.addWidget(hint)

        center_row = QHBoxLayout()
        center_row.addStretch()
        center_row.addWidget(card)
        center_row.addStretch()
        outer.addLayout(center_row)
        outer.addStretch()

    def _field_label(self, text):
        lbl = QLabel(text)
        lbl.setStyleSheet("color:#929292; font-size:11px; margin-top:8px;")
        return lbl

    def _attempt_login(self):
        if not self.login_btn.isEnabled():
            return
        username = self.username_input.text().strip()
        password = self.password_input.text()
        if not username or not password:
            self.error_label.setText("Please enter both username and password.")
            return

        self._set_auth_controls_enabled(False)
        self.login_btn.setText("Signing in…")
        self.error_label.setText("")

        run_async(
            lambda: self.client.login(username, password),
            self._login_succeeded,
            self._login_failed,
            parent=self,
        )

    def _attempt_face_login(self):
        if not self.face_login_btn.isEnabled():
            return
        username = self.username_input.text().strip()
        if not username:
            self.error_label.setText("Enter your username to use face sign-in.")
            return

        self._face_attempt = True
        self._set_auth_controls_enabled(False)
        self.login_btn.setText("Signing in…")
        self.face_login_btn.setText("Preparing camera…")
        self.error_label.setText("")
        run_async(
            lambda: self.client.begin_face_login(username),
            lambda challenge: self._capture_face_frames(username, challenge),
            self._login_failed,
            parent=self,
        )

    def _face_feature_loaded(self, enabled):
        is_enabled = bool(enabled)
        self.face_login_btn.setVisible(is_enabled)
        self.setFixedHeight(520 if is_enabled else 480)

    def _capture_face_frames(self, username, challenge):
        camera = self.camera
        try:
            if camera is None:
                camera = self.camera_factory()
                self.camera = camera
            sequence = challenge["sequence"]
            prompts = (
                *(
                    f"Turn your face toward the {direction} side of the preview"
                    for direction in sequence
                ),
                "Look forward",
            )
            frames = capture_camera_frames(camera, prompts, self)
        except CameraError as exc:
            logger.warning("Face-camera capture failed: %s", type(exc).__name__)
            self._login_failed(exc)
            return
        except Exception as exc:
            logger.warning("Face-camera provider failed: %s", type(exc).__name__)
            self._login_failed(exc)
            return
        self.face_login_btn.setText("Verifying face…")
        run_async(
            lambda: self.client.face_login(username, frames, challenge),
            self._login_succeeded,
            self._login_failed,
            parent=self,
        )

    def _set_auth_controls_enabled(self, enabled):
        self.login_btn.setEnabled(enabled)
        self.face_login_btn.setEnabled(enabled)

    def _login_succeeded(self, success):
        self._set_auth_controls_enabled(True)
        self.login_btn.setText("Sign In")
        self.face_login_btn.setText("Sign In with Face")
        was_face_attempt = self._face_attempt
        self._face_attempt = False
        if success:
            self.login_succeeded.emit(self.client)
        else:
            self.error_label.setText(
                "Face sign-in failed. You can use password sign-in below."
                if was_face_attempt
                else "Invalid username or password."
            )

    def _login_failed(self, exc):
        self._set_auth_controls_enabled(True)
        self.login_btn.setText("Sign In")
        self.face_login_btn.setText("Sign In with Face")
        was_face_attempt = self._face_attempt
        self._face_attempt = False
        if was_face_attempt:
            if isinstance(exc, CameraError):
                self.error_label.setText(str(exc))
                return
            self.error_label.setText(
                "Face sign-in failed. You can use password sign-in below."
            )
            return
        if isinstance(exc, ApiError):
            self.error_label.setText(exc.message)
        else:
            logger.warning("Sign-in request failed: %s", exc)
            self.error_label.setText("Could not reach the InSighter backend.")

    def closeEvent(self, event):
        close = getattr(self.camera, "close", None)
        if callable(close):
            close()
        super().closeEvent(event)

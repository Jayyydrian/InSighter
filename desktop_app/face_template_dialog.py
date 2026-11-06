"""Desktop step-up controls for optional face-template enrollment and removal."""

import logging

from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from desktop_app.api_client import ApiError
from desktop_app.async_utils import run_async
from desktop_app.camera_capture_dialog import capture_camera_frames
from desktop_app.face_camera import Camera, CameraError, OpenCVCamera
from desktop_app.safe_text import plain_label


logger = logging.getLogger(__name__)


class FaceTemplateDialog(QDialog):
    def __init__(
        self,
        client,
        camera: Camera | None = None,
        camera_factory=None,
        parent=None,
    ):
        super().__init__(parent)
        self.client = client
        self.camera = camera
        self.camera_factory = camera_factory or OpenCVCamera
        self.setWindowTitle("Face sign-in settings")
        self.setMinimumWidth(360)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Face templates are stored encrypted by the backend."))
        layout.addWidget(
            QLabel(
                "Enrollment captures four frames: forward, left, right, and forward. "
                "The backend averages all four frame embeddings."
            )
        )
        layout.addWidget(QLabel("Current password"))
        self.password_input = QLineEdit()
        self.password_input.setEchoMode(QLineEdit.EchoMode.Password)
        layout.addWidget(self.password_input)

        self.consent_checkbox = QCheckBox(
            "I consent to capture and store my face template."
        )
        layout.addWidget(self.consent_checkbox)

        self.enroll_button = QPushButton("Enroll or replace template")
        self.enroll_button.clicked.connect(self._enroll)
        layout.addWidget(self.enroll_button)

        self.delete_button = QPushButton("Delete my face template")
        self.delete_button.clicked.connect(self._delete)
        layout.addWidget(self.delete_button)

        self.status_label = plain_label("")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

    def _set_pending(self, pending):
        self.enroll_button.setEnabled(not pending)
        self.delete_button.setEnabled(not pending)
        self.password_input.setEnabled(not pending)
        self.consent_checkbox.setEnabled(not pending)

    def _enroll(self):
        password = self.password_input.text()
        if not password:
            self.status_label.setText("Enter your current password to continue.")
            return
        if not self.consent_checkbox.isChecked():
            self.status_label.setText("Consent is required before enrollment.")
            return

        self._set_pending(True)
        self.status_label.setText("Preparing camera capture…")
        try:
            if self.camera is None:
                self.camera = self.camera_factory()
            frames = capture_camera_frames(
                self.camera,
                (
                    "Look forward",
                    "Turn your face toward the left side of the preview",
                    "Turn your face toward the right side of the preview",
                    "Look forward",
                ),
                self,
            )
        except CameraError as exc:
            logger.warning("Face-camera capture failed: %s", type(exc).__name__)
            self._complete_request()
            self.status_label.setText(str(exc))
            return
        except Exception as exc:
            logger.warning("Face-camera provider failed: %s", type(exc).__name__)
            self._complete_request()
            self.status_label.setText(
                "Camera capture failed. Check camera access and try again."
            )
            return
        self.status_label.setText("Enrolling captured frames…")
        run_async(
            lambda: self.client.enroll_face_template(frames, password),
            self._enrollment_succeeded,
            self._request_failed,
            parent=self,
        )

    def _delete(self):
        password = self.password_input.text()
        if not password:
            self.status_label.setText("Enter your current password to continue.")
            return
        confirmation = QMessageBox.question(
            self,
            "Delete face template",
            "Delete your encrypted face template?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if confirmation != QMessageBox.StandardButton.Yes:
            return

        self._set_pending(True)
        self.status_label.setText("Deleting face template…")
        run_async(
            lambda: self.client.delete_face_template(password),
            self._deletion_succeeded,
            self._request_failed,
            parent=self,
        )

    def _enrollment_succeeded(self, success):
        self._complete_request()
        self.status_label.setText(
            "Face template enrolled." if success else "Enrollment was not completed."
        )

    def _deletion_succeeded(self, deleted):
        self._complete_request()
        self.status_label.setText(
            "Face template deleted." if deleted else "No face template was found."
        )

    def _request_failed(self, exc):
        self._complete_request()
        if isinstance(exc, ApiError):
            self.status_label.setText(exc.message)
        else:
            logger.warning("Face-template request failed: %s", type(exc).__name__)
            self.status_label.setText("The face-template request could not be completed.")

    def _complete_request(self):
        self._set_pending(False)
        self.password_input.clear()

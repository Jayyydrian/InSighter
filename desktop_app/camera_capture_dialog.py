"""Qt camera preview with capture work isolated from the event loop."""

import logging
import threading

from PyQt6.QtCore import QObject, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QImage, QPixmap
from PyQt6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
)

from desktop_app.face_camera import Camera, CameraError


CAMERA_OPEN_TIMEOUT_MS = 10_000
CAMERA_RELEASE_GRACE_SECONDS = 2
logger = logging.getLogger(__name__)


class _CameraSignals(QObject):
    preview_ready = pyqtSignal(bytes)
    camera_opened = pyqtSignal()
    frame_captured = pyqtSignal(int)
    completed = pyqtSignal(object, object)

    def __init__(self):
        super().__init__()
        self._emit_lock = threading.Lock()
        self._disabled = False

    def disable(self):
        with self._emit_lock:
            self._disabled = True
            self.blockSignals(True)

    def _emit(self, signal, *args):
        with self._emit_lock:
            if not self._disabled:
                signal.emit(*args)

    def emit_preview(self, frame):
        self._emit(self.preview_ready, frame)

    def emit_camera_opened(self):
        self._emit(self.camera_opened)

    def emit_frame_captured(self, count):
        self._emit(self.frame_captured, count)

    def emit_completed(self, frames, error):
        self._emit(self.completed, frames, error)


class _CaptureControl:
    def __init__(self):
        self.cancel_event = threading.Event()
        self.worker_finished = threading.Event()
        self.read_in_progress = threading.Event()
        self._lock = threading.Lock()
        self._release = None
        self._release_started = False
        self._grace_period_elapsed = False
        self._grace_thread_started = False

    def register_release(self, release):
        with self._lock:
            self._release = release
            release_stuck_worker = (
                self._grace_period_elapsed
                and self.read_in_progress.is_set()
                and not self.worker_finished.is_set()
            )
        if release_stuck_worker:
            self.release_async()

    def cancel(self):
        self.cancel_event.set()
        with self._lock:
            if self._grace_thread_started:
                return
            self._grace_thread_started = True

        def wait_for_stuck_worker():
            if self.worker_finished.wait(CAMERA_RELEASE_GRACE_SECONDS):
                return
            if not self.read_in_progress.is_set():
                return
            with self._lock:
                self._grace_period_elapsed = True
            self.release_async()

        threading.Thread(
            target=wait_for_stuck_worker,
            name="insighter-camera-release-timeout",
            daemon=True,
        ).start()

    def release_async(self):
        with self._lock:
            release = self._release
            if (
                release is None
                or self._release_started
                or self.worker_finished.is_set()
                or not self.read_in_progress.is_set()
            ):
                return
            self._release_started = True

        def release_device():
            try:
                release()
            except Exception as exc:
                logger.warning("Camera release failed: %s", type(exc).__name__)

        threading.Thread(
            target=release_device,
            name="insighter-camera-release",
            daemon=True,
        ).start()


def _run_capture(camera, prompts, signals, control, capture_event):
    frames = None
    error = None
    try:
        frames = camera.capture_frames(
            prompts=prompts,
            on_preview=signals.emit_preview,
            on_frame_captured=signals.emit_frame_captured,
            capture_event=capture_event,
            cancel_event=control.cancel_event,
            read_in_progress=control.read_in_progress,
            on_camera_opened=signals.emit_camera_opened,
            on_camera_handle=control.register_release,
        )
    except Exception as exc:
        error = exc
    finally:
        close = getattr(camera, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                error = CameraError(
                    "Camera capture or release failed. Check camera access and try again."
                )
        control.worker_finished.set()
        signals.emit_completed(frames, error)


def _owned_preview_image(encoded: bytes) -> QImage:
    return QImage.fromData(encoded).copy()


class CameraCaptureDialog(QDialog):
    def __init__(self, camera: Camera, prompts, parent=None):
        super().__init__(parent)
        self.camera = camera
        self.prompts = tuple(prompts)
        self.frames = None
        self.error_message = ""
        self._started = False
        self._camera_is_open = False
        self._captured_count = 0
        self._cancel_requested = False
        self._capture_event = threading.Event()
        self._control = _CaptureControl()
        self._signals = _CameraSignals()
        self._thread = None

        self.setWindowTitle("Face camera")
        self.setMinimumWidth(480)
        layout = QVBoxLayout(self)
        self.state_label = QLabel("Opening camera…")
        self.preview_label = QLabel("Waiting for camera preview…")
        self.preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_label.setMinimumSize(420, 300)
        self.prompt_label = QLabel(self.prompts[0] if self.prompts else "")
        self.prompt_label.setWordWrap(True)
        layout.addWidget(self.state_label)
        layout.addWidget(self.preview_label)
        layout.addWidget(self.prompt_label)

        buttons = QHBoxLayout()
        self.capture_button = QPushButton("Capture frame")
        self.capture_button.setEnabled(False)
        self.cancel_button = QPushButton("Cancel")
        self.capture_button.clicked.connect(self._capture_frame)
        self.cancel_button.clicked.connect(self.reject)
        buttons.addWidget(self.capture_button)
        buttons.addWidget(self.cancel_button)
        layout.addLayout(buttons)

        self._signals.preview_ready.connect(self._show_preview)
        self._signals.camera_opened.connect(self._camera_opened)
        self._signals.frame_captured.connect(self._frame_captured)
        self._signals.completed.connect(self._capture_finished)
        self.destroyed.connect(self._signals.disable)
        self._open_timer = QTimer(self)
        self._open_timer.setSingleShot(True)
        self._open_timer.timeout.connect(self._camera_open_timed_out)

    def showEvent(self, event):
        super().showEvent(event)
        if self._started:
            return
        self._started = True
        self._open_timer.start(CAMERA_OPEN_TIMEOUT_MS)
        self._thread = threading.Thread(
            target=_run_capture,
            args=(
                self.camera,
                self.prompts,
                self._signals,
                self._control,
                self._capture_event,
            ),
            name="insighter-camera-capture",
            daemon=True,
        )
        self._thread.start()

    def _camera_opened(self):
        self._camera_is_open = True
        self._open_timer.stop()
        self.state_label.setText("CAMERA ON — captured frames stay in memory.")

    def _show_preview(self, encoded):
        image = _owned_preview_image(encoded)
        if image.isNull():
            return
        self.preview_label.setPixmap(
            QPixmap.fromImage(image).scaled(
                self.preview_label.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )
        if (
            self._camera_is_open
            and self._captured_count == 0
            and not self._cancel_requested
        ):
            self.capture_button.setEnabled(True)

    def _capture_frame(self):
        self.capture_button.setEnabled(False)
        self._capture_event.set()

    def _frame_captured(self, captured_count):
        self._captured_count = captured_count
        if captured_count < len(self.prompts):
            self.prompt_label.setText(self.prompts[captured_count])
            self.capture_button.setEnabled(True)
        else:
            self.prompt_label.setText("Finishing capture…")

    def _camera_open_timed_out(self):
        if self._camera_is_open:
            return
        self._cancel_capture(
            "Camera did not open within 10 seconds. Check that it is connected "
            "and that Windows camera privacy settings allow access."
        )

    def _cancel_capture(self, message):
        if not self._started:
            self.error_message = message
            QDialog.done(self, QDialog.DialogCode.Rejected)
            return
        self._cancel_requested = True
        self._open_timer.stop()
        self._signals.disable()
        self._control.cancel()
        self._capture_event.set()
        self.error_message = message
        QDialog.done(self, QDialog.DialogCode.Rejected)

    def reject(self):
        self._cancel_capture("Camera capture was cancelled.")

    def closeEvent(self, event):
        self._signals.disable()
        if self._started and not self._cancel_requested:
            self._cancel_capture("Camera capture was cancelled.")
        event.accept()

    def _capture_finished(self, frames, error):
        self._open_timer.stop()
        if self._cancel_requested:
            return
        if error is not None:
            self.error_message = str(error)
            QDialog.done(self, QDialog.DialogCode.Rejected)
        elif not frames or len(frames) != len(self.prompts):
            self.error_message = "Camera capture was incomplete."
            QDialog.done(self, QDialog.DialogCode.Rejected)
        else:
            self.frames = tuple(frames)
            QDialog.done(self, QDialog.DialogCode.Accepted)


def capture_camera_frames(camera: Camera, prompts, parent=None):
    dialog = CameraCaptureDialog(camera, prompts, parent)
    if dialog.exec() != QDialog.DialogCode.Accepted:
        raise CameraError(dialog.error_message or "Camera capture was cancelled.")
    return dialog.frames

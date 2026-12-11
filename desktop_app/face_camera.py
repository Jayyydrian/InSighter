"""Lazy camera providers for face-authentication requests."""

from collections.abc import Sequence
import logging
import os
import struct
import threading
import time
import zlib
from typing import Protocol

from face_auth.frames import MAX_FRAME_BYTES

logger = logging.getLogger(__name__)
CAMERA_WIDTH = 640
CAMERA_HEIGHT = 480
CAMERA_QUALITY = 90
CAMERA_PREVIEW_SIZE = (420, 300)
CAMERA_PREVIEW_FPS = 15
DISCARD_INITIAL_FRAMES = 3


class Camera(Protocol):
    def capture_frames(
        self,
        prompts: Sequence[str] | None = None,
        *,
        on_preview=None,
        on_frame_captured=None,
        capture_event: threading.Event | None = None,
        cancel_event: threading.Event | None = None,
        read_in_progress: threading.Event | None = None,
        on_camera_opened=None,
        on_camera_handle=None,
    ) -> Sequence[bytes]:
        """Return encoded image frames for one face-authentication request."""


class CameraError(RuntimeError):
    """The configured camera provider could not capture a request's frames."""


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return (
        len(data).to_bytes(4, "big")
        + kind
        + data
        + (zlib.crc32(kind + data) & 0xFFFFFFFF).to_bytes(4, "big")
    )


def _synthetic_png(level: int) -> bytes:
    width = height = 20
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    row = b"\x00" + bytes((level, level, level)) * width
    pixels = row * height
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", zlib.compress(pixels))
        + _png_chunk(b"IEND", b"")
    )


class FakeCamera:
    """Test-only source of moving synthetic frames; it never uses a device."""

    def __init__(self):
        self.closed = False

    def capture_frames(
        self,
        prompts: Sequence[str] | None = None,
        *,
        on_preview=None,
        on_frame_captured=None,
        capture_event: threading.Event | None = None,
        cancel_event: threading.Event | None = None,
        read_in_progress: threading.Event | None = None,
        on_camera_opened=None,
        on_camera_handle=None,
    ) -> tuple[bytes, ...]:
        frame_count = len(prompts) if prompts is not None else 3
        levels = (0, 32, 64, 96, 128)
        frames = tuple(
            _synthetic_png(levels[index % len(levels)])
            for index in range(frame_count)
        )
        if prompts is None:
            return frames
        if (
            on_preview is None
            or on_frame_captured is None
            or capture_event is None
            or cancel_event is None
            or on_camera_opened is None
            or on_camera_handle is None
        ):
            return frames

        on_camera_handle(lambda: None)
        on_camera_opened()
        captured = []
        for frame in frames:
            on_preview(frame)
            while not capture_event.wait(0.02):
                if cancel_event.is_set():
                    raise CameraError("Camera capture was cancelled.")
            capture_event.clear()
            captured.append(frame)
            on_frame_captured(len(captured))
        return tuple(captured)

    def close(self):
        self.closed = True


class OpenCVCamera:
    """OpenCV camera source; imports OpenCV and opens a device only on capture."""

    def capture_frames(
        self,
        prompts: Sequence[str] | None = None,
        *,
        on_preview=None,
        on_frame_captured=None,
        capture_event: threading.Event | None = None,
        cancel_event: threading.Event | None = None,
        read_in_progress: threading.Event | None = None,
        on_camera_opened=None,
        on_camera_handle=None,
    ) -> tuple[bytes, ...]:
        if (
            prompts is None
            or on_preview is None
            or on_frame_captured is None
            or capture_event is None
            or cancel_event is None
            or on_camera_opened is None
            or on_camera_handle is None
        ):
            raise CameraError("OpenCV capture requires the interactive camera dialog.")
        try:
            import cv2
        except ImportError as exc:
            raise CameraError(
                "Camera support is unavailable. Install the optional face components."
            ) from exc

        camera_index = self._camera_index()
        capture = cv2.VideoCapture(camera_index, getattr(cv2, "CAP_DSHOW", 0))
        release_lock = threading.Lock()
        released = False

        def release_once():
            nonlocal released
            with release_lock:
                if released:
                    return
                released = True
            capture.release()

        on_camera_handle(release_once)
        try:
            if cancel_event.is_set():
                raise CameraError("Camera capture was cancelled.")
            capture.set(cv2.CAP_PROP_FRAME_WIDTH, CAMERA_WIDTH)
            capture.set(cv2.CAP_PROP_FRAME_HEIGHT, CAMERA_HEIGHT)
            if not capture.isOpened():
                raise CameraError(
                    "Camera unavailable. Connect a camera and check Windows camera privacy settings."
                )
            if cancel_event.is_set():
                raise CameraError("Camera capture was cancelled.")
            on_camera_opened()
            return self._capture_frames(
                cv2,
                capture,
                prompts,
                on_preview,
                on_frame_captured,
                capture_event,
                cancel_event,
                release_once,
                read_in_progress,
            )
        except CameraError:
            raise
        except Exception as exc:
            logger.warning("Camera capture failed: %s", type(exc).__name__)
            raise CameraError(
                "Camera capture failed. Check camera access and try again."
            ) from exc
        finally:
            release_once()

    def __init__(self, camera_index: int | None = None):
        self.camera_index = camera_index

    def _camera_index(self) -> int:
        value = (
            os.environ.get("INSIGHTER_CAMERA_INDEX", "0")
            if self.camera_index is None
            else self.camera_index
        )
        try:
            index = int(value)
        except (TypeError, ValueError) as exc:
            raise CameraError(
                "INSIGHTER_CAMERA_INDEX must be a non-negative integer."
            ) from exc
        if index < 0:
            raise CameraError("INSIGHTER_CAMERA_INDEX must be a non-negative integer.")
        return index

    @staticmethod
    def _capture_frames(
        cv2,
        capture,
        prompts,
        on_preview,
        on_frame_captured,
        capture_event,
        cancel_event,
        release_camera,
        read_in_progress,
    ):
        frames = []
        warmup_frames = 0
        frame_interval = 1 / CAMERA_PREVIEW_FPS
        while len(frames) < len(prompts):
            if cancel_event.is_set():
                raise CameraError("Camera capture was cancelled.")
            frame_started = time.monotonic()
            if read_in_progress is not None:
                read_in_progress.set()
            try:
                ok, frame = capture.read()
            finally:
                if read_in_progress is not None:
                    read_in_progress.clear()
            if not ok or frame is None:
                raise CameraError(
                    "Camera capture failed. Check camera access and try again."
                )
            if cancel_event.is_set():
                release_camera()
                raise CameraError("Camera capture was cancelled.")
            if warmup_frames < DISCARD_INITIAL_FRAMES:
                warmup_frames += 1
                continue
            preview_frame = _resize_camera_frame(
                frame,
                cv2,
                CAMERA_PREVIEW_SIZE,
            )
            preview_ok, preview = cv2.imencode(
                ".jpg",
                preview_frame,
                [cv2.IMWRITE_JPEG_QUALITY, 75],
            )
            if not preview_ok:
                raise CameraError("Could not render the camera preview.")
            on_preview(preview.tobytes())
            elapsed = time.monotonic() - frame_started
            if not capture_event.wait(max(0, frame_interval - elapsed)):
                continue
            capture_event.clear()
            frames.append(resize_and_encode_camera_frame(frame, cv2))
            on_frame_captured(len(frames))
        return tuple(frames)


def _resize_camera_frame(frame, cv2, max_size):
    height, width = frame.shape[:2]
    scale = min(1.0, max_size[0] / width, max_size[1] / height)
    if scale == 1:
        return frame
    dimensions = (max(1, round(width * scale)), max(1, round(height * scale)))
    return cv2.resize(frame, dimensions, interpolation=cv2.INTER_AREA)


def resize_and_encode_camera_frame(frame, cv2) -> bytes:
    """Encode a bounded JPEG accepted by the backend's image parser."""
    resized = _resize_camera_frame(frame, cv2, (CAMERA_WIDTH, CAMERA_HEIGHT))
    while True:
        ok, encoded = cv2.imencode(
            ".jpg",
            resized,
            [cv2.IMWRITE_JPEG_QUALITY, CAMERA_QUALITY],
        )
        if not ok:
            raise CameraError("Could not encode the captured camera frame.")
        data = encoded.tobytes()
        if len(data) <= MAX_FRAME_BYTES:
            return data

        height, width = resized.shape[:2]
        if width <= 320 or height <= 240:
            raise CameraError("Captured frame exceeds the server's size limit.")
        scale = min(
            0.85,
            320 / width if width > 320 else 1,
            240 / height if height > 240 else 1,
        )
        dimensions = (max(1, round(width * scale)), max(1, round(height * scale)))
        resized = cv2.resize(resized, dimensions, interpolation=cv2.INTER_AREA)

import base64
import builtins
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, call, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import sip
from PyQt6.QtCore import QByteArray, QBuffer, QIODevice, QTimer
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import QApplication, QLabel, QMessageBox, QDialog, QLineEdit
from PyQt6.QtWidgets import QMainWindow, QPushButton

from desktop_app import api_client
from desktop_app.api_client import ApiClient, ApiError
from desktop_app.camera_capture_dialog import (
    CAMERA_RELEASE_GRACE_SECONDS,
    CameraCaptureDialog,
    _owned_preview_image,
)
from desktop_app.face_camera import (
    CAMERA_HEIGHT,
    CAMERA_WIDTH,
    CameraError,
    FakeCamera,
    OpenCVCamera,
    CAMERA_QUALITY,
    resize_and_encode_camera_frame,
)
from desktop_app.face_template_dialog import FaceTemplateDialog
from desktop_app.login_window import LoginWindow
from desktop_app.main_window import MainWindow
from face_auth.frames import (
    MAX_FACE_REQUEST_BYTES,
    MAX_FRAME_BYTES,
    InvalidFaceRequest,
    parse_face_frames,
    validate_face_image_header,
)


def _test_jpeg_bytes():
    data = QByteArray()
    buffer = QBuffer(data)
    if not buffer.open(QIODevice.OpenModeFlag.WriteOnly):
        raise RuntimeError("Could not open a JPEG test buffer.")
    image = QImage(2, 2, QImage.Format.Format_RGB32)
    image.fill(0xFF336699)
    if not image.save(buffer, "JPEG"):
        raise RuntimeError("Could not encode a test JPEG.")
    buffer.close()
    return bytes(data)


class _SyntheticCameraFrame:
    def __init__(self, width=640, height=480):
        self.shape = (height, width, 3)


class _StubEncodedImage:
    def __init__(self, data):
        self.data = data

    def tobytes(self):
        return self.data


class _CameraCv2Stub:
    CAP_DSHOW = 700
    CAP_PROP_FRAME_WIDTH = 3
    CAP_PROP_FRAME_HEIGHT = 4
    IMWRITE_JPEG_QUALITY = 1
    INTER_AREA = 2

    def __init__(self, capture, jpeg):
        self.capture = capture
        self.jpeg = jpeg

    def VideoCapture(self, *_args):
        return self.capture

    def resize(self, _frame, size, interpolation=None):
        return _SyntheticCameraFrame(*size)

    def imencode(self, _extension, _frame, _options):
        return True, _StubEncodedImage(self.jpeg)


class FaceCameraTests(unittest.TestCase):
    def test_stub_encoder_downscales_and_requests_jpeg_quality_90(self):
        class Frame:
            def __init__(self, width, height):
                self.shape = (height, width, 3)

        class Encoded:
            def tobytes(self):
                return b"\xff\xd8stubbed-jpeg"

        class Cv2Stub:
            IMWRITE_JPEG_QUALITY = 1
            INTER_AREA = 2

            def __init__(self):
                self.resize_calls = []
                self.encode_calls = []

            def resize(self, frame, dimensions, interpolation):
                self.resize_calls.append((frame.shape, dimensions, interpolation))
                return Frame(*dimensions)

            def imencode(self, extension, frame, options):
                self.encode_calls.append((extension, frame.shape, options))
                return True, Encoded()

        cv2 = Cv2Stub()
        encoded = resize_and_encode_camera_frame(Frame(1280, 720), cv2)

        self.assertEqual(encoded, b"\xff\xd8stubbed-jpeg")
        self.assertTrue(encoded.startswith(b"\xff\xd8"))
        self.assertEqual(cv2.resize_calls[0][1], (640, 360))
        self.assertEqual(cv2.encode_calls[0][0], ".jpg")
        self.assertEqual(
            cv2.encode_calls[0][2],
            [cv2.IMWRITE_JPEG_QUALITY, CAMERA_QUALITY],
        )
        self.assertEqual(CAMERA_QUALITY, 90)

    def test_fake_camera_returns_bounded_synthetic_png_frames(self):
        frames = FakeCamera().capture_frames()
        self.assertEqual(len(frames), 3)
        self.assertTrue(all(frame.startswith(b"\x89PNG\r\n\x1a\n") for frame in frames))
        parsed = parse_face_frames(
            [
                {
                    "content_type": "image/png",
                    "data": base64.b64encode(frame).decode("ascii"),
                }
                for frame in frames
            ]
        )
        self.assertEqual(parsed, frames)
        self.assertEqual(len(set(frames)), 3)

    def test_camera_jpeg_encoder_bounds_noisy_and_gradient_frames(self):
        try:
            import cv2
            import numpy as np
        except ImportError:
            self.skipTest("OpenCV is optional and is not installed.")

        measured = {}
        outputs = []
        for width, height in ((640, 480), (1280, 720), (1920, 1080)):
            rng = np.random.default_rng(width + height)
            noisy = rng.integers(0, 256, (height, width, 3), dtype=np.uint8)
            x = np.linspace(0, 255, width, dtype=np.uint8)
            y = np.linspace(0, 255, height, dtype=np.uint8)
            horizontal = np.tile(x, (height, 1))
            vertical = np.tile(y[:, None], (1, width))
            gradient = np.stack(
                (horizontal, vertical, (horizontal // 2 + vertical // 2)),
                axis=2,
            )

            for name, frame in (("noise", noisy), ("gradient", gradient)):
                encoded = resize_and_encode_camera_frame(frame, cv2)
                self.assertLessEqual(len(encoded), MAX_FRAME_BYTES)
                encoded_width, encoded_height = validate_face_image_header(
                    encoded,
                    "image/jpeg",
                )
                self.assertLessEqual(encoded_width, CAMERA_WIDTH)
                self.assertLessEqual(encoded_height, CAMERA_HEIGHT)
                self.assertEqual(
                    (encoded_width, encoded_height),
                    (640, 480) if (width, height) == (640, 480) else (640, 360),
                )
                parser_frame = {
                    "content_type": "image/jpeg",
                    "data": base64.b64encode(encoded).decode("ascii"),
                }
                self.assertEqual(
                    len(parse_face_frames([parser_frame] * 3)),
                    3,
                )
                outputs.append(encoded)
                measured[f"{width}x{height}_{name}"] = len(encoded)

            native_png = cv2.imencode(".png", noisy)[1].tobytes()
            measured[f"{width}x{height}_old_native_png_noise"] = len(native_png)
            if (width, height) == (640, 480):
                self.assertGreater(len(native_png), MAX_FRAME_BYTES)
            if width > 1280 or height > 1280 or width * height > 1280 * 1280:
                with self.assertRaises(InvalidFaceRequest):
                    parse_face_frames(
                        [
                            {
                                "content_type": "image/png",
                                "data": base64.b64encode(native_png).decode("ascii"),
                            }
                        ]
                        * 3
                    )

        parsed = parse_face_frames(
            [
                {
                    "content_type": "image/jpeg",
                    "data": base64.b64encode(frame).decode("ascii"),
                }
                for frame in outputs[:5]
            ]
        )
        self.assertEqual(len(parsed), 5)
        request_payload = {
            "username": "camera-test",
            "nonce": "N" * 43,
            "sequence": ["left", "right", "left"],
            "frames": [
                {
                    "content_type": "image/jpeg",
                    "data": base64.b64encode(frame).decode("ascii"),
                }
                for frame in outputs[:5]
            ],
        }
        request_size = len(
            json.dumps(request_payload, separators=(",", ":")).encode("utf-8")
        )
        self.assertLess(request_size, MAX_FACE_REQUEST_BYTES)
        print(f"CAMERA_JPEG_BYTES={json.dumps(measured, sort_keys=True)}")
        print(f"CAMERA_FIVE_FRAME_JSON_BYTES={request_size}")

    def test_native_png_strategy_fails_frame_byte_limit_for_noisy_640x480(self):
        try:
            import cv2
            import numpy as np
        except ImportError:
            self.skipTest("OpenCV is optional and is not installed.")
        frame = np.random.default_rng(42).integers(
            0,
            256,
            (480, 640, 3),
            dtype=np.uint8,
        )
        native_png = cv2.imencode(".png", frame)[1].tobytes()
        self.assertGreater(len(native_png), MAX_FRAME_BYTES)
        with self.assertRaises(InvalidFaceRequest):
            parse_face_frames(
                [
                    {
                        "content_type": "image/png",
                        "data": base64.b64encode(native_png).decode("ascii"),
                    }
                ]
                * 3
            )

    def test_native_1920x1080_png_header_is_rejected_by_existing_parser(self):
        import struct

        png = (
            b"\x89PNG\r\n\x1a\n"
            + (13).to_bytes(4, "big")
            + b"IHDR"
            + struct.pack(">II", 1920, 1080)
            + b"\x08\x02\x00\x00\x00"
        )
        encoded = base64.b64encode(png).decode("ascii")
        with self.assertRaises(InvalidFaceRequest):
            parse_face_frames(
                [{"content_type": "image/png", "data": encoded}] * 3
            )

    def test_preview_image_owns_pixels_after_source_buffer_changes(self):
        source = bytearray(FakeCamera().capture_frames()[1])
        image = _owned_preview_image(source)
        original_pixel = image.pixel(0, 0)
        source[:] = b"\x00" * len(source)
        self.assertEqual(image.pixel(0, 0), original_pixel)

    def test_camera_index_is_configurable_and_defaults_to_zero(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("INSIGHTER_CAMERA_INDEX", None)
            self.assertEqual(OpenCVCamera()._camera_index(), 0)
        with patch.dict(os.environ, {"INSIGHTER_CAMERA_INDEX": "2"}):
            self.assertEqual(OpenCVCamera()._camera_index(), 2)
        self.assertEqual(OpenCVCamera(3)._camera_index(), 3)
        with patch.dict(os.environ, {"INSIGHTER_CAMERA_INDEX": "-1"}):
            with self.assertRaises(CameraError):
                OpenCVCamera()._camera_index()


class FaceApiClientTests(unittest.TestCase):
    @staticmethod
    def _response(status, payload):
        response = Mock()
        response.status_code = status
        response.headers = {}
        response.json.return_value = payload
        response.text = ""
        return response

    def test_face_login_uses_challenge_frames_and_establishes_role(self):
        client = ApiClient()
        camera_frames = FakeCamera().capture_frames()
        request = Mock(
            side_effect=[
                self._response(200, {"csrf_token": "csrf-before"}),
                self._response(
                    200,
                    {
                        "nonce": "single-use-nonce",
                        "sequence": ["left", "right", "left"],
                    },
                ),
                self._response(200, {"authenticated": True}),
                self._response(200, {"csrf_token": "csrf-after"}),
                self._response(200, {"username": "manager", "role": "management"}),
            ]
        )
        with (
            patch.object(api_client, "BASE_URL", "https://backend.invalid"),
            patch.object(client.session, "request", request),
        ):
            self.assertTrue(client.face_login("manager", camera_frames))

        self.assertEqual(client.username, "manager")
        self.assertEqual(client.role, "management")
        self.assertEqual(client.auth_method, "face")
        challenge_call = request.call_args_list[1]
        self.assertEqual(challenge_call.args[:2], ("POST", "https://backend.invalid/api/face/challenge"))
        self.assertEqual(challenge_call.kwargs["json"], {"username": "manager"})
        login_call = request.call_args_list[2]
        self.assertEqual(login_call.args[:2], ("POST", "https://backend.invalid/api/face/login"))
        payload = login_call.kwargs["json"]
        self.assertEqual(payload["nonce"], "single-use-nonce")
        self.assertEqual(payload["sequence"], ["left", "right", "left"])
        self.assertEqual(
            [base64.b64decode(frame["data"]) for frame in payload["frames"]],
            list(camera_frames),
        )
        self.assertEqual(login_call.kwargs["headers"]["X-CSRF-Token"], "csrf-before")

    def test_face_challenge_route_uses_extended_read_timeout(self):
        client = ApiClient()
        client._csrf_token = "csrf"
        request = Mock(
            return_value=self._response(
                200,
                {"nonce": "nonce", "sequence": ["left", "right", "left"]},
            )
        )
        with (
            patch.dict(
                os.environ,
                {
                    "INSIGHTER_API_CONNECT_TIMEOUT": "3",
                    "INSIGHTER_API_READ_TIMEOUT": "5",
                    "INSIGHTER_API_FACE_READ_TIMEOUT": "20",
                },
                clear=True,
            ),
            patch.object(api_client, "BASE_URL", "https://backend.invalid"),
            patch.object(client.session, "request", request),
        ):
            client.begin_face_login("synthetic-user")

        self.assertEqual(request.call_args.args[1], "https://backend.invalid/api/face/challenge")
        self.assertEqual(request.call_args.kwargs["timeout"], (3.0, 20.0))

    def test_face_login_route_uses_extended_read_timeout(self):
        client = ApiClient()
        client._csrf_token = "csrf"
        request = Mock(
            side_effect=[
                self._response(200, {"authenticated": True}),
                self._response(200, {"csrf_token": "csrf-after"}),
                self._response(200, {"username": "synthetic-user", "role": "user"}),
            ]
        )
        with (
            patch.dict(
                os.environ,
                {
                    "INSIGHTER_API_CONNECT_TIMEOUT": "3",
                    "INSIGHTER_API_READ_TIMEOUT": "5",
                    "INSIGHTER_API_FACE_READ_TIMEOUT": "20",
                },
                clear=True,
            ),
            patch.object(api_client, "BASE_URL", "https://backend.invalid"),
            patch.object(client.session, "request", request),
        ):
            client.face_login(
                "synthetic-user",
                (b"frame-1", b"frame-2", b"frame-3", b"frame-4"),
                {"nonce": "nonce", "sequence": ["left", "right", "left"]},
            )

        login_call = request.call_args_list[0]
        self.assertEqual(login_call.args[1], "https://backend.invalid/api/face/login")
        self.assertEqual(login_call.kwargs["timeout"], (3.0, 20.0))

    def test_face_enrollment_route_uses_extended_read_timeout(self):
        client = ApiClient()
        client._csrf_token = "csrf"
        request = Mock(return_value=self._response(200, {"enrolled": True}))
        with (
            patch.dict(
                os.environ,
                {
                    "INSIGHTER_API_CONNECT_TIMEOUT": "3",
                    "INSIGHTER_API_READ_TIMEOUT": "5",
                    "INSIGHTER_API_FACE_READ_TIMEOUT": "20",
                },
                clear=True,
            ),
            patch.object(api_client, "BASE_URL", "https://backend.invalid"),
            patch.object(client.session, "request", request),
        ):
            client.enroll_face_template(
                (b"frame-1", b"frame-2", b"frame-3", b"frame-4"),
                "synthetic-password",
            )

        self.assertEqual(request.call_args.args[1], "https://backend.invalid/api/face/enroll")
        self.assertEqual(request.call_args.kwargs["timeout"], (3.0, 20.0))

    def test_face_template_deletion_route_uses_extended_read_timeout(self):
        client = ApiClient()
        client._csrf_token = "csrf"
        request = Mock(return_value=self._response(200, {"deleted": True}))
        with (
            patch.dict(
                os.environ,
                {
                    "INSIGHTER_API_CONNECT_TIMEOUT": "3",
                    "INSIGHTER_API_READ_TIMEOUT": "5",
                    "INSIGHTER_API_FACE_READ_TIMEOUT": "20",
                },
                clear=True,
            ),
            patch.object(api_client, "BASE_URL", "https://backend.invalid"),
            patch.object(client.session, "request", request),
        ):
            self.assertTrue(client.delete_face_template("synthetic-password"))

        self.assertEqual(request.call_args.args[1], "https://backend.invalid/api/face/template")
        self.assertEqual(request.call_args.kwargs["timeout"], (3.0, 20.0))

    def test_face_login_marks_camera_jpeg_frames_with_jpeg_content_type(self):
        client = ApiClient()
        client._csrf_token = "csrf"
        request = Mock(
            return_value=self._response(200, {"authenticated": False})
        )
        jpeg = b"\xff\xd8synthetic-jpeg"
        with (
            patch.object(api_client, "BASE_URL", "https://backend.invalid"),
            patch.object(client.session, "request", request),
        ):
            with self.assertRaises(ApiError):
                client.face_login(
                    "manager",
                    (jpeg, jpeg, jpeg),
                    {"nonce": "nonce", "sequence": ["left", "right", "left"]},
                )
        payload = request.call_args.kwargs["json"]
        self.assertEqual(
            [frame["content_type"] for frame in payload["frames"]],
            ["image/jpeg"] * 3,
        )
        self.assertEqual(
            [base64.b64decode(frame["data"]) for frame in payload["frames"]],
            [jpeg] * 3,
        )

    def test_face_availability_comes_from_backend_feature_report(self):
        client = ApiClient()
        request = Mock(
            return_value=self._response(200, {"face_login": True})
        )
        with (
            patch.object(api_client, "BASE_URL", "https://backend.invalid"),
            patch.object(client.session, "request", request),
        ):
            self.assertTrue(client.get_face_login_enabled())
        self.assertEqual(
            request.call_args.args[:2],
            ("GET", "https://backend.invalid/api/features"),
        )

    def test_face_api_errors_are_generic(self):
        client = ApiClient()
        client._csrf_token = "csrf"
        request = Mock(return_value=self._response(404, {"error": "Not found."}))
        with (
            patch.object(api_client, "BASE_URL", "https://backend.invalid"),
            patch.object(client.session, "request", request),
        ):
            with self.assertRaises(ApiError) as raised:
                client.face_login("manager", FakeCamera().capture_frames())
        self.assertEqual(raised.exception.message, "Face authentication is unavailable.")

    def test_invalid_face_challenge_shape_is_reported_as_api_error(self):
        client = ApiClient()
        request = Mock(
            side_effect=[
                self._response(200, {"csrf_token": "csrf"}),
                self._response(200, []),
            ]
        )
        with (
            patch.object(api_client, "BASE_URL", "https://backend.invalid"),
            patch.object(client.session, "request", request),
        ):
            with self.assertRaises(ApiError) as raised:
                client.face_login("manager", FakeCamera().capture_frames())
        self.assertTrue(raised.exception.is_unexpected_response)

    def test_enrollment_and_deletion_use_step_up_contracts(self):
        client = ApiClient()
        client._csrf_token = "csrf"
        request = Mock(
            side_effect=[
                self._response(200, {"enrolled": True}),
                self._response(200, {"deleted": True}),
            ]
        )
        with (
            patch.object(api_client, "BASE_URL", "https://backend.invalid"),
            patch.object(client.session, "request", request),
        ):
            self.assertTrue(
                client.enroll_face_template(FakeCamera().capture_frames(), "current-password")
            )
            self.assertTrue(client.delete_face_template("current-password"))

        enrollment = request.call_args_list[0]
        self.assertEqual(enrollment.args[:2], ("POST", "https://backend.invalid/api/face/enroll"))
        self.assertTrue(enrollment.kwargs["json"]["consent"])
        self.assertEqual(enrollment.kwargs["json"]["password"], "current-password")
        deletion = request.call_args_list[1]
        self.assertEqual(deletion.args[:2], ("DELETE", "https://backend.invalid/api/face/template"))
        self.assertEqual(deletion.kwargs["json"], {"password": "current-password"})


class FaceDesktopUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt_app = QApplication.instance() or QApplication([])

    def test_login_window_uses_injected_camera_asynchronously(self):
        camera = FakeCamera()
        with patch("desktop_app.login_window.run_async") as feature_request:
            window = LoginWindow(camera=camera)
            feature_request.call_args.args[1](True)
        window.username_input.setText("manager")
        completed = []
        window.login_succeeded.connect(completed.append)
        with (
            patch("desktop_app.login_window.run_async") as run_async,
            patch.object(
                window.client,
                "begin_face_login",
                return_value={
                    "nonce": "single-use-nonce",
                    "sequence": ["left", "right", "left"],
                },
            ),
            patch.object(window.client, "face_login", return_value=True) as face_login,
        ):
            window._attempt_face_login()
            challenge_worker = run_async.call_args.args[0]
            challenge_succeeded = run_async.call_args.args[1]
            self.assertFalse(window.login_btn.isEnabled())
            self.assertFalse(window.face_login_btn.isEnabled())
            challenge = {
                "nonce": "single-use-nonce",
                "sequence": ["left", "right", "left"],
            }
            challenge_worker()
            with patch(
                "desktop_app.login_window.capture_camera_frames",
                return_value=camera.capture_frames(
                    prompts=("left", "right", "left", "forward")
                ),
            ) as capture:
                challenge_succeeded(challenge)
            worker = run_async.call_args.args[0]
            succeeded = run_async.call_args.args[1]
            result = worker()
        self.assertTrue(result)
        capture.assert_called_once()
        self.assertEqual(
            capture.call_args.args[1],
            (
                "Turn your face toward the left side of the preview",
                "Turn your face toward the right side of the preview",
                "Turn your face toward the left side of the preview",
                "Look forward",
            ),
        )
        face_login.assert_called_once_with(
            "manager",
            camera.capture_frames(prompts=("left", "right", "left", "forward")),
            challenge,
        )
        succeeded(result)
        self.assertEqual(completed, [window.client])
        self.assertTrue(window.face_login_btn.isEnabled())
        window.close()

    def test_camera_capture_failures_are_reported_without_starting_requests(self):
        class UnavailableCamera:
            def capture_frames(self, prompts=None):
                raise CameraError("device unavailable")

        with patch("desktop_app.login_window.run_async") as feature_request:
            window = LoginWindow(camera=UnavailableCamera())
            feature_request.call_args.args[1](True)
        window.username_input.setText("manager")
        with patch("desktop_app.login_window.run_async") as run_async:
            window._attempt_face_login()
            challenge_success = run_async.call_args.args[1]
            with patch(
                "desktop_app.login_window.capture_camera_frames",
                side_effect=CameraError(
                    "Camera unavailable. Connect a camera and check Windows camera privacy settings."
                ),
            ):
                challenge_success(
                    {"nonce": "nonce", "sequence": ["left", "right", "left"]}
                )
        self.assertEqual(
            window.error_label.text(),
            "Camera unavailable. Connect a camera and check Windows camera privacy settings.",
        )
        self.assertTrue(window.login_btn.isEnabled())
        self.assertTrue(window.face_login_btn.isEnabled())
        window.close()

    def test_face_button_is_backend_gated_and_password_path_stays_visible(self):
        factory = Mock(return_value=FakeCamera())
        with patch("desktop_app.login_window.run_async") as run_async:
            window = LoginWindow(camera_factory=factory)
            feature_loaded = run_async.call_args.args[1]
            self.assertTrue(window.face_login_btn.isHidden())
            self.assertFalse(window.login_btn.isHidden())
            self.assertTrue(window.login_btn.isEnabled())
            self.assertEqual(window.height(), 480)
            feature_loaded(False)
            self.assertTrue(window.face_login_btn.isHidden())
            self.assertEqual(window.height(), 480)
            feature_loaded(True)
            self.assertFalse(window.face_login_btn.isHidden())
            self.assertEqual(window.height(), 520)
            self.assertFalse(window.login_btn.isHidden())
            self.assertTrue(window.login_btn.isEnabled())
            factory.assert_not_called()
        window.close()

    def test_password_sign_in_action_is_unchanged_and_always_available(self):
        with patch("desktop_app.login_window.run_async") as feature_request:
            window = LoginWindow()
            feature_request.call_args.args[1](False)
        window.username_input.setText("manager")
        window.password_input.setText("manager123")
        with (
            patch("desktop_app.login_window.run_async") as run_async,
            patch.object(window.client, "login", return_value=True) as login,
        ):
            window._attempt_login()
            self.assertTrue(run_async.call_args.args[0]())
            run_async.call_args.args[1](True)
        login.assert_called_once_with("manager", "manager123")
        self.assertFalse(window.login_btn.isHidden())
        self.assertTrue(window.login_btn.isEnabled())
        window.close()

    def test_face_failures_have_one_generic_message_and_keep_password_path(self):
        with patch("desktop_app.login_window.run_async") as feature_request:
            window = LoginWindow()
            feature_request.call_args.args[1](True)
        window._face_attempt = True
        window._login_failed(ApiError(429, "different server detail"))
        message = window.error_label.text()
        self.assertEqual(
            message,
            "Face sign-in failed. You can use password sign-in below.",
        )
        self.assertFalse(window.login_btn.isHidden())
        self.assertTrue(window.login_btn.isEnabled())
        window._face_attempt = True
        window._login_failed(ApiError(401, "another detail"))
        self.assertEqual(window.error_label.text(), message)
        window.close()

    def test_real_camera_factory_is_not_called_until_explicit_face_action(self):
        factory = Mock(return_value=FakeCamera())
        with patch("desktop_app.login_window.run_async") as feature_request:
            window = LoginWindow(camera_factory=factory)
            feature_request.call_args.args[1](True)
        factory.assert_not_called()
        window.username_input.setText("manager")
        with patch("desktop_app.login_window.run_async") as run_async:
            window._attempt_face_login()
            factory.assert_not_called()
            challenge_succeeded = run_async.call_args.args[1]
            with patch(
                "desktop_app.login_window.capture_camera_frames",
                return_value=FakeCamera().capture_frames(
                    prompts=("left", "right", "left", "forward")
                ),
            ):
                challenge_succeeded(
                    {"nonce": "nonce", "sequence": ["left", "right", "left"]}
                )
        factory.assert_called_once_with()
        window.close()

    def test_login_face_button_captures_with_real_opencv_provider_through_dialog(self):
        challenge = {
            "nonce": "login-dialog-nonce",
            "sequence": ["left", "right", "left"],
        }

        class Capture:
            def __init__(self):
                self.released = False

            def set(self, *_args):
                return True

            def isOpened(self):
                return True

            def read(self):
                return True, _SyntheticCameraFrame()

            def release(self):
                self.released = True

        capture = Capture()
        cv2 = _CameraCv2Stub(capture, _test_jpeg_bytes())
        factory = Mock(return_value=OpenCVCamera())
        calls = []

        def fake_run_async(worker, succeeded, failed, **_kwargs):
            calls.append((worker, succeeded, failed))

        with patch("desktop_app.login_window.run_async", side_effect=fake_run_async):
            window = LoginWindow(camera_factory=factory)
            calls[0][1](True)
            self.assertFalse(window.face_login_btn.isHidden())
            window.username_input.setText("camera-user")
            window.client.begin_face_login = Mock(return_value=challenge)
            window.client.face_login = Mock(return_value=True)
            self.assertEqual(len(calls), 1)

            window._attempt_face_login()
            self.assertEqual(len(calls), 2)
            self.assertIs(calls[1][0](), challenge)
            with self.assertRaisesRegex(
                CameraError,
                "requires the interactive camera dialog",
            ):
                OpenCVCamera().capture_frames(prompts=("left",))

            click_timer = QTimer()

            def click_capture_when_ready():
                for widget in QApplication.topLevelWidgets():
                    if (
                        isinstance(widget, CameraCaptureDialog)
                        and widget.capture_button.isEnabled()
                    ):
                        widget.capture_button.click()

            click_timer.timeout.connect(click_capture_when_ready)
            click_timer.start(10)
            try:
                with patch.dict(sys.modules, {"cv2": cv2}):
                    calls[1][1](challenge)
            finally:
                click_timer.stop()

            self.assertEqual(len(calls), 3)
            self.assertTrue(calls[2][0]())
            calls[2][1](True)

        factory.assert_called_once_with()
        window.client.face_login.assert_called_once()
        captured_frames = window.client.face_login.call_args.args[1]
        self.assertEqual(len(captured_frames), 4)
        self.assertTrue(all(frame.startswith(b"\xff\xd8") for frame in captured_frames))
        self.assertTrue(capture.released)
        window.close()

    def test_opencv_camera_releases_device_on_cancel_and_capture_exception(self):
        for failure in (
            CameraError("cancelled"),
            RuntimeError("capture loop failed"),
        ):
            capture = Mock()
            capture.isOpened.return_value = True
            cv2 = Mock()
            cv2.VideoCapture.return_value = capture
            with (
                patch.dict(sys.modules, {"cv2": cv2}),
                patch.object(
                    OpenCVCamera,
                    "_capture_frames",
                    side_effect=failure,
                ),
            ):
                with self.assertRaises(CameraError):
                    OpenCVCamera().capture_frames(
                        prompts=("left", "forward"),
                        on_preview=Mock(),
                        on_frame_captured=Mock(),
                        capture_event=threading.Event(),
                        cancel_event=threading.Event(),
                        on_camera_opened=Mock(),
                        on_camera_handle=Mock(),
                    )
            capture.release.assert_called_once_with()
            cv2.imshow.assert_not_called()
            cv2.waitKey.assert_not_called()

    def test_opencv_camera_requests_bounded_capture_dimensions_and_index(self):
        capture = Mock()
        capture.isOpened.return_value = True
        cv2 = Mock()
        cv2.CAP_PROP_FRAME_WIDTH = 3
        cv2.CAP_PROP_FRAME_HEIGHT = 4
        cv2.CAP_DSHOW = 700
        cv2.VideoCapture.return_value = capture
        on_handle = Mock()
        with (
            patch.dict(sys.modules, {"cv2": cv2}),
            patch.object(
                OpenCVCamera,
                "_capture_frames",
                return_value=(b"\xff\xd8jpg",) * 4,
            ),
        ):
            result = OpenCVCamera().capture_frames(
                prompts=("forward", "left", "right", "forward"),
                on_preview=Mock(),
                on_frame_captured=Mock(),
                capture_event=threading.Event(),
                cancel_event=threading.Event(),
                on_camera_opened=Mock(),
                on_camera_handle=on_handle,
            )
        self.assertEqual(result, (b"\xff\xd8jpg",) * 4)
        cv2.VideoCapture.assert_called_once_with(0, 700)
        self.assertEqual(
            capture.set.call_args_list,
            [call(3, CAMERA_WIDTH), call(4, CAMERA_HEIGHT)],
        )
        on_handle.assert_called_once()
        capture.release.assert_called_once_with()

        with (
            patch.dict(os.environ, {"INSIGHTER_CAMERA_INDEX": "2"}),
            patch.dict(sys.modules, {"cv2": cv2}),
            patch.object(
                OpenCVCamera,
                "_capture_frames",
                return_value=(b"\xff\xd8jpg",) * 3,
            ),
        ):
            OpenCVCamera().capture_frames(
                prompts=("left", "right", "forward"),
                on_preview=Mock(),
                on_frame_captured=Mock(),
                capture_event=threading.Event(),
                cancel_event=threading.Event(),
                on_camera_opened=Mock(),
                on_camera_handle=Mock(),
            )
        self.assertEqual(cv2.VideoCapture.call_args.args[0], 2)

    def test_camera_capture_keeps_qt_event_loop_live_during_capture(self):
        camera = FakeCamera()
        dialog = CameraCaptureDialog(camera, ("left", "right", "forward"))
        timer_ticks = []
        tick_timer = QTimer(dialog)
        tick_timer.timeout.connect(lambda: timer_ticks.append(1))
        tick_timer.start(5)
        advance_timer = QTimer(dialog)
        advance_timer.timeout.connect(dialog.capture_button.click)
        advance_timer.start(35)
        self.assertEqual(dialog.exec(), QDialog.DialogCode.Accepted)
        tick_timer.stop()
        advance_timer.stop()
        self.assertGreaterEqual(len(timer_ticks), 3)
        self.assertEqual(len(dialog.frames), 3)
        self.assertTrue(camera.closed)
        self.assertTrue(dialog._thread.daemon)

    def test_camera_capture_can_cancel_and_releases_provider(self):
        camera = FakeCamera()
        dialog = CameraCaptureDialog(camera, ("left", "right", "forward"))
        QTimer.singleShot(60, dialog.cancel_button.click)
        self.assertNotEqual(dialog.exec(), QDialog.DialogCode.Accepted)
        self.assertEqual(dialog.error_message, "Camera capture was cancelled.")
        self.assertTrue(dialog._thread.daemon)
        deadline = time.monotonic() + 1
        while not camera.closed and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(camera.closed)

    def test_normal_opencv_cancel_releases_from_capture_worker(self):
        release_read = threading.Event()
        read_started = threading.Event()
        release_threads = []
        jpeg = _test_jpeg_bytes()

        class Frame:
            shape = (480, 640, 3)

        class Capture:
            def set(self, *_args):
                return True

            def isOpened(self):
                return True

            def read(self):
                read_started.set()
                release_read.wait(1)
                return True, Frame()

            def release(self):
                release_threads.append(threading.get_ident())
                released.set()

        cv2 = _CameraCv2Stub(Capture(), jpeg)
        with patch.dict(sys.modules, {"cv2": cv2}):
            dialog = CameraCaptureDialog(OpenCVCamera(), ("forward",))
            cancel_timer = QTimer()
            released = threading.Event()

            def cancel_when_read_starts():
                if read_started.is_set():
                    cancel_timer.stop()
                    dialog.reject()
                    threading.Timer(0.1, release_read.set).start()

            cancel_timer.timeout.connect(cancel_when_read_starts)
            cancel_timer.start(5)
            self.assertNotEqual(dialog.exec(), QDialog.DialogCode.Accepted)
            self.assertTrue(released.wait(1))

        self.assertEqual(len(release_threads), 1)
        self.assertEqual(release_threads[0], dialog._thread.ident)
        self.assertNotEqual(release_threads[0], threading.get_ident())

    def test_stuck_read_uses_second_release_only_after_grace_period(self):
        grace_seconds = 2
        self.assertEqual(CAMERA_RELEASE_GRACE_SECONDS, grace_seconds)
        read_started = threading.Event()
        release_event = threading.Event()
        release_details = []
        cancel_time = []

        class StuckRead:
            def capture_frames(
                self,
                prompts=None,
                *,
                on_camera_handle=None,
                on_camera_opened=None,
                read_in_progress=None,
                cancel_event=None,
                **_kwargs,
            ):
                def release():
                    release_details.append(
                        (time.monotonic(), threading.get_ident())
                    )
                    release_event.set()

                on_camera_handle(release)
                on_camera_opened()
                read_in_progress.set()
                read_started.set()
                release_event.wait()
                read_in_progress.clear()
                raise CameraError("Camera capture was cancelled.")

        dialog = CameraCaptureDialog(StuckRead(), ("forward",))
        app = QApplication.instance()
        dialog.show()

        def cancel_dialog():
            cancel_time.append(time.monotonic())
            dialog.reject()

        QTimer.singleShot(50, cancel_dialog)
        QTimer.singleShot(100, app.quit)
        started = time.monotonic()
        app.exec()
        self.assertTrue(read_started.wait(0.5))
        self.assertFalse(release_event.wait(0.1))
        self.assertTrue(release_event.wait(grace_seconds + 0.75))
        elapsed = release_details[0][0] - cancel_time[0]
        self.assertGreaterEqual(elapsed, grace_seconds - 0.05)
        self.assertLess(time.monotonic() - started, grace_seconds + 1.5)
        self.assertNotEqual(release_details[0][1], dialog._thread.ident)
        dialog._thread.join(timeout=0.5)
        self.assertFalse(dialog._thread.is_alive())

    def test_capture_worker_reports_exception_without_unhandled_thread_error(self):
        thread_errors = []

        class FailingCamera:
            closed = False

            def capture_frames(self, **_kwargs):
                raise RuntimeError("synthetic capture failure")

            def close(self):
                self.closed = True

        camera = FailingCamera()
        dialog = CameraCaptureDialog(camera, ("forward",))
        with patch.object(
            threading,
            "excepthook",
            side_effect=thread_errors.append,
        ):
            self.assertNotEqual(dialog.exec(), QDialog.DialogCode.Accepted)
        self.assertEqual(dialog.error_message, "synthetic capture failure")
        self.assertEqual(thread_errors, [])
        self.assertTrue(camera.closed)

    def test_worker_finishing_after_dialog_deletion_cannot_emit_to_dead_receiver(self):
        capture_started = threading.Event()
        allow_finish = threading.Event()
        worker_finished = threading.Event()
        received = []

        class LateCamera:
            def capture_frames(
                self,
                *,
                on_preview,
                on_frame_captured,
                on_camera_opened,
                **_kwargs,
            ):
                capture_started.set()
                allow_finish.wait()
                on_camera_opened()
                on_preview(b"late-preview")
                on_frame_captured(1)
                return (b"frame",)

            def close(self):
                worker_finished.set()

        dialog = CameraCaptureDialog(LateCamera(), ("forward",))
        dialog._signals.preview_ready.connect(lambda _frame: received.append("preview"))
        dialog._signals.camera_opened.connect(lambda: received.append("opened"))
        dialog._signals.frame_captured.connect(lambda _count: received.append("frame"))
        dialog._signals.completed.connect(lambda *_args: received.append("completed"))
        dialog.show()
        self.assertTrue(capture_started.wait(0.5))
        control = dialog._control
        worker = dialog._thread
        dialog.close()
        sip.delete(dialog)
        allow_finish.set()
        self.assertTrue(worker_finished.wait(0.5))
        deadline = time.monotonic() + 0.5
        while not control.worker_finished.wait(0.01) and time.monotonic() < deadline:
            pass
        QApplication.processEvents()
        self.assertEqual(received, [])
        self.assertTrue(control.worker_finished.is_set())
        worker.join(timeout=0.5)
        self.assertFalse(worker.is_alive())

    def test_hung_open_is_abandoned_and_qt_application_quits(self):
        open_started = threading.Event()

        class NeverOpens:
            def capture_frames(
                self,
                prompts=None,
                *,
                on_preview=None,
                on_frame_captured=None,
                capture_event=None,
                cancel_event=None,
                on_camera_opened=None,
                on_camera_handle=None,
                read_in_progress=None,
            ):
                open_started.set()
                threading.Event().wait()

        dialog = CameraCaptureDialog(NeverOpens(), ("forward",))
        app = QApplication.instance()
        with patch(
            "desktop_app.camera_capture_dialog.CAMERA_OPEN_TIMEOUT_MS",
            50,
        ):
            dialog.show()
            QTimer.singleShot(100, app.quit)
            started = time.monotonic()
            app.exec()
            elapsed = time.monotonic() - started
        self.assertTrue(open_started.wait(0.1))
        self.assertLess(elapsed, 1)
        self.assertTrue(dialog._thread.daemon)
        self.assertIn("10 seconds", dialog.error_message)
        self.assertIsNone(dialog._control._release)

    def test_hung_read_releases_handle_and_qt_application_quits(self):
        read_started = threading.Event()
        released = threading.Event()

        class NeverReads:
            def capture_frames(
                self,
                prompts=None,
                *,
                on_preview=None,
                on_frame_captured=None,
                capture_event=None,
                cancel_event=None,
                on_camera_opened=None,
                on_camera_handle=None,
                read_in_progress=None,
            ):
                on_camera_handle(released.set)
                on_camera_opened()
                read_in_progress.set()
                read_started.set()
                released.wait()
                read_in_progress.clear()
                raise CameraError("Camera capture was cancelled.")

        dialog = CameraCaptureDialog(NeverReads(), ("forward",))
        app = QApplication.instance()
        dialog.show()
        QTimer.singleShot(50, dialog.close)
        QTimer.singleShot(100, app.quit)
        started = time.monotonic()
        app.exec()
        elapsed = time.monotonic() - started
        self.assertTrue(read_started.wait(0.1))
        self.assertFalse(released.wait(0.1))
        self.assertTrue(released.wait(CAMERA_RELEASE_GRACE_SECONDS + 0.75))
        self.assertLess(elapsed, 1)
        self.assertTrue(dialog._thread.daemon)
        self.assertNotEqual(dialog.result(), QDialog.DialogCode.Accepted)

    def test_naive_unbounded_join_cannot_meet_50ms_close_budget(self):
        blocking = threading.Event()
        capture_thread = threading.Thread(target=blocking.wait, daemon=True)
        capture_thread.start()
        joined = threading.Event()
        threading.Thread(
            target=lambda: (capture_thread.join(), joined.set()),
            daemon=True,
        ).start()
        self.assertFalse(joined.wait(0.05))
        blocking.set()
        capture_thread.join(timeout=0.5)

    def test_login_close_releases_an_injected_camera_provider(self):
        camera = Mock()
        with patch("desktop_app.login_window.run_async") as feature_request:
            window = LoginWindow(camera=camera)
            feature_request.call_args.args[1](False)
        window.close()
        camera.close.assert_called_once_with()

    def test_face_frames_are_never_written_to_disk(self):
        client = ApiClient()
        client._csrf_token = "csrf"
        request = Mock(
            side_effect=[
                FaceApiClientTests._response(
                    200,
                    {"nonce": "nonce", "sequence": ["left", "right", "left"]},
                ),
                FaceApiClientTests._response(200, {"authenticated": False}),
            ]
        )
        frames = FakeCamera().capture_frames()
        cv2_stub = Mock()
        cv2_stub.imwrite.side_effect = AssertionError("OpenCV disk write")
        with tempfile.TemporaryDirectory(prefix="face-no-disk-") as directory:
            path = Path(directory)
            initial_listing = set(path.iterdir())
            with (
                patch.object(api_client, "BASE_URL", "https://backend.invalid"),
                patch.object(client.session, "request", request),
                patch.object(
                    builtins,
                    "open",
                    side_effect=AssertionError("disk write"),
                ),
                patch.object(
                    Path,
                    "write_bytes",
                    side_effect=AssertionError("disk write"),
                ),
                patch.object(
                    tempfile,
                    "TemporaryFile",
                    side_effect=AssertionError("temp file"),
                ),
                patch.object(
                    tempfile,
                    "NamedTemporaryFile",
                    side_effect=AssertionError("temp file"),
                ),
                patch.object(
                    tempfile,
                    "TemporaryDirectory",
                    side_effect=AssertionError("temp directory"),
                ),
                patch.object(
                    tempfile,
                    "mkstemp",
                    side_effect=AssertionError("temp file"),
                ),
                patch.object(
                    tempfile,
                    "mkdtemp",
                    side_effect=AssertionError("temp directory"),
                ),
                patch.dict(sys.modules, {"cv2": cv2_stub}),
            ):
                with self.assertRaises(ApiError):
                    client.face_login(
                        "manager",
                        frames,
                        {
                            "nonce": "nonce",
                            "sequence": ["left", "right", "left"],
                        },
                    )
            cv2_stub.imwrite.assert_not_called()
            self.assertEqual(set(path.iterdir()), initial_listing)
        self.assertEqual(
            [base64.b64decode(item["data"]) for item in request.call_args.kwargs["json"]["frames"]],
            list(frames),
        )

    def test_application_passes_camera_provider_to_both_windows(self):
        from desktop_app.main import InSighterApp

        camera = FakeCamera()
        with patch("desktop_app.main.QApplication"):
            application = InSighterApp(camera=camera)
        with patch("desktop_app.login_window.LoginWindow") as login_class:
            application._show_login()
        login_class.assert_called_once_with(
            camera=camera,
            camera_factory=application.camera_factory,
        )

        client = Mock()
        application.login_window = Mock()
        with patch("desktop_app.main_window.MainWindow") as main_class:
            application._show_main_window(client)
        application.login_window.close.assert_called_once_with()
        main_class.assert_called_once_with(
            client,
            on_logout=application._on_logout,
            camera=camera,
            camera_factory=application.camera_factory,
        )

    def test_face_template_dialog_requires_consent_and_step_up(self):
        camera = FakeCamera()
        client = Mock()
        camera_factory = Mock(return_value=camera)
        dialog = FaceTemplateDialog(client, camera_factory=camera_factory)
        self.assertIn("consent", dialog.consent_checkbox.text().casefold())
        self.assertIn("averages all four", dialog.findChildren(QLabel)[1].text())
        self.assertEqual(
            dialog.password_input.echoMode(),
            QLineEdit.EchoMode.Password,
        )
        camera_factory.assert_not_called()
        dialog._enroll()
        self.assertIn("password", dialog.status_label.text())
        client.enroll_face_template.assert_not_called()

        dialog.password_input.setText("current-password")
        dialog._enroll()
        self.assertIn("Consent", dialog.status_label.text())
        client.enroll_face_template.assert_not_called()

        dialog.consent_checkbox.setChecked(True)
        enrollment_frames = camera.capture_frames(
            prompts=("forward", "left", "right", "forward")
        )
        with (
            patch(
                "desktop_app.face_template_dialog.capture_camera_frames",
                return_value=enrollment_frames,
            ) as capture,
            patch("desktop_app.face_template_dialog.run_async") as run_async,
        ):
            dialog._enroll()
        camera_factory.assert_called_once_with()
        self.assertEqual(len(capture.call_args.args[1]), 4)
        worker = run_async.call_args.args[0]
        succeeded = run_async.call_args.args[1]
        self.assertFalse(dialog.enroll_button.isEnabled())
        self.assertTrue(worker())
        client.enroll_face_template.assert_called_once_with(
            enrollment_frames,
            "current-password",
        )
        succeeded(True)
        self.assertEqual(dialog.status_label.text(), "Face template enrolled.")
        self.assertEqual(dialog.password_input.text(), "")
        self.assertTrue(dialog.enroll_button.isEnabled())
        dialog.password_input.setText("current-password")
        camera_error = (
            "Camera unavailable. Connect a camera and check Windows camera privacy settings."
        )
        with patch(
            "desktop_app.face_template_dialog.capture_camera_frames",
            side_effect=CameraError(camera_error),
        ):
            dialog._enroll()
        self.assertEqual(dialog.status_label.text(), camera_error)
        client.enroll_face_template.assert_called_once()
        dialog.close()

    def test_face_template_deletion_requires_password_and_confirmation(self):
        client = Mock()
        dialog = FaceTemplateDialog(client, camera=FakeCamera())
        dialog.password_input.setText("current-password")
        with (
            patch(
                "desktop_app.face_template_dialog.QMessageBox.question",
                return_value=QMessageBox.StandardButton.No,
            ),
            patch("desktop_app.face_template_dialog.run_async") as run_async,
        ):
            dialog._delete()
            run_async.assert_not_called()

        with (
            patch(
                "desktop_app.face_template_dialog.QMessageBox.question",
                return_value=QMessageBox.StandardButton.Yes,
            ),
            patch("desktop_app.face_template_dialog.run_async") as run_async,
        ):
            dialog._delete()
        worker = run_async.call_args.args[0]
        succeeded = run_async.call_args.args[1]
        self.assertTrue(worker())
        client.delete_face_template.assert_called_once_with("current-password")
        succeeded(False)
        self.assertEqual(dialog.status_label.text(), "No face template was found.")
        dialog.close()

    def test_face_template_settings_are_available_only_for_non_admin_camera_sessions(self):
        for role, auth_method, expected in (
            ("management", "password", True),
            ("management", "face", False),
            ("admin", "password", False),
        ):
            window = MainWindow.__new__(MainWindow)
            QMainWindow.__init__(window)
            window.client = Mock(
                username="user",
                role=role,
                auth_method=auth_method,
            )
            window.camera = FakeCamera()
            window.camera_factory = Mock(return_value=FakeCamera())
            topbar = window._build_topbar()
            button = next(
                (
                    child for child in topbar.findChildren(QPushButton)
                    if child.text() == "Face sign-in"
                ),
                None,
            )
            self.assertEqual(button is not None, expected)
            if button is not None:
                window._face_feature_loaded(True)
                with patch(
                    "desktop_app.main_window.FaceTemplateDialog"
                ) as dialog_class:
                    button.click()
                dialog_class.assert_called_once_with(
                    window.client,
                    camera=window.camera,
                    camera_factory=window.camera_factory,
                    parent=window,
                )
                dialog_class.return_value.exec.assert_called_once_with()
                window.camera_factory.assert_not_called()
            window.close()


if __name__ == "__main__":
    unittest.main()

import base64
import gc
import hashlib
import io
import json
import os
import struct
import tempfile
import time
import unittest
import weakref
from unittest.mock import Mock, patch

import numpy as np

import database
from auth import init_users_table
from face_auth.frames import (
    MAX_FRAME_BYTES,
    InvalidFaceRequest,
    parse_face_frames,
)
from face_auth.matching import EMBEDDING_DIMENSION, ThresholdRegistry
from face_auth.rate_limit import SlidingWindowRateLimiter
from face_auth.store import FaceTemplateStore
from face_auth.types import ModelMetadata as FaceModelMetadata
from test_support import create_test_user, isolate_database, temporary_database_path

isolate_database()

FACE_KEY = "test-dedicated-face-key-at-least-thirty-two-bytes"
FACE_MODEL = FaceModelMetadata(
    "auraface_yunet", "synthetic-test-version", "a" * 64, "CPUExecutionProvider"
)
_PNG_FRAME = (
    b"\x89PNG\r\n\x1a\n"
    + (13).to_bytes(4, "big")
    + b"IHDR"
    + struct.pack(">II", 20, 20)
    + b"synthetic-image-marker"
)
_JPEG_FRAME = (
    b"\xff\xd8"
    + b"\xff\xe0"
    + b"\x00\x02"
    + b"\xff\xc0"
    + b"\x00\x08"
    + b"\x08"
    + struct.pack(">HH", 20, 20)
    + b"\x01"
    + b"\xff\xda"
)
_FRAME_REQUEST = [
    {
        "content_type": "image/png",
        "data": base64.b64encode(_PNG_FRAME).decode("ascii"),
    }
    for _ in range(4)
]


class FakeRecognizer:
    metadata = FACE_MODEL

    def __init__(self):
        self.detect_calls = 0
        self.embed_calls = 0
        self.prompt_sequence = ("left", "right", "left")

    def detect_align(self, frame):
        if frame is None:
            raise AssertionError("Synthetic frame is required.")
        self.detect_calls += 1
        frame_index = min(3, int(frame[0, 0, 0] // 10))
        directions = (*self.prompt_sequence, "neutral")
        direction = directions[frame_index]
        nose_x = {"left": 12.0, "neutral": 15.0, "right": 18.0}[direction]
        landmarks = (
            (10.0, 10.0),
            (20.0, 10.0),
            (nose_x, 15.0),
            (10.0 if direction == "left" else 13.0, 20.0),
            (13.0 if direction == "left" else 20.0, 20.0),
        )
        return (Mock(landmarks=landmarks),)

    def embed(self, _aligned_face):
        if _aligned_face is None:
            raise AssertionError("Synthetic aligned face is required.")
        self.embed_calls += 1
        vector = [0.0] * EMBEDDING_DIMENSION
        vector[0] = 1.0
        return tuple(vector)


class FakeCv2:
    IMREAD_COLOR = 1
    COLOR_BGR2GRAY = 2

    @staticmethod
    def cvtColor(frame, _code):
        if _code != FakeCv2.COLOR_BGR2GRAY:
            raise ValueError("Unexpected synthetic color conversion.")
        return frame[:, :, 0]

    @staticmethod
    def resize(frame, size):
        return np.resize(frame, (size[1], size[0]))

    @staticmethod
    def absdiff(first, second):
        return np.abs(first.astype(np.int16) - second.astype(np.int16))

class SharedAuthenticatedSessionTests(unittest.TestCase):
    def setUp(self):
        self.database_path = temporary_database_path()
        self.previous_database_path = database.DB_PATH
        database.DB_PATH = self.database_path
        init_users_table()
        create_test_user("face-session-admin", "test-password-long-enough-123", "admin")

    def tearDown(self):
        database.DB_PATH = self.previous_database_path
        if os.path.exists(self.database_path):
            os.remove(self.database_path)

    def test_password_login_uses_shared_session_establishment(self):
        from app import app

        with patch("app.establish_authenticated_session") as establish, patch(
            "app.log_action"
        ):
            client = app.test_client()
            csrf_token = client.get("/api/csrf-token").get_json()["csrf_token"]
            response = client.post(
                "/login",
                data={
                    "username": "face-session-admin",
                    "password": "test-password-long-enough-123",
                    "_csrf_token": csrf_token,
                },
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(establish.call_count, 1)
        user = establish.call_args.args[0]
        self.assertEqual(user["username"], "face-session-admin")
        self.assertEqual(user["role"], "admin")


class FaceLoginRouteTests(unittest.TestCase):
    def setUp(self):
        self.database_directory = tempfile.TemporaryDirectory(
            prefix="face-route-test-"
        )
        self.database_path = os.path.join(
            self.database_directory.name,
            "throwaway.sqlite3",
        )
        self.previous_database_path = database.DB_PATH
        database.DB_PATH = self.database_path
        self.environment = patch.dict(
            os.environ,
            {
                "INSIGHTER_FACE_LOGIN": "1",
                "INSIGHTER_FACE_KEY": FACE_KEY,
                "INSIGHTER_FACE_THRESHOLD": "0.9",
            },
        )
        self.environment.start()
        init_users_table()
        self.manager_id = create_test_user(
            "face-session-manager", "test-password-long-enough-123", "management"
        )
        create_test_user(
            "face-other-manager", "test-password-long-enough-456", "management"
        )
        self.admin_id = create_test_user(
            "face-session-admin", "test-password-long-enough-789", "admin"
        )
        import app as app_module

        self.app_module = app_module
        self.app = app_module.app
        self.client = self.app.test_client()
        self.csrf_token = self.client.get("/api/csrf-token").get_json()["csrf_token"]
        self.fake_recognizer = FakeRecognizer()
        self.fake_cv2 = FakeCv2()
        self.original_challenge_limiter = app_module._face_challenge_limiter
        self.original_challenge_ip_limiter = app_module._face_challenge_ip_limiter
        self.original_inference_ip_limiter = app_module._face_inference_ip_limiter
        app_module._face_challenge_limiter = SlidingWindowRateLimiter(60, 60)
        from face_auth.rate_limit import KeyedSlidingWindowRateLimiter

        app_module._face_challenge_ip_limiter = KeyedSlidingWindowRateLimiter(10, 60)
        app_module._face_inference_ip_limiter = KeyedSlidingWindowRateLimiter(5, 60)

    def tearDown(self):
        self.app_module._face_challenge_limiter = self.original_challenge_limiter
        self.app_module._face_challenge_ip_limiter = self.original_challenge_ip_limiter
        self.app_module._face_inference_ip_limiter = self.original_inference_ip_limiter
        self.environment.stop()
        database.DB_PATH = self.previous_database_path
        self.database_directory.cleanup()

    def _runtime_patch(self):
        return patch(
            "app._ensure_face_runtime",
            return_value=(
                self.fake_recognizer,
                ThresholdRegistry(
                    {(FACE_MODEL.model_id, FACE_MODEL.provider): 0.9}
                ),
                FACE_KEY,
            ),
        )

    def _challenge(self, client=None, username="face-session-manager"):
        client = client or self.client
        with self._runtime_patch():
            return client.post(
                "/api/face/challenge",
                json={"username": username},
                headers={"X-CSRF-Token": self.csrf_token},
            )

    def _authenticate_manager_session(self):
        with self.client.session_transaction() as session:
            session["user_id"] = self.manager_id
            session["username"] = "face-session-manager"
            session["role"] = "management"
            session["csrf_token"] = self.csrf_token

    def _login_payload(self, nonce, username="face-session-manager", frames=None):
        nonce_hash = hashlib.sha256(nonce.encode("ascii")).hexdigest()
        connection = database.connect()
        try:
            row = connection.execute(
                "SELECT prompt_sequence FROM face_challenges WHERE nonce_hash = ?",
                (nonce_hash,),
            ).fetchone()
        finally:
            connection.close()
        sequence = json.loads(row[0]) if row else ["left", "right", "left"]
        self.fake_recognizer.prompt_sequence = tuple(sequence)
        return {
            "username": username,
            "nonce": nonce,
            "sequence": sequence,
            "frames": _FRAME_REQUEST if frames is None else frames,
        }

    def test_challenge_stores_the_server_selected_sequence_with_nonce(self):
        challenge = self._challenge()
        payload = challenge.get_json()
        self.assertEqual(challenge.status_code, 200)
        self.assertEqual(len(payload["sequence"]), 3)
        self.assertTrue(set(payload["sequence"]).issubset({"left", "right"}))
        nonce_hash = hashlib.sha256(payload["nonce"].encode("ascii")).hexdigest()
        connection = database.connect()
        try:
            row = connection.execute(
                "SELECT prompt_sequence FROM face_challenges WHERE nonce_hash = ?",
                (nonce_hash,),
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(json.loads(row[0]), payload["sequence"])

    def _verify_with_fake_recognizer(
        self,
        client,
        csrf_token,
        nonce,
        username="face-session-manager",
    ):
        with (
            self._runtime_patch(),
            patch(
                "app._decode_face_frame",
                side_effect=[
                    (np.full((20, 20, 3), index * 10, dtype=np.uint8), self.fake_cv2)
                    for index in range(4)
                ],
            ),
            patch("app.demo_liveness_passes", return_value=True),
        ):
            return client.post(
                "/api/face/login",
                json=self._login_payload(nonce, username=username),
                headers={"X-CSRF-Token": csrf_token},
            )

    def _assert_face_audit_details_are_safe(self):
        connection = database.connect()
        try:
            details = [
                row[0]
                for row in connection.execute(
                    "SELECT detail FROM audit_log WHERE action LIKE 'FACE_%'"
                )
            ]
        finally:
            connection.close()
        for detail in details:
            self.assertRegex(detail, r"^(category=[a-z_]+|method=face)$")

    def test_face_login_uses_shared_session_establishment_and_returns_pass_only(self):
        from auth import establish_authenticated_session

        FaceTemplateStore.from_application_database().save(
            self.manager_id,
            (1.0,) + (0.0,) * (EMBEDDING_DIMENSION - 1),
            FACE_MODEL,
            FACE_KEY,
        )
        challenge = self._challenge()
        self.assertEqual(challenge.status_code, 200)
        nonce = challenge.get_json()["nonce"]
        with (
            self._runtime_patch(),
            patch(
                "app._decode_face_frame",
                side_effect=[
                    (np.full((20, 20, 3), index * 10, dtype=np.uint8), self.fake_cv2)
                    for index in range(4)
                ],
            ),
            patch("app.demo_liveness_passes", return_value=True),
            patch(
                "app.establish_authenticated_session",
                wraps=establish_authenticated_session,
            ) as establish,
        ):
            response = self.client.post(
                "/api/face/login",
                json=self._login_payload(nonce),
                headers={"X-CSRF-Token": self.csrf_token},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"authenticated": True})
        self.assertEqual(establish.call_count, 1)
        self.assertEqual(self.client.get("/api/whoami").status_code, 200)
        connection = database.connect()
        try:
            detail = connection.execute(
                "SELECT detail FROM audit_log WHERE action = 'LOGIN_SUCCESS' "
                "AND detail = 'method=face'"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(detail, "method=face")

    def test_non_ascii_usernames_support_challenge_success_and_failure(self):
        names = ("josé", "ñandú", "李雷")
        for index, username in enumerate(names):
            with self.subTest(username=username):
                user_id = create_test_user(
                    username,
                    f"test-password-unicode-{index}-long-enough",
                    "management",
                )
                store = FaceTemplateStore.from_application_database()
                store.save(
                    user_id,
                    (1.0,) + (0.0,) * (EMBEDDING_DIMENSION - 1),
                    FACE_MODEL,
                    FACE_KEY,
                )

                client = self.app.test_client()
                client.environ_base["REMOTE_ADDR"] = f"192.0.2.{10 + index}"
                csrf_token = client.get("/api/csrf-token").get_json()["csrf_token"]
                with self._runtime_patch():
                    challenge = client.post(
                        "/api/face/challenge",
                        json={"username": username},
                        headers={"X-CSRF-Token": csrf_token},
                    )
                self.assertEqual(challenge.status_code, 200)
                nonce = challenge.get_json()["nonce"]
                with (
                    self._runtime_patch(),
                    patch(
                        "app._decode_face_frame",
                        side_effect=[
                            (np.full((20, 20, 3), frame * 10, dtype=np.uint8), self.fake_cv2)
                            for frame in range(4)
                        ],
                    ),
                    patch("app.demo_liveness_passes", return_value=True),
                ):
                    verified = client.post(
                        "/api/face/login",
                        json=self._login_payload(nonce, username=username),
                        headers={"X-CSRF-Token": csrf_token},
                    )
                self.assertEqual(verified.status_code, 200)
                self.assertEqual(verified.get_json(), {"authenticated": True})

                store.save(
                    user_id,
                    (0.0, 1.0) + (0.0,) * (EMBEDDING_DIMENSION - 2),
                    FACE_MODEL,
                    FACE_KEY,
                )
                failure_client = self.app.test_client()
                failure_client.environ_base["REMOTE_ADDR"] = f"192.0.2.{20 + index}"
                failure_csrf = failure_client.get("/api/csrf-token").get_json()["csrf_token"]
                with self._runtime_patch():
                    failure_challenge = failure_client.post(
                        "/api/face/challenge",
                        json={"username": username},
                        headers={"X-CSRF-Token": failure_csrf},
                    )
                self.assertEqual(failure_challenge.status_code, 200)
                with (
                    self._runtime_patch(),
                    patch(
                        "app._decode_face_frame",
                        side_effect=[
                            (np.full((20, 20, 3), frame * 10, dtype=np.uint8), self.fake_cv2)
                            for frame in range(4)
                        ],
                    ),
                    patch("app.demo_liveness_passes", return_value=True),
                ):
                    rejected = failure_client.post(
                        "/api/face/login",
                        json=self._login_payload(
                            failure_challenge.get_json()["nonce"],
                            username=username,
                        ),
                        headers={"X-CSRF-Token": failure_csrf},
                    )
                self.assertEqual(rejected.status_code, 401)
                self.assertEqual(rejected.get_json(), {"authenticated": False})
        self._assert_face_audit_details_are_safe()

    def test_enrollment_failure_audit_uses_categories_only(self):
        self._authenticate_manager_session()
        responses = []
        with (
            self._runtime_patch(),
            patch(
                "app._face_embedding",
                side_effect=[
                    (None, "frame_variation_failed"),
                    (None, "face_detection_failed"),
                ],
            ),
        ):
            for _ in range(2):
                responses.append(
                    self.client.post(
                        "/api/face/enroll",
                        json={
                            "frames": _FRAME_REQUEST,
                            "password": "test-password-long-enough-123",
                            "consent": True,
                        },
                        headers={"X-CSRF-Token": self.csrf_token},
                    )
                )
        responses.append(
            self.client.post(
                "/api/face/enroll",
                json={
                    "frames": [{"content_type": "image/png", "data": "not-base64"}],
                    "password": "test-password-long-enough-123",
                    "consent": True,
                },
                headers={"X-CSRF-Token": self.csrf_token},
            )
        )
        self.assertTrue(all(response.status_code == 400 for response in responses))
        connection = database.connect()
        try:
            categories = [
                row[0]
                for row in connection.execute(
                    "SELECT detail FROM audit_log "
                    "WHERE action = 'FACE_ENROLLMENT_REJECTED' ORDER BY id"
                )
            ]
        finally:
            connection.close()
        self.assertEqual(
            categories,
            [
                "category=frame_variation_failed",
                "category=face_not_detected",
                "category=invalid_request",
            ],
        )
        self._assert_face_audit_details_are_safe()

    def test_face_login_matches_casefolded_stored_names(self):
        from auth import hash_password

        conn = database.connect()
        try:
            conn.execute(
                "INSERT INTO users (username, password_hash, role, is_active) "
                "VALUES (?, ?, ?, 1)",
                ("José", hash_password("test-password-stored-jose"), "management"),
            )
            conn.execute(
                "INSERT INTO users (username, password_hash, role, is_active) "
                "VALUES (?, ?, ?, 1)",
                ("Admin2", hash_password("test-password-stored-admin"), "management"),
            )
            conn.commit()
        finally:
            conn.close()
        conn = database.connect()
        try:
            user_ids = {
                row[1]: row[0]
                for row in conn.execute(
                    "SELECT id, username FROM users WHERE username IN (?, ?)",
                    ("José", "Admin2"),
                )
            }
        finally:
            conn.close()
        for index, (stored_name, supplied_name) in enumerate(
            (("José", "JOSÉ"), ("Admin2", "admin2"))
        ):
            with self.subTest(stored_name=stored_name):
                FaceTemplateStore.from_application_database().save(
                    user_ids[stored_name],
                    (1.0,) + (0.0,) * (EMBEDDING_DIMENSION - 1),
                    FACE_MODEL,
                    FACE_KEY,
                )
                client = self.app.test_client()
                client.environ_base["REMOTE_ADDR"] = f"192.0.2.{30 + index}"
                csrf_token = client.get("/api/csrf-token").get_json()["csrf_token"]
                with self._runtime_patch():
                    challenge = client.post(
                        "/api/face/challenge",
                        json={"username": supplied_name},
                        headers={"X-CSRF-Token": csrf_token},
                    )
                self.assertEqual(challenge.status_code, 200)
                response = self._verify_with_fake_recognizer(
                    client,
                    csrf_token,
                    challenge.get_json()["nonce"],
                    username=supplied_name,
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json(), {"authenticated": True})

    def test_face_login_unknown_inactive_admin_and_locked_timing_is_comparable(self):
        import auth

        inactive_id = create_test_user(
            "face-timing-inactive",
            "test-password-inactive-long",
            "management",
        )
        create_test_user(
            "face-timing-locked",
            "test-password-locked-long",
            "management",
        )
        connection = database.connect()
        try:
            connection.execute(
                "UPDATE users SET is_active = 0 WHERE id = ?",
                (inactive_id,),
            )
            connection.commit()
        finally:
            connection.close()
        FaceTemplateStore.from_application_database().save(
            self.manager_id,
            (1.0,) + (0.0,) * (EMBEDDING_DIMENSION - 1),
            FACE_MODEL,
            FACE_KEY,
        )
        for _ in range(3):
            auth.record_face_authentication_failure(
                "face-timing-locked",
                client_ip="192.0.2.43",
            )

        cases = [
            ("unknown", "face-unknown-timing", 401),
            ("inactive", "face-timing-inactive", 401),
            ("admin", "face-session-admin", 401),
            ("locked", "face-timing-locked", 401),
            ("real", "face-session-manager", 200),
        ]
        elapsed_ms = {}
        with patch.dict(os.environ, {"INSIGHTER_FACE_MIN_LOGIN_SECONDS": "0.25"}):
            for index, (case_name, username, expected_status) in enumerate(cases):
                client = self.app.test_client()
                client.environ_base["REMOTE_ADDR"] = f"192.0.2.{40 + index}"
                csrf_token = client.get("/api/csrf-token").get_json()["csrf_token"]
                with self._runtime_patch():
                    challenge = client.post(
                        "/api/face/challenge",
                        json={"username": username},
                        headers={"X-CSRF-Token": csrf_token},
                    )
                self.assertEqual(challenge.status_code, 200)
                started = time.perf_counter()
                with (
                    self._runtime_patch(),
                    patch(
                        "app._decode_face_frame",
                        side_effect=[
                            (np.full((20, 20, 3), frame * 10, dtype=np.uint8), self.fake_cv2)
                            for frame in range(4)
                        ],
                    ),
                    patch("app.demo_liveness_passes", return_value=True),
                ):
                    self.fake_recognizer.detect_calls = 0
                    self.fake_recognizer.embed_calls = 0
                    response = client.post(
                        "/api/face/login",
                        json=self._login_payload(
                            challenge.get_json()["nonce"],
                            username=username,
                        ),
                        headers={"X-CSRF-Token": csrf_token},
                    )
                elapsed_ms[case_name] = (time.perf_counter() - started) * 1000
                self.assertEqual(response.status_code, expected_status)
                self.assertGreaterEqual(elapsed_ms[case_name], 240)
                self.assertEqual(self.fake_recognizer.detect_calls, 4)
                self.assertEqual(self.fake_recognizer.embed_calls, 4)

        self.assertLess(max(elapsed_ms.values()) - min(elapsed_ms.values()), 200)
        print(
            "SYNTHETIC_FACE_TIMINGS_NOT_EVIDENCE_MS "
            + ", ".join(
                f"{case}={elapsed_ms[case]:.1f}"
                for case, _, _ in cases
            )
        )

    def test_face_routes_are_not_found_when_feature_is_disabled(self):
        requests = (
            ("post", "/api/face/challenge", {"username": "face-session-manager"}),
            ("post", "/api/face/login", {}),
            ("post", "/api/face/enroll", {}),
            ("delete", "/api/face/template", {}),
        )
        with patch.dict(os.environ, {"INSIGHTER_FACE_LOGIN": "0"}):
            for method, path, payload in requests:
                with self.subTest(path=path):
                    response = getattr(self.app.test_client(), method)(
                        path,
                        json=payload,
                    )
                    self.assertEqual(response.status_code, 404)
            features = self.app.test_client().get("/api/features")
            self.assertEqual(features.status_code, 200)
            self.assertEqual(features.get_json(), {"face_login": False})
            self.assertIs(type(features.get_json()["face_login"]), bool)

    def test_features_route_returns_exact_boolean_shape_when_enabled(self):
        with patch.dict(os.environ, {"INSIGHTER_FACE_LOGIN": "1"}):
            response = self.app.test_client().get("/api/features")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"face_login": True})
        self.assertEqual(set(response.get_json()), {"face_login"})
        self.assertIs(type(response.get_json()["face_login"]), bool)

    def test_disabled_feature_does_not_create_face_tables(self):
        database_path = temporary_database_path()
        original_database_path = database.DB_PATH
        database.DB_PATH = database_path
        try:
            with patch.dict(os.environ, {"INSIGHTER_FACE_LOGIN": "0"}):
                init_users_table()
            connection = database.connect()
            try:
                tables = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
            finally:
                connection.close()
            self.assertTrue(
                {"face_challenges", "face_inference_attempts", "face_templates"}
                .isdisjoint(tables)
            )
        finally:
            database.DB_PATH = original_database_path
            if os.path.exists(database_path):
                os.remove(database_path)

    def test_face_failures_do_not_block_correct_password_login(self):
        import auth

        for _ in range(3):
            challenge = self._challenge()
            response = self._verify_with_fake_recognizer(
                self.client,
                self.csrf_token,
                challenge.get_json()["nonce"],
            )
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.get_json(), {"authenticated": False})

        self.assertTrue(
            auth.face_authentication_is_locked(
                "face-session-manager",
                client_ip="127.0.0.1",
            )
        )
        password_login = self.client.post(
            "/login",
            data={
                "username": "face-session-manager",
                "password": "test-password-long-enough-123",
                "_csrf_token": self.csrf_token,
            },
        )
        self.assertEqual(password_login.status_code, 302)
        connection = database.connect()
        try:
            lockout_details = [
                row[0]
                for row in connection.execute(
                    "SELECT detail FROM audit_log WHERE action = 'FACE_LOGIN_LOCKOUT'"
                )
            ]
        finally:
            connection.close()
        self.assertEqual(lockout_details, ["category=attempt_limit"])
        self.csrf_token = self.client.get("/api/csrf-token").get_json()["csrf_token"]
        challenge = self._challenge()
        locked_response = self._verify_with_fake_recognizer(
            self.client,
            self.csrf_token,
            challenge.get_json()["nonce"],
        )
        self.assertEqual(locked_response.status_code, 401)
        connection = database.connect()
        try:
            locked_actions = [
                (row[0], row[1])
                for row in connection.execute(
                    "SELECT action, detail FROM audit_log "
                    "WHERE action IN ('FACE_LOGIN_FAILED', 'FACE_LOGIN_LOCKOUT')"
                )
            ]
        finally:
            connection.close()
        self.assertEqual(
            locked_actions.count(("FACE_LOGIN_LOCKOUT", "category=account_locked")),
            1,
        )
        self.assertEqual(
            locked_actions.count(("FACE_LOGIN_LOCKOUT", "category=attempt_limit")),
            1,
        )
        self.assertEqual(
            sum(action == "FACE_LOGIN_FAILED" for action, _ in locked_actions),
            2,
        )
        self._assert_face_audit_details_are_safe()

    def test_face_login_request_does_not_mutate_opencv_environment(self):
        from auth import clear_face_authentication_failures

        clear_face_authentication_failures("face-session-manager", "127.0.0.1")
        FaceTemplateStore.from_application_database().save(
            self.manager_id,
            (1.0,) + (0.0,) * (EMBEDDING_DIMENSION - 1),
            FACE_MODEL,
            FACE_KEY,
        )
        challenge = self._challenge()
        sentinel = "444444"
        with patch.dict(os.environ, {"OPENCV_IO_MAX_IMAGE_PIXELS": sentinel}):
            response = self._verify_with_fake_recognizer(
                self.client,
                self.csrf_token,
                challenge.get_json()["nonce"],
            )
            self.assertEqual(os.environ["OPENCV_IO_MAX_IMAGE_PIXELS"], sentinel)
        self.assertEqual(response.status_code, 200)

    def test_face_authentication_check_cleans_only_expired_face_throttles(self):
        import auth

        now = time.time()
        expired_key = auth._face_login_throttle_key(
            "old-face-user",
            "192.0.2.80",
        )
        recent_key = auth._face_login_throttle_key(
            "recent-face-user",
            "192.0.2.81",
        )
        connection = database.connect()
        try:
            connection.executemany(
                "INSERT INTO login_throttle "
                "(throttle_key, failed_attempts, window_started, locked_until) "
                "VALUES (?, ?, ?, ?)",
                [
                    (expired_key, 3, now - 901, now - 1),
                    (recent_key, 3, now - 899, now - 1),
                ],
            )
            connection.commit()
        finally:
            connection.close()

        self.assertFalse(
            auth.face_authentication_is_locked("unrelated-user", "192.0.2.82")
        )
        connection = database.connect()
        try:
            remaining = {
                row[0]
                for row in connection.execute(
                    "SELECT throttle_key FROM login_throttle "
                    "WHERE throttle_key LIKE 'face:%'"
                )
            }
        finally:
            connection.close()
        self.assertNotIn(expired_key, remaining)
        self.assertIn(recent_key, remaining)

    def test_password_failures_do_not_block_valid_face_verification(self):
        import auth

        FaceTemplateStore.from_application_database().save(
            self.manager_id,
            (1.0,) + (0.0,) * (EMBEDDING_DIMENSION - 1),
            FACE_MODEL,
            FACE_KEY,
        )
        for _ in range(3):
            failed_login = self.client.post(
                "/login",
                data={
                    "username": "face-session-manager",
                    "password": "incorrect-password",
                    "_csrf_token": self.csrf_token,
                },
            )
            self.assertEqual(failed_login.status_code, 401)

        self.assertTrue(
            auth.authentication_is_locked(
                "face-session-manager",
                client_ip="127.0.0.1",
            )
        )
        challenge = self._challenge()
        verified = self._verify_with_fake_recognizer(
            self.client,
            self.csrf_token,
            challenge.get_json()["nonce"],
        )
        self.assertEqual(verified.status_code, 200)
        self.assertEqual(verified.get_json(), {"authenticated": True})

    def test_challenge_and_verification_rate_limits_are_per_ip(self):
        from face_auth.rate_limit import KeyedSlidingWindowRateLimiter

        original_challenge_limiter = self.app_module._face_challenge_ip_limiter
        original_inference_limiter = self.app_module._face_inference_ip_limiter
        self.app_module._face_challenge_ip_limiter = KeyedSlidingWindowRateLimiter(1, 60)
        client = self.app.test_client()
        client.environ_base["REMOTE_ADDR"] = "192.0.2.50"
        csrf_token = client.get("/api/csrf-token").get_json()["csrf_token"]
        try:
            with self._runtime_patch():
                challenge = client.post(
                    "/api/face/challenge",
                    json={"username": "face-session-manager"},
                    headers={"X-CSRF-Token": csrf_token},
                )
                challenge_limited = client.post(
                    "/api/face/challenge",
                    json={"username": "face-session-manager"},
                    headers={"X-CSRF-Token": csrf_token},
                )
            other_client = self.app.test_client()
            other_client.environ_base["REMOTE_ADDR"] = "192.0.2.51"
            other_csrf = other_client.get("/api/csrf-token").get_json()["csrf_token"]
            with self._runtime_patch():
                other_ip_challenge = other_client.post(
                    "/api/face/challenge",
                    json={"username": "face-session-manager"},
                    headers={"X-CSRF-Token": other_csrf},
                )
            self.assertEqual(challenge.status_code, 200)
            self.assertEqual(challenge_limited.status_code, 429)
            self.assertEqual(other_ip_challenge.status_code, 200)

            self.app_module._face_challenge_ip_limiter = original_challenge_limiter
            self.app_module._face_inference_ip_limiter = KeyedSlidingWindowRateLimiter(1, 60)
            with self._runtime_patch():
                first_nonce = client.post(
                    "/api/face/challenge",
                    json={"username": "face-session-manager"},
                    headers={"X-CSRF-Token": csrf_token},
                ).get_json()["nonce"]
            with (
                self._runtime_patch(),
                patch(
                    "app._decode_face_frame",
                    side_effect=[
                        (
                            np.full((20, 20, 3), index * 10, dtype=np.uint8),
                            self.fake_cv2,
                        )
                        for index in range(4)
                    ],
                ),
                patch("app.demo_liveness_passes", return_value=True),
            ):
                first_verification = client.post(
                    "/api/face/login",
                    json=self._login_payload(first_nonce),
                    headers={"X-CSRF-Token": csrf_token},
                )
            with self._runtime_patch():
                second_nonce = client.post(
                    "/api/face/challenge",
                    json={"username": "face-session-manager"},
                    headers={"X-CSRF-Token": csrf_token},
                ).get_json()["nonce"]
            conn = database.connect()
            try:
                attempts_before_limit = conn.execute(
                    "SELECT COUNT(*) FROM face_inference_attempts"
                ).fetchone()[0]
            finally:
                conn.close()
            second_verification = client.post(
                "/api/face/login",
                json=self._login_payload(second_nonce),
                headers={"X-CSRF-Token": csrf_token},
            )
            conn = database.connect()
            try:
                attempts_after_limit = conn.execute(
                    "SELECT COUNT(*) FROM face_inference_attempts"
                ).fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(first_verification.status_code, 401)
            self.assertEqual(second_verification.status_code, 429)
            self.assertEqual(attempts_before_limit, 1)
            self.assertEqual(attempts_after_limit, attempts_before_limit)
            self.assertEqual(len(first_nonce), 43)
        finally:
            self.app_module._face_challenge_ip_limiter = original_challenge_limiter
            self.app_module._face_inference_ip_limiter = original_inference_limiter

    def test_liveness_failure_precedes_recognition_and_counts_as_login_failure(self):
        challenge = self._challenge()
        nonce = challenge.get_json()["nonce"]
        with (
            self._runtime_patch(),
            patch(
                "app._decode_face_frame",
                side_effect=[
                    (np.zeros((20, 20, 3), dtype=np.uint8), self.fake_cv2)
                    for _ in range(4)
                ],
            ),
            patch("app.demo_liveness_passes", return_value=False),
            patch("app.record_face_authentication_failure") as failure_hook,
        ):
            response = self.client.post(
                "/api/face/login",
                json=self._login_payload(nonce),
                headers={"X-CSRF-Token": self.csrf_token},
            )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json(), {"authenticated": False})
        self.assertEqual(self.fake_recognizer.detect_calls, 0)
        failure_hook.assert_called_once_with("face-session-manager")

    def test_face_not_detected_is_audited_but_not_counted_toward_lockout(self):
        challenge = self._challenge()
        nonce = challenge.get_json()["nonce"]
        with (
            self._runtime_patch(),
            patch(
                "app._decode_face_frame",
                side_effect=[
                    (np.full((20, 20, 3), index * 10, dtype=np.uint8), self.fake_cv2)
                    for index in range(4)
                ],
            ),
            patch("app.demo_liveness_passes", return_value=True),
            patch.object(self.fake_recognizer, "detect_align", return_value=()),
            patch("app.record_face_authentication_failure") as failure_hook,
        ):
            response = self.client.post(
                "/api/face/login",
                json=self._login_payload(nonce),
                headers={"X-CSRF-Token": self.csrf_token},
            )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json(), {"authenticated": False})
        failure_hook.assert_not_called()
        self._assert_face_audit_details_are_safe()

    def test_templates_from_a_different_model_fail_without_revealing_the_reason(self):
        mismatched_model = FaceModelMetadata(
            FACE_MODEL.model_id,
            "different-test-version",
            FACE_MODEL.sha256,
            FACE_MODEL.provider,
        )
        FaceTemplateStore.from_application_database().save(
            self.manager_id,
            (1.0,) + (0.0,) * (EMBEDDING_DIMENSION - 1),
            mismatched_model,
            FACE_KEY,
        )
        challenge = self._challenge()
        nonce = challenge.get_json()["nonce"]
        with (
            self._runtime_patch(),
            patch(
                "app._decode_face_frame",
                side_effect=[
                    (np.full((20, 20, 3), index * 10, dtype=np.uint8), self.fake_cv2)
                    for index in range(4)
                ],
            ),
            patch("app.demo_liveness_passes", return_value=True),
            patch("app.record_face_authentication_failure") as failure_hook,
        ):
            response = self.client.post(
                "/api/face/login",
                json=self._login_payload(nonce),
                headers={"X-CSRF-Token": self.csrf_token},
            )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json(), {"authenticated": False})
        failure_hook.assert_called_once_with("face-session-manager")

    def test_wrong_user_and_replayed_nonces_fail_generically(self):
        challenge = self._challenge()
        nonce = challenge.get_json()["nonce"]
        with patch("app.record_face_authentication_failure") as failure_hook:
            response = self.client.post(
                "/api/face/login",
                json=self._login_payload(nonce, username="face-other-manager"),
                headers={"X-CSRF-Token": self.csrf_token},
            )
            replay = self.client.post(
                "/api/face/login",
                json=self._login_payload(nonce),
                headers={"X-CSRF-Token": self.csrf_token},
            )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(replay.status_code, 401)
        self.assertEqual(response.get_json(), {"authenticated": False})
        self.assertEqual(replay.get_json(), {"authenticated": False})
        self.assertEqual(failure_hook.call_count, 2)

    def test_prompt_sequence_rejections_have_the_same_generic_response(self):
        from face_auth.liveness import demo_head_turn_sequence_passes

        with patch(
            "app.secrets.choice",
            side_effect=[
                "left", "right", "left",
                "right", "left", "right",
                "left", "right", "left",
                "left", "right", "left",
                "right", "left", "right",
            ],
        ):
            original = self._challenge()
            replay_challenge = self._challenge()
        replay_sequence = original.get_json()["sequence"]
        replay_payload = self._login_payload(
            replay_challenge.get_json()["nonce"]
        )
        replay_payload["sequence"] = replay_sequence
        replay_response = self.client.post(
            "/api/face/login",
            json=replay_payload,
            headers={"X-CSRF-Token": self.csrf_token},
        )

        wrong_order_challenge = self._challenge()
        wrong_order_payload = self._login_payload(
            wrong_order_challenge.get_json()["nonce"]
        )
        self.fake_recognizer.prompt_sequence = tuple(
            reversed(wrong_order_challenge.get_json()["sequence"])
        )
        with (
            self._runtime_patch(),
            patch(
                "app._decode_face_frame",
                side_effect=[
                    (
                        np.full((20, 20, 3), index * 10, dtype=np.uint8),
                        self.fake_cv2,
                    )
                    for index in range(4)
                ],
            ),
            patch("app.demo_liveness_passes", return_value=True),
            patch(
                "app.demo_head_turn_sequence_passes",
                wraps=demo_head_turn_sequence_passes,
            ),
        ):
            wrong_order_response = self.client.post(
                "/api/face/login",
                json=wrong_order_payload,
                headers={"X-CSRF-Token": self.csrf_token},
            )

        missing_challenge = self._challenge()
        missing_payload = self._login_payload(missing_challenge.get_json()["nonce"])
        missing_payload.pop("sequence")
        missing_response = self.client.post(
            "/api/face/login",
            json=missing_payload,
            headers={"X-CSRF-Token": self.csrf_token},
        )
        no_turn_challenge = self._challenge()
        no_turn_payload = self._login_payload(no_turn_challenge.get_json()["nonce"])
        neutral = Mock(
            landmarks=(
                (10.0, 10.0),
                (20.0, 10.0),
                (15.0, 15.0),
                (13.0, 20.0),
                (17.0, 20.0),
            )
        )
        with (
            self._runtime_patch(),
            patch(
                "app._decode_face_frame",
                side_effect=[
                    (
                        np.full((20, 20, 3), index * 10, dtype=np.uint8),
                        self.fake_cv2,
                    )
                    for index in range(4)
                ],
            ),
            patch("app.demo_liveness_passes", return_value=True),
            patch.object(self.fake_recognizer, "detect_align", return_value=(neutral,)),
        ):
            no_turn_response = self.client.post(
                "/api/face/login",
                json=no_turn_payload,
                headers={"X-CSRF-Token": self.csrf_token},
            )
        self.assertEqual(
            [
                (response.status_code, response.get_json())
                for response in (
                    replay_response,
                    wrong_order_response,
                    missing_response,
                    no_turn_response,
                )
            ],
            [(401, {"authenticated": False})] * 4,
        )

    def test_admin_face_login_runs_inference_then_is_rejected(self):
        challenge = self._challenge(username="face-session-admin")
        nonce = challenge.get_json()["nonce"]
        self.fake_recognizer.detect_calls = 0
        self.fake_recognizer.embed_calls = 0
        with patch("app.record_face_authentication_failure") as failure_hook:
            response = self._verify_with_fake_recognizer(
                self.client,
                self.csrf_token,
                nonce,
                username="face-session-admin",
            )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json(), {"authenticated": False})
        failure_hook.assert_called_once_with("face-session-admin")
        self.assertEqual(self.fake_recognizer.detect_calls, 4)
        self.assertEqual(self.fake_recognizer.embed_calls, 4)

    def test_nonce_is_bound_to_session_and_expiry(self):
        challenge = self._challenge()
        nonce = challenge.get_json()["nonce"]
        other_client = self.app.test_client()
        other_csrf = other_client.get("/api/csrf-token").get_json()["csrf_token"]
        with patch("app.record_face_authentication_failure") as failure_hook:
            wrong_session = other_client.post(
                "/api/face/login",
                json=self._login_payload(nonce),
                headers={"X-CSRF-Token": other_csrf},
            )
        self.assertEqual(wrong_session.status_code, 401)
        failure_hook.assert_called_once()

        expiring_challenge = self._challenge()
        expiring_nonce = expiring_challenge.get_json()["nonce"]
        import auth

        future = auth.time.time() + 61
        with (
            patch("auth.time.time", return_value=future),
            patch("app.record_face_authentication_failure") as expired_failure,
        ):
            expired = self.client.post(
                "/api/face/login",
                json=self._login_payload(expiring_nonce),
                headers={"X-CSRF-Token": self.csrf_token},
            )
        self.assertEqual(expired.status_code, 401)
        self.assertEqual(expired.get_json(), {"authenticated": False})
        expired_failure.assert_called_once()

    def test_enrollment_requires_authenticated_non_admin_and_never_persists_frames(self):
        self._authenticate_manager_session()
        import auth

        conn = database.connect()
        try:
            inference_count_before = conn.execute(
                "SELECT COUNT(*) FROM face_inference_attempts"
            ).fetchone()[0]
        finally:
            conn.close()
        missing_password = self.client.post(
            "/api/face/enroll",
            json={"frames": _FRAME_REQUEST, "consent": True},
            headers={"X-CSRF-Token": self.csrf_token},
        )
        no_consent = self.client.post(
            "/api/face/enroll",
            json={
                "frames": _FRAME_REQUEST,
                "password": "test-password-long-enough-123",
                "consent": False,
            },
            headers={"X-CSRF-Token": self.csrf_token},
        )
        self.assertEqual(missing_password.status_code, 400)
        self.assertEqual(missing_password.get_json(), {"enrolled": False})
        self.assertEqual(no_consent.status_code, 400)
        self.assertEqual(no_consent.get_json(), {"enrolled": False})
        for _ in range(3):
            wrong_password = self.client.post(
                "/api/face/enroll",
                json={
                    "frames": _FRAME_REQUEST,
                    "password": "incorrect-password",
                    "consent": True,
                },
                headers={"X-CSRF-Token": self.csrf_token},
            )
            self.assertEqual(wrong_password.status_code, 403)
            self.assertEqual(wrong_password.get_json(), {"enrolled": False})
        self.assertTrue(
            auth.authentication_is_locked(
                "face-session-manager",
                client_ip="127.0.0.1",
            )
        )
        self.assertFalse(
            FaceTemplateStore.from_application_database().exists(self.manager_id)
        )
        conn = database.connect()
        try:
            inference_count_after = conn.execute(
                "SELECT COUNT(*) FROM face_inference_attempts"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(inference_count_after, inference_count_before)

        self._reset_password_throttle("face-session-manager")
        from face_auth.rate_limit import KeyedSlidingWindowRateLimiter

        self.app_module._face_inference_ip_limiter = KeyedSlidingWindowRateLimiter(5, 60)
        with (
            self._runtime_patch(),
            patch(
                "app._decode_face_frame",
                side_effect=[
                    (np.full((20, 20, 3), index * 10, dtype=np.uint8), self.fake_cv2)
                    for index in range(4)
                ],
            ),
            patch("app.demo_liveness_passes", return_value=True),
        ):
            response = self.client.post(
                "/api/face/enroll",
                json={
                    "frames": _FRAME_REQUEST,
                    "password": "test-password-long-enough-123",
                    "consent": True,
                },
                headers={"X-CSRF-Token": self.csrf_token},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"enrolled": True})
        self._assert_marker_not_persisted()
        self.assertEqual(
            os.listdir(os.path.dirname(self.database_path)),
            [os.path.basename(self.database_path)],
        )

        admin_client = self.app.test_client()
        admin_csrf = admin_client.get("/api/csrf-token").get_json()["csrf_token"]
        with admin_client.session_transaction() as session:
            session["user_id"] = self.admin_id
            session["username"] = "face-session-admin"
            session["role"] = "admin"
            session["csrf_token"] = admin_csrf
        with patch("app._ensure_face_runtime", side_effect=AssertionError):
            rejected = admin_client.post(
                "/api/face/enroll",
                json={
                    "frames": _FRAME_REQUEST,
                    "password": "test-password-long-enough-789",
                    "consent": True,
                },
                headers={"X-CSRF-Token": admin_csrf},
            )
        self.assertEqual(rejected.status_code, 403)
        self.assertEqual(rejected.get_json(), {"enrolled": False})

    def _reset_password_throttle(self, username):
        from auth import clear_authentication_failures

        clear_authentication_failures(username, client_ip="127.0.0.1")

    def test_enrollment_requires_step_up_for_new_and_replacement_templates(self):
        self._authenticate_manager_session()
        requests = []
        for _ in range(2):
            with (
                self._runtime_patch(),
                patch(
                    "app._decode_face_frame",
                    side_effect=[
                        (np.full((20, 20, 3), index * 10, dtype=np.uint8), self.fake_cv2)
                        for index in range(4)
                    ],
                ),
                patch("app.demo_liveness_passes", return_value=True),
            ):
                requests.append(
                    self.client.post(
                        "/api/face/enroll",
                        json={
                            "frames": _FRAME_REQUEST,
                            "password": "test-password-long-enough-123",
                            "consent": True,
                        },
                        headers={"X-CSRF-Token": self.csrf_token},
                    )
                )
        self.assertEqual(
            [response.get_json() for response in requests],
            [{"enrolled": True}, {"enrolled": True}],
        )
        connection = database.connect()
        try:
            actions = [
                row[0]
                for row in connection.execute(
                    "SELECT action FROM audit_log WHERE action IN "
                    "('FACE_TEMPLATE_ENROLLED', 'FACE_TEMPLATE_REPLACED') "
                    "ORDER BY id"
                )
            ]
            details = [
                row[0]
                for row in connection.execute(
                    "SELECT detail FROM audit_log WHERE action IN "
                    "('FACE_TEMPLATE_ENROLLED', 'FACE_TEMPLATE_REPLACED')"
                )
            ]
        finally:
            connection.close()
        self.assertEqual(
            actions,
            ["FACE_TEMPLATE_ENROLLED", "FACE_TEMPLATE_REPLACED"],
        )
        self.assertEqual(details, ["category=success", "category=success"])
        self._assert_face_audit_details_are_safe()

    def test_face_session_marker_does_not_bypass_enroll_or_delete_password_step_up(self):
        self._authenticate_manager_session()
        with self.client.session_transaction() as session:
            session["auth_method"] = "face"
        store = FaceTemplateStore.from_application_database()
        store.save(
            self.manager_id,
            (1.0,) + (0.0,) * (EMBEDDING_DIMENSION - 1),
            FACE_MODEL,
            FACE_KEY,
        )

        enrollment = self.client.post(
            "/api/face/enroll",
            json={"frames": _FRAME_REQUEST, "consent": True},
            headers={"X-CSRF-Token": self.csrf_token},
        )
        deletion = self.client.delete(
            "/api/face/template",
            json={},
            headers={"X-CSRF-Token": self.csrf_token},
        )

        self.assertEqual(enrollment.status_code, 400)
        self.assertEqual(enrollment.get_json(), {"enrolled": False})
        self.assertEqual(deletion.status_code, 400)
        self.assertEqual(deletion.get_json(), {"deleted": False})
        self.assertTrue(store.exists(self.manager_id))

    def test_face_session_with_wrong_step_up_password_cannot_enroll_or_delete(self):
        self._authenticate_manager_session()
        with self.client.session_transaction() as session:
            session["auth_method"] = "face"
        store = FaceTemplateStore.from_application_database()
        store.save(
            self.manager_id,
            (1.0,) + (0.0,) * (EMBEDDING_DIMENSION - 1),
            FACE_MODEL,
            FACE_KEY,
        )

        enrollment = self.client.post(
            "/api/face/enroll",
            json={
                "frames": _FRAME_REQUEST,
                "consent": True,
                "password": "incorrect-password",
            },
            headers={"X-CSRF-Token": self.csrf_token},
        )
        deletion = self.client.delete(
            "/api/face/template",
            json={"password": "incorrect-password"},
            headers={"X-CSRF-Token": self.csrf_token},
        )

        self.assertEqual(deletion.status_code, 403)
        self.assertEqual(deletion.get_json(), {"deleted": False})
        self.assertEqual(enrollment.status_code, 403)
        self.assertEqual(enrollment.get_json(), {"enrolled": False})
        self.assertTrue(store.exists(self.manager_id))

    def test_template_delete_requires_step_up_and_only_removes_caller_template(self):
        self._authenticate_manager_session()
        other_id = create_test_user(
            "face-delete-other", "test-password-other-long-enough", "management"
        )
        store = FaceTemplateStore.from_application_database()
        for user_id in (self.manager_id, other_id):
            store.save(
                user_id,
                (1.0,) + (0.0,) * (EMBEDDING_DIMENSION - 1),
                FACE_MODEL,
                FACE_KEY,
            )
        no_password = self.client.delete(
            "/api/face/template",
            json={},
            headers={"X-CSRF-Token": self.csrf_token},
        )
        wrong_password = self.client.delete(
            "/api/face/template",
            json={"password": "incorrect-password"},
            headers={"X-CSRF-Token": self.csrf_token},
        )
        deleted = self.client.delete(
            "/api/face/template",
            json={"password": "test-password-long-enough-123"},
            headers={"X-CSRF-Token": self.csrf_token},
        )
        self.assertEqual(no_password.status_code, 400)
        self.assertEqual(no_password.get_json(), {"deleted": False})
        self.assertEqual(wrong_password.status_code, 403)
        self.assertEqual(wrong_password.get_json(), {"deleted": False})
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(deleted.get_json(), {"deleted": True})
        self.assertFalse(store.exists(self.manager_id))
        self.assertTrue(store.exists(other_id))
        connection = database.connect()
        try:
            actions = [
                row[0]
                for row in connection.execute(
                    "SELECT action FROM audit_log WHERE action = "
                    "'FACE_TEMPLATE_DELETED'"
                )
            ]
        finally:
            connection.close()
        self.assertEqual(actions, ["FACE_TEMPLATE_DELETED"])
        self._assert_face_audit_details_are_safe()

    def test_face_routes_report_unavailable_without_changing_password_login(self):
        from app import FaceRuntimeUnavailable

        with patch(
            "app._ensure_face_runtime",
            side_effect=FaceRuntimeUnavailable("synthetic unavailable runtime"),
        ):
            unavailable = self.client.post(
                "/api/face/challenge",
                json={"username": "face-session-manager"},
                headers={"X-CSRF-Token": self.csrf_token},
            )
        self.assertEqual(unavailable.status_code, 503)
        self.assertEqual(unavailable.get_json(), {"status": "unavailable"})

    def test_face_request_body_limit_returns_generic_bad_request(self):
        response = self.client.post(
            "/api/face/login",
            data=b" " * (4 * 1024 * 1024 + 1),
            content_type="application/json",
            headers={"X-CSRF-Token": self.csrf_token},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json(), {"authenticated": False})

    def test_enormous_image_header_returns_generic_400_before_decode(self):
        enormous_png = (
            b"\x89PNG\r\n\x1a\n"
            + (13).to_bytes(4, "big")
            + b"IHDR"
            + struct.pack(">II", 0x7FFFFFFF, 0x7FFFFFFF)
            + b"\x08\x02\x00\x00\x00"
        )
        challenge = self._challenge()
        payload = {
            "username": "face-session-manager",
            "nonce": challenge.get_json()["nonce"],
            "sequence": challenge.get_json()["sequence"],
            "frames": [
                {
                    "content_type": "image/png",
                    "data": base64.b64encode(enormous_png).decode("ascii"),
                }
            ]
            * 3,
        }
        with patch("app._decode_face_frame") as decode:
            response = self.client.post(
                "/api/face/login",
                json=payload,
                headers={"X-CSRF-Token": self.csrf_token},
            )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json(), {"authenticated": False})
        decode.assert_not_called()

    def _assert_marker_not_persisted(self):
        conn = database.connect()
        marker_text = base64.b64encode(_PNG_FRAME).decode("ascii")
        try:
            tables = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            ]
            for table in tables:
                escaped_table = table.replace('"', '""')
                columns = [
                    row[1]
                    for row in conn.execute(f'PRAGMA table_info("{escaped_table}")')
                ]
                if not columns:
                    continue
                quoted_columns = ", ".join(
                    '"' + name.replace('"', '""') + '"'
                    for name in columns
                )
                # The identifiers come from sqlite_master and are escaped above.
                for row in conn.execute(
                    f'SELECT {quoted_columns} FROM "{escaped_table}"'  # nosec B608
                ):
                    for value in row:
                        if isinstance(value, bytes):
                            self.assertNotIn(_PNG_FRAME, value)
                        elif isinstance(value, str):
                            self.assertNotIn(marker_text, value)
        finally:
            conn.close()


class FaceFrameAndLivenessTests(unittest.TestCase):
    def test_sqlite_cleanup_stress_tracks_formerly_suspect_test_pair(self):
        test_names = (
            "test_face_inference_limit_is_database_global_and_expires",
            "test_face_and_password_lockouts_are_separate_and_expire_independently",
        )
        connection_records = []
        original_connect = database.sqlite3.connect

        def mark_finalized(record):
            if not record["closed"]:
                record["finalized_open"] = True

        class TrackedConnection(database.sqlite3.Connection):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.record = {
                    "id": id(self),
                    "closed": False,
                    "finalized_open": False,
                }
                connection_records.append(self.record)
                weakref.finalize(self, mark_finalized, self.record)

            def close(self):
                super().close()
                self.record["closed"] = True

        def tracked_connect(*args, **kwargs):
            kwargs["factory"] = TrackedConnection
            return original_connect(*args, **kwargs)

        test_cases = [
            FaceFrameAndLivenessTests(test_name)
            for test_name in test_names
        ]
        with patch.object(database.sqlite3, "connect", side_effect=tracked_connect):
            for iteration in range(1, 21):
                suite = unittest.TestSuite(test_cases)
                result = unittest.TextTestRunner(stream=io.StringIO()).run(suite)
                self.assertTrue(result.wasSuccessful(), f"pair failed on iteration {iteration}")
                gc.collect()
                open_connections = [
                    record for record in connection_records if not record["closed"]
                ]
                finalized_open = [
                    record for record in connection_records if record["finalized_open"]
                ]
                print(
                    "SQLite stress iteration "
                    f"{iteration}/20: opened={len(connection_records)}, "
                    f"explicitly_closed={sum(record['closed'] for record in connection_records)}, "
                    f"open={len(open_connections)}, "
                    f"finalized_without_close={len(finalized_open)}"
                )
                self.assertEqual(open_connections, [])
                self.assertEqual(finalized_open, [])

    def test_frame_parser_rejects_bad_type_excess_frames_and_oversized_dimensions(self):
        invalid_content_type = [
            {"content_type": "image/gif", "data": _FRAME_REQUEST[0]["data"]}
        ] * 3
        with self.assertRaises(InvalidFaceRequest):
            parse_face_frames(invalid_content_type)
        with self.assertRaises(InvalidFaceRequest):
            parse_face_frames(_FRAME_REQUEST * 2)
        with self.assertRaises(InvalidFaceRequest):
            parse_face_frames(_FRAME_REQUEST[:2])
        jpeg_frames = [
            {
                "content_type": "image/jpeg",
                "data": base64.b64encode(_JPEG_FRAME).decode("ascii"),
            }
        ] * 3
        self.assertEqual(len(parse_face_frames(jpeg_frames)), 3)

        oversized_frame = _PNG_FRAME + b"x" * MAX_FRAME_BYTES
        oversized_frames = [
            {
                "content_type": "image/png",
                "data": base64.b64encode(oversized_frame).decode("ascii"),
            }
        ] * 3
        with self.assertRaises(InvalidFaceRequest):
            parse_face_frames(oversized_frames)

        huge_png = (
            b"\x89PNG\r\n\x1a\n"
            + (13).to_bytes(4, "big")
            + b"IHDR"
            + struct.pack(">II", 1281, 20)
        )
        huge_frames = [
            {
                "content_type": "image/png",
                "data": base64.b64encode(huge_png).decode("ascii"),
            }
        ] * 3
        with self.assertRaises(InvalidFaceRequest):
            parse_face_frames(huge_frames)
        oversized_jpeg = (
            b"\xff\xd8\xff\xc0\x00\x08\x08"
            + struct.pack(">HH", 20, 1281)
            + b"\x01\xff\xda"
        )
        oversized_jpeg_frames = [
            {
                "content_type": "image/jpeg",
                "data": base64.b64encode(oversized_jpeg).decode("ascii"),
            }
        ] * 3
        with self.assertRaises(InvalidFaceRequest):
            parse_face_frames(oversized_jpeg_frames)

    def test_enormous_header_dimensions_are_rejected_before_opencv_decode(self):
        from app import _decode_face_frame

        enormous_png = (
            b"\x89PNG\r\n\x1a\n"
            + (13).to_bytes(4, "big")
            + b"IHDR"
            + struct.pack(">II", 0x7FFFFFFF, 0x7FFFFFFF)
            + b"\x08\x02\x00\x00\x00"
        )
        with patch(
            "face_auth.recognizers._require_module",
            side_effect=AssertionError("OpenCV must not load before header validation."),
        ) as require_module:
            with self.assertRaises(InvalidFaceRequest):
                _decode_face_frame(enormous_png)
        require_module.assert_not_called()

    def test_valid_frame_decode_does_not_mutate_opencv_environment(self):
        from app import _decode_face_frame

        cv2 = Mock()
        cv2.IMREAD_COLOR = 1
        cv2.imdecode.return_value = np.zeros((20, 20, 3), dtype=np.uint8)
        sentinel = "999999999"
        with patch.dict(os.environ, {"OPENCV_IO_MAX_IMAGE_PIXELS": sentinel}):
            with patch(
                "face_auth.recognizers._require_module",
                return_value=cv2,
            ) as require_module:
                frame, _ = _decode_face_frame(_PNG_FRAME)
            self.assertEqual(frame.shape, (20, 20, 3))
            self.assertEqual(
                os.environ["OPENCV_IO_MAX_IMAGE_PIXELS"],
                sentinel,
            )
            require_module.assert_called_once_with("cv2")
            cv2.imdecode.assert_called_once()

    def test_frame_variation_check_is_not_spoof_protection(self):
        from face_auth.liveness import demo_frame_variation_passes

        cv2 = FakeCv2()
        static = [np.zeros((32, 32, 3), dtype=np.uint8) for _ in range(3)]
        moving = [
            np.full((32, 32, 3), value, dtype=np.uint8)
            for value in (0, 10, 20)
        ]
        self.assertFalse(demo_frame_variation_passes(static, cv2))
        self.assertTrue(demo_frame_variation_passes(moving, cv2))

    def test_prompted_head_turn_sequence_checks_landmarks_and_order(self):
        from face_auth.liveness import demo_head_turn_sequence_passes

        def landmarks(direction):
            nose_x = {"left": 12.0, "neutral": 15.0, "right": 18.0}[direction]
            return (
                (10.0, 10.0),
                (20.0, 10.0),
                (nose_x, 15.0),
                (
                    10.0 if direction == "left" else 13.0 if direction == "neutral" else 16.0,
                    20.0,
                ),
                (
                    13.0 if direction == "left" else 17.0 if direction == "neutral" else 20.0,
                    20.0,
                ),
            )

        expected = ["left", "right", "left"]
        correct = [
            landmarks("left"),
            landmarks("right"),
            landmarks("left"),
            landmarks("neutral"),
        ]
        wrong_order = [
            landmarks("right"),
            landmarks("left"),
            landmarks("right"),
            landmarks("neutral"),
        ]
        no_turn = [landmarks("neutral")] * 4
        replay_from_other_nonce = ["right", "left", "right"]
        self.assertTrue(demo_head_turn_sequence_passes(correct, expected))
        self.assertFalse(demo_head_turn_sequence_passes(wrong_order, expected))
        self.assertFalse(demo_head_turn_sequence_passes(no_turn, expected))
        self.assertFalse(
            demo_head_turn_sequence_passes(correct, replay_from_other_nonce)
        )
        self.assertFalse(demo_head_turn_sequence_passes(correct, []))

    def test_rate_limiter_is_global_and_expires_old_attempts(self):
        now = [0.0]
        limiter = SlidingWindowRateLimiter(
            2,
            10,
            clock=lambda: now[0],
        )
        self.assertTrue(limiter.allow())
        self.assertTrue(limiter.allow())
        self.assertFalse(limiter.allow())
        now[0] = 10.0
        self.assertTrue(limiter.allow())

    def test_keyed_rate_limiter_isolates_clients_and_bounds_keys(self):
        from face_auth.rate_limit import KeyedSlidingWindowRateLimiter

        now = [0.0]
        limiter = KeyedSlidingWindowRateLimiter(
            2,
            10,
            max_keys=2,
            clock=lambda: now[0],
        )
        self.assertTrue(limiter.allow("192.0.2.1"))
        self.assertTrue(limiter.allow("192.0.2.1"))
        self.assertFalse(limiter.allow("192.0.2.1"))
        self.assertTrue(limiter.allow("192.0.2.2"))
        self.assertFalse(limiter.allow("192.0.2.3"))
        now[0] = 10.0
        self.assertTrue(limiter.allow("192.0.2.3"))

    def test_face_inference_limit_is_database_global_and_expires(self):
        from auth import allow_face_inference_attempt

        original_database_path = database.DB_PATH
        database_path = temporary_database_path()
        database.DB_PATH = database_path
        now = [1_000.0]
        try:
            with patch.dict(os.environ, {"INSIGHTER_FACE_LOGIN": "1"}):
                init_users_table()
                with patch("auth.time.time", side_effect=lambda: now[0]):
                    self.assertTrue(allow_face_inference_attempt())
                    for _ in range(9):
                        self.assertTrue(allow_face_inference_attempt())
                    self.assertFalse(allow_face_inference_attempt())
                    now[0] += 60
                    self.assertTrue(allow_face_inference_attempt())
        finally:
            database.DB_PATH = original_database_path
            if os.path.exists(database_path):
                os.remove(database_path)

    def test_face_and_password_lockouts_are_separate_and_expire_independently(self):
        from auth import (
            authentication_is_locked,
            face_authentication_is_locked,
            record_face_authentication_failure,
            record_authentication_failure,
        )

        original_database_path = database.DB_PATH
        database_path = temporary_database_path()
        database.DB_PATH = database_path
        now = [1_000.0]
        try:
            with patch.dict(os.environ, {"INSIGHTER_FACE_LOGIN": "1"}):
                init_users_table()
                with patch("auth.time.time", side_effect=lambda: now[0]):
                    for _ in range(3):
                        record_authentication_failure(
                            "separate-lockout-user",
                            client_ip="192.0.2.10",
                        )
                    self.assertTrue(
                        authentication_is_locked(
                            "separate-lockout-user",
                            client_ip="192.0.2.10",
                        )
                    )
                    self.assertFalse(
                        face_authentication_is_locked(
                            "separate-lockout-user",
                            client_ip="192.0.2.10",
                        )
                    )

                    now[0] += 30
                    for _ in range(3):
                        record_face_authentication_failure(
                            "separate-lockout-user",
                            client_ip="192.0.2.10",
                        )
                    self.assertTrue(
                        face_authentication_is_locked(
                            "separate-lockout-user",
                            client_ip="192.0.2.10",
                        )
                    )
                    now[0] += 30
                    self.assertFalse(
                        authentication_is_locked(
                            "separate-lockout-user",
                            client_ip="192.0.2.10",
                        )
                    )
                    self.assertTrue(
                        face_authentication_is_locked(
                            "separate-lockout-user",
                            client_ip="192.0.2.10",
                        )
                    )
                    now[0] += 30
                    self.assertFalse(
                        face_authentication_is_locked(
                            "separate-lockout-user",
                            client_ip="192.0.2.10",
                        )
                    )
        finally:
            database.DB_PATH = original_database_path
            if os.path.exists(database_path):
                os.remove(database_path)

    def test_face_tables_are_created_only_when_enabled(self):
        original_database_path = database.DB_PATH
        database_path = temporary_database_path()
        database.DB_PATH = database_path
        try:
            with patch.dict(os.environ, {"INSIGHTER_FACE_LOGIN": "0"}):
                init_users_table()
                connection = database.connect()
                try:
                    tables = {
                        row[0]
                        for row in connection.execute(
                            "SELECT name FROM sqlite_master WHERE type = 'table'"
                        )
                    }
                finally:
                    connection.close()
                self.assertTrue(
                    {"face_challenges", "face_inference_attempts", "face_templates"}
                    .isdisjoint(tables)
                )
                with self.assertRaisesRegex(
                    RuntimeError,
                    "requires INSIGHTER_FACE_LOGIN=1",
                ):
                    FaceTemplateStore.from_application_database().save(
                        1,
                        (1.0,) + (0.0,) * (EMBEDDING_DIMENSION - 1),
                        FACE_MODEL,
                        FACE_KEY,
                    )

            with patch.dict(os.environ, {"INSIGHTER_FACE_LOGIN": "1"}):
                init_users_table()
                FaceTemplateStore.from_application_database().save(
                    1,
                    (1.0,) + (0.0,) * (EMBEDDING_DIMENSION - 1),
                    FACE_MODEL,
                    FACE_KEY,
                )
                connection = database.connect()
                try:
                    tables = {
                        row[0]
                        for row in connection.execute(
                            "SELECT name FROM sqlite_master WHERE type = 'table'"
                        )
                    }
                finally:
                    connection.close()
                self.assertTrue(
                    {"face_challenges", "face_inference_attempts", "face_templates"}
                    .issubset(tables)
                )
        finally:
            database.DB_PATH = original_database_path
            if os.path.exists(database_path):
                os.remove(database_path)

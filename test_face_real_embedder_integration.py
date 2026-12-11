import base64
import importlib
import json
import os
from pathlib import Path
import random
import secrets
import statistics
import struct
import tempfile
import time
import unittest
from unittest.mock import patch

import numpy as np

import database
from auth import init_users_table
from face_auth.rate_limit import KeyedSlidingWindowRateLimiter, SlidingWindowRateLimiter
from face_auth.store import FaceTemplateStore
from test_support import create_test_user, isolate_database


isolate_database()
_INTEGRATION_ENABLED = os.environ.get("INSIGHTER_FACE_INTEGRATION_TESTS") == "1"

_PNG_FRAME = (
    b"\x89PNG\r\n\x1a\n"
    + (13).to_bytes(4, "big")
    + b"IHDR"
    + struct.pack(">II", 20, 20)
    + b"\x08\x02\x00\x00\x00"
)
_FRAME_REQUEST = [
    {
        "content_type": "image/png",
        "data": base64.b64encode(_PNG_FRAME).decode("ascii"),
    }
    for _ in range(4)
]


class _GeneratedCv2:
    COLOR_BGR2GRAY = 1

    @staticmethod
    def cvtColor(frame, _code):
        return frame[:, :, 0]

    @staticmethod
    def resize(frame, size):
        return np.resize(frame, (size[1], size[0]))

    @staticmethod
    def absdiff(first, second):
        return np.abs(first.astype(np.int16) - second.astype(np.int16))


@unittest.skipUnless(
    _INTEGRATION_ENABLED,
    "Set INSIGHTER_FACE_INTEGRATION_TESTS=1 for the external generated-data model run.",
)
class RealEmbedderRouteIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        model_root_value = os.environ.get("INSIGHTER_FACE_MODEL_ROOT")
        if not model_root_value:
            raise unittest.SkipTest("INSIGHTER_FACE_MODEL_ROOT is not configured.")

        from face_auth.providers import CPU_PROVIDER
        from face_auth.recognizers import AlignedFace, AuraFaceYuNetRecognizer
        from face_auth.matching import ThresholdRegistry, cosine_similarity

        cls.aligned_face_type = AlignedFace
        cls.embedder = AuraFaceYuNetRecognizer(
            Path(model_root_value),
            providers=(CPU_PROVIDER,),
        )
        cls.crop_a = np.random.default_rng(42).integers(
            0, 256, (112, 112, 3), dtype=np.uint8
        )
        cls.crop_b = np.random.default_rng(43).integers(
            0, 256, (112, 112, 3), dtype=np.uint8
        )
        embedding_a = cls.embedder.embed(cls.aligned_face_type(cls.crop_a, None))
        embedding_b = cls.embedder.embed(cls.aligned_face_type(cls.crop_b, None))
        different_crop_similarity = cosine_similarity(embedding_a, embedding_b)
        if different_crop_similarity >= 1:
            raise unittest.SkipTest("Generated crops did not separate in this model run.")

        # This process-only value separates deterministic synthetic crops; it is not
        # a calibrated threshold or a recommendation.
        os.environ["INSIGHTER_FACE_THRESHOLD"] = str(
            (different_crop_similarity + 1) / 2
        )
        os.environ["INSIGHTER_FACE_KEY"] = secrets.token_urlsafe(48)
        cls.face_key = os.environ["INSIGHTER_FACE_KEY"]
        cls.thresholds = ThresholdRegistry(
            {
                (cls.embedder.metadata.model_id, cls.embedder.metadata.provider):
                    float(os.environ["INSIGHTER_FACE_THRESHOLD"])
            }
        )

        class HybridRecognizer:
            metadata = cls.embedder.metadata

            def __init__(self):
                self.crop = cls.crop_a
                self.prompt_sequence = ("left", "right", "left")
                self.no_face = False
                self.embed_calls = 0
                self.detect_durations = []
                self.embed_durations = []

            def detect_align(self, frame):
                started = time.perf_counter()
                try:
                    if self.no_face:
                        return ()
                    index = min(3, int(frame[0, 0, 0] // 40))
                    direction = (
                        "neutral"
                        if index == 0
                        else self.prompt_sequence[index - 1]
                    )
                    nose_x = {
                        "left": 11.0,
                        "neutral": 15.0,
                        "right": 19.0,
                    }[direction]
                    landmarks = (
                        (10.0, 10.0),
                        (20.0, 10.0),
                        (nose_x, 15.0),
                        (10.0, 20.0),
                        (20.0, 20.0),
                    )
                    return (cls.aligned_face_type(self.crop, landmarks),)
                finally:
                    self.detect_durations.append(time.perf_counter() - started)

            def embed(self, aligned_face):
                started = time.perf_counter()
                self.embed_calls += 1
                try:
                    return cls.embedder.embed(aligned_face)
                finally:
                    self.embed_durations.append(time.perf_counter() - started)

        cls.recognizer = HybridRecognizer()
        cls.generated_cv2 = _GeneratedCv2()

    def setUp(self):
        self.database_directory = tempfile.TemporaryDirectory(
            prefix="face-real-embedder-"
        )
        self.database_path = str(Path(self.database_directory.name) / "isolated.db")
        self.previous_database_path = database.DB_PATH
        database.DB_PATH = self.database_path
        init_users_table()

        self.manager_id = create_test_user(
            "synthetic-manager",
            "synthetic-manager-password",
            "management",
        )
        self.inactive_id = create_test_user(
            "synthetic-inactive",
            "synthetic-inactive-password",
            "management",
        )
        self.admin_id = create_test_user(
            "synthetic-admin",
            "synthetic-admin-password",
            "admin",
        )
        self.locked_id = create_test_user(
            "synthetic-locked",
            "synthetic-locked-password",
            "management",
        )
        connection = database.connect()
        try:
            connection.execute(
                "UPDATE users SET is_active = 0 WHERE id = ?",
                (self.inactive_id,),
            )
            connection.commit()
        finally:
            connection.close()

        self.app_module = importlib.import_module("app")
        self.app = self.app_module.app
        self.client = self.app.test_client()
        self.csrf = self.client.get("/api/csrf-token").get_json()["csrf_token"]
        self.original_limiters = (
            self.app_module._face_challenge_limiter,
            self.app_module._face_challenge_ip_limiter,
            self.app_module._face_inference_ip_limiter,
        )
        self.app_module._face_challenge_limiter = SlidingWindowRateLimiter(10000, 60)
        self.app_module._face_challenge_ip_limiter = KeyedSlidingWindowRateLimiter(
            10000, 60
        )
        self.app_module._face_inference_ip_limiter = KeyedSlidingWindowRateLimiter(
            10000, 60
        )
        self._authenticate_manager()

    def tearDown(self):
        (
            self.app_module._face_challenge_limiter,
            self.app_module._face_challenge_ip_limiter,
            self.app_module._face_inference_ip_limiter,
        ) = self.original_limiters
        database.DB_PATH = self.previous_database_path
        self.database_directory.cleanup()

    def _runtime_patch(self):
        return patch(
            "app._ensure_face_runtime",
            return_value=(
                self.recognizer,
                self.thresholds,
                self.face_key,
            ),
        )

    def _decode_patch(self):
        decoded = [
            (
                np.full((40, 40, 3), index * 40, dtype=np.uint8),
                self.generated_cv2,
            )
            for index in range(4)
        ]
        return patch("app._decode_face_frame", side_effect=decoded)

    def _authenticate_manager(self):
        csrf = self.client.get("/api/csrf-token").get_json()["csrf_token"]
        response = self.client.post(
            "/login",
            data={
                "username": "synthetic-manager",
                "password": "synthetic-manager-password",
                "_csrf_token": csrf,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.csrf = self.client.get("/api/csrf-token").get_json()["csrf_token"]

    def _challenge(self, client, csrf, username):
        with self._runtime_patch():
            return client.post(
                "/api/face/challenge",
                json={"username": username},
                headers={"X-CSRF-Token": csrf},
            )

    def _login(self, client, csrf, username, challenge, *, crop=None, no_face=False):
        self.recognizer.crop = self.crop_a if crop is None else crop
        self.recognizer.prompt_sequence = tuple(challenge["sequence"])
        self.recognizer.no_face = no_face
        payload = {
            "username": username,
            "nonce": challenge["nonce"],
            "sequence": challenge["sequence"],
            "frames": _FRAME_REQUEST,
        }
        with (
            self._runtime_patch(),
            self._decode_patch(),
            patch("app.allow_face_inference_attempt", return_value=True),
        ):
            return client.post(
                "/api/face/login",
                json=payload,
                headers={"X-CSRF-Token": csrf},
            ), payload

    def _new_client_and_csrf(self):
        client = self.app.test_client()
        csrf = client.get("/api/csrf-token").get_json()["csrf_token"]
        return client, csrf

    def _request_timed_login(self, username):
        client, csrf = self._new_client_and_csrf()
        challenge_response = self._challenge(client, csrf, username)
        self.assertEqual(challenge_response.status_code, 200)
        self.recognizer.detect_durations.clear()
        self.recognizer.embed_durations.clear()
        started = time.perf_counter()
        response, _ = self._login(
            client,
            csrf,
            username,
            challenge_response.get_json(),
        )
        return (
            response,
            time.perf_counter() - started,
            sum(self.recognizer.detect_durations),
            sum(self.recognizer.embed_durations),
            len(self.recognizer.detect_durations),
            len(self.recognizer.embed_durations),
            tuple(self.recognizer.detect_durations),
            tuple(self.recognizer.embed_durations),
        )

    def test_real_embedder_routes_and_randomized_generated_timing(self):
        self.recognizer.crop = self.crop_a
        with (
            self._runtime_patch(),
            self._decode_patch(),
            patch("app.allow_face_inference_attempt", return_value=True),
        ):
            enrolled = self.client.post(
                "/api/face/enroll",
                json={
                    "frames": _FRAME_REQUEST,
                    "password": "synthetic-manager-password",
                    "consent": True,
                },
                headers={"X-CSRF-Token": self.csrf},
            )
        self.assertEqual(enrolled.status_code, 200)
        self.assertEqual(enrolled.get_json(), {"enrolled": True})
        self.assertTrue(
            FaceTemplateStore.from_application_database().exists(self.manager_id)
        )

        challenge_response = self._challenge(
            self.client,
            self.csrf,
            "synthetic-manager",
        )
        self.assertEqual(challenge_response.status_code, 200)
        challenge = challenge_response.get_json()
        first_login, replay_payload = self._login(
            self.client,
            self.csrf,
            "synthetic-manager",
            challenge,
        )
        self.assertEqual(first_login.status_code, 200)
        self.assertEqual(first_login.get_json(), {"authenticated": True})

        embeds_before_replay = self.recognizer.embed_calls
        replay_csrf = self.client.get("/api/csrf-token").get_json()["csrf_token"]
        with self._runtime_patch(), patch("app._decode_face_frame") as decode:
            replay = self.client.post(
                "/api/face/login",
                json=replay_payload,
                headers={"X-CSRF-Token": replay_csrf},
            )
        self.assertEqual(replay.status_code, 401)
        decode.assert_not_called()
        self.assertEqual(self.recognizer.embed_calls, embeds_before_replay)

        other_client, other_csrf = self._new_client_and_csrf()
        other_challenge = self._challenge(
            other_client,
            other_csrf,
            "synthetic-manager",
        ).get_json()
        different_crop, _ = self._login(
            other_client,
            other_csrf,
            "synthetic-manager",
            other_challenge,
            crop=self.crop_b,
        )
        self.assertEqual(different_crop.status_code, 401)
        self.assertEqual(different_crop.get_json(), {"authenticated": False})

        wrong_user_client, wrong_user_csrf = self._new_client_and_csrf()
        wrong_user_challenge = self._challenge(
            wrong_user_client,
            wrong_user_csrf,
            "synthetic-unknown",
        ).get_json()
        wrong_user, _ = self._login(
            wrong_user_client,
            wrong_user_csrf,
            "synthetic-unknown",
            wrong_user_challenge,
        )
        self.assertEqual(wrong_user.status_code, 401)

        no_face_client, no_face_csrf = self._new_client_and_csrf()
        no_face_challenge = self._challenge(
            no_face_client,
            no_face_csrf,
            "synthetic-manager",
        ).get_json()
        embeds_before_no_face = self.recognizer.embed_calls
        no_face, _ = self._login(
            no_face_client,
            no_face_csrf,
            "synthetic-manager",
            no_face_challenge,
            no_face=True,
        )
        self.assertEqual(no_face.status_code, 401)
        self.assertEqual(self.recognizer.embed_calls, embeds_before_no_face)
        self.recognizer.no_face = False

        admin_client, admin_csrf = self._new_client_and_csrf()
        admin_challenge = self._challenge(
            admin_client,
            admin_csrf,
            "synthetic-admin",
        ).get_json()
        admin_login, _ = self._login(
            admin_client,
            admin_csrf,
            "synthetic-admin",
            admin_challenge,
        )
        self.assertEqual(admin_login.status_code, 401)
        with admin_client.session_transaction() as session:
            session["user_id"] = self.admin_id
            session["username"] = "synthetic-admin"
            session["role"] = "admin"
            session["csrf_token"] = admin_csrf
        with self._runtime_patch() as ensure_runtime:
            admin_enroll = admin_client.post(
                "/api/face/enroll",
                json={
                    "frames": _FRAME_REQUEST,
                    "password": "synthetic-admin-password",
                    "consent": True,
                },
                headers={"X-CSRF-Token": admin_csrf},
            )
        self.assertEqual(admin_enroll.status_code, 403)
        ensure_runtime.assert_not_called()

        import auth

        for _ in range(3):
            auth.record_face_authentication_failure(
                "synthetic-locked",
                client_ip="127.0.0.1",
            )
        self.assertTrue(
            auth.face_authentication_is_locked(
                "synthetic-locked",
                client_ip="127.0.0.1",
            )
        )

        timing_users = {
            "unknown": "synthetic-unknown-timing",
            "inactive": "synthetic-inactive",
            "admin": "synthetic-admin",
            "locked": "synthetic-locked",
            "eligible": "synthetic-manager",
        }
        expected_status = {
            "unknown": 401,
            "inactive": 401,
            "admin": 401,
            "locked": 401,
            "eligible": 200,
        }
        for label, username in timing_users.items():
            warmup, *_ = self._request_timed_login(username)
            self.assertEqual(warmup.status_code, expected_status[label])

        order = [
            (label, sample)
            for label in timing_users
            for sample in range(30)
        ]
        random.Random(20261129).shuffle(order)
        samples = {label: [] for label in timing_users}
        for label, _sample in order:
            (
                response,
                total_seconds,
                detect_seconds,
                embed_seconds,
                detect_calls,
                embed_calls,
                detect_call_seconds,
                embed_call_seconds,
            ) = self._request_timed_login(timing_users[label])
            self.assertEqual(response.status_code, expected_status[label])
            samples[label].append(
                (
                    total_seconds,
                    detect_seconds,
                    embed_seconds,
                    detect_calls,
                    embed_calls,
                    detect_call_seconds,
                    embed_call_seconds,
                )
            )

        timing_summary = {}
        for label, requests in samples.items():
            total_values = [request[0] for request in requests]
            detect_values = [request[1] for request in requests]
            embed_values = [request[2] for request in requests]
            detect_call_values = [
                value for request in requests for value in request[5]
            ]
            embed_call_values = [
                value for request in requests for value in request[6]
            ]

            def percentile_95(values):
                ordered = sorted(values)
                p95_index = min(len(ordered) - 1, int(0.95 * len(ordered)))
                return ordered[p95_index]

            timing_summary[label] = {
                "samples": len(requests),
                "frames_per_request": len(_FRAME_REQUEST),
                "detection_calls_per_request": sorted(
                    {request[3] for request in requests}
                ),
                "embedding_calls_per_request": sorted(
                    {request[4] for request in requests}
                ),
                "reached_embedding": all(request[4] > 0 for request in requests),
                "median_detect_seconds": statistics.median(detect_values),
                "p95_detect_seconds": percentile_95(detect_values),
                "median_detect_call_seconds": statistics.median(
                    detect_call_values
                ),
                "p95_detect_call_seconds": percentile_95(detect_call_values),
                "median_embed_seconds": statistics.median(embed_values),
                "p95_embed_seconds": percentile_95(embed_values),
                "median_embed_call_seconds": statistics.median(embed_call_values),
                "p95_embed_call_seconds": percentile_95(embed_call_values),
                "median_total_seconds": statistics.median(total_values),
                "p95_total_seconds": percentile_95(total_values),
            }
        print(
            "GENERATED_REAL_EMBEDDER_ROUTE_TIMING="
            + json.dumps(timing_summary, sort_keys=True)
            + " (synthetic only; not a recommendation)"
        )

        with patch.dict(os.environ, {"INSIGHTER_FACE_LOGIN": "0"}):
            disabled = self.client.post(
                "/api/face/challenge",
                json={"username": "synthetic-manager"},
                headers={"X-CSRF-Token": self.csrf},
            )
            self.assertEqual(disabled.status_code, 404)
            disabled_login = self.client.post(
                "/api/face/login",
                json={},
                headers={"X-CSRF-Token": self.csrf},
            )
            self.assertEqual(disabled_login.status_code, 404)
            disabled_enrollment = self.client.post(
                "/api/face/enroll",
                json={},
                headers={"X-CSRF-Token": self.csrf},
            )
            self.assertEqual(disabled_enrollment.status_code, 404)

        current_csrf = self.client.get("/api/csrf-token").get_json()["csrf_token"]
        deleted = self.client.delete(
            "/api/face/template",
            json={"password": "synthetic-manager-password"},
            headers={"X-CSRF-Token": current_csrf},
        )
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(deleted.get_json(), {"deleted": True})
        self.assertFalse(
            FaceTemplateStore.from_application_database().exists(self.manager_id)
        )

import base64
import hashlib
import importlib
import json
import os
import struct
import threading
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

try:
    importlib.import_module("webauthn")
except ImportError:
    WEBAUTHN_IMPORTABLE = False
else:
    WEBAUTHN_IMPORTABLE = True
PASSWORD = "registration-test-password"

if WEBAUTHN_IMPORTABLE:
    import cbor2

    import database
    from auth import init_users_table
    from test_support import (
        create_test_user,
        isolate_database,
        temporary_database_path,
    )
    from webauthn_auth import config, storage
    from webauthn_auth.routes import _decode_credential_id

    isolate_database()
    ORIGIN = config.DEVELOPMENT_ORIGIN
else:
    ORIGIN = "http://localhost:5051"


def _b64url(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _registration_credential(
    options,
    *,
    private_key=None,
    credential_id=None,
    origin=ORIGIN,
    rp_id="localhost",
    invalid_signature=False,
):
    private_key = private_key or ec.generate_private_key(ec.SECP256R1())
    credential_id = credential_id or os.urandom(32)
    client_data = json.dumps(
        {
            "type": "webauthn.create",
            "challenge": options["challenge"],
            "origin": origin,
            "crossOrigin": False,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    public_key = private_key.public_key().public_numbers()
    cose_key = cbor2.dumps(
        {
            1: 2,
            3: -7,
            -1: 1,
            -2: public_key.x.to_bytes(32, "big"),
            -3: public_key.y.to_bytes(32, "big"),
        }
    )
    authenticator_data = (
        hashlib.sha256(rp_id.encode("utf-8")).digest()
        + b"\x45"
        + struct.pack(">I", 0)
        + b"\x00" * 16
        + struct.pack(">H", len(credential_id))
        + credential_id
        + cose_key
    )
    signature = private_key.sign(
        authenticator_data + hashlib.sha256(client_data).digest(),
        ec.ECDSA(hashes.SHA256()),
    )
    if invalid_signature:
        signature = signature[:-1] + bytes([signature[-1] ^ 1])
    attestation = cbor2.dumps(
        {
            "fmt": "packed",
            "authData": authenticator_data,
            "attStmt": {"alg": -7, "sig": signature},
        }
    )
    return {
        "id": _b64url(credential_id),
        "rawId": _b64url(credential_id),
        "type": "public-key",
        "response": {
            "clientDataJSON": _b64url(client_data),
            "attestationObject": _b64url(attestation),
        },
    }, private_key, credential_id


@unittest.skipUnless(WEBAUTHN_IMPORTABLE, "webauthn package is not installed")
class WebAuthnMigrationTests(unittest.TestCase):
    def setUp(self):
        self.database_path = temporary_database_path()
        self.previous_database_path = database.DB_PATH
        database.DB_PATH = self.database_path
        init_users_table()

    def tearDown(self):
        database.DB_PATH = self.previous_database_path
        if os.path.exists(self.database_path):
            os.remove(self.database_path)

    def test_migration_is_versioned_additive_and_idempotent(self):
        conn = database.connect()
        try:
            conn.execute(
                "CREATE TABLE migration_sentinel (value TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT INTO migration_sentinel (value) VALUES ('preserved')"
            )
            conn.commit()
            storage.migrate(conn)
            storage.migrate(conn)
            self.assertEqual(
                conn.execute(
                    "SELECT value FROM migration_sentinel"
                ).fetchone()[0],
                "preserved",
            )
            self.assertEqual(
                conn.execute(
                    "SELECT MAX(version) FROM webauthn_schema_migrations"
                ).fetchone()[0],
                storage.SCHEMA_VERSION,
            )
            self.assertTrue(storage.schema_ready())
        finally:
            conn.close()

    def test_migration_rolls_back_without_users_table(self):
        path = temporary_database_path()
        previous = database.DB_PATH
        database.DB_PATH = path
        conn = database.connect()
        try:
            with self.assertRaises(RuntimeError):
                storage.migrate(conn)
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            self.assertNotIn("webauthn_schema_migrations", tables)
        finally:
            conn.close()
            database.DB_PATH = previous
            os.remove(path)


@unittest.skipUnless(WEBAUTHN_IMPORTABLE, "webauthn package is not installed")
class WebAuthnRegistrationRouteTests(unittest.TestCase):
    def setUp(self):
        self.database_path = temporary_database_path()
        self.previous_database_path = database.DB_PATH
        database.DB_PATH = self.database_path
        self.environment = patch.dict(
            os.environ,
            {
                "INSIGHTER_WEBAUTHN_ENABLED": "1",
                "INSIGHTER_DISABLE_BACKGROUND_SIM": "1",
                "INSIGHTER_LLM_WARMUP": "0",
            },
        )
        self.environment.start()
        init_users_table()
        self.user_id = create_test_user("webauthn-user", PASSWORD, "management")
        self.other_user_id = create_test_user(
            "webauthn-other", "other-registration-password", "management"
        )
        conn = database.connect()
        try:
            storage.migrate(conn)
        finally:
            conn.close()
        import app

        self.app_module = app
        self.app = app.app
        self.client = self.app.test_client()
        from webauthn_auth import routes
        from face_auth.rate_limit import KeyedSlidingWindowRateLimiter

        self.routes = routes
        self.original_ip_limiter = routes._rate_by_ip
        self.original_user_limiter = routes._rate_by_user
        routes._rate_by_ip = KeyedSlidingWindowRateLimiter(10, 60)
        routes._rate_by_user = KeyedSlidingWindowRateLimiter(5, 60)
        self.csrf = self.client.get(
            "/api/csrf-token", base_url=ORIGIN
        ).get_json()["csrf_token"]
        login = self.client.post(
            "/login?next=%2Fwebauthn%2Fregister",
            base_url=ORIGIN,
            data={
                "username": "webauthn-user",
                "password": PASSWORD,
                "_csrf_token": self.csrf,
            },
        )
        self.assertEqual(login.status_code, 302)
        self.csrf = self.client.get(
            "/api/csrf-token", base_url=ORIGIN
        ).get_json()["csrf_token"]

    def tearDown(self):
        self.routes._rate_by_ip = self.original_ip_limiter
        self.routes._rate_by_user = self.original_user_limiter
        self.environment.stop()
        database.DB_PATH = self.previous_database_path
        if os.path.exists(self.database_path):
            os.remove(self.database_path)

    def _post(self, path, payload, *, csrf=True, origin=ORIGIN, client=None):
        headers = {"Origin": origin}
        if csrf:
            headers["X-CSRF-Token"] = self.csrf
        return (client or self.client).post(
            path, base_url=ORIGIN, json=payload, headers=headers
        )

    def _start_registration(self, *, real_step_up=False, consent=True, client=None):
        if real_step_up:
            response = self._post(
                "/api/webauthn/registration/options",
                {"password": PASSWORD, "consent": consent},
                client=client,
            )
        else:
            with patch(
                "webauthn_auth.routes._password_step_up", return_value=True
            ):
                response = self._post(
                    "/api/webauthn/registration/options",
                    {"password": PASSWORD, "consent": consent},
                    client=client,
                )
        return response

    def _verify(self, transaction_id, credential, *, client=None):
        return self._post(
            "/api/webauthn/registration/verify",
            {"transaction_id": transaction_id, "credential": credential},
            client=client,
        )

    def test_successful_registration_requires_password_step_up_and_consent(self):
        response = self._start_registration(real_step_up=True)
        self.assertEqual(response.status_code, 200)
        result = response.get_json()
        credential, _, _ = _registration_credential(result["options"])
        verified = self._verify(result["transaction_id"], credential)
        self.assertEqual(verified.status_code, 200)
        self.assertTrue(verified.get_json()["registered"])
        listed = self.client.get(
            "/api/webauthn/credentials", base_url=ORIGIN
        ).get_json()["credentials"]
        self.assertEqual(len(listed), 1)
        self.assertFalse(listed[0]["revoked"])

    def test_missing_password_step_up_is_rejected(self):
        response = self._post(
            "/api/webauthn/registration/options",
            {"password": "", "consent": True},
        )
        self.assertEqual(response.status_code, 403)

    def test_incorrect_password_step_up_is_rejected(self):
        response = self._post(
            "/api/webauthn/registration/options",
            {"password": "incorrect-password", "consent": True},
        )
        self.assertEqual(response.status_code, 403)

    def test_missing_consent_is_rejected(self):
        response = self._start_registration(consent=False)
        self.assertEqual(response.status_code, 400)

    def test_registration_options_are_rate_limited_per_account(self):
        for _ in range(5):
            self.assertEqual(self._start_registration().status_code, 200)
        self.assertEqual(self._start_registration().status_code, 429)

    def test_invalid_registration_response_is_rejected(self):
        result = self._start_registration().get_json()
        verified = self._verify(result["transaction_id"], {"malformed": True})
        self.assertEqual(verified.status_code, 400)

    def test_invalid_attestation_signature_is_rejected(self):
        result = self._start_registration().get_json()
        credential, _, _ = _registration_credential(
            result["options"], invalid_signature=True
        )
        verified = self._verify(result["transaction_id"], credential)
        self.assertEqual(verified.status_code, 400)

    def test_incorrect_origin_is_rejected(self):
        result = self._start_registration().get_json()
        credential, _, _ = _registration_credential(
            result["options"], origin="http://attacker.example"
        )
        verified = self._verify(result["transaction_id"], credential)
        self.assertEqual(verified.status_code, 400)

    def test_incorrect_rp_id_is_rejected(self):
        result = self._start_registration().get_json()
        credential, _, _ = _registration_credential(
            result["options"], rp_id="attacker.example"
        )
        verified = self._verify(result["transaction_id"], credential)
        self.assertEqual(verified.status_code, 400)

    def test_expired_challenge_is_rejected(self):
        result = self._start_registration().get_json()
        transaction_hash = hashlib.sha256(
            result["transaction_id"].encode("ascii")
        ).hexdigest()
        conn = database.connect()
        try:
            conn.execute(
                """UPDATE webauthn_registration_transactions SET expires_at = 0
                   WHERE transaction_hash = ?""",
                (transaction_hash,),
            )
            conn.commit()
        finally:
            conn.close()
        credential, _, _ = _registration_credential(result["options"])
        self.assertEqual(
            self._verify(result["transaction_id"], credential).status_code, 400
        )

    def test_registration_challenge_is_single_use(self):
        result = self._start_registration().get_json()
        credential, _, _ = _registration_credential(result["options"])
        self.assertEqual(
            self._verify(result["transaction_id"], credential).status_code, 200
        )
        self.assertEqual(
            self._verify(result["transaction_id"], credential).status_code, 400
        )

    def test_duplicate_credential_is_rejected(self):
        first = self._start_registration().get_json()
        credential, private_key, credential_id = _registration_credential(
            first["options"]
        )
        self.assertEqual(
            self._verify(first["transaction_id"], credential).status_code, 200
        )
        second = self._start_registration().get_json()
        duplicate, _, _ = _registration_credential(
            second["options"],
            private_key=private_key,
            credential_id=credential_id,
        )
        self.assertEqual(
            self._verify(second["transaction_id"], duplicate).status_code, 409
        )

    def test_unauthorized_and_inactive_accounts_cannot_register(self):
        anonymous = self.app.test_client()
        csrf = anonymous.get("/api/csrf-token", base_url=ORIGIN).get_json()[
            "csrf_token"
        ]
        response = anonymous.post(
            "/api/webauthn/registration/options",
            base_url=ORIGIN,
            json={"password": PASSWORD, "consent": True},
            headers={"Origin": ORIGIN, "X-CSRF-Token": csrf},
        )
        self.assertEqual(response.status_code, 401)
        conn = database.connect()
        try:
            conn.execute(
                "UPDATE users SET is_active = 0 WHERE id = ?", (self.user_id,)
            )
            conn.commit()
        finally:
            conn.close()
        response = self._start_registration()
        self.assertEqual(response.status_code, 401)

    def test_credential_can_be_revoked_with_password_step_up(self):
        result = self._start_registration().get_json()
        credential, _, _ = _registration_credential(result["options"])
        self.assertEqual(
            self._verify(result["transaction_id"], credential).status_code, 200
        )
        listed = self.client.get(
            "/api/webauthn/credentials", base_url=ORIGIN
        ).get_json()["credentials"]
        revoked = self._post(
            "/api/webauthn/credentials/revoke",
            {"credential_id": listed[0]["credential_id"], "password": PASSWORD},
        )
        self.assertEqual(revoked.status_code, 200)
        self.assertTrue(revoked.get_json()["revoked"])
        credentials = self.client.get(
            "/api/webauthn/credentials", base_url=ORIGIN
        ).get_json()["credentials"]
        self.assertTrue(credentials[0]["revoked"])

    def test_credential_ownership_is_enforced(self):
        result = self._start_registration().get_json()
        credential, _, _ = _registration_credential(result["options"])
        self.assertEqual(
            self._verify(result["transaction_id"], credential).status_code, 200
        )
        credential_ref = self.client.get(
            "/api/webauthn/credentials", base_url=ORIGIN
        ).get_json()["credentials"][0]["credential_id"]
        other = self.app.test_client()
        csrf = other.get("/api/csrf-token", base_url=ORIGIN).get_json()[
            "csrf_token"
        ]
        other.post(
            "/login",
            base_url=ORIGIN,
            data={
                "username": "webauthn-other",
                "password": "other-registration-password",
                "_csrf_token": csrf,
            },
        )
        other_csrf = other.get("/api/csrf-token", base_url=ORIGIN).get_json()[
            "csrf_token"
        ]
        response = other.post(
            "/api/webauthn/credentials/revoke",
            base_url=ORIGIN,
            json={
                "credential_id": credential_ref,
                "password": "other-registration-password",
            },
            headers={"Origin": ORIGIN, "X-CSRF-Token": other_csrf},
        )
        self.assertEqual(response.status_code, 404)

    def test_csrf_and_origin_are_required(self):
        no_csrf = self._post(
            "/api/webauthn/registration/options",
            {"password": PASSWORD, "consent": True},
            csrf=False,
        )
        self.assertEqual(no_csrf.status_code, 400)
        wrong_origin = self._post(
            "/api/webauthn/registration/options",
            {"password": PASSWORD, "consent": True},
            origin="http://attacker.example",
        )
        self.assertEqual(wrong_origin.status_code, 403)

    def test_session_binding_and_concurrent_consumption(self):
        result = self._start_registration().get_json()
        self.client.post(
            "/logout",
            base_url=ORIGIN,
            headers={"X-CSRF-Token": self.csrf, "Origin": ORIGIN},
        )
        login_csrf = self.client.get(
            "/api/csrf-token", base_url=ORIGIN
        ).get_json()["csrf_token"]
        self.client.post(
            "/login",
            base_url=ORIGIN,
            data={
                "username": "webauthn-user",
                "password": PASSWORD,
                "_csrf_token": login_csrf,
            },
        )
        self.csrf = self.client.get(
            "/api/csrf-token", base_url=ORIGIN
        ).get_json()["csrf_token"]
        challenge = storage.consume_registration_transaction(
            result["transaction_id"],
            hashlib.sha256(
                self.client.get_cookie("session").value.encode("ascii")
            ).hexdigest(),
            self.user_id,
        )
        self.assertIsNone(challenge)

        concurrent = self._start_registration().get_json()
        outcomes = []
        barrier = threading.Barrier(2)

        session_hash = hashlib.sha256(
            self.client.get_cookie("session").value.encode("ascii")
        ).hexdigest()

        def consume_current_session():
            barrier.wait()
            outcomes.append(
                storage.consume_registration_transaction(
                    concurrent["transaction_id"], session_hash, self.user_id
                )
            )

        threads = [threading.Thread(target=consume_current_session) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sum(value is not None for value in outcomes), 1)

    def test_browser_page_has_restrictive_headers_and_disabled_route_is_hidden(self):
        page = self.client.get("/webauthn/register", base_url=ORIGIN)
        page.close()
        self.assertEqual(page.status_code, 200)
        self.assertIn("frame-ancestors 'none'", page.headers["Content-Security-Policy"])
        self.assertEqual(page.headers["Cache-Control"], "no-store")
        with patch.dict(os.environ, {"INSIGHTER_WEBAUTHN_ENABLED": "0"}):
            disabled = self.client.get("/webauthn/register", base_url=ORIGIN)
        self.assertEqual(disabled.status_code, 404)

    def test_browser_login_preserves_csrf_session_before_password_login(self):
        anonymous = self.app.test_client()
        csrf = anonymous.get("/api/csrf-token", base_url=ORIGIN).get_json()[
            "csrf_token"
        ]
        status = anonymous.get("/api/webauthn/session", base_url=ORIGIN)
        self.assertEqual(status.get_json(), {"authenticated": False})
        with patch("app.log_action"):
            response = anonymous.post(
                "/login",
                base_url=ORIGIN,
                data={
                    "username": "webauthn-user",
                    "password": PASSWORD,
                    "_csrf_token": csrf,
                },
            )
        self.assertEqual(response.status_code, 302)

    def test_credential_id_parser_rejects_malformed_and_oversized_values(self):
        self.assertIsNone(_decode_credential_id("!!"))
        self.assertIsNone(_decode_credential_id("A" * 1400))
        self.assertEqual(_decode_credential_id(_b64url(b"credential")), b"credential")


if __name__ == "__main__":
    unittest.main()

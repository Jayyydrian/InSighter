import base64
import binascii
import hashlib
import re
from datetime import datetime, timezone
from pathlib import Path

from flask import Blueprint, Response, current_app, jsonify, request, session
from webauthn.helpers.exceptions import WebAuthnException
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge

from auth import current_user, verify_password
from face_auth.rate_limit import KeyedSlidingWindowRateLimiter
from webauthn_auth import config, service, storage

blueprint = Blueprint("webauthn_registration", __name__)
_rate_by_ip = KeyedSlidingWindowRateLimiter(10, 60)
_rate_by_user = KeyedSlidingWindowRateLimiter(5, 60)
_ASSET_DIRECTORY = Path(__file__).parent
_CREDENTIAL_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,1400}$")
_MAX_CREDENTIAL_ID_BYTES = 1023


def _session_hash():
    return hashlib.sha256(session.sid.encode("ascii")).hexdigest()


def _request_origin_allowed():
    return (
        request.scheme == "http"
        and request.host == "localhost:5051"
        and (
            request.method not in {"POST", "PUT", "PATCH", "DELETE"}
            or request.headers.get("Origin") == config.DEVELOPMENT_ORIGIN
        )
    )


def _rate_limited(user):
    client_ip = request.remote_addr or "unknown"
    return not (
        _rate_by_ip.allow(client_ip)
        and _rate_by_user.allow(str(user["id"]))
    )


def _json_payload(expected_fields, *, max_bytes=None):
    if max_bytes is not None:
        request.max_content_length = max_bytes
    if not request.is_json:
        return None
    try:
        payload = request.get_json(silent=False)
    except (BadRequest, RequestEntityTooLarge):
        return None
    if not isinstance(payload, dict) or set(payload) != expected_fields:
        return None
    return payload


def _password_step_up(user, password):
    if not isinstance(password, str) or not password:
        return False
    encoded = storage.password_hash_for_user(user["id"])
    return bool(encoded and verify_password(password, encoded))


def _decode_credential_id(value):
    if not isinstance(value, str) or not _CREDENTIAL_ID_RE.fullmatch(value):
        return None
    try:
        decoded = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (ValueError, binascii.Error):
        return None
    return decoded if 0 < len(decoded) <= _MAX_CREDENTIAL_ID_BYTES else None


@blueprint.before_request
def enforce_development_origin():
    if not config.enabled():
        return jsonify({"error": "Not found."}), 404
    if not _request_origin_allowed():
        return jsonify({"error": "Request origin is not allowed."}), 403
    return None


@blueprint.after_request
def set_security_headers(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; script-src 'self'; connect-src 'self'; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    )
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@blueprint.get("/webauthn/register")
def registration_page():
    page = (_ASSET_DIRECTORY / "registration.html").read_text(encoding="utf-8")
    return Response(page, mimetype="text/html")


@blueprint.get("/webauthn/registration.js")
def registration_script():
    script = (_ASSET_DIRECTORY / "registration.js").read_text(encoding="utf-8")
    return Response(script, mimetype="text/javascript")


@blueprint.get("/api/webauthn/session")
def session_status():
    user = current_user()
    if not user:
        return jsonify({"authenticated": False})
    return jsonify({"authenticated": True, "username": user["username"]})


@blueprint.post("/api/webauthn/registration/options")
def registration_options():
    user = current_user()
    if not user:
        return jsonify({"error": "Authentication required."}), 401
    if not storage.schema_ready():
        return jsonify({"error": "WebAuthn registration is not configured."}), 503
    if _rate_limited(user):
        return jsonify({"error": "Too many requests."}), 429
    payload = _json_payload({"password", "consent"})
    if not payload:
        return jsonify({"error": "Invalid request."}), 400
    password = payload.pop("password")
    consent = payload["consent"]
    if consent is not True:
        return jsonify({"error": "Explicit consent is required."}), 400
    if not _password_step_up(user, password):
        return jsonify({"error": "Password reauthentication failed."}), 403

    options, transaction_id, challenge = service.create_registration_options(user)
    storage.issue_registration_transaction(
        transaction_id,
        _session_hash(),
        user["id"],
        challenge,
        config.CHALLENGE_TTL_SECONDS,
    )
    return jsonify({"options": options, "transaction_id": transaction_id})


@blueprint.post("/api/webauthn/registration/verify")
def registration_verify():
    user = current_user()
    if not user:
        return jsonify({"error": "Authentication required."}), 401
    if not storage.schema_ready():
        return jsonify({"error": "WebAuthn registration is not configured."}), 503
    if _rate_limited(user):
        return jsonify({"error": "Too many requests."}), 429
    payload = _json_payload(
        {"transaction_id", "credential"},
        max_bytes=config.MAX_REGISTRATION_RESPONSE_BYTES,
    )
    if (
        not payload
        or not isinstance(payload["transaction_id"], str)
        or not 1 <= len(payload["transaction_id"]) <= 128
        or not isinstance(payload["credential"], dict)
    ):
        return jsonify({"error": "Invalid registration response."}), 400

    challenge = storage.consume_registration_transaction(
        payload["transaction_id"], _session_hash(), user["id"]
    )
    if challenge is None:
        return jsonify({"error": "Registration challenge is invalid or expired."}), 400
    try:
        verified = service.verify_registration(payload["credential"], challenge)
    except (WebAuthnException, TypeError, ValueError):
        current_app.logger.info("WebAuthn registration rejected: verification_failed")
        return jsonify({"error": "Registration response could not be verified."}), 400

    payload.clear()
    if not verified.user_verified:
        return jsonify({"error": "User verification was not completed."}), 400
    saved = storage.save_credential(
        user["id"],
        verified.credential_id,
        verified.credential_public_key,
        verified.sign_count,
    )
    if not saved:
        current_app.logger.info("WebAuthn registration rejected: duplicate_credential")
        return jsonify({"error": "Credential is already registered."}), 409
    return jsonify({"registered": True})


@blueprint.get("/api/webauthn/credentials")
def credentials():
    user = current_user()
    if not user:
        return jsonify({"error": "Authentication required."}), 401
    if not storage.schema_ready():
        return jsonify({"error": "WebAuthn registration is not configured."}), 503
    result = []
    for row in storage.list_credentials(user["id"]):
        result.append(
            {
                "credential_id": base64.urlsafe_b64encode(bytes(row[0]))
                .rstrip(b"=")
                .decode("ascii"),
                "created_at": datetime.fromtimestamp(
                    row[1], timezone.utc
                ).isoformat(),
                "last_used_at": (
                    datetime.fromtimestamp(row[2], timezone.utc).isoformat()
                    if row[2] is not None
                    else None
                ),
                "revoked": row[3] is not None,
            }
        )
    return jsonify({"credentials": result})


@blueprint.post("/api/webauthn/credentials/revoke")
def revoke_credential():
    user = current_user()
    if not user:
        return jsonify({"error": "Authentication required."}), 401
    if not storage.schema_ready():
        return jsonify({"error": "WebAuthn registration is not configured."}), 503
    if _rate_limited(user):
        return jsonify({"error": "Too many requests."}), 429
    payload = _json_payload({"credential_id", "password"})
    if not payload:
        return jsonify({"error": "Invalid request."}), 400
    credential_id = _decode_credential_id(payload["credential_id"])
    password = payload.pop("password")
    if credential_id is None:
        return jsonify({"error": "Credential could not be revoked."}), 404
    if not _password_step_up(user, password):
        return jsonify({"error": "Password reauthentication failed."}), 403
    if not storage.revoke_credential(user["id"], credential_id):
        return jsonify({"error": "Credential could not be revoked."}), 404
    return jsonify({"revoked": True})

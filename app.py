import json
import logging
import math
import os
import re
import os
import threading
from pathlib import Path
from functools import wraps

from flask import Flask, jsonify, request, redirect, url_for, session
from werkzeug.exceptions import BadRequest
from model import (
    _scoreable_observations,
    get_learned_role_baselines,
    score_users,
    get_recent_alerts,
    inject_live_event,
)
from generate_logs import generate
from llm_advisor import (
    check_ollama_reachability,
    explain_alert,
    get_llm_runtime_stats,
    set_warmup_state,
    warm_up_model,
)
from role_baseline import ROLE_BASELINE_FEATURES, build_role_baseline_features
from auth import (
    admin_required,
    compliance_required,
    DatabaseSessionInterface,
    init_users_table,
    login_required,
    log_action,
    authenticate_login,
    establish_authenticated_session,
    consume_face_challenge,
    issue_face_challenge,
    record_face_authentication_failure,
    current_user,
    allow_face_inference_attempt,
    face_authentication_is_locked,
    clear_face_authentication_failures,
    FACE_CHALLENGE_TTL_SECONDS,
    find_active_user_by_username,
    current_user,
    rotate_session,
)
from ingestion import (
    active_directory_status,
    ensure_logs_schema,
    ingest_from_configured_source,
    store_events,
)
from host_binding import warn_if_non_loopback_host
from database import Row, connect, ensure_database
from privacy import hash_identifier
import psutil, time, secrets, requests
from sector_config import DEFAULT_SECTOR, SECTORS, get_active_sector, get_sector_config, monitoring_scope as calculate_monitoring_scope
from risk_thresholds import get_thresholds, validate_thresholds
from face_auth.crypto import require_face_key
from face_auth.errors import (
    FaceAuthError,
    FaceDependenciesMissing,
    ModelMismatchError,
    ModelAssetsMissing,
)
from face_auth.frames import (
    MAX_FRAME_HEIGHT,
    MAX_FACE_REQUEST_BYTES,
    MAX_FRAME_WIDTH,
    InvalidFaceRequest,
    parse_face_frames,
    validate_face_image_header,
)
from face_auth.liveness import (
    demo_frame_variation_passes,
    demo_head_turn_sequence_passes,
)
from face_auth.matching import ThresholdRegistry, match_template
from face_auth.providers import CPU_PROVIDER, CUDA_PROVIDER
from face_auth.rate_limit import (
    KeyedSlidingWindowRateLimiter,
    SlidingWindowRateLimiter,
)
from face_auth.store import FaceTemplateStore

logger = logging.getLogger(__name__)
demo_liveness_passes = demo_frame_variation_passes

app = Flask(__name__)
app.secret_key = os.environ.get("INSIGHTER_SECRET_KEY")
if not app.secret_key:
    raise RuntimeError("Set INSIGHTER_SECRET_KEY to a stable, randomly generated secret")
if os.environ.get("INSIGHTER_FACE_LOGIN") == "1":
    require_face_key()
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("INSIGHTER_COOKIE_SECURE", "1") == "1"
app.session_interface = DatabaseSessionInterface()
if os.environ.get("INSIGHTER_WEBAUTHN_ENABLED") == "1":
    from webauthn_auth.routes import blueprint as webauthn_blueprint

    app.register_blueprint(webauthn_blueprint)
# Lets desktop_app/server_launcher.py tell a genuinely-fresh backend process apart
# from a stale one left running from before app.py was last edited on disk, instead
# of silently reusing whatever already answers on the port (see /api/_backend-info).
_APP_FILE_MTIME = os.path.getmtime(__file__)
_face_recognizer = None
_face_recognizer_lock = threading.Lock()
_face_challenge_limiter = SlidingWindowRateLimiter(60, 60)
_face_challenge_ip_limiter = KeyedSlidingWindowRateLimiter(10, 60)
_face_inference_ip_limiter = KeyedSlidingWindowRateLimiter(5, 60)


class FaceRuntimeUnavailable(RuntimeError):
    pass


def _face_login_enabled():
    return os.environ.get("INSIGHTER_FACE_LOGIN") == "1"


def _get_face_recognizer():
    global _face_recognizer
    if _face_recognizer is not None:
        return _face_recognizer

    model_root = os.environ.get("INSIGHTER_FACE_MODEL_ROOT")
    if not model_root:
        raise ModelAssetsMissing("INSIGHTER_FACE_MODEL_ROOT is not configured.")
    from face_auth.download_models import PROJECT_ROOT

    resolved_root = Path(model_root).expanduser().resolve()
    if resolved_root == PROJECT_ROOT or PROJECT_ROOT in resolved_root.parents:
        raise ModelAssetsMissing("Face model assets must be outside the repository.")
    requested_provider = os.environ.get("INSIGHTER_FACE_PROVIDER", CPU_PROVIDER)
    if requested_provider not in {CPU_PROVIDER, CUDA_PROVIDER}:
        raise ValueError("INSIGHTER_FACE_PROVIDER is invalid.")
    providers = (
        (CUDA_PROVIDER, CPU_PROVIDER)
        if requested_provider == CUDA_PROVIDER
        else (CPU_PROVIDER,)
    )
    from face_auth.recognizers import AuraFaceYuNetRecognizer

    with _face_recognizer_lock:
        if _face_recognizer is None:
            _face_recognizer = AuraFaceYuNetRecognizer(resolved_root, providers)
    return _face_recognizer


def _ensure_face_runtime():
    if not _face_login_enabled():
        raise FaceDependenciesMissing("Face login is disabled.")
    face_key = require_face_key()
    try:
        recognizer = _get_face_recognizer()
    except Exception as exc:
        logger.warning(
            "Face recognizer initialization failed: %s",
            type(exc).__name__,
        )
        raise FaceRuntimeUnavailable("Face recognizer is unavailable.") from exc
    raw_threshold = os.environ.get("INSIGHTER_FACE_THRESHOLD")
    if raw_threshold is None:
        raise ValueError("INSIGHTER_FACE_THRESHOLD is not configured.")
    try:
        threshold = float(raw_threshold)
    except ValueError as exc:
        raise ValueError("INSIGHTER_FACE_THRESHOLD is invalid.") from exc
    thresholds = ThresholdRegistry(
        {(recognizer.metadata.model_id, recognizer.metadata.provider): threshold}
    )
    return recognizer, thresholds, face_key


def _unavailable_face_response(exc):
    logger.warning("Face authentication unavailable: %s", type(exc).__name__)
    return jsonify({"status": "unavailable"}), 503


def _read_face_json():
    if request.mimetype != "application/json":
        raise InvalidFaceRequest("Invalid face request.")
    content_length = request.content_length
    if (
        content_length is None
        or content_length <= 0
        or content_length > MAX_FACE_REQUEST_BYTES
    ):
        raise InvalidFaceRequest("Invalid face request.")
    raw_body = request.get_data(cache=False)
    if len(raw_body) > MAX_FACE_REQUEST_BYTES:
        raise InvalidFaceRequest("Invalid face request.")
    try:
        payload = json.loads(raw_body)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise InvalidFaceRequest("Invalid face request.") from None
    finally:
        raw_body = b""
    if not isinstance(payload, dict):
        raise InvalidFaceRequest("Invalid face request.")
    return payload


def _face_login_response_time(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        try:
            minimum = float(os.environ.get("INSIGHTER_FACE_MIN_LOGIN_SECONDS", "0.25"))
        except ValueError as exc:
            raise RuntimeError(
                "INSIGHTER_FACE_MIN_LOGIN_SECONDS must be a non-negative number."
            ) from exc
        if not math.isfinite(minimum) or not 0 <= minimum <= 2:
            raise RuntimeError(
                "INSIGHTER_FACE_MIN_LOGIN_SECONDS must be between 0 and 2."
            )
        started = time.perf_counter()
        response = view(*args, **kwargs)
        remaining = minimum - (time.perf_counter() - started)
        if remaining > 0:
            time.sleep(remaining)
        return response

    return wrapped


def _face_feature_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not _face_login_enabled():
            return jsonify({"error": "Not found."}), 404
        return view(*args, **kwargs)

    return wrapped


def _verify_face_step_up(user, password):
    if not isinstance(password, str) or not password:
        return False
    verified, _ = authenticate_login(user["username"], password)
    return bool(verified and verified["id"] == user["id"])


def _face_username(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise InvalidFaceRequest("Invalid face request.")
    return value.strip().casefold()


def _decode_face_frame(data):
    import numpy as np

    content_type = "image/png" if data.startswith(b"\x89PNG\r\n\x1a\n") else "image/jpeg"
    validate_face_image_header(data, content_type)

    from face_auth.recognizers import _require_module

    cv2 = _require_module("cv2")
    try:
        frame = cv2.imdecode(
            np.frombuffer(data, dtype=np.uint8),
            cv2.IMREAD_COLOR,
        )
    except cv2.error:
        raise InvalidFaceRequest("Invalid face request.") from None
    if (
        frame is None
        or len(frame.shape) != 3
        or frame.shape[2] != 3
        or frame.shape[1] > MAX_FRAME_WIDTH
        or frame.shape[0] > MAX_FRAME_HEIGHT
    ):
        raise InvalidFaceRequest("Invalid face request.")
    return frame, cv2


def _face_embedding(encoded_frames, recognizer, prompt_sequence=None):
    frames = []
    try:
        cv2 = None
        for encoded in encoded_frames:
            frame, cv2 = _decode_face_frame(encoded)
            frames.append(frame)
        if not demo_liveness_passes(frames, cv2):
            return None, "frame_variation_failed"

        embeddings = []
        landmarks_by_frame = []
        for frame in frames:
            aligned_faces = recognizer.detect_align(frame)
            if len(aligned_faces) != 1:
                return None, "face_detection_failed"
            aligned_face = aligned_faces[0]
            landmarks = getattr(aligned_face, "landmarks", None)
            if prompt_sequence is not None:
                if landmarks is None:
                    return None, "head_turn_failed"
                landmarks_by_frame.append(landmarks)
            embeddings.append(recognizer.embed(aligned_face))
            del aligned_face, aligned_faces

        if prompt_sequence is not None and not demo_head_turn_sequence_passes(
            landmarks_by_frame, prompt_sequence
        ):
            return None, "head_turn_failed"

        mean_embedding = tuple(
            sum(values) / len(values)
            for values in zip(*embeddings, strict=True)
        )
        from face_auth.matching import normalize_embedding

        return normalize_embedding(mean_embedding), None
    finally:
        frames.clear()


def _active_face_user(username):
    return find_active_user_by_username(username)


def _audit_face_login_failure(username, category):
    log_action(username or "unknown", "FACE_LOGIN_FAILED", f"category={category}")


def _face_login_failure(username, category, *, count_failure=True):
    retry_after = (
        record_face_authentication_failure(username)
        if count_failure
        else None
    )
    if retry_after:
        log_action(
            username or "unknown",
            "FACE_LOGIN_LOCKOUT",
            "category=attempt_limit",
        )
    else:
        _audit_face_login_failure(username, category)
    logger.info("Face login rejected: %s", category)
    return jsonify({"authenticated": False}), 401


def _parse_face_request(expected_fields):
    payload = _read_face_json()
    if set(payload) != expected_fields:
        payload.clear()
        raise InvalidFaceRequest("Invalid face request.")
    return payload


ensure_database()
startup_conn = connect()
has_logs = startup_conn.execute(
    "SELECT name FROM sqlite_master WHERE type='table' AND name='logs'"
).fetchone()
startup_conn.close()
if not has_logs:
    generate()

init_users_table()  # creates `users` table + seeds admin/manager accounts if missing
ensure_logs_schema()

# ── Process-level resource tracker ──────────────────────────────────────────
_proc = psutil.Process(os.getpid())
_proc.cpu_percent(interval=None)   # prime the counter (first call always 0)

_stats = {
    "ml_inference_ms":  0.0,
    "db_read_ms":       0.0,
    "db_write_ms":      0.0,
    "events_total":     0,
    "events_per_sec":   0.0,
    "last_tick_ms":     0.0,
    "_tick_times":      [],   # internal ring buffer for eps
}
_stats_lock = threading.Lock()

def record_tick(ml_ms, db_read_ms, db_write_ms):
    now = time.time()
    with _stats_lock:
        _stats["ml_inference_ms"] = round(ml_ms, 2)
        _stats["db_read_ms"]      = round(db_read_ms, 2)
        _stats["db_write_ms"]     = round(db_write_ms, 2)
        _stats["last_tick_ms"]    = round(ml_ms + db_read_ms + db_write_ms, 2)
        _stats["events_total"]   += 1
        _stats["_tick_times"].append(now)
        # keep last 10 timestamps to compute events/sec
        _stats["_tick_times"] = _stats["_tick_times"][-10:]
        times = _stats["_tick_times"]
        if len(times) >= 2:
            span = times[-1] - times[0]
            _stats["events_per_sec"] = round((len(times) - 1) / span, 2) if span > 0 else 0.0

@app.route("/api/_backend-info")
def backend_info():
    """Unauthenticated freshness probe for desktop_app/server_launcher.py."""
    return jsonify({"pid": os.getpid(), "app_mtime": _APP_FILE_MTIME})


@app.before_request
def enforce_csrf():
    if request.path.startswith("/api/face/") and not _face_login_enabled():
        return jsonify({"error": "Not found."}), 404
    if (
        request.path.startswith("/api/webauthn/")
        and os.environ.get("INSIGHTER_WEBAUTHN_ENABLED") != "1"
    ):
        return jsonify({"error": "Not found."}), 404
    if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return None
    if request.path == "/api/ingest":
        if _sensor_token_authorized():
            return None
        if request.headers.get("Authorization", "").startswith("Bearer "):
            return jsonify({"error": "Invalid sensor authentication."}), 401
    expected = session.get("csrf_token")
    supplied = request.headers.get("X-CSRF-Token") or request.form.get("_csrf_token")
    if not expected or not supplied or not secrets.compare_digest(expected, supplied):
        return jsonify({"error": "CSRF validation failed."}), 400
    return None


def _sensor_token_authorized():
    configured_token = os.environ.get("INSIGHTER_SENSOR_API_TOKEN", "").strip()
    authorization = request.headers.get("Authorization", "")
    if len(configured_token) < 32 or not authorization.startswith("Bearer "):
        return False
    supplied_token = authorization[7:].strip()
    return bool(supplied_token) and secrets.compare_digest(
        configured_token, supplied_token
    )


@app.route("/api/csrf-token")
def csrf_token():
    session.setdefault("csrf_token", secrets.token_urlsafe(32))
    return jsonify({"csrf_token": session["csrf_token"]})


@app.route("/api/features")
def application_features():
    return jsonify({"face_login": _face_login_enabled()})


@app.route("/api/face/challenge", methods=["POST"])
def face_challenge():
    if not _face_login_enabled():
        return jsonify({"error": "Not found."}), 404
    client_ip = request.remote_addr or "unknown"
    if not _face_challenge_ip_limiter.allow(client_ip):
        logger.info("Face challenge rejected: per_ip_rate_limit")
        return jsonify({"status": "unavailable"}), 429
    if not _face_challenge_limiter.allow():
        logger.info("Face challenge rejected: rate_limit")
        return jsonify({"status": "unavailable"}), 503
    try:
        payload = _parse_face_request({"username"})
        username = _face_username(payload["username"])
        payload.clear()
    except InvalidFaceRequest:
        logger.info("Face challenge rejected: input_rejected")
        return jsonify({"error": "Invalid request."}), 400
    try:
        _ensure_face_runtime()
    except (FaceRuntimeUnavailable, FaceAuthError, RuntimeError, ValueError) as exc:
        return _unavailable_face_response(exc)
    prompt_sequence = [
        secrets.choice(("left", "right"))
        for _ in range(3)
    ]
    nonce = issue_face_challenge(username, prompt_sequence)
    return jsonify(
        {
            "nonce": nonce,
            "sequence": prompt_sequence,
            "expires_in": FACE_CHALLENGE_TTL_SECONDS,
        }
    )


@app.route("/api/face/login", methods=["POST"])
@_face_login_response_time
def face_login():
    if not _face_login_enabled():
        return jsonify({"error": "Not found."}), 404
    client_ip = request.remote_addr or "unknown"
    if not _face_inference_ip_limiter.allow(client_ip):
        logger.info("Face login rejected: per_ip_rate_limit")
        return jsonify({"authenticated": False}), 429
    try:
        payload = _read_face_json()
        username = _face_username(payload.get("username"))
        nonce = payload.get("nonce")
        prompt_sequence = payload.get("sequence")
    except InvalidFaceRequest:
        logger.info("Face login rejected: input_rejected")
        _audit_face_login_failure("unknown", "invalid_request")
        return jsonify({"authenticated": False}), 400

    expected_sequence = consume_face_challenge(username, nonce, prompt_sequence)
    if expected_sequence is None:
        payload.clear()
        return _face_login_failure(username, "challenge_rejected")
    if not allow_face_inference_attempt():
        payload.clear()
        logger.info("Face login rejected: global_rate_limit")
        _audit_face_login_failure(username, "global_rate_limit")
        return jsonify({"authenticated": False}), 429
    if set(payload) != {"username", "nonce", "sequence", "frames"}:
        payload.clear()
        logger.info("Face login rejected: input_rejected")
        _audit_face_login_failure(username, "invalid_request")
        return jsonify({"authenticated": False}), 400
    try:
        encoded_frames = list(parse_face_frames(payload["frames"]))
    except InvalidFaceRequest:
        payload.clear()
        logger.info("Face login rejected: input_rejected")
        _audit_face_login_failure(username, "invalid_request")
        return jsonify({"authenticated": False}), 400
    payload.clear()

    try:
        user = _active_face_user(username)
        account_rejected = user is None or user["role"] == "admin"
        account_locked = face_authentication_is_locked(username)

        try:
            recognizer, thresholds, face_key = _ensure_face_runtime()
        except (FaceRuntimeUnavailable, FaceAuthError, RuntimeError, ValueError) as exc:
            return _unavailable_face_response(exc)

        try:
            probe, rejection = _face_embedding(
                encoded_frames,
                recognizer,
                expected_sequence,
            )
        except InvalidFaceRequest:
            logger.info("Face login rejected: input_rejected")
            _audit_face_login_failure(username, "invalid_request")
            return jsonify({"authenticated": False}), 400
        except Exception as exc:
            logger.warning(
                "Face verification inference failed: %s",
                type(exc).__name__,
            )
            return _face_login_failure(username, "inference_failed")

        if account_rejected:
            return _face_login_failure(username, "account_rejected")
        if account_locked:
            logger.info("Face login rejected: account_cooldown")
            log_action(username, "FACE_LOGIN_LOCKOUT", "category=account_locked")
            return jsonify({"authenticated": False}), 401
        if probe is None:
            if rejection == "face_detection_failed":
                return _face_login_failure(
                    username,
                    "face_not_detected",
                    count_failure=False,
                )
            return _face_login_failure(username, rejection or "verification_failed")

        try:
            template = FaceTemplateStore.from_application_database().load(
                user["id"],
                recognizer.metadata,
                face_key,
            )
            if template is None:
                return _face_login_failure(username, "template_missing")
            result = match_template(
                probe,
                template,
                recognizer.metadata,
                thresholds,
            )
        except ModelMismatchError:
            return _face_login_failure(username, "model_mismatch")
        except FaceAuthError:
            return _face_login_failure(username, "template_rejected")
        if not result.matched:
            return _face_login_failure(username, "verification_failed")

        clear_face_authentication_failures(username)
        establish_authenticated_session(user)
        log_action(username, "LOGIN_SUCCESS", "method=face")
        return jsonify({"authenticated": True})
    finally:
        encoded_frames.clear()


@app.route("/api/face/enroll", methods=["POST"])
@_face_feature_required
@login_required
def face_enroll():
    client_ip = request.remote_addr or "unknown"
    if not _face_inference_ip_limiter.allow(client_ip):
        return jsonify({"enrolled": False}), 429
    user = current_user()
    if user is None or user["role"] == "admin":
        return jsonify({"enrolled": False}), 403

    payload = None
    encoded_frames = []
    try:
        payload = _parse_face_request({"frames", "password", "consent"})
        if payload["consent"] is not True:
            payload.clear()
            log_action(
                user["username"],
                "FACE_ENROLLMENT_REJECTED",
                "category=consent_required",
            )
            return jsonify({"enrolled": False}), 400
        if not _verify_face_step_up(user, payload["password"]):
            payload.clear()
            log_action(user["username"], "FACE_ENROLLMENT_REJECTED", "category=step_up_failed")
            return jsonify({"enrolled": False}), 403
        encoded_frames = list(parse_face_frames(payload["frames"]))
        payload.clear()
    except InvalidFaceRequest:
        if payload is not None:
            payload.clear()
        logger.info("Face enrollment rejected: input_rejected")
        log_action(
            user["username"],
            "FACE_ENROLLMENT_REJECTED",
            "category=invalid_request",
        )
        return jsonify({"enrolled": False}), 400

    try:
        if not allow_face_inference_attempt():
            return jsonify({"enrolled": False}), 429
        try:
            recognizer, _, face_key = _ensure_face_runtime()
        except (FaceRuntimeUnavailable, FaceAuthError, RuntimeError, ValueError) as exc:
            return _unavailable_face_response(exc)
        try:
            embedding, rejection = _face_embedding(encoded_frames, recognizer)
        except InvalidFaceRequest:
            logger.info("Face enrollment rejected: input_rejected")
            log_action(
                user["username"],
                "FACE_ENROLLMENT_REJECTED",
                "category=invalid_request",
            )
            return jsonify({"enrolled": False}), 400
        except Exception as exc:
            logger.warning(
                "Face enrollment inference failed: %s",
                type(exc).__name__,
            )
            log_action(
                user["username"],
                "FACE_ENROLLMENT_REJECTED",
                "category=inference_failed",
            )
            return jsonify({"enrolled": False}), 400
        if embedding is None:
            logger.info("Face enrollment rejected: %s", rejection)
            category = (
                "face_not_detected"
                if rejection == "face_detection_failed"
                else rejection or "verification_failed"
            )
            log_action(
                user["username"],
                "FACE_ENROLLMENT_REJECTED",
                f"category={category}",
            )
            return jsonify({"enrolled": False}), 400
        store = FaceTemplateStore.from_application_database()
        replacing = store.exists(user["id"])
        store.save(
            user["id"],
            embedding,
            recognizer.metadata,
            face_key,
        )
        log_action(
            user["username"],
            "FACE_TEMPLATE_REPLACED" if replacing else "FACE_TEMPLATE_ENROLLED",
            "category=success",
        )
        return jsonify({"enrolled": True})
    finally:
        encoded_frames.clear()


@app.route("/api/face/template", methods=["DELETE"])
@_face_feature_required
@login_required
def face_template_delete():
    user = current_user()
    if user is None or user["role"] == "admin":
        return jsonify({"deleted": False}), 403
    try:
        payload = _parse_face_request({"password"})
    except InvalidFaceRequest:
        return jsonify({"deleted": False}), 400
    password = payload["password"]
    payload.clear()
    if not _verify_face_step_up(user, password):
        log_action(user["username"], "FACE_TEMPLATE_DELETE_REJECTED", "category=step_up_failed")
        return jsonify({"deleted": False}), 403
    deleted = FaceTemplateStore.from_application_database().delete(user["id"])
    if deleted:
        log_action(user["username"], "FACE_TEMPLATE_DELETED", "category=success")
    return jsonify({"deleted": deleted})


# ── Auth routes ──────────────────────────────────────────────────────────────
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        session.setdefault("csrf_token", secrets.token_urlsafe(32))
        return jsonify({"message": "Sign in through the InSighter desktop application."})
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        role, retry_after = authenticate_login(username, password)
        if role:
            establish_authenticated_session(role)
            log_action(username, "LOGIN_SUCCESS", f"role={role['role']}")
            next_url = request.args.get("next") or "/"
            return redirect(_safe_local_redirect(next_url))
        if retry_after:
            log_action(username or "(blank)", "LOGIN_COOLDOWN", "too many failed attempts")
            return jsonify({"error": "Invalid username or password."}), 401
        log_action(username or "(blank)", "LOGIN_FAILED", "invalid credentials")
        return jsonify({"error": "Invalid username or password."}), 401


def _safe_local_redirect(target):
    from urllib.parse import urlsplit

    parsed = urlsplit(target or "")
    if parsed.scheme or parsed.netloc or not parsed.path.startswith("/"):
        return "/"
    if parsed.path.startswith("//") or "\\" in target:
        return "/"
    return target


@app.route("/logout", methods=["POST"])
def logout():
    if "username" in session:
        log_action(session["username"], "LOGOUT", "")
    session.clear()
    return redirect(url_for("login"))


# ── Routes ───────────────────────────────────────────────────────────────────
@app.route("/api/scores")
@admin_required
def scores():
    return jsonify(score_users())


def _alert_page_options():
    raw_limit = request.args.get("limit", "25")
    raw_offset = request.args.get("offset", "0")
    sort = request.args.get("sort", "priority")
    if not re.fullmatch(r"[0-9]+", raw_limit, flags=re.ASCII):
        raise ValueError("limit must be an integer between 1 and 200.")
    limit = int(raw_limit)
    if not 1 <= limit <= 200:
        raise ValueError("limit must be an integer between 1 and 200.")
    if not re.fullmatch(r"[0-9]+", raw_offset, flags=re.ASCII):
        raise ValueError("offset must be a non-negative integer.")
    offset = int(raw_offset)
    if sort not in {"priority", "newest"}:
        raise ValueError("sort must be 'priority' or 'newest'.")
    return limit, offset, sort


def _paginated_alert_response(compliance=False):
    try:
        limit, offset, sort = _alert_page_options()
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    alerts = get_recent_alerts(limit=None, sort=sort)
    total = len(alerts)
    page = alerts[offset:offset + limit]
    if compliance:
        page = [
            {**alert, "user": hash_identifier(alert["user"])}
            for alert in page
        ]
    response = jsonify(page)
    response.headers["X-Total-Flagged"] = str(total)
    response.headers["X-Returned"] = str(len(page))
    return response


@app.route("/api/user-history")
@admin_required
def user_history():
    username = request.args.get("user", "").strip()
    if not username:
        return jsonify({"error": "A user is required."}), 400

    conn = connect()
    conn.row_factory = Row
    rows = conn.execute(
        """SELECT id, COALESCE(ingested_at, '') AS timestamp,
                  data_category AS accessed, login_hour, files_accessed,
                  data_transferred_mb, failed_logins, off_hours_access, source
           FROM logs
           WHERE user = ?
           ORDER BY ingested_at DESC, id DESC
           LIMIT 100""",
        (username,),
    ).fetchall()
    conn.close()
    return jsonify([dict(row) for row in rows])


@app.route("/api/alerts")
@admin_required
def alerts():
    return _paginated_alert_response()


# In-memory cache for AI explanations, keyed by alert (log) id -- the underlying
# log row never changes once written, so a given alert only needs to be sent to
# the LLM once. Not persisted across restarts; that's fine for a demo/dev tool.
_alert_explanation_cache = {}
_alert_explanation_cache_lock = threading.Lock()


def _invalidate_baseline_state():
    with _alert_explanation_cache_lock:
        _alert_explanation_cache.clear()


def _baseline_setup_status(sector):
    conn = connect()
    row = conn.execute(
        "SELECT completed, completed_by, completed_at FROM baseline_setup_status WHERE sector = ?",
        (sector,),
    ).fetchone()
    conn.close()
    if row is None:
        return {"status": "not_configured", "completed_by": None, "completed_at": None}
    return {
        "status": "configured" if row[0] else "not_configured",
        "completed_by": row[1],
        "completed_at": row[2],
    }


def _baseline_setup_payload(sector):
    import pandas as pd
    conn = connect()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS baseline_setup_status (
            sector TEXT PRIMARY KEY,
            completed INTEGER NOT NULL DEFAULT 0,
            completed_by TEXT,
            completed_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS role_baselines (
            sector TEXT,
            role TEXT,
            feature TEXT,
            value REAL,
            updated_by TEXT,
            updated_at TEXT,
            PRIMARY KEY (sector, role, feature)
        )
        """
    )
    conn.commit()
    has_logs = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='logs'"
    ).fetchone()
    row = None
    if has_logs:
        row = pd.read_sql("SELECT * FROM logs", conn)
    conn.close()
    status = _baseline_setup_status(sector)
    roles = get_sector_config(sector)["roles"]
    baseline_definitions = build_role_baseline_features()
    scoreable_row = (
        _scoreable_observations(row) if row is not None and not row.empty else row
    )
    default_baselines, overall = (
        get_learned_role_baselines(scoreable_row)
        if scoreable_row is not None and not scoreable_row.empty else ({}, {})
    )
    declared = {}
    conn = connect()
    for role, feature, value in conn.execute(
        "SELECT role, feature, value FROM role_baselines WHERE sector = ?",
        (sector,),
    ):
        declared.setdefault(role, {})[feature] = float(value)
    conn.close()

    def observed_values_for(role, feature):
        if (
            scoreable_row is None
            or scoreable_row.empty
            or "role" not in scoreable_row.columns
            or feature not in scoreable_row.columns
        ):
            return {"mean": None}
        values = scoreable_row[(scoreable_row["role"] == role)][feature].dropna()
        if values.empty:
            return {"mean": None}
        return {"mean": round(float(values.mean()), 2)}

    items = []
    role_payload = []
    for role in roles:
        role_features = []
        for feature, spec in baseline_definitions.items():
            default_value = float(default_baselines.get(role, {}).get(feature, overall.get(feature, 0.0)))
            declared_value = declared.get(role, {}).get(feature)
            effective_value = (
                declared_value
                if status["status"] == "configured" and declared_value is not None
                else default_value
            )
            observed_mean = observed_values_for(role, feature)["mean"]
            warning = None
            if declared_value is not None and observed_mean is not None:
                if declared_value > observed_mean * 5:
                    warning = "Declared value is more than 5x the observed mean per event."
                elif declared_value < observed_mean / 5:
                    warning = "Declared value is less than one-fifth of the observed mean per event."
            item = {
                "role": role,
                "feature": feature,
                "label": spec["label"],
                "unit": spec["unit"],
                "min": spec["min"],
                "max": spec["max"],
                "default_value": default_value,
                "declared_value": declared_value,
                "effective_value": effective_value,
                "observed": {"mean": observed_mean},
                "warning": warning,
            }
            items.append(item)
            role_features.append(item)
        role_payload.append({"role": role, "features": role_features})
    return {
        "sector": sector,
        "status": status["status"],
        "completed_by": status["completed_by"],
        "completed_at": status["completed_at"],
        "items": items,
        "roles": role_payload,
    }


@app.route("/api/alerts/<int:alert_id>/explain", methods=["POST"])
@admin_required
def explain_alert_route(alert_id):
    with _alert_explanation_cache_lock:
        cached = _alert_explanation_cache.get(alert_id)
    if cached is not None:
        return jsonify(cached)

    alert = next((a for a in get_recent_alerts(limit=None) if a["id"] == alert_id), None)
    if alert is None:
        return jsonify({"error": "Alert not found (it may have scrolled out of the recent window)."}), 404

    sector = get_active_sector() or DEFAULT_SECTOR
    result = explain_alert(alert, sector, get_sector_config(sector))

    if result["available"]:
        with _alert_explanation_cache_lock:
            _alert_explanation_cache[alert_id] = result
    return jsonify(result)


@app.route("/api/baseline-setup", methods=["GET", "PUT"])
@admin_required
def baseline_setup():
    sector = get_active_sector() or DEFAULT_SECTOR
    if request.method == "GET":
        return jsonify(_baseline_setup_payload(sector))

    data = request.get_json(force=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object."}), 400

    values = data.get("values") or []
    complete = bool(data.get("complete", False))
    if not isinstance(values, list):
        return jsonify({"error": "The values field must be a list."}), 400

    sector_config = get_sector_config(sector)
    allowed_roles = set(sector_config["roles"])
    required_pairs = {(role, feature) for role in allowed_roles for feature in ROLE_BASELINE_FEATURES}
    seen_pairs = set()
    valid_updates = []
    username = session.get("username")

    for entry in values:
        if not isinstance(entry, dict):
            return jsonify({"error": "Each baseline value entry must be an object."}), 400
        role = str(entry.get("role", "")).strip().lower()
        feature = str(entry.get("feature", "")).strip()
        if role not in allowed_roles:
            return jsonify({"error": f"Unknown role in baseline configuration: {role}"}), 400
        if feature not in ROLE_BASELINE_FEATURES:
            return jsonify({"error": f"Unknown baseline feature: {feature}"}), 400
        seen_pairs.add((role, feature))
        value = entry.get("value")
        if value is None:
            if complete:
                return jsonify({"error": f"A value is required for {role}/{feature} before completion."}), 400
            valid_updates.append((role, feature, None))
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return jsonify({"error": f"Baseline value for {role}/{feature} must be a finite number."}), 400
        numeric = float(value)
        if not math.isfinite(numeric):
            return jsonify({"error": f"Baseline value for {role}/{feature} must be finite."}), 400
        spec = ROLE_BASELINE_FEATURES[feature]
        if numeric < spec["min"] or numeric > spec["max"]:
            return jsonify({
                "error": f"Baseline value for {role}/{feature} must be within {spec['min']}..{spec['max']}."
            }), 400
        valid_updates.append((role, feature, numeric))

    if complete:
        missing = sorted(required_pairs - seen_pairs)
        if missing:
            missing_text = ", ".join(f"{role}/{feature}" for role, feature in missing)
            return jsonify({"error": f"Baseline setup is incomplete. Missing values for: {missing_text}"}), 400

    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = {
            (row[0], row[1]): row[2] for row in conn.execute(
                "SELECT role, feature, value FROM role_baselines WHERE sector = ?",
                (sector,),
            )
        }
        for role, feature, value in valid_updates:
            old_value = existing.get((role, feature))
            if value is None:
                conn.execute(
                    "DELETE FROM role_baselines WHERE sector = ? AND role = ? AND feature = ?",
                    (sector, role, feature),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO role_baselines (sector, role, feature, value, updated_by, updated_at)
                    VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(sector, role, feature)
                    DO UPDATE SET value = excluded.value, updated_by = excluded.updated_by, updated_at = excluded.updated_at
                    """,
                    (sector, role, feature, value, username),
                )
            if old_value != value:
                    conn.execute(
                        "INSERT INTO audit_log (username, action, detail) VALUES (?, ?, ?)",
                        (
                            username,
                            "BASELINE_UPDATED",
                            f"role={role}, feature={feature}, "
                            f"old={old_value if old_value is not None else 'null'}, "
                            f"new={value if value is not None else 'null'}, "
                            f"admin={username}, sector={sector}",
                        ),
                    )
        completed = 1 if complete else 0
        conn.execute(
            """
            INSERT INTO baseline_setup_status (sector, completed, completed_by, completed_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(sector) DO UPDATE SET
                completed = excluded.completed,
                completed_by = excluded.completed_by,
                completed_at = excluded.completed_at
            """,
            (sector, completed, username),
        )
        if complete:
            conn.execute(
                "INSERT INTO audit_log (username, action, detail) VALUES (?, ?, ?)",
                (
                    username,
                    "BASELINE_SETUP_COMPLETED",
                    f"sector={sector}, completed_by={username}",
                ),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _invalidate_baseline_state()
    return jsonify({"status": "saved", "configured": bool(complete)})


@app.route("/api/baseline-setup/reset", methods=["POST"])
@admin_required
def baseline_setup_reset():
    sector = get_active_sector() or DEFAULT_SECTOR
    username = session.get("username")
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM role_baselines WHERE sector = ?", (sector,))
        conn.execute(
            """
            INSERT INTO baseline_setup_status (sector, completed, completed_by, completed_at)
            VALUES (?, 0, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(sector) DO UPDATE SET
                completed = 0,
                completed_by = excluded.completed_by,
                completed_at = excluded.completed_at
            """,
            (sector, username),
        )
        conn.execute(
            "INSERT INTO audit_log (username, action, detail) VALUES (?, ?, ?)",
            (username, "BASELINE_RESET", f"sector={sector}, admin={username}"),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    _invalidate_baseline_state()
    return jsonify({"status": "reset"})


@app.route("/api/compliance/alerts")
@compliance_required
def compliance_alerts():
    """Return flagged incidents with stable pseudonymous user identifiers."""
    return _paginated_alert_response(compliance=True)

@app.route("/api/sessions")
@admin_required
def sessions():
    """Raw session/log rows for the User Sessions page (most recent first)."""
    conn = connect()
    conn.row_factory = Row
    rows = conn.execute(
        "SELECT * FROM logs ORDER BY id DESC LIMIT 150"
    ).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])

@app.route("/api/reseed", methods=["POST"])
@admin_required
def reseed():
    generate()
    with _stats_lock:
        _stats["events_total"]   = 0
        _stats["events_per_sec"] = 0.0
        _stats["_tick_times"]    = []
    with _alert_explanation_cache_lock:
        _alert_explanation_cache.clear()
    log_action(session.get("username"), "DATA_RESEEDED", "synthetic log data regenerated")
    return jsonify({"status": "reseeded"})

@app.route("/api/simulate", methods=["POST"])
@admin_required
def simulate():
    simulation_event = _run_simulation_tick()
    return jsonify({"status": "ok", **simulation_event})


def _run_simulation_tick():
    # DB write
    t0 = time.perf_counter()
    simulation_event = inject_live_event()
    db_write_ms = (time.perf_counter() - t0) * 1000

    # DB read + ML inference
    t1 = time.perf_counter()
    import pandas as pd
    conn = connect()
    df = pd.read_sql("SELECT * FROM logs", conn)
    conn.close()
    db_read_ms = (time.perf_counter() - t1) * 1000

    t2 = time.perf_counter()
    from sklearn.ensemble import IsolationForest
    from sklearn.preprocessing import StandardScaler
    features = ["login_hour","files_accessed","data_transferred_mb","failed_logins","off_hours_access"]
    scaler = StandardScaler()
    X = scaler.fit_transform(df[features])
    model = IsolationForest(
        contamination=0.08,
        random_state=42,
        n_estimators=max(40, int(os.environ.get("INSIGHTER_MODEL_ESTIMATORS", "80"))),
    )
    model.fit_predict(X)
    ml_ms = (time.perf_counter() - t2) * 1000

    record_tick(ml_ms, db_read_ms, db_write_ms)
    return simulation_event


def _background_simulation_loop(interval_seconds):
    """Keeps injecting + scoring synthetic events on a timer, independent of
    any logged-in session or open browser tab. This is what makes the demo
    "live" the instant the server process starts -- before anyone logs in,
    and continuously across account switches -- instead of depending on the
    old client-side JS interval that only ran while an admin had the
    dashboard open with "Start Simulation" toggled on."""
    while True:
        try:
            _run_simulation_tick()
        except Exception as exc:
            # A transient DB/model hiccup should never kill the background loop.
            logger.warning("Background simulation tick failed: %s", exc)
        time.sleep(interval_seconds)


def _start_llm_warmup():
    if (
        os.environ.get("INSIGHTER_DISABLE_BACKGROUND_SIM") == "1"
        or os.environ.get("INSIGHTER_LLM_WARMUP", "1") == "0"
    ):
        set_warmup_state("disabled")
        return None

    set_warmup_state("starting")
    worker = threading.Thread(
        target=_run_llm_warmup, name="insighter-llm-warmup", daemon=True
    )
    worker.start()
    return worker


def _run_llm_warmup():
    set_warmup_state("ready" if warm_up_model() else "failed")


if os.environ.get("INSIGHTER_DISABLE_BACKGROUND_SIM") != "1":
    _sim_interval = float(os.environ.get("INSIGHTER_SIM_INTERVAL_SECONDS", "6"))
    threading.Thread(
        target=_background_simulation_loop, args=(_sim_interval,), daemon=True
    ).start()

_start_llm_warmup()

@app.route("/api/whoami")
@login_required
def whoami():
    return jsonify({"username": session.get("username"), "role": session.get("role")})


@app.route("/api/summary")
@login_required
def summary_counts():
    """Aggregate-only counts, safe for the 'management' role (no per-user data)."""
    users = score_users()
    counts = {"HIGH": 0, "MEDIUM": 0, "LOW": 0}
    for u in users:
        counts[u["risk_level"]] = counts.get(u["risk_level"], 0) + 1
    return jsonify(counts)


def _deployment_config_payload():
    conn = connect()
    row = conn.execute("""
        SELECT sector, threshold_high, threshold_medium, log_targets,
               sync_interval_minutes, drone_operator_username, updated_at
        FROM deployment_config WHERE id = 1
    """).fetchone()
    conn.close()
    keys = ["sector", "threshold_high", "threshold_medium", "log_targets",
            "sync_interval_minutes", "drone_operator_username", "updated_at"]
    payload = dict(zip(keys, row))
    payload["threshold_high"], payload["threshold_medium"] = get_thresholds()
    payload["taxonomy"] = get_sector_config(payload["sector"])
    return payload


@app.route("/api/deployment-config", methods=["GET"])
@app.route("/api/uav-config", methods=["GET"])
@admin_required
def get_uav_config():
    return jsonify(_deployment_config_payload())

@app.route("/api/deployment-config", methods=["POST"])
@app.route("/api/uav-config", methods=["POST"])
@admin_required
def update_uav_config():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Request body must be a JSON object."}), 400

    # Only change the sector if the caller explicitly included it; otherwise
    # keep whatever is currently configured. Missing keys should not silently
    # revert the deployment to a removed sector.
    if "sector" in data:
        sector = data.get("sector")
        if sector is None:
            sector = get_active_sector() or DEFAULT_SECTOR
        elif not isinstance(sector, str) or sector not in SECTORS:
            supported = ", ".join(sorted(SECTORS))
            return jsonify({
                "error": f"Unsupported deployment sector '{sector}'. Supported sectors: {supported}."
            }), 400
    else:
        sector = get_active_sector() or DEFAULT_SECTOR

    if "threshold_high" not in data or "threshold_medium" not in data:
        return jsonify({
            "error": "threshold_high and threshold_medium are required."
        }), 400
    try:
        threshold_high, threshold_medium = validate_thresholds(
            data["threshold_high"], data["threshold_medium"]
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    conn = connect()
    old_threshold_high, old_threshold_medium = conn.execute(
        "SELECT threshold_high, threshold_medium FROM deployment_config WHERE id = 1"
    ).fetchone()
    conn.execute("""
        UPDATE deployment_config SET
            sector = ?,
            threshold_high = ?,
            threshold_medium = ?,
            log_targets = ?,
            sync_interval_minutes = ?,
            drone_operator_username = ?,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = 1
    """, (
        sector,
        threshold_high,
        threshold_medium,
        data.get("log_targets", ""),
        data.get("sync_interval_minutes", 15),
        data.get("drone_operator_username", "drone_operator"),
    ))
    conn.execute(
        "INSERT INTO audit_log (username, action, detail) VALUES (?, ?, ?)",
        (
            session.get("username"),
            "CONFIG_UPDATED",
            f"sector={sector}, threshold_high={old_threshold_high}->{threshold_high}, "
            f"threshold_medium={old_threshold_medium}->{threshold_medium}, "
            f"sync_interval_minutes={data.get('sync_interval_minutes', 15)}",
        ),
    )
    conn.commit()
    conn.close()
    return jsonify({"status": "saved"})


@app.route("/api/deployment-config/taxonomy")
@login_required
def deployment_taxonomy():
    sector = get_active_sector()
    return jsonify({"sector": sector, **get_sector_config(sector)})


@app.route("/api/deployment-config/monitoring-scope")
@login_required
def monitoring_scope():
    conn = connect()
    result = calculate_monitoring_scope(conn)
    conn.close()
    return jsonify(result)


@app.route("/api/audit-log")
@admin_required
def audit_log():
    """
    Chapter 3's Privacy-Compliant Audit Mode: controlled visibility into
    who accessed or changed what, for Data Privacy Act accountability.
    Available to administrators with real usernames.
    """
    conn = connect()
    conn.row_factory = Row
    rows = conn.execute(
        "SELECT username, action, detail, timestamp FROM audit_log ORDER BY id DESC LIMIT 100"
    ).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@app.route("/api/compliance/audit-log")
@compliance_required
def compliance_audit_log():
    """Return the audit trail with every available username pseudonymized."""
    conn = connect()
    conn.row_factory = Row
    rows = conn.execute(
        "SELECT username, action, detail, timestamp FROM audit_log ORDER BY id DESC"
    ).fetchall()
    usernames = [row[0] for row in conn.execute(
        """SELECT username FROM users
           UNION
           SELECT user FROM logs"""
    ).fetchall()]
    conn.close()

    def pseudonymize_detail(detail):
        for username in sorted((name for name in usernames if name), key=len, reverse=True):
            detail = re.sub(
                rf"(?<!\w){re.escape(username)}(?!\w)",
                hash_identifier(username),
                detail,
                flags=re.IGNORECASE,
            )
        return detail

    return jsonify([
        {
            **dict(row),
            "username": hash_identifier(row["username"]) if row["username"] else None,
            "detail": pseudonymize_detail(row["detail"] or ""),
        }
        for row in rows
    ])


@app.route("/api/integrations")
@login_required
def integrations():
    """
    Status of the three data-source integrations named in Chapter 3.
    Honestly reflects current dev state: synthetic data only, no live
    API connection has been implemented yet.
    """
    provider = os.environ.get("INSIGHTER_SOURCE_PROVIDER", "").strip().lower()
    configured = bool(os.environ.get("INSIGHTER_SOURCE_API_URL", "").strip())
    supported = {"active_directory", "google_workspace", "microsoft_365"}
    ad_status, ad_note = active_directory_status()
    return jsonify([
        {
            "name": name,
            "key": key,
            "status": ad_status if key == "active_directory" else (
                "connected"
                if os.environ.get("INSIGHTER_SOURCE_API_URL", "").strip() and provider == key
                else "not_connected"
            ),
            "note": (
                ad_note
                if key == "active_directory"
                else "REST connector configured; use Ingest Events to append protected events."
                if configured and provider == key
                else (
                    "Set INSIGHTER_SOURCE_PROVIDER to this source to connect it."
                    if configured and provider in supported
                    else "API connection not configured — currently running on synthetic data."
                )
            ),
        }
        for name, key in (
            ("Active Directory", "active_directory"),
            ("Google Workspace", "google_workspace"),
            ("Microsoft 365", "microsoft_365"),
        )
    ])


@app.route("/api/ingest", methods=["POST"])
def ingest():
    """Ingest events by push or pull through the same normalization path.

    Push mode accepts ``{"events": [...]}`` in the JSON request body. When
    that key is absent, the endpoint keeps its original pull behavior and
    fetches events from the configured source. Endpoint sensors authenticate
    with INSIGHTER_SENSOR_API_TOKEN; dashboard ingestion remains admin-only.
    """
    sensor_authenticated = _sensor_token_authorized()
    user = current_user() if not sensor_authenticated else None
    if not sensor_authenticated and not user:
        return jsonify({"error": "Authentication required."}), 401
    if not sensor_authenticated and user["role"] != "admin":
        return jsonify({"error": "forbidden"}), 403
    actor = "endpoint_sensor" if sensor_authenticated else user["username"]
    try:
        payload = request.get_json(silent=False) if request.is_json else None
        if isinstance(payload, dict) and "events" in payload:
            source = "endpoint_sensor" if sensor_authenticated else "push"
            inserted = store_events(payload["events"], source=source)
        elif sensor_authenticated:
            raise ValueError("Endpoint sensor requests must contain an events list.")
        else:
            inserted = ingest_from_configured_source()
    except (
        BadRequest, TypeError, ValueError, requests.RequestException, RuntimeError, OSError
    ) as exc:
        log_action(
            actor,
            "INGEST_FAILED",
            f"validation_failed;exception={type(exc).__name__}",
        )
        return jsonify({"error": "Invalid event data."}), 400
    log_action(actor, "INGEST_COMPLETED", f"events={inserted}")
    return jsonify({"status": "ok", "inserted": inserted})


@app.route("/api/resources")
@login_required
def resources():
    # CPU % for THIS process only (interval=None uses delta since last call)
    proc_cpu = round(_proc.cpu_percent(interval=None), 1)
    mem      = _proc.memory_info()
    ram_mb   = round(mem.rss / 1024 / 1024, 1)

    # Normalize process CPU by core count so it's 0-100% scale
    cores       = psutil.cpu_count(logical=True) or 1
    proc_cpu_n  = round(proc_cpu / cores, 1)

    with _stats_lock:
        snap = dict(_stats)

    return jsonify({
        "proc_cpu":        proc_cpu_n,       # process CPU % (normalized)
        "proc_cpu_raw":    proc_cpu,          # raw (can exceed 100% on multi-core)
        "ram_used_mb":     ram_mb,
        "ram_total_mb":    round(psutil.virtual_memory().total / 1024 / 1024, 1),
        "ram_percent":     round(mem.rss / psutil.virtual_memory().total * 100, 1),
        "threads":         _proc.num_threads(),
        "disk_percent":    round(psutil.disk_usage("/").percent, 1),
        "uptime_s":        round(time.time() - _proc.create_time()),
        "ml_inference_ms": snap["ml_inference_ms"],
        "db_read_ms":      snap["db_read_ms"],
        "db_write_ms":     snap["db_write_ms"],
        "last_tick_ms":    snap["last_tick_ms"],
        "events_total":    snap["events_total"],
        "events_per_sec":  snap["events_per_sec"],
    })


@app.route("/api/llm-stats")
@admin_required
def llm_stats():
    check_ollama_reachability()
    return jsonify(get_llm_runtime_stats())


if __name__ == "__main__":
    port = int(os.environ.get("INSIGHTER_PORT", 5051))
    host = os.environ.get("INSIGHTER_HOST", "127.0.0.1")
    warn_if_non_loopback_host(host)
    print(f"\n  InSighter backend -> http://{host}:{port}\n")
    app.run(host=host, debug=False, port=port)   # debug=False -> no reloader, cleaner CPU readings

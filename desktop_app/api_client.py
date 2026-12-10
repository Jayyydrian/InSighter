"""
Thin HTTP client the desktop app uses to talk to the InSighter Flask backend
(the Logic + Authentication tiers). The desktop app itself is purely the
Presentation tier, per the Chapter 3 five-tier architecture.
"""

import html
import logging
import os
import re
import base64
from urllib.parse import urlencode, urlsplit

import requests

from desktop_app.server_launcher import BASE_URL

logger = logging.getLogger(__name__)

FACE_REQUEST_PATHS = frozenset(
    {
        "/api/face/challenge",
        "/api/face/login",
        "/api/face/enroll",
        "/api/face/template",
    }
)


class ApiError(Exception):
    def __init__(self, status_code, message):
        self.status_code = status_code
        self.message = message
        self.is_unexpected_response = False
        super().__init__(message)


class ApiClient:
    def __init__(self):
        self.session = requests.Session()
        self.username = None
        self.role = None
        self.auth_method = None
        self._csrf_token = None

    def _refresh_csrf_token(self):
        response = self._request("GET", "/api/csrf-token")
        if response.status_code != 200:
            raise ApiError(response.status_code, "Could not establish a secure backend session.")
        self._csrf_token = self._json(response, "/api/csrf-token").get("csrf_token")

    def _request(self, method, path, **kwargs):
        login_request = method.upper() == "POST" and path == "/login"
        if method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
            if self._csrf_token is None and path != "/login":
                self._refresh_csrf_token()
            headers = dict(kwargs.pop("headers", {}))
            if self._csrf_token:
                headers["X-CSRF-Token"] = self._csrf_token
            kwargs["headers"] = headers
        kwargs["allow_redirects"] = False if not login_request else kwargs.get(
            "allow_redirects", False
        )
        timeout = kwargs.pop("timeout", None)
        if timeout is None:
            read_timeout = float(os.environ.get("INSIGHTER_API_READ_TIMEOUT", "5"))
            if path in FACE_REQUEST_PATHS:
                read_timeout = float(
                    os.environ.get("INSIGHTER_API_FACE_READ_TIMEOUT", "20")
                )
            timeout = (
                float(os.environ.get("INSIGHTER_API_CONNECT_TIMEOUT", "3")),
                read_timeout,
            )
        try:
            response = self.session.request(
                method, f"{BASE_URL}{path}", timeout=timeout, **kwargs
            )
            if not login_request and response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("Location", "")
                redirect_path = urlsplit(location).path
                if path == "/logout" and redirect_path.startswith("/login"):
                    return response
                if redirect_path.startswith("/login"):
                    raise ApiError(401, "Session expired. Please log in again.")
                raise self._unexpected_response(
                    f"Unexpected redirect while requesting {path}."
                )
            return response
        except requests.Timeout as exc:
            raise ApiError(None, "The InSighter backend did not respond in time.") from exc
        except requests.ConnectionError as exc:
            raise ApiError(None, "Could not reach the InSighter backend.") from exc

    @staticmethod
    def _face_frame_payload(frame):
        image_type = "image/jpeg" if frame.startswith(b"\xff\xd8") else "image/png"
        return {
            "content_type": image_type,
            "data": base64.b64encode(frame).decode("ascii"),
        }

    @staticmethod
    def _unexpected_response(log_message, *args):
        logger.warning(log_message, *args)
        error = ApiError(None, "The backend returned an unexpected response.")
        error.is_unexpected_response = True
        return error

    @classmethod
    def _json(cls, response, path):
        try:
            return response.json()
        except ValueError as exc:
            raise cls._unexpected_response(
                "The backend returned a non-JSON response for %s.", path
            ) from exc

    # ── Auth ─────────────────────────────────────────────────────────────
    def login(self, username, password):
        self._refresh_csrf_token()
        resp = self._request(
            "POST", "/login",
            data={"username": username, "password": password},
            allow_redirects=False,
        )
        if resp.status_code == 302:
            # success -> Flask redirects; fetch role via a lightweight probe
            self.username = username
            self._refresh_csrf_token()
            probe = self._request("GET", "/api/whoami")
            self.role = self._json(probe, "/api/whoami").get("role")
            self.auth_method = "password"
            return True
        if resp.status_code in (401, 429):
            match = re.search(r'<div class="error">(.*?)</div>', resp.text, re.DOTALL)
            message = html.unescape(match.group(1)).strip() if match else (
                "Too many unsuccessful sign-in attempts. Please try again later."
                if resp.status_code == 429 else "Invalid username or password."
            )
            raise ApiError(resp.status_code, message)
        return False

    def logout(self):
        self._request("POST", "/logout")
        self.username = None
        self.role = None
        self.auth_method = None
        self._csrf_token = None

    def get_face_login_enabled(self):
        if not BASE_URL:
            logger.warning("Face sign-in is unavailable because the backend URL is unset.")
            return False
        response = self._request("GET", "/api/features")
        if response.status_code != 200:
            raise self._unexpected_response(
                "The backend feature response was unavailable."
            )
        features = self._json(response, "/api/features")
        if not isinstance(features, dict) or not isinstance(
            features.get("face_login"), bool
        ):
            raise self._unexpected_response(
                "The backend feature response was invalid."
            )
        return features["face_login"]

    def begin_face_login(self, username):
        challenge = self._request("POST", "/api/face/challenge", json={"username": username})
        if challenge.status_code != 200:
            raise self._face_error(challenge.status_code)
        challenge_payload = self._json(challenge, "/api/face/challenge")
        if not isinstance(challenge_payload, dict):
            raise self._unexpected_response(
                "The face challenge response was invalid."
            )
        nonce = challenge_payload.get("nonce")
        sequence = challenge_payload.get("sequence")
        if (
            not isinstance(nonce, str)
            or not nonce
            or not isinstance(sequence, list)
            or len(sequence) != 3
            or any(
                not isinstance(prompt, str)
                or prompt not in {"left", "right"}
                for prompt in sequence
            )
        ):
            raise self._unexpected_response(
                "The face challenge response was invalid."
            )
        return {"nonce": nonce, "sequence": sequence}

    def face_login(self, username, frames, challenge=None):
        challenge = challenge or self.begin_face_login(username)
        response = self._request(
            "POST",
            "/api/face/login",
            json={
                "username": username,
                "nonce": challenge["nonce"],
                "sequence": challenge["sequence"],
                "frames": [self._face_frame_payload(frame) for frame in frames],
            },
        )
        if response.status_code != 200:
            raise self._face_error(response.status_code)
        result = self._json(response, "/api/face/login")
        if not isinstance(result, dict) or result.get("authenticated") is not True:
            raise ApiError(401, "Face sign-in failed.")
        self._refresh_csrf_token()
        identity = self._request("GET", "/api/whoami")
        if identity.status_code != 200:
            raise ApiError(
                identity.status_code,
                "Could not establish a secure backend session.",
            )
        identity_payload = self._json(identity, "/api/whoami")
        role = identity_payload.get("role") if isinstance(identity_payload, dict) else None
        if not isinstance(role, str):
            raise self._unexpected_response(
                "The authenticated face session did not include a role."
            )
        self.username = username
        self.role = role
        self.auth_method = "face"
        return True

    def enroll_face_template(self, frames, password):
        response = self._request(
            "POST",
            "/api/face/enroll",
            json={
                "frames": [self._face_frame_payload(frame) for frame in frames],
                "password": password,
                "consent": True,
            },
        )
        if response.status_code != 200:
            raise self._face_error(response.status_code)
        result = self._json(response, "/api/face/enroll")
        if not isinstance(result, dict) or result.get("enrolled") is not True:
            raise ApiError(400, "Face-template enrollment failed.")
        return True

    def delete_face_template(self, password):
        response = self._request(
            "DELETE",
            "/api/face/template",
            json={"password": password},
        )
        if response.status_code != 200:
            raise self._face_error(response.status_code)
        result = self._json(response, "/api/face/template")
        if not isinstance(result, dict):
            raise self._unexpected_response(
                "The face-template deletion response was invalid."
            )
        if result.get("deleted") is not True:
            return False
        return True

    @staticmethod
    def _face_error(status_code):
        if status_code == 401:
            message = "Face sign-in failed."
        elif status_code == 403:
            message = (
                "The current password was rejected or the account is not eligible "
                "for face authentication."
            )
        elif status_code == 429:
            message = "Face authentication is temporarily rate-limited."
        elif status_code in (404, 503):
            message = "Face authentication is unavailable."
        else:
            message = "The face-authentication request failed."
        return ApiError(status_code, message)

    # ── Data endpoints ───────────────────────────────────────────────────
    def get_scores(self):
        return self._get("/api/scores")

    def get_user_history(self, username):
        query = urlencode({"user": username})
        return self._get(f"/api/user-history?{query}")

    def get_active_taxonomy(self):
        return self._get("/api/deployment-config/taxonomy")

    def get_alerts(self):
        return self._get("/api/alerts")

    def get_alerts_page(self):
        response = self._get_response("/api/alerts")
        alerts = self._json(response, "/api/alerts")
        try:
            total = int(response.headers["X-Total-Flagged"])
        except (KeyError, TypeError, ValueError):
            total = len(alerts)
        total = max(total, len(alerts))
        return {"alerts": alerts, "total": total}

    def explain_alert(self, alert_id):
        server_timeout = float(os.environ.get(
            "INSIGHTER_LLM_TIMEOUT",
            os.environ.get("INSIGHTER_OLLAMA_TIMEOUT_SECONDS", "90"),
        ))
        configured_ai_timeout = float(os.environ.get("INSIGHTER_AI_TIMEOUT", "120"))
        # A configured client value may be raised to preserve the server margin.
        timeout = (
            float(os.environ.get("INSIGHTER_API_CONNECT_TIMEOUT", "3")),
            max(configured_ai_timeout, server_timeout + 30),
        )
        return self._post(f"/api/alerts/{int(alert_id)}/explain", timeout=timeout)

    def get_compliance_alerts(self):
        return self._get("/api/compliance/alerts")

    def get_resources(self):
        return self._get("/api/resources")

    def get_llm_stats(self):
        return self._get("/api/llm-stats")

    def get_uav_config(self):
        return self._get("/api/uav-config")

    def get_deployment_taxonomy(self):
        return self._get("/api/deployment-config/taxonomy")

    def get_monitoring_scope(self):
        return self._get("/api/deployment-config/monitoring-scope")

    def get_summary(self):
        return self._get("/api/summary")

    def get_sessions(self):
        return self._get("/api/sessions")

    def get_audit_log(self):
        return self._get("/api/audit-log")

    def get_compliance_audit_log(self):
        return self._get("/api/compliance/audit-log")

    def get_integrations(self):
        return self._get("/api/integrations")

    def get_baseline_setup(self):
        return self._baseline_request("GET", "/api/baseline-setup")

    def save_baseline_setup(self, payload):
        return self._baseline_request("PUT", "/api/baseline-setup", json=payload)

    def reset_baseline_setup(self):
        return self._baseline_request("POST", "/api/baseline-setup/reset", json={})

    def ingest_events(self):
        return self._post("/api/ingest")

    def save_uav_config(self, payload):
        resp = self._request("POST", "/api/uav-config", json=payload)
        if resp.status_code != 200:
            raise ApiError(resp.status_code, "Failed to save UAV configuration.")
        return self._json(resp, "/api/uav-config")

    def save_deployment_config(self, payload):
        resp = self._request("POST", "/api/deployment-config", json=payload)
        if resp.status_code != 200:
            raise ApiError(resp.status_code, "Failed to save deployment configuration.")
        return self._json(resp, "/api/deployment-config")

    def reseed(self):
        return self._post("/api/reseed")

    def simulate(self):
        return self._post("/api/simulate")

    # ── Internal ─────────────────────────────────────────────────────────
    def _baseline_request(self, method, path, **kwargs):
        response = self._request(method, path, **kwargs)
        if response.status_code == 401:
            raise ApiError(401, "Session expired. Please log in again.")
        if response.status_code == 403:
            raise ApiError(403, "Access restricted to administrator accounts.")
        if response.status_code != 200:
            try:
                message = response.json().get("error", f"Request to {path} failed.")
            except ValueError:
                message = f"Request to {path} failed."
            raise ApiError(response.status_code, message)
        return self._json(response, path)

    def _get(self, path, timeout=None):
        return self._json(self._get_response(path, timeout=timeout), path)

    def _get_response(self, path, timeout=None):
        kwargs = {} if timeout is None else {"timeout": timeout}
        resp = self._request("GET", path, **kwargs)
        if resp.status_code == 401:
            raise ApiError(401, "Session expired. Please log in again.")
        if resp.status_code == 403:
            raise ApiError(403, "Access restricted to administrator accounts.")
        if resp.status_code != 200:
            raise ApiError(resp.status_code, f"Request to {path} failed.")
        return resp

    def _put(self, path, payload=None, timeout=None):
        kwargs = {} if timeout is None else {"timeout": timeout}
        resp = self._request("PUT", path, json=payload, **kwargs)
        if resp.status_code == 401:
            raise ApiError(401, "Session expired. Please log in again.")
        if resp.status_code == 403:
            raise ApiError(403, "Access restricted to administrator accounts.")
        if resp.status_code != 200:
            try:
                message = resp.json().get("error", f"Request to {path} failed.")
            except ValueError:
                message = f"Request to {path} failed."
            raise ApiError(resp.status_code, message)
        return self._json(resp, path)

    def _post(self, path, payload=None, timeout=None):
        kwargs = {} if timeout is None else {"timeout": timeout}
        resp = self._request("POST", path, json=payload, **kwargs)
        if resp.status_code == 401:
            raise ApiError(401, "Session expired. Please log in again.")
        if resp.status_code == 403:
            raise ApiError(403, "Access restricted to administrator accounts.")
        if resp.status_code != 200:
            try:
                message = resp.json().get("error", f"Request to {path} failed.")
            except ValueError:
                message = f"Request to {path} failed."
            raise ApiError(resp.status_code, message)
        return self._json(resp, path)

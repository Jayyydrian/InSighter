import hashlib
import hmac
import json
import secrets

from flask import current_app
from webauthn import generate_registration_options, verify_registration_response
from webauthn.helpers import options_to_json
from webauthn.helpers.structs import (
    AuthenticatorAttachment,
    AttestationConveyancePreference,
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from webauthn_auth import config, storage


def create_registration_options(user):
    challenge = secrets.token_bytes(32)
    transaction_id = secrets.token_urlsafe(32)
    credentials = [
        PublicKeyCredentialDescriptor(id=bytes(row[0]))
        for row in storage.list_credentials(user["id"])
        if row[3] is None
    ]
    secret = current_app.secret_key
    secret_bytes = secret.encode("utf-8") if isinstance(secret, str) else secret
    user_handle = hmac.new(
        secret_bytes,
        b"webauthn-user-handle:" + str(user["id"]).encode("ascii"),
        hashlib.sha256,
    ).digest()
    options = generate_registration_options(
        rp_id=config.DEVELOPMENT_RP_ID,
        rp_name=config.RP_NAME,
        user_id=user_handle,
        user_name=user["username"],
        user_display_name=user["username"],
        challenge=challenge,
        timeout=config.CHALLENGE_TTL_SECONDS * 1000,
        attestation=AttestationConveyancePreference.NONE,
        authenticator_selection=AuthenticatorSelectionCriteria(
            authenticator_attachment=AuthenticatorAttachment.PLATFORM,
            resident_key=ResidentKeyRequirement.PREFERRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
        exclude_credentials=credentials,
    )
    return json.loads(options_to_json(options)), transaction_id, challenge


def verify_registration(credential, challenge):
    return verify_registration_response(
        credential=credential,
        expected_challenge=challenge,
        expected_rp_id=config.DEVELOPMENT_RP_ID,
        expected_origin=config.DEVELOPMENT_ORIGIN,
        require_user_verification=True,
    )

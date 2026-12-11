import os


DEVELOPMENT_ORIGIN = "http://localhost:5051"
DEVELOPMENT_RP_ID = "localhost"
RP_NAME = "InSighter"
CHALLENGE_TTL_SECONDS = 300
MAX_REGISTRATION_RESPONSE_BYTES = 128 * 1024


def enabled():
    return os.environ.get("INSIGHTER_WEBAUTHN_ENABLED") == "1"

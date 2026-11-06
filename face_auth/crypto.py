"""Authenticated encryption for face embeddings using a purpose-derived key."""

import os
import struct

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .errors import FaceTemplateIntegrityError
from .matching import EMBEDDING_DIMENSION, normalize_embedding
from .types import Embedding, ModelMetadata


_ENVELOPE = b"ISFT\x01"
_NONCE_LENGTH = 12
_KEY_LENGTH = 32
_HKDF_SALT = b"InSighter/face-template-key/v1"
_HKDF_INFO = b"encrypted-face-embedding"


def require_face_key() -> str:
    face_key = os.environ.get("INSIGHTER_FACE_KEY")
    if not face_key:
        raise RuntimeError("Set INSIGHTER_FACE_KEY when INSIGHTER_FACE_LOGIN=1.")
    if len(face_key.encode("utf-8")) < 32:
        raise RuntimeError("INSIGHTER_FACE_KEY must contain at least 32 bytes.")
    return face_key


def derive_face_template_key(face_key: str | bytes) -> bytes:
    secret = face_key.encode("utf-8") if isinstance(face_key, str) else face_key
    if not isinstance(secret, bytes) or len(secret) < 32:
        raise ValueError("The dedicated face key must contain at least 32 bytes.")
    return HKDF(
        algorithm=SHA256(),
        length=_KEY_LENGTH,
        salt=_HKDF_SALT,
        info=_HKDF_INFO,
    ).derive(secret)


def _associated_data(user_id: int, model: ModelMetadata) -> bytes:
    return (
        f"face-template-v1\0{user_id}\0{model.model_id}\0"
        f"{model.version}\0{model.sha256}"
    ).encode("utf-8")


def encrypt_embedding(
    user_id: int,
    embedding: Embedding,
    model: ModelMetadata,
    face_key: str | bytes,
) -> bytes:
    if user_id <= 0:
        raise ValueError("A positive user id is required.")
    normalized = normalize_embedding(embedding)
    plaintext = struct.pack(f"<{EMBEDDING_DIMENSION}f", *normalized)
    nonce = os.urandom(_NONCE_LENGTH)
    ciphertext = AESGCM(derive_face_template_key(face_key)).encrypt(
        nonce,
        plaintext,
        _associated_data(user_id, model),
    )
    return _ENVELOPE + nonce + ciphertext


def decrypt_embedding(
    user_id: int,
    ciphertext: bytes,
    model: ModelMetadata,
    face_key: str | bytes,
) -> Embedding:
    if user_id <= 0:
        raise ValueError("A positive user id is required.")
    if not isinstance(ciphertext, bytes) or not ciphertext.startswith(_ENVELOPE):
        raise FaceTemplateIntegrityError("The stored face template has an invalid format.")

    start = len(_ENVELOPE)
    nonce = ciphertext[start : start + _NONCE_LENGTH]
    encrypted = ciphertext[start + _NONCE_LENGTH :]
    if len(nonce) != _NONCE_LENGTH or not encrypted:
        raise FaceTemplateIntegrityError("The stored face template is incomplete.")

    try:
        plaintext = AESGCM(derive_face_template_key(face_key)).decrypt(
            nonce,
            encrypted,
            _associated_data(user_id, model),
        )
    except InvalidTag as exc:
        raise FaceTemplateIntegrityError(
            "The stored face template could not be decrypted; INSIGHTER_FACE_KEY "
            "may be wrong or changed."
        ) from exc

    expected_length = EMBEDDING_DIMENSION * 4
    if len(plaintext) != expected_length:
        raise FaceTemplateIntegrityError("The stored face template has an invalid length.")
    values = struct.unpack(f"<{EMBEDDING_DIMENSION}f", plaintext)
    try:
        return normalize_embedding(values)
    except ValueError as exc:
        raise FaceTemplateIntegrityError(
            "The stored face template contains invalid values."
        ) from exc

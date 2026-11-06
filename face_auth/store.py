"""SQLite persistence for encrypted, per-user face templates."""

from collections.abc import Callable, Sequence
import os
from typing import Any

from .crypto import decrypt_embedding, encrypt_embedding
from .errors import ModelMismatchError
from .types import ModelMetadata, StoredTemplate


ConnectionFactory = Callable[[], Any]

_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS face_templates (
    user_id INTEGER PRIMARY KEY,
    ciphertext BLOB NOT NULL,
    model_id TEXT NOT NULL,
    model_version TEXT NOT NULL,
    model_sha256 TEXT NOT NULL,
    provider TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""


class FaceTemplateStore:
    def __init__(self, connection_factory: ConnectionFactory):
        self._connection_factory = connection_factory

    @classmethod
    def from_application_database(cls) -> "FaceTemplateStore":
        from database import connect

        return cls(connect)

    @staticmethod
    def _ensure_schema(connection: Any) -> None:
        if os.environ.get("INSIGHTER_FACE_LOGIN") != "1":
            raise RuntimeError(
                "Face-template storage requires INSIGHTER_FACE_LOGIN=1."
            )
        connection.execute(_CREATE_TABLE)

    def save(
        self,
        user_id: int,
        embedding: Sequence[float],
        model: ModelMetadata,
        face_key: str | bytes,
    ) -> None:
        ciphertext = encrypt_embedding(user_id, tuple(embedding), model, face_key)
        connection = self._connection_factory()
        try:
            self._ensure_schema(connection)
            connection.execute(
                """
                INSERT INTO face_templates
                    (user_id, ciphertext, model_id, model_version, model_sha256, provider)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    ciphertext = excluded.ciphertext,
                    model_id = excluded.model_id,
                    model_version = excluded.model_version,
                    model_sha256 = excluded.model_sha256,
                    provider = excluded.provider,
                    created_at = CURRENT_TIMESTAMP
                """,
                (
                    user_id,
                    ciphertext,
                    model.model_id,
                    model.version,
                    model.sha256,
                    model.provider,
                ),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def load(
        self,
        user_id: int,
        expected_model: ModelMetadata,
        face_key: str | bytes,
    ) -> StoredTemplate | None:
        connection = self._connection_factory()
        try:
            self._ensure_schema(connection)
            row = connection.execute(
                """
                SELECT ciphertext, model_id, model_version, model_sha256, provider
                FROM face_templates WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
        finally:
            connection.close()
        if row is None:
            return None

        enrolled_model = ModelMetadata(
            model_id=row[1],
            version=row[2],
            sha256=row[3],
            provider=row[4],
        )
        if (
            enrolled_model.model_id != expected_model.model_id
            or enrolled_model.version != expected_model.version
            or enrolled_model.sha256 != expected_model.sha256
        ):
            raise ModelMismatchError(
                "The enrolled template was created with a different recognition model."
            )
        embedding = decrypt_embedding(
            user_id,
            bytes(row[0]),
            enrolled_model,
            face_key,
        )
        return StoredTemplate(user_id, embedding, enrolled_model)

    def exists(self, user_id: int) -> bool:
        connection = self._connection_factory()
        try:
            self._ensure_schema(connection)
            return connection.execute(
                "SELECT 1 FROM face_templates WHERE user_id = ?",
                (user_id,),
            ).fetchone() is not None
        finally:
            connection.close()

    def delete(self, user_id: int) -> bool:
        connection = self._connection_factory()
        try:
            self._ensure_schema(connection)
            cursor = connection.execute(
                "DELETE FROM face_templates WHERE user_id = ?",
                (user_id,),
            )
            connection.commit()
            return cursor.rowcount > 0
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

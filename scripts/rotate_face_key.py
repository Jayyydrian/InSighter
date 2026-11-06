#!/usr/bin/env python3
"""Back up the configured database and re-encrypt stored face templates."""

import os
from pathlib import Path

import database
from face_auth.crypto import decrypt_embedding, derive_face_template_key, encrypt_embedding
from face_auth.types import ModelMetadata


def _create_backup(database_path: Path, backup_path: Path) -> None:
    if not database_path.is_file():
        raise FileNotFoundError(f"Configured database does not exist: {database_path}")
    if backup_path.exists():
        raise FileExistsError(f"Refusing to overwrite database backup: {backup_path}")

    source = database.connect()
    target = None
    try:
        target = database.sqlite3.connect(str(backup_path))
        if database.SQLCIPHER_AVAILABLE:
            target.execute(
                f"PRAGMA key = {database._quote_key(database._database_key())}"
            )
        source.backup(target)
        target.commit()
    finally:
        if target is not None:
            target.close()
        source.close()


def rotate_face_key(
    old_key: str | bytes,
    new_key: str | bytes,
    *,
    backup_path: str | Path | None = None,
) -> tuple[Path, int]:
    derive_face_template_key(old_key)
    derive_face_template_key(new_key)
    if derive_face_template_key(old_key) == derive_face_template_key(new_key):
        raise ValueError("The new face key must differ from the old face key.")

    database_path = Path(database.DB_PATH).expanduser().resolve()
    resolved_backup = (
        Path(backup_path).expanduser().resolve()
        if backup_path is not None
        else Path(f"{database_path}.face-key-backup")
    )
    if resolved_backup == database_path:
        raise ValueError("The database backup path must differ from the database.")

    _create_backup(database_path, resolved_backup)
    connection = database.connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' "
            "AND name = 'face_templates'"
        ).fetchone()
        if exists is None:
            raise RuntimeError("The configured database has no face_templates table.")

        rows = connection.execute(
            """
            SELECT user_id, ciphertext, model_id, model_version, model_sha256, provider
            FROM face_templates
            """
        ).fetchall()
        for row in rows:
            model = ModelMetadata(
                model_id=row[2],
                version=row[3],
                sha256=row[4],
                provider=row[5],
            )
            embedding = decrypt_embedding(row[0], bytes(row[1]), model, old_key)
            ciphertext = encrypt_embedding(row[0], embedding, model, new_key)
            connection.execute(
                "UPDATE face_templates SET ciphertext = ? WHERE user_id = ?",
                (ciphertext, row[0]),
            )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    return resolved_backup, len(rows)


def main() -> int:
    old_key = os.environ.get("INSIGHTER_FACE_OLD_KEY")
    new_key = os.environ.get("INSIGHTER_FACE_NEW_KEY")
    if not old_key or not new_key:
        raise RuntimeError(
            "Set INSIGHTER_FACE_OLD_KEY and INSIGHTER_FACE_NEW_KEY in the "
            "environment; key values are never accepted as command-line arguments."
        )

    backup_path, count = rotate_face_key(old_key, new_key)
    print(f"Re-encrypted {count} face templates. Database backup: {backup_path}")
    print("Set INSIGHTER_FACE_KEY to the new key before enabling face login.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

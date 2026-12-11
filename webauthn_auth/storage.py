import hashlib
import time

import database

SCHEMA_VERSION = 1


def migrate(conn):
    """Apply the additive WebAuthn schema to the explicitly selected database."""
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS webauthn_schema_migrations (
                   version INTEGER PRIMARY KEY,
                   applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
               )"""
        )
        current = conn.execute(
            "SELECT COALESCE(MAX(version), 0) FROM webauthn_schema_migrations"
        ).fetchone()[0]
        if current > SCHEMA_VERSION:
            raise RuntimeError("The WebAuthn schema is newer than this application.")
        if current < 1:
            has_users = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'users'"
            ).fetchone()
            if not has_users:
                raise RuntimeError("Initialize the user schema before WebAuthn migrations.")
            conn.execute(
                """CREATE TABLE webauthn_credentials (
                       credential_id BLOB PRIMARY KEY,
                       user_id INTEGER NOT NULL REFERENCES users(id),
                       public_key BLOB NOT NULL,
                       sign_count INTEGER NOT NULL CHECK (sign_count >= 0),
                       created_at REAL NOT NULL,
                       last_used_at REAL,
                       revoked_at REAL
                   )"""
            )
            conn.execute(
                """CREATE INDEX webauthn_credentials_user_id
                   ON webauthn_credentials(user_id, revoked_at)"""
            )
            conn.execute(
                """CREATE TABLE webauthn_registration_transactions (
                       transaction_hash TEXT PRIMARY KEY,
                       session_hash TEXT NOT NULL,
                       user_id INTEGER NOT NULL REFERENCES users(id),
                       challenge BLOB NOT NULL,
                       created_at REAL NOT NULL,
                       expires_at REAL NOT NULL
                   )"""
            )
            conn.execute(
                """INSERT INTO webauthn_schema_migrations (version)
                   VALUES (1)"""
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def schema_ready():
    conn = database.connect()
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type = 'table' AND name = 'webauthn_schema_migrations'"
        ).fetchone()
        if not exists:
            return False
        current = conn.execute(
            "SELECT COALESCE(MAX(version), 0) FROM webauthn_schema_migrations"
        ).fetchone()[0]
        return current == SCHEMA_VERSION
    finally:
        conn.close()


def password_hash_for_user(user_id):
    conn = database.connect()
    try:
        row = conn.execute(
            "SELECT password_hash FROM users WHERE id = ? AND is_active = 1",
            (user_id,),
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def issue_registration_transaction(
    transaction_id, session_hash, user_id, challenge, ttl_seconds
):
    now = time.time()
    conn = database.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "DELETE FROM webauthn_registration_transactions WHERE expires_at <= ?",
            (now,),
        )
        conn.execute(
            """INSERT INTO webauthn_registration_transactions
               (transaction_hash, session_hash, user_id, challenge, created_at, expires_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                hashlib.sha256(transaction_id.encode("ascii")).hexdigest(),
                session_hash,
                user_id,
                challenge,
                now,
                now + ttl_seconds,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def consume_registration_transaction(transaction_id, session_hash, user_id):
    transaction_hash = hashlib.sha256(transaction_id.encode("ascii")).hexdigest()
    now = time.time()
    conn = database.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """SELECT challenge, expires_at FROM webauthn_registration_transactions
               WHERE transaction_hash = ? AND session_hash = ? AND user_id = ?""",
            (transaction_hash, session_hash, user_id),
        ).fetchone()
        if not row:
            conn.rollback()
            return None
        conn.execute(
            "DELETE FROM webauthn_registration_transactions WHERE transaction_hash = ?",
            (transaction_hash,),
        )
        conn.commit()
        if row[1] <= now:
            return None
        return bytes(row[0])
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def save_credential(user_id, credential_id, public_key, sign_count):
    conn = database.connect()
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        active = conn.execute(
            "SELECT 1 FROM users WHERE id = ? AND is_active = 1", (user_id,)
        ).fetchone()
        if not active:
            conn.rollback()
            return False
        cursor = conn.execute(
            """INSERT INTO webauthn_credentials
               (credential_id, user_id, public_key, sign_count, created_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(credential_id) DO NOTHING""",
            (credential_id, user_id, public_key, sign_count, time.time()),
        )
        if cursor.rowcount == 1:
            conn.execute(
                """INSERT INTO audit_log (username, action, detail)
                   SELECT username, 'WEBAUTHN_CREDENTIAL_REGISTERED', ''
                   FROM users WHERE id = ?""",
                (user_id,),
            )
        conn.commit()
        return cursor.rowcount == 1
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def list_credentials(user_id):
    conn = database.connect()
    try:
        return conn.execute(
            """SELECT credential_id, created_at, last_used_at, revoked_at
               FROM webauthn_credentials WHERE user_id = ? ORDER BY created_at""",
            (user_id,),
        ).fetchall()
    finally:
        conn.close()


def revoke_credential(user_id, credential_id):
    conn = database.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            """UPDATE webauthn_credentials SET revoked_at = ?
               WHERE user_id = ? AND credential_id = ? AND revoked_at IS NULL""",
            (time.time(), user_id, credential_id),
        )
        if cursor.rowcount == 1:
            conn.execute(
                """INSERT INTO audit_log (username, action, detail)
                   SELECT username, 'WEBAUTHN_CREDENTIAL_REVOKED', ''
                   FROM users WHERE id = ?""",
                (user_id,),
            )
        conn.commit()
        return cursor.rowcount == 1
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

#!/usr/bin/env python3
"""Safely inspect or purge encrypted face templates from an explicit database."""

import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import sys

import database
from auth import _normalize_username


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATABASE = PROJECT_ROOT / "database.db"


class FaceTemplateCommandError(ValueError):
    """A requested template operation cannot be performed safely."""


def _database_path(args) -> Path:
    configured = args.db or os.environ.get("INSIGHTER_DB_PATH")
    if not configured:
        raise FaceTemplateCommandError(
            "Pass --db or set INSIGHTER_DB_PATH to an existing database."
        )
    path = Path(configured).expanduser().resolve()
    if path == DEFAULT_DATABASE.resolve() and not args.confirm_default_db:
        raise FaceTemplateCommandError(
            "Refusing the repository database.db without --confirm-default-db."
        )
    if not path.is_file():
        raise FaceTemplateCommandError("The selected database must already exist.")
    return path


def _connect(path: Path):
    database.DB_PATH = str(path)
    return database.connect()


def _table_exists(connection, table_name: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone() is not None


def _template_count(connection) -> int:
    if not _table_exists(connection, "face_templates"):
        return 0
    return connection.execute("SELECT COUNT(*) FROM face_templates").fetchone()[0]


def _backup_database(path: Path) -> Path:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup_path = path.with_name(f"{path.name}.face-templates-backup-{timestamp}")
    if backup_path.exists():
        raise FaceTemplateCommandError("The database backup path already exists.")

    previous_database_path = database.DB_PATH
    source = _connect(path)
    try:
        target = _connect(backup_path)
        try:
            source.backup(target)
        finally:
            target.close()
    except Exception:
        if backup_path.exists():
            backup_path.unlink()
        raise
    finally:
        source.close()
        database.DB_PATH = previous_database_path
    return backup_path


def _matching_user_id(connection, requested_name: str) -> int:
    normalized = _normalize_username(requested_name)
    if not normalized:
        raise FaceTemplateCommandError("--user must not be empty.")
    for row in connection.execute("SELECT id, username FROM users"):
        if _normalize_username(row[1]) == normalized:
            return row[0]
    raise FaceTemplateCommandError("No matching user exists in the selected database.")


def _purge(path: Path, args) -> tuple[int, Path]:
    connection = _connect(path)
    try:
        if not _table_exists(connection, "audit_log"):
            raise FaceTemplateCommandError(
                "The selected database has no audit_log table; refusing to purge."
            )
        user_id = (
            _matching_user_id(connection, args.user)
            if args.user is not None
            else None
        )
        if not _table_exists(connection, "face_templates"):
            backup = _backup_database(path)
            count = 0
            scope = "user" if args.user is not None else "all"
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT INTO audit_log (username, action, detail) VALUES (?, ?, ?)",
                (
                    "face_templates_cli",
                    "FACE_TEMPLATES_PURGED",
                    f"category={scope};count=0",
                ),
            )
            connection.commit()
            return count, backup

        backup = _backup_database(path)
        connection.execute("BEGIN IMMEDIATE")
        if user_id is None:
            cursor = connection.execute("DELETE FROM face_templates")
            scope = "all"
        else:
            cursor = connection.execute(
                "DELETE FROM face_templates WHERE user_id = ?",
                (user_id,),
            )
            scope = "user"
        count = cursor.rowcount
        connection.execute(
            "INSERT INTO audit_log (username, action, detail) VALUES (?, ?, ?)",
            (
                "face_templates_cli",
                "FACE_TEMPLATES_PURGED",
                f"category={scope};count={count}",
            ),
        )
        connection.commit()
        return count, backup
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db",
        help="Existing database file; otherwise use INSIGHTER_DB_PATH.",
    )
    parser.add_argument(
        "--confirm-default-db",
        action="store_true",
        help="Allow operating on the repository's database.db.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("count", help="Print the number of stored face templates.")
    purge = subparsers.add_parser("purge", help="Back up and remove face templates.")
    scope = purge.add_mutually_exclusive_group(required=True)
    scope.add_argument("--user", help="Remove one user's template.")
    scope.add_argument("--all", action="store_true", help="Remove all templates.")
    return parser


def main(argv=None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        path = _database_path(args)
        if args.command == "count":
            connection = _connect(path)
            try:
                print(_template_count(connection))
            finally:
                connection.close()
            return 0

        count, backup = _purge(path, args)
        print(f"Purged {count} face template(s).")
        print(f"Backup: {backup}")
        return 0
    except FaceTemplateCommandError as exc:
        print(f"{parser.prog}: error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(
            f"Face-template operation failed: {type(exc).__name__}.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

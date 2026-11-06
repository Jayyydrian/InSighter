import argparse
from pathlib import Path

import database
from webauthn_auth.storage import migrate


def main():
    parser = argparse.ArgumentParser(
        description="Apply additive WebAuthn migrations to an explicitly selected database."
    )
    parser.add_argument("--db", required=True, help="Database path to migrate")
    parser.add_argument(
        "--confirm-default-db",
        action="store_true",
        help="Allow migrating the database configured by INSIGHTER_DB_PATH",
    )
    args = parser.parse_args()
    selected_path = Path(args.db).resolve()
    configured_path = Path(database.DB_PATH).resolve()
    legacy_path = Path(database.LEGACY_DB_PATH).resolve()
    if (
        selected_path in {configured_path, legacy_path}
        and not args.confirm_default_db
    ):
        parser.error(
            "Refusing to migrate the configured application database without "
            "--confirm-default-db."
        )
    database.DB_PATH = str(selected_path)
    conn = database.connect()
    try:
        migrate(conn)
    finally:
        conn.close()
    print(f"WebAuthn schema version 1 applied to {selected_path}")


if __name__ == "__main__":
    main()

import contextlib
import io
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import database
from scripts import face_templates


class FaceTemplateCommandTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="face-templates-cli-")
        self.database_path = Path(self.directory.name) / "throwaway.sqlite3"
        self.previous_database_path = database.DB_PATH
        connection = sqlite3.connect(self.database_path)
        try:
            connection.executescript(
                """
                CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT NOT NULL);
                CREATE TABLE face_templates (
                    user_id INTEGER PRIMARY KEY,
                    ciphertext BLOB NOT NULL
                );
                CREATE TABLE audit_log (
                    id INTEGER PRIMARY KEY,
                    username TEXT,
                    action TEXT NOT NULL,
                    detail TEXT
                );
                INSERT INTO users (id, username) VALUES (1, 'José'), (2, 'other');
                INSERT INTO face_templates (user_id, ciphertext)
                    VALUES (1, X'0102'), (2, X'0304');
                """
            )
            connection.commit()
        finally:
            connection.close()

    def tearDown(self):
        database.DB_PATH = self.previous_database_path
        self.directory.cleanup()

    def _run(self, *args, env=None):
        output = io.StringIO()
        with patch.dict(os.environ, env or {}, clear=True), contextlib.redirect_stdout(
            output
        ), contextlib.redirect_stderr(output):
            result = face_templates.main(list(args))
        return result, output.getvalue()

    def test_count_works_without_face_feature_flag(self):
        result, output = self._run(
            "--db",
            str(self.database_path),
            "count",
            env={"INSIGHTER_SECRET_KEY": "throwaway-test-key"},
        )
        self.assertEqual(result, 0)
        self.assertEqual(output.strip(), "2")

    def test_user_purge_backups_first_and_audits_without_name_or_template_data(self):
        result, output = self._run(
            "--db",
            str(self.database_path),
            "purge",
            "--user",
            " josÉ ",
            env={"INSIGHTER_SECRET_KEY": "throwaway-test-key"},
        )
        self.assertEqual(result, 0, output)
        backup_line = next(line for line in output.splitlines() if line.startswith("Backup: "))
        backup_path = Path(backup_line.removeprefix("Backup: "))
        self.assertTrue(backup_path.is_file())
        backup = sqlite3.connect(backup_path)
        try:
            self.assertEqual(
                backup.execute("SELECT COUNT(*) FROM face_templates").fetchone()[0],
                2,
            )
        finally:
            backup.close()

        connection = sqlite3.connect(self.database_path)
        try:
            self.assertEqual(
                connection.execute("SELECT user_id FROM face_templates").fetchall(),
                [(2,)],
            )
            audit_rows = connection.execute(
                "SELECT username, action, detail FROM audit_log"
            ).fetchall()
        finally:
            connection.close()
        self.assertEqual(
            audit_rows,
            [("face_templates_cli", "FACE_TEMPLATES_PURGED", "category=user;count=1")],
        )
        self.assertNotIn("jos", audit_rows[0][2].casefold())
        self.assertNotIn("0102", audit_rows[0][2])

    def test_all_purge_audits_once(self):
        result, output = self._run(
            "--db",
            str(self.database_path),
            "purge",
            "--all",
            env={"INSIGHTER_SECRET_KEY": "throwaway-test-key"},
        )
        self.assertEqual(result, 0, output)
        connection = sqlite3.connect(self.database_path)
        try:
            count = connection.execute(
                "SELECT COUNT(*) FROM face_templates"
            ).fetchone()[0]
            audit_count = connection.execute(
                "SELECT COUNT(*) FROM audit_log "
                "WHERE action = 'FACE_TEMPLATES_PURGED'"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(count, 0)
        self.assertEqual(audit_count, 1)

    def test_refuses_missing_path_and_repository_default_without_confirmation(self):
        result, output = self._run("count", env={})
        self.assertEqual(result, 2)
        self.assertIn("--db or set INSIGHTER_DB_PATH", output)

        default_path = face_templates.DEFAULT_DATABASE
        result, output = self._run("--db", str(default_path), "count")
        self.assertEqual(result, 2)
        self.assertIn("--confirm-default-db", output)


if __name__ == "__main__":
    unittest.main()

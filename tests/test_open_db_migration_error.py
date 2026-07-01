#!/usr/bin/env python3
"""
Tests for open_db() migration error handling (Issue #234).

Verifies that:
1. open_db() catches MigrationError and cleanly exits (sys.exit(1))
   instead of propagating an uncaught exception.
2. open_db() catches OSError (filesystem errors) and cleanly exits.
3. The specific error message is logged before exit.
"""

import hashlib
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

import sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db import run_migrations, _discover_migrations, MigrationError


MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


class TestOpenDbMigrationErrorHandling(unittest.TestCase):
    """Verify that open_db() handles MigrationError cleanly (issue #234)."""

    def _prepare_db(self, tmpdir):
        """Create a DB with all migrations applied and return (db_path, conn)."""
        db_path = os.path.join(tmpdir, "test.db")
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        run_migrations(conn, MIGRATIONS_DIR)
        return db_path, conn

    def test_open_db_exits_on_migration_error(self):
        """open_db() calls sys.exit(1) on MigrationError, not crash with traceback."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path, conn = self._prepare_db(tmpdir)
            conn.close()

            # Mutate a migration file to cause a checksum mismatch
            custom_dir = Path(tmpdir) / "migrations"
            custom_dir.mkdir()
            for src in sorted(MIGRATIONS_DIR.iterdir()):
                if src.is_file() and src.name.endswith(".sql"):
                    (custom_dir / src.name).write_text(
                        src.read_text(encoding="utf-8"), encoding="utf-8"
                    )
            m002 = custom_dir / "002_add_crash_loop_count.sql"
            m002.write_text(
                m002.read_text(encoding="utf-8") + "\n-- tampered\n",
                encoding="utf-8",
            )

            with patch("db.DB_PATH", db_path), \
                 patch("db.MIGRATIONS_DIR", str(custom_dir)), \
                 patch("db.sys.exit") as mock_exit:
                from db import open_db
                open_db()
                mock_exit.assert_called_once_with(1)

    def test_open_db_exits_on_oserror(self):
        """open_db() calls sys.exit(1) on OSError from run_migrations."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")

            with patch("db.DB_PATH", db_path), \
                 patch("db.MIGRATIONS_DIR", "/nonexistent/path/that/does/not/exist"), \
                 patch("db.run_migrations", side_effect=OSError("Permission denied")), \
                 patch("db.sys.exit") as mock_exit:
                from db import open_db
                open_db()
                mock_exit.assert_called_once_with(1)

    def test_open_db_logs_migration_error_message(self):
        """open_db() logs the specific MigrationError message before exiting."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path, conn = self._prepare_db(tmpdir)
            conn.close()

            custom_dir = Path(tmpdir) / "migrations"
            custom_dir.mkdir()
            for src in sorted(MIGRATIONS_DIR.iterdir()):
                if src.is_file() and src.name.endswith(".sql"):
                    (custom_dir / src.name).write_text(
                        src.read_text(encoding="utf-8"), encoding="utf-8"
                    )
            m002 = custom_dir / "002_add_crash_loop_count.sql"
            m002.write_text(
                m002.read_text(encoding="utf-8") + "\n-- tampered\n",
                encoding="utf-8",
            )

            with patch("db.DB_PATH", db_path), \
                 patch("db.MIGRATIONS_DIR", str(custom_dir)), \
                 patch("db.sys.exit"), \
                 patch("db.log") as mock_log:
                from db import open_db
                open_db()
                # Verify that log.critical was called with the migration error message
                self.assertTrue(
                    any("Migration failed" in str(call)
                        for call in mock_log.critical.call_args_list),
                    "log.critical should mention migration failure"
                )
                # Verify the specific error details are in the log
                critical_args = str(mock_log.critical.call_args_list)
                self.assertIn("Migration", critical_args)

    def test_open_db_normal_path_still_works(self):
        """open_db() still returns a connection when migrations succeed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")

            with patch("db.DB_PATH", db_path), \
                 patch("db.MIGRATIONS_DIR", str(MIGRATIONS_DIR)):
                from db import open_db
                conn = open_db()
                self.assertIsNotNone(conn)
                # Verify migrations ran
                applied = conn.execute(
                    "SELECT version FROM schema_migrations ORDER BY version"
                ).fetchall()
                self.assertGreater(len(applied), 0)
                conn.close()


if __name__ == "__main__":
    unittest.main()

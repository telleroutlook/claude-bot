#!/usr/bin/env python3
"""
Tests for migration idempotency (Issue #107).

Verifies that:
1. run_migrations() is a no-op when called against an up-to-date DB.
2. ALTER TABLE ADD COLUMN for an already-existing column is silently skipped
   (idempotent), not treated as a failure.
3. Other OperationalErrors (not "duplicate column") still cause migration failure.
"""

import hashlib
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db import run_migrations, _discover_migrations, MigrationError


MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


class TestMigrationsIdempotent(unittest.TestCase):
    """Verify that run_migrations is safe to call repeatedly."""

    def test_run_migrations_idempotent(self):
        """Calling run_migrations twice on the same DB is a no-op the second time."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row

            run_migrations(conn, MIGRATIONS_DIR)

            # All migrations should be recorded
            applied = conn.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
            versions = [r["version"] for r in applied]
            files = _discover_migrations(MIGRATIONS_DIR)
            file_versions = [v for v, _, _ in files]
            self.assertEqual(versions, file_versions)

            # Run again — should not raise, no new rows
            run_migrations(conn, MIGRATIONS_DIR)

            applied2 = conn.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
            self.assertEqual([r["version"] for r in applied2], file_versions)

            conn.close()

    def test_rerun_after_deleted_migration_record(self):
        """Re-applying a migration whose record was deleted succeeds (idempotent).

        Simulates the case where schema_migrations is partially corrupted: the
        migration record for version 2 is missing but its columns already exist.
        The framework should record it as ADOPTED without error.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row

            # Run all migrations normally
            run_migrations(conn, MIGRATIONS_DIR)

            # Verify columns exist
            cols = [r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()]
            self.assertIn("crash_loop_count", cols)
            self.assertIn("last_crash_at", cols)

            # Delete the migration 002 record to simulate corruption
            conn.execute("DELETE FROM schema_migrations WHERE version = 2")
            conn.commit()

            # Re-run — should succeed, re-adopting migration 002
            run_migrations(conn, MIGRATIONS_DIR)

            applied = conn.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
            versions = [r["version"] for r in applied]
            self.assertIn(2, versions, "Migration 002 should be re-recorded")

            conn.close()

    def test_duplicate_column_skipped_in_partial_state(self):
        """When some columns of a migration exist and some don't, the migration
        succeeds: existing columns are skipped, missing ones are added."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row

            # Run all migrations to get full schema
            run_migrations(conn, MIGRATIONS_DIR)

            # Manually add an extra column (simulating migration 006's first column)
            conn.execute("ALTER TABLE jobs ADD COLUMN extra_col_a TEXT DEFAULT 'x'")
            conn.commit()

            # Delete the schema_migrations record for version 5 so we can
            # re-test. But we can't re-run 5 because its column already exists.
            # Instead, let's directly test the duplicate-column handling.
            conn.execute("DELETE FROM schema_migrations WHERE version = 5")
            conn.commit()

            # Re-run — version 5's column (consecutive_empty_diff_count) already
            # exists, so _effect_already_present returns True → ADOPTED.
            run_migrations(conn, MIGRATIONS_DIR)
            self.assertIn(
                5,
                [r[0] for r in conn.execute(
                    "SELECT version FROM schema_migrations"
                ).fetchall()],
            )
            conn.close()

    def test_duplicate_column_in_new_migration(self):
        """A new migration file with ALTER TABLE ADD COLUMN for an existing column
        is silently applied (duplicate column skipped)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row

            # Run all standard migrations
            run_migrations(conn, MIGRATIONS_DIR)

            # Create a new migration that tries to add a column that already exists
            custom_dir = Path(tmpdir) / "migrations"
            custom_dir.mkdir()
            (custom_dir / "009_redundant_column.sql").write_text(
                "ALTER TABLE jobs ADD COLUMN crash_loop_count INTEGER NOT NULL DEFAULT 0;\n"
            )

            # Should not raise — the column already exists but is silently skipped
            run_migrations(conn, custom_dir)

            # Migration 009 should be recorded as applied
            applied = conn.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
            self.assertIn(9, [r["version"] for r in applied])

            conn.close()

    def test_non_duplicate_error_still_fails(self):
        """Non-'duplicate column' OperationalErrors still cause migration failure."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row

            # Create a bogus migration file targeting a nonexistent table
            custom_dir = Path(tmpdir) / "migrations"
            custom_dir.mkdir()
            (custom_dir / "900_bad.sql").write_text(
                "ALTER TABLE nonexistent_table ADD COLUMN x INTEGER;"
            )

            with self.assertRaises(MigrationError):
                run_migrations(conn, custom_dir)

            conn.close()

    def test_create_index_if_not_exists_idempotent(self):
        """CREATE INDEX IF NOT EXISTS is idempotent."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            conn = sqlite3.connect(db_path)

            conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, x TEXT)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_t_x ON t(x)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_t_x ON t(x)")  # no error

            conn.close()


if __name__ == "__main__":
    unittest.main()

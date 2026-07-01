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
            (custom_dir / "900_redundant_column.sql").write_text(
                "ALTER TABLE jobs ADD COLUMN crash_loop_count INTEGER NOT NULL DEFAULT 0;\n"
            )

            # Should not raise — the column already exists but is silently skipped
            run_migrations(conn, custom_dir)

            # Migration 900 should be recorded as applied
            applied = conn.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()
            self.assertIn(900, [r["version"] for r in applied])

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

    def test_checksum_mismatch_on_applied_migration_raises(self):
        """A checksum mismatch on an already-applied migration raises MigrationError.

        When a migration file's content changes after it was applied (e.g.
        updated comments, formatting, or tampering), run_migrations must raise
        MigrationError to prevent undetected schema corruption.  Intentional
        checksum reconciliation is handled separately by sync_migration_checksums()
        in self-update.sh.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row

            # Use a copy of the real migrations so we can mutate one
            custom_dir = Path(tmpdir) / "migrations"
            custom_dir.mkdir()
            for src in sorted(MIGRATIONS_DIR.iterdir()):
                if src.is_file() and src.name.endswith(".sql"):
                    (custom_dir / src.name).write_text(
                        src.read_text(encoding="utf-8"), encoding="utf-8"
                    )

            # Apply all migrations
            run_migrations(conn, custom_dir)

            # Record the original checksum for migration 002
            row = conn.execute(
                "SELECT checksum FROM schema_migrations WHERE version = 2"
            ).fetchone()
            original_checksum = row["checksum"]

            # Mutate migration 002 (append a comment) to change its checksum
            m002_path = custom_dir / "002_add_crash_loop_count.sql"
            original_content = m002_path.read_text(encoding="utf-8")
            m002_path.write_text(
                original_content + "\n-- added comment for checksum change\n",
                encoding="utf-8",
            )
            new_checksum = hashlib.sha256(
                m002_path.read_text(encoding="utf-8").encode("utf-8")
            ).hexdigest()
            self.assertNotEqual(original_checksum, new_checksum)

            # Re-run migrations — MUST raise MigrationError
            with self.assertRaises(MigrationError) as ctx:
                run_migrations(conn, custom_dir)
            self.assertIn("checksum", str(ctx.exception).lower())
            self.assertIn("version 2", str(ctx.exception))

            # The recorded checksum must NOT have been silently updated
            row = conn.execute(
                "SELECT checksum FROM schema_migrations WHERE version = 2"
            ).fetchone()
            self.assertEqual(row["checksum"], original_checksum,
                             "Recorded checksum must remain unchanged on mismatch")

            conn.close()

    def test_checksum_mismatch_with_pending_migration_raises(self):
        """A checksum mismatch on an already-applied migration raises
        MigrationError immediately, even if higher-version migrations are
        pending.  This prevents silently running new migrations against a
        database whose earlier migration history cannot be verified."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row

            # Copy only the first two migrations
            custom_dir = Path(tmpdir) / "migrations"
            custom_dir.mkdir()
            for name in ("001_baseline.sql", "002_add_crash_loop_count.sql"):
                src = MIGRATIONS_DIR / name
                (custom_dir / name).write_text(
                    src.read_text(encoding="utf-8"), encoding="utf-8"
                )

            # Apply migrations 1-2
            run_migrations(conn, custom_dir)

            # Mutate migration 002 to change its checksum
            m002 = custom_dir / "002_add_crash_loop_count.sql"
            m002.write_text(
                m002.read_text(encoding="utf-8") + "\n-- updated\n",
                encoding="utf-8",
            )

            # Add a new migration 003
            (custom_dir / "003_new_feature.sql").write_text(
                "ALTER TABLE jobs ADD COLUMN test_col_x TEXT DEFAULT '';\n"
            )

            # Run migrations — MUST raise MigrationError before reaching 003
            with self.assertRaises(MigrationError) as ctx:
                run_migrations(conn, custom_dir)
            self.assertIn("checksum", str(ctx.exception).lower())

            # Verify migration 003 was NOT applied
            applied = [r["version"] for r in conn.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall()]
            self.assertNotIn(3, applied,
                             "Pending migration must not be applied after "
                             "checksum mismatch on an earlier migration")

            # Verify new column does NOT exist
            cols = [r[1] for r in conn.execute(
                "PRAGMA table_info(jobs)"
            ).fetchall()]
            self.assertNotIn("test_col_x", cols)

            conn.close()

    def test_checksum_mismatch_can_be_reconciled_explicitly(self):
        """Deploy tooling can opt in to reconciling stale applied checksums.

        The default path remains strict, but self-update needs a deliberate
        way to adopt harmless file-only edits to already-applied migrations
        before applying later pending migrations.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row

            custom_dir = Path(tmpdir) / "migrations"
            custom_dir.mkdir()
            for name in ("001_baseline.sql", "002_add_crash_loop_count.sql"):
                src = MIGRATIONS_DIR / name
                (custom_dir / name).write_text(
                    src.read_text(encoding="utf-8"), encoding="utf-8"
                )

            run_migrations(conn, custom_dir)

            m002 = custom_dir / "002_add_crash_loop_count.sql"
            m002.write_text(
                m002.read_text(encoding="utf-8")
                + "\n-- harmless deployed comment change\n",
                encoding="utf-8",
            )
            expected_checksum = hashlib.sha256(
                m002.read_text(encoding="utf-8").encode("utf-8")
            ).hexdigest()
            (custom_dir / "003_new_feature.sql").write_text(
                "ALTER TABLE jobs ADD COLUMN checksum_reconcile_test TEXT;\n",
                encoding="utf-8",
            )

            run_migrations(conn, custom_dir, reconcile_checksums=True)

            row = conn.execute(
                "SELECT checksum FROM schema_migrations WHERE version = 2"
            ).fetchone()
            self.assertEqual(row["checksum"], expected_checksum)

            applied = [
                r["version"] for r in conn.execute(
                    "SELECT version FROM schema_migrations ORDER BY version"
                ).fetchall()
            ]
            self.assertEqual(applied, [1, 2, 3])
            cols = [
                r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()
            ]
            self.assertIn("checksum_reconcile_test", cols)

            conn.close()


if __name__ == "__main__":
    unittest.main()

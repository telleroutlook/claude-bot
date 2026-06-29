-- 002_add_crash_loop_count.sql — crash-loop cap (issue #5).
-- Adds the two columns the worker uses to count and timestamp consecutive
-- crashes so a job that keeps crashing can be auto-aborted.
--
-- NOTE: SQLite has no `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`, so this
-- migration is NOT idempotent at the SQL level. db.run_migrations() handles
-- that: it records version+checksum in schema_migrations and never re-runs an
-- applied migration, and it "adopts" a legacy pre-framework database whose
-- jobs table already has these columns (records without re-running).

BEGIN;

ALTER TABLE jobs ADD COLUMN crash_loop_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE jobs ADD COLUMN last_crash_at TEXT;

COMMIT;

-- 002_add_crash_loop_count.sql — crash-loop cap (issue #5).
-- Adds the two columns the worker uses to count and timestamp consecutive
-- crashes so a job that keeps crashing can be auto-aborted.
--
-- Idempotent: db.run_migrations() catches "duplicate column name" errors from
-- ALTER TABLE ADD COLUMN, treating them as no-ops. This means the migration
-- is safe to re-run even if the columns already exist.

BEGIN;

ALTER TABLE jobs ADD COLUMN crash_loop_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE jobs ADD COLUMN last_crash_at TEXT;

COMMIT;

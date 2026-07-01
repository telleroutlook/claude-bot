-- 002_add_crash_loop_count.sql — crash-loop cap (issue #5).
-- Adds the two columns the worker uses to count and timestamp consecutive
-- crashes so a job that keeps crashing can be auto-aborted.

BEGIN;

ALTER TABLE jobs ADD COLUMN crash_loop_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE jobs ADD COLUMN last_crash_at TEXT;

COMMIT;

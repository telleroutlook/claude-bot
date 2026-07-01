-- Migration 005: add consecutive_empty_diff_count for auto-judge feature (#84).
--
-- Idempotent: db.run_migrations() catches "duplicate column name" errors from
-- ALTER TABLE ADD COLUMN, treating them as no-ops.
ALTER TABLE jobs ADD COLUMN consecutive_empty_diff_count INTEGER NOT NULL DEFAULT 0;

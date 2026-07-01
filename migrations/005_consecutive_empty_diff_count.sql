-- Migration 005: add consecutive_empty_diff_count for auto-judge feature (#84).
ALTER TABLE jobs ADD COLUMN consecutive_empty_diff_count INTEGER NOT NULL DEFAULT 0;

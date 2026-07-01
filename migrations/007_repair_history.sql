-- 007_repair_history.sql — unified repair history table (issue #95).
--
-- Tracks all autonomous repair / recovery actions in a single table so they
-- can be audited, trended, and surfaced in the status dashboard.
--
-- Repair types:
--   worktree_recovery  – worker re-used an existing worktree on retry
--   rate_limit_recovery – scheduler transitioned a rate_limit_paused job back
--   lease_recovery      – scheduler reclaimed an expired lease
--   job_requeue         – watchdog re-queued a job after self-fix merge

BEGIN;

CREATE TABLE IF NOT EXISTS repair_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id INTEGER,
  repo TEXT,
  issue_number INTEGER,
  repair_type TEXT NOT NULL,
  detail TEXT DEFAULT '',
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_repair_history_job ON repair_history(job_id);
CREATE INDEX IF NOT EXISTS idx_repair_history_type_time ON repair_history(repair_type, created_at);
CREATE INDEX IF NOT EXISTS idx_repair_history_time ON repair_history(created_at);

COMMIT;

-- 008_maintenance_windows.sql — maintenance window tracking (issue #123).
--
-- Allows operators to declare a maintenance window during which the bot
-- should pause automated operations (polling, claiming jobs, patrol).
-- The maintenance state is also reflected in a file flag for fast checks
-- from shell scripts and Python services.

BEGIN;

CREATE TABLE IF NOT EXISTS maintenance_windows (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  reason TEXT NOT NULL DEFAULT '',
  started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  ended_at TEXT,
  started_by TEXT DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active'
);

CREATE INDEX IF NOT EXISTS idx_mw_status ON maintenance_windows(status);

COMMIT;

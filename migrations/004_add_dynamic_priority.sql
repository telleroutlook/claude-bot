-- 004_add_dynamic_priority.sql — dynamic priority scoring (issue #101).
--
-- Adds a `dynamic_priority` column to the jobs table. When non-NULL this value
-- overrides the static `priority` for queue ordering. The scheduler writes it
-- every cycle via `recalculate_dynamic_priorities()`, factoring in job age,
-- retry penalty, and blocking-bonus so that long-waiting jobs gradually rise
-- and repeatedly-failing jobs sink.
--
-- NULL → fall back to the static `priority` (backward-compatible).
-- An index is added for the claim query's ORDER BY.
--
-- Idempotent: db.run_migrations() catches "duplicate column name" errors from
-- ALTER TABLE ADD COLUMN, treating them as no-ops. The CREATE INDEX uses
-- IF NOT EXISTS.

BEGIN;

ALTER TABLE jobs ADD COLUMN dynamic_priority INTEGER DEFAULT NULL;
ALTER TABLE jobs ADD COLUMN dynamic_priority_reason TEXT DEFAULT '';

CREATE INDEX IF NOT EXISTS idx_jobs_dynamic_claim
    ON jobs(state, dynamic_priority, priority, created_at, next_retry_at);

COMMIT;

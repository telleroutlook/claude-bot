-- 006_add_severity_scoring.sql — severity scoring (issue #96).
--
-- Adds a `severity` column to the jobs table. Severity captures the inherent
-- impact/criticality of an issue, separate from priority (scheduling order).
--
-- Valid values: 'critical', 'high', 'medium', 'low', 'trivial'
-- NULL → severity not yet assessed (backward-compatible with existing rows).

BEGIN;

ALTER TABLE jobs ADD COLUMN severity TEXT DEFAULT NULL;
ALTER TABLE jobs ADD COLUMN severity_reason TEXT DEFAULT '';

CREATE INDEX IF NOT EXISTS idx_jobs_severity ON jobs(severity);

COMMIT;

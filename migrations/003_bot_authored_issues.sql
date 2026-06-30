-- 003_bot_authored_issues.sql — self-issue-authoring (issue #13).
--
-- The self-introspection patrol clusters recurring errors by traceback signature
-- and files a `claude` + `self-fix` issue for each cluster. To collapse a
-- re-triggered crash loop into a comment on the existing issue (instead of a
-- duplicate), every issue the bot files from self-introspection is recorded
-- here, keyed by the cluster's signature hash.
--
-- Idempotent (CREATE TABLE IF NOT EXISTS / CREATE INDEX IF NOT EXISTS) so it is
-- safe against a pre-existing legacy database.

BEGIN;

CREATE TABLE IF NOT EXISTS bot_authored_issues (
  issue_number INTEGER PRIMARY KEY,
  signature_hash TEXT NOT NULL UNIQUE,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_bai_signature ON bot_authored_issues(signature_hash);

COMMIT;

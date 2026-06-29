-- 001_baseline.sql — capture the CURRENT schema as of the introduction of the
-- migration framework (issue #8). This is the starting point: every table,
-- index and seed row that existed in db.py's SCHEMA + ad-hoc MIGRATIONS list.
--
-- Everything here is idempotent (CREATE TABLE IF NOT EXISTS / INSERT OR IGNORE)
-- so it is safe to re-run against a pre-existing legacy database.
--
-- NOTE: connection-level PRAGMAs (journal_mode=WAL, busy_timeout) are set in
-- db.open_db() BEFORE migrations run — they cannot live inside a transaction.

BEGIN;

CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,

  repo TEXT NOT NULL,
  issue_number INTEGER,
  pr_number INTEGER,
  title TEXT NOT NULL,
  body TEXT DEFAULT '',
  labels_json TEXT DEFAULT '[]',
  depends_on_jobs TEXT DEFAULT '[]',

  author_login TEXT DEFAULT '',
  author_is_member INTEGER DEFAULT 1,
  discussion_state TEXT DEFAULT NULL,
  bot_comment_id TEXT DEFAULT NULL,
  discussion_last_checked_at TEXT DEFAULT NULL,
  discussion_comment_count INTEGER DEFAULT 0,

  base_branch TEXT NOT NULL DEFAULT 'main',
  branch TEXT,
  worktree_path TEXT,

  state TEXT NOT NULL DEFAULT 'pending',
  stage TEXT NOT NULL DEFAULT 'queued',
  priority INTEGER NOT NULL DEFAULT 100,
  priority_reason TEXT DEFAULT '',

  model_tier TEXT NOT NULL DEFAULT 'normal',
  review_tier TEXT NOT NULL DEFAULT 'light',
  automerge INTEGER NOT NULL DEFAULT 1,

  retry_count INTEGER NOT NULL DEFAULT 0,
  ci_retry_count INTEGER NOT NULL DEFAULT 0,
  review_retry_count INTEGER NOT NULL DEFAULT 0,
  max_retries INTEGER NOT NULL DEFAULT 5,
  max_ci_retries INTEGER NOT NULL DEFAULT 3,
  max_review_retries INTEGER NOT NULL DEFAULT 2,

  provider TEXT NOT NULL DEFAULT 'zai-glm',
  model_alias TEXT DEFAULT 'sonnet',
  effective_model TEXT DEFAULT 'glm-4.7',
  provider_status TEXT NOT NULL DEFAULT 'ok',
  next_retry_at TEXT,
  last_provider_error_code TEXT,
  last_provider_error_message TEXT,
  provider_retry_count INTEGER NOT NULL DEFAULT 0,
  rate_limit_count INTEGER NOT NULL DEFAULT 0,
  token_input INTEGER NOT NULL DEFAULT 0,
  token_output INTEGER NOT NULL DEFAULT 0,

  lease_owner TEXT,
  lease_expires_at TEXT,
  claimed_at TEXT,
  started_at TEXT,
  finished_at TEXT,

  pr_head_sha TEXT,
  reviewed_head_sha TEXT,
  last_wip_commit TEXT,
  last_error TEXT,
  last_ci_log_path TEXT,
  last_review_json TEXT,

  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_jobs_issue      ON jobs(repo, issue_number);
CREATE INDEX IF NOT EXISTS idx_jobs_claim      ON jobs(state, priority, created_at, next_retry_at);
CREATE INDEX IF NOT EXISTS idx_jobs_lease      ON jobs(state, lease_expires_at);
CREATE INDEX IF NOT EXISTS idx_jobs_provider   ON jobs(provider, model_tier, state);
CREATE INDEX IF NOT EXISTS idx_jobs_discussion ON jobs(author_is_member, discussion_state, discussion_last_checked_at);

CREATE TABLE IF NOT EXISTS provider_account_state (
  provider TEXT PRIMARY KEY,
  status TEXT NOT NULL DEFAULT 'ok',
  effective_concurrency INTEGER NOT NULL DEFAULT 1,
  paused_until TEXT,
  last_error_code TEXT,
  last_error_message TEXT,
  consecutive_successes INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS provider_model_state (
  provider TEXT NOT NULL,
  model_tier TEXT NOT NULL,
  model_alias TEXT NOT NULL,
  effective_model TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'ok',
  effective_concurrency INTEGER NOT NULL DEFAULT 1,
  fallback_model_alias TEXT,
  fallback_effective_model TEXT,
  paused_until TEXT,
  last_error_code TEXT,
  last_error_message TEXT,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY(provider, model_tier)
);

INSERT OR IGNORE INTO provider_account_state(provider, status, effective_concurrency)
VALUES ('zai-glm', 'ok', 1);

INSERT OR IGNORE INTO provider_model_state
  (provider, model_tier, model_alias, effective_model, effective_concurrency)
VALUES
  ('zai-glm', 'docs',   'haiku',  'glm-4.7',     1),
  ('zai-glm', 'normal', 'sonnet', 'glm-4.7',     1),
  ('zai-glm', 'hard',   'opus',   'glm-5.2[1m]', 1);

CREATE TABLE IF NOT EXISTS repo_circuit_breaker (
  repo TEXT PRIMARY KEY,
  consecutive_failures INTEGER NOT NULL DEFAULT 0,
  paused_until TEXT,
  last_failure_reason TEXT,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS patrol_dismissed (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  repo TEXT NOT NULL,
  title_hash TEXT NOT NULL,
  title TEXT DEFAULT '',
  dismissed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE(repo, title_hash)
);

-- watchdog self-fix feedback loop (issue #7)
CREATE TABLE IF NOT EXISTS watchdog_error_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id INTEGER NOT NULL,
  repo TEXT,
  issue_number INTEGER,
  category TEXT NOT NULL,
  error_hash TEXT NOT NULL,
  error_text TEXT DEFAULT '',
  stage TEXT,
  retry_count INTEGER,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_wee_job_time ON watchdog_error_events(job_id, created_at);
CREATE INDEX IF NOT EXISTS idx_wee_hash_time ON watchdog_error_events(error_hash, created_at);

CREATE TABLE IF NOT EXISTS watchdog_self_fix_issues (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  repo TEXT NOT NULL,
  issue_number INTEGER NOT NULL,
  error_hash TEXT NOT NULL,
  trigger_reason TEXT NOT NULL,
  title TEXT DEFAULT '',
  state TEXT DEFAULT 'open',
  filed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  last_action_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  resolved_at TEXT,
  UNIQUE(repo, issue_number)
);
CREATE INDEX IF NOT EXISTS idx_wsfi_hash ON watchdog_self_fix_issues(error_hash);

CREATE TABLE IF NOT EXISTS watchdog_requeue_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  issue_number INTEGER NOT NULL,
  job_id INTEGER NOT NULL,
  reason TEXT,
  requeued_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE(issue_number, job_id)
);

COMMIT;

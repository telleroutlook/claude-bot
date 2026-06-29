#!/usr/bin/env python3
"""
Database helpers — schema, migrations, open_db(), write_status().
Used by both scheduler.py and worker.py.
"""

import json
import logging
import os
import sqlite3
import yaml
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("db")

STATUS_FILE = os.environ.get("STATUS_FILE", "/srv/claude-bot/status.json")
DB_PATH = os.environ.get("DB_PATH", "/srv/claude-bot/db.sqlite3")

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=5000;

CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,

  repo TEXT NOT NULL,
  issue_number INTEGER,
  pr_number INTEGER,
  title TEXT NOT NULL,
  body TEXT DEFAULT '',
  labels_json TEXT DEFAULT '[]',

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
"""

MIGRATIONS = [
    "ALTER TABLE jobs ADD COLUMN priority_reason TEXT DEFAULT ''",
    "ALTER TABLE jobs ADD COLUMN author_login TEXT DEFAULT ''",
    "ALTER TABLE jobs ADD COLUMN author_is_member INTEGER DEFAULT 1",
    "ALTER TABLE jobs ADD COLUMN discussion_state TEXT DEFAULT NULL",
    "ALTER TABLE jobs ADD COLUMN bot_comment_id TEXT DEFAULT NULL",
    "ALTER TABLE jobs ADD COLUMN discussion_last_checked_at TEXT DEFAULT NULL",
    "ALTER TABLE jobs ADD COLUMN discussion_comment_count INTEGER DEFAULT 0",
    "ALTER TABLE jobs ADD COLUMN depends_on_jobs TEXT DEFAULT '[]'",
    "ALTER TABLE jobs ADD COLUMN token_input INTEGER DEFAULT 0",
    "ALTER TABLE jobs ADD COLUMN token_output INTEGER DEFAULT 0",
    "CREATE TABLE IF NOT EXISTS patrol_dismissed (id INTEGER PRIMARY KEY AUTOINCREMENT, repo TEXT NOT NULL, title_hash TEXT NOT NULL, dismissed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(repo, title_hash))",
    "ALTER TABLE patrol_dismissed ADD COLUMN title TEXT DEFAULT ''",
    "ALTER TABLE jobs ADD COLUMN crash_loop_count INTEGER DEFAULT 0",
    "ALTER TABLE jobs ADD COLUMN last_crash_at TEXT",
]


def open_db() -> sqlite3.Connection:
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    for migration in MIGRATIONS:
        try:
            conn.execute(migration)
            conn.commit()
        except sqlite3.OperationalError:
            pass
    # Create discussion index after columns are guaranteed to exist
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_jobs_discussion
        ON jobs(author_is_member, discussion_state, discussion_last_checked_at)
    """)
    conn.commit()
    return conn


def write_status(conn: sqlite3.Connection):
    """Write a machine-readable status file for external monitoring."""
    try:
        stats = conn.execute("""
            SELECT
                (SELECT COUNT(*) FROM jobs WHERE state='merged') as merged,
                (SELECT COUNT(*) FROM jobs
                 WHERE state='max_retry_exceeded'
                 AND stage NOT IN ('permanently_excluded', 'discuss_only_mode', 'repo_not_registered')
                ) as failed,
                (SELECT COUNT(*) FROM jobs WHERE state IN ('pending','fixing','remote_ci_failed','review_failed')
                 AND stage NOT IN ('discuss_only_mode', 'permanently_excluded', 'repo_not_registered')) as pending,
                (SELECT COUNT(*) FROM jobs WHERE state='running') as running,
                (SELECT COUNT(*) FROM jobs WHERE state IN ('rate_limit_paused','quota_exhausted')) as rate_limited,
                (SELECT COALESCE(SUM(token_input),0) FROM jobs) as total_token_input,
                (SELECT COALESCE(SUM(token_output),0) FROM jobs) as total_token_output,
                (SELECT COALESCE(AVG(token_input+token_output),0) FROM jobs WHERE state='merged' AND token_input>0) as avg_tokens_per_job,
                (SELECT COALESCE(AVG(retry_count),0) FROM jobs WHERE state='merged') as avg_retries,
                (SELECT COUNT(*) FROM jobs WHERE state='merged' AND DATE(finished_at)=DATE('now')) as merged_today
        """).fetchone()
        running_job = conn.execute("""
            SELECT repo, issue_number, stage, substr(title,1,60) as title
            FROM jobs WHERE state='running' LIMIT 1
        """).fetchone()
        rate_limit_resumes = conn.execute("""
            SELECT MIN(next_retry_at) FROM jobs WHERE state='rate_limit_paused'
        """).fetchone()[0]
        import time as _time
        recovers_in = None
        if rate_limit_resumes:
            try:
                from datetime import datetime as _dt
                resumes_dt = _dt.strptime(rate_limit_resumes, "%Y-%m-%d %H:%M:%S")
                recovers_in = max(0, int((resumes_dt - _dt.utcnow()).total_seconds()))
            except Exception:
                pass
        status = {
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "merged": stats["merged"],
            "failed": stats["failed"],
            "pending": stats["pending"],
            "rate_limited": stats["rate_limited"],
            "rate_limited_resumes_at": rate_limit_resumes,
            "rate_limited_recovers_in_seconds": recovers_in,
            "running": stats["running"],
            "total_tokens": stats["total_token_input"] + stats["total_token_output"],
            "avg_tokens_per_job": int(stats["avg_tokens_per_job"]),
            "avg_retries": round(stats["avg_retries"], 1),
            "merged_today": stats["merged_today"],
            "current_job": dict(running_job) if running_job else None,
        }
        max_tokens_job = conn.execute("""
            SELECT issue_number, token_input+token_output as tokens, substr(title,1,50) as title
            FROM jobs WHERE state='merged' AND token_input+token_output > 0
            ORDER BY token_input+token_output DESC LIMIT 1
        """).fetchone()
        status["max_tokens_single_job"] = {
            "issue_number": max_tokens_job["issue_number"],
            "tokens": max_tokens_job["tokens"],
            "title": max_tokens_job["title"],
        } if max_tokens_job else None
        retry_reasons = conn.execute("""
            SELECT
                CASE
                    WHEN stage LIKE '%ci%' OR stage LIKE '%fix%' THEN 'ci_failure'
                    WHEN stage LIKE '%review%' THEN 'review_failure'
                    WHEN stage LIKE '%timeout%' THEN 'timeout'
                    WHEN stage LIKE '%discuss%' OR stage LIKE '%excluded%' THEN 'infra_excluded'
                    WHEN retry_count > 0 AND ci_retry_count = 0 THEN 'implementation_retry'
                    WHEN ci_retry_count > 0 THEN 'test_failure'
                    ELSE stage
                END as reason,
                COUNT(*) as cnt
            FROM jobs
            WHERE retry_count > 0 OR ci_retry_count > 0
            GROUP BY reason
            ORDER BY cnt DESC
            LIMIT 6
        """).fetchall()
        status["retry_breakdown"] = {r["reason"]: r["cnt"] for r in retry_reasons}
        today_completed = conn.execute("""
            SELECT issue_number, substr(title,1,40) as title, token_input+token_output as tokens
            FROM jobs WHERE state='merged' AND DATE(finished_at)=DATE('now')
            ORDER BY finished_at DESC LIMIT 5
        """).fetchall()
        status["today_summary"] = {
            "merged": stats["merged_today"],
            "recent": [
                {"issue": r["issue_number"], "title": r["title"], "tokens": r["tokens"]}
                for r in today_completed
            ],
        }
        repo_stats = conn.execute("""
            SELECT repo,
                SUM(CASE WHEN state='merged' THEN 1 ELSE 0 END) as merged,
                SUM(CASE WHEN state='max_retry_exceeded'
                    AND stage NOT IN ('permanently_excluded','discuss_only_mode','repo_not_registered')
                    THEN 1 ELSE 0 END) as failed,
                ROUND(AVG(CASE WHEN state='merged' THEN retry_count ELSE NULL END), 1) as avg_retries
            FROM jobs
            WHERE repo NOT LIKE '%claude-bot-sandbox%'
            GROUP BY repo
            HAVING merged > 0 OR failed > 0
            ORDER BY merged DESC
        """).fetchall()
        status["repo_breakdown"] = {
            r["repo"].split("/")[-1]: {
                "merged": r["merged"],
                "failed": r["failed"] or 0,
                "avg_retries": r["avg_retries"] or 0,
            }
            for r in repo_stats
        }
        with open(STATUS_FILE, "w", encoding="utf-8") as f:
            json.dump(status, f, indent=2)
    except Exception as e:
        log.debug("Could not write status file: %s", e)


# ---------------------------------------------------------------------------
# Executable repos (shared by worker and scheduler)
# ---------------------------------------------------------------------------

REPOS_CONFIG_PATH = os.environ.get("REPOS_CONFIG_PATH", "/srv/claude-bot/repos.yml")

_executable_repos_cache: list[str] = []
_executable_repos_mtime: float = 0.0


def get_executable_repos() -> list[str]:
    """Return full-mode repos with bare_repo_path. Cached with mtime invalidation."""
    global _executable_repos_cache, _executable_repos_mtime
    try:
        mtime = Path(REPOS_CONFIG_PATH).stat().st_mtime
        if mtime == _executable_repos_mtime and _executable_repos_cache:
            return _executable_repos_cache
        with open(REPOS_CONFIG_PATH, encoding="utf-8") as f:
            cfg = yaml.safe_load(f)
        repos = [
            r["repo"] for r in cfg.get("repositories", [])
            if r.get("enabled", True)
            and r.get("mode", "full") == "full"
            and r.get("bare_repo_path")
        ]
        _executable_repos_cache = repos
        _executable_repos_mtime = mtime
        return repos
    except Exception:
        return _executable_repos_cache or []

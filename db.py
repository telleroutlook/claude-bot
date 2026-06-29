#!/usr/bin/env python3
"""
Database helpers — schema, migrations, open_db(), write_status().
Used by both scheduler.py and worker.py.
"""

import hashlib
import json
import logging
import os
import re
import sqlite3
import time
import yaml
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("db")

STATUS_FILE = os.environ.get("STATUS_FILE", "/srv/claude-bot/status.json")
DB_PATH = os.environ.get("DB_PATH", "/srv/claude-bot/db.sqlite3")

# Directory holding <NNN>_<name>.sql migration files (issue #8).
MIGRATIONS_DIR = os.environ.get(
    "MIGRATIONS_DIR", str(Path(__file__).resolve().parent / "migrations")
)
# Audit log for every migration run/skip (version, filename, checksum, duration).
MIGRATION_LOG_FILE = os.environ.get(
    "MIGRATION_LOG_FILE", "/srv/claude-bot/watchdog/migration.log"
)

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

SCHEMA = """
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

# Legacy ad-hoc migrations (superseded by the file-based framework in
# migrations/, kept only so the names above remain importable). open_db() no
# longer executes this list — run_migrations() is the single source of truth.


# ---------------------------------------------------------------------------
# File-based migration framework (issue #8)
# ---------------------------------------------------------------------------

class MigrationError(Exception):
    """Raised when a migration cannot be applied safely (failed, or immutable)."""


# <version>_<name>.sql — version is a zero-padded integer, sorted numerically.
_MIGRATION_FILENAME_RE = re.compile(r"^(\d+)[-_].+\.sql$")


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return column in [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]


def _discover_migrations(migrations_dir) -> list[tuple[int, str, Path]]:
    """Return [(version, filename, path), ...] sorted by version ascending."""
    d = Path(migrations_dir)
    if not d.is_dir():
        return []
    found = []
    for p in sorted(d.iterdir()):
        if not p.is_file() or not p.name.endswith(".sql"):
            continue
        m = _MIGRATION_FILENAME_RE.match(p.name)
        if m:
            found.append((int(m.group(1)), p.name, p))
    found.sort(key=lambda t: t[0])
    return found


def _append_migration_log(line: str) -> None:
    """Best-effort append to the migration audit log (never raises)."""
    try:
        Path(MIGRATION_LOG_FILE).parent.mkdir(parents=True, exist_ok=True)
        with open(MIGRATION_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line.rstrip("\n") + "\n")
    except Exception as e:  # pragma: no cover - logging must never break startup
        log.debug("Could not write migration log: %s", e)


def _effect_already_present(conn: sqlite3.Connection, sql: str) -> bool:
    """Detect whether a non-idempotent migration's effect is already in the DB.

    Used to ADOPT a pre-framework legacy database: if every ``ALTER TABLE <t>
    ADD COLUMN <c>`` in the migration already has its column present, the
    migration is recorded as applied without re-running its (non-idempotent)
    SQL. Returns False for idempotent migrations (e.g. CREATE TABLE IF NOT
    EXISTS), which are always safe to run normally.
    """
    pairs = re.findall(
        r'ALTER\s+TABLE\s+"?(\w+)"?\s+ADD\s+COLUMN\s+"?(\w+)"?',
        sql, re.IGNORECASE,
    )
    if not pairs:
        return False
    return all(_column_exists(conn, tbl, col) for tbl, col in pairs)


# Transaction-control keywords that may appear inside a migration file. They are
# stripped before execution because run_migrations manages the wrapping
# transaction itself (see _split_sql_statements / run_migrations).
_TX_CONTROL_KEYWORDS = frozenset(
    {"BEGIN", "COMMIT", "ROLLBACK", "END", "START", "SAVEPOINT", "RELEASE"}
)


def _split_sql_statements(sql: str) -> list[str]:
    """Split a migration script into individual SQL statements.

    Strips ``--`` line comments, ``/* */`` block comments, and bare
    transaction-control statements (BEGIN/COMMIT/ROLLBACK/...). Statements are
    split on ``;`` while respecting single-quoted string literals, so a
    semicolon inside a string value never triggers a split.

    Transaction control is stripped because run_migrations wraps every pending
    migration in a single managed transaction: the migration's DDL and its
    schema_migrations row commit atomically, and a failure can be rolled back
    for real. Using Connection.executescript() instead would issue an implicit
    COMMIT before running the script — defeating rollback and letting a
    half-applied migration escape the surrounding transaction.
    """
    statements: list[str] = []
    buf: list[str] = []
    in_str = False
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if not in_str and ch == "-" and nxt == "-":
            end = sql.find("\n", i)
            i = n if end == -1 else end + 1
            continue
        if not in_str and ch == "/" and nxt == "*":
            end = sql.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        if ch == "'":
            in_str = not in_str
            buf.append(ch)
            i += 1
            continue
        if ch == ";" and not in_str:
            stmt = "".join(buf).strip()
            if stmt:
                first = stmt.split(None, 1)[0].upper()
                if first not in _TX_CONTROL_KEYWORDS:
                    statements.append(stmt)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    stmt = "".join(buf).strip()
    if stmt:
        first = stmt.split(None, 1)[0].upper()
        if first not in _TX_CONTROL_KEYWORDS:
            statements.append(stmt)
    return statements


def run_migrations(conn, migrations_dir=None) -> None:
    """Apply SQL migration files in order, recording SHA256 checksums.

    - Creates the ``schema_migrations`` bookkeeping table
      (version INTEGER PRIMARY KEY, applied_at TEXT, checksum TEXT).
    - Applies every migration whose version is greater than the highest
      recorded, in ascending version order. Each migration file is wrapped in
      its own BEGIN; ... COMMIT; transaction.
    - Records a SHA256 checksum of each applied file's contents.
    - Aborts with a clear error if an already-applied migration's checksum
      changed — migrations are immutable.
    - Idempotent: re-running against an up-to-date DB is a no-op.
    - A failed migration is rolled back (no partial state).
    - A pre-framework legacy DB (tables present, no recorded migrations) is
      adopted: migrations whose effects are already present are recorded
      without being re-applied.
    """
    if migrations_dir is None:
        migrations_dir = MIGRATIONS_DIR
    migrations_dir = Path(migrations_dir)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            checksum TEXT NOT NULL
        )
    """)
    conn.commit()

    applied = {
        int(row["version"]): row["checksum"]
        for row in conn.execute("SELECT version, checksum FROM schema_migrations")
    }

    files = _discover_migrations(migrations_dir)
    if not files:
        log.warning("run_migrations: no migration files found in %s", migrations_dir)
        return

    for version, filename, path in files:
        sql = path.read_text(encoding="utf-8")
        checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()

        # Already applied — verify the checksum is unchanged (immutable).
        if version in applied:
            if applied[version] != checksum:
                _append_migration_log(
                    f"{datetime.now(timezone.utc).isoformat()} "
                    f"version={version} file={filename} status=CORRUPTED "
                    f"recorded={applied[version]} actual={checksum}"
                )
                raise MigrationError(
                    f"Migration {filename} (version {version}) checksum changed "
                    f"after it was applied — migrations are immutable. Restore "
                    f"the original file or add a new migration instead."
                )
            _append_migration_log(
                f"{datetime.now(timezone.utc).isoformat()} "
                f"version={version} file={filename} checksum={checksum} "
                f"status=SKIPPED duration_ms=0"
            )
            continue

        # Legacy adoption: a pre-framework DB may already contain the columns
        # an ADD COLUMN migration would introduce. Record without re-running.
        if _effect_already_present(conn, sql):
            conn.execute(
                "INSERT INTO schema_migrations(version, checksum) VALUES (?, ?)",
                (version, checksum),
            )
            conn.commit()
            _append_migration_log(
                f"{datetime.now(timezone.utc).isoformat()} "
                f"version={version} file={filename} checksum={checksum} "
                f"status=ADOPTED duration_ms=0"
            )
            log.info("Migration %s adopted (effect already present)", filename)
            continue

        # Apply the migration inside our own managed transaction. The file's
        # own BEGIN/COMMIT were stripped by _split_sql_statements() so that we,
        # not the script, own the transaction. We open it explicitly and run
        # each statement with conn.execute(): Connection.executescript() issues
        # an implicit COMMIT before running, which would defeat conn.rollback()
        # below and let a half-applied migration escape the transaction. The
        # explicit BEGIN is also required because Python's sqlite3 module does
        # not auto-wrap DDL (CREATE/ALTER) in a transaction, so the migration's
        # DDL and the schema_migrations insert must share a transaction we open.
        started = time.monotonic()
        try:
            conn.execute("BEGIN")
            for stmt in _split_sql_statements(sql):
                conn.execute(stmt)
            conn.execute(
                "INSERT INTO schema_migrations(version, checksum) VALUES (?, ?)",
                (version, checksum),
            )
            conn.commit()
        except Exception as e:
            conn.rollback()
            duration_ms = int((time.monotonic() - started) * 1000)
            _append_migration_log(
                f"{datetime.now(timezone.utc).isoformat()} "
                f"version={version} file={filename} checksum={checksum} "
                f"status=FAILED duration_ms={duration_ms} error={e!r}"
            )
            log.error("Migration %s FAILED (rolled back): %s", filename, e)
            raise MigrationError(
                f"Migration {filename} (version {version}) failed and was "
                f"rolled back — no partial state: {e}"
            ) from e
        duration_ms = int((time.monotonic() - started) * 1000)
        _append_migration_log(
            f"{datetime.now(timezone.utc).isoformat()} "
            f"version={version} file={filename} checksum={checksum} "
            f"status=APPLIED duration_ms={duration_ms}"
        )
        log.info("Migration %s applied (v%d, %dms)", filename, version, duration_ms)


def open_db() -> sqlite3.Connection:
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    # Connection-level pragmas must run outside any transaction (before
    # run_migrations opens its first BEGIN).
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    # Schema is managed by the file-based migration framework (issue #8).
    # Every caller of open_db() (worker, scheduler, tests) thus runs the
    # migrations at startup.
    run_migrations(conn)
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

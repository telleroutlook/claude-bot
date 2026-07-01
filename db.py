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
import stat
import subprocess
import sys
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

  severity TEXT DEFAULT NULL,
  severity_reason TEXT DEFAULT '',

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
-- NOTE: seed values above must match model_registry.MODEL_CONFIGS.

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
    """Return [(version, filename, path), ...] sorted by version ascending.

    Raises MigrationError if two or more files share the same version number.
    """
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
    # Detect version collisions so they fail early with a clear message
    # rather than silently applying one and raising a checksum mismatch on the other.
    seen: dict[int, str] = {}
    for version, filename, _path in found:
        if version in seen:
            raise MigrationError(
                f"Migration version collision: version {version} is used by both "
                f"{seen[version]} and {filename}. Re-number one of them to a "
                f"unique version."
            )
        seen[version] = filename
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


def run_migrations(conn, migrations_dir=None, reconcile_checksums: bool = False) -> None:
    """Apply SQL migration files in order, recording SHA256 checksums.

    - Creates the ``schema_migrations`` bookkeeping table
      (version INTEGER PRIMARY KEY, applied_at TEXT, checksum TEXT).
    - Applies every migration whose version is greater than the highest
      recorded, in ascending version order. Each migration file is wrapped in
      its own BEGIN; ... COMMIT; transaction.
    - Records a SHA256 checksum of each applied file's contents.
    - Raises :class:`MigrationError` if an already-applied migration's
      checksum changed (immutable checksums).  Deploy tooling may pass
      ``reconcile_checksums=True`` to update stale recorded checksums for
      already-applied migrations after code has been deployed.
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
        # On mismatch, strict callers raise MigrationError because the file
        # may have been tampered with or accidentally modified. Deploy tooling
        # can explicitly opt in to reconciling stale recorded checksums.
        if version in applied:
            if applied[version] != checksum:
                if reconcile_checksums:
                    conn.execute(
                        "UPDATE schema_migrations SET checksum = ? WHERE version = ?",
                        (checksum, version),
                    )
                    conn.commit()
                    _append_migration_log(
                        f"{datetime.now(timezone.utc).isoformat()} "
                        f"version={version} file={filename} checksum={checksum} "
                        f"status=CHECKSUM_UPDATED previous={applied[version]} "
                        f"duration_ms=0"
                    )
                    applied[version] = checksum
                    log.warning(
                        "Migration %s checksum reconciled for already-applied v%d",
                        filename, version,
                    )
                    continue
                _append_migration_log(
                    f"{datetime.now(timezone.utc).isoformat()} "
                    f"version={version} file={filename} status=CHECKSUM_MISMATCH "
                    f"recorded={applied[version]} actual={checksum}"
                )
                raise MigrationError(
                    f"Migration {filename} (version {version}) checksum "
                    f"mismatch: recorded={applied[version][:16]}… "
                    f"actual={checksum[:16]}… — migration already applied but "
                    f"file on disk has changed.  If this is intentional, run "
                    f"sync_migration_checksums() after deployment."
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
            # BEGIN IMMEDIATE acquires a write lock straight away so that
            # concurrent processes (worker + scheduler) don't both read the
            # same pending set and race to INSERT the same version into
            # schema_migrations (PRIMARY KEY collision).  The second process
            # blocks here until the first commits, then re-checks below.
            conn.execute("BEGIN IMMEDIATE")
            # Re-check inside the locked transaction: another process may
            # have applied this migration while we were waiting for the
            # lock (version collision avoidance).
            already = conn.execute(
                "SELECT 1 FROM schema_migrations WHERE version = ?",
                (version,),
            ).fetchone()
            if already is not None:
                conn.execute("ROLLBACK")
                _append_migration_log(
                    f"{datetime.now(timezone.utc).isoformat()} "
                    f"version={version} file={filename} checksum={checksum} "
                    f"status=SKIPPED_CONCURRENT duration_ms=0"
                )
                log.debug(
                    "Migration %s (v%d) already applied by another process, skipping",
                    filename, version,
                )
                continue
            for stmt in _split_sql_statements(sql):
                try:
                    conn.execute(stmt)
                except sqlite3.OperationalError as e:
                    if "duplicate column name" in str(e):
                        log.debug(
                            "Migration %s: column already exists, skipping: %s",
                            filename, e,
                        )
                        continue
                    raise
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


def compute_autonomy(conn: sqlite3.Connection) -> dict:
    """Compute the autonomy score (issue #98).

    Per docs/philosophy.md the system's true metric is *how rarely a human
    must intervene* — not how many issues it resolves. This function
    quantifies that principle by classifying every terminal job outcome as
    either an autonomous success or a human intervention:

      * autonomous_success — reached ``merged`` (implemented, tested, reviewed
        and merged with no human in the loop); or
      * human_intervention — the bot could not finish on its own:
          - ``max_retry_exceeded`` (gave up after retries — a human must
            debug), or
          - ``discuss_only_mode`` (blocked waiting for a human discussion).

    Outcomes that are the bot's OWN judgment calls — ``permanently_excluded``
    and ``repo_not_registered`` — are neither a success nor an intervention,
    so they are excluded from the denominator: counting them would penalise
    the bot for making exactly the autonomous decisions we want.

    Returns a dict with the 0-100 ``score`` (``None`` when there are no
    outcomes yet) plus its components, for all-time and for today. The same
    classification logic is used as ``write_status``'s ``failed`` counter so
    the two stay consistent.
    """
    EXCLUDED_STAGES = (
        "'permanently_excluded', 'discuss_only_mode', 'repo_not_registered'"
    )
    row = conn.execute(f"""
        SELECT
            (SELECT COUNT(*) FROM jobs WHERE state='merged') AS merged,
            (SELECT COUNT(*) FROM jobs
             WHERE state='max_retry_exceeded'
               AND stage NOT IN ({EXCLUDED_STAGES})
            ) AS gave_up,
            (SELECT COUNT(*) FROM jobs WHERE stage='discuss_only_mode') AS discuss,
            (SELECT COUNT(*) FROM jobs
             WHERE state='merged' AND DATE(finished_at)=DATE('now')
            ) AS merged_today,
            (SELECT COUNT(*) FROM jobs
             WHERE state='max_retry_exceeded'
               AND stage NOT IN ({EXCLUDED_STAGES})
               AND DATE(updated_at)=DATE('now')
            ) AS gave_up_today,
            (SELECT COUNT(*) FROM jobs
             WHERE stage='discuss_only_mode'
               AND DATE(updated_at)=DATE('now')
            ) AS discuss_today
    """).fetchone()

    def _score(merged: int, gave_up: int, discuss: int):
        interventions = gave_up + discuss
        outcomes = merged + interventions
        if outcomes == 0:
            return None, interventions
        return round(merged * 100.0 / outcomes, 1), interventions

    score, interventions = _score(row["merged"], row["gave_up"], row["discuss"])
    score_today, interventions_today = _score(
        row["merged_today"], row["gave_up_today"], row["discuss_today"]
    )

    # Secondary signal: self-fix issues the bot filed AND resolved on its own
    # (watchdog self-fix loop, issue #7) — pure autonomous recovery. Guarded
    # so a legacy/minimal DB without the table still yields a score.
    try:
        self_fixes_resolved = conn.execute(
            "SELECT COUNT(*) FROM watchdog_self_fix_issues WHERE resolved_at IS NOT NULL"
        ).fetchone()[0]
    except sqlite3.OperationalError:
        self_fixes_resolved = 0

    return {
        "score": score,
        "score_today": score_today,
        "autonomous_successes": row["merged"],
        "human_interventions": interventions,
        "human_interventions_today": interventions_today,
        "intervention_breakdown": {
            "gave_up_after_retries": row["gave_up"],
            "discuss_only_mode": row["discuss"],
        },
        "self_fixes_resolved": self_fixes_resolved,
        "definition": (
            "share of resolved issues completed end-to-end with no human "
            "intervention = merged / (merged + gave_up + discuss_only_mode)"
        ),
    }


def compute_severity_breakdown(conn: sqlite3.Connection) -> dict:
    """Compute severity distribution across all jobs (issue #96).

    Returns a dict with the count per severity level, the weighted average
    severity score, and the same breakdowns for today. Severity is an
    orthogonal dimension to priority: priority is scheduling order, severity
    is inherent impact.

    Severity levels and numeric weights:
        critical = 5, high = 4, medium = 3, low = 2, trivial = 1
    """
    VALID_SEVERITIES = ("critical", "high", "medium", "low", "trivial")
    WEIGHTS = {"critical": 5, "high": 4, "medium": 3, "low": 2, "trivial": 1}

    rows = conn.execute("""
        SELECT severity, COUNT(*) as cnt,
               SUM(CASE WHEN DATE(created_at)=DATE('now') THEN 1 ELSE 0 END) as cnt_today
        FROM jobs
        WHERE severity IS NOT NULL
        GROUP BY severity
    """).fetchall()

    breakdown = {s: 0 for s in VALID_SEVERITIES}
    breakdown_today = {s: 0 for s in VALID_SEVERITIES}
    total_weighted = 0
    total_count = 0
    total_weighted_today = 0
    total_count_today = 0

    for r in rows:
        sev = r["severity"]
        if sev in breakdown:
            cnt = r["cnt"]
            cnt_today = r["cnt_today"]
            breakdown[sev] = cnt
            breakdown_today[sev] = cnt_today
            total_weighted += WEIGHTS[sev] * cnt
            total_count += cnt
            total_weighted_today += WEIGHTS[sev] * cnt_today
            total_count_today += cnt_today

    avg_score = round(total_weighted / total_count, 2) if total_count > 0 else None
    avg_score_today = round(total_weighted_today / total_count_today, 2) if total_count_today > 0 else None

    return {
        "breakdown": breakdown,
        "breakdown_today": breakdown_today,
        "avg_score": avg_score,
        "avg_score_today": avg_score_today,
        "total_assessed": total_count,
        "total_assessed_today": total_count_today,
        "levels": {s: w for s, w in WEIGHTS.items()},
        "definition": (
            "severity is orthogonal to priority: priority = scheduling order, "
            "severity = inherent impact (critical=5, high=4, medium=3, low=2, trivial=1)"
        ),
    }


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
        # Review parse failure counter (issue #34)
        review_parse_failures = conn.execute("""
            SELECT COUNT(*) FROM watchdog_error_events
            WHERE category='review_parse_failure'
              AND DATE(created_at)=DATE('now')
        """).fetchone()[0]
        status["review_parse_failures"] = review_parse_failures
        # Daily hard token usage (issue #36)
        daily_hard_tokens = conn.execute("""
            SELECT COALESCE(SUM(token_input + token_output), 0) FROM jobs
            WHERE model_tier = 'hard'
              AND DATE(started_at) = DATE('now')
              AND state NOT IN ('pending','rate_limit_paused','quota_exhausted','provider_blocked')
        """).fetchone()[0]
        status["daily_hard_tokens_used"] = daily_hard_tokens
        # Autonomy score dashboard (issue #98)
        status["autonomy"] = compute_autonomy(conn)
        # Repair history dashboard (issue #95)
        try:
            repair_rows = conn.execute("""
                SELECT repair_type, COUNT(*) as cnt,
                       MAX(created_at) as last_at
                FROM repair_history
                WHERE created_at > datetime('now', '-24 hours')
                GROUP BY repair_type
            """).fetchall()
            repair_summary = {}
            for r in repair_rows:
                repair_summary[r["repair_type"]] = {
                    "count_24h": r["cnt"],
                    "last_at": r["last_at"],
                }
            repair_total = conn.execute(
                "SELECT COUNT(*) FROM repair_history"
            ).fetchone()[0]
            status["repair_history"] = {
                "total": repair_total,
                "last_24h_by_type": repair_summary,
            }
        except sqlite3.OperationalError:
            pass
        with open(STATUS_FILE, "w", encoding="utf-8") as f:
            json.dump(status, f, indent=2)
        # Fire Feishu alert if review parse failures exceed threshold (issue #34)
        REVIEW_PARSE_ALERT_THRESHOLD = int(os.environ.get("REVIEW_PARSE_ALERT_THRESHOLD", "3"))
        if review_parse_failures > REVIEW_PARSE_ALERT_THRESHOLD:
            try:
                from notify import notify
                notify(
                    f"⚠️ Review parse failures today: **{review_parse_failures}**\n"
                    f"超过告警阈值 {REVIEW_PARSE_ALERT_THRESHOLD}，请检查 reviewer API 是否异常。",
                    feishu_title="⚠️ Review Parse Failure Alert",
                    feishu_color="red",
                )
            except Exception:
                pass
    except Exception as e:
        log.debug("Could not write status file: %s", e)


# ---------------------------------------------------------------------------
# Maintenance windows (issue #123)
# ---------------------------------------------------------------------------

MAINTENANCE_FLAG_PATH = os.environ.get(
    "MAINTENANCE_FLAG", "/srv/claude-bot/watchdog/maintenance.active"
)


def is_maintenance_active() -> bool:
    """Fast check for maintenance mode via the flag file.

    Used by scheduler_loop, claim_job, and patrol to skip work during
    maintenance windows without hitting the database.
    """
    return Path(MAINTENANCE_FLAG_PATH).exists()


def get_maintenance_info() -> dict:
    """Return maintenance window info dict (may be empty when inactive)."""
    flag = Path(MAINTENANCE_FLAG_PATH)
    if not flag.exists():
        return {}
    try:
        import json as _json
        return _json.loads(flag.read_text(encoding="utf-8"))
    except Exception:
        return {"reason": "unknown"}


def get_maintenance_history(conn: sqlite3.Connection, limit: int = 10) -> list[dict]:
    """Return recent maintenance windows from the DB (most recent first)."""
    try:
        rows = conn.execute(
            "SELECT * FROM maintenance_windows ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        return []


# ---------------------------------------------------------------------------
# Repair history (issue #95)
# ---------------------------------------------------------------------------

def record_repair(conn: sqlite3.Connection, *, job_id: int | None = None,
                 repo: str | None = None, issue_number: int | None = None,
                 repair_type: str, detail: str = "") -> None:
    """Insert a row into the repair_history table. Never raises."""
    try:
        conn.execute(
            "INSERT INTO repair_history (job_id, repo, issue_number, repair_type, detail) "
            "VALUES (?,?,?,?,?)",
            (job_id, repo, issue_number, repair_type, detail[:500]),
        )
        conn.commit()
    except Exception as e:
        log.debug("record_repair failed: %s", e)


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


# ---------------------------------------------------------------------------
# Startup preflight / long-term invariants (issue #12)
# ---------------------------------------------------------------------------
#
# preflight() is a PURE check: it never mutates the database or the filesystem
# (it opens a throwaway read connection only to read schema_migrations). It is
# safe to run from CI, self-update.sh, or any service at startup. Every result
# — pass or fail — is appended to PREFLIGHT_LOG_FILE with a timestamp.
#
# assert_preflight_ok() wraps it for service entry points: on any violation it
# logs every violation, best-effort files a `self-fix` GitHub issue, and exits 1
# so systemd marks the unit failed — instead of the old behaviour of crashing
# mid-job with an opaque traceback that needed manual SSH to diagnose.
#
# All paths/thresholds are env-overridable so the unit tests can build a fully
# healthy (or deliberately broken) environment in a temp directory.

PREFLIGHT_LOG_FILE = os.environ.get(
    "PREFLIGHT_LOG_FILE", "/srv/claude-bot/watchdog/preflight.log"
)
PREFLIGHT_REPOS_DIR = os.environ.get("PREFLIGHT_REPOS_DIR", "/srv/claude-bot/repos")
PREFLIGHT_WORKTREES_DIR = os.environ.get(
    "PREFLIGHT_WORKTREES_DIR", "/srv/claude-bot/worktrees"
)
PREFLIGHT_LOGS_DIR = os.environ.get("PREFLIGHT_LOGS_DIR", "/srv/claude-bot/logs")
PREFLIGHT_WATCHDOG_DIR = os.environ.get(
    "PREFLIGHT_WATCHDOG_DIR",
    os.environ.get("WATCHDOG_STATE_DIR", "/srv/claude-bot/watchdog"),
)
PREFLIGHT_ENV_FILE = os.environ.get(
    "PREFLIGHT_ENV_FILE", "/etc/claude-bot/claude-bot.env"
)
PREFLIGHT_SELF_FIX_REPO = os.environ.get(
    "SELF_FIX_REPO", "telleroutlook/claude-bot"
)
PREFLIGHT_SELF_FIX_LABEL = os.environ.get("SELF_FIX_LABEL", "self-fix")
# Rate-limit self-fix issue filing so a restart loop on a broken env cannot
# spam GitHub: at most one filed issue per window.
PREFLIGHT_ISSUE_STATE_FILE = os.environ.get(
    "PREFLIGHT_ISSUE_STATE_FILE",
    str(Path(PREFLIGHT_WATCHDOG_DIR) / "preflight-issue.state"),
)
PREFLIGHT_ISSUE_COOLDOWN_SEC = int(
    os.environ.get("PREFLIGHT_ISSUE_COOLDOWN_SEC", "3600")
)


class PreflightResult:
    """Outcome of db.preflight(): a list of named checks, each with violations.

    ``checks`` is a list of dicts: ``{name, ok, violations: [str], note?}``.
    """

    def __init__(self, checks: list):
        self.checks = checks

    @property
    def ok(self) -> bool:
        return all(c["ok"] for c in self.checks)

    @property
    def violations(self) -> list:
        return [v for c in self.checks for v in c["violations"]]

    def summary(self) -> str:
        lines = ["PREFLIGHT %s" % ("OK" if self.ok else "FAIL")]
        for c in self.checks:
            tag = "OK" if c["ok"] else "FAIL"
            extra = " (%s)" % c["note"] if c.get("note") else ""
            lines.append("  [%s] %s%s" % (tag, c["name"], extra))
            for v in c["violations"]:
                lines.append("      - " + v)
        return "\n".join(lines)


def _uid_label(uid: int) -> str:
    try:
        import pwd
        return pwd.getpwuid(uid).pw_name or str(uid)
    except Exception:
        return str(uid)


def _default_cmd_runner(argv):
    """Default capability runner: run argv, return (rc, stdout, stderr). Never raises."""
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        return r.returncode, r.stdout or "", r.stderr or ""
    except FileNotFoundError:
        return 127, "", argv[0] + ": command not found"
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except Exception as e:
        return 1, "", repr(e)


def _check_fs_writable_owned(path: str, label: str, require_owner: bool = True) -> list:
    out = []
    try:
        st = Path(path).stat()
    except OSError:
        out.append("%s: %s does not exist" % (label, path))
        return out
    if not os.access(path, os.W_OK):
        out.append(
            "%s: %s is not writable by %s (uid=%s, mode=%s)"
            % (label, path, _uid_label(os.getuid()), os.getuid(),
               stat.filemode(st.st_mode))
        )
    if require_owner and st.st_uid != os.getuid():
        out.append(
            "%s: %s is owned by %s (uid=%s), expected %s (uid=%s)"
            % (label, path, _uid_label(st.st_uid), st.st_uid,
               _uid_label(os.getuid()), os.getuid())
        )
    return out


def _check_fs_readable(path: str, label: str) -> list:
    out = []
    if not Path(path).exists():
        out.append("%s: %s does not exist" % (label, path))
        return out
    if not os.access(path, os.R_OK):
        out.append(
            "%s: %s is not readable by %s (uid=%s)"
            % (label, path, _uid_label(os.getuid()), os.getuid())
        )
    return out


def _check_file_permissions(db_path, repos_dir, worktrees_dir, logs_dir,
                            watchdog_dir, env_file) -> list:
    """1. claudebot owns & can write db / repos/*.git/objects / worktrees/* /
    logs / watchdog; can read (read-only) the env file."""
    out: list = []
    # DB: if present must be writable+owned; if absent, parent must be writable
    # (a fresh install creates the DB via open_db()).
    if Path(db_path).exists():
        out += _check_fs_writable_owned(db_path, "db")
    else:
        out += _check_fs_writable_owned(str(Path(db_path).parent), "db(parent)")
    # repos/*.git/objects
    rd = Path(repos_dir)
    if rd.is_dir():
        for gr in sorted(p for p in rd.iterdir() if p.is_dir() and p.name.endswith(".git")):
            objs = gr / "objects"
            if objs.exists():
                out += _check_fs_writable_owned(str(objs), "repo.objects(%s)" % gr.name)
            else:
                out.append("repo.objects(%s): %s is missing an objects/ dir" % (gr.name, gr))
    elif rd.exists():
        out.append("repos: %s is not a directory" % repos_dir)
    # else: repos dir absent on a fresh box — not fatal, skip.
    # worktrees dir + immediate children
    if Path(worktrees_dir).exists():
        out += _check_fs_writable_owned(worktrees_dir, "worktrees")
        for child in sorted(Path(worktrees_dir).iterdir()):
            if child.is_dir():
                out += _check_fs_writable_owned(str(child), "worktree(%s)" % child.name)
    # logs / watchdog
    out += _check_fs_writable_owned(logs_dir, "logs")
    out += _check_fs_writable_owned(watchdog_dir, "watchdog")
    # env file: must be readable (read-only expectation)
    out += _check_fs_readable(env_file, "env")
    return out


def _check_capabilities(runner) -> list:
    """2. sudoers entry present, gh auth ok, git available."""
    out: list = []
    # sudoers: `sudo -n systemctl is-active claude-scheduler` must work without a
    # password. systemctl is-active exits non-zero for an inactive unit (rc==3),
    # which is NOT a sudoers problem — only a password/permission denial is.
    rc, stdout, stderr = runner(
        ["sudo", "-n", "systemctl", "is-active", "claude-scheduler"]
    )
    comb = ((stdout or "") + "\n" + (stderr or "")).lower()
    if rc == 0:
        pass  # service active AND sudoers configured
    elif "password" in comb or "not allowed" in comb or "a password is required" in comb:
        out.append(
            "sudoers: `sudo -n systemctl is-active claude-scheduler` needs a "
            "password or is not permitted — sudoers entry missing: %s"
            % (stderr or "").strip()
        )
    elif rc == 127:
        out.append(
            "sudoers: sudo/systemctl not available: %s" % (stderr or "").strip()
        )
    # else: rc != 0 but sudo ran without a password prompt (e.g. service
    # inactive) → sudoers IS configured, which is what this check verifies.
    # gh auth status
    rc, stdout, stderr = runner(["gh", "auth", "status"])
    if rc != 0:
        out.append("gh: `gh auth status` failed (rc=%s): %s"
                   % (rc, (stderr or stdout or "").strip()))
    # git --version
    rc, stdout, stderr = runner(["git", "--version"])
    if rc != 0:
        out.append("git: `git --version` failed (rc=%s): %s" % (rc, (stderr or "").strip()))
    return out


def _check_config(repos_config_path, require_paths_exist: bool) -> list:
    """3. repos.yml parses; every enabled repo has a 'repo' key and every
    enabled+full repo has an existing bare_repo_path."""
    out: list = []
    p = Path(repos_config_path)
    if not p.exists():
        out.append("config: %s does not exist" % repos_config_path)
        return out
    try:
        cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    except Exception as e:
        out.append("config: %s failed to parse: %s" % (repos_config_path, e))
        return out
    if not isinstance(cfg, dict):
        out.append("config: %s top-level is not a mapping" % repos_config_path)
        return out
    repos = cfg.get("repositories")
    if not isinstance(repos, list):
        out.append("config: %s has no 'repositories' list" % repos_config_path)
        return out
    for r in repos:
        if not isinstance(r, dict):
            continue
        if not r.get("enabled", True):
            continue
        # Every enabled repo (any mode) must have a 'repo' field —
        # scheduler/patrol access repo_cfg["repo"] for all enabled entries.
        if not r.get("repo"):
            rid = r.get("id") or "?"
            out.append(
                "config: enabled repo '%s' has no 'repo' field"
                % rid
            )
        # Mode-specific checks only for full-mode repos.
        if r.get("mode", "full") != "full":
            continue
        rid = r.get("id") or r.get("repo") or "?"
        brp = r.get("bare_repo_path")
        if not brp:
            out.append("config: full-mode repo '%s' has no bare_repo_path" % rid)
            continue
        if require_paths_exist and not Path(brp).is_dir():
            out.append(
                "config: full-mode repo '%s' bare_repo_path '%s' does not exist"
                % (rid, brp)
            )
    return out


def _check_db_schema(conn, migrations_dir) -> list:
    """4. schema_migrations.version matches the max migration version on disk."""
    out: list = []
    files = _discover_migrations(migrations_dir)
    disk_max = max((v for v, _n, _p in files), default=None)
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        if not exists:
            out.append(
                "db_schema: schema_migrations table missing — DB not initialised "
                "by run_migrations()"
            )
            return out
        row = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
        db_max = row[0] if row is not None else None
    except sqlite3.Error as e:
        out.append("db_schema: cannot read schema_migrations: %s" % e)
        return out
    if db_max is None:
        out.append("db_schema: schema_migrations has no rows — migrations not applied")
        return out
    if disk_max is None:
        out.append("db_schema: no migration files found on disk in %s" % migrations_dir)
        return out
    if int(db_max) != int(disk_max):
        out.append(
            "db_schema: schema_migrations.version=%s != max migration on disk=%s"
            % (db_max, disk_max)
        )
    return out


def _append_preflight_log(result: PreflightResult, log_file: str) -> None:
    """Every preflight result (pass + fail) → log_file with a timestamp."""
    try:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        status = "PASS" if result.ok else "FAIL"
        lines = ["%s preflight=%s" % (ts, status)]
        for c in result.checks:
            tag = "OK" if c["ok"] else "FAIL"
            extra = " (%s)" % c["note"] if c.get("note") else ""
            lines.append("  %s: %s%s" % (c["name"], tag, extra))
            for v in c["violations"]:
                lines.append("    - " + v)
        with open(log_file, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception as e:  # logging must never break startup
        log.debug("Could not write preflight log: %s", e)


def preflight(conn=None, *, config_only: bool = False, db_path=None,
              repos_config_path=None, migrations_dir=None, env_file=None,
              repos_dir=None, worktrees_dir=None, logs_dir=None,
              watchdog_dir=None, runner=None, log_file=None) -> PreflightResult:
    """Run all startup invariant checks. Pure: mutates nothing.

    Pass ``config_only=True`` (or set ``PREFLIGHT_CONFIG_ONLY=1`` for the CLI)
    to skip the host-specific checks (file permissions, capabilities, DB
    schema) and only validate that ``repos.yml`` parses — suitable for CI,
    where /srv/claude-bot and sudo/gh do not exist.
    """
    db_path = db_path or DB_PATH
    repos_config_path = repos_config_path or REPOS_CONFIG_PATH
    migrations_dir = migrations_dir or MIGRATIONS_DIR
    env_file = env_file or PREFLIGHT_ENV_FILE
    repos_dir = repos_dir or PREFLIGHT_REPOS_DIR
    worktrees_dir = worktrees_dir or PREFLIGHT_WORKTREES_DIR
    logs_dir = logs_dir or PREFLIGHT_LOGS_DIR
    watchdog_dir = watchdog_dir or PREFLIGHT_WATCHDOG_DIR
    runner = runner or _default_cmd_runner
    log_file = log_file or PREFLIGHT_LOG_FILE

    checks: list = []

    if not config_only:
        v = _check_file_permissions(
            db_path, repos_dir, worktrees_dir, logs_dir, watchdog_dir, env_file
        )
        checks.append({"name": "file_permissions", "ok": not v, "violations": v})

        v = _check_capabilities(runner)
        checks.append({"name": "capabilities", "ok": not v, "violations": v})

    v = _check_config(repos_config_path, require_paths_exist=not config_only)
    checks.append({"name": "config", "ok": not v, "violations": v})

    if not config_only:
        schema_violations = None
        if conn is not None:
            schema_violations = _check_db_schema(conn, migrations_dir)
        elif Path(db_path).exists():
            try:
                c = sqlite3.connect(db_path, timeout=5)
                c.row_factory = sqlite3.Row
                try:
                    schema_violations = _check_db_schema(c, migrations_dir)
                finally:
                    c.close()
            except sqlite3.Error as e:
                schema_violations = ["db_schema: cannot open DB: %s" % e]
        else:
            # DB file absent: on a fresh install open_db() will create+migrate
            # it. Not a violation — record as an informational note.
            checks.append({
                "name": "db_schema", "ok": True, "violations": [],
                "note": "db file absent — will be created by open_db()",
            })
        if schema_violations is not None:
            checks.append({
                "name": "db_schema", "ok": not schema_violations,
                "violations": schema_violations,
            })

    result = PreflightResult(checks)
    _append_preflight_log(result, log_file)
    return result


# ---------------------------------------------------------------------------
# Self-fix issue filing (best-effort, rate-limited, never raises)
# ---------------------------------------------------------------------------

def _default_gh_runner(argv, token=None):
    env = os.environ.copy()
    if token:
        env["GH_TOKEN"] = token
    try:
        r = subprocess.run(["gh"] + list(argv), capture_output=True,
                           text=True, timeout=60, env=env)
        return r.returncode, r.stdout or "", r.stderr or ""
    except Exception as e:
        return 1, "", repr(e)


_PREFLIGHT_ISSUE_MARKER = "preflight-invariant:v1"


def build_preflight_issue_body(result: PreflightResult) -> str:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    lines = [
        "# Auto-filed by preflight self-check (db.preflight)",
        "",
        "<!-- %s -->" % _PREFLIGHT_ISSUE_MARKER,
        "",
        "**Detected:** %s" % ts,
        "",
        "The bot's startup invariant checks failed, so the worker / scheduler /",
        "patrol refused to start (`exit 1`). Each violation below would previously",
        "have required manual SSH to diagnose (wrong perms, missing sudo, stale",
        "worktrees, etc.).",
        "",
        "## Violations",
        "",
    ]
    for v in result.violations:
        lines.append("- %s" % v)
    lines += [
        "",
        "## Acceptance",
        "",
        "`bash bin/preflight.sh` exits 0 after the fix.",
    ]
    return "\n".join(lines)


def _preflight_recently_filed(state_file: str, cooldown_sec: int) -> bool:
    try:
        if not Path(state_file).exists():
            return False
        last = float(Path(state_file).read_text(encoding="utf-8").strip() or "0")
        return (time.time() - last) < cooldown_sec
    except Exception:
        return False


def _preflight_mark_filed(state_file: str) -> None:
    try:
        Path(state_file).parent.mkdir(parents=True, exist_ok=True)
        Path(state_file).write_text(str(int(time.time())), encoding="utf-8")
    except Exception as e:
        log.debug("Could not write preflight issue state: %s", e)


def file_preflight_issue(result: PreflightResult, *, repo=None, label=None,
                         token=None, gh_runner=None, state_file=None,
                         cooldown=None, component="service"):
    """Best-effort file a `self-fix` issue for the violations. Never raises.

    Rate-limited via ``state_file`` (one issue per ``cooldown`` seconds) so a
    restart loop on a broken environment cannot spam GitHub. Returns the issue
    URL on a fresh file, else None.
    """
    if result.ok:
        return None
    repo = repo or PREFLIGHT_SELF_FIX_REPO
    label = label or PREFLIGHT_SELF_FIX_LABEL
    token = token or os.environ.get("GH_TOKEN", "")
    gh_runner = gh_runner or _default_gh_runner
    state_file = state_file or PREFLIGHT_ISSUE_STATE_FILE
    cooldown = cooldown if cooldown is not None else PREFLIGHT_ISSUE_COOLDOWN_SEC
    if _preflight_recently_filed(state_file, cooldown):
        log.info("preflight: self-fix issue filed recently — skipping (cooldown %ss)", cooldown)
        return None
    title = "[self-fix] preflight: %s startup invariants violated" % component
    body = build_preflight_issue_body(result)
    # Ensure the label exists (ignore failure — create_issue will still work).
    gh_runner(["label", "create", label, "--repo", repo,
               "--description", "Auto-filed by preflight self-check",
               "--color", "d93f0b", "--force"], token)
    rc, out, err = gh_runner(
        ["issue", "create", "--repo", repo, "--title", title,
         "--body", body, "--label", label], token
    )
    if rc == 0 and out:
        _preflight_mark_filed(state_file)
        return out.strip()
    log.warning("preflight: could not file self-fix issue (rc=%s): %s",
                rc, (err or out or "").strip())
    return None


def assert_preflight_ok(component: str = "service", **kwargs) -> PreflightResult:
    """Run preflight; on any violation log all, file a self-fix issue, exit 1.

    For service entry points (worker / scheduler / patrol). Returns the result
    when ok so callers may log it.
    """
    result = preflight(**kwargs)
    if not result.ok:
        for v in result.violations:
            log.error("[preflight:%s] FAIL: %s", component, v)
        try:
            file_preflight_issue(result, component=component)
        except Exception as e:
            log.warning("[preflight:%s] could not file self-fix issue: %s",
                        component, e)
        sys.exit(1)
    return result


def preflight_cli(argv=None) -> int:
    """CLI entry for ``bin/preflight.sh`` / ``python3 db.py``. Returns 0/1."""
    args = list(argv if argv is not None else sys.argv[1:])
    config_only = os.environ.get("PREFLIGHT_CONFIG_ONLY", "").lower() in (
        "1", "true", "yes",
    )
    if "--config-only" in args:
        config_only = True
    result = preflight(config_only=config_only)
    print(result.summary())
    if not result.ok:
        try:
            file_preflight_issue(result, component="preflight.sh")
        except Exception as e:
            log.warning("preflight: could not file self-fix issue: %s", e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(preflight_cli())

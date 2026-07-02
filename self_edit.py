#!/usr/bin/env python3
"""
Self-edit safety guard (issue #6).

When a job targets the bot's own repository (``telleroutlook/claude-bot``), the
worker is editing the code that is currently running it. A mid-job service
restart (systemd auto-restart, watchdog recovery, or a self-update deploy)
would swap the code under the worker's feet and cause undefined behavior.

This module owns the cross-process "self-edit lock" that prevents that:

  * ``engage()``    — called by worker.py before it invokes Claude for a
                      self-edit job. Records an *active* lock in the DB and
                      sets ``SELF_EDIT_MODE=1`` in the process environment so
                      the Claude subprocess inherits it.
  * ``release()``   — called when the job finishes (success or failure).
                      Marks the lock released and logs the files actually
                      changed.
  * ``is_any_active()`` / ``active_count()`` — cheap queries used by the worker
                      and (via the same DB) by the bash watchdog / self-update
                      scripts to decide whether to suppress restarts/deploys.
  * ``force_release_stale()`` — safety net invoked by the watchdog: if a lock
                      has been held longer than ``SELF_EDIT_STALE_MINUTES``
                      (default 30, per acceptance criteria), force-release it so
                      a crashed worker cannot pin the bot in self-edit mode
                      forever.

Audit trail: every engage / release / force-release appends one JSON line to
``/srv/claude-bot/watchdog/self-edit.log``.
"""

import json
import logging
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("self_edit")

# ---------------------------------------------------------------------------
# Configuration (overridable via environment for testing / non-standard deploys)
# ---------------------------------------------------------------------------

SELF_EDIT_REPO = os.environ.get("SELF_EDIT_REPO", "telleroutlook/claude-bot")

SELF_EDIT_STATE_DIR = os.environ.get(
    "SELF_EDIT_STATE_DIR", "/srv/claude-bot/watchdog"
)
SELF_EDIT_LOG = os.environ.get(
    "SELF_EDIT_LOG", os.path.join(SELF_EDIT_STATE_DIR, "self-edit.log")
)

# A stale lock auto-releases after this many minutes (acceptance criteria: 30).
SELF_EDIT_STALE_MINUTES = int(os.environ.get("SELF_EDIT_STALE_MINUTES", "30"))

# After this many consecutive self-edit failures (released_failed) for one
# (repo, issue_number), the worker marks the issue ``blocked`` and asks for a
# human review (issue #172). Without this cap a self-edit job that fails via
# the release path loops forever because ``retry_count`` is the only failure
# counter and it was never incremented on this path.
SELF_EDIT_RETRY_CAP = int(os.environ.get("SELF_EDIT_RETRY_CAP", "3"))

# Files in claude-bot whose mutation by a running job could affect the live
# worker. Used only as a descriptive hint when no specific files can be parsed
# from the issue body.
CRITICAL_FILES = (
    "worker.py", "scheduler.py", "patrol.py", "git_ops.py", "claude_ops.py",
    "provider.py", "db.py", "feishu_bot.py", "status_server.py",
    "webhook_server.py", "notify.py", "deploy.sh", "bin/watchdog.sh",
    "bin/self-update.sh", "bin/bash-guard.sh",
)

# Tokens that look like source filenames referenced in an issue body.
_FILE_TOKEN_RE = re.compile(
    r"`([^`]+\.(?:py|sh|yml|yaml|json|md|toml|cfg|conf))`"   # backtick-quoted
    r"|([\w./\-]+\.(?:py|sh|yml|yaml|json|md|toml))"         # bare paths
)

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

SELF_EDIT_LOCKS_SCHEMA = """
CREATE TABLE IF NOT EXISTS self_edit_locks (
  job_id INTEGER PRIMARY KEY,
  repo TEXT NOT NULL,
  issue_number INTEGER,
  expected_files TEXT DEFAULT '[]',
  retry_count_at_engage INTEGER,
  engaged_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  released_at TEXT,
  status TEXT NOT NULL DEFAULT 'active'
);
CREATE INDEX IF NOT EXISTS idx_self_edit_status ON self_edit_locks(status, engaged_at);
"""

def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the self_edit_locks table if it does not yet exist (idempotent).

    Runs the cheap ``CREATE TABLE IF NOT EXISTS`` on every call. Self-edit jobs
    are rare, so this is negligible overhead and avoids any per-connection
    caching pitfalls across separate DB files.

    Also back-fills the ``retry_count_at_engage`` column (added issue #172) on
    pre-existing databases that already have the table.
    """
    try:
        conn.executescript(SELF_EDIT_LOCKS_SCHEMA)
        cols = {row[1] for row in conn.execute(
            "PRAGMA table_info(self_edit_locks)"
        )}
        if "retry_count_at_engage" not in cols:
            conn.execute(
                "ALTER TABLE self_edit_locks "
                "ADD COLUMN retry_count_at_engage INTEGER"
            )
        conn.commit()
    except sqlite3.Error as e:
        log.debug("self_edit schema ensure skipped: %s", e)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def is_self_edit_repo(repo: str | None) -> bool:
    """True if ``repo`` is the bot's own repository (case-insensitive)."""
    return (repo or "").strip().lower() == SELF_EDIT_REPO.strip().lower()


def expected_files_from_issue(body: str, title: str = "") -> list[str]:
    """Best-effort extraction of filenames the issue expects to change.

    The issue body is untrusted input; we only pull out tokens that already
    look like source filenames purely for descriptive logging. We never act on
    them for control flow.
    """
    text = f"{title or ''}\n{body or ''}"
    found: list[str] = []
    seen: set[str] = set()
    for m in _FILE_TOKEN_RE.finditer(text):
        tok = (m.group(1) or m.group(2) or "").strip().strip("`")
        if not tok or tok in seen:
            continue
        seen.add(tok)
        found.append(tok)
        if len(found) >= 20:
            break
    return found


def changed_files_in_worktree(worktree_path: str | None, base_branch: str = "main") -> list[str]:
    """Best-effort list of files changed in ``worktree_path`` vs ``base_branch``.

    Returns an empty list if the worktree is gone or git is unavailable. Kept
    fully defensive — this runs in the worker's finally block.
    """
    if not worktree_path or not Path(worktree_path).exists():
        return []
    try:
        # Imported lazily so this module stays importable in isolation/tests.
        from git_ops import git
        out = git(["diff", "--name-only", f"{base_branch}...HEAD"],
                  cwd=worktree_path, check=False)
        return [line.strip() for line in (out or "").splitlines() if line.strip()]
    except Exception as e:
        log.debug("could not compute changed files for %s: %s", worktree_path, e)
        return []


def _log_event(event: str, **fields) -> None:
    """Append one JSON line to the self-edit audit log."""
    entry = {"ts": datetime.now(timezone.utc).isoformat(), "event": event}
    entry.update(fields)
    line = json.dumps(entry, ensure_ascii=False, sort_keys=True)
    try:
        Path(SELF_EDIT_STATE_DIR).mkdir(parents=True, exist_ok=True)
        with open(SELF_EDIT_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception as e:
        log.warning("could not append to self-edit log %s: %s", SELF_EDIT_LOG, e)
    log.info("self-edit %s: %s", event, line)


# ---------------------------------------------------------------------------
# Lock lifecycle
# ---------------------------------------------------------------------------

def _read_job_retry_count(conn: sqlite3.Connection, job_id: int) -> int | None:
    """Best-effort read of ``jobs.retry_count`` for ``job_id``.

    Returns ``None`` when the ``jobs`` table or the row is absent — e.g. in
    isolated unit tests that only create ``self_edit_locks``. Never raises.
    """
    try:
        row = conn.execute(
            "SELECT retry_count FROM jobs WHERE id=?", (job_id,)
        ).fetchone()
        return int(row[0]) if row else None
    except sqlite3.Error:
        return None


def engage(conn: sqlite3.Connection, job_id: int, repo: str,
           issue_number: int, expected_files: list[str] | None = None) -> None:
    """Mark a self-edit lock active for ``job_id`` and set SELF_EDIT_MODE=1.

    Safe to call repeatedly for the same job (e.g. on retry): resets the
    engagement timestamp so stale accounting restarts from now.

    Also snapshots the job's current ``retry_count`` into
    ``retry_count_at_engage``. ``release()`` compares against this baseline to
    increment the counter exactly once per failed attempt, even when a sibling
    failure path (e.g. ``worker.mark_failed``) already incremented it (issue #172).
    """
    ensure_schema(conn)
    expected = list(expected_files or [])
    retry_count_at_engage = _read_job_retry_count(conn, job_id)
    conn.execute(
        """
        INSERT INTO self_edit_locks
            (job_id, repo, issue_number, expected_files, retry_count_at_engage,
             engaged_at, status)
        VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP, 'active')
        ON CONFLICT(job_id) DO UPDATE SET
            repo=excluded.repo,
            issue_number=excluded.issue_number,
            expected_files=excluded.expected_files,
            retry_count_at_engage=excluded.retry_count_at_engage,
            engaged_at=CURRENT_TIMESTAMP,
            released_at=NULL,
            status='active'
        """,
        (job_id, repo, issue_number, json.dumps(expected), retry_count_at_engage),
    )
    conn.commit()
    os.environ["SELF_EDIT_MODE"] = "1"
    _log_event("engage", job_id=job_id, repo=repo, issue_number=issue_number,
               expected_files=expected, retry_count_at_engage=retry_count_at_engage)


def release(conn: sqlite3.Connection, job_id: int, success: bool,
            changed_files: list[str] | None = None) -> dict:
    """Release the self-edit lock for ``job_id`` and log the outcome.

    On failure (``success=False``) this also bumps ``jobs.retry_count`` for the
    job — unless another failure path (e.g. ``worker.mark_failed``) already
    incremented it during this attempt. The ``retry_count_at_engage`` snapshot
    taken in :func:`engage` is used to detect that, so a failure is never
    counted twice. This is the fix for issue #172: previously the
    ``released_failed`` path never touched ``retry_count``, so the same failing
    self-edit implementation looped forever with the counter frozen at 0 and no
    retry cap could ever trigger.

    Returns a dict describing the outcome so callers (the worker) can enforce a
    retry cap and post a comment::

        {
          "status": "released" | "released_failed",
          "success": bool,
          "incremented": bool,        # whether retry_count was bumped this call
          "prev_retry_count": int|None,
          "retry_count": int|None,    # job retry_count after this call
          "repo": str|None,
          "issue_number": int|None,
        }
    """
    ensure_schema(conn)
    status = "released" if success else "released_failed"

    result = {
        "status": status,
        "success": bool(success),
        "incremented": False,
        "prev_retry_count": None,
        "retry_count": None,
        "repo": None,
        "issue_number": None,
    }

    # Resolve repo / issue_number / baseline from the lock row (authoritative
    # for the self-edit context) so callers can post a comment without a second
    # lookup, and we can detect a pre-counted failure.
    lock_row = None
    try:
        lock_row = conn.execute(
            "SELECT repo, issue_number, retry_count_at_engage "
            "FROM self_edit_locks WHERE job_id=?",
            (job_id,),
        ).fetchone()
    except sqlite3.Error:
        pass
    if lock_row:
        result["repo"] = lock_row["repo"]
        result["issue_number"] = lock_row["issue_number"]

    # On failure, make sure the job's retry_count reflects this attempt — but
    # only if no sibling failure path already incremented it. The baseline
    # captured at engage() lets us tell the two apart (issue #172).
    if not success:
        cur_count = _read_job_retry_count(conn, job_id)
        baseline = lock_row["retry_count_at_engage"] if lock_row else None
        result["prev_retry_count"] = cur_count
        if cur_count is not None and (baseline is None or cur_count == baseline):
            new_count = cur_count + 1
            try:
                conn.execute(
                    "UPDATE jobs SET retry_count=?, updated_at=CURRENT_TIMESTAMP "
                    "WHERE id=?",
                    (new_count, job_id),
                )
                result["incremented"] = True
                result["retry_count"] = new_count
            except sqlite3.Error as e:
                log.debug("self_edit release: could not bump retry_count: %s", e)
                result["retry_count"] = cur_count
        else:
            # Already incremented by another path (e.g. mark_failed) — do not
            # double-count. Surface the current value for cap accounting.
            result["retry_count"] = cur_count

    conn.execute(
        """
        UPDATE self_edit_locks
           SET status=?, released_at=CURRENT_TIMESTAMP
         WHERE job_id=? AND status='active'
        """,
        (status, job_id),
    )
    conn.commit()
    # Only drop the env flag once no self-edit job remains active (concurrency).
    if not is_any_active(conn):
        os.environ.pop("SELF_EDIT_MODE", None)
    _log_event("release", job_id=job_id, success=bool(success), status=status,
               changed_files=list(changed_files or []),
               incremented=result["incremented"],
               retry_count=result["retry_count"])
    return result


def is_any_active(conn: sqlite3.Connection) -> bool:
    """True if at least one self-edit lock is currently active."""
    return active_count(conn) > 0


def active_count(conn: sqlite3.Connection) -> int:
    """Number of currently-active self-edit locks."""
    ensure_schema(conn)
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM self_edit_locks WHERE status='active'"
        ).fetchone()
        return int(row[0]) if row else 0
    except sqlite3.Error:
        return 0


def active_job_ids(conn: sqlite3.Connection) -> list[int]:
    """List job_ids with an active self-edit lock."""
    ensure_schema(conn)
    try:
        return [int(r[0]) for r in conn.execute(
            "SELECT job_id FROM self_edit_locks WHERE status='active'"
        ).fetchall()]
    except sqlite3.Error:
        return []


def force_release_stale(conn: sqlite3.Connection,
                        stale_minutes: int | None = None) -> list[dict]:
    """Force-release active locks held longer than ``stale_minutes``.

    Returns a list of descriptors (job_id/repo/issue_number/engaged_at) for the
    locks that were force-released, so callers (e.g. watchdog) can log/report.
    """
    ensure_schema(conn)
    mins = SELF_EDIT_STALE_MINUTES if stale_minutes is None else int(stale_minutes)
    modifier = f"-{mins} minutes"
    try:
        rows = conn.execute(
            """
            SELECT job_id, repo, issue_number, engaged_at FROM self_edit_locks
             WHERE status='active'
               AND engaged_at < datetime('now', ?)
            """,
            (modifier,),
        ).fetchall()
    except sqlite3.Error as e:
        log.warning("force_release_stale query failed: %s", e)
        return []

    released: list[dict] = []
    for r in rows:
        # Re-check engaged_at in the UPDATE so that a heartbeat that
        # refreshed the lock between our SELECT and UPDATE is not
        # incorrectly force-released (atomic stale guard).
        cur = conn.execute(
            """
            UPDATE self_edit_locks
               SET status='force_released', released_at=CURRENT_TIMESTAMP
             WHERE job_id=? AND status='active'
               AND engaged_at < datetime('now', ?)
            """,
            (r[0], modifier),
        )
        if cur.rowcount == 0:
            continue  # heartbeat refreshed engaged_at — skip
        entry = {
            "job_id": int(r[0]),
            "repo": r[1],
            "issue_number": r[2],
            "engaged_at": r[3],
        }
        released.append(entry)
        _log_event("force_release", reason=f"stale: held > {mins} min", **entry)
    if released:
        conn.commit()
        # If nothing is active anymore, clear the process-local flag too.
        if not is_any_active(conn):
            os.environ.pop("SELF_EDIT_MODE", None)
    return released


# ---------------------------------------------------------------------------
# Heartbeat — keeps a live self-edit lock fresh so it is not mistaken for stale
# ---------------------------------------------------------------------------

# A legitimately-running self-edit job may run longer than SELF_EDIT_STALE_MINUTES
# (jobs can run up to JOB_HARD_TIMEOUT_SECS ≈ 45 min). Without a heartbeat,
# force_release_stale() would prematurely yank protection from a still-running
# job. The worker therefore refreshes engaged_at periodically while it is alive;
# a crashed worker stops heartbeating, so the lock ages out and is auto-released
# exactly SELF_EDIT_STALE_MINUTES after the last successful heartbeat.
SELF_EDIT_HEARTBEAT_INTERVAL = int(
    os.environ.get("SELF_EDIT_HEARTBEAT_INTERVAL", "120")
)


class SelfEditHeartbeat:
    """Background thread that refreshes ``engaged_at`` for one self-edit lock.

    Uses its own sqlite connection (connections are not shareable across
    threads). Daemon thread, so it never blocks process exit.
    """

    def __init__(self, job_id: int, db_path: str,
                 interval: int = SELF_EDIT_HEARTBEAT_INTERVAL):
        self.job_id = job_id
        self.db_path = db_path
        self.interval = max(5, int(interval))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def tick(self) -> bool:
        """Perform one heartbeat update. Returns True if the lock is still active."""
        try:
            conn = sqlite3.connect(self.db_path, timeout=10)
            try:
                cur = conn.execute(
                    "UPDATE self_edit_locks SET engaged_at=CURRENT_TIMESTAMP "
                    "WHERE job_id=? AND status='active'",
                    (self.job_id,),
                )
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()
        except sqlite3.Error as e:
            log.debug("self-edit heartbeat update failed: %s", e)
            return False

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            name=f"self-edit-heartbeat-{self.job_id}",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            # Stop refreshing once the lock is no longer active (released elsewhere).
            if not self.tick():
                break
            self._stop.wait(self.interval)

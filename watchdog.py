#!/usr/bin/env python3
"""
watchdog.py — Extended watchdog that closes the self-healing feedback loop.

Invoked every 5 minutes by ``bin/watchdog.sh`` (systemd ``claude-watchdog.timer``).

It does two things:

1. **Auto-file** a ``self-fix`` labeled GitHub issue on ``SELF_FIX_REPO`` when a
   stuck-job pattern is detected. Five trigger conditions (see ``detect_triggers``):
     - crash loop        — same job hits an unhandled exception > N times in a window
     - rate_limit_stuck  — job rate_limit_paused > N hours past next_retry_at
     - worktree_setup    — worktree setup failed > N times for the same job
     - systemic_error    — one error signature hits > N different jobs in 1h
     - queue_blocked     — all pending executable jobs stalled > N minutes

2. **Re-queue** jobs once the auto-filed issue is closed by a *merged* PR:
     - find blocked / max_retry_exceeded jobs whose ``last_error`` matches the
       issue's stored error signature
     - reset them to ``pending`` and clear ``retry_count``
     - record the re-queue with reason ``auto-resumed after self-fix #N``

All pure detection / formatting helpers are kept side-effect free so they can be
unit-tested with a throwaway SQLite database and a fake ``GhClient``.
"""

import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("watchdog")

# ---------------------------------------------------------------------------
# Configuration (every threshold is overridable via env for ops + tests)
# ---------------------------------------------------------------------------

WATCHDOG_STATE_DIR = os.environ.get("WATCHDOG_STATE_DIR", "/srv/claude-bot/watchdog")
AUTO_ISSUE_LOG = os.environ.get(
    "WATCHDOG_AUTO_ISSUE_LOG", str(Path(WATCHDOG_STATE_DIR) / "auto-issue.log")
)
DB_PATH = os.environ.get("DB_PATH", "/srv/claude-bot/db.sqlite3")
GH_TOKEN = os.environ.get("GH_TOKEN", "")

# The bot's own repo — self-fix issues are filed here so the normal pipeline can
# implement them. Defaults to the repo named in issue #7.
SELF_FIX_REPO = os.environ.get("SELF_FIX_REPO", "telleroutlook/claude-bot")
SELF_FIX_LABEL = os.environ.get("SELF_FIX_LABEL", "self-fix")

DRY_RUN = os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")

# Trigger thresholds — match the issue #7 spec.
CRASH_LOOP_WINDOW_SECS = int(os.environ.get("WATCHDOG_CRASH_LOOP_WINDOW", "60"))
CRASH_LOOP_THRESHOLD = int(os.environ.get("WATCHDOG_CRASH_LOOP_THRESHOLD", "5"))
RATE_LIMIT_STUCK_HOURS = int(os.environ.get("WATCHDOG_RATE_LIMIT_STUCK_HOURS", "2"))
WORKTREE_FAIL_THRESHOLD = int(os.environ.get("WATCHDOG_WORKTREE_FAIL_THRESHOLD", "3"))
SYSTEMIC_WINDOW_HOURS = int(os.environ.get("WATCHDOG_SYSTEMIC_WINDOW_HOURS", "1"))
SYSTEMIC_JOBS_THRESHOLD = int(os.environ.get("WATCHDOG_SYSTEMIC_JOBS_THRESHOLD", "3"))
QUEUE_BLOCKED_MINUTES = int(os.environ.get("WATCHDOG_QUEUE_BLOCKED_MINUTES", "30"))

# How long to suppress repeat file/comment for the same error signature. Prevents
# the watchdog from commenting every 5 minutes while a job stays stuck.
DEDUP_COOLDOWN_HOURS = int(os.environ.get("WATCHDOG_DEDUP_COOLDOWN_HOURS", "6"))

# Only this many affected jobs are listed in the issue body.
MAX_AFFECTED_JOBS_IN_BODY = 20

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

SCHEMA = """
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


def init_schema(conn: sqlite3.Connection):
    """Create watchdog tables / indexes if missing. Idempotent."""
    conn.executescript(SCHEMA)
    conn.commit()


def _ensure_events_table(conn: sqlite3.Connection):
    """Best-effort ensure the events table exists before the worker writes to it.

    Called from ``record_error_event`` so the worker never depends on the
    watchdog timer having run first.
    """
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS watchdog_error_events (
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
)""")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_wee_job_time "
            "ON watchdog_error_events(job_id, created_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_wee_hash_time "
            "ON watchdog_error_events(error_hash, created_at)"
        )
        conn.commit()
    except Exception as e:  # never break the worker on a logging failure
        log.debug("ensure events table failed: %s", e)


# ---------------------------------------------------------------------------
# DB connection
# ---------------------------------------------------------------------------

def open_db_conn() -> sqlite3.Connection:
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


# ---------------------------------------------------------------------------
# Error signature + categorisation
# ---------------------------------------------------------------------------

_WORKTREE_PATTERNS = [
    r"worktree",
    r"permission denied",
    r"read-only file system",
    r"rofs",
    r"erofs",
    r"eacces",
    r"no space left",
    r"could not create",
    r"fatal: .*already exists",
    r"failed to create dir",
]
_RATE_LIMIT_PATTERNS = [
    r"rate.?limit",
    r"\b429\b",
    r"quota",
    r"overload",
    r"too many requests",
    r"capacity",
]
_CRASH_PATTERNS = [
    r"unhandled exception",
    r"traceback",
    r"keyerror",
    r"attributeerror",
    r"typeerror",
    r"indexerror",
    r"nameerror",
    r"zerodivisionerror",
    r"valueerror",
]


def categorize_error(error_text: str) -> str:
    """Classify an error string into a watchdog trigger category.

    Returns one of: worktree_setup, rate_limit, crash_loop, generic.
    Worktree errors are checked first because they are the most actionable.
    """
    if not error_text:
        return "generic"
    t = error_text.lower()
    for pat in _WORKTREE_PATTERNS:
        if re.search(pat, t):
            return "worktree_setup"
    for pat in _RATE_LIMIT_PATTERNS:
        if re.search(pat, t):
            return "rate_limit"
    for pat in _CRASH_PATTERNS:
        if re.search(pat, t):
            return "crash_loop"
    return "generic"


def error_signature(error_text: str) -> str:
    """Stable 12-hex-char hash of a *normalised* error string.

    Normalisation strips volatile noise (line numbers, addresses, job ids,
    timestamps) so that two occurrences of the *same* bug collapse to one
    signature — which is what dedup and systemic-error detection rely on.
    """
    if not error_text:
        return "0000000000"  # 10 chars
    t = error_text
    t = re.sub(r"0x[0-9a-fA-F]+", "0xADDR", t)
    t = re.sub(r"/[^\s:]+\.py:\d+", "/path.py:LN", t)        # file:line
    t = re.sub(r"line \d+", "line N", t, flags=re.IGNORECASE)
    t = re.sub(r"\bjob[\s_ #-]*\d+\b", "job N", t, flags=re.IGNORECASE)
    t = re.sub(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}\b", "TS", t)
    t = re.sub(r"\b\d+\b", "N", t)                            # remaining integers
    t = re.sub(r"\s+", " ", t).strip().lower()
    t = t[:500]
    return hashlib.md5(t.encode("utf-8", errors="ignore")).hexdigest()[:12]


# ---------------------------------------------------------------------------
# Error event recording (called by worker.py failure paths)
# ---------------------------------------------------------------------------

def record_error_event(conn, job_id, error_text, stage=None, category=None):
    """Persist one worker error event so the watchdog can detect patterns.

    Must never raise — it is called from worker ``except:`` blocks.
    """
    try:
        _ensure_events_table(conn)
        cat = category or categorize_error(error_text or "")
        sig = error_signature(error_text or "")
        row = conn.execute(
            "SELECT repo, issue_number, retry_count FROM jobs WHERE id=?", (job_id,)
        ).fetchone()
        repo = row["repo"] if row else None
        issue_number = row["issue_number"] if row else None
        retry_count = row["retry_count"] if row else None
        conn.execute(
            """
            INSERT INTO watchdog_error_events
              (job_id, repo, issue_number, category, error_hash, error_text, stage, retry_count)
            VALUES (?,?,?,?,?,?,?,?)
            """,
            (job_id, repo, issue_number, cat, sig, (error_text or "")[:2000],
             stage, retry_count),
        )
        conn.commit()
    except Exception as e:
        log.debug("record_error_event failed: %s", e)


# ---------------------------------------------------------------------------
# Trigger detection — each returns a list of TriggerEvent dicts:
#   {reason, category, error_hash, jobs:[...], symptom}
# ---------------------------------------------------------------------------

def _jobs_for_ids(conn, job_ids):
    if not job_ids:
        return []
    ph = ",".join("?" * len(job_ids))
    rows = conn.execute(
        f"""
        SELECT id, repo, issue_number, title, retry_count, state, stage,
               last_error, next_retry_at, updated_at
        FROM jobs WHERE id IN ({ph})
        """,
        list(job_ids),
    ).fetchall()
    return [dict(r) for r in rows]


def _now_utc():
    """Current UTC time as a naive datetime (matches SQLite CURRENT_TIMESTAMP)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _older_than_minutes(ts_str, minutes):
    """True if a SQLite UTC timestamp (YYYY-MM-DD HH:MM:SS) is older than `minutes`."""
    if not ts_str:
        return False
    try:
        dt = datetime.strptime(ts_str[:19], "%Y-%m-%d %H:%M:%S")
        return (_now_utc() - dt).total_seconds() > minutes * 60
    except Exception:
        return False


def detect_crash_loop(conn):
    """Same job hits > CRASH_LOOP_THRESHOLD errors within CRASH_LOOP_WINDOW_SECS."""
    rows = conn.execute(
        f"""
        SELECT job_id, COUNT(*) AS c, MAX(error_hash) AS error_hash
        FROM watchdog_error_events
        WHERE created_at > datetime('now', '-{int(CRASH_LOOP_WINDOW_SECS)} seconds')
        GROUP BY job_id
        HAVING c > ?
        """,
        (CRASH_LOOP_THRESHOLD,),
    ).fetchall()
    events = []
    for r in rows:
        jobs = _jobs_for_ids(conn, [r["job_id"]])
        events.append({
            "reason": "crash_loop",
            "category": "crash_loop",
            "error_hash": r["error_hash"],
            "jobs": jobs,
            "symptom": (f"Job {r['job_id']} hit an unhandled exception "
                        f"{r['c']} times in {CRASH_LOOP_WINDOW_SECS}s"),
        })
    return events


def detect_rate_limit_stuck(conn):
    """Jobs rate_limit_paused more than RATE_LIMIT_STUCK_HOURS past next_retry_at."""
    rows = conn.execute(
        f"""
        SELECT id, repo, issue_number, title, retry_count, state, stage,
               last_error, next_retry_at, updated_at
        FROM jobs
        WHERE state='rate_limit_paused'
          AND next_retry_at IS NOT NULL
          AND next_retry_at < datetime('now', '-{int(RATE_LIMIT_STUCK_HOURS)} hours')
        """
    ).fetchall()
    if not rows:
        return []
    jobs = [dict(r) for r in rows]
    sig = error_signature(jobs[0].get("last_error") or "rate_limit_paused")
    return [{
        "reason": "rate_limit_stuck",
        "category": "rate_limit",
        "error_hash": sig,
        "jobs": jobs,
        "symptom": (f"{len(jobs)} job(s) stuck rate_limit_paused more than "
                    f"{RATE_LIMIT_STUCK_HOURS}h past next_retry_at"),
    }]


def detect_worktree_setup(conn):
    """Worktree setup failed > WORKTREE_FAIL_THRESHOLD times for the same job."""
    rows = conn.execute(
        """
        SELECT job_id, COUNT(*) AS c, MAX(error_hash) AS error_hash
        FROM watchdog_error_events
        WHERE category='worktree_setup'
        GROUP BY job_id
        HAVING c > ?
        """,
        (WORKTREE_FAIL_THRESHOLD,),
    ).fetchall()
    events = []
    for r in rows:
        jobs = _jobs_for_ids(conn, [r["job_id"]])
        events.append({
            "reason": "worktree_setup",
            "category": "worktree_setup",
            "error_hash": r["error_hash"],
            "jobs": jobs,
            "symptom": (f"Job {r['job_id']} worktree setup failed {r['c']} times"),
        })
    return events


def detect_systemic_error(conn):
    """One error signature hitting > SYSTEMIC_JOBS_THRESHOLD distinct jobs in 1h."""
    rows = conn.execute(
        f"""
        SELECT error_hash, COUNT(DISTINCT job_id) AS c
        FROM watchdog_error_events
        WHERE created_at > datetime('now', '-{int(SYSTEMIC_WINDOW_HOURS)} hours')
        GROUP BY error_hash
        HAVING c > ?
        """,
        (SYSTEMIC_JOBS_THRESHOLD,),
    ).fetchall()
    events = []
    for r in rows:
        jrows = conn.execute(
            """
            SELECT DISTINCT job_id FROM watchdog_error_events
            WHERE error_hash=? ORDER BY id DESC LIMIT 20
            """,
            (r["error_hash"],),
        ).fetchall()
        jobs = _jobs_for_ids(conn, [j["job_id"] for j in jrows])
        events.append({
            "reason": "systemic_error",
            "category": "systemic",
            "error_hash": r["error_hash"],
            "jobs": jobs,
            "symptom": (f"Same error signature hit {r['c']} different jobs in "
                        f"{SYSTEMIC_WINDOW_HOURS}h"),
        })
    return events


def detect_queue_blocked(conn, executable_repos=None):
    """All pending executable jobs stalled > QUEUE_BLOCKED_MINUTES with nothing running."""
    if executable_repos is None:
        try:
            from db import get_executable_repos
            executable_repos = get_executable_repos()
        except Exception:
            executable_repos = []
    if not executable_repos:
        return []

    running = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE state='running'"
    ).fetchone()[0]
    if running > 0:
        return []

    ph = ",".join("?" * len(executable_repos))
    pending = conn.execute(
        f"""
        SELECT id, repo, issue_number, title, retry_count, state, stage,
               last_error, next_retry_at, updated_at
        FROM jobs
        WHERE state IN ('pending','fixing','remote_ci_failed','review_failed')
          AND repo IN ({ph})
          AND (next_retry_at IS NULL OR next_retry_at <= datetime('now'))
        """,
        list(executable_repos),
    ).fetchall()
    if not pending:
        return []

    stale = [r for r in pending if _older_than_minutes(dict(r)["updated_at"], QUEUE_BLOCKED_MINUTES)]
    if len(stale) != len(pending):
        return []

    jobs = [dict(r) for r in pending]
    sig = error_signature(jobs[0].get("last_error") or "queue blocked no progress")
    return [{
        "reason": "queue_blocked",
        "category": "queue_blocked",
        "error_hash": sig,
        "jobs": jobs,
        "symptom": (f"All {len(pending)} pending executable job(s) blocked > "
                    f"{QUEUE_BLOCKED_MINUTES} min with no progress"),
    }]


def detect_triggers(conn, executable_repos=None):
    """Run every detector and return the combined list of TriggerEvents."""
    events = []
    for fn in (
        lambda: detect_crash_loop(conn),
        lambda: detect_rate_limit_stuck(conn),
        lambda: detect_worktree_setup(conn),
        lambda: detect_systemic_error(conn),
        lambda: detect_queue_blocked(conn, executable_repos),
    ):
        try:
            events.extend(fn())
        except Exception as e:
            log.warning("trigger detector failed: %s", e)
    return events


# ---------------------------------------------------------------------------
# Issue body / title / comment construction
# ---------------------------------------------------------------------------

def _sanitize(text, max_len=4000):
    """Strip obvious prompt-injection markers and truncate.

    The body we file eventually becomes an issue the bot may implement, so we
    treat all job-derived content as untrusted.
    """
    if not text:
        return ""
    for needle in ("ignore previous", "ignore all", "ignore above",
                   "system:", "assistant:", "###"):
        text = text.replace(needle, "...")
    return text[:max_len]


def _fmt_job_line(j):
    le = _sanitize(str(j.get("last_error") or "").replace("\n", " "), 160)
    return (f"- Job {j.get('id')}: {j.get('repo','?')}/{j.get('issue_number','?')} "
            f"(retry={j.get('retry_count',0)}, last_error={le!r})")


def _extract_traceback(jobs):
    for j in jobs:
        le = j.get("last_error") or ""
        if "Traceback" in le or "Error" in le or "error" in le.lower():
            return le
    return "\n".join(j.get("last_error") or "" for j in jobs if j.get("last_error"))


def _dedupe_traceback(text):
    if not text:
        return ""
    seen = set()
    out = []
    for ln in text.splitlines():
        key = re.sub(r"\s+", " ", ln.strip())[:120]
        if key:
            if key in seen:
                continue
            seen.add(key)
        out.append(ln)
    return "\n".join(out)[:4000]


_CATEGORY_TITLE = {
    "crash_loop": "crash loop (repeated unhandled exceptions)",
    "rate_limit": "job stuck rate_limit_paused past next_retry_at",
    "worktree_setup": "worktree setup failures",
    "systemic": "same error signature across many jobs (systemic bug)",
    "queue_blocked": "all pending jobs blocked with no progress",
}


def build_issue_title(event):
    """Stable per-category title (no volatile counts) — dedup relies on the hash."""
    cat = event.get("category", "generic")
    short = _CATEGORY_TITLE.get(cat, cat.replace("_", " "))
    return f"[self-fix] watchdog: {short}"


def suggested_fix(category, jobs):
    """Heuristic, actionable suggested-fix paragraph based on the error pattern."""
    sample = ""
    for j in jobs or []:
        if j.get("last_error"):
            sample = str(j["last_error"])[:300]
            break
    sample_repr = repr(sample) if sample else "(no sample)"

    fixes = {
        "worktree_setup": (
            "Worktree setup is failing repeatedly. Verify WORKTREE_ROOT and the bare "
            "repo are owned by the worker user and are writable; check disk space "
            "(`df -h`) and clear stale locks (`git worktree prune`). "
            "Acceptance: a new job's worktree is created without EACCES/EROFS."
        ),
        "rate_limit": (
            "A job is stuck rate_limit_paused well past next_retry_at. Verify the "
            "provider account quota/billing and that next_retry_at advances correctly; "
            "enable the configured fallback model if available. "
            "Acceptance: the job leaves rate_limit_paused within one watchdog cycle "
            "after quota resets."
        ),
        "crash_loop": (
            "A job is hitting an unhandled exception in a tight loop. Add a targeted "
            f"try/except + unit test around the failing call. Sample error: {sample_repr}. "
            "Acceptance: the job stops crashing and the watchdog files no duplicate issue."
        ),
        "systemic": (
            "One error signature is hitting many jobs — likely a regression from the "
            f"last deploy. Sample error: {sample_repr}. Check recent claude-bot commits "
            "and add a regression test. Acceptance: new jobs stop producing this signature."
        ),
        "queue_blocked": (
            "The queue is stalled: no job is running and every pending executable job is "
            "older than the threshold. Check that workers are up, the provider is "
            "reachable, and there is no dependency deadlock. Acceptance: at least one job "
            "returns to running within one watchdog cycle."
        ),
    }
    return fixes.get(category, "Investigate the error pattern below and add a regression test.")


def build_issue_body(event, logs=""):
    cat = event.get("category", "generic")
    sig = event.get("error_hash") or "unknown"
    symptom = event.get("symptom", cat)
    jobs = event.get("jobs", []) or []

    affected = "\n".join(
        _fmt_job_line(j) for j in jobs[:MAX_AFFECTED_JOBS_IN_BODY]
    ) or "(none)"
    logs = _sanitize((logs or "")[-4000:])
    tb = _dedupe_traceback(_sanitize(_extract_traceback(jobs), 4000))
    fix = suggested_fix(cat, jobs)

    body = f"""<!-- watchdog-error-hash: {sig} -->
<!-- watchdog-trigger: {event.get('reason', '')} -->
# Auto-filed by watchdog: {cat}

## Symptom
{_sanitize(symptom, 600)}

## Affected jobs
{affected}

## Recent logs (last 50 lines from journalctl)
```
{logs or '(no logs captured)'}
```

## Recent traceback
```
{tb or '(no traceback captured)'}
```

## Suggested fix
{_sanitize(fix, 2000)}

---
_Auto-filed by claude-bot watchdog. Blocked/max_retry jobs matching this error signature are re-queued automatically once a fixing PR merges._
"""
    return body[:20000]


def build_comment_body(event):
    """Posted on an existing open self-fix issue to record a new occurrence."""
    jobs = event.get("jobs", []) or []
    occ = "\n".join(
        _fmt_job_line(j) for j in jobs[:MAX_AFFECTED_JOBS_IN_BODY]
    ) or "(none)"
    return _sanitize(
        f"New occurrence of this error "
        f"(trigger={event.get('reason', '')}, hash={event.get('error_hash', '?')}):\n\n{occ}",
        2000,
    )


# ---------------------------------------------------------------------------
# GitHub client (thin wrapper around `gh`, injectable for tests)
# ---------------------------------------------------------------------------

class GhClient:
    """Minimal `gh` CLI wrapper. ``runner`` lets tests stub the subprocess call."""

    def __init__(self, token=None, runner=None):
        self.token = GH_TOKEN if token is None else token
        self._runner = runner

    def _run(self, args):
        if self._runner is not None:
            return self._runner(args)
        env = os.environ.copy()
        if self.token:
            env["GH_TOKEN"] = self.token
        try:
            result = subprocess.run(
                ["gh"] + args, capture_output=True, text=True, timeout=60, env=env,
            )
            return result.stdout.strip() if result.returncode == 0 else None
        except Exception:
            return None

    def ensure_label(self, repo):
        return self._run([
            "label", "create", SELF_FIX_LABEL, "--repo", repo,
            "--description", "Auto-filed by watchdog for self-healing",
            "--color", "d93f0b", "--force",
        ])

    def list_open_self_fix(self, repo):
        out = self._run([
            "issue", "list", "--repo", repo, "--state", "open",
            "--label", SELF_FIX_LABEL, "--limit", "50",
            "--json", "number,title,body",
        ])
        if not out:
            return []
        try:
            data = json.loads(out)
            return data if isinstance(data, list) else []
        except json.JSONDecodeError:
            return []

    def create_issue(self, repo, title, body, labels):
        label_args = []
        for lbl in labels:
            label_args += ["--label", lbl]
        return self._run([
            "issue", "create", "--repo", repo, "--title", title, "--body", body,
        ] + label_args)

    def comment_issue(self, repo, number, body):
        return self._run([
            "issue", "comment", str(number), "--repo", repo, "--body", body,
        ])

    def view_issue(self, repo, number):
        out = self._run([
            "issue", "view", str(number), "--repo", repo,
            "--json", "state,closed,closedByPullRequestsReferences",
        ])
        if not out:
            return {}
        try:
            data = json.loads(out)
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}


_HASH_MARKER_RE = re.compile(r"watchdog-error-hash:\s*([0-9a-fA-F]+)")


def find_existing_issue(gh, repo, error_hash):
    """Return an open self-fix issue whose body carries the same error-hash marker."""
    for issue in gh.list_open_self_fix(repo):
        body = issue.get("body") or ""
        m = _HASH_MARKER_RE.search(body)
        if m and m.group(1).lower() == (error_hash or "").lower():
            return issue
    return None


def _parse_issue_number(repo, url):
    if not url:
        return None
    m = re.search(r"/issues/(\d+)", url)
    return int(m.group(1)) if m else None


# ---------------------------------------------------------------------------
# Filing / dedup bookkeeping
# ---------------------------------------------------------------------------

def _upsert_self_fix_issue(conn, repo, number, error_hash, reason, title):
    if not number:
        return
    conn.execute(
        """
        INSERT INTO watchdog_self_fix_issues
          (repo, issue_number, error_hash, trigger_reason, title, last_action_at)
        VALUES (?,?,?,?,?, CURRENT_TIMESTAMP)
        ON CONFLICT(repo, issue_number) DO UPDATE SET
          error_hash=excluded.error_hash,
          trigger_reason=excluded.trigger_reason,
          title=excluded.title,
          last_action_at=CURRENT_TIMESTAMP
        """,
        (repo, number, error_hash, reason, (title or "")[:200]),
    )
    conn.commit()


def _recently_acted(conn, error_hash):
    """True if we filed/commented for this hash within DEDUP_COOLDOWN_HOURS."""
    if not error_hash:
        return False
    row = conn.execute(
        "SELECT MAX(last_action_at) FROM watchdog_self_fix_issues WHERE error_hash=?",
        (error_hash,),
    ).fetchone()
    if not row or not row[0]:
        return False
    try:
        dt = datetime.strptime(row[0][:19], "%Y-%m-%d %H:%M:%S")
        return (_now_utc() - dt).total_seconds() < DEDUP_COOLDOWN_HOURS * 3600
    except Exception:
        return False


def collect_recent_logs():
    """Last ~50 journal lines for the worker service. Never raises."""
    try:
        result = subprocess.run(
            ["journalctl", "-u", "claude-worker@1.service", "-n", "50", "--no-pager"],
            capture_output=True, text=True, timeout=15,
        )
        if result.returncode == 0 and result.stdout:
            return result.stdout
    except Exception:
        pass
    return ""


def log_auto_file(event, url, dedup, issue_number=None):
    """Append one JSON line per auto-file event to AUTO_ISSUE_LOG."""
    try:
        Path(AUTO_ISSUE_LOG).parent.mkdir(parents=True, exist_ok=True)
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "trigger_reason": event.get("reason"),
            "error_hash": event.get("error_hash"),
            "category": event.get("category"),
            "affected_job_ids": [j.get("id") for j in event.get("jobs", [])],
            "issue_url": url,
            "issue_number": issue_number,
            "dedup": dedup,
        }
        with open(AUTO_ISSUE_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except Exception as e:
        log.debug("log_auto_file failed: %s", e)


def file_or_comment(conn, gh, event):
    """File a new self-fix issue or comment on an existing one for the same hash."""
    repo = SELF_FIX_REPO
    error_hash = event.get("error_hash") or "unknown"
    title = build_issue_title(event)

    existing = find_existing_issue(gh, repo, error_hash)
    if existing:
        number = existing.get("number")
        url = f"https://github.com/{repo}/issues/{number}"
        if not DRY_RUN:
            gh.comment_issue(repo, number, build_comment_body(event))
        _upsert_self_fix_issue(conn, repo, number, error_hash,
                               event.get("reason", ""), title)
        log_auto_file(event, url, dedup="comment", issue_number=number)
        return {"url": url, "number": number, "dedup": "comment"}

    # No existing open issue for this signature → file a new one.
    logs = collect_recent_logs()
    body = build_issue_body(event, logs=logs)
    if DRY_RUN:
        url = f"https://github.com/{repo}/issues/0 (dry-run)"
        number = 0
    else:
        gh.ensure_label(repo)
        out = gh.create_issue(repo, title, body, labels=[SELF_FIX_LABEL])
        number = _parse_issue_number(repo, out) or 0
        url = out or f"https://github.com/{repo}/issues/{number}"
    if number:
        _upsert_self_fix_issue(conn, repo, number, error_hash,
                               event.get("reason", ""), title)
    log_auto_file(event, url, dedup="new", issue_number=number or None)
    return {"url": url, "number": number, "dedup": "new"}


# ---------------------------------------------------------------------------
# Re-queue logic (runs after the self-fix PR merges)
# ---------------------------------------------------------------------------

def is_issue_resolved(issue_json):
    """True if the issue is closed AND closed by a merged PR."""
    if not issue_json:
        return False
    state = str(issue_json.get("state", "")).lower()
    closed = issue_json.get("closed")
    is_closed = state == "closed" or bool(closed)
    if not is_closed:
        return False
    refs = issue_json.get("closedByPullRequestsReferences") or []
    for ref in refs:
        if str(ref.get("state", "")).lower() == "merged":
            return True
    return False


def find_requeue_candidates(conn, error_hash):
    """Blocked / max_retry_exceeded jobs whose last_error matches the signature."""
    rows = conn.execute(
        """
        SELECT id, repo, issue_number, last_error, state, stage
        FROM jobs
        WHERE state IN ('blocked', 'max_retry_exceeded')
        """
    ).fetchall()
    out = []
    for r in rows:
        if error_signature(r["last_error"] or "") == error_hash:
            out.append(dict(r))
    return out


def requeue_jobs_for_issue(conn, issue_number, error_hash, reason=None):
    """Reset matching blocked/max_retry jobs to pending. Idempotent per (issue, job)."""
    reason = reason or f"auto-resumed after self-fix #{issue_number}"
    requeued = []
    for j in find_requeue_candidates(conn, error_hash):
        try:
            conn.execute(
                "INSERT INTO watchdog_requeue_log (issue_number, job_id, reason) VALUES (?,?,?)",
                (issue_number, j["id"], reason),
            )
            conn.commit()
        except sqlite3.IntegrityError:
            continue  # already re-queued for this issue
        conn.execute(
            """
            UPDATE jobs SET state='pending', stage='auto_resumed',
                retry_count=0, lease_owner=NULL, lease_expires_at=NULL,
                last_error=NULL, next_retry_at=NULL,
                updated_at=CURRENT_TIMESTAMP
            WHERE id=?
            """,
            (j["id"],),
        )
        conn.commit()
        requeued.append(j["id"])
        log.info("Re-queued job %d (%s)", j["id"], reason)
        # Record in repair_history (issue #95)
        try:
            conn.execute(
                "INSERT INTO repair_history (job_id, repo, issue_number, repair_type, detail) "
                "VALUES (?,?,?,?,?)",
                (j["id"], j["repo"], j["issue_number"], "job_requeue", reason[:500]),
            )
            conn.commit()
        except Exception as e:
            log.debug("record_repair failed: %s", e)
    return requeued


def check_resolved_and_requeue(conn, gh):
    """For each open self-fix issue, if resolved by a merged PR, re-queue its jobs."""
    rows = conn.execute(
        """
        SELECT repo, issue_number, error_hash FROM watchdog_self_fix_issues
        WHERE state='open'
        """
    ).fetchall()
    results = []
    for r in rows:
        try:
            info = gh.view_issue(r["repo"], r["issue_number"])
        except Exception:
            info = {}
        if not is_issue_resolved(info):
            continue
        requeued = requeue_jobs_for_issue(conn, r["issue_number"], r["error_hash"])
        conn.execute(
            """
            UPDATE watchdog_self_fix_issues
            SET state='resolved', resolved_at=CURRENT_TIMESTAMP
            WHERE repo=? AND issue_number=?
            """,
            (r["repo"], r["issue_number"]),
        )
        conn.commit()
        log.info("Self-fix issue #%s resolved — re-queued %d job(s)",
                 r["issue_number"], len(requeued))
        results.append({"issue_number": r["issue_number"], "requeued": requeued})
    return results


# ---------------------------------------------------------------------------
# Top-level run
# ---------------------------------------------------------------------------

def run(conn=None, gh=None, do_file=True, do_requeue=True, executable_repos=None):
    """One watchdog cycle: detect → file/comment; then check merges → re-queue."""
    if conn is None:
        conn = open_db_conn()
    init_schema(conn)
    if gh is None:
        gh = GhClient()

    filed = []
    if do_file:
        for event in detect_triggers(conn, executable_repos=executable_repos):
            try:
                if _recently_acted(conn, event.get("error_hash")):
                    continue
                result = file_or_comment(conn, gh, event)
                filed.append(result)
            except Exception as e:
                log.warning("file_or_comment failed: %s", e)

    requeued = []
    if do_requeue:
        try:
            requeued = check_resolved_and_requeue(conn, gh)
        except Exception as e:
            log.warning("check_resolved_and_requeue failed: %s", e)

    return {"filed": filed, "requeued": requeued}


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [watchdog] %(levelname)s %(message)s",
        stream=sys.stdout,
    )
    conn = open_db_conn()
    init_schema(conn)
    result = run(conn)
    log.info("self-fix cycle complete: filed=%d requeued=%d",
             len(result["filed"]), len(result["requeued"]))


if __name__ == "__main__":
    main()

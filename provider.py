#!/usr/bin/env python3
"""
Provider circuit-breaker and rate-limit helpers.
Also manages the per-repo circuit breaker.
"""

import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timezone

log = logging.getLogger("provider")

# ---------------------------------------------------------------------------
# Optional notification integration
# ---------------------------------------------------------------------------

try:
    from notify import notify_circuit_breaker, notify_rate_limited
except ImportError:
    def notify_circuit_breaker(*a, **k): pass
    def notify_rate_limited(*a, **k): pass

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

PROVIDER_NAME = os.environ.get("PROVIDER", "zai-glm")
FALLBACK_PROVIDER_NAME = os.environ.get("FALLBACK_PROVIDER", "")

RATE_LIMIT_CODES = {"1302", "1305", "1308", "1310", "1316", "1317", "1318", "1319", "1320", "1321"}
BLOCKING_CODES = {"1309", "1313", "1314", "1315"}
MODEL_UNAVAILABLE_CODES = {"1311"}

SUCCESS_TO_RESTORE_CONCURRENCY = int(os.environ.get("SUCCESS_TO_RESTORE_CONCURRENCY", "3"))

_rate_limit_recovery_time: float = 0.0
_RATE_LIMIT_RECOVERY_DELAY = 30  # seconds to wait between jobs after rate limit recovery

REPO_CIRCUIT_BREAKER_THRESHOLD = int(os.environ.get("REPO_CIRCUIT_BREAKER_THRESHOLD", "3"))
REPO_CIRCUIT_BREAKER_PAUSE_HOURS = int(os.environ.get("REPO_CIRCUIT_BREAKER_PAUSE_HOURS", "24"))

# Infrastructure failure reasons that should NOT trigger the repo circuit breaker.
# These are bot/operator errors, not problems with the target repo's code.
INFRA_FAILURE_REASONS = frozenset({
    "review returned no parseable json",
    "worktree setup failed",
    "git push failed",
    "rate_limited",
    "provider_blocked",
    "discuss_only",
    "permanently_excluded",
    "repo_not_registered",
    "bare_repo_path",
    "unhandled exception",
    "keyerror",
    "hard_timeout",
    "review json extraction",
    "max_retry_review",
})


# ---------------------------------------------------------------------------
# Provider error classification
# ---------------------------------------------------------------------------

def extract_zai_error_code(text: str) -> str | None:
    m = re.search(r'"code"\s*:\s*"?(\d{4})"?', text)
    return m.group(1) if m else None


def classify_provider_error(text: str) -> tuple[str, str | None]:
    code = extract_zai_error_code(text)
    msg = text.lower()
    if code in RATE_LIMIT_CODES:
        return "rate_limited", code
    if code in MODEL_UNAVAILABLE_CODES:
        return "model_unavailable", code
    if code in BLOCKING_CODES:
        return "provider_blocked", code
    if "429" in text or "rate limit" in msg or "temporarily overloaded" in msg:
        return "rate_limited", code or "unknown_429"
    if "usage limit" in msg or "quota" in msg:
        return "quota_exhausted", code or "unknown_quota"
    if "invalid api key" in msg or "unauthorized" in msg or "authentication" in msg:
        return "provider_blocked", code or "auth_failed"
    return "unknown", code


def extract_next_flush_time(text: str) -> str | None:
    m = re.search(r'"next_flush_time"\s*:\s*"([^"]+)"', text)
    return m.group(1) if m else None


def compute_pause_until(error_code: str | None, text: str, provider_retry_count: int) -> str:
    reset = extract_next_flush_time(text)
    if reset:
        # Add 2-minute buffer
        try:
            from datetime import timedelta
            t = datetime.fromisoformat(reset.replace("Z", "+00:00"))
            t += timedelta(minutes=2)
            return t.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            pass

    from datetime import timedelta
    now = datetime.now(timezone.utc)
    if error_code == "1305":
        delta = timedelta(minutes=10)
    elif error_code == "1302":
        delta = timedelta(minutes=20)
    elif error_code == "unknown_429":
        # Exponential backoff: 10, 20, 40, 60 min, capped at 60
        base = min(60, 10 * (2 ** min(provider_retry_count, 3)))
        delta = timedelta(minutes=base)
    else:
        base = min(120, 5 * (2 ** min(provider_retry_count, 5)))
        delta = timedelta(minutes=base)
    return (now + delta).strftime("%Y-%m-%d %H:%M:%S")


def provider_gate_allows_claim(conn: sqlite3.Connection, provider: str, model_tier: str) -> bool:
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    account = conn.execute(
        "SELECT status, effective_concurrency, paused_until FROM provider_account_state WHERE provider=?",
        (provider,),
    ).fetchone()
    model = conn.execute(
        "SELECT status, effective_concurrency, paused_until FROM provider_model_state WHERE provider=? AND model_tier=?",
        (provider, model_tier),
    ).fetchone()

    if not account or not model:
        return False

    # Check account-level pause
    if account["status"] in ("rate_limited", "quota_exhausted"):
        if account["paused_until"] and account["paused_until"] <= now_str:
            conn.execute("""
                UPDATE provider_account_state
                SET status='ok', effective_concurrency=1, paused_until=NULL,
                    updated_at=CURRENT_TIMESTAMP
                WHERE provider=?
            """, (provider,))
            conn.commit()
            log.info("Provider account %s recovered from pause — deferring next claim to apply backoff", provider)
            global _rate_limit_recovery_time
            _rate_limit_recovery_time = time.time()
            return False  # Don't allow claim on the same tick — let claim_job apply the recovery delay
        else:
            return False

    if account["status"] in ("blocked", "billing_unknown", "provider_blocked"):
        return False

    if model["status"] in ("unavailable", "blocked"):
        return False

    if model["status"] == "degraded":
        if model["paused_until"] and model["paused_until"] <= now_str:
            conn.execute("""
                UPDATE provider_model_state
                SET status='ok', updated_at=CURRENT_TIMESTAMP
                WHERE provider=? AND model_tier=?
            """, (provider, model_tier))
            conn.commit()
        else:
            return False

    running_account = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE state='running' AND provider=?",
        (provider,),
    ).fetchone()[0]
    running_model = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE state='running' AND provider=? AND model_tier=?",
        (provider, model_tier),
    ).fetchone()[0]

    return (
        running_account < account["effective_concurrency"]
        and running_model < model["effective_concurrency"]
    )


def select_provider_for_claim(conn: sqlite3.Connection, model_tier: str) -> str | None:
    """Select a provider for claiming a job, trying the primary first then fallback.

    Returns the provider name if any provider allows the claim, or None if all
    providers are blocked / rate-limited / at capacity.
    """
    if provider_gate_allows_claim(conn, PROVIDER_NAME, model_tier):
        return PROVIDER_NAME
    if FALLBACK_PROVIDER_NAME:
        log.info(
            "Primary provider %s gate blocked for model_tier=%s — trying fallback %s",
            PROVIDER_NAME, model_tier, FALLBACK_PROVIDER_NAME,
        )
        if provider_gate_allows_claim(conn, FALLBACK_PROVIDER_NAME, model_tier):
            return FALLBACK_PROVIDER_NAME
    return None


def any_provider_rate_limited(conn: sqlite3.Connection) -> bool:
    """Return True if the primary provider is rate-limited.

    When a fallback provider is configured, returns True only if BOTH primary
    and fallback are rate-limited (so that the scheduler can still make AI
    scoring / discussion calls via the fallback when the primary is paused).
    """
    return _provider_is_rl(conn, PROVIDER_NAME) and (
        not FALLBACK_PROVIDER_NAME or _provider_is_rl(conn, FALLBACK_PROVIDER_NAME)
    )


def _provider_is_rl(conn: sqlite3.Connection, provider: str) -> bool:
    """Check if a single provider is rate-limited or quota-exhausted."""
    row = conn.execute(
        "SELECT status, paused_until FROM provider_account_state WHERE provider=?",
        (provider,),
    ).fetchone()
    if not row:
        return True  # unknown provider counts as unavailable
    if row["status"] not in ("rate_limited", "quota_exhausted"):
        return False
    if row["paused_until"]:
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        return row["paused_until"] > now_str
    return True  # no pause time but still in rate_limited state


def handle_provider_error(conn: sqlite3.Connection, job_id: int, provider: str,
                           model_tier: str, error_text: str):
    error_type, code = classify_provider_error(error_text)
    provider_retry_count = conn.execute(
        "SELECT provider_retry_count FROM jobs WHERE id=?", (job_id,)
    ).fetchone()
    provider_retry_count = provider_retry_count[0] if provider_retry_count else 0
    pause_until = compute_pause_until(code, error_text, provider_retry_count)

    state_map = {
        "rate_limited": "rate_limit_paused",
        "quota_exhausted": "quota_exhausted",
        "provider_blocked": "provider_blocked",
        "model_unavailable": "rate_limit_paused",
        "unknown": "rate_limit_paused",
    }
    job_state = state_map.get(error_type, "rate_limit_paused")

    eff_conc = 0 if error_type in ("quota_exhausted", "provider_blocked") else 1

    conn.execute("""
        UPDATE provider_account_state
        SET status=?, effective_concurrency=?, paused_until=?,
            last_error_code=?, last_error_message=?,
            consecutive_successes=0, updated_at=CURRENT_TIMESTAMP
        WHERE provider=?
    """, (error_type, eff_conc, pause_until, code, error_text[:500], provider))

    if job_state in ("rate_limit_paused", "quota_exhausted"):
        # Preserve worktree_path so the job can resume without recreating the worktree
        conn.execute("""
            UPDATE jobs
            SET state=?, provider_status=?, next_retry_at=?,
                last_provider_error_code=?, last_provider_error_message=?,
                provider_retry_count=provider_retry_count+1,
                rate_limit_count=rate_limit_count+1,
                lease_owner=NULL, lease_expires_at=NULL,
                updated_at=CURRENT_TIMESTAMP
            WHERE id=?
        """, (job_state, error_type, pause_until, code, error_text[:500], job_id))
    else:
        conn.execute("""
            UPDATE jobs
            SET state=?, provider_status=?, next_retry_at=?,
                last_provider_error_code=?, last_provider_error_message=?,
                provider_retry_count=provider_retry_count+1,
                rate_limit_count=rate_limit_count+1,
                worktree_path=NULL, branch=NULL,
                lease_owner=NULL, lease_expires_at=NULL,
                updated_at=CURRENT_TIMESTAMP
            WHERE id=?
        """, (job_state, error_type, pause_until, code, error_text[:500], job_id))

    conn.commit()
    log.warning("Provider error [%s/%s] job=%d paused until %s", error_type, code, job_id, pause_until)
    try:
        notify_rate_limited(PROVIDER_NAME, pause_until)
    except Exception:
        pass


def record_provider_success(conn: sqlite3.Connection, provider: str):
    conn.execute("""
        UPDATE provider_account_state
        SET consecutive_successes=consecutive_successes+1,
            updated_at=CURRENT_TIMESTAMP
        WHERE provider=?
    """, (provider,))
    row = conn.execute(
        "SELECT consecutive_successes, effective_concurrency FROM provider_account_state WHERE provider=?",
        (provider,),
    ).fetchone()
    if row and row["consecutive_successes"] >= SUCCESS_TO_RESTORE_CONCURRENCY and row["effective_concurrency"] < 1:
        conn.execute("""
            UPDATE provider_account_state
            SET effective_concurrency=1, updated_at=CURRENT_TIMESTAMP
            WHERE provider=?
        """, (provider,))
        log.info("Provider %s concurrency restored to 1 after %d successes", provider, row["consecutive_successes"])
    conn.commit()


# ---------------------------------------------------------------------------
# Per-repo circuit breaker
# ---------------------------------------------------------------------------

def repo_circuit_open(conn: sqlite3.Connection, repo: str) -> bool:
    """Return True if this repo is currently circuit-broken (paused)."""
    row = conn.execute(
        "SELECT paused_until FROM repo_circuit_breaker WHERE repo=?", (repo,)
    ).fetchone()
    if not row or not row["paused_until"]:
        return False
    if row["paused_until"] > datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"):
        return True
    # Expired — clear it
    conn.execute("UPDATE repo_circuit_breaker SET paused_until=NULL, consecutive_failures=0, updated_at=CURRENT_TIMESTAMP WHERE repo=?", (repo,))
    conn.commit()
    return False


def record_repo_failure(conn: sqlite3.Connection, repo: str, reason: str):
    # Don't trip circuit breaker on infrastructure errors — only real code failures
    reason_lower = reason.lower()
    if any(pattern in reason_lower for pattern in INFRA_FAILURE_REASONS):
        log.info(
            "Circuit breaker NOT triggered — failure classified as infrastructure error (not repo fault): %s",
            reason[:100],
        )
        return

    from datetime import timedelta
    from git_ops import gh
    conn.execute("""
        INSERT INTO repo_circuit_breaker(repo, consecutive_failures, last_failure_reason, updated_at)
        VALUES(?, 1, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(repo) DO UPDATE SET
          consecutive_failures=consecutive_failures+1,
          last_failure_reason=excluded.last_failure_reason,
          updated_at=CURRENT_TIMESTAMP
    """, (repo, reason[:200]))
    conn.commit()
    row = conn.execute("SELECT consecutive_failures FROM repo_circuit_breaker WHERE repo=?", (repo,)).fetchone()
    if row and row["consecutive_failures"] >= REPO_CIRCUIT_BREAKER_THRESHOLD:
        paused_until = (datetime.now(timezone.utc) + timedelta(hours=REPO_CIRCUIT_BREAKER_PAUSE_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("""
            UPDATE repo_circuit_breaker SET paused_until=?, updated_at=CURRENT_TIMESTAMP WHERE repo=?
        """, (paused_until, repo))
        conn.commit()
        log.warning("Repo circuit breaker OPEN for %s — paused until %s", repo, paused_until)
        try:
            notify_circuit_breaker(repo, REPO_CIRCUIT_BREAKER_PAUSE_HOURS)
        except Exception:
            pass
        # Post GitHub issue alert
        try:
            gh(["issue", "create", "--repo", repo,
                "--title", f"bot: repo circuit breaker triggered — paused for {REPO_CIRCUIT_BREAKER_PAUSE_HOURS}h",
                "--body", f"The bot has seen {REPO_CIRCUIT_BREAKER_THRESHOLD} consecutive failures on this repo.\n\nLast failure: {reason}\n\nThe bot will resume after {paused_until} UTC.",
                "--label", "bug"], check=False)
        except Exception:
            pass


def record_repo_success(conn: sqlite3.Connection, repo: str):
    conn.execute("""
        INSERT INTO repo_circuit_breaker(repo, consecutive_failures, updated_at)
        VALUES(?, 0, CURRENT_TIMESTAMP)
        ON CONFLICT(repo) DO UPDATE SET consecutive_failures=0, paused_until=NULL, updated_at=CURRENT_TIMESTAMP
    """, (repo,))
    conn.commit()

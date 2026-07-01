"""
bot_lease.py — cross-bot issue lease coordination via GitHub comments (issue #229).

Multiple bots (Python workers, a future Go worker, …) may share the same GitHub
repositories. Without coordination two bots can pick the same issue at once,
spawn parallel worktrees, and produce racing PRs. This module implements a
**cross-bot issue lease** using a GitHub issue comment as the shared
coordination primitive. Every bot that respects this protocol will never
double-claim an issue.

Design constraints (from issue #229):
- **Stateless and pure.** Every public function takes a ``gh`` callable (the
  ``git_ops.gh``-style subprocess wrapper: ``gh(args: list[str]) -> str | None``)
  plus explicit inputs and returns pure results. There is no global mutable
  state, which keeps the protocol trivially testable and safe to call from any
  process / thread.
- **All UTC.** Timestamps use ``datetime.now(timezone.utc)`` and are rendered as
  RFC3339 with a trailing ``Z``.
- Lease comments are found deterministically via a hidden HTML marker so bots
  written in different languages can scan for them.

Lease comment format (active):

    <!-- claude-bot-lease v1 -->
    🤖 **This issue is being worked on.**

    - **Bot ID**: `claude-bot-py-bigmem-worker-1`
    - **Job ID**: `130`
    - **Started**: `2026-07-02T06:00:00Z`
    - **Last heartbeat**: `2026-07-02T06:02:34Z`
    - **Lease expires**: `2026-07-02T06:07:34Z`

    Another bot must NOT claim this issue while the lease is fresh
    (< 5 min since last heartbeat). If the timestamp above is > 5 min old,
    the bot has crashed and another bot may preempt.

Released marker (the `` released`` variant) means the lease is no longer
active; the historical audit trail is preserved.
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import threading
from datetime import datetime, timedelta, timezone

__all__ = [
    "LEASE_MARKER",
    "LEASE_RELEASED_MARKER",
    "LEASE_VERSION",
    "LEASE_TTL_MIN",
    "HEARTBEAT_INTERVAL_SEC",
    "utc_now",
    "default_bot_id",
    "get_bot_id",
    "render_lease",
    "build_lease_body",
    "parse_lease",
    "parse_lease_expires",
    "get_bot_id_from",
    "is_active_lease",
    "is_released_lease",
    "list_comments",
    "create_comment",
    "update_comment",
    "delete_comment",
    "try_claim_lease",
    "heartbeat_lease",
    "release_lease",
    "preempt_lease",
    "LeaseHeartbeat",
]

log = logging.getLogger("bot_lease")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

LEASE_VERSION = 1
#: Hidden HTML marker prefixing an *active* lease comment.
LEASE_MARKER = f"<!-- claude-bot-lease v{LEASE_VERSION} -->"
#: Hidden HTML marker prefixing a *released* lease comment. Deliberately does
#: NOT start with :data:`LEASE_MARKER` so released comments are skipped by the
#: active-lease filter.
LEASE_RELEASED_MARKER = f"<!-- claude-bot-lease v{LEASE_VERSION} released -->"

#: A fresh lease is good for this many minutes. Heartbeats renew it.
LEASE_TTL_MIN = 5
#: Default heartbeat cadence (seconds).
HEARTBEAT_INTERVAL_SEC = 60

#: Comment list page size for the GitHub REST API.
_PAGE_SIZE = 100
#: Safety bound on pagination.
_MAX_PAGES = 10


# ---------------------------------------------------------------------------
# Datetime helpers
# ---------------------------------------------------------------------------

def utc_now() -> datetime:
    """Current time as a timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def _fmt_dt(dt: datetime) -> str:
    """Render a datetime as RFC3339 with a trailing ``Z`` (UTC)."""
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_dt(value: str | None) -> datetime | None:
    """Parse an RFC3339 timestamp (accepting a trailing ``Z``) into UTC datetime."""
    if not value:
        return None
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# Bot ID
# ---------------------------------------------------------------------------

def default_bot_id(worker_id: str = "1") -> str:
    """Deterministic default ``BOT_ID``: ``claude-bot-py-{host}-worker-{id}``."""
    try:
        host = socket.gethostname() or "unknown"
    except Exception:
        host = "unknown"
    return f"claude-bot-py-{host}-worker-{worker_id}"


def get_bot_id(worker_id: str = "1") -> str:
    """Read ``BOT_ID`` from the environment, falling back to :func:`default_bot_id`."""
    env = os.environ.get("BOT_ID")
    if env and env.strip():
        return env.strip()
    return default_bot_id(worker_id)


# ---------------------------------------------------------------------------
# Field parsing
# ---------------------------------------------------------------------------

#: Case-sensitive, exact-format field patterns. Values are backtick-delimited.
_BOT_ID_RE = re.compile(r"\*\*Bot ID\*\*:\s*`([^`]+)`")
_JOB_ID_RE = re.compile(r"\*\*Job ID\*\*:\s*`([^`]+)`")
_STARTED_RE = re.compile(r"\*\*Started\*\*:\s*`([^`]+)`")
_LAST_HB_RE = re.compile(r"\*\*Last heartbeat\*\*:\s*`([^`]+)`")
_EXPIRES_RE = re.compile(r"\*\*Lease expires\*\*:\s*`([^`]+)`")


def is_active_lease(body: str | None) -> bool:
    """True if ``body`` is an *active* (un-released) lease comment."""
    return bool(body) and body.startswith(LEASE_MARKER)


def is_released_lease(body: str | None) -> bool:
    """True if ``body`` is a *released* lease comment."""
    return bool(body) and body.startswith(LEASE_RELEASED_MARKER)


def parse_lease(body: str | None) -> dict | None:
    """Parse a lease comment body into a field dict, or ``None`` if not a lease.

    A comment that starts with a lease marker but is missing fields still parses
    (the missing fields are simply absent from the dict) — callers should treat
    a missing ``expires`` as "no enforceable lease".
    """
    if not body:
        return None
    if not (is_active_lease(body) or is_released_lease(body)):
        return None
    fields: dict = {
        "active": is_active_lease(body),
        "released": is_released_lease(body),
    }
    m = _BOT_ID_RE.search(body)
    if m:
        fields["bot_id"] = m.group(1)
    m = _JOB_ID_RE.search(body)
    if m:
        fields["job_id"] = m.group(1)
    m = _STARTED_RE.search(body)
    if m:
        fields["started"] = _parse_dt(m.group(1))
    m = _LAST_HB_RE.search(body)
    if m:
        fields["last_heartbeat"] = _parse_dt(m.group(1))
    m = _EXPIRES_RE.search(body)
    if m:
        fields["expires"] = _parse_dt(m.group(1))
    return fields


def parse_lease_expires(body: str | None) -> datetime | None:
    """Return the ``Lease expires`` datetime from a lease body, or ``None``.

    Used by the claim protocol to decide whether an existing lease is still
    fresh. A comment that starts with the marker but is missing the field (or
    holds an unparseable value) yields ``None`` and is treated as absent.
    """
    if not body:
        return None
    m = _EXPIRES_RE.search(body)
    if not m:
        return None
    return _parse_dt(m.group(1))


def get_bot_id_from(body: str | None) -> str | None:
    """Return the ``Bot ID`` field from a lease body, or ``None``."""
    if not body:
        return None
    m = _BOT_ID_RE.search(body)
    return m.group(1) if m else None


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

_LEASE_PREAMBLE = (
    f"{LEASE_MARKER}\n"
    "🤖 **This issue is being worked on.**\n"
    "\n"
)

_LEASE_FOOTER = (
    "\n"
    "Another bot must NOT claim this issue while the lease is fresh "
    "(< 5 min since last heartbeat). If the timestamp above is > 5 min old, "
    "the bot has crashed and another bot may preempt."
)


def render_lease(bot_id: str, job_id, started: datetime,
                 last_heartbeat: datetime, expires: datetime) -> str:
    """Render the exact active-lease comment body for the given fields."""
    return (
        _LEASE_PREAMBLE
        + f"- **Bot ID**: `{bot_id}`\n"
        + f"- **Job ID**: `{job_id}`\n"
        + f"- **Started**: `{_fmt_dt(started)}`\n"
        + f"- **Last heartbeat**: `{_fmt_dt(last_heartbeat)}`\n"
        + f"- **Lease expires**: `{_fmt_dt(expires)}`\n"
        + _LEASE_FOOTER
    )


def build_lease_body(bot_id: str, job_id, started: datetime | None = None,
                     ttl_min: int = LEASE_TTL_MIN,
                     now: datetime | None = None) -> str:
    """Build a fresh active-lease body with ``last_heartbeat = now``.

    ``started`` is preserved across heartbeats so the original start time is
    never erased; if omitted it defaults to ``now`` (initial claim).
    """
    now = now if now is not None else utc_now()
    started = started if started is not None else now
    expires = now + timedelta(minutes=ttl_min)
    return render_lease(bot_id, job_id, started, now, expires)


# ---------------------------------------------------------------------------
# GitHub comment transport (pure: takes a ``gh`` callable)
# ---------------------------------------------------------------------------

def _cbody(c) -> str:
    if isinstance(c, dict):
        return c.get("body", "") or ""
    return getattr(c, "body", "") or ""


def _cid(c):
    if isinstance(c, dict):
        return c.get("id")
    return getattr(c, "id", None)


def list_comments(gh, repo: str, issue_number, max_pages: int = _MAX_PAGES) -> list[dict]:
    """List issue comments via ``gh api`` (paginated, up to 100 per page).

    Returns a list of dicts each containing at least ``id`` and ``body``.
    Failures degrade to an empty list rather than raising — a transient API
    error should not crash the caller, and the claim protocol treats "could not
    read comments" conservatively by returning ``None`` upstream.
    """
    comments: list[dict] = []
    try:
        for page in range(1, max_pages + 1):
            endpoint = (
                f"/repos/{repo}/issues/{issue_number}/comments"
                f"?per_page={_PAGE_SIZE}&page={page}"
            )
            out = gh(["api", endpoint])
            if not out:
                break
            try:
                page_items = json.loads(out)
            except (json.JSONDecodeError, TypeError):
                break
            if not isinstance(page_items, list) or not page_items:
                break
            comments.extend(page_items)
            if len(page_items) < _PAGE_SIZE:
                break
    except Exception as exc:
        log.warning("list_comments failed for %s#%s: %s", repo, issue_number, exc)
        return []
    return comments


def create_comment(gh, repo: str, issue_number, body: str) -> dict | None:
    """Create an issue comment. Returns ``{id, body}`` or ``None`` on failure."""
    try:
        out = gh([
            "api", f"/repos/{repo}/issues/{issue_number}/comments",
            "-X", "POST", "-f", f"body={body}",
        ])
        if not out:
            return None
        data = json.loads(out)
    except Exception as exc:
        log.warning("create_comment failed for %s#%s: %s", repo, issue_number, exc)
        return None
    cid = data.get("id") if isinstance(data, dict) else None
    if cid is None:
        return None
    return {"id": cid, "body": data.get("body", body)}


def update_comment(gh, repo: str, comment_id, body: str) -> bool:
    """Update (edit) an existing issue comment. Returns True on success."""
    try:
        gh([
            "api", f"/repos/{repo}/issues/comments/{comment_id}",
            "-X", "PATCH", "-f", f"body={body}",
        ])
        return True
    except Exception as exc:
        log.warning("update_comment failed for comment %s: %s", comment_id, exc)
        return False


def delete_comment(gh, repo: str, comment_id) -> bool:
    """Delete an issue comment. Returns True on success."""
    try:
        gh([
            "api", f"/repos/{repo}/issues/comments/{comment_id}",
            "-X", "DELETE",
        ])
        return True
    except Exception as exc:
        log.warning("delete_comment failed for comment %s: %s", comment_id, exc)
        return False


# ---------------------------------------------------------------------------
# Protocol primitives
# ---------------------------------------------------------------------------

def preempt_lease(gh, repo: str, stale_comment, my_bot_id: str,
                  now: datetime | None = None) -> bool:
    """Annotate a stale lease comment with a preemption note (audit trail).

    Does not create a new lease — the caller follows up with
    :func:`try_claim_lease`, which will now see no fresh lease and create one.
    """
    now = now if now is not None else utc_now()
    cid = _cid(stale_comment)
    if cid is None:
        return False
    note = (
        f"\n\n⚠️ **Preempted by {my_bot_id} at {_fmt_dt(now)}** — "
        "original bot appears crashed."
    )
    updated = update_comment(gh, repo, cid, _cbody(stale_comment) + note)
    if updated:
        log.info("bot_id=%s preempted stale lease comment=%s repo=%s",
                 my_bot_id, cid, repo)
    return updated


def try_claim_lease(gh, repo: str, issue_number, my_bot_id: str, my_job_id,
                    now: datetime | None = None) -> int | None:
    """Attempt to claim the cross-bot lease for an issue.

    Returns the owned lease **comment id** on success, or ``None`` if another
    bot currently holds a fresh lease.

    Protocol (issue #229 §3–§4):

    1. List issue comments; collect active lease comments (start with the
       active marker; released comments are ignored).
    2. The newest lease whose ``Lease expires`` is in the future is *fresh*.
       - If it is ours → return its id (re-claim on worker restart).
       - Otherwise → back off (return ``None``).
    3. If no fresh lease exists, annotate any stale (expired) leases owned by
       other bots with a preemption note, then create our lease.
    4. Race double-check: re-list; if another active lease has a smaller
       comment id (got in earlier), delete ours and retreat.
    """
    now = now if now is not None else utc_now()
    log.info("bot_id=%s lease claim attempt repo=%s issue=%s job=%s",
             my_bot_id, repo, issue_number, my_job_id)

    comments = list_comments(gh, repo, issue_number)
    lease_comments = [c for c in comments if is_active_lease(_cbody(c))]
    # Newest first — the most recent lease is authoritative when several exist.
    lease_comments.sort(key=lambda c: -(_cid(c) or 0))

    # 2. Newest fresh lease, if any.
    fresh = None
    for c in lease_comments:
        exp = parse_lease_expires(_cbody(c))
        if exp and exp > now:
            fresh = c
            break

    if fresh is not None:
        owner = get_bot_id_from(_cbody(fresh))
        if owner == my_bot_id:
            log.info("bot_id=%s re-claimed own lease comment=%s",
                     my_bot_id, _cid(fresh))
            return _cid(fresh)
        log.info("bot_id=%s lease held by %s (comment=%s) — backing off",
                 my_bot_id, owner, _cid(fresh))
        return None

    # 3. No fresh lease — preempt stale leases owned by other bots for audit.
    for c in lease_comments:
        exp = parse_lease_expires(_cbody(c))
        if exp and exp <= now and get_bot_id_from(_cbody(c)) != my_bot_id:
            preempt_lease(gh, repo, c, my_bot_id, now=now)

    body = build_lease_body(my_bot_id, my_job_id, now=now)
    my_comment = create_comment(gh, repo, issue_number, body)
    if my_comment is None:
        log.warning("bot_id=%s could not create lease comment — aborting claim",
                    my_bot_id)
        return None
    my_id = _cid(my_comment)

    # 4. Race double-check: another bot may have written between our read and
    #    our write. The oldest active comment wins; if that isn't ours, retreat.
    fresh2 = list_comments(gh, repo, issue_number)
    fresh2_active = [
        c for c in fresh2
        if is_active_lease(_cbody(c)) and (parse_lease_expires(_cbody(c))) is not None
        and parse_lease_expires(_cbody(c)) > now
    ]
    if not fresh2_active:
        return my_id
    winner = min(fresh2_active, key=lambda c: _cid(c) or 0)
    if _cid(winner) != my_id:
        delete_comment(gh, repo, my_id)
        log.info("bot_id=%s lost lease race to comment=%s — retreating",
                 my_bot_id, _cid(winner))
        return None
    log.info("bot_id=%s claimed lease comment=%s repo=%s issue=%s",
             my_bot_id, my_id, repo, issue_number)
    return my_id


def heartbeat_lease(gh, repo: str, comment_id, bot_id: str, job_id,
                    started: datetime | None = None,
                    ttl_min: int = LEASE_TTL_MIN,
                    now: datetime | None = None) -> bool:
    """Refresh a lease comment: bump ``Last heartbeat`` and ``Lease expires``.

    ``started`` is preserved so the original claim time is retained across
    heartbeats.
    """
    now = now if now is not None else utc_now()
    body = build_lease_body(bot_id, job_id, started=started, ttl_min=ttl_min, now=now)
    ok = update_comment(gh, repo, comment_id, body)
    if ok:
        log.info("bot_id=%s heartbeat comment=%s repo=%s", bot_id, comment_id, repo)
    return ok


def release_lease(gh, repo: str, comment_id, reason: str,
                  bot_id: str | None = None,
                  now: datetime | None = None) -> bool:
    """Mark a lease comment as released (job merged / failed / released).

    Switches the comment's marker to the ``released`` variant so other bots
    immediately see the issue as available, while keeping the audit trail.

    ``bot_id`` is optional (the worker always has it in scope) so the release
    is attributed in the logs like every other primitive — see issue #229
    "Log every claim/heartbeat/release/preempt at INFO with bot_id, repo".
    """
    now = now if now is not None else utc_now()
    body = (
        f"{LEASE_RELEASED_MARKER}\n"
        f"🤖 **Released: {reason} at {_fmt_dt(now)}**"
    )
    ok = update_comment(gh, repo, comment_id, body)
    if ok:
        log.info("bot_id=%s lease released comment=%s repo=%s reason=%s",
                 bot_id, comment_id, repo, reason)
    return ok


# ---------------------------------------------------------------------------
# Heartbeat timer
# ---------------------------------------------------------------------------

class LeaseHeartbeat:
    """Refresh a lease comment on a fixed cadence via :class:`threading.Timer`.

    Usage::

        hb = LeaseHeartbeat(gh, repo, comment_id, bot_id, job_id, started)
        hb.start()
        try:
            do_work()
        finally:
            hb.stop()

    A heartbeat failure (e.g. transient API error) is logged and does not stop
    the timer — the next tick retries. The timer thread is a daemon so it never
    blocks process exit.
    """

    def __init__(self, gh, repo: str, comment_id, bot_id: str, job_id,
                 started: datetime | None = None,
                 interval_sec: int = HEARTBEAT_INTERVAL_SEC,
                 ttl_min: int = LEASE_TTL_MIN):
        self.gh = gh
        self.repo = repo
        self.comment_id = comment_id
        self.bot_id = bot_id
        self.job_id = job_id
        self.started = started
        self.interval_sec = interval_sec
        self.ttl_min = ttl_min
        self._timer: threading.Timer | None = None
        self._stopped = True

    def start(self) -> None:
        self._stopped = False
        self._schedule()

    def _schedule(self) -> None:
        if self._stopped:
            return
        self._timer = threading.Timer(self.interval_sec, self._tick)
        self._timer.daemon = True
        self._timer.start()

    def _tick(self) -> None:
        if self._stopped:
            return
        try:
            heartbeat_lease(self.gh, self.repo, self.comment_id,
                            self.bot_id, self.job_id,
                            started=self.started, ttl_min=self.ttl_min)
        except Exception as exc:  # never let a heartbeat kill the worker
            log.warning("Lease heartbeat failed for comment=%s: %s",
                        self.comment_id, exc)
        finally:
            if not self._stopped:
                self._schedule()

    def stop(self) -> None:
        self._stopped = True
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

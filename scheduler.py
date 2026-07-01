#!/usr/bin/env python3
"""
Claude Bot Scheduler — polls GitHub for labeled issues and enqueues jobs.

Permission model:
- Organization members: issues with 'claude' label are enqueued immediately.
- External contributors: bot enters a discussion loop, evaluates maturity and
  long-term alignment, and only enqueues if the proposal is approved.
"""

import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import yaml

from db import open_db, DB_PATH, assert_preflight_ok as _assert_preflight_ok, record_repair
from model_registry import model_for_tier, DEFAULT_AI_MODEL

# Lazy import — discussion_responder is optional and only called periodically.
try:
    from discussion_responder import run_discussion_responder as _run_discussion_responder
except ImportError:
    _run_discussion_responder = None

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [scheduler] %(levelname)s %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("scheduler")

REPOS_CONFIG_PATH = os.environ.get("REPOS_CONFIG_PATH", "/srv/claude-bot/repos.yml")
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "120"))
GH_TOKEN = os.environ.get("GH_TOKEN", "")
ANTHROPIC_AUTH_TOKEN = os.environ.get("ANTHROPIC_AUTH_TOKEN", "")
ANTHROPIC_BASE_URL = os.environ.get("ANTHROPIC_BASE_URL", "https://api.z.ai/api/anthropic")

# Seconds to wait before resuming AI-based deliberation after rate limit recovery.
# Prevents immediately hammering the provider with scoring/discussion calls
# the instant the rate limit window expires.
RATE_LIMIT_DELIBERATION_DELAY = int(os.environ.get("RATE_LIMIT_DELIBERATION_DELAY", "30"))

# Timestamp of the last rate-limit → ok recovery detected by the scheduler.
# Used to enforce the deliberation delay after recovery.
_rate_limit_deliberation_time: float = 0.0

# Minimum seconds between re-evaluating the same external discussion
DISCUSSION_REEVAL_INTERVAL = int(os.environ.get("DISCUSSION_REEVAL_INTERVAL", "21600"))  # 6h

# Membership cache: {"org/login": (is_member: bool, timestamp: float)}
MEMBER_CACHE_FILE = os.environ.get("MEMBER_CACHE_FILE", "/srv/claude-bot/member-cache.json")
MEMBER_CACHE_TTL = 3600  # 1 hour

# Labels that indicate the issue was filed by our own patrol/bot processes
# and should bypass external review.
_PATROL_LABELS = frozenset({"patrol", "self-fix"})

# Bot accounts that are always treated as org members (defense-in-depth).
_TRUSTED_BOT_LOGINS = frozenset({"telleroutlook"})

# Far-future timestamp used for permanent member-cache entries.
_PERMANENT_CACHE_TS = 9999999999.0  # 2286-11-20


def _load_member_cache() -> dict:
    try:
        if Path(MEMBER_CACHE_FILE).exists():
            with open(MEMBER_CACHE_FILE, encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return {}


def _save_member_cache(cache: dict):
    try:
        # Only save entries not yet expired
        now = time.time()
        fresh = {k: v for k, v in cache.items() if now - v[1] < MEMBER_CACHE_TTL}
        with open(MEMBER_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(fresh, f)
    except Exception:
        pass


_member_cache: dict = _load_member_cache()

# Permanently cache bot accounts as org members so they are never treated as
# external.  Uses a far-future timestamp that survives _save_member_cache's
# TTL filter (now - far_future is negative < TTL).
for _org in ("WasmAgent",):
    for _login in _TRUSTED_BOT_LOGINS:
        _member_cache[f"{_org}/{_login}"] = (True, _PERMANENT_CACHE_TS)

# Tracks repos that need dep reanalysis (populated on new jobs or recent merges)
_repos_needing_dep_reanalysis: set[str] = set()

# Timestamp of last dep health check (0 → runs on first cycle)
_last_dep_health_check: float = 0.0

# Counter for periodic stale dep cleanup (runs every 10 cycles)
_dep_cleanup_counter: int = 0


# ---------------------------------------------------------------------------
# GitHub helpers
# ---------------------------------------------------------------------------

def _gh_env() -> dict:
    env = os.environ.copy()
    if GH_TOKEN:
        env["GH_TOKEN"] = GH_TOKEN
    return env


def gh(args: list[str], capture: bool = True, check: bool = False) -> str | None:
    try:
        result = subprocess.run(
            ["gh"] + args,
            capture_output=capture,
            text=True,
            timeout=30,
            env=_gh_env(),
        )
        if check and result.returncode != 0:
            raise RuntimeError(f"gh failed: {result.stderr.strip()}")
        if result.returncode != 0:
            log.warning("gh %s failed: %s", " ".join(args[:3]), (result.stderr or "").strip())
            return None
        return result.stdout.strip() if capture else None
    except subprocess.TimeoutExpired:
        log.warning("gh %s timed out", " ".join(args[:3]))
        return None
    except FileNotFoundError:
        log.error("gh CLI not found in PATH")
        return None


def gh_issue_list(repo: str, label: str) -> list[dict]:
    out = gh([
        "issue", "list", "--repo", repo, "--label", label,
        "--state", "open", "--json", "number,title,body,labels,author,createdAt",
        "--limit", "50",
    ])
    if not out:
        return []
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        log.warning("Failed to parse issue list for %s", repo)
        return []


def gh_issue_comments(repo: str, issue_number: int) -> list[dict]:
    out = gh([
        "issue", "view", str(issue_number), "--repo", repo,
        "--json", "comments",
        "--jq", ".comments",
    ])
    if not out:
        return []
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return []


def has_human_member_comment(comments: list[dict], org: str, bot_login: str = "github-actions[bot]") -> bool:
    """Return True if any comment is from a human org member (not a bot)."""
    for c in comments:
        author = (c.get("author") or {}).get("login", "")
        if not author:
            continue
        # Skip known bots
        if author.endswith("[bot]") or author == bot_login:
            continue
        # Check if this commenter is an org member
        if is_org_member(org, author):
            return True
    return False


def gh_post_comment(repo: str, issue_number: int, body: str) -> str | None:
    """Post a comment and return its node_id/URL."""
    out = gh([
        "issue", "comment", str(issue_number),
        "--repo", repo,
        "--body", body,
    ])
    return out


def gh_close_issue(repo: str, issue_number: int, comment: str):
    gh_post_comment(repo, issue_number, comment)
    gh(["issue", "close", str(issue_number), "--repo", repo])


# ---------------------------------------------------------------------------
# Org membership check
# ---------------------------------------------------------------------------

def org_from_repo(repo: str) -> str:
    return repo.split("/")[0]


def is_org_member(org: str, login: str) -> bool:
    """Check if login is a member of the org. Fails open (returns True) on API errors."""
    # Trusted bot accounts are always treated as org members (defense-in-depth).
    if login in _TRUSTED_BOT_LOGINS:
        _member_cache[f"{org}/{login}"] = (True, time.time())
        log.debug("Membership %s/%s: True (trusted bot)", org, login)
        return True

    cache_key = f"{org}/{login}"
    cached = _member_cache.get(cache_key)
    if cached:
        result, ts = cached
        if time.time() - ts < MEMBER_CACHE_TTL:
            return result

    result = subprocess.run(
        ["gh", "api", f"orgs/{org}/members/{login}"],
        capture_output=True, text=True, timeout=15, env=_gh_env(),
    )

    if result.returncode == 0:
        is_member = True
    elif "404" in (result.stderr or "") or "Not Found" in (result.stderr or ""):
        is_member = False
    else:
        # API error / insufficient permissions — fail open to avoid blocking legit contributors
        log.warning("Membership check failed for %s/%s (%s) — treating as member",
                    org, login, (result.stderr or "").strip()[:100])
        is_member = True

    _member_cache[cache_key] = (is_member, time.time())
    _save_member_cache(_member_cache)
    log.debug("Membership %s/%s: %s", org, login, is_member)
    return is_member


# ---------------------------------------------------------------------------
# Tier helpers
# ---------------------------------------------------------------------------

def determine_tiers(labels: set[str], repo_cfg: dict) -> tuple[str, str, bool]:
    model_tier = "normal"
    if repo_cfg.get("docs_label", "claude-docs") in labels:
        model_tier = "docs"
    elif repo_cfg.get("hard_label", "claude-hard") in labels:
        model_tier = "hard"
    review_tier = "deep" if repo_cfg.get("deep_review_label", "claude-deep-review") in labels else "light"
    automerge = (
        repo_cfg.get("automerge_default", True)
        and repo_cfg.get("no_automerge_label", "claude-no-automerge") not in labels
    )
    return model_tier, review_tier, automerge



# ---------------------------------------------------------------------------
# AI helpers (shared by scoring + discussion evaluation)
# ---------------------------------------------------------------------------

def call_ai(prompt: str, max_tokens: int = 1024, model: str = DEFAULT_AI_MODEL) -> str | None:
    """Call Z.AI directly. Uses DEFAULT_AI_MODEL for all planning/analysis tasks."""
    if not ANTHROPIC_AUTH_TOKEN:
        return None
    try:
        import urllib.request
        payload = json.dumps({
            "model": model,
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}],
        }).encode()
        req = urllib.request.Request(
            f"{ANTHROPIC_BASE_URL.rstrip('/')}/v1/messages",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "x-api-key": ANTHROPIC_AUTH_TOKEN,
                "anthropic-version": "2023-06-01",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read())
        return data["content"][0]["text"].strip()
    except Exception as e:
        log.warning("AI call failed: %s", e)
        return None


def parse_json_from_ai(text: str) -> dict | list | None:
    if not text:
        return None
    cleaned = re.sub(r"^```(?:json)?\s*", "", text.strip())
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        m = re.search(r'\{.*\}', cleaned, re.DOTALL)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                pass
    return None


# ---------------------------------------------------------------------------
# AI priority + dependency analysis (single batch call)
# ---------------------------------------------------------------------------

SCORE_AND_DEPS_PROMPT = """\
You are a task scheduler for an autonomous software development bot.
Given a list of GitHub issues (possibly from multiple repos), do two things:

*** UNBLOCKING-FIRST PRIORITY PRINCIPLE ***
Issues that UNBLOCK other issues take precedence over all else (except
production incidents/crashes/security).  If resolving issue A allows
issues B, C, and D to proceed, then A MUST receive a significantly
lower (higher-priority) score — even if A would otherwise fall into a
lower-urgency tier.  Always identify blocking dependencies (step 2)
FIRST, then apply this principle when scoring:
  - An issue that blocks ≥1 other issue: score at most 15 (unless it
    is itself a production incident, in which case 1–5).
  - An issue that blocks ≥3 other issues: score at most 5.
  - If two issues have the same tier, the one that unblocks more work
    gets the lower score.
  - Quick-completing tasks that unblock others are preferred over
    longer tasks of the same tier.
****************************************

1. Score each issue with a priority from 1 to 100 (lower = execute first).
   Scoring (apply the unblocking-first principle above as an override):
    1–15:  Production incident / crash / security / blocks other work
   16–30:  Important bug affecting core functionality
   31–50:  Normal feature or bug, clear acceptance criteria
   51–70:  Improvement, refactor, lower urgency
   71–85:  Documentation, README, minor cleanup
   86–100: Nice-to-have, cosmetic
   Cross-repo: treat issues equally regardless of repo.

2. Identify dependencies: if issue B cannot start until issue A is merged
   (because B builds on A's code, schema, or output), list A's id in B's depends_on.
   Only list DIRECT blocking dependencies (not "nice to have" ordering).
   If there are no dependencies, use an empty array.
   Only reference ids that appear in this list.

Return ONLY a JSON array, no other text:
[
  {
    "id": <issue id from input>,
    "priority": <1-100>,
    "reason": "<one sentence>",
    "depends_on": [<id>, ...]
  },
  ...
]

Issues:
"""


def score_and_analyze_deps(issues: list[dict]) -> dict[int, dict]:
    """
    Single AI call: returns {job_id: {"priority": int, "reason": str, "depends_on": [job_id, ...]}}
    """
    if not issues:
        return {}
    issue_text = json.dumps([
        {
            "id": i["job_id"],
            "repo": i["repo"],
            "issue_number": i["issue_number"],
            "title": i["title"],
            "body": (i["body"] or "")[:400],
            "labels": i["labels"],
            "model_tier": i["model_tier"],
        }
        for i in issues
    ], ensure_ascii=False, indent=2)

    text = call_ai(SCORE_AND_DEPS_PROMPT + issue_text, max_tokens=2048)
    parsed = parse_json_from_ai(text)
    if not isinstance(parsed, list):
        return {}

    result = {}
    valid_ids = {i["job_id"] for i in issues}
    for item in parsed:
        try:
            job_id = int(item["id"])
            priority = max(1, min(100, int(item.get("priority", 100))))
            reason = str(item.get("reason", ""))[:200]
            depends_on = [
                int(d) for d in item.get("depends_on", [])
                if int(d) in valid_ids and int(d) != job_id
            ]
            result[job_id] = {"priority": priority, "reason": reason, "depends_on": depends_on}
        except (KeyError, ValueError, TypeError):
            pass

    log.info("AI scored %d issue(s) with dependency analysis", len(result))
    return result


def heuristic_priority(title: str, model_tier: str) -> tuple[int, str]:
    t = title.lower()
    if any(w in t for w in ("crash", "critical", "urgent", "security", "data loss")):
        return 15, "heuristic: critical keyword"
    if any(w in t for w in ("unblock", "blocks", "blocking", "dependency", "prerequisite",
                             "gate ", "enabler", "unblocks")):
        return 10, "heuristic: unblocking-first (blocks other work)"
    if any(w in t for w in ("bug", "fix", "error", "fail", "regression")):
        return 35, "heuristic: bug/fix keyword"
    if model_tier == "docs":
        return 75, "heuristic: docs label"
    if model_tier == "hard":
        return 55, "heuristic: hard label"
    return 60, "heuristic: normal task"


def score_and_analyze_deps_with_suffix(issues: list[dict], suffix: str) -> dict[int, dict]:
    """Like score_and_analyze_deps but appends a suffix to the prompt."""
    if not issues:
        return {}
    issue_text = json.dumps([
        {
            "id": i["job_id"],
            "repo": i["repo"],
            "issue_number": i["issue_number"],
            "title": i["title"],
            "body": (i["body"] or "")[:400],
            "labels": i["labels"],
            "model_tier": i["model_tier"],
        }
        for i in issues
    ], ensure_ascii=False, indent=2)
    text = call_ai(SCORE_AND_DEPS_PROMPT + issue_text + suffix, max_tokens=2048)
    parsed = parse_json_from_ai(text)
    if not isinstance(parsed, list):
        return {}
    result = {}
    valid_ids = {i["job_id"] for i in issues}
    for item in parsed:
        try:
            job_id = int(item["id"])
            priority = max(1, min(100, int(item.get("priority", 100))))
            reason = str(item.get("reason", ""))[:200]
            depends_on = [
                int(d) for d in item.get("depends_on", [])
                if int(d) in valid_ids and int(d) != job_id
            ]
            result[job_id] = {"priority": priority, "reason": reason, "depends_on": depends_on}
        except (KeyError, ValueError, TypeError):
            pass
    return result


def detect_cycles(scores: dict[int, dict]) -> list[int]:
    """Return list of job_ids involved in cycles. Uses DFS."""
    in_cycle: list[int] = []
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {jid: WHITE for jid in scores}

    def dfs(jid: int) -> bool:
        color[jid] = GRAY
        for dep in scores.get(jid, {}).get("depends_on", []):
            if dep not in color:
                continue
            if color[dep] == GRAY:
                if jid not in in_cycle:
                    in_cycle.append(jid)
                if dep not in in_cycle:
                    in_cycle.append(dep)
                return True
            if color[dep] == WHITE and dfs(dep):
                if jid not in in_cycle:
                    in_cycle.append(jid)
                return True
        color[jid] = BLACK
        return False

    for jid in list(scores.keys()):
        if color[jid] == WHITE:
            dfs(jid)
    return in_cycle


def assign_priorities(conn: sqlite3.Connection, new_jobs: list[dict]):
    """Score new jobs and write priority + dependency graph to DB."""
    if not new_jobs:
        return

    if len(new_jobs) == 1:
        job = new_jobs[0]
        priority, reason = heuristic_priority(job["title"], job["model_tier"])
        conn.execute(
            "UPDATE jobs SET priority=?, priority_reason=?, depends_on_jobs=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (priority, reason, "[]", job["job_id"]),
        )
        conn.commit()
        log.info("Priority job %d → %d (%s)", job["job_id"], priority, reason)
        return

    scores = score_and_analyze_deps(new_jobs)

    # Cycle detection — max 1 retry with explicit "no cycles" instruction
    cycles = detect_cycles(scores)
    if cycles:
        log.warning("Circular dependencies detected involving jobs %s — retrying analysis", cycles)
        retry_prompt_suffix = (
            "\n\nIMPORTANT: The previous analysis produced circular dependencies. "
            "Do NOT create circular depends_on relationships. "
            "If A depends on B, then B must NOT depend on A (directly or transitively). "
            "When in doubt, use an empty depends_on array."
        )
        retry_issues = [i for i in new_jobs if i["job_id"] in cycles]
        if retry_issues:
            # Re-score only the jobs involved in cycles
            retry_scores = score_and_analyze_deps_with_suffix(retry_issues, retry_prompt_suffix)
            scores.update(retry_scores)
            # Second check — if still cyclic, clear deps for involved jobs
            cycles2 = detect_cycles(scores)
            if cycles2:
                log.warning("Cycles persist after retry for jobs %s — clearing their deps", cycles2)
                for jid in cycles2:
                    if jid in scores:
                        scores[jid]["depends_on"] = []

    for job in new_jobs:
        job_id = job["job_id"]
        if "priority:critical" in job.get("labels", []):
            conn.execute("UPDATE jobs SET priority=1, priority_reason='priority:critical label', updated_at=CURRENT_TIMESTAMP WHERE id=?", (job_id,))
            log.info("Critical priority override: job %d → p=1", job_id)
            continue
        if job_id in scores:
            s = scores[job_id]
            priority, reason = s["priority"], s["reason"]
            depends_on = s["depends_on"]
        else:
            priority, reason = heuristic_priority(job["title"], job["model_tier"])
            depends_on = []

        conn.execute(
            "UPDATE jobs SET priority=?, priority_reason=?, depends_on_jobs=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (priority, reason, json.dumps(depends_on), job_id),
        )
        dep_str = f" depends_on={depends_on}" if depends_on else ""
        log.info("Priority %s#%d → %d%s: %s",
                 job["repo"], job["issue_number"], priority, dep_str, reason)

    conn.commit()

    # Log dependency graph summary
    deps_found = [(j["job_id"], scores[j["job_id"]]["depends_on"])
                  for j in new_jobs if j["job_id"] in scores and scores[j["job_id"]]["depends_on"]]
    if deps_found:
        log.info("Dependency graph:")
        for job_id, deps in deps_found:
            log.info("  job %d depends on: %s", job_id, deps)


# ---------------------------------------------------------------------------
# Dynamic priority scoring (issue #101)
# ---------------------------------------------------------------------------

# Tuning knobs — all configurable via environment variables.
_DYN_AGE_WEIGHT = float(os.environ.get("DYN_AGE_WEIGHT", "1.0"))
_DYN_AGE_CAP = int(os.environ.get("DYN_AGE_CAP", "20"))
_DYN_AGE_GRACE_HOURS = float(os.environ.get("DYN_AGE_GRACE_HOURS", "1.0"))
_DYN_RETRY_WEIGHT = float(os.environ.get("DYN_RETRY_WEIGHT", "2.0"))
_DYN_RETRY_CAP = int(os.environ.get("DYN_RETRY_CAP", "10"))
_DYN_BLOCKER_WEIGHT = float(os.environ.get("DYN_BLOCKER_WEIGHT", "3.0"))
_DYN_BLOCKER_CAP = int(os.environ.get("DYN_BLOCKER_CAP", "15"))


def _compute_dynamic_priority(
    base_priority: int,
    created_at: str,
    retry_count: int,
    ci_retry_count: int,
    review_retry_count: int,
    pending_dependents: int,
) -> tuple[int, str]:
    """Return (dynamic_priority, reason) for a single active job.

    Scoring model (lower number = higher priority):
      - Age boost:  long-waiting jobs rise (anti-starvation).
      - Retry penalty: repeatedly-failing jobs sink.
      - Blocking bonus: jobs that unblock others rise.

    Returns the clamped 1-100 dynamic priority and a human-readable reason.
    """
    parts: list[str] = []

    # --- age boost (anti-starvation) ---
    try:
        created_ts = time.mktime(time.strptime(created_at, "%Y-%m-%d %H:%M:%S"))
    except (ValueError, TypeError, OSError):
        created_ts = time.time()  # treat as brand-new if unparseable
    age_hours = (time.time() - created_ts) / 3600.0
    effective_age = max(0.0, age_hours - _DYN_AGE_GRACE_HOURS)
    age_boost = min(_DYN_AGE_CAP, int(effective_age * _DYN_AGE_WEIGHT))
    if age_boost > 0:
        parts.append(f"age={age_hours:.1f}h(-{age_boost})")

    # --- retry penalty ---
    total_retries = retry_count + ci_retry_count + review_retry_count
    retry_penalty = min(_DYN_RETRY_CAP, int(total_retries * _DYN_RETRY_WEIGHT))
    if retry_penalty > 0:
        parts.append(f"retries={total_retries}(+{retry_penalty})")

    # --- blocking bonus ---
    blocking_bonus = min(_DYN_BLOCKER_CAP, int(pending_dependents * _DYN_BLOCKER_WEIGHT))
    if blocking_bonus > 0:
        parts.append(f"blocks={pending_dependents}(-{blocking_bonus})")

    dynamic = max(1, min(100, base_priority - age_boost + retry_penalty - blocking_bonus))

    reason = "dynamic: " + ", ".join(parts) if parts else "dynamic: no adjustment"
    return dynamic, reason


def recalculate_dynamic_priorities(conn: sqlite3.Connection) -> int:
    """Recompute ``dynamic_priority`` for every active job.

    Returns the number of jobs whose dynamic priority changed (or were
    written for the first time).

    The function is safe to call every scheduler tick — it is a lightweight
    SQL-heavy computation with no AI calls.
    """
    # Fetch all active jobs with the data needed for scoring.
    rows = conn.execute("""
        SELECT id, priority, created_at,
               retry_count, ci_retry_count, review_retry_count,
               depends_on_jobs
        FROM jobs
        WHERE state IN ('pending','fixing','remote_ci_failed','review_failed')
    """).fetchall()

    if not rows:
        return 0

    # Build a lookup: job_id → count of pending jobs that depend on it.
    # (A job's depends_on_jobs is a JSON array of job IDs it depends *on*,
    #  so we invert the relationship here.)
    blocker_count: dict[int, int] = {}
    active_ids = {r["id"] for r in rows}
    for r in rows:
        try:
            deps = json.loads(r["depends_on_jobs"] or "[]")
        except (json.JSONDecodeError, TypeError):
            deps = []
        for dep_id in deps:
            if dep_id in active_ids:
                blocker_count[dep_id] = blocker_count.get(dep_id, 0) + 1

    changed = 0
    for r in rows:
        job_id = r["id"]
        base = r["priority"]
        created = r["created_at"] or ""
        pending_deps = blocker_count.get(job_id, 0)

        dynamic, reason = _compute_dynamic_priority(
            base_priority=base,
            created_at=created,
            retry_count=r["retry_count"],
            ci_retry_count=r["ci_retry_count"],
            review_retry_count=r["review_retry_count"],
            pending_dependents=pending_deps,
        )

        # Check if the value actually changed to avoid needless writes.
        existing = conn.execute(
            "SELECT dynamic_priority FROM jobs WHERE id=?", (job_id,)
        ).fetchone()
        if existing is not None and existing["dynamic_priority"] == dynamic:
            continue

        conn.execute(
            "UPDATE jobs SET dynamic_priority=?, dynamic_priority_reason=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (dynamic, reason, job_id),
        )
        changed += 1

    if changed:
        conn.commit()
        log.info("Dynamic priority: updated %d job(s)", changed)

    return changed


# ---------------------------------------------------------------------------
# External contributor discussion flow
# ---------------------------------------------------------------------------

INITIAL_RESPONSE_PROMPT = """\
You are a helpful bot for an open-source project. An external contributor has opened an issue.

Repository: {repo}
Issue title: {title}
Issue body:
{body}

Write a friendly, concise GitHub comment (in English) that:
1. Thanks the contributor and acknowledges their proposal.
2. Briefly summarizes your understanding of what they are proposing.
3. Asks 1–3 focused clarifying questions if the proposal needs more context,
   or confirms it is clear and says what additional discussion is needed before automation can proceed.
4. Explains transparently that this project uses an automated bot, and that
   external contributions go through a discussion review before being scheduled.

Keep it under 200 words. Do not make any promises about implementation.
Return only the comment text, no JSON wrapper.
"""

EVALUATION_PROMPT = """\
You are a senior maintainer reviewing an external contributor's GitHub issue proposal.

Repository: {repo}
Project context: This is an automated software development bot infrastructure project.

Issue title: {title}
Issue body:
{body}

Discussion so far (comments):
{comments}

Evaluate whether this proposal should be accepted for automated implementation.

Criteria:
1. Is the proposal well-defined with clear, testable acceptance criteria?
2. Does it align with the project's long-term interests (reliability, security, maintainability)?
3. Is the scope reasonable (not a massive refactor without justification)?
4. Has the contributor engaged constructively with questions?
5. Are there any security, quality, or scope concerns?

Return JSON only:
{{
  "decision": "approve" | "reject" | "needs_more_info",
  "reason": "<one or two sentences explaining the decision>",
  "response_comment": "<friendly GitHub comment to post, in English, max 150 words>"
}}

Be fair but maintain high standards. Reject proposals that are vague, out of scope, or potentially harmful.
"""


def generate_initial_response(repo: str, title: str, body: str) -> str:
    prompt = INITIAL_RESPONSE_PROMPT.format(repo=repo, title=title, body=(body or "")[:800])
    text = call_ai(prompt, max_tokens=512)
    if text:
        return text
    # Fallback
    return (
        f"Thank you for opening this issue! 👋\n\n"
        f"This project uses an automated development bot. External contributions go through "
        f"a discussion review before being scheduled for implementation.\n\n"
        f"Could you clarify:\n"
        f"- What specific problem does this solve?\n"
        f"- What would a successful implementation look like?\n\n"
        f"Once we have enough context, this will be evaluated for inclusion."
    )


def evaluate_discussion(repo: str, title: str, body: str, comments: list[dict]) -> dict:
    """
    Returns {"decision": "approve"|"reject"|"needs_more_info",
             "reason": str, "response_comment": str}
    """
    comments_text = "\n\n".join(
        f"@{c.get('author', {}).get('login', '?')} ({c.get('createdAt', '')}):\n{c.get('body', '')[:400]}"
        for c in comments[-20:]  # last 20 comments
    ) or "(no comments yet)"

    prompt = EVALUATION_PROMPT.format(
        repo=repo, title=title,
        body=(body or "")[:800],
        comments=comments_text,
    )
    text = call_ai(prompt, max_tokens=600)
    parsed = parse_json_from_ai(text)

    if isinstance(parsed, dict) and "decision" in parsed:
        return parsed

    # Fallback: needs more info
    return {
        "decision": "needs_more_info",
        "reason": "Could not evaluate automatically.",
        "response_comment": "Thanks for the discussion so far. We need a bit more context before this can be scheduled.",
    }


def reanalyze_existing_deps(conn: sqlite3.Connection, repos: list[str] | None = None):
    """
    For repos that have multiple pending jobs but no dependency data yet,
    re-run the AI analysis to fill in depends_on_jobs.
    Runs at most once per scheduler cycle, only if there are unanalyzed jobs.
    Optional repos filter: only reanalyze jobs belonging to those repos.
    """
    # Find repos with 2+ pending jobs that haven't been dependency-analyzed
    query = """
        SELECT repo, COUNT(*) as cnt
        FROM jobs
        WHERE state IN ('pending','fixing','remote_ci_failed','review_failed')
          AND (depends_on_jobs IS NULL OR depends_on_jobs = '[]')
          AND author_is_member = 1
        GROUP BY repo
        HAVING cnt >= 2
    """
    if repos:
        placeholders = ",".join("?" * len(repos))
        query = query.replace(
            "author_is_member = 1",
            f"author_is_member = 1 AND repo IN ({placeholders})"
        )
        rows = conn.execute(query, repos).fetchall()
    else:
        rows = conn.execute(query).fetchall()

    for repo_row in rows:
        repo = repo_row["repo"]
        jobs = conn.execute("""
            SELECT id, issue_number, title, body, model_tier, labels_json
            FROM jobs
            WHERE repo=? AND state IN ('pending','fixing','remote_ci_failed','review_failed')
              AND author_is_member = 1
            ORDER BY priority ASC, created_at ASC
            LIMIT 30
        """, (repo,)).fetchall()

        if len(jobs) < 2:
            continue

        issues = [
            {
                "job_id": j["id"],
                "repo": repo,
                "issue_number": j["issue_number"],
                "title": j["title"],
                "body": j["body"] or "",
                "labels": json.loads(j["labels_json"] or "[]"),
                "model_tier": j["model_tier"],
            }
            for j in jobs
        ]

        log.info("Re-analyzing dependencies for %s (%d jobs)", repo, len(issues))
        scores = score_and_analyze_deps(issues)

        for job in jobs:
            job_id = job["id"]
            if job_id in scores and scores[job_id]["depends_on"]:
                depends_on = scores[job_id]["depends_on"]
                conn.execute(
                    "UPDATE jobs SET depends_on_jobs=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (json.dumps(depends_on), job_id),
                )
                log.info("  job %d depends on: %s", job_id, depends_on)

        conn.commit()


# ---------------------------------------------------------------------------
# Queue health: cycle detection and deadlock handling
# ---------------------------------------------------------------------------

# How long to suppress repeated Feishu deadlock alerts (2 hours)
_DEADLOCK_NOTIFY_INTERVAL = 7200
_DEADLOCK_FLAG_PREFIX = "/srv/claude-bot/watchdog/deadlock-notify-"

TERMINAL_STATES = {"merged", "blocked", "max_retry_exceeded", "provider_blocked"}


def detect_cycles_in_db(conn: sqlite3.Connection, repo: str | None = None) -> list[int]:
    """Load pending job deps from DB and return job_ids involved in cycles."""
    if repo:
        rows = conn.execute("""
            SELECT id, depends_on_jobs FROM jobs
            WHERE state='pending' AND repo=?
        """, (repo,)).fetchall()
    else:
        rows = conn.execute("""
            SELECT id, depends_on_jobs FROM jobs
            WHERE state='pending'
        """).fetchall()

    valid_ids = {r["id"] for r in rows}
    scores: dict[int, dict] = {}
    for r in rows:
        deps = [d for d in json.loads(r["depends_on_jobs"] or "[]") if d in valid_ids]
        scores[r["id"]] = {"depends_on": deps}

    return detect_cycles(scores)


def fix_circular_deps(conn: sqlite3.Connection, job_ids: list[int]):
    """Clear deps for cycle-involved jobs, then re-analyze with AI."""
    if not job_ids:
        return

    placeholders = ",".join("?" * len(job_ids))
    conn.execute(
        f"UPDATE jobs SET depends_on_jobs='[]', updated_at=CURRENT_TIMESTAMP WHERE id IN ({placeholders})",
        job_ids,
    )
    conn.commit()
    log.info("Cleared depends_on_jobs for cycle jobs: %s", job_ids)

    # Re-fetch full job data for AI re-analysis (at most 20 jobs)
    rows = conn.execute(f"""
        SELECT id, repo, issue_number, title, body, model_tier, labels_json
        FROM jobs WHERE id IN ({placeholders})
        LIMIT 20
    """, job_ids).fetchall()

    if not rows:
        return

    issues = [
        {
            "job_id": r["id"],
            "repo": r["repo"],
            "issue_number": r["issue_number"],
            "title": r["title"],
            "body": r["body"] or "",
            "labels": json.loads(r["labels_json"] or "[]"),
            "model_tier": r["model_tier"],
        }
        for r in rows
    ]

    anti_cycle_suffix = (
        "\n\nIMPORTANT: Do NOT create circular dependencies. "
        "A depends on B means B must be done first. "
        "If A and B are parallel, both get depends_on=[]. "
        "Never make two tasks depend on each other."
    )
    scores = score_and_analyze_deps_with_suffix(issues, anti_cycle_suffix)

    for issue in issues:
        job_id = issue["job_id"]
        if job_id in scores:
            s = scores[job_id]
            conn.execute(
                "UPDATE jobs SET priority=?, priority_reason=?, depends_on_jobs=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (s["priority"], s["reason"], json.dumps(s["depends_on"]), job_id),
            )
            log.info("Re-analyzed job %d after cycle fix: priority=%d depends_on=%s",
                     job_id, s["priority"], s["depends_on"])
    conn.commit()


def _check_cycles_for_repos(conn: sqlite3.Connection, repos: list[str]):
    """Lightweight cycle check limited to the given repos; fix if found."""
    for repo in repos:
        cycles = detect_cycles_in_db(conn, repo=repo)
        if cycles:
            log.warning("Cycles detected in repo %s involving jobs %s — fixing", repo, cycles)
            fix_circular_deps(conn, cycles)


def notify_deadlock_event(conn: sqlite3.Connection, blocked_jobs: list[dict]):
    """Send a Feishu notification for a queue deadlock, rate-limited to once per 2h."""
    import notify as notify_mod

    # Use a flag file to avoid spamming (one per 2-hour window)
    flag_file = _DEADLOCK_FLAG_PREFIX + time.strftime("%Y-%m-%d-%H", time.gmtime())
    try:
        if Path(flag_file).exists():
            return
        Path(flag_file).parent.mkdir(parents=True, exist_ok=True)
        Path(flag_file).touch()
        # Clean old flags
        for p in Path(flag_file).parent.glob("deadlock-notify-*"):
            try:
                age = time.time() - p.stat().st_mtime
                if age > 86400:
                    p.unlink()
            except Exception:
                pass
    except Exception:
        pass

    # Write to watchdog.log
    log_path = Path("/srv/claude-bot/watchdog/watchdog.log")
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a") as lf:
            lf.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} DEADLOCK: {len(blocked_jobs)} jobs blocked\n")
    except Exception:
        pass

    by_repo: dict[str, int] = {}
    for j in blocked_jobs:
        by_repo[j["repo"]] = by_repo.get(j["repo"], 0) + 1

    details_lines = [f"  - {repo}: {cnt} 个" for repo, cnt in by_repo.items()]
    details = "\n".join(details_lines)

    primary_repo = blocked_jobs[0]["repo"] if blocked_jobs else "unknown"
    try:
        notify_mod.notify_deadlock(len(blocked_jobs), primary_repo, details)
    except Exception as e:
        log.warning("Failed to send deadlock notification: %s", e)


def run_dep_health_check(conn: sqlite3.Connection):
    """
    Periodic queue health check (runs every 30 min):
    1. Detect and fix circular dependencies in all pending jobs.
    2. Detect queue deadlock (all executable pending jobs are dep-blocked).
    """
    log.info("Running dep health check...")

    # --- 1. Cycle detection ---
    cycles = detect_cycles_in_db(conn)
    if cycles:
        log.warning("Dep health check: cycles detected in jobs %s — fixing", cycles)
        fix_circular_deps(conn, cycles)
    else:
        log.debug("Dep health check: no cycles found")

    # --- 2. Deadlock detection ---
    # Determine executable repos (mode=full with bare_repo_path set)
    repos_cfg = load_repos_yml()
    executable_repos = {
        r["repo"] for r in repos_cfg
        if r.get("mode", "full") == "full" and r.get("bare_repo_path")
    }

    if not executable_repos:
        return

    placeholders = ",".join("?" * len(executable_repos))
    pending_executable = conn.execute(f"""
        SELECT id, repo, depends_on_jobs FROM jobs
        WHERE state='pending' AND repo IN ({placeholders})
    """, list(executable_repos)).fetchall()

    if not pending_executable:
        return  # Nothing pending — not a deadlock, just empty queue

    # For each pending executable job, check if it has any unfinished dep
    blocked_jobs = []
    for row in pending_executable:
        deps = json.loads(row["depends_on_jobs"] or "[]")
        if not deps:
            # This job is immediately runnable — no deadlock
            return
        # Check if any dep is NOT in a terminal state
        dep_ph = ",".join("?" * len(deps))
        blocking = conn.execute(f"""
            SELECT COUNT(*) as cnt FROM jobs
            WHERE id IN ({dep_ph}) AND state NOT IN ({','.join('?' * len(TERMINAL_STATES))})
        """, deps + list(TERMINAL_STATES)).fetchone()
        if blocking and blocking["cnt"] > 0:
            blocked_jobs.append({"id": row["id"], "repo": row["repo"]})
        else:
            # At least one job has all deps finished — not deadlocked
            return

    # All pending executable jobs are blocked
    if len(blocked_jobs) == len(pending_executable) and blocked_jobs:
        log.warning("Queue deadlock detected: %d pending executable jobs all blocked", len(blocked_jobs))
        notify_deadlock_event(conn, blocked_jobs)
        # Auto-fix: re-run cycle detection and fix; if still stuck, clear all cycles
        new_cycles = detect_cycles_in_db(conn)
        if new_cycles:
            fix_circular_deps(conn, new_cycles)
        else:
            log.info("No new cycles found after deadlock detection — deps may reference merged/terminal jobs")


def process_external_discussions(conn: sqlite3.Connection, new_external_ids: set[int]):
    """
    Advance the discussion state machine for all open external issues.
    - New issues: post initial bot comment.
    - Existing issues: re-evaluate if new comments appeared or interval elapsed.
    """
    now_ts = time.time()
    now_str = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now_ts))

    # Fetch all open external issues (not yet approved/rejected)
    rows = conn.execute("""
        SELECT id, repo, issue_number, title, body,
               discussion_state, bot_comment_id,
               discussion_last_checked_at, discussion_comment_count,
               created_at
        FROM jobs
        WHERE author_is_member = 0
          AND discussion_state NOT IN ('approved', 'rejected', 'member_handling')
          AND state NOT IN ('merged', 'blocked', 'max_retry_exceeded')
    """).fetchall()

    for row in rows:
        job_id = row["id"]
        repo = row["repo"]
        issue_number = row["issue_number"]
        title = row["title"]
        body = row["body"] or ""
        discussion_state = row["discussion_state"]

        # Auto-close discussions stale for > 30 days (use GitHub issue createdAt, not DB created_at)
        try:
            issue_data = gh(["issue", "view", str(issue_number), "--repo", repo,
                             "--json", "createdAt", "--jq", ".createdAt"])
            if issue_data:
                issue_ts = time.mktime(time.strptime(issue_data.strip()[:19], "%Y-%m-%dT%H:%M:%S"))
                if now_ts - issue_ts > 30 * 86400:
                    close_comment = (
                        "This issue has been open for 30 days without reaching a conclusion. "
                        "Closing automatically. Feel free to reopen with additional context."
                    )
                    gh_close_issue(repo, issue_number, close_comment)
                    conn.execute("""
                        UPDATE jobs SET discussion_state='rejected', state='blocked',
                            stage='discussion_timeout', last_error='auto-closed after 30 days',
                            updated_at=CURRENT_TIMESTAMP WHERE id=?
                    """, (job_id,))
                    conn.commit()
                    log.info("Auto-closed stale discussion: %s#%d", repo, issue_number)
                    continue
        except Exception:
            pass

        # --- Step 1: Post initial response for brand-new external issues ---
        if discussion_state is None or job_id in new_external_ids:
            org = org_from_repo(repo)
            comments = gh_issue_comments(repo, issue_number)

            if has_human_member_comment(comments, org):
                # A team member already replied — don't pile on with bot response
                log.info("Skipping bot reply for %s#%d — member already commented", repo, issue_number)
                conn.execute("""
                    UPDATE jobs
                    SET discussion_state='member_handling',
                        discussion_comment_count=?,
                        discussion_last_checked_at=?,
                        updated_at=CURRENT_TIMESTAMP
                    WHERE id=?
                """, (len(comments), now_str, job_id))
                conn.commit()
                continue

            log.info("External issue %s#%d — posting initial response", repo, issue_number)
            response = generate_initial_response(repo, title, body)
            gh_post_comment(repo, issue_number, response)
            comments = gh_issue_comments(repo, issue_number)
            conn.execute("""
                UPDATE jobs
                SET discussion_state='bot_responded',
                    discussion_comment_count=?,
                    discussion_last_checked_at=?,
                    updated_at=CURRENT_TIMESTAMP
                WHERE id=?
            """, (len(comments), now_str, job_id))
            conn.commit()
            log.info("Posted initial response for %s#%d", repo, issue_number)
            continue

        # --- Step 2: Check if re-evaluation is due ---
        last_checked = row["discussion_last_checked_at"]
        if last_checked:
            last_ts = time.mktime(time.strptime(last_checked, "%Y-%m-%d %H:%M:%S"))
            if now_ts - last_ts < DISCUSSION_REEVAL_INTERVAL:
                log.debug("Skipping re-eval for %s#%d (checked %dh ago)",
                          repo, issue_number, int((now_ts - last_ts) / 3600))
                continue

        # Fetch current comments
        comments = gh_issue_comments(repo, issue_number)
        current_count = len(comments)
        prev_count = row["discussion_comment_count"] or 0

        # If a member has now commented, hand off to them
        org = org_from_repo(repo)
        if has_human_member_comment(comments, org):
            log.info("Member took over discussion for %s#%d — bot stepping back", repo, issue_number)
            conn.execute("""
                UPDATE jobs SET discussion_state='member_handling',
                    discussion_last_checked_at=?, discussion_comment_count=?,
                    updated_at=CURRENT_TIMESTAMP WHERE id=?
            """, (now_str, current_count, job_id))
            conn.commit()
            continue

        # Skip if no new comments and not enough time has passed (double-guard)
        if current_count == prev_count and now_ts - last_ts < DISCUSSION_REEVAL_INTERVAL * 2:
            conn.execute("""
                UPDATE jobs SET discussion_last_checked_at=?, updated_at=CURRENT_TIMESTAMP WHERE id=?
            """, (now_str, job_id))
            conn.commit()
            continue

        # --- Step 3: AI evaluation ---
        log.info("Evaluating discussion for external issue %s#%d (%d comments)",
                 repo, issue_number, current_count)
        result = evaluate_discussion(repo, title, body, comments)
        decision = result.get("decision", "needs_more_info")
        reason = result.get("reason", "")
        response_comment = result.get("response_comment", "")

        log.info("Discussion decision for %s#%d: %s — %s", repo, issue_number, decision, reason)

        if decision == "approve":
            if response_comment:
                gh_post_comment(repo, issue_number, response_comment)

            # Check if this repo allows code changes
            repo_mode = conn.execute(
                "SELECT labels_json FROM jobs WHERE id=?", (job_id,)
            ).fetchone()
            # Look up mode from repos.yml via a fresh load (cheap, small file)
            repos_cfg = load_repos_yml()
            repo_mode_val = next(
                (r.get("mode", "full") for r in repos_cfg if r["repo"] == repo), "full"
            )

            if repo_mode_val == "discuss_only":
                # Approved but no code changes allowed — just mark resolved
                gh_post_comment(repo, issue_number,
                    "✅ This proposal has been reviewed and approved in principle. "
                    "A team member will schedule implementation manually.")
                conn.execute("""
                    UPDATE jobs SET discussion_state='approved',
                        state='blocked', stage='discuss_only_approved',
                        discussion_last_checked_at=?, discussion_comment_count=?,
                        updated_at=CURRENT_TIMESTAMP
                    WHERE id=?
                """, (now_str, current_count, job_id))
            else:
                conn.execute("""
                    UPDATE jobs
                    SET discussion_state='approved',
                        author_is_member=1,
                        state='pending', stage='queued',
                        discussion_last_checked_at=?,
                        discussion_comment_count=?,
                        priority_reason='external contribution approved: ' || ?,
                        updated_at=CURRENT_TIMESTAMP
                    WHERE id=?
                """, (now_str, current_count, reason[:100], job_id))
            conn.commit()
            log.info("External issue %s#%d APPROVED (mode=%s)", repo, issue_number, repo_mode_val)

        elif decision == "reject":
            close_comment = response_comment or (
                f"Thank you for your contribution. After review, we've decided not to proceed "
                f"with this proposal at this time: {reason}\n\nFeel free to open a new issue "
                f"if you have a different proposal."
            )
            gh_close_issue(repo, issue_number, close_comment)
            conn.execute("""
                UPDATE jobs
                SET discussion_state='rejected',
                    state='blocked', stage='discussion_rejected',
                    discussion_last_checked_at=?,
                    discussion_comment_count=?,
                    last_error=?,
                    updated_at=CURRENT_TIMESTAMP
                WHERE id=?
            """, (now_str, current_count, reason[:500], job_id))
            conn.commit()
            log.info("External issue %s#%d REJECTED — closed", repo, issue_number)

        else:  # needs_more_info
            if response_comment and current_count > prev_count:
                gh_post_comment(repo, issue_number, response_comment)
            conn.execute("""
                UPDATE jobs
                SET discussion_state='bot_responded',
                    discussion_last_checked_at=?,
                    discussion_comment_count=?,
                    updated_at=CURRENT_TIMESTAMP
                WHERE id=?
            """, (now_str, current_count, job_id))
            conn.commit()
            log.info("External issue %s#%d needs more info — waiting", repo, issue_number)


# ---------------------------------------------------------------------------
# Job upsert
# ---------------------------------------------------------------------------

def upsert_job(conn: sqlite3.Connection, repo: str, issue: dict,
               repo_cfg: dict, author_login: str, author_is_member: bool) -> int | None:
    """Returns job_id if newly inserted, None if updated/skipped."""
    number = issue["number"]
    title = issue["title"]
    body = issue.get("body") or ""
    labels = {lbl["name"] for lbl in issue.get("labels", [])}
    base_branch = repo_cfg.get("base_branch", "main")
    repo_mode = repo_cfg.get("mode", "full")  # full | discuss_only

    model_tier, review_tier, automerge = determine_tiers(labels, repo_cfg)
    model_alias, effective_model = model_for_tier(model_tier)
    max_retries = 7 if model_tier == "hard" else 5
    max_ci_retries = 4 if model_tier == "hard" else 3
    max_review_retries = 3 if model_tier == "hard" else 2

    is_critical = "priority:critical" in labels
    initial_priority = 1 if is_critical else 100

    existing = conn.execute(
        "SELECT id, state, priority FROM jobs WHERE repo=? AND issue_number=?",
        (repo, number),
    ).fetchone()

    if existing:
        current_state = existing["state"]
        # Allow re-triggering terminal states when user explicitly re-adds claude label
        retriggerable = current_state in ("max_retry_exceeded", "blocked", "review_failed")
        skip_terminal = current_state in ("merged", "provider_blocked")

        if skip_terminal:
            log.debug("Skipping issue #%d in terminal state %s", number, current_state)
            return None

        if retriggerable:
            # User re-added claude label — reset to pending for another attempt
            log.info("Re-triggering %s job for %s#%d (was %s)", model_tier, repo, number, current_state)
            conn.execute("""
                UPDATE jobs SET state='pending', stage='queued',
                    retry_count=0, ci_retry_count=0, review_retry_count=0,
                    worktree_path=NULL, branch=NULL, pr_number=NULL, pr_head_sha=NULL,
                    reviewed_head_sha=NULL, last_error=NULL,
                    lease_owner=NULL, lease_expires_at=NULL,
                    title=?, body=?, labels_json=?,
                    model_tier=?, review_tier=?, automerge=?,
                    model_alias=?, effective_model=?,
                    updated_at=CURRENT_TIMESTAMP
                WHERE repo=? AND issue_number=?
            """, (
                title, body, json.dumps(sorted(labels)),
                model_tier, review_tier, int(automerge),
                model_alias, effective_model,
                repo, number,
            ))
            conn.commit()
            log.info("Re-queued job for %s#%d", repo, number)
            return None  # Not a new insert, so return None (no scoring needed)

        # Non-terminal, non-retriggerable: just update metadata
        conn.execute("""
            UPDATE jobs
            SET title=?, body=?, labels_json=?,
                model_tier=?, review_tier=?, automerge=?,
                model_alias=?, effective_model=?,
                updated_at=CURRENT_TIMESTAMP
            WHERE repo=? AND issue_number=?
        """, (
            title, body, json.dumps(sorted(labels)),
            model_tier, review_tier, int(automerge),
            model_alias, effective_model,
            repo, number,
        ))
        conn.commit()
        return None

    # Issues filed by our own patrol/bot processes are always trusted
    if labels & _PATROL_LABELS:
        initial_state = "pending"
        initial_stage = "queued"
        effective_is_member = True
        log.info("Enqueued [patrol-originated] %s#%d: %r", repo, number, title[:60])
    elif repo_mode == "discuss_only":
        initial_state = "discussion"
        initial_stage = "awaiting_discussion"
        effective_is_member = False  # force discussion path
        log.info("Queued [discuss_only] %s#%d: %r", repo, number, title[:60])
    elif author_is_member:
        initial_state = "pending"
        initial_stage = "queued"
        effective_is_member = True
        log.info("Enqueued [member] %s#%d [%s] %r", repo, number, model_tier, title[:60])
    else:
        initial_state = "discussion"
        initial_stage = "awaiting_discussion"
        effective_is_member = False
        log.info("Queued [external @%s] %s#%d for discussion: %r", author_login, repo, number, title[:60])

    cursor = conn.execute("""
        INSERT INTO jobs (
          repo, issue_number, title, body, labels_json,
          author_login, author_is_member, discussion_state,
          base_branch, state, stage, priority,
          model_tier, review_tier, automerge,
          model_alias, effective_model, provider,
          max_retries, max_ci_retries, max_review_retries
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (
        repo, number, title, body, json.dumps(sorted(labels)),
        author_login, int(effective_is_member), None,
        base_branch, initial_state, initial_stage, initial_priority,
        model_tier, review_tier, int(automerge),
        model_alias, effective_model, "zai-glm",
        max_retries, max_ci_retries, max_review_retries,
    ))
    conn.commit()
    return cursor.lastrowid


# ---------------------------------------------------------------------------
# Lease recovery
# ---------------------------------------------------------------------------

def recover_expired_leases(conn: sqlite3.Connection):
    rows = conn.execute("""
        SELECT id, repo, issue_number, lease_owner FROM jobs
        WHERE state='running' AND lease_expires_at < datetime('now')
    """).fetchall()
    for row in rows:
        log.warning("Recovering expired lease: job %d (%s#%s, worker %s)",
                    row["id"], row["repo"], row["issue_number"], row["lease_owner"])
        conn.execute("""
            UPDATE jobs SET state='pending', stage='lease_recovered',
                lease_owner=NULL, lease_expires_at=NULL,
                updated_at=CURRENT_TIMESTAMP
            WHERE id=?
        """, (row["id"],))
        record_repair(conn, job_id=row["id"], repo=row["repo"],
                      issue_number=row["issue_number"],
                      repair_type="lease_recovery",
                      detail="expired lease reclaimed from worker %s" % row["lease_owner"])
    if rows:
        conn.commit()


def recover_rate_limit_paused_jobs(conn: sqlite3.Connection):
    """
    Housekeeping pass: transition rate_limit_paused jobs whose next_retry_at
    has expired back to 'pending' so the worker can pick them up.

    This runs every scheduler cycle and logs every transition.
    """
    rows = conn.execute("""
        SELECT id, repo, issue_number, next_retry_at
        FROM jobs
        WHERE state='rate_limit_paused'
          AND next_retry_at IS NOT NULL
          AND next_retry_at <= datetime('now')
    """).fetchall()

    if not rows:
        return

    # Fetch current provider_account_state for logging context
    provider_row = conn.execute("""
        SELECT status, effective_concurrency, paused_until
        FROM provider_account_state WHERE provider='zai-glm'
    """).fetchone()
    provider_state = dict(provider_row) if provider_row else {"status": "unknown"}

    for row in rows:
        old_next_retry = row["next_retry_at"]
        log.info(
            "rate_limit recovered: job %d (%s#%d) rate_limit_paused → pending "
            "(rate limit pause expired at %s, provider_account_state=%s)",
            row["id"], row["repo"], row["issue_number"],
            old_next_retry, provider_state,
        )
        conn.execute("""
            UPDATE jobs
            SET state='pending', stage='rate_limit_recovered',
                next_retry_at=NULL,
                lease_owner=NULL, lease_expires_at=NULL,
                updated_at=CURRENT_TIMESTAMP
            WHERE id=?
        """, (row["id"],))
        record_repair(conn, job_id=row["id"], repo=row["repo"],
                      issue_number=row["issue_number"],
                      repair_type="rate_limit_recovery",
                      detail="rate_limit_paused -> pending (next_retry_at expired)")

    conn.commit()
    log.info("Recovered %d rate_limit_paused job(s) to pending", len(rows))

    # Codex immediate recovery: if Codex fallback is configured and GLM is
    # still rate-limited, recover ALL remaining rate_limit_paused jobs
    # immediately so Codex can pick them up without waiting for next_retry_at.
    import os
    from pathlib import Path
    codex_auth = Path("~/.codex/auth.json").expanduser()
    fallback = os.environ.get("FALLBACK_PROVIDER", "")
    if fallback == "codex" and codex_auth.exists():
        provider_row = conn.execute(
            "SELECT status FROM provider_account_state WHERE provider='zai-glm'",
        ).fetchone()
        if provider_row and provider_row["status"] == "rate_limited":
            codex_rows = conn.execute(
                "SELECT id FROM jobs WHERE state='rate_limit_paused'"
            ).fetchall()
            if codex_rows:
                conn.execute(
                    "UPDATE jobs SET state='pending', stage='rate_limit_recovered_codex',"
                    " next_retry_at=NULL, lease_owner=NULL, lease_expires_at=NULL,"
                    " updated_at=CURRENT_TIMESTAMP WHERE state='rate_limit_paused'"
                )
                conn.commit()
                log.info(
                    "Codex fallback active — immediately recovered %d rate_limit_paused '"
                    "job(s) to pending (skipping paused_until)",
                    len(codex_rows),
                )


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def provider_is_rate_limited(conn: sqlite3.Connection) -> bool:
    """
    Return True if the provider is currently rate-limited (skip expensive AI calls).

    Also returns True during the *deliberation delay* — a configurable cool-down
    period after the provider recovers from rate limiting.  This prevents the
    scheduler from immediately hammering the provider with AI scoring / discussion
    calls the instant the rate-limit window expires.
    """
    global _rate_limit_deliberation_time

    row = conn.execute("""
        SELECT status, paused_until FROM provider_account_state
        WHERE provider='zai-glm'
    """).fetchone()
    if not row:
        return False

    # Check deliberation delay first — even if the DB says 'ok', we may still
    # be cooling down from a recent recovery.
    if _rate_limit_deliberation_time > 0:
        elapsed = time.time() - _rate_limit_deliberation_time
        if elapsed < RATE_LIMIT_DELIBERATION_DELAY:
            log.debug(
                "Deliberation delay active (%.1fs / %ds remaining) — skipping AI calls",
                elapsed, RATE_LIMIT_DELIBERATION_DELAY - int(elapsed),
            )
            return True
        # Deliberation delay expired — clear it
        _rate_limit_deliberation_time = 0.0
        log.info("Rate limit deliberation delay elapsed — resuming AI operations")

    if row["status"] in ("rate_limited", "quota_exhausted"):
        if row["paused_until"]:
            now_str = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
            if row["paused_until"] > now_str:
                return True
            # paused_until has expired — recover the provider and start deliberation
            conn.execute("""
                UPDATE provider_account_state
                SET status='ok', effective_concurrency=1, paused_until=NULL,
                    updated_at=CURRENT_TIMESTAMP
                WHERE provider='zai-glm'
            """)
            conn.commit()
            _rate_limit_deliberation_time = time.time()
            log.info(
                "Provider recovered from '%s' — starting deliberation delay (%ds)",
                row["status"], RATE_LIMIT_DELIBERATION_DELAY,
            )
            return True  # Still "rate limited" during deliberation
    return False


def load_repos_yml() -> list[dict]:
    path = Path(REPOS_CONFIG_PATH)
    if not path.exists():
        log.error("repos.yml not found at %s", REPOS_CONFIG_PATH)
        return []
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    return [r for r in cfg.get("repositories", []) if r.get("enabled", True)]


def _cleanup_stale_deps(conn: sqlite3.Connection):
    """Remove references to terminal-state jobs from depends_on_jobs."""
    try:
        rows = conn.execute("""
            SELECT id, depends_on_jobs FROM jobs
            WHERE state IN ('pending','fixing','remote_ci_failed','review_failed')
              AND depends_on_jobs != '[]'
        """).fetchall()

        changed = 0
        for row in rows:
            try:
                deps = json.loads(row["depends_on_jobs"] or "[]")
                if not deps:
                    continue
                # Check which deps are in terminal states
                placeholders = ",".join("?" * len(deps))
                terminal_deps = conn.execute(
                    f"SELECT id FROM jobs WHERE id IN ({placeholders})"
                    f" AND state IN ('merged','blocked','max_retry_exceeded','provider_blocked')",
                    deps
                ).fetchall()
                terminal_ids = {r["id"] for r in terminal_deps}
                if terminal_ids:
                    new_deps = [d for d in deps if d not in terminal_ids]
                    conn.execute(
                        "UPDATE jobs SET depends_on_jobs=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        (json.dumps(new_deps), row["id"])
                    )
                    changed += 1
            except Exception:
                pass

        if changed:
            conn.commit()
            log.info("Cleaned stale deps from %d jobs", changed)
    except Exception as e:
        log.warning("Dep cleanup error: %s", e)


def scheduler_loop():
    global _last_dep_health_check, _dep_cleanup_counter
    _assert_preflight_ok("scheduler")   # refuse to start on a broken env (issue #12)
    conn = open_db()   # runs db.run_migrations() at startup (issue #8)
    log.info(
        "Scheduler started. DB=%s repos=%s poll=%ss ai_scoring=%s",
        DB_PATH, REPOS_CONFIG_PATH, POLL_INTERVAL,
        "enabled" if ANTHROPIC_AUTH_TOKEN else "disabled",
    )

    while True:
        try:
            recover_expired_leases(conn)
            recover_rate_limit_paused_jobs(conn)

            repos = load_repos_yml()
            new_member_jobs: list[dict] = []
            new_external_ids: set[int] = set()
            new_jobs_per_repo: dict[str, int] = {}

            for repo_cfg in repos:
                repo = repo_cfg["repo"]
                org = org_from_repo(repo)
                label = repo_cfg.get("enqueue_label", "claude")
                try:
                    issues = gh_issue_list(repo, label)
                    log.info("Repo %s: %d open issue(s) with label '%s'", repo, len(issues), label)
                    for issue in issues:
                        author_login = (issue.get("author") or {}).get("login", "")
                        author_is_member = is_org_member(org, author_login) if author_login else True

                        job_id = upsert_job(conn, repo, issue, repo_cfg, author_login, author_is_member)

                        if job_id is not None:
                            labels = [lbl["name"] for lbl in issue.get("labels", [])]
                            label_set = set(labels)
                            model_tier, _, _ = determine_tiers(label_set, repo_cfg)
                            if author_is_member:
                                new_member_jobs.append({
                                    "job_id": job_id, "repo": repo,
                                    "issue_number": issue["number"],
                                    "title": issue["title"],
                                    "body": issue.get("body") or "",
                                    "labels": labels, "model_tier": model_tier,
                                })
                                # Fix 10: track new jobs per repo for first-batch dep analysis
                                repo_count = new_jobs_per_repo.get(repo, 0) + 1
                                new_jobs_per_repo[repo] = repo_count
                                if repo_count >= 2:
                                    _repos_needing_dep_reanalysis.add(repo)
                            else:
                                new_external_ids.add(job_id)
                except Exception:
                    log.exception("Error processing repo %s", repo)
            rate_limited = provider_is_rate_limited(conn)

            if new_member_jobs and not rate_limited:
                log.info("Scoring %d new member job(s) with dependency analysis...", len(new_member_jobs))
                assign_priorities(conn, new_member_jobs)
                for j in new_member_jobs:
                    _repos_needing_dep_reanalysis.add(j["repo"])
                # Change 2: check for cycles in the newly scored repos
                new_repos = list({j["repo"] for j in new_member_jobs})
                _check_cycles_for_repos(conn, new_repos)
            elif new_member_jobs and rate_limited:
                log.info("Provider rate-limited — skipping AI scoring, using heuristics")
                for job in new_member_jobs:
                    priority, reason = heuristic_priority(job["title"], job["model_tier"])
                    conn.execute("UPDATE jobs SET priority=?, priority_reason=?, depends_on_jobs=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                                 (priority, reason + " (rate-limited fallback)", "[]", job["job_id"]))
                conn.commit()

            # Check for recent merges and add their repos to the reanalysis set
            recently_merged = conn.execute("""
                SELECT DISTINCT repo FROM jobs
                WHERE state='merged' AND updated_at > datetime('now', '-3 minutes')
            """).fetchall()
            for row in recently_merged:
                _repos_needing_dep_reanalysis.add(row["repo"])

            # Re-analyze deps only for repos that had new activity this cycle
            if not rate_limited:
                if _repos_needing_dep_reanalysis:
                    reanalyze_existing_deps(conn, repos=list(_repos_needing_dep_reanalysis))
                    _repos_needing_dep_reanalysis.clear()
                # else: skip entirely — no dep changes this cycle (no full-scan fallback)
            else:
                _repos_needing_dep_reanalysis.clear()

            # Advance external discussion state machines
            if not rate_limited:
                process_external_discussions(conn, new_external_ids)
            else:
                log.info("Provider rate-limited — skipping external discussion evaluation")

            # Update priority for existing pending jobs if priority:critical label was added
            conn.execute("""
                UPDATE jobs SET priority=1, priority_reason='priority:critical label',
                    updated_at=CURRENT_TIMESTAMP
                WHERE state IN ('pending','fixing','remote_ci_failed','review_failed')
                  AND labels_json LIKE '%priority:critical%'
                  AND priority > 1
            """)
            conn.commit()

            # Dynamic priority scoring (issue #101) — recalculate every cycle
            try:
                recalculate_dynamic_priorities(conn)
            except Exception:
                log.exception("Dynamic priority recalculation error")

            # Log execution queue with dependency info
            queue = conn.execute("""
                SELECT repo, issue_number, priority, dynamic_priority, priority_reason,
                       dynamic_priority_reason, title, depends_on_jobs
                FROM jobs
                WHERE state IN ('pending','fixing','remote_ci_failed','review_failed')
                ORDER BY COALESCE(dynamic_priority, priority) ASC, created_at ASC LIMIT 10
            """).fetchall()
            if queue:
                log.info("Execution queue (%d job(s)):", len(queue))
                for i, row in enumerate(queue, 1):
                    deps = json.loads(row["depends_on_jobs"] or "[]")
                    dep_str = f" [blocks={deps}]" if deps else ""
                    eff_p = row["dynamic_priority"] if row["dynamic_priority"] is not None else row["priority"]
                    log.info("  %d. [p=%d→%d] %s#%d%s %r — %s",
                             i, row["priority"], eff_p,
                             row["repo"], row["issue_number"],
                             dep_str, row["title"][:40],
                             row["dynamic_priority_reason"] or row["priority_reason"])

            # Log pending external discussions
            ext = conn.execute("""
                SELECT repo, issue_number, title, discussion_state, author_login
                FROM jobs WHERE author_is_member=0
                  AND discussion_state NOT IN ('approved','rejected')
                  AND state NOT IN ('merged','blocked','max_retry_exceeded')
            """).fetchall()
            if ext:
                log.info("External discussions open (%d):", len(ext))
                for row in ext:
                    log.info("  @%s %s#%d [%s] %r",
                             row["author_login"], row["repo"], row["issue_number"],
                             row["discussion_state"], row["title"][:45])

            # Periodic discussion responder (every ~10 min, self-throttled)
            if _run_discussion_responder is not None:
                _dr_table_ok = conn.execute(
                    "SELECT 1 FROM sqlite_master"
                    " WHERE type='table' AND name='discussion_replies'"
                ).fetchone() is not None
                if not _dr_table_ok:
                    log.warning(
                        "Discussion responder skipped: discussion_replies "
                        "table missing (migration 008 not yet applied?)"
                    )
                else:
                    try:
                        _run_discussion_responder(conn)
                    except sqlite3.Error:
                        log.exception("Discussion responder database error")

            # Periodic dep health check (every 30 min) — Change 1
            if time.time() - _last_dep_health_check > 1800:
                try:
                    run_dep_health_check(conn)
                    _last_dep_health_check = time.time()
                except Exception:
                    log.exception("Dep health check error")

            # Periodic cleanup of stale dependency references (every 10 cycles ≈ 20 min)
            _dep_cleanup_counter += 1
            if _dep_cleanup_counter % 10 == 0:
                _cleanup_stale_deps(conn)

        except Exception:
            log.exception("Scheduler loop error")

        # Check for webhook trigger (immediate poll request)
        trigger = Path("/srv/claude-bot/scheduler-trigger")
        if trigger.exists():
            try:
                trigger.unlink()
            except Exception:
                pass
            log.info("Webhook trigger detected — polling immediately")
        else:
            time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    scheduler_loop()

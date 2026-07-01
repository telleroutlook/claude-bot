#!/usr/bin/env python3
"""
discussion_responder.py — Org-aware discussion responder (issue #30).

Periodic task that finds external (non-org-member) comments on GitHub
Discussions in full-mode repos, generates substantive replies using full
org context, and posts them. Uses opus (claude-hard) for public-facing quality.

Integration: called from scheduler_loop() every 10 min.
"""

import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import yaml

from db import open_db, DB_PATH
from model_registry import ORG_COHERENCE_EFFECTIVE_MODEL
from patrol import (
    gh as patrol_gh,
    build_org_coherence_context,
    fetch_repo_file_excerpt,
    fetch_merged_pr_titles,
    fetch_org_repo_list,
    _sanitize_for_prompt,
)
from scheduler import is_org_member, load_repos_yml, _gh_env

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [discussion-responder] %(levelname)s %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("discussion-responder")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

GH_TOKEN = os.environ.get("GH_TOKEN", "")
ANTHROPIC_AUTH_TOKEN = os.environ.get("ANTHROPIC_AUTH_TOKEN", "")
ANTHROPIC_BASE_URL = os.environ.get("ANTHROPIC_BASE_URL", "https://api.z.ai/api/anthropic").rstrip("/")
REPOS_CONFIG_PATH = os.environ.get("REPOS_CONFIG_PATH", "/srv/claude-bot/repos.yml")

DRY_RUN = os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")

# Model for reply generation — opus, public-facing quality
REPLY_MODEL = ORG_COHERENCE_EFFECTIVE_MODEL

# Max new replies per cycle
MAX_REPLIES_PER_CYCLE = int(os.environ.get("DISCUSSION_MAX_REPLIES_PER_CYCLE", "3"))

# Min age of an external comment before we reply (seconds) — let author edit
MIN_COMMENT_AGE_SECONDS = int(os.environ.get("DISCUSSION_MIN_COMMENT_AGE", "7200"))  # 2h

# Per-discussion cooldown — don't reply in the same discussion more often
DISCUSSION_COOLDOWN_HOURS = int(os.environ.get("DISCUSSION_COOLDOWN_HOURS", "4"))

# Skip discussions with >= this many comments (assume human engagement)
MAX_COMMENT_SKIP_THRESHOLD = int(os.environ.get("DISCUSSION_MAX_COMMENT_SKIP", "10"))

# How often to run (seconds) — checked by caller
RUN_INTERVAL_SECONDS = int(os.environ.get("DISCUSSION_RESPONDER_INTERVAL", "600"))  # 10 min

# Bot login pattern — skip our own replies
BOT_LOGIN_PATTERN = re.compile(r"\[bot\]$")

# ---------------------------------------------------------------------------
# State — last run timestamp for interval gating
# ---------------------------------------------------------------------------

_last_run_time: float = 0.0

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


# GraphQL string argument validation — only allow characters that GitHub
# permits in org/user names and repo names (alphanumeric, hyphen, dot,
# underscore).  This prevents breakout from interpolated GraphQL literals.
_GQL_SAFE_IDENT = re.compile(r'^[a-zA-Z0-9._-]+$')


def _validate_gql_arg(value: str, arg_name: str) -> None:
    """Validate a value that will be interpolated into a GraphQL query.

    Raises ``ValueError`` if *value* contains characters that could break
    out of a GraphQL string literal or identifier.
    """
    if not value:
        raise ValueError(f"Empty {arg_name}")
    if not _GQL_SAFE_IDENT.match(value):
        raise ValueError(
            f"Invalid {arg_name}: contains unsafe characters for GraphQL interpolation"
        )


def _gh(args: list[str]) -> str | None:
    """Thin gh CLI wrapper with token injection."""
    env = os.environ.copy()
    if GH_TOKEN:
        env["GH_TOKEN"] = GH_TOKEN
    try:
        result = subprocess.run(
            ["gh"] + args, capture_output=True, text=True, timeout=30, env=env,
        )
        return result.stdout.strip() if result.returncode == 0 else None
    except Exception:
        return None


def _is_bot_login(login: str) -> bool:
    """Return True if the login looks like a bot account."""
    return bool(BOT_LOGIN_PATTERN.search(login))


def _comment_age_hours(comment: dict) -> float:
    """Return the age of a comment in hours (from its created_at field)."""
    created_at = comment.get("created_at", "")
    if not created_at:
        return 0.0
    try:
        # GitHub API returns ISO 8601: 2025-01-15T10:30:00Z
        ts = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        age = (datetime.now(timezone.utc) - ts).total_seconds()
        return age / 3600.0
    except (ValueError, TypeError):
        return 0.0


def _is_discussion_on_cooldown(conn: sqlite3.Connection, repo: str, discussion_number: int) -> bool:
    """Return True if we replied to this discussion within the cooldown window."""
    row = conn.execute(
        """SELECT replied_at FROM discussion_replies
           WHERE repo = ? AND discussion_number = ?
           ORDER BY replied_at DESC LIMIT 1""",
        (repo, discussion_number),
    ).fetchone()
    if not row:
        return False
    try:
        last_reply = datetime.fromisoformat(row["replied_at"].replace("Z", "+00:00"))
        hours_since = (datetime.now(timezone.utc) - last_reply).total_seconds() / 3600.0
        return hours_since < DISCUSSION_COOLDOWN_HOURS
    except (ValueError, TypeError):
        return False


def _has_bot_reply_in_thread(comments: list[dict]) -> bool:
    """Check if any comment in the thread is from our bot account."""
    for c in comments:
        author = c.get("author", {})
        login = author.get("login", "")
        if _is_bot_login(login):
            return True
    return False


def _replied_comment_ids(conn: sqlite3.Connection, repo: str, discussion_number: int) -> set[int]:
    """Return the set of comment IDs we've already replied to in a discussion."""
    rows = conn.execute(
        "SELECT comment_id FROM discussion_replies WHERE repo = ? AND discussion_number = ?",
        (repo, discussion_number),
    ).fetchall()
    return {row["comment_id"] for row in rows}


# ---------------------------------------------------------------------------
# Discussion fetching via gh api
# ---------------------------------------------------------------------------


def fetch_open_discussions(repo: str) -> list[dict]:
    """List open discussions for a repo via gh api.

    Returns a list of discussion dicts with number, title, body, comments_url, etc.
    """
    out = _gh([
        "api", f"repos/{repo}/discussions",
        "--method", "GET",
        "-f", "per_page=50",
        "-f", "state=open",
        "--jq",
        '[.[] | {number, title, body: (.body[:500] // ""), '
        'author: .author.login, created_at, '
        'comments_url, comments}]',
    ])
    if not out:
        return []
    try:
        data = json.loads(out)
        return data if isinstance(data, list) else []
    except json.JSONDecodeError:
        return []


def fetch_discussion_comments(repo: str, discussion_number: int) -> list[dict]:
    """Fetch all comments for a discussion, including the original body as a comment-like entry."""
    # First get the discussion details
    disc_out = _gh([
        "api", f"repos/{repo}/discussions/{discussion_number}",
        "--jq",
        '{number, title, body: (.body[:2000] // ""), author: .author.login, '
        'created_at, answer_html_url, category: .category.name, '
        'comments}',
    ])
    if not disc_out:
        return []

    # Get comments via the GraphQL endpoint for discussions
    # Discussions use GraphQL — we use gh api graphql
    owner, name = repo.split("/", 1) if "/" in repo else (repo, "")
    _validate_gql_arg(owner, "owner")
    _validate_gql_arg(name, "name")
    comments_out = _gh([
        "api", "graphql",
        "-f", f"query={{repository(owner:\"{owner}\",name:\"{name}\"){{"
               f"discussion(number:{discussion_number}){{"
               f"comments(first:100,orderBy:{{field:CREATED_AT,direction:ASC}}){{"
               f"nodes{{id,databaseId,author{{login}},body,createdAt,isAnswer}}"
               f"}}}}}}",
    ])
    comments: list[dict] = []
    if comments_out:
        try:
            gql_data = json.loads(comments_out)
            nodes = (gql_data
                     .get("data", {})
                     .get("repository", {})
                     .get("discussion", {})
                     .get("comments", {})
                     .get("nodes", []))
            for node in nodes:
                comments.append({
                    "id": node.get("id", ""),
                    "databaseId": node.get("databaseId", 0),
                    "author": {"login": node.get("author", {}).get("login", "")},
                    "body": node.get("body", ""),
                    "created_at": node.get("createdAt", ""),
                    "isAnswer": node.get("isAnswer", False),
                })
        except (json.JSONDecodeError, AttributeError, TypeError):
            log.warning("Failed to parse discussion comments for %s#%d", repo, discussion_number)

    return comments


def _discussion_comment_count(repo: str, discussion_number: int) -> int:
    """Get total comment count for a discussion (to skip busy ones)."""
    disc_out = _gh([
        "api", f"repos/{repo}/discussions/{discussion_number}",
        "--jq", ".comments // 0",
    ])
    if not disc_out:
        return 0
    try:
        return int(disc_out.strip())
    except (ValueError, TypeError):
        return 0


# ---------------------------------------------------------------------------
# Reply generation
# ---------------------------------------------------------------------------


def call_ai(prompt: str, max_tokens: int = 1024, model: str = REPLY_MODEL) -> str | None:
    """Call the provider API with the discussion reply model."""
    if not ANTHROPIC_AUTH_TOKEN:
        log.warning("No ANTHROPIC_AUTH_TOKEN — skipping discussion reply")
        return None
    try:
        payload = json.dumps({
            "model": model,
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}],
        }).encode()
        req = urllib.request.Request(
            f"{ANTHROPIC_BASE_URL}/v1/messages",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "x-api-key": ANTHROPIC_AUTH_TOKEN,
                "anthropic-version": "2023-06-01",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read())
        return data["content"][0]["text"].strip()
    except Exception as e:
        log.warning("Discussion reply AI call failed: %s", e)
        return None


def _fetch_claims(org: str) -> str:
    """Fetch the public claims registry from the org."""
    # Try claims/public-claims.yml from the first full-mode repo or a standard location
    claims = fetch_repo_file_excerpt(f"{org}/.github", "claims/public-claims.yml", 2000)
    if claims:
        return claims
    return "(no public claims registry found)"


def _build_reply_prompt(
    repo: str,
    discussion_number: int,
    target_comment: dict,
    all_comments: list[dict],
    discussion_body: str,
    discussion_title: str,
    org_context: str,
    claims_text: str,
) -> str:
    """Build the prompt for generating a discussion reply."""
    # Format the discussion thread
    thread_parts = [f"# Discussion: {discussion_title}\n{discussion_body}\n"]
    for c in all_comments:
        login = c.get("author", {}).get("login", "unknown")
        body = c.get("body", "")[:500]
        is_target = c.get("databaseId") == target_comment.get("databaseId")
        marker = " <<< TARGET COMMENT" if is_target else ""
        thread_parts.append(f"## @{login}{marker}\n{body}\n")

    thread_text = "\n---\n".join(thread_parts)

    prompt = DISCUSSION_REPLY_PROMPT.format(
        org=_sanitize_for_prompt(repo.split("/")[0] if "/" in repo else repo, 80),
        repo=_sanitize_for_prompt(repo, 80),
        org_context=_sanitize_for_prompt(org_context, 8000),
        claims=_sanitize_for_prompt(claims_text, 2000),
        thread=_sanitize_for_prompt(thread_text, 6000),
    )
    return prompt


DISCUSSION_REPLY_PROMPT = """\
You are a technical community manager for the {org} open-source project. An
external contributor has commented on a GitHub Discussion in the {repo} repository.
Your job is to write a substantive, factual reply that demonstrates real knowledge
of the project's current state.

# Organization Context (fetched live)
{org_context}

# Claims Registry (public numbers and commitments)
{claims}

# Discussion Thread
{thread}

# Instructions
Write a reply to the TARGET COMMENT (marked with <<<). Your reply must:
1. Be 100-300 words.
2. Cite at least 1 specific file, function, class, or version from the actual
   codebase or documentation shown in the org context above.
3. End with a relevant follow-up question to continue engagement.
4. NEVER promise features that aren't in the roadmap or claims.
5. NEVER fabricate numbers, benchmarks, or statistics — only use data from the
   org context and claims registry above.
6. Be helpful and technically precise.
7. Do NOT use markdown headers — write in natural paragraph form.

Reply now:"""


def _generate_reply(
    repo: str,
    discussion_number: int,
    target_comment: dict,
    all_comments: list[dict],
    discussion_body: str,
    discussion_title: str,
    org_context: str,
    claims_text: str,
) -> str | None:
    """Generate a reply for the target comment."""
    prompt = _build_reply_prompt(
        repo, discussion_number, target_comment, all_comments,
        discussion_body, discussion_title, org_context, claims_text,
    )
    return call_ai(prompt, max_tokens=1024, model=REPLY_MODEL)


# ---------------------------------------------------------------------------
# Posting replies
# ---------------------------------------------------------------------------


def _post_discussion_comment(
    repo: str, discussion_number: int, comment_node_id: str, body: str
) -> bool:
    """Post a comment reply to a discussion using GraphQL.

    Returns True on success.

    Uses a parameterised GraphQL mutation (variables dict) so that *body*
    is never interpolated into the query string — preventing injection.
    """
    mutation = (
        'mutation($input: AddDiscussionCommentInput!){'
        'addDiscussionComment(input:$input){'
        'comment{databaseId,author{login},body}'
        '}}'
    )
    variables = json.dumps({
        "input": {
            "discussionId": comment_node_id,
            "body": body,
        }
    })
    out = _gh([
        "api", "graphql",
        "-f", f"query={mutation}",
        "-f", f"variables={variables}",
    ])
    if out and "errors" not in out:
        log.info(
            "Posted reply to %s discussion #%d",
            repo, discussion_number,
        )
        return True
    else:
        log.warning("Failed to post discussion reply: %s", (out or "no output")[:200])
        return False


# ---------------------------------------------------------------------------
# Main responder logic
# ---------------------------------------------------------------------------


def _get_discussion_node_id(repo: str, discussion_number: int) -> str | None:
    """Get the GraphQL node ID for a discussion."""
    owner, name = repo.split("/", 1) if "/" in repo else (repo, "")
    _validate_gql_arg(owner, "owner")
    _validate_gql_arg(name, "name")
    out = _gh([
        "api", "graphql",
        "-f", f"query={{repository(owner:\"{owner}\",name:\"{name}\"){{"
               f"discussion(number:{discussion_number}){{id,title}}}}",
    ])
    if not out:
        return None
    try:
        data = json.loads(out)
        return (data
                .get("data", {})
                .get("repository", {})
                .get("discussion", {})
                .get("id"))
    except (json.JSONDecodeError, AttributeError):
        return None


def run_discussion_responder(conn: sqlite3.Connection) -> int:
    """Run one cycle of the discussion responder.

    Returns the number of replies posted.
    """
    global _last_run_time

    now = time.time()
    if now - _last_run_time < RUN_INTERVAL_SECONDS:
        return 0
    _last_run_time = now

    repos = load_repos_yml()
    # Filter to full-mode repos only
    full_mode_repos = [
        r for r in repos
        if r.get("mode") == "full" and r.get("enabled", True)
    ]

    if not full_mode_repos:
        return 0

    replies_posted = 0

    for repo_cfg in full_mode_repos:
        if replies_posted >= MAX_REPLIES_PER_CYCLE:
            break

        repo = repo_cfg["repo"]
        org = repo.split("/")[0] if "/" in repo else ""

        log.info("Checking discussions for %s ...", repo)

        # Fetch open discussions
        discussions = fetch_open_discussions(repo)
        if not discussions:
            log.debug("No open discussions in %s", repo)
            continue

        for disc in discussions:
            if replies_posted >= MAX_REPLIES_PER_CYCLE:
                break

            disc_num = disc.get("number", 0)
            disc_title = disc.get("title", "")
            disc_body = disc.get("body", "")

            # Skip if discussion is on cooldown
            if _is_discussion_on_cooldown(conn, repo, disc_num):
                log.debug("Discussion #%d in %s on cooldown, skipping", disc_num, repo)
                continue

            # Skip busy discussions
            comment_count = _discussion_comment_count(repo, disc_num)
            if comment_count >= MAX_COMMENT_SKIP_THRESHOLD:
                log.debug(
                    "Discussion #%d has %d comments (>= %d), skipping",
                    disc_num, comment_count, MAX_COMMENT_SKIP_THRESHOLD,
                )
                continue

            # Fetch all comments
            comments = fetch_discussion_comments(repo, disc_num)
            if not comments:
                continue

            # Skip if there's already a bot reply in the thread
            if _has_bot_reply_in_thread(comments):
                log.debug("Discussion #%d already has bot reply, skipping", disc_num)
                continue

            # Get already-replied comment IDs
            replied_ids = _replied_comment_ids(conn, repo, disc_num)

            # Find qualifying external comments
            for comment in comments:
                if replies_posted >= MAX_REPLIES_PER_CYCLE:
                    break

                login = comment.get("author", {}).get("login", "")
                db_id = comment.get("databaseId", 0)

                # Skip our own comments and bot comments
                if _is_bot_login(login):
                    continue

                # Skip already-replied comments
                if db_id in replied_ids:
                    continue

                # Check membership
                if is_org_member(org, login):
                    continue

                # Check age
                age_hours = _comment_age_hours(comment)
                if age_hours < MIN_COMMENT_AGE_SECONDS / 3600.0:
                    log.debug(
                        "Comment by @%s too young (%.1fh < %.1fh), skipping",
                        login, age_hours, MIN_COMMENT_AGE_SECONDS / 3600.0,
                    )
                    continue

                # This is a qualifying external comment — generate a reply
                log.info(
                    "Generating reply for @%s in %s discussion #%d",
                    login, repo, disc_num,
                )

                # Build org context (reuse patrol's function)
                org_context = build_org_coherence_context(
                    [repo_cfg], org,
                ) if org else "(no org context available)"

                # Fetch claims
                claims_text = _fetch_claims(org)

                # Generate reply
                reply_text = _generate_reply(
                    repo=repo,
                    discussion_number=disc_num,
                    target_comment=comment,
                    all_comments=comments,
                    discussion_body=disc_body,
                    discussion_title=disc_title,
                    org_context=org_context,
                    claims_text=claims_text,
                )

                if not reply_text:
                    log.warning("Failed to generate reply for %s discussion #%d comment by @%s",
                                repo, disc_num, login)
                    continue

                # Validate length (100-300 words)
                word_count = len(reply_text.split())
                if word_count < 100:
                    log.warning("Reply too short (%d words, minimum 100), skipping", word_count)
                    continue

                # Post reply
                # Get the discussion node ID for GraphQL mutation
                disc_node_id = _get_discussion_node_id(repo, disc_num)
                if not disc_node_id:
                    log.warning("Could not get node ID for %s discussion #%d", repo, disc_num)
                    continue

                if DRY_RUN:
                    log.info(
                        "[DRY_RUN] Would reply to %s discussion #%d comment by @%s: %s",
                        repo, disc_num, login, reply_text[:100],
                    )
                    success = True
                else:
                    success = _post_discussion_comment(
                        repo, disc_num, disc_node_id, reply_text,
                    )

                if success:
                    # Record in DB to prevent duplicates
                    conn.execute(
                        "INSERT OR IGNORE INTO discussion_replies(repo, discussion_number, comment_id, replied_at) "
                        "VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
                        (repo, disc_num, db_id),
                    )
                    conn.commit()
                    replies_posted += 1
                    log.info(
                        "Recorded reply in discussion_replies: %s #%d comment %d",
                        repo, disc_num, db_id,
                    )
                    # One reply per discussion per cycle — stop processing
                    # further comments in this thread.
                    break
                else:
                    log.warning(
                        "Failed to post reply to %s discussion #%d comment by @%s",
                        repo, disc_num, login,
                    )

    log.info("Discussion responder cycle complete: %d reply(ies) posted", replies_posted)
    return replies_posted


if __name__ == "__main__":
    conn = open_db()
    try:
        run_discussion_responder(conn)
    finally:
        conn.close()

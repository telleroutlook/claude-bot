#!/usr/bin/env python3
"""
feishu_bot.py — Feishu interactive bot server (card.action.trigger v2).

Uses Feishu Card JSON 2.0 format which is required for card.action.trigger callbacks.
"""

import hashlib
import hmac
import http.server
import json
import logging
import os
import re
import sqlite3
import subprocess
import threading
import time
import urllib.request
from datetime import datetime, timezone

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [feishu-bot] %(levelname)s %(message)s",
)
log = logging.getLogger("feishu_bot")

FEISHU_APP_ID = os.environ.get("FEISHU_APP_ID", "")
FEISHU_APP_SECRET = os.environ.get("FEISHU_APP_SECRET", "")
FEISHU_CHAT_ID = os.environ.get("FEISHU_CHAT_ID", "")
GH_TOKEN = os.environ.get("GH_TOKEN", "")
DB_PATH = os.environ.get("DB_PATH", "/srv/claude-bot/db.sqlite3")
ANTHROPIC_AUTH_TOKEN = os.environ.get("ANTHROPIC_AUTH_TOKEN", "")
ANTHROPIC_BASE_URL = os.environ.get("ANTHROPIC_BASE_URL", "https://api.z.ai/api/anthropic").rstrip("/")
PORT = int(os.environ.get("FEISHU_BOT_PORT", "8767"))

# Fix 3: Feishu request signature verification
FEISHU_VERIFICATION_TOKEN = os.environ.get("FEISHU_VERIFICATION_TOKEN", "")
FEISHU_ENCRYPT_KEY = os.environ.get("FEISHU_ENCRYPT_KEY", "")

# Fix 5: DRY_RUN mode
DRY_RUN = os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")

# Fix 6: High-risk command keywords
DANGEROUS_KEYWORDS = ("delete", "remove", "drop", "clear", "destroy", "wipe", "rollback", "revert", "reset")

# Fix 7: Per-chat conversation history (in-memory, reset on restart — acceptable)
_conversation_history: dict[str, list[dict]] = {}  # chat_id → list of {role, content}
MAX_HISTORY = 5


def _get_history(chat_id: str) -> list[dict]:
    return _conversation_history.get(chat_id, [])


def _add_to_history(chat_id: str, role: str, content: str):
    history = _conversation_history.setdefault(chat_id, [])
    history.append({"role": role, "content": content[:500]})
    if len(history) > MAX_HISTORY * 2:  # user+assistant pairs
        _conversation_history[chat_id] = history[-(MAX_HISTORY * 2):]

# Repo alias → full repo name
REPO_ALIASES: dict[str, str] = {
    "ati": "WasmAgent/agent-trust-infra",
    "agent-trust-infra": "WasmAgent/agent-trust-infra",
    "was": "WasmAgent/wasmagent",
    "wasmagent": "WasmAgent/wasmagent",
    "gh": "WasmAgent/.github",
    "js": "WasmAgent/wasmagent-js",
    "wasmagent-js": "WasmAgent/wasmagent-js",
    "bs": "WasmAgent/bscode",
    "bscode": "WasmAgent/bscode",
    "tp": "WasmAgent/trace-pipeline",
    "sandbox": "telleroutlook/claude-bot-sandbox",
}

# Deduplicate message IDs to avoid double-processing (Fix 8: now SQLite-backed)
# _processed_message_ids kept for backwards compat (unused after Fix 8)

_tenant_token: str = ""
_token_expires: float = 0.0

# Fix 1: Auth cache
_auth_cache: dict[str, tuple[bool, float]] = {}  # open_id → (authorized, timestamp)
AUTH_CACHE_TTL = 3600

# Fix 4: Bot open_id cache
_bot_open_id: str = ""


def get_tenant_token() -> str:
    global _tenant_token, _token_expires
    if time.time() < _token_expires - 60:
        return _tenant_token
    try:
        payload = json.dumps({
            "app_id": FEISHU_APP_ID,
            "app_secret": FEISHU_APP_SECRET,
        }).encode()
        req = urllib.request.Request(
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
        _tenant_token = data["tenant_access_token"]
        _token_expires = time.time() + data.get("expire", 7200)
        return _tenant_token
    except Exception as e:
        log.error("Failed to get tenant token: %s", e)
        return ""


# Fix 1: Org member auth check helper
def _is_authorized_sender(open_id: str) -> bool:
    """Check if the sender's open_id belongs to an authorized org member."""
    cached = _auth_cache.get(open_id)
    if cached and time.time() - cached[1] < AUTH_CACHE_TTL:
        return cached[0]

    token = get_tenant_token()
    if not token:
        return True  # fail open if can't verify

    try:
        req = urllib.request.Request(
            f"https://open.feishu.cn/open-apis/contact/v3/users/{open_id}?user_id_type=open_id",
            headers={"Authorization": f"Bearer {token}"}
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read())
        # If we can get user info via tenant token, they're in our org
        result = data.get("code", -1) == 0
    except Exception:
        result = True  # fail open

    _auth_cache[open_id] = (result, time.time())
    return result


# Fix 3: Feishu event token verification
def _verify_feishu_event(data: dict) -> bool:
    """Verify the token in event header matches our verification token."""
    if not FEISHU_VERIFICATION_TOKEN:
        return True  # not configured — skip verification
    token = data.get("header", {}).get("token", "") or data.get("token", "")
    if token and token != FEISHU_VERIFICATION_TOKEN:
        log.warning("Feishu event token mismatch")
        return False
    return True


def _verify_lark_signature(timestamp: str, nonce: str, body: bytes, signature: str) -> bool:
    """Verify X-Lark-Signature header for callback events."""
    if not FEISHU_ENCRYPT_KEY:
        return True
    import hmac as _hmac
    import hashlib as _hashlib
    content = (timestamp + nonce + FEISHU_ENCRYPT_KEY).encode() + body
    computed = _hashlib.sha256(content).hexdigest()
    return computed == signature


# Fix 4: Dynamic bot open_id fetch
def get_bot_open_id() -> str:
    """Fetch and cache the bot's own open_id via Bot API."""
    global _bot_open_id
    if _bot_open_id:
        return _bot_open_id
    token = get_tenant_token()
    if not token:
        return ""
    try:
        req = urllib.request.Request(
            "https://open.feishu.cn/open-apis/bot/v3/info",
            headers={"Authorization": f"Bearer {token}"}
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read())
        _bot_open_id = data.get("bot", {}).get("open_id", "")
        log.info("Bot open_id: %s", _bot_open_id)
    except Exception as e:
        log.warning("Could not fetch bot open_id: %s", e)
    return _bot_open_id


# Fix 6: Dangerous keyword check
def _is_dangerous(title: str, body: str) -> bool:
    """Return True if the title/body contain high-risk action keywords."""
    combined = (title + " " + body).lower()
    return any(kw in combined for kw in DANGEROUS_KEYWORDS)


# Fix 8: SQLite-backed message dedup
def _is_message_processed(message_id: str) -> bool:
    """Check if we already handled this message. Uses SQLite for persistence across restarts."""
    if not message_id:
        return False
    try:
        conn = sqlite3.connect(DB_PATH, timeout=5)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS processed_messages (
                message_id TEXT PRIMARY KEY,
                processed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Clean old entries (> 2 hours)
        conn.execute("DELETE FROM processed_messages WHERE processed_at < datetime('now', '-2 hours')")
        # Try to insert — fails if already exists
        conn.execute("INSERT OR IGNORE INTO processed_messages(message_id) VALUES(?)", (message_id,))
        changes = conn.total_changes
        conn.commit()
        conn.close()
        return changes == 0  # 0 changes = already existed = already processed
    except Exception:
        return False  # fail open


def gh(args: list[str]) -> tuple[bool, str]:
    """Run gh CLI. Returns (success, output)."""
    env = os.environ.copy()
    if GH_TOKEN:
        env["GH_TOKEN"] = GH_TOKEN
    try:
        result = subprocess.run(
            ["gh"] + args, capture_output=True, text=True, timeout=30, env=env,
        )
        return result.returncode == 0, (result.stdout + result.stderr).strip()
    except Exception as e:
        return False, str(e)


def create_issue(repo: str, title: str, body: str) -> tuple[bool, str]:
    if DRY_RUN:
        log.info("[DRY_RUN] Would create issue: %s — %s", repo, title)
        return True, f"https://github.com/{repo}/issues/999 (dry-run)"
    ok, out = gh(["issue", "create", "--repo", repo,
                  "--title", title, "--label", "claude", "--body", body])
    if ok:
        for line in out.splitlines():
            if "github.com" in line:
                return True, line.strip()
        return True, out
    return False, out


# Fix 6: Helper to send a card to the group chat
def _send_card_to_group(card: dict, reply_to: str = ""):
    """Send an interactive card to the group via Bot API."""
    chat_id = FEISHU_CHAT_ID
    if not chat_id:
        log.warning("FEISHU_CHAT_ID not set — cannot send card")
        return
    token = get_tenant_token()
    if not token:
        return
    payload = json.dumps({
        "receive_id": chat_id,
        "msg_type": "interactive",
        "content": json.dumps(card, ensure_ascii=False),
    }, ensure_ascii=False).encode("utf-8")
    try:
        req = urllib.request.Request(
            "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id",
            data=payload,
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Authorization": f"Bearer {token}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            result = json.loads(resp.read())
            if result.get("code", 0) != 0:
                log.warning("Feishu card send error: %s", result)
    except Exception as e:
        log.warning("Failed to send card to group: %s", e)


def build_patrol_card_v2(repo: str, title: str, body: str, priority: int, repo_full: str = "") -> dict:
    """Build Feishu Card JSON 2.0 format with callback buttons using column_set."""
    color = "red" if priority <= 15 else "orange" if priority <= 30 else "blue"
    target_repo = repo_full or repo

    return {
        "schema": "2.0",
        "config": {
            "wide_screen_mode": True,
            "update_multi": True,
            "enable_forward_interaction": True,
        },
        "header": {
            "title": {"tag": "plain_text", "content": f"💡 Patrol 建议 — {repo}"},
            "template": color,
        },
        "body": {
            "direction": "vertical",
            "elements": [
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": f"**{title}**\n\n{body[:400]}",
                    },
                },
                {
                    "tag": "column_set",
                    "flex_mode": "stretch",
                    "background_style": "default",
                    "columns": [
                        {
                            "tag": "column",
                            "width": "auto",
                            "weight": 1,
                            "elements": [
                                {
                                    "tag": "button",
                                    "text": {"tag": "plain_text", "content": "🚀 立即实现"},
                                    "type": "primary",
                                    "behaviors": [
                                        {
                                            "type": "callback",
                                            "value": {
                                                "action": "implement",
                                                "repo": target_repo,
                                                "title": title,
                                                "body": body,
                                            },
                                        }
                                    ],
                                }
                            ],
                        },
                        {
                            "tag": "column",
                            "width": "auto",
                            "weight": 1,
                            "elements": [
                                {
                                    "tag": "button",
                                    "text": {"tag": "plain_text", "content": "⏭ 跳过"},
                                    "type": "default",
                                    "behaviors": [
                                        {
                                            "type": "callback",
                                            "value": {"action": "dismiss"},
                                        }
                                    ],
                                }
                            ],
                        },
                    ],
                },
            ],
        },
    }


def make_updated_card_v2(title: str, content: str, color: str) -> dict:
    """Card JSON 2.0 to replace the original after button click."""
    return {
        "schema": "2.0",
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": color,
        },
        "body": {
            "direction": "vertical",
            "elements": [
                {
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": content},
                }
            ],
        },
    }


def handle_card_action(event: dict) -> dict:
    """Process button click. Returns Feishu callback response dict."""
    action_value = event.get("action", {}).get("value", {})
    token = event.get("token", "")
    action = action_value.get("action", "")

    if action == "implement":
        repo = action_value.get("repo", "")
        title = action_value.get("title", "")
        body = action_value.get("body", "")

        if not repo or not title:
            return {
                "toast": {"type": "error", "content": "缺少必要参数"},
            }

        log.info("Creating issue: %s — %s", repo, title)
        ok, url = create_issue(repo, title, body)

        if ok:
            log.info("Issue created: %s", url)
            return {
                "toast": {
                    "type": "success",
                    "i18n": {"zh_cn": "✅ 已加入开发队列", "en_us": "Added to dev queue"},
                },
                "card": {
                    "type": "raw",
                    "data": make_updated_card_v2(
                        "✅ 已加入开发队列",
                        f"**{repo}**\n{title}\n\n[查看 Issue]({url})",
                        "green",
                    ),
                },
            }
        else:
            log.error("Issue creation failed: %s", url[:200])
            return {
                "toast": {"type": "error", "content": f"创建失败: {url[:100]}"},
            }

    elif action == "dismiss":
        # Record dismissal in DB
        try:
            import hashlib
            title = action_value.get("title", "")
            repo = action_value.get("repo", "")
            if title and repo:
                title_hash = hashlib.md5(title.lower().encode()).hexdigest()[:12]
                db_conn = sqlite3.connect(DB_PATH, timeout=5)
                db_conn.execute(
                    "INSERT OR IGNORE INTO patrol_dismissed(repo, title_hash, title) VALUES(?,?,?)",
                    (repo, title_hash, title[:200])
                )
                db_conn.commit()
                db_conn.close()
                log.info("Recorded dismissed suggestion: %s", title[:60])
        except Exception as e:
            log.debug("Could not record dismissal: %s", e)
        return {
            "toast": {"type": "info", "content": "已跳过"},
            "card": {
                "type": "raw",
                "data": make_updated_card_v2("⏭ 已跳过", "本条建议已忽略", "grey"),
            },
        }

    return {"toast": {"type": "info", "content": "Unknown action"}}


# ---------------------------------------------------------------------------
# Message command handler (@ bot in group)
# ---------------------------------------------------------------------------

def send_text_to_group(text: str, chat_id: str = ""):
    """Send a plain text message to the Feishu group."""
    cid = chat_id or FEISHU_CHAT_ID
    if not cid:
        return
    token = get_tenant_token()
    payload = json.dumps({
        "receive_id": cid,
        "msg_type": "text",
        "content": json.dumps({"text": text}),
    }).encode()
    try:
        req = urllib.request.Request(
            "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id",
            data=payload,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10):
            pass
    except Exception as e:
        log.warning("Failed to send text to group: %s", e)


def reply_message(message_id: str, text: str, thread_id: str = ""):
    """Reply to a specific Feishu message, creating a thread."""
    token = get_tenant_token()
    payload = json.dumps({
        "msg_type": "text",
        "content": json.dumps({"text": text}),
    }).encode()
    # Reply to original message (creates/continues thread in Feishu)
    url = f"https://open.feishu.cn/open-apis/im/v1/messages/{message_id}/reply"
    try:
        req = urllib.request.Request(url, data=payload,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
            method="POST")
        with urllib.request.urlopen(req, timeout=10):
            pass
    except Exception as e:
        log.warning("Failed to reply to message: %s", e)
        # Fallback: send to group
        send_text_to_group(text)


def call_ai_for_command(user_text: str, queue_summary: str = "", history: list[dict] | None = None) -> dict:
    """
    Use glm-4.7 with tool-calling to understand any natural language message.
    AI decides whether to call db_query_tool or answer directly.
    Returns: {"intent": str, "repo": str, "title": str, "body": str, "response": str}
    """
    if not ANTHROPIC_AUTH_TOKEN:
        return {"intent": "unknown", "raw": user_text}

    known_repos = "\n".join(f"  {k} → {v}" for k, v in REPO_ALIASES.items())
    context = f"\nCurrent queue summary (may not contain specific issue details):\n{queue_summary}" if queue_summary else ""

    system_prompt = f"""You are an intelligent assistant for an autonomous GitHub development bot.
You can query the database for specific issue details using the query_issue tool.
{context}

Known repo aliases:
{known_repos}

When the user asks about a specific issue (#N), use the query_issue tool to get accurate status.
For general questions about the queue or progress, answer from the context above.

After gathering any needed information, respond with ONLY valid JSON:
{{
  "intent": "create_issue" | "query_status" | "query_queue" | "query_detail" | "cancel_job" | "requeue_job" | "requeue_all_failed" | "list_dismissed" | "query_history" | "unknown",
  "repo": "<full repo name, only for create_issue>",
  "title": "<English issue title with fix:/feat:/docs: prefix, only for create_issue>",
  "body": "<English acceptance criteria, only for create_issue>",
  "response": "<helpful Chinese reply — always provide this for queries>"
}}"""

    # Define tool for AI to call
    tools = [
        {
            "name": "query_issue",
            "description": "Query the exact status of a specific issue from the development database. Use this when the user asks about a particular issue number like '#7' or '#20'.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "issue_number": {
                        "type": "integer",
                        "description": "The GitHub issue number to look up"
                    }
                },
                "required": ["issue_number"]
            }
        }
    ]

    try:
        messages = []
        if history:
            messages.extend(history)
        messages.append({"role": "user", "content": user_text + (f"\n\nSystem context: {system_prompt}" if not history else "")})
        if not history:
            # On first message, inject system context
            messages = [{"role": "user", "content": f"{system_prompt}\n\nUser: {user_text}"}]

        payload = json.dumps({
            "model": "glm-5-turbo",
            "max_tokens": 800,
            "tools": tools,
            "messages": messages,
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
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read())

        # Handle tool use: AI wants to call query_issue
        tool_results = []
        final_text = ""
        for block in data.get("content", []):
            if block.get("type") == "tool_use" and block.get("name") == "query_issue":
                issue_number = block.get("input", {}).get("issue_number")
                if issue_number:
                    tool_result = db_query_tool(int(issue_number))
                    tool_results.append({
                        "type": "tool_result",
                        "tool_use_id": block.get("id"),
                        "content": tool_result,
                    })
                    log.info("Tool call: query_issue(#%d) → %s", issue_number, tool_result[:80])
            elif block.get("type") == "text":
                final_text = block.get("text", "").strip()

        # If tool was called, do a follow-up call with the tool result
        if tool_results:
            messages_with_tool = messages + [
                {"role": "assistant", "content": data["content"]},
                {"role": "user", "content": tool_results},
            ]
            payload2 = json.dumps({
                "model": "glm-5-turbo",
                "max_tokens": 600,
                "messages": messages_with_tool,
            }).encode()
            req2 = urllib.request.Request(
                f"{ANTHROPIC_BASE_URL}/v1/messages",
                data=payload2,
                headers={"Content-Type": "application/json",
                         "x-api-key": ANTHROPIC_AUTH_TOKEN,
                         "anthropic-version": "2023-06-01"},
                method="POST",
            )
            with urllib.request.urlopen(req2, timeout=20) as resp2:
                data2 = json.loads(resp2.read())
            for block in data2.get("content", []):
                if block.get("type") == "text":
                    final_text = block.get("text", "").strip()

        if not final_text:
            return {"intent": "unknown", "raw": user_text}

        # Parse JSON from final response
        text = re.sub(r"```(?:json)?\s*", "", final_text)
        text = re.sub(r"\s*```\s*$", "", text).strip()
        # Find JSON object in response
        m = re.search(r'\{.*\}', text, re.DOTALL)
        if m:
            return json.loads(m.group(0))
        return {"intent": "query_detail", "response": final_text}

    except Exception as e:
        log.warning("AI command parse failed: %s", e)
        return {"intent": "unknown", "raw": user_text}


def db_query_tool(issue_number: int) -> str:
    """Tool: query exact status of a specific issue from DB. Called by AI when needed."""
    try:
        conn = sqlite3.connect(DB_PATH, timeout=5)
        conn.row_factory = sqlite3.Row
        row = conn.execute("""
            SELECT issue_number, repo, state, stage, title, pr_number,
                   finished_at, last_error
            FROM jobs WHERE issue_number=?
            ORDER BY id DESC LIMIT 1
        """, (issue_number,)).fetchone()
        conn.close()
        if not row:
            return f"No record found for #{issue_number} in the database."
        state_map = {
            "merged": "completed/merged",
            "running": "currently running",
            "reviewing": "under AI review",
            "pending": "waiting to execute",
            "fixing": "fixing tests",
            "remote_ci_failed": "CI failed",
            "review_failed": "review rejected",
            "blocked": "blocked",
            "max_retry_exceeded": "failed (max retries exceeded)",
        }
        status = state_map.get(row["state"], row["state"])
        result = f"Issue #{issue_number}: {row['title']} | Status: {status}"
        if row["state"] == "merged" and row["finished_at"]:
            result += f" | Completed: {row['finished_at'][:16]}"
        if row["pr_number"]:
            result += f" | PR: #{row['pr_number']}"
        if row["state"] in ("max_retry_exceeded", "review_failed") and row["last_error"]:
            result += f" | Error: {row['last_error'][:150]}"
        return result
    except Exception as e:
        return f"DB query error: {e}"


def get_queue_summary() -> str:
    """Query DB for comprehensive queue status including all issues."""
    try:
        conn = sqlite3.connect(DB_PATH, timeout=5)
        conn.row_factory = sqlite3.Row

        running = conn.execute("""
            SELECT repo, issue_number, stage, substr(title,1,40) as title
            FROM jobs WHERE state='running' LIMIT 1
        """).fetchone()

        pending = conn.execute("""
            SELECT COUNT(*) FROM jobs
            WHERE state IN ('pending','fixing','remote_ci_failed','review_failed')
        """).fetchone()[0]

        merged_today = conn.execute("""
            SELECT COUNT(*) FROM jobs
            WHERE state='merged' AND DATE(finished_at)=DATE('now')
        """).fetchone()[0]

        total_merged = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE state='merged'"
        ).fetchone()[0]

        rate_limited = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE state='rate_limit_paused'"
        ).fetchone()[0]

        # All active jobs with their status
        all_active = conn.execute("""
            SELECT issue_number, state, stage, priority, substr(title,1,45) as title,
              CASE state
                WHEN 'running' THEN '▶️ 执行中'
                WHEN 'reviewing' THEN '🔍 审查中'
                WHEN 'merged' THEN '✅ 已合并'
                WHEN 'pending' THEN '⏳ 等待'
                WHEN 'fixing' THEN '🔧 修复中'
                WHEN 'remote_ci_failed' THEN '❌ CI失败'
                WHEN 'review_failed' THEN '⚠️ 审查失败'
                WHEN 'rate_limit_paused' THEN '⏸ 限流'
                ELSE state
              END as status_label
            FROM jobs
            WHERE state NOT IN ('blocked','max_retry_exceeded','discussion')
            ORDER BY
              CASE state WHEN 'running' THEN 0 WHEN 'reviewing' THEN 1
                         WHEN 'merged' THEN 10 ELSE 5 END,
              priority ASC, created_at ASC
            LIMIT 20
        """).fetchall()

        # Recent merges (today)
        recent_merged = conn.execute("""
            SELECT issue_number, substr(title,1,45) as title
            FROM jobs WHERE state='merged' AND DATE(finished_at)=DATE('now')
            ORDER BY finished_at DESC LIMIT 5
        """).fetchall()

        conn.close()

        lines = ["📊 **开发队列完整状态**"]
        if running:
            lines.append(f"\n▶️ **正在执行**：#{running['issue_number']} {running['title']}")
        else:
            lines.append("\n▶️ 当前空闲")

        lines.append(f"⏳ 待执行：{pending} 个 | ✅ 今日合并：{merged_today} 个 | 累计：{total_merged} 个")
        if rate_limited:
            lines.append(f"⏸ 限流暂停：{rate_limited} 个")

        # Show all active issues
        if all_active:
            lines.append("\n**所有任务状态：**")
            for j in all_active:
                lines.append(f"  {j['status_label']} **#{j['issue_number']}** {j['title']}")

        if recent_merged:
            lines.append("\n**今日已完成：**")
            for j in recent_merged:
                lines.append(f"  ✅ #{j['issue_number']} {j['title']}")

        return "\n".join(lines)
    except Exception as e:
        return f"无法获取状态：{e}"


def _cancel_job(issue_number: int) -> str:
    """Cancel a running or pending job by issue number."""
    try:
        conn = sqlite3.connect(DB_PATH, timeout=5)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT id, state, stage, title FROM jobs WHERE issue_number=? ORDER BY id DESC LIMIT 1",
            (issue_number,)
        ).fetchone()
        if not row:
            conn.close()
            return f"❓ 没有找到 #{issue_number} 的任务记录。"

        job_id = row["id"]
        state = row["state"]
        title = row["title"]

        if state in ("merged", "max_retry_exceeded", "blocked"):
            conn.close()
            return f"#{issue_number} {title}\n当前状态「{state}」，无需取消。"

        conn.execute("""
            UPDATE jobs SET state='blocked', stage='cancelled_by_user',
                last_error='Cancelled via Feishu bot',
                lease_owner=NULL, lease_expires_at=NULL,
                finished_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP
            WHERE id=?
        """, (job_id,))
        conn.commit()
        conn.close()

        return (
            f"✅ 已取消 #{issue_number}: {title}\n\n"
            f"如需重新执行，请回复「重新执行 #{issue_number}」或在 GitHub issue 上重新添加 claude 标签。"
        )
    except Exception as e:
        return f"❌ 取消失败：{e}"


def _requeue_job(issue_number: int) -> str:
    """Re-queue a failed or cancelled job by resetting it to pending."""
    try:
        conn = sqlite3.connect(DB_PATH, timeout=5)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT id, state, title FROM jobs WHERE issue_number=? ORDER BY id DESC LIMIT 1",
            (issue_number,)
        ).fetchone()
        if not row:
            conn.close()
            return f"❓ 没有找到 #{issue_number} 的任务记录。"

        job_id = row["id"]
        state = row["state"]
        title = row["title"]

        if state == "merged":
            conn.close()
            return f"#{issue_number} {title}\n已合并完成，无需重新执行。"

        if state in ("running", "reviewing"):
            conn.close()
            return f"#{issue_number} {title}\n当前正在执行中（状态：{state}），无需重新排队。"

        conn.execute("""
            UPDATE jobs SET state='pending', stage='requeued_by_user',
                retry_count=0, last_error=NULL,
                lease_owner=NULL, lease_expires_at=NULL,
                finished_at=NULL, updated_at=CURRENT_TIMESTAMP
            WHERE id=?
        """, (job_id,))
        conn.commit()
        conn.close()

        return f"✅ 已重新排队 #{issue_number}: {title}\n任务将尽快执行。"
    except Exception as e:
        return f"❌ 重新排队失败：{e}"


def _requeue_all_failed() -> str:
    """Re-queue all max_retry_exceeded jobs (excluding permanently excluded ones)."""
    try:
        conn = sqlite3.connect(DB_PATH, timeout=5)
        conn.row_factory = sqlite3.Row

        # Find jobs that can be retried
        failed = conn.execute("""
            SELECT id, repo, issue_number, substr(title,1,50) as title
            FROM jobs
            WHERE state='max_retry_exceeded'
              AND stage NOT IN ('permanently_excluded','discuss_only_mode','repo_not_registered')
            ORDER BY priority ASC
        """).fetchall()

        if not failed:
            conn.close()
            return "✅ 没有需要重试的失败任务。"

        # Reset them to pending
        ids = [r["id"] for r in failed]
        placeholders = ",".join("?" * len(ids))
        conn.execute(f"""
            UPDATE jobs SET state='pending', stage='queued',
                retry_count=0, ci_retry_count=0, review_retry_count=0,
                worktree_path=NULL, branch=NULL, pr_number=NULL, pr_head_sha=NULL,
                lease_owner=NULL, lease_expires_at=NULL, last_error=NULL,
                updated_at=CURRENT_TIMESTAMP
            WHERE id IN ({placeholders})
        """, ids)
        conn.commit()

        # Re-add claude label on GitHub
        env = {**__import__('os').environ}
        requeued = []
        for r in failed:
            result = subprocess.run(
                ["gh", "issue", "edit", str(r["issue_number"]),
                 "--repo", r["repo"], "--add-label", "claude"],
                capture_output=True, env=env,
            )
            status = "✅" if result.returncode == 0 else "⚠️"
            requeued.append(f"  {status} {r['repo'].split('/')[-1]}#{r['issue_number']}: {r['title']}")

        conn.close()
        lines = [f"🔄 已重新加入队列 {len(failed)} 个任务："]
        lines.extend(requeued)
        return "\n".join(lines)
    except Exception as e:
        return f"❌ 重试失败：{e}"


def _list_dismissed_suggestions() -> str:
    try:
        conn = sqlite3.connect(DB_PATH, timeout=5)
        conn.row_factory = sqlite3.Row
        rows = conn.execute("""
            SELECT repo, title_hash, title, dismissed_at
            FROM patrol_dismissed
            ORDER BY dismissed_at DESC LIMIT 10
        """).fetchall()
        conn.close()
        if not rows:
            return "📋 没有已忽略的建议。"
        lines = ["📋 **最近忽略的 Patrol 建议（最多10条）：**"]
        for r in rows:
            repo_short = r["repo"].split("/")[-1]
            dismissed_date = r["dismissed_at"][:10]
            title_display = r["title"][:60] if r["title"] else f"hash:{r['title_hash']}"
            lines.append(f"  • {repo_short}: {title_display} ({dismissed_date})")
        lines.append("\n提示：忽略记录30天后自动过期。")
        return "\n".join(lines)
    except Exception as e:
        return f"查询失败：{e}"


def _get_today_history() -> str:
    """Return what got merged today."""
    try:
        conn = sqlite3.connect(DB_PATH, timeout=5)
        conn.row_factory = sqlite3.Row
        merged = conn.execute("""
            SELECT issue_number, repo, substr(title,1,50) as title,
                   finished_at, token_input+token_output as tokens
            FROM jobs
            WHERE state='merged' AND DATE(finished_at)=DATE('now')
            ORDER BY finished_at DESC
        """).fetchall()
        conn.close()
        if not merged:
            return "📋 今天还没有完成任何任务。"
        lines = [f"📋 **今日已完成 {len(merged)} 个任务：**"]
        for j in merged:
            repo_short = j["repo"].split("/")[-1]
            ts = j["finished_at"][:16] if j["finished_at"] else "?"
            tok = f" ({j['tokens']:,}t)" if j["tokens"] else ""
            lines.append(f"  ✅ {repo_short}#{j['issue_number']}: {j['title']}{tok} [{ts}]")
        return "\n".join(lines)
    except Exception as e:
        return f"查询失败：{e}"


def handle_message(event: dict, message_id: str):
    """Process an incoming @bot message. Runs in a background thread."""
    msg_content = event.get("message", {}).get("content", "{}")
    chat_id = event.get("message", {}).get("chat_id", FEISHU_CHAT_ID)
    sender = event.get("sender", {}).get("sender_id", {}).get("open_id", "")

    # Fix 1: Verify sender is authorized (org member)
    sender_open_id = event.get("sender", {}).get("sender_id", {}).get("open_id", "")
    if sender_open_id and not _is_authorized_sender(sender_open_id):
        reply_message(message_id, "⛔ 你没有权限使用此 Bot。", thread_id=message_id)
        return

    try:
        content_obj = json.loads(msg_content)
        # Extract text, strip @mentions
        raw_text = content_obj.get("text", "")
        # Remove @bot mention
        raw_text = re.sub(r"@\S+", "", raw_text).strip()
    except Exception:
        raw_text = msg_content

    if not raw_text:
        reply_message(message_id, "👋 你好！可以直接用自然语言告诉我你需要什么，比如询问任务进度、创建开发任务等。")
        return

    log.info("Processing message from %s: %r", sender, raw_text[:80])

    # Check if this is a numbered reply to a pending patrol suggestion (no AI needed)
    if _handle_patrol_reply(raw_text, chat_id, message_id):
        return

    # Always use AI with tool-calling — AI decides whether to query DB for specific issues

    # Get current queue state to give AI context for answering questions
    queue_summary = get_queue_summary()
    # Add today's history to context for better AI answers
    today_history = _get_today_history()
    if "今日已完成" in today_history and "0 个" not in today_history:
        queue_summary += f"\n\n{today_history}"

    # Per-user conversation history
    history_key = f"{chat_id}:{sender_open_id}"
    history = _get_history(history_key)

    # AI handles everything: parses intent, calls query_issue tool if needed, answers
    parsed = call_ai_for_command(raw_text, queue_summary=queue_summary, history=history)
    intent = parsed.get("intent", "unknown")

    # Record this exchange in conversation history
    _add_to_history(history_key, "user", raw_text)
    response_text = parsed.get("response", "") or queue_summary
    _add_to_history(history_key, "assistant", response_text[:200])

    if intent == "create_issue":
        repo = parsed.get("repo", "WasmAgent/wasmagent")
        title = parsed.get("title", "").strip()
        body = parsed.get("body", raw_text).strip()

        if not title:
            reply_message(message_id, "❓ 请描述要做什么以及针对哪个仓库，我来帮你创建任务。")
            return

        # Fix 6: High-risk operation — send confirm card instead of executing immediately
        if _is_dangerous(title, body):
            confirm_card = {
                "schema": "2.0",
                "config": {"wide_screen_mode": True},
                "header": {"title": {"tag": "plain_text", "content": "⚠️ 高风险操作确认"}, "template": "red"},
                "body": {"direction": "vertical", "elements": [
                    {"tag": "div", "text": {"tag": "lark_md", "content": f"检测到高风险操作，是否确认执行？\n\n**{title}**\n\n{body[:200]}"}},
                    {"tag": "column_set", "flex_mode": "stretch", "background_style": "default", "columns": [
                        {"tag": "column", "width": "auto", "weight": 1, "elements": [
                            {"tag": "button", "text": {"tag": "plain_text", "content": "✅ 确认执行"},
                             "type": "danger",
                             "behaviors": [{"type": "callback", "value": {"action": "implement", "repo": repo, "title": title, "body": body}}]}
                        ]},
                        {"tag": "column", "width": "auto", "weight": 1, "elements": [
                            {"tag": "button", "text": {"tag": "plain_text", "content": "❌ 取消"},
                             "type": "default",
                             "behaviors": [{"type": "callback", "value": {"action": "dismiss"}}]}
                        ]},
                    ]},
                ]},
            }
            _send_card_to_group(confirm_card, reply_to=message_id)
            return

        reply_message(message_id, f"⏳ 正在创建任务：{repo}\n**{title}**")

        ok, url = create_issue(repo, title, body)
        if ok:
            issue_num = re.search(r"/issues/(\d+)", url)
            num_str = f"#{issue_num.group(1)}" if issue_num else ""
            reply_message(message_id,
                f"✅ 已创建并加入开发队列！\n"
                f"**{repo}{num_str}**: {title}\n"
                f"[查看 Issue]({url})")
        else:
            reply_message(message_id, f"❌ 创建失败：{url[:200]}")

    elif intent in ("query_status", "query_queue"):
        # AI can add extra context via "response" field, or fall back to raw summary
        ai_response = parsed.get("response", "").strip()
        response = ai_response if ai_response else queue_summary
        pending_info = _get_pending_suggestions_info(chat_id)
        if pending_info:
            response += pending_info
        reply_message(message_id, response)

    elif intent == "query_detail":
        # AI answered a specific question in the "response" field
        response = parsed.get("response", "").strip()
        reply_message(message_id, response if response else queue_summary)

    elif intent == "cancel_job":
        m = re.search(r'#(\d+)', raw_text)
        if not m:
            reply_message(message_id, "❓ 请指定要取消的任务编号，例如「取消 #20」")
            return
        issue_number = int(m.group(1))
        result = _cancel_job(issue_number)
        reply_message(message_id, result)

    elif intent == "requeue_job":
        m = re.search(r'#(\d+)', raw_text)
        if not m:
            reply_message(message_id, "❓ 请指定要重新执行的任务编号，例如「重新执行 #20」")
            return
        issue_number = int(m.group(1))
        result = _requeue_job(issue_number)
        reply_message(message_id, result)

    elif intent == "requeue_all_failed":
        result = _requeue_all_failed()
        reply_message(message_id, result)

    elif intent == "list_dismissed":
        result = _list_dismissed_suggestions()
        reply_message(message_id, result)

    elif intent == "query_history":
        history_summary = _get_today_history()
        reply_message(message_id, history_summary)

    else:
        response = parsed.get("response", "")
        if response:
            reply_message(message_id, response)
        else:
            # Generate dynamic help from REPO_ALIASES
            repo_list = ", ".join(f"{k}={v.split('/')[-1]}" for k, v in REPO_ALIASES.items() if len(k) <= 3)
            reply_message(message_id,
                f"🤖 直接用自然语言告诉我你想做什么，我会理解并执行。\n\n"
                f"**可以问**：任务进度、还有几个待执行、某个 issue 完成了吗、帮我创建一个修复任务...\n"
                f"**仓库简称**：{repo_list}"
            )



class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Claude Bot Feishu Service OK")

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        log.debug("POST body: %s", body[:500].decode(errors="replace"))

        # Fix 3: Verify X-Lark-Signature if present
        lark_sig = self.headers.get("X-Lark-Signature", "")
        lark_ts = self.headers.get("X-Lark-Request-Timestamp", "")
        lark_nonce = self.headers.get("X-Lark-Request-Nonce", "")
        if lark_sig and not _verify_lark_signature(lark_ts, lark_nonce, body, lark_sig):
            self.send_response(403)
            self.end_headers()
            return

        try:
            data = json.loads(body)
        except Exception:
            self.send_response(400)
            self.end_headers()
            return

        # Fix 3: Verify event token
        if not _verify_feishu_event(data):
            self.send_response(403)
            self.end_headers()
            return

        # URL verification challenge
        if data.get("type") == "url_verification":
            challenge = data.get("challenge", "")
            log.info("URL verification challenge received")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"challenge": challenge}).encode())
            return

        # Card callback v2: schema=2.0, header.event_type=card.action.trigger
        schema = data.get("schema", "")
        header = data.get("header", {})
        event_type = header.get("event_type", "")

        if schema == "2.0" and event_type == "card.action.trigger":
            event = data.get("event", {})
            log.info("Card action trigger v2: action=%s",
                     event.get("action", {}).get("value", {}).get("action", "?"))
            response = handle_card_action(event)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(response).encode())
            return

        # Message received event (v2.0): im.message.receive_v1
        if schema == "2.0" and event_type == "im.message.receive_v1":
            event = data.get("event", {})
            message = event.get("message", {})
            message_id = message.get("message_id", "")
            chat_type = message.get("chat_type", "")
            mentions = message.get("mentions", [])

            # Fix 4: Dynamic bot open_id (no hardcoded value)
            bot_open_id = get_bot_open_id()
            is_mentioned = any(m.get("id", {}).get("open_id") == bot_open_id for m in mentions) if bot_open_id else False
            is_p2p = chat_type == "p2p"

            # Fix 8: SQLite-backed dedup (persistent across restarts)
            if not _is_message_processed(message_id):
                if is_mentioned or is_p2p:
                    log.info("Received message id=%s (mentioned=%s p2p=%s)", message_id, is_mentioned, is_p2p)
                    # Handle asynchronously — respond to Feishu within 3s
                    threading.Thread(
                        target=handle_message,
                        args=(event, message_id),
                        daemon=True,
                    ).start()

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"code":0}')
            return

        # Legacy card callback v1: has "token" and "action" at top level
        if "action" in data and "open_id" in data:
            action_value = data.get("action", {}).get("value", {})
            token = data.get("token", "")
            log.info("Card action legacy v1: action=%s", action_value.get("action", "?"))
            # Build a fake event dict compatible with handle_card_action
            fake_event = {"action": {"value": action_value}, "token": token}
            response = handle_card_action(fake_event)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(response).encode())
            return

        log.debug("Unhandled POST: keys=%s", list(data.keys()))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"code":0}')


# ---------------------------------------------------------------------------
# Patrol pending suggestions — persisted to SQLite so they survive restarts
# ---------------------------------------------------------------------------


def _get_patrol_db():
    """Get a DB connection with patrol_pending table ensured."""
    conn = sqlite3.connect(DB_PATH, timeout=5)
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS patrol_pending (
            chat_id TEXT PRIMARY KEY,
            suggestions_json TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    return conn


def _save_patrol_suggestions(chat_id: str, suggestions: list[dict]):
    """Save patrol suggestions to SQLite for persistence across restarts."""
    try:
        conn = _get_patrol_db()
        conn.execute(
            "INSERT OR REPLACE INTO patrol_pending(chat_id, suggestions_json, created_at) VALUES(?, ?, CURRENT_TIMESTAMP)",
            (chat_id, json.dumps(suggestions, ensure_ascii=False))
        )
        conn.commit()
        conn.close()
    except Exception as e:
        log.warning("Failed to save patrol suggestions: %s", e)


def _load_patrol_suggestions(chat_id: str) -> list[dict]:
    """Load patrol suggestions from SQLite. Returns empty list if none."""
    try:
        conn = _get_patrol_db()
        row = conn.execute(
            "SELECT suggestions_json FROM patrol_pending WHERE chat_id=?", (chat_id,)
        ).fetchone()
        conn.close()
        if row:
            return json.loads(row[0])
        return []
    except Exception as e:
        log.warning("Failed to load patrol suggestions: %s", e)
        return []


def _delete_patrol_suggestions(chat_id: str):
    """Delete patrol suggestions from SQLite after handling."""
    try:
        conn = _get_patrol_db()
        conn.execute("DELETE FROM patrol_pending WHERE chat_id=?", (chat_id,))
        conn.commit()
        conn.close()
    except Exception as e:
        log.warning("Failed to delete patrol suggestions: %s", e)


def _expire_old_patrol_suggestions():
    """Delete patrol suggestions older than 24 hours."""
    try:
        conn = _get_patrol_db()
        cur = conn.execute(
            "DELETE FROM patrol_pending WHERE created_at < datetime('now', '-24 hours')"
        )
        deleted = cur.rowcount
        conn.commit()
        conn.close()
        if deleted:
            log.info("Expired %d old patrol suggestions (>24h)", deleted)
    except Exception as e:
        log.warning("Failed to expire old patrol suggestions: %s", e)


def _get_pending_suggestions_info(chat_id: str) -> str:
    """Return summary string about pending suggestions for status display."""
    try:
        conn = _get_patrol_db()
        row = conn.execute(
            "SELECT suggestions_json, created_at FROM patrol_pending WHERE chat_id=?", (chat_id,)
        ).fetchone()
        conn.close()
        if row:
            suggestions = json.loads(row[0])
            count = len(suggestions)
            created = row[1]
            time_str = created[11:16] if len(created) >= 16 else created[:5]
            return f"\n\n📬 有 {count} 条 patrol 建议等待你的确认（最新发送于 {time_str}）"
        return ""
    except Exception as e:
        log.debug("Failed to get pending suggestions info: %s", e)
        return ""


def send_patrol_card(repo: str, repo_full: str, suggestions: list[dict]):
    """Send patrol suggestions as plain text with numbered choices (no expensive cards).
    User can reply '1', '2', '3' or describe what they want to execute.
    """
    chat_id = os.environ.get("FEISHU_CHAT_ID", "")
    if not chat_id:
        log.warning("FEISHU_CHAT_ID not set — cannot send patrol suggestions")
        return

    if not suggestions:
        return

    repo_short = repo_full.split("/")[-1]
    top = suggestions[:3]

    # Store for later retrieval when user replies — persisted to SQLite
    _save_patrol_suggestions(chat_id, [
        {"repo": repo_full, "title": s.get("title",""), "body": s.get("body","")}
        for s in top
    ])

    # Build plain text message — no card, no callback needed
    lines = [f"💡 **Patrol 建议 — {repo_short}**\n"]
    for i, s in enumerate(top, 1):
        title = s.get("title", "")
        body = s.get("body", "")[:120]
        priority = s.get("priority", 60)
        urgency = "🔴" if priority <= 30 else "🟡" if priority <= 60 else "🟢"
        lines.append(f"**{i}.** {urgency} {title}")
        if body:
            lines.append(f"   {body}")
        lines.append("")

    lines.append("回复 **1** / **2** / **3** 立即实现，或回复 **跳过** 忽略所有建议。")

    text = "\n".join(lines)
    send_text_to_group(text, chat_id)
    log.info("Sent patrol suggestions as text: %d suggestions for %s", len(top), repo_short)


def _handle_patrol_reply(raw_text: str, chat_id: str, message_id: str):
    """Handle numbered replies to patrol suggestions. Returns True if handled."""
    lower = raw_text.strip().lower()

    # Skip all — only handle if there are pending suggestions
    if lower in ("跳过", "skip", "no", "不", "不用", "算了"):
        suggestions = _load_patrol_suggestions(chat_id)
        if suggestions:
            _delete_patrol_suggestions(chat_id)
            reply_message(message_id, "⏭ 已忽略所有 Patrol 建议。")
            return True
        return False  # not a patrol reply if no suggestions pending

    # Number selection: 1, 2, 3 or "1和2" or "1,2"
    import re as _re
    numbers = [int(n) for n in _re.findall(r'\b([123])\b', raw_text)]
    if not numbers:
        return False  # not a patrol reply, let normal AI handle it

    suggestions = _load_patrol_suggestions(chat_id)
    if not suggestions:
        # No pending suggestions — friendly reply instead of confusing AI
        reply_message(message_id, "📭 暂无待处理的 patrol 建议。下次 patrol 运行后我会发给你最新的建议。")
        return True

    results = []
    for n in set(numbers):
        if 1 <= n <= len(suggestions):
            s = suggestions[n - 1]
            ok, url = create_issue(s["repo"], s["title"], s["body"])
            repo_short = s["repo"].split("/")[-1]
            if ok:
                results.append(f"✅ {repo_short}: {s['title'][:50]}\n   {url}")
            else:
                results.append(f"❌ {repo_short}: 创建失败 — {url[:100]}")

    _delete_patrol_suggestions(chat_id)
    if results:
        reply_message(message_id, "🚀 **已加入开发队列：**\n\n" + "\n\n".join(results))
    return True


if __name__ == "__main__":
    _expire_old_patrol_suggestions()
    log.info("Feishu bot server on :%d (card JSON 2.0)", PORT)
    with http.server.HTTPServer(("0.0.0.0", PORT), Handler) as httpd:
        httpd.serve_forever()


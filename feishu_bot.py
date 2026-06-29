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


def call_ai_for_command(user_text: str) -> dict:
    """
    Use glm-4.7 to parse a natural language command.
    Returns: {"intent": str, "repo": str, "title": str, "body": str, "raw": str}
    intents: create_issue | query_status | query_queue | unknown
    """
    if not ANTHROPIC_AUTH_TOKEN:
        return {"intent": "unknown", "raw": user_text}

    known_repos = "\n".join(f"  {k} → {v}" for k, v in REPO_ALIASES.items())
    prompt = f"""You are a command parser for an autonomous GitHub development bot.
The user sent a message to the bot. Parse it into structured JSON.

Known repo aliases:
{known_repos}

User message: {user_text}

Return ONLY JSON:
{{
  "intent": "create_issue" | "query_status" | "query_queue" | "unknown",
  "repo": "<full repo name or empty>",
  "title": "<issue title if create_issue>",
  "body": "<issue body/description if create_issue, or empty>",
  "response": "<friendly Chinese response if intent is unknown or query>"
}}

Rules:
- create_issue: user wants to create a task/issue/fix/feature
- query_status: user asks about current running job or recent activity
- query_queue: user asks about pending tasks in the queue
- If no repo is mentioned, use "WasmAgent/wasmagent" as default
- Title should be concise, English, with conventional prefix (fix:/feat:/docs:)
- Body should be the acceptance criteria in English
"""

    try:
        payload = json.dumps({
            "model": "glm-4.7",
            "max_tokens": 512,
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
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read())
        text = data["content"][0]["text"].strip()
        # Strip markdown fences
        text = re.sub(r"```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```\s*$", "", text).strip()
        return json.loads(text)
    except Exception as e:
        log.warning("AI command parse failed: %s", e)
        return {"intent": "unknown", "raw": user_text}


def get_queue_summary() -> str:
    """Query DB for current queue status."""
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

        next_jobs = conn.execute("""
            SELECT '#'||issue_number||' '||substr(title,1,35) as info
            FROM jobs
            WHERE state IN ('pending','fixing','remote_ci_failed','review_failed')
            ORDER BY priority ASC, created_at ASC LIMIT 3
        """).fetchall()

        conn.close()

        lines = ["📊 **队列状态**"]
        if running:
            lines.append(f"▶️ 正在执行：{running['repo']}#{running['issue_number']} — {running['title']}")
        else:
            lines.append("▶️ 当前空闲")

        lines.append(f"⏳ 待执行：{pending} 个")
        if rate_limited:
            lines.append(f"⏸ 限流暂停：{rate_limited} 个")
        lines.append(f"✅ 今日合并：{merged_today} 个 / 累计 {total_merged} 个")

        if next_jobs:
            lines.append("\n**接下来执行：**")
            for j in next_jobs:
                lines.append(f"  • {j['info']}")

        return "\n".join(lines)
    except Exception as e:
        return f"无法获取状态：{e}"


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
        reply_message(message_id, "👋 你好！请告诉我你需要什么：\n• 创建任务：「ati fix: xxx」\n• 查看队列：「队列状态」\n• 查看进度：「当前任务」")
        return

    log.info("Processing message from %s: %r", sender, raw_text[:80])

    # Fast path for common queries
    lower = raw_text.lower()
    if any(w in lower for w in ("状态", "队列", "任务", "status", "queue", "进度", "当前")):
        reply_message(message_id, get_queue_summary())
        return

    # Parse command with AI
    parsed = call_ai_for_command(raw_text)
    intent = parsed.get("intent", "unknown")

    if intent == "create_issue":
        repo = parsed.get("repo", "WasmAgent/wasmagent")
        title = parsed.get("title", "").strip()
        body = parsed.get("body", raw_text).strip()

        if not title:
            reply_message(message_id, "❓ 请提供任务标题，例如：\n「ati fix: 登录按钮无响应」")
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
        reply_message(message_id, get_queue_summary())

    else:
        response = parsed.get("response", "")
        if response:
            reply_message(message_id, response)
        else:
            reply_message(message_id,
                "🤖 我可以帮你：\n"
                "• **创建任务**：「ati fix: 问题描述」「was feat: 新功能」\n"
                "• **查看队列**：「队列状态」「当前任务」\n\n"
                "仓库简称：ati=agent-trust-infra, was=wasmagent, js=wasmagent-js, bs=bscode"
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


def send_patrol_card(repo: str, repo_full: str, suggestions: list[dict]):
    """Send patrol suggestion cards via Bot API (supports card interaction callbacks)."""
    chat_id = os.environ.get("FEISHU_CHAT_ID", "")
    if not chat_id:
        log.warning("FEISHU_CHAT_ID not set — cannot send interactive patrol cards")
        return

    token = get_tenant_token()
    if not token:
        log.warning("No tenant token — skipping patrol cards")
        return

    for s in suggestions[:3]:
        title = s.get("title", "")
        body_text = s.get("body", "")
        priority = s.get("priority", 60)

        card = build_patrol_card_v2(repo, title, body_text, priority, repo_full=repo_full)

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
                    log.warning("Feishu Bot API error: %s", result)
                else:
                    log.info("Sent patrol card via Bot API: %s", title[:60])
        except Exception as e:
            log.warning("Failed to send patrol card via Bot API: %s", e)


if __name__ == "__main__":
    log.info("Feishu bot server on :%d (card JSON 2.0)", PORT)
    with http.server.HTTPServer(("0.0.0.0", PORT), Handler) as httpd:
        httpd.serve_forever()

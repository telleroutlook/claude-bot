#!/usr/bin/env python3
"""
feishu_bot.py — Feishu interactive bot server.

Listens on port 8767 for:
1. Feishu event verification (GET /feishu-event)
2. Card button callbacks (POST /feishu-event)

When user clicks "立即实现" on a patrol suggestion card:
- Creates a GitHub issue with claude label
- Replies to the card confirming the action
"""

import hashlib
import hmac
import http.server
import json
import logging
import os
import subprocess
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
FEISHU_VERIFICATION_TOKEN = os.environ.get("FEISHU_VERIFICATION_TOKEN", "")
FEISHU_ENCRYPT_KEY = os.environ.get("FEISHU_ENCRYPT_KEY", "")
GH_TOKEN = os.environ.get("GH_TOKEN", "")
PORT = int(os.environ.get("FEISHU_BOT_PORT", "8767"))

# Repo alias → full repo name
REPO_ALIASES = {
    "ati": "WasmAgent/agent-trust-infra",
    "agent-trust-infra": "WasmAgent/agent-trust-infra",
    "was": "WasmAgent/wasmagent",
    "wasmagent": "WasmAgent/wasmagent",
    "gh": "WasmAgent/.github",
    ".github": "WasmAgent/.github",
    "js": "WasmAgent/wasmagent-js",
    "wasmagent-js": "WasmAgent/wasmagent-js",
    "bs": "WasmAgent/bscode",
    "bscode": "WasmAgent/bscode",
    "tp": "WasmAgent/trace-pipeline",
    "trace-pipeline": "WasmAgent/trace-pipeline",
    "sandbox": "telleroutlook/claude-bot-sandbox",
}

_tenant_token: str = ""
_token_expires: float = 0.0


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


def feishu_api(path: str, payload: dict) -> dict:
    """Call Feishu open API."""
    token = get_tenant_token()
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        f"https://open.feishu.cn/open-apis/{path}",
        data=data,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())
    except Exception as e:
        log.error("Feishu API %s failed: %s", path, e)
        return {}


def update_card(token: str, title: str, content: str, color: str = "blue"):
    """Update an interactive card via action token."""
    feishu_api("interactive/v1/card/update", {
        "token": token,
        "card": build_card(title, content, color, buttons=[]),
    })


def build_card(title: str, content: str, color: str = "blue",
               buttons: list | None = None, action_meta: dict | None = None) -> dict:
    """Build a Feishu interactive card JSON."""
    elements = [
        {
            "tag": "div",
            "text": {"tag": "lark_md", "content": content},
        }
    ]
    if buttons:
        actions = []
        for btn in buttons:
            action = {
                "tag": "button",
                "text": {"tag": "plain_text", "content": btn["label"]},
                "type": btn.get("type", "primary"),
                "value": btn.get("value", {}),
            }
            actions.append(action)
        elements.append({"tag": "action", "actions": actions})

    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": color,
        },
        "elements": elements,
    }


def gh(args: list[str]) -> tuple[bool, str]:
    """Run gh CLI. Returns (success, output)."""
    env = os.environ.copy()
    if GH_TOKEN:
        env["GH_TOKEN"] = GH_TOKEN
    try:
        result = subprocess.run(
            ["gh"] + args,
            capture_output=True, text=True, timeout=30, env=env,
        )
        return result.returncode == 0, (result.stdout + result.stderr).strip()
    except Exception as e:
        return False, str(e)


def create_issue_and_queue(repo: str, title: str, body: str) -> tuple[bool, str]:
    """Create a GitHub issue with claude label and return (success, url)."""
    ok, out = gh([
        "issue", "create",
        "--repo", repo,
        "--title", title,
        "--label", "claude",
        "--body", body,
    ])
    if ok:
        # Extract URL from output
        for line in out.splitlines():
            if "github.com" in line:
                return True, line.strip()
        return True, out
    return False, out


def handle_card_action(action_value: dict, action_token: str):
    """Handle button click from an interactive card."""
    action = action_value.get("action", "")

    if action == "implement":
        repo_full = action_value.get("repo", "")
        title = action_value.get("title", "")
        body = action_value.get("body", "")

        if not repo_full or not title:
            update_card(action_token, "❌ 操作失败", "缺少必要参数", "red")
            return

        log.info("Creating issue: %s — %s", repo_full, title)
        ok, url = create_issue_and_queue(repo_full, title, body)
        if ok:
            update_card(
                action_token,
                "✅ 已加入开发队列",
                f"**{repo_full}**\n{title}\n\n[查看 Issue]({url})",
                "green",
            )
            log.info("Issue created: %s", url)
        else:
            update_card(
                action_token,
                "❌ 创建 Issue 失败",
                f"```\n{url[:300]}\n```",
                "red",
            )

    elif action == "dismiss":
        update_card(action_token, "⏭ 已跳过", "本条建议已忽略", "grey")

    else:
        log.warning("Unknown action: %s", action)


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # suppress access logs

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Claude Bot Feishu Service OK")

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)

        try:
            data = json.loads(body)
        except Exception:
            self.send_response(400)
            self.end_headers()
            return

        # Feishu URL verification challenge
        if data.get("type") == "url_verification":
            challenge = data.get("challenge", "")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"challenge": challenge}).encode())
            return

        # Card action callback
        if "action" in data and "token" in data:
            action_value = data.get("action", {}).get("value", {})
            action_token = data.get("token", "")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"code":0}')
            # Handle asynchronously (don't block response)
            try:
                handle_card_action(action_value, action_token)
            except Exception as e:
                log.exception("Card action handler error: %s", e)
            return

        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"code":0}')


def send_patrol_card(repo: str, repo_full: str, suggestions: list[dict]):
    """
    Called by patrol.py to send a card with implement/dismiss buttons.
    Each suggestion: {"title": str, "body": str, "priority": int}
    """
    if not FEISHU_WEBHOOK_URL:
        return

    FEISHU_WEBHOOK_URL_val = os.environ.get("FEISHU_WEBHOOK_URL", "")
    if not FEISHU_WEBHOOK_URL_val:
        return

    from notify import _feishu_sign, FEISHU_SIGN_KEY

    for s in suggestions[:3]:
        title = s.get("title", "")
        body = s.get("body", "")
        priority = s.get("priority", 60)

        color_map = {"critical": "red", "high": "orange", "medium": "blue", "low": "grey"}
        color = "blue"
        if priority <= 15:
            color = "red"
        elif priority <= 30:
            color = "orange"

        card = build_card(
            title=f"💡 Patrol 建议 — {repo}",
            content=f"**{title}**\n\n{body[:400]}",
            color=color,
            buttons=[
                {
                    "label": "🚀 立即实现",
                    "type": "primary",
                    "value": {
                        "action": "implement",
                        "repo": repo_full,
                        "title": title,
                        "body": body,
                    },
                },
                {
                    "label": "⏭ 跳过",
                    "type": "default",
                    "value": {"action": "dismiss"},
                },
            ],
        )

        ts = int(time.time())
        payload: dict = {"msg_type": "interactive", "card": card}
        if FEISHU_SIGN_KEY:
            payload["timestamp"] = str(ts)
            payload["sign"] = _feishu_sign(ts, FEISHU_SIGN_KEY)

        try:
            data = json.dumps(payload).encode()
            req = urllib.request.Request(
                FEISHU_WEBHOOK_URL_val, data=data,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10):
                pass
            log.info("Sent patrol card: %s", title[:60])
        except Exception as e:
            log.warning("Failed to send patrol card: %s", e)


if __name__ == "__main__":
    if not FEISHU_APP_ID:
        log.warning("FEISHU_APP_ID not set — card interactions will not work")
    log.info("Feishu bot server on :%d", PORT)
    with http.server.HTTPServer(("0.0.0.0", PORT), Handler) as httpd:
        httpd.serve_forever()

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
GH_TOKEN = os.environ.get("GH_TOKEN", "")
PORT = int(os.environ.get("FEISHU_BOT_PORT", "8767"))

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


def gh(args: list[str]) -> tuple[bool, str]:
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
    ok, out = gh(["issue", "create", "--repo", repo,
                  "--title", title, "--label", "claude", "--body", body])
    if ok:
        for line in out.splitlines():
            if "github.com" in line:
                return True, line.strip()
        return True, out
    return False, out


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

        try:
            data = json.loads(body)
        except Exception:
            self.send_response(400)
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

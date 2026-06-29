#!/usr/bin/env python3
"""
Optional notification integration. Supports Feishu (Lark), Telegram, and generic webhook.

Set environment variables to enable:

  Feishu (recommended):
    FEISHU_WEBHOOK_URL  — Bot webhook URL from Feishu group bot settings
                          e.g. https://open.feishu.cn/open-apis/bot/v2/hook/<token>
    FEISHU_SIGN_KEY     — (optional) signature verification key

  Telegram:
    TELEGRAM_BOT_TOKEN  — bot token from @BotFather
    TELEGRAM_CHAT_ID    — chat or channel ID

  Generic webhook (Slack/Discord/custom):
    NOTIFY_WEBHOOK_URL  — generic HTTP POST endpoint
"""
import hashlib
import hmac
import json
import logging
import os
import time
import urllib.request

log = logging.getLogger("notify")

FEISHU_WEBHOOK_URL = os.environ.get("FEISHU_WEBHOOK_URL", "")
FEISHU_SIGN_KEY = os.environ.get("FEISHU_SIGN_KEY", "")

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

NOTIFY_WEBHOOK_URL = os.environ.get("NOTIFY_WEBHOOK_URL", "")


# ---------------------------------------------------------------------------
# Feishu
# ---------------------------------------------------------------------------

def _feishu_sign(timestamp: int, key: str) -> str:
    """Generate Feishu webhook signature."""
    string_to_sign = f"{timestamp}\n{key}"
    hmac_code = hmac.new(
        string_to_sign.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).digest()
    import base64
    return base64.b64encode(hmac_code).decode("utf-8")


def _send_feishu_card(title: str, content: str, color: str = "blue"):
    """Send a Feishu interactive card message."""
    if not FEISHU_WEBHOOK_URL:
        return
    try:
        ts = int(time.time())
        payload: dict = {
            "msg_type": "interactive",
            "card": {
                "config": {"wide_screen_mode": True},
                "header": {
                    "title": {"tag": "plain_text", "content": title},
                    "template": color,  # blue/green/red/orange/grey/purple
                },
                "elements": [
                    {
                        "tag": "div",
                        "text": {"tag": "lark_md", "content": content},
                    }
                ],
            },
        }
        if FEISHU_SIGN_KEY:
            payload["timestamp"] = str(ts)
            payload["sign"] = _feishu_sign(ts, FEISHU_SIGN_KEY)

        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            FEISHU_WEBHOOK_URL,
            data=data,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read())
            if body.get("StatusCode", 0) != 0 and body.get("code", 0) != 0:
                log.debug("Feishu returned error: %s", body)
    except Exception as e:
        log.debug("Feishu notification failed: %s", e)


def _send_feishu_text(text: str):
    """Send a plain text Feishu message (fallback)."""
    if not FEISHU_WEBHOOK_URL:
        return
    try:
        payload = {"msg_type": "text", "content": {"text": text}}
        if FEISHU_SIGN_KEY:
            ts = int(time.time())
            payload["timestamp"] = str(ts)
            payload["sign"] = _feishu_sign(ts, FEISHU_SIGN_KEY)
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            FEISHU_WEBHOOK_URL, data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10):
            pass
    except Exception as e:
        log.debug("Feishu text notification failed: %s", e)


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

def _send_telegram(text: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        payload = json.dumps({
            "chat_id": TELEGRAM_CHAT_ID,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }).encode()
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10):
            pass
    except Exception as e:
        log.debug("Telegram notification failed: %s", e)


# ---------------------------------------------------------------------------
# Generic webhook
# ---------------------------------------------------------------------------

def _send_webhook(text: str):
    if not NOTIFY_WEBHOOK_URL:
        return
    try:
        payload = json.dumps({"text": text}).encode()
        req = urllib.request.Request(
            NOTIFY_WEBHOOK_URL, data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10):
            pass
    except Exception as e:
        log.debug("Webhook notification failed: %s", e)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _any_configured() -> bool:
    return bool(FEISHU_WEBHOOK_URL or TELEGRAM_BOT_TOKEN or NOTIFY_WEBHOOK_URL)


def notify(text: str, feishu_title: str = "Claude Bot", feishu_color: str = "blue"):
    """Send notification to all configured channels."""
    if not _any_configured():
        return
    if FEISHU_WEBHOOK_URL:
        _send_feishu_card(feishu_title, text, feishu_color)
    if TELEGRAM_BOT_TOKEN:
        _send_telegram(text)
    if NOTIFY_WEBHOOK_URL:
        _send_webhook(text)


def notify_merged(repo: str, issue_number: int, title: str, pr_number: str, tokens: int,
                  merged_today: int = 0, total_merged: int = 0):
    repo_short = repo.split("/")[-1]  # "agent-trust-infra" not "WasmAgent/agent-trust-infra"
    progress = f" (今日第 {merged_today} 个 / 累计 {total_merged} 个)" if merged_today else ""
    pr_link = f"\n[查看 PR #{pr_number}](https://github.com/{repo}/pull/{pr_number})" if pr_number and str(pr_number) != "0" else ""
    notify(
        f"**{repo_short}#{issue_number}**: {title}\nPR #{pr_number} ✅ | {tokens:,} tokens{progress}{pr_link}",
        feishu_title=f"✅ {repo_short}#{issue_number} Merged",
        feishu_color="green",
    )


def notify_failed(repo: str, issue_number: int, title: str, stage: str, reason: str):
    notify(
        f"**{repo}#{issue_number}**: {title}\nStage: `{stage}`\n{reason[:300]}",
        feishu_title="❌ Job Failed",
        feishu_color="red",
    )


def notify_circuit_breaker(repo: str, hours: int):
    notify(
        f"**{repo}** paused for {hours}h — too many consecutive failures",
        feishu_title="⚠️ Circuit Breaker Open",
        feishu_color="orange",
    )


def notify_rate_limited(provider: str, resume_at: str):
    notify(
        f"Provider **{provider}** rate-limited, resumes at `{resume_at}`",
        feishu_title="⏸ Rate Limited",
        feishu_color="grey",
    )


def notify_deadlock(blocked_count: int, repo: str, details: str = ""):
    notify(
        f"**{repo}**: {blocked_count} 个任务全部被依赖阻塞\n{details}\n\n已自动清除循环依赖，正在重新分析执行顺序。",
        feishu_title="⚠️ 队列死锁自动修复",
        feishu_color="orange",
    )


def notify_crash_loop_abort(job_id: int, repo: str, issue_number: int,
                            title: str, crash_count: int, traceback_text: str):
    """Send alert when a job is aborted due to a crash loop."""
    tb_preview = traceback_text[:500] if traceback_text else "(no traceback)"
    notify(
        f"🚨 **Crash loop aborted** — job {job_id} ({repo}#{issue_number})\n"
        f"Title: {title}\n"
        f"Crashes: {crash_count} within 60 seconds\n\n"
        f"**Traceback:**\n```\n{tb_preview}\n```",
        feishu_title=f"🚨 Crash Loop Abort: {repo}#{issue_number}",
        feishu_color="red",
    )

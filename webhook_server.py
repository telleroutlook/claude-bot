#!/usr/bin/env python3
"""
GitHub webhook receiver — triggers immediate scheduler poll on issue events.
Listens on port 8766. Set GitHub webhook to: http://<vps>:8766/webhook
Secret: set WEBHOOK_SECRET env var.
"""
import hashlib
import hmac
import http.server
import json
import logging
import os
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s [webhook] %(message)s")
log = logging.getLogger("webhook")

WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")
PORT = int(os.environ.get("WEBHOOK_PORT", "8766"))
GH_TOKEN = os.environ.get("GH_TOKEN", "")


def verify_signature(payload: bytes, sig_header: str) -> bool:
    if not WEBHOOK_SECRET:
        return True  # No secret configured — accept all (not recommended for production)
    expected = "sha256=" + hmac.new(
        WEBHOOK_SECRET.encode(), payload, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, sig_header or "")


def trigger_scheduler():
    """Signal the scheduler to poll immediately by touching a trigger file."""
    trigger = Path("/srv/claude-bot/scheduler-trigger")
    trigger.touch()
    log.info("Scheduler trigger file written")


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def do_POST(self):
        if self.path != "/webhook":
            self.send_response(404)
            self.end_headers()
            return

        length = int(self.headers.get("Content-Length", 0))
        payload = self.rfile.read(length)
        sig = self.headers.get("X-Hub-Signature-256", "")

        if not verify_signature(payload, sig):
            self.send_response(401)
            self.end_headers()
            return

        event = self.headers.get("X-GitHub-Event", "")
        try:
            data = json.loads(payload)
        except Exception:
            self.send_response(400)
            self.end_headers()
            return

        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

        # Trigger immediate poll on issue labeled events
        action = data.get("action", "")
        if event == "issues" and action in ("labeled", "opened", "reopened"):
            labels = [l.get("name", "") for l in data.get("issue", {}).get("labels", [])]
            if "claude" in labels or (action == "labeled" and data.get("label", {}).get("name") == "claude"):
                log.info("Issue event %s — triggering immediate poll", action)
                trigger_scheduler()
        elif event == "pull_request" and action in ("closed",) and data.get("pull_request", {}).get("merged"):
            log.info("PR merged — triggering immediate poll")
            trigger_scheduler()


if __name__ == "__main__":
    with http.server.HTTPServer(("0.0.0.0", PORT), Handler) as httpd:
        log.info("Webhook server on :%d", PORT)
        httpd.serve_forever()

#!/usr/bin/env python3
"""Minimal HTTP server serving /srv/claude-bot/status.json on port 8765."""
import glob
import http.server
import json
import os
import re
import sqlite3
from pathlib import Path

STATUS_FILE = os.environ.get("STATUS_FILE", "/srv/claude-bot/status.json")
DB_PATH = os.environ.get("DB_PATH", "/srv/claude-bot/db.sqlite3")
LOG_DIR = os.environ.get("LOG_DIR", "/srv/claude-bot/logs/jobs")
PORT = int(os.environ.get("STATUS_PORT", "8765"))


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # suppress access logs

    def do_GET(self):
        if self.path in ("/", "/status", "/status.json"):
            try:
                data = Path(STATUS_FILE).read_text(encoding="utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(data.encode())
            except FileNotFoundError:
                self.send_response(503)
                self.end_headers()
                self.wfile.write(b'{"error":"status not yet available"}')
        elif self.path == "/metrics" or self.path == "/metrics.json":
            self._serve_metrics()
        elif self.path in ("/autonomy", "/autonomy.json"):
            self._serve_autonomy()
        elif self.path.startswith("/jobs/issue/"):
            m = re.search(r'/jobs/issue/(\d+)/log', self.path)
            if m:
                issue_num = int(m.group(1))
                self._serve_issue_log(issue_num)
            else:
                self.send_response(404)
                self.end_headers()
        elif self.path.startswith("/jobs/") and self.path.endswith("/log"):
            m = re.search(r'/jobs/(\d+)/log', self.path)
            if m:
                job_id = int(m.group(1))
                self._serve_job_log(job_id)
            else:
                self.send_response(404)
                self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()

    def _serve_metrics(self):
        import os, json
        metrics_file = os.environ.get("METRICS_FILE", "/srv/claude-bot/metrics.jsonl")
        try:
            if not os.path.exists(metrics_file):
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error": "no metrics yet"}')
                return
            with open(metrics_file, encoding="utf-8") as f:
                lines = [l.strip() for l in f if l.strip()]
            # Return last 7 entries
            last_7 = lines[-7:]
            data = [json.loads(l) for l in last_7]
            body = json.dumps({"metrics": data, "days": len(data)}, indent=2).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
        except Exception as e:
            self.send_response(500)
            self.end_headers()
            self.wfile.write(str(e).encode())

    def _serve_autonomy(self):
        """Serve the autonomy score dashboard (issue #98).

        Reads the ``autonomy`` section written into STATUS_FILE by
        db.write_status(). This is the dashboard view of the system's true
        metric (docs/philosophy.md): how rarely a human must intervene.
        """
        try:
            data = Path(STATUS_FILE).read_text(encoding="utf-8")
            status = json.loads(data)
            autonomy = status.get("autonomy")
            if autonomy is None:
                body = json.dumps(
                    {"error": "autonomy score not yet available"}, indent=2
                ).encode()
                code = 503
            else:
                body = json.dumps(autonomy, indent=2).encode()
                code = 200
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
        except FileNotFoundError:
            self.send_response(503)
            self.end_headers()
            self.wfile.write(b'{"error":"status not yet available"}')

    def _serve_job_log(self, job_id: int):
        """Serve last 200 lines of job log."""
        try:
            conn = sqlite3.connect(DB_PATH, timeout=5)
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT last_ci_log_path, issue_number, repo FROM jobs WHERE id=?",
                (job_id,)
            ).fetchone()
            conn.close()

            log_path = None
            if row and row["last_ci_log_path"] and os.path.exists(row["last_ci_log_path"]):
                log_path = row["last_ci_log_path"]
            else:
                pattern = f"{LOG_DIR}/*_job{job_id}_*.log"
                files = sorted(glob.glob(pattern))
                if files:
                    log_path = files[-1]

            if not log_path:
                self.send_response(404)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"No log found for this job")
                return

            with open(log_path, encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            last_200 = "".join(lines[-200:])

            if not last_200:
                last_200 = "(log file is empty)"

            data = last_200.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(data)
            self.wfile.flush()
        except Exception as e:
            self.send_response(500)
            self.end_headers()
            self.wfile.write(str(e).encode())

    def _serve_issue_log(self, issue_number: int):
        """Find most recent job for issue and serve its log."""
        try:
            conn = sqlite3.connect(DB_PATH, timeout=5)
            row = conn.execute(
                "SELECT id FROM jobs WHERE issue_number=? ORDER BY id DESC LIMIT 1",
                (issue_number,)
            ).fetchone()
            conn.close()
            if not row:
                self.send_response(404)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"No job found for this issue")
                return
            self._serve_job_log(row[0])
        except Exception as e:
            self.send_response(500)
            self.end_headers()
            self.wfile.write(str(e).encode())


if __name__ == "__main__":
    with http.server.HTTPServer(("0.0.0.0", PORT), Handler) as httpd:
        print(f"Status server listening on :{PORT}")
        httpd.serve_forever()

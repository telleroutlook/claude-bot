#!/usr/bin/env python3
"""Minimal HTTP server serving /srv/claude-bot/status.json on port 8765."""
import http.server
import json
import os
from pathlib import Path

STATUS_FILE = os.environ.get("STATUS_FILE", "/srv/claude-bot/status.json")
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
        else:
            self.send_response(404)
            self.end_headers()


if __name__ == "__main__":
    with http.server.HTTPServer(("0.0.0.0", PORT), Handler) as httpd:
        print(f"Status server listening on :{PORT}")
        httpd.serve_forever()

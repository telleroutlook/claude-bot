#!/usr/bin/env python3
"""
Tests for issue #98: autonomy score dashboard.

Per docs/philosophy.md the system's true metric is *how rarely a human must
intervene*. The autonomy score quantifies that as:

    score = merged / (merged + gave_up_after_retries + discuss_only_mode)

Acceptance criteria covered:
1. db.compute_autonomy() returns the 0-100 score plus its components.
2. score is None when there are no resolved outcomes yet.
3. score == 100 when every outcome was merged with no human.
4. max_retry_exceeded (gave up) counts as a human intervention.
5. discuss_only_mode counts as a human intervention.
6. permanently_excluded / repo_not_registered (the bot's own judgment calls)
   are excluded from the denominator.
7. status.json includes an ``autonomy`` section.
8. The status server serves the dashboard at /autonomy (and /autonomy.json).
9. A today variant (score_today) is reported.
"""
import json
import os
import socket
import sqlite3
import tempfile
import threading
import unittest
import urllib.request
from http.server import HTTPServer

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from db import SCHEMA


def _insert_job(conn, repo, issue_number, title, state="pending",
                stage="queued", finished_at_clause=None,
                updated_at_clause=None):
    """Insert a job row with optional finished/updated timestamp clauses."""
    finished_at = finished_at_clause or "datetime('now')"
    updated_at = updated_at_clause or "datetime('now')"
    conn.execute(
        f"INSERT INTO jobs (repo, issue_number, title, state, stage, "
        f"finished_at, updated_at) VALUES (?, ?, ?, ?, ?, {finished_at}, {updated_at})",
        (repo, issue_number, title, state, stage),
    )
    conn.commit()


class TestComputeAutonomy(unittest.TestCase):
    """Unit tests for db.compute_autonomy()."""

    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    def tearDown(self):
        self.conn.close()

    def test_score_none_when_no_outcomes(self):
        """Acceptance #2: no merged/gave-up/discuss jobs -> score is None."""
        from db import compute_autonomy
        result = compute_autonomy(self.conn)
        self.assertIsNone(result["score"])
        self.assertEqual(result["autonomous_successes"], 0)
        self.assertEqual(result["human_interventions"], 0)

    def test_score_100_when_all_merged(self):
        """Acceptance #3: every outcome merged -> score 100."""
        from db import compute_autonomy
        _insert_job(self.conn, "test/repo", 1, "a", state="merged")
        _insert_job(self.conn, "test/repo", 2, "b", state="merged")
        result = compute_autonomy(self.conn)
        self.assertEqual(result["score"], 100.0)
        self.assertEqual(result["autonomous_successes"], 2)
        self.assertEqual(result["human_interventions"], 0)

    def test_gave_up_counts_as_intervention(self):
        """Acceptance #4: max_retry_exceeded is a human intervention."""
        from db import compute_autonomy
        _insert_job(self.conn, "test/repo", 1, "ok", state="merged")
        _insert_job(self.conn, "test/repo", 2, "boom",
                    state="max_retry_exceeded", stage="ci_fix_failed")
        result = compute_autonomy(self.conn)
        # 1 merged of 2 outcomes = 50.0
        self.assertEqual(result["score"], 50.0)
        self.assertEqual(result["human_interventions"], 1)
        self.assertEqual(result["intervention_breakdown"]["gave_up_after_retries"], 1)

    def test_discuss_only_mode_counts_as_intervention(self):
        """Acceptance #5: discuss_only_mode needs a human discussion."""
        from db import compute_autonomy
        _insert_job(self.conn, "test/repo", 1, "ok", state="merged")
        _insert_job(self.conn, "test/repo", 2, "talk",
                    state="blocked", stage="discuss_only_mode")
        _insert_job(self.conn, "test/repo", 3, "talk2",
                    state="blocked", stage="discuss_only_mode")
        result = compute_autonomy(self.conn)
        # 1 merged of 3 outcomes = 33.3
        self.assertEqual(result["score"], 33.3)
        self.assertEqual(result["intervention_breakdown"]["discuss_only_mode"], 2)

    def test_bot_judgement_calls_excluded(self):
        """Acceptance #6: permanently_excluded / repo_not_registered are the
        bot's own autonomous decisions and must NOT count as interventions."""
        from db import compute_autonomy
        _insert_job(self.conn, "test/repo", 1, "ok", state="merged")
        _insert_job(self.conn, "test/repo", 2, "excl",
                    state="max_retry_exceeded", stage="permanently_excluded")
        _insert_job(self.conn, "test/repo", 3, "noreg",
                    state="blocked", stage="repo_not_registered")
        result = compute_autonomy(self.conn)
        # Only the 1 merged counts as an outcome -> score 100
        self.assertEqual(result["score"], 100.0)
        self.assertEqual(result["human_interventions"], 0)

    def test_today_variant(self):
        """Acceptance #9: score_today reflects only today's outcomes."""
        from db import compute_autonomy
        # Yesterday: 1 merged (should not affect today)
        _insert_job(self.conn, "test/repo", 1, "y-ok", state="merged",
                    finished_at_clause="datetime('now','-1 day')",
                    updated_at_clause="datetime('now','-1 day')")
        # Today: 1 merged + 1 gave up
        _insert_job(self.conn, "test/repo", 2, "t-ok", state="merged")
        _insert_job(self.conn, "test/repo", 3, "t-boom",
                    state="max_retry_exceeded", stage="ci_fix_failed")
        result = compute_autonomy(self.conn)
        # all-time: 2 merged / 3 outcomes = 66.7
        self.assertEqual(result["score"], 66.7)
        # today: 1 merged / 2 outcomes = 50.0
        self.assertEqual(result["score_today"], 50.0)


class TestWriteStatusAutonomy(unittest.TestCase):
    """Acceptance #7: status.json includes the autonomy section."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "test.db")
        self.status_file = os.path.join(self.tmpdir, "status.json")
        self._orig_status_file = os.environ.get("STATUS_FILE")
        os.environ["STATUS_FILE"] = self.status_file
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    def tearDown(self):
        self.conn.close()
        if self._orig_status_file is not None:
            os.environ["STATUS_FILE"] = self._orig_status_file
        else:
            os.environ.pop("STATUS_FILE", None)

    def test_status_json_includes_autonomy(self):
        _insert_job(self.conn, "test/repo", 1, "ok", state="merged")
        import db as db_mod
        import importlib
        importlib.reload(db_mod)  # pick up STATUS_FILE env
        db_mod.write_status(self.conn)
        with open(self.status_file, encoding="utf-8") as f:
            status = json.load(f)
        self.assertIn("autonomy", status)
        self.assertEqual(status["autonomy"]["score"], 100.0)
        self.assertEqual(status["autonomy"]["autonomous_successes"], 1)


class TestAutonomyEndpoint(unittest.TestCase):
    """Acceptance #8: status server serves /autonomy and /autonomy.json."""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp()
        cls.status_file = os.path.join(cls.tmpdir, "status.json")
        autonomy = {
            "score": 75.0,
            "score_today": 80.0,
            "autonomous_successes": 3,
            "human_interventions": 1,
            "human_interventions_today": 0,
            "intervention_breakdown": {
                "gave_up_after_retries": 1,
                "discuss_only_mode": 0,
            },
            "self_fixes_resolved": 0,
            "definition": "merged / (merged + gave_up + discuss_only_mode)",
        }
        with open(cls.status_file, "w", encoding="utf-8") as f:
            json.dump({"autonomy": autonomy}, f)

        # Import with STATUS_FILE pointing at our temp file.
        cls._orig_status_file = os.environ.get("STATUS_FILE")
        os.environ["STATUS_FILE"] = cls.status_file
        import importlib
        import status_server
        importlib.reload(status_server)
        cls.status_server = status_server

        cls.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        cls.sock.bind(("127.0.0.1", 0))
        cls.port = cls.sock.getsockname()[1]
        cls.sock.close()

        cls.httpd = HTTPServer(("127.0.0.1", cls.port), status_server.Handler)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        if cls._orig_status_file is not None:
            os.environ["STATUS_FILE"] = cls._orig_status_file
        else:
            os.environ.pop("STATUS_FILE", None)

    def _get(self, path):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}",
                                    timeout=5) as r:
            return r.status, json.loads(r.read().decode("utf-8"))

    def test_autonomy_endpoint(self):
        code, body = self._get("/autonomy")
        self.assertEqual(code, 200)
        self.assertEqual(body["score"], 75.0)
        self.assertEqual(body["autonomous_successes"], 3)
        self.assertIn("definition", body)

    def test_autonomy_json_alias(self):
        code, body = self._get("/autonomy.json")
        self.assertEqual(code, 200)
        self.assertEqual(body["score"], 75.0)


if __name__ == "__main__":
    unittest.main()

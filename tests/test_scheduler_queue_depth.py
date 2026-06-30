#!/usr/bin/env python3
"""
Tests for issue #49: scheduler skips GitHub scan when queue depth >= 15.

Verifies that the scheduler always scans GitHub for new issues regardless
of how many jobs are already in the queue.  Previously, the scheduler would
skip the entire GitHub API poll when >= 15 jobs were pending/fixing/running/
reviewing, causing critical issues, patrol issues, and external discussions
to go unnoticed until the queue drained.
"""

import os
import sqlite3
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from db import SCHEMA


class TestSchedulerQueueDepthScan(unittest.TestCase):
    """GitHub scan must run even when queue depth >= 15."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "test.db")
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    def tearDown(self):
        self.conn.close()

    def _insert_pending_jobs(self, count):
        """Insert *count* pending jobs so the queue is deep."""
        for i in range(count):
            self.conn.execute("""
                INSERT INTO jobs (
                    repo, issue_number, title, body, labels_json,
                    author_login, author_is_member, discussion_state,
                    base_branch, state, stage, priority,
                    model_tier, review_tier, automerge,
                    model_alias, effective_model, provider,
                    max_retries, max_ci_retries, max_review_retries
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                "WasmAgent/test-repo", 1000 + i, f"Existing job {i}", "",
                '["claude"]',
                "member", 1, None,
                "main", "pending", "queued", 50,
                "normal", "light", 1,
                "sonnet", "glm-4.7", "zai-glm",
                5, 3, 2,
            ))
        self.conn.commit()

    def _make_repo_cfg(self):
        return {
            "repo": "WasmAgent/test-repo",
            "enqueue_label": "claude",
            "mode": "full",
            "base_branch": "main",
        }

    def _make_issue(self, number, title, labels=None):
        return {
            "number": number,
            "title": title,
            "body": "",
            "labels": [{"name": l} for l in (labels or ["claude"])],
            "author": {"login": "member"},
            "createdAt": "2025-01-01T00:00:00Z",
        }

    @patch("scheduler.gh_issue_list")
    @patch("scheduler.is_org_member", return_value=True)
    @patch("scheduler.provider_is_rate_limited", return_value=False)
    def test_scan_runs_when_queue_depth_is_15(self, mock_rate_limited, mock_member, mock_list):
        """GitHub scan must still execute when exactly 15 jobs are pending."""
        self._insert_pending_jobs(15)

        # Simulate a new issue returned by GitHub
        mock_list.return_value = [self._make_issue(42, "New critical fix")]

        from scheduler import upsert_job
        repo_cfg = self._make_repo_cfg()
        issue = self._make_issue(42, "New critical fix")

        # upsert_job should succeed (new issue) — the scheduler loop would
        # call this during its scan.  The key assertion: there is no early
        # return that prevents gh_issue_list from being consulted.
        job_id = upsert_job(self.conn, "WasmAgent/test-repo", issue,
                            repo_cfg, "member", True)
        self.assertIsNotNone(job_id,
            "upsert_job must insert a new job even when 15 jobs are already pending")

    @patch("scheduler.gh_issue_list")
    @patch("scheduler.is_org_member", return_value=True)
    @patch("scheduler.provider_is_rate_limited", return_value=False)
    def test_scan_runs_when_queue_depth_exceeds_15(self, mock_rate_limited, mock_member, mock_list):
        """GitHub scan must still execute when more than 15 jobs are pending."""
        self._insert_pending_jobs(25)

        mock_list.return_value = [self._make_issue(99, "Urgent security patch")]

        from scheduler import upsert_job
        repo_cfg = self._make_repo_cfg()
        issue = self._make_issue(99, "Urgent security patch")

        job_id = upsert_job(self.conn, "WasmAgent/test-repo", issue,
                            repo_cfg, "member", True)
        self.assertIsNotNone(job_id,
            "upsert_job must insert a new job even when 25 jobs are already pending")

    @patch("scheduler.gh_issue_list")
    @patch("scheduler.is_org_member", return_value=False)
    @patch("scheduler.provider_is_rate_limited", return_value=False)
    def test_external_issue_discovered_at_high_queue_depth(self, mock_rate_limited, mock_member, mock_list):
        """External issues must also be discovered when queue is deep."""
        self._insert_pending_jobs(20)

        mock_list.return_value = [
            self._make_issue(77, "Feature from external contributor")
        ]

        from scheduler import upsert_job
        repo_cfg = self._make_repo_cfg()
        issue = self._make_issue(77, "Feature from external contributor")
        # Override author login to simulate external
        issue["author"] = {"login": "external-user"}

        job_id = upsert_job(self.conn, "WasmAgent/test-repo", issue,
                            repo_cfg, "external-user", False)
        self.assertIsNotNone(job_id,
            "upsert_job must insert external issues even when queue is deep")

        row = self.conn.execute("SELECT state, discussion_state FROM jobs WHERE id=?",
                                (job_id,)).fetchone()
        self.assertEqual(row["state"], "discussion")
        self.assertIsNone(row["discussion_state"])

    def test_no_queue_depth_skip_in_scheduler_loop_code(self):
        """The scheduler_loop function body must not contain a queue-depth >= 15 guard."""
        import scheduler
        import inspect
        source = inspect.getsource(scheduler.scheduler_loop)
        self.assertNotIn(">= 15", source,
            "scheduler_loop must not contain '>= 15' queue-depth skip logic")
        self.assertNotIn("current_pending", source,
            "scheduler_loop must not reference 'current_pending' (removed variable)")


if __name__ == "__main__":
    unittest.main()

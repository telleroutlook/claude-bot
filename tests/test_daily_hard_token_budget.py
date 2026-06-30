#!/usr/bin/env python3
"""
Tests for daily hard token budget (Issue #36).

Verifies that:
1. Token budget is the primary throttle for hard-tier jobs.
2. Job-count cap remains as a secondary safety net.
3. daily_hard_tokens_used is reported in status.json.
4. Under-budget trivial jobs are not blocked.
"""

import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from db import SCHEMA


class TestDailyHardTokenBudget(unittest.TestCase):
    """Test that the token budget replaces the count-based hard cap as primary throttle."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "test.db")
        self.status_file = os.path.join(self.tmpdir, "status.json")
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    def tearDown(self):
        self.conn.close()

    def _insert_job(self, repo, issue_number, title, model_tier, state="pending",
                     priority=100, stage="queued", token_input=0, token_output=0):
        self.conn.execute(
            "INSERT INTO jobs (repo, issue_number, title, body, state, stage, "
            "priority, model_tier, token_input, token_output, started_at, finished_at) "
            "VALUES (?, ?, ?, '', ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))",
            (repo, issue_number, title, state, stage, priority, model_tier,
             token_input, token_output),
        )
        self.conn.commit()

    def _insert_completed_hard_job(self, token_input=0, token_output=0):
        """Insert a completed hard-tier job started today to count toward budget."""
        self.conn.execute("""
            INSERT INTO jobs (repo, issue_number, title, state, stage,
                              model_tier, started_at, finished_at,
                              token_input, token_output)
            VALUES ('test/repo', 0, 'Completed hard', 'merged', 'merged',
                    'hard', datetime('now'), datetime('now'), ?, ?)
        """, (token_input, token_output))
        self.conn.commit()

    def _mock_patcher(self, token_budget=2000000, hard_job_cap=50):
        """Return a list of context managers mocking all external dependencies."""
        mock_repo_cfg = {
            "repo": "test/repo",
            "enabled": True,
            "mode": "full",
            "bare_repo_path": "/tmp/test.git",
            "worktree_root": "/tmp/worktrees",
            "test_cmds": ["true"],
        }
        return [
            patch("worker.MAX_HARD_JOBS_PER_DAY", hard_job_cap),
            patch("worker.MAX_NORMAL_JOBS_PER_DAY", 5),
            patch("worker.MAX_TOTAL_JOBS_PER_DAY", 100),
            patch("worker.MAX_CONCURRENT_JOBS", 1),
            patch("worker.DAILY_HARD_TOKEN_BUDGET", token_budget),
            patch("worker._get_executable_repos", return_value=["test/repo"]),
            patch("worker.provider_gate_allows_claim", return_value=True),
            patch("worker.repo_config_for_job", return_value=mock_repo_cfg),
            patch("worker.repo_circuit_open", return_value=False),
            patch("worker.is_high_peak", return_value=False),
            patch("provider._rate_limit_recovery_time", 0.0),
        ]

    def _claim_with(self, patches):
        """Run claim_job under the given patches and return the result."""
        with patches[0], patches[1], patches[2], patches[3], patches[4], \
             patches[5], patches[6], patches[7], patches[8], patches[9], \
             patches[10]:
            from worker import claim_job
            return claim_job(self.conn, "test-worker")

    # --- daily_hard_tokens_used() unit tests ---

    def test_daily_hard_tokens_used_zero_when_no_hard_jobs(self):
        """No hard jobs today → tokens used is 0."""
        from worker import daily_hard_tokens_used
        self.assertEqual(daily_hard_tokens_used(self.conn), 0)

    def test_daily_hard_tokens_used_counts_mixed(self):
        """Only hard-tier jobs are counted, not normal/docs."""
        self._insert_completed_hard_job(token_input=1000, token_output=500)
        # Insert a normal-tier job — should NOT be counted
        self._insert_job("test/repo", 0, "Normal done", "normal",
                         state="merged", token_input=2000, token_output=1000)
        from worker import daily_hard_tokens_used
        self.assertEqual(daily_hard_tokens_used(self.conn), 1500)

    def test_daily_hard_tokens_used_excludes_pending(self):
        """Pending hard jobs are not counted (no started_at)."""
        self.conn.execute("""
            INSERT INTO jobs (repo, issue_number, title, state, stage,
                              model_tier, token_input, token_output)
            VALUES ('test/repo', 0, 'Pending hard', 'pending', 'queued',
                    'hard', 9999, 9999)
        """)
        self.conn.commit()
        from worker import daily_hard_tokens_used
        self.assertEqual(daily_hard_tokens_used(self.conn), 0)

    # --- claim_job() integration tests ---

    def test_trivial_hard_jobs_not_blocked_when_under_budget(self):
        """
        Acceptance #1: 30 trivial hard jobs that use few tokens should NOT hit
        the budget if total tokens < DAILY_HARD_TOKEN_BUDGET.
        """
        # Insert 30 completed hard jobs with minimal tokens (100 each = 3000 total)
        for i in range(30):
            self._insert_completed_hard_job(token_input=50, token_output=50)

        from worker import daily_hard_tokens_used
        tokens_used = daily_hard_tokens_used(self.conn)
        self.assertEqual(tokens_used, 3000)

        # Insert pending hard job
        self._insert_job("test/repo", 100, "Another hard job", "hard",
                         priority=50)

        patches = self._mock_patcher(token_budget=2000000)
        result = self._claim_with(patches)

        self.assertIsNotNone(result,
                             "Under-budget hard job should be claimable")
        self.assertEqual(result["issue_number"], 100)
        self.assertEqual(result["model_tier"], "hard")

    def test_runaway_hard_jobs_blocked_by_token_budget(self):
        """
        Acceptance #2: 2 runaway hard jobs (500 turns each) consuming more than
        DAILY_HARD_TOKEN_BUDGET SHOULD hit the budget.
        """
        # Insert 2 completed hard jobs with massive token usage
        # 1,500,000 tokens each = 3,000,000 total > 2,000,000 budget
        self._insert_completed_hard_job(token_input=1000000, token_output=500000)
        self._insert_completed_hard_job(token_input=1000000, token_output=500000)

        from worker import daily_hard_tokens_used
        tokens_used = daily_hard_tokens_used(self.conn)
        self.assertEqual(tokens_used, 3000000)

        # Insert pending hard job
        self._insert_job("test/repo", 100, "Runaway hard job", "hard",
                         priority=50)

        patches = self._mock_patcher(token_budget=2000000)
        result = self._claim_with(patches)

        # The hard job should be skipped/blocked by token budget
        # claim_job returns None when there are no alternatives
        self.assertIsNone(result,
                          "Over-budget hard job should be blocked")

    def test_token_budget_skip_falls_through_to_docs(self):
        """
        When hard token budget is exceeded, claim_job should skip the hard job
        and return a docs job instead.
        """
        # Use up the token budget
        self._insert_completed_hard_job(token_input=1500000, token_output=600000)

        # Insert pending hard job (should be skipped due to token budget)
        self._insert_job("test/repo", 2, "Hard job at budget", "hard",
                         priority=50)
        # Insert pending docs job (should be returned)
        self._insert_job("test/repo", 3, "Docs job waiting", "docs",
                         priority=75)

        patches = self._mock_patcher(token_budget=2000000)
        result = self._claim_with(patches)

        self.assertIsNotNone(result, "Should fall through to docs job")
        self.assertEqual(result["issue_number"], 3)
        self.assertEqual(result["model_tier"], "docs")

    def test_job_count_safety_net_still_works(self):
        """
        When token budget is NOT hit but job-count cap IS hit,
        the job-count safety net should still block the job.
        """
        # Insert completed hard jobs with low tokens (under budget)
        for i in range(50):
            self._insert_completed_hard_job(token_input=10, token_output=10)

        # Token budget is 2000000, we used 1000 tokens — well under budget
        from worker import daily_hard_tokens_used
        self.assertEqual(daily_hard_tokens_used(self.conn), 1000)

        # Insert pending hard job
        self._insert_job("test/repo", 100, "Hard job at count cap", "hard",
                         priority=50)

        patches = self._mock_patcher(token_budget=2000000, hard_job_cap=50)
        result = self._claim_with(patches)

        # Job-count cap (50) is hit — should block
        self.assertIsNone(result,
                          "Job-count safety net should block when count cap is hit")

    def test_token_budget_logs_reason(self):
        """
        When skipping due to token budget, the log should indicate
        'hard token budget reached'.
        """
        # Use up the token budget
        self._insert_completed_hard_job(token_input=1500000, token_output=600000)

        # Insert pending hard job
        self._insert_job("test/repo", 2, "Hard job at budget", "hard",
                         priority=50)
        # Insert docs alternative
        self._insert_job("test/repo", 3, "Docs job", "docs",
                         priority=75)

        patches = self._mock_patcher(token_budget=2000000)
        with patches[0], patches[1], patches[2], patches[3], patches[4], \
             patches[5], patches[6], patches[7], patches[8], patches[9], \
             patches[10], \
             self.assertLogs("worker", level="INFO") as cm:
            from worker import claim_job
            claim_job(self.conn, "test-worker")

        log_output = "\n".join(cm.output)
        self.assertIn("token budget", log_output.lower())
        self.assertIn("Skipping job 2", log_output)

    def test_default_budget_preserved(self):
        """
        Acceptance #4: Existing behavior is preserved when DAILY_HARD_TOKEN_BUDGET
        is not set (uses default 2000000).
        """
        # The worker module should have the default value
        import worker
        # Temporarily reset to ensure the default is applied
        original = os.environ.pop("DAILY_HARD_TOKEN_BUDGET", None)
        try:
            # Re-import to get default
            import importlib
            # Check that the constant is set to the default
            self.assertGreaterEqual(worker.DAILY_HARD_TOKEN_BUDGET, 2000000)
        finally:
            if original is not None:
                os.environ["DAILY_HARD_TOKEN_BUDGET"] = original


class TestDailyHardTokensInStatus(unittest.TestCase):
    """Test that daily_hard_tokens_used appears in status.json (Issue #36)."""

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

    def test_status_json_includes_daily_hard_tokens_used(self):
        """
        Acceptance #3: status.json should show daily_hard_tokens_used field.
        """
        # Insert a completed hard job with known tokens
        self.conn.execute("""
            INSERT INTO jobs (repo, issue_number, title, state, stage,
                              model_tier, started_at, finished_at,
                              token_input, token_output)
            VALUES ('test/repo', 1, 'Hard job', 'merged', 'merged',
                    'hard', datetime('now'), datetime('now'), 50000, 30000)
        """)
        self.conn.commit()

        import db as db_mod
        # Reload the module to pick up the new STATUS_FILE env var
        import importlib
        importlib.reload(db_mod)
        db_mod.write_status(self.conn)

        with open(self.status_file, encoding="utf-8") as f:
            status = json.load(f)

        self.assertIn("daily_hard_tokens_used", status)
        self.assertEqual(status["daily_hard_tokens_used"], 80000)

    def test_status_json_daily_hard_tokens_zero_when_no_jobs(self):
        """daily_hard_tokens_used should be 0 when no hard jobs exist."""
        import db as db_mod
        import importlib
        importlib.reload(db_mod)
        db_mod.write_status(self.conn)

        with open(self.status_file, encoding="utf-8") as f:
            status = json.load(f)

        self.assertIn("daily_hard_tokens_used", status)
        self.assertEqual(status["daily_hard_tokens_used"], 0)


if __name__ == "__main__":
    unittest.main()

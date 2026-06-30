#!/usr/bin/env python3
"""
Tests for per-tier cap skip behavior (Issue #31).

Verifies that claim_job() skips hard-tier jobs that hit their daily cap
and continues scanning for lower-tier alternatives (e.g. docs tier)
instead of returning None and starving them.
"""

import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from db import SCHEMA


class TestPerTierCapSkip(unittest.TestCase):
    """Test that per-tier cap limits skip rather than starve lower-tier jobs."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "test.db")
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    def tearDown(self):
        self.conn.close()

    def _insert_job(self, repo, issue_number, title, model_tier, state="pending",
                     priority=100, stage="queued"):
        self.conn.execute(
            "INSERT INTO jobs (repo, issue_number, title, body, state, stage, "
            "priority, model_tier) VALUES (?, ?, ?, '', ?, ?, ?, ?)",
            (repo, issue_number, title, state, stage, priority, model_tier),
        )
        self.conn.commit()

    def _insert_completed_job(self, model_tier):
        """Insert a completed job started today to count toward daily cap."""
        self.conn.execute("""
            INSERT INTO jobs (repo, issue_number, title, state, stage,
                              model_tier, started_at, finished_at)
            VALUES ('test/repo', 0, 'Completed', 'merged', 'merged',
                    ?, datetime('now'), datetime('now'))
        """, (model_tier,))
        self.conn.commit()

    def _mock_patcher(self, **extra_patches):
        """Return a context manager that mocks all external dependencies of claim_job."""
        mock_repo_cfg = {
            "repo": "test/repo",
            "enabled": True,
            "mode": "full",
            "bare_repo_path": "/tmp/test.git",
            "worktree_root": "/tmp/worktrees",
            "test_cmds": ["true"],
        }
        import provider as _prov
        patches = [
            patch("worker.MAX_HARD_JOBS_PER_DAY", 1),
            patch("worker.MAX_NORMAL_JOBS_PER_DAY", 5),
            patch("worker.MAX_TOTAL_JOBS_PER_DAY", 100),
            patch("worker.MAX_CONCURRENT_JOBS", 1),
            patch("worker.DAILY_HARD_TOKEN_BUDGET", 2000000),
            patch("worker._get_executable_repos", return_value=["test/repo"]),
            patch("worker.provider_gate_allows_claim", return_value=True),
            patch("worker.repo_config_for_job", return_value=mock_repo_cfg),
            patch("worker.repo_circuit_open", return_value=False),
            patch("worker.is_high_peak", return_value=False),
            patch("provider._rate_limit_recovery_time", 0.0),
        ]
        return patches

    def test_hard_cap_skips_to_docs_job(self):
        """
        When the hard cap is hit, claim_job should skip the hard job
        and return the docs job instead of returning None.
        """
        # Fill the hard cap (MAX_HARD_JOBS_PER_DAY=1)
        self._insert_completed_job("hard")

        # Insert pending hard job (should be skipped due to cap)
        self._insert_job("test/repo", 2, "Hard job at cap", "hard",
                         priority=50)
        # Insert pending docs job (should be returned)
        self._insert_job("test/repo", 3, "Docs job waiting", "docs",
                         priority=75)

        patches = self._mock_patcher()
        with patches[0], patches[1], patches[2], patches[3], patches[4], \
             patches[5], patches[6], patches[7], patches[8], patches[9], \
             patches[10]:
            from worker import claim_job
            result = claim_job(self.conn, "test-worker")

        self.assertIsNotNone(result, "claim_job should return a job, not None")
        self.assertEqual(result["issue_number"], 3)
        self.assertEqual(result["model_tier"], "docs")

    def test_hard_cap_returns_none_when_no_alternatives(self):
        """
        When the hard cap is hit and there are no lower-tier alternatives,
        claim_job should return None.
        """
        # Fill the hard cap
        self._insert_completed_job("hard")

        # Only a pending hard job, no alternatives
        self._insert_job("test/repo", 2, "Only hard job", "hard",
                         priority=50)

        patches = self._mock_patcher()
        with patches[0], patches[1], patches[2], patches[3], patches[4], \
             patches[5], patches[6], patches[7], patches[8], patches[9], \
             patches[10]:
            from worker import claim_job
            result = claim_job(self.conn, "test-worker")

        self.assertIsNone(result,
                          "claim_job should return None when all candidates are capped")

    def test_normal_cap_skips_to_docs_job(self):
        """
        When the normal cap is hit, claim_job should skip the normal job
        and return the docs job instead.
        """
        # Fill the normal cap (MAX_NORMAL_JOBS_PER_DAY=5)
        for i in range(5):
            self._insert_completed_job("normal")

        # Insert pending normal job (should be skipped)
        self._insert_job("test/repo", 2, "Normal job at cap", "normal",
                         priority=50)
        # Insert pending docs job (should be returned)
        self._insert_job("test/repo", 3, "Docs job waiting", "docs",
                         priority=75)

        patches = self._mock_patcher()
        with patches[0], patches[1], patches[2], patches[3], patches[4], \
             patches[5], patches[6], patches[7], patches[8], patches[9], \
             patches[10]:
            from worker import claim_job
            result = claim_job(self.conn, "test-worker")

        self.assertIsNotNone(result, "claim_job should return the docs job")
        self.assertEqual(result["issue_number"], 3)
        self.assertEqual(result["model_tier"], "docs")

    def test_high_peak_downgrades_hard_not_skips(self):
        """
        During high-peak window, claim_job should NOT skip hard jobs —
        they are claimed normally and downgraded at execution time.
        """
        # No completed jobs — caps are clear
        # Insert pending hard job (should be claimed, not skipped)
        self._insert_job("test/repo", 2, "Hard job peak", "hard",
                         priority=50)
        # Insert pending docs job (lower priority — should NOT be returned)
        self._insert_job("test/repo", 3, "Docs job waiting", "docs",
                         priority=75)

        patches = self._mock_patcher()
        # Override is_high_peak to return True
        patches[9] = patch("worker.is_high_peak", return_value=True)
        with patches[0], patches[1], patches[2], patches[3], patches[4], \
             patches[5], patches[6], patches[7], patches[8], patches[9], \
             patches[10]:
            from worker import claim_job
            result = claim_job(self.conn, "test-worker")

        self.assertIsNotNone(result, "claim_job should return the hard job during high-peak (downgrade, not skip)")
        self.assertEqual(result["issue_number"], 2)
        self.assertEqual(result["model_tier"], "hard")

    def test_skip_logging(self):
        """
        When a job is skipped due to a per-tier cap, the log should show
        'Skipping job N... scanning for lower-tier alternative'.
        """
        # Fill the hard cap
        self._insert_completed_job("hard")

        # Insert pending hard job (should be skipped)
        self._insert_job("test/repo", 2, "Hard job at cap", "hard",
                         priority=50)
        # Insert pending docs job (should be returned)
        self._insert_job("test/repo", 3, "Docs job waiting", "docs",
                         priority=75)

        patches = self._mock_patcher()
        with patches[0], patches[1], patches[2], patches[3], patches[4], \
             patches[5], patches[6], patches[7], patches[8], patches[9], \
             self.assertLogs("worker", level="INFO") as cm:
            from worker import claim_job
            claim_job(self.conn, "test-worker")

        log_output = "\n".join(cm.output)
        self.assertIn("Skipping job 2", log_output)
        self.assertIn("tier=hard", log_output)
        self.assertIn("scanning for lower-tier alternative", log_output)

    def test_no_skip_when_cap_not_hit(self):
        """
        When the hard cap is not hit, claim_job should return the hard job
        normally (no skipping).
        """
        # No completed hard jobs — cap is clear
        # Insert pending hard job
        self._insert_job("test/repo", 2, "Hard job ok", "hard",
                         priority=50)

        patches = self._mock_patcher()
        with patches[0], patches[1], patches[2], patches[3], patches[4], \
             patches[5], patches[6], patches[7], patches[8], patches[9], \
             patches[10]:
            from worker import claim_job
            result = claim_job(self.conn, "test-worker")

        self.assertIsNotNone(result)
        self.assertEqual(result["issue_number"], 2)
        self.assertEqual(result["model_tier"], "hard")


if __name__ == "__main__":
    unittest.main()

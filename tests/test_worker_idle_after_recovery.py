#!/usr/bin/env python3
"""
Tests for issue #47: worker idle after provider recovery —
pick_next_job not called after cooldown expires.

Verifies that claim_job() recovers rate_limit_paused jobs so it does not
stay idle after both the provider paused_until and the job next_retry_at
have expired.  Without the fix the worker depends on the scheduler's
separate recover_rate_limit_paused_jobs() call (up to 120 s later).
"""

import os
import sqlite3
import time
import unittest
from unittest.mock import MagicMock, patch

from db import SCHEMA
from provider import _rate_limit_recovery_time, _RATE_LIMIT_RECOVERY_DELAY

_FAKE_REPO_CFG = {
    "repo": "test/repo",
    "enabled": True,
    "bare_repo_path": "/tmp/test-bare",
    "worktree_root": "/tmp/test-worktrees",
    "mode": "full",
    "test_cmds": [],
}


class TestWorkerIdleAfterRecovery(unittest.TestCase):
    """claim_job must recover rate_limit_paused jobs and claim after cooldown."""

    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        # Reset global recovery time before each test
        import provider as _prov
        _prov._rate_limit_recovery_time = 0.0

    def tearDown(self):
        self.conn.close()
        import provider as _prov
        _prov._rate_limit_recovery_time = 0.0

    # ---- helpers ----

    def _insert_paused_job(self, repo="test/repo", issue_number=42,
                           paused_minutes_ago=10):
        """Insert a rate_limit_paused job with an expired next_retry_at."""
        self.conn.execute("""
            INSERT INTO jobs (repo, issue_number, title, body, state, stage,
                              next_retry_at, model_tier, model_alias,
                              effective_model, provider, provider_status)
            VALUES (?, ?, 'Test issue', 'Test body',
                    'rate_limit_paused', 'rate_limited',
                    datetime('now', ?),
                    'normal', 'sonnet', 'glm-4.7', 'zai-glm', 'rate_limited')
        """, (repo, issue_number, f'-{paused_minutes_ago} minutes'))
        self.conn.commit()

    def _set_provider_paused(self, paused_minutes_ago=10):
        """Put provider in rate_limited state with an expired paused_until."""
        self.conn.execute("""
            UPDATE provider_account_state
            SET status='rate_limited', effective_concurrency=0,
                paused_until=datetime('now', ?)
            WHERE provider='zai-glm'
        """, (f'-{paused_minutes_ago} minutes',))
        self.conn.commit()

    def _get_executable_repos(self):
        return ["test/repo"]

    def _claim_job(self, worker_id="test-worker"):
        """Call claim_job with standard mocks for repos config."""
        from worker import claim_job
        with patch("worker._get_executable_repos", return_value=self._get_executable_repos()):
            with patch("worker.repo_config_for_job", return_value=_FAKE_REPO_CFG):
                return claim_job(self.conn, worker_id)

    # ---- tests ----

    def test_rate_limit_paused_job_recovered_before_query(self):
        """
        When claim_job runs with a rate_limit_paused job whose next_retry_at
        has expired, it should transition the job to pending so the worker
        does not stay idle.
        """
        self._set_provider_paused()
        self._insert_paused_job()

        # We don't expect a successful claim here because the provider gate
        # will recover the provider and return False.  The important thing
        # is that the job has been moved to pending.
        result = self._claim_job()
        self.assertIsNone(result,
                          "claim_job should return None when provider gate blocks after recovery")

        job = self.conn.execute(
            "SELECT state, stage FROM jobs WHERE id=1"
        ).fetchone()
        self.assertEqual(job["state"], "pending",
                         "rate_limit_paused job should have been recovered to pending by claim_job")
        self.assertEqual(job["stage"], "rate_limit_recovered")

    def test_job_claimed_after_recovery_delay(self):
        """
        After the provider recovery cooldown elapses, claim_job should
        successfully claim the previously rate_limit_paused job.
        """
        self._set_provider_paused()
        self._insert_paused_job()

        # First call: recovers job to pending, recovers provider, sets
        # recovery delay, returns None.
        result = self._claim_job()
        self.assertIsNone(result,
                          "First claim_job after recovery should return None (cooldown active)")

        # Simulate waiting for the recovery delay.
        import provider as _prov
        _prov._rate_limit_recovery_time = (
            time.time() - _RATE_LIMIT_RECOVERY_DELAY - 1
        )

        # Second call: recovery delay expired, job should be claimed.
        result = self._claim_job()

        self.assertIsNotNone(result,
                              "claim_job should return a job after recovery delay expires")
        self.assertEqual(result["state"], "running")
        self.assertEqual(result["repo"], "test/repo")
        self.assertEqual(result["issue_number"], 42)

    def test_worker_not_idle_when_provider_and_job_cooldowns_expired(self):
        """
        Integration test: both the provider paused_until and the job
        next_retry_at have expired.  claim_job must recover the job,
        recover the provider, wait the recovery delay, then claim — all
        without needing the scheduler to run recover_rate_limit_paused_jobs().
        """
        self._set_provider_paused(paused_minutes_ago=5)
        self._insert_paused_job(paused_minutes_ago=5)

        import provider as _prov

        # Tick 1: job is recovered to pending, provider is recovered,
        # recovery time is set → claim_job returns None.
        result1 = self._claim_job()
        self.assertIsNone(result1)
        self.assertGreater(_prov._rate_limit_recovery_time, 0.0)

        # Verify job is now pending.
        job = self.conn.execute("SELECT state FROM jobs WHERE id=1").fetchone()
        self.assertEqual(job["state"], "pending")

        # Verify provider is recovered.
        acct = self.conn.execute(
            "SELECT status FROM provider_account_state WHERE provider='zai-glm'"
        ).fetchone()
        self.assertEqual(acct["status"], "ok")

        # Tick 2: skip past recovery delay.
        _prov._rate_limit_recovery_time = (
            time.time() - _RATE_LIMIT_RECOVERY_DELAY - 1
        )

        result2 = self._claim_job()

        self.assertIsNotNone(result2,
                              "Worker should claim the job after cooldown and recovery delay")
        self.assertEqual(result2["state"], "running")


if __name__ == "__main__":
    unittest.main()

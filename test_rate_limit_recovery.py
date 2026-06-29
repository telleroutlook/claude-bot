#!/usr/bin/env python3
"""
Tests for rate_limit_paused → pending recovery.

Issue #4: rate_limit_paused jobs should be automatically resumed after
their next_retry_at window expires, within one scheduler cycle.
"""

import json
import logging
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

# Import the function under test
from db import SCHEMA
from scheduler import recover_rate_limit_paused_jobs


class TestRateLimitPausedRecovery(unittest.TestCase):
    """Test that rate_limit_paused jobs with expired next_retry_at are moved to pending."""

    def setUp(self):
        """Create an in-memory SQLite DB with the full schema."""
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    def tearDown(self):
        self.conn.close()

    def test_expired_rate_limit_paused_job_is_recovered(self):
        """
        A job with state=rate_limit_paused and next_retry_at in the past
        should be transitioned to pending by recover_rate_limit_paused_jobs().
        """
        # Insert a synthetic job with expired next_retry_at
        self.conn.execute("""
            INSERT INTO jobs (repo, issue_number, title, body, state, stage,
                              next_retry_at, provider, provider_status)
            VALUES ('test/repo', 42, 'Test issue', 'Test body',
                    'rate_limit_paused', 'rate_limited',
                    datetime('now', '-10 minutes'), 'zai-glm', 'rate_limited')
        """)
        self.conn.commit()

        # Verify initial state
        job = self.conn.execute("SELECT state, next_retry_at FROM jobs WHERE id=1").fetchone()
        self.assertEqual(job["state"], "rate_limit_paused")

        # Run recovery
        recover_rate_limit_paused_jobs(self.conn)

        # Assert state changed to pending
        job = self.conn.execute("SELECT state, stage, next_retry_at FROM jobs WHERE id=1").fetchone()
        self.assertEqual(job["state"], "pending")
        self.assertEqual(job["stage"], "rate_limit_recovered")
        self.assertIsNone(job["next_retry_at"])

    def test_not_yet_expired_rate_limit_paused_job_is_not_recovered(self):
        """
        A job with state=rate_limit_paused and next_retry_at in the future
        should NOT be transitioned.
        """
        self.conn.execute("""
            INSERT INTO jobs (repo, issue_number, title, body, state, stage,
                              next_retry_at, provider, provider_status)
            VALUES ('test/repo', 43, 'Future pause', 'Test body',
                    'rate_limit_paused', 'rate_limited',
                    datetime('now', '+30 minutes'), 'zai-glm', 'rate_limited')
        """)
        self.conn.commit()

        recover_rate_limit_paused_jobs(self.conn)

        job = self.conn.execute("SELECT state, next_retry_at FROM jobs WHERE id=1").fetchone()
        self.assertEqual(job["state"], "rate_limit_paused")
        self.assertIsNotNone(job["next_retry_at"])

    def test_rate_limit_paused_without_next_retry_at_is_not_recovered(self):
        """
        A job with state=rate_limit_paused but no next_retry_at should not
        be touched (safety guard).
        """
        self.conn.execute("""
            INSERT INTO jobs (repo, issue_number, title, body, state, stage,
                              provider, provider_status)
            VALUES ('test/repo', 44, 'No retry time', 'Test body',
                    'rate_limit_paused', 'rate_limited', 'zai-glm', 'rate_limited')
        """)
        self.conn.commit()

        recover_rate_limit_paused_jobs(self.conn)

        job = self.conn.execute("SELECT state FROM jobs WHERE id=1").fetchone()
        self.assertEqual(job["state"], "rate_limit_paused")

    def test_recovery_logs_required_info(self):
        """
        The recovery function must log: old state, new state, reason,
        job id, repo, issue number, and current provider_account_state.
        """
        # Insert job
        self.conn.execute("""
            INSERT INTO jobs (repo, issue_number, title, body, state, stage,
                              next_retry_at, provider, provider_status)
            VALUES ('test/repo', 45, 'Log test', 'Test body',
                    'rate_limit_paused', 'rate_limited',
                    datetime('now', '-5 minutes'), 'zai-glm', 'rate_limited')
        """)
        # Set provider_account_state
        self.conn.execute("""
            UPDATE provider_account_state
            SET status='ok', paused_until=NULL
            WHERE provider='zai-glm'
        """)
        self.conn.commit()

        with self.assertLogs("scheduler", level="INFO") as cm:
            recover_rate_limit_paused_jobs(self.conn)

        log_output = "\n".join(cm.output)
        # Verify required log fields
        self.assertIn("rate_limit recovered", log_output)
        self.assertIn("job 1", log_output)
        self.assertIn("test/repo", log_output)
        self.assertIn("45", log_output)
        self.assertIn("rate_limit_paused", log_output)
        self.assertIn("pending", log_output)
        self.assertIn("provider_account_state", log_output)

    def test_multiple_jobs_recovered_in_one_pass(self):
        """
        Multiple expired rate_limit_paused jobs should all be recovered
        in a single call.
        """
        for i in range(3):
            self.conn.execute("""
                INSERT INTO jobs (repo, issue_number, title, body, state, stage,
                                  next_retry_at, provider, provider_status)
                VALUES ('test/repo', ?, 'Multi test', 'Test body',
                        'rate_limit_paused', 'rate_limited',
                        datetime('now', '-1 minutes'), 'zai-glm', 'rate_limited')
            """, (50 + i,))
        self.conn.commit()

        recover_rate_limit_paused_jobs(self.conn)

        count = self.conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE state='pending'"
        ).fetchone()[0]
        self.assertEqual(count, 3)

        remaining = self.conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE state='rate_limit_paused'"
        ).fetchone()[0]
        self.assertEqual(remaining, 0)

    def test_lease_fields_cleared_on_recovery(self):
        """
        Recovered jobs should have lease_owner and lease_expires_at cleared.
        """
        self.conn.execute("""
            INSERT INTO jobs (repo, issue_number, title, body, state, stage,
                              next_retry_at, provider, provider_status,
                              lease_owner, lease_expires_at)
            VALUES ('test/repo', 46, 'Lease test', 'Test body',
                    'rate_limit_paused', 'rate_limited',
                    datetime('now', '-10 minutes'), 'zai-glm', 'rate_limited',
                    'worker-1', datetime('now', '+30 minutes'))
        """)
        self.conn.commit()

        recover_rate_limit_paused_jobs(self.conn)

        job = self.conn.execute(
            "SELECT lease_owner, lease_expires_at FROM jobs WHERE id=1"
        ).fetchone()
        self.assertIsNone(job["lease_owner"])
        self.assertIsNone(job["lease_expires_at"])

    def test_noop_when_no_rate_limit_paused_jobs(self):
        """
        If there are no rate_limit_paused jobs, the function should
        complete without error and not change any job states.
        """
        self.conn.execute("""
            INSERT INTO jobs (repo, issue_number, title, body, state, stage)
            VALUES ('test/repo', 47, 'Normal job', 'Test body', 'pending', 'queued')
        """)
        self.conn.commit()

        recover_rate_limit_paused_jobs(self.conn)

        job = self.conn.execute("SELECT state FROM jobs WHERE id=1").fetchone()
        self.assertEqual(job["state"], "pending")


if __name__ == "__main__":
    unittest.main()

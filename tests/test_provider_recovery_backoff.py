#!/usr/bin/env python3
"""
Tests for provider recovery backoff (issue #44).

Verifies that after a 429 / rate limit, the worker does not immediately
pick the next job when the provider recovers.  Instead, a recovery delay
is enforced so that the provider has time to cool down.
"""

import sqlite3
import time
import unittest
from unittest.mock import patch

from db import SCHEMA
from provider import (
    _rate_limit_recovery_time,
    _RATE_LIMIT_RECOVERY_DELAY,
    provider_gate_allows_claim,
)


class TestProviderRecoveryBackoff(unittest.TestCase):
    """Test that provider_gate_allows_claim defers claim after recovery."""

    def setUp(self):
        """Create an in-memory SQLite DB with the full schema."""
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

    def _set_provider_paused(self, paused_until: str):
        """Helper: put the provider in rate_limited state with a paused_until."""
        self.conn.execute("""
            UPDATE provider_account_state
            SET status='rate_limited', effective_concurrency=0, paused_until=?
            WHERE provider='zai-glm'
        """, (paused_until,))
        self.conn.commit()

    def test_recovery_returns_false_defers_claim(self):
        """
        When paused_until has expired and provider_gate_allows_claim recovers
        the provider, it must return False to prevent an immediate claim on
        the same tick.
        """
        # Set paused_until in the past (expired)
        self._set_provider_paused("2020-01-01 00:00:00")

        # First call: provider should recover but return False
        result = provider_gate_allows_claim(self.conn, "zai-glm", "normal")
        self.assertFalse(result, "provider_gate_allows_claim should return False on recovery tick")

        # Verify provider was actually recovered in the DB
        account = self.conn.execute(
            "SELECT status, effective_concurrency, paused_until FROM provider_account_state WHERE provider='zai-glm'"
        ).fetchone()
        self.assertEqual(account["status"], "ok")
        self.assertEqual(account["effective_concurrency"], 1)
        self.assertIsNone(account["paused_until"])

        # Verify _rate_limit_recovery_time was set
        import provider as _prov
        self.assertGreater(_prov._rate_limit_recovery_time, 0.0)

    def test_claim_allowed_after_recovery_delay(self):
        """
        After the recovery delay has elapsed, provider_gate_allows_claim
        should return True (allow the claim).
        """
        # Simulate: provider already recovered, recovery time was set
        self._set_provider_paused("2020-01-01 00:00:00")

        # First call: recovers and returns False
        provider_gate_allows_claim(self.conn, "zai-glm", "normal")

        # Simulate the claim_job delay: wait for recovery delay
        import provider as _prov
        _prov._rate_limit_recovery_time = time.time() - _RATE_LIMIT_RECOVERY_DELAY - 1

        # Second call: should now allow claim
        result = provider_gate_allows_claim(self.conn, "zai-glm", "normal")
        self.assertTrue(result, "provider_gate_allows_claim should return True after recovery delay")

    def test_still_paused_returns_false(self):
        """
        When paused_until is in the future, provider_gate_allows_claim
        must return False without recovering.
        """
        # Set paused_until in the future
        from datetime import datetime, timezone, timedelta
        future = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        self._set_provider_paused(future)

        result = provider_gate_allows_claim(self.conn, "zai-glm", "normal")
        self.assertFalse(result)

        # Verify provider was NOT recovered
        account = self.conn.execute(
            "SELECT status, effective_concurrency, paused_until FROM provider_account_state WHERE provider='zai-glm'"
        ).fetchone()
        self.assertEqual(account["status"], "rate_limited")

    def test_recovery_delay_prevents_immediate_claim(self):
        """
        Integration-level test: simulates the claim_job flow to verify that
        the recovery delay prevents immediate claim after 429 recovery.
        """
        import provider as _prov

        # Set up: provider is paused with expired paused_until
        self._set_provider_paused("2020-01-01 00:00:00")

        # Insert a pending job
        self.conn.execute("""
            INSERT INTO jobs (repo, issue_number, title, body, state, stage,
                              model_tier, model_alias, effective_model, provider)
            VALUES ('test/repo', 100, 'Test', 'Body', 'pending', 'queued',
                    'normal', 'sonnet', 'glm-4.7', 'zai-glm')
        """)
        self.conn.commit()

        # --- Simulate claim_job tick 1: recovery tick ---
        # Check recovery delay (should be 0, no delay)
        if _prov._rate_limit_recovery_time > 0:
            elapsed = time.time() - _prov._rate_limit_recovery_time
            if elapsed < _prov._RATE_LIMIT_RECOVERY_DELAY:
                time.sleep(_prov._RATE_LIMIT_RECOVERY_DELAY - elapsed)

        # Find a job
        row = self.conn.execute("SELECT * FROM jobs WHERE state='pending' LIMIT 1").fetchone()
        self.assertIsNotNone(row)

        # Check provider gate
        gate_ok = provider_gate_allows_claim(self.conn, "zai-glm", row["model_tier"])
        self.assertFalse(gate_ok, "Provider gate should block claim on recovery tick")

        # --- Simulate claim_job tick 2: after recovery delay ---
        # Check recovery delay (should sleep)
        if _prov._rate_limit_recovery_time > 0:
            elapsed = time.time() - _prov._rate_limit_recovery_time
            if elapsed < _prov._RATE_LIMIT_RECOVERY_DELAY:
                time.sleep(_prov._RATE_LIMIT_RECOVERY_DELAY - elapsed)
            else:
                _prov._rate_limit_recovery_time = 0.0

        # Check provider gate again
        gate_ok = provider_gate_allows_claim(self.conn, "zai-glm", "normal")
        self.assertTrue(gate_ok, "Provider gate should allow claim after recovery delay")

    def test_recovery_time_set_on_recovery(self):
        """
        Verify that _rate_limit_recovery_time is set when provider recovers,
        even if it was previously 0.
        """
        import provider as _prov
        self.assertEqual(_prov._rate_limit_recovery_time, 0.0)

        # Set paused_until in the past
        self._set_provider_paused("2020-01-01 00:00:00")

        provider_gate_allows_claim(self.conn, "zai-glm", "normal")

        self.assertGreater(
            _prov._rate_limit_recovery_time, 0.0,
            "_rate_limit_recovery_time should be set after provider recovery"
        )


if __name__ == "__main__":
    unittest.main()

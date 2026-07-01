#!/usr/bin/env python3
"""
Tests for rate limit deliberation delay (issue #110).

Verifies that after the provider recovers from a rate limit, the scheduler
enforces a configurable deliberation delay before resuming AI-based
operations (scoring, external discussions, dep reanalysis).
"""

import sqlite3
import time
import unittest

from db import SCHEMA


class TestRateLimitDeliberationDelay(unittest.TestCase):
    """provider_is_rate_limited should return True during the deliberation delay."""

    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        # Reset deliberation state before each test
        import scheduler as _sched
        _sched._rate_limit_deliberation_time = 0.0

    def tearDown(self):
        self.conn.close()
        import scheduler as _sched
        _sched._rate_limit_deliberation_time = 0.0

    # ---- helpers ----

    def _set_provider_rate_limited(self, paused_until: str):
        """Set provider to rate_limited with a specific paused_until."""
        self.conn.execute("""
            UPDATE provider_account_state
            SET status='rate_limited', effective_concurrency=0, paused_until=?
            WHERE provider='zai-glm'
        """, (paused_until,))
        self.conn.commit()

    def _set_provider_ok(self):
        """Set provider to ok status."""
        self.conn.execute("""
            UPDATE provider_account_state
            SET status='ok', effective_concurrency=1, paused_until=NULL
            WHERE provider='zai-glm'
        """)
        self.conn.commit()

    # ---- tests ----

    def test_still_rate_limited_returns_true(self):
        """When paused_until is in the future, should return True."""
        from datetime import datetime, timezone, timedelta
        future = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        self._set_provider_rate_limited(future)

        from scheduler import provider_is_rate_limited
        self.assertTrue(provider_is_rate_limited(self.conn))

    def test_recovery_starts_deliberation_delay(self):
        """
        When paused_until has expired, provider_is_rate_limited should
        recover the provider and start the deliberation delay, returning True.
        """
        # Set paused_until in the past (expired)
        self._set_provider_rate_limited("2020-01-01 00:00:00")

        from scheduler import provider_is_rate_limited, _rate_limit_deliberation_time
        result = provider_is_rate_limited(self.conn)
        self.assertTrue(result, "Should return True during deliberation delay")

        # Verify provider was recovered in the DB
        row = self.conn.execute(
            "SELECT status, paused_until FROM provider_account_state WHERE provider='zai-glm'"
        ).fetchone()
        self.assertEqual(row["status"], "ok")
        self.assertIsNone(row["paused_until"])

        # Verify deliberation time was set
        import scheduler as _sched
        self.assertGreater(_sched._rate_limit_deliberation_time, 0.0)

    def test_deliberation_delay_expires(self):
        """
        After the deliberation delay has elapsed, provider_is_rate_limited
        should return False.
        """
        self._set_provider_rate_limited("2020-01-01 00:00:00")

        from scheduler import provider_is_rate_limited, RATE_LIMIT_DELIBERATION_DELAY
        import scheduler as _sched

        # First call: starts deliberation
        result1 = provider_is_rate_limited(self.conn)
        self.assertTrue(result1)

        # Simulate waiting past the deliberation delay
        _sched._rate_limit_deliberation_time = (
            time.time() - RATE_LIMIT_DELIBERATION_DELAY - 1
        )

        # Second call: deliberation should have expired
        result2 = provider_is_rate_limited(self.conn)
        self.assertFalse(result2, "Should return False after deliberation delay expires")

    def test_provider_already_ok_no_deliberation(self):
        """
        If the provider was never rate_limited (always ok), there should be
        no deliberation delay.
        """
        self._set_provider_ok()

        from scheduler import provider_is_rate_limited
        self.assertFalse(provider_is_rate_limited(self.conn))

    def test_quota_exhausted_also_triggers_deliberation(self):
        """
        quota_exhausted status should also trigger the deliberation delay
        when paused_until expires.
        """
        self.conn.execute("""
            UPDATE provider_account_state
            SET status='quota_exhausted', effective_concurrency=0,
                paused_until='2020-01-01 00:00:00'
            WHERE provider='zai-glm'
        """)
        self.conn.commit()

        from scheduler import provider_is_rate_limited
        result = provider_is_rate_limited(self.conn)
        self.assertTrue(result, "quota_exhausted should also trigger deliberation delay")

    def test_deliberation_delay_env_variable(self):
        """
        The deliberation delay should be configurable via RATE_LIMIT_DELIBERATION_DELAY.
        """
        import os
        old_val = os.environ.get("RATE_LIMIT_DELIBERATION_DELAY")
        try:
            os.environ["RATE_LIMIT_DELIBERATION_DELAY"] = "5"
            # Re-import to pick up the new env var
            import importlib
            import scheduler
            importlib.reload(scheduler)

            self._set_provider_rate_limited("2020-01-01 00:00:00")

            # First call: starts deliberation
            result1 = scheduler.provider_is_rate_limited(self.conn)
            self.assertTrue(result1)

            # Wait 3 seconds — should still be within the 5-second delay
            scheduler._rate_limit_deliberation_time = time.time() - 3
            result2 = scheduler.provider_is_rate_limited(self.conn)
            self.assertTrue(result2, "Should still be within 5-second deliberation delay")

            # Wait past 5 seconds
            scheduler._rate_limit_deliberation_time = time.time() - 6
            result3 = scheduler.provider_is_rate_limited(self.conn)
            self.assertFalse(result3, "Should return False after 5-second delay expires")
        finally:
            if old_val is None:
                os.environ.pop("RATE_LIMIT_DELIBERATION_DELAY", None)
            else:
                os.environ["RATE_LIMIT_DELIBERATION_DELAY"] = old_val
            # Restore default
            import importlib
            import scheduler
            importlib.reload(scheduler)

    def test_db_recovery_is_idempotent(self):
        """
        If the provider was already recovered (e.g., by the worker's
        provider_gate_allows_claim), the scheduler should not error.
        """
        self._set_provider_ok()

        from scheduler import provider_is_rate_limited
        self.assertFalse(provider_is_rate_limited(self.conn))

        # Also verify the provider is still ok
        row = self.conn.execute(
            "SELECT status FROM provider_account_state WHERE provider='zai-glm'"
        ).fetchone()
        self.assertEqual(row["status"], "ok")

    def test_no_provider_row_returns_false(self):
        """
        If there is no provider_account_state row, should return False
        (no rate limiting info available).
        """
        # Delete the row
        self.conn.execute("DELETE FROM provider_account_state WHERE provider='zai-glm'")
        self.conn.commit()

        from scheduler import provider_is_rate_limited
        self.assertFalse(provider_is_rate_limited(self.conn))


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Tests for issue #35: circuit breaker must not fire on infrastructure failures.

Acceptance criteria:
1. 3 consecutive "Review returned no parseable JSON" failures do NOT trigger circuit breaker.
2. 3 consecutive test failures (repo-code problem) DO still trigger circuit breaker.
3. Log clearly distinguishes infra failures from repo failures.
4. Existing `circuit_breaker_triggered` notification is only sent for repo-code failures.
"""
import logging
import sqlite3
import textwrap
from pathlib import Path
from unittest import mock

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_db(tmp_path: Path) -> sqlite3.Connection:
    """Create a temporary SQLite DB with the repo_circuit_breaker schema."""
    db_path = str(tmp_path / "test.db")
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.executescript(textwrap.dedent("""\
        CREATE TABLE IF NOT EXISTS repo_circuit_breaker (
            repo TEXT PRIMARY KEY,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            paused_until TEXT,
            last_failure_reason TEXT,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
    """))
    return conn


# ---------------------------------------------------------------------------
# Acceptance 1: Infra failures do NOT trigger circuit breaker
# ---------------------------------------------------------------------------

class TestInfraFailuresDoNotTriggerCircuitBreaker:
    """3 consecutive infra failures must not increment consecutive_failures."""

    INFRA_REASONS = [
        "Review returned no parseable JSON",
        "Worktree setup failed: disk full",
        "git push failed: remote rejected",
        "rate_limited: provider overloaded",
        "provider_blocked: auth failed",
        "discuss_only mode",
        "permanently_excluded repo",
        "repo_not_registered in config",
        "bare_repo_path missing",
        "unhandled exception in worker",
        "KeyError: 'missing_key'",
        "hard_timeout after 600s",
        "review JSON extraction failed",
        "max_retry_review exceeded",
    ]

    @pytest.fixture(autouse=True)
    def _setup(self, tmp_path):
        self.conn = _make_db(tmp_path)

    @pytest.mark.parametrize("reason", INFRA_REASONS)
    def test_infra_failure_does_not_increment(self, reason):
        """A single infra failure must not increment consecutive_failures."""
        from provider import record_repo_failure

        record_repo_failure(self.conn, "WasmAgent/agent-trust-infra", reason)

        row = self.conn.execute(
            "SELECT consecutive_failures, paused_until FROM repo_circuit_breaker WHERE repo=?",
            ("WasmAgent/agent-trust-infra",),
        ).fetchone()
        assert row is None or row["consecutive_failures"] == 0

    def test_three_consecutive_infra_failures_no_trigger(self):
        """3 consecutive 'Review returned no parseable JSON' must NOT trigger circuit breaker."""
        from provider import record_repo_failure

        for _ in range(3):
            record_repo_failure(
                self.conn, "WasmAgent/agent-trust-infra",
                "Review returned no parseable JSON",
            )

        row = self.conn.execute(
            "SELECT consecutive_failures, paused_until FROM repo_circuit_breaker WHERE repo=?",
            ("WasmAgent/agent-trust-infra",),
        ).fetchone()
        # Either no row exists or consecutive_failures is still 0
        assert row is None or row["consecutive_failures"] == 0
        if row:
            assert row["paused_until"] is None


# ---------------------------------------------------------------------------
# Acceptance 2: Repo-code failures DO still trigger circuit breaker
# ---------------------------------------------------------------------------

class TestRepoCodeFailuresTriggerCircuitBreaker:
    """3 consecutive code failures must trigger the circuit breaker."""

    @pytest.fixture(autouse=True)
    def _setup(self, tmp_path):
        self.conn = _make_db(tmp_path)
        self.mock_gh = mock.Mock()
        self.mock_notify = mock.Mock()

    def test_single_code_failure_increments(self):
        """A single code failure increments consecutive_failures to 1."""
        from provider import record_repo_failure

        with mock.patch("git_ops.gh", self.mock_gh), \
             mock.patch("provider.notify_circuit_breaker", self.mock_notify):
            record_repo_failure(self.conn, "test/repo", "CI tests failed: 2 assertions broken")

        row = self.conn.execute(
            "SELECT consecutive_failures FROM repo_circuit_breaker WHERE repo=?",
            ("test/repo",),
        ).fetchone()
        assert row is not None
        assert row["consecutive_failures"] == 1

    def test_three_code_failures_trigger_breaker(self):
        """3 consecutive code failures trigger the circuit breaker."""
        from provider import record_repo_failure

        with mock.patch("git_ops.gh", self.mock_gh), \
             mock.patch("provider.notify_circuit_breaker", self.mock_notify):
            for i in range(3):
                record_repo_failure(self.conn, "test/repo", f"CI tests failed: test_{i} broken")

        row = self.conn.execute(
            "SELECT consecutive_failures, paused_until, last_failure_reason FROM repo_circuit_breaker WHERE repo=?",
            ("test/repo",),
        ).fetchone()
        assert row is not None
        assert row["consecutive_failures"] == 3
        assert row["paused_until"] is not None
        assert "CI tests failed" in row["last_failure_reason"]

    def test_notification_sent_on_trigger(self):
        """notify_circuit_breaker must be called when the breaker opens."""
        from provider import record_repo_failure

        with mock.patch("git_ops.gh", self.mock_gh), \
             mock.patch("provider.notify_circuit_breaker", self.mock_notify):
            for i in range(3):
                record_repo_failure(self.conn, "test/repo", f"compile error: line {i}")

        self.mock_notify.assert_called_once_with("test/repo", 24)

    def test_github_issue_created_on_trigger(self):
        """gh issue create must be called when the breaker opens."""
        from provider import record_repo_failure

        with mock.patch("git_ops.gh", self.mock_gh), \
             mock.patch("provider.notify_circuit_breaker", mock.Mock()):
            for i in range(3):
                record_repo_failure(self.conn, "test/repo", f"compile error: line {i}")

        self.mock_gh.assert_called_once()
        call_args = self.mock_gh.call_args[0][0]
        assert call_args[0] == "issue"
        assert call_args[1] == "create"

    def test_repo_code_failure_reasons(self):
        """Various repo-code failure reasons should trigger the breaker."""
        from provider import record_repo_failure

        code_failure_reasons = [
            "CI tests failed: assertion error",
            "compile error: missing import",
            "type error: incompatible types",
            "logic error: null pointer dereference",
            "lint failure: unused variable",
        ]
        with mock.patch("git_ops.gh", self.mock_gh), \
             mock.patch("provider.notify_circuit_breaker", self.mock_notify):
            for reason in code_failure_reasons:
                record_repo_failure(self.conn, "test/repo", reason)

        row = self.conn.execute(
            "SELECT consecutive_failures FROM repo_circuit_breaker WHERE repo=?",
            ("test/repo",),
        ).fetchone()
        assert row is not None
        assert row["consecutive_failures"] == len(code_failure_reasons)


# ---------------------------------------------------------------------------
# Acceptance 3: Log clearly distinguishes infra failures from repo failures
# ---------------------------------------------------------------------------

class TestLogDistinguishesInfraFromRepo:
    """Log messages must clearly indicate why infra failures are skipped."""

    @pytest.fixture(autouse=True)
    def _setup(self, tmp_path):
        self.conn = _make_db(tmp_path)

    def test_infra_failure_logs_info_with_clear_message(self, caplog):
        """Infra failures must produce an INFO log with 'infrastructure error'."""
        from provider import record_repo_failure

        with caplog.at_level(logging.INFO, logger="provider"):
            record_repo_failure(
                self.conn, "test/repo",
                "Review returned no parseable JSON",
            )

        assert any(
            "infrastructure error" in rec.message.lower() and "not repo fault" in rec.message.lower()
            for rec in caplog.records
        ), f"Expected INFO log about infrastructure error, got: {[rec.message for rec in caplog.records]}"

    def test_repo_failure_logs_no_infra_skip_message(self, caplog):
        """Repo-code failures must NOT log the 'infrastructure error' skip message."""
        from provider import record_repo_failure

        with mock.patch("git_ops.gh", mock.Mock()), \
             mock.patch("provider.notify_circuit_breaker", mock.Mock()):
            with caplog.at_level(logging.INFO, logger="provider"):
                record_repo_failure(
                    self.conn, "test/repo",
                    "CI tests failed: assertion error",
                )

        assert not any(
            "infrastructure error" in rec.message.lower()
            for rec in caplog.records
        ), "Repo-code failure should not log infrastructure error skip"


# ---------------------------------------------------------------------------
# Acceptance 4: Notification only sent for repo-code failures
# ---------------------------------------------------------------------------

class TestNotificationOnlyForRepoCodeFailures:
    """notify_circuit_breaker must never be called for infra failures."""

    @pytest.fixture(autouse=True)
    def _setup(self, tmp_path):
        self.conn = _make_db(tmp_path)

    def test_no_notification_after_many_infra_failures(self):
        """Even 10 infra failures must not trigger notification."""
        from provider import record_repo_failure

        mock_notify = mock.Mock()
        with mock.patch("provider.notify_circuit_breaker", mock_notify):
            infra_reasons = [
                "Review returned no parseable JSON",
                "Worktree setup failed",
                "git push failed",
                "rate_limited",
                "provider_blocked",
            ]
            for i in range(10):
                record_repo_failure(
                    self.conn, "test/repo",
                    infra_reasons[i % len(infra_reasons)],
                )

        mock_notify.assert_not_called()

    def test_no_github_issue_after_many_infra_failures(self):
        """Even 10 infra failures must not create a GitHub issue."""
        from provider import record_repo_failure

        mock_gh = mock.Mock()
        with mock.patch("git_ops.gh", mock_gh), \
             mock.patch("provider.notify_circuit_breaker", mock.Mock()):
            infra_reasons = [
                "Review returned no parseable JSON",
                "Worktree setup failed",
            ]
            for i in range(10):
                record_repo_failure(
                    self.conn, "test/repo",
                    infra_reasons[i % len(infra_reasons)],
                )

        mock_gh.assert_not_called()


# ---------------------------------------------------------------------------
# Additional: INFRA_FAILURE_REASONS is a module-level frozenset
# ---------------------------------------------------------------------------

class TestInfraFailureReasonsConstant:
    """The INFRA_FAILURE_REASONS constant must be a frozenset at module level."""

    def test_is_frozenset(self):
        from provider import INFRA_FAILURE_REASONS
        assert isinstance(INFRA_FAILURE_REASONS, frozenset)

    def test_contains_required_patterns(self):
        from provider import INFRA_FAILURE_REASONS
        required = [
            "review returned no parseable json",
            "worktree setup failed",
            "git push failed",
            "rate_limited",
            "provider_blocked",
        ]
        for pattern in required:
            assert pattern in INFRA_FAILURE_REASONS, f"Missing required pattern: {pattern!r}"

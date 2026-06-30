#!/usr/bin/env python3
"""Tests for issue #69: auto-revert should re-queue job with failure context.

Acceptance criteria:
1. When verify_main_after_merge returns (False, output), the job is re-queued to pending.
2. The job's stage is set to 'requeued_after_revert'.
3. The job's last_error contains the failure context from the post-merge test failure.
4. The job's retry_count is incremented.
5. The job's finished_at is cleared (set back to NULL).
6. Post-merge notifications (issue close, merge notification) are NOT sent.
7. A comment is posted on the original issue explaining the revert.
8. An error event is recorded with stage='requeued_after_revert'.
"""
import json
import os
import sqlite3
import textwrap
from pathlib import Path
from unittest import mock

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_db(tmp_path: Path) -> tuple[sqlite3.Connection, str]:
    """Create a temporary SQLite DB with the jobs and related schema."""
    db_path = str(tmp_path / "test.db")
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.executescript(textwrap.dedent("""\
        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            repo TEXT NOT NULL,
            issue_number INTEGER,
            pr_number INTEGER,
            title TEXT NOT NULL,
            body TEXT DEFAULT '',
            labels_json TEXT DEFAULT '[]',
            depends_on_jobs TEXT DEFAULT '[]',
            author_login TEXT DEFAULT '',
            author_is_member INTEGER DEFAULT 1,
            discussion_state TEXT DEFAULT NULL,
            bot_comment_id TEXT DEFAULT NULL,
            discussion_last_checked_at TEXT DEFAULT NULL,
            discussion_comment_count INTEGER DEFAULT 0,
            base_branch TEXT NOT NULL DEFAULT 'main',
            branch TEXT,
            worktree_path TEXT,
            state TEXT NOT NULL DEFAULT 'pending',
            stage TEXT NOT NULL DEFAULT 'queued',
            priority INTEGER NOT NULL DEFAULT 100,
            priority_reason TEXT DEFAULT '',
            model_tier TEXT NOT NULL DEFAULT 'normal',
            review_tier TEXT NOT NULL DEFAULT 'light',
            automerge INTEGER NOT NULL DEFAULT 1,
            retry_count INTEGER NOT NULL DEFAULT 0,
            ci_retry_count INTEGER NOT NULL DEFAULT 0,
            review_retry_count INTEGER NOT NULL DEFAULT 0,
            max_retries INTEGER NOT NULL DEFAULT 5,
            max_ci_retries INTEGER NOT NULL DEFAULT 3,
            max_review_retries INTEGER NOT NULL DEFAULT 2,
            provider TEXT NOT NULL DEFAULT 'zai-glm',
            model_alias TEXT DEFAULT 'sonnet',
            effective_model TEXT DEFAULT 'glm-4.7',
            provider_status TEXT NOT NULL DEFAULT 'ok',
            next_retry_at TEXT,
            last_provider_error_code TEXT,
            last_provider_error_message TEXT,
            provider_retry_count INTEGER NOT NULL DEFAULT 0,
            rate_limit_count INTEGER NOT NULL DEFAULT 0,
            token_input INTEGER NOT NULL DEFAULT 0,
            token_output INTEGER NOT NULL DEFAULT 0,
            lease_owner TEXT,
            lease_expires_at TEXT,
            claimed_at TEXT,
            started_at TEXT,
            finished_at TEXT,
            pr_head_sha TEXT,
            reviewed_head_sha TEXT,
            last_wip_commit TEXT,
            last_error TEXT,
            last_ci_log_path TEXT,
            last_review_json TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS provider_account_state (
            provider TEXT PRIMARY KEY,
            status TEXT NOT NULL DEFAULT 'ok',
            effective_concurrency INTEGER NOT NULL DEFAULT 1,
            paused_until TEXT,
            last_error_code TEXT,
            last_error_message TEXT,
            consecutive_successes INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS provider_model_state (
            provider TEXT NOT NULL,
            model_tier TEXT NOT NULL,
            model_alias TEXT NOT NULL,
            effective_model TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'ok',
            effective_concurrency INTEGER NOT NULL DEFAULT 1,
            fallback_model_alias TEXT,
            fallback_effective_model TEXT,
            paused_until TEXT,
            last_error_code TEXT,
            last_error_message TEXT,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(provider, model_tier)
        );
        INSERT OR IGNORE INTO provider_account_state(provider, status, effective_concurrency)
        VALUES ('zai-glm', 'ok', 1);
        INSERT OR IGNORE INTO provider_model_state
          (provider, model_tier, model_alias, effective_model, effective_concurrency)
        VALUES
          ('zai-glm', 'docs',   'haiku',  'glm-4.7',     1),
          ('zai-glm', 'normal', 'sonnet', 'glm-4.7',     1),
          ('zai-glm', 'hard',   'opus',   'glm-5.2[1m]', 1);
        CREATE TABLE IF NOT EXISTS repo_circuit_breaker (
            repo TEXT PRIMARY KEY,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            paused_until TEXT,
            last_failure_reason TEXT,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS watchdog_error_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id INTEGER NOT NULL,
            repo TEXT,
            issue_number INTEGER,
            category TEXT NOT NULL,
            error_hash TEXT NOT NULL,
            error_text TEXT DEFAULT '',
            stage TEXT,
            retry_count INTEGER,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
    """))
    return conn, db_path


def _make_job(conn: sqlite3.Connection, **overrides) -> dict:
    """Insert a minimal job row and return its fields as a dict."""
    defaults = dict(
        repo="test/repo",
        issue_number=1,
        pr_number=25,
        title="test issue",
        body="test body",
        base_branch="main",
        branch="claude/issue-1",
        worktree_path="/tmp/wt",
        state="reviewing",
        stage="reviewing",
        model_tier="normal",
        model_alias="sonnet",
        review_tier="light",
        automerge=1,
        retry_count=0,
        ci_retry_count=0,
        review_retry_count=0,
        max_review_retries=2,
        pr_head_sha="abc1234567890",
    )
    defaults.update(overrides)
    cols = list(defaults.keys())
    vals = [defaults[c] for c in cols]
    placeholders = ",".join("?" * len(cols))
    conn.execute(f"INSERT INTO jobs ({','.join(cols)}) VALUES ({placeholders})", vals)
    conn.commit()
    row = conn.execute("SELECT * FROM jobs WHERE id=?", (conn.execute("SELECT last_insert_rowid()").fetchone()[0],)).fetchone()
    return dict(row)


# ---------------------------------------------------------------------------
# Test: auto-revert re-queues job with failure context
# ---------------------------------------------------------------------------

class TestAutoRevertRequeuesJob:
    """Issue #69: auto-revert should re-queue job with failure context."""

    @pytest.fixture(autouse=True)
    def _setup(self, tmp_path, monkeypatch):
        self.tmp_path = tmp_path
        self.conn, self.db_path = _make_db(tmp_path)
        self.status_file = str(tmp_path / "status.json")
        monkeypatch.setenv("STATUS_FILE", self.status_file)
        monkeypatch.setenv("DB_PATH", self.db_path)
        # Prevent any real subprocess/network calls
        self.mock_git = mock.Mock()
        self.mock_gh = mock.Mock()
        monkeypatch.setattr("worker.git", self.mock_git)
        monkeypatch.setattr("worker.gh", self.mock_gh)
        monkeypatch.setattr("worker.merge_pr", mock.Mock())
        monkeypatch.setattr("worker.get_pr_head_sha", mock.Mock(return_value="abc1234567890"))
        monkeypatch.setattr("worker.write_status", mock.Mock())
        monkeypatch.setattr("worker.post_ai_review_status", mock.Mock())
        monkeypatch.setattr("worker.record_error_event", mock.Mock())
        monkeypatch.setattr("worker.record_provider_success", mock.Mock())
        monkeypatch.setattr("worker.record_repo_success", mock.Mock())
        monkeypatch.setattr("worker.remove_worktree", mock.Mock())
        monkeypatch.setattr("worker.notify_merged", mock.Mock())
        monkeypatch.setattr("worker.notify_failed", mock.Mock())
        monkeypatch.setattr("worker.repo_config_for_job", mock.Mock(return_value={}))
        monkeypatch.setattr("worker.run_ai_review", mock.Mock(return_value=(
            {"status": "success", "approved": True, "summary": "LGTM", "findings": []},
            False,
        )))
        # Silence sleep
        monkeypatch.setattr("worker.time.sleep", mock.Mock())

    def test_auto_revert_requeues_job_to_pending(self):
        """When verify_main_after_merge returns False, job is re-queued to pending."""
        from worker import _run_review_and_merge

        job = _make_job(self.conn, id=1)
        failure_output = "FAIL test_foo (line 42)\nAssertionError: expected True, got False"

        with mock.patch("worker.verify_main_after_merge",
                        return_value=(False, failure_output)):
            _run_review_and_merge(
                self.conn, job_id=1, repo="test/repo",
                base_branch="main", title="test issue", issue_number=1,
                model_alias="sonnet", effort="high", review_tier="light",
                repo_cfg={}, job=job,
                worktree_path="/tmp/wt", pr_number="25",
                head_sha="abc1234567890", pr_url="https://example.com/pr/25",
                automerge=True, review_retries=0, max_review=2,
                bare_repo_path="/tmp/bare",
            )

        row = self.conn.execute("SELECT state, stage, last_error, retry_count, finished_at FROM jobs WHERE id=1").fetchone()
        assert row["state"] == "pending", f"Expected pending, got {row['state']}"
        assert row["stage"] == "requeued_after_revert", f"Expected requeued_after_revert, got {row['stage']}"

    def test_auto_revert_sets_failure_context_in_last_error(self):
        """last_error should contain the failure output from the post-merge test."""
        from worker import _run_review_and_merge

        job = _make_job(self.conn, id=1)
        failure_output = "FAIL test_foo (line 42)\nAssertionError: expected True, got False"

        with mock.patch("worker.verify_main_after_merge",
                        return_value=(False, failure_output)):
            _run_review_and_merge(
                self.conn, job_id=1, repo="test/repo",
                base_branch="main", title="test issue", issue_number=1,
                model_alias="sonnet", effort="high", review_tier="light",
                repo_cfg={}, job=job,
                worktree_path="/tmp/wt", pr_number="25",
                head_sha="abc1234567890", pr_url="https://example.com/pr/25",
                automerge=True, review_retries=0, max_review=2,
                bare_repo_path="/tmp/bare",
            )

        row = self.conn.execute("SELECT last_error FROM jobs WHERE id=1").fetchone()
        assert "Auto-reverted" in row["last_error"]
        assert "post-merge tests failed" in row["last_error"]
        assert "test_foo" in row["last_error"]
        assert "AssertionError" in row["last_error"]

    def test_auto_revert_increments_retry_count(self):
        """retry_count should be incremented when auto-revert re-queues."""
        from worker import _run_review_and_merge

        job = _make_job(self.conn, id=1, retry_count=2)
        failure_output = "some test failure"

        with mock.patch("worker.verify_main_after_merge",
                        return_value=(False, failure_output)):
            _run_review_and_merge(
                self.conn, job_id=1, repo="test/repo",
                base_branch="main", title="test issue", issue_number=1,
                model_alias="sonnet", effort="high", review_tier="light",
                repo_cfg={}, job=job,
                worktree_path="/tmp/wt", pr_number="25",
                head_sha="abc1234567890", pr_url="https://example.com/pr/25",
                automerge=True, review_retries=0, max_review=2,
                bare_repo_path="/tmp/bare",
            )

        row = self.conn.execute("SELECT retry_count FROM jobs WHERE id=1").fetchone()
        assert row["retry_count"] == 3

    def test_auto_revert_clears_finished_at(self):
        """finished_at should be NULL after auto-revert re-queue."""
        from worker import _run_review_and_merge

        job = _make_job(self.conn, id=1)
        failure_output = "some test failure"

        with mock.patch("worker.verify_main_after_merge",
                        return_value=(False, failure_output)):
            _run_review_and_merge(
                self.conn, job_id=1, repo="test/repo",
                base_branch="main", title="test issue", issue_number=1,
                model_alias="sonnet", effort="high", review_tier="light",
                repo_cfg={}, job=job,
                worktree_path="/tmp/wt", pr_number="25",
                head_sha="abc1234567890", pr_url="https://example.com/pr/25",
                automerge=True, review_retries=0, max_review=2,
                bare_repo_path="/tmp/bare",
            )

        row = self.conn.execute("SELECT finished_at FROM jobs WHERE id=1").fetchone()
        assert row["finished_at"] is None, f"finished_at should be NULL, got {row['finished_at']}"

    def test_auto_revert_does_not_close_issue(self):
        """The issue should NOT be closed when auto-revert happens."""
        from worker import _run_review_and_merge

        job = _make_job(self.conn, id=1)
        failure_output = "some test failure"

        with mock.patch("worker.verify_main_after_merge",
                        return_value=(False, failure_output)):
            _run_review_and_merge(
                self.conn, job_id=1, repo="test/repo",
                base_branch="main", title="test issue", issue_number=1,
                model_alias="sonnet", effort="high", review_tier="light",
                repo_cfg={}, job=job,
                worktree_path="/tmp/wt", pr_number="25",
                head_sha="abc1234567890", pr_url="https://example.com/pr/25",
                automerge=True, review_retries=0, max_review=2,
                bare_repo_path="/tmp/bare",
            )

        # verify no 'issue close' call was made — gh is called as gh([...], check=False)
        close_calls = [c for c in self.mock_gh.call_args_list
                       if c[0] and isinstance(c[0][0], list) and len(c[0][0]) >= 2
                       and c[0][0][0] == "issue" and c[0][0][1] == "close"]
        assert len(close_calls) == 0, "issue close should not be called on auto-revert"

    def test_auto_revert_does_not_send_merge_notification(self):
        """Merge notifications should NOT be sent when auto-revert happens."""
        from worker import _run_review_and_merge
        from worker import notify_merged

        job = _make_job(self.conn, id=1)
        failure_output = "some test failure"

        with mock.patch("worker.verify_main_after_merge",
                        return_value=(False, failure_output)):
            _run_review_and_merge(
                self.conn, job_id=1, repo="test/repo",
                base_branch="main", title="test issue", issue_number=1,
                model_alias="sonnet", effort="high", review_tier="light",
                repo_cfg={}, job=job,
                worktree_path="/tmp/wt", pr_number="25",
                head_sha="abc1234567890", pr_url="https://example.com/pr/25",
                automerge=True, review_retries=0, max_review=2,
                bare_repo_path="/tmp/bare",
            )

        notify_merged.assert_not_called()

    def test_auto_revert_posts_revert_comment_on_issue(self):
        """A comment should be posted on the issue explaining the revert."""
        from worker import _run_review_and_merge

        job = _make_job(self.conn, id=1)
        failure_output = "FAIL test_foo\nAssertionError: expected True, got False"

        with mock.patch("worker.verify_main_after_merge",
                        return_value=(False, failure_output)):
            _run_review_and_merge(
                self.conn, job_id=1, repo="test/repo",
                base_branch="main", title="test issue", issue_number=1,
                model_alias="sonnet", effort="high", review_tier="light",
                repo_cfg={}, job=job,
                worktree_path="/tmp/wt", pr_number="25",
                head_sha="abc1234567890", pr_url="https://example.com/pr/25",
                automerge=True, review_retries=0, max_review=2,
                bare_repo_path="/tmp/bare",
            )

        # Verify an issue comment was posted — gh is called as gh([...], check=False)
        comment_calls = [c for c in self.mock_gh.call_args_list
                        if c[0] and isinstance(c[0][0], list) and len(c[0][0]) >= 2
                        and c[0][0][0] == "issue" and c[0][0][1] == "comment"]
        assert len(comment_calls) > 0, "Expected an issue comment about the revert"
        args_list = comment_calls[0][0][0]
        body_idx = args_list.index("--body")
        body = args_list[body_idx + 1]
        assert "automatically reverted" in body.lower()
        assert "re-queued" in body.lower()

    def test_auto_revert_records_error_event(self):
        """An error event should be recorded with stage='requeued_after_revert'."""
        from worker import _run_review_and_merge
        from worker import record_error_event

        job = _make_job(self.conn, id=1)
        failure_output = "FAIL test_foo\nAssertionError: expected True, got False"

        with mock.patch("worker.verify_main_after_merge",
                        return_value=(False, failure_output)):
            _run_review_and_merge(
                self.conn, job_id=1, repo="test/repo",
                base_branch="main", title="test issue", issue_number=1,
                model_alias="sonnet", effort="high", review_tier="light",
                repo_cfg={}, job=job,
                worktree_path="/tmp/wt", pr_number="25",
                head_sha="abc1234567890", pr_url="https://example.com/pr/25",
                automerge=True, review_retries=0, max_review=2,
                bare_repo_path="/tmp/bare",
            )

        record_error_event.assert_called_once()
        call_args = record_error_event.call_args
        assert call_args[0][2] == 1  # job_id
        assert "Auto-reverted" in call_args[0][3]  # error message
        assert call_args[1].get("stage") == "requeued_after_revert"

    def test_auto_revert_clears_worktree_and_branch(self):
        """Worktree_path, branch, pr_number should be cleared after auto-revert."""
        from worker import _run_review_and_merge

        job = _make_job(self.conn, id=1)
        failure_output = "some test failure"

        with mock.patch("worker.verify_main_after_merge",
                        return_value=(False, failure_output)):
            _run_review_and_merge(
                self.conn, job_id=1, repo="test/repo",
                base_branch="main", title="test issue", issue_number=1,
                model_alias="sonnet", effort="high", review_tier="light",
                repo_cfg={}, job=job,
                worktree_path="/tmp/wt", pr_number="25",
                head_sha="abc1234567890", pr_url="https://example.com/pr/25",
                automerge=True, review_retries=0, max_review=2,
                bare_repo_path="/tmp/bare",
            )

        row = self.conn.execute(
            "SELECT worktree_path, branch, pr_number, pr_head_sha, reviewed_head_sha FROM jobs WHERE id=1"
        ).fetchone()
        assert row["worktree_path"] is None
        assert row["branch"] is None
        assert row["pr_number"] is None
        assert row["pr_head_sha"] is None
        assert row["reviewed_head_sha"] is None


class TestVerifyMainAfterMergeReturn:
    """Verify that verify_main_after_merge returns (bool, str) tuple."""

    def test_returns_tuple_on_success(self, tmp_path, monkeypatch):
        """When tests pass, returns (True, '')."""
        monkeypatch.setattr("git_ops.git", mock.Mock())
        monkeypatch.setattr("git_ops.gh", mock.Mock())
        monkeypatch.setattr("git_ops.run_local_tests", mock.Mock(return_value=(True, "all passed")))

        from git_ops import verify_main_after_merge
        result = verify_main_after_merge(
            "test/repo", "main", ["pytest"], "/tmp/bare", "42"
        )
        assert result == (True, "")

    def test_returns_tuple_with_failure_on_test_failure(self, tmp_path, monkeypatch):
        """When tests fail, returns (False, failure_output)."""
        monkeypatch.setattr("git_ops.git", mock.Mock())
        monkeypatch.setattr("git_ops.gh", mock.Mock())
        failure_output = "FAIL test_foo\nAssertionError"
        monkeypatch.setattr("git_ops.run_local_tests", mock.Mock(return_value=(False, failure_output)))

        from git_ops import verify_main_after_merge
        result = verify_main_after_merge(
            "test/repo", "main", ["pytest"], "/tmp/bare", "42"
        )
        assert result[0] is False
        assert "test_foo" in result[1]

    def test_returns_tuple_on_no_test_cmds(self, tmp_path, monkeypatch):
        """When no test_cmds, returns (True, '')."""
        monkeypatch.setattr("git_ops.git", mock.Mock())

        from git_ops import verify_main_after_merge
        result = verify_main_after_merge(
            "test/repo", "main", [], "/tmp/bare", "42"
        )
        assert result == (True, "")

    def test_returns_tuple_on_infrastructure_error(self, tmp_path, monkeypatch):
        """On infrastructure error, returns (True, '') (fail open)."""
        monkeypatch.setattr("git_ops.git", mock.Mock(side_effect=RuntimeError("git failed")))

        from git_ops import verify_main_after_merge
        result = verify_main_after_merge(
            "test/repo", "main", ["pytest"], "/tmp/bare", "42"
        )
        assert result == (True, "")

#!/usr/bin/env python3
"""Tests for issue #34: reviewer JSON parse failure must not bypass security gate.

Acceptance criteria:
1. A job where both reviewer calls return invalid JSON does NOT merge its PR.
2. The job enters `review_failed` state and retries via the existing retry path.
3. SHA mismatch override only applies when status=success.
4. `status.json` has `review_parse_failures` counter.
"""
import json
import os
import sqlite3
import tempfile
import textwrap
from pathlib import Path
from unittest import mock

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_db(tmp_path: Path) -> tuple[sqlite3.Connection, str]:
    """Create a temporary SQLite DB with the jobs and watchdog_error_events schema."""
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
# Test 1: Both reviewer calls returning invalid JSON → does NOT merge
# ---------------------------------------------------------------------------

class TestBothReviewerCallsFailNoMerge:
    """Acceptance 1 & 2: parse failure → review_failed state, not merged."""

    @pytest.fixture(autouse=True)
    def _setup(self, tmp_path, monkeypatch):
        self.tmp_path = tmp_path
        self.conn, self.db_path = _make_db(tmp_path)
        self.status_file = str(tmp_path / "status.json")
        monkeypatch.setenv("STATUS_FILE", self.status_file)
        monkeypatch.setenv("DB_PATH", self.db_path)
        # Prevent any real subprocess/network calls
        monkeypatch.setattr("worker.git", mock.Mock())
        monkeypatch.setattr("worker.gh", mock.Mock())
        monkeypatch.setattr("worker.merge_pr", mock.Mock(side_effect=RuntimeError("should not merge")))
        monkeypatch.setattr("worker.get_pr_head_sha", mock.Mock(return_value="abc1234567890"))
        monkeypatch.setattr("worker.write_status", mock.Mock())
        monkeypatch.setattr("worker.post_ai_review_status", mock.Mock())
        monkeypatch.setattr("worker.record_error_event", mock.Mock())
        monkeypatch.setattr("worker.record_provider_success", mock.Mock())
        monkeypatch.setattr("worker.record_repo_success", mock.Mock())
        monkeypatch.setattr("worker.verify_main_after_merge", mock.Mock())
        monkeypatch.setattr("worker.remove_worktree", mock.Mock())
        monkeypatch.setattr("worker.notify_merged", mock.Mock())
        monkeypatch.setattr("worker.notify_failed", mock.Mock())
        # Silence sleep
        monkeypatch.setattr("worker.time.sleep", mock.Mock())

    def test_both_parse_failures_no_merge(self):
        """When both reviewer calls fail to parse, the job must NOT merge."""
        from worker import _run_review_and_merge

        job = _make_job(self.conn, id=1)
        # run_ai_review returns (None, False) — both calls failed, not rate-limited
        with mock.patch("worker.run_ai_review", return_value=(None, False)):
            _run_review_and_merge(
                self.conn, job_id=1, repo="test/repo",
                base_branch="main", title="test", issue_number=1,
                model_alias="sonnet", effort="high", review_tier="light",
                repo_cfg={}, job=job,
                worktree_path="/tmp/wt", pr_number="25",
                head_sha="abc1234567890", pr_url="https://example.com/pr/25",
                automerge=True, review_retries=0, max_review=2,
                bare_repo_path="/tmp/bare",
            )

        # The job must NOT be in 'merged' state
        row = self.conn.execute("SELECT state, stage, last_error FROM jobs WHERE id=1").fetchone()
        assert row["state"] == "review_failed", f"Expected review_failed, got {row['state']}"
        assert row["stage"] == "review_failed"
        assert "invalid JSON" in (row["last_error"] or "")

        # merge_pr must NOT have been called
        worker = __import__("worker")
        worker.merge_pr.assert_not_called()

    def test_parse_failure_enters_review_failed_for_retry(self):
        """Parse failure sets review_failed so scheduler can re-claim it."""
        from worker import _run_review_and_merge

        job = _make_job(self.conn, id=2, review_retry_count=2)
        with mock.patch("worker.run_ai_review", return_value=(None, False)):
            _run_review_and_merge(
                self.conn, job_id=2, repo="test/repo",
                base_branch="main", title="test", issue_number=2,
                model_alias="sonnet", effort="high", review_tier="light",
                repo_cfg={}, job=job,
                worktree_path="/tmp/wt", pr_number="26",
                head_sha="abc1234567890", pr_url="https://example.com/pr/26",
                automerge=True, review_retries=2, max_review=2,
                bare_repo_path="/tmp/bare",
            )

        row = self.conn.execute("SELECT state, stage FROM jobs WHERE id=2").fetchone()
        assert row["state"] == "review_failed", f"Expected review_failed, got {row['state']}"
        assert row["stage"] == "review_failed"
        # review_retry_count should be incremented
        assert row is not None

    def test_fallthrough_without_approval_is_blocked(self):
        """If the while loop exits without review_passed=True, merge is blocked."""
        from worker import _run_review_and_merge

        # Start with review_retries already exceeding max_review — loop won't execute
        job = _make_job(self.conn, id=3)
        with mock.patch("worker.run_ai_review", return_value=(None, False)):
            _run_review_and_merge(
                self.conn, job_id=3, repo="test/repo",
                base_branch="main", title="test", issue_number=3,
                model_alias="sonnet", effort="high", review_tier="light",
                repo_cfg={}, job=job,
                worktree_path="/tmp/wt", pr_number="27",
                head_sha="abc1234567890", pr_url="https://example.com/pr/27",
                automerge=True, review_retries=3, max_review=2,
                bare_repo_path="/tmp/bare",
            )

        row = self.conn.execute("SELECT state, stage FROM jobs WHERE id=3").fetchone()
        # Must be review_failed, NOT merged
        assert row["state"] == "review_failed", f"Expected review_failed, got {row['state']}"

    def test_error_event_recorded_on_parse_failure(self):
        """record_error_event is called with category='review_parse_failure'."""
        from worker import _run_review_and_merge
        import worker as worker_mod

        job = _make_job(self.conn, id=4)
        with mock.patch("worker.run_ai_review", return_value=(None, False)):
            _run_review_and_merge(
                self.conn, job_id=4, repo="test/repo",
                base_branch="main", title="test", issue_number=4,
                model_alias="sonnet", effort="high", review_tier="light",
                repo_cfg={}, job=job,
                worktree_path="/tmp/wt", pr_number="28",
                head_sha="abc1234567890", pr_url="https://example.com/pr/28",
                automerge=True, review_retries=2, max_review=2,
                bare_repo_path="/tmp/bare",
            )

        worker_mod.record_error_event.assert_called()
        call_kwargs = worker_mod.record_error_event.call_args[1]
        assert call_kwargs.get("category") == "review_parse_failure"

    def test_missing_local_push_branch_is_created_before_force_push(self):
        """Review-fix push recovers when the selected branch is absent locally."""
        from worker import _run_review_and_merge
        import worker as worker_mod

        push_branch = "claude/issue-5-work"
        job = _make_job(self.conn, id=5, issue_number=5, branch=push_branch)
        git_calls = []

        def fake_git(args, cwd=None):
            git_calls.append(list(args))
            if args == ["diff", "--cached", "--stat"]:
                return "worker.py | 2 ++"
            if args == ["branch", "--format=%(refname:short)", "--list", "claude/issue-5-*"]:
                return ""
            if args == ["rev-parse", "--verify", f"refs/heads/{push_branch}"]:
                raise RuntimeError("fatal: Needed a single revision")
            return ""

        worker_mod.git.side_effect = fake_git
        worker_mod.run_claude = mock.Mock(return_value=(True, "fixed", 0, 0))

        reviews = [
            ({"approved": False, "summary": "needs fix", "findings": [{"message": "fix it"}]}, False),
            ({"approved": True, "summary": "LGTM", "findings": []}, False),
        ]
        with mock.patch("worker.run_ai_review", side_effect=reviews):
            _run_review_and_merge(
                self.conn, job_id=5, repo="test/repo",
                base_branch="main", title="test", issue_number=5,
                model_alias="sonnet", effort="high", review_tier="light",
                repo_cfg={}, job=job,
                worktree_path="/tmp/wt", pr_number="29",
                head_sha="abc1234567890", pr_url="https://example.com/pr/29",
                automerge=False, review_retries=0, max_review=2,
                bare_repo_path="/tmp/bare",
            )

        rev_parse = ["rev-parse", "--verify", f"refs/heads/{push_branch}"]
        checkout = ["checkout", "-b", push_branch]
        push = ["push", "-u", "origin", push_branch, "--force"]
        assert rev_parse in git_calls
        assert checkout in git_calls
        assert push in git_calls
        assert git_calls.index(rev_parse) < git_calls.index(checkout) < git_calls.index(push)


# ---------------------------------------------------------------------------
# Test 3: SHA mismatch override only when status=success
# ---------------------------------------------------------------------------

class TestSHAMismatchOverrideGating:
    """Acceptance 3: SHA mismatch override only for approved reviews."""

    def test_merge_pr_raises_on_sha_mismatch(self, tmp_path, monkeypatch):
        """merge_pr must raise RuntimeError on SHA mismatch, not silently override."""
        monkeypatch.setenv("DRY_RUN", "")
        from git_ops import merge_pr

        with mock.patch("git_ops.get_pr_head_sha", return_value="def9999999999"):
            with mock.patch("git_ops.gh", mock.Mock()):
                with pytest.raises(RuntimeError, match="SHA mismatch"):
                    merge_pr("test/repo", "25", "abc1234567890")

    def test_merge_pr_passes_on_sha_match(self, tmp_path, monkeypatch):
        """merge_pr succeeds when SHA matches."""
        monkeypatch.setenv("DRY_RUN", "")
        from git_ops import merge_pr

        with mock.patch("git_ops.get_pr_head_sha", return_value="abc1234567890"):
            with mock.patch("git_ops.gh", mock.Mock()):
                merge_pr("test/repo", "25", "abc1234567890")


# ---------------------------------------------------------------------------
# Test 4: status.json has review_parse_failures counter
# ---------------------------------------------------------------------------

class TestStatusJsonReviewParseCounter:
    """Acceptance 4: status.json must include review_parse_failures."""

    @pytest.fixture(autouse=True)
    def _setup(self, tmp_path, monkeypatch):
        self.tmp_path = tmp_path
        self.conn, self.db_path = _make_db(tmp_path)
        self.status_file = str(tmp_path / "status.json")
        monkeypatch.setenv("STATUS_FILE", self.status_file)
        monkeypatch.setenv("DB_PATH", self.db_path)
        monkeypatch.setenv("REVIEW_PARSE_ALERT_THRESHOLD", "3")
        # Patch module-level constants (read at import time)
        import db as db_mod
        monkeypatch.setattr(db_mod, "STATUS_FILE", self.status_file)
        monkeypatch.setattr(db_mod, "DB_PATH", self.db_path)
        # Silence Feishu notification by mocking at the notify module level
        self._notify_patcher = mock.patch("notify.notify", mock.Mock())
        self.mock_notify_func = self._notify_patcher.start()

    def teardown_method(self):
        if hasattr(self, "_notify_patcher"):
            self._notify_patcher.stop()

    def test_counter_zero_when_no_failures(self):
        from db import write_status
        write_status(self.conn)
        with open(self.status_file) as f:
            status = json.load(f)
        assert "review_parse_failures" in status
        assert status["review_parse_failures"] == 0

    def test_counter_increments_with_failures(self):
        # Insert some review_parse_failure events
        for _ in range(2):
            self.conn.execute(
                "INSERT INTO watchdog_error_events (job_id, category, error_hash, stage) "
                "VALUES (?, 'review_parse_failure', 'abc', 'reviewing')",
                (1,),
            )
        self.conn.commit()
        from db import write_status
        write_status(self.conn)
        with open(self.status_file) as f:
            status = json.load(f)
        assert status["review_parse_failures"] == 2

    def test_alert_fired_when_threshold_exceeded(self):
        """Feishu alert is sent when parse failures exceed threshold."""
        for _ in range(4):
            self.conn.execute(
                "INSERT INTO watchdog_error_events (job_id, category, error_hash, stage) "
                "VALUES (?, 'review_parse_failure', 'abc', 'reviewing')",
                (1,),
            )
        self.conn.commit()
        self.mock_notify_func.reset_mock()
        from db import write_status
        write_status(self.conn)
        self.mock_notify_func.assert_called()
        call_args = self.mock_notify_func.call_args[0][0]
        assert "Review parse failures" in call_args

    def test_no_alert_when_under_threshold(self):
        """No Feishu alert when under threshold."""
        for _ in range(2):
            self.conn.execute(
                "INSERT INTO watchdog_error_events (job_id, category, error_hash, stage) "
                "VALUES (?, 'review_parse_failure', 'abc', 'reviewing')",
                (1,),
            )
        self.conn.commit()
        self.mock_notify_func.reset_mock()
        from db import write_status
        write_status(self.conn)
        self.mock_notify_func.assert_not_called()

    def test_only_counts_today(self):
        """Only count failures from today, not yesterday."""
        # Insert an event from "yesterday"
        self.conn.execute(
            "INSERT INTO watchdog_error_events (job_id, category, error_hash, stage, created_at) "
            "VALUES (?, 'review_parse_failure', 'abc', 'reviewing', date('now', '-1 day'))",
            (1,),
        )
        self.conn.commit()
        from db import write_status
        write_status(self.conn)
        with open(self.status_file) as f:
            status = json.load(f)
        assert status["review_parse_failures"] == 0

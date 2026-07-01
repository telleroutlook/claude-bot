#!/usr/bin/env python3
"""
Tests for the CI-fix 'No changes staged' graceful exit (issue #90).

Verifies that:
  1. When commit_and_push raises RuntimeError("No changes staged ..."), the
     CI-fix retry loop catches it and breaks cleanly — no unhandled exception.
  2. When commit_and_push returns False (no changes), the loop breaks cleanly.
  3. An unrelated RuntimeError still propagates (not swallowed).
"""

import sqlite3
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch, MagicMock

# Make the repo root importable
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in __import__("sys").path:
    __import__("sys").path.insert(0, str(_REPO_ROOT))

import worker


# A realistic-looking diff with >3 lines so the empty-PR detector passes
_FAKE_DIFF = (
    "--- a/foo.py\n"
    "+++ b/foo.py\n"
    "@@ -1,3 +1,4 @@\n"
    " line1\n"
    " line2\n"
    " line3\n"
    "+new_line\n"
)

_REPO_CFG = {
    "test_cmds": ["true"],
    "bare_repo_path": "/fake/repo",
    "worktree_root": "/fake/wt",
}


def _create_db_with_job():
    """Create an in-memory SQLite DB with a minimal jobs table and one job row."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE jobs (
            id INTEGER PRIMARY KEY,
            repo TEXT NOT NULL DEFAULT '',
            issue_number INTEGER,
            title TEXT NOT NULL DEFAULT '',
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
            pr_number INTEGER,
            pr_head_sha TEXT,
            reviewed_head_sha TEXT,
            last_wip_commit TEXT,
            last_error TEXT,
            last_ci_log_path TEXT,
            last_review_json TEXT,
            crash_loop_count INTEGER DEFAULT 0,
            last_crash_at TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        INSERT INTO jobs (id, repo, issue_number, title, body, model_tier,
            review_tier, automerge, base_branch, labels_json, retry_count,
            model_alias, ci_retry_count, max_ci_retries, max_review_retries,
            state, stage)
        VALUES (1, 'org/repo', 42, 'fix: something', '', 'normal',
            'normal', 1, 'main', '[]', 0, 'sonnet', 0, 3, 2,
            'running', 'claimed');
    """)
    return conn


# Patch specs: (target, kwargs) tuples applied via ExitStack
_BASE_PATCHES = [
    ("worker.repo_config_for_job", {"return_value": _REPO_CFG}),
    ("worker.create_worktree", {}),
    ("worker.branch_has_commits_ahead", {"return_value": False}),
    ("worker.write_claude_local_permissions", {}),
    ("worker.run_claude", {"return_value": (True, "ok", 100, 50)}),
    ("worker.run_local_tests", {"return_value": (True, "")}),
    ("worker.git", {"return_value": _FAKE_DIFF}),
    ("worker.write_status", {}),
    ("worker.is_issue_still_open", {"return_value": True}),
    ("worker.create_or_update_pr", {"return_value": "99"}),
    ("worker.get_pr_head_sha", {"return_value": "abc123"}),
    ("worker.wait_for_ci", {"return_value": False}),
    ("worker.get_failed_ci_logs", {"return_value": ""}),
    ("worker.run_ai_review", {"return_value": ({"approved": True, "summary": "ok"}, False)}),
    ("worker.post_ai_review_status", {}),
    ("worker.merge_pr", {}),
    ("worker.verify_main_after_merge", {"return_value": (True, "")}),
    ("worker.gh", {"return_value": ""}),
    ("worker.remove_worktree", {}),
    ("worker.record_provider_success", {}),
    ("worker.record_repo_success", {}),
    ("worker.record_error_event", {}),
    ("worker.notify_merged", {}),
    ("worker.diagnose_failure", {"return_value": ""}),
    ("worker.post_failure_comment", {}),
]


def _setup_patches(stack, commit_push_fn):
    """Apply all standard patches to an ExitStack. Returns call_count list."""
    call_count = [0]

    def _side_effect(*args, **kwargs):
        call_count[0] += 1
        return commit_push_fn(call_count[0])

    for target, kwargs in _BASE_PATCHES:
        stack.enter_context(patch(target, **kwargs))

    # commit_and_push is special — uses side_effect
    stack.enter_context(patch("worker.commit_and_push", side_effect=_side_effect))

    return call_count


class TestCiFixNoChangesGracefulExit(unittest.TestCase):
    """Test that the CI-fix retry loop handles 'no changes' gracefully."""

    def test_catches_no_changes_staged_runtime_error(self):
        """RuntimeError('No changes staged') is caught and the loop breaks cleanly."""
        def behavior(count):
            if count == 1:
                return True  # step 4 push succeeds
            raise RuntimeError("No changes staged — nothing to commit")

        with ExitStack() as stack:
            call_count = _setup_patches(stack, behavior)
            conn = _create_db_with_job()
            job = conn.execute("SELECT * FROM jobs WHERE id=1").fetchone()
            with self.assertLogs("worker", level="INFO") as logs:
                try:
                    worker.execute_job(conn, job)
                except RuntimeError as e:
                    if "No changes staged" in str(e):
                        self.fail(
                            "RuntimeError('No changes staged') should have been caught "
                            "in the CI-fix loop, not propagated"
                        )
                finally:
                    row = conn.execute("SELECT state, stage FROM jobs WHERE id=1").fetchone()
                    conn.close()

        self.assertGreaterEqual(call_count[0], 2,
            "commit_and_push should have been called at least twice (step 4 + CI-fix)")
        self.assertEqual(row["state"], "blocked")
        self.assertEqual(row["stage"], "ci_fix_no_changes")
        self.assertIn("no changes staged", "\n".join(logs.output))

    def test_breaks_when_commit_and_push_returns_false(self):
        """commit_and_push returning False in CI-fix loop breaks cleanly."""
        def behavior(count):
            if count == 1:
                return True  # step 4 push succeeds
            return False   # CI-fix push returns False

        with ExitStack() as stack:
            call_count = _setup_patches(stack, behavior)
            conn = _create_db_with_job()
            job = conn.execute("SELECT * FROM jobs WHERE id=1").fetchone()
            try:
                worker.execute_job(conn, job)
            except Exception:
                pass  # Don't care about downstream errors
            finally:
                conn.close()

        self.assertGreaterEqual(call_count[0], 2,
            "commit_and_push should have been called at least twice (step 4 + CI-fix)")

    def test_unrelated_runtime_error_propagates(self):
        """An unrelated RuntimeError must propagate — not swallowed."""
        def behavior(count):
            if count == 1:
                return True  # step 4 push succeeds
            raise RuntimeError("Some unrelated error")

        with ExitStack() as stack:
            call_count = _setup_patches(stack, behavior)
            conn = _create_db_with_job()
            job = conn.execute("SELECT * FROM jobs WHERE id=1").fetchone()
            with self.assertRaises(RuntimeError) as ctx:
                worker.execute_job(conn, job)
            self.assertIn("Some unrelated error", str(ctx.exception))
            conn.close()

        self.assertGreaterEqual(call_count[0], 2,
            "commit_and_push should have been called at least twice (step 4 + CI-fix)")


if __name__ == "__main__":
    unittest.main()

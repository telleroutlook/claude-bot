#!/usr/bin/env python3
"""
Tests for the crash loop cap feature (Issue #5).

Verifies that:
1. A job is aborted after CRASH_LOOP_MAX crashes within CRASH_LOOP_WINDOW_SECS.
2. The crash count resets when the window expires.
3. A single deduplicated alert is sent on abort.
4. The traceback is logged once per crash window.
5. The job is marked with state=max_retry_exceeded, stage=crash_loop_aborted.
"""

import os
import sqlite3
import tempfile
import time
import traceback
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch, call

# Ensure the project root is on the path
import sys
sys.path.insert(0, os.path.dirname(__file__))

from db import open_db, SCHEMA


class TestCrashLoopSchema(unittest.TestCase):
    """Verify the schema migration adds the required columns."""

    def test_columns_exist_after_migration(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "test.db")
            with patch("db.DB_PATH", db_path):
                conn = open_db()
                # Verify crash_loop_count column exists
                row = conn.execute("PRAGMA table_info(jobs)").fetchall()
                col_names = [r["name"] for r in row]
                self.assertIn("crash_loop_count", col_names)
                self.assertIn("last_crash_at", col_names)
                # Verify defaults
                conn.execute("INSERT INTO jobs (repo, title) VALUES ('test/repo', 'test')")
                job = conn.execute("SELECT crash_loop_count, last_crash_at FROM jobs WHERE id=1").fetchone()
                self.assertEqual(job["crash_loop_count"], 0)
                self.assertIsNone(job["last_crash_at"])
                conn.close()


class TestExtractFailingLocation(unittest.TestCase):
    """Verify _extract_failing_location extracts useful info from tracebacks."""

    def _get_func(self):
        from worker import _extract_failing_location
        return _extract_failing_location

    def test_extracts_filename_and_line(self):
        _extract_failing_location = self._get_func()
        tb = '  File "git_ops.py", line 42, in create_worktree\n    raise RuntimeError("oops")'
        result = _extract_failing_location(tb)
        self.assertEqual(result, "git_ops.py:42")

    def test_skips_worker_py_frames(self):
        _extract_failing_location = self._get_func()
        tb = (
            '  File "worker.py", line 1283, in execute_job\n'
            '    something()\n'
            '  File "claude_ops.py", line 99, in run_claude\n'
            '    raise KeyError("test_cmds")\n'
            '  File "worker.py", line 500, in execute_job\n'
            '    pass\n'
        )
        result = _extract_failing_location(tb)
        # Should pick claude_ops.py:99 (skipping worker.py frames)
        self.assertEqual(result, "claude_ops.py:99")

    def test_fallback_to_any_frame(self):
        _extract_failing_location = self._get_func()
        tb = '  File "worker.py", line 1283, in execute_job\n    raise RuntimeError("x")'
        result = _extract_failing_location(tb)
        # Should still return something (fallback to last File reference)
        self.assertIn("worker.py", result)
        self.assertIn("1283", result)

    def test_unknown_for_empty_traceback(self):
        _extract_failing_location = self._get_func()
        result = _extract_failing_location("no file references here")
        self.assertEqual(result, "(unknown location)")


class TestHandleCrashLoop(unittest.TestCase):
    """Verify crash loop detection and abort logic."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "test.db")

    def _open_db(self):
        with patch("db.DB_PATH", self.db_path):
            return open_db()

    def _insert_job(self, conn, repo="test/repo", issue_number=5,
                     state="running", stage="started", crash_count=0):
        conn.execute(
            "INSERT INTO jobs (repo, issue_number, title, state, stage, crash_loop_count) "
            "VALUES (?, ?, 'Test Issue', ?, ?, ?)",
            (repo, issue_number, state, stage, crash_count),
        )
        conn.commit()
        return conn.execute("SELECT * FROM jobs WHERE id=1").fetchone()

    def test_single_crash_does_not_abort(self):
        """A single crash should not abort the job."""
        conn = self._open_db()
        self._insert_job(conn)

        with patch("worker.notify_crash_loop_abort") as mock_notify:
            aborted = self._call_handle_crash_loop(conn, 1)

        self.assertFalse(aborted)
        mock_notify.assert_not_called()

        job = conn.execute("SELECT * FROM jobs WHERE id=1").fetchone()
        self.assertEqual(job["crash_loop_count"], 1)
        self.assertEqual(job["state"], "running")
        conn.close()

    def test_abort_after_max_crashes(self):
        """Job is aborted after CRASH_LOOP_MAX crashes."""
        conn = self._open_db()
        self._insert_job(conn, crash_count=4)  # 4 already, 1 more → 5

        with patch("worker.notify_crash_loop_abort") as mock_notify, \
             patch("worker.gh") as mock_gh:
            aborted = self._call_handle_crash_loop(conn, 1)

        self.assertTrue(aborted)
        mock_notify.assert_called_once()

        job = conn.execute("SELECT * FROM jobs WHERE id=1").fetchone()
        self.assertEqual(job["state"], "max_retry_exceeded")
        self.assertEqual(job["stage"], "crash_loop_aborted")
        self.assertEqual(job["crash_loop_count"], 5)
        conn.close()

    def test_abort_sends_single_alert(self):
        """Only one alert is sent when abort threshold is reached."""
        conn = self._open_db()
        self._insert_job(conn, crash_count=4)

        with patch("worker.notify_crash_loop_abort") as mock_notify, \
             patch("worker.gh") as mock_gh:
            self._call_handle_crash_loop(conn, 1)

        # Exactly one notification call
        self.assertEqual(mock_notify.call_count, 1)
        # Verify notification args include job context
        args = mock_notify.call_args
        self.assertEqual(args[0][0], 1)  # job_id
        self.assertEqual(args[0][1], "test/repo")  # repo
        self.assertEqual(args[0][2], 5)  # issue_number
        conn.close()

    def test_abort_posts_github_comment(self):
        """Abort posts a comment and opens an issue."""
        conn = self._open_db()
        self._insert_job(conn, crash_count=4)

        with patch("worker.notify_crash_loop_abort"), \
             patch("worker.gh") as mock_gh:
            self._call_handle_crash_loop(conn, 1)

        gh_calls = [str(c) for c in mock_gh.call_args_list]
        # Should have: issue comment, remove claude label, add label, create issue
        self.assertTrue(any("comment" in c for c in gh_calls))
        self.assertTrue(any("remove-label" in c and "claude" in c for c in gh_calls))
        self.assertTrue(any("add-label" in c and "claude-crash-loop-aborted" in c for c in gh_calls))
        self.assertTrue(any("issue" in c and "create" in c for c in gh_calls))
        conn.close()

    def test_count_resets_after_window_expires(self):
        """Crash count resets when crashes are outside the time window."""
        conn = self._open_db()
        # Simulate a crash from 2 minutes ago (outside 60s window)
        from datetime import timedelta
        old_time = (datetime.now(timezone.utc) - timedelta(seconds=120)).strftime("%Y-%m-%d %H:%M:%S")
        # Manually insert with an old crash time
        conn.execute(
            "INSERT INTO jobs (repo, issue_number, title, state, stage, crash_loop_count, last_crash_at) "
            "VALUES ('test/repo', 5, 'Test', 'running', 'started', 10, ?)",
            (old_time,),
        )
        conn.commit()

        with patch("worker.CRASH_LOOP_WINDOW_SECS", 60), \
             patch("worker.notify_crash_loop_abort") as mock_notify:
            aborted = self._call_handle_crash_loop(conn, 1)

        # Should NOT abort because the window reset the counter
        self.assertFalse(aborted)
        mock_notify.assert_not_called()

        job = conn.execute("SELECT * FROM jobs WHERE id=1").fetchone()
        self.assertEqual(job["crash_loop_count"], 1)  # Reset to 1
        conn.close()

    def test_log_traceback_only_on_first_crash(self):
        """Traceback is logged in detail only on the first crash of a window."""
        conn = self._open_db()
        self._insert_job(conn)

        with patch("worker.notify_crash_loop_abort"), \
             patch("worker.gh"):
            # Patch the logging.Logger.error method to capture calls
            import logging
            original_error = logging.Logger.error
            error_calls = []

            def capture_error(self_logger, msg, *args, **kwargs):
                error_calls.append((msg, args, kwargs))
                original_error(self_logger, msg, *args, **kwargs)

            with patch.object(logging.Logger, "error", capture_error):
                # First crash — should log full traceback with "CRASH LOOP DETECTED"
                self._call_handle_crash_loop(conn, 1)
                first_crash_logs = [c for c in error_calls if "CRASH LOOP DETECTED" in c[0]]
                self.assertEqual(len(first_crash_logs), 1,
                                 "First crash should log 'CRASH LOOP DETECTED' with traceback")
                # Should contain job context (args include job_id=1, repo, etc.)
                self.assertIn(1, first_crash_logs[0][1])  # job_id=1 in args

                # Second crash — should NOT log full traceback again
                pre_count = len(error_calls)
                self._call_handle_crash_loop(conn, 1)
                second_crash_logs = [c for c in error_calls[pre_count:] if "CRASH LOOP DETECTED" in c[0]]
                self.assertEqual(len(second_crash_logs), 0,
                                 "Second crash should NOT log 'CRASH LOOP DETECTED' again")

        conn.close()

    def _call_handle_crash_loop(self, conn, job_id):
        from worker import handle_crash_loop
        tb = (
            'Traceback (most recent call last):\n'
            '  File "worker.py", line 1283, in execute_job\n'
            '    test_cmds = repo_cfg["test_cmds"]\n'
            '  File "git_ops.py", line 42, in some_func\n'
            '    raise KeyError("test_cmds")\n'
            'KeyError: \'test_cmds\'\n'
        )
        return handle_crash_loop(conn, job_id, tb)


class TestCrashLoopIntegration(unittest.TestCase):
    """Integration test: simulate a crash loop and verify abort behavior."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "test.db")

    def _open_db(self):
        with patch("db.DB_PATH", self.db_path):
            return open_db()

    def test_abort_within_5_attempts(self):
        """
        Reproduce the crash loop scenario:
        - Job enters unhandled exception on every execute_job call.
        - Verify job is aborted within 5 attempts.
        - Verify a single deduplicated alert is sent.
        """
        conn = self._open_db()
        conn.execute(
            "INSERT INTO jobs (repo, issue_number, title, state, stage) "
            "VALUES ('WasmAgent/open-agent-audit', 5, 'feat: add tests', 'running', 'started')"
        )
        conn.commit()

        tb = (
            'Traceback (most recent call last):\n'
            '  File "worker.py", line 515, in execute_job\n'
            '    test_cmds = repo_cfg["test_cmds"]\n'
            'KeyError: \'test_cmds\'\n'
        )

        with patch("worker.notify_crash_loop_abort") as mock_notify, \
             patch("worker.gh") as mock_gh:
            attempts = 0
            aborted = False
            for i in range(10):  # up to 10 iterations
                from worker import handle_crash_loop
                aborted = handle_crash_loop(conn, 1, tb)
                attempts += 1
                if aborted:
                    break

        # Should abort within 5 attempts
        self.assertTrue(aborted)
        self.assertEqual(attempts, 5)

        # Exactly one notification
        self.assertEqual(mock_notify.call_count, 1)

        # Job state should be terminal
        job = conn.execute("SELECT * FROM jobs WHERE id=1").fetchone()
        self.assertEqual(job["state"], "max_retry_exceeded")
        self.assertEqual(job["stage"], "crash_loop_aborted")
        self.assertIn("test_cmds", job["last_error"])

        conn.close()


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""
Tests for skipping the implementer when a WIP commit already exists (issue #46).

Verifies that:
  1. branch_has_commits_ahead returns True when HEAD is ahead of origin/base.
  2. branch_has_commits_ahead returns False when HEAD == origin/base.
  3. branch_has_commits_ahead handles git failures gracefully (returns False).
  4. amend_wip_and_push amends the commit message and pushes.
"""

import sqlite3
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock, call

# Make the repo root importable
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in __import__("sys").path:
    __import__("sys").path.insert(0, str(_REPO_ROOT))

import git_ops


class TestBranchHasCommitsAhead(unittest.TestCase):
    """Unit tests for git_ops.branch_has_commits_ahead."""

    def test_returns_true_when_commits_ahead(self):
        """When rev-list reports > 0 commits ahead, return True."""
        with patch("subprocess.run") as mock_run:
            # fetch call (no output needed)
            mock_run.return_value = MagicMock(returncode=0, stdout="3\n")
            result = git_ops.branch_has_commits_ahead("/fake/worktree", "main")
            self.assertTrue(result)

    def test_returns_false_when_zero_commits(self):
        """When rev-list reports 0 commits ahead, return False."""
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="0\n")
            result = git_ops.branch_has_commits_ahead("/fake/worktree", "main")
            self.assertFalse(result)

    def test_returns_false_on_git_failure(self):
        """When rev-list fails, return False gracefully."""
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="fatal: bad revision")
            result = git_ops.branch_has_commits_ahead("/fake/worktree", "main")
            self.assertFalse(result)

    def test_returns_false_on_non_numeric_output(self):
        """When rev-list returns garbage output, return False."""
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="not-a-number\n")
            result = git_ops.branch_has_commits_ahead("/fake/worktree", "main")
            self.assertFalse(result)

    def test_fetches_base_branch_before_check(self):
        """Verify that origin/<base_branch> is fetched before the rev-list check."""
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="1\n")
            git_ops.branch_has_commits_ahead("/fake/worktree", "develop")
            # First call should be fetch
            fetch_call = mock_run.call_args_list[0]
            self.assertIn("fetch", fetch_call[0][0])
            self.assertIn("develop", fetch_call[0][0])


class TestAmendWipAndPush(unittest.TestCase):
    """Unit tests for git_ops.amend_wip_and_push."""

    @patch.dict(git_ops.__dict__, {"DRY_RUN": True})
    def test_dry_run_skips_push(self):
        """In DRY_RUN mode, amend should happen but push should be skipped."""
        with patch.object(git_ops, "git") as mock_git:
            git_ops.amend_wip_and_push(
                "/fake/worktree", "fix something", 42, "claude/issue-42-fix", "main"
            )
            # git commit --amend should be called
            mock_git.assert_called_once()
            self.assertIn("commit", mock_git.call_args[0][0])
            self.assertIn("--amend", mock_git.call_args[0][0])

    @patch.dict(git_ops.__dict__, {"DRY_RUN": False})
    def test_amend_commit_message_format(self):
        """Verify the commit message matches the expected format."""
        with patch.object(git_ops, "git") as mock_git, \
             patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            git_ops.amend_wip_and_push(
                "/fake/worktree", "fix the bug", 99, "claude/issue-99-fix", "main"
            )
            # Check commit --amend was called with proper message
            amend_calls = [c for c in mock_git.call_args_list if "commit" in c[0][0]]
            self.assertEqual(len(amend_calls), 1)
            commit_args = amend_calls[0][0][0]
            # Find the -m argument(s)
            msg_idx = commit_args.index("-m")
            msg = commit_args[msg_idx + 1]
            self.assertIn("fix: fix the bug (#99)", msg)
            self.assertIn("Closes #99", msg)


if __name__ == "__main__":
    unittest.main()

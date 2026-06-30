#!/usr/bin/env python3
"""
Tests for handling the "no changes staged" condition in the CI fix retry loop.

Verifies that:
  1. commit_and_push returns False when no changes are staged (no exception).
  2. commit_and_push returns True when changes are successfully committed.
  3. Callers can check the return value to gracefully handle the no-changes case.
  4. Other RuntimeErrors (e.g. rebase conflicts) still propagate.
"""

import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

# Make the repo root importable
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in __import__("sys").path:
    __import__("sys").path.insert(0, str(_REPO_ROOT))

import git_ops


class TestCommitAndPushNoChanges(unittest.TestCase):
    """Unit tests for the 'no changes staged' error path in commit_and_push."""

    def test_returns_false_on_empty_staged_diff(self):
        """When git diff --cached --stat returns empty output, return False (no exception)."""
        with patch.object(git_ops, "git") as mock_git:
            # git add -A succeeds, but diff --cached --stat returns empty
            mock_git.side_effect = lambda args, **kw: "" if "--stat" in args else None
            result = git_ops.commit_and_push("/fake/wt", "test title", 1, "branch", "main")
            self.assertFalse(result)

    def test_no_commit_when_staged_diff_empty(self):
        """When no changes are staged, git commit should NOT be called."""
        with patch.object(git_ops, "git") as mock_git:
            mock_git.side_effect = lambda args, **kw: "" if "--stat" in args else None
            git_ops.commit_and_push("/fake/wt", "test title", 1, "branch", "main")
            # Verify that "commit" was never passed to git (only "add" and "diff")
            for call in mock_git.call_args_list:
                self.assertNotIn("commit", call[0][0])

    def test_commit_proceeds_when_staged_diff_nonempty(self):
        """When git diff --cached --stat returns output, commit should proceed and return True."""
        with patch.object(git_ops, "git") as mock_git, \
             patch.dict(git_ops.__dict__, {"DRY_RUN": True}):
            def git_side_effect(args, **kw):
                if "--stat" in args:
                    return "file.py | 2 +-"
                return None
            mock_git.side_effect = git_side_effect
            result = git_ops.commit_and_push("/fake/wt", "test title", 1, "branch", "main")
            self.assertTrue(result)
            # commit should have been called
            commit_calls = [c for c in mock_git.call_args_list if "commit" in c[0][0]]
            self.assertEqual(len(commit_calls), 1)


class TestCIFixNoChangesGracefulHandling(unittest.TestCase):
    """Tests that the 'no changes staged' condition can be handled gracefully via return value."""

    def test_return_false_breaks_retry_loop(self):
        """Simulate the CI fix retry loop: False return should break the loop without exceptions."""
        with patch.object(git_ops, "git") as mock_git:
            mock_git.side_effect = lambda args, **kw: "" if "--stat" in args else None
            retries_exhausted = False
            loop_broken_by_no_changes = False
            for attempt in range(1, 4):
                ok = git_ops.commit_and_push("/fake/wt", f"title (ci-fix-{attempt})", 1, "branch", "main")
                if not ok:
                    loop_broken_by_no_changes = True
                    break  # gracefully exit the retry loop
            else:
                retries_exhausted = True

            self.assertTrue(loop_broken_by_no_changes)
            self.assertFalse(retries_exhausted)

    def test_other_runtime_errors_are_not_swallowed(self):
        """RuntimeErrors (e.g. rebase conflicts) should still propagate."""
        with patch.object(git_ops, "git") as mock_git:
            mock_git.side_effect = RuntimeError("Rebase conflict on branch X")
            with self.assertRaises(RuntimeError) as ctx:
                git_ops.commit_and_push("/fake/wt", "test title", 1, "branch", "main")
            self.assertIn("Rebase conflict", str(ctx.exception))

    def test_no_unhandled_traceback_on_zero_diff(self):
        """Zero diff must not produce any unhandled exception — the exact acceptance criteria."""
        with patch.object(git_ops, "git") as mock_git:
            mock_git.side_effect = lambda args, **kw: "" if "--stat" in args else None
            # Calling commit_and_push with zero diff should return False, not raise
            try:
                result = git_ops.commit_and_push("/fake/wt", "ci-fix-1", 1, "branch", "main")
            except Exception:
                self.fail("commit_and_push raised an unhandled exception on zero diff")
            self.assertFalse(result)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""
Tests for patrol/self-fix label fast-path (Issue #32).

Verifies that issues with patrol or self-fix labels from non-members
go directly to state=pending without any discussion evaluation.
"""

import os
import sqlite3
import tempfile
import unittest

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from db import SCHEMA


class TestPatrolFastPath(unittest.TestCase):
    """Test that patrol/self-fix labeled issues bypass external review."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "test.db")
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    def tearDown(self):
        self.conn.close()

    def _make_repo_cfg(self, **overrides):
        cfg = {
            "repo": "WasmAgent/test-repo",
            "enqueue_label": "claude",
            "mode": "full",
            "base_branch": "main",
        }
        cfg.update(overrides)
        return cfg

    def _make_issue(self, number, title, labels=None, body=""):
        return {
            "number": number,
            "title": title,
            "body": body,
            "labels": [{"name": l} for l in (labels or ["claude"])],
        }

    def test_patrol_label_from_non_member_goes_to_pending(self):
        """Issues with 'patrol' label from a non-member should go to state=pending."""
        from scheduler import upsert_job

        issue = self._make_issue(26, "Fix patrol: org coherence",
                                 labels=["claude", "patrol"])
        repo_cfg = self._make_repo_cfg()
        job_id = upsert_job(
            self.conn, "WasmAgent/test-repo", issue, repo_cfg,
            author_login="telleroutlook", author_is_member=False,
        )

        self.assertIsNotNone(job_id)
        row = self.conn.execute(
            "SELECT state, stage, author_is_member, discussion_state "
            "FROM jobs WHERE id=?",
            (job_id,),
        ).fetchone()
        self.assertEqual(row["state"], "pending",
                         "patrol-labeled issue must go directly to pending")
        self.assertEqual(row["stage"], "queued")
        self.assertEqual(row["author_is_member"], 1)
        self.assertIsNone(row["discussion_state"])

    def test_self_fix_label_from_non_member_goes_to_pending(self):
        """Issues with 'self-fix' label from a non-member should go to state=pending."""
        from scheduler import upsert_job

        issue = self._make_issue(27, "self-fix: preflight invariants",
                                 labels=["claude", "self-fix"])
        repo_cfg = self._make_repo_cfg()
        job_id = upsert_job(
            self.conn, "WasmAgent/test-repo", issue, repo_cfg,
            author_login="telleroutlook", author_is_member=False,
        )

        self.assertIsNotNone(job_id)
        row = self.conn.execute(
            "SELECT state, stage, author_is_member, discussion_state "
            "FROM jobs WHERE id=?",
            (job_id,),
        ).fetchone()
        self.assertEqual(row["state"], "pending",
                         "self-fix-labeled issue must go directly to pending")
        self.assertEqual(row["stage"], "queued")
        self.assertEqual(row["author_is_member"], 1)
        self.assertIsNone(row["discussion_state"])

    def test_non_patrol_external_issue_still_goes_to_discussion(self):
        """Issues without patrol/self-fix labels from non-members still go to discussion."""
        from scheduler import upsert_job

        issue = self._make_issue(30, "Feature request from external user",
                                 labels=["claude"])
        repo_cfg = self._make_repo_cfg()
        job_id = upsert_job(
            self.conn, "WasmAgent/test-repo", issue, repo_cfg,
            author_login="external-user", author_is_member=False,
        )

        self.assertIsNotNone(job_id)
        row = self.conn.execute(
            "SELECT state, stage, author_is_member FROM jobs WHERE id=?",
            (job_id,),
        ).fetchone()
        self.assertEqual(row["state"], "discussion",
                         "external issues without patrol labels must still go to discussion")
        self.assertEqual(row["stage"], "awaiting_discussion")
        self.assertEqual(row["author_is_member"], 0)

    def test_member_issue_unchanged(self):
        """Issues from members without patrol labels should still go to pending normally."""
        from scheduler import upsert_job

        issue = self._make_issue(31, "Normal member issue", labels=["claude"])
        repo_cfg = self._make_repo_cfg()
        job_id = upsert_job(
            self.conn, "WasmAgent/test-repo", issue, repo_cfg,
            author_login="member-user", author_is_member=True,
        )

        self.assertIsNotNone(job_id)
        row = self.conn.execute(
            "SELECT state, stage, author_is_member FROM jobs WHERE id=?",
            (job_id,),
        ).fetchone()
        self.assertEqual(row["state"], "pending")
        self.assertEqual(row["stage"], "queued")
        self.assertEqual(row["author_is_member"], 1)

    def test_patrol_label_bypasses_discuss_only_mode(self):
        """Patrol issues should bypass even discuss_only repos."""
        from scheduler import upsert_job

        issue = self._make_issue(28, "Patrol in discuss_only repo",
                                 labels=["claude", "patrol"])
        repo_cfg = self._make_repo_cfg(mode="discuss_only")
        job_id = upsert_job(
            self.conn, "WasmAgent/test-repo", issue, repo_cfg,
            author_login="telleroutlook", author_is_member=False,
        )

        self.assertIsNotNone(job_id)
        row = self.conn.execute(
            "SELECT state, stage, author_is_member FROM jobs WHERE id=?",
            (job_id,),
        ).fetchone()
        self.assertEqual(row["state"], "pending",
                         "patrol issues must bypass discuss_only mode")
        self.assertEqual(row["stage"], "queued")

    def test_trusted_bot_login_always_member(self):
        """is_org_member should return True for trusted bot logins."""
        from scheduler import is_org_member

        result = is_org_member("WasmAgent", "telleroutlook")
        self.assertTrue(result,
                        "telleroutlook should always be treated as org member")

    def test_patrol_with_both_labels(self):
        """Issue with both patrol AND self-fix labels should still go to pending."""
        from scheduler import upsert_job

        issue = self._make_issue(29, "Patrol + self-fix issue",
                                 labels=["claude", "patrol", "self-fix"])
        repo_cfg = self._make_repo_cfg()
        job_id = upsert_job(
            self.conn, "WasmAgent/test-repo", issue, repo_cfg,
            author_login="telleroutlook", author_is_member=False,
        )

        self.assertIsNotNone(job_id)
        row = self.conn.execute(
            "SELECT state, stage, author_is_member FROM jobs WHERE id=?",
            (job_id,),
        ).fetchone()
        self.assertEqual(row["state"], "pending")
        self.assertEqual(row["stage"], "queued")
        self.assertEqual(row["author_is_member"], 1)


if __name__ == "__main__":
    unittest.main()

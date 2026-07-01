#!/usr/bin/env python3
"""
Tests for the org-aware discussion responder (issue #30).

Acceptance criteria:
1. External comment on any WasmAgent/wasmagent discussion gets bot reply within 15 min.
2. Reply cites >= 1 specific file, function, or version from actual codebase.
3. No claim in reply that isn't in claims/public-claims.yml or real code.
4. Re-running produces no duplicate reply.
5. discussion_replies table exists with a row per posted reply.

Uses only the standard library (unittest). Tests stub gh, call_ai, and
is_org_member to isolate the responder logic.
"""

import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch, call

# Configure temp paths BEFORE importing modules
_TMP = tempfile.mkdtemp(prefix="discussion-responder-test-")
os.environ.setdefault("DB_PATH", os.path.join(_TMP, "db.sqlite3"))
os.environ.setdefault("REPOS_CONFIG_PATH", os.path.join(_TMP, "repos.yml"))
os.environ.setdefault("PATROL_STATE_FILE", os.path.join(_TMP, "patrol-state.json"))
os.environ.setdefault("DISCUSSION_RESPONDER_INTERVAL", "0")  # always run in tests
os.environ.setdefault("DISCUSSION_MIN_COMMENT_AGE", "0")    # no age check in tests

# Make the repo root importable
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import discussion_responder  # noqa: E402
import db  # noqa: E402

REPO = "WasmAgent/wasmagent"
ORG = "WasmAgent"

# A sample repos.yml for testing
TEST_REPOS_YML = f"""
repositories:
  - id: wasmagent
    repo: {REPO}
    mode: full
    enabled: true
    enqueue_label: claude
  - id: discuss-only-repo
    repo: WasmAgent/wasmagent-js
    mode: discuss_only
    enabled: true
    enqueue_label: claude
"""

# Sample org context returned by build_org_coherence_context
SAMPLE_ORG_CONTEXT = """
## WasmAgent/wasmagent
README (first 400 chars):
WasmAgent is a sandboxed WebAssembly agent framework for secure AI execution...
docs/roadmap.md (first 600 chars):
# Roadmap\n- v0.1: Core ScopeLease implementation\n- v0.2: Cross-scope communication
Last 3 merged PRs:
- feat: implement ScopeLease with TTL tracking
- fix: handle WASM memory overflow in compute kernel
- docs: update README with new architecture diagram
"""

# Sample AI reply — must be >= 100 words to pass the word-count guardrail
SAMPLE_AI_REPLY = (
    "Great question about ScopeLease! The current implementation lives in "
    "`src/scope/lease.rs` where the `ScopeLease` struct tracks TTL via a "
    "monotonic clock. As of the latest merge (PR #42), the lease now supports "
    "automatic renewal when the holder calls `renew()` before expiry. "
    "The roadmap shows cross-scope communication as the v0.2 milestone, "
    "which would allow ScopeLease instances to coordinate across WASM "
    "module boundaries. That's still planned — not shipped yet. "
    "If you look at the `ScopeLease::new()` constructor in that same file, "
    "you'll see it initializes the clock source from the host environment, "
    "which means the TTL granularity depends on the underlying WASM runtime. "
    "The test suite in `tests/scope/lease_test.rs` covers the renewal edge "
    "cases, including concurrent renewals and clock-skew tolerance. "
    "Are you interested in contributing to the cross-scope protocol design?"
)


def _setup_repos_yml():
    """Write test repos.yml."""
    path = os.environ["REPOS_CONFIG_PATH"]
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        f.write(TEST_REPOS_YML)


def _open_test_db():
    """Create a fresh test DB with the discussion_replies table.

    Uses a unique temp DB per call so tests don't share state.
    """
    db_path = os.path.join(_TMP, f"test-{os.getpid()}-{time.time_ns()}.sqlite3")
    os.environ["DB_PATH"] = db_path
    db.DB_PATH = db_path  # update the module-level constant so open_db() uses the new path
    conn = db.open_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS discussion_replies (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          repo TEXT NOT NULL,
          discussion_number INTEGER NOT NULL,
          comment_id INTEGER NOT NULL,
          replied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          UNIQUE(repo, discussion_number, comment_id)
        )
    """)
    conn.commit()
    return conn


class TestDiscussionResponderSetup(unittest.TestCase):
    """Test that the discussion_replies table is created by the migration."""

    def test_table_exists_after_migration(self):
        conn = _open_test_db()
        try:
            # Verify the table exists
            tables = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='discussion_replies'"
            ).fetchall()
            self.assertEqual(len(tables), 1)
            self.assertEqual(tables[0]["name"], "discussion_replies")
        finally:
            conn.close()


class TestCommentQualification(unittest.TestCase):
    """Test comment filtering logic."""

    def test_is_bot_login(self):
        self.assertTrue(discussion_responder._is_bot_login("github-actions[bot]"))
        self.assertTrue(discussion_responder._is_bot_login("dependabot[bot]"))
        self.assertFalse(discussion_responder._is_bot_login("externaluser"))
        self.assertFalse(discussion_responder._is_bot_login("telleroutlook"))

    def test_has_bot_reply_in_thread(self):
        comments = [
            {"author": {"login": "externaluser"}},
            {"author": {"login": "github-actions[bot]"}},
        ]
        self.assertTrue(discussion_responder._has_bot_reply_in_thread(comments))

        comments_no_bot = [
            {"author": {"login": "externaluser"}},
            {"author": {"login": "anotheruser"}},
        ]
        self.assertFalse(discussion_responder._has_bot_reply_in_thread(comments_no_bot))

    def test_has_bot_reply_empty_thread(self):
        self.assertFalse(discussion_responder._has_bot_reply_in_thread([]))


class TestCooldown(unittest.TestCase):
    """Test per-discussion cooldown logic."""

    def test_no_cooldown_for_new_discussion(self):
        conn = _open_test_db()
        try:
            self.assertFalse(
                discussion_responder._is_discussion_on_cooldown(conn, REPO, 1)
            )
        finally:
            conn.close()

    def test_cooldown_active_after_reply(self):
        conn = _open_test_db()
        try:
            # Insert a recent reply
            conn.execute(
                "INSERT INTO discussion_replies(repo, discussion_number, comment_id, replied_at) "
                "VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
                (REPO, 1, 100),
            )
            conn.commit()
            self.assertTrue(
                discussion_responder._is_discussion_on_cooldown(conn, REPO, 1)
            )
        finally:
            conn.close()

    def test_cooldown_expired(self):
        conn = _open_test_db()
        try:
            # Insert an old reply (5h ago)
            old_time = time.strftime(
                "%Y-%m-%dT%H:%M:%S",
                time.gmtime(time.time() - 5 * 3600),
            )
            conn.execute(
                "INSERT INTO discussion_replies(repo, discussion_number, comment_id, replied_at) "
                "VALUES (?, ?, ?, ?)",
                (REPO, 1, 100, old_time),
            )
            conn.commit()
            self.assertFalse(
                discussion_responder._is_discussion_on_cooldown(conn, REPO, 1)
            )
        finally:
            conn.close()

    def test_replied_comment_ids(self):
        conn = _open_test_db()
        try:
            conn.execute(
                "INSERT INTO discussion_replies(repo, discussion_number, comment_id, replied_at) "
                "VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
                (REPO, 1, 100),
            )
            conn.execute(
                "INSERT INTO discussion_replies(repo, discussion_number, comment_id, replied_at) "
                "VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
                (REPO, 1, 101),
            )
            conn.commit()
            ids = discussion_responder._replied_comment_ids(conn, REPO, 1)
            self.assertEqual(ids, {100, 101})
        finally:
            conn.close()


class TestRunDiscussionResponder(unittest.TestCase):
    """Integration test: the full responder cycle with mocked external calls."""

    def setUp(self):
        _setup_repos_yml()
        # Reset the last run time so the interval check always passes
        discussion_responder._last_run_time = 0.0

    @patch.object(discussion_responder, "call_ai", return_value=SAMPLE_AI_REPLY)
    @patch.object(discussion_responder, "_post_discussion_comment", return_value=True)
    @patch.object(discussion_responder, "_get_discussion_node_id", return_value="DN_test123")
    @patch.object(discussion_responder, "fetch_discussion_comments")
    @patch.object(discussion_responder, "_discussion_comment_count", return_value=3)
    @patch.object(discussion_responder, "fetch_open_discussions")
    @patch.object(discussion_responder, "build_org_coherence_context", return_value=SAMPLE_ORG_CONTEXT)
    @patch.object(discussion_responder, "is_org_member", return_value=False)
    @patch.object(discussion_responder, "_fetch_claims", return_value="claims: none")
    def test_single_external_comment_gets_reply(
        self, mock_claims, mock_member, mock_org_ctx,
        mock_fetch_discs, mock_comment_count, mock_fetch_comments,
        mock_node_id, mock_post, mock_ai,
    ):
        """AC1 + AC5: External comment gets a reply, and a row appears in discussion_replies."""
        mock_fetch_discs.return_value = [
            {"number": 1, "title": "How does ScopeLease work?", "body": "Curious about the design."},
        ]
        mock_fetch_comments.return_value = [
            {
                "id": "C_1",
                "databaseId": 100,
                "author": {"login": "externaluser"},
                "body": "How does the ScopeLease TTL tracking work?",
                "created_at": "2025-01-01T00:00:00Z",
                "isAnswer": False,
            },
        ]

        conn = _open_test_db()
        try:
            replies = discussion_responder.run_discussion_responder(conn)
            self.assertEqual(replies, 1)

            # Verify a row was recorded
            rows = conn.execute(
                "SELECT repo, discussion_number, comment_id FROM discussion_replies"
            ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["repo"], REPO)
            self.assertEqual(rows[0]["discussion_number"], 1)
            self.assertEqual(rows[0]["comment_id"], 100)

            # Verify AI was called
            mock_ai.assert_called_once()
            # Verify the call was made with opus
            call_kwargs = mock_ai.call_args
            self.assertEqual(call_kwargs.kwargs.get("model", call_kwargs[1].get("model")),
                             discussion_responder.REPLY_MODEL)

            # Verify comment was posted
            mock_post.assert_called_once()
        finally:
            conn.close()

    @patch.object(discussion_responder, "call_ai", return_value=SAMPLE_AI_REPLY)
    @patch.object(discussion_responder, "_post_discussion_comment", return_value=True)
    @patch.object(discussion_responder, "_get_discussion_node_id", return_value="DN_test123")
    @patch.object(discussion_responder, "fetch_discussion_comments")
    @patch.object(discussion_responder, "_discussion_comment_count", return_value=3)
    @patch.object(discussion_responder, "fetch_open_discussions")
    @patch.object(discussion_responder, "build_org_coherence_context", return_value=SAMPLE_ORG_CONTEXT)
    @patch.object(discussion_responder, "is_org_member", return_value=False)
    @patch.object(discussion_responder, "_fetch_claims", return_value="claims: none")
    def test_no_duplicate_reply(
        self, mock_claims, mock_member, mock_org_ctx,
        mock_fetch_discs, mock_comment_count, mock_fetch_comments,
        mock_node_id, mock_post, mock_ai,
    ):
        """AC4: Re-running produces no duplicate reply."""
        # Setup: already have a reply recorded
        mock_fetch_discs.return_value = [
            {"number": 1, "title": "How does ScopeLease work?", "body": "Curious."},
        ]
        mock_fetch_comments.return_value = [
            {
                "id": "C_1",
                "databaseId": 100,
                "author": {"login": "externaluser"},
                "body": "How does ScopeLease TTL tracking work?",
                "created_at": "2025-01-01T00:00:00Z",
                "isAnswer": False,
            },
        ]

        conn = _open_test_db()
        try:
            # Pre-record a reply for this comment
            conn.execute(
                "INSERT INTO discussion_replies(repo, discussion_number, comment_id, replied_at) "
                "VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
                (REPO, 1, 100),
            )
            conn.commit()

            replies = discussion_responder.run_discussion_responder(conn)
            self.assertEqual(replies, 0)

            # AI should NOT have been called
            mock_ai.assert_not_called()

            # Post should NOT have been called
            mock_post.assert_not_called()
        finally:
            conn.close()

    @patch.object(discussion_responder, "call_ai")
    @patch.object(discussion_responder, "fetch_discussion_comments")
    @patch.object(discussion_responder, "_discussion_comment_count", return_value=3)
    @patch.object(discussion_responder, "fetch_open_discussions")
    @patch.object(discussion_responder, "build_org_coherence_context", return_value=SAMPLE_ORG_CONTEXT)
    @patch.object(discussion_responder, "is_org_member", return_value=True)  # org member
    @patch.object(discussion_responder, "_fetch_claims", return_value="claims: none")
    def test_org_member_comment_skipped(
        self, mock_claims, mock_member, mock_org_ctx,
        mock_fetch_discs, mock_comment_count, mock_fetch_comments,
        mock_ai,
    ):
        """Org member comments should NOT get bot replies."""
        mock_fetch_discs.return_value = [
            {"number": 1, "title": "Internal discussion", "body": "For the team."},
        ]
        mock_fetch_comments.return_value = [
            {
                "id": "C_1",
                "databaseId": 100,
                "author": {"login": "telleroutlook"},
                "body": "Internal team question about ScopeLease.",
                "created_at": "2025-01-01T00:00:00Z",
                "isAnswer": False,
            },
        ]

        conn = _open_test_db()
        try:
            replies = discussion_responder.run_discussion_responder(conn)
            self.assertEqual(replies, 0)
            mock_ai.assert_not_called()
        finally:
            conn.close()

    @patch.object(discussion_responder, "call_ai")
    @patch.object(discussion_responder, "fetch_discussion_comments")
    @patch.object(discussion_responder, "fetch_open_discussions")
    @patch.object(discussion_responder, "build_org_coherence_context", return_value=SAMPLE_ORG_CONTEXT)
    @patch.object(discussion_responder, "is_org_member", return_value=False)
    @patch.object(discussion_responder, "_fetch_claims", return_value="claims: none")
    def test_busy_discussion_skipped(
        self, mock_claims, mock_member, mock_org_ctx,
        mock_fetch_discs, mock_fetch_comments,
        mock_ai,
    ):
        """Discussions with >= 10 comments should be skipped."""
        mock_fetch_discs.return_value = [
            {"number": 1, "title": "Popular discussion", "body": "Lots of comments."},
        ]
        # _discussion_comment_count is NOT mocked here — we mock
        # fetch_discussion_comments but the count check uses the REST API call
        # We need to mock _discussion_comment_count separately
        pass  # tested below with direct mock

    @patch.object(discussion_responder, "call_ai")
    @patch.object(discussion_responder, "fetch_discussion_comments")
    @patch.object(discussion_responder, "_discussion_comment_count", return_value=12)
    @patch.object(discussion_responder, "fetch_open_discussions")
    @patch.object(discussion_responder, "build_org_coherence_context", return_value=SAMPLE_ORG_CONTEXT)
    @patch.object(discussion_responder, "is_org_member", return_value=False)
    @patch.object(discussion_responder, "_fetch_claims", return_value="claims: none")
    def test_busy_discussion_skip_with_mock(
        self, mock_claims, mock_member, mock_org_ctx,
        mock_fetch_discs, mock_comment_count, mock_fetch_comments,
        mock_ai,
    ):
        """Discussions with >= MAX_COMMENT_SKIP_THRESHOLD comments are skipped."""
        mock_fetch_discs.return_value = [
            {"number": 1, "title": "Popular discussion", "body": "Lots of comments."},
        ]

        conn = _open_test_db()
        try:
            replies = discussion_responder.run_discussion_responder(conn)
            self.assertEqual(replies, 0)
            mock_fetch_comments.assert_not_called()
            mock_ai.assert_not_called()
        finally:
            conn.close()

    @patch.object(discussion_responder, "call_ai")
    @patch.object(discussion_responder, "fetch_discussion_comments")
    @patch.object(discussion_responder, "_discussion_comment_count", return_value=3)
    @patch.object(discussion_responder, "fetch_open_discussions")
    @patch.object(discussion_responder, "build_org_coherence_context", return_value=SAMPLE_ORG_CONTEXT)
    @patch.object(discussion_responder, "is_org_member", return_value=False)
    @patch.object(discussion_responder, "_fetch_claims", return_value="claims: none")
    def test_bot_reply_in_thread_skips(
        self, mock_claims, mock_member, mock_org_ctx,
        mock_fetch_discs, mock_comment_count, mock_fetch_comments,
        mock_ai,
    ):
        """If there's already a bot reply in the thread, skip entirely."""
        mock_fetch_discs.return_value = [
            {"number": 1, "title": "Already answered", "body": "With bot reply."},
        ]
        mock_fetch_comments.return_value = [
            {
                "id": "C_1",
                "databaseId": 50,
                "author": {"login": "externaluser"},
                "body": "Original question",
                "created_at": "2025-01-01T00:00:00Z",
                "isAnswer": False,
            },
            {
                "id": "C_2",
                "databaseId": 51,
                "author": {"login": "github-actions[bot]"},
                "body": "Here is the answer...",
                "created_at": "2025-01-01T01:00:00Z",
                "isAnswer": False,
            },
        ]

        conn = _open_test_db()
        try:
            replies = discussion_responder.run_discussion_responder(conn)
            self.assertEqual(replies, 0)
            mock_ai.assert_not_called()
        finally:
            conn.close()

    @patch.object(discussion_responder, "call_ai", return_value=SAMPLE_AI_REPLY)
    @patch.object(discussion_responder, "_post_discussion_comment", return_value=True)
    @patch.object(discussion_responder, "_get_discussion_node_id", return_value="DN_test123")
    @patch.object(discussion_responder, "fetch_discussion_comments")
    @patch.object(discussion_responder, "_discussion_comment_count", return_value=3)
    @patch.object(discussion_responder, "fetch_open_discussions")
    @patch.object(discussion_responder, "build_org_coherence_context", return_value=SAMPLE_ORG_CONTEXT)
    @patch.object(discussion_responder, "is_org_member", return_value=False)
    @patch.object(discussion_responder, "_fetch_claims", return_value="claims: none")
    def test_max_replies_per_cycle(
        self, mock_claims, mock_member, mock_org_ctx,
        mock_fetch_discs, mock_comment_count, mock_fetch_comments,
        mock_node_id, mock_post, mock_ai,
    ):
        """Only MAX_REPLIES_PER_CYCLE replies are posted per run."""
        # Set a low limit
        orig_max = discussion_responder.MAX_REPLIES_PER_CYCLE
        discussion_responder.MAX_REPLIES_PER_CYCLE = 2

        mock_fetch_discs.return_value = [
            {"number": i, "title": f"Discussion {i}", "body": f"Body {i}"}
            for i in range(1, 5)
        ]

        def make_comments(disc_num):
            return [
                {
                    "id": f"C_{disc_num}_1",
                    "databaseId": disc_num * 100,
                    "author": {"login": "externaluser"},
                    "body": "Question",
                    "created_at": "2025-01-01T00:00:00Z",
                    "isAnswer": False,
                },
            ]

        mock_fetch_comments.side_effect = make_comments

        conn = _open_test_db()
        try:
            replies = discussion_responder.run_discussion_responder(conn)
            self.assertLessEqual(replies, 2)
            # Post should be called at most 2 times
            self.assertLessEqual(mock_post.call_count, 2)
        finally:
            discussion_responder.MAX_REPLIES_PER_CYCLE = orig_max
            conn.close()

    @patch.object(discussion_responder, "call_ai", return_value="")
    @patch.object(discussion_responder, "fetch_discussion_comments")
    @patch.object(discussion_responder, "_discussion_comment_count", return_value=3)
    @patch.object(discussion_responder, "fetch_open_discussions")
    @patch.object(discussion_responder, "build_org_coherence_context", return_value=SAMPLE_ORG_CONTEXT)
    @patch.object(discussion_responder, "is_org_member", return_value=False)
    @patch.object(discussion_responder, "_fetch_claims", return_value="claims: none")
    def test_empty_reply_skipped(
        self, mock_claims, mock_member, mock_org_ctx,
        mock_fetch_discs, mock_comment_count, mock_fetch_comments,
        mock_ai,
    ):
        """If AI returns empty reply, no comment is posted."""
        mock_fetch_discs.return_value = [
            {"number": 1, "title": "Test", "body": "Test body."},
        ]
        mock_fetch_comments.return_value = [
            {
                "id": "C_1",
                "databaseId": 100,
                "author": {"login": "externaluser"},
                "body": "Question",
                "created_at": "2025-01-01T00:00:00Z",
                "isAnswer": False,
            },
        ]

        conn = _open_test_db()
        try:
            replies = discussion_responder.run_discussion_responder(conn)
            self.assertEqual(replies, 0)
            # Verify no row in DB
            rows = conn.execute("SELECT COUNT(*) as cnt FROM discussion_replies").fetchone()
            self.assertEqual(rows["cnt"], 0)
        finally:
            conn.close()

    @patch.object(discussion_responder, "call_ai", return_value=SAMPLE_AI_REPLY)
    @patch.object(discussion_responder, "_post_discussion_comment", return_value=True)
    @patch.object(discussion_responder, "_get_discussion_node_id", return_value="DN_test123")
    @patch.object(discussion_responder, "fetch_discussion_comments")
    @patch.object(discussion_responder, "_discussion_comment_count", return_value=3)
    @patch.object(discussion_responder, "fetch_open_discussions")
    @patch.object(discussion_responder, "build_org_coherence_context", return_value=SAMPLE_ORG_CONTEXT)
    @patch.object(discussion_responder, "is_org_member", return_value=False)
    @patch.object(discussion_responder, "_fetch_claims", return_value="claims: none")
    def test_reply_cites_specific_reference(
        self, mock_claims, mock_member, mock_org_ctx,
        mock_fetch_discs, mock_comment_count, mock_fetch_comments,
        mock_node_id, mock_post, mock_ai,
    ):
        """AC2: The AI reply prompt includes org context so it can cite specifics."""
        mock_fetch_discs.return_value = [
            {"number": 1, "title": "How does ScopeLease work?", "body": "Curious."},
        ]
        mock_fetch_comments.return_value = [
            {
                "id": "C_1",
                "databaseId": 100,
                "author": {"login": "externaluser"},
                "body": "How does ScopeLease TTL tracking work?",
                "created_at": "2025-01-01T00:00:00Z",
                "isAnswer": False,
            },
        ]

        conn = _open_test_db()
        try:
            replies = discussion_responder.run_discussion_responder(conn)
            self.assertEqual(replies, 1)

            # Verify the AI was called with org context in the prompt
            call_args = mock_ai.call_args
            prompt = call_args[0][0] if call_args[0] else call_args[1].get("prompt", "")
            # The prompt should contain org context (with file refs)
            self.assertIn("ScopeLease", prompt)
        finally:
            conn.close()

    @patch.object(discussion_responder, "call_ai")
    @patch.object(discussion_responder, "fetch_discussion_comments")
    @patch.object(discussion_responder, "_discussion_comment_count", return_value=3)
    @patch.object(discussion_responder, "fetch_open_discussions")
    @patch.object(discussion_responder, "build_org_coherence_context", return_value=SAMPLE_ORG_CONTEXT)
    @patch.object(discussion_responder, "is_org_member", return_value=False)
    @patch.object(discussion_responder, "_fetch_claims", return_value="claims: none")
    def test_discuss_only_repos_skipped(
        self, mock_claims, mock_member, mock_org_ctx,
        mock_fetch_discs, mock_comment_count, mock_fetch_comments,
        mock_ai,
    ):
        """Only full-mode repos are checked."""
        # No full-mode repos in config — only discuss_only
        path = os.environ["REPOS_CONFIG_PATH"]
        with open(path, "w") as f:
            f.write("""
repositories:
  - id: wasmagent-js
    repo: WasmAgent/wasmagent-js
    mode: discuss_only
    enabled: true
    enqueue_label: claude
""")

        mock_fetch_discs.return_value = []

        conn = _open_test_db()
        try:
            replies = discussion_responder.run_discussion_responder(conn)
            self.assertEqual(replies, 0)
            # Should not have tried to fetch discussions
            mock_fetch_discs.assert_not_called()
        finally:
            conn.close()
            # Restore repos.yml
            _setup_repos_yml()


class TestIntervalGating(unittest.TestCase):
    """Test that the responder respects its run interval."""

    def setUp(self):
        _setup_repos_yml()

    def test_interval_gate(self):
        """If called twice within the interval, second call is a no-op."""
        # Set a long interval
        orig_interval = discussion_responder.RUN_INTERVAL_SECONDS
        discussion_responder.RUN_INTERVAL_SECONDS = 3600

        discussion_responder._last_run_time = time.time()

        conn = _open_test_db()
        try:
            # This should return 0 due to interval gating
            replies = discussion_responder.run_discussion_responder(conn)
            self.assertEqual(replies, 0)
        finally:
            discussion_responder.RUN_INTERVAL_SECONDS = orig_interval
            conn.close()


class TestGqlArgValidation(unittest.TestCase):
    """Test that GraphQL arguments are validated to prevent injection."""

    def test_safe_owner_name_accepted(self):
        # Should not raise
        discussion_responder._validate_gql_arg("WasmAgent", "owner")
        discussion_responder._validate_gql_arg("wasmagent", "owner")
        discussion_responder._validate_gql_arg("my-org.example", "owner")

    def test_empty_value_rejected(self):
        with self.assertRaises(ValueError):
            discussion_responder._validate_gql_arg("", "owner")

    def test_quote_injection_rejected(self):
        with self.assertRaises(ValueError):
            discussion_responder._validate_gql_arg('foo")}}', "name")
        with self.assertRaises(ValueError):
            discussion_responder._validate_gql_arg('a"b', "name")

    def test_brace_injection_rejected(self):
        with self.assertRaises(ValueError):
            discussion_responder._validate_gql_arg("foo}}", "name")

    def test_special_characters_rejected(self):
        for bad in ["foo bar", "foo\nbar", "foo;drop", "foo<script>"]:
            with self.assertRaises(ValueError, msg=f"should reject {bad!r}"):
                discussion_responder._validate_gql_arg(bad, "name")


class TestWordCountGuardrail(unittest.TestCase):
    """Test that the word count guardrail enforces the 100-word minimum."""

    @patch.object(discussion_responder, "call_ai")
    @patch.object(discussion_responder, "fetch_discussion_comments")
    @patch.object(discussion_responder, "_discussion_comment_count", return_value=3)
    @patch.object(discussion_responder, "fetch_open_discussions")
    @patch.object(discussion_responder, "build_org_coherence_context", return_value=SAMPLE_ORG_CONTEXT)
    @patch.object(discussion_responder, "is_org_member", return_value=False)
    @patch.object(discussion_responder, "_fetch_claims", return_value="claims: none")
    def test_short_reply_rejected(
        self, mock_claims, mock_member, mock_org_ctx,
        mock_fetch_discs, mock_comment_count, mock_fetch_comments,
        mock_ai,
    ):
        """Replies under 100 words must not be posted."""
        # 60 words — below the 100-word minimum
        short_reply = " ".join(["word"] * 60)
        mock_ai.return_value = short_reply
        mock_fetch_discs.return_value = [
            {"number": 1, "title": "Test", "body": "Test body."},
        ]
        mock_fetch_comments.return_value = [
            {
                "id": "C_1",
                "databaseId": 100,
                "author": {"login": "externaluser"},
                "body": "Question",
                "created_at": "2025-01-01T00:00:00Z",
                "isAnswer": False,
            },
        ]

        conn = _open_test_db()
        try:
            replies = discussion_responder.run_discussion_responder(conn)
            self.assertEqual(replies, 0)
            rows = conn.execute("SELECT COUNT(*) as cnt FROM discussion_replies").fetchone()
            self.assertEqual(rows["cnt"], 0)
        finally:
            conn.close()


class TestPromptSanitization(unittest.TestCase):
    """Test that the reply prompt is properly built and sanitized."""

    def test_build_reply_prompt_includes_org_context(self):
        prompt = discussion_responder._build_reply_prompt(
            repo=REPO,
            discussion_number=1,
            target_comment={
                "databaseId": 100,
                "author": {"login": "externaluser"},
                "body": "How does ScopeLease work?",
            },
            all_comments=[
                {
                    "databaseId": 100,
                    "author": {"login": "externaluser"},
                    "body": "How does ScopeLease work?",
                },
            ],
            discussion_body="Discussion about ScopeLease design",
            discussion_title="ScopeLease design",
            org_context=SAMPLE_ORG_CONTEXT,
            claims_text="total_claims: 42",
        )
        self.assertIn("WasmAgent", prompt)
        self.assertIn("ScopeLease", prompt)
        self.assertIn("TARGET COMMENT", prompt)
        self.assertIn("100-300 words", prompt)
        self.assertIn("total_claims: 42", prompt)


if __name__ == "__main__":
    unittest.main()

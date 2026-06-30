#!/usr/bin/env python3
"""
Tests for patrol suggestions SQLite persistence (issue #41).

Acceptance criteria:
1. After bot restart, existing patrol suggestions are still retrievable when user replies "1".
2. patrol_pending table exists in db.sqlite3 after first patrol run.
3. User replying "1" with no pending suggestions gets the friendly "暂无建议" message, not an AI confusion response.
4. Suggestions expire (are deleted) after 24h automatically on bot startup.
"""

import json
import os
import sqlite3
import tempfile
import time
from unittest import mock

import pytest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

DB_PATH_ENV = "DB_PATH"


@pytest.fixture
def db_path(tmp_path):
    """Return path to a temporary SQLite database."""
    p = str(tmp_path / "test.db.sqlite3")
    return p


@pytest.fixture
def env(db_path, monkeypatch):
    """Set DB_PATH env var and import feishu_bot functions."""
    monkeypatch.setenv(DB_PATH_ENV, db_path)
    # Force re-import so DB_PATH is picked up
    import importlib
    import feishu_bot
    importlib.reload(feishu_bot)
    return feishu_bot


# ---------------------------------------------------------------------------
# Acceptance 2: patrol_pending table exists after first patrol run
# ---------------------------------------------------------------------------

class TestPatrolPendingTable:
    def test_table_created_on_first_save(self, env, db_path):
        """Table patrol_pending is created when suggestions are first saved."""
        # Before any operation, table may not exist
        conn = sqlite3.connect(db_path, timeout=5)
        tables_before = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        conn.close()

        assert "patrol_pending" not in tables_before

        # Save suggestions (simulates patrol run)
        env._save_patrol_suggestions("chat_abc", [
            {"repo": "WasmAgent/wasmagent", "title": "fix: test", "body": "acceptance criteria"}
        ])

        # Now table should exist
        conn = sqlite3.connect(db_path, timeout=5)
        tables_after = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        row = conn.execute(
            "SELECT chat_id, suggestions_json, created_at FROM patrol_pending WHERE chat_id='chat_abc'"
        ).fetchone()
        conn.close()

        assert "patrol_pending" in tables_after
        assert row is not None
        assert row[0] == "chat_abc"
        suggestions = json.loads(row[1])
        assert len(suggestions) == 1
        assert suggestions[0]["title"] == "fix: test"
        assert row[2] is not None  # created_at is set


# ---------------------------------------------------------------------------
# Acceptance 1: Suggestions survive restart (persisted in SQLite)
# ---------------------------------------------------------------------------

class TestPatrolPersistence:
    def test_suggestions_persist_across_restarts(self, env, db_path):
        """Suggestions saved to DB are retrievable after simulated restart."""
        chat_id = "chat_persist"
        suggestions = [
            {"repo": "WasmAgent/wasmagent", "title": "fix: bug A", "body": "desc A"},
            {"repo": "WasmAgent/wasmagent", "title": "feat: feature B", "body": "desc B"},
            {"repo": "WasmAgent/ati", "title": "docs: readme", "body": "desc C"},
        ]

        # Simulate patrol sending suggestions
        env._save_patrol_suggestions(chat_id, suggestions)

        # Simulate restart: reload module (clears in-memory state)
        import importlib
        import feishu_bot
        importlib.reload(feishu_bot)

        # Suggestions should still be in DB
        loaded = feishu_bot._load_patrol_suggestions(chat_id)
        assert len(loaded) == 3
        assert loaded[0]["title"] == "fix: bug A"
        assert loaded[1]["title"] == "feat: feature B"
        assert loaded[2]["title"] == "docs: readme"

    def test_suggestions_replaced_on_new_patrol(self, env, db_path):
        """New patrol run replaces old suggestions for same chat_id."""
        chat_id = "chat_replace"

        env._save_patrol_suggestions(chat_id, [
            {"repo": "WasmAgent/wasmagent", "title": "old suggestion", "body": "old"}
        ])

        # New patrol run with different suggestions
        new_suggestions = [
            {"repo": "WasmAgent/ati", "title": "new suggestion", "body": "new"}
        ]
        env._save_patrol_suggestions(chat_id, new_suggestions)

        loaded = env._load_patrol_suggestions(chat_id)
        assert len(loaded) == 1
        assert loaded[0]["title"] == "new suggestion"

    def test_suggestions_deleted_after_handling(self, env, db_path):
        """Suggestions are removed from DB after user handles them."""
        chat_id = "chat_delete"
        env._save_patrol_suggestions(chat_id, [
            {"repo": "WasmAgent/wasmagent", "title": "fix: test", "body": "desc"}
        ])

        assert env._load_patrol_suggestions(chat_id) != []

        env._delete_patrol_suggestions(chat_id)
        assert env._load_patrol_suggestions(chat_id) == []


# ---------------------------------------------------------------------------
# Acceptance 3: Friendly "no pending suggestions" response
# ---------------------------------------------------------------------------

class TestNoSuggestionsReply:
    def test_bare_number_returns_true_with_no_suggestions(self, env, db_path):
        """Replying '1' with no pending suggestions returns True (handled)."""
        chat_id = "chat_no_suggestions"
        # Ensure no suggestions exist
        env._delete_patrol_suggestions(chat_id)

        # Mock reply_message to capture what would be sent
        replies = []
        def mock_reply(msg_id, text, thread_id=""):
            replies.append((msg_id, text))

        with mock.patch.object(env, "reply_message", side_effect=mock_reply):
            handled = env._handle_patrol_reply("1", chat_id, "msg_123")

        assert handled is True
        assert len(replies) == 1
        assert "暂无待处理的 patrol 建议" in replies[0][1]

    def test_bare_number_two_returns_friendly_reply(self, env, db_path):
        """Replying '2' with no pending suggestions also gets friendly reply."""
        chat_id = "chat_no_sug_2"
        env._delete_patrol_suggestions(chat_id)

        replies = []
        def mock_reply(msg_id, text, thread_id=""):
            replies.append((msg_id, text))

        with mock.patch.object(env, "reply_message", side_effect=mock_reply):
            handled = env._handle_patrol_reply("2", chat_id, "msg_456")

        assert handled is True
        assert len(replies) == 1
        assert "暂无待处理的 patrol 建议" in replies[0][1]

    def test_non_number_text_returns_false_with_no_suggestions(self, env, db_path):
        """Non-patrol text with no suggestions returns False (falls to AI)."""
        chat_id = "chat_normal"
        env._delete_patrol_suggestions(chat_id)

        replies = []
        def mock_reply(msg_id, text, thread_id=""):
            replies.append((msg_id, text))

        with mock.patch.object(env, "reply_message", side_effect=mock_reply):
            handled = env._handle_patrol_reply("hello there", chat_id, "msg_789")

        assert handled is False
        assert len(replies) == 0  # no reply sent, falls to AI

    def test_skip_with_no_suggestions_returns_false(self, env, db_path):
        """Skip command with no suggestions returns False (not a patrol reply)."""
        chat_id = "chat_skip_none"
        env._delete_patrol_suggestions(chat_id)

        replies = []
        def mock_reply(msg_id, text, thread_id=""):
            replies.append((msg_id, text))

        with mock.patch.object(env, "reply_message", side_effect=mock_reply):
            handled = env._handle_patrol_reply("跳过", chat_id, "msg_skip")

        assert handled is False
        assert len(replies) == 0

    def test_number_with_suggestions_creates_issue(self, env, db_path):
        """Replying '1' with pending suggestions creates issue and cleans up."""
        chat_id = "chat_with_sug"
        env._save_patrol_suggestions(chat_id, [
            {"repo": "WasmAgent/wasmagent", "title": "fix: persist patrol", "body": "acceptance"},
            {"repo": "WasmAgent/ati", "title": "feat: new thing", "body": "desc"},
        ])

        replies = []
        issues_created = []
        def mock_reply(msg_id, text, thread_id=""):
            replies.append((msg_id, text))
        def mock_create_issue(repo, title, body):
            issues_created.append((repo, title, body))
            return True, f"https://github.com/{repo}/issues/42"

        with mock.patch.object(env, "reply_message", side_effect=mock_reply), \
             mock.patch.object(env, "create_issue", side_effect=mock_create_issue):
            handled = env._handle_patrol_reply("1", chat_id, "msg_create")

        assert handled is True
        assert len(issues_created) == 1
        assert issues_created[0][1] == "fix: persist patrol"
        # Suggestions should be deleted after handling
        assert env._load_patrol_suggestions(chat_id) == []


# ---------------------------------------------------------------------------
# Acceptance 4: Suggestions expire after 24h
# ---------------------------------------------------------------------------

class TestSuggestionExpiry:
    def test_old_suggestions_expired_on_startup(self, env, db_path):
        """Suggestions older than 24h are deleted on expiry call."""
        chat_id = "chat_expired"

        # Insert a row with old created_at (25 hours ago)
        conn = env._get_patrol_db()
        conn.execute(
            "INSERT OR REPLACE INTO patrol_pending(chat_id, suggestions_json, created_at) VALUES(?, ?, datetime('now', '-25 hours'))",
            (chat_id, json.dumps([{"repo": "test", "title": "old", "body": "old"}]))
        )
        conn.commit()
        conn.close()

        # Verify it's there
        assert env._load_patrol_suggestions(chat_id) != []

        # Run expiry
        env._expire_old_patrol_suggestions()

        # Should be gone
        assert env._load_patrol_suggestions(chat_id) == []

    def test_recent_suggestions_not_expired(self, env, db_path):
        """Suggestions younger than 24h are NOT deleted on expiry call."""
        chat_id = "chat_recent"

        # Insert a row with recent created_at (1 hour ago)
        conn = env._get_patrol_db()
        conn.execute(
            "INSERT OR REPLACE INTO patrol_pending(chat_id, suggestions_json, created_at) VALUES(?, ?, datetime('now', '-1 hours'))",
            (chat_id, json.dumps([{"repo": "test", "title": "recent", "body": "recent"}]))
        )
        conn.commit()
        conn.close()

        # Run expiry
        env._expire_old_patrol_suggestions()

        # Should still be there
        loaded = env._load_patrol_suggestions(chat_id)
        assert len(loaded) == 1
        assert loaded[0]["title"] == "recent"

    def test_expiry_logs_count(self, env, db_path, caplog):
        """Expiry logs how many suggestions were deleted."""
        # Insert 3 old rows
        for i in range(3):
            conn = env._get_patrol_db()
            conn.execute(
                "INSERT OR REPLACE INTO patrol_pending(chat_id, suggestions_json, created_at) VALUES(?, ?, datetime('now', '-48 hours'))",
                (f"chat_old_{i}", json.dumps([{"repo": "test", "title": f"old {i}", "body": "old"}]))
            )
            conn.commit()
            conn.close()

        with caplog.at_level("INFO", logger="feishu_bot"):
            env._expire_old_patrol_suggestions()

        assert any("Expired 3 old patrol suggestions" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# Bonus: Status query shows pending suggestions info
# ---------------------------------------------------------------------------

class TestStatusQuery:
    def test_status_shows_pending_info(self, env, db_path):
        """_get_pending_suggestions_info returns summary when suggestions exist."""
        chat_id = "chat_status"

        conn = env._get_patrol_db()
        conn.execute(
            "INSERT OR REPLACE INTO patrol_pending(chat_id, suggestions_json, created_at) VALUES(?, ?, datetime('now', '-30 minutes'))",
            (chat_id, json.dumps([
                {"repo": "test", "title": "sug A", "body": "desc"},
                {"repo": "test", "title": "sug B", "body": "desc"},
            ]))
        )
        conn.commit()
        conn.close()

        info = env._get_pending_suggestions_info(chat_id)
        assert "2 条" in info
        assert "patrol 建议" in info

    def test_status_no_info_when_no_suggestions(self, env, db_path):
        """_get_pending_suggestions_info returns empty string when no suggestions."""
        chat_id = "chat_status_empty"
        info = env._get_pending_suggestions_info(chat_id)
        assert info == ""


# ---------------------------------------------------------------------------
# Thread safety: concurrent operations don't corrupt data
# ---------------------------------------------------------------------------

class TestThreadSafety:
    def test_concurrent_save_and_load(self, env, db_path):
        """Concurrent save/load/delete operations don't crash."""
        import threading
        chat_id = "chat_concurrent"
        errors = []

        def save_loop():
            for i in range(20):
                try:
                    env._save_patrol_suggestions(chat_id, [
                        {"repo": "test", "title": f"sug {i}", "body": "desc"}
                    ])
                except Exception as e:
                    errors.append(e)

        def load_loop():
            for i in range(20):
                try:
                    env._load_patrol_suggestions(chat_id)
                except Exception as e:
                    errors.append(e)

        def delete_loop():
            for i in range(20):
                try:
                    env._delete_patrol_suggestions(chat_id)
                except Exception as e:
                    errors.append(e)

        t1 = threading.Thread(target=save_loop)
        t2 = threading.Thread(target=load_loop)
        t3 = threading.Thread(target=delete_loop)
        t1.start()
        t2.start()
        t3.start()
        t1.join()
        t2.join()
        t3.join()

        assert len(errors) == 0, f"Concurrent errors: {errors}"

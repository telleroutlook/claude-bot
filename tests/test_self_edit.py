#!/usr/bin/env python3
"""
Tests for the self-edit safety guard (issue #6).

Uses only the standard library (unittest) so it runs without pytest.

Run:
    python3 -m unittest tests.test_self_edit -v
"""

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

# Point the module at temp paths BEFORE importing it — it resolves paths from
# the environment at import time.
_TMP = tempfile.mkdtemp(prefix="self_edit_test_")
os.environ["SELF_EDIT_STATE_DIR"] = _TMP
os.environ["SELF_EDIT_LOG"] = os.path.join(_TMP, "self-edit.log")
os.environ["SELF_EDIT_STALE_MINUTES"] = "30"
os.environ["SELF_EDIT_REPO"] = "telleroutlook/claude-bot"

# Make the repo root importable.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import self_edit  # noqa: E402  (must follow env setup above)


def _fresh_conn() -> sqlite3.Connection:
    """A brand-new sqlite DB with row_factory, schema ensured."""
    fd, path = tempfile.mkstemp(suffix=".sqlite3", dir=_TMP)
    os.close(fd)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    self_edit.ensure_schema(conn)
    return conn


# Minimal ``jobs`` schema — only the columns self_edit.release() touches. The
# real schema lives in db.py; tests deliberately keep this tiny and isolated.
_JOBS_DDL = """
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY,
  repo TEXT NOT NULL,
  issue_number INTEGER,
  state TEXT NOT NULL DEFAULT 'pending',
  stage TEXT NOT NULL DEFAULT 'queued',
  retry_count INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


def _conn_with_jobs() -> sqlite3.Connection:
    """A fresh DB that also has a ``jobs`` table (for retry_count tests)."""
    conn = _fresh_conn()
    conn.executescript(_JOBS_DDL)
    conn.commit()
    return conn


def _insert_job(conn, job_id, repo="telleroutlook/claude-bot", issue_number=6,
                retry_count=0, state="review_failed"):
    conn.execute(
        "INSERT INTO jobs (id, repo, issue_number, state, retry_count) "
        "VALUES (?, ?, ?, ?, ?)",
        (job_id, repo, issue_number, state, retry_count),
    )
    conn.commit()


class IsSelfEditRepoTests(unittest.TestCase):
    def test_matches_bot_repo_case_and_space_insensitive(self):
        self.assertTrue(self_edit.is_self_edit_repo("telleroutlook/claude-bot"))
        self.assertTrue(self_edit.is_self_edit_repo(" TellerOutlook/Claude-Bot "))
        self.assertTrue(self_edit.is_self_edit_repo("TELLEROUTLOOK/CLAUDE-BOT"))

    def test_rejects_other_repos(self):
        self.assertFalse(self_edit.is_self_edit_repo("WasmAgent/wasmagent"))
        self.assertFalse(self_edit.is_self_edit_repo("telleroutlook/claude-bot-sandbox"))
        self.assertFalse(self_edit.is_self_edit_repo(None))
        self.assertFalse(self_edit.is_self_edit_repo(""))


class ExpectedFilesTests(unittest.TestCase):
    def test_extracts_backtick_and_bare_paths(self):
        body = "Modify `worker.py` and update bin/watchdog.sh. See also scheduler.py."
        found = self_edit.expected_files_from_issue(body, "feat: x")
        self.assertIn("worker.py", found)
        self.assertIn("bin/watchdog.sh", found)
        self.assertIn("scheduler.py", found)

    def test_ignores_non_file_text(self):
        found = self_edit.expected_files_from_issue(
            "Just a narrative with no filenames here.", "docs: readme"
        )
        self.assertEqual(found, [])


class EngageReleaseTests(unittest.TestCase):
    def setUp(self):
        self.conn = _fresh_conn()
        os.environ.pop("SELF_EDIT_MODE", None)

    def tearDown(self):
        self.conn.close()

    def test_engage_creates_active_lock_and_sets_env(self):
        self_edit.engage(self.conn, 101, "telleroutlook/claude-bot", 6,
                         ["worker.py"])
        self.assertTrue(self_edit.is_any_active(self.conn))
        self.assertEqual(self_edit.active_count(self.conn), 1)
        self.assertEqual(self_edit.active_job_ids(self.conn), [101])
        self.assertEqual(os.environ.get("SELF_EDIT_MODE"), "1")

    def test_engage_is_idempotent_on_retry(self):
        self_edit.engage(self.conn, 102, "telleroutlook/claude-bot", 6)
        self_edit.engage(self.conn, 102, "telleroutlook/claude-bot", 6,
                         ["worker.py", "db.py"])
        self.assertEqual(self_edit.active_count(self.conn), 1)
        row = self.conn.execute(
            "SELECT expected_files, status FROM self_edit_locks WHERE job_id=102"
        ).fetchone()
        self.assertEqual(row["status"], "active")
        self.assertEqual(json.loads(row["expected_files"]), ["worker.py", "db.py"])

    def test_release_success_clears_active_and_env(self):
        self_edit.engage(self.conn, 103, "telleroutlook/claude-bot", 6)
        self_edit.release(self.conn, 103, success=True, changed_files=["worker.py"])
        self.assertFalse(self_edit.is_any_active(self.conn))
        self.assertNotIn("SELF_EDIT_MODE", os.environ)
        row = self.conn.execute(
            "SELECT status, released_at FROM self_edit_locks WHERE job_id=103"
        ).fetchone()
        self.assertEqual(row["status"], "released")
        self.assertIsNotNone(row["released_at"])

    def test_release_failure_marks_released_failed(self):
        self_edit.engage(self.conn, 104, "telleroutlook/claude-bot", 6)
        self_edit.release(self.conn, 104, success=False)
        row = self.conn.execute(
            "SELECT status FROM self_edit_locks WHERE job_id=104"
        ).fetchone()
        self.assertEqual(row["status"], "released_failed")

    def test_release_only_drops_env_when_nothing_active(self):
        self_edit.engage(self.conn, 105, "telleroutlook/claude-bot", 6)
        self_edit.engage(self.conn, 106, "telleroutlook/claude-bot", 7)
        self_edit.release(self.conn, 105, success=True)
        # 106 still active → env flag must remain set
        self.assertEqual(os.environ.get("SELF_EDIT_MODE"), "1")
        self_edit.release(self.conn, 106, success=True)
        self.assertNotIn("SELF_EDIT_MODE", os.environ)


class ReleaseRetryCountTests(unittest.TestCase):
    """Issue #172: the released_failed path must increment jobs.retry_count so
    that retry caps can actually trigger."""

    def setUp(self):
        self.conn = _conn_with_jobs()
        os.environ.pop("SELF_EDIT_MODE", None)

    def tearDown(self):
        self.conn.close()

    def _count(self, job_id):
        return self.conn.execute(
            "SELECT retry_count FROM jobs WHERE id=?", (job_id,)
        ).fetchone()["retry_count"]

    def test_failed_release_increments_retry_count(self):
        _insert_job(self.conn, 501, retry_count=0)
        self_edit.engage(self.conn, 501, "telleroutlook/claude-bot", 30)
        res = self_edit.release(self.conn, 501, success=False)
        self.assertEqual(self._count(501), 1)
        self.assertTrue(res["incremented"])
        self.assertEqual(res["retry_count"], 1)
        self.assertEqual(res["prev_retry_count"], 0)
        self.assertEqual(res["repo"], "telleroutlook/claude-bot")
        self.assertEqual(res["issue_number"], 30)

    def test_success_release_does_not_increment(self):
        _insert_job(self.conn, 502, retry_count=0)
        self_edit.engage(self.conn, 502, "telleroutlook/claude-bot", 30)
        res = self_edit.release(self.conn, 502, success=True,
                                changed_files=["worker.py"])
        self.assertEqual(self._count(502), 0)
        self.assertFalse(res["incremented"])
        self.assertEqual(res["status"], "released")
        self.assertIsNone(res["retry_count"])

    def test_consecutive_failures_accumulate(self):
        """Simulate the scheduler/worker cycle: 4 failed attempts must push
        retry_count from 0 to 4 (previously it stayed frozen at 0)."""
        _insert_job(self.conn, 503, retry_count=0)
        for expected in range(4):
            # Each attempt: worker re-reads the row's current retry_count, so
            # re-engage snapshots the updated baseline.
            self_edit.engage(self.conn, 503, "telleroutlook/claude-bot", 30)
            res = self_edit.release(self.conn, 503, success=False)
            self.assertEqual(res["retry_count"], expected + 1)
        self.assertEqual(self._count(503), 4)

    def test_no_double_count_when_mark_failed_already_incremented(self):
        """If a sibling failure path (e.g. worker.mark_failed) already bumped
        retry_count during this attempt, release() must NOT count it again."""
        _insert_job(self.conn, 504, retry_count=0)
        self_edit.engage(self.conn, 504, "telleroutlook/claude-bot", 30)
        # Simulate mark_failed running between engage and release:
        self.conn.execute(
            "UPDATE jobs SET retry_count=retry_count+1 WHERE id=?", (504,)
        )
        self.conn.commit()
        res = self_edit.release(self.conn, 504, success=False)
        self.assertEqual(self._count(504), 1)  # not 2
        self.assertFalse(res["incremented"])
        self.assertEqual(res["retry_count"], 1)

    def test_failed_release_without_jobs_table_is_safe(self):
        """release() must not blow up when no jobs table/row exists (isolated
        self_edit_locks-only context). It still marks the lock released_failed."""
        conn = _fresh_conn()  # no jobs table
        try:
            self_edit.engage(conn, 505, "telleroutlook/claude-bot", 30)
            res = self_edit.release(conn, 505, success=False)
            row = conn.execute(
                "SELECT status FROM self_edit_locks WHERE job_id=505"
            ).fetchone()
            self.assertEqual(row["status"], "released_failed")
            self.assertFalse(res["incremented"])
            self.assertIsNone(res["retry_count"])
        finally:
            conn.close()

    def test_cap_value_is_three_by_default(self):
        # Sanity-check the default cap referenced by the worker (issue #172).
        self.assertEqual(self_edit.SELF_EDIT_RETRY_CAP, 3)


class StaleReleaseTests(unittest.TestCase):
    """Acceptance: a stale self-edit lock auto-releases after 30 min."""

    def setUp(self):
        self.conn = _fresh_conn()
        os.environ.pop("SELF_EDIT_MODE", None)

    def tearDown(self):
        self.conn.close()

    def _engage_at(self, job_id, minutes_ago):
        """Insert an active lock with engaged_at offset into the past."""
        self_edit.engage(self.conn, job_id, "telleroutlook/claude-bot", 6)
        self.conn.execute(
            "UPDATE self_edit_locks SET engaged_at=datetime('now', ?) WHERE job_id=?",
            (f"-{minutes_ago} minutes", job_id),
        )
        self.conn.commit()

    def test_lock_older_than_30_min_is_force_released(self):
        self._engage_at(201, minutes_ago=45)
        released = self_edit.force_release_stale(self.conn)
        self.assertEqual([r["job_id"] for r in released], [201])
        row = self.conn.execute(
            "SELECT status FROM self_edit_locks WHERE job_id=201"
        ).fetchone()
        self.assertEqual(row["status"], "force_released")
        self.assertFalse(self_edit.is_any_active(self.conn))

    def test_lock_under_30_min_is_left_alone(self):
        self._engage_at(202, minutes_ago=10)
        released = self_edit.force_release_stale(self.conn)
        self.assertEqual(released, [])
        self.assertTrue(self_edit.is_any_active(self.conn))

    def test_custom_threshold(self):
        self._engage_at(203, minutes_ago=8)
        # With a 5-minute threshold this 8-min-old lock counts as stale.
        released = self_edit.force_release_stale(self.conn, stale_minutes=5)
        self.assertEqual([r["job_id"] for r in released], [203])

    def test_mixed_locks_only_releases_stale(self):
        self._engage_at(204, minutes_ago=10)   # fresh
        self._engage_at(205, minutes_ago=40)   # stale
        released = self_edit.force_release_stale(self.conn)
        self.assertEqual([r["job_id"] for r in released], [205])
        active = self_edit.active_job_ids(self.conn)
        self.assertEqual(active, [204])

    def test_force_release_clears_env_when_all_done(self):
        self._engage_at(206, minutes_ago=60)
        self.assertEqual(os.environ.get("SELF_EDIT_MODE"), "1")
        self_edit.force_release_stale(self.conn)
        self.assertNotIn("SELF_EDIT_MODE", os.environ)

    def test_force_release_skips_lock_refreshed_by_heartbeat(self):
        """A lock that appears stale in the SELECT but whose engaged_at is
        refreshed (e.g. by a heartbeat) before the UPDATE must NOT be
        force-released (atomic stale guard)."""
        self._engage_at(207, minutes_ago=45)
        # Simulate a heartbeat refreshing engaged_at right after our SELECT
        # would have run but before the UPDATE executes.
        self.conn.execute(
            "UPDATE self_edit_locks SET engaged_at=CURRENT_TIMESTAMP "
            "WHERE job_id=207 AND status='active'"
        )
        self.conn.commit()
        # The lock is no longer stale, so force_release_stale must skip it.
        released = self_edit.force_release_stale(self.conn)
        self.assertEqual(released, [])
        row = self.conn.execute(
            "SELECT status FROM self_edit_locks WHERE job_id=207"
        ).fetchone()
        self.assertEqual(row["status"], "active")
        self.assertTrue(self_edit.is_any_active(self.conn))


class AuditLogTests(unittest.TestCase):
    """Required log entries appear in self-edit.log."""

    def setUp(self):
        self.conn = _fresh_conn()
        # Start each test with a clean log file.
        if os.path.exists(self_edit.SELF_EDIT_LOG):
            os.remove(self_edit.SELF_EDIT_LOG)
        os.environ.pop("SELF_EDIT_MODE", None)

    def tearDown(self):
        self.conn.close()

    def _log_events(self):
        with open(self_edit.SELF_EDIT_LOG, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    def test_engage_and_release_logged(self):
        self_edit.engage(self.conn, 301, "telleroutlook/claude-bot", 6,
                         ["worker.py"])
        self_edit.release(self.conn, 301, success=True, changed_files=["worker.py"])
        events = self._log_events()
        self.assertEqual([e["event"] for e in events], ["engage", "release"])
        engage = events[0]
        self.assertEqual(engage["job_id"], 301)
        self.assertEqual(engage["expected_files"], ["worker.py"])
        self.assertIn("ts", engage)
        rel = events[1]
        self.assertEqual(rel["status"], "released")
        self.assertTrue(rel["success"])
        self.assertEqual(rel["changed_files"], ["worker.py"])

    def test_force_release_logged(self):
        self_edit.engage(self.conn, 302, "telleroutlook/claude-bot", 6)
        self.conn.execute(
            "UPDATE self_edit_locks SET engaged_at=datetime('now','-90 minutes') "
            "WHERE job_id=302"
        )
        self.conn.commit()
        self_edit.force_release_stale(self.conn)
        events = self._log_events()
        force_events = [e for e in events if e["event"] == "force_release"]
        self.assertEqual(len(force_events), 1)
        self.assertEqual(force_events[0]["job_id"], 302)
        self.assertIn("stale", force_events[0]["reason"])


class HeartbeatTests(unittest.TestCase):
    """A live job refreshes its lock; a long-running job stays protected."""

    def setUp(self):
        # Each heartbeat uses its own connection to its own DB file.
        fd, self.db_path = tempfile.mkstemp(suffix=".sqlite3", dir=_TMP)
        os.close(fd)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self_edit.ensure_schema(self.conn)
        os.environ.pop("SELF_EDIT_MODE", None)

    def tearDown(self):
        self.conn.close()

    def test_tick_refreshes_engaged_at(self):
        self_edit.engage(self.conn, 401, "telleroutlook/claude-bot", 6)
        # Age the lock as if it had been held a long time.
        self.conn.execute(
            "UPDATE self_edit_locks SET engaged_at=datetime('now','-50 minutes') "
            "WHERE job_id=401"
        )
        self.conn.commit()
        aged = self.conn.execute(
            "SELECT engaged_at FROM self_edit_locks WHERE job_id=401"
        ).fetchone()["engaged_at"]

        hb = self_edit.SelfEditHeartbeat(401, self.db_path)
        self.assertTrue(hb.tick())

        refreshed = self.conn.execute(
            "SELECT engaged_at FROM self_edit_locks WHERE job_id=401"
        ).fetchone()["engaged_at"]
        self.assertGreater(refreshed, aged, "heartbeat must refresh engaged_at")

        # After refresh, a 30-min stale check should NOT reclaim the lock.
        self.assertEqual(self_edit.force_release_stale(self.conn), [])
        self.assertTrue(self_edit.is_any_active(self.conn))

    def test_tick_returns_false_once_released(self):
        self_edit.engage(self.conn, 402, "telleroutlook/claude-bot", 6)
        hb = self_edit.SelfEditHeartbeat(402, self.db_path)
        self.assertTrue(hb.tick())
        self_edit.release(self.conn, 402, success=True)
        # Lock no longer active -> tick reports False and updates nothing.
        self.assertFalse(hb.tick())

    def test_start_stop_does_not_hang(self):
        self_edit.engage(self.conn, 403, "telleroutlook/claude-bot", 6)
        hb = self_edit.SelfEditHeartbeat(403, self.db_path, interval=1)
        hb.start()
        import time as _time
        _time.sleep(0.05)
        hb.stop()  # must return promptly


if __name__ == "__main__":
    unittest.main()

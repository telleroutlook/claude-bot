#!/usr/bin/env python3
"""
Tests for the cross-bot issue lease protocol (issue #229).

The lease primitives in ``bot_lease.py`` are pure: every public function takes
a ``gh`` callable plus explicit inputs. These tests drive the protocol through a
``FakeGH`` that emulates the relevant ``gh api`` subprocess calls — no network,
no real ``gh`` binary, fully deterministic.
"""

import json
import os
import re
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import bot_lease
from bot_lease import (
    LEASE_MARKER,
    LEASE_RELEASED_MARKER,
    build_lease_body,
    default_bot_id,
    get_bot_id,
    heartbeat_lease,
    parse_lease,
    parse_lease_expires,
    release_lease,
    render_lease,
    try_claim_lease,
)

REPO = "telleroutlook/claude-bot"
ISSUE = 229
NOW = datetime(2026, 7, 2, 6, 0, 0, tzinfo=timezone.utc)


def lease_body(bot_id, job_id, minutes_ago_started=0, minutes_ago_hb=0,
               expires_in_min=5, cid_offset=0):
    """Build a lease body with explicit, controllable timestamps."""
    started = NOW - timedelta(minutes=minutes_ago_started)
    hb = NOW - timedelta(minutes=minutes_ago_hb)
    expires = NOW + timedelta(minutes=expires_in_min)
    return render_lease(bot_id, job_id, started, hb, expires)


# ---------------------------------------------------------------------------
# Fake gh transport
# ---------------------------------------------------------------------------

class FakeGH:
    """Minimal in-memory emulation of the ``gh api`` calls bot_lease uses.

    Supports GET (list), POST (create), PATCH (update), DELETE on the issue
    comment REST endpoints. ``race_opponent`` models the claim-race window: a
    comment that is *hidden from the first list call* but revealed thereafter,
    exactly as if another bot wrote it between our read and our write.
    """

    LIST_RE = re.compile(r"^/repos/([^/]+/[^/]+)/issues/(\d+)/comments(?:\?.*)?$")
    ITEM_RE = re.compile(r"^/repos/([^/]+/[^/]+)/issues/comments/(\d+)(?:\?.*)?$")

    def __init__(self, existing_comments=None, race_opponent=None):
        # id -> {"id": id, "body": body}
        self._comments = {}
        self._next_id = 5000
        self.calls = []
        self._race_opponent = race_opponent
        self._list_calls = 0
        for c in (existing_comments or []):
            self._comments[c["id"]] = {"id": c["id"], "body": c["body"]}

    # make instances callable just like git_ops.gh
    def __call__(self, args):
        self.calls.append(list(args))
        if not args or args[0] != "api":
            return ""
        endpoint = args[1]
        rest = args[2:]
        method = "GET"
        body = None
        i = 0
        while i < len(rest):
            tok = rest[i]
            if tok == "-X" and i + 1 < len(rest):
                method = rest[i + 1]
                i += 2
            elif tok == "-f" and i + 1 < len(rest):
                kv = rest[i + 1]
                if kv.startswith("body="):
                    body = kv[len("body="):]
                i += 2
            else:
                i += 1

        m = self.LIST_RE.match(endpoint)
        if m:
            if method == "GET":
                return self._do_list()
            if method == "POST":
                cid = self._next_id
                self._next_id += 1
                self._comments[cid] = {"id": cid, "body": body or ""}
                return json.dumps(self._comments[cid])
        m2 = self.ITEM_RE.match(endpoint)
        if m2:
            cid = int(m2.group(2))
            if method == "PATCH":
                self._comments[cid] = {"id": cid, "body": body or ""}
                return json.dumps(self._comments[cid])
            if method == "DELETE":
                self._comments.pop(cid, None)
                return ""
        return ""

    def _do_list(self):
        self._list_calls += 1
        items = list(self._comments.values())
        # Race window: the opponent's comment is invisible on the FIRST list,
        # visible on every subsequent list (it was written concurrently).
        if self._race_opponent is not None and self._list_calls > 1:
            items = items + [dict(self._race_opponent)]
        return json.dumps(items)

    def bodies(self):
        return {cid: c["body"] for cid, c in self._comments.items()}


# ---------------------------------------------------------------------------
# Tests — one per scenario in issue #229 §6
# ---------------------------------------------------------------------------

class TestBotLease(unittest.TestCase):
    # 1. TestClaimEmptyIssue
    def test_claim_empty_issue(self):
        gh = FakeGH(existing_comments=[])
        cid = try_claim_lease(gh, REPO, ISSUE, "bot-A", 130, now=NOW)
        self.assertIsNotNone(cid)
        # A new active lease comment was created.
        created = [b for b in gh.bodies().values()]
        self.assertEqual(len(created), 1)
        self.assertTrue(created[0].startswith(LEASE_MARKER))
        # Returned id matches the created comment.
        self.assertIn(cid, gh.bodies())

    # 2. TestClaimRespectsExistingLease
    def test_claim_respects_existing_lease(self):
        existing = [{
            "id": 100,
            "body": lease_body("bot-A", "10", expires_in_min=5),
        }]
        gh = FakeGH(existing_comments=existing)
        cid = try_claim_lease(gh, REPO, ISSUE, "bot-B", "20", now=NOW)
        self.assertIsNone(cid, "must back off when another bot holds a fresh lease")
        # No new comment created.
        self.assertEqual(len(gh._comments), 1)

    # 3. TestClaimPreemptsStaleLease
    def test_claim_preempts_stale_lease(self):
        # 10-minute-old lease: heartbeat 10 min ago, expired 5 min ago.
        stale_body = lease_body("bot-A", "10",
                                minutes_ago_started=10, minutes_ago_hb=10,
                                expires_in_min=-5)
        existing = [{"id": 100, "body": stale_body}]
        gh = FakeGH(existing_comments=existing)
        cid = try_claim_lease(gh, REPO, ISSUE, "bot-B", "20", now=NOW)
        # Claim succeeds with a brand-new comment.
        self.assertIsNotNone(cid)
        self.assertNotEqual(cid, 100)
        # The stale comment was annotated with a preemption note.
        annotated = gh.bodies()[100]
        self.assertIn("Preempted by bot-B", annotated)
        # And a new active lease was created.
        self.assertTrue(gh.bodies()[cid].startswith(LEASE_MARKER))

    # 4. TestClaimRaceDoubleCheckRetreats
    def test_claim_race_double_check_retreats(self):
        # Bot-A got its lease in first (id 100, fresh) but bot-B's INITIAL list
        # missed it (concurrent read). bot-B then creates its own comment and
        # the double-check must detect bot-A's older comment and retreat.
        opponent = {"id": 100, "body": lease_body("bot-A", "10", expires_in_min=5)}
        gh = FakeGH(race_opponent=opponent)
        cid = try_claim_lease(gh, REPO, ISSUE, "bot-B", "20", now=NOW)
        self.assertIsNone(cid, "bot-B must retreat after losing the race")
        # bot-B's own comment was deleted; only the opponent's body remains
        # hidden (race_opponent is not stored in _comments). No stray comment.
        self.assertEqual(len(gh._comments), 0)
        # A DELETE was issued for the retreat.
        delete_calls = [c for c in gh.calls if len(c) > 3 and c[3] == "DELETE"]
        self.assertEqual(len(delete_calls), 1)

    # 5. TestClaimReentrantByOwnBotID
    def test_claim_reentrant_by_own_bot_id(self):
        existing = [{
            "id": 100,
            "body": lease_body("bot-A", "10", expires_in_min=5),
        }]
        gh = FakeGH(existing_comments=existing)
        cid = try_claim_lease(gh, REPO, ISSUE, "bot-A", "10", now=NOW)
        self.assertEqual(cid, 100, "re-claim of own fresh lease returns same comment id")
        # No new comment created.
        self.assertEqual(len(gh._comments), 1)
        self.assertNotIn(5000, gh._comments)

    # 6. TestHeartbeatUpdatesTimestamps
    def test_heartbeat_updates_timestamps(self):
        started = NOW - timedelta(minutes=2)
        before = build_lease_body("bot-A", "10", started=started,
                                  now=NOW - timedelta(minutes=2))
        gh = FakeGH(existing_comments=[{"id": 100, "body": before}])
        later = NOW  # 2 minutes after the previous heartbeat
        ok = heartbeat_lease(gh, REPO, 100, "bot-A", "10",
                             started=started, now=later)
        self.assertTrue(ok)
        new_body = gh.bodies()[100]
        self.assertTrue(new_body.startswith(LEASE_MARKER))
        parsed = parse_lease(new_body)
        self.assertIsNotNone(parsed)
        # Last heartbeat advanced to the new "now".
        self.assertEqual(parsed["last_heartbeat"], later)
        # Lease expires advanced accordingly (now + 5 min).
        self.assertEqual(parsed["expires"], later + timedelta(minutes=5))
        # Started is preserved across the heartbeat.
        self.assertEqual(parsed["started"], started)

    # 7. TestReleaseChangesMarker
    def test_release_changes_marker(self):
        before = lease_body("bot-A", "10")
        gh = FakeGH(existing_comments=[{"id": 100, "body": before}])
        ok = release_lease(gh, REPO, 100, "merged", now=NOW)
        self.assertTrue(ok)
        released = gh.bodies()[100]
        # Marker switched from active to released.
        self.assertTrue(released.startswith(LEASE_RELEASED_MARKER))
        self.assertFalse(released.startswith(LEASE_MARKER))
        self.assertIn("Released: merged", released)

    # 8. TestParseInvalidLeaseIsIgnored
    def test_parse_invalid_lease_is_ignored(self):
        # Starts with the marker but is missing all machine-parseable fields.
        bogus = LEASE_MARKER + "\n🤖 Oops, I forgot the fields."
        self.assertIsNone(parse_lease_expires(bogus))
        # Treated as absent during a claim: no fresh lease → claim succeeds.
        gh = FakeGH(existing_comments=[{"id": 1, "body": bogus}])
        cid = try_claim_lease(gh, REPO, ISSUE, "bot-A", "1", now=NOW)
        self.assertIsNotNone(cid, "malformed lease comment must be ignored")

    # 9. TestBotIDDefaultFormat
    def test_bot_id_default_format(self):
        with patch_dict(os.environ, {}, keys=("BOT_ID",)):
            bid = get_bot_id("7")
        # Deterministic shape: claude-bot-py-{host}-worker-{id}
        self.assertRegex(bid, r"^claude-bot-py-.+-worker-7$")
        # Explicit BOT_ID wins.
        with patch_dict(os.environ, {"BOT_ID": "claude-bot-go-bigmem-worker-1"}, keys=("BOT_ID",)):
            self.assertEqual(get_bot_id("1"), "claude-bot-go-bigmem-worker-1")

    # --- extra protocol edge coverage ---

    def test_default_bot_id_uses_hostname(self):
        import socket as _socket
        bid = default_bot_id("3")
        self.assertEqual(bid, f"claude-bot-py-{_socket.gethostname()}-worker-3")

    def test_released_lease_is_treated_as_available(self):
        # A released lease must not block a new claim.
        released = (LEASE_RELEASED_MARKER + "\n🤖 Released: merged earlier")
        gh = FakeGH(existing_comments=[{"id": 1, "body": released}])
        cid = try_claim_lease(gh, REPO, ISSUE, "bot-A", "1", now=NOW)
        self.assertIsNotNone(cid)

    def test_render_round_trips_through_parse(self):
        body = build_lease_body("claude-bot-py-bigmem-worker-1", "130", now=NOW)
        parsed = parse_lease(body)
        self.assertTrue(parsed["active"])
        self.assertFalse(parsed["released"])
        self.assertEqual(parsed["bot_id"], "claude-bot-py-bigmem-worker-1")
        self.assertEqual(parsed["job_id"], "130")
        self.assertEqual(parsed["started"], NOW)
        self.assertEqual(parsed["last_heartbeat"], NOW)
        self.assertEqual(parsed["expires"], NOW + timedelta(minutes=5))


class TestLeaseHeartbeatTimer(unittest.TestCase):
    """The threading.Timer heartbeat refreshes the lease on cadence."""

    def test_timer_refreshes_then_stops(self):
        started = NOW
        before = build_lease_body("bot-A", "1", started=started, now=NOW)
        gh = FakeGH(existing_comments=[{"id": 100, "body": before}])
        # Use a tiny interval so the test is fast.
        from bot_lease import LeaseHeartbeat
        hb = LeaseHeartbeat(gh, REPO, 100, "bot-A", "1", started=started,
                            interval_sec=0.05)
        hb.start()
        # Wait long enough for at least one tick.
        import time as _time
        _time.sleep(0.25)
        hb.stop()
        patch_calls = [c for c in gh.calls if len(c) > 3 and c[3] == "PATCH"]
        self.assertGreaterEqual(len(patch_calls), 1,
                                "heartbeat timer should have refreshed the comment")


# ---------------------------------------------------------------------------
# tiny test helpers
# ---------------------------------------------------------------------------

class _patch_dict:
    """Context manager that temporarily sets/clears env keys."""

    def __init__(self, env, updates, keys=()):
        self.env = env
        self.updates = updates
        self.keys = keys
        self._saved = {}

    def __enter__(self):
        for k in list(self.updates.keys()) + list(self.keys):
            self._saved[k] = self.env.get(k)
        for k, v in self.updates.items():
            if v is None:
                self.env.pop(k, None)
            else:
                self.env[k] = v
        return self

    def __exit__(self, *exc):
        for k, v in self._saved.items():
            if v is None:
                self.env.pop(k, None)
            else:
                self.env[k] = v
        return False


def patch_dict(env, updates, keys=()):
    return _patch_dict(env, updates, keys)


if __name__ == "__main__":
    unittest.main()

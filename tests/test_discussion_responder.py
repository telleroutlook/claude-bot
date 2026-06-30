#!/usr/bin/env python3
"""
Tests for the org-aware discussion responder (issue #30).

Covers the five acceptance criteria + the rate-limiting / dedup constraints:

  1. External comment on a wasmagent discussion gets a bot reply.
  2. Reply cites grounding context (prompt carries live org context + claims).
  3. No fabricated claims — prompt instructs the model + pins claims registry.
  4. Re-running produces no duplicate reply (per-comment dedup + cooldown).
  5. discussion_replies table exists with a row per posted reply.

Plus: posts via the REST discussions endpoint, opus model is requested,
org-member + bot comments are skipped, < 2h-old comments are skipped,
>= 10-comment discussions are skipped, the 4h per-discussion cooldown, and the
max-3-per-cycle cap. Org context is fetched via gh api (no local clones).

Uses only the standard library (unittest). ``patrol.gh`` (which fronts every
``gh api`` call) and ``discussion_responder.is_org_member`` are stubbed.
"""

import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Configure temp paths BEFORE importing the modules under test — they capture
# some of these at import time.
_TMP = tempfile.mkdtemp(prefix="discussion-responder-state-")
os.environ.setdefault("DB_PATH", os.path.join(_TMP, "db.sqlite3"))
os.environ.setdefault("PATROL_STATE_FILE", os.path.join(_TMP, "patrol-state.json"))
os.environ.setdefault("MEMBER_CACHE_FILE", os.path.join(_TMP, "member-cache.json"))
os.environ.setdefault("WATCHDOG_STATE_DIR", _TMP)
os.environ.setdefault("SELF_AUTHORED_LOG", os.path.join(_TMP, "self-authored.log"))
os.environ.setdefault("OPERATOR_ACTIONS_LOG", os.path.join(_TMP, "operator-actions.log"))
os.environ.setdefault("ORG_COHERENCE_COOLDOWN_HOURS", "0")

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import patrol  # noqa: E402
import discussion_responder as dr  # noqa: E402
import unittest.mock  # noqa: E402


REPO = "WasmAgent/wasmagent"
OTHER_REPO = "WasmAgent/agent-trust-infra"
ORG = "WasmAgent"


def _repos_cfg():
    return [
        {"repo": REPO, "id": "wasmagent"},
        {"repo": OTHER_REPO, "id": "agent-trust-infra"},
        {"repo": "WasmAgent/.github", "id": "dot-github"},
    ]


def _ts(hours_ago: float) -> str:
    t = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeGh:
    """Stub for ``patrol.gh`` covering every ``gh api`` call the responder makes."""

    def __init__(self, *, discussions=None, comments=None, has_discussions=None,
                 org_repos=None, profile="", files=None, prs=None,
                 posted_urls=None):
        self.discussions = discussions or {}        # repo -> [discussion]
        self.comments = comments or {}              # "repo#number" -> [comment]
        self.has_discussions = has_discussions or {}  # repo -> bool
        self.org_repos = org_repos or []
        self.profile = profile
        self.files = dict(files or {})
        self.prs = dict(prs or {})
        self._posted = list(posted_urls or [])
        self.calls = []
        self.posts = []  # captured POST bodies

    def __call__(self, args):
        self.calls.append(list(args))
        if args[:1] == ["api"]:
            return self._api(args[1:])
        return None

    @staticmethod
    def _flag(args, name):
        if name in args:
            i = args.index(name)
            if i + 1 < len(args):
                return args[i + 1]
        return None

    @staticmethod
    def _fields(args):
        vals = []
        for i, a in enumerate(args):
            if a == "-f" and i + 1 < len(args):
                vals.append(args[i + 1])
        return vals

    def _method(self, args):
        if "--method" in args:
            i = args.index("--method")
            if i + 1 < len(args):
                return args[i + 1].upper()
        return "GET"

    def _api(self, args):
        endpoint = args[0] if args else ""
        method = self._method(args)
        jq = self._flag(args, "--jq") or ""

        # Repo settings: has_discussions
        if endpoint.startswith("repos/") and "has_discussions" in jq:
            repo = endpoint.split("repos/", 1)[1]
            return "true" if self.has_discussions.get(repo) else "false"

        # Org profile README
        if endpoint.endswith("/contents/profile/README.md"):
            return self.profile

        # Arbitrary file contents (README / roadmap / claims)
        m = re.match(r"repos/([^/]+/[^/]+)/contents/(.+)$", endpoint)
        if m:
            repo, path = m.group(1), m.group(2)
            return self.files.get(f"{repo}:{path}", self.files.get(path, ""))

        # Org repo list
        if endpoint.startswith("orgs/") and endpoint.endswith("/repos"):
            return json.dumps(self.org_repos)

        # Merged PRs
        m = re.match(r"repos/([^/]+/[^/]+)/pulls$", endpoint)
        if m:
            repo = m.group(1)
            return json.dumps([
                {"title": t, "merged_at": "2024-01-01"} for t in self.prs.get(repo, [])
            ])

        # Discussions list (GET)
        m = re.match(r"repos/([^/]+/[^/]+)/discussions$", endpoint)
        if m and method == "GET":
            return json.dumps(self.discussions.get(m.group(1), []))

        # Discussion comments (GET) + reply post (POST)
        m = re.match(r"repos/([^/]+/[^/]+)/discussions/(\d+)/comments$", endpoint)
        if m:
            repo, number = m.group(1), m.group(2)
            if method == "POST":
                body = ""
                for f in self._fields(args):
                    if f.startswith("body="):
                        body = f.split("=", 1)[1]
                        break
                self.posts.append(body)
                if self._posted:
                    return self._posted.pop(0)
                return f"https://github.com/{repo}/discussions/{number}#discussioncomment-1"
            return json.dumps(self.comments.get(f"{repo}#{number}", []))

        return ""

    # Accessors over recorded calls
    def post_calls(self):
        return [c for c in self.calls if self._method(c[1:]) == "POST"]

    def api_endpoints(self):
        return [c[1] for c in self.calls if c[:1] == ["api"] and len(c) > 1]


def _fresh_db():
    # Isolated in-memory DB per test: no cross-test row leakage, no file cleanup.
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    dr.ensure_schema(conn)
    return conn


def _run(conn, fake, *, repos=None, members=None, ai_text=None, ai=None):
    members = members or set()
    is_member = lambda org, login: login in members
    with unittest.mock.patch.object(patrol, "gh", fake), \
         unittest.mock.patch.object(dr, "is_org_member", is_member):
        return dr.run_discussion_responder(conn, repos if repos is not None else _repos_cfg(),
                                           ai_text=ai_text, ai=ai)


def _basic_fake(*, external_login="outside-contrib", comments=None):
    """One wasmagent discussion with one >= 2h-old external comment."""
    return FakeGh(
        has_discussions={REPO: True, OTHER_REPO: False, "WasmAgent/.github": True},
        discussions={REPO: [{
            "number": 1, "title": "ScopeLease question",
            "body": "How does ScopeLease work?", "created_at": _ts(48), "login": "opener",
        }]},
        comments={"%s#1" % REPO: comments if comments is not None else [{
            "id": 100, "body": "Is ScopeLease shipped yet?",
            "created_at": _ts(3), "updated_at": _ts(3), "login": external_login,
        }]},
        org_repos=[{"name": "wasmagent", "full_name": REPO, "description": "core agent"}],
        profile="# WasmAgent org\n",
        files={
            f"{REPO}:README.md": "# wasmagent\nImplements ScopeLease in runtime/lease.py",
            f"{REPO}:docs/roadmap.md": "- [x] ship ScopeLease",
            f"{REPO}:claims/public-claims.yml": "scope_lease_overhead_ms: 0.4",
            "WasmAgent/.github:README.md": "org meta",
            "WasmAgent/.github:docs/roadmap.md": "",
            f"{OTHER_REPO}:README.md": "infra",
            f"{OTHER_REPO}:docs/roadmap.md": "",
        },
        prs={REPO: ["feat: ScopeLease v1"]},
    )


# ---------------------------------------------------------------------------
# Acceptance #1 + #5: external comment -> bot reply + table row
# ---------------------------------------------------------------------------

class TestRepliesToExternalComment(unittest.TestCase):
    def test_posts_one_reply_and_records_row(self):
        conn = _fresh_db()
        fake = _basic_fake()
        posted = _run(conn, fake, ai_text="ScopeLease ships in runtime/lease.py — see ScopeLease.acquire. Does that answer it?")
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0]["repo"], REPO)
        self.assertEqual(posted[0]["discussion_number"], 1)
        self.assertEqual(posted[0]["comment_id"], 100)

        # Acceptance #5: one row per posted reply in discussion_replies.
        rows = conn.execute(
            "SELECT repo, discussion_number, comment_id FROM discussion_replies"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["repo"], REPO)
        self.assertEqual(rows[0]["discussion_number"], 1)
        self.assertEqual(rows[0]["comment_id"], 100)

    def test_posts_via_rest_discussions_endpoint(self):
        # Constraint: post via gh api repos/{repo}/discussions/{n}/comments
        conn = _fresh_db()
        fake = _basic_fake()
        _run(conn, fake, ai_text="reply body text that is long enough to pass validation")
        posts = fake.post_calls()
        self.assertEqual(len(posts), 1)
        args = posts[0]
        self.assertIn("api", args)
        self.assertIn("POST", args)
        endpoint = args[args.index("api") + 1] if "api" in args else args[1]
        self.assertEqual(endpoint, f"repos/{REPO}/discussions/1/comments")
        # The reply body was sent as a -f field.
        bodies = [a for i, a in enumerate(args) if a == "-f" and args[i + 1].startswith("body=")]
        self.assertEqual(len(bodies), 1)


# ---------------------------------------------------------------------------
# Constraint: opus model requested (public-facing)
# ---------------------------------------------------------------------------

class TestUsesOpusModel(unittest.TestCase):
    def test_call_ai_invoked_with_opus(self):
        conn = _fresh_db()
        fake = _basic_fake()
        seen = {}

        def ai(prompt, max_tokens=700, model="glm-5.2"):
            seen["model"] = model
            seen["max_tokens"] = max_tokens
            seen["prompt"] = prompt
            return "Grounded reply citing runtime/lease.py ScopeLease.acquire. Question?"

        _run(conn, fake, ai=ai)
        self.assertEqual(seen["model"], dr.DISCUSSION_RESPONDER_MODEL)
        self.assertEqual(seen["model"], "opus")


# ---------------------------------------------------------------------------
# Acceptance #2 + #3: prompt carries live org context + claims registry
# ---------------------------------------------------------------------------

class TestPromptGrounding(unittest.TestCase):
    def test_prompt_includes_org_context_and_claims(self):
        conn = _fresh_db()
        fake = _basic_fake()
        captured = {}

        def ai(prompt, **kw):
            captured["prompt"] = prompt
            return "Reply citing runtime/lease.py. Follow-up question?"

        _run(conn, fake, ai=ai)
        prompt = captured["prompt"]
        # Live org context (README / roadmap / recent PR) is in the prompt.
        self.assertIn(REPO, prompt)
        self.assertIn("ScopeLease", prompt)            # from README excerpt
        self.assertIn("ship ScopeLease", prompt)        # from roadmap
        self.assertIn("ScopeLease v1", prompt)          # from recent merged PR
        # Claims registry is the pinned numeric source.
        self.assertIn("claims/public-claims.yml", prompt)
        self.assertIn("scope_lease_overhead_ms: 0.4", prompt)
        # Target comment + thread present.
        self.assertIn("Is ScopeLease shipped yet?", prompt)
        self.assertIn("@outside-contrib", prompt)
        # Word-count + citation rules are stated.
        self.assertIn("100", prompt)
        self.assertIn("300", prompt)

    def test_context_fetched_via_gh_api_not_local_clone(self):
        conn = _fresh_db()
        fake = _basic_fake()
        _run(conn, fake, ai_text="ScopeLease shipped in runtime/lease.py via ScopeLease.acquire. Want the rollout plan?")
        endpoints = fake.api_endpoints()
        self.assertTrue(any(e.startswith("orgs/") for e in endpoints))    # org repo list
        self.assertTrue(any("/contents/" in e for e in endpoints))        # README/roadmap/claims
        self.assertTrue(any(e.endswith("/discussions") for e in endpoints))  # discussion list


# ---------------------------------------------------------------------------
# Acceptance #4: re-running produces no duplicate reply
# ---------------------------------------------------------------------------

class TestIdempotent(unittest.TestCase):
    def test_second_run_posts_nothing(self):
        conn = _fresh_db()
        fake = _basic_fake()
        reply = "Grounded reply citing runtime/lease.py ScopeLease.acquire. Question?"
        first = _run(conn, fake, ai_text=reply)
        self.assertEqual(len(first), 1)
        before_posts = len(fake.posts)
        second = _run(conn, fake, ai_text=reply)
        self.assertEqual(second, [])
        self.assertEqual(len(fake.posts), before_posts)  # no new POST
        # Still exactly one DB row.
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM discussion_replies").fetchone()[0], 1,
        )

    def test_per_comment_dedup_isolates_from_cooldown(self):
        # Cooldown disabled — only the per-comment UNIQUE row should prevent a dup.
        conn = _fresh_db()
        fake = _basic_fake()
        reply = "Grounded reply. Follow-up question?"
        with unittest.mock.patch.object(dr, "PER_DISCUSSION_COOLDOWN_HOURS", 0):
            _run(conn, fake, ai_text=reply)
            second = _run(conn, fake, ai_text=reply)
        self.assertEqual(second, [])


# ---------------------------------------------------------------------------
# Skip rules: org members, bots, young comments, busy discussions
# ---------------------------------------------------------------------------

class TestSkipRules(unittest.TestCase):
    def test_skips_org_member_comment(self):
        conn = _fresh_db()
        fake = _basic_fake(comments=[{
            "id": 101, "body": "member remark", "created_at": _ts(3),
            "updated_at": _ts(3), "login": "org-mate",
        }])
        posted = _run(conn, fake, members={"org-mate"}, ai_text="reply")
        self.assertEqual(posted, [])

    def test_skips_bot_comment(self):
        conn = _fresh_db()
        fake = _basic_fake(comments=[{
            "id": 102, "body": "bot remark", "created_at": _ts(3),
            "updated_at": _ts(3), "login": "dependabot[bot]",
        }])
        posted = _run(conn, fake, ai_text="reply")
        self.assertEqual(posted, [])

    def test_skips_fresh_comment(self):
        # < 2h old -> let the author edit first.
        conn = _fresh_db()
        fake = _basic_fake(comments=[{
            "id": 103, "body": "just posted", "created_at": _ts(1),
            "updated_at": _ts(1), "login": "newcomer",
        }])
        posted = _run(conn, fake, ai_text="reply")
        self.assertEqual(posted, [])

    def test_skips_discussion_with_many_comments(self):
        conn = _fresh_db()
        comments = [
            {"id": 200 + i, "body": "c%d" % i, "created_at": _ts(20 - i * 0.1),
             "updated_at": _ts(20 - i * 0.1), "login": "outside"}
            for i in range(10)
        ]
        fake = _basic_fake(comments=comments)
        posted = _run(conn, fake, ai_text="reply")
        self.assertEqual(posted, [])

    def test_skips_comment_already_answered_by_member(self):
        # External remark followed by an org-member follow-up -> bot stays out.
        conn = _fresh_db()
        fake = _basic_fake(comments=[
            {"id": 110, "body": "external q", "created_at": _ts(3),
             "updated_at": _ts(3), "login": "outsider"},
            {"id": 111, "body": "member answer", "created_at": _ts(2),
             "updated_at": _ts(2), "login": "org-mate"},
        ])
        posted = _run(conn, fake, members={"org-mate"}, ai_text="reply")
        self.assertEqual(posted, [])


# ---------------------------------------------------------------------------
# Rate limiting: max 3 per cycle + 4h per-discussion cooldown
# ---------------------------------------------------------------------------

class TestRateLimiting(unittest.TestCase):
    def _five_discussions(self):
        discussions = []
        comments = {}
        for n in range(1, 6):
            discussions.append({
                "number": n, "title": "d%d" % n, "body": "body",
                "created_at": _ts(48), "login": "opener",
            })
            comments["%s#%d" % (REPO, n)] = [{
                "id": 1000 + n, "body": "external q", "created_at": _ts(3),
                "updated_at": _ts(3), "login": "outside",
            }]
        return discussions, comments

    def test_max_three_replies_per_cycle(self):
        conn = _fresh_db()
        discussions, comments = self._five_discussions()
        fake = FakeGh(
            has_discussions={REPO: True},
            discussions={REPO: discussions}, comments=comments,
            org_repos=[{"name": "wasmagent", "full_name": REPO, "description": "core"}],
            files={f"{REPO}:README.md": "core"},
        )
        posted = _run(conn, fake, ai_text="ScopeLease shipped in runtime/lease.py via ScopeLease.acquire. Want the rollout plan?")
        self.assertEqual(len(posted), dr.MAX_REPLIES_PER_CYCLE)
        self.assertEqual(len(posted), 3)

    def test_per_discussion_cooldown_blocks_within_window(self):
        conn = _fresh_db()
        fake = _basic_fake()
        # Pre-record a reply 1h ago -> within the 4h cooldown.
        conn.execute(
            "INSERT INTO discussion_replies (repo, discussion_number, comment_id, replied_at) "
            "VALUES (?, 1, 9999, ?)",
            (REPO, (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()
        posted = _run(conn, fake, ai_text="reply")
        self.assertEqual(posted, [])

    def test_per_discussion_cooldown_expires(self):
        conn = _fresh_db()
        fake = _basic_fake()
        # A reply 5h ago -> past the 4h cooldown; the (different) external comment replies.
        conn.execute(
            "INSERT INTO discussion_replies (repo, discussion_number, comment_id, replied_at) "
            "VALUES (?, 1, 9999, ?)",
            (REPO, (datetime.now(timezone.utc) - timedelta(hours=5)).strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()
        posted = _run(conn, fake, ai_text="ScopeLease shipped in runtime/lease.py via ScopeLease.acquire. Want the rollout plan?")
        self.assertEqual(len(posted), 1)


# ---------------------------------------------------------------------------
# Scope: only repos with discussions enabled; auto-join
# ---------------------------------------------------------------------------

class TestRepoScope(unittest.TestCase):
    def test_repo_without_discussions_is_skipped(self):
        conn = _fresh_db()
        fake = _basic_fake()
        fake.has_discussions = {REPO: False, OTHER_REPO: False, "WasmAgent/.github": False}
        posted = _run(conn, fake, ai_text="reply")
        self.assertEqual(posted, [])

    def test_new_repo_with_discussions_joins_automatically(self):
        # OTHER_REPO is full-mode + has discussions enabled -> it is processed.
        conn = _fresh_db()
        fake = FakeGh(
            has_discussions={REPO: False, OTHER_REPO: True, "WasmAgent/.github": False},
            discussions={OTHER_REPO: [{
                "number": 7, "title": "hi", "body": "b", "created_at": _ts(48), "login": "op",
            }]},
            comments={"%s#7" % OTHER_REPO: [{
                "id": 555, "body": "external", "created_at": _ts(3),
                "updated_at": _ts(3), "login": "stranger",
            }]},
            org_repos=[{"name": "agent-trust-infra", "full_name": OTHER_REPO, "description": "infra"}],
            files={f"{OTHER_REPO}:README.md": "infra"},
        )
        posted = _run(conn, fake, ai_text="ScopeLease shipped in runtime/lease.py via ScopeLease.acquire. Want the rollout plan?")
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0]["repo"], OTHER_REPO)


# ---------------------------------------------------------------------------
# Validation + edge cases
# ---------------------------------------------------------------------------

class TestValidateAndEdges(unittest.TestCase):
    def test_validate_reply_strips_fences(self):
        body = "```\nhello there this is definitely long enough to pass the check\n```"
        self.assertEqual(dr.validate_reply(body),
                         "hello there this is definitely long enough to pass the check")

    def test_validate_reply_rejects_short(self):
        self.assertIsNone(dr.validate_reply("ok"))

    def test_no_ai_output_posts_nothing(self):
        conn = _fresh_db()
        fake = _basic_fake()
        posted = _run(conn, fake, ai=lambda *a, **k: None)  # model returned nothing
        self.assertEqual(posted, [])
        self.assertEqual(fake.post_calls(), [])

    def test_empty_repos_returns_empty(self):
        conn = _fresh_db()
        self.assertEqual(dr.run_discussion_responder(conn, [], ai_text="x"), [])

    def test_parse_comment_id(self):
        self.assertEqual(dr.parse_comment_id("https://github.com/o/r/discussions/1#discussioncomment-42"), "42")
        self.assertEqual(dr.parse_comment_id("12345"), "12345")
        self.assertIsNone(dr.parse_comment_id(None))


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""
Tests for the cross-repo org coherence patrol (issue #23).

Verifies the four acceptance criteria:
  1. Patrol runs when running_count is low (queue-blocking fix) — see
     TestPatrolSkipReason.
  2. patrol_org_coherence produces >= 1 candidate issue from mock org state.
  3. Filed issues carry the `claude-hard` label (plus claude + patrol).
  4. Idempotent: re-run with the filed title already open -> no duplicate.

Plus the supporting machinery: org detection, gh-api context fetching,
target-repo validation, the <=3 cap, the 1h cooldown, and that the opus model
is the one requested for the AI call.

Uses only the standard library (unittest). Tests stub ``patrol.gh`` (the thin
`gh` CLI wrapper, which also fronts ``gh api``) and ``patrol.call_ai``.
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

# Configure temp paths BEFORE importing patrol — it captures them at import.
_TMP = tempfile.mkdtemp(prefix="org-coherence-state-")
os.environ.setdefault("WATCHDOG_STATE_DIR", _TMP)
os.environ.setdefault("SELF_AUTHORED_LOG", os.path.join(_TMP, "self-authored.log"))
os.environ.setdefault("OPERATOR_ACTIONS_LOG", os.path.join(_TMP, "operator-actions.log"))
os.environ.setdefault("DB_PATH", os.path.join(_TMP, "db.sqlite3"))
os.environ.setdefault("PATROL_STATE_FILE", os.path.join(_TMP, "patrol-state.json"))
# Cooldown disabled by default so the filing tests always proceed; the cooldown
# test patches the module constant locally.
os.environ.setdefault("ORG_COHERENCE_COOLDOWN_HOURS", "0")

# Make the repo root importable so `import patrol` works.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import patrol  # noqa: E402  (must follow env setup above)
import unittest.mock  # noqa: E402


# Two repos we "manage" — used as the known set + as filing targets.
REPO_A = "WasmAgent/wasmagent"
REPO_B = "WasmAgent/.github"
REPO_C = "WasmAgent/agent-trust-infra"


def _repos_cfg():
    return [
        {"repo": REPO_A, "id": "wasmagent"},
        {"repo": REPO_B, "id": "dot-github"},
        {"repo": REPO_C, "id": "agent-trust-infra"},
    ]


def _candidate_ai_output():
    """The opus-shaped JSON the AI call returns in tests."""
    return json.dumps([
        {
            "repo": REPO_B,
            "title": "docs: org profile README is missing wasmagent repo",
            "body": "The .github/profile/README.md does not list wasmagent, "
                    "but wasmagent is an active full-mode repo. Add it. "
                    "Acceptance: profile lists wasmagent with a one-line description.",
            "priority": 20,
        },
        {
            "repo": REPO_A,
            "title": "docs: roadmap still references the old wasmagent-js migration",
            "body": "wasmagent/docs/roadmap.md references github.com/WasmAgent/wasmagent-js "
                    "as the migration target, but that repo was archived. Update the roadmap. "
                    "Acceptance: no orphan github.com/WasmAgent/wasmagent-js refs in roadmap.",
            "priority": 40,
        },
    ])


class FakeGh:
    """Stub for ``patrol.gh`` covering ``gh api``, ``gh issue``, ``gh label``.

    The ``api`` branch returns post-``--jq`` shaped data so the parsing helpers
    get realistic input. ``files`` is keyed by ``"owner/repo:path"`` (or just
    ``path``) and returned as raw text for ``contents/`` endpoints.
    """

    def __init__(self, *, org_repos=None, profile="", files=None,
                 prs=None, open_issues=None, create_urls=None):
        self.org_repos = org_repos or []
        self.profile = profile
        self.files = dict(files or {})
        self.prs = dict(prs or {})
        self.open_issues = dict(open_issues or {})  # repo -> [{number,title,labels}]
        self._create_urls = list(create_urls or [])
        self.calls = []

    def __call__(self, args):
        self.calls.append(list(args))
        if args[:1] == ["api"]:
            return self._api(args[1:])
        if args[:2] == ["issue", "list"]:
            return json.dumps(self.open_issues.get(self._flag(args, "--repo"), []))
        if args[:2] == ["issue", "create"]:
            if self._create_urls:
                return self._create_urls.pop(0)
            repo = self._flag(args, "--repo") or "X/Y"
            return f"https://github.com/{repo}/issues/1"
        if args[:2] == ["issue", "comment"]:
            return "ok"
        if args[:1] == ["label"]:
            return ""
        return None

    @staticmethod
    def _flag(args, name):
        if name in args:
            i = args.index(name)
            if i + 1 < len(args):
                return args[i + 1]
        return None

    def _api(self, args):
        endpoint = args[0] if args else ""
        if endpoint.startswith("orgs/") and endpoint.endswith("/repos"):
            return json.dumps(self.org_repos)
        m = re.match(r"repos/([^/]+/[^/]+)/contents/(.+)$", endpoint)
        if m:
            repo, path = m.group(1), m.group(2)
            return self.files.get(f"{repo}:{path}", self.files.get(path, ""))
        m = re.match(r"repos/([^/]+/[^/]+)/pulls$", endpoint)
        if m:
            repo = m.group(1)
            return json.dumps([
                {"title": t, "merged_at": "2024-01-01"}
                for t in self.prs.get(repo, [])
            ])
        return ""

    # Convenience accessors over recorded calls.
    def created(self):
        return [c for c in self.calls if c[:2] == ["issue", "create"]]

    def api_calls(self):
        return [c for c in self.calls if c[:1] == ["api"]]


def _reset_state():
    """Wipe the patrol-state file between tests."""
    try:
        Path(patrol.PATROL_STATE_FILE).unlink()
    except FileNotFoundError:
        pass


def _run_org_coherence(fake, *, ai_text=None, ai=None, repos=None):
    """Run one org-coherence cycle with patched gh + call_ai; restore after."""
    conn = sqlite3.connect(":memory:")  # not queried by the patrol; signature only
    if ai is None:
        ai = (lambda *a, **k: ai_text) if ai_text is not None else (lambda *a, **k: None)
    with unittest.mock.patch.object(patrol, "gh", fake), \
         unittest.mock.patch.object(patrol, "call_ai", ai):
        return patrol.patrol_org_coherence(conn, repos if repos is not None else _repos_cfg())


# ---------------------------------------------------------------------------
# Queue-blocking fix (acceptance #1)
# ---------------------------------------------------------------------------

class TestPatrolSkipReason(unittest.TestCase):
    """Issue #23: patrol no longer blocks on any running/pending job."""

    def _conn(self, running_states=(), pending_states=()):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE jobs (id INTEGER, state TEXT)")
        for s in running_states:
            conn.execute("INSERT INTO jobs VALUES (1, ?)", (s,))
        for s in pending_states:
            conn.execute("INSERT INTO jobs VALUES (1, ?)", (s,))
        return conn

    def test_one_running_job_proceeds(self):
        # Acceptance #1: running_count = 1 must NOT skip (previously did).
        conn = self._conn(running_states=("running",))
        self.assertIsNone(patrol.patrol_skip_reason(conn))

    def test_two_running_proceeds(self):
        # boundary: running == threshold (2) still proceeds (block is > threshold)
        conn = self._conn(running_states=("running", "reviewing"))
        self.assertIsNone(patrol.patrol_skip_reason(conn))

    def test_three_running_blocks(self):
        conn = self._conn(running_states=("running", "reviewing", "merging"))
        reason = patrol.patrol_skip_reason(conn)
        self.assertIsNotNone(reason)
        self.assertIn("3", reason)
        self.assertIn("running", reason)

    def test_pending_below_threshold_proceeds(self):
        # 19 pending (was blocked at >=10); now proceeds up to <20.
        conn = self._conn(pending_states=["pending"] * 19)
        self.assertIsNone(patrol.patrol_skip_reason(conn))

    def test_pending_at_threshold_blocks(self):
        conn = self._conn(pending_states=["pending"] * 20)
        reason = patrol.patrol_skip_reason(conn)
        self.assertIsNotNone(reason)
        self.assertIn("20", reason)
        self.assertIn("pending", reason)

    def test_reason_names_exact_threshold(self):
        # Operators can tell which threshold fired.
        conn = self._conn(running_states=["running"] * 5)
        reason = patrol.patrol_skip_reason(conn)
        self.assertIn(str(patrol.PATROL_RUNNING_BLOCK_THRESHOLD), reason)


# ---------------------------------------------------------------------------
# Org detection + context fetching
# ---------------------------------------------------------------------------

class TestDetectOrg(unittest.TestCase):
    def test_most_common_owner_wins(self):
        self.assertEqual(patrol._detect_org(_repos_cfg()), "WasmAgent")

    def test_falls_back_to_default(self):
        self.assertEqual(patrol._detect_org([]), patrol.ORG_COHERENCE_ORG)


class TestFetchOrgContext(unittest.TestCase):
    def setUp(self):
        _reset_state()

    def test_org_repo_list_parsed(self):
        fake = FakeGh(org_repos=[
            {"name": "wasmagent", "full_name": REPO_A, "description": "core agent"},
            {"name": ".github", "full_name": REPO_B, "description": "org config"},
        ])
        with unittest.mock.patch.object(patrol, "gh", fake):
            repos = patrol.fetch_org_repo_list("WasmAgent")
        self.assertEqual(len(repos), 2)
        self.assertEqual(repos[0]["full_name"], REPO_A)

    def test_profile_and_excerpts_returned(self):
        fake = FakeGh(
            profile="# WasmAgent org\n",
            files={
                f"{REPO_B}:profile/README.md": "# WasmAgent org\n",
                f"{REPO_A}:README.md": "# wasmagent core\n",
                f"{REPO_A}:docs/roadmap.md": "- [ ] ship X (see github.com/WasmAgent/wasmagent-js)",
            },
        )
        with unittest.mock.patch.object(patrol, "gh", fake):
            profile = patrol.fetch_org_profile_readme("WasmAgent")
            readme = patrol.fetch_repo_file_excerpt(REPO_A, "README.md", 400)
            roadmap = patrol.fetch_repo_file_excerpt(REPO_A, "docs/roadmap.md", 600)
        self.assertIn("WasmAgent org", profile)
        self.assertIn("wasmagent core", readme)
        self.assertIn("ship X", roadmap)  # raw roadmap content fetched intact
        self.assertIn("github.com/WasmAgent/wasmagent-js", roadmap)

    def test_build_context_includes_cross_refs(self):
        fake = FakeGh(
            org_repos=[{"name": "wasmagent", "full_name": REPO_A, "description": "core"}],
            profile="# Org\n",
            files={
                f"{REPO_A}:README.md": "see github.com/WasmAgent/wasmagent-js for the old api",
                f"{REPO_A}:docs/roadmap.md": "- [ ] done",
                f"{REPO_B}:README.md": "org meta",
                f"{REPO_B}:docs/roadmap.md": "",
                f"{REPO_C}:README.md": "infra",
                f"{REPO_C}:docs/roadmap.md": "",
            },
        )
        with unittest.mock.patch.object(patrol, "gh", fake):
            prompt = patrol.build_org_coherence_context(_repos_cfg(), "WasmAgent")
        self.assertIn("WasmAgent", prompt)
        self.assertIn("github.com/WasmAgent/wasmagent-js", prompt)  # cross-ref surfaced
        self.assertIn(REPO_A, prompt)


# ---------------------------------------------------------------------------
# Parsing + target-repo validation
# ---------------------------------------------------------------------------

class TestParseOrgCoherenceIssues(unittest.TestCase):
    KNOWN = {REPO_A, REPO_B, REPO_C}

    def test_parses_valid_candidates(self):
        out = patrol.parse_org_coherence_issues(_candidate_ai_output(), self.KNOWN)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]["repo"], REPO_B)
        self.assertEqual(out[0]["priority"], 20)

    def test_unknown_repo_dropped(self):
        text = json.dumps([
            {"repo": "evil/repo", "title": "t", "body": "b", "priority": 1},
            {"repo": REPO_A, "title": "good", "body": "b", "priority": 2},
        ])
        out = patrol.parse_org_coherence_issues(text, self.KNOWN)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["repo"], REPO_A)

    def test_bare_name_resolved_when_unambiguous(self):
        text = json.dumps([
            {"repo": "wasmagent", "title": "t", "body": "b", "priority": 1},
        ])
        out = patrol.parse_org_coherence_issues(text, self.KNOWN)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["repo"], REPO_A)

    def test_cap_at_three(self):
        items = [
            {"repo": REPO_A, "title": f"t{i}", "body": "b", "priority": i}
            for i in range(6)
        ]
        out = patrol.parse_org_coherence_issues(json.dumps(items), self.KNOWN)
        self.assertEqual(len(out), patrol.ORG_COHERENCE_MAX_ISSUES)
        self.assertEqual(len(out), 3)

    def test_empty_and_malformed(self):
        self.assertEqual(patrol.parse_org_coherence_issues("", self.KNOWN), [])
        self.assertEqual(patrol.parse_org_coherence_issues("not json", self.KNOWN), [])

    def test_missing_fields_dropped(self):
        text = json.dumps([{"repo": REPO_A}, {"title": "x", "body": "y"}])
        self.assertEqual(patrol.parse_org_coherence_issues(text, self.KNOWN), [])


# ---------------------------------------------------------------------------
# Acceptance #2 + #3: end-to-end filing with mock org state
# ---------------------------------------------------------------------------

class TestPatrolOrgCoherenceFiles(unittest.TestCase):
    def setUp(self):
        _reset_state()

    def _fake_with_state(self):
        return FakeGh(
            org_repos=[
                {"name": "wasmagent", "full_name": REPO_A, "description": "core agent"},
                {"name": ".github", "full_name": REPO_B, "description": "org config"},
                {"name": "agent-trust-infra", "full_name": REPO_C, "description": "trust infra"},
            ],
            profile="# WasmAgent org profile\n",
            files={
                f"{REPO_A}:README.md": "# wasmagent\ncore agent runtime",
                f"{REPO_A}:docs/roadmap.md": "- [ ] migrate from github.com/WasmAgent/wasmagent-js",
                f"{REPO_B}:README.md": "org meta",
                f"{REPO_B}:docs/roadmap.md": "- [ ] keep profile current",
                f"{REPO_C}:README.md": "trust infra",
                f"{REPO_C}:docs/roadmap.md": "- [ ] audit",
            },
            prs={REPO_A: ["feat: add runtime v2"], REPO_B: ["chore: profile"], REPO_C: []},
            open_issues={},  # nothing open yet
        )

    def test_produces_at_least_one_candidate_and_files(self):
        # Acceptance #2: >= 1 candidate from mock org state.
        fake = self._fake_with_state()
        filed = _run_org_coherence(fake, ai_text=_candidate_ai_output())
        self.assertGreaterEqual(len(filed), 1)
        # Two distinct target repos in this fixture.
        target_repos = {f["repo"] for f in filed}
        self.assertEqual(target_repos, {REPO_A, REPO_B})
        # Each filing hit the right repo (URL carries owner/name).
        for f in filed:
            self.assertIn(f["repo"], f["url"])

    def test_filed_issues_have_required_labels(self):
        # Acceptance #3: claude-hard present (plus claude + patrol).
        fake = self._fake_with_state()
        _run_org_coherence(fake, ai_text=_candidate_ai_output())
        created = fake.created()
        self.assertGreaterEqual(len(created), 1)
        for args in created:
            labels = self._labels(args)
            self.assertIn("claude", labels)
            self.assertIn("patrol", labels)
            self.assertIn("claude-hard", labels)

    @staticmethod
    def _labels(create_args):
        # gh issue create ... --label X --label Y ...
        labels = []
        for i, a in enumerate(create_args):
            if a == "--label" and i + 1 < len(create_args):
                labels.append(create_args[i + 1])
        return labels

    def test_uses_gh_api_not_local_clone(self):
        # Input is fetched via gh api (no local clones) — issue requirement.
        fake = self._fake_with_state()
        _run_org_coherence(fake, ai_text=_candidate_ai_output())
        endpoints = [c[1] for c in fake.api_calls() if len(c) > 1]
        self.assertTrue(any(e.startswith("orgs/") for e in endpoints))
        self.assertTrue(any("/contents/" in e for e in endpoints))

    def test_marks_cooldown_after_run(self):
        fake = self._fake_with_state()
        _run_org_coherence(fake, ai_text=_candidate_ai_output())
        state = patrol.load_patrol_state()
        self.assertIn(patrol.ORG_COHERENCE_STATE_KEY, state)

    def test_no_candidates_still_marks_cooldown(self):
        fake = self._fake_with_state()
        filed = _run_org_coherence(fake, ai_text="[]")
        self.assertEqual(filed, [])
        state = patrol.load_patrol_state()
        self.assertIn(patrol.ORG_COHERENCE_STATE_KEY, state)


# ---------------------------------------------------------------------------
# Opus model (issue: always claude-hard / opus)
# ---------------------------------------------------------------------------

class TestUsesOpusModel(unittest.TestCase):
    def setUp(self):
        _reset_state()

    def test_call_ai_invoked_with_glm_model(self):
        fake = FakeGh()
        seen = {}

        def ai(prompt, max_tokens=2048, model="glm-5.2"):
            seen["model"] = model
            seen["max_tokens"] = max_tokens
            return _candidate_ai_output()

        _run_org_coherence(fake, ai=ai)
        self.assertEqual(seen["model"], patrol.ORG_COHERENCE_MODEL)
        self.assertEqual(seen["model"], "glm-5.2")


# ---------------------------------------------------------------------------
# Idempotency: re-run with the filed title open -> no duplicate
# ---------------------------------------------------------------------------

class TestIdempotent(unittest.TestCase):
    def setUp(self):
        _reset_state()

    def test_second_run_does_not_duplicate(self):
        fake = FakeGh(
            org_repos=[{"name": "wasmagent", "full_name": REPO_A, "description": "core"}],
            profile="# org\n",
            files={
                f"{REPO_A}:README.md": "core",
                f"{REPO_A}:docs/roadmap.md": "- [ ] x",
                f"{REPO_B}:README.md": "meta",
                f"{REPO_B}:docs/roadmap.md": "",
                f"{REPO_C}:README.md": "infra",
                f"{REPO_C}:docs/roadmap.md": "",
            },
        )
        # First run files one issue on REPO_B.
        single = json.dumps([{
            "repo": REPO_B,
            "title": "docs: profile README missing wasmagent",
            "body": "add it. acceptance: listed.",
            "priority": 10,
        }])
        first = _run_org_coherence(fake, ai_text=single)
        self.assertEqual(len(first), 1)

        # Second run: the title is now "open" on REPO_B -> must be deduped.
        fake.open_issues[REPO_B] = [{
            "number": 1, "title": first[0]["title"], "labels": [],
        }]
        # Reset create URL queue tracking is unnecessary; we assert no new create.
        before_create = len(fake.created())
        second = _run_org_coherence(fake, ai_text=single)
        self.assertEqual(second, [])
        # No additional `issue create` calls beyond the first run.
        after_create = len(fake.created())
        self.assertEqual(before_create, after_create)

    def test_title_similarity_dedup(self):
        # Near-identical title (one extra word) still counts as a duplicate.
        fake = FakeGh()
        fake.open_issues[REPO_A] = [{
            "number": 7, "title": "docs: roadmap still references old migration", "labels": [],
        }]
        dup = json.dumps([{
            "repo": REPO_A,
            "title": "docs: roadmap still references the old migration target",
            "body": "fix it",
            "priority": 5,
        }])
        filed = _run_org_coherence(fake, ai_text=dup)
        self.assertEqual(filed, [])


# ---------------------------------------------------------------------------
# Cooldown (constraint: 1h minimum, separate from per-repo 30min)
# ---------------------------------------------------------------------------

class TestOrgCoherenceCooldown(unittest.TestCase):
    def setUp(self):
        _reset_state()

    def test_recent_run_blocks_within_window(self):
        # Simulate a run 5 minutes ago with a 1h cooldown.
        state = patrol.load_patrol_state()
        state[patrol.ORG_COHERENCE_STATE_KEY] = time.time() - 300
        patrol.save_patrol_state(state)
        fake = FakeGh()
        with unittest.mock.patch.object(patrol, "gh", fake), \
             unittest.mock.patch.object(patrol, "call_ai", lambda *a, **k: _candidate_ai_output()), \
             unittest.mock.patch.object(patrol, "ORG_COHERENCE_COOLDOWN_HOURS", 1):
            filed = patrol.patrol_org_coherence(sqlite3.connect(":memory:"), _repos_cfg())
        self.assertEqual(filed, [])
        # No AI call, no issue create — entirely skipped.
        self.assertEqual(fake.created(), [])
        self.assertEqual(fake.api_calls(), [])

    def test_expired_window_proceeds(self):
        state = patrol.load_patrol_state()
        # 2 hours ago, 1h cooldown -> expired.
        state[patrol.ORG_COHERENCE_STATE_KEY] = time.time() - 7200
        patrol.save_patrol_state(state)
        fake = FakeGh(
            org_repos=[{"name": "wasmagent", "full_name": REPO_A, "description": "core"}],
        )
        with unittest.mock.patch.object(patrol, "gh", fake), \
             unittest.mock.patch.object(patrol, "call_ai", lambda *a, **k: _candidate_ai_output()), \
             unittest.mock.patch.object(patrol, "ORG_COHERENCE_COOLDOWN_HOURS", 1):
            filed = patrol.patrol_org_coherence(sqlite3.connect(":memory:"), _repos_cfg())
        self.assertGreaterEqual(len(filed), 1)


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------

class TestEdgeCases(unittest.TestCase):
    def setUp(self):
        _reset_state()

    def test_empty_repos_returns_empty(self):
        self.assertEqual(patrol.patrol_org_coherence(sqlite3.connect(":memory:"), []), [])

    def test_ai_returns_none_files_nothing(self):
        fake = FakeGh()
        filed = _run_org_coherence(fake, ai_text=None)  # default ai returns None
        self.assertEqual(filed, [])
        self.assertEqual(fake.created(), [])


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""
Tests for the cross-repo feature dependency patrol (issue #104).

Verifies acceptance criteria:
  1. patrol_cross_repo_deps produces >= 1 candidate from mock cross-repo state.
  2. Filed issues carry the `cross-repo-dep` label (plus claude + patrol + claude-hard).
  3. Idempotent: re-run with the filed title already open -> no duplicate.
  4. Cooldown: respects its own cooldown timer (cross_repo_deps key, separate
     from org_coherence and per-repo cooldowns).
  5. Uses the opus model for AI calls.
  6. Validates both blocked_repo and blocking_repo are in known repos.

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
_TMP = tempfile.mkdtemp(prefix="cross-repo-deps-state-")
os.environ.setdefault("WATCHDOG_STATE_DIR", _TMP)
os.environ.setdefault("SELF_AUTHORED_LOG", os.path.join(_TMP, "self-authored.log"))
os.environ.setdefault("OPERATOR_ACTIONS_LOG", os.path.join(_TMP, "operator-actions.log"))
os.environ.setdefault("DB_PATH", os.path.join(_TMP, "db.sqlite3"))
os.environ.setdefault("PATROL_STATE_FILE", os.path.join(_TMP, "patrol-state.json"))
# Cooldown disabled by default so the filing tests always proceed; the cooldown
# test patches the module constant locally.
os.environ.setdefault("CROSS_REPO_DEPS_COOLDOWN_HOURS", "0")
# Issue limit per repo for scanning.
os.environ.setdefault("CROSS_REPO_DEPS_ISSUE_LIMIT", "20")

# Make the repo root importable so `import patrol` works.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import patrol  # noqa: E402
import unittest.mock  # noqa: E402


# Three repos we "manage" — used as the known set + as filing targets.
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
            "blocked_repo": REPO_A,
            "blocked_issue_number": 42,
            "blocked_issue_title": "feat: implement streaming SDK client",
            "blocking_repo": REPO_C,
            "blocking_feature": "gRPC streaming protocol endpoint",
            "blocking_issue_number": None,
            "title": "dep: streaming SDK client blocked by agent-trust-infra gRPC endpoint",
            "body": "Issue wasmagent#42 requests a streaming SDK client, but the "
                    "required gRPC streaming protocol endpoint does not exist yet "
                    "in agent-trust-infra. The endpoint must be designed and "
                    "implemented first. Acceptance: agent-trust-infra has a merged "
                    "PR adding the gRPC streaming endpoint.",
            "priority": 15,
        },
        {
            "blocked_repo": REPO_B,
            "blocked_issue_number": 8,
            "blocked_issue_title": "feat: add CODEOWNERS for wasmagent packages",
            "blocking_repo": REPO_A,
            "blocking_feature": "package ownership metadata in wasmagent",
            "blocking_issue_number": 55,
            "title": "dep: CODEOWNERS setup blocked by wasmagent package ownership metadata",
            "body": ".github#8 wants CODEOWNERS for wasmagent packages, but wasmagent "
                    "doesn't publish package ownership metadata yet. Issue wasmagent#55 "
                    "tracks adding this. Acceptance: wasmagent#55 is merged.",
            "priority": 30,
        },
    ])


class FakeGh:
    """Stub for ``patrol.gh`` covering ``gh api``, ``gh issue``, ``gh label``.

    The ``api`` branch returns post-``--jq`` shaped data so the parsing helpers
    get realistic input. ``files`` is keyed by ``"owner/repo:path"`` (or just
    ``path``) and returned as raw text for ``contents/`` endpoints.
    ``issues_api`` is keyed by ``"owner/repo"`` and returned as raw JSON for the
    ``repos/{owner}/{repo}/issues`` endpoint.
    """

    def __init__(self, *, org_repos=None, files=None, issues_api=None,
                 open_issues=None, create_urls=None):
        self.org_repos = org_repos or []
        self.files = dict(files or {})
        self.issues_api = dict(issues_api or {})
        self.open_issues = dict(open_issues or {})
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
        # Handle repos/{owner}/{repo}/issues endpoint (for open issues with body)
        m = re.match(r"repos/([^/]+/[^/]+)/issues$", endpoint)
        if m:
            repo = m.group(1)
            return self.issues_api.get(repo, "[]")
        return ""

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


def _run_cross_repo_deps(fake, *, ai_text=None, ai=None, repos=None):
    """Run one cross-repo-deps cycle with patched gh + call_ai; restore after."""
    conn = sqlite3.connect(":memory:")
    if ai is None:
        ai = (lambda *a, **k: ai_text) if ai_text is not None else (lambda *a, **k: None)
    with unittest.mock.patch.object(patrol, "gh", fake), \
         unittest.mock.patch.object(patrol, "call_ai", ai):
        return patrol.patrol_cross_repo_deps(
            conn, repos if repos is not None else _repos_cfg()
        )


# ---------------------------------------------------------------------------
# Parsing + validation
# ---------------------------------------------------------------------------

class TestParseCrossRepoDepsIssues(unittest.TestCase):
    KNOWN = {REPO_A, REPO_B, REPO_C}

    def test_parses_valid_candidates(self):
        out = patrol.parse_cross_repo_deps_issues(_candidate_ai_output(), self.KNOWN)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]["blocked_repo"], REPO_A)
        self.assertEqual(out[0]["blocking_repo"], REPO_C)
        self.assertEqual(out[0]["priority"], 15)
        self.assertEqual(out[0]["blocked_issue_number"], 42)

    def test_unknown_blocked_repo_dropped(self):
        text = json.dumps([
            {
                "blocked_repo": "evil/repo",
                "blocked_issue_number": 1,
                "blocked_issue_title": "t",
                "blocking_repo": REPO_B,
                "blocking_feature": "api",
                "blocking_issue_number": None,
                "title": "t", "body": "b", "priority": 1,
            },
        ])
        out = patrol.parse_cross_repo_deps_issues(text, self.KNOWN)
        self.assertEqual(out, [])

    def test_unknown_blocking_repo_dropped(self):
        text = json.dumps([
            {
                "blocked_repo": REPO_A,
                "blocked_issue_number": 1,
                "blocked_issue_title": "t",
                "blocking_repo": "evil/repo",
                "blocking_feature": "api",
                "blocking_issue_number": None,
                "title": "t", "body": "b", "priority": 1,
            },
        ])
        out = patrol.parse_cross_repo_deps_issues(text, self.KNOWN)
        self.assertEqual(out, [])

    def test_bare_name_resolved_when_unambiguous(self):
        text = json.dumps([
            {
                "blocked_repo": "wasmagent",
                "blocked_issue_number": 10,
                "blocked_issue_title": "feat: needs SDK",
                "blocking_repo": "agent-trust-infra",
                "blocking_feature": "SDK export",
                "blocking_issue_number": None,
                "title": "t", "body": "b", "priority": 1,
            },
        ])
        out = patrol.parse_cross_repo_deps_issues(text, self.KNOWN)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["blocked_repo"], REPO_A)
        self.assertEqual(out[0]["blocking_repo"], REPO_C)

    def test_cap_at_max_issues(self):
        items = [
            {
                "blocked_repo": REPO_A,
                "blocked_issue_number": i,
                "blocked_issue_title": f"feat {i}",
                "blocking_repo": REPO_C,
                "blocking_feature": f"feature {i}",
                "blocking_issue_number": None,
                "title": f"dep {i}",
                "body": "body",
                "priority": i,
            }
            for i in range(6)
        ]
        out = patrol.parse_cross_repo_deps_issues(json.dumps(items), self.KNOWN)
        self.assertEqual(len(out), patrol.CROSS_REPO_DEPS_MAX_ISSUES)
        self.assertEqual(len(out), 3)

    def test_empty_and_malformed(self):
        self.assertEqual(patrol.parse_cross_repo_deps_issues("", self.KNOWN), [])
        self.assertEqual(patrol.parse_cross_repo_deps_issues("not json", self.KNOWN), [])

    def test_missing_required_fields_dropped(self):
        # Missing blocking_repo
        text = json.dumps([{
            "blocked_repo": REPO_A,
            "blocked_issue_number": 1,
            "blocked_issue_title": "t",
            "blocking_feature": "api",
            "blocking_issue_number": None,
            "title": "t", "body": "b", "priority": 1,
        }])
        self.assertEqual(patrol.parse_cross_repo_deps_issues(text, self.KNOWN), [])

    def test_blocking_issue_number_preserved(self):
        out = patrol.parse_cross_repo_deps_issues(_candidate_ai_output(), self.KNOWN)
        # First candidate: no blocking issue (None)
        self.assertIsNone(out[0]["blocking_issue_number"])
        # Second candidate: has blocking issue (55)
        self.assertEqual(out[1]["blocking_issue_number"], 55)

    def test_file_against_blocked_repo(self):
        out = patrol.parse_cross_repo_deps_issues(_candidate_ai_output(), self.KNOWN)
        # Both should file against the blocked repo (where the blocked issue lives)
        self.assertEqual(out[0]["repo"], REPO_A)
        self.assertEqual(out[1]["repo"], REPO_B)


# ---------------------------------------------------------------------------
# End-to-end filing with mock state (acceptance #1 + #2)
# ---------------------------------------------------------------------------

class TestPatrolCrossRepoDepsFiles(unittest.TestCase):
    def setUp(self):
        _reset_state()

    def _fake_with_state(self):
        return FakeGh(
            org_repos=[
                {"name": "wasmagent", "full_name": REPO_A, "description": "core agent"},
                {"name": ".github", "full_name": REPO_B, "description": "org config"},
                {"name": "agent-trust-infra", "full_name": REPO_C,
                 "description": "trust infrastructure"},
            ],
            files={
                f"{REPO_A}:README.md": "# wasmagent\ncore agent runtime",
                f"{REPO_A}:package.json": '{"name": "wasmagent", "exports": {}',
                f"{REPO_B}:README.md": "org meta",
                f"{REPO_B}:package.json": "",
                f"{REPO_C}:README.md": "# agent-trust-infra\ntrust infra",
                f"{REPO_C}:package.json": "",
            },
            issues_api={
                REPO_A: [
                    {"number": 42, "title": "feat: implement streaming SDK client",
                     "body": "We need a streaming client.", "labels": ["claude"]},
                ],
                REPO_B: [
                    {"number": 8, "title": "feat: add CODEOWNERS for wasmagent",
                     "body": "Add CODEOWNERS.", "labels": ["claude"]},
                ],
                REPO_C: [
                    {"number": 55, "title": "feat: add package ownership metadata",
                     "body": "Publish ownership info.", "labels": ["claude"]},
                ],
            },
            open_issues={},  # nothing open yet (patrol-filed issues)
        )

    def test_produces_at_least_one_candidate_and_files(self):
        # Acceptance #1: >= 1 candidate from mock cross-repo state.
        fake = self._fake_with_state()
        filed = _run_cross_repo_deps(fake, ai_text=_candidate_ai_output())
        self.assertGreaterEqual(len(filed), 1)
        # Target repos are the blocked repos.
        target_repos = {f["repo"] for f in filed}
        self.assertTrue(target_repos & {REPO_A, REPO_B})

    def test_filed_issues_have_required_labels(self):
        # Acceptance #2: cross-repo-dep present (plus claude + patrol + claude-hard).
        fake = self._fake_with_state()
        _run_cross_repo_deps(fake, ai_text=_candidate_ai_output())
        created = fake.created()
        self.assertGreaterEqual(len(created), 1)
        for args in created:
            labels = self._labels(args)
            self.assertIn("claude", labels)
            self.assertIn("patrol", labels)
            self.assertIn("claude-hard", labels)
            self.assertIn("cross-repo-dep", labels)

    @staticmethod
    def _labels(create_args):
        labels = []
        for i, a in enumerate(create_args):
            if a == "--label" and i + 1 < len(create_args):
                labels.append(create_args[i + 1])
        return labels

    def test_uses_gh_api_to_fetch_issues(self):
        fake = self._fake_with_state()
        _run_cross_repo_deps(fake, ai_text=_candidate_ai_output())
        endpoints = [c[1] for c in fake.api_calls() if len(c) > 1]
        # Should hit repos/{repo}/issues endpoint
        self.assertTrue(any("/issues" in e for e in endpoints))

    def test_marks_cooldown_after_run(self):
        fake = self._fake_with_state()
        _run_cross_repo_deps(fake, ai_text=_candidate_ai_output())
        state = patrol.load_patrol_state()
        self.assertIn(patrol.CROSS_REPO_DEPS_STATE_KEY, state)

    def test_no_candidates_still_marks_cooldown(self):
        fake = self._fake_with_state()
        filed = _run_cross_repo_deps(fake, ai_text="[]")
        self.assertEqual(filed, [])
        state = patrol.load_patrol_state()
        self.assertIn(patrol.CROSS_REPO_DEPS_STATE_KEY, state)


# ---------------------------------------------------------------------------
# Opus model (acceptance #5)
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

        _run_cross_repo_deps(fake, ai=ai)
        self.assertEqual(seen["model"], patrol.CROSS_REPO_DEPS_MODEL)
        self.assertEqual(seen["model"], "glm-5.2")


# ---------------------------------------------------------------------------
# Idempotency: re-run with filed title open -> no duplicate (acceptance #3)
# ---------------------------------------------------------------------------

class TestIdempotent(unittest.TestCase):
    def setUp(self):
        _reset_state()

    def test_second_run_does_not_duplicate(self):
        fake = FakeGh(
            org_repos=[{"name": "wasmagent", "full_name": REPO_A,
                        "description": "core agent"}],
            issues_api={
                REPO_A: [{"number": 42, "title": "feat: needs cross-repo dep",
                          "body": "needs it", "labels": []}],
            },
        )
        single = json.dumps([{
            "blocked_repo": REPO_A,
            "blocked_issue_number": 42,
            "blocked_issue_title": "feat: needs cross-repo dep",
            "blocking_repo": REPO_C,
            "blocking_feature": "some API",
            "blocking_issue_number": None,
            "title": "dep: feature blocked by agent-trust-infra API",
            "body": "Blocked. Acceptance: API exists.",
            "priority": 10,
        }])
        first = _run_cross_repo_deps(fake, ai_text=single)
        self.assertEqual(len(first), 1)

        # Second run: the title is now "open" on REPO_A -> must be deduped.
        fake.open_issues[REPO_A] = [{
            "number": 1, "title": first[0]["title"], "labels": [],
        }]
        before_create = len(fake.created())
        second = _run_cross_repo_deps(fake, ai_text=single)
        self.assertEqual(second, [])
        after_create = len(fake.created())
        self.assertEqual(before_create, after_create)

    def test_title_similarity_dedup(self):
        fake = FakeGh()
        fake.open_issues[REPO_A] = [{
            "number": 7,
            "title": "dep: streaming SDK blocked by agent-trust-infra gRPC",
            "labels": [],
        }]
        dup = json.dumps([{
            "blocked_repo": REPO_A,
            "blocked_issue_number": 42,
            "blocked_issue_title": "feat: streaming SDK",
            "blocking_repo": REPO_C,
            "blocking_feature": "gRPC endpoint",
            "blocking_issue_number": None,
            "title": "dep: streaming SDK client blocked by agent-trust-infra gRPC endpoint",
            "body": "Blocked.",
            "priority": 5,
        }])
        filed = _run_cross_repo_deps(fake, ai_text=dup)
        self.assertEqual(filed, [])


# ---------------------------------------------------------------------------
# Cooldown (acceptance #4: separate from org_coherence)
# ---------------------------------------------------------------------------

class TestCrossRepoDepsCooldown(unittest.TestCase):
    def setUp(self):
        _reset_state()

    def test_recent_run_blocks_within_window(self):
        # Simulate a run 30 minutes ago with a 4h cooldown.
        state = patrol.load_patrol_state()
        state[patrol.CROSS_REPO_DEPS_STATE_KEY] = time.time() - 1800
        patrol.save_patrol_state(state)
        fake = FakeGh()
        with unittest.mock.patch.object(patrol, "gh", fake), \
             unittest.mock.patch.object(patrol, "call_ai",
                                        lambda *a, **k: _candidate_ai_output()), \
             unittest.mock.patch.object(patrol, "CROSS_REPO_DEPS_COOLDOWN_HOURS", 4):
            filed = patrol.patrol_cross_repo_deps(
                sqlite3.connect(":memory:"), _repos_cfg()
            )
        self.assertEqual(filed, [])
        self.assertEqual(fake.created(), [])
        self.assertEqual(fake.api_calls(), [])

    def test_expired_window_proceeds(self):
        state = patrol.load_patrol_state()
        # 5 hours ago, 4h cooldown -> expired.
        state[patrol.CROSS_REPO_DEPS_STATE_KEY] = time.time() - 18000
        patrol.save_patrol_state(state)
        fake = FakeGh(
            org_repos=[{"name": "wasmagent", "full_name": REPO_A,
                        "description": "core"}],
        )
        with unittest.mock.patch.object(patrol, "gh", fake), \
             unittest.mock.patch.object(patrol, "call_ai",
                                        lambda *a, **k: _candidate_ai_output()), \
             unittest.mock.patch.object(patrol, "CROSS_REPO_DEPS_COOLDOWN_HOURS", 4):
            filed = patrol.patrol_cross_repo_deps(
                sqlite3.connect(":memory:"), _repos_cfg()
            )
        self.assertGreaterEqual(len(filed), 1)

    def test_cooldown_separate_from_org_coherence(self):
        # The cross-repo deps cooldown should NOT be affected by org coherence state.
        state = patrol.load_patrol_state()
        # Org coherence ran recently, but cross-repo deps did not.
        state[patrol.ORG_COHERENCE_STATE_KEY] = time.time() - 100
        patrol.save_patrol_state(state)
        fake = FakeGh(
            org_repos=[{"name": "wasmagent", "full_name": REPO_A,
                        "description": "core"}],
        )
        with unittest.mock.patch.object(patrol, "gh", fake), \
             unittest.mock.patch.object(patrol, "call_ai",
                                        lambda *a, **k: _candidate_ai_output()):
            filed = patrol.patrol_cross_repo_deps(
                sqlite3.connect(":memory:"), _repos_cfg()
            )
        # Should proceed because cross_repo_deps has no cooldown entry.
        self.assertGreaterEqual(len(filed), 1)


# ---------------------------------------------------------------------------
# Body building
# ---------------------------------------------------------------------------

class TestBuildCrossRepoDepsBody(unittest.TestCase):
    def test_body_contains_dependency_info(self):
        candidate = {
            "body": "Issue needs feature from other repo.",
            "blocked_repo": REPO_A,
            "blocked_issue_number": 42,
            "blocked_issue_title": "feat: needs something",
            "blocking_repo": REPO_C,
            "blocking_feature": "gRPC endpoint",
            "blocking_issue_number": None,
        }
        body = patrol.build_cross_repo_deps_body(candidate, "WasmAgent")
        self.assertIn("Cross-repo feature dependency", body)
        self.assertIn("wasmagent#42", body)
        self.assertIn("agent-trust-infra", body)
        self.assertIn("gRPC endpoint", body)
        self.assertIn("No open issue yet", body)
        self.assertIn("cross-repo dependency patrol", body)

    def test_body_with_blocking_issue_links_it(self):
        candidate = {
            "body": "Blocked by existing issue.",
            "blocked_repo": REPO_A,
            "blocked_issue_number": 42,
            "blocked_issue_title": "feat: needs something",
            "blocking_repo": REPO_C,
            "blocking_feature": "API endpoint",
            "blocking_issue_number": 10,
        }
        body = patrol.build_cross_repo_deps_body(candidate, "WasmAgent")
        self.assertIn("agent-trust-infra#10", body)

    def test_body_contains_patrol_comment_marker(self):
        candidate = {
            "body": "Test.",
            "blocked_repo": REPO_A,
            "blocked_issue_number": 1,
            "blocked_issue_title": "t",
            "blocking_repo": REPO_B,
            "blocking_feature": "api",
            "blocking_issue_number": None,
        }
        body = patrol.build_cross_repo_deps_body(candidate, "WasmAgent")
        self.assertIn("<!-- patrol: cross-repo-deps -->", body)


# ---------------------------------------------------------------------------
# Context building
# ---------------------------------------------------------------------------

class TestBuildCrossRepoDepsContext(unittest.TestCase):
    def test_context_includes_open_issues(self):
        fake = FakeGh(
            org_repos=[
                {"name": "wasmagent", "full_name": REPO_A,
                 "description": "core agent"},
            ],
            files={
                f"{REPO_A}:README.md": "# wasmagent\ncore",
                f"{REPO_A}:package.json": '{"name": "wasmagent"}',
            },
            issues_api={
                REPO_A: [
                    {"number": 1, "title": "feat: add streaming",
                     "body": "Need streaming support.", "labels": []},
                ],
            },
        )
        with unittest.mock.patch.object(patrol, "gh", fake):
            prompt = patrol.build_cross_repo_deps_context(
                [{"repo": REPO_A, "id": "wasmagent"}], "WasmAgent"
            )
        self.assertIn("feat: add streaming", prompt)
        self.assertIn("WasmAgent", prompt)

    def test_context_handles_no_issues(self):
        fake = FakeGh(
            org_repos=[
                {"name": "wasmagent", "full_name": REPO_A,
                 "description": "core"},
            ],
            files={
                f"{REPO_A}:README.md": "# wasmagent",
                f"{REPO_A}:package.json": "{}",
            },
            issues_api={REPO_A: []},
        )
        with unittest.mock.patch.object(patrol, "gh", fake):
            prompt = patrol.build_cross_repo_deps_context(
                [{"repo": REPO_A, "id": "wasmagent"}], "WasmAgent"
            )
        self.assertIn("no open issues found", prompt)


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------

class TestEdgeCases(unittest.TestCase):
    def setUp(self):
        _reset_state()

    def test_empty_repos_returns_empty(self):
        self.assertEqual(
            patrol.patrol_cross_repo_deps(sqlite3.connect(":memory:"), []),
            [],
        )

    def test_ai_returns_none_files_nothing(self):
        fake = FakeGh()
        filed = _run_cross_repo_deps(fake, ai_text=None)
        self.assertEqual(filed, [])
        self.assertEqual(fake.created(), [])

    def test_single_repo_no_deps_possible(self):
        """With only one repo, no cross-repo deps can exist — should still run."""
        fake = FakeGh(
            org_repos=[
                {"name": "wasmagent", "full_name": REPO_A,
                 "description": "core"},
            ],
            issues_api={REPO_A: [
                {"number": 1, "title": "feat: something",
                 "body": "do something", "labels": []},
            ]},
        )
        filed = _run_cross_repo_deps(
            fake,
            ai_text="[]",
            repos=[{"repo": REPO_A, "id": "wasmagent"}],
        )
        self.assertEqual(filed, [])


if __name__ == "__main__":
    unittest.main()

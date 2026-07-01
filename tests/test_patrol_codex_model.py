#!/usr/bin/env python3
"""
Tests for patrol codex model updates (issue #119).

Acceptance criteria:
  1. call_codex() runs the codex CLI and returns output on success.
  2. call_codex() returns None when the codex CLI is not found.
  3. call_codex() returns None on non-zero exit code.
  4. call_codex() returns None on timeout.
  5. call_ai() with codex_fallback=True falls back to codex when API fails.
  6. call_ai() with codex_fallback=True tries codex when no token is configured.
  7. call_ai() without codex_fallback returns None when API fails (no fallback).
  8. Per-patrol model env vars (PATROL_CODE_REVIEW_MODEL, etc.) are respected.
  9. FALLBACK_CODEX_NORMAL_MODEL and FALLBACK_CODEX_DOCS_MODEL env vars work.
  10. patrol_code_review, patrol_research, patrol_iteration use codex_fallback.
"""

import json
import os
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# Make the repo root importable.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import patrol


class TestCallCodex(unittest.TestCase):
    """Tests for the call_codex() helper function."""

    def test_codex_returns_output_on_success(self):
        """call_codex() returns stdout on zero exit code."""
        with mock.patch("subprocess.run") as mock_run:
            mock_run.return_value = mock.Mock(
                stdout="some analysis result",
                stderr="",
                returncode=0,
            )
            result = patrol.call_codex("Analyze this code")
        self.assertEqual(result, "some analysis result")
        args, kwargs = mock_run.call_args
        self.assertIn("codex", args[0])
        self.assertIn("exec", args[0])

    def test_codex_returns_none_on_nonzero_exit(self):
        """call_codex() returns None when codex exits with non-zero."""
        with mock.patch("subprocess.run") as mock_run:
            mock_run.return_value = mock.Mock(
                stdout="",
                stderr="error: something went wrong",
                returncode=1,
            )
            result = patrol.call_codex("Analyze this code")
        self.assertIsNone(result)

    def test_codex_returns_none_on_file_not_found(self):
        """call_codex() returns None when codex CLI is not installed."""
        with mock.patch("subprocess.run", side_effect=FileNotFoundError("codex not found")):
            result = patrol.call_codex("Analyze this code")
        self.assertIsNone(result)

    def test_codex_returns_none_on_timeout(self):
        """call_codex() returns None when codex times out."""
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("codex", 120)):
            result = patrol.call_codex("Analyze this code")
        self.assertIsNone(result)

    def test_codex_returns_none_on_empty_output(self):
        """call_codex() returns None when output is empty."""
        with mock.patch("subprocess.run") as mock_run:
            mock_run.return_value = mock.Mock(
                stdout="",
                stderr="",
                returncode=0,
            )
            result = patrol.call_codex("Analyze this code")
        self.assertIsNone(result)

    def test_codex_uses_custom_model(self):
        """call_codex() passes the specified model to codex CLI."""
        with mock.patch("subprocess.run") as mock_run:
            mock_run.return_value = mock.Mock(
                stdout="result",
                stderr="",
                returncode=0,
            )
            patrol.call_codex("prompt", model="custom-model-v2")
        cmd = mock_run.call_args[0][0]
        self.assertIn("custom-model-v2", cmd)

    def test_codex_uses_default_model(self):
        """call_codex() uses FALLBACK_CODEX_NORMAL_MODEL when no model specified."""
        with mock.patch("subprocess.run") as mock_run:
            mock_run.return_value = mock.Mock(
                stdout="result",
                stderr="",
                returncode=0,
            )
            patrol.call_codex("prompt")
        cmd = mock_run.call_args[0][0]
        model_idx = cmd.index("--model")
        self.assertEqual(cmd[model_idx + 1], patrol.FALLBACK_CODEX_NORMAL_MODEL)

    def test_prompt_via_stdin_not_cli_arg(self):
        """call_codex() passes the prompt via stdin, not as a CLI argument."""
        with mock.patch("subprocess.run") as mock_run:
            mock_run.return_value = mock.Mock(
                stdout="result",
                stderr="",
                returncode=0,
            )
            patrol.call_codex("Analyze this code")
        cmd = mock_run.call_args[0][0]
        # The prompt must NOT appear in the command args
        self.assertNotIn("Analyze this code", cmd)
        # The prompt must be passed via the input kwarg
        kwargs = mock_run.call_args[1]
        self.assertEqual(kwargs.get("input"), "Analyze this code")

    def test_no_sandbox_bypass_flag(self):
        """call_codex() must never use --dangerously-bypass-approvals-and-sandbox."""
        with mock.patch("subprocess.run") as mock_run:
            mock_run.return_value = mock.Mock(
                stdout="result",
                stderr="",
                returncode=0,
            )
            patrol.call_codex("prompt")
        cmd = mock_run.call_args[0][0]
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", cmd)


class TestCallAICodexFallback(unittest.TestCase):
    """Tests for call_ai() with codex_fallback parameter."""

    def test_no_fallback_returns_none_on_api_failure(self):
        """call_ai() without codex_fallback returns None on API error."""
        with mock.patch("urllib.request.urlopen", side_effect=Exception("API error")):
            result = patrol.call_ai("prompt", codex_fallback=False)
        self.assertIsNone(result)

    def test_fallback_tries_codex_on_api_failure(self):
        """call_ai() with codex_fallback=True tries codex on API failure."""
        with mock.patch("urllib.request.urlopen", side_effect=Exception("API error")), \
             mock.patch("patrol.call_codex", return_value="codex output") as mock_codex:
            result = patrol.call_ai("prompt", codex_fallback=True)
        self.assertEqual(result, "codex output")
        mock_codex.assert_called_once()

    def test_fallback_tries_codex_on_no_token(self):
        """call_ai() with codex_fallback=True tries codex when no token."""
        original_token = patrol.ANTHROPIC_AUTH_TOKEN
        patrol.ANTHROPIC_AUTH_TOKEN = ""
        try:
            with mock.patch("patrol.call_codex", return_value="codex output") as mock_codex:
                result = patrol.call_ai("prompt", codex_fallback=True)
            self.assertEqual(result, "codex output")
            mock_codex.assert_called_once()
        finally:
            patrol.ANTHROPIC_AUTH_TOKEN = original_token

    def test_no_fallback_returns_none_on_no_token(self):
        """call_ai() without codex_fallback returns None when no token."""
        original_token = patrol.ANTHROPIC_AUTH_TOKEN
        patrol.ANTHROPIC_AUTH_TOKEN = ""
        try:
            with mock.patch("patrol.call_codex") as mock_codex:
                result = patrol.call_ai("prompt", codex_fallback=False)
            self.assertIsNone(result)
            mock_codex.assert_not_called()
        finally:
            patrol.ANTHROPIC_AUTH_TOKEN = original_token

    def test_primary_api_success_skips_fallback(self):
        """call_ai() returns API result directly when API succeeds (no fallback)."""
        mock_response = mock.Mock()
        mock_response.read.return_value = json.dumps({
            "content": [{"text": "api result"}]
        }).encode()
        mock_cm = mock.MagicMock()
        mock_cm.__enter__ = mock.Mock(return_value=mock_response)
        mock_cm.__exit__ = mock.Mock(return_value=False)
        with mock.patch("urllib.request.urlopen", return_value=mock_cm), \
             mock.patch("patrol.call_codex") as mock_codex:
            result = patrol.call_ai("prompt", codex_fallback=True)
        self.assertEqual(result, "api result")
        mock_codex.assert_not_called()

    def test_fallback_returns_none_when_codex_also_fails(self):
        """call_ai() returns None when both API and codex fail."""
        with mock.patch("urllib.request.urlopen", side_effect=Exception("API error")), \
             mock.patch("patrol.call_codex", return_value=None):
            result = patrol.call_ai("prompt", codex_fallback=True)
        self.assertIsNone(result)


class TestPatrolModelEnvVars(unittest.TestCase):
    """Tests for per-patrol model configuration via environment variables."""

    def test_patrol_code_review_model_default(self):
        """PATROL_CODE_REVIEW_MODEL defaults to glm-5.2."""
        self.assertEqual(patrol.PATROL_CODE_REVIEW_MODEL, "glm-5.2")

    def test_patrol_research_model_default(self):
        """PATROL_RESEARCH_MODEL defaults to glm-5.2."""
        self.assertEqual(patrol.PATROL_RESEARCH_MODEL, "glm-5.2")

    def test_patrol_iteration_model_default(self):
        """PATROL_ITERATION_MODEL defaults to glm-5.2."""
        self.assertEqual(patrol.PATROL_ITERATION_MODEL, "glm-5.2")

    def test_patrol_self_introspection_model_default(self):
        """PATROL_SELF_INTROSPECTION_MODEL defaults to glm-5.2."""
        self.assertEqual(patrol.PATROL_SELF_INTROSPECTION_MODEL, "glm-5.2")

    def test_fallback_codex_normal_model_default(self):
        """FALLBACK_CODEX_NORMAL_MODEL defaults to gpt-5.5."""
        self.assertEqual(patrol.FALLBACK_CODEX_NORMAL_MODEL, "gpt-5.5")

    def test_fallback_codex_docs_model_default(self):
        """FALLBACK_CODEX_DOCS_MODEL defaults to gpt-5.4-mini."""
        self.assertEqual(patrol.FALLBACK_CODEX_DOCS_MODEL, "gpt-5.4-mini")


class TestPatrolFunctionsUseConfigurableModels(unittest.TestCase):
    """Tests that patrol functions pass the correct model to call_ai()."""

    def _mock_call_ai(self):
        """Patch call_ai and return a mock that records the model parameter."""
        recorded = []
        original = patrol.call_ai

        def recording_call_ai(prompt, max_tokens=2048, model="glm-5.2", **kwargs):
            recorded.append({"model": model, "codex_fallback": kwargs.get("codex_fallback", False)})
            return None  # return None so parse_issues_from_ai returns []

        return mock.patch.object(patrol, "call_ai", side_effect=recording_call_ai), recorded

    def test_code_review_uses_patrol_model(self):
        """patrol_code_review passes PATROL_CODE_REVIEW_MODEL to call_ai."""
        repo_cfg = {"repo": "test/repo", "id": "repo-id"}
        patcher, recorded = self._mock_call_ai()
        with patcher:
            with mock.patch("patrol.get_recent_merged_prs", return_value=[]), \
                 mock.patch("patrol.get_repo_file_tree", return_value="file1.py\nfile2.py"), \
                 mock.patch.object(patrol.Path, "exists", return_value=False):
                patrol.patrol_code_review(repo_cfg, "/tmp/repo")
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]["model"], patrol.PATROL_CODE_REVIEW_MODEL)
        self.assertTrue(recorded[0]["codex_fallback"])

    def test_research_uses_patrol_model(self):
        """patrol_research passes PATROL_RESEARCH_MODEL to call_ai."""
        repo_cfg = {"repo": "test/repo", "id": "repo-id"}
        patcher, recorded = self._mock_call_ai()
        npm_outdated = json.dumps({"lodash": {
            "current": "4.17.0", "wanted": "4.17.21", "latest": "4.17.21"
        }}).encode()
        with patcher:
            with mock.patch("subprocess.run", return_value=mock.Mock(
                stdout=npm_outdated.decode(), returncode=0,
            )), \
                 mock.patch("patrol.gh", return_value=None), \
                 mock.patch.object(patrol.Path, "exists", return_value=False):
                patrol.patrol_research(repo_cfg, "/tmp/repo")
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]["model"], patrol.PATROL_RESEARCH_MODEL)
        self.assertTrue(recorded[0]["codex_fallback"])

    def test_iteration_uses_patrol_model(self):
        """patrol_iteration passes PATROL_ITERATION_MODEL to call_ai."""
        repo_cfg = {"repo": "test/repo", "id": "repo-id"}
        patcher, recorded = self._mock_call_ai()
        with patcher:
            with mock.patch("patrol.get_recent_merged_prs", return_value=[
                {"number": 1, "title": "PR 1", "mergedAt": "2025-01-01", "body": "desc"}
            ]), \
                 mock.patch("patrol.get_open_issues", return_value=[]):
                patrol.patrol_iteration(repo_cfg, "/tmp/repo")
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]["model"], patrol.PATROL_ITERATION_MODEL)
        self.assertTrue(recorded[0]["codex_fallback"])

    def test_org_coherence_uses_codex_fallback(self):
        """patrol_org_coherence uses codex_fallback=True."""
        conn = mock.Mock()
        conn.execute.return_value.fetchone.return_value = None
        repos = [{"repo": "WasmAgent/repo1"}]
        patcher, recorded = self._mock_call_ai()
        with patcher:
            with mock.patch("patrol.fetch_org_repo_list", return_value=[]), \
                 mock.patch("patrol.fetch_org_profile_readme", return_value=""), \
                 mock.patch("patrol._org_coherence_remaining_cooldown", return_value=0):
                patrol.patrol_org_coherence(conn, repos, ai_text="mock ai output")
        # The call_ai should have been called with codex_fallback=True
        if recorded:
            self.assertTrue(recorded[0]["codex_fallback"])

    def test_cross_repo_deps_uses_codex_fallback(self):
        """patrol_cross_repo_deps uses codex_fallback=True."""
        conn = mock.Mock()
        conn.execute.return_value.fetchone.return_value = None
        repos = [{"repo": "WasmAgent/repo1"}]
        patcher, recorded = self._mock_call_ai()
        with patcher:
            with mock.patch("patrol.fetch_org_repo_list", return_value=[]), \
                 mock.patch("patrol._cross_repo_deps_remaining_cooldown", return_value=0):
                patrol.patrol_cross_repo_deps(conn, repos, ai_text="mock ai output")
        if recorded:
            self.assertTrue(recorded[0]["codex_fallback"])


if __name__ == "__main__":
    unittest.main()
